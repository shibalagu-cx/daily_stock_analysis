"""Bounded candidate discovery reusing the built-in screening factors.

The snapshot score only narrows the universe. Final grades and execution plans
come from the existing, independently validated per-stock analysis pipeline.
"""
from __future__ import annotations

from dataclasses import replace
import logging
import math
from pathlib import Path

import pandas as pd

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


def eligible_universe(snapshot):
    """Only Shanghai/Shenzhen main-board and ChiNext common shares."""
    required = {"code", "name", "price", "amount"}
    if not isinstance(snapshot, pd.DataFrame) or not required.issubset(snapshot.columns):
        raise ValueError("Daily screening snapshot lacks required columns")
    frame = snapshot.copy()
    frame["code"] = frame["code"].map(normalize_code)
    price = pd.to_numeric(frame["price"], errors="coerce")
    amount = pd.to_numeric(frame["amount"], errors="coerce")
    valid = (frame["code"].str.startswith(_PREFIXES) & frame["name"].notna()
             & frame["name"].astype(str).str.strip().ne("")
             & ~frame["name"].astype(str).str.contains(r"ST|退|停牌", case=False, regex=True)
             & price.map(_positive)
             & amount.map(_positive))
    for key in ("is_st", "delisting_risk", "is_suspended"):
        if key in frame:
            valid &= ~frame[key].astype(str).str.lower().isin({"true", "1", "yes"})
    if "trade_status" in frame:
        valid &= ~frame["trade_status"].astype(str).str.lower().isin({"suspended", "halted", "停牌"})
    return frame.loc[valid].drop_duplicates("code").copy()


def rank_daily_candidates(snapshot, *, count=5, preferred_price=10.0):
    """Apply existing balanced filters/factors, then the user's price preference."""
    if snapshot.attrs.get("stale"):
        raise ValueError("Daily screening refuses a stale fallback snapshot")
    frame = eligible_universe(snapshot)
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
    for _, row in frame.head(max(1, min(int(count), 5))).iterrows():
        reasons = [f"多因子初筛得分 {row['screen_score']:.1f}/100（仅用于候选排序）。",
                   f"初筛成交额 {float(row['amount']) / 1e8:.2f}亿元，满足基础流动性条件。"]
        for key, label in (("pe_ratio", "初筛PE"), ("pb_ratio", "初筛PB"),
                           ("turnover_rate", "初筛换手率"), ("volume_ratio", "初筛量比")):
            try:
                value = float(row[key])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(value):
                reasons.append(f"{label} {value:.2f}" + ("%。" if key == "turnover_rate" else "。"))
        selected[row["code"]] = {"name": str(row["name"]), "rank": len(selected) + 1,
            "snapshot_price": float(row["price"]),
            "screen_score": float(row["screen_score"]), "snapshot_source": snapshot.attrs.get("snapshot_source", ""),
            "preferred_max_price": preferred_price,
            "above_preferred_price": float(row["price"]) > preferred_price, "reasons": reasons}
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
            sources = ["tushare", "sina", "efinance", "akshare_em"] if config.tushare_token else ["sina", "efinance", "akshare_em"]
            snapshot = loader(sources, required_columns=["code", "name", "price", "amount", "pe_ratio", "pb_ratio"],
                              fallback_snapshot_path=None, cache_ttl_seconds=0, market="cn")
            return rank_daily_candidates(snapshot, count=count, preferred_price=config.daily_recommendation_preferred_price)
        result["candidates"] = call_with_timeout(discover, timeout_sec=90, label="daily candidate discovery")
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
