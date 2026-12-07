"""Offline regressions for the December pre-market acceptance failures."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()

from data_provider.base import DataFetcherManager
from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource
from data_provider.tushare_fetcher import is_tushare_permission_message, is_tushare_rate_limit_message
from scripts.check_analysis_schedule import check_expected_runs, summarize_analysis_log
from src.config import Config
from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview
from src.core.market_profile import get_profile
from src.services.quote_validation import closed_daily_quote, assess_quote
from src.search_service import SearchService, SearchResponse, SearchResult
from src.formatters import format_report_evidence, format_analysis_failures

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 3, 9, 22, tzinfo=TZ)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempts = []
    def reject(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Unmocked network is prohibited")
    monkeypatch.setattr("requests.sessions.Session.request", reject)
    yield
    assert not attempts


def analyzer(language="zh"):
    value = MarketAnalyzer.__new__(MarketAnalyzer)
    value.region = "cn"
    value.profile = get_profile("cn")
    value.config = Config(stock_list=[], report_language=language)
    return value


@pytest.mark.parametrize("language", ["zh", "en"])
def test_unverified_market_never_reuses_model_allocation_or_zero_placeholders(language):
    value = analyzer(language)
    overview = MarketOverview(date="2026-12-03", indices=[MarketIndex(code="sz399001", name="深圳", current=0)],
        top_sectors=[{"name": "农业", "change_pct": 0}], bottom_sectors=[{"name": "农业", "change_pct": 0}])
    unsafe = "建议仓位0—3成、三成仓、30%，盘面信号99/100。"
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        payload = value.build_market_review_payload(overview, [], unsafe, llm_structured={
            "summary": {"temperature": 99, "position_advice": "0—3成", "text": unsafe}})
    assert unsafe not in payload["markdown_report"]
    assert "0—3" not in str(payload) and "30%" not in str(payload)
    assert payload["indices"][0]["current"] is None
    assert payload["sectors"] == {"top": [], "bottom": []}
    assert "breadth" not in payload
    assert payload["summary"]["position_advice"] is None
    assert payload["market_light"]["score"] == 50
    assert "0.00" not in payload["markdown_report"]
    assert "09:22" in payload["markdown_report"]
    assert "明日" not in payload["markdown_report"]


def daily_context(source="TushareFetcher"):
    return {"today": {"date": "2026-12-02", "data_source": source, "open": 100, "high": 102,
                       "low": 99, "close": 101, "volume": 100000, "amount": 10100000},
            "yesterday": {"date": "2026-12-01", "data_source": source, "close": 100}}


def test_auction_is_separate_from_previous_completed_session_and_cross_checked():
    class Backup:
        name, priority = "TencentFetcher", 1
        def get_daily_data(self, code, **kwargs):
            assert kwargs["end_date"] == "2026-12-02"
            return pd.DataFrame([{"date": "2026-12-01", "close": 100},
                {"date": "2026-12-02", "open": 100, "high": 102, "low": 99, "close": 101}])
    manager = DataFetcherManager(fetchers=[Backup()])
    live = UnifiedRealtimeQuote(code="603077", name="fixture", source=RealtimeSource.TENCENT,
        quote_date="2026-12-03", provider_timestamp=NOW.isoformat(), price=101, high=0, low=0, change_pct=0)
    with patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        chosen = manager.select_closed_session_quote("603077", live, daily_context(), current_time=NOW)
        quality = manager.validate_quote_data("603077", chosen)
    assert quality["status"] == "verified"
    assert chosen.quote_date == "2026-12-02" and chosen.provider_timestamp is None
    assert chosen.separate_live_observation["quote_date"] == "2026-12-03"
    assert live.high == 0 and live.quote_date == "2026-12-03"
    assert quality["source"] == "tushare" and quality["backup_source"] == "tencent"
    # History/indicator checks retain their day/price contract; the manager proves closure.
    assert assess_quote(chosen, session_date="2026-12-02", now=NOW)["issues"] == []


@pytest.mark.parametrize("mutation", ["missing_source", "wrong_day", "missing_ohlc", "same_upstream"])
def test_invalid_closed_snapshot_does_not_manufacture_verification(mutation):
    context = daily_context()
    if mutation == "missing_source": context["today"].pop("data_source")
    if mutation == "wrong_day": context["today"]["date"] = "2026-12-01"
    if mutation == "missing_ohlc": context["today"]["high"] = 0
    quote = closed_daily_quote("603077", context, session_date="2026-12-02")
    if mutation != "same_upstream":
        assert quote is None
    else:
        manager = DataFetcherManager(fetchers=[SimpleNamespace(name="Offline", priority=1)])
        quote._validation_candidates = [closed_daily_quote("603077", context, session_date="2026-12-02")]
        with patch("src.core.trading_calendar.get_market_now", return_value=NOW):
            assert manager.validate_quote_data("603077", quote)["status"] == "unverified"


def test_rate_limit_is_not_permission_denial():
    message = "抱歉，您访问接口(index_daily)频率超限(1次/分钟)，具体频次详情如下。"
    assert is_tushare_rate_limit_message(message)
    assert not is_tushare_permission_message(message, code=40203)
    assert is_tushare_permission_message("您没有接口(rt_k)访问权限", code=40203)


def test_source_display_distinguishes_expected_and_actual_dates():
    result = SimpleNamespace(dashboard={"quote_validation": {"session_date": "2026-12-02", "quote_date": "2026-12-03",
        "provider_timestamp": NOW.isoformat(), "source": "tencent", "issues": ["wrong_trading_session", "invalid_ohlc"]}})
    text = format_report_evidence(result)
    assert "期望交易日" in text and "上游实际日期" in text
    assert "2026-12-02" in text and "2026-12-03" in text and "开高低" in text


def test_company_news_excludes_other_stocks_policy_fillers_garbled_and_old_research():
    def item(title, category="sector_news", score=0, date=None):
        return SearchResult(title=title, snippet="offline", url="https://example.com/news", source="fixture",
            published_date=date, relevance_category=category, relevance_score=score)
    response = SearchResponse(query="offline", provider="fixture", results=[
        item("突发利空688246被立案"), item("违规减持处罚规则今日实施"), item("ǵ(300296)_йϸ_˲ƾ"),
        item("利亚德AI分析 目标价8元", "direct_company_news", 100),
        item("利亚德2021年三季报点评", "direct_company_news", 100),
        item("利亚德300296回购公告", "direct_company_news", 100, "2026-12-02")])
    filtered = SearchService._filter_ranked_news_for_context(response, log_scope="fixture", stock_code="300296",
        stock_name="利亚德", dimension="risk_check")
    assert [x.title for x in filtered.results] == ["利亚德300296回购公告"]


def test_failure_notice_does_not_count_a_missing_stock_as_a_scored_result():
    result = SimpleNamespace(dashboard={"batch_failures": [{"code": "002249", "reason": "timeout"}]})
    report = format_analysis_failures([result])
    assert "002249" in report and "分析超时" in report and "评分" not in report


@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("method", ["generate_wechat_dashboard", "generate_aggregate_report"])
def test_failed_stock_is_visible_in_both_renderers_without_changing_success_count(renderer, method):
    from src.analyzer import AnalysisResult
    from src.notification import NotificationService
    result = AnalysisResult(code="603077", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="观望",
        dashboard={"batch_failures": [{"code": "002249", "reason": "timeout"}]})
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config), \
            patch("src.notification.get_market_now", return_value=NOW), patch("src.services.report_renderer.get_market_now", return_value=NOW):
        service = NotificationService()
        text = service.generate_aggregate_report([result], "simple") if method == "generate_aggregate_report" else service.generate_wechat_dashboard([result])
    assert "002249" in text and "分析超时" in text
    assert "09:22" in text and "未完成分析的股票" in text
    assert result.success


def test_run_summary_reports_partial_analysis_and_api_acceptance_separately():
    text = summarize_analysis_log("Succeeded: 3, failed: 1\nWeChat Work message sent successfully\n", "success")
    assert "3 completed, 1 incomplete" in text and "accepted by API: 1" in text
    assert "not confirmation" in text


def test_schedule_diagnostics_never_treat_manual_branch_runs_as_scheduled_delivery():
    now = datetime(2026, 12, 3, 10, 7, tzinfo=TZ)
    run = {"event": "workflow_dispatch", "head_branch": "main", "path": ".github/workflows/00-daily-analysis.yml",
        "display_title": "每日股票分析 · schedule · 37 0 * * 2-5",
        "created_at": "2026-12-03T00:40:00Z", "status": "completed", "conclusion": "success"}
    assert check_expected_runs(now, [run], "main")[0]["status"] == "missing"
    run["event"] = "schedule"
    assert check_expected_runs(now, [run], "main")[0]["status"] == "unverified"
    run["conclusion"] = "failure"
    assert check_expected_runs(now, [run], "main")[0]["status"] == "failed"
    run["display_title"] = "每日股票分析 · schedule · 17 10 * * 1-5"
    assert check_expected_runs(now, [run], "main")[0]["status"] == "missing"
    assert not check_expected_runs(datetime(2026, 12, 5, 10, 7, tzinfo=TZ), [], "main")
