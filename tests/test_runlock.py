"""동시 실행 방지 — 잠금 주인 프로세스가 살아 있으면 건너뛰고, 죽었거나 너무 오래 걸리면 인수한다."""

from __future__ import annotations

from datetime import datetime, timedelta

from newsalert.runlock import acquire, release
from newsalert.model import KST

NOW = datetime(2026, 10, 8, 13, 0, tzinfo=KST)
LIMIT = timedelta(hours=6)


def alive(*pids):
    return lambda pid: pid in pids


def test_runlock_acquires_blocks_and_releases(tmp_path):
    lock = tmp_path / "logs" / "run.lock"
    assert acquire(lock, now=NOW, stale_after=LIMIT, pid=111, is_alive=alive(111)) == "acquired"
    assert acquire(lock, now=NOW + timedelta(minutes=10), stale_after=LIMIT, pid=222, is_alive=alive(111)) == "busy"
    release(lock)
    assert not lock.exists()


def test_long_running_live_owner_is_still_busy(tmp_path):
    # 60시간 몰아서 수집하는 회차는 3시간 넘게 걸린다 — 시간만 보고 인수하면 같은 기사를 두 번 판정한다
    lock = tmp_path / "run.lock"
    acquire(lock, now=NOW, stale_after=LIMIT, pid=111, is_alive=alive(111))
    assert acquire(lock, now=NOW + timedelta(hours=3), stale_after=LIMIT, pid=222, is_alive=alive(111)) == "busy"


def test_dead_owner_is_taken_over_immediately(tmp_path):
    lock = tmp_path / "run.lock"
    acquire(lock, now=NOW, stale_after=LIMIT, pid=111, is_alive=alive(111))
    later = NOW + timedelta(minutes=10)
    assert acquire(lock, now=later, stale_after=LIMIT, pid=222, is_alive=alive()) == "stale"
    assert lock.read_text(encoding="utf-8") == f"222 {later.isoformat()}"


def test_hung_owner_is_taken_over_after_limit(tmp_path):
    lock = tmp_path / "run.lock"
    acquire(lock, now=NOW, stale_after=LIMIT, pid=111, is_alive=alive(111))
    assert acquire(lock, now=NOW + timedelta(hours=7), stale_after=LIMIT, pid=222, is_alive=alive(111)) == "stale"


def test_runlock_with_garbage_content_is_stale(tmp_path):
    lock = tmp_path / "run.lock"
    lock.write_text("???", encoding="utf-8")
    assert acquire(lock, now=NOW, stale_after=LIMIT, pid=222, is_alive=alive()) == "stale"
