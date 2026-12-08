"""Offline acceptance regressions for the December 7 manual report."""
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import requests

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()

from data_provider.akshare_fetcher import AkshareFetcher, fetch_main_index_quotes
from data_provider.base import DataFetcherManager
from data_provider.realtime_types import CN_MAIN_INDICES
from data_provider.tencent_fetcher import TencentFetcher
from data_provider.yfinance_fetcher import YfinanceFetcher
from src.analyzer import AnalysisResult, GeminiAnalyzer, _ma5_bias_warning, fill_price_position_if_needed
from src.config import Config
from src.core.market_profile import get_profile
from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview
from src.search_service import SearchResult, SearchResponse, SearchService, TavilySearchProvider

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 7, 15, 21, tzinfo=TZ)


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Live HTTP is prohibited")
    monkeypatch.setattr("requests.sessions.Session.request", reject)


def quote_payload(source, symbols=None, stamp="2026-12-07", time="15:10:00"):
    records = []
    for code in symbols or CN_MAIN_INDICES:
        if source == "sina":
            fields = [""] * 32
            for i, value in {0: "index", 1: "100", 2: "100", 3: "101", 4: "102", 5: "99",
                             8: "1000", 9: "100000", 30: stamp, 31: time}.items():
                fields[i] = value
            records.append(f'var hq_str_{code}="{",".join(fields)}";')
        else:
            fields = [""] * 52
            for i, value in {1: "index", 2: code[2:], 3: "101", 4: "100", 5: "100", 6: "10",
                             30: stamp.replace("-", "") + time.replace(":", ""), 31: "1", 32: "1",
                             33: "102", 34: "99", 35: "101/10/100000", 37: "10", 43: "3", 44: "-", 45: "-"}.items():
                fields[i] = value
            records.append(f'v_{code}="{"~".join(fields)}";')
    return "\n".join(records)


def response(payload):
    return Mock(text=payload, status_code=200)


@pytest.mark.parametrize("source", ["sina", "tencent"])
def test_direct_index_batch_preserves_symbols_units_and_provider_time(source, monkeypatch):
    get = Mock(return_value=response(quote_payload(source)))
    monkeypatch.setattr("requests.get", get)
    fetcher = TencentFetcher() if source == "tencent" else AkshareFetcher.__new__(AkshareFetcher)
    rows = fetcher.get_main_indices("cn")
    assert {row["code"] for row in rows} == set(CN_MAIN_INDICES)
    assert all(row["source"] == source and row["amount"] == 100000 and row["volume"] == 1000 for row in rows)
    assert all(row["quote_date"] == "2026-12-07" and row["provider_timestamp"] == "2026-12-07T15:10:00+08:00" for row in rows)
    assert get.call_count == 1 and get.call_args.kwargs["timeout"] == (1, 2)
    assert "sh000001" in get.call_args.args[0] and "sz000001" not in get.call_args.args[0]
    assert fetcher.get_main_indices("us") is None
    assert get.call_count == 1


@pytest.mark.parametrize("source", ["sina", "tencent"])
def test_bad_rows_do_not_hide_other_indices_or_admit_a_colliding_stock(source, monkeypatch):
    payload = quote_payload(source, ["sh000001", "sz399001"])
    payload += '\nv_sh600519="wrong";\nvar hq_str_sz000001="stock";'
    if source == "tencent":
        payload = payload.replace('index~000001~', 'index~000016~')
    else:
        payload = payload.replace('hq_str_sh000001="index,100,100,101,102,99', 'hq_str_sh000001="short')
    monkeypatch.setattr("requests.get", Mock(return_value=response(payload)))
    rows = fetch_main_index_quotes(source)
    assert [row["code"] for row in rows] == ["sz399001"]


def test_two_direct_batches_verify_before_slow_providers_consume_the_budget(monkeypatch):
    def get(url, **kwargs):
        return response(quote_payload("sina" if "sinajs" in url else "tencent"))
    monkeypatch.setattr("requests.get", get)
    slow = SimpleNamespace(name="TushareFetcher", priority=-1, get_main_indices=Mock(side_effect=AssertionError("slow source should not be needed")))
    manager = DataFetcherManager(fetchers=[slow, TencentFetcher(), AkshareFetcher.__new__(AkshareFetcher)])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        rows = manager.get_main_indices("cn")
    assert len(rows) == 6
    assert all(row["quality_verification"]["status"] == "verified" for row in rows)
    assert all(row["quality_verification"]["coverage_complete"] for row in rows)
    assert {row["quality_verification"]["backup_source"] for row in rows} == {"sina"}
    slow.get_main_indices.assert_not_called()


@pytest.mark.parametrize("stamp,time", [("2026-12-04", "15:10:00"), ("2026-12-07", "14:57:00"), ("", "")])
def test_matching_index_prices_cannot_override_wrong_day_or_incomplete_close(stamp, time, monkeypatch):
    monkeypatch.setattr("requests.get", lambda url, **_: response(quote_payload(
        "sina" if "sinajs" in url else "tencent", stamp=stamp, time=time)))
    manager = DataFetcherManager(fetchers=[TencentFetcher(), AkshareFetcher.__new__(AkshareFetcher)])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        rows = manager.get_main_indices("cn")
    assert rows and all(row["quality_verification"]["status"] == "unverified" for row in rows)


def test_direct_http_failure_is_bounded_and_returns_no_fabricated_zeroes(monkeypatch):
    monkeypatch.setattr("requests.get", Mock(side_effect=requests.Timeout()))
    assert TencentFetcher().get_main_indices("cn") == []


def hist(days, closes):
    return pd.DataFrame({"Close": closes, "Open": [100] * len(days), "High": [103] * len(days),
                         "Low": [99] * len(days), "Volume": [1000] * len(days)}, index=pd.to_datetime(days))


def test_yahoo_recovers_prior_session_and_uses_whole_recovered_frame():
    ticker = SimpleNamespace(history=Mock(side_effect=[hist(["2026-12-07"], [101]),
        hist(["2026-12-07", "2026-12-04"], [102, 100])]))
    row = YfinanceFetcher()._fetch_yf_ticker_data(SimpleNamespace(Ticker=Mock(return_value=ticker)), "offline", "fixture", "sh000001")
    assert [call.kwargs["period"] for call in ticker.history.call_args_list] == ["5d", "1mo"]
    assert row["current"] == 102 and row["prev_close"] == 100 and row["change_pct"] == 2
    assert row["amount"] is None and "provider_timestamp" not in row


@pytest.mark.parametrize("extended", [hist(["2026-12-03", "2026-12-04"], [99, 100]),
                                      hist(["2026-12-07"], [101]), RuntimeError("offline")])
def test_yahoo_does_not_borrow_stale_prior_close_or_invent_missing_values(extended):
    ticker = SimpleNamespace(history=Mock(side_effect=[hist(["2026-12-07"], [101]), extended]))
    row = YfinanceFetcher()._fetch_yf_ticker_data(SimpleNamespace(Ticker=Mock(return_value=ticker)), "offline", "fixture", "sh000001")
    assert row["current"] == 101
    assert all(row[key] is None for key in ("prev_close", "change_pct", "amplitude", "amount"))


@pytest.mark.parametrize("title,url,dimension", [
    ("交易复盘 - 你可能还喜欢 - App Store", "https://apps.apple.com/cn/app/offline", "market_news"),
    ("Stock market app", "https://play.google.com/store/apps/details?id=offline", "market_news"),
    ("周末消息堆料！明天A股这3个板块有望爆发，资金早已提前进场", "https://example.invalid/view", "market_news"),
    ("东方新能目标价是多少？2026年11月机构目标价区间与测算逻辑解读", "https://example.invalid/qa", "market_analysis"),
])
def test_store_listings_and_prediction_fillers_cannot_enter_news(title, url, dimension):
    item = SearchResult(title=title, snippet="大盘股票市场分析", url=url, source="offline", published_date=None)
    admitted = SearchService._filter_ranked_news_for_context(SearchResponse(query="offline", results=[item], provider="offline"),
        log_scope="offline", dimension=dimension)
    assert not admitted.results


def test_business_news_about_app_metrics_is_preserved():
    item = SearchResult(title="某公司发布财报：应用下载量同比增长30%", snippet="收入和订阅用户增长",
                        url="https://example.invalid/news/earnings", source="offline")
    assert not SearchService._has_low_quality_news_page_signal(item)


def news(title="贵州茅台600519发布回购公告", days=0):
    return SearchResult(title=title, snippet="贵州茅台600519发布公司公告", url="https://example.invalid/news",
                        source="offline", published_date=(datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat())


def service_with(providers):
    service = SearchService(bocha_keys=["offline-placeholder"], searxng_public_instances_enabled=False,
                            news_max_age_days=3, news_strategy_profile="short")
    service._providers = providers
    return service


def search_response(items, provider="offline"):
    return SearchResponse(query="offline", results=items, provider=provider)


def test_filtered_empty_news_switches_engine_without_losing_other_dimensions():
    a = SimpleNamespace(name="primary", is_available=True, search=Mock(return_value=search_response([news(days=60)])))
    b = SimpleNamespace(name="backup", is_available=True, search=Mock(side_effect=[search_response([news()]),
        search_response([news("贵州茅台机构首次覆盖研报")])]))
    service = service_with([a, b])
    with patch("src.search_service.time.sleep"):
        result = service.search_comprehensive_intel("600519", "贵州茅台", max_searches=2)
    assert list(result) == ["latest_news", "market_analysis"]
    assert result["latest_news"].results[0].title == "贵州茅台600519发布回购公告"
    assert a.search.call_count == 1 and b.search.call_count == 2
    assert [call.kwargs["days"] for call in b.search.call_args_list] == [3, 180]


def test_empty_strict_dimension_has_only_one_alternate_attempt():
    providers = [SimpleNamespace(name=str(i), is_available=True, search=Mock(return_value=search_response([]))) for i in range(4)]
    with patch("src.search_service.time.sleep"):
        result = service_with(providers).search_comprehensive_intel("600519", "贵州茅台", max_searches=1)
    assert not result["latest_news"].results
    assert [p.search.call_count for p in providers] == [1, 1, 0, 0]


def test_valid_primary_does_not_pay_for_an_unneeded_backup():
    a = SimpleNamespace(name="primary", is_available=True, search=Mock(return_value=search_response([news()])))
    b = SimpleNamespace(name="backup", is_available=True, search=Mock(side_effect=AssertionError("unneeded backup")))
    with patch("src.search_service.time.sleep"):
        result = service_with([a, b]).search_comprehensive_intel("600519", "贵州茅台", max_searches=1)
    assert result["latest_news"].results and b.search.call_count == 0


def test_failed_engine_recovers_with_tavily_news_topic_and_same_window():
    primary = SimpleNamespace(name="primary", is_available=True, search=Mock(side_effect=RuntimeError("offline")))
    backup = Mock(spec=TavilySearchProvider)
    backup.name, backup.is_available = "tavily", True
    backup.search.return_value = search_response([news()])
    with patch("src.search_service.time.sleep"):
        result = service_with([primary, backup]).search_comprehensive_intel("600519", "贵州茅台", max_searches=1)
    assert result["latest_news"].results
    assert backup.search.call_args.kwargs["topic"] == "news"
    assert backup.search.call_args.kwargs["days"] == 3


@pytest.mark.parametrize("bias", [-6.1, -5, -1])
@pytest.mark.parametrize("language", ["zh", "en", "ko"])
def test_negative_bias_is_not_labelled_safe_or_a_positive_chasing_risk(bias, language):
    for legacy in (False, True):
        text = _ma5_bias_warning(bias, language, legacy=legacy)
        assert "Safe range" not in text and "安全范围" not in text
        assert "do not chase!" not in text and "严禁追高" not in text
        assert "低于MA5" in text if language == "zh" else "below ma5" in text.lower()


@pytest.mark.parametrize("bias", [None, float("nan"), float("inf")])
def test_missing_bias_is_not_treated_as_zero_or_safe(bias):
    assert "缺失" in _ma5_bias_warning(bias)


def test_model_bias_status_is_corrected_without_rewriting_raw_response():
    result = AnalysisResult(code="300296", name="offline", sentiment_score=50, trend_prediction="震荡", operation_advice="观望",
        raw_response="original model text", dashboard={"data_perspective": {"price_position": {"bias_ma5": 6.1, "bias_status": "安全范围"}},
        "battle_plan": {"action_checklist": ["❌ 检查项2：乖离率-6.1%，严禁追高", "⚠️ 量能尚待验证"]}})
    trend = {"bias_ma5": -6.1}
    before = copy.deepcopy(trend)
    fill_price_position_if_needed(result, trend)
    position = result.dashboard["data_perspective"]["price_position"]
    assert position["bias_ma5"] == -6.1 and position["bias_status"] == "危险" and "下跌" in position["bias_description"]
    assert "严禁追高" not in result.get_checklist()[0]
    assert result.get_checklist()[1] == "⚠️ 量能尚待验证"
    assert result.raw_response == "original model text" and trend == before


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("legacy", [False, True])
def test_real_prompt_uses_signed_bias_and_preserves_missing_ma10(language, legacy):
    with patch.object(GeminiAnalyzer, "_init_litellm", return_value=None):
        analyzer = GeminiAnalyzer(use_legacy_default_prompt=legacy)
    context = {"code": "300296", "date": "2026-12-07", "today": {"close": 4.71},
               "trend_analysis": {"bias_ma5": -6.1, "bias_ma10": None, "signal_reasons": [], "risk_factors": []}}
    prompt = analyzer._format_prompt(context, "offline", report_language=language)
    assert "-6.10%" in prompt
    assert "N/A" in prompt
    assert "取绝对值" in prompt if language == "zh" else "signed and negative" in prompt
    line = next(line for line in prompt.splitlines() if "-6.10%" in line)
    assert "安全范围" not in line and "Safe range" not in line


def market_analyzer(language="zh"):
    value = MarketAnalyzer.__new__(MarketAnalyzer)
    value.region = "cn"
    value.profile = get_profile("cn")
    value.config = Config(stock_list=[], report_language=language)
    return value


def complete_indices():
    return [MarketIndex(code=code, name=name, current=101, change_pct=1, open=100, high=102, low=99,
        quote_date="2026-12-07", source="sina", quality_verification={"status": "verified", "coverage_complete": True})
        for code, name in CN_MAIN_INDICES.items()]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_verified_indices_with_missing_breadth_cannot_enable_model_positions_or_high_scores(language):
    value = market_analyzer(language)
    overview = MarketOverview(date="2026-12-07", indices=complete_indices(),
                              top_sectors=[{"name": "offline-sector", "change_pct": 2}])
    assert value._quotes_verified(overview) and not value._review_inputs_verified(overview)
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        payload = value.build_market_review_payload(overview, [], "仓位80%", llm_structured={
            "summary": {"temperature": 99, "position_advice": "80%"}})
    assert payload["summary"]["temperature"] == payload["market_light"]["score"] == 50
    assert payload["summary"]["position_advice"] is None and "80%" not in str(payload)
    assert "已取得板块榜" in payload["markdown_report"] if language == "zh" else "rankings were obtained" in payload["markdown_report"]
    assert "指数行情已通过" in payload["markdown_report"] if language == "zh" else "Index quotes passed" in payload["markdown_report"]


def test_known_zero_limit_counts_are_valid_when_breadth_and_turnover_are_present():
    value = market_analyzer()
    overview = MarketOverview(date="2026-12-07", indices=complete_indices(), up_count=1000, down_count=2000,
        flat_count=20, limit_up_count=0, limit_down_count=0, total_amount=10000,
        statistics_verification={"status": "verified", "session_date": "2026-12-07", "quote_date": "2026-12-07",
                                 "source": "sina", "backup_source": "tushare"})
    assert value._review_inputs_verified(overview)


def test_missing_market_inputs_never_enter_the_model_report_path():
    value = market_analyzer()
    value.get_market_overview = Mock(return_value=MarketOverview(date="2026-12-07", indices=complete_indices()))
    value.search_market_news = Mock(return_value=[])
    value._merge_persisted_market_intelligence = Mock(return_value=[])
    value.generate_market_review = Mock(side_effect=AssertionError("No model call with missing breadth"))
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        result = value._run_daily_review_parts()
    assert result.structured_payload["summary"]["position_advice"] is None
    value.generate_market_review.assert_not_called()


def test_persisted_intelligence_cannot_reintroduce_store_or_prediction_pages():
    value = market_analyzer()
    items = [{"title": "交易复盘 - 你可能还喜欢 - App Store", "url": "https://apps.apple.com/cn/app/offline"},
             {"title": "明天A股这3个板块有望爆发", "url": "https://example.invalid/predict"},
             {"title": "监管部门发布信息披露新规", "url": "https://example.invalid/policy"}]
    with patch("src.market_analyzer.IntelligenceService") as service:
        service.return_value.list_items.return_value = {"items": items}
        result = value._merge_persisted_market_intelligence([])
    assert [item["title"] for item in result] == ["监管部门发布信息披露新规"]


@pytest.mark.parametrize("region", ["cn", "tw"])
def test_historical_review_is_not_rewritten_by_the_runners_current_premarket_clock(region):
    value = market_analyzer()
    value.region, value.profile = region, get_profile(region)
    morning = NOW.replace(hour=8)
    text = "2026-06-05 大盘复盘\n明日交易计划：等待确认。"
    with patch("src.market_analyzer.get_market_now", return_value=morning):
        assert value._phase_report_text(text, report_date="2026-06-05") == text


@pytest.mark.parametrize("region", ["cn", "tw"])
def test_current_session_still_uses_premarket_observation_language(region):
    value = market_analyzer()
    value.region, value.profile = region, get_profile(region)
    morning = NOW.replace(hour=8)
    with patch("src.market_analyzer.get_market_now", return_value=morning):
        text = value._phase_report_text("大盘复盘\n明日交易计划", report_date="2026-12-07")
    assert "盘前观察" in text and "今日开盘观察计划" in text


# PR review regressions: public advice, aggregate provenance, report periods.
@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_unverified_advice_is_consistent_across_all_public_report_blocks(renderer, language):
    from src.notification import NotificationService
    from src.services.quote_validation import guard_unverified_result
    result = AnalysisResult(code="600519", name="offline", sentiment_score=99, trend_prediction="看多",
        operation_advice="买入", report_language=language, raw_response="raw 80% advice",
        risk_warning="Buy 80%", technical_analysis="Buy 80%", short_term_outlook="Buy 80%",
        dashboard={
            "phase_decision": {"phase_context": {"phase": "intraday"}, "immediate_action": "Buy 80%",
                              "watch_conditions": ["Buy 80%"], "next_check_time": "Buy 80%"},
            "strategy_synthesis": {"final_signal": "buy", "confidence": .99, "supporting_skills": [
                {"skill_id": "bull_trend", "signal": "buy", "confidence": .99}]},
            "battle_plan": {"action_checklist": ["Buy 80%"], "sniper_points": {"ideal_buy": "80%"}},
        })
    original = copy.deepcopy(result.dashboard)
    dashboard_alias = result.dashboard
    result.analysis_context_pack_overview = {"data_quality": {"limitations": ["daily_bars: missing"]}}
    guard_unverified_result(result, SimpleNamespace(quality_verification={"status": "unverified"}))
    config = Config(stock_list=[], report_language=language, report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config):
        notifier = NotificationService()
        reports = [notifier.generate_dashboard_report([result]), notifier.generate_wechat_dashboard([result]),
                   notifier.generate_single_stock_report(result)]
    assert all("80%" not in report and "99%" not in report for report in reports)
    assert result.dashboard["strategy_synthesis"] == {}
    assert result.dashboard["phase_decision"]["watch_conditions"] == []
    assert "daily_bars: missing" in result.dashboard["phase_decision"]["data_limitations"]
    assert result.raw_response == "raw 80% advice" and dashboard_alias == original
    assert result.sentiment_score == 50 and result.action == "watch"


def verified_stats(day="2026-12-07", source="tushare", **kwargs):
    return {"up_count": 4900, "down_count": 100, "limit_up_count": 100, "limit_down_count": 0,
            "total_amount": 10000, "source": source, "quote_date": day, "snapshot_kind": "daily_close", **kwargs}


@pytest.mark.parametrize("kind", ["old_date", "missing_date", "same_feed", "disagreement", "missing_timestamp"])
def test_statistics_cannot_borrow_verified_indices_or_claim_an_independent_date(kind):
    from src.services.quote_validation import assess_market_stats, compare_market_stats
    a, b = verified_stats(), verified_stats(source="tickflow")
    if kind == "old_date": b["quote_date"] = "2026-12-04"
    if kind == "missing_date": b.pop("quote_date")
    if kind == "same_feed": b["source"] = "tushare"
    if kind == "disagreement": b["total_amount"] = 5000
    if kind == "missing_timestamp": b["snapshot_kind"] = "realtime"
    check = lambda row: assess_market_stats(row, session_date="2026-12-07", now=NOW,
                                             session_close=NOW.replace(hour=15, minute=0))
    quality = compare_market_stats(a, b, check(a), check(b))
    assert quality["status"] == "unverified"


def test_verified_market_statistics_preserve_real_date_sources_and_payload():
    from src.services.quote_validation import assess_market_stats, compare_market_stats
    a, b = verified_stats(), verified_stats(source="tickflow")
    check = lambda row: assess_market_stats(row, session_date="2026-12-07", now=NOW,
                                             session_close=NOW.replace(hour=15, minute=0))
    quality = compare_market_stats(a, b, check(a), check(b))
    assert quality["status"] == "verified"
    value = market_analyzer()
    overview = MarketOverview(date="2026-12-07", indices=complete_indices(), statistics_verification=quality,
                              **{key: a[key] for key in ("up_count", "down_count", "limit_up_count", "limit_down_count", "total_amount")})
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        assert value._review_inputs_verified(overview)
        payload = value.build_market_review_payload(overview, [], "valid report")
    assert payload["statistics_verification"]["source"] == "tushare"
    assert payload["statistics_verification"]["backup_source"] == "tickflow"
    assert value._build_market_light_scores(overview)["score"] > 70


def test_old_unverified_statistics_never_enable_market_score_or_model_report():
    value = market_analyzer()
    value.data_manager = SimpleNamespace(get_market_stats=Mock(return_value={
        **verified_stats(day="2026-12-04"), "quality_verification": {"status": "unverified", "quote_date": "2026-12-04"}}))
    overview = MarketOverview(date="2026-12-07", indices=complete_indices())
    value._get_market_statistics(overview)
    assert not value._review_inputs_verified(overview)
    assert value._build_market_light_scores(overview)["score"] == 50
    value.get_market_overview = Mock(return_value=overview)
    value.search_market_news = Mock(return_value=[])
    value._merge_persisted_market_intelligence = Mock(return_value=[])
    value.generate_market_review = Mock(side_effect=AssertionError("No model request"))
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        report = value._run_daily_review_parts()
    assert report.structured_payload["summary"]["position_advice"] is None
    assert "2026-12-04" in report.report


def test_manager_cross_checks_only_distinct_source_statistics_with_original_session():
    sources = [SimpleNamespace(name=name, priority=i, get_market_stats=Mock(return_value=data))
        for i, (name, data) in enumerate([
            ("TushareFetcher", verified_stats()), ("EfinanceFetcher", verified_stats(source="tushare")),
            ("TickStatsFixture", verified_stats(source="tickflow"))])]
    manager = DataFetcherManager(fetchers=sources)
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        result = manager.get_market_stats(verify_session=True)
    assert all(source.get_market_stats.call_count == 1 for source in sources)
    assert result["quality_verification"]["status"] == "verified"
    assert result["quality_verification"]["source"] != result["quality_verification"]["backup_source"]


def test_market_stats_metadata_never_uses_receipt_day_or_mixed_sessions():
    from data_provider.realtime_types import market_stats_metadata
    valid = [{"trade_date": "20261207"}, {"trade_date": "20261207"}]
    assert market_stats_metadata(valid, source="tushare", snapshot_kind="daily_close")["quote_date"] == "2026-12-07"
    for rows in ([{}, {}], [{"trade_date": "20261207"}, {"trade_date": "20261204"}]):
        assert "quote_date" not in market_stats_metadata(rows, source="tushare")
    dated = [{"trade_time": "2026-12-07 14:57:00"}, {"trade_time": "2026-12-07 15:00:00"}]
    assert "14:57:00" in market_stats_metadata(dated, source="tushare")["provider_timestamp"]


@pytest.mark.parametrize("periods", [["2099-09-30"], ["invalid"], [None]])
def test_invalid_only_financial_periods_cannot_fall_back_to_first_row(periods):
    from data_provider.fundamental_adapter import AkshareFundamentalAdapter, _extract_latest_row
    frame = pd.DataFrame({"报告期": periods, "营业收入": [999] * len(periods)})
    assert _extract_latest_row(frame, "600519") is None
    with patch.object(AkshareFundamentalAdapter, "_call_df_candidates", return_value=(frame, "offline", [])):
        bundle = AkshareFundamentalAdapter().get_fundamental_bundle("600519", financial_only=True)
    assert not bundle["earnings"].get("financial_report") and not bundle["growth"]


def test_financial_period_priority_and_announcement_dates_cannot_restore_future_rows():
    from data_provider.fundamental_adapter import _extract_latest_row
    frame = pd.DataFrame({"报告期": ["2099-09-30", "2026-09-30", "2026-06-30"],
                          "日期": ["2026-09-30"] * 3, "ann_date": ["20261001", "20991001", "20260801"],
                          "营业收入": [999, 998, 100]})
    assert _extract_latest_row(frame, "600519")["营业收入"] == 100



def test_future_financial_core_is_rejected_again_at_the_aggregation_boundary():
    manager = DataFetcherManager(fetchers=[SimpleNamespace(name="OfflineFixture", priority=1)])
    core = {"earnings": {"financial_report": {"report_date": "2099-09-30", "revenue": 999}},
            "growth": {"roe": 99}}
    cfg = Config(stock_list=[])
    with patch("src.config.get_config", return_value=cfg), patch.object(manager._fundamental_adapter, "get_fundamental_bundle", side_effect=[core, {}]):
        bundle, _, _ = manager._fetch_cn_fundamental_bundle("600519", 1)
    assert not bundle["earnings"].get("financial_report") and not bundle["growth"]
    assert "akshare:invalid_or_future_report_period" in bundle["errors"]


def test_market_statistics_timeout_does_not_block_a_fast_independent_backup():
    from threading import Event
    import time
    release = Event()
    def hang():
        release.wait(3)
    sources = [SimpleNamespace(name="SlowStatsFixture", priority=0, get_market_stats=hang),
        SimpleNamespace(name="StatsA", priority=1, get_market_stats=lambda: verified_stats()),
        SimpleNamespace(name="StatsB", priority=2, get_market_stats=lambda: verified_stats(source="sina"))]
    manager = DataFetcherManager(fetchers=sources)
    bounded = manager._run_with_timeout
    try:
        with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW), patch.object(manager, "_run_with_timeout", side_effect=lambda task, budget, *args, **kwargs: bounded(task, min(.03, budget), *args, **kwargs)):
            start = time.monotonic()
            result = manager.get_market_stats(verify_session=True)
        assert result["quality_verification"]["status"] == "verified"
        assert time.monotonic() - start < .5
    finally:
        release.set()



def test_suspended_rows_do_not_date_or_invalidate_the_measured_market_statistics():
    from data_provider.realtime_types import market_stats_metadata
    rows = [{"trade_date": "20261207", "amount": 1000}, {"trade_date": "20261204", "amount": 0}]
    assert market_stats_metadata(rows, source="tushare")["quote_date"] == "2026-12-07"
    rows[1]["amount"] = 1000
    assert "quote_date" not in market_stats_metadata(rows, source="tushare")


@pytest.mark.parametrize("realtime", [False, True])
def test_tushare_statistics_adapter_retains_returned_dates_and_requests_realtime_time(realtime):
    from data_provider.tushare_fetcher import TushareFetcher
    value = TushareFetcher.__new__(TushareFetcher)
    value._api = object()
    value._get_china_now = Mock(return_value=NOW.replace(hour=12 if realtime else 18))
    value._get_trade_dates = Mock(return_value=["20261204", "20261207"])
    value.is_api_denied = Mock(return_value=False)
    raw = pd.DataFrame([{"ts_code": "600519.SH", "name": "offline", "close": 101,
                         "pre_close": 100, "amount": 1000, "trade_date": "20261204",
                         "trade_time": "2026-12-04 15:00:00"}])
    value._call_api_with_rate_limit = Mock(side_effect=[raw] if realtime else [
        raw.drop(columns=["name"]), raw[["ts_code", "name"]]])
    result = value.get_market_stats()
    assert result["quote_date"] == "2026-12-04"  # Not the requested/receipt day, Dec 7.
    assert result["source"] == "tushare"
    if realtime:
        assert "trade_time" in value._call_api_with_rate_limit.call_args.kwargs["fields"].split(",")
    else:
        assert result["snapshot_kind"] == "daily_close"



@pytest.mark.parametrize("region", ["cn", "hk", "us", "jp", "kr", "tw"])
def test_statistical_session_verification_is_scoped_to_cn_callers(region):
    value = market_analyzer()
    value.region = region
    value.data_manager = SimpleNamespace(get_market_stats=Mock(return_value={}))
    value._get_market_statistics(MarketOverview(date="2026-12-07"))
    value.data_manager.get_market_stats.assert_called_once_with(
        purpose=f"market_review:{region}", **({"verify_session": True} if region == "cn" else {}))
