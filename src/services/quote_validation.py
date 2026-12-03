"""Deterministic quote checks; receipt time never proves a trading session."""
import math
from datetime import datetime, timedelta


def number(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def assess_quote(quote, *, session_date, now, session_close=None, max_age_seconds=None, require_timestamp=False):
    """Check day/price integrity; feed verification also requires timestamp freshness."""
    issues = []
    price = number(getattr(quote, "price", None))
    change = number(getattr(quote, "change_pct", None))
    previous = number(getattr(quote, "pre_close", None))
    if price is None or price <= 0:
        issues.append("missing_or_invalid_price")
    if change is None:
        issues.append("missing_change_pct")
    elif change < -100 or abs(change) > 35:
        issues.append("abnormal_change_pct")
    if price and previous and previous > 0 and change is not None:
        if abs((price / previous - 1) * 100 - change) > 0.3:
            issues.append("inconsistent_change_pct")
    dates = []
    provider_dt = None
    for attr in ("quote_date", "provider_timestamp", "trade_date", "session_date"):
        raw = getattr(quote, attr, None)
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo and now.tzinfo:
                dt = dt.astimezone(now.tzinfo)
            elif dt.tzinfo:
                if require_timestamp:
                    issues.append("unknown_market_timezone")
                dt = dt.replace(tzinfo=None)
            elif now.tzinfo:
                dt = dt.replace(tzinfo=now.tzinfo)
            dates.append(dt.date().isoformat())
            if attr == "provider_timestamp":
                provider_dt = dt
                if dt.replace(tzinfo=None) > now.replace(tzinfo=None) + timedelta(minutes=5):
                    issues.append("future_timestamp")
        except (TypeError, ValueError):
            issues.append("invalid_provider_date")
    if not dates:
        issues.append("missing_provider_date")
    elif any(day != session_date for day in dates):
        issues.append("wrong_trading_session")
    daily_close = getattr(quote, "snapshot_kind", None) == "daily_close"
    completed_daily = bool(daily_close and session_close is not None and session_close <= now
                           and dates and all(day == session_date for day in dates))
    if daily_close and require_timestamp and not completed_daily:
        issues.append("incomplete_daily_session")
    if require_timestamp and provider_dt is None and not completed_daily:
        issues.append("missing_provider_timestamp")
    # A completed session is reusable after hours only when the provider time
    # reaches the exchange close. An intraday snapshot from that day is not enough.
    closed_snapshot = completed_daily or bool(
        provider_dt is not None and session_close is not None
        and dates and all(day == session_date for day in dates)
        and provider_dt >= session_close - timedelta(seconds=60)
        and provider_dt <= now
    )
    if require_timestamp and session_close is not None and session_close <= now and not closed_snapshot:
        if "incomplete_daily_session" not in issues:
            issues.append("incomplete_daily_session")
    old = max_age_seconds is not None and provider_dt is not None and (now - provider_dt).total_seconds() > max_age_seconds
    if (getattr(quote, "is_stale", False) or old) and not closed_snapshot:
        issues.append("stale_quote")
    high, low = number(getattr(quote, "high", None)), number(getattr(quote, "low", None))
    if high is not None and low is not None and (high < low or (price and not low <= price <= high)):
        issues.append("invalid_ohlc")
    return {"status": "unverified", "issues": issues, "session_date": session_date,
            "quote_date": getattr(quote, "quote_date", None),
            "snapshot_kind": getattr(quote, "snapshot_kind", None),
            "provider_timestamp": getattr(quote, "provider_timestamp", None),
            "closed_session_snapshot": closed_snapshot}


def closed_daily_quote(stock_code, context, *, session_date):
    """Use original daily-bar dates and source; do not invent a provider timestamp."""
    from data_provider.realtime_types import UnifiedRealtimeQuote, RealtimeSource
    if not isinstance(context, dict):
        return None
    today, previous = context.get("today"), context.get("yesterday")
    if not isinstance(today, dict) or not isinstance(previous, dict):
        return None
    day = str(today.get("date") or context.get("date") or "")[:10]
    previous_day = str(previous.get("date") or "")[:10]
    if day != session_date or not previous_day or previous_day >= day:
        return None
    if today.get("data_source") != previous.get("data_source"):
        return None
    source = {"TushareFetcher": "tushare", "TencentFetcher": "tencent", "EfinanceFetcher": "eastmoney",
              "YfinanceFetcher": "yfinance", "BaostockFetcher": "baostock",
              "PytdxFetcher": "pytdx"}.get(today.get("data_source"))
    if not source:
        return None
    price, pre_close = number(today.get("close")), number(previous.get("close"))
    ohlc = [number(today.get(key)) for key in ("open", "high", "low")]
    if price is None or price <= 0 or pre_close is None or pre_close <= 0 or any(v is None or v <= 0 for v in ohlc):
        return None
    return UnifiedRealtimeQuote(code=stock_code, name="", source=RealtimeSource.DAILY_CLOSE,
        upstream_source=source, snapshot_kind="daily_close", quote_date=day,
        price=price, pre_close=pre_close, change_pct=(price / pre_close - 1) * 100,
        open_price=ohlc[0], high=ohlc[1], low=ohlc[2],
        volume=number(today.get("volume")), amount=number(today.get("amount")))


def compare_quotes(primary, secondary, primary_quality, secondary_quality):
    result = dict(primary_quality)
    result["issues"] = list(primary_quality["issues"])
    result["backup_issues"] = secondary_quality["issues"]
    a, b = number(getattr(primary, "price", None)), number(getattr(secondary, "price", None))
    ca, cb = number(getattr(primary, "change_pct", None)), number(getattr(secondary, "change_pct", None))
    if not result["issues"] and not secondary_quality["issues"] and a and b and ca is not None and cb is not None:
        if abs(a - b) / max(a, b) <= 0.01 and abs(ca - cb) <= 0.3:
            result["status"] = "verified"
        else:
            result["issues"].append("backup_source_disagreement")
    return result


def guard_unverified_result(result, quote):
    """Enforce public output restrictions after model and strategy adjustments."""
    quality = getattr(quote, "quality_verification", None) or {"status": "unverified"}
    dashboard = getattr(result, "dashboard", None)
    dashboard = dashboard if isinstance(dashboard, dict) else {}
    result.dashboard = dashboard
    dashboard["quote_validation"] = dict(quality)
    if quality.get("status") == "verified":
        return
    english = getattr(result, "report_language", "zh") == "en"
    reason = ("Important quote data is unverified; score is neutral and no position sizing is provided."
              if english else "重要行情数据尚未通过验证；评分按中性观察处理，暂不提供具体仓位或交易点位。")
    result.confidence_level = "Low" if english else "低"
    result.sentiment_score = 50
    result.operation_advice = "Watch" if english else "观望"
    result.decision_type = "hold"
    result.action = "watch"
    result.action_label = result.operation_advice
    result.buy_reason = reason
    result.analysis_summary = reason
    result.risk_warning = reason + " " + str(getattr(result, "risk_warning", "") or "")
    dashboard["sentiment_score"] = 50
    core = dashboard.get("core_conclusion")
    if not isinstance(core, dict):
        core = {}
        dashboard["core_conclusion"] = core
    core.update(one_sentence=reason, signal_type=result.operation_advice, position_advice={})
    battle = dashboard.get("battle_plan")
    if not isinstance(battle, dict):
        battle = {}
        dashboard["battle_plan"] = battle
    battle["sniper_points"] = {}
    battle["position_strategy"] = {}
    if isinstance(dashboard.get("phase_decision"), dict):
        dashboard["phase_decision"].update(action="watch", confidence="low", confidence_reason=reason)
