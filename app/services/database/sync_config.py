import logging
import re
import sqlite3
from typing import Optional, List, Dict, Any
from app.services.database.connection import get_db_connection, get_metadata, set_metadata
from app.services.database.engine import is_postgres

logger = logging.getLogger("contextcortex.db")

def get_auto_sync_interval() -> int:
    try:
        val = get_metadata("auto_sync_interval_mins", "15")
        return int(val)
    except (ValueError, TypeError):
        return 15

def set_auto_sync_interval(interval_mins: int) -> None:
    set_metadata("auto_sync_interval_mins", str(max(0, interval_mins)))

def get_global_webhook_secret() -> Optional[str]:
    sec = get_metadata("global_webhook_secret", "")
    return sec.strip() if sec and sec.strip() else None

def set_global_webhook_secret(secret: Optional[str]) -> None:
    set_metadata("global_webhook_secret", secret.strip() if secret else "")

def set_repo_auto_sync(repo_id: int, enabled: bool) -> bool:
    with get_db_connection() as conn:
        res = conn.execute("UPDATE git_repositories SET auto_sync = ? WHERE id = ?", (1 if enabled else 0, repo_id))
        conn.commit()
        return res.rowcount > 0

def list_auto_sync_repos() -> List[Dict[str, Any]]:
    with get_db_connection() as conn:
        rows = conn.execute("SELECT id, name, url, branch, commit_sha, auth_token, auth_user, provider, auto_sync, webhook_secret FROM git_repositories WHERE auto_sync = 1").fetchall()
        return [dict(r) for r in rows]


def _is_postgres_conn(conn: Any) -> bool:
    if isinstance(conn, sqlite3.Connection):
        return False
    engine = getattr(conn, "_engine", None) or getattr(conn, "engine", None)
    dialect_name = getattr(getattr(engine, "dialect", None), "name", None)
    if isinstance(dialect_name, str):
        return dialect_name == "postgresql"
    conn_dialect_name = getattr(getattr(conn, "dialect", None), "name", None)
    if isinstance(conn_dialect_name, str):
        return conn_dialect_name == "postgresql"
    if "Postgres" in type(conn).__name__:
        return True
    return is_postgres()


def table_has_column(conn: Any, table: str, column: str) -> bool:
    """Checks whether `column` exists on `table` (works on SQLite and PostgreSQL)."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        raise ValueError(f"Invalid table name: {table}")

    if _is_postgres_conn(conn):
        try:
            row = conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = ANY(current_schemas(false)) "
                "AND table_name = ? AND column_name = ?",
                (table, column),
            ).fetchone()
            return row is not None
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            return False

    try:
        cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        return column in cols
    except Exception:
        return False


def set_table_language_overrides(table: str, row_id: int, overrides: Any) -> Optional[Dict[str, str]]:
    """Persists normalized `language_overrides` JSON on `git_repositories` or `indexed_paths`. Returns None if row not found."""
    import json
    from app.services.chunking.tree_sitter_loader import parse_language_overrides

    if table not in ("git_repositories", "indexed_paths"):
        raise ValueError(f"Unsupported table: {table}")
    lo_dict = parse_language_overrides(overrides)
    lo_json = json.dumps(lo_dict) if lo_dict else None
    with get_db_connection() as conn:
        if not table_has_column(conn, table, "language_overrides"):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN language_overrides TEXT")
        res = conn.execute(f"UPDATE {table} SET language_overrides = ? WHERE id = ?", (lo_json, row_id))
        conn.commit()
        if res.rowcount == 0:
            return None
    return lo_dict


def insert_git_repository(conn: Any, repo: Any, effective_provider: str, lo_json: Optional[str]) -> int:
    cursor = conn.cursor()
    retain_count = repo.retain_commits_count if repo.retain_commits_count is not None else 20
    cols = "name, url, branch, auth_token, provider, auth_user, auto_sync, keep_shallow, retain_commits_count, webhook_secret"
    vals = [
        repo.name.strip(), repo.url.strip(), repo.branch or "main", repo.auth_token, effective_provider,
        repo.auth_user, 1 if repo.auto_sync else 0, 1 if repo.keep_shallow else 0, max(0, retain_count), repo.webhook_secret,
    ]
    if table_has_column(conn, "git_repositories", "language_overrides"):
        cols += ", language_overrides"
        vals.append(lo_json)
    placeholders = ", ".join("?" for _ in vals)
    cursor.execute(f"INSERT INTO git_repositories ({cols}) VALUES ({placeholders})", vals)
    conn.commit()
    return cursor.lastrowid


def insert_indexed_path(conn: Any, resolved: str, config: Any, lo_json: Optional[str]) -> int:
    cursor = conn.cursor()
    cols = "path, type, recursive, category, repo"
    vals = [resolved, config.type, 1 if config.recursive else 0, config.category, config.repo or "local"]
    if table_has_column(conn, "indexed_paths", "language_overrides"):
        cols += ", language_overrides"
        vals.append(lo_json)
    placeholders = ", ".join("?" for _ in vals)
    cursor.execute(f"INSERT INTO indexed_paths ({cols}) VALUES ({placeholders})", vals)
    conn.commit()
    return cursor.lastrowid
