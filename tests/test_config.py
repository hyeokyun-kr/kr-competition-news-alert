"""설정 읽기: alert.yaml + 환경변수 > .env. 받는 사람·보내는 주소는 .env 에서, 값은 오류 문장에 넣지 않는다."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from newsalert.config import ConfigError, Env, find_home, load, merge_env, read_env_file, split_list

ROOT = Path(__file__).resolve().parents[1]


def _home(tmp_path: Path, env_text: str = "") -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    shutil.copytree(ROOT / "criteria", tmp_path / "criteria")
    if env_text:
        (tmp_path / ".env").write_text(env_text, encoding="utf-8")
    return tmp_path


def test_read_env_file_quotes_comments_and_export(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# 주석\nA='abc 123'\nexport B=\"x\"\nC=\n\nnot a line\nD = d \n"
                   "E=ssl   # 줄 끝 주석\nF=\"a # b\"  # 주석\nG=p#ss\n", encoding="utf-8")
    assert read_env_file(env) == {"A": "abc 123", "B": "x", "C": "", "D": "d", "E": "ssl", "F": "a # b", "G": "p#ss"}
    assert read_env_file(tmp_path / "none") == {}


def test_environment_variable_wins_over_file(tmp_path):
    (tmp_path / ".env").write_text("DEMO=file\nONLY_FILE=f\n", encoding="utf-8")
    env = Env(tmp_path, {"DEMO": "env", "EMPTY": "  "})
    assert env.get("DEMO") == "env" and env.get("ONLY_FILE") == "f"
    assert env.get("EMPTY") is None and env.get("MISSING", "d") == "d"


def test_missing_required_key_names_it_without_values(tmp_path):
    (tmp_path / ".env").write_text("SMTP_PASSWORD=hunter2\n", encoding="utf-8")
    with pytest.raises(ConfigError) as info:
        Env(tmp_path, {}).require("SMTP_USER")
    assert "SMTP_USER" in str(info.value) and "hunter2" not in str(info.value)


def test_split_list_and_merge_env(tmp_path):
    assert split_list(" a@x.example, b@x.example ;c@x.example,, ") == ["a@x.example", "b@x.example", "c@x.example"]
    env = Env(tmp_path, {"ALERT_TO": "a@x.example,b@x.example", "ALERT_FROM": "s@x.example", "ALERT_CC": "c@x.example"})
    merged = merge_env({"recipients": ["old@x.example"], "queries": ["공정위"]}, env)
    assert merged["recipients"] == ["a@x.example", "b@x.example"] and merged["cc"] == ["c@x.example"]
    assert merged["sender"] == "s@x.example" and merged["queries"] == ["공정위"] and "bcc" not in merged


def test_load_reads_repo_config_and_env_addresses(tmp_path):
    home = _home(tmp_path, "ALERT_FROM=alert@example.com\nALERT_TO=team@example.com, lead@example.com\n"
                           "ALERT_FROM_NAME=기사 알림 시험\n")
    settings = load(home, environ={})
    cfg = settings.alert
    assert cfg.sender == "alert@example.com" and cfg.recipients == ["team@example.com", "lead@example.com"]
    assert cfg.sender_name == "기사 알림 시험" and cfg.cc == () and cfg.bcc == ()
    assert [f"{t:%H:%M}" for t in cfg.send_times] == ["09:00", "12:00", "15:00"]
    assert f"{cfg.digest_at:%H:%M}" == "16:45" and f"{cfg.finish_by:%H:%M}" == "17:15" and f"{cfg.hours.end:%H:%M}" == "17:00"
    assert cfg.recent_days == 7 and cfg.daily_cap == 50 and cfg.bounce_wait_seconds == 90 and cfg.judge_chunk == 40
    assert cfg.subject_prefix == "공정거래 기사" and cfg.footer_name == "공정거래 기사 알림"
    assert {"공정위", "공정거래", "담합", "하도급", "약관법"} <= set(settings.raw["queries"])
    assert settings.raw["and_queries"] == ["불공정"] and "불공정" not in settings.raw["queries"]
    assert settings.paths["db"] == home / "data" / "alert.db" and settings.paths["preview_dir"] == home / "out" / "alert"
    assert settings.guide_path == home / "criteria" / "alert_judge.md" and settings.guide_path.exists()
    assert settings.outlets["yna.co.kr"] == "연합뉴스"


def test_load_without_recipients_or_sender_explains(tmp_path):
    home = _home(tmp_path)
    with pytest.raises(ConfigError, match="ALERT_TO"):
        load(home, environ={"ALERT_FROM": "a@example.com"})
    with pytest.raises(ConfigError, match="ALERT_FROM"):
        load(home, environ={"ALERT_TO": "a@example.com"})


def test_find_home_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert find_home(None, {}) == tmp_path.resolve()
    assert find_home(None, {"NEWSALERT_HOME": str(tmp_path / "h")}) == (tmp_path / "h").resolve()
    assert find_home(tmp_path / "x", {"NEWSALERT_HOME": "/elsewhere"}) == (tmp_path / "x").resolve()
