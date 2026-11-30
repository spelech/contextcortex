"""Regression tests for Issues #231 and #232: scope=all RRF preservation & signature-only demotion, multi-sample expansion + key nouns + cache TTL + per-query slot retention + debug logging."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.mcp.handlers.search_handlers import handle_search
from app.services.database import get_db_connection
from app.services.database.engine import get_db_engine, init_db
from app.services.expanded_search import run_expanded_code_search
from app.services.llm_client import reset_model_capabilities
from app.services.query_expansion import (
    build_corpus_key_nouns_query,
    clear_expansion_cache,
    expand_report_to_code_queries,
)
from app.services.query_router import classify_query_intent, should_early_return_lexical
from app.services.search import execute_hybrid_search
from app.services.search_ranking import is_signature_only_code_chunk, low_signal_multiplier
from app.services.vector_store.base import VectorSearchResult


@pytest.fixture
def indexed_shop_db(tmp_path, monkeypatch):
    clear_expansion_cache()
    reset_model_capabilities()
    db_file = tmp_path / "issue_231_232.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    monkeypatch.delenv("EXPANSION_CACHE_TTL_SECONDS", raising=False)
    monkeypatch.setattr("app.services.database.connection.CACHE_DB_PATH", str(db_file))
    monkeypatch.setattr("app.services.database.CACHE_DB_PATH", str(db_file), raising=False)
    init_db(engine=get_db_engine(db_url, reset=True))

    with get_db_connection() as conn:
        syms = [
            # Rarest domain nouns: accessory (1), related (2), product (3), filter (4), page (6)
            ("shop", "shop://Services/RelatedItems/RelatedItemRule.cs", "FilterInlineAccessories", "RelatedItemRule.FilterInlineAccessories", "method", 10, 75, "c_sharp"),
            ("shop", "shop://Services/RelatedItems/RelatedItemRule.cs", "ApplyRelatedProductRule", "RelatedItemRule.ApplyRelatedProductRule", "method", 80, 140, "c_sharp"),
            ("shop", "shop://Services/Catalog/ProductCatalogService.cs", "GetProductPage", "ProductCatalogService.GetProductPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Catalog/ProductSearchService.cs", "SearchProductPage", "ProductSearchService.SearchProductPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Filters/SpecFilterService.cs", "ApplySpecFilterPage", "SpecFilterService.ApplySpecFilterPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Filters/PriceFilterService.cs", "ApplyPriceFilterPage", "PriceFilterService.ApplyPriceFilterPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Filters/BrandFilterService.cs", "ApplyBrandFilterPage", "BrandFilterService.ApplyBrandFilterPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Filters/StockFilterService.cs", "ApplyStockFilterPage", "StockFilterService.ApplyStockFilterPage", "method", 10, 50, "c_sharp"),
            ("shop", "shop://Services/Billing/TaxCalculator.cs", "ComputeDiscountTax", "TaxCalculator.ComputeDiscountTax", "method", 10, 60, "c_sharp"),
            ("shop", "shop://Services/Checkout/CartTotalsService.cs", "RecalculateCartDiscount", "CartTotalsService.RecalculateCartDiscount", "method", 10, 60, "c_sharp"),
            ("shop", "shop://Services/Auth/SessionRefreshGuard.cs", "RefreshExpiredToken", "SessionRefreshGuard.RefreshExpiredToken", "method", 10, 60, "c_sharp"),
            # Test-only noise token
            ("shop", "shop://Tests/TestData/RpgFixtureTests.cs", "RpgSpecTest", "RpgFixtureTests.RpgSpecTest", "method", 1, 20, "c_sharp"),
        ]
        conn.executemany(
            "INSERT INTO ast_symbols (repo, filepath, name, full_symbol, kind, start_line, end_line, language) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            syms,
        )
        files = [
            ("shop://Services/RelatedItems/RelatedItemRule.cs", "shop", "code", "c_sharp"),
            ("shop://Services/Catalog/ProductCatalogService.cs", "shop", "code", "c_sharp"),
            ("shop://Services/Filters/SpecFilterService.cs", "shop", "code", "c_sharp"),
            ("shop://Services/Billing/TaxCalculator.cs", "shop", "code", "c_sharp"),
            ("shop://Services/Checkout/CartTotalsService.cs", "shop", "code", "c_sharp"),
            ("shop://Services/Auth/SessionRefreshGuard.cs", "shop", "code", "c_sharp"),
            ("shop://TestData/Rpg/sample1.html", "shop", "doc", "html"),
            ("shop://TestData/Rpg/sample2.html", "shop", "doc", "html"),
            ("shop://TestData/Rpg/sample3.html", "shop", "doc", "html"),
        ]
        conn.executemany(
            "INSERT INTO indexed_files (filepath, repo, doc_type, language) VALUES (?, ?, ?, ?)",
            files,
        )
        conn.commit()
    yield tmp_path
    clear_expansion_cache()
    reset_model_capabilities()


def _hit(
    hit_id: str,
    path: str,
    symbol: str,
    score: float,
    content: str,
    *,
    doc_type: str = "code",
    kind: str = "method_declaration",
    language: str = "c_sharp",
) -> VectorSearchResult:
    return VectorSearchResult(
        id=hit_id,
        score=score,
        dense_score=score,
        sparse_score=score * 0.5,
        payload={
            "repo": "shop",
            "doc_type": doc_type,
            "language": language if doc_type == "code" else "",
            "rel_path": path,
            "symbol": symbol,
            "full_symbol": symbol,
            "kind": kind,
            "start_line": 10,
            "end_line": 70,
            "content": content,
        },
    )


# --- Issue #231: tiny signature-only interface demotion & scope=all preserving top scope=code hits ---


def test_231_tiny_interface_demoted_in_all_scopes_and_blocks_lexical_early_return():
    iface_payload = {
        "repo": "shop",
        "doc_type": "code",
        "language": "c_sharp",
        "rel_path": "Contracts/IFromProduct_GetRelatedItem.cs",
        "symbol": "IFromProduct_GetRelatedItem",
        "kind": "interface_declaration",
        "content": (
            "namespace Shop.Contracts\n"
            "{\n"
            "    public interface IFromProduct_GetRelatedItem\n"
            "    {\n"
            "        Task<IList<Item>> SearchRelatedItemsAsync(int productId);\n"
            "    }\n"
            "}"
        ),
    }
    impl_payload = {
        "repo": "shop",
        "doc_type": "code",
        "language": "c_sharp",
        "rel_path": "Services/RelatedItems/RelatedItemRule.cs",
        "symbol": "RelatedItemRule.Apply",
        "kind": "method_declaration",
        "content": (
            "public IList<Item> Apply(Product product, IList<Item> relatedItems)\n"
            "{\n"
            "    if (product == null) return relatedItems;\n"
            "    return relatedItems.Where(i => i.ParentId != product.MasterId).ToList();\n"
            "}"
        ),
    }

    assert is_signature_only_code_chunk(iface_payload) is True
    assert is_signature_only_code_chunk(impl_payload) is False

    # Demoted in both code and all scopes for conceptual queries.
    assert low_signal_multiplier(iface_payload, query_text="product search related item", doc_type="code") < 0.6
    assert low_signal_multiplier(iface_payload, query_text="product search related item", doc_type=None) < 0.6
    assert low_signal_multiplier(impl_payload, query_text="product search related item", doc_type="code") == 1.0
    assert low_signal_multiplier(impl_payload, query_text="product search related item", doc_type=None) == 1.0

    # Explicit interface queries do NOT demote interfaces.
    assert low_signal_multiplier(iface_payload, query_text="IFromProduct_GetRelatedItem", doc_type="code") == 1.0
    assert low_signal_multiplier(iface_payload, query_text="interface related item search", doc_type=None) == 1.0

    # A tiny interface at rank 1 of Track A must NOT trigger lexical early return.
    plan = classify_query_intent("product search related item")
    iface_hit = VectorSearchResult(id="iface-1", score=0.95, payload=iface_payload)
    assert should_early_return_lexical(plan, [iface_hit], doc_type="code") is False
    assert should_early_return_lexical(plan, [iface_hit], doc_type=None) is False


def test_231_scope_all_keeps_top_scope_code_hit_in_top_5():
    """A query whose top `scope=code` hit is the rule file must keep that hit in the top 5 for `scope=all`."""
    rule_hit = _hit(
        "rule-1",
        "Services/RelatedItems/RelatedItemRule.cs",
        "RelatedItemRule.Apply",
        0.78,
        "public List<Item> Apply(Product p) { if (p.IsMaster) return items.Where(x => x.Visible).ToList(); return items; }",
    )
    sibling_hit = _hit(
        "sib-1",
        "Services/RelatedItems/RelatedItemBuilder.cs",
        "RelatedItemBuilder.Build",
        0.72,
        "public List<Item> Build(Product p) { return _rule.Apply(p); }",
    )
    tiny_ifaces = [
        _hit(
            f"iface-{i}",
            f"Contracts/IFromProduct_GetRelatedItem{i}.cs",
            f"IFromProduct_GetRelatedItem{i}",
            0.92 - i * 0.01,
            f"public interface IFromProduct_GetRelatedItem{i} {{ Task<Item> Get(int id); }}",
            kind="interface_declaration",
        )
        for i in range(3)
    ]
    doc_hits = [
        _hit(
            f"doc-{i}",
            f"docs/catalog_guide_{i}.md",
            "",
            0.98 - i * 0.01,
            f"# Product search related item guide {i}",
            doc_type="doc",
            kind="section",
        )
        for i in range(10)
    ]

    class _FakeStore:
        mode = "remote"

        def get_capabilities(self):
            return {"search_modes": ["hybrid", "semantic", "lexical"]}

        def search(self, *, doc_type=None, **_kwargs):
            if doc_type == "code":
                return [*tiny_ifaces, rule_hit, sibling_hit]
            if doc_type == "doc":
                return list(doc_hits)
            return [*doc_hits, *tiny_ifaces, rule_hit, sibling_hit]

    with patch("app.services.search.get_vector_store", return_value=_FakeStore()), \
         patch("app.services.search.run_fast_lexical_track", return_value=[]), \
         patch("app.services.search._enrich_code_ast_metadata"):
        code_results = execute_hybrid_search("product search related item", doc_type="code", repo="shop", limit=10)
        all_results = execute_hybrid_search("product search related item", doc_type=None, repo="shop", limit=10)

    # scope=code ranks the rule file 1st (above tiny interface chunks).
    assert code_results[0].payload["rel_path"] == "Services/RelatedItems/RelatedItemRule.cs"
    assert code_results[1].payload["rel_path"] == "Services/RelatedItems/RelatedItemBuilder.cs"

    # scope=all keeps the top scope=code hit in the top 5 (in fact #1 or #2 via RRF).
    all_top5_paths = [r.payload["rel_path"] for r in all_results[:5]]
    assert "Services/RelatedItems/RelatedItemRule.cs" in all_top5_paths
    assert "Services/RelatedItems/RelatedItemBuilder.cs" in all_top5_paths
    # Docs are also represented in scope=all.
    assert any(r.payload.get("doc_type") == "doc" for r in all_results[:5])


# --- Issue #232: cache TTL, rarest symbol-backed nouns, multi-sample round-1 union, slot retention & debug logging ---


def test_232_corpus_key_nouns_query_picks_rarest_symbol_backed_nouns(indexed_shop_db):
    report = (
        "An accessory (SKU-4410) does not show inline for a related product on the catalog page "
        "when filter RPG is cleared."
    )
    nouns_q = build_corpus_key_nouns_query(report, repo="shop", max_tokens=4)
    assert nouns_q is not None
    parts = nouns_q.split()
    # Rarest symbol-backed nouns come first; test-only 'rpg' and SKU 'sku-4410' are excluded.
    assert "rpg" not in parts and "sku-4410" not in parts
    assert parts[0] == "accessory"
    assert "inline" in parts and "related" in parts
    assert "page" not in parts and "filter" not in parts


def test_232_expansion_cache_expires_after_ttl(indexed_shop_db, monkeypatch):
    monkeypatch.setenv("CHAT_MODEL", "openai/o3-mini")
    monkeypatch.setenv("EXPANSION_CACHE_TTL_SECONDS", "60")

    fake_clock = {"t": 1000.0}
    monkeypatch.setattr("app.services.query_expansion.time.monotonic", lambda: fake_clock["t"])

    sample_a = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='["sample a query one", "sample a query two", "sample a query three"]'))])
    sample_b = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='["sample b query one", "sample b query two", "sample b query three"]'))])
    client = MagicMock()
    client.chat.completions.create.side_effect = [sample_a, sample_b]

    report = "Linked accessory missing inline on product page unless filtered by spec."
    with patch("app.services.query_expansion._build_llm_client", return_value=client):
        q1, src1 = expand_report_to_code_queries(report, repo="shop")
        fake_clock["t"] += 30.0  # within 60s TTL -> cache hit
        q2, src2 = expand_report_to_code_queries(report, repo="shop")
        fake_clock["t"] += 61.0  # past 60s TTL -> refreshed sample!
        q3, src3 = expand_report_to_code_queries(report, repo="shop")

    assert src1 == src2 == src3 == "llm"
    assert q1 == q2 == ["sample a query one", "sample a query two", "sample a query three"]
    assert q3 == ["sample b query one", "sample b query two", "sample b query three"]
    assert client.chat.completions.create.call_count == 2


def test_232_round2_second_ranked_file_keeps_per_query_slot_and_logs_debug(indexed_shop_db, monkeypatch, caplog):
    """When a round-2 query ranks the rule file 2nd (at dense_weight=0.8), it must NOT be dropped from areas, and debug info must show before/after filter top 3."""
    monkeypatch.setenv("CHAT_MODEL", "openai/o3-mini")

    r1_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='["alpha query one", "beta query two", "gamma query three", "delta query four", "epsilon query five"]'))]
    )
    r2_resp = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='["product search related item", "catalog lookup two", "catalog lookup three", "catalog lookup four"]'))]
    )
    client = MagicMock()
    client.chat.completions.create.side_effect = [r1_resp, r2_resp]

    rule_hit = _hit(
        "rule-target",
        "Services/RelatedItems/RelatedItemRule.cs",
        "RelatedItemRule.ApplyRelatedProductRule",
        0.82,
        "if (master == related) items.Remove(related);",
    )
    dropped_low_score = _hit(
        "low-1",
        "Services/Misc/WeakHit.cs",
        "WeakHit.Run",
        0.10,
        "return null;",
    )
    counter = {"n": 0}

    def _fake_search(query_text: str, **_kw):
        if query_text == "product search related item":
            return [
                _hit("r2-top1", "Services/Catalog/OtherSearch.cs", "OtherSearch.Run", 0.88, "return items;"),
                rule_hit,  # Ranked 2nd!
                dropped_low_score,
            ]
        counter["n"] += 1
        idx = counter["n"]
        return [
            _hit(f"n-{idx}-a", f"Services/Area{idx}/RelatedHolder{idx}A.cs", f"RelatedHolder{idx}A.Run", 0.85, "return x;"),
            _hit(f"n-{idx}-b", f"Services/Area{idx}/RelatedHolder{idx}B.cs", f"RelatedHolder{idx}B.Run", 0.80, "return y;"),
        ]

    report = "An accessory does not show inline for a related product on the catalog page unless filtered."
    with caplog.at_level(logging.DEBUG, logger="contextcortex.expanded_search"), \
         patch("app.services.query_expansion._build_llm_client", return_value=client):
        outcome = run_expanded_code_search(
            report,
            search_fn=_fake_search,
            repo="shop",
            limit=5,
            area_limit=15,
            min_raw_score=0.20,
        )

    area_files = [a["file"] for a in outcome.areas]
    assert "Services/RelatedItems/RelatedItemRule.cs" in area_files

    # Debug field and debug logs expose top 3 files before/after filter and drop reasons.
    r2_dbg = [d for d in outcome.query_debug if d["query"] == "product search related item"]
    assert len(r2_dbg) == 1
    assert [f["file"] for f in r2_dbg[0]["before_filter"]] == [
        "Services/Catalog/OtherSearch.cs",
        "Services/RelatedItems/RelatedItemRule.cs",
        "Services/Misc/WeakHit.cs",
    ]
    assert [f["file"] for f in r2_dbg[0]["after_filter"]] == [
        "Services/Catalog/OtherSearch.cs",
        "Services/RelatedItems/RelatedItemRule.cs",
    ]
    assert r2_dbg[0]["dropped"] == [{"file": "Services/Misc/WeakHit.cs", "score": 0.1, "reason": "min_raw_score"}]
    assert any("before_filter=" in r.message and "product search related item" in r.message for r in caplog.records)


def test_232_evaluation_set_five_samples_per_report_survives_unlucky_llm_samples(indexed_shop_db, monkeypatch):
    """Fixed evaluation set run 5 times per report with cache cleared (including 0-of-5 unlucky LLM samples) must consistently find every answer file."""
    monkeypatch.setenv("CHAT_MODEL", "openai/o3-mini")

    eval_cases = [
        (
            "An accessory does not show inline for a related product on the catalog page, but shows when filtered.",
            "Services/RelatedItems/RelatedItemRule.cs",
            ("accessory", "related", "product"),
        ),
        (
            "The order total is wrong because the cart discount tax is missing when checkout recalculates.",
            "Services/Billing/TaxCalculator.cs",
            ("discount", "tax"),
        ),
        (
            "Users are logged out randomly because an expired session token fails to refresh.",
            "Services/Auth/SessionRefreshGuard.cs",
            ("expired", "token", "refresh"),
        ),
    ]

    # 5 LLM samples per report: samples 0, 1, 2 are completely unhelpful (0 of 5 useful!); samples 3, 4 are helpful.
    llm_samples = [
        '["generic ui rendering glitch", "layout alignment problem", "frontend state mismatch", "display toggle issue", "browser cache quirk"]',
        '["user interface bug", "visual glitch on screen", "unexpected widget behavior", "button click handler", "state refresh bug"]',
        '["unknown service error", "data pipeline discrepancy", "backend response anomaly", "api payload mismatch", "request lifecycle issue"]',
        '["related product accessory rule", "discount tax calculation", "expired session token refresh"]',
        '["inline related accessory filter", "cart discount tax total", "session token refresh guard"]',
    ]

    for report, expected_file, key_terms in eval_cases:
        hits_found = 0
        for sample_json in llm_samples:
            clear_expansion_cache()
            client = MagicMock()
            client.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=sample_json))]
            )

            def _fake_search(query_text: str, *, _exp=expected_file, _terms=key_terms, **_kw):
                q_low = query_text.lower()
                if sum(1 for t in _terms if t in q_low) >= 2:
                    return [_hit("ans", _exp, "Target.Execute", 0.91, "if (cond) return result;")]
                return [_hit("noise", "Services/Noise/Unrelated.cs", "Unrelated.Run", 0.60, "return 0;")]

            with patch("app.services.query_expansion._build_llm_client", return_value=client):
                outcome = run_expanded_code_search(report, search_fn=_fake_search, repo="shop", limit=6, enable_round2=False)

            if any(a["file"] == expected_file for a in outcome.areas):
                hits_found += 1

        assert hits_found == 5, f"Expected 5/5 runs to find {expected_file}, got {hits_found}/5"
