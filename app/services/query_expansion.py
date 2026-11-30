"""Plain-language bug report expansion into 3-6 code-concept queries via CHAT_MODEL or corpus heuristic (#219, #222, #223)."""

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from openai import OpenAI

from app.services.database.connection import get_chat_model, get_embedding_db_config
from app.services.expanded_search import (
    ExpandedSearchOutcome,
    RRF_K,
    area_key_for_path,
    extract_evidence_line,
    run_expanded_code_search,
    should_auto_expand_search_query,
)
from app.services.expansion_heuristic import (
    DEFAULT_MAX_QUERIES,
    MIN_EXPANSION_QUERIES,
    _expand_with_heuristic,
    _extract_clause_tokens,
    _score_tokens_against_corpus,
    _split_report_clauses,
    _stem_token,
    build_corpus_key_nouns_query,
    expand_report_with_corpus_heuristic,
)
from app.services.llm_client import create_chat_completion, get_llm_call_stats, get_llm_extra_headers

logger = logging.getLogger("contextcortex.query_expansion")

MAX_EXPANSION_QUERIES = 6
_EXPANSION_CACHE_MAX = 256
DEFAULT_EXPANSION_CACHE_TTL_SECONDS = 300.0

_SYSTEM_PROMPT = (
    "Rewrite this plain-language bug report as 3 to 6 short search queries in source-code concepts. "
    "The report's nouns are user/support terms (not class names): replace product names, part numbers, "
    "SKUs, filter values, and UI labels, and include 1-2 generic code synonyms for key user nouns and "
    "behaviors (for example: 'linked item' -> 'related', 'association'; 'missing' -> 'exclude', 'remove', 'filter'). "
    "Do NOT invent camelCase or PascalCase identifiers. "
    "Return ONLY a JSON array of 3 to 6 short plain-word strings (each 3 to 10 words)."
)

_ROUND2_SYSTEM_PROMPT = (
    "Rewrite this plain-language bug report as 2 to 4 short search queries grounded in the codebase's own "
    "vocabulary listed below (words extracted from indexed symbols returned in round 1). "
    "Prefer those exact vocabulary words and natural phrases; do NOT invent camelCase identifiers. "
    "Return ONLY a JSON array of 2 to 4 short plain-word strings (each 3 to 10 words)."
)

_EXPANSION_CACHE: "OrderedDict[Tuple[str, str, str, int], Tuple[List[str], str, float]]" = OrderedDict()
_LOGGED_LLM_FAILURES: Set[str] = set()
_CACHE_LOCK = threading.Lock()


def _get_cache_ttl_seconds() -> float:
    raw = os.getenv("EXPANSION_CACHE_TTL_SECONDS")
    if raw is None or not raw.strip():
        return DEFAULT_EXPANSION_CACHE_TTL_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_EXPANSION_CACHE_TTL_SECONDS


def clear_expansion_cache() -> None:
    """Clears the in-memory report-to-query expansion cache and per-model warning state (used in tests)."""
    with _CACHE_LOCK:
        _EXPANSION_CACHE.clear()
        _LOGGED_LLM_FAILURES.clear()


def _cache_get(key: Tuple[str, str, str, int]) -> Optional[Tuple[List[str], str]]:
    ttl = _get_cache_ttl_seconds()
    if ttl <= 0.0:
        return None
    now = time.monotonic()
    with _CACHE_LOCK:
        val = _EXPANSION_CACHE.get(key)
        if val is not None:
            queries, source, ts = val
            if (now - ts) < ttl:
                _EXPANSION_CACHE.move_to_end(key)
                return list(queries), source
            _EXPANSION_CACHE.pop(key, None)
    return None


def _cache_set(key: Tuple[str, str, str, int], queries: List[str], source: str) -> None:
    if _get_cache_ttl_seconds() <= 0.0:
        return
    with _CACHE_LOCK:
        _EXPANSION_CACHE[key] = (list(queries), source, time.monotonic())
        _EXPANSION_CACHE.move_to_end(key)
        while len(_EXPANSION_CACHE) > _EXPANSION_CACHE_MAX:
            _EXPANSION_CACHE.popitem(last=False)


def _log_llm_failure(chat_model: str, stage: str, exc: Exception) -> None:
    key = (chat_model or "").strip().lower()
    with _CACHE_LOCK:
        first_time = key not in _LOGGED_LLM_FAILURES
        if first_time:
            _LOGGED_LLM_FAILURES.add(key)
    stats = get_llm_call_stats().get(chat_model) or {}
    ratio = f" ({stats.get('failures', 1)}/{stats.get('calls', 1)} failures/calls)" if stats else ""
    msg = f"LLM {stage} expansion failed for '{chat_model}'{ratio}: {exc}"
    if first_time:
        logger.warning(msg)
    else:
        logger.info(msg)


def _strip_list_marker(line: str) -> str:
    """Removes leading bullet or numeric list prefix without backtracking regex."""
    s = line.strip()
    if not s:
        return ""
    if s[0] in ("-", "*", "•"):
        return s[1:].strip()
    i = 0
    while i < len(s) and s[i].isdigit():
        i += 1
    return s[i + 1 :].strip() if (0 < i < len(s) and s[i] in (".", ")", ":")) else s


def _parse_llm_query_list(raw_text: str, max_queries: int) -> List[str]:
    """Parses a JSON string array (or bulleted/numbered list fallback) returned by the chat model."""
    text = (raw_text or "").strip()
    if not text:
        return []
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:] if (lines and lines[0].startswith("```")) else lines
        lines = lines[:-1] if (lines and lines[-1].strip().startswith("```")) else lines
        text = "\n".join(lines).strip()

    parsed: Optional[List[Any]] = None
    bracket_slice = text[text.find("[") : text.rfind("]") + 1] if "[" in text and "]" in text else ""
    for candidate in (text, bracket_slice):
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
            if isinstance(obj, list):
                parsed = obj
                break
            if isinstance(obj, dict) and isinstance(obj.get("queries"), list):
                parsed = obj["queries"]
                break
        except Exception:
            continue

    raw_items = [str(item) for item in parsed] if parsed is not None else [_strip_list_marker(ln) for ln in text.splitlines()]
    cleaned, seen = [], set()
    for item in raw_items:
        q = " ".join(item.strip().strip("\"'").split())[:120]
        if len(q) >= 3 and q.lower() not in seen:
            seen.add(q.lower())
            cleaned.append(q)
            if len(cleaned) >= max_queries:
                break
    return cleaned


def _build_llm_client() -> Any:
    db_cfg: Dict[str, Any] = {}
    try:
        db_cfg = get_embedding_db_config()
    except Exception:
        pass
    base_url = (
        (db_cfg.get("openai_api_url") if db_cfg else None)
        or (db_cfg.get("litellm_url") if db_cfg else None)
        or os.getenv("OPENAI_API_URL")
        or os.getenv("OPENAI_BASE_URL")
        or os.getenv("LITELLM_URL")
        or "http://litellm:4000/v1"
    ).strip()
    api_key = (
        (db_cfg.get("litellm_api_key") if db_cfg else None)
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("LITELLM_API_KEY")
        or "dummy"
    ).strip()
    try:
        timeout_s = float(os.getenv("LLM_EXPANSION_TIMEOUT_SECONDS", "25"))
    except ValueError:
        timeout_s = 25.0
    return OpenAI(base_url=base_url, api_key=api_key, default_headers=get_llm_extra_headers(), timeout=max(5.0, timeout_s))


def _expand_with_llm(report_text: str, chat_model: str, max_queries: int) -> Optional[List[str]]:
    if not chat_model:
        return None
    try:
        client = _build_llm_client()
        response = create_chat_completion(
            client,
            model=chat_model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": report_text[:3000]},
            ],
        )
        content = (response.choices[0].message.content or "").strip() if response.choices else ""
        queries = _parse_llm_query_list(content, max_queries=max_queries)
        return queries if queries else None
    except Exception as exc:
        _log_llm_failure(chat_model, "round-1", exc)
        return None


def expand_round2_with_llm(
    report_text: str,
    symbol_words: Sequence[str],
    max_queries: int = 4,
) -> Optional[List[str]]:
    """Uses CHAT_MODEL to rewrite a report into 2-4 queries grounded in round-1 codebase symbol words (#223)."""
    chat_model = get_chat_model()
    words = [w for w in symbol_words if w][:40]
    if not chat_model or len(words) < 2:
        return None
    norm_text = " ".join((report_text or "").split())[:3000]
    digest = hashlib.sha256(f"{norm_text}\n{' '.join(words)}".encode("utf-8")).hexdigest()
    cache_key = (digest, "", f"llm-r2:{chat_model}", max_queries)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached[0]
    try:
        client = _build_llm_client()
        user_msg = f"Codebase symbol words: {', '.join(words)}\n\nBug report:\n{norm_text}"
        response = create_chat_completion(
            client,
            model=chat_model,
            messages=[
                {"role": "system", "content": _ROUND2_SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
        )
        content = (response.choices[0].message.content or "").strip() if response.choices else ""
        queries = _parse_llm_query_list(content, max_queries=max_queries)
        if queries:
            _cache_set(cache_key, queries, "llm")
            return queries
        return None
    except Exception as exc:
        _log_llm_failure(chat_model, "round-2", exc)
        return None


def expand_report_to_code_queries(
    report_text: str,
    repo: Optional[str] = None,
    max_queries: int = DEFAULT_MAX_QUERIES,
    use_llm: bool = True,
) -> Tuple[List[str], str]:
    """Splits a plain-language report into 3-6 code-concept queries (cached by report hash)."""
    norm_text = " ".join((report_text or "").split())
    if not norm_text:
        return [], "heuristic"
    clamped_max = max(1, min(MAX_EXPANSION_QUERIES, int(max_queries or DEFAULT_MAX_QUERIES)))
    chat_model = get_chat_model() if use_llm else ""
    mode_tag = f"llm:{chat_model}" if chat_model else "heuristic"
    cache_key = (hashlib.sha256(norm_text.encode("utf-8")).hexdigest(), repo or "", mode_tag, clamped_max)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if chat_model:
        llm_queries = _expand_with_llm(norm_text, chat_model=chat_model, max_queries=clamped_max)
        if llm_queries:
            _cache_set(cache_key, llm_queries, "llm")
            return llm_queries, "llm"
        # Do not cache transient LLM fallbacks under the LLM key (#228).
        return _expand_with_heuristic(norm_text, repo=repo, max_queries=clamped_max), "heuristic"

    heur_queries = _expand_with_heuristic(norm_text, repo=repo, max_queries=clamped_max)
    _cache_set(cache_key, heur_queries, "heuristic")
    return heur_queries, "heuristic"


__all__ = [
    "DEFAULT_EXPANSION_CACHE_TTL_SECONDS",
    "DEFAULT_MAX_QUERIES",
    "ExpandedSearchOutcome",
    "RRF_K",
    "_stem_token",
    "area_key_for_path",
    "build_corpus_key_nouns_query",
    "clear_expansion_cache",
    "expand_report_to_code_queries",
    "expand_report_with_corpus_heuristic",
    "expand_round2_with_llm",
    "extract_evidence_line",
    "run_expanded_code_search",
    "should_auto_expand_search_query",
]
