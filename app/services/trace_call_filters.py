"""
Rules that keep trace_path trees on the production code of a repository.

- A private member is reachable only from its own class (or a class nested in it). A bare call such as
  `group.Count()` (LINQ) must not resolve to `private static int Count(...)` of an unrelated class.
- A call that does not resolve to an indexed symbol (a library call such as `string.IsNullOrEmpty`, or a call
  whose only candidates are test doubles) is not a tree node: trace_path lists its name in a compact
  `unresolved` list on the calling node.
- COBOL CALL targets are other programs (often in other libraries), not library noise, so they stay tree nodes.
"""

import re
from typing import Dict, Optional

from app.services.chunking.tree_sitter_loader import is_cobol_file as _shared_is_cobol_file

_ATTRIBUTES = re.compile(r"\[[^\]]*\]")


def is_private_member(signature: Optional[str]) -> bool:
    """True for `private ...(` declarations (`private protected` is visible to derived classes, so it is not private here)."""
    head = _ATTRIBUTES.sub(" ", (signature or "").split("(", 1)[0])
    words = set(head.split())
    return "private" in words and "protected" not in words


def _owner(full_symbol: str) -> str:
    return full_symbol.rsplit(".", 1)[0] if "." in full_symbol else ""


def member_visible_from(candidate: dict, caller_sym: str) -> bool:
    """False when `candidate` is a private member of a class other than the caller's class (or a class that encloses it)."""
    if not is_private_member(candidate.get("signature")):
        return True
    cand_owner, caller_owner = _owner(candidate.get("full_symbol") or ""), _owner(caller_sym or "")
    if not cand_owner or not caller_owner:
        return True
    # Same class (with or without a namespace prefix), or a class nested in the candidate's class.
    return f".{cand_owner.split('.')[-1]}." in f".{caller_owner}."


def is_cobol_file(
    rel_path: Optional[str],
    language: Optional[str] = None,
    content: Optional[str] = None,
    language_overrides: Optional[Dict[str, str]] = None,
) -> bool:
    return _shared_is_cobol_file(
        rel_path,
        language=language,
        content=content,
        language_overrides=language_overrides,
    )


def _sig_mentions_type(sig_blob: str, type_name: str) -> bool:
    if not sig_blob or not type_name:
        return False
    short = type_name.split(".")[-1]
    return bool(re.search(rf"\b{re.escape(short)}\b", sig_blob))


def classify_caller_match(
    r_target: str,
    caller_sym: str,
    curr_sym: str,
    curr_ifaces: set,
    candidates: list,
    resolved: str,
    class_signatures: dict,
) -> Optional[str]:
    """Classifies a caller relationship for a qualified target as 'resolved', 'name_only', or None (skip).

    - Qualified calls matching `curr_sym` or one of its interfaces -> 'resolved'.
    - Calls from the target's own class, unique method names, DI-resolved calls, or callers whose
      class signatures reference the target class/interface -> 'resolved'.
    - Bare method calls that resolved to a different concrete class -> None (filtered out).
    - Undecidable bare method calls when multiple classes define that method -> 'name_only'.
    """
    if "." not in curr_sym or not r_target:
        return "resolved"
    if "." in r_target:
        if r_target == curr_sym or r_target.endswith(f".{curr_sym}") or curr_sym.endswith(f".{r_target}"):
            return "resolved"
        if r_target.rsplit(".", 1)[0].split(".")[-1] in curr_ifaces:
            return "resolved"
        return None
    curr_cls = curr_sym.rsplit(".", 1)[0]
    caller_cls = caller_sym.rsplit(".", 1)[0] if "." in caller_sym else caller_sym
    if caller_cls == curr_cls or caller_cls.endswith(f".{curr_cls}"):
        return "resolved"
    if len(candidates) < 2:
        return "resolved"
    if resolved == curr_sym or resolved.endswith(f".{curr_sym}"):
        return "resolved"
    if resolved != r_target:
        return None
    sig_blob = class_signatures.get(caller_cls.split(".")[-1], "")
    if _sig_mentions_type(sig_blob, curr_cls) or any(_sig_mentions_type(sig_blob, iface) for iface in curr_ifaces):
        return "resolved"
    return "name_only"


def load_indexed_file_languages(conn, bfs_clause: str, bfs_args: tuple, rel_path_fn) -> Dict[str, str]:
    """Loads `{relative_path: language}` from `indexed_files` for extensionless COBOL/JCL detection."""
    out: Dict[str, str] = {}
    try:
        for fr in conn.execute("SELECT filepath, language FROM indexed_files" + bfs_clause, bfs_args).fetchall():
            if fr["filepath"] and fr["language"]:
                out[rel_path_fn(fr["filepath"])] = str(fr["language"]).strip().lower()
    except Exception:
        pass
    return out


def find_relationship_fallback_target(conn, target_sym: str, repo_sql: str, repo_arg: list):
    """Finds a matching relationship target when no symbol exists (exact, case-insensitive, or schema-stripped suffix)."""
    rel_hit = conn.execute(
        "SELECT source_symbol, target_symbol FROM ast_relationships WHERE (source_symbol = ? OR target_symbol = ?)"
        + repo_sql + " LIMIT 1", [target_sym, target_sym] + repo_arg,
    ).fetchone()
    if rel_hit:
        return target_sym, rel_hit
    rel_hit = conn.execute(
        "SELECT source_symbol, target_symbol FROM ast_relationships "
        "WHERE (LOWER(source_symbol) = LOWER(?) OR LOWER(target_symbol) = LOWER(?))" + repo_sql + " LIMIT 1",
        [target_sym, target_sym] + repo_arg,
    ).fetchone()
    if rel_hit:
        matched = rel_hit["source_symbol"] if (rel_hit["source_symbol"] or "").upper() == target_sym.upper() else rel_hit["target_symbol"]
        return matched, rel_hit
    if "." not in target_sym:
        rel_hit = conn.execute(
            "SELECT source_symbol, target_symbol FROM ast_relationships WHERE LOWER(target_symbol) LIKE LOWER(?)"
            + repo_sql + " LIMIT 1", [f"%.{target_sym}"] + repo_arg,
        ).fetchone()
        if rel_hit and rel_hit["target_symbol"]:
            suffix_part = rel_hit["target_symbol"].split(".")[-1]
            if suffix_part.upper() == target_sym.upper():
                return suffix_part, rel_hit
    return target_sym, None
