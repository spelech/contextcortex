"""Route-path candidates and relevance filters for `diagnose_issue` semantic candidates.

When an HTTP route in the issue text matches an indexed route, the route handler and the
methods it calls (the call path below the handler) are the most likely places for the fault.
These candidates come before free-text semantic hits.
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Set

from app.services.diagnostic_error_terms import is_data_value_token
from app.services.graph_traversal import trace_symbol_path
from app.services.search_ranking import (
    PLAIN_LANGUAGE_DIAGNOSTIC_DENSE_WEIGHT,
    hybrid_candidate_limit,
    is_low_signal_diagnostic_hit,
)
from app.services.stack_trace_parser import _is_test_path, build_semantic_query

logger = logging.getLogger("contextcortex.diagnostics")

ROUTE_CALLEE_DEPTH = 3
MAX_ROUTE_TRACE_NODES = 40

_LANGUAGE_ALIASES = {
    "c_sharp": "csharp", "cs": "csharp", "c#": "csharp",
    "py": "python",
    "ts": "typescript", "tsx": "typescript",
    "js": "javascript", "jsx": "javascript", "mjs": "javascript", "cjs": "javascript",
    "cbl": "cobol", "cob": "cobol", "cpy": "cobol",
    "jcl": "jcl", "proc": "jcl",
    "golang": "go", "rs": "rust",
    "cpp": "cpp", "cc": "cpp", "cxx": "cpp", "hpp": "cpp", "h": "cpp", "c": "cpp",
}
_CODE_EXTENSIONS = {"cs", "py", "ts", "tsx", "js", "jsx", "mjs", "cjs", "cbl", "cob", "cpy", "jcl", "proc", "go", "rs",
                    "java", "cpp", "cc", "cxx", "hpp", "h", "c"}


def language_family(language: Optional[str], path: Optional[str] = None) -> Optional[str]:
    """Returns a normalized language name from a language tag, or from the file extension."""
    lang = (language or "").strip().lower()
    if lang and lang not in ("text", "unknown"):
        return _LANGUAGE_ALIASES.get(lang, lang)
    ext = os.path.splitext((path or "").lower())[1].lstrip(".")
    if ext in _CODE_EXTENSIONS:
        return _LANGUAGE_ALIASES.get(ext, ext)
    return None


def _walk_callees(nodes: List[Dict[str, Any]], depth: int, out: List[Dict[str, Any]]) -> None:
    """Flattens a trace_path callees tree in breadth-first order (nearest callees first)."""
    level = [(n, depth) for n in nodes]
    while level:
        nxt = []
        for node, d in level:
            out.append({"symbol": node.get("symbol"), "repo": node.get("repo"), "depth": d})
            nxt.extend((child, d + 1) for child in node.get("callees") or [])
        level = nxt


def _find_definition(conn, symbol: str, repo: Optional[str]) -> Optional[Dict[str, Any]]:
    """Finds the indexed definition of a symbol in the given repo (production code only)."""
    if not symbol:
        return None
    sql = (
        "SELECT repo, filepath, name, full_symbol, kind, start_line, end_line, signature, language "
        "FROM ast_symbols WHERE (full_symbol = ?"
    )
    params: List[Any] = [symbol]
    if "." not in symbol:
        sql += " OR name = ?"
        params.append(symbol)
    sql += ")"
    if repo:
        sql += " AND repo = ?"
        params.append(repo)
    rows = [dict(r) for r in conn.execute(sql + " LIMIT 10", params).fetchall()]
    rows = [r for r in rows if not _is_test_path(r["filepath"])]
    if not rows:
        return None
    rows.sort(key=lambda r: (0 if r["full_symbol"] == symbol else 1, int(r["end_line"]) - int(r["start_line"])))
    return rows[0]


def collect_route_path_symbols(
    conn,
    matched_routes: List[Dict[str, Any]],
    repo: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Returns indexed definitions for matched route handlers and their callees, nearest first.

    Each item is an ast_symbols row with `source` ("route_handler" or "route_callee") and `depth`
    (0 for the handler). Calls that do not resolve to an indexed definition (framework or library
    calls) are skipped.
    """
    results: List[Dict[str, Any]] = []
    seen: Set[tuple] = set()

    def _add(defn: Optional[Dict[str, Any]], source: str, depth: int) -> None:
        if not defn or len(results) >= limit:
            return
        key = (defn["repo"], defn["full_symbol"] or defn["name"], defn["filepath"], defn["start_line"])
        if key in seen:
            return
        seen.add(key)
        results.append({**defn, "source": source, "depth": depth})

    handlers = []
    for route in matched_routes or []:
        handler = route.get("handler") or {}
        h_repo, h_sym = handler.get("repo"), handler.get("symbol")
        if not h_sym or (repo and h_repo != repo):
            continue
        defn = _find_definition(conn, h_sym, h_repo)
        _add(defn, "route_handler", 0)
        handlers.append((h_sym, h_repo, defn))

    for h_sym, h_repo, defn in handlers:
        if len(results) >= limit:
            break
        trace_sym = (defn["full_symbol"] or defn["name"]) if defn else h_sym
        try:
            trace = json.loads(trace_symbol_path(
                symbol=trace_sym, repo=h_repo, direction="callees",
                depth=ROUTE_CALLEE_DEPTH, limit=MAX_ROUTE_TRACE_NODES,
            ))
        except Exception as e:
            logger.debug(f"Could not trace callees of route handler {trace_sym}: {e}")
            continue
        flat: List[Dict[str, Any]] = []
        _walk_callees(trace.get("callees") or [], 1, flat)
        for node in flat:
            node_repo = node.get("repo") or h_repo
            if repo and node_repo != repo:
                continue
            _add(_find_definition(conn, node.get("symbol") or "", node_repo), "route_callee", node["depth"])
    return results


_MD_SYNTAX_RE = re.compile(r"(?:^|\s)[#>*`-]+(?=\s)|[*_`~]+")
_URL_RE = re.compile(r"https?://\S+")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-/]*")
PLAIN_LANGUAGE_MIN_SCORE = 0.20
# In hybrid mode with dense_weight=0.80, Track B lexical-only hits max at 0.09 and Track A solo hits max at 0.17;
# a 0.20 floor drops 100% of lexical/Track-A hits (#237). Keep 0.05 to filter near-zero noise while retaining real hits.
PLAIN_LANGUAGE_HYBRID_MIN_SCORE = 0.05

_REPORT_FILLER = frozenset({
    "already", "actually", "back", "checked", "checking", "customer", "customers", "doing", "done", "down",
    "even", "happened", "happening", "happens", "however", "instead", "issue", "just", "looks", "problem",
    "really", "report", "reported", "reports", "seems", "still", "tried", "trying", "user", "users",
})


def clean_plain_language_query(issue_text: str) -> str:
    """Strips Markdown, URLs, data values (part numbers/IDs), and report filler to focus dense search on domain phrases."""
    text = _URL_RE.sub(" ", issue_text or "")
    text = _MD_SYNTAX_RE.sub(" ", text)
    kept: List[str] = []
    for raw in text.split():
        core = raw.strip(".,;:!?()[]{}\"'")
        if not core or is_data_value_token(core):
            continue
        if core.lower() in _REPORT_FILLER:
            continue
        kept.append(core)
    cleaned = " ".join(kept).strip()
    return (cleaned or (issue_text or "").strip())[:2000]


def build_diagnostic_semantic_query(
    issue_text: str,
    signals: Optional[Dict[str, Any]],
    frames: Optional[List[Dict[str, Any]]],
    has_resolved_identifiers: Optional[bool] = None,
) -> str:
    """Uses the clean full issue text for plain-language reports, and symbol-focused query when identifiers resolved."""
    sig = signals or {}
    has_identifiers = (
        bool(has_resolved_identifiers)
        if has_resolved_identifiers is not None
        else bool(sig.get("symbols") or sig.get("exceptions") or sig.get("routes") or frames)
    )
    if not has_identifiers:
        return clean_plain_language_query(issue_text)
    if sig or frames:
        return build_semantic_query(issue_text, sig, frames or [])
    return (issue_text or "")[:2000]


def diagnostic_search_kwargs(
    signals: Optional[Dict[str, Any]],
    frames: Optional[List[Dict[str, Any]]],
    limit: int,
    has_resolved_identifiers: Optional[bool] = None,
) -> Dict[str, Any]:
    """Returns expanded candidate pool limit and semantic mode for plain-language bug reports."""
    sig = signals or {}
    if has_resolved_identifiers is not None:
        has_identifiers = bool(has_resolved_identifiers)
    else:
        has_identifiers = bool(sig.get("symbols") or sig.get("exceptions") or sig.get("routes") or frames)
    kwargs: Dict[str, Any] = {"limit": hybrid_candidate_limit(limit)}
    if not has_identifiers:
        kwargs["dense_weight"] = PLAIN_LANGUAGE_DIAGNOSTIC_DENSE_WEIGHT
        kwargs["search_mode"] = "semantic"
    return kwargs


def keep_semantic_hit(
    payload: Dict[str, Any],
    repo: Optional[str],
    route_languages: Set[str],
    query_text: str = "",
) -> bool:
    """Drops semantic hits from other repos, test/fixture/CSS/minified/summary noise, and other route languages."""
    hit_repo = payload.get("repo")
    if repo and hit_repo and hit_repo != repo:
        return False
    hit_path = payload.get("rel_path") or payload.get("path") or ""
    if hit_path and _is_test_path(hit_path):
        return False
    if is_low_signal_diagnostic_hit(payload, query_text=query_text):
        return False
    if route_languages:
        hit_lang = language_family(payload.get("language"), hit_path)
        if hit_lang and hit_lang not in route_languages:
            return False
    return True


def run_plain_language_diagnosis(
    issue_text: str,
    repo: Optional[str],
    limit: int,
    detail: bool,
    *,
    search_fn,
    build_candidate_fn,
    diag_file_fn,
    max_candidate_chars: int = 3000,
):
    """Expands a plain-language report into concept queries and builds diversified candidates + areas."""
    from app.services.database import get_db_connection
    from app.services.expanded_search import area_key_for_path, run_expanded_code_search
    from app.services.source_paths import LocalSourceRoots

    expanded = run_expanded_code_search(
        report_text=issue_text,
        search_fn=search_fn,
        repo=repo,
        doc_type="code",
        limit=limit,
        per_query_limit=hybrid_candidate_limit(limit),
        dense_weight=PLAIN_LANGUAGE_DIAGNOSTIC_DENSE_WEIGHT,
        search_mode="hybrid",
        filter_fn=lambda p: keep_semantic_hit(p, repo, set(), query_text=issue_text),
        min_raw_score=PLAIN_LANGUAGE_HYBRID_MIN_SCORE,
    )
    sem_cands: List[Dict[str, Any]] = []
    with get_db_connection() as conn:
        git_repos = {
            r["name"]: dict(r)
            for r in conn.execute("SELECT name, url, commit_sha, provider FROM git_repositories").fetchall()
        }
        roots = LocalSourceRoots.load(conn)
        for h in expanded.hits[:limit]:
            p = h.payload or {}
            fp = diag_file_fn(roots, p.get("rel_path") or p.get("path") or "")
            sem_cands.append(build_candidate_fn(conn, git_repos, {
                "score": round(float(h.score or 0.0), 4), "source": "semantic", "depth": None,
                "repo": p.get("repo") or repo or "unknown", "file": fp,
                "lines": [p.get("start_line", 1), p.get("end_line", 1)],
                "symbol": p.get("full_symbol") or p.get("symbol"), "kind": p.get("kind"),
                "signature": p.get("signature"), "content": (p.get("content") or "")[:max_candidate_chars],
                "permalink": p.get("permalink_url") or p.get("github_url"),
            }, detail))
        areas = [
            {**a, "file": (clean_fp := diag_file_fn(roots, a["file"])), "area": area_key_for_path(clean_fp)}
            for a in expanded.areas
        ]
    return expanded.queries, areas, sem_cands, expanded.expansion, expanded.query_debug
