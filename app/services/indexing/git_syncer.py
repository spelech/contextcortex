import logging
import math
import os
import threading
import time
from typing import Dict, List, Optional, Tuple

from app.services.indexing.sync_progress_reporter import (
    BatchProgressMonitor, _active_sync_repos, _repo_sync_locks, _repo_sync_locks_guard,
    build_sync_completion_message, compute_eta_seconds, format_eta_suffix, get_active_sync_repos,
    get_repo_sync_lock as _get_repo_lock, has_active_repo_sync, is_repo_sync_running,
    register_active_sync_repo, repo_sync_key as _repo_sync_key, unregister_active_sync_repo,
)


def _mark_repo_cancelled(repo_id: int, repo_name: str, stage_msg: str = "Sync cancelled by user") -> None:
    logger.info(f"Sync cancelled for repo '{repo_name}': {stage_msg}")
    progress_tracker.log(repo_id, "WARN", stage_msg)
    try:
        with db_service.get_db_connection() as conn:
            conn.execute("UPDATE git_repositories SET status = 'error', last_error = ? WHERE id = ?", ("Sync cancelled by user", repo_id))
            conn.commit()
    except Exception:
        pass
    progress_tracker.finish_job(repo_id, "error", "Sync cancelled by user")


import app.services.database as db_service
import app.services.git_manager as gm_service
import app.services.indexing.index_format as index_format
import app.services.indexing.local_syncer as local_syncer
import app.services.indexing.processor as proc_service
import app.services.indexing.state as idx_state
import app.services.vector_store as vs_service
from app.services.text_decoding import read_source_text
from app.services.chunking import *
from app.services.database import *
from app.services.embeddings import *
from app.services.git_manager import *
from app.services.indexing.git_delta_scanner import (
    DEFAULT_SUPPORTED_EXTENSIONS, _BUNDLED_REL_PREFIXES, _IGNORED_DIR_NAMES,
    _should_skip_indexed_file, compute_git_repo_delta, persist_recent_commits, persist_sync_batch,
)
from app.services.indexing.git_progress import progress_tracker
from app.services.indexing.local_syncer import sync_local_paths
from app.services.indexing.processor import (
    compute_text_hash, extract_keywords_from_text, get_chunk_uuid,
    get_dynamic_catalog_description, process_file_content,
)
from app.services.indexing.state import (
    CHUNK_OVERLAP, CHUNK_SIZE, VAULT_PATH,
    ensure_collection, indexing_lock, trigger_list_changed_notification,
)
from app.services.embedding_batcher import telemetry_tracker
from app.services.memory_utils import trim_memory
from app.services.vector_store import VectorStoreManager

logger = logging.getLogger("contextcortex.indexer")


def sync_single_git_repo(repo_id: int, force: bool = False):
    """Ephemeral shallow clone, delta calculation, incremental vector upsert, and immediate disk cleanup.

    Returns True when the repository is synced; a falsy value when the sync failed, was cancelled, or was skipped.
    """
    repo_lock = _get_repo_lock(repo_id)
    if not repo_lock.acquire(blocking=False):
        logger.info(f"Sync already in progress for repo_id={repo_id}; skipping overlapping call.")
        return

    repo_name = f"repo-{repo_id}"
    sync_key = _repo_sync_key(repo_id)
    sync_start = time.time()
    embed_snap_start = telemetry_tracker.get_telemetry_snapshot()
    temp_dir = None
    keep_shallow = False
    try:
        with db_service.get_db_connection() as conn:
            repo_row = conn.execute("SELECT * FROM git_repositories WHERE id = ?", (repo_id,)).fetchone()
        if not repo_row:
            return

        repo_name = repo_row["name"]
        register_active_sync_repo(sync_key, repo_name)
        git_url = repo_row["url"]
        branch = repo_row["branch"] or "main"
        per_repo_token = repo_row["auth_token"]
        per_repo_user = repo_row["auth_user"] if "auth_user" in repo_row.keys() else None
        raw_provider = repo_row["provider"] if "provider" in repo_row.keys() else None
        provider = gm_service.detect_git_provider(git_url, raw_provider)
        keep_shallow = bool(repo_row["keep_shallow"]) if "keep_shallow" in repo_row.keys() and repo_row["keep_shallow"] else False
        retain_commits_count = int(repo_row["retain_commits_count"]) if "retain_commits_count" in repo_row.keys() and repo_row["retain_commits_count"] is not None else 20
        prev_status = repo_row["status"] if "status" in repo_row.keys() else None
        language_overrides = parse_language_overrides(repo_row["language_overrides"]) if "language_overrides" in repo_row.keys() else {}

        progress_tracker.get_or_create_job(repo_id, repo_name)

        effective_token, effective_user, token_source = db_service.get_effective_git_token(
            git_url, override_token=per_repo_token, override_user=per_repo_user, provider=provider,
        )
        safe_url = gm_service.sanitize_url_for_logging(git_url)

        target_dir = gm_service.get_persistent_repo_dir(repo_name) if keep_shallow else None
        persistent_dir_valid = True
        if keep_shallow and target_dir:
            is_valid_fn = getattr(gm_service, "is_valid_git_repo", None)
            persistent_dir_valid = is_valid_fn(target_dir) if callable(is_valid_fn) else os.path.isdir(os.path.join(target_dir, ".git"))

        # Stage 1: Connecting & Remote Check
        progress_tracker.update_step(repo_id, 1, "Checking Remote Repository Ref", pct=10)
        progress_tracker.log(repo_id, "INFO", f"Checking remote ref for '{repo_name}' ({safe_url})...")
        logger.info(f"Checking remote status for Git repo '{repo_name}' ({git_url}, provider: {provider or 'auto'}, auth: {token_source})...")
        remote_sha = gm_service.get_remote_head_sha(git_url, branch, token=effective_token, username=effective_user, provider=provider)
        if not force and prev_status != "error" and persistent_dir_valid and remote_sha and repo_row["commit_sha"] == remote_sha:
            msg = f"Repo '{repo_name}' already up-to-date at commit {remote_sha[:8]}. Skipping clone."
            logger.info(msg)
            progress_tracker.log(repo_id, "INFO", msg)
            with db_service.get_db_connection() as conn:
                conn.execute("UPDATE git_repositories SET status = 'synced', last_synced = CURRENT_TIMESTAMP WHERE id = ?", (repo_id,))
                conn.commit()
            progress_tracker.finish_job(repo_id, "synced")
            return True

        if progress_tracker.is_cancelled(repo_id):
            _mark_repo_cancelled(repo_id, repo_name)
            return

        # Stage 2: Shallow Cloning
        with db_service.get_db_connection() as conn:
            conn.execute("UPDATE git_repositories SET status = 'syncing' WHERE id = ?", (repo_id,))
            conn.commit()

        clone_mode_label = f"persistent storage ({target_dir})" if keep_shallow else "ephemeral directory"
        clone_depth = max(1, retain_commits_count) if retain_commits_count > 0 else 1
        progress_tracker.update_step(repo_id, 2, "Shallow Cloning Repository", pct=25)
        progress_tracker.log(repo_id, "INFO", f"Cloning branch '{branch}' (depth {clone_depth}) to {clone_mode_label}...")

        clone_start = time.time()
        clone_res = gm_service.shallow_clone_repo(
            git_url, branch, token=effective_token, username=effective_user,
            provider=provider, repo_id=str(repo_id), target_dir=target_dir, depth=clone_depth,
        )
        temp_dir, commit_sha, err = clone_res.temp_dir, clone_res.commit_sha, clone_res.error

        if err or not temp_dir:
            err_msg = f"Failed to clone repo '{repo_name}': {err}"
            logger.error(err_msg)
            progress_tracker.log(repo_id, "ERROR", err_msg)
            with db_service.get_db_connection() as conn:
                conn.execute("UPDATE git_repositories SET status = 'error', last_error = ? WHERE id = ?", (err or "Unknown clone error", repo_id))
                conn.commit()
            progress_tracker.finish_job(repo_id, "error", err or "Unknown clone error")
            return

        clone_duration = round(time.time() - clone_start, 2)
        progress_tracker.log(repo_id, "INFO", f"Cloned successfully in {clone_duration}s (@ {commit_sha[:8] if commit_sha else 'head'})")

        if progress_tracker.is_cancelled(repo_id):
            _mark_repo_cancelled(repo_id, repo_name, "Sync cancelled by user")
            return

        try:
            with db_service.get_db_connection() as conn:
                recent_commits = gm_service.extract_recent_commits(temp_dir, limit=retain_commits_count) if retain_commits_count > 0 else []
                persist_recent_commits(conn, repo_name, recent_commits, retain_commits_count)
        except Exception as ce:
            logger.error(f"Error extracting/pruning commits for repo '{repo_name}': {ce}")

        # Stage 3: Computing File Delta & Scanning
        progress_tracker.update_step(repo_id, 3, "Computing File Delta & Scanning", pct=40)
        try:
            added_files, modified_files, deleted_filepaths, unchanged_files = compute_git_repo_delta(
                temp_dir, repo_name, force=force, language_overrides=language_overrides or None
            )
        except TypeError:
            added_files, modified_files, deleted_filepaths, unchanged_files = compute_git_repo_delta(temp_dir, repo_name)
        total_delta = len(added_files) + len(modified_files) + len(deleted_filepaths)
        delta_msg = (
            f"Delta computed: +{len(added_files)} added, ~{len(modified_files)} modified, "
            f"-{len(deleted_filepaths)} deleted, {len(unchanged_files)} unchanged"
        )
        logger.info(
            f"Git delta computed for '{repo_name}': {len(added_files)} added, "
            f"{len(modified_files)} modified, {len(deleted_filepaths)} deleted, {len(unchanged_files)} unchanged"
        )
        progress_tracker.log(repo_id, "INFO", delta_msg)

        covered_all_files = bool(force or not repo_row["commit_sha"] or not unchanged_files)

        if total_delta == 0:
            msg = f"Repo '{repo_name}' delta is empty (all {len(unchanged_files)} files unchanged). Updating commit SHA."
            logger.info(msg)
            progress_tracker.log(repo_id, "INFO", msg)
            with db_service.get_db_connection() as conn:
                conn.execute(
                    "UPDATE git_repositories SET status = 'synced', last_error = NULL, commit_sha = ?, last_synced = CURRENT_TIMESTAMP WHERE id = ?",
                    (commit_sha, repo_id),
                )
                conn.commit()
            if covered_all_files:
                index_format.mark_current(f"git:{repo_id}", index_format.current_fingerprint())
            progress_tracker.finish_job(repo_id, "synced")
            idx_state.trigger_list_changed_notification()
            return True

        if progress_tracker.is_cancelled(repo_id):
            _mark_repo_cancelled(repo_id, repo_name, "Sync cancelled by user")
            return

        store = vs_service.get_vector_store()
        # Only remove genuinely deleted files up front; modified files keep their old chunks
        # and relational rows searchable until each batch replaces them in the persist stage.
        for fpath in deleted_filepaths:
            try:
                store.delete_by_path(fpath)
            except Exception as qe:
                logger.error(f"Error deleting vector for {fpath}: {qe}")

        from app.services.indexing.channel_pipeline import BoundedChannel, ChannelIngestionPipeline, ParsedFileItem
        from app.services.indexing.db_write_channel import submit_db_write

        if deleted_filepaths:
            def _clean_deleted_paths() -> None:
                with db_service.get_db_connection() as conn:
                    for fpath in deleted_filepaths:
                        for tbl, col in (
                            ("ast_symbols", "filepath"), ("ast_relationships", "source_filepath"),
                            ("api_routes", "filepath"), ("api_client_calls", "filepath"),
                            ("file_summaries", "filepath"), ("indexed_files", "filepath"),
                        ):
                            conn.execute(f"DELETE FROM {tbl} WHERE {col} = ?", (fpath,))
                    conn.commit()

            submit_db_write(_clean_deleted_paths)

        files_to_sync = added_files + modified_files
        total_files = len(files_to_sync)
        logger.info(f"Ingesting {total_files} added/modified files for repo '{repo_name}'...")
        progress_tracker.log(repo_id, "INFO", f"Ingesting {total_files} added/modified files...")

        try:
            from app.services.chunking.csharp_route_attributes import cache_repo_csharp_attributes

            cache_repo_csharp_attributes(repo_name, temp_dir)
        except Exception:
            pass

        BATCH_SIZE = 25
        total_batches = max(1, math.ceil(total_files / BATCH_SIZE))
        ingest_start = time.time()
        total_vectors_count = 0
        total_symbols_count = 0
        persisted_files_count = 0
        parsed_files_count = 0
        batch_counter = 0
        active_monitor: List[Optional[BatchProgressMonitor]] = [None]
        was_cancelled = False

        def _produce_parsed_files(channel: BoundedChannel[ParsedFileItem]) -> None:
            nonlocal was_cancelled, parsed_files_count
            for idx, full_path in enumerate(files_to_sync):
                if channel.is_closed:
                    return
                if progress_tracker.is_cancelled(repo_id):
                    logger.info(f"Sync cancelled for repo '{repo_name}' during file ingestion at file {idx + 1}/{total_files}")
                    progress_tracker.log(repo_id, "WARN", f"Sync cancelled by user at file {idx + 1}/{total_files}")
                    was_cancelled = True
                    channel.cancel()
                    return

                rel_path = os.path.relpath(full_path, temp_dir).replace("\\", "/")
                parsed_files_count = idx + 1
                progress_tracker.update_step(
                    repo_id, 4, f"Parsed {parsed_files_count}/{total_files}",
                    current_file=rel_path, parsed_file=rel_path, parsed=parsed_files_count, total=total_files,
                )
                db_filepath = f"{repo_name}://{rel_path}"

                try:
                    content = read_source_text(full_path)
                    file_hash = proc_service.compute_text_hash(content)
                    lang = detect_language(rel_path, content=content, language_overrides=language_overrides or None)
                    doc_type = "code" if is_code_file(rel_path, language=lang) else "doc"

                    try:
                        points, symbols, summary_tuple, rels, routes, calls = proc_service.process_file_content(
                            filepath=db_filepath, rel_path=rel_path, content=content, repo=repo_name,
                            doc_type=doc_type, git_url=git_url, commit_sha=commit_sha, provider=provider,
                            embed=False, language=lang, language_overrides=language_overrides or None,
                        )
                    except TypeError:
                        points, symbols, summary_tuple, rels, routes, calls = proc_service.process_file_content(
                            filepath=db_filepath, rel_path=rel_path, content=content, repo=repo_name,
                            doc_type=doc_type, git_url=git_url, commit_sha=commit_sha, provider=provider,
                        )

                    if progress_tracker.is_cancelled(repo_id):
                        logger.info(f"Sync cancelled for repo '{repo_name}' during file ingestion at file {idx + 1}/{total_files}")
                        progress_tracker.log(repo_id, "WARN", f"Sync cancelled by user at file {idx + 1}/{total_files}")
                        was_cancelled = True
                        channel.cancel()
                        return

                    if not channel.write(ParsedFileItem(
                        filepath=db_filepath, rel_path=rel_path, repo=repo_name, points=points,
                        symbols=symbols, summary_tuple=summary_tuple, relationships=rels,
                        routes=routes, calls=calls,
                        indexed_file_row=(db_filepath, repo_name, doc_type, lang, commit_sha, 0.0, file_hash),
                    )):
                        return
                except Exception as fe:
                    if channel.is_closed or progress_tracker.is_cancelled(repo_id):
                        return
                    logger.error(f"Error parsing file {rel_path} in repo '{repo_name}': {fe}")
                    progress_tracker.log(repo_id, "ERROR", f"Error parsing {rel_path}: {fe}")

        def _batch_lifecycle(event: str, batch_items: list[ParsedFileItem], _unseen: int) -> None:
            nonlocal batch_counter
            if event == "batch_start":
                batch_counter += 1
                f_start = persisted_files_count + 1
                f_end = min(total_files, persisted_files_count + len(batch_items))
                active_monitor[0] = BatchProgressMonitor(
                    repo_id=repo_id, batch_index=batch_counter, total_batches=total_batches,
                    file_start=f_start, file_end=f_end, items=batch_items,
                    log=logger, tracker=progress_tracker,
                )
            elif event == "embed_done" and active_monitor[0] is not None:
                active_monitor[0].set_phase("vector_upsert")
            elif event == "batch_end" and active_monitor[0] is not None:
                active_monitor[0].finish()
                active_monitor[0] = None

        def _persist_parsed_batch(batch_items: list[ParsedFileItem]) -> None:
            nonlocal total_vectors_count, total_symbols_count, persisted_files_count
            batch_points, batch_symbols, batch_routes, batch_calls = [], [], [], []
            batch_summaries, batch_relationships, batch_indexed_files = [], [], []
            for item in batch_items:
                batch_points.extend(item.points)
                batch_symbols.extend(item.symbols)
                batch_routes.extend(item.routes)
                batch_calls.extend(item.calls)
                if item.summary_tuple is not None:
                    batch_summaries.append(item.summary_tuple)
                batch_relationships.extend(item.relationships)
                if item.indexed_file_row is not None:
                    batch_indexed_files.append(item.indexed_file_row)

            if active_monitor[0] is not None:
                active_monitor[0].set_phase("vector_upsert")
            for item in batch_items:
                try:
                    store.delete_by_path(item.filepath)
                except Exception as qe:
                    logger.error(f"Error deleting prior vectors for {item.filepath}: {qe}")

            if batch_points:
                upsert_ok = store.upsert_documents(batch_points)
                if not upsert_ok:
                    logger.error(f"Failed to upsert points to vector store during git indexing for repo '{repo_name}'.")
                    raise RuntimeError(f"Vector store upsert failed during git indexing for repo '{repo_name}'")
                total_vectors_count += len(batch_points)

            if active_monitor[0] is not None:
                active_monitor[0].set_phase("relational_write")

            def _write_relational_batch() -> int:
                with db_service.get_db_connection() as conn:
                    return persist_sync_batch(
                        conn, batch_indexed_files, batch_summaries, batch_symbols,
                        batch_relationships, batch_routes, batch_calls,
                    )

            total_symbols_count += submit_db_write(_write_relational_batch)

            ingest_elapsed = max(0.001, time.time() - ingest_start)
            for item in batch_items:
                persisted_files_count += 1
                eta_sec = compute_eta_seconds(persisted_files_count, total_files, ingest_elapsed)
                progress_tracker.log(
                    repo_id, "INFO",
                    f"[{persisted_files_count}/{total_files}] Ingested {item.rel_path} (+{len(item.points)} chunks, +{len(item.symbols)} symbols)",
                )
                if persisted_files_count % 10 == 0 or persisted_files_count == total_files:
                    pct = int((persisted_files_count / total_files) * 100) if total_files > 0 else 100
                    eta_str = format_eta_suffix(eta_sec)
                    parsed_note = f", parsed {parsed_files_count}/{total_files}" if parsed_files_count > persisted_files_count else ""
                    logger.info(
                        f"[{persisted_files_count}/{total_files}] ({pct}%{eta_str}{parsed_note}) "
                        f"Ingested {item.rel_path} (+{len(item.points)} chunks, +{len(item.symbols)} symbols)"
                    )

            if batch_items:
                eta_sec = compute_eta_seconds(persisted_files_count, total_files, max(0.001, time.time() - ingest_start))
                progress_tracker.update_step(
                    repo_id, 4, f"Ingested {persisted_files_count}/{total_files}",
                    current_file=batch_items[-1].rel_path, processed=persisted_files_count,
                    total=total_files, eta_seconds=eta_sec, chunks_from_cache=pipeline.chunks_from_cache,
                )

            trim_memory()

        pipeline = ChannelIngestionPipeline(
            persist_batch_fn=_persist_parsed_batch,
            file_batch_size=BATCH_SIZE,
            batch_lifecycle_hook=_batch_lifecycle,
        )
        pipeline.run(_produce_parsed_files)
        if was_cancelled or progress_tracker.is_cancelled(repo_id):
            _mark_repo_cancelled(repo_id, repo_name, "Sync cancelled by user")
            return

        # Stage 5: Vector Indexing & Cleanup
        progress_tracker.update_step(repo_id, 5, "Upserting Embeddings & Finalizing", pct=90)
        with db_service.get_db_connection() as conn:
            conn.execute(
                "UPDATE git_repositories SET status = 'synced', last_error = NULL, commit_sha = ?, last_synced = CURRENT_TIMESTAMP WHERE id = ?",
                (commit_sha, repo_id),
            )
            conn.commit()
        if covered_all_files:
            index_format.mark_current(f"git:{repo_id}", index_format.current_fingerprint())

        success_msg = build_sync_completion_message(
            repo_name=repo_name, commit_sha=commit_sha, sync_start=sync_start,
            clone_seconds=clone_duration, ingest_start=ingest_start,
            embed_snap_start=embed_snap_start, pipeline=pipeline,
            added_count=len(added_files), modified_count=len(modified_files),
            deleted_count=len(deleted_filepaths), total_vectors=total_vectors_count,
            total_symbols=total_symbols_count,
        )
        logger.info(success_msg)
        progress_tracker.log(repo_id, "INFO", success_msg)
        progress_tracker.finish_job(repo_id, "synced")
        idx_state.trigger_list_changed_notification()
        return True

    except Exception as e:
        logger.error(f"Unexpected error during repo sync for '{repo_name}': {e}")
        progress_tracker.log(repo_id, "ERROR", f"Sync failed: {str(e)}")
        progress_tracker.finish_job(repo_id, "error", str(e))
        try:
            with db_service.get_db_connection() as conn:
                conn.execute("UPDATE git_repositories SET status = 'error', last_error = ? WHERE id = ?", (str(e), repo_id))
                conn.commit()
        except Exception:
            pass
    finally:
        unregister_active_sync_repo(sync_key)
        if not keep_shallow and temp_dir:
            gm_service.cleanup_repo_dir(temp_dir)
        elif keep_shallow and temp_dir:
            logger.info(f"Retained persistent shallow copy for repo '{repo_name}' at {temp_dir}")
        repo_lock.release()
        trim_memory()


def _sync_all_sources(force: bool = False) -> None:
    """Syncs local paths and enabled Git repos. A source whose index format fingerprint is
    missing or old is reprocessed in full once; its fingerprint is stored after a successful sync."""
    fingerprint = index_format.current_fingerprint()

    local_force = force or index_format.is_stale("local", fingerprint)
    if local_force and not force:
        logger.info("Index format changed for local paths. Reprocessing all local files.")
    if local_syncer.sync_local_paths(force=local_force) is not False and local_force:
        index_format.mark_current("local", fingerprint)

    with db_service.get_db_connection() as conn:
        git_repos = conn.execute("SELECT id FROM git_repositories WHERE enabled = 1").fetchall()
    for gr in git_repos:
        source = f"git:{gr['id']}"
        repo_force = force or index_format.is_stale(source, fingerprint)
        if repo_force and not force:
            logger.info(f"Index format changed for Git repo id={gr['id']}. Reprocessing all files.")
        if sync_single_git_repo(gr["id"], force=repo_force) and repo_force:
            index_format.mark_current(source, fingerprint)


def run_full_indexing(force: bool = False):
    if not indexing_lock.acquire(blocking=False):
        logger.warning("Indexing already running. Skipping duplicate call.")
        return False
    try:
        idx_state.ensure_collection()
        _sync_all_sources(force=force)

        import datetime
        set_metadata("last_indexed", datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        idx_state.trigger_list_changed_notification()
        return True
    except Exception as e:
        logger.error(f"Error during full indexing: {e}")
        return False
    finally:
        indexing_lock.release()
        trim_memory()


VectorStoreManager.register_reindex_callback(run_full_indexing)
