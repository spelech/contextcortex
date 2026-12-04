import os
import re
import json
import sqlite3
import threading
import logging
import asyncio
from typing import Optional
from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.exc import IntegrityError as SAIntegrityError
from app.services.auth import Role
from app.api.routers.auth import require_role

from app.models.schemas import (
    RepoConfig, LocalPathConfig, AutoSyncToggleRequest, KeepShallowToggleRequest,
    RetainCommitsRequest, LanguageOverridesRequest, SearchRequest,
)
from app.services.chunking.tree_sitter_loader import parse_language_overrides
from app.services.database.sync_config import (
    insert_git_repository, insert_indexed_path, set_table_language_overrides,
)
import app.services.database as db_service
import app.services.vector_store as vs_service
import app.services.indexing as idx_service
import app.services.search as search_service
import app.services.git_manager as gm_service
from app.services.indexing.git_progress import progress_tracker

logger = logging.getLogger("contextcortex.api")
import sys


_ORIG_SYNC_FN = idx_service.sync_single_git_repo


def _get_sync_fn():
    r_mod = sys.modules.get("app.api.routes")
    if r_mod is not None:
        r_fn = getattr(r_mod, "sync_single_git_repo", None)
        if r_fn is not None and r_fn is not _ORIG_SYNC_FN:
            return r_fn
    return idx_service.sync_single_git_repo


router = APIRouter()

@router.get(
    "/admin/api/repos",
    dependencies=[Depends(require_role(Role.VIEWER))],
)
async def api_get_repos():
    try:
        with db_service.get_db_connection() as conn:
            rows = conn.execute("SELECT * FROM git_repositories ORDER BY id DESC").fetchall()
            result = []
            for r in rows:
                item = dict(r)
                item["language_overrides"] = parse_language_overrides(item.get("language_overrides")) or None
                try:
                    f_count = conn.execute("SELECT COUNT(*) as c FROM indexed_files WHERE repo = ?", (item["name"],)).fetchone()["c"]
                except Exception:
                    f_count = 0
                item["file_count"] = f_count
                result.append(item)
            return result
    except Exception as e:
        logger.error(f"Error fetching repos: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to fetch repositories."})

@router.post(
    "/admin/api/repos",
    dependencies=[Depends(require_role(Role.ADMIN))],
)
async def api_add_repo(repo: RepoConfig):
    if not repo.name or not repo.name.strip() or not repo.url or not repo.url.strip():
        return JSONResponse(status_code=400, content={"error": "Name and URL are required"})

    try:
        effective_provider = gm_service.detect_git_provider(repo.url.strip(), repo.provider)
        with db_service.get_db_connection() as conn:
            lo_dict = parse_language_overrides(repo.language_overrides)
            repo_id = insert_git_repository(conn, repo, effective_provider, json.dumps(lo_dict) if lo_dict else None)

        sync_fn = _get_sync_fn()
        threading.Thread(
            target=sync_fn,
            args=(repo_id,),
            daemon=True,
        ).start()

        return {"status": "success", "id": repo_id}
    except (sqlite3.IntegrityError, SAIntegrityError):
        return JSONResponse(status_code=400, content={"error": f"Repository with name '{repo.name}' already exists"})
    except Exception as e:
        logger.error(f"Error adding repo: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to add repository."})

@router.patch("/admin/api/repos/{repo_id}/auto-sync", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_toggle_repo_auto_sync(repo_id: int, payload: AutoSyncToggleRequest):
    try:
        if not db_service.set_repo_auto_sync(repo_id, payload.auto_sync):
            return JSONResponse(status_code=404, content={"error": f"Repository with ID {repo_id} not found"})
        return {"status": "success", "id": repo_id, "repo_id": repo_id, "auto_sync": payload.auto_sync}
    except Exception as e:
        logger.error(f"Error toggling auto-sync for repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to toggle auto-sync for repository."})

@router.patch("/admin/api/repos/{repo_id}/keep-shallow", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_toggle_repo_keep_shallow(repo_id: int, payload: KeepShallowToggleRequest):
    try:
        with db_service.get_db_connection() as conn:
            res = conn.execute("UPDATE git_repositories SET keep_shallow = ? WHERE id = ?", (1 if payload.keep_shallow else 0, repo_id))
            conn.commit()
            if res.rowcount == 0:
                return JSONResponse(status_code=404, content={"error": f"Repository with ID {repo_id} not found"})
        return {"status": "success", "id": repo_id, "repo_id": repo_id, "keep_shallow": payload.keep_shallow}
    except Exception as e:
        logger.error(f"Error toggling keep-shallow for repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to toggle keep-shallow for repository."})

@router.patch("/admin/api/repos/{repo_id}/retain-commits", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_update_repo_retain_commits(repo_id: int, payload: RetainCommitsRequest):
    try:
        with db_service.get_db_connection() as conn:
            cursor = conn.cursor()
            val = max(0, payload.retain_commits_count)
            res = cursor.execute("UPDATE git_repositories SET retain_commits_count = ? WHERE id = ?", (val, repo_id))
            if res.rowcount == 0:
                return JSONResponse(status_code=404, content={"error": f"Repository with ID {repo_id} not found"})
            if val == 0:
                # Delete any stored commits immediately if retention is disabled
                row = cursor.execute("SELECT name FROM git_repositories WHERE id = ?", (repo_id,)).fetchone()
                if row:
                    cursor.execute("DELETE FROM git_commits WHERE repo = ?", (row["name"],))
            conn.commit()
        return {"status": "success", "id": repo_id, "repo_id": repo_id, "retain_commits_count": val}
    except Exception as e:
        logger.error(f"Error updating retain_commits_count for repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to update retain_commits_count for repository."})

@router.patch("/admin/api/repos/{repo_id}/language-overrides", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_update_repo_language_overrides(repo_id: int, payload: LanguageOverridesRequest):
    try:
        lo_dict = set_table_language_overrides("git_repositories", repo_id, payload.language_overrides)
        if lo_dict is None:
            return JSONResponse(status_code=404, content={"error": f"Repository with ID {repo_id} not found"})
        return {"status": "success", "id": repo_id, "repo_id": repo_id, "language_overrides": lo_dict or None}
    except Exception as e:
        logger.error(f"Error updating language_overrides for repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to update language_overrides for repository."})

@router.post(
    "/admin/api/repos/{repo_id}/sync",
    dependencies=[Depends(require_role(Role.EDITOR))],
)
@router.post(
    "/admin/api/repos/sync/{repo_id}",
    dependencies=[Depends(require_role(Role.EDITOR))],
)
async def api_sync_repo(repo_id: int):
    try:
        with db_service.get_db_connection() as conn:
            row = conn.execute("SELECT * FROM git_repositories WHERE id = ?", (repo_id,)).fetchone()
            if not row:
                return JSONResponse(status_code=404, content={"error": "Repo not found"})
            r = dict(row)

        if getattr(idx_service, "is_repo_sync_running", lambda _: False)(r["id"]):
            return JSONResponse(
                status_code=409,
                content={
                    "status": "already_running",
                    "error": f"Sync already in progress for {r['name']}",
                    "message": f"Sync already in progress for {r['name']}",
                },
            )

        sync_fn = _get_sync_fn()

        def _run_manual_sync(rid: int):
            try:
                sync_fn(rid, force=True)
            except TypeError:
                sync_fn(rid)

        threading.Thread(
            target=_run_manual_sync,
            args=(r["id"],),
            daemon=True,
        ).start()

        return {"status": "success", "repo": r["name"], "message": f"Sync started for {r['name']}"}
    except Exception as e:
        logger.error(f"Error syncing repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to sync repository."})

STREAM_KEEPALIVE_TIMEOUT = 15.0

@router.get(
    "/admin/api/repos/sync-status",
    dependencies=[Depends(require_role(Role.VIEWER))],
)
async def api_get_all_sync_status():
    return progress_tracker.get_snapshot()

@router.get(
    "/admin/api/repos/sync/stream",
    dependencies=[Depends(require_role(Role.VIEWER))],
)
async def api_stream_repo_sync(request: Request):
    queue = progress_tracker.subscribe()

    async def event_generator():
        try:
            init_snapshot = progress_tracker.get_snapshot()
            yield f"event: init\ndata: {json.dumps(init_snapshot)}\n\n"

            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=STREAM_KEEPALIVE_TIMEOUT)
                    evt_type = event.get("type", "progress")
                    yield f"event: {evt_type}\ndata: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive ping\n\n"
                except asyncio.CancelledError:
                    break
        except Exception as e:
            logger.error(f"Error in sync stream: {e}")
        finally:
            progress_tracker.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

@router.get(
    "/admin/api/repos/{repo_id}/sync-status",
    dependencies=[Depends(require_role(Role.VIEWER))],
)
async def api_get_repo_sync_status(repo_id: int):
    snapshot = progress_tracker.get_snapshot(repo_id)
    if not snapshot:
        return JSONResponse(status_code=404, content={"error": f"No active sync job for repo {repo_id}"})
    return snapshot

@router.post(
    "/admin/api/repos/{repo_id}/cancel-sync",
    dependencies=[Depends(require_role(Role.EDITOR))],
)
async def api_cancel_repo_sync(repo_id: int):
    cancelled = progress_tracker.cancel_job(repo_id)
    if not cancelled:
        return JSONResponse(status_code=400, content={"error": f"Repo {repo_id} is not currently syncing"})
    return {"status": "cancelled", "repo_id": repo_id}

_FILE_SCOPED_TABLES = (
    ("indexed_files", "filepath"),
    ("file_summaries", "filepath"),
    ("ast_symbols", "filepath"),
    ("ast_relationships", "source_filepath"),
    ("api_routes", "filepath"),
    ("api_client_calls", "filepath"),
)
_REPO_SCOPED_TABLES = tuple(t for t, _ in _FILE_SCOPED_TABLES) + ("git_commits",)


@router.delete("/admin/api/repos/{repo_id}", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_delete_repo(repo_id: int):
    try:
        with db_service.get_db_connection() as conn:
            row = conn.execute("SELECT name FROM git_repositories WHERE id = ?", (repo_id,)).fetchone()
            if not row:
                return JSONResponse(status_code=404, content={"error": "Repo not found"})
            name = row["name"]

            conn.execute("DELETE FROM git_repositories WHERE id = ?", (repo_id,))
            conn.execute("DELETE FROM system_metadata WHERE key = ?", (f"index_format:git:{repo_id}",))
            for table in _REPO_SCOPED_TABLES:
                try:
                    conn.execute(f"DELETE FROM {table} WHERE repo = ?", (name,))
                except Exception:
                    pass
            conn.commit()

        try:
            store = vs_service.get_vector_store()
            store.delete_by_repo(name)
        except Exception as e:
            logger.error(f"Error removing points from vector database for {name}: {e}")

        try:
            gm_service.cleanup_persistent_repo(name)
        except Exception as e:
            logger.warning(f"Error cleaning persistent clone directory for {name}: {e}")

        return {"status": "success", "name": name, "deleted": name}
    except Exception as e:
        logger.error(f"Error deleting repo {repo_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to delete repository."})

@router.get("/admin/api/paths", dependencies=[Depends(require_role(Role.VIEWER))])
async def api_get_paths():
    try:
        with db_service.get_db_connection() as conn:
            rows = conn.execute("SELECT * FROM indexed_paths ORDER BY id DESC").fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["language_overrides"] = parse_language_overrides(item.get("language_overrides")) or None
                out.append(item)
            return out
    except Exception as e:
        logger.error(f"Error getting paths: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to get paths."})

@router.post("/admin/api/paths", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_add_path(config: LocalPathConfig):
    try:
        raw_path = config.path.strip() if config.path else ""
        if not raw_path or "\x00" in raw_path or any(part == ".." for part in raw_path.replace("\\", "/").split("/")):
            return JSONResponse(status_code=400, content={"error": "Path traversal or invalid path detected."})
        resolved = os.path.normpath(os.path.abspath(raw_path))
        root_dir = os.path.abspath(os.path.sep)
        root_prefix = root_dir if root_dir.endswith(os.path.sep) else root_dir + os.path.sep
        if not (resolved.startswith(root_prefix) or resolved == root_dir):
            return JSONResponse(status_code=400, content={"error": "Path outside authorized filesystem."})
        try:
            if os.path.commonpath([resolved, root_dir]) != root_dir:
                return JSONResponse(status_code=400, content={"error": "Path traversal detected."})
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "Invalid path."})
        if not os.path.exists(resolved):
            return JSONResponse(status_code=400, content={"error": f"Path '{resolved}' does not exist on disk."})

        with db_service.get_db_connection() as conn:
            lo_dict = parse_language_overrides(config.language_overrides)
            path_id = insert_indexed_path(conn, resolved, config, json.dumps(lo_dict) if lo_dict else None)

        threading.Thread(target=idx_service.run_full_indexing).start()
        return {"status": "success", "id": path_id, "path": resolved}
    except (sqlite3.IntegrityError, SAIntegrityError):
        return JSONResponse(status_code=400, content={"error": "Path already indexed"})
    except Exception as e:
        logger.error(f"Error adding path: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to add path."})

@router.patch("/admin/api/paths/{path_id}/language-overrides", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_update_path_language_overrides(path_id: int, payload: LanguageOverridesRequest):
    try:
        lo_dict = set_table_language_overrides("indexed_paths", path_id, payload.language_overrides)
        if lo_dict is None:
            return JSONResponse(status_code=404, content={"error": f"Path with ID {path_id} not found"})
        return {"status": "success", "id": path_id, "language_overrides": lo_dict or None}
    except Exception as e:
        logger.error(f"Error updating language_overrides for path {path_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to update language_overrides for path."})

@router.delete("/admin/api/paths/{path_id}", dependencies=[Depends(require_role(Role.ADMIN))])
async def api_delete_path(path_id: int):
    try:
        with db_service.get_db_connection() as conn:
            row = conn.execute("SELECT path, repo FROM indexed_paths WHERE id = ?", (path_id,)).fetchone()
            if not row:
                return JSONResponse(status_code=404, content={"error": "Path not found"})
            path_val = row["path"]
            repo_val = (row["repo"] or "").strip() if "repo" in row.keys() else ""
            norm_path = (path_val or "").replace("\\", "/").rstrip("/")

            conn.execute("DELETE FROM indexed_paths WHERE id = ?", (path_id,))
            repo_shared = False
            if repo_val:
                rem_paths = conn.execute("SELECT COUNT(*) FROM indexed_paths WHERE repo = ?", (repo_val,)).fetchone()[0]
                try:
                    rem_repos = conn.execute("SELECT COUNT(*) FROM git_repositories WHERE name = ?", (repo_val,)).fetchone()[0]
                except Exception:
                    rem_repos = 0
                repo_shared = (rem_paths + rem_repos) > 0
                if not repo_shared:
                    for table, _ in _FILE_SCOPED_TABLES:
                        try:
                            conn.execute(f"DELETE FROM {table} WHERE repo = ?", (repo_val,))
                        except Exception:
                            pass

            for table, col in _FILE_SCOPED_TABLES:
                try:
                    if norm_path:
                        conn.execute(
                            f"DELETE FROM {table} WHERE {col} = ? OR REPLACE({col}, '\\', '/') = ? OR REPLACE({col}, '\\', '/') LIKE ?",
                            (path_val, norm_path, f"{norm_path}/%"),
                        )
                    else:
                        conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (path_val,))
                except Exception:
                    pass
            conn.commit()

        try:
            store = vs_service.get_vector_store()
            if repo_val and not repo_shared:
                store.delete_by_repo(repo_val)
            store.delete_by_path(norm_path or path_val)
        except Exception as e:
            logger.error(f"Error removing points from vector DB for path {path_val}: {e}")

        return {"status": "success", "path": path_val, "deleted": path_val}
    except Exception as e:
        logger.error(f"Error deleting path {path_id}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to delete path."})

@router.post("/admin/api/sync", dependencies=[Depends(require_role(Role.EDITOR))])
@router.post("/admin/api/reindex", dependencies=[Depends(require_role(Role.EDITOR))])
async def api_trigger_sync(force: bool = False):
    if idx_service.is_indexing():
        return JSONResponse(status_code=409, content={"status": "error", "error": "Indexing in progress", "message": "Indexing is already in progress."})

    kwargs = {"force": True} if force else {}
    threading.Thread(target=idx_service.run_full_indexing, kwargs=kwargs, daemon=True).start()
    return {"status": "success", "force": force, "message": "Background ingestion pipeline dispatched."}

@router.post("/admin/api/search/test", dependencies=[Depends(require_role(Role.VIEWER))])
async def api_test_search(payload: SearchRequest):
    try:
        query = payload.query.strip() if payload.query else ""
        if not query:
            return JSONResponse(status_code=400, content={"error": "Query required"})

        search_mode = (payload.search_mode or "hybrid").lower().strip()
        hits = await asyncio.to_thread(
            search_service.execute_hybrid_search,
            query_text=query, doc_type=payload.type, repo=payload.repo,
            language=payload.language, category=payload.category, tag=payload.tag,
            limit=payload.limit or 6, dense_weight=payload.dense_weight, search_mode=search_mode,
        )
        results = [{
            "score": round(getattr(h, "score", 0.0), 4),
            "dense_score": getattr(h, "dense_score", None),
            "sparse_score": getattr(h, "sparse_score", None),
            "dense_rank": getattr(h, "dense_rank", None),
            "sparse_rank": getattr(h, "sparse_rank", None),
            "payload": getattr(h, "payload", {}),
        } for h in hits]
        return {"query": query, "type": payload.type, "search_mode": search_mode, "dense_weight": payload.dense_weight, "results": results}
    except ValueError as ve:
        logger.warning(f"Vector search rejected due to dimension or configuration error: {ve}")
        return JSONResponse(status_code=400, content={"status": "error", "error": str(ve), "message": str(ve)})
    except Exception as e:
        logger.error(f"Error testing search: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to execute search test.", "message": str(e)})

@router.get("/admin/api/browse", dependencies=[Depends(require_role(Role.VIEWER))])
async def api_browse_dir(path: str = "/"):
    cleaned = path.strip() if path else "/"
    if "\x00" in cleaned or any(part in ("..", ".") for part in cleaned.replace("\\", "/").split("/") if part):
        cleaned = "/"
    resolved = os.path.normpath(os.path.abspath(cleaned))
    root_dir = os.path.abspath(os.path.sep)
    root_prefix = root_dir if root_dir.endswith(os.path.sep) else root_dir + os.path.sep
    if not (resolved.startswith(root_prefix) or resolved == root_dir):
        resolved = root_dir
    try:
        if os.path.commonpath([resolved, root_dir]) != root_dir:
            resolved = root_dir
    except ValueError:
        resolved = root_dir
    if not os.path.exists(resolved):
        resolved = root_dir
    try:
        entries = os.scandir(resolved)
        dirs, files = [], []
        for e in entries:
            if e.name.startswith("."):
                continue
            item = {"name": e.name, "path": os.path.abspath(e.path)}
            (dirs if e.is_dir() else files).append(item)
        dirs.sort(key=lambda x: x["name"].lower())
        files.sort(key=lambda x: x["name"].lower())
        return {
            "current_path": resolved,
            "parent_path": os.path.dirname(resolved) if resolved != "/" else "",
            "directories": dirs,
            "files": files,
        }
    except Exception as e:
        logger.error(f"Error browsing dir {path}: {e}")
        return JSONResponse(status_code=500, content={"error": "Failed to browse directory."})
