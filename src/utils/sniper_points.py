# -*- coding: utf-8 -*-
"""Helpers for parsing report sniper-point price values."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Dict, Optional


SNIPER_KEYS = ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")


_WITHHELD = re.compile(
    r"(?:暂不|不|未|无法|不宜|没有|暂无|暂缺|尚无)(?:能|明确|有效|可用|具体|固定|预设|设置|设定|设|提供|给出|确定|确认|制定|给|报|给定|建议|指定|计算|估算|定|推荐|合理|合适|的)*"
    r"(?:目标价?|止盈(?:价|位)?|止损(?:价|位)?|买入(?:价|点)|入场价)|"
    r"^(?:目标价?|止盈位?|止损位?|买入点)?[：:\s]*(?:暂无|未定|待定|不适用|N/A|none|null|no target)\b", re.I)
_YUAN = re.compile(r"(?<![A-Za-z\d.+-])(\d+(?:\.\d+)?)\s*元")


def plan_values(raw, battle):
    """Prefer typed prices. A veto or disagreement cannot be repaired by mining prose."""
    typed = battle.get("sniper_prices") if isinstance(battle, Mapping) else None
    if not isinstance(typed, Mapping):
        return {key: None if isinstance(value, str) and _WITHHELD.search(value) else value
                for key, value in raw.items()}
    values = {}
    for key in SNIPER_KEYS:
        price = typed.get(key)
        description = str(raw.get(key) or "")
        match = _YUAN.search(description)
        if (type(price) not in (int, float) or price <= 0 or price > 1e308 or not math.isfinite(price)
                or _WITHHELD.search(description)
                or (match and not math.isclose(float(match[1]), price, abs_tol=1e-8))):
            price = None
        values[key] = price
    return values


def parse_sniper_value(value: Any) -> Optional[float]:
    """Parse a sniper point value from report text into a positive price."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            parsed = float(value)
        except OverflowError:
            return None
        return parsed if math.isfinite(parsed) and parsed > 0 else None

    text = re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", str(value)).strip()
    if not text or text in {"-", "—", "N/A"}:
        return None

    try:
        parsed = float(text)
        return parsed if math.isfinite(parsed) and parsed > 0 else None
    except ValueError:
        pass

    if _WITHHELD.search(text):
        return None
    # A colon often follows the actual price. Never interpret T+1, ATR20 or a
    # percentage in the trigger as another monetary amount.
    direct = _YUAN.search(text)
    if direct:
        amount = float(direct[1])
        return amount if math.isfinite(amount) and amount > 0 else None
    text = re.sub(r"(?:T\s*[+-]\s*\d+|(?:ATR|MA|EMA)\s*\d+|\d+(?:\.\d+)?\s*[%％])", "", text, flags=re.I)
    colon_pos = max(text.rfind("："), text.rfind(":"))
    yuan_pos = text.find("元", colon_pos + 1 if colon_pos != -1 else 0)
    if yuan_pos != -1:
        segment_start = colon_pos + 1 if colon_pos != -1 else 0
        segment = text[segment_start:yuan_pos]
        valid_numbers = []
        for match in re.finditer(r"-?\d+(?:\.\d+)?", segment):
            start_idx = match.start()
            if start_idx >= 2 and segment[start_idx - 2:start_idx].upper() == "MA":
                continue
            valid_numbers.append(match.group())
        if valid_numbers:
            try:
                parsed = abs(float(valid_numbers[-1]))
                return parsed if math.isfinite(parsed) and parsed > 0 else None
            except ValueError:
                pass

    paren_pos = len(text)
    for paren_char in ("(", "（"):
        pos = text.find(paren_char)
        if pos != -1:
            paren_pos = min(paren_pos, pos)
    search_text = text[:paren_pos].strip() or text

    valid_numbers = []
    for match in re.finditer(r"\d+(?:\.\d+)?", search_text):
        start_idx = match.start()
        if start_idx >= 2 and search_text[start_idx - 2:start_idx].upper() == "MA":
            continue
        valid_numbers.append(match.group())
    if valid_numbers:
        try:
            parsed = float(valid_numbers[-1])
            return parsed if math.isfinite(parsed) and parsed > 0 else None
        except ValueError:
            pass
    return None


def extract_sniper_points(result: Any) -> Dict[str, Optional[float]]:
    """Extract normalized sniper-point prices from a completed analysis result."""

    dashboard = getattr(result, "dashboard", None)
    perspective = dashboard.get("data_perspective") if isinstance(dashboard, Mapping) else None
    sanity = perspective.get("price_sanity") if isinstance(perspective, Mapping) else None
    if isinstance(sanity, Mapping) and sanity.get("suppressed"):
        return {key: None for key in SNIPER_KEYS}

    raw_points: Mapping[str, Any] = {}

    if hasattr(result, "get_sniper_points"):
        candidate = result.get_sniper_points() or {}
        if isinstance(candidate, Mapping):
            raw_points = candidate

    if not _has_any_sniper_value(raw_points):
        dashboard = getattr(result, "dashboard", None)
        if isinstance(dashboard, Mapping):
            raw_points = find_sniper_points(dashboard) or raw_points

    if not _has_any_sniper_value(raw_points):
        raw_response = getattr(result, "raw_response", None)
        if isinstance(raw_response, Mapping):
            raw_points = find_sniper_points(raw_response) or raw_points

    battle = dashboard.get("battle_plan") if isinstance(dashboard, Mapping) else None
    values = plan_values(raw_points, battle)
    return {key: parse_sniper_value(values.get(key)) for key in SNIPER_KEYS}


def _has_any_sniper_value(points: Mapping[str, Any]) -> bool:
    return any(points.get(key) not in (None, "") for key in SNIPER_KEYS)


def find_sniper_points(data: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    if not isinstance(data, Mapping):
        return None

    if any(key in data for key in SNIPER_KEYS):
        return data

    sniper_points = data.get("sniper_points")
    if isinstance(sniper_points, Mapping) and sniper_points:
        return sniper_points

    battle_plan = data.get("battle_plan")
    if isinstance(battle_plan, Mapping):
        sniper_points = battle_plan.get("sniper_points")
        if isinstance(sniper_points, Mapping) and sniper_points:
            return sniper_points

    inner_dashboard = data.get("dashboard")
    if isinstance(inner_dashboard, Mapping):
        found = find_sniper_points(inner_dashboard)
        if found:
            return found

    return None
