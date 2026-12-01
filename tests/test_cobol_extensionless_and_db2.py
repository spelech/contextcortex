import json
import os
import sqlite3
from unittest.mock import patch

from app.services.chunking import (
    detect_language,
    extract_symbols_and_chunks,
    is_cobol_file,
    is_code_file,
    looks_like_cobol_content,
    looks_like_jcl_content,
    sniff_extensionless_language,
)
from app.services.indexing.git_delta_scanner import (
    DEFAULT_SUPPORTED_EXTENSIONS,
    compute_git_repo_delta,
    persist_sync_batch,
)
from app.services.indexing.processor import compute_text_hash, process_file_content
from app.services.search import trace_symbol_path

MAINFRAME_OVERRIDES = {
    "*.SOURCE/*": "cobol",
    "*.COPYLIB/*": "cobol",
    "*.DCLGEN/*": "cobol",
    "*.JCLLIB/*": "jcl",
    "*.PROCLIB/*": "jcl",
}

PAYROLL_MEMBER = """\
000100 IDENTIFICATION DIVISION.                                         PAYROLL
000200 PROGRAM-ID. PAYROLL.                                             PAYROLL
000300 DATA DIVISION.                                                   PAYROLL
000400 WORKING-STORAGE SECTION.                                         PAYROLL
000500 COPY CUSTCOPY.                                                   PAYROLL
000600 EXEC SQL INCLUDE SQLCA END-EXEC.                                 PAYROLL
000700 EXEC SQL INCLUDE DCLORDER END-EXEC.                              PAYROLL
000800 01 WS-STATUS            PIC X(2) VALUE 'OK'.                     PAYROLL
000900 EXEC SQL                                                         PAYROLL
001000     DECLARE C_ORD CURSOR FOR                                     PAYROLL
001100     SELECT O.ORDER_ID, I.SKU                                     PAYROLL
001200       FROM PROD.ORDERS O                                         PAYROLL
001300       JOIN PROD.ORDER_ITEMS I ON O.ORDER_ID = I.ORDER_ID         PAYROLL
001400      WHERE O.STATUS = :WS-STATUS                                 PAYROLL
001500 END-EXEC.                                                        PAYROLL
001600 PROCEDURE DIVISION.                                              PAYROLL
001700 1000-MAIN.                                                       PAYROLL
001800     PERFORM 2000-UPDATE-ORDER.                                   PAYROLL
001900     CALL 'EXTRATE' USING WS-STATUS.                              PAYROLL
002000     STOP RUN.                                                    PAYROLL
002100 2000-UPDATE-ORDER.                                               PAYROLL
002200     EXEC SQL                                                     PAYROLL
002300         UPDATE PROD.ORDERS                                       PAYROLL
002400            SET STATUS = :WS-STATUS                               PAYROLL
002500          WHERE ORDER_ID = :WS-ORDER-ID                           PAYROLL
002600     END-EXEC.                                                    PAYROLL
002700 3000-AUDIT.                                                      PAYROLL
002800     EXEC SQL                                                     PAYROLL
002900         INSERT INTO AUDIT_LOG (ORDER_ID)                         PAYROLL
003000         SELECT ORDER_ID FROM PROD.CUSTOMERS                      PAYROLL
003100     END-EXEC.                                                    PAYROLL
003200     EXEC SQL                                                     PAYROLL
003300         DELETE FROM TEMP_STAGE WHERE FLAG = 'Y'                  PAYROLL
003400     END-EXEC.                                                    PAYROLL
003500     EXEC SQL                                                     PAYROLL
003600         MERGE INTO PROD.BALANCES                                 PAYROLL
003700         USING STG_BALANCES ON PROD.BALANCES.ID = STG_BALANCES.ID PAYROLL
003800         WHEN MATCHED THEN UPDATE SET AMT = STG_BALANCES.AMT      PAYROLL
003900     END-EXEC.                                                    PAYROLL
"""

CUSTCOPY_MEMBER = """\
      * Customer master copybook (extensionless)
       01 CUSTOMER-MASTER.
          05 CUST-ID           PIC X(10).
          05 CUST-NAME         PIC X(40).
"""

DCLORDER_MEMBER = """\
      * DCLGEN TABLE(PROD.ORDERS)
           EXEC SQL DECLARE PROD.ORDERS TABLE
           ( ORDER_ID                       CHAR(10) NOT NULL,
             STATUS                         CHAR(2) NOT NULL
           ) END-EXEC.
       01  DCLORDERS.
           10 ORDER-ID             PIC X(10).
           10 STATUS               PIC X(2).
"""

AFP_OVERLAY_MEMBER = """\
SETUNITS 1 IN 1 IN LINESP 6 LPI;
OVERLAY O1INV01;
FORMDEF F1INV01 REPLACE YES;
PAGEDEF P1INV01;
"""

ASM_MEMBER = """\
MYASM    CSECT
         USING *,15
         BR    14
         END
"""


def _init_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE git_repositories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, url TEXT,
            commit_sha TEXT, provider TEXT, enabled INTEGER DEFAULT 1, language_overrides TEXT
        );
        CREATE TABLE indexed_paths (
            id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, type TEXT, recursive INTEGER,
            category TEXT, repo TEXT, enabled INTEGER DEFAULT 1, language_overrides TEXT
        );
        CREATE TABLE indexed_files (
            filepath TEXT PRIMARY KEY, repo TEXT, doc_type TEXT, language TEXT,
            commit_sha TEXT, mtime REAL, hash TEXT
        );
        CREATE TABLE file_summaries (
            filepath TEXT PRIMARY KEY, repo TEXT, title TEXT, folder TEXT, category TEXT,
            tags TEXT, headings TEXT, keywords TEXT, summary_text TEXT, mtime REAL
        );
        CREATE TABLE ast_symbols (
            id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, filepath TEXT, name TEXT,
            full_symbol TEXT, kind TEXT, start_line INTEGER, end_line INTEGER,
            signature TEXT, language TEXT
        );
        CREATE TABLE ast_relationships (
            id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, source_symbol_id INTEGER,
            source_filepath TEXT, source_symbol TEXT, target_symbol TEXT,
            relationship_type TEXT, line_number INTEGER
        );
        CREATE TABLE api_routes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, filepath TEXT, framework TEXT,
            http_method TEXT, path_pattern TEXT, handler_symbol TEXT, start_line INTEGER, end_line INTEGER
        );
        CREATE TABLE api_client_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, filepath TEXT, http_method TEXT,
            url_pattern TEXT, caller_symbol TEXT, line_number INTEGER
        );
        """
    )
    conn.commit()
    conn.close()


def _conn_factory(db_path: str):
    def _get():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn
    return _get


def test_language_overrides_and_content_checks():
    assert ".jcl" in DEFAULT_SUPPORTED_EXTENSIONS
    assert ".proc" in DEFAULT_SUPPORTED_EXTENSIONS

    assert detect_language("PROD.SOURCE/PAYROLL", content=PAYROLL_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "cobol"
    assert detect_language("PROD.COPYLIB/CUSTCOPY", content=CUSTCOPY_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "cobol"
    assert detect_language("PROD.DCLGEN/DCLORDER", content=DCLORDER_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "cobol"
    assert is_cobol_file("PROD.SOURCE/PAYROLL", content=PAYROLL_MEMBER, language_overrides=MAINFRAME_OVERRIDES) is True
    assert is_cobol_file("PROD.SOURCE/PAYROLL", language="cobol") is True

    assert looks_like_cobol_content(AFP_OVERLAY_MEMBER) is False
    assert looks_like_cobol_content(ASM_MEMBER) is False
    assert detect_language("PROD.SOURCE/AFPOVL", content=AFP_OVERLAY_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "text"
    assert is_code_file("PROD.SOURCE/AFPOVL", content=AFP_OVERLAY_MEMBER, language_overrides=MAINFRAME_OVERRIDES) is False
    assert detect_language("PROD.SOURCE/MYASM", content=ASM_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "text"

    assert looks_like_jcl_content("//NIGHTLY JOB (ACCT)\n//S1 EXEC PGM=PAYROLL\n") is True
    assert looks_like_jcl_content(AFP_OVERLAY_MEMBER) is False
    assert detect_language("PROD.JCLLIB/NOTJCL", content=AFP_OVERLAY_MEMBER, language_overrides=MAINFRAME_OVERRIDES) == "text"

    assert sniff_extensionless_language(PAYROLL_MEMBER) == "cobol"
    assert sniff_extensionless_language("//NIGHTLY JOB (ACCT)\n") == "jcl"
    assert sniff_extensionless_language(AFP_OVERLAY_MEMBER) is None
    assert detect_language("UNMAPPED/PAYROLL", content=PAYROLL_MEMBER) == "cobol"
    assert detect_language("UNMAPPED/README", content="Just plain notes") == "text"


def test_delta_scanner_respects_overrides_and_no_change_without_overrides(tmp_path):
    repo_dir = tmp_path / "zos_repo"
    (repo_dir / "PROD.SOURCE").mkdir(parents=True)
    (repo_dir / "PROD.COPYLIB").mkdir(parents=True)
    (repo_dir / "PROD.SOURCE" / "PAYROLL").write_text(PAYROLL_MEMBER, encoding="utf-8")
    (repo_dir / "PROD.SOURCE" / "AFPOVL").write_text(AFP_OVERLAY_MEMBER, encoding="utf-8")
    (repo_dir / "PROD.COPYLIB" / "CUSTCOPY").write_text(CUSTCOPY_MEMBER, encoding="utf-8")
    (repo_dir / "README.md").write_text("# Mainframe", encoding="utf-8")

    db_file = str(tmp_path / "delta.db")
    _init_db(db_file)
    get_conn = _conn_factory(db_file)

    with patch("app.services.database.get_db_connection", side_effect=get_conn), \
         patch("app.services.indexing.git_syncer.db_service.get_db_connection", side_effect=get_conn):
        added_no_ov, _, _, _ = compute_git_repo_delta(str(repo_dir), "zos")
        assert [os.path.basename(p) for p in added_no_ov] == ["README.md"]

        added_ov, _, _, _ = compute_git_repo_delta(str(repo_dir), "zos", language_overrides=MAINFRAME_OVERRIDES)
        assert {os.path.basename(p) for p in added_ov} == {"README.md", "PAYROLL", "AFPOVL", "CUSTCOPY"}


def test_cobol_embedded_sql_db2_table_links_and_dclgen():
    res = extract_symbols_and_chunks(PAYROLL_MEMBER, "PROD.SOURCE/PAYROLL", repo="zos", language="cobol")
    rels = {(r.source_symbol, r.target_symbol, r.relationship_type) for r in res.relationships}

    assert ("PAYROLL", "DCLORDER", "IMPORTS") in rels
    assert not any(r.target_symbol == "SQLCA" for r in res.relationships)
    assert not any(r.target_symbol.startswith(":") or "WS-STATUS" in r.target_symbol for r in res.relationships)

    assert ("PAYROLL", "PROD.ORDERS", "READS") in rels
    assert ("PAYROLL", "PROD.ORDER_ITEMS", "READS") in rels
    assert ("PAYROLL.2000-UPDATE-ORDER", "PROD.ORDERS", "WRITES") in rels
    assert ("PAYROLL.3000-AUDIT", "AUDIT_LOG", "WRITES") in rels
    assert ("PAYROLL.3000-AUDIT", "PROD.CUSTOMERS", "READS") in rels
    assert ("PAYROLL.3000-AUDIT", "TEMP_STAGE", "WRITES") in rels
    assert ("PAYROLL.3000-AUDIT", "TEMP_STAGE", "READS") not in rels
    assert ("PAYROLL.3000-AUDIT", "PROD.BALANCES", "WRITES") in rels
    assert ("PAYROLL.3000-AUDIT", "STG_BALANCES", "READS") in rels

    dcl_res = extract_symbols_and_chunks(DCLORDER_MEMBER, "PROD.DCLGEN/DCLORDER", repo="zos", language="cobol")
    dcl_syms = {s.full_symbol: s for s in dcl_res.symbols}
    assert "PROD.ORDERS" in dcl_syms
    assert dcl_syms["PROD.ORDERS"].kind == "table_definition"
    assert dcl_syms["PROD.ORDERS"].name == "ORDERS"


def test_db2_table_trace_path_and_extensionless_diagnostics(tmp_path):
    from app.services.diagnostics import _cobol_alt_filenames, _find_matching_indexed_file
    from app.services.file_path_resolver import FilePathResolver, is_allowed_text_file

    assert "payroll" in _cobol_alt_filenames("PAYROLL.CBL")
    assert "payroll.cbl" in _cobol_alt_filenames("PAYROLL")
    assert is_allowed_text_file("PROD.SOURCE/PAYROLL", language_overrides=MAINFRAME_OVERRIDES) is True
    assert is_allowed_text_file("PROD.SOURCE/PAYROLL", language="cobol") is True
    assert is_allowed_text_file("PROD.SOURCE/PAYROLL") is False

    db_file = str(tmp_path / "db2_trace.db")
    _init_db(db_file)
    get_conn = _conn_factory(db_file)
    repo_name = "zos_prod"

    with patch("app.services.database.get_db_connection", side_effect=get_conn), \
         patch("app.services.indexing.processor._resolve_cached_or_compute_embeddings", side_effect=lambda chunks, texts: [{"dense": [0.1] * 8, "sparse_indices": None, "sparse_values": None} for _ in chunks]), \
         patch("app.services.search.get_db_connection", side_effect=get_conn):
        b_files, b_sums, b_syms, b_rels, b_routes, b_calls = [], [], [], [], [], []
        for rel_path, body in [
            ("PROD.SOURCE/PAYROLL", PAYROLL_MEMBER),
            ("PROD.SOURCE/AFPOVL", AFP_OVERLAY_MEMBER),
            ("PROD.COPYLIB/CUSTCOPY", CUSTCOPY_MEMBER),
            ("PROD.DCLGEN/DCLORDER", DCLORDER_MEMBER),
        ]:
            db_fp = f"{repo_name}://{rel_path}"
            lang = detect_language(rel_path, content=body, language_overrides=MAINFRAME_OVERRIDES)
            doc_type = "code" if is_code_file(rel_path, language=lang) else "doc"
            _, syms, sum_tup, rels, routes, calls = process_file_content(
                filepath=db_fp, rel_path=rel_path, content=body, repo=repo_name,
                doc_type=doc_type, language=lang, language_overrides=MAINFRAME_OVERRIDES,
            )
            b_syms.extend(syms)
            b_sums.append(sum_tup)
            b_rels.extend(rels)
            b_routes.extend(routes)
            b_calls.extend(calls)
            b_files.append((db_fp, repo_name, doc_type, lang, "abc", 0.0, compute_text_hash(body)))

        with get_conn() as conn:
            persist_sync_batch(conn, b_files, b_sums, b_syms, b_rels, b_routes, b_calls)
            assert conn.execute("SELECT * FROM ast_symbols WHERE filepath LIKE '%AFPOVL'").fetchall() == []
            assert _find_matching_indexed_file(conn, repo_name, "PAYROLL.CBL")["filepath"] == f"{repo_name}://PROD.SOURCE/PAYROLL"
            assert _find_matching_indexed_file(conn, repo_name, "PAYROLL")["filepath"] == f"{repo_name}://PROD.SOURCE/PAYROLL"

        resolver = FilePathResolver(db_conn_factory=get_conn)
        assert resolver.find_suffix_indexed_files("PAYROLL", repo_name) == ["PROD.SOURCE/PAYROLL"]

        cpy_trace = json.loads(trace_symbol_path("CUSTCOPY", repo=repo_name, direction="callers", depth=1))
        assert any(c["symbol"] == "PAYROLL" and c["rel"] == "imports" for c in cpy_trace["callers"])

        out_trace = json.loads(trace_symbol_path("PAYROLL.1000-MAIN", repo=repo_name, direction="callees", depth=1))
        assert any(c["symbol"] == "EXTRATE" and c["rel"] == "calls" for c in out_trace["callees"])

        for q_tbl in ("ORDERS", "PROD.ORDERS"):
            t = json.loads(trace_symbol_path(q_tbl, repo=repo_name, direction="callers", depth=1))
            edges = {(c["symbol"], c["rel"]) for c in t["callers"]}
            assert ("PAYROLL", "reads") in edges
            assert ("PAYROLL.2000-UPDATE-ORDER", "writes") in edges

        cust_t = json.loads(trace_symbol_path("CUSTOMERS", repo=repo_name, direction="callers", depth=1))
        assert any(c["symbol"] == "PAYROLL.3000-AUDIT" and c["rel"] == "reads" for c in cust_t["callers"])

        audit_t = json.loads(trace_symbol_path("AUDIT_LOG", repo=repo_name, direction="callers", depth=1))
        assert any(c["symbol"] == "PAYROLL.3000-AUDIT" and c["rel"] == "writes" for c in audit_t["callers"])


def test_large_padded_cobol_file_and_db_migration(tmp_path, monkeypatch):
    import app.services.database as db_service
    import app.services.database.connection as db_conn

    pad_lines = [f"{i:06d}     CONTINUE.{' ' * 60}" for i in range(100, 8000)]
    big_cobol = (
        "000010 IDENTIFICATION DIVISION.\n000020 PROGRAM-ID. BIGPGM.\n"
        "000030 PROCEDURE DIVISION.\n000040 1000-START.\n" + "\n".join(pad_lines) + "\n099990     STOP RUN.\n"
    )
    assert len(big_cobol.encode("utf-8")) > 500 * 1024
    _, syms, _, _, _, _ = process_file_content(
        filepath="zos://PROD.SOURCE/BIGPGM", rel_path="PROD.SOURCE/BIGPGM",
        content=big_cobol, repo="zos", doc_type="code", embed=False, language="cobol",
    )
    assert any(s["name"] == "BIGPGM" and s["kind"] == "program_definition" for s in syms)

    db_file = str(tmp_path / "legacy_schema.db")
    conn = sqlite3.connect(db_file)
    conn.executescript(
        "CREATE TABLE git_repositories (id INTEGER PRIMARY KEY, name TEXT, url TEXT);"
        "CREATE TABLE indexed_paths (id INTEGER PRIMARY KEY, path TEXT, repo TEXT);"
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    monkeypatch.setenv("CACHE_DB_PATH", db_file)
    monkeypatch.setattr(db_service, "CACHE_DB_PATH", db_file)
    monkeypatch.setattr(db_conn, "CACHE_DB_PATH", db_file)
    db_service.get_db_engine(reset=True)
    db_conn.ensure_git_repositories_columns()
    with db_service.get_db_connection() as check_conn:
        assert "language_overrides" in [r["name"] for r in check_conn.execute("PRAGMA table_info(git_repositories)").fetchall()]
        assert "language_overrides" in [r["name"] for r in check_conn.execute("PRAGMA table_info(indexed_paths)").fetchall()]
    db_service.get_db_engine(reset=True)
