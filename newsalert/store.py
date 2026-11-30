"""수시 알림 상태(SQLite). 판단한 기사·소식·보낸 메일·마지막 확인 시각. 시각은 ISO 문자열(KST)로 둔다."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

from newsalert.model import KST, Article, Decision, Mail, Story

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS judged (
    item_id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, naver_url TEXT NOT NULL, outlet TEXT NOT NULL,
    published_at TEXT NOT NULL, decision TEXT NOT NULL, story_id INTEGER, reason TEXT NOT NULL, judged_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stories (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, event TEXT NOT NULL, title TEXT NOT NULL,
    url TEXT NOT NULL, naver_url TEXT NOT NULL, outlet TEXT NOT NULL, published_at TEXT NOT NULL,
    follow_up INTEGER NOT NULL, link_ok INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL, sent_at TEXT, kind TEXT NOT NULL DEFAULT 'news', urgent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS mails (
    id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL, subject TEXT NOT NULL, sent_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'checking', thread_index TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'alert'
);
CREATE TABLE IF NOT EXISTS mail_stories (mail_id INTEGER NOT NULL, story_id INTEGER NOT NULL);
"""
_STORY_COLS = ("id, event, title, naver_url, outlet, published_at, follow_up, link_ok, status, created_at, sent_at, "
               "kind, urgent, url")


def _iso(value: datetime) -> str:
    return value.astimezone(KST).isoformat()


def _dt(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _day_range(day: date) -> tuple[str, str]:
    start = datetime.combine(day, datetime.min.time(), tzinfo=KST)
    return _iso(start), _iso(start + timedelta(days=1))


class AlertStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path))
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # meta
    def _get(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: str) -> None:
        self._db.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                         (key, value))
        self._db.commit()

    def get_time(self, key: str) -> datetime | None:
        return _dt(self._get(key))

    def set_time(self, key: str, value: datetime | None) -> None:
        if value is None:
            self._db.execute("DELETE FROM meta WHERE key = ?", (key,))
            self._db.commit()
        else:
            self._set(key, _iso(value))

    def get_int(self, key: str) -> int:
        return int(self._get(key) or 0)

    def set_int(self, key: str, value: int) -> None:
        self._set(key, str(value))

    # 기사
    def judged_ids(self, ids: Iterable[str]) -> set[str]:
        wanted = list(dict.fromkeys(ids))
        found: set[str] = set()
        for i in range(0, len(wanted), 500):
            chunk = wanted[i:i + 500]
            marks = ",".join("?" * len(chunk))
            found |= {r[0] for r in self._db.execute(f"SELECT item_id FROM judged WHERE item_id IN ({marks})", chunk)}
        return found

    def record_judged(self, article: Article, decision: Decision, story_id: int | None, *, now: datetime) -> None:
        self._db.execute(
            "INSERT OR REPLACE INTO judged VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (article.item_id, article.title, article.url, article.naver_url, article.outlet,
             _iso(article.published_at), decision.decision, story_id, decision.reason, _iso(now)))
        self._db.commit()

    def judged_rows(self) -> list[tuple[str, str, int | None]]:
        """(item_id, decision, story_id) — 판단 기록 점검·재현용. same 의 story_id 는 기준 소식."""
        return [tuple(r) for r in self._db.execute(
            "SELECT item_id, decision, story_id FROM judged ORDER BY judged_at, rowid")]

    # 소식
    def add_story(self, rep: Article, *, event: str, follow_up: bool, now: datetime, kind: str = "news",
                  urgent: bool = False) -> int:
        cur = self._db.execute(
            "INSERT INTO stories(item_id, event, title, url, naver_url, outlet, published_at, follow_up, created_at,"
            " kind, urgent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rep.item_id, event, rep.title, rep.url, rep.naver_url, rep.outlet, _iso(rep.published_at),
             int(follow_up), _iso(now), kind, int(urgent)))
        self._db.commit()
        return int(cur.lastrowid)

    def _stories(self, where: str, args: tuple = ()) -> list[Story]:
        rows = self._db.execute(f"SELECT {_STORY_COLS} FROM stories WHERE {where} ORDER BY id", args).fetchall()
        return [Story(id=r[0], event=r[1], title=r[2], naver_url=r[3], outlet=r[4], published_at=_dt(r[5]),
                      follow_up=bool(r[6]), link_ok=bool(r[7]), status=r[8], created_at=_dt(r[9]), sent_at=_dt(r[10]),
                      kind=r[11], urgent=bool(r[12]), url=r[13])
                for r in rows]

    def set_title(self, story_id: int, title: str) -> None:
        """언론사가 제목을 바꿨을 때 — 메일 줄과 검색 링크가 지금 제목을 쓰게."""
        self._db.execute("UPDATE stories SET title = ? WHERE id = ?", (title, story_id))
        self._db.commit()

    def recent_stories(self, since: datetime) -> list[Story]:
        """비교 대상: since 이후 만들었거나 보낸 것 + 아직 못 보낸 것 전부."""
        return self._stories("status = 'pending' OR created_at >= ? OR sent_at >= ?", (_iso(since), _iso(since)))

    def pending_stories(self) -> list[Story]:
        return self._stories("status = 'pending'")

    def sent_stories_on(self, day: date) -> list[Story]:
        start, end = _day_range(day)
        return self._stories("status = 'sent' AND sent_at >= ? AND sent_at < ?", (start, end))

    # 메일
    def add_mail(self, message_id: str, subject: str, story_ids: list[int], *, now: datetime,
                 thread_index: str = "", kind: str = "alert") -> int:
        cur = self._db.execute("INSERT INTO mails(message_id, subject, sent_at, thread_index, kind) VALUES (?, ?, ?, ?, ?)",
                               (message_id, subject, _iso(now), thread_index, kind))
        mail_id = int(cur.lastrowid)
        self._db.executemany("INSERT INTO mail_stories VALUES (?, ?)", [(mail_id, s) for s in story_ids])
        self._db.commit()
        return mail_id

    def _story_ids(self, mail_id: int) -> list[int]:
        return [r[0] for r in self._db.execute("SELECT story_id FROM mail_stories WHERE mail_id = ?", (mail_id,))]

    def mark_mail_ok(self, mail_id: int, *, now: datetime) -> None:
        self._db.execute("UPDATE mails SET status = 'ok' WHERE id = ?", (mail_id,))
        self._db.executemany("UPDATE stories SET status = 'sent', sent_at = ? WHERE id = ?",
                             [(_iso(now), s) for s in self._story_ids(mail_id)])
        self._db.commit()

    def mark_mail_blocked(self, mail_id: int) -> None:
        """차단된 메일의 소식은 다시 보낼 예정으로 되돌리고, 다음부터 링크 없이 싣는다."""
        self._db.execute("UPDATE mails SET status = 'blocked' WHERE id = ?", (mail_id,))
        self._db.executemany("UPDATE stories SET status = 'pending', sent_at = NULL, link_ok = 0 WHERE id = ?",
                             [(s,) for s in self._story_ids(mail_id)])
        self._db.commit()

    def _mails(self, where: str, args: tuple) -> list[Mail]:
        rows = self._db.execute(f"SELECT id, message_id, subject, sent_at, status, thread_index, kind FROM mails "
                                f"WHERE {where} ORDER BY id", args).fetchall()
        return [Mail(id=r[0], message_id=r[1], subject=r[2], sent_at=_dt(r[3]), status=r[4], thread_index=r[5] or "",
                     kind=r[6] or "alert")
                for r in rows]

    def mails_on(self, day: date, kind: str | None = None) -> list[Mail]:
        """그날 메일. kind 를 주면 그 종류(alert·digest)만 — 차단 횟수는 종류와 상관없이 센다."""
        start, end = _day_range(day)
        if kind is None:
            return self._mails("sent_at >= ? AND sent_at < ?", (start, end))
        return self._mails("sent_at >= ? AND sent_at < ? AND kind = ?", (start, end, kind))

    def unchecked_mails(self) -> list[Mail]:
        """보낸 뒤 차단 확인을 못 마친 메일(확인 대기 중 컴퓨터가 꺼진 경우)."""
        return self._mails("status = 'checking'", ())

    def mails_to_recheck(self, since: datetime) -> list[Mail]:
        return self._mails("status = 'ok' AND sent_at >= ?", (_iso(since),))

    def chain_on(self, day: date) -> tuple[list[str], str | None]:
        """그날 받은 사람에게 간 수시 알림(막힌 것 제외)의 Message-ID 순서와, 그날 첫 메일의 Thread-Index(없으면 None).

        하루 모음(digest)은 따로 가는 메일이라 대화에 넣지 않는다."""
        start, end = _day_range(day)
        mails = self._mails("status != 'blocked' AND kind = 'alert' AND sent_at >= ? AND sent_at < ?", (start, end))
        return [m.message_id for m in mails], (mails[0].thread_index or None) if mails else None

    def last_delivered_mail(self) -> Mail | None:
        """가장 최근에 받은 사람에게 간 수시 알림(막힌 것·하루 모음 제외) — 다음 메일 첫 줄 시간대의 시작."""
        row = self._db.execute("SELECT id FROM mails WHERE status != 'blocked' AND kind = 'alert' "
                               "ORDER BY sent_at DESC, id DESC LIMIT 1").fetchone()
        return self._mails("id = ?", (row[0],))[0] if row else None
