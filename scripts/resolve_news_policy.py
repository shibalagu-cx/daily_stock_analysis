"""Resolve news windows from the scheduled cron identity, never runner time."""
import json
import os


def resolve_news_policy(event_name, schedule, days="3", profile="short"):
    policies = {
        "37 0 * * 1": ("pre_market_monday", "3", "short"),
        "37 0 * * 2-5": ("pre_market", "1", "ultra_short"),
        "17 10 * * 1-5": ("post_market", "3", "short"),
    }
    if event_name == "schedule":
        if schedule not in policies:
            raise ValueError("Unknown analysis schedule; refusing to infer mode from runner time")
        return policies[schedule]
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


if __name__ == "__main__":
    main()
