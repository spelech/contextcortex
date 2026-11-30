"""Multi-round expanded code search, corpus-grounded PRF, RRF + per-query slot preservation, and area diversification (#219, #223, #224, #227, #228)."""

import contextvars
import logging
import os
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from app.services.diagnostic_error_terms import _STOP_WORDS, identifier_parts, is_data_value_token
from app.services.expansion_areas import (
    _EVIDENCE_STOP_WORDS,
    _build_areas_with_per_query_slots,
    _diversify_by_area,
    _norm_rel_path,
    area_key_for_path,
    extract_evidence_line,
)
from app.services.query_router import classify_query_intent
from app.services.search_ranking import cap_results_per_file
from app.services.stack_trace_parser import (
    RE_EXCEPTION_NAME, RE_SYMBOL_CANDIDATE, _is_test_path, extract_http_routes, parse_stack_frames,
)
from app.services.vector_store.base import VectorSearchResult

logger = logging.getLogger("contextcortex.expanded_search")

RRF_K = 60
_MAX_ROUND2_QUERIES = 4
_ROUND1_SYMBOL_TOP_N = 20
_HEURISTIC_R2_RRF_WEIGHT = 0.5

_SYMBOL_BOILERPLATE = _EVIDENCE_STOP_WORDS | frozenset({
    "abstract", "async", "base", "class", "controller", "convert", "default", "dto", "entity",
    "enumerable", "handler", "helper", "impl", "interface", "internal", "manager", "model",
    "private", "public", "repository", "selection", "service", "spec", "static", "status",
    "task", "test", "tests", "track", "tracking", "util", "utils", "view", "void",
})
_SYNONYM_GROUPS: Tuple[frozenset, ...] = (
    frozenset({"accessor", "link", "attach", "relat", "associat", "component", "child", "addon"}),
    frozenset({"item", "product", "part", "sku", "good", "catalog"}),
    frozenset({"miss", "hid", "hide", "visibl", "show", "shown", "display", "remov", "exclud", "omit", "inlin"}),
    frozenset({"primar", "main", "master", "root", "parent"}),
    frozenset({"lookup", "find", "fetch", "retriev", "resolv", "map", "build"}),
)
_NON_CODE_BRAND_WORDS = frozenset({
    "ios", "ipad", "iphone", "macos", "android", "github", "gitlab", "graphql", "postgresql",
    "mysql", "mongodb", "javascript", "typescript", "dotnet", "aspnet", "openai", "litellm", "oauth",
})
_AUTO_EXPAND_SYMPTOM_MARKERS = (
    " but ", " however ", " unless ", " when ", " instead ", " does not ", " doesn't ",
    " missing ", " wrong ", " fails ", " broken ", " not show", " never ", " only when ",
    " empty ", " shows ", " visible ", " pops ",
)


@dataclass
class ExpandedSearchOutcome:
    """Result of multi-round concept query expansion, RRF fusion, per-query slot retention, and area diversification."""

    queries: List[Dict[str, Any]]
    hits: List[VectorSearchResult]
    areas: List[Dict[str, Any]]
    source: str = "heuristic"
    expansion: Dict[str, str] = field(default_factory=lambda: {"round1": "heuristic", "round2": "skipped"})
    query_debug: List[Dict[str, Any]] = field(default_factory=list)


def _simple_stem(token: str) -> str:
    t = token.lower()
    if len(t) > 5 and t.endswith("ies"):
        return t[:-3]
    if len(t) > 4 and t.endswith("y") and t[-2] not in "aeiou":
        return t[:-1]
    if len(t) > 5 and t.endswith("ing"):
        return t[:-3]
    if len(t) > 4 and t.endswith("ed"):
        return t[:-2]
    if len(t) > 4 and t.endswith("es") and not t.endswith(("ses", "zes")):
        return t[:-1]
    return t[:-1] if (len(t) > 3 and t.endswith("s") and not t.endswith("ss")) else t


def _has_real_code_symbol(text: str) -> bool:
    """True when `text` contains a real code identifier (ignoring brand/platform words like iOS/macOS and data SKUs)."""
    for match in RE_SYMBOL_CANDIDATE.finditer(text):
        tok = match.group(0)
        low = tok.lower()
        if low in _NON_CODE_BRAND_WORDS or is_data_value_token(tok):
            continue
        if len(tok) <= 3 and "." not in tok and "_" not in tok:
            continue
        return True
    return False


def should_auto_expand_search_query(query: str, scope: str = "all") -> bool:
    """True when `search` receives a plain-language bug report with no code identifiers or real HTTP routes (#224, #227)."""
    if (scope or "all").strip().lower() in ("docs", "doc"):
        return False
    text = " ".join((query or "").split())
    words = text.split()
    if len(words) < 7:
        return False
    if parse_stack_frames(text) or extract_http_routes(text) or RE_EXCEPTION_NAME.search(text) or _has_real_code_symbol(text):
        return False
    if len(words) < 12 and classify_query_intent(text).intent == "lexical_exact" and ('"' in text or "::" in text or "->" in text):
        return False
    sentence_ends = sum(1 for i, c in enumerate(text) if c in ".!?" and (i + 1 == len(text) or text[i + 1].isspace()))
    if len(words) >= 20 or sentence_ends >= 2:
        return True
    return any(m in f" {text.lower()} " for m in _AUTO_EXPAND_SYMPTOM_MARKERS)


def _anchor_stems(report_text: str, round1_queries: Sequence[str]) -> Set[str]:
    base_stems: Set[str] = set()
    for text in (report_text, *round1_queries):
        for tok in identifier_parts(text or ""):
            if len(tok) >= 3 and tok not in _EVIDENCE_STOP_WORDS and not is_data_value_token(tok):
                base_stems.add(_simple_stem(tok))
    expanded = set(base_stems)
    for group in _SYNONYM_GROUPS:
        if any(s in group or any(s.startswith(g) or g.startswith(s) for g in group) for s in base_stems):
            expanded.update(group)
    return expanded


def _build_round2_queries(
    report_text: str,
    round1_queries: Sequence[str],
    round1_ranked_entries: Sequence[Dict[str, Any]],
    *,
    llm_mode: bool,
    max_queries: int = _MAX_ROUND2_QUERIES,
) -> Tuple[List[str], str]:
    """Derives 2-4 corpus-grounded round-2 queries; returns `(queries, round2_source)` (#223, #228)."""
    from app.services.query_expansion import expand_round2_with_llm

    anchors = _anchor_stems(report_text, round1_queries)
    if not anchors or not round1_ranked_entries:
        return [], "skipped"

    report_stems = {_simple_stem(t) for t in identifier_parts(report_text or "") if len(t) >= 3}
    existing_sets = [frozenset(identifier_parts(q)) for q in round1_queries]
    word_df: Counter = Counter()
    candidate_phrases: List[Tuple[Tuple[int, float, int], List[str]]] = []
    seen_phrase_sets: List[frozenset] = []

    for entry in round1_ranked_entries[:_ROUND1_SYMBOL_TOP_N]:
        p = entry["hit"].payload or {}
        rel_path = _norm_rel_path(p)
        if rel_path and _is_test_path(rel_path):
            continue
        raw_names = [p.get("full_symbol") or "", p.get("symbol") or ""]
        if rel_path:
            raw_names.append(os.path.splitext(os.path.basename(rel_path))[0])

        hit_words: Set[str] = set()
        for raw_name in raw_names:
            if not raw_name:
                continue
            words = [
                w for w in OrderedDict.fromkeys(identifier_parts(raw_name))
                if len(w) >= 3 and w not in _SYMBOL_BOILERPLATE and not is_data_value_token(w)
            ]
            if len(words) < 2:
                continue
            stems = [_simple_stem(w) for w in words]
            if not any(s in anchors or any(s.startswith(a) for a in anchors if len(a) >= 4) for s in stems):
                continue
            hit_words.update(words)
            phrase_words = words[:8]
            sig = frozenset(phrase_words)
            if sig in existing_sets or sig in seen_phrase_sets:
                continue
            novel_count = sum(1 for s in stems if s not in report_stems)
            if novel_count == 0 and len(phrase_words) < 3:
                continue
            seen_phrase_sets.append(sig)
            candidate_phrases.append(((novel_count, float(entry["rrf"]), len(phrase_words)), phrase_words))
        for w in hit_words:
            word_df[w] += 1

    if not word_df:
        return [], "skipped"
    top_symbol_words = [w for w, _cnt in word_df.most_common(40)]

    # When an LLM is configured, prefer skipping round 2 over fusing noisy symbol-phrase fallback queries (#228).
    if llm_mode:
        llm_r2 = expand_round2_with_llm(report_text, top_symbol_words, max_queries=max_queries)
        if llm_r2:
            filtered = [q for q in llm_r2 if frozenset(identifier_parts(q)) not in existing_sets]
            if filtered:
                return filtered[:max_queries], "llm"
        return [], "skipped"

    candidate_phrases.sort(key=lambda item: item[0], reverse=True)
    out, out_sets = [], list(existing_sets)
    for _score, words in candidate_phrases:
        sig = frozenset(words)
        if sig not in out_sets:
            out_sets.append(sig)
            out.append(" ".join(words))
            if len(out) >= max_queries:
                break
    if len(out) < min(2, max_queries) and len(top_symbol_words) >= 3:
        novel = [w for w in top_symbol_words if _simple_stem(w) not in report_stems][:4]
        anchor = [w for w in top_symbol_words if _simple_stem(w) in report_stems][:2]
        combo = list(OrderedDict.fromkeys(novel + anchor))[:6]
        if len(combo) >= 2 and frozenset(combo) not in out_sets:
            out.append(" ".join(combo))
    return (out[:max_queries], "heuristic") if out else ([], "skipped")


def _run_batch(queries: Sequence[str], run_one: Callable[[str], List[VectorSearchResult]]) -> List[List[VectorSearchResult]]:
    if not queries:
        return []
    if len(queries) == 1:
        return [run_one(queries[0])]
    with ThreadPoolExecutor(max_workers=min(len(queries), 8), thread_name_prefix="ctx-expand") as pool:
        return [f.result() for f in [pool.submit(contextvars.copy_context().run, run_one, q) for q in queries]]


def _accumulate_rrf(
    fused_map: Dict[tuple, Dict[str, Any]],
    per_query_hits: Sequence[List[VectorSearchResult]],
    start_q_idx: int,
    *,
    repo: Optional[str],
    filter_fn: Optional[Callable[[Dict[str, Any]], bool]],
    min_raw_score: Optional[float],
    per_query_top_files: Dict[int, List[Tuple[str, str]]],
    rrf_weight: float = 1.0,
    query_texts: Optional[Sequence[str]] = None,
    query_debug: Optional[List[Dict[str, Any]]] = None,
) -> None:
    for offset, hits in enumerate(per_query_hits):
        q_idx = start_q_idx + offset
        q_text = query_texts[offset] if (query_texts and offset < len(query_texts)) else ""
        rank = 0
        top_files: List[Tuple[str, str]] = []
        seen_q_files: Set[Tuple[str, str]] = set()
        before_top3: List[Dict[str, Any]] = []
        seen_before: Set[Tuple[str, str]] = set()
        after_top3: List[Dict[str, Any]] = []
        dropped_top: List[Dict[str, Any]] = []

        for hit in hits:
            p = dict(getattr(hit, "payload", None) or {})
            raw_score = float(hit.score) if isinstance(getattr(hit, "score", None), (int, float)) else 0.0
            rel_path = _norm_rel_path(p)
            hit_repo = p.get("repo") or repo
            fkey = (hit_repo or "", rel_path.lower())

            if rel_path and fkey not in seen_before and len(before_top3) < 3:
                seen_before.add(fkey)
                before_top3.append({"file": rel_path, "score": round(raw_score, 4)})

            drop_reason: Optional[str] = None
            if min_raw_score is not None and raw_score < min_raw_score:
                drop_reason = "min_raw_score"
            elif filter_fn is not None and not filter_fn(p):
                drop_reason = "filter_fn"
            if drop_reason is not None:
                if rel_path and len(dropped_top) < 3 and any(b["file"] == rel_path for b in before_top3):
                    dropped_top.append({"file": rel_path, "score": round(raw_score, 4), "reason": drop_reason})
                continue

            rank += 1
            if rel_path and fkey not in seen_q_files:
                seen_q_files.add(fkey)
                top_files.append(fkey)
                if len(after_top3) < 3:
                    after_top3.append({"file": rel_path, "score": round(raw_score, 4)})
            sym = p.get("full_symbol") or p.get("symbol") or ""
            bucket = sym if sym else f"line:{int(p.get('start_line') or 0) // 15}"
            dedup_key = (hit_repo or "", rel_path.lower(), bucket)
            entry = fused_map.get(dedup_key)
            rrf_delta = float(rrf_weight) / float(RRF_K + rank)
            cloned = VectorSearchResult(
                id=str(getattr(hit, "id", dedup_key)), score=raw_score, payload=p,
                dense_score=getattr(hit, "dense_score", None), sparse_score=getattr(hit, "sparse_score", None),
            )
            if entry is None:
                fused_map[dedup_key] = {"rrf": rrf_delta, "max_raw": raw_score, "matched_by": {q_idx}, "hit": cloned}
            else:
                entry["rrf"] += rrf_delta
                entry["matched_by"].add(q_idx)
                if raw_score > entry["max_raw"]:
                    entry["max_raw"] = raw_score
                    entry["hit"] = cloned
        per_query_top_files[q_idx] = top_files[:2]
        dbg_entry = {
            "index": q_idx,
            "query": q_text,
            "before_filter": before_top3,
            "after_filter": after_top3,
            "dropped": dropped_top,
        }
        if query_debug is not None:
            query_debug.append(dbg_entry)
        logger.debug(
            "Expanded sub-query [%d] %r: before_filter=%s after_filter=%s dropped=%s",
            q_idx, q_text, before_top3, after_top3, dropped_top,
        )


def run_expanded_code_search(
    report_text: str,
    search_fn: Callable[..., List[VectorSearchResult]],
    *,
    repo: Optional[str] = None,
    doc_type: Optional[str] = "code",
    language: Optional[str] = None,
    category: Optional[str] = None,
    tag: Optional[str] = None,
    limit: int = 8,
    per_query_limit: Optional[int] = None,
    dense_weight: Optional[float] = None,
    search_mode: str = "hybrid",
    max_queries: int = 6,
    max_per_file: int = 2,
    max_per_area: int = 2,
    area_limit: Optional[int] = None,
    filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    min_raw_score: Optional[float] = None,
    use_llm: bool = True,
    enable_round2: bool = True,
) -> ExpandedSearchOutcome:
    """Runs round-1 expansion + corpus-grounded round-2 PRF, RRF fusion with per-query slots, and area diversification."""
    from app.services.database.connection import get_chat_model
    from app.services.query_expansion import (
        build_corpus_key_nouns_query,
        expand_report_to_code_queries,
        expand_report_with_corpus_heuristic,
    )

    round1_queries, round1_source = expand_report_to_code_queries(report_text, repo=repo, max_queries=max_queries, use_llm=use_llm)
    if not round1_queries:
        return ExpandedSearchOutcome(queries=[], hits=[], areas=[], source=round1_source, expansion={"round1": round1_source, "round2": "skipped"})

    # Fuse the primary round-1 sample with the report's rarest symbol-backed nouns and (when LLM ran on an
    # indexed corpus) top corpus-backed heuristic clauses so results never depend on one unlucky LLM sample (#232).
    round1_entries: List[Dict[str, Any]] = [{"query": q, "round": 1, "source": round1_source} for q in round1_queries]
    seen_r1_sets: List[frozenset] = [frozenset(identifier_parts(q)) for q in round1_queries]

    key_nouns_q = build_corpus_key_nouns_query(report_text, repo=repo, max_tokens=5)
    if key_nouns_q:
        kn_sig = frozenset(identifier_parts(key_nouns_q))
        if kn_sig and kn_sig not in seen_r1_sets:
            seen_r1_sets.append(kn_sig)
            round1_entries.append({"query": key_nouns_q, "round": 1, "source": "corpus_nouns"})

    if round1_source == "llm":
        heur_queries, corpus_syms = expand_report_with_corpus_heuristic(report_text, repo=repo, max_queries=3)
        if corpus_syms > 0:
            added_heur = 0
            for hq in heur_queries:
                h_sig = frozenset(identifier_parts(hq))
                if h_sig and h_sig not in seen_r1_sets:
                    seen_r1_sets.append(h_sig)
                    round1_entries.append({"query": hq, "round": 1, "source": "heuristic"})
                    added_heur += 1
                    if added_heur >= 2:
                        break

    all_r1_queries = [e["query"] for e in round1_entries]
    q_limit = max(int(per_query_limit or max(limit * 2, 10)), 1)

    def _run_one(q: str) -> List[VectorSearchResult]:
        try:
            kwargs: Dict[str, Any] = {"query_text": q, "doc_type": doc_type, "repo": repo, "limit": q_limit, "search_mode": search_mode}
            for k, v in (("language", language), ("category", category), ("tag", tag), ("dense_weight", dense_weight)):
                if v is not None:
                    kwargs[k] = v
            return search_fn(**kwargs) or []
        except Exception as exc:
            logger.warning(f"Expanded sub-query failed ({q!r}): {exc}")
            return []

    fused_map: Dict[tuple, Dict[str, Any]] = {}
    per_query_top_files: Dict[int, List[Tuple[str, str]]] = {}
    query_debug: List[Dict[str, Any]] = []

    r1_hits = _run_batch(all_r1_queries, _run_one)
    _accumulate_rrf(
        fused_map, r1_hits, 0, repo=repo, filter_fn=filter_fn, min_raw_score=min_raw_score,
        per_query_top_files=per_query_top_files, rrf_weight=1.0,
        query_texts=all_r1_queries, query_debug=query_debug,
    )

    query_entries: List[Dict[str, Any]] = list(round1_entries)
    query_texts: List[str] = list(all_r1_queries)
    query_rounds: List[int] = [1] * len(all_r1_queries)
    round2_source = "skipped"
    total_rrf_weight = float(len(all_r1_queries))

    llm_configured = bool(use_llm and get_chat_model())
    if enable_round2 and fused_map and doc_type in (None, "code"):
        r1_ranked = sorted(fused_map.values(), key=lambda e: (e["rrf"], len(e["matched_by"]), e["max_raw"]), reverse=True)
        r2_queries, round2_source = _build_round2_queries(
            report_text, all_r1_queries, r1_ranked, llm_mode=llm_configured, max_queries=_MAX_ROUND2_QUERIES
        )
        if r2_queries:
            r2_weight = 1.0 if round2_source == "llm" else _HEURISTIC_R2_RRF_WEIGHT
            r2_hits = _run_batch(r2_queries, _run_one)
            _accumulate_rrf(
                fused_map, r2_hits, len(query_texts), repo=repo, filter_fn=filter_fn, min_raw_score=min_raw_score,
                per_query_top_files=per_query_top_files, rrf_weight=r2_weight,
                query_texts=r2_queries, query_debug=query_debug,
            )
            query_entries.extend({"query": q, "round": 2, "source": round2_source} for q in r2_queries)
            query_texts.extend(r2_queries)
            query_rounds.extend([2] * len(r2_queries))
            total_rrf_weight += r2_weight * float(len(r2_queries))

    max_rrf = total_rrf_weight / float(RRF_K + 1)
    ranked_entries = sorted(fused_map.values(), key=lambda e: (e["rrf"], len(e["matched_by"]), e["max_raw"]), reverse=True)
    fused_hits: List[VectorSearchResult] = []
    hit_matched_by: Dict[int, List[int]] = {}
    for entry in ranked_entries:
        h = entry["hit"]
        h.score = round(min(1.0, entry["rrf"] / max_rrf), 4) if max_rrf > 0 else 0.0
        hit_matched_by[id(h)] = sorted(entry["matched_by"])
        fused_hits.append(h)

    file_capped = cap_results_per_file(fused_hits, limit=max(limit * 2, 20), max_per_file=max_per_file)
    diversified_hits = _diversify_by_area(
        file_capped, area_fn=lambda h: area_key_for_path(_norm_rel_path(h.payload or {})), limit=limit, max_per_area=max_per_area,
    )
    target_areas = max(1, min(20, int(area_limit or max(limit, 15))))
    areas = _build_areas_with_per_query_slots(
        fused_hits, hit_matched_by, query_texts, per_query_top_files, repo, target_areas, max_per_area,
        query_rounds=query_rounds,
    )
    return ExpandedSearchOutcome(
        queries=query_entries, hits=diversified_hits, areas=areas, source=round1_source,
        expansion={"round1": round1_source, "round2": round2_source},
        query_debug=query_debug,
    )


__all__ = ["ExpandedSearchOutcome", "RRF_K", "area_key_for_path", "extract_evidence_line", "run_expanded_code_search", "should_auto_expand_search_query"]
