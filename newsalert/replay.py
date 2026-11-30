"""재현 점검: 지난 하루 기사를 10분 단위로 판단에 넣어 보고, 사람이 묶은 사건과 견준다.

  newsalert replay <기사.json> <사건.json> [--report 보고서.md]     # 실제 LLM(claude) 판단 — 호출 비용이 든다

기사.json: {"items": [{"title", "url", "outlet", "time": "2026-11-05 09:12", "naver_url": ""(있으면 네이버 뉴스 주소)}]}
사건.json: {"events": {사건 이름: [기사 번호(1부터)]}} — 사람이 판단한 정답. 모든 기사가 한 사건에 들어 있어야 한다.
메일은 보내지 않는다(임시 DB). 채점: ① 같은 사건을 두 번 이상 보냄 ② 다른 사건에 묶여 안 나감 ③ LLM 이 뺀 사건.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable

from newsalert.cycle import AlertConfig, Deps, run_once
from newsalert.hours import Hours
from newsalert.model import KST, Article
from newsalert.store import AlertStore


def score(rows: list[tuple[str, str, int | None]], hand: dict[str, str], order: list[str]) -> dict:
    """rows: (item_id, decision, story_id). 소식의 주인 = 그 소식으로 처음 묶인 기사의 사람 사건."""
    rank = {item: i for i, item in enumerate(order)}
    members: dict[int, list[str]] = {}
    for item, decision, story in rows:
        if decision in ("new", "follow_up"):
            members.setdefault(story, []).append(item)
    owner = {story: hand[min(items, key=rank.__getitem__)] for story, items in members.items()}
    owned: dict[str, int] = {}
    for event in owner.values():
        owned[event] = owned.get(event, 0) + 1
    by_event: dict[str, list[tuple[str, str, int | None]]] = {}
    for row in sorted(rows, key=lambda r: rank[r[0]]):
        by_event.setdefault(hand[row[0]], []).append(row)
    dropped, merged = [], {}
    for event, event_rows in by_event.items():
        if all(decision == "drop" for _, decision, _ in event_rows):
            dropped.append(event)
        elif not owned.get(event):
            merged[event] = sorted({owner[s] for _, _, s in event_rows if s in owner})
    return {"stories": len(members), "duplicates": {e: n for e, n in owned.items() if n > 1},
            "merged": merged, "dropped": dropped, "members": members, "owner": owner}


def parse_time(text: str) -> datetime:
    value = datetime.fromisoformat(str(text).strip().replace("/", "-"))
    return value if value.tzinfo else value.replace(tzinfo=KST)


def load_articles(path: Path) -> list[Article]:
    items = json.loads(path.read_text(encoding="utf-8"))["items"]
    return [Article(item_id=f"#{n} {item['url']}", title=item["title"], url=item["url"],
                    naver_url=item.get("naver_url") or "", outlet=item["outlet"],
                    published_at=parse_time(item["time"]), summary=item.get("summary", ""))
            for n, item in enumerate(items, 1)]


def load_events(path: Path, articles: list[Article]) -> dict[str, str]:
    """{item_id: 사건 이름}. 빠진 기사·없는 번호가 있으면 오류."""
    events = json.loads(path.read_text(encoding="utf-8"))["events"]
    hand = {}
    for name, numbers in events.items():
        for n in numbers:
            if not 1 <= int(n) <= len(articles):
                raise ValueError(f"사건 '{name}' 의 기사 번호 {n} 이 없습니다")
            hand[articles[int(n) - 1].item_id] = name
    missing = [n for n, a in enumerate(articles, 1) if a.item_id not in hand]
    if missing:
        raise ValueError(f"사건에 들어 있지 않은 기사 번호: {missing[:10]}")
    return hand


def replay(articles: list[Article], cfg: AlertConfig, judge_for: Callable[[datetime], Callable],
           *, tick_minutes: int = 10) -> tuple[list[tuple[str, str, int | None]], list, int]:
    """첫 기사 날 08:00부터 tick_minutes 마다 한 회차. → (판단 기록, 메일들, 판단 호출 수).

    마지막 회차는 '마지막 기사 + 한 칸'과 '설정의 운영 끝 바로 전 회차' 중 늦은 쪽이라, 마감 회차(남은 소식)와
    하루 모음까지 나간다. 운영 시간 밖에 나온 기사도 보도록 그날은 00:00부터 연다.
    judge_for(now) 는 그 회차의 판단 함수(articles, recent) -> decisions 를 돌려준다."""
    step = timedelta(minutes=tick_minutes)
    day = min(a.published_at for a in articles).astimezone(KST).date()
    tick = datetime.combine(day, datetime.min.time(), tzinfo=KST) + timedelta(hours=8)
    end = max(max(a.published_at for a in articles) + step,
              datetime.combine(day, cfg.hours.end, tzinfo=KST) - step)
    close = (end + step).time() if (end + step).date() == day else time.max
    hours = Hours(weekdays=frozenset(range(7)), start=time(0, 0), end=close, holidays=frozenset())
    cfg = replace(cfg, hours=hours, first_run_hours=24, bounce_wait_seconds=0, finish_by=None)
    sent: list = []
    calls = [0]
    with tempfile.TemporaryDirectory() as tmp:
        store = AlertStore(Path(tmp) / "replay.db")
        while tick <= end:
            judge_fn = judge_for(tick)

            def counted(arts, recent, judge_fn=judge_fn):
                calls[0] += 1
                return judge_fn(arts, recent)

            deps = Deps(store=store, fetch=lambda s, u: [a for a in articles if s <= a.published_at < u],
                        judge=counted, send=sent.append, bounced=lambda ids: set(), notify=print,
                        sleep=lambda seconds: None, clock=lambda tick=tick: tick)
            run_once(tick, cfg, deps)
            tick += timedelta(minutes=tick_minutes)
        rows = store.judged_rows()
        store.close()
    return rows, sent, calls[0]


def report_text(articles: list[Article], hand: dict[str, str], rows, sent, calls: int) -> str:
    result = score(rows, hand, [a.item_id for a in articles])
    title = {a.item_id: a.title for a in articles}
    day = min(a.published_at for a in articles).astimezone(KST)
    lines = [
        f"# 재현 점검 ({day:%m/%d} 기사 {len(articles)}건, 사람 판단 사건 {len(set(hand.values()))}개)", "",
        f"- 실행: {datetime.now(KST):%Y-%m-%d %H:%M}, 판단 호출 {calls}번",
        f"- 결과: 메일 {len(sent)}통, 소식 {result['stories']}건",
        f"- ① 같은 사건을 두 번 이상 보냄: {len(result['duplicates'])}개 사건 (사건당 소식 수 {result['duplicates']})",
        f"- ② 다른 사건에 묶여 안 나감: {len(result['merged'])}개 사건",
        f"- ③ 주제 밖으로 뺀 사건: {len(result['dropped'])}개", "",
        "## ① 두 번 이상 보낸 사건",
    ]
    for event in result["duplicates"]:
        lines.append(f"- {event}")
        for story, items in result["members"].items():
            if result["owner"][story] == event:
                lines.append(f"  - 소식 {story}: " + " / ".join(title[i][:40] for i in items))
    lines += ["", "## ② 다른 사건에 묶인 사건"]
    lines += [f"- {event} → {', '.join(into)}" for event, into in result["merged"].items()] or ["- 없음"]
    lines += ["", "## ③ 뺀 사건"]
    lines += [f"- {event}" for event in result["dropped"]] or ["- 없음"]
    lines += ["", "## 보낸 메일 제목"] + [f"- {m['Subject']}" for m in sent]
    return "\n".join(lines) + "\n"
