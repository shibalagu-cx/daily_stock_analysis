"""Source records must originate from the evidence actually returned to analysis."""
from unittest.mock import patch, Mock

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.agent.news_evidence import activate_news_evidence_scope, get_current_news_evidence, reset_news_evidence_scope
from src.agent.tools import search_tools
from src.search_service import SearchResponse, SearchResult, collect_news_sources


def response(url="https://example.com/article", date="2026-11-27"):
    return SearchResponse(query="offline", provider="offline", results=[SearchResult(
        title="完整原始标题", snippet="原始正文", source="原始来源", url=url, published_date=date,
    )])


def test_collect_sources_preserves_dates_and_deduplicates_tracking_variants():
    sources = collect_news_sources({
        "latest_news": response(),
        "announcements": response("https://example.com/article?utm_source=test#section"),
        "earnings": response("https://example.com/financial", None),
    })
    assert len(sources) == 2
    assert sources[0]["source"] == "原始来源"
    assert sources[0]["published_date"] == "2026-11-27"
    assert sources[1]["published_date"] is None and sources[1]["dimension"] == "earnings"
    assert not collect_news_sources({"latest_news": response("javascript:alert(1)")})


def test_comprehensive_sources_match_the_items_shown_to_the_model():
    from src.search_service import SearchService
    evidence = response()
    evidence.results = [SearchResult(title=f"标题{i}", snippet="完整正文", source="原始来源",
                                    url=f"https://example.com/{i}", published_date="2026-11-27") for i in range(6)]
    report = SearchService.__new__(SearchService).format_intel_report({"latest_news": evidence}, "离线样本")
    sources = collect_news_sources({"latest_news": evidence})
    assert len(sources) == 4
    assert all(source["url"] in report and source["source"] in report for source in sources)
    assert "标题4" not in report and "标题5" not in report
    assert len(collect_news_sources({"latest_news": evidence}, max_results_per_dimension=None)) == 6


def test_agent_source_scope_uses_tool_results_and_ignores_later_searches():
    service = Mock(is_available=True)
    service.search_stock_news.return_value = response()
    token = activate_news_evidence_scope()
    evidence = get_current_news_evidence()
    try:
        with patch.object(search_tools, "_get_search_service", return_value=service), \
                patch.object(search_tools, "_persist_news_response"):
            delivered = search_tools._handle_search_stock_news("600519", "离线样本")
        assert delivered["results"][0]["url"] == evidence.sources[0]["url"]
        assert evidence.sources[0]["published_date"] == "2026-11-27"
        assert evidence.total == 1
    finally:
        reset_news_evidence_scope(token)
    with patch.object(search_tools, "_get_search_service", return_value=service), \
            patch.object(search_tools, "_persist_news_response"):
        search_tools._handle_search_stock_news("600519", "离线样本")
    assert len(evidence.sources) == 1 and evidence.total == 1
