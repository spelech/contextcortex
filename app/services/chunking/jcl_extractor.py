import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from app.models.schemas import CodeChunk, CodeRelationship, CodeSymbol, ExtractionResult
from app.services.chunking.text_chunker import split_by_length

_JCL_OPS = frozenset({
    "JOB", "EXEC", "PROC", "PEND", "DD", "INCLUDE", "JCLLIB",
    "SET", "OUTPUT", "IF", "ELSE", "ENDIF", "CNTL", "ENDCNTL", "XMIT", "COMMAND",
})
_TSO_DB2_RUNNERS = frozenset({"IKJEFT01", "IKJEFT1A", "IKJEFT1B"})

_STMT_NAMED_RE = re.compile(r"^//([A-Za-z@#$][A-Za-z0-9@#$.]{0,16})\s+([A-Za-z]+)(?:\s+(.*))?$")
_STMT_UNNAMED_RE = re.compile(r"^//\s+([A-Za-z]+)(?:\s+(.*))?$")
_KEYVAL_RE = re.compile(r"([A-Za-z][A-Za-z0-9@#$]*)\s*=\s*('(?:''|[^'])*'|\([^)]*\)|[^,\s]+)")
_SYM_PARAM_RE = re.compile(r"(?<!&)&([A-Za-z@#$][A-Za-z0-9@#$]{0,7})(\.?)")
_DB2_RUN_PGM_RE = re.compile(r"\bRUN\s+PROGRAM\s*\(\s*([A-Za-z0-9@#$_-]+)\s*\)", re.I)


def _strip_jcl_seq_cols(raw_line: str) -> Tuple[str, bool]:
    """Strips columns 73-80 sequence numbers on fixed 80-col cards; returns (code_line, has_col72_cont)."""
    line = raw_line.rstrip("\r\n")
    if len(line) >= 73 and line[72:80].strip().isdigit():
        has_cont = len(line) >= 72 and line[71] != " "
        return line[:71].rstrip(), has_cont
    return line.rstrip(), False


def _extract_operand_field(raw_rest: str) -> str:
    """Extracts the JCL operand field up to the first unquoted whitespace (stripping inline comments)."""
    s = (raw_rest or "").lstrip()
    if not s:
        return ""
    in_quote = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "'":
            if in_quote and i + 1 < n and s[i + 1] == "'":
                i += 2
                continue
            in_quote = not in_quote
        elif ch.isspace() and not in_quote:
            return s[:i]
        i += 1
    return s


def _resolve_symbolics(text: str, params: Dict[str, str]) -> str:
    if not text or not params or "&" not in text:
        return text

    def _repl(match: re.Match) -> str:
        key = match.group(1).upper()
        if key in params:
            return params[key]
        return match.group(0)

    return _SYM_PARAM_RE.sub(_repl, text)


def _parse_kv_params(operand_text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for m in _KEYVAL_RE.finditer(operand_text or ""):
        key = m.group(1).upper()
        val = m.group(2).strip()
        if len(val) >= 2 and val.startswith("'") and val.endswith("'"):
            val = val[1:-1].replace("''", "'")
        out[key] = val
    return out


def _parse_disp_rel_type(disp_raw: Optional[str]) -> str:
    """Maps JCL DISP parameter to READS (SHR/OLD) or WRITES (NEW/MOD/default)."""
    if not disp_raw:
        return "WRITES"
    cleaned = disp_raw.strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = cleaned[1:-1]
    first_sub = cleaned.split(",", 1)[0].strip().upper()
    if first_sub in ("SHR", "OLD"):
        return "READS"
    return "WRITES"


def _parse_jcl_statements(lines: List[str]) -> List[Dict[str, Any]]:
    """Parses physical JCL lines into logical statements (joining continuations and capturing in-stream data)."""
    stmts: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    expecting_cont = False
    in_instream = False
    instream_dlm = "/*"

    def _flush() -> None:
        nonlocal current, expecting_cont
        if current is not None:
            stmts.append(current)
            current = None
        expecting_cont = False

    for line_no, raw in enumerate(lines, start=1):
        code_line, has_col72_cont = _strip_jcl_seq_cols(raw)

        # Comment card
        if code_line.startswith("//*"):
            if in_instream and instream_dlm != "/*":
                if current is not None:
                    current["instream_lines"].append((line_no, raw.rstrip("\r\n")))
                continue
            continue

        # In-stream data handling
        if in_instream:
            if code_line.startswith(instream_dlm) and (
                len(code_line) == len(instream_dlm) or code_line[len(instream_dlm):].strip() == ""
            ):
                in_instream = False
                instream_dlm = "/*"
                if current is not None:
                    current["end_line"] = line_no
                continue
            if instream_dlm == "/*" and code_line.startswith("//"):
                in_instream = False
            else:
                if current is not None:
                    current["instream_lines"].append((line_no, raw.rstrip("\r\n")))
                    current["end_line"] = line_no
                continue

        if not code_line.startswith("//"):
            continue

        # Null statement `//`
        if code_line.strip() == "//":
            _flush()
            stmts.append({
                "name": "", "op": "NULL", "operands": "",
                "start_line": line_no, "end_line": line_no, "instream_lines": [],
            })
            continue

        # Continuation line (`//` followed by blank)
        if expecting_cont and current is not None and len(code_line) >= 3 and code_line[2] == " ":
            cont_op = _extract_operand_field(code_line[2:])
            if cont_op:
                current["operands"] += cont_op
            current["end_line"] = line_no
            expecting_cont = cont_op.endswith(",") or has_col72_cont
            continue

        # New statement
        _flush()
        m_named = _STMT_NAMED_RE.match(code_line)
        m_unnamed = None if m_named else _STMT_UNNAMED_RE.match(code_line)

        if m_named and m_named.group(2).upper() in _JCL_OPS:
            name = m_named.group(1).upper()
            op = m_named.group(2).upper()
            raw_rest = m_named.group(3) or ""
        elif m_unnamed and m_unnamed.group(1).upper() in _JCL_OPS:
            name = ""
            op = m_unnamed.group(1).upper()
            raw_rest = m_unnamed.group(2) or ""
        else:
            continue

        operands = raw_rest.strip() if op in ("JOB", "IF") else _extract_operand_field(raw_rest)
        current = {
            "name": name,
            "op": op,
            "operands": operands,
            "start_line": line_no,
            "end_line": line_no,
            "instream_lines": [],
        }
        expecting_cont = (op not in ("JOB", "IF")) and (operands.endswith(",") or has_col72_cont)

        # Check for in-stream DD (* or DATA)
        if op == "DD":
            op_first = operands.split(",", 1)[0].strip().upper()
            if op_first in ("*", "DATA"):
                in_instream = True
                kv = _parse_kv_params(operands)
                instream_dlm = kv.get("DLM", "/*") if op_first == "DATA" or "DLM" in kv else "/*"

    _flush()
    return stmts


def _extract_db2_run_programs(instream_lines: List[Tuple[int, str]]) -> List[Tuple[str, int]]:
    """Extracts `RUN PROGRAM(<name>)` targets from SYSTSIN in-stream data, handling TSO `-`/`+` continuations."""
    results: List[Tuple[str, int]] = []
    buf: List[str] = []
    buf_start = 1
    for ln, raw in instream_lines:
        stripped = raw.strip()
        if not stripped:
            continue
        if not buf:
            buf_start = ln
        if stripped.endswith("-") or stripped.endswith("+"):
            buf.append(stripped[:-1].strip())
        else:
            buf.append(stripped)
            combined = " ".join(buf)
            for m in _DB2_RUN_PGM_RE.finditer(combined):
                results.append((m.group(1).upper(), buf_start))
            buf = []
    if buf:
        combined = " ".join(buf)
        for m in _DB2_RUN_PGM_RE.finditer(combined):
            results.append((m.group(1).upper(), buf_start))
    return results


def _last_nonempty_line(lines: List[str], start_l: int, max_end_l: int) -> int:
    for idx in range(min(max_end_l, len(lines)) - 1, start_l - 1, -1):
        if lines[idx].strip():
            return idx + 1
    return start_l


def extract_jcl_symbols_and_chunks(
    code: str,
    filepath: str,
    repo: str = "default",
    max_chunk_chars: int = 1500,
) -> ExtractionResult:
    """Extracts z/OS JCL job/proc/step symbols, step-level chunks, and program/proc/member/dataset links."""
    lines = code.splitlines()
    total_lines = len(lines)
    if total_lines == 0:
        return ExtractionResult(chunks=[], symbols=[], outline=[], relationships=[], api_routes=[], api_client_calls=[])

    clean_fp = (filepath.split("://", 1)[1] if "://" in filepath else filepath).replace("\\", "/")
    file_stem = os.path.splitext(os.path.basename(clean_fp))[0].upper()

    stmts = _parse_jcl_statements(lines)

    jobs: List[Dict[str, Any]] = []
    procs: List[Dict[str, Any]] = []
    steps: List[Dict[str, Any]] = []
    relationships_raw: List[Dict[str, Any]] = []

    sym_params: Dict[str, str] = {}
    current_job: Optional[Dict[str, Any]] = None
    current_proc: Optional[Dict[str, Any]] = None
    current_step: Optional[Dict[str, Any]] = None
    unnamed_step_counter = 0

    def _add_rel(src: str, tgt: str, rtype: str, ln: int) -> None:
        if src and tgt:
            relationships_raw.append({
                "repo": repo, "source_filepath": filepath, "source_symbol": src,
                "target_symbol": tgt, "relationship_type": rtype, "line_number": ln,
            })

    def _active_owner() -> str:
        return current_proc["name"] if current_proc is not None else (current_job["name"] if current_job is not None else file_stem)

    def _close_step(end_line: int) -> None:
        nonlocal current_step
        if current_step is not None and current_step["end_line"] is None:
            current_step["end_line"] = _last_nonempty_line(lines, current_step["start_line"], max(current_step["start_line"], end_line))
        current_step = None

    has_job_or_proc = any(s["op"] in ("JOB", "PROC") for s in stmts)
    if not has_job_or_proc and any(s["op"] == "EXEC" for s in stmts):
        first_exec_line = next(s["start_line"] for s in stmts if s["op"] == "EXEC")
        implicit_proc = {
            "name": file_stem, "full_symbol": file_stem, "kind": "procedure",
            "start_line": 1, "end_line": total_lines, "signature": lines[first_exec_line - 1].strip()[:120],
        }
        procs.append(implicit_proc)
        current_proc = implicit_proc

    for stmt in stmts:
        op, name, ln, raw_operands = stmt["op"], stmt["name"], stmt["start_line"], stmt["operands"]

        if op == "NULL":
            _close_step(ln - 1)
            if current_job and current_job["end_line"] is None:
                current_job["end_line"] = _last_nonempty_line(lines, current_job["start_line"], ln)
            current_job = None
            continue

        if op == "JOB":
            _close_step(ln - 1)
            if current_job and current_job["end_line"] is None:
                current_job["end_line"] = _last_nonempty_line(lines, current_job["start_line"], ln - 1)
            job_name = name or file_stem
            current_job = {
                "name": job_name, "full_symbol": job_name, "kind": "job",
                "start_line": ln, "end_line": None, "signature": lines[ln - 1].strip()[:120],
            }
            jobs.append(current_job)
            continue

        if op == "PROC":
            _close_step(ln - 1)
            proc_name = name or file_stem
            current_proc = {
                "name": proc_name, "full_symbol": proc_name, "kind": "procedure",
                "start_line": ln, "end_line": None, "signature": lines[ln - 1].strip()[:120],
            }
            procs.append(current_proc)
            for k, v in _parse_kv_params(raw_operands).items():
                sym_params.setdefault(k, v)
            continue

        if op == "PEND":
            _close_step(ln - 1)
            if current_proc is not None:
                current_proc["end_line"] = ln
                current_proc = None
            continue

        if op == "SET":
            for k, v in _parse_kv_params(raw_operands).items():
                sym_params[k] = _resolve_symbolics(v, sym_params)
            continue

        if op == "JCLLIB":
            order_val = _parse_kv_params(_resolve_symbolics(raw_operands, sym_params)).get("ORDER", "").strip()
            if order_val:
                inner = order_val[1:-1] if (order_val.startswith("(") and order_val.endswith(")")) else order_val
                owner = current_step["full_symbol"] if current_step else _active_owner()
                for lib in inner.split(","):
                    lib_clean = lib.strip().strip("'").upper()
                    if lib_clean:
                        _add_rel(owner, lib_clean, "IMPORTS", ln)
            continue

        if op == "INCLUDE":
            member = _parse_kv_params(_resolve_symbolics(raw_operands, sym_params)).get("MEMBER", "").strip().strip("'").upper()
            if member:
                _add_rel(current_step["full_symbol"] if current_step else _active_owner(), member, "IMPORTS", ln)
            continue

        if op == "EXEC":
            _close_step(ln - 1)
            owner = _active_owner()
            if name:
                step_name = name
            else:
                unnamed_step_counter += 1
                step_name = f"STEP_{unnamed_step_counter}"
            step_full = f"{owner}.{step_name}" if owner else step_name
            resolved_op = _resolve_symbolics(raw_operands, sym_params)
            kv = _parse_kv_params(resolved_op)

            pgm_name, proc_target = None, None
            if "PGM" in kv:
                pgm_name = kv["PGM"].strip().strip("'").upper()
            elif "PROC" in kv:
                proc_target = kv["PROC"].strip().strip("'").upper()
            else:
                first_tok = resolved_op.split(",", 1)[0].strip()
                if first_tok and "=" not in first_tok:
                    proc_target = first_tok.strip("'").upper()

            current_step = {
                "name": step_name, "full_symbol": step_full, "owner": owner, "in_proc": current_proc is not None,
                "kind": "step", "start_line": ln, "end_line": None, "signature": lines[ln - 1].strip()[:120],
                "pgm": pgm_name, "proc_target": proc_target,
            }
            steps.append(current_step)
            if current_proc is not None:
                _add_rel(current_proc["full_symbol"], step_full, "CALLS", ln)
            if pgm_name:
                _add_rel(step_full, pgm_name, "CALLS", ln)
            elif proc_target:
                _add_rel(step_full, proc_target, "CALLS", ln)
            continue

        if op == "DD":
            if current_step is None:
                continue
            kv = _parse_kv_params(_resolve_symbolics(raw_operands, sym_params))
            dsn = (kv.get("DSN") or kv.get("DSNAME") or "").strip().strip("'").upper()
            if dsn and dsn != "NULLFILE":
                _add_rel(current_step["full_symbol"], dsn, _parse_disp_rel_type(kv.get("DISP")), ln)
            dd_base = name.split(".")[-1] if name else ""
            if stmt["instream_lines"] and (current_step.get("pgm") in _TSO_DB2_RUNNERS or dd_base == "SYSTSIN"):
                for db2_pgm, run_ln in _extract_db2_run_programs(stmt["instream_lines"]):
                    _add_rel(current_step["full_symbol"], db2_pgm, "CALLS", run_ln)

    _close_step(total_lines)
    for item in procs + jobs:
        if item["end_line"] is None:
            item["end_line"] = _last_nonempty_line(lines, item["start_line"], total_lines)

    ordered_symbols = sorted(jobs + procs + steps, key=lambda item: (item["start_line"], -(item["end_line"] - item["start_line"])))
    symbols_raw, outline_items = [], []
    for item in ordered_symbols:
        s_line, e_line = item["start_line"], max(item["start_line"], item["end_line"])
        symbols_raw.append({
            "name": item["name"], "full_symbol": item["full_symbol"], "kind": item["kind"],
            "start_line": s_line, "end_line": e_line, "signature": item["signature"],
            "filepath": filepath, "repo": repo, "language": "jcl",
        })
        outline_items.append({"name": item["full_symbol"], "kind": item["kind"], "start_line": s_line, "end_line": e_line})

    # Chunking: one chunk per step (plus job/proc header before first step if present)
    chunks_raw: List[Dict[str, Any]] = []

    def _emit_chunk(sym_full: str, kind: str, s_line: int, e_line: int) -> None:
        text = "\n".join(lines[s_line - 1:e_line])
        if not text.strip():
            return
        heading = f"{sym_full} ({kind})"
        if len(text) <= max_chunk_chars:
            chunks_raw.append({
                "symbol": sym_full,
                "kind": kind,
                "heading": heading,
                "content": text,
                "start_line": s_line,
                "end_line": e_line,
            })
        else:
            for sc in split_by_length(text, heading=heading, max_chars=max_chunk_chars):
                sc.update({
                    "symbol": sym_full,
                    "kind": kind,
                    "start_line": s_line + sc.get("start_line", 1) - 1,
                    "end_line": s_line + sc.get("end_line", e_line - s_line + 1) - 1,
                })
                chunks_raw.append(sc)

    if steps:
        first_step_line = min(st["start_line"] for st in steps)
        if first_step_line > 1:
            hdr_sym = (jobs[0]["full_symbol"] if jobs else procs[0]["full_symbol"] if procs else file_stem)
            hdr_kind = (jobs[0]["kind"] if jobs else procs[0]["kind"] if procs else "jcl")
            _emit_chunk(hdr_sym, hdr_kind, 1, first_step_line - 1)
        for st in steps:
            _emit_chunk(st["full_symbol"], "step", st["start_line"], max(st["start_line"], st["end_line"]))
    else:
        top_sym = (jobs[0]["full_symbol"] if jobs else procs[0]["full_symbol"] if procs else file_stem)
        top_kind = (jobs[0]["kind"] if jobs else procs[0]["kind"] if procs else "jcl")
        _emit_chunk(top_sym, top_kind, 1, total_lines)

    seen_rels: Set[Tuple[str, str, str, str, str, int]] = set()
    dedup_rels: List[CodeRelationship] = []
    for r in relationships_raw:
        rk = (r["repo"], r["source_filepath"], r["source_symbol"], r["target_symbol"], r["relationship_type"], r["line_number"])
        if rk not in seen_rels:
            seen_rels.add(rk)
            dedup_rels.append(CodeRelationship(**r))

    return ExtractionResult(
        chunks=[CodeChunk(**c) for c in chunks_raw],
        symbols=[CodeSymbol(**s) for s in symbols_raw],
        outline=[f"{o['name']} ({o['kind']}) lines {o['start_line']}-{o['end_line']}" for o in outline_items],
        relationships=dedup_rels,
        api_routes=[],
        api_client_calls=[],
    )
