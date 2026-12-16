"""Exercise actual financial fallback, quote verification and output guards offline."""
import time
from datetime import date, datetime
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from data_provider.base import DataFetcherManager
from data_provider.fundamental_adapter import AkshareFundamentalAdapter, _extract_latest_row, _safe_float
from src.core.pipeline import StockAnalysisPipeline
from src.services.quote_validation import assess_quote, compare_quotes, guard_unverified_result


NOW = datetime(2026, 11, 27, 15, 0)


def quote(**kwargs):
    return SimpleNamespace(**{**dict(price=101, pre_close=100, change_pct=1, quote_date="2026-11-27",
                                     provider_timestamp="2026-11-27T14:59:00", high=102, low=99), **kwargs})


@pytest.mark.parametrize("overrides,issue", [
    ({"price": None}, "missing_or_invalid_price"),
    ({"price": float("nan")}, "missing_or_invalid_price"),
    ({"change_pct": None}, "missing_change_pct"),
    ({"change_pct": 0}, "inconsistent_change_pct"),
    ({"change_pct": 99}, "abnormal_change_pct"),
    ({"quote_date": "2026-11-26"}, "wrong_trading_session"),
    ({"provider_timestamp": "2026-11-28T12:00:00"}, "future_timestamp"),
    ({"quote_date": None, "provider_timestamp": None}, "missing_provider_date"),
    ({"low": 103}, "invalid_ohlc"),
])
def test_quote_validation(overrides, issue):
    assert issue in assess_quote(quote(**overrides), session_date="2026-11-27", now=NOW)["issues"]


def test_backup_agreement_required_and_zero_is_valid():
    a, b = quote(), quote(price=101.1, change_pct=1.1)
    qa = assess_quote(a, session_date="2026-11-27", now=NOW)
    qb = assess_quote(b, session_date="2026-11-27", now=NOW)
    assert compare_quotes(a, b, qa, qb)["status"] == "verified"
    b.price = 130
    assert "backup_source_disagreement" in compare_quotes(a, b, qa, qb)["issues"]
    zero = assess_quote(quote(price=100, change_pct=0), session_date="2026-11-27", now=NOW)
    assert not zero["issues"]


def test_guard_blocks_model_position_and_high_score():
    result = SimpleNamespace(dashboard={"core_conclusion": {"position_advice": {"no_position": "买入80%"}},
                                        "battle_plan": {"sniper_points": {"ideal_buy": "100元"}}},
                             sentiment_score=99, confidence_level="高", report_language="zh", risk_warning="")
    guard_unverified_result(result, quote())
    assert result.sentiment_score == 50 and result.confidence_level == "低" and result.action == "watch"
    assert "80%" not in str(result.dashboard) and "100元" not in str(result.dashboard)
    from src.schemas.report_schema import BattlePlan
    BattlePlan.model_validate(result.dashboard["battle_plan"])


def test_augmentation_rejects_previous_session_and_future_history():
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(enable_realtime_technical_indicators=True)
    df = pd.DataFrame([{"date": date(2026, 11, 26), "close": 100, "volume": 5}])
    with patch("src.core.pipeline.get_market_now", return_value=NOW), patch("src.core.pipeline.is_market_open", return_value=True):
        assert pipeline._augment_historical_with_realtime(df, quote(quote_date="2026-11-26"), "600519") is df
        updated = pipeline._augment_historical_with_realtime(df, quote(), "600519")
        assert len(updated) == 2 and pd.isna(updated.iloc[-1]["amount"])
        assert pd.isna(updated.iloc[-1]["volume"])
        future = pd.DataFrame([{"date": date(2026, 11, 28), "close": 100}])
        assert pipeline._augment_historical_with_realtime(future, quote(), "600519") is future


def test_latest_financial_period_and_nonfinite_values():
    frame = pd.DataFrame({"报告期": ["2026-03-31", "2026-09-30", "2026-06-30"], "营业收入": [1, 3, 2]})
    assert _extract_latest_row(frame, "600519")["营业收入"] == 3
    assert _safe_float(float("inf")) is None and _safe_float(float("nan")) is None
    assert _safe_float(0) == 0


@pytest.mark.parametrize("dates", [["invalid"], [None], ["2026-11-27", "2026-11-26"], ["2026-11-26", "2026-11-26"]])
def test_invalid_daily_bar_dates_are_not_mixed_with_realtime(dates):
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(enable_realtime_technical_indicators=True)
    frame = pd.DataFrame({"date": dates, "close": [100] * len(dates)})
    with patch("src.core.pipeline.get_market_now", return_value=NOW), patch("src.core.pipeline.is_market_open", return_value=True):
        assert pipeline._augment_historical_with_realtime(frame, quote(), "600519") is frame


def test_financial_core_is_preserved_when_disclosures_hang():
    release = Event()
    manager = DataFetcherManager(fetchers=[])
    cfg = SimpleNamespace(fundamental_retry_max=1, fundamental_fetch_timeout_seconds=0.03)
    core = {"earnings": {"financial_report": {"report_date": "2026-09-30", "revenue": 100, "net_profit_parent": 0}},
            "growth": {}, "institution": {}, "source_chain": [], "errors": []}

    def bundle(_code, *, financial_only=False, supplemental_only=False):
        if financial_only:
            return core
        release.wait(1)
        return {}

    try:
        with patch("src.config.get_config", return_value=cfg), patch.object(manager._fundamental_adapter, "get_fundamental_bundle", side_effect=bundle):
            start = time.monotonic()
            result, _, _ = manager._fetch_cn_fundamental_bundle("600519", 0.05)
            assert time.monotonic() - start < 0.3
        report = result["earnings"]["financial_report"]
        assert report["revenue"] == 100 and report["net_profit_parent"] == 0
        assert report["operating_cash_flow"] is None
        assert "operating_cash_flow" in report["missing_reasons"]
    finally:
        release.set()


def test_tushare_permissions_and_report_periods_are_explicit():
    class Tushare:
        name, priority = "TushareFetcher", 2

        def get_financial_report_endpoint(self, _code, endpoint):
            if endpoint == "income":
                raise RuntimeError("permission denied")
            if endpoint == "cashflow":
                return pd.DataFrame({"end_date": ["20260630"], "ann_date": ["20260801"], "n_cashflow_act": [999]})
            return pd.DataFrame({"end_date": ["20260930"], "ann_date": ["20261030"], "profit_dedt": [0], "roe": [12], "debt_to_assets": [30]})

    manager = DataFetcherManager(fetchers=[Tushare()])
    core = {"earnings": {"financial_report": {"report_date": "2026-09-30", "revenue": 100}}, "growth": {}}
    cfg = SimpleNamespace(fundamental_retry_max=1, fundamental_fetch_timeout_seconds=0.1)
    with patch("src.config.get_config", return_value=cfg), patch.object(manager._fundamental_adapter, "get_fundamental_bundle", side_effect=[core, {}]):
        result, _, _ = manager._fetch_cn_fundamental_bundle("600519", 1)
    report = result["earnings"]["financial_report"]
    assert result["tushare_permissions"]["income"] == "permission_denied"
    assert report["operating_cash_flow"] is None
    assert report["net_profit_deducted"] == 0 and report["roe"] == 12
    assert report["field_sources"]["roe"] == "tushare.fina_indicator"


def test_retry_one_means_two_attempts():
    manager = DataFetcherManager(fetchers=[])
    calls = []

    def task():
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("transient")
        return 1

    with patch("src.config.get_config", return_value=SimpleNamespace(fundamental_retry_max=1)):
        result, error, _ = manager._run_with_retry(task, 1, "test_retry")
    assert result == 1 and error is None and len(calls) == 2


def test_amounts_never_use_yoy_or_per_share_columns():
    frame = pd.DataFrame({"报告期": ["2026-09-30"], "营业收入同比": [888], "每股营业收入": [9],
                          "营业收入": [100], "归母净利润同比": [999], "归母净利润": [-2],
                          "扣非净利润": [0], "资产负债率": [45]})
    with patch.object(AkshareFundamentalAdapter, "_call_df_candidates", return_value=(frame, "test_provider", [])):
        result = AkshareFundamentalAdapter().get_fundamental_bundle("600519", financial_only=True)
    report = result["earnings"]["financial_report"]
    assert report["revenue"] == 100 and report["net_profit_parent"] == -2
    assert report["net_profit_deducted"] == 0 and report["debt_to_assets"] == 45


def test_unverified_market_indices_cannot_create_bullish_score():
    from src.market_analyzer import MarketAnalyzer, MarketIndex, MarketOverview

    analyzer = MarketAnalyzer.__new__(MarketAnalyzer)
    analyzer.profile = SimpleNamespace(has_market_stats=True)
    overview = MarketOverview(date="2026-11-27", up_count=4900, down_count=100, limit_up_count=100, limit_down_count=0,
                              indices=[MarketIndex(code="sh000001", name="指数", current=4000, change_pct=5)])
    with patch.object(analyzer, "_get_review_language", return_value="zh"):
        scores = analyzer._build_market_light_scores(overview)
        assert scores["score"] == 50 and scores["data_quality"] == "partial"
        overview.indices[0].quality_verification = {"status": "verified"}
        assert analyzer._build_market_light_scores(overview)["score"] == 50
        overview.flat_count = 0
        overview.total_amount = 10000
        overview.statistics_verification = {"status": "verified", "session_date": "2026-11-27",
                                            "quote_date": "2026-11-27", "source": "sina", "backup_source": "tushare"}
        assert analyzer._build_market_light_scores(overview)["score"] > 70


def test_chip_timeout_falls_back_without_waiting_for_stuck_provider():
    from data_provider.realtime_types import ChipDistribution, get_chip_circuit_breaker

    release = Event()

    class Hung:
        name, priority = "HungChipTestFetcher", 1

        def get_chip_distribution(self, _code):
            release.wait(10)

    expected = ChipDistribution(code="600519", avg_cost=100, profit_ratio=0.5,
                                cost_90_low=90, cost_90_high=110, cost_70_low=95, cost_70_high=105)

    class Backup:
        name, priority = "BackupChipTestFetcher", 2

        def get_chip_distribution(self, _code):
            return expected

    get_chip_circuit_breaker().reset()
    manager = DataFetcherManager(fetchers=[Hung(), Backup()])
    try:
        with patch("src.config.get_config", return_value=SimpleNamespace(enable_chip_distribution=True)):
            start = time.monotonic()
            assert manager.get_chip_distribution("600519") is expected
            assert time.monotonic() - start < 4
    finally:
        release.set()
        get_chip_circuit_breaker().reset()


def test_news_dedup_keeps_source_date_and_article_link():
    from src.search_service import SearchResult, SearchResponse, SearchService

    original = SearchResult(title="公司发布报告", snippet="原文摘要。", source="原始来源",
                            published_date="2026-11-27", url="https://example.com/report?id=1")
    copy = SearchResult(title="同一文章的另一个标题", snippet="副本。", source="原始来源",
                        published_date="2026-11-27", url="https://example.com/report?id=1&utm_source=test#top")
    response = SearchResponse(query="test", results=[original, copy], provider="offline", success=True)
    service = SearchService.__new__(SearchService)
    result = service._deduplicate_news_response(response, max_results=5)
    assert result.results == [original]
    assert all(value in original.to_text() for value in (original.source, original.published_date, original.url))


@pytest.mark.parametrize("mutation", [{"provider_timestamp": None},
    {"provider_timestamp": "2026-11-27T09:30:00"}, {"quality_verification": {"status": "unverified"}}])
def test_realtime_bars_exclude_unproven_quotes(mutation):
    pipeline = StockAnalysisPipeline.__new__(StockAnalysisPipeline)
    pipeline.config = SimpleNamespace(enable_realtime_technical_indicators=True)
    frame = pd.DataFrame([{"date": date(2026, 11, 26), "close": 100}])
    with patch("src.core.pipeline.get_market_now", return_value=NOW), patch("src.core.pipeline.is_market_open", return_value=True):
        assert pipeline._augment_historical_with_realtime(frame, quote(**mutation), "600519") is frame
