"""Scheduled news policy is independent of dispatch delays and runner clocks."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from scripts.resolve_news_policy import FALLBACK_SCHEDULES, main, resolve_news_policy
from src.config import Config


@pytest.mark.parametrize("cron,expected", [
    ("37 0 * * 1", ("pre_market_monday", "3", "short")),
    ("37 0 * * 2-5", ("pre_market", "1", "ultra_short")),
    ("17 10 * * 1-5", ("post_market", "3", "short")),
])
def test_scheduled_policy_ignores_manual_variables(cron, expected):
    assert resolve_news_policy("schedule", cron, "30", "long") == expected


def test_manual_policy_and_invalid_schedule():
    assert resolve_news_policy("workflow_dispatch", None, "7", "medium") == ("manual", "7", "medium")
    with pytest.raises(ValueError):
        resolve_news_policy("schedule", "unknown")
    with pytest.raises(ValueError):
        resolve_news_policy("workflow_dispatch", None, "3\nKEY=bad", "short")


def test_script_reads_event_identity(tmp_path, monkeypatch):
    event, output = tmp_path / "event.json", tmp_path / "output"
    event.write_text('{"schedule":"37 0 * * 2-5"}', encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    main()
    assert output.read_text(encoding="utf-8") == "mode=pre_market\ndays=1\nprofile=ultra_short\n"


def test_workflow_has_unique_required_mappings():
    workflow = yaml.safe_load(Path(".github/workflows/00-daily-analysis.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["analyze"]["steps"]
    env = next(s["env"] for s in steps if s.get("name") == "执行股票分析")
    keys = ("NEWS_MAX_AGE_DAYS NEWS_STRATEGY_PROFILE ENABLE_FUNDAMENTAL_PIPELINE "
            "FUNDAMENTAL_STAGE_TIMEOUT_SECONDS FUNDAMENTAL_FETCH_TIMEOUT_SECONDS FUNDAMENTAL_RETRY_MAX "
            "ENABLE_CHIP_DISTRIBUTION ENABLE_REALTIME_TECHNICAL_INDICATORS WECHAT_MAX_BYTES REPORT_SUMMARY_ONLY").split()
    assert set(keys) <= env.keys()
    assert "secrets.MODELFLARE_KEY" in env["MODELFLARE_KEY"]
    assert "secrets.WECHAT_WEBHOOK_URL" in env["WECHAT_WEBHOOK_URL"]
    # PyYAML's YAML 1.1 loader interprets 'on' as True.
    triggers = workflow.get("on", workflow.get(True))
    assert [s["cron"] for s in triggers["schedule"]] == ["37 0 * * 1", "37 0 * * 2-5", "17 10 * * 1-5", *FALLBACK_SCHEDULES]


def test_config_defaults_and_variables():
    with patch.dict(os.environ, {}, clear=True), patch("src.config.setup_env"):
        config = Config._load_from_env()
    assert (config.fundamental_stage_timeout_seconds, config.fundamental_fetch_timeout_seconds,
            config.fundamental_retry_max, config.wechat_max_bytes) == (20, 10, 1, 4000)
    values = {"ENABLE_CHIP_DISTRIBUTION": "false", "ENABLE_REALTIME_TECHNICAL_INDICATORS": "false",
              "ENABLE_FUNDAMENTAL_PIPELINE": "false", "REPORT_SUMMARY_ONLY": "true", "WECHAT_MAX_BYTES": "3990",
              "NEWS_MAX_AGE_DAYS": "1", "NEWS_STRATEGY_PROFILE": "ultra_short"}
    with patch.dict(os.environ, values, clear=True), patch("src.config.setup_env"):
        config = Config._load_from_env()
    assert not config.enable_chip_distribution and not config.enable_realtime_technical_indicators
    assert not config.enable_fundamental_pipeline
    assert config.report_summary_only and config.wechat_max_bytes == 3990
    assert config.news_max_age_days == 1 and config.news_strategy_profile == "ultra_short"
