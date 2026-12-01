import logging
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

from app.services.chunking import match_route_and_call, normalize_path_pattern
from app.services.database import get_db_connection
from app.services.diagnostic_error_terms import extract_error_terms
from app.services.diagnostic_evidence_chain import build_call_chain
from app.services.diagnostic_working_path import compare_working_path
from app.services.diagnostic_route_path import (
    PLAIN_LANGUAGE_MIN_SCORE, build_diagnostic_semantic_query, collect_route_path_symbols,
    diagnostic_search_kwargs, keep_semantic_hit, language_family, run_plain_language_diagnosis,
)
from app.services.file_reader import get_file_reader_service
from app.services.git_manager import format_git_permalink
from app.services.search import execute_hybrid_search
from app.services.source_paths import LocalSourceRoots
from app.services.stack_trace_parser import (
    RE_COBOL_ABEND_FRAME, RE_COBOL_DIAG_FRAME, RE_COBOL_PARAGRAPH_FRAME, RE_CSHARP_FRAME,
    RE_EXCEPTION_NAME, RE_GENERIC_FRAME, RE_HTTP_ROUTE, RE_JAVA_FRAME, RE_NODE_AT_FRAME,
    RE_PYTHON_FRAME, RE_QUOTED_ERROR, RE_SYMBOL_CANDIDATE, _STOP_IDENTIFIERS, _clean_diag_path,
    _is_test_path, candidate_path_suffixes, extract_diagnostic_signals, normalize_stack_path,
    parse_stack_frames,
)

logger = logging.getLogger("contextcortex.diagnostics")
MAX_RESOLVED_FRAMES, MAX_SNIPPET_CHARS, MAX_CANDIDATE_CHARS = 15, 4000, 3000
MAX_MATCHED_ROUTES, MAX_MATCHED_SYMBOLS = 15, 20


def _diag_file(roots: LocalSourceRoots, filepath: Optional[str]) -> str:
    """Output path for a stored filepath: relative to its local-source root, else the cleaned diagnostic path."""
    return _clean_diag_path(roots.strip_root(filepath) or filepath)


def _cobol_alt_filenames(filename: str) -> List[str]:
    lower = filename.lower()
    stem, dot, ext = lower.rpartition(".")
    if dot and ext in ("cbl", "cob", "cpy"):
        return [f"{stem}.cbl", f"{stem}.cob", f"{stem}.cpy", stem]
    if not dot:
        return [lower, f"{lower}.cbl", f"{lower}.cob", f"{lower}.cpy"]
    return [lower]


def _get_callers_and_callees(
    conn, repo: Optional[str], symbol_name: str,
    enclosing_filepath: Optional[str] = None,
    enclosing_start_line: Optional[int] = None,
    enclosing_end_line: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Fetches immediate 1-hop callers (prioritizing production code over tests) and file/line-scoped callees."""
    if not symbol_name:
        return [], []
    short_sym = symbol_name.split(".")[-1] if "." in symbol_name else symbol_name
    effective_repo = repo if (repo and repo != "unknown") else None

    c_sql = (
        "SELECT repo, source_symbol, target_symbol, source_filepath, line_number "
        "FROM ast_relationships WHERE (target_symbol = ? OR target_symbol = ?)"
    )
    c_params: List[Any] = [symbol_name, short_sym]
    if "." not in symbol_name:
        # C# call targets can be stored with the receiver type (`ToolService.PublishInstance`).
        c_sql = c_sql[:-1] + " OR target_symbol LIKE ?)"
        c_params.append(f"%.{symbol_name}")
    if effective_repo:
        c_sql += " AND repo = ?"
        c_params.append(effective_repo)
    c_rows = conn.execute(c_sql + " LIMIT 80", c_params).fetchall()
    roots = LocalSourceRoots.load(conn)

    scored_callers, seen_callers = [], set()
    for r in c_rows:
        clean_fp = _diag_file(roots, r["source_filepath"])
        dedup_k = (r["repo"], r["source_symbol"], clean_fp, r["line_number"])
        if dedup_k in seen_callers:
            continue
        seen_callers.add(dedup_k)
        exact_target = 0 if r["target_symbol"] == symbol_name else 1
        scored_callers.append((
            (1 if _is_test_path(clean_fp) else 0, exact_target, clean_fp, r["line_number"]),
            {"repo": r["repo"], "symbol": r["source_symbol"], "file": clean_fp, "line": r["line_number"]},
        ))
    scored_callers.sort(key=lambda x: x[0])
    callers = [item[1] for item in scored_callers[:10]]

    ce_sql = (
        "SELECT repo, target_symbol, source_filepath, line_number "
        "FROM ast_relationships WHERE (source_symbol = ? OR source_symbol = ?)"
    )
    ce_params: List[Any] = [symbol_name, short_sym]
    if effective_repo:
        ce_sql += " AND repo = ?"
        ce_params.append(effective_repo)
    if enclosing_filepath:
        clean_enc = _clean_diag_path(enclosing_filepath).lower()
        ce_sql += (
            " AND (LOWER(REPLACE(source_filepath, '\\', '/')) = ? "
            "OR LOWER(REPLACE(source_filepath, '\\', '/')) LIKE ? "
            "OR LOWER(REPLACE(source_filepath, '\\', '/')) LIKE ?)"
        )
        ce_params.extend([clean_enc, f"%/{clean_enc}", f"%://{clean_enc}"])
    if enclosing_start_line is not None and enclosing_end_line is not None:
        ce_sql += " AND line_number >= ? AND line_number <= ?"
        ce_params.extend([enclosing_start_line, enclosing_end_line])
    ce_rows = conn.execute(ce_sql + " ORDER BY line_number ASC LIMIT 25", ce_params).fetchall()

    callees, seen_callees = [], set()
    for r in ce_rows:
        clean_fp = _diag_file(roots, r["source_filepath"])
        dedup_k = (r["target_symbol"], r["line_number"])
        if dedup_k in seen_callees:
            continue
        seen_callees.add(dedup_k)
        callees.append({"repo": r["repo"], "symbol": r["target_symbol"], "file": clean_fp, "line": r["line_number"]})
        if len(callees) >= 10:
            break
    return callers, callees


def _build_norm_path_clauses(alt_basenames: List[str]) -> Tuple[List[str], List[Any]]:
    clauses, params = [], []
    norm_col = "LOWER(REPLACE(filepath, '\\', '/'))"
    for bn in alt_basenames:
        clauses.extend([f"{norm_col} = ?", f"{norm_col} LIKE ?", f"{norm_col} LIKE ?"])
        params.extend([bn, f"%/{bn}", f"%://{bn}"])
    return clauses, params


def _find_symbol_enclosing(conn, repo: Optional[str], file_suffix: str, line_no: int) -> Optional[Dict[str, Any]]:
    suffixes = candidate_path_suffixes(file_suffix)
    if not suffixes:
        return None
    like_clauses, params = _build_norm_path_clauses(_cobol_alt_filenames(suffixes[-1]))
    sql = (
        "SELECT id, repo, filepath, name, full_symbol, kind, signature, start_line, end_line "
        f"FROM ast_symbols WHERE ({' OR '.join(like_clauses)}) AND start_line <= ? AND end_line >= ?"
    )
    params.extend([line_no, line_no])
    if repo and repo != "unknown":
        sql += " AND repo = ?"
        params.append(repo)
    rows = conn.execute(sql + " ORDER BY (end_line - start_line) ASC LIMIT 25", params).fetchall()
    if not rows:
        return None

    lower_suffixes = [s.lower() for s in suffixes]
    best_row, best_rank = None, (999, 999999)
    for r in rows:
        clean_fp = _clean_diag_path(r["filepath"]).lower()
        match_idx = next(
            (idx for idx, suf in enumerate(lower_suffixes) if clean_fp == suf or clean_fp.endswith(f"/{suf}")),
            len(lower_suffixes),
        )
        rank = (match_idx, int(r["end_line"]) - int(r["start_line"]))
        if rank < best_rank:
            best_rank, best_row = rank, r
    return dict(best_row) if best_row else dict(rows[0])


def _find_matching_indexed_file(conn, repo: Optional[str], parsed_path: str) -> Optional[Dict[str, Any]]:
    suffixes = candidate_path_suffixes(parsed_path)
    if not suffixes:
        return None
    alt_basenames = _cobol_alt_filenames(suffixes[-1])

    def _query_candidates(repo_filter: Optional[str]) -> List[Any]:
        clauses, q_params = _build_norm_path_clauses(alt_basenames)
        q_sql = f"SELECT filepath, repo, doc_type, language, commit_sha FROM indexed_files WHERE ({' OR '.join(clauses)})"
        if repo_filter:
            q_sql += " AND repo = ?"
            q_params.append(repo_filter)
        return conn.execute(q_sql + " LIMIT 30", q_params).fetchall()

    # With an explicit repo, never fall back to files from other repos.
    rows = _query_candidates(repo)
    if not rows:
        return None

    lower_suffixes = [s.lower() for s in suffixes]
    best_row, best_idx = None, len(lower_suffixes) + 1
    for r in rows:
        clean_fp = _clean_diag_path(r["filepath"]).lower()
        for idx, suf in enumerate(lower_suffixes):
            if clean_fp == suf or clean_fp.endswith(f"/{suf}"):
                if idx < best_idx:
                    best_idx, best_row = idx, r
                break
    return dict(best_row) if best_row else dict(rows[0])


def resolve_stack_frames(
    frames: List[Dict[str, Any]], repo: Optional[str] = None, context_lines: int = 5,
) -> List[Dict[str, Any]]:
    """Resolves parsed stack frames to indexed files, code slices, and enclosing symbol relations."""
    resolved = []
    file_reader = get_file_reader_service()
    with get_db_connection() as conn:
        git_repos = {
            r["name"]: dict(r)
            for r in conn.execute("SELECT name, url, commit_sha, provider FROM git_repositories").fetchall()
        }
        roots = LocalSourceRoots.load(conn)
        for frame in frames[:MAX_RESOLVED_FRAMES]:
            raw_path, line_no = frame["path"], int(frame["line"])
            matched_file = _find_matching_indexed_file(conn, repo, raw_path)
            file_path = matched_file["filepath"] if matched_file else raw_path
            clean_file_path = _diag_file(roots, file_path)
            target_repo = matched_file["repo"] if matched_file else (repo or "unknown")

            enclosing = _find_symbol_enclosing(conn, target_repo, file_path, line_no)
            symbol_name = (enclosing["full_symbol"] or enclosing["name"]) if enclosing else (frame.get("function") or None)
            kind, signature = (enclosing.get("kind"), enclosing.get("signature")) if enclosing else (None, None)

            code_snippet = ""
            effective_repo = target_repo if target_repo != "unknown" else None
            for cand_path in OrderedDict.fromkeys([file_path, clean_file_path, *candidate_path_suffixes(clean_file_path)]):
                if not cand_path:
                    continue
                try:
                    read_res = file_reader.read_file(
                        path=cand_path, repo=effective_repo,
                        start_line=max(1, line_no - context_lines), end_line=line_no + context_lines,
                    )
                    code_snippet = (read_res.get("content") or "")[:MAX_SNIPPET_CHARS]
                    if code_snippet:
                        break
                except Exception as e:
                    logger.debug(f"Could not read code snippet for {cand_path}:{line_no}: {e}")

            permalink = None
            if target_repo in git_repos:
                g_info = git_repos[target_repo]
                permalink = format_git_permalink(
                    g_info["url"], g_info["commit_sha"], clean_file_path, line_no, line_no, provider=g_info.get("provider")
                )

            callers, callees = (
                _get_callers_and_callees(
                    conn, target_repo, symbol_name, enclosing_filepath=clean_file_path,
                    enclosing_start_line=enclosing.get("start_line") if enclosing else None,
                    enclosing_end_line=enclosing.get("end_line") if enclosing else None,
                )
                if symbol_name else ([], [])
            )
            resolved.append({
                "repo": target_repo, "file": clean_file_path, "line": line_no,
                "symbol": symbol_name, "kind": kind, "signature": signature,
                "code": code_snippet, "permalink": permalink, "callers": callers, "callees": callees,
            })
    return resolved


def match_routes_and_callers(
    extracted_routes: List[Tuple[Optional[str], str]],
    repo: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Matches extracted route paths to api_routes and external api_client_calls."""
    if not extracted_routes:
        return []
    matched_results, seen = [], set()
    with get_db_connection() as conn:
        all_routes = conn.execute(
            "SELECT id, repo, filepath, http_method, path_pattern, handler_symbol, start_line, end_line FROM api_routes"
            + (" WHERE repo = ?" if repo else ""),
            ([repo] if repo else []),
        ).fetchall()
        all_calls = conn.execute(
            "SELECT id, repo, filepath, http_method, url_pattern, caller_symbol, line_number FROM api_client_calls"
            + (" WHERE repo = ?" if repo else ""),
            ([repo] if repo else []),
        ).fetchall()
        roots = LocalSourceRoots.load(conn)

        for method, path in extracted_routes:
            norm_target = normalize_path_pattern(path)
            for r in all_routes:
                if _is_test_path(r["filepath"]) or (method and r["http_method"] not in ("ALL", method)):
                    continue
                if match_route_and_call(r["path_pattern"], norm_target) or match_route_and_call(norm_target, r["path_pattern"]):
                    route_key = (r["repo"], r["http_method"], r["path_pattern"])
                    if route_key in seen:
                        continue
                    seen.add(route_key)
                    raw_ext_callers = [
                        {"repo": c["repo"], "symbol": c["caller_symbol"], "file": _diag_file(roots, c["filepath"]), "line": c["line_number"]}
                        for c in all_calls
                        if match_route_and_call(r["path_pattern"], c["url_pattern"])
                    ]
                    raw_ext_callers.sort(key=lambda c: (1 if _is_test_path(c["file"]) else 0, c["file"], c["line"]))
                    matched_results.append({
                        "method": r["http_method"],
                        "path": r["path_pattern"],
                        "handler": {
                            "repo": r["repo"], "symbol": r["handler_symbol"],
                            "file": _diag_file(roots, r["filepath"]), "line": r["start_line"],
                        },
                        "external_callers": raw_ext_callers[:10],
                    })
                    if len(matched_results) >= MAX_MATCHED_ROUTES:
                        return matched_results
    return matched_results


def match_symbols_and_exceptions(
    exceptions: List[str],
    quoted_errors: List[str],
    repo: Optional[str] = None,
    candidate_symbols: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Matches extracted exception class names, symbol identifiers, and quoted error identifiers against ast_symbols."""
    matched, seen = [], set()
    extra_syms = candidate_symbols or []
    terms = list(OrderedDict.fromkeys(exceptions + extra_syms + [q for q in quoted_errors if len(q.split()) <= 3]))
    if not terms:
        return matched

    with get_db_connection() as conn:
        roots = LocalSourceRoots.load(conn)
        for term in terms:
            short_term = term.split(".")[-1] if "." in term else term
            sql = (
                "SELECT repo, name, full_symbol, kind, filepath, start_line, end_line FROM ast_symbols "
                "WHERE (LOWER(name) = LOWER(?) OR LOWER(full_symbol) = LOWER(?) OR LOWER(name) = LOWER(?) OR LOWER(full_symbol) = LOWER(?))"
            )
            params: List[Any] = [term, term, short_term, short_term]
            if repo:
                sql += " AND repo = ?"
                params.append(repo)
            rows = conn.execute(sql + " LIMIT 10", params).fetchall()
            rows_sorted = sorted(
                rows,
                key=lambda r: (
                    1 if _is_test_path(r["filepath"]) else 0,
                    0 if (r["full_symbol"] == term or r["name"] == term) else 1,
                ),
            )
            for r in rows_sorted[:5]:
                clean_fp = _diag_file(roots, r["filepath"])
                if _is_test_path(clean_fp):
                    continue
                key = (r["repo"], r["name"], clean_fp, r["start_line"])
                if key not in seen:
                    seen.add(key)
                    matched.append({
                        "repo": r["repo"], "symbol": r["full_symbol"] or r["name"],
                        "kind": r["kind"], "file": clean_fp, "lines": [r["start_line"], r["end_line"]],
                    })
                    if len(matched) >= MAX_MATCHED_SYMBOLS:
                        return matched
    return matched


def _build_candidate(conn, git_repos, item: Dict[str, Any], detail: bool = True) -> Dict[str, Any]:
    """Adds a permalink and 1-hop callers/callees to a candidate; without `detail`, keeps only the location and score."""
    if not detail:
        return {k: item.get(k) for k in ("source", "depth", "score", "repo", "file", "lines", "symbol", "kind")}
    target_repo, file_path, sym = item["repo"], item["file"], item["symbol"]
    start_l, end_l = item["lines"]
    permalink = item.pop("permalink", None)
    permalink = permalink.replace("\\", "/") if permalink else permalink
    if not permalink and target_repo in git_repos:
        g_info = git_repos[target_repo]
        permalink = format_git_permalink(
            g_info["url"], g_info["commit_sha"], file_path, start_l, end_l, provider=g_info.get("provider")
        )
    callers, callees = [], []
    if sym:
        c_list, ce_list = _get_callers_and_callees(
            conn, target_repo, sym, enclosing_filepath=file_path, enclosing_start_line=start_l, enclosing_end_line=end_l
        )
        callers = [c["symbol"] for c in c_list if c.get("symbol")]
        callees = [ce["symbol"] for ce in ce_list if ce.get("symbol")]
    return {**item, "permalink": permalink, "callers": callers, "callees": callees}


def _read_symbol_code(raw_path: str, repo: str, start_l: int, end_l: int) -> str:
    try:
        res = get_file_reader_service().read_file(path=raw_path, repo=repo, start_line=start_l, end_line=end_l)
        return (res.get("content") or "")[:MAX_CANDIDATE_CHARS]
    except Exception as e:
        logger.debug(f"Could not read route-path candidate code for {raw_path}:{start_l}: {e}")
        return ""


def find_semantic_candidates(
    issue_text: str, repo: Optional[str] = None, limit: int = 5,
    signals: Optional[Dict[str, Any]] = None, frames: Optional[List[Dict[str, Any]]] = None,
    matched_routes: Optional[List[Dict[str, Any]]] = None, detail: bool = True,
    route_path: bool = True, has_resolved_identifiers: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """Returns ranked code candidates: the matched route's call path first (unless `route_path` is False), then filtered search hits."""
    candidates: List[Dict[str, Any]] = []
    if not issue_text or not issue_text.strip():
        return candidates

    with get_db_connection() as conn:
        git_repos = {r["name"]: dict(r) for r in conn.execute("SELECT name, url, commit_sha, provider FROM git_repositories").fetchall()}
        roots = LocalSourceRoots.load(conn)
        route_syms = collect_route_path_symbols(conn, matched_routes or [], repo=repo, limit=limit)
        route_languages = {lang for s in route_syms if (lang := language_family(s.get("language"), s["filepath"]))}
        route_syms = route_syms if route_path else []
        seen = set()
        for s in route_syms:
            file_path = _diag_file(roots, s["filepath"])
            sym = s["full_symbol"] or s["name"]
            seen.add((s["repo"], file_path, sym))
            candidates.append(_build_candidate(conn, git_repos, {
                "score": None, "source": s["source"], "depth": s["depth"], "repo": s["repo"], "file": file_path,
                "lines": [s["start_line"], s["end_line"]], "symbol": sym, "kind": s["kind"], "signature": s["signature"],
                "content": _read_symbol_code(s["filepath"], s["repo"], s["start_line"], s["end_line"]) if detail else None,
            }, detail))

        remaining = limit - len(candidates)
        hits = []
        if remaining > 0:
            query_str = build_diagnostic_semantic_query(issue_text, signals, frames, has_resolved_identifiers)
            try:
                hits = execute_hybrid_search(query_text=query_str, doc_type="code", repo=repo, **diagnostic_search_kwargs(signals, frames, limit, has_resolved_identifiers))
            except Exception as e:
                logger.warning(f"Hybrid search failed in diagnostics: {e}")
        for h in hits:
            if len(candidates) >= limit:
                break
            p = h.payload
            if not keep_semantic_hit(p, repo, route_languages, query_text=issue_text):
                continue
            file_path = _diag_file(roots, p.get("rel_path") or p.get("path") or "")
            sym = p.get("full_symbol") or p.get("symbol")
            target_repo = p.get("repo") or repo or "unknown"
            if (target_repo, file_path, sym) in seen:
                continue
            score_val = float(h.score) if isinstance(getattr(h, "score", None), (int, float)) else 0.0
            if has_resolved_identifiers is False and score_val < PLAIN_LANGUAGE_MIN_SCORE:
                continue
            candidates.append(_build_candidate(conn, git_repos, {
                "score": round(score_val, 4), "source": "semantic", "depth": None, "repo": target_repo,
                "file": file_path, "lines": [p.get("start_line", 1), p.get("end_line", 1)], "symbol": sym,
                "kind": p.get("kind"), "signature": p.get("signature"),
                "content": (p.get("content") or "")[:MAX_CANDIDATE_CHARS],
                "permalink": p.get("permalink_url") or p.get("github_url"),
            }, detail))
    return candidates


def diagnose_issue(
    issue_text: str, repo: Optional[str] = None, context_lines: int = 5, limit: int = 5, detail: bool = False,
    debug: bool = False,
) -> Dict[str, Any]:
    """Main triage coordinator for stack trace, log, and bug triage across Python, C#, TS/JS, COBOL, Java, Go, Rust."""
    clamped_context = max(1, min(15, int(context_lines)))
    clamped_limit = max(1, min(20, int(limit)))

    safe_text = issue_text or ""
    parsed_frames = parse_stack_frames(safe_text)
    signals = extract_diagnostic_signals(safe_text)
    frame_symbols = [v for f in parsed_frames for v in (f.get("function"), f.get("program")) if v]
    merged_candidate_symbols = list(OrderedDict.fromkeys(signals.get("symbols", []) + frame_symbols))

    matched_routes = match_routes_and_callers(signals["routes"], repo=repo)
    frames = resolve_stack_frames(parsed_frames, repo=repo, context_lines=clamped_context)
    symbols = match_symbols_and_exceptions(signals["exceptions"], signals["quoted_errors"], repo, merged_candidate_symbols)
    with get_db_connection() as conn:
        terms = extract_error_terms(safe_text, signals)
        chain = build_call_chain(conn, terms, matched_routes, frames, symbols, repo, detail)
        working = compare_working_path(conn, safe_text, terms, chain, matched_routes, repo)
    has_resolved = bool(frames or matched_routes or symbols or signals.get("exceptions"))
    expanded_queries, expanded_areas, expanded_source, expanded_debug = None, None, None, None
    if not has_resolved and not chain["steps"] and safe_text.strip():
        expanded_queries, expanded_areas, sem_cands, expanded_source, expanded_debug = run_plain_language_diagnosis(
            safe_text, repo, clamped_limit, detail,
            search_fn=execute_hybrid_search, build_candidate_fn=_build_candidate,
            diag_file_fn=_diag_file, max_candidate_chars=MAX_CANDIDATE_CHARS,
        )
    else:
        sem_cands = find_semantic_candidates(
            issue_text=safe_text, repo=repo, limit=clamped_limit, signals=signals, frames=parsed_frames,
            matched_routes=matched_routes, detail=detail, route_path=not chain["steps"], has_resolved_identifiers=has_resolved,
        )
    out: Dict[str, Any] = {
        "call_chain": chain, "working_path_comparison": working, "resolved_frames": frames,
        "matched_routes": matched_routes, "matched_symbols": symbols, "semantic_candidates": sem_cands,
    }
    if expanded_queries is not None:
        out["expansion"], out["queries"], out["areas"] = expanded_source, expanded_queries, expanded_areas or []
        if debug:
            out["query_debug"] = expanded_debug or []
    if not has_resolved and not sem_cands:
        out["hint"] = "No stack frames, routes, symbols, or high-confidence semantic code matches were found. Use search(query=..., scope='code', expand=True) with key domain concepts or grep_code for UI strings."
    return out


__all__ = [
    "RE_PYTHON_FRAME", "RE_CSHARP_FRAME", "RE_JAVA_FRAME", "RE_NODE_AT_FRAME", "RE_COBOL_PARAGRAPH_FRAME",
    "RE_COBOL_ABEND_FRAME", "RE_COBOL_DIAG_FRAME", "RE_GENERIC_FRAME", "RE_QUOTED_ERROR", "RE_EXCEPTION_NAME",
    "RE_SYMBOL_CANDIDATE", "RE_HTTP_ROUTE", "_STOP_IDENTIFIERS", "normalize_stack_path", "_clean_diag_path", "_is_test_path",
    "parse_stack_frames", "extract_diagnostic_signals", "resolve_stack_frames", "match_routes_and_callers",
    "match_symbols_and_exceptions", "find_semantic_candidates", "diagnose_issue",
]
