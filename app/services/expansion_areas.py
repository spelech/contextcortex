"""Area diversification, evidence extraction, and per-query slot preservation for expanded search (#219, #223, #232)."""

from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from app.services.diagnostic_error_terms import _STOP_WORDS, identifier_parts
from app.services.vector_store.base import VectorSearchResult

_MAX_EVIDENCE_CHARS = 160

_EVIDENCE_STOP_WORDS = _STOP_WORDS | frozenset({
    "all", "and", "any", "are", "bug", "but", "can", "did", "does", "for", "get", "has", "had",
    "how", "its", "not", "now", "off", "one", "our", "out", "per", "see", "set", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "those", "two", "via", "was",
    "were", "what", "who", "why", "yes", "yet", "you", "your",
})
_BOILERPLATE_PREFIXES = ("using ", "import ", "from ", "package ", "namespace ", "#include", "export {")
_DECL_PREFIXES = (
    "public class ", "private class ", "internal class ", "protected class ", "class ",
    "public interface ", "interface ", "public struct ", "struct ", "def ", "async def ",
    "function ", "export function ", "export class ", "export const ",
)
_LOGIC_MARKERS = (
    "if ", "if(", "else", "return ", "where", "remove", "exclude", "filter", "contains",
    "==", "!=", "&&", "||", "=>", "throw ", "raise ", "switch", "case ",
)


def _norm_rel_path(payload: Dict[str, Any]) -> str:
    raw = str(payload.get("rel_path") or payload.get("path") or payload.get("filepath") or "").replace("\\", "/")
    return (raw.split("://", 1)[1] if "://" in raw else raw).lstrip("/")


def area_key_for_path(rel_path: str) -> str:
    norm = (rel_path or "").replace("\\", "/").lstrip("/")
    if "://" in norm:
        norm = norm.split("://", 1)[1].lstrip("/")
    parts = [p for p in norm.split("/") if p]
    return "(root)" if len(parts) <= 1 else "/".join(parts[:-1])


def extract_evidence_line(content: str, matched_queries: Sequence[str]) -> str:
    """Selects one concise, high-signal executable code line from a chunk as evidence for an area."""
    if not content:
        return ""
    q_terms = {tok for q in matched_queries for tok in identifier_parts(q) if len(tok) >= 3 and tok not in _EVIDENCE_STOP_WORDS}
    best_line, best_score, first_non_empty = "", -999, ""
    for raw_line in content.splitlines():
        line = " ".join(raw_line.strip().split())
        if not line:
            continue
        if not first_non_empty:
            first_non_empty = line
        if line in ("{", "}", ");", "};", "]", "),") or line.startswith(("//", "/*", "*", "*/")):
            continue
        low = line.lower()
        if low.startswith(_BOILERPLATE_PREFIXES):
            continue
        parts = set(identifier_parts(line))
        overlap = sum(1 for t in q_terms if t in parts or (len(t) >= 5 and t in low))
        is_decl = low.startswith(_DECL_PREFIXES)
        has_logic = any(m in low for m in _LOGIC_MARKERS)
        score = (overlap * 3) + (4 if has_logic else 0) - (8 if is_decl and not has_logic else 0)
        if score > best_score:
            best_score, best_line = score, line
    chosen = best_line or first_non_empty
    return (chosen[: _MAX_EVIDENCE_CHARS - 3].rstrip() + "...") if len(chosen) > _MAX_EVIDENCE_CHARS else chosen


def _diversify_by_area(items: List[Any], area_fn: Callable[[Any], str], limit: int, max_per_area: int = 2) -> List[Any]:
    safe_limit, cap = max(1, int(limit or 5)), max(1, int(max_per_area or 2))
    primary, overflow, counts = [], [], {}
    for item in items:
        area = area_fn(item).lower()
        seen = counts.get(area, 0)
        if seen < cap:
            counts[area] = seen + 1
            primary.append(item)
        else:
            overflow.append(item)
    return (primary if len(primary) >= safe_limit else primary + overflow)[:safe_limit]


def _build_areas_with_per_query_slots(
    fused_hits: List[VectorSearchResult],
    hit_matched_by: Dict[int, List[int]],
    query_texts: Sequence[str],
    per_query_top_files: Dict[int, List[Tuple[str, str]]],
    repo: Optional[str],
    area_limit: int,
    max_per_area: int,
    query_rounds: Optional[Sequence[int]] = None,
) -> List[Dict[str, Any]]:
    by_file: "OrderedDict[Tuple[str, str], Dict[str, Any]]" = OrderedDict()
    for h in fused_hits:
        p = h.payload or {}
        rel_path = _norm_rel_path(p)
        if not rel_path:
            continue
        hit_repo = p.get("repo") or repo
        fkey = (hit_repo or "", rel_path.lower())
        q_indices = hit_matched_by.get(id(h), [])
        if fkey not in by_file:
            start_l, end_l = p.get("start_line"), p.get("end_line")
            lines = [start_l, end_l] if start_l is not None and end_l is not None else None
            matched_texts = [query_texts[i] for i in q_indices if 0 <= i < len(query_texts)]
            by_file[fkey] = {
                "area": area_key_for_path(rel_path), "repo": hit_repo, "file": rel_path,
                "symbol": p.get("full_symbol") or p.get("symbol"), "lines": lines,
                "matched_by": list(q_indices), "evidence": extract_evidence_line(str(p.get("content") or ""), matched_texts),
                "score": round(float(h.score or 0.0), 4),
            }
        else:
            existing = by_file[fkey]
            existing["matched_by"] = sorted(set(existing["matched_by"]) | set(q_indices))
            if not existing["evidence"]:
                matched_texts = [query_texts[i] for i in existing["matched_by"] if 0 <= i < len(query_texts)]
                existing["evidence"] = extract_evidence_line(str(p.get("content") or ""), matched_texts)

    rrf_diversified = _diversify_by_area(
        list(by_file.values()), area_fn=lambda a: str(a.get("area") or ""), limit=area_limit, max_per_area=max_per_area
    )
    # Keep leader slots compact (quarter of area_limit, min 3) so per-query top-1 and top-2 slots are not starved (#232).
    leader_slots = min(len(rrf_diversified), max(3, area_limit // 4))
    selected: List[Dict[str, Any]] = list(rrf_diversified[:leader_slots])
    selected_keys: Set[Tuple[str, str]] = {(str(a.get("repo") or ""), str(a["file"]).lower()) for a in selected}

    all_q_indices = sorted(per_query_top_files)
    if query_rounds and len(query_rounds) >= len(all_q_indices):
        slot1_order = sorted(all_q_indices, key=lambda idx: (0 if query_rounds[idx] >= 2 else 1, idx))
    else:
        slot1_order = all_q_indices

    for slot_rank, q_order in ((0, all_q_indices), (1, slot1_order)):
        for q_idx in q_order:
            if len(selected) >= area_limit:
                break
            q_files = per_query_top_files[q_idx]
            if slot_rank < len(q_files) and q_files[slot_rank] not in selected_keys and q_files[slot_rank] in by_file:
                selected.append(by_file[q_files[slot_rank]])
                selected_keys.add(q_files[slot_rank])

    for area in rrf_diversified[leader_slots:]:
        if len(selected) >= area_limit:
            break
        fkey = (str(area.get("repo") or ""), str(area["file"]).lower())
        if fkey not in selected_keys:
            selected.append(area)
            selected_keys.add(fkey)
    return selected[:area_limit]
