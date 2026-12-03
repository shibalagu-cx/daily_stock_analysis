"""Exercise raw provider responses through session checks without network or credentials."""
import sys
import time
from datetime import datetime
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from data_provider.akshare_fetcher import AkshareFetcher
from data_provider.base import DataFetcherManager, DataFetchError
from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource, provider_session_metadata
from data_provider.tushare_fetcher import (
    TushareFetcher, _TushareHttpClient, TusharePermissionError, is_tushare_permission_message,
)
from src.services.quote_validation import guard_unverified_result


TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def reject_unmocked_network(monkeypatch):
    attempts = []
    def reject(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Offline provider tests must mock every network request")
    monkeypatch.setattr("requests.sessions.Session.request", reject)
    yield
    assert not attempts, "Unexpected network request was intercepted"


def offline_manager():
    # An empty list enables the manager's default providers; use an explicit stub.
    return DataFetcherManager(fetchers=[SimpleNamespace(name="OfflineQuoteFixture", priority=1)])


def legacy_quote():
    fetcher = TushareFetcher.__new__(TushareFetcher)
    fetcher._api = object()
    fetcher._invoke_pro_api = Mock(side_effect=DataFetchError("offline: unavailable RT entitlement"))
    sdk = ModuleType("tushare")
    sdk.get_realtime_quotes = Mock(return_value=pd.DataFrame([{
        "name": "离线样本", "price": "101", "pre_close": "100", "high": "102", "low": "99",
        "open": "100", "volume": "100000", "amount": "10000000",
        "date": "2026-11-27", "time": "15:00:00",
    }]))
    with patch.dict(sys.modules, {"tushare": sdk}):
        quote = fetcher.get_realtime_quote("600519")
    assert quote.volume == 100000
    assert quote.upstream_source == "sina"
    assert quote.provider_timestamp == "2026-11-27T15:00:00+08:00"
    return quote


def tencent_quote():
    fields = [""] * 50
    for index, value in {1: "离线样本", 2: "600519", 3: "101", 4: "100", 5: "100", 6: "1000",
                         30: "20261127150000", 31: "1", 32: "1", 33: "102", 34: "99", 39: "12"}.items():
        fields[index] = value
    fetcher = AkshareFetcher.__new__(AkshareFetcher)
    fetcher._enforce_rate_limit = Mock()
    breaker = SimpleNamespace(record_success=lambda *_: None, record_failure=lambda *_: None)
    response = SimpleNamespace(status_code=200, text='v_sh600519="' + "~".join(fields) + '";')
    with patch("data_provider.akshare_fetcher.requests.get", return_value=response), \
            patch("data_provider.akshare_fetcher.get_realtime_circuit_breaker", return_value=breaker):
        quote = fetcher._get_stock_realtime_quote_tencent("600519")
    assert quote.quote_date == "2026-11-27"
    assert quote.provider_timestamp == "2026-11-27T15:00:00+08:00"
    return quote


@pytest.mark.parametrize("kwargs,expected", [
    ({"date_value": "20261127", "time_value": "15:00:00"}, "2026-11-27T15:00:00+08:00"),
    ({"timestamp_value": "20261127150000"}, "2026-11-27T15:00:00+08:00"),
    ({"timestamp_value": "2026-11-27T07:00:00Z"}, "2026-11-27T15:00:00+08:00"),
    ({"time_value": "15:00:00"}, None),
    ({"timestamp_value": "2026-11-27"}, None),
    ({"timestamp_value": "20261127"}, None),
    ({"timestamp_value": "20261399150000"}, None),
    ({"date_value": "2026-11-27", "time_value": "invalid"}, None),
    ({}, None),
])
def test_provider_time_parsing_does_not_invent_a_receipt_date(kwargs, expected):
    assert provider_session_metadata(**kwargs).get("provider_timestamp") == expected


def test_documented_rt_k_fields_are_requested_and_mapped():
    fetcher = TushareFetcher.__new__(TushareFetcher)
    fetcher._api = object()
    fetcher._invoke_pro_api = Mock(return_value=pd.DataFrame([{
        "ts_code": "600519.SH", "close": 101, "pre_close": 100, "high": 102, "low": 99, "vol": 100000,
        "trade_time": "2026-11-27 15:00:00", "name": "离线样本",
    }]))
    quote = fetcher.get_realtime_quote("600519")
    args, kwargs = fetcher._invoke_pro_api.call_args
    assert args == ("rt_k",)
    assert "trade_time" in kwargs["fields"].split(",")
    assert quote.price == 101 and quote.change_pct == 1 and quote.volume == 100000
    assert quote.provider_timestamp == "2026-11-27T15:00:00+08:00"


def test_sina_http_adapter_keeps_provider_date_and_time():
    fields = ["离线样本", "100", "100", "101", "102", "99", "0", "0", "100000", "10000000"]
    fields += ["0"] * 20 + ["2026-11-27", "15:00:00"]
    fetcher = AkshareFetcher.__new__(AkshareFetcher)
    fetcher._enforce_rate_limit = Mock()
    breaker = SimpleNamespace(record_success=lambda *_: None, record_failure=lambda *_: None)
    response = SimpleNamespace(status_code=200, text='var hq_str_sh600519="' + ",".join(fields) + '";')
    with patch("data_provider.akshare_fetcher.requests.get", return_value=response), \
            patch("data_provider.akshare_fetcher.get_realtime_circuit_breaker", return_value=breaker):
        quote = fetcher._get_stock_realtime_quote_sina("600519")
    assert quote.quote_date == "2026-11-27"
    assert quote.provider_timestamp == "2026-11-27T15:00:00+08:00"


@pytest.mark.parametrize("now", [
    datetime(2026, 11, 27, 18, 17, tzinfo=TZ),
    datetime(2026, 11, 28, 15, 0, tzinfo=TZ),
    datetime(2026, 11, 30, 8, 37, tzinfo=TZ),
])
def test_completed_session_reuses_acquired_independent_quote_without_new_fetch(now):
    primary, secondary = legacy_quote(), tencent_quote()
    manager = offline_manager()
    manager._merge_quote_fields(primary, secondary)
    with patch.object(manager, "_utc_now_iso", return_value=now.isoformat()):
        manager._enrich_realtime_quote(primary)
    assert primary.is_stale  # Wall-clock age alone does not invalidate Friday's close.
    with patch("src.core.trading_calendar.get_market_now", return_value=now), \
            patch.object(manager, "_run_with_timeout", side_effect=AssertionError("must reuse acquired quote")):
        quality = manager.validate_quote_data("600519", primary)
    assert quality["status"] == "verified"
    assert quality["session_date"] == "2026-11-27"
    assert quality["source"] == "sina" and quality["backup_source"] == "tencent"
    result = SimpleNamespace(sentiment_score=73, dashboard={})
    guard_unverified_result(result, primary)
    assert result.sentiment_score == 73


@pytest.mark.parametrize("stamp", ["2026-11-26T15:00:00+08:00", "2026-11-27T14:00:00+08:00"])
def test_old_session_or_partial_session_does_not_become_a_verified_close(stamp):
    primary, secondary = legacy_quote(), tencent_quote()
    primary.provider_timestamp = stamp
    manager = offline_manager()
    manager._merge_quote_fields(primary, secondary)
    now = datetime(2026, 11, 28, 15, 0, tzinfo=TZ)
    with patch("src.core.trading_calendar.get_market_now", return_value=now):
        quality = manager.validate_quote_data("600519", primary)
    assert quality["status"] == "unverified"
    assert set(quality["issues"]) & {"wrong_trading_session", "stale_quote"}


def test_intraday_timestamp_expiry_is_not_relaxed():
    primary, secondary = legacy_quote(), tencent_quote()
    primary.provider_timestamp = "2026-11-27T09:30:00+08:00"
    secondary.provider_timestamp = "2026-11-27T10:29:59+08:00"
    manager = offline_manager()
    manager._merge_quote_fields(primary, secondary)
    with patch("src.core.trading_calendar.get_market_now", return_value=datetime(2026, 11, 27, 10, 30, tzinfo=TZ)):
        quality = manager.validate_quote_data("600519", primary)
    assert quality["status"] == "unverified" and "stale_quote" in quality["issues"]


def test_price_disagreement_stays_unverified_with_complete_timestamps():
    primary, secondary = legacy_quote(), tencent_quote()
    secondary.price, secondary.change_pct = 105, 5
    secondary.high = 106
    manager = offline_manager()
    manager._merge_quote_fields(primary, secondary)
    with patch("src.core.trading_calendar.get_market_now", return_value=datetime(2026, 11, 28, 15, tzinfo=TZ)):
        quality = manager.validate_quote_data("600519", primary)
    assert quality["status"] == "unverified" and "backup_source_disagreement" in quality["issues"]


def test_same_upstream_is_not_an_independent_backup():
    primary = legacy_quote()
    duplicate = UnifiedRealtimeQuote(**{**primary.to_dict(), "source": RealtimeSource.AKSHARE_SINA})
    manager = offline_manager()
    manager._merge_quote_fields(primary, duplicate)
    with patch("src.core.trading_calendar.get_market_now", return_value=datetime(2026, 11, 28, 15, tzinfo=TZ)):
        quality = manager.validate_quote_data("600519", primary)
    assert quality["status"] == "unverified"
    assert "no_verified_independent_backup" in quality["issues"]


def test_slow_backup_does_not_prevent_a_fast_alternative_within_shared_budget():
    release = Event()
    primary, secondary = legacy_quote(), tencent_quote()

    class Slow:
        name, priority = "SlowQuoteValidationFixture", 1

        def get_realtime_quote(self, _):
            release.wait(10)

    class Fast:
        name, priority = "FastQuoteValidationFixture", 2

        def get_realtime_quote(self, _):
            return secondary

    manager = DataFetcherManager(fetchers=[Slow(), Fast()])
    try:
        with patch("src.core.trading_calendar.get_market_now", return_value=datetime(2026, 11, 28, 15, tzinfo=TZ)):
            started = time.monotonic()
            quality = manager.validate_quote_data("600519", primary)
        assert quality["status"] == "verified"
        assert time.monotonic() - started < 2.5
        assert quality["attempts"][0]["issues"] == ["unavailable_or_timeout"]
    finally:
        release.set()


def test_cross_session_supplement_is_not_mixed_into_the_primary():
    primary, secondary = legacy_quote(), tencent_quote()
    secondary.quote_date = "2026-11-26"
    assert DataFetcherManager._merge_quote_fields(primary, secondary) == []
    assert primary.pe_ratio is None


def test_invalid_endpoint_response_is_not_classified_as_permission_denied():
    assert not is_tushare_permission_message("请指定正确的接口名", code=40203)
    response = SimpleNamespace(status_code=200, text='{"code":40203,"msg":"请指定正确的接口名"}')
    with patch("data_provider.tushare_fetcher.requests.post", return_value=response):
        with pytest.raises(DataFetchError) as error:
            _TushareHttpClient("offline-placeholder").query("invalid-fixture")
    assert not isinstance(error.value, TusharePermissionError)
    assert is_tushare_permission_message("抱歉，您没有接口访问权限", code=40203)
