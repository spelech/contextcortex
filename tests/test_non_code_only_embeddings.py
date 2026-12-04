"""Tests verifying dense embeddings are reserved for non-code files and code search/diagnostics need none."""

from unittest.mock import MagicMock, patch

from app.services.database import get_db_connection, init_db, set_vector_store_db_config
from app.services.database.engine import get_db_engine
from app.services.diagnostics import diagnose_issue
from app.services.indexing.channel_pipeline import ChannelIngestionPipeline, ParsedFileItem
from app.services.indexing.processor import embed_points_across_files, process_file_content
from app.services.search import execute_hybrid_search
from app.services.vector_store import VectorDocument, VectorStoreManager, get_vector_store
from app.services.vector_store.pgvector_chunk_scanner import execute_pgvector_dense_query
from app.services.vector_store.pgvector_store import PgVectorStore


def test_pipeline_and_stores_skip_dense_embeddings_for_code(tmp_path, monkeypatch):
    db_file = str(tmp_path / "non_code_emb.db")
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("CACHE_DB_PATH", db_file)
    monkeypatch.setattr("app.services.database.CACHE_DB_PATH", db_file)
    monkeypatch.setattr("app.services.database.connection.CACHE_DB_PATH", db_file)

    engine = get_db_engine(db_url, reset=True)
    init_db(engine=engine)

    code_pts, code_syms, _, _, _, _ = process_file_content(
        filepath="r://src/calc.py",
        rel_path="src/calc.py",
        content="def compute_discount(price: float) -> float:\n    return price * 0.9\n",
        repo="r",
        doc_type="code",
        embed=False,
    )
    doc_pts, _, _, _, _, _ = process_file_content(
        filepath="r://docs/pricing.md",
        rel_path="docs/pricing.md",
        content="# Pricing Policy\n\nEnterprise discount rules apply to annual contracts.\n",
        repo="r",
        doc_type="doc",
        embed=False,
    )
    assert len(code_pts) == 1 and len(code_syms) == 1
    assert code_pts[0].dense_vector is None
    assert "_embed_text" not in code_pts[0].metadata
    assert len(doc_pts) == 1 and "_embed_text" in doc_pts[0].metadata

    # embed_points_across_files skips code points and embeds doc points
    embed_inputs = []

    def fake_hybrid(texts):
        embed_inputs.append(list(texts))
        return [{"dense": [0.25, 0.5, 0.75], "sparse": None} for _ in texts]

    with patch("app.services.indexing.processor.get_hybrid_embeddings_batch", side_effect=fake_hybrid):
        embed_points_across_files(list(code_pts) + list(doc_pts))

    assert len(embed_inputs) == 1 and len(embed_inputs[0]) == 1
    assert "Pricing Policy" in embed_inputs[0][0]
    assert code_pts[0].dense_vector is None
    assert doc_pts[0].dense_vector == [0.25, 0.5, 0.75]

    # ChannelPipeline keeps unembedded code points in persist_batch_fn and embeds only doc points
    fresh_code, _, _, _, _, _ = process_file_content(
        filepath="r://src/tax.py", rel_path="src/tax.py",
        content="def calculate_tax(amount: float) -> float:\n    return amount * 0.08\n",
        repo="r", doc_type="code", embed=False,
    )
    fresh_doc, _, _, _, _, _ = process_file_content(
        filepath="r://docs/tax.md", rel_path="docs/tax.md",
        content="# Tax Rules\n\nSales tax calculation overview.\n",
        repo="r", doc_type="doc", embed=False,
    )
    persisted_items = []
    pipeline_inputs = []

    def fake_pipeline_hybrid(texts):
        pipeline_inputs.append(list(texts))
        return [{"dense": [0.1, 0.2, 0.3], "sparse": None} for _ in texts]

    with patch("app.services.indexing.processor.get_hybrid_embeddings_batch", side_effect=fake_pipeline_hybrid):
        pipe = ChannelIngestionPipeline(persist_batch_fn=lambda batch: persisted_items.extend(batch), file_batch_size=10)
        pipe.run(lambda ch: (
            ch.write(ParsedFileItem(filepath="r://src/tax.py", rel_path="src/tax.py", repo="r", points=fresh_code)),
            ch.write(ParsedFileItem(filepath="r://docs/tax.md", rel_path="docs/tax.md", repo="r", points=fresh_doc)),
        ))

    assert len(pipeline_inputs) == 1 and len(pipeline_inputs[0]) == 1
    assert "Tax Rules" in pipeline_inputs[0][0]
    persisted_code = [pt for item in persisted_items for pt in item.points if pt.doc_type == "code"]
    persisted_doc = [pt for item in persisted_items for pt in item.points if pt.doc_type == "doc"]
    assert len(persisted_code) == 1 and persisted_code[0].dense_vector is None
    assert len(persisted_doc) == 1 and persisted_doc[0].dense_vector == [0.1, 0.2, 0.3]

    # PgVectorStore does not auto-embed code points on upsert
    store = PgVectorStore(engine=engine, collection_name="non_code_test", dimension=3, auto_init=True)
    with patch("app.services.vector_store.pgvector_store.get_dense_embeddings_batch", side_effect=AssertionError("must not embed code")), \
         patch("app.services.vector_store.pgvector_store.get_dense_embedding", side_effect=AssertionError("must not embed code")):
        assert store.upsert_documents(persisted_code + persisted_doc) is True


def test_qdrant_sparse_only_code_and_zero_query_embeddings_for_code_and_diagnose(tmp_path, monkeypatch):
    db_file = str(tmp_path / "qdrant_non_code.db")
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("CACHE_DB_PATH", db_file)
    monkeypatch.setattr("app.services.database.CACHE_DB_PATH", db_file)
    monkeypatch.setattr("app.services.database.connection.CACHE_DB_PATH", db_file)

    engine = get_db_engine(db_url, reset=True)
    init_db(engine=engine)
    qdrant_dir = str(tmp_path / "qdrant_data")
    set_vector_store_db_config(
        provider="qdrant", mode="embedded", storage_path=qdrant_dir, url="", collection="non_code_qdrant",
    )
    import app.services.embeddings as emb_service
    monkeypatch.setattr(emb_service, "EMBEDDING_PROVIDER", "local")
    monkeypatch.setattr(emb_service, "DENSE_MODEL_NAME", "BAAI/bge-small-en-v1.5")
    monkeypatch.setattr("app.services.vector_store.qdrant_store.get_dense_dim", lambda: 384)
    VectorStoreManager.reset_instance()
    store = get_vector_store(force_reload=True)

    code_doc = VectorDocument(
        id="c1",
        text="def validate_shipping_address(zip_code: str) -> bool:\n    return len(zip_code) == 5",
        repo="shop",
        doc_type="code",
        language="python",
        path="shop://services/shipping.py",
        rel_path="services/shipping.py",
        symbol="ShippingValidator.validate_shipping_address",
        start_line=1,
        end_line=2,
    )
    note_doc = VectorDocument(
        id="d1",
        text="# Shipping Guide\n\nPostal code validation runs during checkout.",
        dense_vector=[0.1] * 384,
        repo="shop",
        doc_type="doc",
        path="shop://docs/shipping.md",
        rel_path="docs/shipping.md",
        heading="Shipping Guide",
        start_line=1,
        end_line=3,
    )

    with patch("app.services.vector_store.qdrant_store.get_dense_embedding", side_effect=AssertionError("must not dense-embed code")):
        assert store.upsert_documents([code_doc, note_doc]) is True

    with get_db_connection() as conn:
        conn.execute(
            "INSERT INTO ast_symbols (repo, filepath, name, full_symbol, kind, start_line, end_line, signature, language) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("shop", "shop://services/shipping.py", "validate_shipping_address",
             "ShippingValidator.validate_shipping_address", "function_definition", 1, 2,
             "def validate_shipping_address(zip_code: str) -> bool:", "python"),
        )
        conn.commit()

    # Code search in semantic/hybrid/lexical modes never calls dense query embedding
    with patch("app.services.vector_store.qdrant_store.get_dense_embedding", side_effect=AssertionError("code search must not embed")):
        for mode in ("semantic", "hybrid", "lexical"):
            hits = execute_hybrid_search("validate shipping address", doc_type="code", repo="shop", search_mode=mode, limit=5)
            assert any(h.payload.get("rel_path") == "services/shipping.py" for h in hits), f"Failed in {mode}"

        lang_hits = execute_hybrid_search("shipping postal validation", language="python", repo="shop", search_mode="hybrid", limit=5)
        assert any(h.payload.get("rel_path") == "services/shipping.py" for h in lang_hits)

        diag = diagnose_issue("Customer checkout rejects valid five digit postal zip codes during shipping validation", repo="shop", limit=5)
        assert any(c["file"] == "services/shipping.py" for c in diag["semantic_candidates"])

    # Doc search still uses dense embeddings cleanly
    doc_hits = execute_hybrid_search("checkout postal validation guide", doc_type="doc", repo="shop", limit=5)
    assert any(h.payload.get("rel_path") == "docs/shipping.md" for h in doc_hits)
    VectorStoreManager.reset_instance()


def test_pgvector_dense_query_filters_null_embeddings():
    stmts = []

    class FakeConn:
        def execute(self, stmt, params=None):
            stmts.append(str(stmt))
            res = MagicMock()
            res.mappings.return_value.fetchall.return_value = []
            return res

    execute_pgvector_dense_query(
        conn=FakeConn(),
        table_name="vector_documents",
        where_clause="collection_name = :collection_name",
        params={"collection_name": "c", "query_vec": "[0.1,0.2]"},
        target_limit=5,
        has_filter=False,
        is_pg_dialect=True,
    )
    assert any("embedding IS NOT NULL" in s for s in stmts)
