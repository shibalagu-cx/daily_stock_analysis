"""Offline acceptance regressions for the December 3 intraday delivery."""
import hashlib
import logging
import re
import time
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest
import requests

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()

from data_provider.base import DataFetcherManager
from scripts.check_analysis_schedule import summarize_analysis_log
from src.analyzer import AnalysisResult
from src.config import Config
from src.core.pipeline import StockAnalysisPipeline, _DaemonThreadStockExecutor
from src.formatters import format_report_evidence
from src.market_analyzer import MarketIndex, MarketOverview
from src.notification_sender.wechat_sender import WechatSender
from src.search_service import SearchService, SearchResult, SearchResponse
from src.services.quote_validation import guard_unverified_result

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 3, 14, 57, tzinfo=TZ)
CODES = ["000001", "399001", "399006", "000688", "000016", "000300"]


@pytest.mark.parametrize("action", ["buy", "hold", "watch"])
def test_conflicting_conditional_points_are_withheld_for_all_actions_without_losing_raw_data(action):
    import copy
    from src.analyzer import validate_sniper_price_sanity
    from src.utils.sniper_points import extract_sniper_points
    raw = {"ideal_buy": "4.94元", "stop_loss": "4.94元", "take_profit": "5.07元"}
    original = {"battle_plan": {"sniper_points": copy.deepcopy(raw)}}
    result = AnalysisResult(code="600001", name="样本", sentiment_score=50, trend_prediction="震荡",
        operation_advice="观望", decision_type="buy" if action == "buy" else "hold", action=action,
        raw_response=original, dashboard=original)
    warnings = validate_sniper_price_sanity(result, emit_log=False)
    assert "stop_loss_above_ideal_buy" in warnings
    assert result.get_sniper_points() == {} and all(value is None for value in extract_sniper_points(result).values())
    assert result.dashboard["data_perspective"]["price_sanity"]["raw_sniper_points"] == raw
    assert result.raw_response == original
    assert validate_sniper_price_sanity(result, emit_log=False) == warnings
    result.dashboard["news_sources"] = []
    from src.services.empty_news import guard_news_claims
    guard_news_claims(result, now=NOW)
    assert "点位校验" in format_report_evidence(result)


@pytest.mark.parametrize("sequence,invalid", [("跌破4.50元再失守4.80元", True), ("跌破4.80元再失守4.50元", False)])
def test_downside_condition_order_is_checked_without_guessing_new_prices(sequence, invalid):
    from src.analyzer import validate_sniper_price_sanity
    points = {"ideal_buy": "6元", "stop_loss": f"4元（若{sequence}则复核）", "take_profit": "8元"}
    result = AnalysisResult(code="600001", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="观望",
        dashboard={"battle_plan": {"sniper_points": points.copy()}})
    warnings = validate_sniper_price_sanity(result, emit_log=False)
    assert ("reversed_downside_conditions" in warnings) == invalid
    assert result.get_sniper_points() == ({} if invalid else points)


def test_ma_condition_conflict_cannot_be_restored_from_old_markdown_in_share_image():
    from src.analyzer import validate_sniper_price_sanity
    from src.share_image import build_share_image_html
    result = AnalysisResult(code="600001", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="持有",
        dashboard={"battle_plan": {"sniper_points": {"ideal_buy": "6元", "stop_loss": "4元；跌破MA5且进一步失守MA20", "take_profit": "8元"}}})
    assert "reversed_downside_conditions" in validate_sniper_price_sanity(result, {"ma5": 4.94, "ma20": 4.99}, emit_log=False)
    html = build_share_image_html("# 样本 600001 分析报告\n\n### 作战计划\n\n| 点位类型 | 价格 |\n| --- | --- |\n| 理想买入点 | 6.00 |\n| 止损位 | 4.00 |\n| 目标位 | 8.00 |\n",
        structured_payload={"name": result.name, "code": result.code, "dashboard": result.dashboard})
    assert 'class="metric sniper' not in html


@pytest.mark.parametrize("partial", [False, True])
def test_unfinished_volume_never_claims_full_day_shrinkage_or_investor_intent(partial):
    import pandas as pd
    from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult, VolumeStatus
    from src.analyzer import normalize_intraday_volume_claims
    frame = pd.DataFrame({"close": [10.0] * 6 + [9.9], "volume": [1000] * 6 + [100], "is_partial_bar": [False] * 6 + [partial]})
    trend = TrendAnalysisResult(code="600001")
    StockTrendAnalyzer.__new__(StockTrendAnalyzer)._analyze_volume(frame, trend)
    assert "洗盘" not in trend.volume_trend
    assert (trend.volume_status == VolumeStatus.PARTIAL) == partial
    assert (trend.volume_ratio_5d is None) == partial
    result = AnalysisResult(code="600001", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="观望",
        dashboard={"battle_plan": {"action_checklist": ["⚠️ 量能：较昨日0.1倍，确认缩量"]}})
    normalize_intraday_volume_claims(result, {"today": {"is_partial_bar": partial}, "realtime": {"volume_ratio": 1.95}})
    if partial:
        assert "0.1倍" not in str(result.dashboard["battle_plan"])
        assert result.dashboard["data_perspective"]["volume_analysis"]["volume_ratio"] == 1.95
        assert "不可与昨日全天量直接比较" in format_report_evidence(result)
    else:
        assert "0.1倍" in str(result.dashboard["battle_plan"])


@pytest.mark.parametrize("value", [None, float("nan"), float("inf"), -1])
def test_missing_or_corrupt_volume_is_not_zero_or_shrink_confirmation(value):
    import pandas as pd
    from src.stock_analyzer import StockTrendAnalyzer, TrendAnalysisResult, VolumeStatus
    frame = pd.DataFrame({"close": [10.] * 7, "volume": [1000.] * 6 + [value]})
    result = TrendAnalysisResult(code="600001")
    StockTrendAnalyzer.__new__(StockTrendAnalyzer)._analyze_volume(frame, result)
    assert result.volume_ratio_5d is None and result.volume_status == VolumeStatus.UNAVAILABLE


@pytest.mark.parametrize("url,date,dimension,official", [
    ("https://example.com/article", "2026-12-03", "risk_check", False),
    ("https://www.sse.com.cn/disclosure/fixture", "2026-12-03", "risk_check", True),
    ("https://www.sse.com.cn/disclosure/fixture", None, "earnings", False),
])
def test_regulatory_warning_is_consistent_across_risks_summary_checklist_and_sources(url, date, dimension, official):
    import copy
    from src.services.empty_news import guard_news_claims
    dashboard = {"news_sources": [{"title": "样本600001收到警示函", "url": url, "published_date": date,
        "source": "fixture", "dimension": dimension}], "intelligence": {"sentiment_summary": "警示函带来信披风险",
        "risk_alerts": ["2026-12-03：样本收到警示函。"]}, "battle_plan": {"action_checklist": ["⚠️ 检索到警示函，风险待查"]},
        "core_conclusion": {"one_sentence": "警示函构成确定利空"}}
    result = AnalysisResult(code="600001", name="样本", sentiment_score=50, trend_prediction="震荡", operation_advice="观望", dashboard=copy.deepcopy(dashboard), raw_response="original")
    guard_news_claims(result, now=NOW)
    assert result.raw_response == "original"
    if official:
        assert result.dashboard["intelligence"]["risk_alerts"] == dashboard["intelligence"]["risk_alerts"]
        assert "pending_regulatory_sources" not in result.dashboard
    else:
        assert result.dashboard["intelligence"]["risk_alerts"] == []
        assert "尚待核验" in result.dashboard["intelligence"]["sentiment_summary"]
        assert "尚待核验" in str(result.dashboard["battle_plan"]["action_checklist"])
        assert "待核验监管线索" in format_report_evidence(result)
        assert result.dashboard["news_guarded_original_text"]["core_conclusion.one_sentence"] == dashboard["core_conclusion"]["one_sentence"]
        guard_news_claims(result, now=NOW)
        assert result.dashboard["news_guarded_original_text"]["core_conclusion.one_sentence"] == dashboard["core_conclusion"]["one_sentence"]


@pytest.mark.parametrize("title", ["大洋电机商誉坍塌计提超20亿", "东方新能股票002310怎么样？公司背景与基本面全解析"])
def test_undated_material_risk_and_company_primers_are_not_fresh_background(title):
    item = SearchResult(title=title, snippet="样本", url="https://example.com/article", source="fixture",
                        relevance_category="direct_company_news", relevance_score=100)
    original = SearchResponse(query="offline", results=[item], provider="fixture")
    filtered = SearchService._filter_ranked_news_for_context(original, log_scope="offline", stock_code="002310", dimension="earnings")
    assert filtered.results == [] and original.results == [item]


@pytest.fixture(autouse=True)
def no_live_requests(monkeypatch):
    attempts = []
    def reject(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Live requests are prohibited")
    monkeypatch.setattr("requests.sessions.Session.request", reject)
    yield
    assert not attempts


def row(code="000001", day="2026-12-03", source="sina", **kwargs):
    return {"code": code, "name": code, "current": 101, "prev_close": 100, "change": 1, "change_pct": 1,
            "open": 100, "high": 102, "low": 99, "volume": 1000, "amount": 100000,
            "amplitude": 0, "quote_date": day, "source": source,
            "provider_timestamp": f"{day}T14:56:59+08:00", **kwargs}


class Source:
    priority = 1
    def __init__(self, name, rows):
        self.name, self.rows = name, rows
        self.get_main_indices = Mock(return_value=rows)


def test_partial_stale_indices_are_filled_with_whole_fresh_source_rows():
    old = row(source="tushare", day="2026-12-02", current=77, amount=777,
              provider_timestamp=None, snapshot_kind="daily_close")
    primary = Source("TushareFetcher", [old])
    fresh = Source("AkshareFetcher", [row(code) for code in CODES])
    backup = Source("EfinanceFetcher", [row("sh" + code, source="eastmoney") for code in CODES])
    manager = DataFetcherManager(fetchers=[primary, fresh, backup])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        result = manager.get_main_indices()
    assert len(result) == 6
    assert all(item["current"] == 101 and item["amount"] == 100000 for item in result)
    assert all(item["quote_date"] == "2026-12-03" and item["source"] == "sina" for item in result)
    assert all(item["quality_verification"]["status"] == "verified" for item in result)
    assert all(item["quality_verification"]["coverage_complete"] for item in result)
    assert old["current"] == 77 and old["amount"] == 777
    assert backup.get_main_indices.call_count == 1


def test_partial_coverage_does_not_enable_market_scoring_even_with_one_verified_index():
    from src.market_analyzer import MarketAnalyzer
    manager = DataFetcherManager(fetchers=[Source("A", [row()]), Source("B", [row(source="tencent")])])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        result = manager.get_main_indices()
    quality = result[0]["quality_verification"]
    assert quality["status"] == "verified" and not quality["coverage_complete"]
    overview = MarketOverview(date="2026-12-03", indices=[MarketIndex(code="000001", name="fixture", current=101,
        change_pct=1, quality_verification=quality)])
    assert not MarketAnalyzer._quotes_verified(overview)


@pytest.mark.parametrize("now,day", [
    (datetime(2026, 12, 3, 9, 22, tzinfo=TZ), "2026-12-02"),
    (datetime(2026, 12, 3, 18, 17, tzinfo=TZ), "2026-12-03"),
    (datetime(2026, 12, 5, 10, 0, tzinfo=TZ), "2026-12-04"),
])
def test_completed_daily_index_verifies_only_against_its_real_closed_session(now, day):
    sources = [Source("A", [row(day=day, source="tushare", provider_timestamp=None, snapshot_kind="daily_close")]),
               Source("B", [row(day=day, source="yfinance", provider_timestamp=None, snapshot_kind="daily_close")])]
    manager = DataFetcherManager(fetchers=sources)
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=now):
        result = manager.get_main_indices()
    quality = result[0]["quality_verification"]
    assert quality["status"] == "verified" and quality["session_date"] == day
    assert quality["provider_timestamp"] is None and quality["closed_session_snapshot"]


@pytest.mark.parametrize("now,stamp,incomplete", [
    (datetime(2026, 12, 3, 14, 58, tzinfo=TZ), "14:57:00", False),
    (datetime(2026, 12, 3, 15, 3, tzinfo=TZ), "14:57:00", True),
    (datetime(2026, 12, 3, 15, 3, tzinfo=TZ), "15:00:00", False),
])
def test_recent_timestamp_cannot_replace_exchange_close_evidence(now, stamp, incomplete):
    from src.services.quote_validation import assess_quote
    quality = assess_quote(SimpleNamespace(price=101, pre_close=100, high=102, low=99, change_pct=1,
        quote_date="2026-12-03", provider_timestamp=f"2026-12-03T{stamp}+08:00"),
        session_date="2026-12-03", now=now, session_close=datetime(2026, 12, 3, 15, 0, tzinfo=TZ),
        max_age_seconds=600, require_timestamp=True)
    assert ("incomplete_daily_session" in quality["issues"]) is incomplete


@pytest.mark.parametrize("kind", ["stock", "index"])
def test_postclose_cross_check_rejects_two_matching_but_partial_snapshots(kind):
    now = datetime(2026, 12, 3, 15, 3, tzinfo=TZ)
    manager = DataFetcherManager(fetchers=[Source("A", [row()])])
    with patch("src.core.trading_calendar.get_market_now", return_value=now):
        if kind == "index":
            a = row(provider_timestamp="2026-12-03T14:57:00+08:00")
            b = {**a, "source": "tencent"}
            quality = manager._validate_index_quotes([a], "A", "cn", provider_batches=[("A", [a]), ("B", [b])])[0]["quality_verification"]
        else:
            from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource
            values = dict(code="603077", name="fixture", price=101, pre_close=100, high=102, low=99,
                open_price=100, change_pct=1, quote_date="2026-12-03", provider_timestamp="2026-12-03T14:57:00+08:00")
            a = UnifiedRealtimeQuote(source=RealtimeSource.AKSHARE_SINA, **values)
            b = UnifiedRealtimeQuote(source=RealtimeSource.TENCENT, **values)
            manager._merge_quote_fields(a, b)
            quality = manager.validate_quote_data("603077", a)
    assert quality["status"] == "unverified" and "incomplete_daily_session" in quality["issues"]


@pytest.mark.parametrize("kind", ["same_upstream", "old_daily", "missing_timestamp", "stale_timestamp"])
def test_index_cross_check_never_invents_independence_or_freshness(kind):
    a, b = row(), row(source="tencent")
    if kind == "same_upstream": b["source"] = "sina"
    if kind == "old_daily":
        for item in (a, b): item.update(quote_date="2026-12-02", provider_timestamp=None, snapshot_kind="daily_close")
    if kind == "missing_timestamp":
        for item in (a, b): item["provider_timestamp"] = None
    if kind == "stale_timestamp":
        for item in (a, b): item["provider_timestamp"] = "2026-12-03T10:00:00+08:00"
    manager = DataFetcherManager(fetchers=[Source("A", [a]), Source("B", [b])])
    with patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
        result = manager.get_main_indices()
    assert result[0]["quality_verification"]["status"] == "unverified"
    assert result[0]["quality_verification"]["issues"]


def test_hung_index_provider_is_quarantined_and_fast_fallback_is_used():
    release = Event()
    slow, fast = Source("SlowIntradayFixture", []), Source("FastIntradayFixture", [row()])
    slow.get_main_indices.side_effect = lambda **_: release.wait(3)
    manager = DataFetcherManager(fetchers=[slow, fast])
    original = manager._run_with_timeout
    def bounded(task, timeout, *args, **kwargs):
        return original(task, min(timeout, .03), *args, **kwargs)
    try:
        with patch.object(manager, "_run_with_timeout", side_effect=bounded), patch.object(manager, "_get_tickflow_fetcher", return_value=None), patch("src.core.trading_calendar.get_market_now", return_value=NOW):
            result = manager.get_main_indices()
            again = manager.get_main_indices()
        assert result[0]["current"] == again[0]["current"] == 101
        assert slow.get_main_indices.call_count == 1
    finally:
        release.set()


def batch_pipeline(tmp_path):
    value = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    value.config = Config(stock_list=["603077", "002249"], per_stock_timeout_seconds=1, max_workers=2,
        analysis_delay=0, market_review_enabled=True, daily_market_context_enabled=True)
    value.max_workers = 2
    value.db = Mock()
    value.notifier = Mock()
    value.analyzer = Mock()
    value.search_service = Mock()
    value.fetcher_manager = Mock()
    value._prefetch_batch_data = Mock()
    value._save_local_report = Mock()
    value._send_notifications = Mock()
    return value


@pytest.mark.parametrize("hung_context", [False, True])
def test_shared_context_does_not_spend_stock_budget_or_restart_after_prefetch_timeout(tmp_path, hung_context):
    value = batch_pipeline(tmp_path)
    release = Event()
    context = SimpleNamespace(summary="fixture")
    service = Mock()
    def load(**kwargs):
        release.wait(3) if hung_context else time.sleep(.65)
        return context
    service.get_context.side_effect = load
    value._daily_market_context_service = service
    seen = []
    def process(code, **kwargs):
        target = value._resolve_resume_target_date(code, current_time=kwargs["current_time"])
        seen.append(value._load_daily_market_context("cn", target_date=target))
        time.sleep(.05 if hung_context else .65)
        return SimpleNamespace(code=code, success=True, dashboard={})
    value.process_single_stock = process
    try:
        results = value.run(stock_codes=["603077", "002249"], current_time=NOW, send_notification=False)
        assert len(results) == 2
        assert seen == ([None, None] if hung_context else [context, context])
        assert service.get_context.call_count == 1
    finally:
        release.set()
        with _DaemonThreadStockExecutor._condition:
            assert _DaemonThreadStockExecutor._condition.wait_for(lambda: not _DaemonThreadStockExecutor._occupied, timeout=3)


@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("method", ["generate_wechat_dashboard", "generate_single_stock_report"])
def test_verified_stock_preserves_score_and_shows_both_sources_and_times(renderer, method):
    from src.notification import NotificationService
    result = AnalysisResult(code="300296", name="离线样本", sentiment_score=49, operation_advice="观望", trend_prediction="震荡")
    quality = {"status": "verified", "session_date": "2026-12-03", "quote_date": "2026-12-03",
               "provider_timestamp": NOW.isoformat(), "source": "sina", "backup_source": "tencent", "issues": []}
    guard_unverified_result(result, SimpleNamespace(quality_verification=quality))
    assert result.sentiment_score == 49
    text = format_report_evidence(result)
    assert "验证通过" in text and "sina / tencent" in text and NOW.isoformat() in text
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config):
        report = getattr(NotificationService(), method)([result] if method == "generate_wechat_dashboard" else result)
    assert "验证通过" in report and "sina / tencent" in report and NOW.isoformat() in report


def test_page_logs_identify_exact_payload_and_summary_does_not_count_duplicate_logs(caplog):
    transport = WechatSender(Config(stock_list=[], wechat_max_bytes=4000, wechat_webhook_url="https://example.com/test-only"))
    content = "\n---\n".join(f"### 样本{i}\n" + f"第{i}只股票完整中文内容。" * 160 for i in range(3))
    with caplog.at_level(logging.INFO), patch.object(transport, "_send_wechat_message", side_effect=[requests.Timeout(), True, True, True, True, True]), patch("src.notification_sender.wechat_sender.time.sleep"):
        assert not transport.send_to_wechat(content)
        calls = transport._send_wechat_message.call_args_list
    page_logs = [r.getMessage() for r in caplog.records if "delivery page status=" in r.getMessage()]
    assert len(page_logs) == len(calls) > 1
    for i, (line, call) in enumerate(zip(page_logs, calls), 1):
        payload = call.args[0].encode("utf-8")
        assert len(payload) <= 4000
        assert f"page={i}/{len(calls)}" in line and f"bytes={len(payload)}" in line
        assert hashlib.sha256(payload).hexdigest() in line
        assert "完整中文内容" not in line
    reconstructed = "".join(re.sub(r"\n\n📄 \d+/\d+$", "", c.args[0]) for c in calls)
    assert reconstructed == content
    summary = summarize_analysis_log("\n".join(page_logs * 2), "success")
    assert f"accepted by API: {len(calls) - 1}; reported errors: 1" in summary


@pytest.mark.parametrize("renderer", [False, True])
def test_partial_batch_failure_is_on_first_page_and_successful_stocks_are_not_duplicated(renderer):
    from src.notification import NotificationService
    from src.formatters import chunk_content_by_sentences
    results = [AnalysisResult(code=code, name=f"样本{i}", sentiment_score=49,
        trend_prediction="震荡", operation_advice="观望", dashboard={
            "intelligence": {"earnings_outlook": "完整的业绩信息。" * 220}})
        for i, code in enumerate(["300296", "002249", "002310"])]
    results[0].dashboard["batch_failures"] = [{"code": "603077", "reason": "timeout"}]
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config):
        report = NotificationService().generate_wechat_dashboard(results)
    pages = chunk_content_by_sentences(report, 4000)
    assert len(pages) > 1 and all(len(p.encode("utf-8")) <= 4000 for p in pages)
    assert "未完成分析的股票" in pages[0] and "603077: 分析超时" in pages[0]
    assert all(report.count(f"({result.code})") == 1 for result in results)


def test_historical_research_stamp_and_market_noise_are_rejected_without_fabricating_dates():
    def item(title, day=None):
        return SearchResult(title=title, snippet="市场资讯", url="https://example.com/" + str(len(title)),
            source="fixture", published_date=day, relevance_category="direct_company_news", relevance_score=90)
    old = item("光大证券-大洋电机-002249-高增长-100414-研报")
    valid = item("大洋电机002249回购进展", "2026-12-02")
    response = SearchResponse(query="fixture", provider="fixture", results=[old, valid])
    result = SearchService._filter_ranked_news_for_context(response, log_scope="fixture", stock_code="002249", stock_name="大洋电机", dimension="market_analysis")
    assert result.results == [valid] and old.published_date is None
    response.results = [item("看股票涨跌的最简单的办法-叩富问财", "2026-12-03"),
                        item("彻底不装了，狂抛200亿，下午要变脸？", "2026-12-03"),
                        item("复盘策略及股池", "2026-12-03"), item("A股收评：成交额及市场涨跌家数", "2026-12-03")]
    result = SearchService._filter_ranked_news_for_context(response, log_scope="fixture", dimension="market_news")
    assert [x.title for x in result.results] == ["A股收评：成交额及市场涨跌家数"]


def test_market_queries_deduplicate_tracking_copies_and_keep_original_links():
    from tests.test_premarket_quality_followups import analyzer
    value = analyzer()
    service = SearchService.__new__(SearchService)
    original = SearchResult(title="A股收评：成交额回升", snippet="市场行情", source="原始来源",
        url="https://example.com/news", published_date="2026-12-03", relevance_score=90)
    copy = SearchResult(title=original.title, snippet=original.snippet, source=original.source,
        url=original.url + "?utm_source=test", published_date=original.published_date, relevance_score=90)
    noise = SearchResult(title="看股票涨跌的最简单的办法", snippet="市场行情", source="问答网站",
        url="https://example.com/qa", published_date="2026-12-03", relevance_score=90)
    service.search_stock_news = Mock(return_value=SearchResponse(query="fixture", results=[original, copy, noise], provider="fixture"))
    value.search_service = service
    result = value.search_market_news()
    assert result == [original]
    assert service.search_stock_news.call_count == len(value.profile.news_queries)
    report = value._build_news_block(result)
    assert original.url in report and original.source in report and original.published_date in report


def test_unverified_intraday_report_has_ordered_sections_real_index_date_and_no_duplicate_heading():
    from main import _market_report_with_heading
    from tests.test_premarket_quality_followups import analyzer
    value = analyzer()
    overview = MarketOverview(date="2026-12-03", indices=[MarketIndex(code="000001", name="上证", current=101,
        high=102, low=99, prev_close=100, amplitude=0, quote_date="2026-12-02", source="tushare", snapshot_kind="daily_close")])
    with patch("src.market_analyzer.get_market_now", return_value=NOW):
        report = value._generate_unverified_review(overview, [])
    text = _market_report_with_heading(report)
    assert "盘中观察" in text and "大盘复盘" not in text
    assert "2026-12-02 / tushare" in text and "3.00%" in text
    assert text.index("三、") < text.index("四、") < text.index("六、")
    assert "七、" not in text
