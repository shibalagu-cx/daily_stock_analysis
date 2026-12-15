# -*- coding: utf-8 -*-
"""新闻检索未执行或零命中时的报告披露文案。

单一事实来源：字符串拼接渲染器（src/notification.py）与模板渲染链路
（src/services/report_renderer.py + templates/*.j2）共用本模块，避免
同一份分析结果在部分渠道披露、在另一些渠道沉默。

披露断言的是「本次结论有没有用到新闻面证据」，因此第一依据是分析实际收到的消息面
证据（news_context）是否非空，而不是搜索命中了几条。news_context 可能来自实时检索、
社交情绪或本地已落库的资讯池，后两者同样进入模型输入却不产生搜索命中；只看计数会把
这类分析误报成「未纳入新闻面证据」（review OR-COR-2e4b9d61）。

news_result_count 因此退居第二位，只用来解释「确实没有证据」时的原因：
    None  未执行检索（未配置搜索渠道）
    0     执行了检索但零命中（限流、全部失败等）
    > 0   实时检索有命中（此时证据必然存在）
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Optional, Tuple

from src.report_language import SUPPORTED_REPORT_LANGUAGES


def listing_warning(text):
    """Keep negation local to a clause. Never discard an unrelated positive risk signal."""
    for clause in re.split(r"[，,。；;！？\n]|但是?|然而|不过|却", str(text)):
        for hit in re.finditer(r"退市风险|终止上市|风险警示|暂停上市|停牌|delisting risk|trading halt", clause, re.I):
            if not re.search(r"(?:未发现|未见|未检索到|不存在|没有|未被|无|已撤销|已解除|no )"
                             r"(?:任何|相关|公司|被实施|实施|新增|的|重大|近期|退市)*\s*$", clause[:hit.start()], re.I):
                return True
    return False


def guard_news_claims(result, *, max_age_days=3, now=None):
    """Keep dated company events distinct from background and search limitations.

    Apply before persistence in both classic and Agent pipelines. Raw responses
    and the caller's original dashboard remain available for internal inspection.
    """
    from copy import deepcopy
    from datetime import datetime, timedelta
    from urllib.parse import urlparse
    from src.search_service import SearchService
    from src.core.trading_calendar import get_market_for_stock, get_market_now

    dashboard = getattr(result, "dashboard", None)
    if not isinstance(dashboard, dict) or "news_sources" not in dashboard:
        return
    dashboard = deepcopy(dashboard)
    result.dashboard = dashboard
    intel = dashboard.get("intelligence")
    if not isinstance(intel, dict):
        intel = {}
    if listing_warning(intel.get("risk_alerts", [])):
        dashboard["listing_risk_veto"] = True
    now = now or get_market_now(get_market_for_stock(getattr(result, "code", "")))
    english = getattr(result, "report_language", "zh") == "en"
    sources = []
    pending_regulatory = []
    confirmed_regulatory_terms = set()
    regulatory = re.compile(r"警示函|问询函|监管措施|行政处罚|处罚|立案|退市|造假|regulatory warning|regulatory inquiry|penalty|investigation", re.I)
    for source in dashboard.get("news_sources") or []:
        if not isinstance(source, dict):
            continue
        surface = " ".join(str(source.get(k) or "") for k in ("title", "snippet"))
        identity = any(str(v).casefold() in surface.casefold() for v in (getattr(result, "code", ""), getattr(result, "name", "")) if v)
        if not identity and source.get("relevance_category") != "direct_company_news":
            continue
        try:
            day = datetime.fromisoformat(str(source.get("published_date")).replace("Z", "+00:00")).date()
        except ValueError:
            day = None
        recent = day is not None and now.date() - timedelta(days=max(1, int(max_age_days))) <= day <= now.date()
        dimension_ok = source.get("dimension") in {"latest_news", "announcements", "risk_check"}
        if recent and dimension_ok and listing_warning(surface):
            dashboard["listing_risk_veto"] = True
        terms = {term.casefold() for term in regulatory.findall(surface)}
        try:
            host = (urlparse(str(source.get("url") or "")).hostname or "").lower()
        except ValueError:
            host = ""
        official = any(host == allowed or host.endswith("." + allowed) for allowed in SearchService._OFFICIAL_SOURCE_HOSTS)
        if terms and not (official and recent and dimension_ok):
            pending_regulatory.append(dict(source))
            continue
        if not recent or not dimension_ok:
            continue
        if official:
            confirmed_regulatory_terms.update(terms)
        sources.append((day.isoformat(), surface.lower()))
    event_terms = {
        "positive_catalysts": ("回购", "中标", "签约", "合同", "获批", "订单", "分红", "增持", "预增", "扭亏", "良率", "量产", "投产", "专利", "buyback", "repurchase", "contract", "approval", "dividend", "yield", "order", "patent", "guidance"),
        "risk_alerts": ("减持", "处罚", "立案", "诉讼", "预亏", "亏损", "解禁", "违约", "penalty", "lawsuit", "loss", "investigation", "share sale", "unlock", "default"),
    }
    absence = re.compile(r"未检索到|检索未(?:命中|发现)|搜索.{0,5}未发现|未发现.{0,20}(?:减持|处罚|业绩变脸)|未提供.{0,12}(?:公告|重大利空)")
    non_event = re.compile(r"主营业务|业务介绍|并非.{0,12}(?:新合同|催化)|未提供.{0,24}(?:订单|直接受益)|business profile|not (?:a |an )?(?:new )?catalyst", re.I)
    technical = re.compile(r"技术风险|均线|MA\d|支撑|破位|市盈率|估值口径|technical|moving average|valuation", re.I)
    removed = 0
    for field, terms in event_terms.items():
        kept = []
        items = intel.get(field) or []
        items = items if isinstance(items, list) else [items]
        for item in items:
            text = str(item)
            if field == "positive_catalysts" and non_event.search(text):
                removed += 1
                continue
            if field == "risk_alerts" and not listing_warning(text) and (absence.search(text) or re.search(r"(?:no|without) (?:verified |recent )?(?:news|evidence).{0,20}(?:found|identified)|search.{0,20}did not find", text, re.I)):
                removed += 1
                continue
            if (field == "risk_alerts" and technical.search(text)
                    and not regulatory.search(text)
                    and not re.search(r"减持|处罚|立案|诉讼|解禁|违约|penalty|lawsuit|investigation", text, re.I)):
                kept.append(text)
                continue
            dates = re.findall(r"20\d{2}-\d{2}-\d{2}", text)
            matching = [surface for day, surface in sources if day in dates]
            regulatory_supported = field == "risk_alerts" and any(
                term.casefold() in surface for term in regulatory.findall(text) for surface in matching)
            if matching and (regulatory_supported or any(term in text.lower() and any(term in s for s in matching) for term in terms)):
                kept.append(text)
            else:
                removed += 1
        intel[field] = kept
    if pending_regulatory:
        dashboard["pending_regulatory_sources"] = pending_regulatory
        pending_terms = {term.casefold() for source in pending_regulatory
                         for term in regulatory.findall(" ".join(str(source.get(k) or "") for k in ("title", "snippet")))} - confirmed_regulatory_terms
        notice = ("Regulatory search leads await original-disclosure/date verification; they are not confirmed company penalties."
                  if english else "监管相关检索线索的原始公告和日期尚待核验，不作为已确认的公司处罚或重大利空。")
        dashboard["regulatory_verification_notice"] = notice
        original = dashboard.setdefault("news_guarded_original_text", {})
        def pending_text(value):
            return isinstance(value, str) and any(term.casefold() in pending_terms for term in regulatory.findall(value))
        for node_name in ("intelligence", "core_conclusion"):
            node = dashboard.get(node_name)
            if not isinstance(node, dict):
                continue
            for key, value in list(node.items()):
                if pending_text(value):
                    original.setdefault(f"{node_name}.{key}", value)
                    node[key] = notice
                elif key == "position_advice" and isinstance(value, dict):
                    for subkey, text in list(value.items()):
                        if pending_text(text):
                            original.setdefault(f"{node_name}.{key}.{subkey}", text)
                            value[subkey] = notice
        battle = dashboard.get("battle_plan")
        if isinstance(battle, dict) and isinstance(battle.get("action_checklist"), list):
            original.setdefault("action_checklist", list(battle["action_checklist"]))
            battle["action_checklist"] = ["⚠️ " + notice if pending_text(item) else item for item in battle["action_checklist"]]
        for attr in ("news_summary", "risk_warning", "analysis_summary", "buy_reason", "key_points"):
            value = getattr(result, attr, None)
            if pending_text(value):
                original.setdefault(attr, value)
                setattr(result, attr, notice)
        audit = dashboard.get("agent_disagreement_explanation")
        if audit is not None and pending_text(str(audit)):
            original["agent_disagreement_explanation"] = audit
            dashboard.pop("agent_disagreement_explanation", None)
    if removed or not sources or pending_regulatory:
        dashboard["news_verification_note"] = (
            f"Search checked as of {now:%Y-%m-%d %H:%M}: {len(sources)} recent company sources; no match does not establish absence of risk. Background and ungrounded claims are excluded from event alerts."
            if english else f"检索核验截至 {now:%Y-%m-%d %H:%M}：近窗口内公司来源 {len(sources)} 条；未命中不等于不存在风险。背景介绍及缺少来源支撑的表述不列为事件警报或利好催化。"
        )
        if pending_regulatory:
            dashboard["news_verification_note"] += (f" Pending regulatory leads: {len(pending_regulatory)}."
                                                   if english else f" 待核验监管线索 {len(pending_regulatory)} 条。")
    if not english:
        battle = dashboard.get("battle_plan") or {}
        if isinstance(battle, dict) and isinstance(battle.get("action_checklist"), list):
            battle["action_checklist"] = [re.sub(r"明确\s+dated\s*的", "明确日期的", str(x)) for x in battle["action_checklist"]]

_ZH_NOT_CONFIGURED = "⚠️ 未配置搜索渠道，本次分析未纳入新闻面证据。"
_EN_NOT_CONFIGURED = (
    "⚠️ No news search channel is configured; "
    "this analysis does not incorporate news-based evidence."
)
_ZH_ZERO_RESULTS = "⚠️ 本次未获取到可用的新闻面数据，以下结论未纳入新闻维度证据。"
_EN_ZERO_RESULTS = (
    "⚠️ No news data could be retrieved for this run; "
    "the conclusions below do not incorporate news-based evidence."
)
_KO_NOT_CONFIGURED = (
    "⚠️ 뉴스 검색 채널이 설정되지 않아 이번 분석에는 "
    "뉴스 근거를 반영하지 않았습니다."
)
_KO_ZERO_RESULTS = (
    "⚠️ 이번 분석에서 사용 가능한 뉴스 데이터를 가져오지 못해 "
    "아래 결론에는 뉴스 근거를 반영하지 않았습니다."
)

_DISCLOSURES = {
    "zh": (_ZH_NOT_CONFIGURED, _ZH_ZERO_RESULTS),
    "en": (_EN_NOT_CONFIGURED, _EN_ZERO_RESULTS),
    "ko": (_KO_NOT_CONFIGURED, _KO_ZERO_RESULTS),
}

if set(_DISCLOSURES) != set(SUPPORTED_REPORT_LANGUAGES):
    raise RuntimeError(
        "Empty-news disclosures must cover every SUPPORTED_REPORT_LANGUAGES value"
    )


def persisted_news_result_state(
    raw_result: Any,
    context_snapshot: Any = None,
) -> Tuple[Optional[int], bool]:
    """从持久化载荷恢复计数及其可信度。

    新记录的 raw_result 明确保存三态值；旧记录可在 context_snapshot 中留下
    0 / >0 计数。两处都没有字段时只能判定为 legacy unknown，不能把缺字段
    当成明确的 None。
    """
    if isinstance(raw_result, Mapping):
        if raw_result.get("news_result_count_known") is False:
            return None, False
        if "news_result_count" in raw_result:
            return raw_result.get("news_result_count"), True

    if isinstance(context_snapshot, Mapping) and "news_result_count" in context_snapshot:
        return context_snapshot.get("news_result_count"), True

    return None, False


def news_evidence_present(*sources: Any) -> bool:
    """本次分析是否真的收到了消息面证据。任一来源为真即为真。

    每个来源要么是真实条数（int），要么是**已排除占位文本**的内容字符串。
    实时检索、社交情绪、本地资讯池各算一路，pipeline 两条路径都用本函数，
    不要在别处另写判断。

    **不要把 pipeline 拼好的整段 news_context 传进来。**
    `src/search_service.py` 的 `format_intel_report()` 在零命中时仍会输出
    `【XX 情报搜索结果】` 标题和每个维度的「未找到相关信息」占位文本，整段永远
    非空；用它判定会把「搜了但一条没拿到」翻成「有证据」，恰好吞掉本模块要补的
    披露（review OR-COR-8f4c2d1b）。判定必须按来源逐个登记，不能闻字符串。
    """
    for source in sources:
        if source is None or isinstance(source, bool):
            if source:
                return True
            continue
        if isinstance(source, (int, float)):
            if source > 0:
                return True
            continue
        if str(source).strip():
            return True
    return False


def _disclosure_for_state(
    news_result_count: Optional[int],
    *,
    known: bool,
    evidence_present: bool,
    language: str,
) -> Optional[str]:
    try:
        not_configured, zero_results = _DISCLOSURES[language]
    except KeyError as exc:
        raise ValueError(f"Unsupported report language for empty-news disclosure: {language}") from exc

    if not known:
        return None
    # 证据存在就不提示，无论它来自哪一路来源；计数只解释「没有证据」的原因。
    if evidence_present:
        return None
    if news_result_count is None:
        return not_configured
    if news_result_count == 0:
        return zero_results
    return None


def empty_news_disclosure(result: Any, language: str = "zh") -> Optional[str]:
    """未执行或零命中时返回对应提示；正常命中时返回 None。

    判定必须独立于模型是否产出了消息面文字：analyzer 的输出 schema 即使
    在没有新闻时也会要求填 market_sentiment / hot_topics，若以这些字段
    是否为空来决定，就会出现「展示模型生成的情绪判断、却隐瞒无新闻证据」
    这一最糟的组合。
    """
    if isinstance(result, Mapping):
        news_result_count, known = persisted_news_result_state(result)
        evidence_present = persisted_news_evidence_present(result, news_result_count)
    else:
        news_result_count = getattr(result, "news_result_count", None)
        known = getattr(result, "news_result_count_known", True)
        evidence_present = bool(getattr(result, "news_evidence_present", False))
    return _disclosure_for_state(
        news_result_count,
        known=known,
        evidence_present=evidence_present,
        language=language,
    )


def empty_news_disclosure_from_stored(
    raw_result: Any,
    context_snapshot: Any,
    language: str = "zh",
) -> Optional[str]:
    """为历史/API 入口从持久化载荷生成披露；旧记录缺字段时保持静默。"""
    news_result_count, known = persisted_news_result_state(raw_result, context_snapshot)
    return _disclosure_for_state(
        news_result_count,
        known=known,
        evidence_present=persisted_news_evidence_present(raw_result, news_result_count),
        language=language,
    )


def persisted_news_evidence_present(raw_result: Any, news_result_count: Optional[int]) -> bool:
    """从持久化载荷恢复「本次分析是否用到新闻面证据」。

    本 PR 之前写入的记录没有该字段，此时退回按计数推断：>0 说明确有证据，
    其余按无证据处理，与该记录当时的报告表现一致，不会追溯改变旧报告。
    """
    if isinstance(raw_result, Mapping) and "news_evidence_present" in raw_result:
        return bool(raw_result.get("news_evidence_present"))
    return bool(news_result_count)
