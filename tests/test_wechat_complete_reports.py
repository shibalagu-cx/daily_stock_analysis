"""Full Chinese narrative preservation, byte budgets and transport fallback."""
import copy
import re
from unittest.mock import Mock, patch

import pytest
import requests

from tests.litellm_stub import ensure_litellm_stub

ensure_litellm_stub()

from src.analyzer import AnalysisResult
from src.config import Config
from src.formatters import chunk_content_by_sentences, strip_hidden_markdown_metadata
from src.notification import NotificationService
from src.notification_sender.wechat_sender import WechatSender


def sender(**kwargs):
    return WechatSender(Config(stock_list=[], wechat_webhook_url="https://example.com/cgi-bin/webhook/send?key=test-only", **kwargs))


def without_pages(chunks):
    return "".join(re.sub(r"\n\n📄 \d+/\d+$", "", c) for c in chunks)


@pytest.mark.parametrize("budget", [2000, 4000, 4096])
def test_lossless_chinese_sentences_and_utf8(budget):
    text = "### 股票甲\n" + "中文长报告包含完整风险提示及表情📈。" * 180 + "\n---\n### 股票乙\n" + "第二只股票也保留全部信息！" * 150
    chunks = chunk_content_by_sentences(text, budget)
    assert len(chunks) > 1
    assert all(len(c.encode("utf-8")) <= budget for c in chunks)
    assert without_pages(chunks) == text
    for chunk in chunks[:-1]:
        assert re.sub(r"\n\n📄 \d+/\d+$", "", chunk).rstrip().endswith(("。", "！", "---"))


def test_oversized_sentence_is_never_cut():
    with pytest.raises(ValueError):
        chunk_content_by_sentences("超长且不可分割" * 1000 + "。", 4000)


@pytest.mark.parametrize("budget", [2000, 4000])
def test_stock_delivery_isolates_sections_and_repeats_identity_on_continuations(budget):
    heading_a = "### ⚪ **观望** | 样本甲(600001)"
    heading_b = "### 🟡 **持有** | 样本乙(600002)"
    a = heading_a + "\n\n" + "第一只股票完整说明。" * 260 + "\n\n🔗 甲股来源\nhttps://example.com/a\n---\n"
    b = heading_b + "\n\n第二只股票完整说明。\n🔗 乙股来源\nhttps://example.com/b"
    text = "## 决策仪表盘\n\n" + "批量状态完整说明。" * 120 + "\n\n" + a + b
    transport = sender(wechat_max_bytes=budget)
    with patch.object(transport, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert transport.send_to_wechat(text)
    pages = [call.args[0] for call in send.call_args_list]
    assert len(pages) > 2 and all(len(page.encode('utf-8')) <= budget for page in pages)
    assert all(("600001" in page) != ("600002" in page) for page in pages)
    a_pages = [page for page in pages if "600001" in page]
    assert all(page.startswith(heading_a + " · ") for page in a_pages[1:])
    assert "甲股来源" in a_pages[-1] and "乙股来源" in pages[-1]
    assert sum(page.count("第一只股票完整说明。") for page in a_pages) == 260
    assert pages[-1].count("第二只股票完整说明。") == 1


def test_short_stocks_are_not_combined_just_because_they_fit():
    text = "### ⚪ **观望** | 样本甲(600001)\n说明甲。\n---\n### ⚪ **观望** | 样本乙(600002)\n说明乙。"
    with patch.object(WechatSender, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert sender().send_to_wechat(text)
    assert send.call_count == 2
    assert "600002" not in send.call_args_list[0].args[0]
    assert "600001" not in send.call_args_list[1].args[0]


def test_an_indivisible_stock_uses_its_own_attachment_and_other_stocks_continue():
    a = "### ⚪ **观望** | 样本甲(600001)\n" + "不可切句" * 2000 + "。\n---\n"
    b = "### ⚪ **观望** | 样本乙(600002)\n乙股完整说明。"
    transport = sender()
    with patch.object(transport, "_send_report_file", return_value=True) as attach, patch.object(transport, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert transport.send_to_wechat(a + b)
    assert attach.call_count == 1 and "600002" not in attach.call_args.args[0]
    assert send.call_count == 1 and "600001" not in send.call_args.args[0]


def test_uncertain_stock_send_never_falls_back_to_duplicate_attachment():
    transport = sender()
    text = "### ⚪ **观望** | 样本甲(600001)\n说明甲。\n---\n### ⚪ **观望** | 样本乙(600002)\n说明乙。"
    with patch.object(transport, "_send_wechat_message", side_effect=[requests.Timeout(), True]) as send, patch.object(transport, "_send_report_file") as attach, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert not transport.send_to_wechat(text)
    assert send.call_count == 2 and not attach.called


@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("language,label", [("zh", "中性"), ("en", "Neutral"), ("ko", "중립")])
def test_summary_counts_are_neutral_buckets_not_all_watch_calls(renderer, language, label):
    results = [AnalysisResult(code="600001", name="样本甲", sentiment_score=50, trend_prediction="震荡",
        operation_advice="持有", action="hold", decision_type="hold"),
        AnalysisResult(code="600002", name="样本乙", sentiment_score=50, trend_prediction="震荡",
        operation_advice="观望", action="watch", decision_type="hold")]
    for item in results:
        item.report_language = language
    config = Config(stock_list=[], report_renderer_enabled=renderer, report_language=language)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config):
        report = NotificationService().generate_wechat_dashboard(results)
    assert f"🟡{label}:2" in report


@pytest.mark.parametrize("renderer", [False, True])
def test_four_stock_reports_keep_financial_provenance_and_balanced_markdown_across_pages(renderer):
    results = []
    for index in range(4):
        result = AnalysisResult(code=f"60000{index}", name=f"样本{index}", sentiment_score=50,
            trend_prediction="震荡", operation_advice="观望", dashboard={
                "intelligence": {"earnings_outlook": "完整财务说明。" * 20,
                    "risk_alerts": ["完整风险说明。" * 10]},
                "quote_validation": {"supplementary_fields": {"pe_ratio": {
                    "value": -10, "source": "fixture", "quote_date": "2026-12-08"}}}})
        result.fundamental_context = {"earnings": {"data": {"financial_report": {
            "report_date": "2026-09-30", "period_basis": "year_to_date", "source": "fixture",
            "operating_cash_flow": 100000000, "roe": 2.44, "debt_to_assets": 35.31}}}}
        results.append(result)
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), patch("src.services.report_renderer.get_config", return_value=config):
        report = NotificationService().generate_wechat_dashboard(results)
    pages = chunk_content_by_sentences(report, 4000)
    assert len(pages) >= 2 and all(len(p.encode("utf-8")) <= 4000 for p in pages)
    assert without_pages(pages) == report
    assert report.count("经营现金流: 1.00亿") == 4 and report.count("年初至报告期末累计") == 4
    assert report.count("PE: -10") == 4
    assert all(p.count("**") % 2 == 0 for p in pages)
    assert "&#xA;" not in report and "&#x20;" not in report
    transport = sender()
    with patch.object(transport, "_send_wechat_message", return_value=True) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert transport.send_to_wechat(report)
    delivered = [call.args[0] for call in send.call_args_list]
    assert len(delivered) >= len(results)
    for page in delivered:
        owners = [item for item in results if f"({item.code})" in page]
        assert len(owners) == 1 and owners[0].name in page
        assert len(page.encode("utf-8")) <= 4000 and page.count("**") % 2 == 0
    assert sum(page.count("经营现金流: 1.00亿") for page in delivered) == 4


def test_sender_cap_pagination_and_failure_isolation():
    transport = sender(wechat_max_bytes=9999)
    text = "完整中文长报告。" * 1000
    with patch.object(transport, "_send_wechat_message", side_effect=[requests.Timeout(), True, True, True, True, True, True, True]) as send, patch("src.notification_sender.wechat_sender.time.sleep"):
        assert not transport.send_to_wechat(text)
    chunks = [call.args[0] for call in send.call_args_list]
    assert len(chunks) > 1 and all(len(c.encode("utf-8")) <= 4096 for c in chunks)
    assert without_pages(chunks) == text


def test_indivisible_report_attachment_preserves_utf8():
    text = "不可切断的完整语句" * 1000 + "。"
    upload = Mock(status_code=200)
    upload.json.return_value = {"errcode": 0, "media_id": "test-media"}
    delivered = Mock(status_code=200)
    delivered.json.return_value = {"errcode": 0}
    with patch("src.notification_sender.wechat_sender.requests.post", side_effect=[upload, delivered]) as post:
        assert sender().send_to_wechat(text, timeout_seconds=3)
    assert post.call_args_list[0].kwargs["files"]["media"][1] == text.encode("utf-8")
    assert post.call_args_list[1].kwargs["json"]["msgtype"] == "file"


def test_appendix_hidden_only_in_public_copy():
    original = '正文。\n### 结构化数据附录（系统解析专用）\n以下内容供系统解析。\n```json\n{"summary":{"temperature":90}}\n```\n后续完整正文。'
    public = strip_hidden_markdown_metadata(original)
    assert "正文。" in public and "后续完整正文。" in public
    assert "temperature" not in public and "结构化数据附录" not in public
    assert '"temperature":90' in original


@pytest.mark.parametrize("method", ["generate_wechat_dashboard", "generate_single_stock_report"])
@pytest.mark.parametrize("renderer", [False, True])
def test_report_fields_and_all_list_items_are_complete(method, renderer):
    long = "这是应当完整保留的中文信息。" * 15 + "结尾不得丢失。"
    result = AnalysisResult(code="600519", name="测试股票", sentiment_score=50, trend_prediction="震荡", operation_advice="观望", dashboard={
        "core_conclusion": {"one_sentence": long, "position_advice": {"no_position": long, "has_position": long}},
        "intelligence": {"earnings_outlook": long, "sentiment_summary": long,
                         "risk_alerts": [long + str(i) for i in range(5)], "positive_catalysts": [long + str(i) for i in range(5)]},
        "battle_plan": {"sniper_points": {"ideal_buy": long, "stop_loss": long, "take_profit": long}},
    })
    before = copy.deepcopy(result.dashboard)
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), \
            patch("src.services.report_renderer.get_config", return_value=config):
        service = NotificationService()
        report = getattr(service, method)([result] if method == "generate_wechat_dashboard" else result)
    assert long in report and long + "4" in report
    assert report.count(long) >= 15
    assert result.dashboard == before


def test_legacy_wechat_summary_preserves_complete_reasons_and_risks():
    long = "完整的原因及风险需要保留。" * 20
    result = AnalysisResult(code="600519", name="测试股票", sentiment_score=50,
                            trend_prediction="震荡", operation_advice="观望",
                            buy_reason=long, key_points=long, risk_warning=long)
    with patch("src.notification.get_config", return_value=Config(stock_list=[])):
        report = NotificationService().generate_wechat_summary([result])
    assert report.count(long) == 3


@pytest.mark.parametrize("renderer", [False, True])
@pytest.mark.parametrize("method", ["generate_wechat_dashboard", "generate_single_stock_report"])
def test_unverified_report_has_one_notice_preserves_sources_and_raw_response(method, renderer):
    from types import SimpleNamespace
    from src.services.quote_validation import guard_unverified_result

    result = AnalysisResult(code="600519", name="离线样本", sentiment_score=99, trend_prediction="震荡",
                            operation_advice="买入", raw_response="original offline model output", dashboard={
        "battle_plan": {"sniper_points": {"ideal_buy": "100元"}},
        "core_conclusion": {"position_advice": {"no_position": "买入80%"}},
        "news_sources": [{"title": "原始公告标题", "url": "https://example.com/report(1)",
                          "source": "原始公告来源", "published_date": "2026-11-27", "dimension": "announcements"},
                         {"title": "历史财报背景", "url": "https://example.com/financial",
                          "source": "财报来源", "published_date": None, "dimension": "earnings"}],
    })
    quote = SimpleNamespace(quality_verification={"status": "unverified", "session_date": "2026-11-27",
                            "source": "sina", "issues": ["missing_provider_timestamp"]})
    guard_unverified_result(result, quote)
    before = copy.deepcopy(result.to_dict())
    config = Config(stock_list=[], report_renderer_enabled=renderer)
    with patch("src.notification.get_config", return_value=config), \
            patch("src.services.report_renderer.get_config", return_value=config):
        service = NotificationService()
        report = getattr(service, method)([result] if method == "generate_wechat_dashboard" else result)
    assert report.count(result.analysis_summary) == 1
    assert "100元" not in report and "80%" not in report
    assert "原始公告来源" in report and "2026-11-27" in report
    assert "https://example.com/report%281%29" in report
    assert "发布日期未知" in report and "研报/业绩背景" in report
    assert "上游行情时间缺失" in report
    assert result.to_dict() == before
    assert result.raw_response == "original offline model output"
