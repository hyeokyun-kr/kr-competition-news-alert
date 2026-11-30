"""운영 시간. 운영 시간 밖(밤·주말·휴일)에 나온 기사는 다음 운영일 첫 회차가 묶어 보낸다."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from newsalert.model import KST


def hm(text: str) -> time:
    """'08:30' → time(8, 30)."""
    hour, minute = str(text).split(":")
    return time(int(hour), int(minute))


@dataclass(frozen=True)
class Hours:
    weekdays: frozenset[int]  # 월=0
    start: time
    end: time
    holidays: frozenset[date]

    @classmethod
    def from_config(cls, data: dict) -> "Hours":
        return cls(
            weekdays=frozenset(int(d) for d in data.get("weekdays", [0, 1, 2, 3, 4])),
            start=hm(data.get("start", "08:00")),
            end=hm(data.get("end", "19:00")),
            holidays=frozenset(date.fromisoformat(str(d)) for d in data.get("holidays") or []),
        )

    def _workday(self, day: date) -> bool:
        return day.weekday() in self.weekdays and day not in self.holidays

    def is_open(self, now: datetime) -> bool:
        local = now.astimezone(KST)
        return self._workday(local.date()) and self.start <= local.time() < self.end

    def closing_within(self, now: datetime, span: timedelta) -> bool:
        """오늘 운영 끝까지 span 이하로 남았나(마지막 회차에서 남은 소식을 다 보내려고)."""
        local = now.astimezone(KST)
        return datetime.combine(local.date(), self.end, tzinfo=KST) - local <= span

    def next_day_open(self, now: datetime) -> datetime:
        """오늘 다음 날부터 첫 운영일의 시작 시각."""
        day = now.astimezone(KST).date() + timedelta(days=1)
        while not self._workday(day):
            day += timedelta(days=1)
        return datetime.combine(day, self.start, tzinfo=KST)
