"""Offline acceptance of the user's 1-2 week watchlist and daily-pick workflow."""
import copy
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()

from src.analyzer import AnalysisResult, validate_sniper_price_sanity
from src.config import Config
from src.notification import NotificationService
from src.notification_sender.wechat_sender import WechatSender
from src.services.daily_recommendations import augment_trading_batch, eligible_universe, prepare_daily_selection, rank_daily_candidates
from src.services.trading_report import compact_market_report, recommendation_grade, render_trading_report


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("Live HTTP is prohibited in trading workflow acceptance")
    monkeypatch.setattr("requests.sessions.Session.request", reject)
    monkeypatch.setattr("urllib.request.urlopen", reject)


@pytest.mark.parametrize("key,attribute", [
    ("TRADING_MODE", "trading_mode"),
    ("DAILY_RECOMMENDATION_COUNT", "daily_recommendation_count"),
    ("DAILY_RECOMMENDATION_PREFERRED_PRICE", "daily_recommendation_preferred_price"),
])
def test_trading_preferences_are_exposed_with_consistent_runtime_and_api_defaults(key, attribute):
    from src.core.config_registry import build_schema_response
    from src.services.system_config_service import SystemConfigService
    schema = build_schema_response()
    field = next(f for category in schema["categories"] for f in category["fields"] if f["key"] == key)
    assert str(getattr(Config(), attribute)).lower().removesuffix(".0") == field["default_value"]
    assert not field["is_sensitive"] and field["is_editable"]
    assert not SystemConfigService._validate_value(key, field["default_value"], field)


@pytest.mark.parametrize("key,value", [
    ("TRADING_MODE", "maybe"),
    ("DAILY_RECOMMENDATION_COUNT", "0"),
    ("DAILY_RECOMMENDATION_COUNT", "6"),
    ("DAILY_RECOMMENDATION_COUNT", "2.5"),
    ("DAILY_RECOMMENDATION_PREFERRED_PRICE", "0"),
    ("DAILY_RECOMMENDATION_PREFERRED_PRICE", "-1"),
    ("DAILY_RECOMMENDATION_PREFERRED_PRICE", "cheap"),
])
def test_config_api_rejects_invalid_trading_preferences(key, value):
    from src.core.config_registry import get_field_definition
    from src.services.system_config_service import SystemConfigService
    issues = SystemConfigService._validate_value(key, value, get_field_definition(key))
    assert any(issue["severity"] == "error" and issue["key"] == key for issue in issues)


def row(code="600001", **kwargs):
    return {"code": code, "name": "离线样本", "price": 8., "amount": 3e8,
            "total_mv": 1e10, "pe_ratio": 15., "pb_ratio": 1.5,
            "change_pct": 1.0, "volume_ratio": 1.5, "turnover_rate": 3., **kwargs}


def result(code="600001", **kwargs):
    dashboard = {"quote_validation": {"status": "verified", "quote_date": "2026-12-10",
        "provider_timestamp": "2026-12-10T15:00:00+08:00"},
        "core_conclusion": {"one_sentence": "等待回踩确认后评估入场。", "position_advice": {
            "no_position": "回踩企稳后再评估。", "has_position": "失守支撑则退出。"}},
        "intelligence": {"earnings_outlook": "内部财务细节", "risk_alerts": ["内部新闻标题"], "sentiment_summary": "内部新闻情绪"},
        "news_sources": [{"url": "https://example.com/internal-news", "title": "不应推送的新闻标题"}],
        "data_perspective": {"trend_status": {"ma_alignment": "MA5>MA10>MA20", "is_bullish": True},
            "volume_analysis": {"volume_status": "完整交易日量价配合，等待触发确认。"}},
        "battle_plan": {"sniper_points": {"ideal_buy": "8元企稳", "stop_loss": "7.6元跌破退出", "take_profit": "8.8元观察"},
                        "position_strategy": {"risk_control": "收盘失守7.6元则计划失效。"}}}
    return AnalysisResult(code=code, name="离线样本" + code[-1], sentiment_score=75, trend_prediction="看多",
                          operation_advice="买入", action="buy", decision_type="buy", dashboard=dashboard, **kwargs)


@pytest.mark.parametrize("code,allowed", [("600001", True), ("601001", True), ("603001", True),
    ("605001", True), ("000001", True), ("001001", True), ("002001", True), ("003001", True),
    ("300001", True), ("301001", True), ("688001", False), ("689001", False), ("920001", False),
    ("830001", False), ("900001", False), ("200001", False)])
def test_user_universe_includes_chinext_but_not_star_beijing_or_b_shares(code, allowed):
    assert (len(eligible_universe(pd.DataFrame([row(code)]))) == 1) == allowed


@pytest.mark.parametrize("mutation", [{"name": "*ST样本"}, {"name": "样本退"}, {"name": "st样本"},
    {"amount": 0}, {"amount": None}, {"price": None}, {"price": float("inf")},
    {"is_suspended": True}, {"delisting_risk": True}, {"trade_status": "suspended"}])
def test_risky_suspended_and_missing_rows_are_excluded(mutation):
    assert eligible_universe(pd.DataFrame([row(**mutation)])).empty


def test_low_prices_are_preferred_after_quality_filters_and_never_more_than_five():
    snapshot = pd.DataFrame([row(f"60000{i}", price=8+i) for i in range(8)] + [row("688001", price=5)])
    selected = rank_daily_candidates(snapshot, count=12)
    assert len(selected) == 5 and list(selected)[:3] == ["600000", "600001", "600002"]
    assert "688001" not in selected
    assert all(value["reasons"] for value in selected.values())
    assert any(value["above_preferred_price"] for value in selected.values())


def test_stale_pool_and_source_failures_never_turn_into_recommendations():
    snapshot = pd.DataFrame([row()])
    snapshot.attrs["stale"] = True
    with pytest.raises(ValueError, match="stale"):
        rank_daily_candidates(snapshot)
    config = Config(stock_list=["603077"], trading_mode=True)
    loader = Mock(side_effect=RuntimeError("offline source failure"))
    selected = prepare_daily_selection(config, config.stock_list, snapshot_loader=loader)
    assert selected["unavailable"] and selected["candidates"] == {}
    assert config.stock_list == ["603077"]


@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("method", ["generate_wechat_dashboard", "generate_single_stock_report", "generate_dashboard_report", "generate_brief_report", "generate_aggregate_report"])
def test_all_public_report_paths_keep_trade_plans_and_hide_news_without_mutating_raw_data(renderer, method):
    sample = result()
    original = copy.deepcopy(sample.dashboard)
    config = Config(stock_list=[], trading_mode=True, report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config):
        service = NotificationService()
        if method == "generate_single_stock_report":
            text = getattr(service, method)(sample)
        elif method == "generate_aggregate_report":
            text = service.generate_aggregate_report([sample], "full")
        else:
            text = getattr(service, method)([sample])
    assert "7.6元" in text and "8.8元" in text and "1—2周" in text
    assert "internal-news" not in text and "内部财务细节" not in text and "新闻标题" not in text
    assert "API" not in text and "检索来源" not in text
    assert sample.dashboard == original


def test_recommendation_card_has_grade_reasons_and_no_duplicate_watchlist_analysis():
    sample = result()
    selection = {"watch_codes": [sample.code], "requested": 5, "candidates": {sample.code: {
        "reasons": ["多因子得分较高。", "流动性满足要求。"], "above_preferred_price": False}}}
    text = render_trading_report([sample], selection=selection)
    assert "通过复核 1/5" in text and "入选依据" in text and "推荐等级" in text
    assert text.count("### ⚪") == 1 and "同时入选" in text
    assert "多因子得分较高" in text and "流动性满足要求" in text


@pytest.mark.parametrize("failure", ["unverified", "inverted", "bearish", "sell"])
def test_invalid_candidates_are_withheld_and_do_not_get_high_recommendation_grades(failure):
    sample = result()
    if failure == "unverified":
        sample.dashboard["quote_validation"]["status"] = "unverified"
    elif failure == "inverted":
        sample.dashboard["battle_plan"]["sniper_points"]["stop_loss"] = "8.1元"
        validate_sniper_price_sanity(sample, emit_log=False)
    elif failure == "bearish":
        sample.dashboard["data_perspective"]["trend_status"]["is_bullish"] = False
    else:
        sample.action = "sell"
    assert recommendation_grade(sample)[0] == "C"
    selection = {"watch_codes": [], "requested": 5, "candidates": {sample.code: {"reasons": ["初筛理由"]}}}
    text = render_trading_report([sample], selection=selection)
    assert "通过复核 0/5" in text and "### ⚪" not in text


def test_decimal_equal_reward_risk_is_not_a_below_one_warning():
    sample = result()
    sample.dashboard["battle_plan"]["sniper_points"] = {"ideal_buy": "1.86元", "stop_loss": "1.84元", "take_profit": "1.88元"}
    assert "reward_risk_below_1" not in validate_sniper_price_sanity(sample, emit_log=False)


def test_multiple_trade_cards_still_have_hard_stock_delivery_boundaries():
    samples = [result("60000" + str(i)) for i in range(5)]
    text = render_trading_report(samples)
    sender = WechatSender(Config(stock_list=[], wechat_webhook_url="https://example.com/test-only"))
    with patch.object(sender, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert sender.send_to_wechat(text)
    pages = [call.args[0] for call in send.call_args_list]
    assert len(pages) == 5
    assert all(page.endswith("📄 1/1") for page in pages)
    assert all(sum(item.code in page for item in samples) == 1 for page in pages)
    assert all(len(page.encode()) <= 4000 for page in pages)


def test_overlapping_recommendation_summary_does_not_put_other_stock_codes_on_a_watchlist_page():
    samples = [result("60000" + str(i)) for i in range(3)]
    selection = {"watch_codes": [samples[0].code, samples[1].code], "requested": 5,
                 "candidates": {samples[0].code: {"reasons": ["理由"]}, samples[2].code: {"reasons": ["理由"]}}}
    text = render_trading_report(samples, selection=selection)
    sender = WechatSender(Config(stock_list=[], wechat_webhook_url="https://example.com/test-only"))
    with patch.object(sender, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert sender.send_to_wechat(text)
    assert all(sum(item.code in call.args[0] for item in samples) == 1 for call in send.call_args_list)


def test_market_image_payload_cannot_restore_the_full_market_bulletin():
    config = Config(stock_list=[], trading_mode=True)
    with patch("src.notification.get_config", return_value=config):
        service = NotificationService()
    raw = "# 大盘复盘\n一、盘面总览\n指数分化。\n二、指数结构\n新闻列表与完整表格"
    with patch.object(service, "send_with_results", return_value=SimpleNamespace(success=True)) as send:
        assert service.send(raw, route_type="report", structured_payload={"full": "internal evidence"})
    assert send.call_args.kwargs["structured_payload"] is None and "新闻列表" not in send.call_args.args[0]


def test_incomplete_model_report_never_publishes_a_high_grade_or_trade_plan():
    sample = result()
    sample.dashboard["report_integrity"] = {"status": "partial", "missing_fields": ["dashboard.phase_decision"]}
    assert recommendation_grade(sample)[0] == "C"
    text = render_trading_report([sample])
    assert "报告关键字段缺失" in text and "8.8元" not in text and "7.6元" not in text


def test_financially_complete_bullish_candidate_can_earn_a_readiness_grade_without_probability_claims():
    sample = result()
    sample.fundamental_context = {"earnings": {"data": {"financial_report": {
        "report_date": "2026-09-30", "period_basis": "year_to_date", "revenue": 1e9,
        "net_profit_parent": 1e8, "net_profit_deducted": 8e7, "operating_cash_flow": 1.2e8}}}}
    assert recommendation_grade(sample)[0] == "A"
    text = render_trading_report([sample], selection={"watch_codes": [], "requested": 5,
        "candidates": {sample.code: {"reasons": ["可复现的初筛依据。"]}}})
    assert "推荐等级：A" in text and "经营现金流1.20亿元" in text and "等级不是收益概率" in text


def test_price_preference_is_disclosed_using_the_verified_price_after_screening():
    sample = result(current_price=10.2)
    text = render_trading_report([sample], selection={"watch_codes": [], "requested": 5,
        "candidates": {sample.code: {"snapshot_price": 9.9, "above_preferred_price": False,
            "preferred_max_price": 10., "reasons": ["初筛时低于优先价格。"]}}})
    assert "价格高于10元优先区间" in text


def test_direct_diagnostic_dispatch_uses_the_same_short_market_content():
    with patch("src.notification.get_config", return_value=Config(stock_list=[], trading_mode=True)):
        service = NotificationService()
    raw = "# 大盘复盘\n一、盘面总览\n指数分化。\n二、指数结构\n内部详细表格"
    with patch.object(service, "send_to_context", return_value=True) as send, patch.object(service, "should_broadcast_static_channels", return_value=False):
        assert service.send_with_results(raw, route_type="report").success
    assert "内部详细表格" not in send.call_args.args[0]


def test_full_entrypoint_expands_only_the_current_batch_and_wires_recommendation_metadata():
    import main
    config = Config(stock_list=["600001"], trading_mode=True, market_review_enabled=False,
                    trading_day_check_enabled=False, backtest_enabled=False)
    args = SimpleNamespace(portfolio=None, single_notify=False, no_context_snapshot=True,
                           no_market_review=True, workers=1, dry_run=False, no_notify=True, schedule=False)
    pipeline = Mock()
    pipeline.run.return_value = [result(), result("300001")]
    pipeline._last_local_report_path = "reports/offline.md"
    selection = {"watch_codes": ["600001"], "requested": 5, "candidates": {"300001": {"reasons": ["离线依据"]}}}
    with patch.object(main, "_refresh_stock_index_cache_for_analysis"), \
            patch.object(main, "_compute_trading_day_filter", return_value=(["600001"], "cn", False)), \
            patch("src.services.daily_recommendations.prepare_daily_selection", return_value=selection), \
            patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipeline), \
            patch("src.feishu_doc.FeishuDocManager") as feishu, patch.object(main, "_run_auto_backtest"):
        feishu.return_value.is_configured.return_value = False
        assert main.run_full_analysis(config, args, refresh_watchlist=False)
    assert pipeline.run.call_args.kwargs["stock_codes"] == ["600001", "300001"]
    assert pipeline._trading_selection == selection and config.stock_list == ["600001"]


def test_trading_horizon_reaches_the_actual_model_prompt_while_news_stays_internal():
    from src.analyzer import GeminiAnalyzer
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    analyzer._config_override = Config(stock_list=[])
    context = {"code": "600001", "date": "2026-12-10", "today": {"close": 8},
               "trading_objective": {"holding_period": "5-10 trading sessions, approximately 1-2 weeks"}}
    prompt = analyzer._format_prompt(context, "离线样本", news_context="内部新闻线索，仅供研判。")
    assert "1-2 weeks" in prompt and "内部新闻线索" in prompt and "decision_type" in prompt


def test_entry_ranges_use_the_high_entry_edge_for_risk_reward():
    sample = result()
    sample.dashboard["battle_plan"]["sniper_points"]["ideal_buy"] = "回踩8.00—8.20元区间后确认"
    text = render_trading_report([sample])
    assert "保守计划盈亏比：1.00" in text


def test_registered_index_and_same_digits_stock_are_not_deduplicated_together():
    config = Config(stock_list=["sh000001"], trading_mode=True)
    selection = {"watch_codes": ["sh000001"], "requested": 5, "candidates": {"000001": {}}}
    with patch("src.services.daily_recommendations.prepare_daily_selection", return_value=selection):
        codes, _, _ = augment_trading_batch(config, config.stock_list)
    assert codes == ["sh000001", "000001"]


def test_actual_github_main_entry_does_not_mistake_preparsed_watchlist_for_explicit_symbols():
    import main
    with patch.object(sys, "argv", ["main.py"]):
        args = main.parse_arguments()
    args.no_notify = True
    args.no_market_review = True
    config = Config(stock_list=["600001"], trading_mode=True, market_review_enabled=False,
                    trading_day_check_enabled=False, backtest_enabled=False, run_immediately=True)
    pipeline = Mock()
    pipeline.run.return_value = [result(), result("300001")]
    pipeline._last_local_report_path = "reports/offline.md"
    selection = {"watch_codes": ["600001"], "requested": 5, "candidates": {"300001": {"reasons": ["离线依据"]}}}
    def run(cfg, parsed_args, codes, targets=None):
        return main.run_full_analysis(cfg, parsed_args, codes, analysis_targets=targets, refresh_watchlist=False)
    with patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}), \
            patch.object(main, "parse_arguments", return_value=args), patch.object(main, "get_config", return_value=config), \
            patch.object(main, "_setup_runtime_logging"), patch.object(main, "_startup_config_warnings", return_value=[]), \
            patch.object(main, "_refresh_stock_index_cache_for_analysis"), \
            patch.object(main, "_compute_trading_day_filter", return_value=(["600001"], "cn", False)), \
            patch.object(main, "_run_analysis_with_runtime_scheduler_lock", side_effect=run), \
            patch("src.services.daily_recommendations.prepare_daily_selection", return_value=selection) as discover, \
            patch("src.core.pipeline.StockAnalysisPipeline", return_value=pipeline), \
            patch("src.feishu_doc.FeishuDocManager") as feishu, patch.object(main, "_run_auto_backtest"):
        feishu.return_value.is_configured.return_value = False
        assert main.main() == 0
    assert discover.called and pipeline.run.call_args.kwargs["stock_codes"] == ["600001", "300001"]
    assert config.stock_list == ["600001"]


@pytest.mark.parametrize("unverified", [False, True])
def test_market_push_is_short_but_saved_context_stays_intact(unverified):
    header = "2026-12-10 大盘复盘" + (" · 数据未验证" if unverified else "")
    raw = header + "\n一、盘面总览\n指数分化，等待量价确认。\n二、指数结构\n" + "详细内容。" * 600
    text = compact_market_report(raw)
    assert len(text) < 260 and "详细内容" not in text and len(raw) > 3000
    if unverified:
        assert "不完整" in text and "仓位" in text


def test_market_shortener_does_not_swallow_an_aggregate_stock_report():
    raw = "# 大盘\n一、盘面总览\n内容。\n" + render_trading_report([result()])
    assert compact_market_report(raw) == raw


@pytest.mark.parametrize("mode,expected", [("pre_market", True), ("pre_market_monday", True), ("post_market", False), ("manual", True), ("unknown_cron", False)])
def test_cron_identity_controls_the_single_daily_candidate_batch(mode, expected):
    config = Config(stock_list=["600001"], trading_mode=True, analysis_trigger_mode=mode)
    selection = {"watch_codes": config.stock_list[:], "requested": 5, "candidates": {"600001": {}, "300001": {}}}
    from src.services.stock_list_parser import parse_analysis_target
    targets = [parse_analysis_target("600001")]
    with patch("src.services.daily_recommendations.prepare_daily_selection", return_value=selection) as discover:
        codes, actual_targets, info = augment_trading_batch(config, config.stock_list, targets)
    assert discover.called == expected
    assert codes == (["600001", "300001"] if expected else ["600001"])
    assert len(codes) == len(actual_targets) and config.stock_list == ["600001"]
    assert (info is not None) == expected


@pytest.mark.parametrize("override", [{"use_watchlist": False}, {"dry_run": True}, {"portfolio": True}])
def test_explicit_stock_requests_dry_runs_and_account_positions_do_not_expand_the_universe(override):
    config = Config(stock_list=["600001"], trading_mode=True)
    with patch("src.services.daily_recommendations.prepare_daily_selection") as discover:
        codes, _, info = augment_trading_batch(config, config.stock_list, **override)
    assert not discover.called and codes == config.stock_list and info is None


@pytest.mark.parametrize("remaining,allowed", [(None, True), (120, True), (60, True), (37, False), (0, False)])
def test_completion_retry_respects_remaining_stock_budget(remaining, allowed):
    from src.analyzer import _integrity_retry_has_budget
    token = None if remaining is None else SimpleNamespace(remaining_seconds=lambda: remaining)
    with patch("src.analyzer.get_current_stock_cancellation", return_value=token):
        assert _integrity_retry_has_budget() == allowed


def test_observed_flat_model_output_is_recovered_without_inventing_trade_points_or_score():
    from src.analyzer import GeminiAnalyzer
    analyzer = GeminiAnalyzer.__new__(GeminiAnalyzer)
    analyzer._config_override = Config(stock_list=[])
    original = {"stock_code": "600001", "decision_type": "hold", "core_conclusion": "等待支撑确认。",
                "technical_analysis": {"current_price": 8, "summary": "趋势待确认。"}}
    raw = json.dumps(original, ensure_ascii=False)
    analyzer._validate_json_response(raw)
    parsed = analyzer._parse_response(raw, "600001", "离线样本")
    assert parsed.dashboard["core_conclusion"]["one_sentence"] == original["core_conclusion"]
    assert parsed.dashboard["flat_output_original"] == original
    assert parsed.get_sniper_points() == {} and parsed.sentiment_score == 50


def test_optional_ticker_decoration_does_not_double_count_the_same_news_title():
    from src.search_service import SearchService
    left = "样本(600001.SH):AI业务累计收入增长"
    right = "样本:AI业务累计收入增长"
    assert SearchService._dedup_title_key(left) == SearchService._dedup_title_key(right)
    assert SearchService._dedup_title_key(right) != SearchService._dedup_title_key("样本:AI业务累计收入下滑")
    assert SearchService._dedup_title_key("样本(202612)经营月报") != SearchService._dedup_title_key("样本(202611)经营月报")
    assert SearchService._dedup_title_key("(600001)回购公告") != SearchService._dedup_title_key("(300001)回购公告")


@pytest.mark.parametrize("mutation", [
    {"name": "*ＳＴ样本"}, {"code": "600001.HK"}, {"code": "600001.SZ"},
    {"is_suspended": 1.0}, {"delisting_risk": "1.0"}, {"is_st": "是"},
    {"is_suspended": None}, {"trade_status": "停牌一天"},
])
def test_strict_status_and_exchange(mutation):
    assert eligible_universe(pd.DataFrame([row(**mutation)])).empty


def test_warning_veto_survives_mixed_negation_and_missing_model_alerts():
    from datetime import datetime
    from src.services.empty_news import guard_news_claims
    sample = result()
    sample.dashboard["news_sources"] = [dict(title="离线样本1发布退市风险警示公告",
        published_date="2026-12-10", url="https://www.cninfo.com.cn/test", dimension="announcements")]
    sample.dashboard["intelligence"]["risk_alerts"] = ["2026-12-10 未发现减持，但已发布退市风险警示公告。"]
    guard_news_claims(sample, now=datetime(2026, 12, 10))
    assert sample.dashboard["intelligence"]["risk_alerts"]
    sample.dashboard["intelligence"]["risk_alerts"] = []
    assert recommendation_grade(sample)[0] == "C"
    assert "8.8元" not in render_trading_report([sample])


def test_live_discovery_rejects_wrong_date_and_incomplete_source_then_uses_backup(monkeypatch):
    from src.services.screening import snapshot
    from src.services import daily_recommendations as daily
    frames = [pd.DataFrame([row(trade_date="20200101")]),
              pd.DataFrame([row(trade_date="20261210")]).drop(columns=["total_mv"]),
              pd.DataFrame([row("300001", trade_date="20261210")])]
    fetch = Mock(side_effect=frames)
    monkeypatch.setattr(snapshot, "fetch_cn_snapshot", fetch)
    monkeypatch.setattr(snapshot, "_record_source_failure", Mock())
    monkeypatch.setattr(snapshot, "_source_disabled_reason", lambda _: None)
    monkeypatch.setattr(daily, "_selection_date", lambda: "20261210")
    monkeypatch.setattr(daily, "_live_date", lambda completed: completed)
    info = prepare_daily_selection(Config(stock_list=[]), [])
    assert list(info["candidates"]) == ["300001"] and fetch.call_count == 3


def test_push_only_contains_trade_data_and_heading_follows_first_pick():
    from src.formatters import split_stock_report_sections
    watch, pick = result(), result("300001")
    pick.buy_reason = "[不该展示的报道](https://example.org/news)"
    watch.dashboard["core_conclusion"]["one_sentence"] = "消息来源：今日头条。回踩观察。"
    pick.dashboard["battle_plan"]["sniper_points"]["ideal_buy"] = "8元企稳。[报道](https://example.org/x)"
    text = render_trading_report([watch, pick], selection={"watch_codes": [watch.code],
        "candidates": {pick.code: {"reasons": ["换手率适中。"]}}})
    assert not any(s in text for s in ("http", "报道", "今日头条"))
    assert "8元企稳" in text and "回踩观察" in text
    sections = split_stock_report_sections(text)
    assert len(sections) == 2 and "每日荐股" not in sections[0][1] and "每日荐股" in sections[1][1]


def test_market_digest_retains_overview_without_news():
    text = compact_market_report("# 收盘简报\n一、盘面总览\n参考交易日：2026-12-10\n指数分化。\n二、指数结构\n新闻列表")
    assert "指数分化" in text and "新闻" not in text


def test_discovery_date_uses_previous_close_before_open(monkeypatch):
    from datetime import datetime
    from src.core import trading_calendar
    from src.services.screening.snapshot import _resolve_tushare_trade_date
    monkeypatch.delenv("TUSHARE_TRADE_DATE", raising=False)
    pro = Mock()
    pro.trade_cal.return_value = pd.DataFrame({"cal_date": ["20261211", "20261212", "20261214"], "is_open": [1, 0, 1]})
    monkeypatch.setattr(trading_calendar, "get_market_now", lambda _: datetime(2026, 12, 14, 8, 37))
    assert _resolve_tushare_trade_date(pro) == "20261211"
    assert pro.trade_cal.call_args.kwargs["end_date"] == "20261213"
    monkeypatch.setattr(trading_calendar, "get_market_now", lambda _: datetime(2026, 12, 14, 18, 17))
    assert _resolve_tushare_trade_date(pro) == "20261214"


@pytest.mark.parametrize("invalid", [True, False])
def test_one_reserve_only_after_failed_grade_in_real_batch(invalid):
    from src.core.pipeline import StockAnalysisPipeline
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = Config(trading_mode=True, daily_market_context_enabled=False, per_stock_timeout_seconds=30)
    pipeline.max_workers = 2
    pipeline.fetcher_manager = Mock()
    pipeline.db = Mock()
    pipeline.notifier = Mock()
    pipeline._save_local_report = Mock()
    pipeline._trading_selection = {"watch_codes": ["600001"], "requested": 1,
        "candidates": {"300001": {"rank": 1}}, "reserves": {"300002": {"rank": 2}, "300003": {"rank": 3}}}
    def analyze(code, **kwargs):
        item = result(code)
        item.dashboard["risk_search_complete"] = not (invalid and code == "300001")
        return item
    pipeline.process_single_stock = Mock(side_effect=analyze)
    inputs = ["600001", "300001"]
    reports = pipeline.run(stock_codes=inputs, send_notification=False)
    assert inputs == ["600001", "300001"]
    assert pipeline.process_single_stock.call_count == 2 + int(invalid)
    output = render_trading_report(reports)
    assert "通过复核 1/1" in output and "300003" not in output
    assert ("300002" in output) == invalid and ("300001" in output) != invalid


def test_optional_enrichment_cannot_consume_last_90_seconds():
    from src.core.pipeline import _bounded_enrichment
    fetch = Mock()
    token = SimpleNamespace(remaining_seconds=lambda: 75)
    with patch("src.core.pipeline.get_current_stock_cancellation", return_value=token):
        assert _bounded_enrichment(fetch, fallback={}) == {}
    fetch.assert_not_called()


def test_exit_only_plan_preserves_exit_prices_without_suggesting_a_new_entry():
    sample = result()
    sample.action = "reduce"
    sample.operation_advice = "减仓"
    del sample.dashboard["battle_plan"]["sniper_points"]["ideal_buy"]
    text = render_trading_report([sample])
    assert "减仓" in text and "🎯 买入" not in text and "7.6元" in text and "8.8元" in text
    assert recommendation_grade(sample)[0] == "C"


def test_intraday_provisional_sina_needs_independent_current_prices(monkeypatch):
    from datetime import datetime
    from src.services import daily_recommendations as daily
    from src.services.trading_report import candidate_qualified
    from src.core.trading_calendar import MarketPhase
    monkeypatch.setattr(daily, "get_market_now", lambda _: datetime(2026, 12, 15, 10, 38))
    monkeypatch.setattr(daily, "infer_market_phase", lambda *a, **k: MarketPhase.INTRADAY)
    monkeypatch.setattr(daily, "_selection_date", lambda: "20261214")
    def loader(sources, **kwargs):
        if sources == ["sina"]:
            return pd.DataFrame([row()]).drop(columns=["volume_ratio"])
        return pd.DataFrame([row(trade_date="20261214")])
    info = prepare_daily_selection(Config(stock_list=[], tushare_token=None), [], snapshot_loader=loader)
    sample = result(current_price=8.01)
    candidate = info["candidates"][sample.code]
    assert candidate["trade_date"] is None and candidate["expected_session"] == "20261215"
    assert "本轮未完成" in render_trading_report([sample], selection=info)
    quality = sample.dashboard["quote_validation"]
    quality.update(quote_date="2026-12-15", source="sina", backup_source="sina")
    assert not candidate_qualified(sample, candidate)
    quality.update(backup_source="tencent")
    assert candidate_qualified(sample, candidate)
    assert "通过复核 1/5" in render_trading_report([sample], selection=info)
    sample.current_price = 8.30
    assert not candidate_qualified(sample, candidate)


def test_failed_discovery_is_not_zero_picks():
    failed = render_trading_report([result()], selection={"unavailable": True, "requested": 5})
    assert "筛选数据暂不可用" in failed and "0/5" not in failed and "不凑数" not in failed
    assert "0/5" in render_trading_report([result()], selection={"requested": 5})


def test_empty_trade_cal_uses_completed_local_session(monkeypatch):
    from datetime import datetime, date
    from src.core import trading_calendar
    from src.services.screening.snapshot import _resolve_tushare_trade_date
    monkeypatch.delenv("TUSHARE_TRADE_DATE", raising=False)
    monkeypatch.setattr(trading_calendar, "get_market_now", lambda _: datetime(2026, 12, 15, 10))
    pro = Mock()
    pro.trade_cal.return_value = pd.DataFrame()
    monkeypatch.setattr(trading_calendar, "resolve_historical_daily_bar_date", lambda *a: date(2026, 12, 14))
    assert _resolve_tushare_trade_date(pro) == "20261214"
    monkeypatch.setattr(trading_calendar, "resolve_historical_daily_bar_date", lambda *a: None)
    with pytest.raises(RuntimeError):
        _resolve_tushare_trade_date(pro)


def test_swing_guard_excludes_partial_bar_and_rejects_noise():
    from src.services.daily_recommendations import swing_constraints
    days = pd.bdate_range("2026-11-16", periods=22)
    bars = pd.DataFrame({"date": days, "high": 6.55, "low": 6.41, "close": 6.5})
    bars.loc[21, "high"] = 30
    rules = swing_constraints(bars.iloc[::-1], days[20].date())
    assert rules["atr20"] == pytest.approx(.14) and rules["high20"] == 6.55
    assert "atr20" not in swing_constraints(bars.iloc[2:], days[20].date())
    for entry, stop, target in [(6.43, 6.40, 6.53), (1.88, 1.87, 1.90)]:
        sample = result()
        sample.dashboard["battle_plan"]["sniper_points"].update(
            ideal_buy=entry, stop_loss=stop, take_profit=target)
        context = {"trading_objective": {"swing_rules": rules if entry > 2 else {"tick_cny": .01}}}
        assert "stop_inside_noise" in validate_sniper_price_sanity(sample, context, emit_log=False)
        assert "空间过窄" in render_trading_report([sample]) and recommendation_grade(sample)[0] == "C"


def test_above_spot_pullback_and_verified_market_digest():
    sample = result(current_price=7.99)
    sample.dashboard["battle_plan"]["sniper_points"]["ideal_buy"] = "8元回踩确认"
    assert "先站上" in render_trading_report([sample])
    raw = "盘中观察 · 数据未验证\n一、盘面总览\n已核验指数行情 2026-12-15｜上证指数 +0.12%｜创业板指 -1.00%\n二、指数结构\n新闻"
    text = compact_market_report(raw)
    assert "+0.12%" in text and "不完整" in text and "新闻" not in text


@pytest.mark.parametrize("budget,verified,expected_calls,fail", [
    (True, True, 2, False), (False, True, 1, False), (True, False, 1, False), (True, True, 2, True)
])
def test_conflict_reuses_one_integrity_retry(monkeypatch, budget, verified, expected_calls, fail):
    from src.analyzer import GeminiAnalyzer, _AllModelsFailedError
    model = Mock(spec=GeminiAnalyzer)
    model._get_runtime_config.return_value = Config(gemini_request_delay=0, report_integrity_retry=2)
    model._get_skill_prompt_sections.return_value = ("", "", True)
    model._resolve_generation_backend_config.return_value = ("litellm", None)
    model.get_generation_backend_config_error.return_value = None
    model._format_prompt.return_value = "offline"
    response = ("{}", "offline", {})
    model._call_litellm.side_effect = [response, _AllModelsFailedError("offline") if fail else response]
    model._check_content_integrity.return_value = (True, [])
    model._build_market_snapshot.return_value = {}
    first = result()
    first.dashboard["battle_plan"]["sniper_points"]["secondary_buy"] = "7.5元"
    model._parse_response.side_effect = [first, result()]
    monkeypatch.setattr("src.analyzer._integrity_retry_has_budget", lambda: budget)
    context = {"code": first.code, "stock_name": first.name, "trading_objective": {"holding_period": "5-10"},
               "quote_validation": {"status": "verified" if verified else "unverified"}}
    output = GeminiAnalyzer.analyze(model, context)
    assert model._call_litellm.call_count == expected_calls
    if expected_calls == 2:
        assert "stop_loss_above_secondary_buy" in model._call_litellm.call_args.args[0]
        if fail:
            assert output.success and output.dashboard["data_perspective"]["price_sanity"]["suppressed"]
        else:
            assert not validate_sniper_price_sanity(output, context, emit_log=False)


def test_price_slippage_is_distinct_from_gross_ratio():
    sample = result()
    sample.dashboard["battle_plan"]["sniper_points"].update(
        ideal_buy="6.43元", stop_loss="6.40元", take_profit="6.53元")
    preview = render_trading_report([sample])
    assert "3.33（未扣费）" in preview and "买卖各滑点1分后 1.60" in preview


def test_t_plus_one_is_not_a_one_yuan_stop():
    from src.utils.sniper_points import extract_sniper_points
    sample = result("300296")
    sample.dashboard["battle_plan"]["sniper_points"].update(
        ideal_buy="4.95元：仅在多头排列成立、缩量回踩企稳且资金流确认后考虑买入。",
        stop_loss="4.93元：入场后有效跌破则退出，实际执行受T+1及流动性约束。",
        take_profit="5.04元：触及当日高点压力且上攻量能不足时分批止盈。")
    assert extract_sniper_points(sample)["stop_loss"] == 4.93
    assert not validate_sniper_price_sanity(sample, emit_log=False)
    assert "4.50（未扣费）" in render_trading_report([sample])


def test_negated_target_and_slippage_grade():
    from src.utils.sniper_points import extract_sniper_points
    sample = result("603077")
    raw = sample.dashboard["battle_plan"]["sniper_points"]
    raw.update(ideal_buy="1.88元", stop_loss="1.85元",
               take_profit="暂不设目标价：已知近端压力为1.92元，但缺少ATR20及前高数据；有效突破前不预设上方目标。")
    assert extract_sniper_points(sample)["take_profit"] is None
    assert "保守计划盈亏比" not in render_trading_report([sample])
    raw["take_profit"] = "1.92元"
    assert "0.40" in render_trading_report([sample])
    assert recommendation_grade(sample)[0] == "C"


def test_typed_price_veto_and_trigger():
    from src.utils.sniper_points import extract_sniper_points
    sample = result()
    battle = sample.dashboard["battle_plan"]
    battle["sniper_prices"] = dict(ideal_buy=8, stop_loss=7.6, take_profit=8.8, secondary_buy=None)
    battle["sniper_points"]["stop_loss"] = "T+1可卖时执行"
    assert "7.6元 T+1" in render_trading_report([sample])
    battle["sniper_points"]["take_profit"] = "9.9元止盈"
    assert extract_sniper_points(sample)["take_profit"] is None
    battle["sniper_points"]["take_profit"] = "暂无目标价，关注8.8元压力"
    assert extract_sniper_points(sample)["take_profit"] is None
    battle["sniper_prices"]["stop_loss"] = None
    assert extract_sniper_points(sample)["stop_loss"] is None


def test_parallel_sina_preserves_order_and_rejects_page_gaps(monkeypatch):
    from src.services.screening import snapshot
    pages = {1: list(range(100)), 2: list(range(100, 200)), 3: [200]}
    def response(url, params, **kwargs):
        answer = Mock()
        answer.json.return_value = [{"code": str(i), "trade": 8} for i in pages.get(params["page"], [])]
        return answer
    monkeypatch.setattr(snapshot.requests, "get", response)
    assert snapshot._fetch_sina()["code"].tolist() == list(map(str, range(201)))
    pages[2] = []
    with pytest.raises(RuntimeError, match="gap"):
        snapshot._fetch_sina()


def test_previous_close_only_for_postclose_discovery(monkeypatch):
    from datetime import datetime, date
    from src.services import daily_recommendations as daily
    from src.services.screening import snapshot
    import sys
    pro = Mock()
    pro.daily.side_effect = [pd.DataFrame(), pd.DataFrame([dict(
        ts_code="600001.SH", trade_date="20261214", close=8, pct_chg=1, amount=300000)])]
    pro.daily_basic.return_value = pd.DataFrame([dict(
        ts_code="600001.SH", trade_date="20261214", turnover_rate=3, volume_ratio=1.5,
        pe=15, pb=1.5, total_mv=1000000, circ_mv=800000)])
    pro.stock_basic.return_value = pd.DataFrame([dict(ts_code="600001.SH", symbol="600001", name="样本")])
    monkeypatch.setitem(sys.modules, "tushare", SimpleNamespace(pro_api=lambda _: pro))
    monkeypatch.setenv("TUSHARE_TOKEN", "offline")
    monkeypatch.delenv("TUSHARE_TRADE_DATE", raising=False)
    monkeypatch.setattr(snapshot, "_configure_tushare_client", lambda *a, **k: None)
    monkeypatch.setattr(daily, "_selection_date", lambda: "20261215")
    monkeypatch.setattr(daily, "_live_date", lambda completed: completed)
    monkeypatch.setattr(daily, "get_market_now", lambda _: datetime(2026, 12, 15, 15, 15))
    monkeypatch.setattr(daily, "previous_session", lambda day: date(2026, 12, 14))
    info = prepare_daily_selection(Config(stock_list=[], tushare_token="offline"), [])
    candidate = info["candidates"]["600001"]
    assert candidate["trade_date"] == "20261214" and candidate["expected_session"] == "20261215"
    assert pro.daily.call_count == 2 and not pro.trade_cal.called
    assert "初筛日 20261214" in candidate["reasons"]
    sample = result()
    sample.dashboard["quote_validation"].update(quote_date="2026-12-14")
    assert "本轮未完成" in render_trading_report([sample], selection=info)
    sample.dashboard["quote_validation"].update(quote_date="2026-12-15", source="sina", backup_source="sina")
    assert "本轮未完成" in render_trading_report([sample], selection=info)
    sample.dashboard["quote_validation"].update(backup_source="tencent")
    assert "通过复核 1/5" in render_trading_report([sample], selection=info)
    bars = pd.DataFrame({"date": pd.bdate_range(end="2026-12-14", periods=21),
                         "high": 8.12, "low": 8.01, "close": 8.05})
    rules = daily.swing_constraints(bars, date(2026, 12, 15))
    assert rules["as_of"] == "2026-12-14" and rules["atr20"] == pytest.approx(.11)
    monkeypatch.setattr(daily, "previous_session", lambda day: date(2026, 12, 13))
    assert "atr20" not in daily.swing_constraints(bars, date(2026, 12, 15))


def test_calendar_throttling_is_cached_by_day():
    from datetime import datetime
    from data_provider.tushare_fetcher import TushareFetcher
    fetcher = object.__new__(TushareFetcher)
    fetcher._api = Mock()
    fetcher.is_api_denied = Mock(return_value=False)
    fetcher._get_china_now = Mock(return_value=datetime(2026, 12, 15))
    fetcher.date_list = None
    fetcher._call_api_with_rate_limit = Mock(side_effect=Exception("您访问接口(trade_cal)频率超限(1次/小时)"))
    for day in ("20261215", "20261215", "20261216"):
        assert fetcher._get_trade_dates(day) == []
    assert fetcher._call_api_with_rate_limit.call_count == 2


def test_timeout_does_not_veto_a_free_reserve_slot():
    import threading
    from src.core.pipeline import StockAnalysisPipeline
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = Config(trading_mode=True, daily_market_context_enabled=False, per_stock_timeout_seconds=1)
    pipeline.max_workers = 2
    pipeline.fetcher_manager = Mock()
    pipeline.db = Mock()
    pipeline.notifier = Mock()
    pipeline._save_local_report = Mock()
    pipeline._trading_selection = {"watch_codes": ["600001"], "requested": 1,
        "candidates": {"601398": {"rank": 1}}, "reserves": {"300002": {"rank": 2}}}
    event = threading.Event()
    def analyze(code, **kwargs):
        if code == "601398":
            event.wait(6)
        return result(code)
    pipeline.process_single_stock = analyze
    try:
        reports = pipeline.run(stock_codes=["600001", "601398"], send_notification=False)
        assert {r.code for r in reports} == {"600001", "300002"}
        assert pipeline._last_run_failures == [{"code": "601398", "reason": "timeout"}]
        assert "未完成1只" in render_trading_report(reports)
    finally:
        event.set()


@pytest.mark.parametrize("code,price,entry,target,summary", [
    ("002249", 6.59, 6.45, 6.90, "多头初成但确认不足，等待回踩，不追买。"),
    ("002310", 2.17, None, None, "空头排列暂不买，持仓关注2.13元支撑。"),
])
def test_partial_watch_card_keeps_observation_without_inventing_trade(code, price, entry, target, summary):
    sample = result(code, current_price=price)
    sample.dashboard["core_conclusion"] = {"one_sentence": summary}
    sample.dashboard["battle_plan"] = {"sniper_prices": {"ideal_buy": entry, "stop_loss": None,
                                                           "take_profit": target}}
    card = render_trading_report([sample])
    assert summary in card and "尚未确认" in card and "止损位" in card
    assert "保守计划盈亏比" not in card and "🎯 买入" not in card
    assert ("6.45元" in card) == bool(entry)
    assert recommendation_grade(sample)[0] == "C"
    sample.dashboard["quote_validation"]["status"] = "unverified"
    assert summary not in render_trading_report([sample])


def test_reranking_prefers_completed_trends_and_caps_known_industry():
    from src.services.daily_recommendations import _rerank
    banks = ["工商银行", "农业银行", "中国银行", "北京银行"]
    data = [row(str(600000 + i), name=name) for i, name in enumerate(banks)]
    data.extend(row(str(300000 + i), name="标的", industry="测试行业" if i < 4 else "") for i in range(13))
    reserves = {}
    first = rank_daily_candidates(pd.DataFrame(data), reserves=reserves)
    pool = {**first, **reserves}
    assert len([p for p in pool.values() if p["name"] in banks]) == 2
    assert sum(p["industry"] == "测试行业" for p in pool.values()) == 2
    focus = list(pool)[-1]
    def load(code, **kwargs):
        values = [8 + i / 100 for i in range(20)]
        return pd.DataFrame({"date": pd.bdate_range(end="2026-12-15", periods=20),
                             "close": values if code == focus else values[::-1]})
    first, reserves = _rerank(pool, 5, "20261215", load, 2)
    assert next(iter(first)) == focus and len(reserves) == 4


def test_swing_wide_stop_veto_and_slippage_on_wider_plans():
    sample = result("300296")
    sample.dashboard["battle_plan"]["sniper_points"].update(
        ideal_buy="4.95元", stop_loss="4.45元", take_profit="5.45元")
    assert "买卖各滑点1分后 0.92" in render_trading_report([sample])
    context = {"trading_objective": {"swing_rules": {"atr20": 0.275}}}
    assert "stop_too_wide" in validate_sniper_price_sanity(sample, context, emit_log=False)
    assert "止损距离过宽" in render_trading_report([sample])
    assert "4.45元" not in render_trading_report([sample])


def test_candidate_timeout_is_separate_from_watchlist_and_cash_risk_is_visible():
    watch, pick = result(), result("601668")
    watch.dashboard["batch_failures"] = [{"code": "601398", "reason": "timeout"}]
    pick.fundamental_context = {"earnings": {"data": {"financial_report": {"operating_cash_flow": -45393000000}}}}
    selection = {"watch_codes": [watch.code], "requested": 5,
                 "candidates": {"601398": {"rank": 2}, pick.code: {"rank": 1}}}
    text = render_trading_report([watch, pick], selection=selection)
    assert "601398" not in text and "未完成1只" in text
    assert "经营现金净流出" in text and "资金方向未确认" in text and "含超时1只" in text
    pick.fundamental_context["capital_flow"] = {"data": {"stock_flow": {
        "trade_date": "2026-12-10", "main_net_inflow": -20000}}}
    assert "-2.00万元" in render_trading_report([watch, pick], selection=selection)
    pick.fundamental_context["capital_flow"]["data"]["stock_flow"]["trade_date"] = "2026-12-09"
    assert "-2.00万元" not in render_trading_report([watch, pick], selection=selection)


def test_moneyflow_fallback_rejects_wrong_day_and_converts_units(monkeypatch):
    from data_provider.tushare_fetcher import TushareFetcher
    from src.core import trading_calendar as tc
    from datetime import datetime
    now = datetime(2026, 12, 15, 16)
    fetcher = object.__new__(TushareFetcher)
    fetcher._api = object()
    fetcher._get_china_now = lambda: now
    fetcher.is_api_denied = lambda _: False
    monkeypatch.setattr(tc, "infer_market_phase", lambda *a, **k: tc.MarketPhase.POSTMARKET)
    monkeypatch.setattr(tc, "resolve_historical_daily_bar_date", lambda *a: now.date())
    frame = pd.DataFrame([dict(ts_code="601668.SH", trade_date="20261215",
                               buy_lg_amount=6, sell_lg_amount=2, buy_elg_amount=3, sell_elg_amount=4)])
    fetcher._call_api_with_rate_limit = Mock(return_value=frame)
    assert fetcher.get_capital_flow("601668")["stock_flow"]["main_net_inflow"] == 30000
    frame["trade_date"] = "20261214"
    assert fetcher.get_capital_flow("601668") is None
    frame["trade_date"] = "20261215"
    frame["buy_lg_amount"] = None
    assert fetcher.get_capital_flow("601668") is None


def test_postclose_stats_choose_daily_before_1630():
    from data_provider.tushare_fetcher import TushareFetcher
    from datetime import datetime
    fetcher = object.__new__(TushareFetcher)
    fetcher._api = object()
    fetcher._get_china_now = lambda: datetime(2026, 12, 15, 15, 35)
    fetcher.is_api_denied = lambda _: False
    fetcher._call_api_with_rate_limit = Mock(return_value=pd.DataFrame())
    assert fetcher.get_market_stats(session_date="2026-12-15") is None
    assert fetcher._call_api_with_rate_limit.call_args_list[0].args[0] == "daily"
    assert fetcher._call_api_with_rate_limit.call_args_list[0].kwargs["trade_date"] == "20261215"
