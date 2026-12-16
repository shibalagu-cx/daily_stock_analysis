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
from src.services.empty_news import listing_warning
from src.services.daily_recommendations import risky_name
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
        if values.get(key) is None or isinstance(battle.get("sniper_prices"), dict):
            continue
        match = re.search(pattern, text) or re.search(bare, text)
        if match:
            edges = [float(value) for value in match.groups()]
            values[key] = max(edges) if key == "ideal_buy" else min(edges)
    return values


def _risk_veto(result):
    dash = _mapping(getattr(result, "dashboard", None))
    return (dash.get("listing_risk_veto") or risky_name(getattr(result, "name", ""))
            or listing_warning(_mapping(dash.get("intelligence")).get("risk_alerts") or []))


def _trade_text(value):
    """Only complete decision sentences, never a bibliography or a raw URL."""
    text = strip_hidden_markdown_metadata(str(value or ""))
    text = re.sub(r"\[[^]\n]*\]\([^)\n]*\)", "", text)
    text = re.sub(r"^\s*(?:理想买入点|止损位|目标位|持仓者|空仓者)[：:]\s*", "", text)
    sentences = re.split(r"(?<=[。！？])|\n+", text)
    return " ".join(s.strip() for s in sentences if s.strip(" 。！？") and not re.search(
        r"https?://|www\.|[a-z0-9-]+\.(?:com|net|org|cn)\b|新闻|来源|研报|公告|报道|"
        r"检索|舆情|消息面|据悉|据.{0,8}披露|财联社|东方财富|证券之星|今日头条", s, re.I))


def _session_confirmed(result, candidate):
    expected = candidate.get("expected_session")
    if not expected:
        return not candidate.get("needs_confirmation")
    quality = _quality(result)
    day = quality.get("quote_date") or quality.get("session_date")
    if quality.get("status") != "verified" or str(day).replace("-", "") != expected:
        return False
    primary, backup = quality.get("source"), quality.get("backup_source")
    if not primary or not backup or primary == backup:
        return False
    if not candidate.get("needs_confirmation"):
        return True
    price = _number(getattr(result, "current_price", None))
    base = _number(candidate.get("snapshot_price"))
    return bool(price and base and base > 0
                and abs(price - base) <= 0.01 * base + 1e-9)


def candidate_review(result, candidate):
    if not _session_confirmed(result, candidate):
        return "C", "session_or_price_unconfirmed"
    return recommendation_grade(result)


def candidate_qualified(result, candidate):
    return candidate_review(result, candidate)[0] in {"A", "B"}


def recommendation_grade(result):
    """Grades measure evidence/entry readiness, never a probability of returns."""
    dash = _mapping(getattr(result, "dashboard", None))
    if _mapping(_mapping(dash.get("data_perspective")).get("price_sanity")).get("suppressed"):
        return "C", "交易计划存在点位冲突"
    if not getattr(result, "success", True) or _quality(result).get("status") != "verified":
        return "C", "行情或分析尚未通过核验"
    if _mapping(dash.get("report_integrity")).get("status") == "partial":
        return "C", "报告关键字段缺失，暂不推荐"
    points = _plan_prices(result)
    entry, stop, target = (points.get(k) for k in ("ideal_buy", "stop_loss", "take_profit"))
    if any(_number(value) is None for value in (entry, stop, target)) or not 0 < stop < entry < target:
        return "C", "交易计划缺失或点位关系尚待复核"
    if entry - stop > entry * 0.08 + 1e-9:
        return "C", "止损距离超过波段上限"
    ratio = (target - entry) / (entry - stop)
    if ratio < 1.0 and not math.isclose(ratio, 1.0, rel_tol=1e-9):
        return "C", "预期收益与止损空间不匹配"
    if (re.fullmatch(r"[036]\d{5}", str(result.code))
            and target - entry - 0.02 + 1e-9 < entry - stop + 0.02):
        return "C", "买卖各滑点一分后盈亏比不足一"
    action = str(getattr(result, "action", None) or getattr(result, "decision_type", "hold"))
    trend = _mapping(_mapping(dash.get("data_perspective")).get("trend_status"))
    if action in {"sell", "reduce"} or trend.get("is_bullish") is False:
        return "C", "趋势或操作结论不支持入选"
    if dash.get("risk_search_complete") is False:
        return "C", "风险检索未完成，暂不入选"
    if _risk_veto(result):
        return "C", "存在上市或交易状态风险，暂不推荐"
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
    risk = _risk_veto(result)
    numeric = _plan_prices(result)
    entry, stop, target = (numeric.get(k) for k in ("ideal_buy", "stop_loss", "take_profit"))
    valid = all(_number(v) is not None for v in (entry, stop, target)) and 0 < stop < entry < target
    exit_only = (getattr(result, "action", None) in {"sell", "reduce"} and entry is None
                 and _number(stop) is not None and _number(target) is not None and 0 < stop < target)
    plan_usable = verified and (valid or exit_only) and not sanity.get("suppressed") and not partial and not risk
    name, code = _text(getattr(result, "name", None)), _text(result.code)
    name = re.sub(r"([\\*_`\[\]])", r"\\\1", name)
    action = _trade_text(getattr(result, "operation_advice", "")) if plan_usable else "观望"
    if action not in {"买入", "加仓", "持有", "观望", "卖出", "减仓", "强烈买入", "强烈卖出"}:
        action = "观望"
    grade = recommendation_grade(result)[0] if recommendation else None
    if grade == "B":
        action = "条件观察"
    lines = [f"### ⚪ **{action}** | {name}({code})"]
    price = _number(getattr(result, "current_price", None))
    header = [f"推荐等级：{grade}"] if grade else []
    if verified and price is not None and price > 0:
        header.append(f"参考价 {price:.2f}元")
    if plan_usable and valid and getattr(result, "action", None) not in {"sell", "reduce"}:
        header.append(f"保守计划盈亏比：{(target-entry)/(entry-stop):.2f}（未扣费）")
        if re.fullmatch(r"[036]\d{5}", code):
            stressed = max(0, target - entry - 0.02) / (entry - stop + 0.02)
            header.append(f"买卖各滑点1分后 {stressed:.2f}")
    if header:
        lines.append("｜".join(header))
    if plan_usable:
        conclusion = _trade_text(core.get("one_sentence"))
        if conclusion:
            lines.append("📌 " + conclusion)
        points = _mapping(battle.get("sniper_points"))
        for key, label, value in (("ideal_buy", "🎯 买入", entry), ("stop_loss", "🛑 止损", stop),
                                  ("take_profit", "🏁 止盈", target)):
            if key == "ideal_buy" and (exit_only or getattr(result, "action", None) in {"sell", "reduce"}):
                continue
            condition = _trade_text(points.get(key))
            if isinstance(battle.get("sniper_prices"), dict) and not re.search(r"\d\s*元", condition):
                condition = f"{value:g}元 " + condition
            if key == "ideal_buy" and price and entry > price and "回踩" in condition and "突破" not in condition:
                condition = "先站上该价，再等回踩确认。" + condition
            lines.append(f"{label}｜{condition or f'{value:g}元（条件待核）'}")
        position = _mapping(core.get("position_advice"))
        exit_rule = _trade_text(position.get("has_position")) or _trade_text(
            _mapping(battle.get("position_strategy")).get("risk_control"))
        if exit_rule and exit_rule not in (conclusion, _trade_text(points.get("stop_loss"))):
            lines.append("持仓｜" + exit_rule)
    elif (verified and not risk and not partial and not sanity.get("suppressed")
          and any(v is None for v in (entry, stop, target))
          and not (entry and stop and stop >= entry) and not (entry and target and target <= entry)
          and not (stop and target and stop >= target)):
        conclusion = _trade_text(core.get("one_sentence"))
        if conclusion:
            lines.append("📌 " + conclusion)
        if entry:
            lines.append(f"🎯 观察价｜{entry:g}元（条件未齐，暂不执行）")
        if stop:
            lines.append(f"🛑 条件止损｜{stop:g}元（仅供原计划复核）")
        if entry and target:
            lines.append(f"🏁 目标参考｜{target:g}元（计划未成立）")
        missing = [name for name, value in (("买入价", entry), ("止损位", stop), ("止盈位", target)) if value is None]
        lines.append("⚠️ 尚未确认" + "、".join(missing) + "，不计算盈亏比。")
        if not entry:
            lines.append("空仓｜等待趋势和入场条件确认。")
        elif stop is None:
            lines.append("空仓｜缺少有效防守位，观察价不作为买入指令。")
        holding = _trade_text(_mapping(core.get("position_advice")).get("has_position"))
        if holding and holding != conclusion and not re.search(r"加仓买入|立即买入|\d+成|\d+%", holding):
            lines.append("持仓观察｜" + holding)
    else:
        reason = ("上市或交易状态风险待核" if risk else "报告关键字段缺失" if partial else
                  "重要行情未通过核验" if not verified else "点位冲突，交易计划待复核" if sanity.get("suppressed")
                  else "交易计划不完整或点位冲突")
        if sanity.get("suppressed") and not sanity.get("inverted") and verified and not risk and not partial:
            reason = ("止损距离过宽，超出波段风险上限" if "stop_too_wide" in sanity.get("warnings", [])
                      else "止损或止盈空间过窄，未通过波段复核")
        lines.append(f"⚠️ {reason}，暂不提供交易价位。")
    if recommendation:
        reasons = [_trade_text(r).rstrip("。") for r in recommendation.get("reasons", [])]
        perspective = _mapping(dash.get("data_perspective"))
        reasons.extend([_trade_text(_mapping(perspective.get(key)).get(field)).rstrip("。")
                        for key, field in (("trend_status", "ma_alignment"), ("volume_analysis", "volume_status"))])
        if recommendation.get("industry"):
            reasons.insert(0, _trade_text(recommendation["industry"]))
        lines.append("入选依据｜" + " · ".join(dict.fromkeys(filter(None, reasons))))
        supplementary = _mapping(quality.get("supplementary_fields"))
        activity = []
        for key, label in (("volume_ratio", "量比"), ("turnover_rate", "换手率")):
            field = _mapping(supplementary.get(key))
            value = _number(field.get("value"))
            if value is not None and field.get("quote_date") and field["quote_date"] == quality.get("quote_date"):
                activity.append(f"{label}{value:.2f}" + ("%" if key == "turnover_rate" else ""))
        if activity:
            lines.append("量价参考｜" + " · ".join(activity))
        if grade == "B":
            lines.append("触发条件｜等待价格企稳和量能确认，止损位失守则计划失效。")
        preferred = recommendation.get("preferred_max_price", 10)
        latest_price = price if price is not None else _number(recommendation.get("snapshot_price"))
        if latest_price is not None and latest_price > preferred:
            lines.append(f"价格高于{preferred:g}元优先区间。")
        financial = _financial(result)
        facts = []
        for key, label in (("net_profit_deducted", "扣非净利"), ("operating_cash_flow", "经营现金流")):
            value = _number(financial.get(key))
            if value is not None:
                amount = f"{value/1e8:.2f}亿元" if abs(value) >= 1e8 else f"{value/1e4:.2f}万元"
                facts.append(label + amount)
        if facts:
            basis = "累计" if financial.get("period_basis") == "year_to_date" else ""
            lines.append(f"{financial.get('report_date') or '报告期待核'}{basis}｜" + " · ".join(facts))
        warnings = []
        cash = _number(financial.get("operating_cash_flow"))
        if cash is not None and cash < 0:
            warnings.append("经营现金净流出，需核对回款与营运资金变化")
        flow = _mapping(_mapping(getattr(result, "fundamental_context", None)).get("capital_flow"))
        flow_data = _mapping(_mapping(flow.get("data")).get("stock_flow"))
        net = _number(flow_data.get("main_net_inflow"))
        if net is None or not flow_data.get("trade_date") or flow_data["trade_date"] != quality.get("quote_date"):
            warnings.append("资金方向未确认")
        else:
            lines.append(f"资金参考｜大单及特大单净额 {net/1e4:+.2f}万元（单源）")
        if dash.get("pending_regulatory_sources"):
            warnings.append("监管线索待核实")
        if _mapping(dash.get("intelligence")).get("positive_catalysts") and dash.get("news_sources"):
            lines.append("催化判断｜有潜在线索，仍需量价确认。")
        if warnings:
            lines.append("风险｜" + "；".join(warnings) + "。")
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
        lines.append(f"行情 {date} {stamp}")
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
    lines = [f"## 🎯 {day} 自选股交易计划 · 1—2周", ""]
    failed = [item for r in results for item in (_mapping(r.dashboard).get("batch_failures") or [])
              if isinstance(item, dict)]
    failures = format_analysis_failures([], "zh", failures=[item for item in failed
                                        if item.get("code") in watch_codes or item.get("code") not in candidates])
    if failures:
        lines.extend([failures, ""])
    unavailable = selection.get("unavailable") or (bool(candidates) and not any(
        r.code in candidates and _session_confirmed(r, candidates[r.code]) for r in results))
    qualified = [r for r in results if not unavailable and candidates.get(r.code)
                 and candidate_qualified(r, candidates[r.code])]
    qualified.sort(key=lambda r: (recommendation_grade(r)[0], candidates[r.code].get("rank", 0)))
    selected = qualified[:max(1, min(5, selection.get("requested", 5)))]
    selected_codes = {r.code for r in selected}
    for result in results:
        candidate = candidates.get(result.code)
        if result.code in watch_codes:
            lines.extend([_card(result, recommendation=candidate if result.code in selected_codes else None), "\n---\n"])
    if not any(r.code in watch_codes for r in results):
        lines.append("本次没有已完成的自选股研判。")
    if unavailable:
        reason = "全市场筛选数据暂不可用" if selection.get("unavailable") else "候选行情未通过交易日及价格复核"
        lines.extend(["## 🔎 每日荐股｜本轮未完成", reason + "，自选股独立分析。"])
    elif selection:
        preferred = selection.get("preferred_max_price", 10)
        lines.extend([f"## 🔎 每日荐股｜通过复核 {len(selected)}/{selection.get('requested', 5)} 只", "",
                      f"{preferred:g}元内优先 · 1—2周",
                      "A：条件较完整；B：等待触发。等级不是收益概率。"])
        overlap = sum(result.code in watch_codes for result in selected)
        if overlap:
            lines.append(f"其中{overlap}只自选股同时入选，等级与依据已在各自交易卡展示。")
        if not selected:
            lines.append("本轮没有通过完整复核的推荐，不凑数。")
        for result in selected:
            if result.code in watch_codes:
                continue
            lines.extend([_card(result, recommendation=candidates[result.code]), "\n---\n"])
    if candidates:
        finished = {r.code for r in results if r.code in candidates and getattr(r, "success", True)}
        incomplete = len(set(candidates) - finished)
        timeouts = {x.get("code") for x in failed if x.get("reason") == "timeout"} & (set(candidates) - finished)
        detail = f"（含超时{len(timeouts)}只）" if timeouts else ""
        lines.append(f"候选复核｜完成{len(finished)}只，未通过{len(finished - selected_codes)}只，未完成{incomplete}只{detail}。")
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
        brief = next((line for line in text.splitlines() if re.fullmatch(
            r"已核验指数行情 [0-9-]{10}(?:｜(?:上证指数|深证成指|创业板指) [+-]\d+\.\d{2}%){1,3}", line)), "")
        if brief:
            return f"📈 {brief}。市场统计不完整，暂不评分或建议仓位。"
        return f"📈 {heading}\n指数或市场宽度数据不完整，本次仅保留中性观察；不据此给出市场评分和仓位建议。"
    overview = re.split(r"一、盘面总览|一[、.]\s*市场[^\n]*", text, maxsplit=1)[-1]
    overview = re.split(r"\n(?:二、|## )", overview, maxsplit=1)[0]
    overview = "\n".join(line for line in overview.splitlines() if not line.strip().startswith(("参考交易日", "|", "-")))
    sentences = re.split(r"(?<=[。！？])\s*", _trade_text(overview))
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
