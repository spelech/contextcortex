import json
import os
import sqlite3
from unittest.mock import patch

from app.services.chunking import detect_language, extract_jcl_symbols_and_chunks, is_code_file
from app.services.indexing.git_delta_scanner import compute_git_repo_delta, persist_sync_batch
from app.services.indexing.processor import compute_text_hash, process_file_content
from app.services.search import trace_symbol_path

MAINFRAME_OVERRIDES = {
    "*.SOURCE/*": "cobol",
    "*.JCLLIB/*": "jcl",
    "*.PROCLIB/*": "jcl",
}

PAYROLL_COBOL = """\
000100 IDENTIFICATION DIVISION.
000200 PROGRAM-ID. PAYROLL.
000300 PROCEDURE DIVISION.
000400 1000-MAIN.
000500     STOP RUN.
"""

PAYPROC_MEMBER = """\
//PAYPROC  PROC HLQ=PROD
//* Cataloged procedure to run payroll batch
//RUNPGM   EXEC PGM=PAYROLL,REGION=0M
//STEPLIB  DD DSN=&HLQ..LOADLIB,DISP=SHR
//INFILE   DD DSN=&HLQ..PAYROLL.INPUT,
//            DISP=SHR
//OUTFILE  DD DSN=&HLQ..PAYROLL.OUTPUT,
//            DISP=(NEW,CATLG,DELETE)
//         PEND
"""

NIGHTLY_JOB_MEMBER = """\
//NIGHTLY  JOB (ACCT),'NIGHTLY PAYROLL',CLASS=A
//         JCLLIB ORDER=(PROD.PROCLIB,SYS1.PROCLIB)
//         SET ENV=PROD
//         INCLUDE MEMBER=STDENV
//* Step 1: run DB2 batch program via IKJEFT01
//STEP1    EXEC PGM=IKJEFT01
//SYSTSPRT DD SYSOUT=*
//RPTFILE  DD DSN=&ENV..DAILY.REPORT,DISP=MOD
//SYSTSIN  DD *
  DSN SYSTEM(DB2P)
  RUN PROGRAM(DB2BATCH) PLAN(PAYPLAN) -
      LIB('PROD.LOADLIB')
  END
/*
//* Step 2: invoke cataloged procedure
//STEP2    EXEC PAYPROC,HLQ=PROD
//STEP3    EXEC PROC=UTILPROC
//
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


def test_jcl_extractor_symbols_relationships_and_step_chunks():
    job_res = extract_jcl_symbols_and_chunks(NIGHTLY_JOB_MEMBER, "PROD.JCLLIB/NIGHTLY", repo="zos")
    by_full = {s.full_symbol: s for s in job_res.symbols}

    assert "NIGHTLY" in by_full and by_full["NIGHTLY"].kind == "job"
    assert "NIGHTLY.STEP1" in by_full and by_full["NIGHTLY.STEP1"].kind == "step"
    assert "NIGHTLY.STEP2" in by_full and by_full["NIGHTLY.STEP2"].kind == "step"
    assert "NIGHTLY.STEP3" in by_full and by_full["NIGHTLY.STEP3"].kind == "step"

    rels = {(r.source_symbol, r.target_symbol, r.relationship_type) for r in job_res.relationships}
    assert ("NIGHTLY", "PROD.PROCLIB", "IMPORTS") in rels
    assert ("NIGHTLY", "SYS1.PROCLIB", "IMPORTS") in rels
    assert ("NIGHTLY", "STDENV", "IMPORTS") in rels
    assert ("NIGHTLY.STEP1", "IKJEFT01", "CALLS") in rels
    assert ("NIGHTLY.STEP1", "DB2BATCH", "CALLS") in rels
    assert ("NIGHTLY.STEP1", "PROD.DAILY.REPORT", "WRITES") in rels
    assert ("NIGHTLY.STEP2", "PAYPROC", "CALLS") in rels
    assert ("NIGHTLY.STEP3", "UTILPROC", "CALLS") in rels

    step_chunks = {c.symbol: c for c in job_res.chunks if c.kind == "step"}
    assert set(step_chunks.keys()) == {"NIGHTLY.STEP1", "NIGHTLY.STEP2", "NIGHTLY.STEP3"}
    assert "RUN PROGRAM(DB2BATCH)" in step_chunks["NIGHTLY.STEP1"].content
    assert "RPTFILE" in step_chunks["NIGHTLY.STEP1"].content

    proc_res = extract_jcl_symbols_and_chunks(PAYPROC_MEMBER, "PROD.PROCLIB/PAYPROC", repo="zos")
    proc_by_full = {s.full_symbol: s for s in proc_res.symbols}
    assert "PAYPROC" in proc_by_full and proc_by_full["PAYPROC"].kind == "procedure"
    assert "PAYPROC.RUNPGM" in proc_by_full and proc_by_full["PAYPROC.RUNPGM"].kind == "step"

    proc_rels = {(r.source_symbol, r.target_symbol, r.relationship_type) for r in proc_res.relationships}
    assert ("PAYPROC", "PAYPROC.RUNPGM", "CALLS") in proc_rels
    assert ("PAYPROC.RUNPGM", "PAYROLL", "CALLS") in proc_rels
    assert ("PAYPROC.RUNPGM", "PROD.LOADLIB", "READS") in proc_rels
    assert ("PAYPROC.RUNPGM", "PROD.PAYROLL.INPUT", "READS") in proc_rels
    assert ("PAYPROC.RUNPGM", "PROD.PAYROLL.OUTPUT", "WRITES") in proc_rels


def test_jcl_trace_path_through_procedure_and_datasets(tmp_path):
    repo_dir = tmp_path / "zos_jcl"
    for folder, name, body in [
        ("PROD.SOURCE", "PAYROLL", PAYROLL_COBOL),
        ("PROD.PROCLIB", "PAYPROC", PAYPROC_MEMBER),
        ("PROD.JCLLIB", "NIGHTLY", NIGHTLY_JOB_MEMBER),
    ]:
        (repo_dir / folder).mkdir(parents=True, exist_ok=True)
        (repo_dir / folder / name).write_text(body, encoding="utf-8")

    db_file = str(tmp_path / "jcl_e2e.db")
    _init_db(db_file)
    get_conn = _conn_factory(db_file)
    repo_name = "zos_prod"

    with patch("app.services.database.get_db_connection", side_effect=get_conn), \
         patch("app.services.indexing.git_syncer.db_service.get_db_connection", side_effect=get_conn), \
         patch("app.services.indexing.processor._resolve_cached_or_compute_embeddings", side_effect=lambda chunks, texts: [{"dense": [0.1] * 8, "sparse_indices": None, "sparse_values": None} for _ in chunks]), \
         patch("app.services.search.get_db_connection", side_effect=get_conn):
        added, _, _, _ = compute_git_repo_delta(str(repo_dir), repo_name, language_overrides=MAINFRAME_OVERRIDES)
        assert len(added) == 3

        b_files, b_sums, b_syms, b_rels, b_routes, b_calls = [], [], [], [], [], []
        for full_path in sorted(added):
            rel_path = os.path.relpath(full_path, str(repo_dir)).replace("\\", "/")
            db_fp = f"{repo_name}://{rel_path}"
            content = open(full_path, "r", encoding="utf-8").read()
            lang = detect_language(rel_path, content=content, language_overrides=MAINFRAME_OVERRIDES)
            doc_type = "code" if is_code_file(rel_path, language=lang) else "doc"
            _, syms, sum_tup, rels, routes, calls = process_file_content(
                filepath=db_fp, rel_path=rel_path, content=content, repo=repo_name,
                doc_type=doc_type, language=lang, language_overrides=MAINFRAME_OVERRIDES,
            )
            b_syms.extend(syms)
            b_sums.append(sum_tup)
            b_rels.extend(rels)
            b_routes.extend(routes)
            b_calls.extend(calls)
            b_files.append((db_fp, repo_name, doc_type, lang, "abc", 0.0, compute_text_hash(content)))

        with get_conn() as conn:
            persist_sync_batch(conn, b_files, b_sums, b_syms, b_rels, b_routes, b_calls)
            # find_symbol finds jobs and steps by name
            found = {r["full_symbol"] for r in conn.execute("SELECT full_symbol FROM ast_symbols WHERE language = 'jcl'").fetchall()}
            assert {"NIGHTLY", "NIGHTLY.STEP1", "NIGHTLY.STEP2", "PAYPROC", "PAYPROC.RUNPGM"}.issubset(found)

        # trace_path on COBOL program traverses step -> proc -> calling job step
        jcl_trace = json.loads(trace_symbol_path("PAYROLL", repo=repo_name, direction="callers", depth=3))
        lvl1 = {c["symbol"]: c for c in jcl_trace["callers"]}
        assert "PAYPROC.RUNPGM" in lvl1
        lvl2 = {c["symbol"]: c for c in lvl1["PAYPROC.RUNPGM"]["callers"]}
        assert "PAYPROC" in lvl2
        lvl3 = {c["symbol"]: c for c in lvl2["PAYPROC"]["callers"]}
        assert "NIGHTLY.STEP2" in lvl3

        # Dataset writer lookup
        ds_trace = json.loads(trace_symbol_path("PROD.PAYROLL.OUTPUT", repo=repo_name, direction="callers", depth=1))
        assert any(c["symbol"] == "PAYPROC.RUNPGM" and c["rel"] == "writes" for c in ds_trace["callers"])
