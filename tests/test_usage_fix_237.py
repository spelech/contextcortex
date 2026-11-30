"""Regression tests for Issue #237: plain-language diagnose_issue hybrid score floor, Spec/ folder false positive, and debug=True query_debug."""

import asyncio
import json
from unittest.mock import patch

import pytest

from app.mcp.handlers.diagnostic_handlers import handle_diagnose_issue
from app.services.database.engine import get_db_engine, init_db
from app.services.diagnostic_route_path import keep_semantic_hit
from app.services.diagnostics import diagnose_issue
from app.services.query_expansion import clear_expansion_cache
from app.services.stack_trace_parser import _is_test_path
from app.services.vector_store.base import VectorSearchResult


@pytest.fixture
def clean_db(tmp_path, monkeypatch):
    clear_expansion_cache()
    db_file = tmp_path / "issue_237.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    monkeypatch.setattr("app.services.database.connection.CACHE_DB_PATH", str(db_file))
    monkeypatch.setattr("app.services.database.CACHE_DB_PATH", str(db_file), raising=False)
    init_db(engine=get_db_engine(db_url, reset=True))
    yield tmp_path
    clear_expansion_cache()


def _hit(hit_id: str, path: str, symbol: str, score: float, content: str) -> VectorSearchResult:
    return VectorSearchResult(
        id=hit_id,
        score=score,
        dense_score=0.0,
        sparse_score=0.95,
        payload={
            "repo": "shop",
            "doc_type": "code",
            "language": "c_sharp",
            "rel_path": path,
            "symbol": symbol,
            "full_symbol": symbol,
            "start_line": 10,
            "end_line": 70,
            "content": content,
        },
    )


def test_237_diagnose_keeps_hybrid_lexical_and_track_a_hits_at_dense_weight_08(clean_db):
    """At dense_weight=0.80, Track B lexical-only (0.09) and Track A solo (0.15) hits must not be dropped by a 0.20 floor."""
    report = "An accessory does not show inline for a related product on the catalog page unless filtered."
    rule_hit = _hit(
        "rule-1",
        "Services/RelatedItems/RelatedItemRule.cs",
        "RelatedItemRule.Apply",
        0.09,  # Exact max Track B lexical-only score at alpha=0.80: (1 - 0.80) * 1.0 * 0.45 = 0.09
        "public List<Item> Apply(Product p) { if (p.IsMaster) return items.Where(x => x.Visible).ToList(); return items; }",
    )
    track_a_hit = _hit(
        "rule-2",
        "Services/RelatedItems/RelatedItemBuilder.cs",
        "RelatedItemBuilder.Build",
        0.15,  # Typical Track A solo hit at dense_weight=0.80 (capped at 0.17)
        "public List<Item> Build(Product p) { return _rule.Apply(p); }",
    )
    noise_hit = _hit(
        "noise-1",
        "Services/Misc/Noise.cs",
        "Noise.Run",
        0.03,  # Near-zero noise is still dropped (< 0.05)
        "return null;",
    )

    with patch("app.services.diagnostics.execute_hybrid_search", return_value=[track_a_hit, rule_hit, noise_hit]):
        res = diagnose_issue(report, repo="shop", limit=5, debug=True)

    area_files = [a["file"] for a in res["areas"]]
    assert "Services/RelatedItems/RelatedItemRule.cs" in area_files
    assert "Services/RelatedItems/RelatedItemBuilder.cs" in area_files
    assert "Services/Misc/Noise.cs" not in area_files
    assert "query_debug" in res and len(res["query_debug"]) >= 1
    assert any(
        d["file"] == "Services/Misc/Noise.cs" and d["reason"] == "min_raw_score"
        for qd in res["query_debug"]
        for d in qd["dropped"]
    )


def test_237_spec_domain_folder_in_csharp_not_dropped_as_test_path():
    """Production C#/Java/Python classes in Spec/ or Specs/ folders must not be misclassified as tests."""
    assert _is_test_path("Services/Spec/RelatedItemRule.cs") is False
    assert _is_test_path("Domain/Specs/CatalogVisibilityRule.cs") is False
    assert _is_test_path("app/specs/pricing_rule.py") is False
    assert keep_semantic_hit(
        {"repo": "shop", "rel_path": "Domain/Specs/RelatedItemRule.cs", "content": "public bool IsMatch() => true;"},
        repo="shop",
        route_languages=set(),
        query_text="related item missing",
    ) is True

    # Real test files and JS/TS/Ruby spec directories remain classified as tests.
    assert _is_test_path("frontend/spec/cart.spec.ts") is True
    assert _is_test_path("frontend/specs/checkout.js") is True
    assert _is_test_path("ruby/spec/order_spec.rb") is True
    assert _is_test_path("Domain/Specs/RelatedItemRuleTests.cs") is True
    assert _is_test_path("Services.Tests/RelatedItemRuleTests.cs") is True


def test_237_mcp_diagnose_issue_debug_flag_controls_query_debug_field(clean_db):
    """MCP handle_diagnose_issue omits query_debug by default and includes it when debug=True."""
    report = "An accessory does not show inline for a related product on the catalog page unless filtered."
    hit = _hit(
        "r1",
        "Services/RelatedItems/RelatedItemRule.cs",
        "RelatedItemRule.Apply",
        0.55,
        "public List<Item> Apply(Product p) { return items; }",
    )
    with patch("app.services.diagnostics.execute_hybrid_search", return_value=[hit]):
        default_res = json.loads(asyncio.run(handle_diagnose_issue(issue_text=report, repo="shop")))
        debug_res = json.loads(asyncio.run(handle_diagnose_issue(issue_text=report, repo="shop", debug=True)))

    assert "query_debug" not in default_res
    assert "query_debug" in debug_res
    assert len(debug_res["query_debug"]) >= 1
    first = debug_res["query_debug"][0]
    assert "before_filter" in first and "after_filter" in first and "dropped" in first
