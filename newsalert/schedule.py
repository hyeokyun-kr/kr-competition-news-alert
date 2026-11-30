"""macOS launchd 예약: 10분마다 `newsalert run` 을 돌린다(운영 시간 밖이면 그 회차는 바로 끝난다).

  newsalert schedule install [--keep-awake]   등록(또는 갱신). --keep-awake 는 잠자기(유휴) 막기도 함께
  newsalert schedule print                    plist 만 출력
  newsalert schedule run-now                  지금 한 번 launchd 로 실행
  newsalert schedule uninstall                해제(잠자기 막기도 함께)

작업 폴더(WorkingDirectory)와 로그는 홈 폴더 아래에 둔다 — 외장 디스크 경로면 launchd 가 실행 준비 단계에서 실패할 수 있다.
잠자기 중 놓친 회차는 깨어난 뒤 다음 회차가 그 기간을 메운다. Linux 는 README 의 cron 예시를 쓴다.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "io.github.hyeokyun-kr.news-alert"
AWAKE_LABEL = "io.github.hyeokyun-kr.news-alert-awake"
INTERVAL_SECONDS = 600


def build_plist(*, python: str, home: str, workdir: str, log_dir: str, path_env: str,
                interval_seconds: int = INTERVAL_SECONDS) -> dict:
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "newsalert", "--home", home, "run"],
        "WorkingDirectory": workdir,
        "StartInterval": interval_seconds,
        "StandardOutPath": f"{log_dir}/launchd.out.log",
        "StandardErrorPath": f"{log_dir}/launchd.err.log",
        "EnvironmentVariables": {"PATH": path_env, "PYTHONIOENCODING": "utf-8", "LANG": "ko_KR.UTF-8",
                                 "PYTHONDONTWRITEBYTECODE": "1"},
        "ProcessType": "Background",
    }


def build_awake_plist() -> dict:
    """잠자기(유휴) 막기. 화면은 꺼져도 되고, 덮개를 닫으면 잠든다(macOS 가 막을 수 없음)."""
    return {"Label": AWAKE_LABEL, "ProgramArguments": ["/usr/bin/caffeinate", "-i"], "RunAtLoad": True,
            "KeepAlive": True, "ProcessType": "Background"}


def log_dir(user_home: Path) -> Path:
    return user_home / "Library" / "Logs" / "news-alert"


def plist_path(user_home: Path, label: str = LABEL) -> Path:
    return user_home / "Library" / "LaunchAgents" / f"{label}.plist"


def path_env(claude: str | None) -> str:
    dirs = [str(Path(claude).parent)] if claude else []
    return ":".join([*dirs, "/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def find_claude(home: Path) -> str | None:
    """CLAUDE_BIN(.env·환경변수)이 있으면 그것, 없으면 PATH 의 claude."""
    from newsalert.config import Env

    return shutil.which(Env(home).get("CLAUDE_BIN") or "claude")


def main(action: str, *, home: Path, keep_awake: bool = False, platform: str = sys.platform) -> int:
    user_home = Path.home()
    logs = log_dir(user_home)
    claude = find_claude(home)
    plist = build_plist(python=sys.executable, home=str(home), workdir=str(user_home), log_dir=str(logs),
                        path_env=path_env(claude))
    domain, target = f"gui/{os.getuid()}", plist_path(user_home)
    awake = plist_path(user_home, AWAKE_LABEL)

    if action == "print":
        sys.stdout.write(plistlib.dumps(plist).decode())
        return 0
    if action not in ("install", "uninstall", "run-now"):
        raise ValueError(f"모르는 동작: {action}")
    if platform != "darwin":
        print("launchd 는 macOS 에만 있습니다. Linux 는 README 의 cron 예시를 쓰세요.", file=sys.stderr)
        return 1
    if action == "uninstall":
        for label, path in ((LABEL, target), (AWAKE_LABEL, awake)):
            _launchctl("bootout", f"{domain}/{label}")
            path.unlink(missing_ok=True)
        print("예약(과 잠자기 막기)을 해제했습니다.")
        return 0
    if action == "run-now":
        result = _launchctl("kickstart", f"{domain}/{LABEL}")
        print(result.stderr.strip() or f"실행 요청됨 — {logs}/launchd.*.log 와 logs/alert.log 를 확인하세요")
        return result.returncode
    if not claude:
        print("경고: claude 명령을 찾지 못했습니다(CLAUDE_BIN 확인) — LLM 판단 단계가 실패합니다.", file=sys.stderr)
    logs.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(plistlib.dumps(plist))
    _launchctl("bootout", f"{domain}/{LABEL}")
    result = _launchctl("bootstrap", domain, str(target))
    if result.returncode != 0:
        print(f"등록 실패: {result.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"등록됨: {target}\n10분마다 실행(운영 시간은 config/alert.yaml hours)")
    if keep_awake:
        awake.write_bytes(plistlib.dumps(build_awake_plist()))
        _launchctl("bootout", f"{domain}/{AWAKE_LABEL}")
        result = _launchctl("bootstrap", domain, str(awake))
        if result.returncode != 0:
            print(f"잠자기 막기 등록 실패: {result.stderr.strip()}", file=sys.stderr)
            return 1
        print("잠자기 막기 켬(caffeinate -i) — 전원 연결, 덮개는 열어 두세요. 해제: newsalert schedule uninstall")
    return 0
