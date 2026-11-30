"""동시 실행 방지. 예약 실행기가 이전 회차 실행 중에 다시 부를 수 있다.

잠금 파일에는 'pid 시각' 을 적는다. 주인 프로세스가 살아 있으면 오래 걸려도 기다리고(밤새 쌓인 기사를 판단하는
첫 회차는 오래 걸린다), 죽었으면 바로 인수한다. 살아 있어도 stale_after 를 넘기면 멈춘 것으로 보고 인수한다.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire(
    path: Path,
    *,
    now: datetime,
    stale_after: timedelta,
    pid: int | None = None,
    is_alive: Callable[[int], bool] = _pid_alive,
) -> str:
    """'acquired' | 'stale'(죽었거나 멈춘 회차의 잠금을 인수) | 'busy'(이전 회차 실행 중)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    status = "acquired"
    if path.exists():
        owner, held_since = None, None
        try:
            owner_text, stamp = path.read_text(encoding="utf-8").strip().split(" ", 1)
            owner, held_since = int(owner_text), datetime.fromisoformat(stamp)
        except ValueError:
            pass
        if owner is not None and is_alive(owner) and now - held_since < stale_after:
            return "busy"
        status = "stale"
    path.write_text(f"{pid if pid is not None else os.getpid()} {now.isoformat()}", encoding="utf-8")
    return status


def release(path: Path) -> None:
    path.unlink(missing_ok=True)
