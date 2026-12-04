import json
import os
import sqlite3
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

import app.services.database as db_service
import app.services.database.sync_config as sync_config
from app.services.database.engine import dispose_global_engine
from app.services.database.postgres_compat import PostgresConnectionAdapter
from main import app


class _FakePgTransactionAbortedError(Exception):
    """Simulates psycopg.errors.InFailedSqlTransaction."""


class _FakePgSyntaxError(Exception):
    """Simulates psycopg.errors.SyntaxError on SQLite-only statements like PRAGMA."""


class _FakePgMappingsResult:
    def __init__(self, rows, rowcount=0):
        self._rows = rows
        self.rowcount = rowcount

    def mappings(self):
        return self

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _SimulatedPgSaConnection:
    """
    SQLite-backed fake SQLAlchemy Connection that enforces PostgreSQL transaction
    and query semantics:
    - Any SQL error (including PRAGMA) puts the transaction in aborted state,
      raising InFailedSqlTransaction on all later executes until rollback().
    - Only accepts named parameters (:p1, ...) from SQLAlchemy text(), not '?' placeholders.
    - Answers information_schema.columns using PRAGMA table_info under the hood.
    - Supports RETURNING id on INSERT.
    """

    def __init__(self, sqlite_path: str):
        self._raw = sqlite3.connect(sqlite_path)
        self._raw.row_factory = sqlite3.Row
        self.aborted = False
        self.executed_sqls = []

    def _to_qmark(self, sql: str, params):
        if not params or not isinstance(params, dict):
            return sql, ()
        import re

        ordered = []

        def _repl(match):
            key = match.group(1)
            ordered.append(params[key])
            return "?"

        qsql = re.sub(r":([A-Za-z_][A-Za-z0-9_]*)", _repl, sql)
        return qsql, tuple(ordered)

    def execute(self, stmt, params=None):
        sql = getattr(stmt, "text", str(stmt))
        self.executed_sqls.append(sql)

        if self.aborted:
            raise _FakePgTransactionAbortedError(
                "current transaction is aborted, commands ignored until end of transaction block"
            )

        upper = sql.strip().upper()
        if upper.startswith("PRAGMA"):
            self.aborted = True
            raise _FakePgSyntaxError('syntax error at or near "PRAGMA"')

        if "INFORMATION_SCHEMA.COLUMNS" in upper:
            qsql, qparams = self._to_qmark(sql, params)
            # qparams: (table_name, column_name)
            table_name, column_name = qparams[-2], qparams[-1]
            cols = [r["name"] for r in self._raw.execute(f"PRAGMA table_info({table_name})").fetchall()]
            rows = [{"column_name": column_name}] if column_name in cols else []
            return _FakePgMappingsResult(rows, rowcount=len(rows))

        qsql, qparams = self._to_qmark(sql, params)
        returning_id = "RETURNING ID" in upper
        if returning_id:
            import re

            qsql = re.sub(r"\s+RETURNING\s+id\s*;?\s*$", "", qsql, flags=re.IGNORECASE)

        try:
            cur = self._raw.execute(qsql, qparams)
        except sqlite3.IntegrityError as exc:
            self.aborted = True
            raise IntegrityError(qsql, qparams, exc) from exc
        except Exception:
            self.aborted = True
            raise

        if returning_id:
            rows = [{"id": cur.lastrowid}]
            return _FakePgMappingsResult(rows, rowcount=cur.rowcount)

        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        return _FakePgMappingsResult(rows, rowcount=cur.rowcount)

    def commit(self):
        if self.aborted:
            raise _FakePgTransactionAbortedError("transaction is aborted")
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()
        self.aborted = False

    def close(self):
        self._raw.close()


class _FakePgEngine:
    class _Dialect:
        name = "postgresql"

    dialect = _Dialect()

    def __init__(self, sqlite_path: str):
        self.sqlite_path = sqlite_path
        self.connections = []

    def connect(self):
        conn = _SimulatedPgSaConnection(self.sqlite_path)
        self.connections.append(conn)
        return conn


def _init_sqlite_mirror_schema(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE git_repositories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            url TEXT NOT NULL,
            branch TEXT DEFAULT 'main',
            commit_sha TEXT,
            auth_token TEXT,
            provider TEXT DEFAULT 'github',
            auth_user TEXT,
            enabled INTEGER DEFAULT 1,
            auto_sync INTEGER DEFAULT 1,
            keep_shallow INTEGER DEFAULT 0,
            retain_commits_count INTEGER DEFAULT 20,
            webhook_secret TEXT,
            language_overrides TEXT,
            status TEXT DEFAULT 'pending',
            last_error TEXT,
            last_synced TEXT,
            added_at TEXT
        );
        CREATE TABLE indexed_paths (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            type TEXT,
            recursive INTEGER DEFAULT 1,
            enabled INTEGER DEFAULT 1,
            category TEXT,
            repo TEXT DEFAULT 'local',
            language_overrides TEXT,
            added_at TEXT
        );
        CREATE TABLE indexed_files (
            filepath TEXT PRIMARY KEY,
            repo TEXT DEFAULT 'local'
        );
        """
    )
    conn.commit()
    conn.close()


def test_248_simulated_postgres_add_repo_and_path_without_pragma_abort(tmp_path, monkeypatch):
    """
    Reproduces issue #248 on a simulated PostgreSQL connection where PRAGMA aborts
    the transaction, verifying POST /admin/api/repos, POST /admin/api/paths, and
    PATCH language-overrides succeed with and without language_overrides.
    """
    db_path = str(tmp_path / "pg_sim.db")
    _init_sqlite_mirror_schema(db_path)
    fake_engine = _FakePgEngine(db_path)

    def _fake_get_db_connection():
        return PostgresConnectionAdapter(sa_conn=fake_engine.connect(), engine=fake_engine)

    monkeypatch.setattr(db_service, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(sync_config, "get_db_connection", _fake_get_db_connection)

    local_dir_plain = tmp_path / "workspace_plain"
    local_dir_plain.mkdir()
    local_dir_ov = tmp_path / "workspace_ov"
    local_dir_ov.mkdir()

    client = TestClient(app)
    with patch("app.services.indexing.sync_single_git_repo"), patch("app.services.indexing.run_full_indexing"):
        # 1. Add git repo without language_overrides
        res_repo_plain = client.post(
            "/admin/api/repos",
            json={"name": "repo-plain", "url": "https://github.com/example/plain.git"},
        )
        assert res_repo_plain.status_code == 200, res_repo_plain.text
        repo_plain_id = res_repo_plain.json()["id"]

        # 2. Add git repo with language_overrides
        res_repo_ov = client.post(
            "/admin/api/repos",
            json={
                "name": "repo-ov",
                "url": "https://github.com/example/ov.git",
                "language_overrides": {"PROD.SOURCE/*": "cobol"},
            },
        )
        assert res_repo_ov.status_code == 200, res_repo_ov.text
        repo_ov_id = res_repo_ov.json()["id"]

        # 3. Duplicate repo returns 400 rather than 500
        res_repo_dup = client.post(
            "/admin/api/repos",
            json={"name": "repo-plain", "url": "https://github.com/example/plain.git"},
        )
        assert res_repo_dup.status_code == 400

        # 4. PATCH repo language-overrides
        res_repo_patch = client.patch(
            f"/admin/api/repos/{repo_plain_id}/language-overrides",
            json={"language_overrides": {"PROD.JCL/*": "jcl"}},
        )
        assert res_repo_patch.status_code == 200, res_repo_patch.text
        assert res_repo_patch.json()["language_overrides"] == {"PROD.JCL/*": "jcl"}

        # 5. Add local path without language_overrides
        res_path_plain = client.post(
            "/admin/api/paths",
            json={"path": str(local_dir_plain), "repo": "local-plain", "type": "directory"},
        )
        assert res_path_plain.status_code == 200, res_path_plain.text
        path_plain_id = res_path_plain.json()["id"]

        # 6. Add local path with language_overrides
        res_path_ov = client.post(
            "/admin/api/paths",
            json={
                "path": str(local_dir_ov),
                "repo": "local-ov",
                "type": "directory",
                "language_overrides": {"COPYLIB/*": "cobol"},
            },
        )
        assert res_path_ov.status_code == 200, res_path_ov.text

        # 7. Duplicate path returns 400 rather than 500
        res_path_dup = client.post(
            "/admin/api/paths",
            json={"path": str(local_dir_plain), "repo": "local-plain", "type": "directory"},
        )
        assert res_path_dup.status_code == 400

        # 8. PATCH path language-overrides
        res_path_patch = client.patch(
            f"/admin/api/paths/{path_plain_id}/language-overrides",
            json={"language_overrides": {"*.cpy": "cobol"}},
        )
        assert res_path_patch.status_code == 200, res_path_patch.text
        assert res_path_patch.json()["language_overrides"] == {"*.cpy": "cobol"}

    # Ensure PRAGMA was never sent to PostgreSQL
    all_sqls = [sql for c in fake_engine.connections for sql in c.executed_sqls]
    assert not any(sql.strip().upper().startswith("PRAGMA") for sql in all_sqls)

    # Verify persisted rows
    repos_res = client.get("/admin/api/repos")
    assert repos_res.status_code == 200
    repos_by_id = {r["id"]: r for r in repos_res.json()}
    assert repos_by_id[repo_plain_id]["language_overrides"] == {"PROD.JCL/*": "jcl"}
    assert repos_by_id[repo_ov_id]["language_overrides"] == {"PROD.SOURCE/*": "cobol"}

    paths_res = client.get("/admin/api/paths")
    assert paths_res.status_code == 200
    paths_by_id = {p["id"]: p for p in paths_res.json()}
    assert paths_by_id[path_plain_id]["language_overrides"] == {"*.cpy": "cobol"}


@pytest.fixture
def native_postgres_repo_db(monkeypatch, tmp_path):
    database_url = os.getenv("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("TEST_POSTGRES_URL is required for native PostgreSQL tests")

    schema = f"repo_add_{uuid.uuid4().hex}"
    admin_engine = create_engine(database_url)
    with admin_engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    isolated_url = make_url(database_url).update_query_dict(
        {"options": f"-csearch_path={schema},public"}
    )
    monkeypatch.setenv("DATABASE_URL", isolated_url.render_as_string(hide_password=False))
    dispose_global_engine()
    try:
        db_service.init_db(vault_path=str(tmp_path))
        yield
    finally:
        dispose_global_engine()
        with admin_engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin_engine.dispose()


def test_248_native_postgres_add_repo_and_path(native_postgres_repo_db, tmp_path):
    """Integration test against real PostgreSQL when TEST_POSTGRES_URL is set."""
    local_plain = tmp_path / "pg_plain"
    local_plain.mkdir()
    local_ov = tmp_path / "pg_ov"
    local_ov.mkdir()

    client = TestClient(app)
    with patch("app.services.indexing.sync_single_git_repo"), patch("app.services.indexing.run_full_indexing"):
        r1 = client.post(
            "/admin/api/repos",
            json={"name": "pg-repo-plain", "url": "https://github.com/example/pg-plain.git"},
        )
        assert r1.status_code == 200, r1.text

        r2 = client.post(
            "/admin/api/repos",
            json={
                "name": "pg-repo-ov",
                "url": "https://github.com/example/pg-ov.git",
                "language_overrides": {"PROD.SOURCE/*": "cobol"},
            },
        )
        assert r2.status_code == 200, r2.text

        r_dup = client.post(
            "/admin/api/repos",
            json={"name": "pg-repo-plain", "url": "https://github.com/example/pg-plain.git"},
        )
        assert r_dup.status_code == 400

        p1 = client.post(
            "/admin/api/paths",
            json={"path": str(local_plain), "repo": "pg-local-plain", "type": "directory"},
        )
        assert p1.status_code == 200, p1.text

        p2 = client.post(
            "/admin/api/paths",
            json={
                "path": str(local_ov),
                "repo": "pg-local-ov",
                "type": "directory",
                "language_overrides": {"COPYLIB/*": "cobol"},
            },
        )
        assert p2.status_code == 200, p2.text

        p_dup = client.post(
            "/admin/api/paths",
            json={"path": str(local_plain), "repo": "pg-local-plain", "type": "directory"},
        )
        assert p_dup.status_code == 400

    repos = {r["id"]: r for r in client.get("/admin/api/repos").json()}
    assert repos[r1.json()["id"]]["language_overrides"] is None
    assert repos[r2.json()["id"]]["language_overrides"] == {"PROD.SOURCE/*": "cobol"}

    paths = {p["id"]: p for p in client.get("/admin/api/paths").json()}
    assert paths[p1.json()["id"]]["language_overrides"] is None
    assert paths[p2.json()["id"]]["language_overrides"] == {"COPYLIB/*": "cobol"}
