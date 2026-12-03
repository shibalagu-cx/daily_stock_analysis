"""Read-only GitHub schedule diagnostics; never dispatch analysis or notifications."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


def summarize_analysis_log(text, outcome):
    import re
    totals = re.findall(r"Succeeded: (\d+), failed: (\d+)", text)
    # Identical records can occur in both INFO and DEBUG logs or repeated input.
    records = list(dict.fromkeys(text.splitlines()))
    pages = set()
    for line in records:
        match = re.search(r"WeChat Work delivery page status=accepted delivery_id=(\w+).*? page=(\d+/\d+)", line)
        if match:
            pages.add(match.groups())
    accepted = len(pages) if pages else sum("WeChat Work message sent successfully" in line for line in records)
    delivery_errors = {m.groups() for line in records if (m := re.search(
        r"WeChat Work delivery page status=(?:failed|unknown_transport) delivery_id=(\w+).*? page=(\d+/\d+)", line))}
    has_delivery_records = any("WeChat Work delivery page status=" in line for line in records)
    errors = len(delivery_errors) if has_delivery_records else sum(bool(re.search(
        r"WeChat Work (?:returned error|request failed|message send failed)", line)) for line in records)
    if has_delivery_records:
        accepted = len(pages)
    rows = ["## Analysis outcome", "", f"- Workflow step: **{outcome}**"]
    if totals:
        success, incomplete = totals[-1]
        rows.append(f"- Stock analysis: {success} completed, {incomplete} incomplete")
    else:
        rows.append("- No stock completion summary (market-only, skipped, or failed before completion)")
    rows.extend([f"- WeChat segments accepted by API: {accepted}; reported errors: {errors}",
                 "- API acceptance is not confirmation of receipt in a specific client/group."])
    return "\n".join(rows) + "\n"


def check_expected_runs(now, runs, default_branch):
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    findings = []
    if local.weekday() >= 5:
        return findings
    for hour, minute, label in ((8, 37, "pre_market"), (18, 17, "post_market")):
        expected = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if local < expected + timedelta(minutes=60):
            continue
        candidates = []
        expected_cron = "17 10 * * 1-5" if label == "post_market" else ("37 0 * * 1" if local.weekday() == 0 else "37 0 * * 2-5")
        for run in runs:
            if run.get("event") != "schedule" or run.get("head_branch") != default_branch:
                continue
            if run.get("path") != ".github/workflows/00-daily-analysis.yml":
                continue
            # The analysis run-name preserves the actual event cron. A delayed
            # post-market run must not stand in for this morning's pre-market run.
            if str(run.get("display_title", "")).rsplit(" · ", 1)[-1] != expected_cron:
                continue
            created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(local.tzinfo)
            if expected <= created <= expected + timedelta(minutes=90):
                candidates.append(run)
        status = "missing"
        if candidates:
            if any(r.get("conclusion") == "success" for r in candidates):
                status = "success"
            elif any(r.get("status") != "completed" for r in candidates):
                status = "running_or_delayed"
            else:
                status = "failed"
        findings.append({"mode": label, "expected": expected.isoformat(), "status": status,
                         "runs": [r.get("html_url", "") for r in candidates]})
    return findings


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["DEFAULT_BRANCH"]
    token = os.environ["GITHUB_TOKEN"]
    now = datetime.now(timezone.utc)
    after = (now - timedelta(days=1)).isoformat()
    headers = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token,
               "User-Agent": "analysis-schedule-check", "X-GitHub-Api-Version": "2022-11-28"}
    from urllib.parse import urlencode
    query = urlencode({"event": "schedule", "created": ">=" + after, "per_page": 100})
    request = Request(f"https://api.github.com/repos/{repo}/actions/runs?{query}", headers=headers)
    with urlopen(request, timeout=20) as response:
        data = json.load(response)
    if data.get("total_count", 0) > 100:
        raise RuntimeError("Schedule results exceed one page; refusing an incomplete diagnosis")
    findings = check_expected_runs(now, data["workflow_runs"], branch)
    report = "## Analysis schedule diagnostics\n\n" + "\n".join(
        f"- {r['expected']} {r['mode']}: **{r['status']}** " + " ".join(r["runs"]) for r in findings)
    report += "\n\nThis check does not resend messages or dispatch analysis. A successful run is not proof of client receipt.\n"
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(report)
    return int(any(r["status"] in {"missing", "failed", "running_or_delayed"} for r in findings))


if __name__ == "__main__":
    sys.exit(main())
