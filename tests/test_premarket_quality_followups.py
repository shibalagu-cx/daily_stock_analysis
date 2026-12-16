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


def closing_reference(**changes):
    values = dict(code="603077", name="fixture", source=RealtimeSource.TENCENT,
        quote_date="2026-12-02", provider_timestamp="2026-12-02T15:10:00+08:00",
        price=101, pre_close=100, change_pct=1, open_price=100, high=102, low=99,
        pe_ratio=-10, pb_ratio=0.86, volume_ratio=0.57, turnover_rate=1.2)
    return UnifiedRealtimeQuote(**{**values, **changes})


def test_closed_snapshot_retains_same_session_reference_fields_and_provenance():
    manager = DataFetcherManager(fetchers=[])
    live = closing_reference()
    chosen = manager.select_closed_session_quote("603077", live, daily_context(), current_time=NOW)
    assert chosen.pe_ratio == -10 and chosen.pb_ratio == 0.86 and chosen.volume_ratio == 0.57
    assert chosen.provider_timestamp is None and chosen.quote_date == "2026-12-02"
    assert chosen.to_dict()["field_sources"]["pe_ratio"] == {
        "source": "tencent", "quote_date": "2026-12-02", "provider_timestamp": "2026-12-02T15:10:00+08:00"}
    assert live.source == RealtimeSource.TENCENT and live.field_sources is None


@pytest.mark.parametrize("changes", [
    {"quote_date": "2026-12-03", "provider_timestamp": "2026-12-03T09:20:00+08:00"},
    {"provider_timestamp": None}, {"provider_timestamp": "2026-12-02T14:57:00+08:00"},
    {"price": 102}, {"change_pct": 2},
])
def test_closed_snapshot_rejects_auction_incomplete_or_disagreeing_supplements(changes):
    manager = DataFetcherManager(fetchers=[])
    chosen = manager.select_closed_session_quote("603077", closing_reference(**changes), daily_context(), current_time=NOW)
    assert chosen.pe_ratio is None and chosen.volume_ratio is None


def test_secondary_candidate_survives_a_primary_quote_without_date_evidence():
    manager = DataFetcherManager(fetchers=[])
    primary = closing_reference(quote_date=None, provider_timestamp=None, pe_ratio=None, pb_ratio=None)
    primary._validation_candidates = [closing_reference()]
    chosen = manager.select_closed_session_quote("603077", primary, daily_context(), current_time=NOW)
    assert chosen.pe_ratio == -10 and chosen.field_sources["pe_ratio"]["source"] == "tencent"


def test_supplement_with_foreign_field_provenance_cannot_inherit_primary_session():
    manager = DataFetcherManager(fetchers=[])
    live = closing_reference(field_sources={"pe_ratio": {"source": "eastmoney", "quote_date": "2026-12-01"}})
    chosen = manager.select_closed_session_quote("603077", live, daily_context(), current_time=NOW)
    assert chosen.pe_ratio is None and chosen.pb_ratio == 0.86


@pytest.mark.parametrize("title,url,snippet,dimension", [
    ("Yahoo Finance - Stock Market Live, Quotes, Business & Finance News", "https://finance.yahoo.com/", "", "market_news"),
    ("财富号_东方财富网", "https://caifuhao.eastmoney.com/", "", "market_news"),
    ("A股：不出意外，明天行情大概率这样走", "https://example.com/article", "", "market_news"),
    ("东方新能股票代码002310，主营业务及最新股价一文看懂", "https://example.com/article", "", "latest_news"),
    ("牛市早报：美联储加息板上钉钉，某股复牌", "https://example.com/article", "东方新能", "earnings"),
    ("东方新能回购公告", "https://example.com/2018/12/02/article", "东方新能", "latest_news"),
    ("东方新能回购公告", "https://example.com/article", "发布时间：2018-12-02 东方新能", "latest_news"),
    ("东方新能深度分析 - 评级、估值与技术信号", "https://example.com/article", "", "market_analysis"),
])
def test_manual_run_fillers_and_conflicting_publication_dates_are_rejected(title, url, snippet, dimension):
    item = SearchResult(title=title, url=url, snippet=snippet, source="fixture", published_date="2026-12-02",
                        relevance_category="direct_company_news", relevance_score=100)
    response = SearchResponse(query="offline", results=[item], provider="fixture")
    result = SearchService._filter_ranked_news_for_context(response, log_scope="offline",
        stock_code="market" if dimension == "market_news" else "002310", stock_name="东方新能", dimension=dimension)
    assert result.results == []


def test_company_news_guard_keeps_real_event_but_separates_search_absence_and_background():
    import copy
    from src.services.empty_news import guard_news_claims
    dashboard = {"news_sources": [{"title": "样本公司回购股份公告", "snippet": "回购进展", "dimension": "announcements",
        "published_date": "2026-12-02", "url": "https://example.com/article"}], "intelligence": {
        "positive_catalysts": ["2026-12-02：样本公司公告回购进展。", "2026-12-02：主营业务介绍，并非新合同催化。"],
        "risk_alerts": ["2026-12-02：搜索未发现减持处罚，不代表没有风险。", "2026-12-02：技术风险，价格低于MA20。",
                        "2026-12-02：市场早报讨论其他公司处罚。"]},
        "battle_plan": {"action_checklist": ["⚠️ 未见明确 dated 的重大利空"]}}
    original = copy.deepcopy(dashboard)
    result = SimpleNamespace(code="603077", name="样本公司", report_language="zh", dashboard=dashboard, raw_response="raw")
    guard_news_claims(result, now=NOW)
    assert result.dashboard["intelligence"]["positive_catalysts"] == ["2026-12-02：样本公司公告回购进展。"]
    assert result.dashboard["intelligence"]["risk_alerts"] == ["2026-12-02：技术风险，价格低于MA20。"]
    assert "截至 2026-12-03 09:22" in result.dashboard["news_verification_note"]
    assert "dated" not in str(result.dashboard["battle_plan"])
    assert dashboard == original and result.raw_response == "raw"


@pytest.mark.parametrize("date,dimension", [(None, "latest_news"), ("2026-08-01", "earnings"), ("2026-12-04", "announcements")])
def test_background_unknown_or_future_news_cannot_support_a_current_catalyst(date, dimension):
    from src.services.empty_news import guard_news_claims
    result = SimpleNamespace(code="603077", name="样本公司", report_language="en", dashboard={
        "news_sources": [{"title": "样本公司 contract", "dimension": dimension, "published_date": date}],
        "intelligence": {"positive_catalysts": ["2026-12-02 contract"], "risk_alerts": []}})
    guard_news_claims(result, now=NOW)
    assert result.dashboard["intelligence"]["positive_catalysts"] == []


def test_structured_financial_evidence_exposes_all_core_fields_and_zero_without_invention():
    from src.formatters import format_financial_snapshot
    result = SimpleNamespace(fundamental_context={"earnings": {"data": {"financial_report": {
        "report_date": "2026-09-30", "period_basis": "year_to_date", "revenue": 285000000,
        "net_profit_parent": 0, "net_profit_deducted": None, "operating_cash_flow": 101000000,
        "roe": 1.5, "debt_to_assets": 64.96, "source": "fixture", "currency": "CNY",
        "missing_reasons": {"net_profit_deducted": "provider_field_missing"}}}}})
    text = format_financial_snapshot(result)
    assert "年初至报告期末累计" in text and "2.85亿" in text and "经营现金流: 1.01亿" in text
    assert "归母净利: 0.00" in text and "扣非净利: N/A" in text and "ROE: 1.50%" in text
    assert "fixture" in text and "provider_field_missing" in text


def test_market_fallback_preserves_verified_facts_and_explains_stats_failure():
    value = analyzer()
    overview = MarketOverview(date="2026-12-03", indices=[MarketIndex(code=str(i), name=f"指数{i}", current=101,
        change_pct=1 if i else -1, amount=1e8, quality_verification={"status": "verified"}) for i in range(6)],
        top_sectors=[{"name": "样本板块", "change_pct": 1}], statistics_verification={"status": "unverified",
        "issues": ["all_market_statistics_sources_unavailable"], "attempts": [{"provider": "Fixture", "issues": ["timeout"]}]})
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        text = value._generate_unverified_review(overview, [])
    assert "5 涨、1 跌、0 平" in text and "Fixture: timeout" in text
    assert "不将六个指数成交额相加" in text and "待核验原始榜单" in text and "样本板块" in text
    assert "后续核验清单" in text and "仓位0" not in text


@pytest.mark.parametrize("hour", [8, 14, 18])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("with_news", [False, True])
def test_fallback_sections_remain_ordered_with_empty_news_in_every_session(hour, language, with_news):
    value = analyzer(language)
    news = [SearchResult(title="样本公司回购公告", snippet="", url="https://example.com/article", source="fixture")]
    with patch("src.market_analyzer.get_market_now", return_value=NOW.replace(hour=hour)):
        text = value._generate_unverified_review(MarketOverview(date="2026-12-03"), news if with_news else [])
    headings = ["一、", "二、", "三、", "四、", "五、", "六、"] if language == "zh" else [f"### {i}." for i in range(1, 7)]
    positions = [text.index(heading) for heading in headings]
    assert positions == sorted(positions) and all(text.count(heading) == 1 for heading in headings)
    assert "七、" not in text and "### 7." not in text
    assert ("Keep today's auction" in text or "今日集合竞价" in text) == (hour == 8)
    assert ("No eligible recent news" in text or "未取得符合检索窗口" in text) == (not with_news)


def test_tushare_full_market_daily_uses_the_known_session_without_calendar_or_wildcard():
    from data_provider.tushare_fetcher import TushareFetcher
    value = TushareFetcher.__new__(TushareFetcher)
    value._api = object()
    value._get_china_now = Mock(return_value=NOW)
    value._get_trade_dates = Mock(side_effect=AssertionError("session is already verified"))
    value.is_api_denied = Mock(return_value=False)
    value._call_api_with_rate_limit = Mock(side_effect=[pd.DataFrame([
        {"ts_code": "600519.SH", "trade_date": "20261202", "close": 101, "pre_close": 100, "amount": 1000}]),
        pd.DataFrame([{"ts_code": "600519.SH", "name": "fixture"}])])
    stats = value.get_market_stats(session_date="2026-12-02")
    request = value._call_api_with_rate_limit.call_args_list[0]
    assert request.args == ("daily",) and request.kwargs == {"trade_date": "20261202", "limit": 6000}
    assert stats["quote_date"] == "2026-12-02" and stats["up_count"] == 1
    assert stats["total_amount"] == 0.01  # Provider thousands converted to CNY, then 100m units.


def test_stats_manager_supplies_confirmed_session_and_keeps_empty_source_attempts():
    class SessionProvider:
        name, priority = "SessionFixture", 0
        def get_market_stats(self, *, session_date):
            assert session_date == "2026-12-02"
            return None
    manager = DataFetcherManager(fetchers=[SessionProvider()])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        result = manager.get_market_stats(verify_session=True)
    quality = result["quality_verification"]
    assert quality["status"] == "unverified" and quality["session_date"] == "2026-12-02"
    assert quality["attempts"][0]["provider"] == "SessionFixture"
    assert "total_amount" not in result


@pytest.mark.parametrize("duplicate", [False, True])
def test_tushare_full_market_rejects_truncated_pagination_or_duplicate_stocks(duplicate):
    from data_provider.tushare_fetcher import TushareFetcher
    value = TushareFetcher.__new__(TushareFetcher)
    value._api = object()
    value._get_china_now = Mock(return_value=NOW)
    value.is_api_denied = Mock(return_value=False)
    frame = pd.DataFrame({"ts_code": ["600519.SH"] * (2 if duplicate else 6000)})
    value._call_api_with_rate_limit = Mock(side_effect=[frame] if duplicate else [frame, frame])
    assert value.get_market_stats(session_date="2026-12-02") is None
    assert all(call.args == ("daily",) for call in value._call_api_with_rate_limit.call_args_list)


def test_market_profile_and_unproven_orders_are_never_company_catalysts():
    from src.services.empty_news import guard_news_claims
    result = SimpleNamespace(code="603077", name="样本公司", report_language="zh", dashboard={
        "news_sources": [{"title": "样本公司业务介绍", "snippet": "订单信息未知", "dimension": "latest_news", "published_date": "2026-12-02"}],
        "intelligence": {"positive_catalysts": ["2026-12-02：业务介绍未提供订单及直接受益证据。"],
            "risk_alerts": ["2026-12-02：公司受到处罚，估值承压。"]}})
    guard_news_claims(result, now=NOW)
    assert result.dashboard["intelligence"]["positive_catalysts"] == []
    assert result.dashboard["intelligence"]["risk_alerts"] == []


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
