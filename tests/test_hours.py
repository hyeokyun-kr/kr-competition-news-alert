"""운영 시간: 평일 08:00~19:00, 휴일 제외. 멈춤은 다음 운영일 08:00까지."""

from __future__ import annotations

from datetime import datetime

from newsalert.hours import Hours
from newsalert.model import KST

HOURS = Hours.from_config({"weekdays": [0, 1, 2, 3, 4], "start": "08:00", "end": "19:00", "holidays": ["2026-12-25"]})


def _at(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=KST)


def test_open_weekday_morning():
    assert HOURS.is_open(_at(11, 4, 8, 0))          # 수
    assert not HOURS.is_open(_at(11, 4, 7, 59))
    assert HOURS.is_open(_at(11, 4, 18, 59))
    assert not HOURS.is_open(_at(11, 4, 19, 0))
    assert not HOURS.is_open(_at(11, 4, 21, 0))


def test_closed_weekend_and_holiday():
    assert not HOURS.is_open(_at(11, 7, 10))         # 토
    assert not HOURS.is_open(_at(11, 8, 10))         # 일
    assert not HOURS.is_open(_at(12, 25, 10))        # 금, 휴일


def test_next_day_open_skips_weekend():
    assert HOURS.next_day_open(_at(11, 6, 18)) == _at(11, 9, 8)    # 금 → 월
    assert HOURS.next_day_open(_at(11, 4, 9)) == _at(11, 5, 8)     # 수 → 목


def test_next_day_open_skips_holiday():
    assert HOURS.next_day_open(_at(12, 24, 12)) == _at(12, 28, 8)  # 목 → (금 휴일·주말) → 월
