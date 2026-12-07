"""Resolve news windows from the scheduled cron identity, never runner time."""
import json
import os


PRIMARY_SCHEDULES = {
    "37 0 * * 1": ("pre_market_monday", "3", "short"),
    "37 0 * * 2-5": ("pre_market", "1", "ultra_short"),
    "17 10 * * 1-5": ("post_market", "3", "short"),
}
FALLBACK_SCHEDULES = {
    "47 0 * * 1": "37 0 * * 1",
    "57 0 * * 1": "37 0 * * 1",
    "47 0 * * 2-5": "37 0 * * 2-5",
    "57 0 * * 2-5": "37 0 * * 2-5",
    "27 10 * * 1-5": "17 10 * * 1-5",
    "47 10 * * 1-5": "17 10 * * 1-5",
}


def resolve_news_policy(event_name, schedule, days="3", profile="short"):
    if event_name == "schedule":
        schedule = FALLBACK_SCHEDULES.get(schedule, schedule)
        if schedule not in PRIMARY_SCHEDULES:
            raise ValueError("Unknown analysis schedule; refusing to infer mode from runner time")
        return PRIMARY_SCHEDULES[schedule]
    if not str(days).isdigit() or int(days) < 1:
        raise ValueError("NEWS_MAX_AGE_DAYS must be a positive integer")
    if profile not in {"ultra_short", "short", "medium", "long"}:
        raise ValueError("Invalid NEWS_STRATEGY_PROFILE")
    return "manual", str(int(days)), profile


def main():
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as stream:
        event = json.load(stream)
    mode, days, profile = resolve_news_policy(
        os.environ["GITHUB_EVENT_NAME"], event.get("schedule"),
        os.environ.get("NEWS_MAX_AGE_DAYS") or "3",
        os.environ.get("NEWS_STRATEGY_PROFILE") or "short",
    )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        stream.write(f"mode={mode}\ndays={days}\nprofile={profile}\n")
    print(f"News policy: mode={mode} days={days} profile={profile}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("## Analysis trigger\n\n")
            for key, value in (("event", os.environ["GITHUB_EVENT_NAME"]), ("schedule", event.get("schedule") or "manual"),
                               ("branch", os.environ.get("GITHUB_REF_NAME", "unknown")), ("commit", os.environ.get("GITHUB_SHA", "unknown")),
                               ("news mode", mode), ("news days", days), ("news profile", profile)):
                stream.write(f"- {key}: `{value}`\n")
            if os.environ["GITHUB_EVENT_NAME"] != "schedule":
                stream.write("\nManual branch selection does not change the default branch used by schedules.\n")


if __name__ == "__main__":
    main()
