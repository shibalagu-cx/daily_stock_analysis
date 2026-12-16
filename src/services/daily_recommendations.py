"""Bounded candidate discovery reusing the built-in screening factors.

The snapshot score only narrows the universe. Final grades and execution plans
come from the existing, independently validated per-stock analysis pipeline.
"""
from __future__ import annotations

from dataclasses import replace
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor, wait
import re
import unicodedata
from pathlib import Path

import pandas as pd

from src.core.trading_calendar import get_market_now, infer_market_phase, resolve_historical_daily_bar_date
from src.services.screening.filter import apply_hard_filters
from src.services.screening.normalize import normalize_code
from src.services.screening.scorer import compute_screen_scores
from src.services.screening.snapshot import fetch_snapshot_with_fallback, fetch_selection_tushare
from src.services.screening.source_guard import call_with_timeout
from src.services.screening.strategy import load_all_strategies

logger = logging.getLogger(__name__)
_PREFIXES = ("000", "001", "002", "003", "300", "301", "600", "601", "603", "605")


def _positive(value):
    try:
        return math.isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError):
        return False


_DATE_KEYS = ("trade_date", "交易日期", "最新交易日", "日期", "quote_date")


def _live_date(completed):
    now = get_market_now("cn")
    phase = infer_market_phase("cn", current_time=now)
    if phase.name == "UNKNOWN":
        raise ValueError("Cannot establish CN market phase")
    if phase.name in {"INTRADAY", "LUNCH_BREAK", "CLOSING_AUCTION"}:
        return now.strftime("%Y%m%d")
    return completed


def _selection_date():
    now = get_market_now("cn")
    phase = "premarket" if now.hour < 15 else "postmarket"
    day = (resolve_historical_daily_bar_date("cn", now.date(), phase)
           or resolve_historical_daily_bar_date("cn", now.date(), "non_trading"))
    if day is None:
        raise ValueError("Cannot establish completed CN trading session")
    return day.strftime("%Y%m%d")


def previous_session(day):
    return resolve_historical_daily_bar_date("cn", day, "premarket")


def swing_constraints(bars, completed):
    """Use only completed OHLC bars; no invented ATR when history has gaps."""
    rules = {"tick_cny": 0.01, "min_stop_ticks": 2, "min_target_ticks": 3,
             "rule": "Use evidence only. Stop distance >= max(2 ticks, 0.5 ATR20); "
                     "Stop distance <= 8% of entry and <= 2 ATR20 when available. "
                     "Target distance >= max(3 ticks, ATR20) when available. "
                     "Above spot, require breakout before retest. Withhold unsupported levels."}
    if completed is None or not {"date", "high", "low", "close"}.issubset(bars):
        return rules
    dates = pd.to_datetime(bars["date"].astype(str), errors="coerce").dt.date
    if dates.isna().all():
        return rules
    frame = bars.assign(day=dates).loc[dates <= completed].sort_values("day").tail(21)
    if len(frame) < 21 or frame.day.duplicated().any():
        logger.info("ATR20 unavailable expected=%s rows=%s duplicate=%s", completed, len(frame), frame.day.duplicated().any())
        return rules
    latest = frame.day.iloc[-1]
    if latest != completed:
        now = get_market_now("cn")
        if completed != now.date() or now.hour < 15 or latest != previous_session(completed):
            logger.info("ATR20 unavailable stale history latest=%s expected=%s", latest, completed)
            return rules
        logger.info("ATR20 using prior close latest=%s pending=%s", latest, completed)
    prices = frame[["high", "low", "close"]].apply(pd.to_numeric, errors="coerce")
    if not (prices.apply(lambda col: col.map(_positive)).all().all()
            and prices.close.between(prices.low, prices.high).all()):
        return rules
    from src.services.screening.daily import _atr_20_pct
    pct = _atr_20_pct(prices)
    if pct and pct > 0:
        rules.update(atr20=round(float(prices.close.iloc[-1]) * pct / 100, 6),
                     high20=float(prices.high.tail(20).max()), low20=float(prices.low.tail(20).min()),
                     as_of=latest.isoformat())
        logger.info("Swing constraints as_of=%s ATR20=%s", latest, rules["atr20"])
    return rules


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


def _industry(row):
    name = str(row["name"]).strip()
    if name.endswith("银行"):
        return "银行"
    industry = str(row.get("industry", "")).strip()
    return "" if industry.lower() in {"none", "nan", "<na>", "未知", "其他", "-", "--"} else industry


def _trend_priority(history, completed):
    """Rank only complete, same-session close histories. Unknown is neutral."""
    if not {"date", "close"}.issubset(history) or history.attrs.get("stale"):
        return 0
    dates = pd.to_datetime(history["date"].astype(str), errors="coerce").dt.strftime("%Y%m%d")
    bars = history.assign(day=dates).loc[dates <= completed].sort_values("day").tail(20)
    if len(bars) < 20 or bars.day.duplicated().any() or bars.day.iloc[-1] != completed:
        return 0
    close = pd.to_numeric(bars.close, errors="coerce")
    if not close.map(_positive).all():
        return 0
    fast, mid, slow = (close.tail(n).mean() for n in (5, 10, 20))
    if close.iloc[-1] > fast * 1.05 or fast < mid < slow:
        return -1
    if fast > mid > slow and close.iloc[-1] >= mid:
        return 2
    return int(fast > mid and close.iloc[-1] >= slow)


def _rerank(pool, count, completed, loader, seconds):
    priority = {}
    if loader and seconds > 0 and pool:
        executor = ThreadPoolExecutor(max_workers=3)
        try:
            jobs = {executor.submit(loader, code, source="tencent", lookback_days=45, retries=0): code for code in pool}
            done, _ = wait(jobs, timeout=seconds)
            for future in done:
                try:
                    priority[jobs[future]] = _trend_priority(future.result(), completed)
                except Exception as exc:
                    logger.info("Candidate history unavailable stock=%s type=%s", jobs[future], type(exc).__name__)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
    ordered = sorted(pool, key=lambda code: (-priority.get(code, 0), pool[code]["above_preferred_price"],
                                             pool[code]["rank"]))
    logger.info("Candidate trend review pool=%d history_responses=%d bullish=%d",
                len(pool), len(priority), sum(x == 2 for x in priority.values()))
    for rank, code in enumerate(ordered, 1):
        pool[code]["rank"] = rank
    return ({code: pool[code] for code in ordered[:count]},
            {code: pool[code] for code in ordered[count:count + 4]})


def rank_daily_candidates(snapshot, *, count=5, preferred_price=10.0, expected_date=None, reserves=None):
    """Apply existing balanced filters/factors, then the user's price preference."""
    if snapshot.attrs.get("stale"):
        raise ValueError("Daily screening refuses a stale fallback snapshot")
    frame = eligible_universe(snapshot)
    date_key = next((key for key in _DATE_KEYS if key in snapshot), None)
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
    logger.info("Screening universe rows=%d eligible=%d session=%s", len(snapshot), len(frame), expected_date)
    frame = apply_hard_filters(frame, profile.hard_filters)
    logger.info("Screening hard filters passed=%d", len(frame))
    if frame.empty:
        return {}
    frame = compute_screen_scores(frame, profile)
    frame = frame.loc[frame["screen_score"].ge(60)].copy()
    logger.info("Screening score threshold passed=%d", len(frame))
    frame["preferred"] = pd.to_numeric(frame["price"], errors="coerce").le(preferred_price)
    frame = frame.sort_values(["preferred", "screen_score", "code"], ascending=[False, False, True])
    selected = {}
    limit = max(1, min(int(count), 5))
    industries = {}
    for _, row in frame.iterrows():
        if len(selected) >= (20 if reserves is not None else limit):
            break
        industry = _industry(row)
        if industry:
            if industries.get(industry, 0) >= 2:
                continue
            industries[industry] = industries.get(industry, 0) + 1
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
        selected[row["code"]] = {"name": str(row["name"]), "rank": len(selected) + 1, "industry": industry,
            "snapshot_price": float(row["price"]), "trade_date": expected_date,
            "screen_score": float(row["screen_score"]), "snapshot_source": snapshot.attrs.get("snapshot_source", ""),
            "preferred_max_price": preferred_price,
            "above_preferred_price": float(row["price"]) > preferred_price, "reasons": reasons}
    if reserves is not None:
        for code in list(selected)[limit:]:
            reserves[code] = selected.pop(code)
    return selected


def prepare_daily_selection(config, watch_codes, *, snapshot_loader=None, history_loader=None):
    """Caller-side 90-second ceiling; a discovery failure never blocks watchlists."""
    count = max(1, min(int(config.daily_recommendation_count), 5))
    result = {"watch_codes": list(watch_codes), "requested": count,
              "preferred_max_price": config.daily_recommendation_preferred_price,
              "candidates": {}, "unavailable": False}
    try:
        deadline = time.monotonic() + 87
        loader = snapshot_loader or fetch_snapshot_with_fallback
        if history_loader is None and snapshot_loader is None:
            from src.services.screening.daily import fetch_daily_history
            history_loader = fetch_daily_history
        def discover():
            completed = _selection_date()
            live = _live_date(completed)
            sources = (["tushare"] if config.tushare_token else []) + ["efinance", "sina", "akshare_em"]
            required = ["code", "name", "price", "amount", "pe_ratio", "pb_ratio", "total_mv", "change_pct"]
            for source in sources:
                date = completed if source == "tushare" else live
                stage = "fetch"
                try:
                    prior = None
                    if source == "tushare" and snapshot_loader is None:
                        now = get_market_now("cn")
                        if now.hour >= 15 and now.strftime("%Y%m%d") == completed:
                            prior_day = previous_session(now.date())
                            prior = prior_day.strftime("%Y%m%d") if prior_day else None
                        snapshot = fetch_selection_tushare(completed, prior, required)
                        if prior and snapshot.attrs.get("prior_session") == prior:
                            date = prior
                    else:
                        snapshot = loader([source], required_columns=required, fallback_snapshot_path=None,
                                          cache_ttl_seconds=0, market="cn")
                    stage = "date_or_eligibility"
                    provisional = (source == "sina" and not snapshot.attrs.get("trade_date")
                                   and not any(key in snapshot for key in _DATE_KEYS))
                    reserves = {}
                    candidates = rank_daily_candidates(
                        snapshot, count=count, expected_date=None if provisional else date, reserves=reserves,
                        preferred_price=config.daily_recommendation_preferred_price)
                    if provisional and not candidates:
                        logger.warning("Undated Sina shortlist empty, trying dated fallback")
                        continue
                    for item in [*candidates.values(), *reserves.values()]:
                        item["expected_session"] = live
                        if date != live:
                            item["reasons"].insert(0, f"初筛日 {date}")
                        if provisional:
                            item["needs_confirmation"] = True
                            item["reasons"] = ["初筛快照无日期，仅作候选，价格经双源复核"]
                    logger.info("Screening source=%s rows=%s completed=%s expected=%s provisional=%s",
                                source, len(snapshot), completed, live, provisional)
                    return _rerank({**candidates, **reserves}, count, completed,
                                   history_loader, min(18, deadline - time.monotonic()))
                except Exception as exc:
                    reason = str(exc) if str(exc) in {
                        "Daily screening refuses a stale fallback snapshot", "No eligible rows for completed session",
                        "Snapshot date missing or stale", "Daily screening snapshot lacks required columns",
                    } else type(exc).__name__
                    logger.warning("Rejecting screening source=%s session=%s stage=%s reason=%s",
                                   source, date, stage, reason)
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
