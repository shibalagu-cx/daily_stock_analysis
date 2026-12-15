"""Scheduled analysis guard and read-only diagnostics; no dispatch or write token."""
import argparse
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

# Support both `python scripts/...` and imports from offline tests.
if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.resolve_news_policy import FALLBACK_SCHEDULES, PRIMARY_SCHEDULES

TZ = ZoneInfo("Asia/Shanghai")
DAILY_WORKFLOW = ".github/workflows/00-daily-analysis.yml"
ANALYSIS_STEP = "执行股票分析"
ALERT_STEP = "发送调度异常通知"
SUMMARY_STEP = "验证自动分析结果"


def parse_time(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("A timezone-aware timestamp is required")
    return result.astimezone(timezone.utc)


@dataclass(frozen=True)
class Slot:
    mode: str
    planned: datetime
    latest_start: datetime

    @property
    def key(self):
        return f"{self.planned.astimezone(TZ):%Y-%m-%d}-{self.mode}"


def resolve_slot(schedule, created_at):
    """Use the event's cron and run creation time, never the runner's current hour."""
    canonical = FALLBACK_SCHEDULES.get(schedule, schedule)
    # Read legacy main records without confusing their combined weekday cron.
    if canonical not in PRIMARY_SCHEDULES and canonical != "37 0 * * 1-5":
        raise ValueError("Unknown scheduled trigger")
    minute, hour, _, _, weekdays = schedule.split()
    allowed = {int(weekdays)} if "-" not in weekdays else set(range(
        int(weekdays.split("-")[0]), int(weekdays.split("-")[1]) + 1))
    created = parse_time(created_at)
    for offset in range(8):
        occurrence = (created - timedelta(days=offset)).replace(
            hour=int(hour), minute=int(minute), second=0, microsecond=0)
        if occurrence <= created and occurrence.isoweekday() in allowed:
            post = canonical == "17 10 * * 1-5"
            planned = occurrence.replace(hour=10 if post else 0, minute=17 if post else 37)
            # Do not begin a pre-market report during the open/auction, or replay
            # an evening report long after its useful delivery window.
            latest = planned + timedelta(minutes=60 if post else 23)
            return Slot("post_market" if post else "pre_market", planned, latest)
    raise ValueError("No matching schedule occurrence")


def step_started(jobs, name):
    return any(step.get("name") == name and step.get("started_at")
               and step.get("conclusion") != "skipped"
               and step.get("status") in {"in_progress", "completed"}
               for job in jobs for step in job.get("steps", []))


class ActionsClient:
    """Bounded, read-only GitHub metadata access. Fail closed on incomplete reads."""

    def __init__(self, repo, token):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Invalid repository")
        self.root = f"https://api.github.com/repos/{repo}"
        self.headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token,
                        "User-Agent": "analysis-schedule-check", "X-GitHub-Api-Version": "2022-11-28"}

    def get(self, path, query=None):
        request = Request(self.root + path + ("?" + urlencode(query) if query else ""), headers=self.headers)
        with urlopen(request, timeout=15) as response:
            return json.load(response)

    def list_all(self, path, key, query=None):
        rows = []
        # Runs are ordered newest first. Deduplicate IDs if a new run shifts a page.
        for page in range(1, 11):
            data = self.get(path, dict(query or {}, per_page=100, page=page))
            batch = data[key]
            if not isinstance(batch, list) or not isinstance(data.get("total_count"), int):
                raise ValueError("Invalid Actions pagination response")
            rows.extend(batch)
            unique = {row["id"]: row for row in rows}
            if len(batch) < 100:
                if len(unique) < data["total_count"]:
                    raise RuntimeError("Incomplete Actions pagination")
                return list(unique.values())
        raise RuntimeError("Actions metadata exceeds the safe pagination limit")

    def runs(self, after, branch):
        return self.list_all("/actions/runs", "workflow_runs", {
            "event": "schedule", "branch": branch, "created": ">=" + after.isoformat()})

    def jobs(self, run_id):
        # Include old attempts: rerunning the same run ID must not bypass dedupe.
        return self.list_all(f"/actions/runs/{int(run_id)}/jobs", "jobs", {"filter": "all"})


def decide_schedule(now, current, runs, jobs_for_run, default_branch):
    """At most one automatic analysis attempt per planned slot, including reruns."""
    if (current.get("event") != "schedule" or current.get("head_branch") != default_branch
            or current.get("path") != DAILY_WORKFLOW):
        raise ValueError("Automatic recovery requires the default branch schedule")
    cron = str(current.get("display_title", "")).rsplit(" · ", 1)[-1]
    slot = resolve_slot(cron, current["created_at"])
    context = {"slot": slot.key, "mode": slot.mode, "planned": slot.planned.isoformat(),
               "latest_start": slot.latest_start.isoformat(), "observed": now.isoformat(),
               "url": current["html_url"], "action": "run", "reason": "within_window"}
    indexed = {run["id"]: run for run in runs}
    indexed[current["id"]] = current
    for run in indexed.values():
        if (run.get("event") != "schedule" or run.get("head_branch") != default_branch
                or run.get("path") != DAILY_WORKFLOW):
            continue
        identity = str(run.get("display_title", "")).rsplit(" · ", 1)[-1]
        legacy = False
        try:
            other = resolve_slot(identity, run["created_at"])
            if other.key != slot.key:
                continue
        except ValueError:
            # Old titles carry no cron. Same-day attempts are ambiguous: do not
            # guess their mode from the hour and risk another production send.
            if parse_time(run["created_at"]).astimezone(TZ).date() != slot.planned.astimezone(TZ).date():
                continue
            legacy = True
        jobs = jobs_for_run(run["id"])
        if step_started(jobs, ANALYSIS_STEP) or step_started(jobs, ALERT_STEP):
            # A failed analysis may already have sent some cards. Alert once,
            # never blindly replay the full production batch.
            if (not legacy and run.get("status") == "completed" and run.get("conclusion") in
                    {"failure", "cancelled", "timed_out"} and not step_started(jobs, ALERT_STEP)
                    and not any(step.get("status") == "in_progress" for job in jobs for step in job.get("steps", []))
                    and run["id"] != current["id"]):
                context.update(action="alert", reason="previous_attempt_incomplete", previous_url=run["html_url"])
                continue
            context.update(action="skip", reason="legacy_attempt_requires_review" if legacy else "already_attempted",
                           previous_url=run["html_url"])
            return context
    if context["action"] == "run" and now > slot.latest_start:
        context.update(action="alert", reason="delivery_window_expired")
    return context


def recheck_window(context, now):
    """Recheck after dependency setup; a timely workflow may have queued for ages."""
    context = dict(context, observed=now.isoformat())
    if context["action"] == "run" and context.get("latest_start") and now > parse_time(context["latest_start"]):
        context.update(action="alert", reason="delivery_window_expired")
    return context


def delivery_counts(text):
    records = list(dict.fromkeys(text.splitlines()))
    attachments = sum("WeChat Work report attachment status=accepted" in line for line in records)
    images = sum("WeChat Work image sent successfully" in line for line in records)
    other_errors = sum("WeChat Work report attachment" in line and (
        "failed" in line or "unknown_transport" in line) for line in records)
    batches = set(re.findall(r"WeChat Work stock batch started batch_id=(\w+)", text))
    complete = set(re.findall(r"WeChat Work stock batch finished batch_id=(\w+) status=accepted", text))
    other_errors += len(batches - complete)
    totals = {}
    pages, failures = set(), set()
    for line in records:
        start = re.search(r"WeChat Work delivery started delivery_id=(\w+).*? pages=(\d+)", line)
        if start:
            ident, total = start.groups()
            totals.setdefault(ident, set()).add(int(total))
        page = re.search(r"WeChat Work delivery page status=(\w+) delivery_id=(\w+).*? page=(\d+)/(\d+)", line)
        if page:
            status, ident, index, total = page.groups()
            totals.setdefault(ident, set()).add(int(total))
            key = ident, int(index)
            if status == "accepted" and 1 <= int(index) <= int(total):
                pages.add(key)
            else:
                failures.add(key)
    if totals:
        for ident, counts in totals.items():
            if len(counts) != 1 or min(counts) < 1:
                other_errors += 1
                continue
            received = sum(key == ident for key, _ in pages | failures)
            other_errors += max(0, min(counts) - received)
        return len(pages) + attachments + images, len(failures) + other_errors
    return (sum("WeChat Work message sent successfully" in line for line in records) + attachments + images,
            sum(bool(re.search(r"WeChat Work (?:returned error|request failed|message send failed)", line))
                for line in records) + other_errors)


def business_outcome(text, outcome, wechat_required):
    if outcome != "success":
        return "analysis_failed"
    if ("All relevant markets are closed today, skipping run." in text
            or "All markets relevant to market review are closed today, skipping run." in text):
        return "market_closed"
    totals = re.findall(r"Succeeded: (\d+), failed: (\d+)", text)
    if totals and (int(totals[-1][1]) or not int(totals[-1][0])):
        return "partial_or_failed"
    accepted, errors = delivery_counts(text)
    if wechat_required and "Trading report delivery expected" in text:
        if ("Trading WeChat report result=incomplete" in text or not
                ("Trading WeChat report result=accepted" in text or
                 re.search(r"WeChat Work stock batch finished batch_id=\w+ status=accepted", text))):
            return "delivery_unconfirmed"
    if errors or (wechat_required and not accepted):
        return "delivery_unconfirmed"
    # A green Python exit with no result/notification is not a delivered report.
    if not totals and not accepted:
        return "no_report_evidence"
    return "completed"


def summarize_analysis_log(text, outcome):
    totals = re.findall(r"Succeeded: (\d+), failed: (\d+)", text)
    accepted, errors = delivery_counts(text)
    rows = ["## Analysis outcome", "", f"- Workflow step: **{outcome}**"]
    if totals:
        success, incomplete = totals[-1]
        rows.append(f"- Stock analysis: {success} completed, {incomplete} incomplete")
    else:
        rows.append("- No stock completion summary (market-only, skipped, or failed before completion)")
    rows.extend([f"- WeChat segments accepted by API: {accepted}; reported errors: {errors}",
                 "- API acceptance is not confirmation of receipt in a specific client/group."])
    if "closed today, skipping run." in text:
        rows.append("- Markets closed: skipped without a report or notification.")
    return "\n".join(rows) + "\n"


def check_expected_runs(now, runs, default_branch):
    local = now.astimezone(TZ)
    findings = []
    if local.weekday() >= 5:
        return findings
    for hour, minute, label in ((8, 37, "pre_market"), (18, 17, "post_market")):
        expected = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local < expected + timedelta(minutes=60):
            continue
        candidates = []
        for run in runs:
            if run.get("event") != "schedule" or run.get("head_branch") != default_branch:
                continue
            if run.get("path") != DAILY_WORKFLOW:
                continue
            try:
                slot = resolve_slot(str(run.get("display_title", "")).rsplit(" · ", 1)[-1], run["created_at"])
            except ValueError:
                continue
            if slot.mode == label and slot.planned == expected:
                candidates.append(run)
        status = "missing"
        if candidates:
            if any(r.get("conclusion") == "success" and step_started(r.get("jobs", []), ANALYSIS_STEP)
                   and any(s.get("name") == SUMMARY_STEP and s.get("conclusion") == "success"
                           for job in r.get("jobs", []) for s in job.get("steps", [])) for r in candidates):
                status = "completed_or_closed"
            elif any(r.get("status") != "completed" for r in candidates):
                status = "running_or_delayed"
            elif any(r.get("conclusion") == "success" and "jobs" not in r for r in candidates):
                status = "unverified"
            else:
                status = "failed"
        findings.append({"mode": label, "expected": expected.isoformat(), "status": status,
                         "runs": [r.get("html_url", "") for r in candidates]})
    return findings


def write_summary(report):
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(report + "\n")


def write_outputs(**values):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")


def build_alert(context):
    labels = {"pre_market": "盘前", "post_market": "盘后"}
    planned = parse_time(context["planned"]).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    observed = parse_time(context["observed"]).astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    late = context["reason"] == "delivery_window_expired"
    reason = "已超过有效启动窗口，未执行股票分析，也未生成报告。" if late else (
        "分析或报告推送未完整确认，可能已有部分报告发送；请检查运行记录，避免直接重复整轮任务。")
    return (f"⚠️ 股票分析调度异常\n\n计划：{planned} 北京时间 · {labels.get(context['mode'], '定时')}\n"
            f"检查时间：{observed} 北京时间\n{reason}\n本消息是运行异常提醒。\n"
            f"[查看 Actions 运行记录]({context['url']})")


def send_alert(context):
    # Reuse the existing sender, without loading business Config or initializing
    # model/search/data providers. Do not print webhook or exception details.
    from types import SimpleNamespace
    from src.notification_sender.wechat_sender import WechatSender
    sender = WechatSender(SimpleNamespace(
        wechat_webhook_url=os.environ.get("WECHAT_WEBHOOK_URL", ""),
        wechat_msg_type=os.environ.get("WECHAT_MSG_TYPE") or "markdown",
        wechat_max_bytes=int(os.environ.get("WECHAT_MAX_BYTES") or "4000"),
    ))
    return sender.send_to_wechat(build_alert(context), timeout_seconds=10)


def inspect_schedule(now):
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["DEFAULT_BRANCH"]
    client = ActionsClient(repo, os.environ["GITHUB_TOKEN"])
    runs = client.runs(now - timedelta(days=1), branch)
    for run in runs:
        if run.get("path") == DAILY_WORKFLOW:
            run["jobs"] = client.jobs(run["id"])
    findings = check_expected_runs(now, runs, branch)
    report = "## Analysis schedule diagnostics\n\n" + "\n".join(
        f"- {r['expected']} {r['mode']}: **{r['status']}** " + " ".join(r["runs"]) for r in findings)
    report += ("\n\nRead-only: no dispatch or resend. completed_or_closed means the analysis and outcome checks "
               "passed (or a legitimate market holiday was skipped); it is not proof of client receipt.\n")
    write_summary(report)
    return int(any(r["status"] != "completed_or_closed" for r in findings))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="inspect", choices=("inspect", "guard", "recheck", "finish", "alert"))
    parser.add_argument("--context", type=Path)
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    if args.command == "inspect":
        return inspect_schedule(now)
    if not args.context:
        parser.error("--context is required")
    if args.command == "guard":
        if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
            context = {"action": "run", "reason": "manual", "observed": now.isoformat()}
        else:
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            client = ActionsClient(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
            current = client.get(f"/actions/runs/{int(os.environ['GITHUB_RUN_ID'])}")
            # The event payload is authoritative even before the run title is indexed.
            current["display_title"] = "schedule · " + event["schedule"]
            slot = resolve_slot(event["schedule"], current["created_at"])
            context = decide_schedule(now, current, client.runs(slot.planned, os.environ["DEFAULT_BRANCH"]),
                                      client.jobs, os.environ["DEFAULT_BRANCH"])
    else:
        context = json.loads(args.context.read_text(encoding="utf-8"))
    if args.command == "recheck":
        context = recheck_window(context, now)
    if args.command == "finish":
        files = sorted(p for p in Path("logs").glob("stock_analysis_*.log") if "_debug_" not in p.name)
        text = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
        outcome = os.environ.get("ANALYSIS_STEP_OUTCOME", "unknown")
        write_summary(summarize_analysis_log(text, outcome))
        if context["reason"] == "manual":
            return 0  # Preserve existing manual behavior and diagnostic summary.
        status = ("previous_attempt_incomplete" if context["reason"] == "previous_attempt_incomplete" else
                  "missed_start_window" if context["action"] == "alert" else
                  business_outcome(text, outcome, os.environ.get("WECHAT_REQUIRED") == "true"))
        alert = context["action"] == "alert" or status not in {"completed", "market_closed"}
        if alert and context["action"] != "alert":
            context.update(reason=status, observed=now.isoformat())
        args.context.write_text(json.dumps(context), encoding="utf-8")
        write_outputs(alert=str(alert).lower())
        write_summary(f"- Automatic business outcome: **{status}**\n- Schedule decision: **{context['action']}**")
        return int(alert)
    if args.command == "alert":
        accepted = send_alert(context)
        write_summary(f"- Schedule alert accepted by WeChat API: **{accepted}** (not a report delivery).")
        return 1  # Keep the missed/partial schedule visibly failed even if the alert was accepted.
    args.context.write_text(json.dumps(context), encoding="utf-8")
    write_outputs(action=context["action"])
    write_summary("## Analysis schedule guard\n\n" + "\n".join(
        f"- {key}: {value}" for key, value in context.items()))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # HTTP/network errors may include credential-bearing URLs. Type only.
        print(f"::error::Schedule check failed ({type(exc).__name__}); no automatic replay was authorized.")
        sys.exit(1)
