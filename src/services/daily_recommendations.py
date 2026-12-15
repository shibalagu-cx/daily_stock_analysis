"""Bounded candidate discovery reusing the built-in screening factors.

The snapshot score only narrows the universe. Final grades and execution plans
come from the existing, independently validated per-stock analysis pipeline.
"""
from __future__ import annotations

from dataclasses import replace
import logging
import math
import re
import unicodedata
from pathlib import Path

import pandas as pd

from src.core.trading_calendar import get_market_now, resolve_historical_daily_bar_date
from src.services.screening.filter import apply_hard_filters
from src.services.screening.normalize import normalize_code
from src.services.screening.scorer import compute_screen_scores
from src.services.screening.snapshot import fetch_snapshot_with_fallback
from src.services.screening.source_guard import call_with_timeout
from src.services.screening.strategy import load_all_strategies

logger = logging.getLogger(__name__)
_PREFIXES = ("000", "001", "002", "003", "300", "301", "600", "601", "603", "605")


def _positive(value):
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError):
        return False


def _selection_date():
    now = get_market_now("cn")
    phase = "premarket" if now.hour < 15 else "postmarket"
    day = (resolve_historical_daily_bar_date("cn", now.date(), phase)
           or resolve_historical_daily_bar_date("cn", now.date(), "non_trading"))
    if day is None:
        raise ValueError("Cannot establish completed CN trading session")
    return day.strftime("%Y%m%d")


def _stock_code(value):
    raw = str(value).strip().upper()
    code = normalize_code(value)
    exchange = "SH" if code.startswith("6") else "SZ"
    if raw in {code, exchange + code, code + "." + exchange} or re.fullmatch(r"\d{1,6}(?:\.0)?", raw):
        return code
    return ""


def risky_name(name):
    normalized = unicodedata.normalize("NFKC", str(name)).upper()
    return bool(re.search(r"ST|退|停牌|风险警示", "".join(normalized.split())))


def eligible_universe(snapshot):
    """Only Shanghai/Shenzhen main-board and ChiNext common shares."""
    required = {"code", "name", "price", "amount"}
    if not isinstance(snapshot, pd.DataFrame) or not required.issubset(snapshot.columns):
        raise ValueError("Daily screening snapshot lacks required columns")
    frame = snapshot.copy()
    frame["code"] = frame["code"].map(_stock_code)
    price = pd.to_numeric(frame["price"], errors="coerce")
    amount = pd.to_numeric(frame["amount"], errors="coerce")
    valid = (frame["code"].str.startswith(_PREFIXES) & frame["name"].notna()
             & frame["name"].astype(str).str.strip().ne("")
             & ~frame["name"].map(risky_name)
             & price.map(_positive)
             & amount.map(_positive))
    for key in ("is_st", "delisting_risk", "is_suspended"):
        if key in frame:
            # If the feed supplies a flag, unknown values cannot certify eligibility.
            flag = frame[key].astype(str).str.strip().str.lower()
            valid &= flag.isin({"false", "no", "否", "正常"}) | pd.to_numeric(flag, errors="coerce").eq(0)
    if "trade_status" in frame:
        valid &= frame["trade_status"].astype(str).str.strip().str.lower().isin(
            {"正常", "交易", "正常交易", "交易中", "交易日", "trading", "active", "normal"})
    return frame.loc[valid].drop_duplicates("code").copy()


def rank_daily_candidates(snapshot, *, count=5, preferred_price=10.0, expected_date=None, reserves=None):
    """Apply existing balanced filters/factors, then the user's price preference."""
    if snapshot.attrs.get("stale"):
        raise ValueError("Daily screening refuses a stale fallback snapshot")
    frame = eligible_universe(snapshot)
    date_key = next((key for key in ("trade_date", "交易日期", "最新交易日", "日期", "quote_date") if key in snapshot), None)
    if expected_date or date_key or snapshot.attrs.get("trade_date"):
        expected_date = expected_date or _selection_date()
        if date_key:
            dates = frame[date_key].astype(str).str.strip().str.replace("-", "", regex=False)
            frame = frame.loc[dates.str.fullmatch(expected_date + r"(?:[ T].*)?")].copy()
            if frame.empty and not snapshot.empty:
                raise ValueError("No eligible rows for completed session")
        elif str(snapshot.attrs.get("trade_date", "")).replace("-", "") != expected_date:
            raise ValueError("Snapshot date missing or stale")
    strategy = load_all_strategies(Path(__file__).parent / "screening" / "strategies")["balanced_alpha"]
    profile = replace(strategy.screening, hard_filters=replace(strategy.screening.hard_filters,
                      price_min=0.01, price_max=None, pe_ttm_min=0.01, pb_min=0.01))
    frame = apply_hard_filters(frame, profile.hard_filters)
    if frame.empty:
        return {}
    frame = compute_screen_scores(frame, profile)
    frame = frame.loc[frame["screen_score"].ge(60)].copy()
    frame["preferred"] = pd.to_numeric(frame["price"], errors="coerce").le(preferred_price)
    frame = frame.sort_values(["preferred", "screen_score", "code"], ascending=[False, False, True])
    selected = {}
    limit = max(1, min(int(count), 5))
    for _, row in frame.head(limit + (2 if reserves is not None else 0)).iterrows():
        reasons = [f"初筛 {row['screen_score']:.1f}/100",
                   f"成交额 {float(row['amount']) / 1e8:.2f}亿"]
        for key, label in (("pe_ratio", "PE"), ("pb_ratio", "PB"),
                           ("turnover_rate", "换手率"), ("volume_ratio", "量比")):
            try:
                value = float(row[key])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value):
                reasons.append(f"{label} {value:.2f}" + ("%。" if key == "turnover_rate" else "。"))
        selected[row["code"]] = {"name": str(row["name"]), "rank": len(selected) + 1,
            "snapshot_price": float(row["price"]), "trade_date": expected_date,
            "screen_score": float(row["screen_score"]), "snapshot_source": snapshot.attrs.get("snapshot_source", ""),
            "preferred_max_price": preferred_price,
            "above_preferred_price": float(row["price"]) > preferred_price, "reasons": reasons}
    if reserves is not None:
        for code in list(selected)[limit:]:
            reserves[code] = selected.pop(code)
    return selected


def prepare_daily_selection(config, watch_codes, *, snapshot_loader=None):
    """Caller-side 90-second ceiling; a discovery failure never blocks watchlists."""
    count = max(1, min(int(config.daily_recommendation_count), 5))
    result = {"watch_codes": list(watch_codes), "requested": count,
              "preferred_max_price": config.daily_recommendation_preferred_price,
              "candidates": {}, "unavailable": False}
    try:
        loader = snapshot_loader or fetch_snapshot_with_fallback
        def discover():
            date = _selection_date()
            sources = (["tushare"] if config.tushare_token else []) + ["efinance", "sina", "akshare_em"]
            required = ["code", "name", "price", "amount", "pe_ratio", "pb_ratio", "total_mv", "change_pct"]
            for source in sources:
                try:
                    snapshot = loader([source], required_columns=required, fallback_snapshot_path=None,
                                      cache_ttl_seconds=0, market="cn")
                    reserves = {}
                    candidates = rank_daily_candidates(
                        snapshot, count=count, expected_date=date, reserves=reserves,
                        preferred_price=config.daily_recommendation_preferred_price)
                    return candidates, reserves
                except (ValueError, RuntimeError, KeyError, TimeoutError) as exc:
                    logger.warning("Rejecting screening source=%s session=%s reason=%s",
                                   source, date, type(exc).__name__)
            raise ValueError("No complete, dated screening source")
        result["candidates"], result["reserves"] = call_with_timeout(discover, timeout_sec=90, label="daily candidate discovery")
        logger.info("Daily candidate discovery completed candidates=%s requested=%s", len(result["candidates"]), count)
    except Exception as exc:
        logger.warning("Daily candidate discovery unavailable error_type=%s", type(exc).__name__)
        result["unavailable"] = True
    return result


def augment_trading_batch(config, stock_codes, analysis_targets=None, *, use_watchlist=True, dry_run=False, portfolio=False):
    """Add bounded candidates without editing the user's persistent watchlist."""
    if (getattr(config, "trading_mode", False) is not True
            or getattr(config, "analysis_trigger_mode", "manual") not in {"manual", "pre_market", "pre_market_monday"}
            or not use_watchlist or dry_run or portfolio):
        return stock_codes, analysis_targets, None
    selection = prepare_daily_selection(config, stock_codes)
    from src.services.stock_list_parser import parse_analysis_target
    known = {normalize_code(code) for code in stock_codes if parse_analysis_target(code).asset_type == "stock"}
    extra = [code for code in selection["candidates"] if code not in known]
    targets = analysis_targets
    if targets is not None:
        targets = [*targets, *(parse_analysis_target(code) for code in extra)]
    return [*stock_codes, *extra], targets, selection
