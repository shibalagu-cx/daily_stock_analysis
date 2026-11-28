"""Deterministic quote checks; receipt time never proves a trading session."""
import math
from datetime import datetime, timedelta


def number(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def assess_quote(quote, *, session_date, now):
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
    for attr in ("quote_date", "provider_timestamp", "trade_date", "session_date"):
        raw = getattr(quote, attr, None)
        if not raw:
            continue
        try:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo and now.tzinfo:
                dt = dt.astimezone(now.tzinfo)
            dates.append(dt.date().isoformat())
            if attr == "provider_timestamp" and dt.replace(tzinfo=None) > now.replace(tzinfo=None) + timedelta(minutes=5):
                issues.append("future_timestamp")
        except (TypeError, ValueError):
            issues.append("invalid_provider_date")
    if not dates:
        issues.append("missing_provider_date")
    elif any(day != session_date for day in dates):
        issues.append("wrong_trading_session")
    if getattr(quote, "is_stale", False):
        issues.append("stale_quote")
    high, low = number(getattr(quote, "high", None)), number(getattr(quote, "low", None))
    if high is not None and low is not None and (high < low or (price and not low <= price <= high)):
        issues.append("invalid_ohlc")
    return {"status": "unverified", "issues": issues, "session_date": session_date}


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
    dashboard = result.dashboard if isinstance(result.dashboard, dict) else {}
    result.dashboard = dashboard
    dashboard["quote_validation"] = quality
    dashboard["sentiment_score"] = 50
    core = dashboard.get("core_conclusion")
    if not isinstance(core, dict):
        core = {}
        dashboard["core_conclusion"] = core
    core.update(one_sentence=reason, signal_type=result.operation_advice,
                position_advice={"no_position": reason, "has_position": reason})
    battle = dashboard.get("battle_plan")
    if not isinstance(battle, dict):
        battle = {}
        dashboard["battle_plan"] = battle
    battle["sniper_points"] = {k: reason for k in ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")}
    battle["position_strategy"] = {k: reason for k in ("suggested_position", "entry_plan", "risk_control")}
    if isinstance(dashboard.get("phase_decision"), dict):
        dashboard["phase_decision"].update(action="watch", confidence="low", confidence_reason=reason)
