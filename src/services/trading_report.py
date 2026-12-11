"""Compact execution plans for the opt-in daily trading workflow.

News, financial provenance and provider diagnostics remain on AnalysisResult;
this module only changes its public presentation, never its evidence or action.
"""
from __future__ import annotations

import math
import re
from datetime import datetime

from src.core.trading_calendar import get_market_now
from src.formatters import format_analysis_failures, strip_hidden_markdown_metadata
from src.utils.sniper_points import extract_sniper_points


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return " ".join(str(value or "").split())


def _number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError):
        return None


def _quality(result):
    dashboard = _mapping(getattr(result, "dashboard", None))
    return _mapping(dashboard.get("quote_validation"))


def _financial(result):
    earnings = _mapping(_mapping(getattr(result, "fundamental_context", None)).get("earnings"))
    return _mapping(_mapping(earnings.get("data", earnings)).get("financial_report"))


def _plan_prices(result):
    """Use the least favourable edges of explicit CNY price ranges."""
    values = extract_sniper_points(result)
    dashboard = _mapping(getattr(result, "dashboard", None))
    if _mapping(_mapping(dashboard.get("data_perspective")).get("price_sanity")).get("suppressed"):
        return values
    battle = _mapping(dashboard.get("battle_plan"))
    raw = _mapping(battle.get("sniper_points"))
    pattern = r"(?<![A-Za-z\d])([0-9]+(?:\.[0-9]+)?)\s*(?:元)?\s*[-—–~～至]\s*([0-9]+(?:\.[0-9]+)?)\s*元"
    bare = r"^\s*([0-9]+(?:\.[0-9]+)?)\s*[-—–~～至]\s*([0-9]+(?:\.[0-9]+)?)\s*$"
    for key in ("ideal_buy", "stop_loss", "take_profit"):
        text = str(raw.get(key) or "")
        match = re.search(pattern, text) or re.search(bare, text)
        if match:
            edges = [float(value) for value in match.groups()]
            values[key] = max(edges) if key == "ideal_buy" else min(edges)
    return values


def recommendation_grade(result):
    """Grades measure evidence/entry readiness, never a probability of returns."""
    dash = _mapping(getattr(result, "dashboard", None))
    if not getattr(result, "success", True) or _quality(result).get("status") != "verified":
        return "C", "行情或分析尚未通过核验"
    if _mapping(dash.get("report_integrity")).get("status") == "partial":
        return "C", "报告关键字段缺失，暂不推荐"
    points = _plan_prices(result)
    entry, stop, target = (points.get(k) for k in ("ideal_buy", "stop_loss", "take_profit"))
    if any(_number(value) is None for value in (entry, stop, target)) or not 0 < stop < entry < target:
        return "C", "交易计划缺失或点位关系尚待复核"
    ratio = (target - entry) / (entry - stop)
    if ratio < 1.0 and not math.isclose(ratio, 1.0, rel_tol=1e-9):
        return "C", "预期收益与止损空间不匹配"
    action = str(getattr(result, "action", None) or getattr(result, "decision_type", "hold"))
    trend = _mapping(_mapping(dash.get("data_perspective")).get("trend_status"))
    if action in {"sell", "reduce"} or trend.get("is_bullish") is False:
        return "C", "趋势或操作结论不支持入选"
    alerts = _mapping(dash.get("intelligence")).get("risk_alerts") or []
    if any(re.search(r"退市风险|终止上市|风险警示", str(alert))
           and not re.search(r"未发现|未见|不存在|无退市", str(alert)) for alert in alerts):
        return "C", "存在退市或风险警示线索，暂不推荐"
    financial = _financial(result)
    financial_complete = all(_number(financial.get(key)) is not None for key in (
        "revenue", "net_profit_parent", "net_profit_deducted", "operating_cash_flow"))
    if (financial_complete and trend.get("is_bullish") is True and action in {"buy", "add"}
            and (ratio >= 1.5 or math.isclose(ratio, 1.5, rel_tol=1e-9))
            and (_number(getattr(result, "sentiment_score", None)) or 0) >= 70):
        return "A", "交易条件较完整，按计划触发后评估"
    return "B", "列入条件观察，等待买入触发条件成立"


def _card(result, *, recommendation=None):
    dash = _mapping(getattr(result, "dashboard", None))
    core = _mapping(dash.get("core_conclusion"))
    battle = _mapping(dash.get("battle_plan"))
    quality = _quality(result)
    sanity = _mapping(_mapping(dash.get("data_perspective")).get("price_sanity"))
    verified = quality.get("status") == "verified"
    partial = _mapping(dash.get("report_integrity")).get("status") == "partial"
    plan_usable = verified and not sanity.get("suppressed") and not partial
    name, code = _text(getattr(result, "name", None)), _text(result.code)
    name = re.sub(r"([\\*_`\[\]])", r"\\\1", name)
    action = _text(getattr(result, "operation_advice", "观望")) if plan_usable else "观望"
    if recommendation and recommendation_grade(result)[0] == "B":
        action = "条件观察"
    lines = [f"### ⚪ **{action}** | {name}({code})", ""]
    if recommendation:
        grade, explanation = recommendation_grade(result)
        lines.append(f"推荐等级：{grade}｜{explanation}。")
    conclusion = core.get("one_sentence") or getattr(result, "analysis_summary", "")
    if conclusion and plan_usable:
        lines.append("📌 " + _text(conclusion))
    price = _number(getattr(result, "current_price", None))
    if verified and price is not None and price > 0:
        lines.append(f"参考价：{price:.2f}元")
    if plan_usable:
        points = _mapping(battle.get("sniper_points"))
        for key, label in (("ideal_buy", "🎯 买入条件/区间"), ("secondary_buy", "备选入场"),
                           ("stop_loss", "🛑 止损/退出条件"), ("take_profit", "🎊 止盈/目标位")):
            if points.get(key) not in (None, ""):
                lines.append(f"{label}：{_text(points[key])}")
        numeric = _plan_prices(result)
        entry, stop, target = (numeric.get(k) for k in ("ideal_buy", "stop_loss", "take_profit"))
        if all(value is not None for value in (entry, stop, target)) and 0 < stop < entry < target:
            lines.append(f"保守计划盈亏比：{(target-entry)/(entry-stop):.2f}；目标位为观察条件。")
        position = _mapping(core.get("position_advice"))
        for key, label in (("no_position", "空仓"), ("has_position", "持仓")):
            if position.get(key):
                lines.append(f"{label}：{_text(position[key])}")
    else:
        reason = "报告关键字段缺失" if partial else "点位冲突，交易计划待复核" if sanity.get("suppressed") else "重要行情未通过核验"
        lines.append(f"⚠️ {reason}，本次暂不给出具体交易价位。")
    if recommendation:
        lines.extend(["", "入选依据："])
        for reason in recommendation.get("reasons", []):
            lines.append("- " + _text(reason))
        # The model's synthesis is retained; raw headlines/links are not sent.
        thesis = getattr(result, "buy_reason", "")
        if thesis and thesis != conclusion:
            lines.append("- 综合研判：" + _text(thesis))
        perspective = _mapping(dash.get("data_perspective"))
        trend = _mapping(perspective.get("trend_status"))
        if trend.get("ma_alignment"):
            lines.append("- 趋势确认：" + _text(trend["ma_alignment"]))
        volume = _mapping(perspective.get("volume_analysis"))
        if volume.get("volume_status"):
            lines.append("- 量价条件：" + _text(volume["volume_status"]))
        preferred = recommendation.get("preferred_max_price", 10)
        latest_price = price if price is not None else _number(recommendation.get("snapshot_price"))
        if latest_price is not None and latest_price > preferred:
            lines.append(f"- 价格高于{preferred:g}元优先区间；入选依据见综合条件，入场仍须按最新价格与触发条件复核。")
        financial = _financial(result)
        facts = []
        for key, label in (("revenue", "营收"), ("net_profit_parent", "归母净利"),
                           ("net_profit_deducted", "扣非净利"), ("operating_cash_flow", "经营现金流")):
            number = _number(financial.get(key))
            if number is not None:
                facts.append(f"{label}{number / 1e8:.2f}亿元")
        if facts:
            basis = "年初累计" if financial.get("period_basis") == "year_to_date" else "口径见财报"
            lines.append(f"- 盈利与现金流（{financial.get('report_date', '报告期待核实')}，{basis}）：" + "；".join(facts) + "。")
        else:
            lines.append("- 财务资料不足，等级限于条件观察，不能据此认定低估。")
    # Keep actionable invalidation conditions, without a news bulletin.
    invalidators = _mapping(battle.get("position_strategy")).get("risk_control")
    if plan_usable and invalidators:
        lines.append("失效条件：" + _text(invalidators))
    date = quality.get("quote_date") or quality.get("session_date")
    if date:
        stamp = quality.get("provider_timestamp")
        try:
            moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                raise ValueError("Provider timestamp timezone is unavailable")
            stamp = moment.astimezone(get_market_now("cn").tzinfo).strftime("%H:%M")
        except (ValueError, TypeError):
            stamp = "完整日线" if quality.get("snapshot_kind") == "daily_close" else "时点未提供"
        lines.append(f"行情截至：{date} {stamp}｜研判周期：1—2周")
    return "\n".join(lines)


def render_trading_report(results, *, report_date=None, selection=None):
    """Render one card per stock, separating watchlist and fresh selections."""
    results = list(results or [])
    if selection is None:
        selection = next((_mapping(r.dashboard).get("trading_selection") for r in results
                          if _mapping(r.dashboard).get("trading_selection")), None)
    selection = _mapping(selection)
    candidates = _mapping(selection.get("candidates"))
    watch_codes = set(selection.get("watch_codes", [r.code for r in results]))
    day = report_date or get_market_now("cn").strftime("%Y-%m-%d")
    lines = [f"## 🎯 {day} 自选股交易计划", "", "研判周期：1—2周；按触发条件执行。"]
    failures = format_analysis_failures(results, "zh")
    if failures:
        lines.extend([failures, ""])
    selected = []
    for result in results:
        candidate = candidates.get(result.code)
        if candidate and recommendation_grade(result)[0] in {"A", "B"}:
            selected.append(result)
        if result.code in watch_codes:
            lines.extend([_card(result, recommendation=candidate if result in selected else None), "\n---\n"])
    if not any(r.code in watch_codes for r in results):
        lines.append("本次没有已完成的自选股研判。")
    if selection:
        preferred = selection.get("preferred_max_price", 10)
        lines.extend([f"## 🔎 每日荐股｜通过复核 {len(selected)}/{selection.get('requested', 5)} 只", "",
                      f"范围：沪深主板＋创业板；排除科创板、ST、退市风险及停牌。{preferred:g}元内优先。",
                      "A：条件较完整；B：等待触发。等级不是收益概率。"])
        overlap = sum(result.code in watch_codes for result in selected)
        if overlap:
            lines.append(f"其中{overlap}只自选股同时入选，等级与依据已在各自交易卡展示。")
        if not selected:
            lines.append("本轮没有通过完整复核的推荐，不凑数。")
        for result in selected:
            if result.code in watch_codes:
                continue
            else:
                lines.extend([_card(result, recommendation=candidates[result.code]), "\n---\n"])
        if selection.get("unavailable"):
            lines.append("全市场筛选数据暂不可用；自选股分析独立完成。")
    lines.append(f"生成时间：{get_market_now('cn'):%Y-%m-%d %H:%M CST}")
    return "\n".join(lines)


def compact_market_report(content):
    """Shorten market pushes only; saved reports and model context stay intact."""
    if not isinstance(content, str) or not re.search(r"一、盘面总览|一[、.]\s*市场", content):
        return content
    if re.search(r"^### [⚪🟢🟡🔴🟠🔵]", content, re.M):
        return content
    text = strip_hidden_markdown_metadata(content)
    heading = next((line.lstrip("# ") for line in text.splitlines() if line.strip()), "大盘简报")
    if re.search(r"数据未验证|暂不提供市场评分|重要市场行情尚未|关键市场宽度.*不完整", text):
        return f"📈 {heading}\n指数或市场宽度数据不完整，本次仅保留中性观察；不据此给出市场评分和仓位建议。"
    overview = re.split(r"一、盘面总览", text, maxsplit=1)[-1]
    overview = re.split(r"\n(?:二、|## )", overview, maxsplit=1)[0]
    sentences = re.split(r"(?<=[。！？])\s*", re.sub(r"\n+", " ", overview).strip())
    chosen, size = [], 0
    for sentence in sentences:
        if not sentence or sentence.startswith(("|", "-", "参考交易日")):
            continue
        if size + len(sentence) > 220:
            break
        chosen.append(sentence)
        size += len(sentence)
        if len(chosen) == 3:
            break
    return "📈 " + heading + "\n" + ("".join(chosen) or "本次大盘信息不足，等待行情确认。")
