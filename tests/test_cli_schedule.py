"""명령줄(별도 프로세스)과 launchd 예약 plist. 시험용 프로세스에는 이 컴퓨터의 키 환경변수를 넘기지 않는다."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from newsalert.config import LLM_ENV_KEYS, OPTIONAL_KEYS, REQUIRED_KEYS, load_yaml
from newsalert.schedule import AWAKE_LABEL, LABEL, build_awake_plist, build_plist, path_env

ROOT = Path(__file__).resolve().parents[1]


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(cwd), "PYTHONPATH": str(ROOT),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-m", "newsalert", *args], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=120)


def _home(tmp_path: Path) -> Path:
    for name in ("config", "criteria", "examples"):
        shutil.copytree(ROOT / name, tmp_path / name)
    return tmp_path


def test_cli_demo_writes_previews(tmp_path):
    home = _home(tmp_path)
    result = _cli("--home", str(home), "demo", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "기사 16건 → 주제 밖 2건, 소식 11건 → 수시 알림 7통 + 하루 모음 1통" in result.stdout
    assert len(list((home / "out" / "demo").glob("*.html"))) == 8


def test_cli_check_and_run_without_keys_explain(tmp_path):
    home = _home(tmp_path)
    (home / ".env").write_text("SMTP_PASSWORD=do-not-print-me\n", encoding="utf-8")
    result = _cli("check", cwd=home)                          # --home 없으면 지금 폴더
    assert result.returncode == 1
    assert "SMTP_PASSWORD: 있음" in result.stdout and "NAVER_CLIENT_ID: 없음(필수)" in result.stdout
    assert "do-not-print-me" not in result.stdout + result.stderr
    result = _cli("run", cwd=home)
    assert result.returncode == 2 and "ALERT_TO" in result.stderr


def test_plist_runs_module_every_ten_minutes():
    plist = build_plist(python="/usr/bin/python3", home="/repo", workdir="/home/user", log_dir="/logs",
                        path_env="/usr/bin")
    assert plist["Label"] == LABEL
    assert plist["StartInterval"] == 600 and "StartCalendarInterval" not in plist
    assert plist["ProgramArguments"] == ["/usr/bin/python3", "-m", "newsalert", "--home", "/repo", "run"]
    assert plist["WorkingDirectory"] == "/home/user" and plist["StandardErrorPath"] == "/logs/launchd.err.log"
    assert plist["EnvironmentVariables"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert path_env("/opt/tools/bin/claude").startswith("/opt/tools/bin:")


def test_awake_plist_keeps_mac_from_idle_sleep():
    plist = build_awake_plist()
    assert plist["Label"] == AWAKE_LABEL
    assert plist["ProgramArguments"] == ["/usr/bin/caffeinate", "-i"]
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True


def test_repo_config_keeps_addresses_out_and_env_example_lists_every_key():
    raw = load_yaml(ROOT / "config" / "alert.yaml")
    assert not {"sender", "sender_name", "recipients", "cc", "bcc"} & set(raw)   # 주소는 .env 에만
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    names = {line.split("=", 1)[0] for line in example.splitlines() if line and not line.startswith("#") and "=" in line}
    assert set(REQUIRED_KEYS) | set(OPTIONAL_KEYS) <= names
    assert set(LLM_ENV_KEYS) <= names
    assert all(line.split("=", 1)[1] == "" for line in example.splitlines()
               if line.split("=", 1)[0] in {"NAVER_CLIENT_SECRET", "SMTP_PASSWORD", "IMAP_PASSWORD", *LLM_ENV_KEYS})
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").split()
    assert {".env", "data/", "logs/", "out/"} <= set(ignored)


def test_schedule_outside_macos_explains(capsys):
    from newsalert.schedule import main as schedule_main
    for action in ("install", "uninstall", "run-now"):
        assert schedule_main(action, home=ROOT, platform="linux") == 1
    assert "cron" in capsys.readouterr().err
