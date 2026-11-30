import asyncio
import json
import logging
import sys
from typing import Optional, Annotated
from pydantic import Field

from app.services.auth import enforce_tool_permission, Role, ForbiddenError
from app.services.diagnostics import diagnose_issue
from app.services.indexing.sync_status import get_active_sync_status

logger = logging.getLogger("contextcortex.mcp.diagnostics")


def _get_tools_attr(name, default):
    t_mod = sys.modules.get("app.mcp.tools")
    return getattr(t_mod, name, default) if t_mod else default


def _execute_diagnose_issue_sync(
    issue_text: Optional[str], repo: Optional[str], context_lines: int,
    limit: int, detail: bool, query: Optional[str], error: Optional[str], debug: bool = False,
) -> str:
    try:
        enforce_tool_permission(Role.VIEWER)

        raw_text = issue_text if (issue_text is not None and issue_text.strip()) else (query or error or "")
        text = raw_text.strip()
        if not text:
            return json.dumps({
                "call_chain": {"entry": None, "terms": [], "steps": [], "other_hits": [], "nodes_read": 0},
                "working_path_comparison": None,
                "resolved_frames": [],
                "matched_routes": [],
                "matched_symbols": [],
                "semantic_candidates": [],
            })

        safe_ctx = max(1, min(int(context_lines if context_lines is not None else 5), 15))
        safe_limit = max(1, min(int(limit if limit is not None else 5), 20))

        diag_fn = _get_tools_attr("diagnose_issue", diagnose_issue)
        diag_kwargs = dict(
            issue_text=text, repo=repo, context_lines=safe_ctx, limit=safe_limit, detail=bool(detail),
        )
        if debug:
            diag_kwargs["debug"] = True
        result = diag_fn(**diag_kwargs)
        if isinstance(result, dict):
            sync_info = get_active_sync_status(repo)
            if sync_info:
                result = {**result, **sync_info}

        return json.dumps(result, separators=(",", ":"), default=str)
    except ForbiddenError as fe:
        logger.warning(f"Forbidden error in handle_diagnose_issue: {fe}")
        return json.dumps({"error": f"Forbidden: {str(fe)}", "forbidden": True})
    except Exception as e:
        logger.error(f"Error executing diagnose_issue triage: {e}", exc_info=True)
        return json.dumps({"error": f"Error executing diagnostics: {str(e)}"})


async def handle_diagnose_issue(
    issue_text: Annotated[Optional[str], Field(description="Raw stack trace, exception log, HTTP failure payload, or bug symptom report across Python, TypeScript/JS/TSX, C#, COBOL, Go, Rust, Java, and C/C++.")] = None,
    repo: Annotated[Optional[str], Field(description="Optional repository name to scope stack frame, route, and semantic candidate resolution.")] = None,
    context_lines: Annotated[int, Field(description="Surrounding source lines returned per resolved stack frame, clamped to 1..15 (default 5).")] = 5,
    limit: Annotated[int, Field(description="Maximum semantic code candidates returned alongside resolved stack frames, clamped to 1..20 (default 5).")] = 5,
    detail: Annotated[bool, Field(description="Set True to add full method bodies to call_chain steps and code, permalinks, callers, and callees to semantic_candidates (default False keeps the answer compact).")] = False,
    query: Annotated[Optional[str], Field(description="Alias for `issue_text`. `issue_text` wins when both are given.")] = None,
    error: Annotated[Optional[str], Field(description="Alias for `issue_text`. `issue_text` wins when both are given.")] = None,
    debug: Annotated[bool, Field(description="Set True to include `query_debug` (per-sub-query top 3 files before/after filtering and drop reasons) in plain-language responses (default False).")] = False,
) -> str:
    """Forensic triage: a ranked call chain with evidence lines, plus stack frames, routes, symbols, and semantic candidates."""
    return await asyncio.to_thread(
        _execute_diagnose_issue_sync,
        issue_text, repo, context_lines, limit, detail, query, error, debug,
    )
