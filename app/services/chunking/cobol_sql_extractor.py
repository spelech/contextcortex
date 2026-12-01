import re
from typing import Any, Dict, List, Optional, Set, Tuple

_EXEC_SQL_BLOCK_RE = re.compile(r"\bEXEC\s+SQL\b([\s\S]*?)\bEND-EXEC\b", re.I)
_SQL_DECLARE_TABLE_RE = re.compile(
    r"^\s*DECLARE\s+([A-Za-z@#$_][A-Za-z0-9@#$_]*(?:\.[A-Za-z@#$_][A-Za-z0-9@#$_]*)?)\s+TABLE\b",
    re.I,
)
_SQL_TABLE_IDENT_PAT = r"(?::?[A-Za-z@#$_][A-Za-z0-9@#$_]*(?:\.[A-Za-z@#$_][A-Za-z0-9@#$_]*)?)"
_SQL_INSERT_RE = re.compile(rf"\bINSERT\s+INTO\s+({_SQL_TABLE_IDENT_PAT})", re.I)
_SQL_UPDATE_RE = re.compile(rf"\bUPDATE\s+({_SQL_TABLE_IDENT_PAT})", re.I)
_SQL_DELETE_RE = re.compile(rf"\bDELETE\s+FROM\s+({_SQL_TABLE_IDENT_PAT})", re.I)
_SQL_MERGE_RE = re.compile(rf"\bMERGE\s+INTO\s+({_SQL_TABLE_IDENT_PAT})", re.I)
_SQL_MERGE_USING_RE = re.compile(rf"\bUSING\s+({_SQL_TABLE_IDENT_PAT})(?!\s*\()", re.I)
_SQL_JOIN_RE = re.compile(rf"\bJOIN\s+({_SQL_TABLE_IDENT_PAT})", re.I)
_SQL_FROM_RE = re.compile(r"\bFROM\b", re.I)
_SQL_FROM_STOP_WORDS = frozenset({
    "WHERE", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "OUTER", "NATURAL",
    "ON", "USING", "GROUP", "ORDER", "HAVING", "UNION", "EXCEPT", "INTERSECT",
    "FETCH", "FOR", "WITH", "OPTIMIZE", "INTO", "SET", "VALUES", "SELECT",
    "LIMIT", "OFFSET", "END-EXEC",
})
_SQL_NON_TABLE_WORDS = frozenset({
    "SELECT", "WHERE", "SET", "VALUES", "INTO", "TABLE", "CURSOR", "FINAL",
    "OLD", "NEW", "ONLY", "LATERAL", "UNNEST", "XMLTABLE", "JSON_TABLE",
    "CURRENT", "SQLCA", "SQLDA", "NULL", "DEFAULT",
})
SQL_IGNORED_INCLUDES = frozenset({"SQLCA", "SQLDA"})


def _clean_sql_table_name(raw: str) -> Optional[str]:
    tok = (raw or "").strip().strip(".,;()\"'")
    if not tok or tok.startswith(":"):
        return None
    up = tok.upper()
    leaf = up.split(".")[-1]
    if leaf in _SQL_NON_TABLE_WORDS or leaf.isdigit():
        return None
    return up


def extract_sql_table_accesses(sql_body: str) -> List[Tuple[str, str]]:
    """Parses an EXEC SQL body and returns deduplicated (table_name, 'READS'|'WRITES') pairs."""
    if not sql_body or not sql_body.strip():
        return []
    cleaned = re.sub(r"--[^\r\n]*", " ", sql_body)
    cleaned = re.sub(r"'(?:''|[^'])*'", " '' ", cleaned)
    upper = cleaned.strip().upper()

    if re.match(
        r"^(?:INCLUDE|BEGIN\s+DECLARE|END\s+DECLARE|WHENEVER|COMMIT|ROLLBACK|OPEN|CLOSE|FETCH|FREE|HOLD|DESCRIBE|PREPARE|EXECUTE\s+IMMEDIATE)\b",
        upper,
    ):
        return []
    if _SQL_DECLARE_TABLE_RE.match(upper):
        return []

    accesses: List[Tuple[str, str]] = []
    delete_from_positions: Set[int] = set()

    for m in _SQL_DELETE_RE.finditer(cleaned):
        tbl = _clean_sql_table_name(m.group(1))
        if tbl:
            accesses.append((tbl, "WRITES"))
        from_idx = m.group(0).upper().find("FROM")
        if from_idx >= 0:
            delete_from_positions.add(m.start() + from_idx)

    for rx in (_SQL_INSERT_RE, _SQL_UPDATE_RE, _SQL_MERGE_RE):
        for m in rx.finditer(cleaned):
            tbl = _clean_sql_table_name(m.group(1))
            if tbl:
                accesses.append((tbl, "WRITES"))

    if re.search(r"\bMERGE\s+INTO\b", upper):
        for m in _SQL_MERGE_USING_RE.finditer(cleaned):
            tbl = _clean_sql_table_name(m.group(1))
            if tbl:
                accesses.append((tbl, "READS"))

    for m in _SQL_JOIN_RE.finditer(cleaned):
        tbl = _clean_sql_table_name(m.group(1))
        if tbl:
            accesses.append((tbl, "READS"))

    for m in _SQL_FROM_RE.finditer(cleaned):
        if m.start() in delete_from_positions:
            continue
        before = cleaned[max(0, m.start() - 40):m.start()].upper()
        if re.search(r"\b(?:EXTRACT|SUBSTRING|TRIM)\s*\([^)]*$", before):
            continue
        rest = cleaned[m.end():]
        depth, pos, n, expect_table = 0, 0, len(rest), True
        while pos < n:
            while pos < n and rest[pos].isspace():
                pos += 1
            if pos >= n:
                break
            ch = rest[pos]
            if ch == "(":
                depth += 1
                expect_table = False
                pos += 1
                continue
            if ch == ")":
                if depth == 0:
                    break
                depth -= 1
                pos += 1
                continue
            if ch == ";":
                break
            if depth > 0:
                pos += 1
                continue
            if ch == ",":
                expect_table = True
                pos += 1
                continue
            m_tok = re.match(r"(:?[A-Za-z@#$_][A-Za-z0-9@#$_-]*(?:\.[A-Za-z@#$_][A-Za-z0-9@#$_-]*)?)", rest[pos:])
            if not m_tok:
                pos += 1
                continue
            tok = m_tok.group(1)
            pos += len(tok)
            if tok.upper() in _SQL_FROM_STOP_WORDS:
                break
            if expect_table:
                tbl = _clean_sql_table_name(tok)
                if tbl:
                    accesses.append((tbl, "READS"))
                expect_table = False

    seen: Set[Tuple[str, str]] = set()
    return [item for item in accesses if not (item in seen or seen.add(item))]


def extract_sql_declared_tables(statements: List[Tuple[int, int, str]], lines: List[str]) -> List[Dict[str, Any]]:
    """Extracts DCLGEN / DDL `EXEC SQL DECLARE <table> TABLE` definitions."""
    tables: List[Dict[str, Any]] = []
    for stmt_start, stmt_end, stmt_text in statements:
        for m_sql in _EXEC_SQL_BLOCK_RE.finditer(stmt_text):
            m_decl = _SQL_DECLARE_TABLE_RE.match(m_sql.group(1))
            if m_decl:
                full_tbl = m_decl.group(1).strip().upper()
                tables.append({
                    "name": full_tbl.split(".")[-1],
                    "full_symbol": full_tbl,
                    "kind": "table_definition",
                    "start_line": stmt_start,
                    "end_line": max(stmt_start, stmt_end),
                    "signature": lines[stmt_start - 1].strip()[:120],
                })
    return tables


def iter_exec_sql_table_accesses(stmt_text: str) -> List[Tuple[str, str]]:
    """Extracts all (table_name, 'READS'|'WRITES') accesses from any EXEC SQL blocks in a statement."""
    out: List[Tuple[str, str]] = []
    for m_sql in _EXEC_SQL_BLOCK_RE.finditer(stmt_text):
        out.extend(extract_sql_table_accesses(m_sql.group(1)))
    return out
