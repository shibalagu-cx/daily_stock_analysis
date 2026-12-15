"""Offline regressions for missed GitHub schedules, duplicate sends and late runs."""
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from tests.litellm_stub import ensure_litellm_stub
ensure_litellm_stub()

from scripts import check_analysis_schedule as schedule
from scripts.resolve_news_policy import FALLBACK_SCHEDULES, resolve_news_policy


def at(value):
    return datetime.fromisoformat(value).astimezone(schedule.TZ)


def run(run_id=10, cron="47 0 * * 2-5", created="2026-12-08T00:47:00Z", **kwargs):
    return {"id": run_id, "event": "schedule", "head_branch": "main", "path": schedule.DAILY_WORKFLOW,
            "created_at": created, "display_title": "每日股票分析 · schedule · " + cron,
            "html_url": f"https://github.com/example/sample/actions/runs/{run_id}",
            "status": "completed", "conclusion": "success", **kwargs}


def jobs(name=schedule.ANALYSIS_STEP, status="completed", conclusion="success"):
    return [{"id": 100, "steps": [{"name": name, "status": status, "conclusion": conclusion,
                                  "started_at": "2026-12-08T00:40:00Z"}]}]


@pytest.fixture(autouse=True)
def offline_only(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Unexpected live HTTP request")
    monkeypatch.setattr(schedule, "urlopen", reject)
    monkeypatch.setattr("requests.sessions.Session.request", reject)


@pytest.mark.parametrize("cron,created,mode,planned,days,profile", [
    ("47 0 * * 1", "2026-12-07T00:47:00Z", "pre_market", "2026-12-07T08:37:00+08:00", "3", "short"),
    ("57 0 * * 1", "2026-12-07T00:57:00Z", "pre_market", "2026-12-07T08:37:00+08:00", "3", "short"),
    ("47 0 * * 2-5", "2026-12-08T00:47:00Z", "pre_market", "2026-12-08T08:37:00+08:00", "1", "ultra_short"),
    ("57 0 * * 2-5", "2026-12-08T00:57:00Z", "pre_market", "2026-12-08T08:37:00+08:00", "1", "ultra_short"),
    ("27 10 * * 1-5", "2026-12-08T10:27:00Z", "post_market", "2026-12-08T18:17:00+08:00", "3", "short"),
    ("47 10 * * 1-5", "2026-12-08T10:47:00Z", "post_market", "2026-12-08T18:17:00+08:00", "3", "short"),
])
def test_backups_keep_the_original_news_policy_and_slot(cron, created, mode, planned, days, profile):
    slot = schedule.resolve_slot(cron, created)
    assert slot.mode == mode and slot.planned == at(planned)
    assert resolve_news_policy("schedule", cron, "99", "long")[1:] == (days, profile)


def test_friday_run_delayed_until_saturday_does_not_silently_skip_as_a_holiday():
    current = run(cron="17 10 * * 1-5", created="2026-12-04T19:03:29Z")
    context = schedule.decide_schedule(at("2026-12-05T03:04:00+08:00"), current, [], lambda _: [], "main")
    assert context["slot"] == "2026-12-04-post_market"
    assert context["action"] == "alert" and context["reason"] == "delivery_window_expired"
    text = schedule.build_alert(context)
    assert "2026-12-04 18:17" in text and "未执行股票分析" in text
    assert len(text.encode("utf-8")) < 2000


@pytest.mark.parametrize("cron,created,now,action", [
    ("37 0 * * 2-5", "2026-12-08T00:37:00Z", "2026-12-08T09:00:00+08:00", "run"),
    ("37 0 * * 2-5", "2026-12-08T00:37:00Z", "2026-12-08T09:00:01+08:00", "alert"),
    ("17 10 * * 1-5", "2026-12-08T10:17:00Z", "2026-12-08T19:17:00+08:00", "run"),
    ("17 10 * * 1-5", "2026-12-08T10:17:00Z", "2026-12-08T19:17:01+08:00", "alert"),
])
def test_actual_runner_start_is_checked_against_each_slot_deadline(cron, created, now, action):
    context = schedule.decide_schedule(at(now), run(cron=cron, created=created), [], lambda _: [], "main")
    assert context["action"] == action


def test_dependency_installation_can_expire_a_timely_run():
    context = schedule.decide_schedule(at("2026-12-08T08:57:00+08:00"), run(), [], lambda _: [], "main")
    assert context["action"] == "run"
    late = schedule.recheck_window(context, at("2026-12-08T09:01:00+08:00"))
    assert late["action"] == "alert"
    assert context["action"] == "run"


@pytest.mark.parametrize("name,status,conclusion", [
    (schedule.ANALYSIS_STEP, "in_progress", None),
    (schedule.ANALYSIS_STEP, "completed", "failure"),
    (schedule.ANALYSIS_STEP, "completed", "success"),
    (schedule.ALERT_STEP, "completed", "failure"),
])
def test_attempted_analysis_or_uncertain_alert_is_not_automatically_replayed(name, status, conclusion):
    earlier = run(9, "37 0 * * 2-5", "2026-12-08T00:37:00Z", conclusion="failure")
    lookup = lambda run_id: jobs(name, status, conclusion) if run_id == 9 else []
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [earlier], lookup, "main")
    expected = "alert" if name == schedule.ANALYSIS_STEP and status == "completed" else "skip"
    assert context["action"] == expected and context["previous_url"] == earlier["html_url"]


def test_same_run_id_rerun_cannot_bypass_previous_attempt_evidence():
    current = run(run_attempt=2)
    lookup = Mock(return_value=jobs())
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), current, [], lookup, "main")
    assert context["action"] == "skip"
    lookup.assert_called_once_with(current["id"])


@pytest.mark.parametrize("previous_jobs", [[], jobs("安装依赖", conclusion="failure"),
                                         jobs(conclusion="skipped")])
def test_failed_setup_or_not_started_analysis_can_use_a_backup(previous_jobs):
    earlier = run(9, "37 0 * * 2-5", "2026-12-08T00:37:00Z", conclusion="failure")
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [earlier],
                                       lambda _: previous_jobs, "main")
    assert context["action"] == "run"


@pytest.mark.parametrize("earlier", [
    run(9, "17 10 * * 1-5", "2026-12-07T10:17:00Z"),
    run(9, "37 0 * * 2-5", "2026-12-08T00:37:00Z", event="workflow_dispatch"),
    run(9, "37 0 * * 2-5", "2026-12-08T00:37:00Z", head_branch="optimize/test"),
    run(9, "37 0 * * 2-5", "2026-12-08T00:37:00Z", path=".github/workflows/other.yml"),
])
def test_manual_other_branch_and_other_slot_do_not_claim_the_automatic_slot(earlier):
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [earlier],
                                       lambda run_id: jobs() if run_id == 9 else [], "main")
    assert context["action"] == "run"


def test_legacy_title_is_ambiguous_and_not_guessed_from_the_actual_start_hour():
    earlier = run(9, display_title="每日股票分析")
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [earlier],
                                       lambda run_id: jobs() if run_id == 9 else [], "main")
    assert context["reason"] == "legacy_attempt_requires_review" and context["action"] == "skip"


def test_unknown_cron_nondefault_branch_and_metadata_failure_fail_closed():
    for current in (run(cron="unknown"), run(head_branch="feature")):
        with pytest.raises(ValueError):
            schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), current, [], lambda _: [], "main")
    with pytest.raises(OSError):
        schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [],
                                 Mock(side_effect=OSError("offline")), "main")


def test_paginated_metadata_is_fully_read_including_all_rerun_attempts(monkeypatch):
    client = schedule.ActionsClient("example/sample", "offline-placeholder")
    get = Mock(side_effect=[{"total_count": 101, "jobs": [{"id": n} for n in range(100)]},
                            {"total_count": 101, "jobs": [{"id": 100}]}])
    monkeypatch.setattr(client, "get", get)
    assert len(client.jobs(10)) == 101
    assert [call.args[1]["page"] for call in get.call_args_list] == [1, 2]
    assert all(call.args[1]["filter"] == "all" for call in get.call_args_list)
    get.side_effect = None
    get.return_value = {"total_count": 101, "jobs": []}
    with pytest.raises(RuntimeError, match="Incomplete"):
        client.jobs(10)


@pytest.mark.parametrize("text,outcome,expected", [
    ("", "success", "delivery_unconfirmed"),
    ("Succeeded: 3, failed: 1\nWeChat Work message sent successfully", "success", "partial_or_failed"),
    ("Succeeded: 0, failed: 3", "success", "partial_or_failed"),
    ("Succeeded: 3, failed: 0", "success", "delivery_unconfirmed"),
    ("WeChat Work message sent successfully", "failure", "analysis_failed"),
    ("All relevant markets are closed today, skipping run.", "success", "market_closed"),
    ("Succeeded: 3, failed: 0\nWeChat Work message sent successfully", "success", "completed"),
    ("WeChat Work report attachment status=accepted", "success", "completed"),
])
def test_green_exit_is_not_confused_with_a_complete_report_delivery(text, outcome, expected):
    assert schedule.business_outcome(text, outcome, True) == expected


def test_uncertain_page_is_not_covered_up_by_other_accepted_pages():
    text = ("WeChat Work delivery page status=accepted delivery_id=sample page=1/2\n"
            "WeChat Work delivery page status=unknown_transport delivery_id=sample page=2/2")
    assert schedule.business_outcome(text, "success", True) == "delivery_unconfirmed"
    assert schedule.delivery_counts(text + "\n" + text) == (1, 1)


def test_failed_attachment_upload_is_not_covered_up_by_an_accepted_dashboard(caplog, monkeypatch):
    import logging
    from types import SimpleNamespace
    from src.notification_sender.wechat_sender import WechatSender
    sender = WechatSender(SimpleNamespace(wechat_webhook_url="https://example.invalid/offline"))
    response = Mock(status_code=200)
    response.json.return_value = {"errcode": 1}
    post = Mock(return_value=response)
    monkeypatch.setattr("src.notification_sender.wechat_sender.requests.post", post)
    with caplog.at_level(logging.INFO):
        assert not sender.send_to_wechat("不能切断的完整语句" * 1000 + "。")
    assert post.call_count == 1
    text = "WeChat Work message sent successfully\n" + caplog.text
    assert schedule.business_outcome(text, "success", True) == "delivery_unconfirmed"


def test_read_only_diagnostic_does_not_promote_a_green_workflow_to_delivery_success():
    now = at("2026-12-08T10:07:00+08:00")
    candidate = run()
    assert schedule.check_expected_runs(now, [candidate], "main")[0]["status"] == "unverified"
    candidate["jobs"] = jobs()
    assert schedule.check_expected_runs(now, [candidate], "main")[0]["status"] == "failed"
    candidate["jobs"][0]["steps"].extend(jobs(schedule.SUMMARY_STEP)[0]["steps"])
    assert schedule.check_expected_runs(now, [candidate], "main")[0]["status"] == "completed_or_closed"


def test_manual_guard_and_finish_need_no_github_or_business_api(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("ANALYSIS_STEP_OUTCOME", "success")
    monkeypatch.setenv("WECHAT_REQUIRED", "true")
    output, context = tmp_path / "output", tmp_path / "context.json"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert schedule.main(["guard", "--context", str(context)]) == 0
    assert schedule.main(["recheck", "--context", str(context)]) == 0
    assert schedule.main(["finish", "--context", str(context)]) == 0
    assert "action=run" in output.read_text(encoding="utf-8")
    assert "alert=true" not in output.read_text(encoding="utf-8")


def test_scheduled_cli_uses_payload_cron_and_reads_all_attempts_before_starting(tmp_path, monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at("2026-12-08T08:48:00+08:00").astimezone(tz)
    monkeypatch.setattr(schedule, "datetime", Clock)
    event, context, output = (tmp_path / name for name in ("event.json", "context.json", "output"))
    event.write_text('{"schedule":"47 0 * * 2-5"}', encoding="utf-8")
    for key, value in {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": str(event),
                       "GITHUB_REPOSITORY": "example/sample", "GITHUB_RUN_ID": "10", "DEFAULT_BRANCH": "main",
                       "GITHUB_TOKEN": "offline-placeholder", "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(key, value)
    client = Mock()
    client.get.return_value = run(display_title="not-yet-indexed")
    client.runs.return_value = []
    client.jobs.return_value = []
    monkeypatch.setattr(schedule, "ActionsClient", Mock(return_value=client))
    assert schedule.main(["guard", "--context", str(context)]) == 0
    assert json.loads(context.read_text(encoding="utf-8"))["slot"] == "2026-12-08-pre_market"
    assert output.read_text(encoding="utf-8") == "action=run\n"
    client.jobs.assert_called_once_with(10)
    assert "offline-placeholder" not in context.read_text(encoding="utf-8")


def test_inspect_is_read_only_and_checks_steps_even_for_green_runs(monkeypatch):
    client = Mock()
    client.runs.return_value = [run()]
    client.jobs.return_value = []
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/sample")
    monkeypatch.setenv("DEFAULT_BRANCH", "main")
    monkeypatch.setenv("GITHUB_TOKEN", "offline-placeholder")
    monkeypatch.setattr(schedule, "ActionsClient", Mock(return_value=client))
    send = Mock(side_effect=AssertionError("Diagnostics must never send"))
    monkeypatch.setattr(schedule, "send_alert", send)
    assert schedule.inspect_schedule(at("2026-12-08T10:07:00+08:00")) == 1
    client.jobs.assert_called_once_with(10)
    send.assert_not_called()


def test_scheduled_finish_and_alert_remain_failed_without_automatically_resending_reports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    context = schedule.decide_schedule(at("2026-12-08T08:48:00+08:00"), run(), [], lambda _: [], "main")
    path, output = tmp_path / "context.json", tmp_path / "output"
    path.write_text(json.dumps(context), encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("ANALYSIS_STEP_OUTCOME", "success")
    monkeypatch.setenv("WECHAT_REQUIRED", "true")
    assert schedule.main(["finish", "--context", str(path)]) == 1
    assert "alert=true" in output.read_text(encoding="utf-8")
    send = Mock(return_value=True)
    monkeypatch.setattr(schedule, "send_alert", send)
    assert schedule.main(["alert", "--context", str(path)]) == 1
    assert send.call_count == 1


def test_alert_uses_existing_sender_with_a_short_chinese_message(monkeypatch):
    from src.notification_sender.wechat_sender import WechatSender
    send = Mock(return_value=True)
    monkeypatch.setattr(WechatSender, "send_to_wechat", send)
    monkeypatch.setenv("WECHAT_WEBHOOK_URL", "https://example.invalid/offline")
    context = schedule.decide_schedule(at("2026-12-08T09:01:00+08:00"), run(), [], lambda _: [], "main")
    assert schedule.send_alert(context)
    assert "调度异常" in send.call_args.args[0]
    assert send.call_args.kwargs == {"timeout_seconds": 10}


def test_workflow_guards_every_business_step_and_preserves_manual_choices():
    workflow = yaml.safe_load(Path(".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    crons = [row["cron"] for row in triggers["schedule"]]
    assert len(crons) == len(set(crons)) == 9
    assert set(FALLBACK_SCHEDULES) <= set(crons)
    assert triggers["workflow_dispatch"]["inputs"]["mode"]["options"] == ["full", "market-only", "stocks-only"]
    assert workflow["permissions"] == {"contents": "read", "actions": "read"}
    assert workflow["concurrency"] == {"group": "stock-analysis", "cancel-in-progress": False}
    steps = {s.get("name"): s for s in workflow["jobs"]["analyze"]["steps"]}
    for name in ("安装依赖", "创建必要目录", "再次检查有效启动窗口", "解析新闻检索模式", schedule.ANALYSIS_STEP):
        assert "if" in steps[name]
    assert "always()" in steps[schedule.SUMMARY_STEP]["if"]
    assert "alert == 'true'" in steps[schedule.ALERT_STEP]["if"]
    assert "GITHUB_TOKEN" not in steps[schedule.ANALYSIS_STEP]["env"]


def test_missing_pages_and_unfinished_stock_batch_cannot_be_masked_by_market_report():
    accepted = "Succeeded: 4, failed: 0\nWeChat Work delivery page status=accepted delivery_id=market page=1/1\n"
    for evidence in ("WeChat Work delivery started delivery_id=s pages=2",
                     "WeChat Work delivery page status=accepted delivery_id=s page=1/3",
                     "WeChat Work stock batch started batch_id=s stocks=4"):
        assert schedule.business_outcome(accepted + evidence, "success", True) == "delivery_unconfirmed"
    pages = "".join(f"WeChat Work delivery page status=accepted delivery_id=s page={i}/3\n" for i in (2, 1, 3))
    assert schedule.business_outcome(accepted + pages + pages, "success", True) == "completed"


def test_market_page_alone_does_not_confirm_stock_cards():
    log = ("Trading report delivery expected\nSucceeded: 4, failed: 0\n"
           "WeChat Work delivery page status=accepted delivery_id=market page=1/1\n")
    assert schedule.business_outcome(log, "success", True) == "delivery_unconfirmed"
    assert schedule.business_outcome(log + "Trading WeChat report result=accepted", "success", True) == "completed"
