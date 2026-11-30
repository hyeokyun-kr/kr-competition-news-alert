"""오프라인 시연: 지어낸 하루치 기사(examples/demo_day.json)를 10분 단위 회차로 돌려 메일 미리보기를 만든다.

키·네트워크·LLM 없이 돈다. LLM 자리에는 기사마다 미리 적어 둔 답을 내는 대본 판단기(scripted_runner)가 들어간다.
프롬프트는 실제와 같이 판단 지침 + 최근 소식(S 번호) + 새 기사(a 번호)로 만들고(judge.build_prompt),
대본 판단기는 그 프롬프트에서 S 번호를 읽어 같은 소식이면 same, 기준 사건이 보이면 follow_up 으로 답한다.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from newsalert.config import load_yaml
from newsalert.cycle import AlertConfig, Deps, run_once
from newsalert.judge import judge
from newsalert.model import KST, Article
from newsalert.store import AlertStore

DEMO_SENDER = "alert@example.com"
DEMO_RECIPIENTS = ["team@example.com"]


@dataclass
class DemoDay:
    day: date
    articles: list[Article]
    script: dict[str, dict]   # 제목 → 대본 답 {event, kind, urgent, follow, drop, reason}


def load_demo(path: Path) -> DemoDay:
    data = json.loads(path.read_text(encoding="utf-8"))
    day = date.fromisoformat(data["day"])
    articles, script = [], {}
    for n, item in enumerate(data["articles"], 1):
        hour, minute = (int(x) for x in item["time"].split(":"))
        article = Article(item_id=item["url"], title=item["title"], url=item["url"],
                          naver_url=item.get("naver_url") or "", outlet=item["outlet"],
                          published_at=datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST),
                          summary=item.get("summary", ""))
        if article.title in script:
            raise ValueError(f"제목이 겹칩니다(대본 판단기는 제목으로 찾음): {article.title}")
        articles.append(article)
        script[article.title] = item["judge"]
    return DemoDay(day=day, articles=articles, script=script)


def _sections(prompt: str) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """프롬프트 → ({사건 문장: 'S번호'}, [(a번호, 제목)])."""
    recent: dict[str, str] = {}
    fresh: list[tuple[str, str]] = []
    section = None
    for line in prompt.splitlines():
        if line.startswith("## "):
            section = "recent" if line.startswith("## 최근 보낸") else "new" if line.startswith("## 새 기사") else None
            continue
        parts = line.split(" | ")
        if section == "recent" and line.startswith("S") and len(parts) >= 3:
            recent[parts[2]] = parts[0]
        elif section == "new" and line.startswith("a") and len(parts) >= 4:
            fresh.append((parts[0], parts[3]))
    return recent, fresh


def scripted_runner(script: dict[str, dict]):
    """runner(prompt, schema) -> dict. 실제 LLM 대신 대본대로 답한다(시연·시험용)."""

    def runner(prompt: str, schema: dict) -> dict:
        recent, fresh = _sections(prompt)
        items = []
        for label, title in fresh:
            info = script[title]
            if info.get("drop"):
                items.append({"id": label, "decision": "drop", "ref": None, "group": "", "event": "",
                              "reason": info.get("reason", "주제 밖"), "kind": "news", "urgent": False})
                continue
            event = info["event"]
            if event in recent:
                decision, ref = "same", recent[event]
            elif info.get("follow") in recent:
                decision, ref = "follow_up", recent[info["follow"]]
            else:
                decision, ref = "new", None
            items.append({"id": label, "decision": decision, "ref": ref, "group": event, "event": event,
                          "reason": info.get("reason", ""), "kind": info.get("kind", "news"),
                          "urgent": bool(info.get("urgent"))})
        return {"items": items}

    return runner


def demo_config(home: Path, config_path: str | Path | None = None) -> AlertConfig:
    """config/alert.yaml(또는 --config) 그대로 + 가짜 주소. 차단 확인은 없으므로 기다리지 않는다."""
    path = Path(config_path) if config_path else home / "config" / "alert.yaml"
    raw = load_yaml(path if path.is_absolute() else home / path)
    return AlertConfig.from_config({**raw, "sender": DEMO_SENDER, "recipients": DEMO_RECIPIENTS, "cc": [], "bcc": [],
                                    "bounce_wait_seconds": 0})


def run_demo(home: Path, out_dir: Path, fixture: Path | None = None, *, guide: str | None = None,
             config_path: str | Path | None = None) -> tuple[list[tuple[datetime, object]], dict]:
    """→ ([(보낸 시각, 메일)], 요약). out_dir 에 메일마다 HTML 미리보기를 쓴다."""
    demo = load_demo(fixture or home / "examples" / "demo_day.json")
    cfg = demo_config(home, config_path)
    guide = guide if guide is not None else (home / "criteria" / "alert_judge.md").read_text(encoding="utf-8")
    runner = scripted_runner(demo.script)
    sent: list[tuple[datetime, object]] = []
    out_dir.mkdir(parents=True, exist_ok=True)
    tick = datetime.combine(demo.day, cfg.hours.start, tzinfo=KST)
    end = datetime.combine(demo.day, cfg.hours.end, tzinfo=KST)
    with tempfile.TemporaryDirectory() as tmp:
        store = AlertStore(Path(tmp) / "demo.db")
        while tick < end:
            now = tick

            def judge_fn(articles, recent, now=now):
                return judge(articles, recent, guide=guide, runner=runner, now=now)

            deps = Deps(store=store, fetch=lambda s, u: [a for a in demo.articles if s <= a.published_at < u],
                        judge=judge_fn, send=lambda msg, now=now: sent.append((now, msg)),
                        bounced=lambda ids: set(), notify=print, sleep=lambda seconds: None,
                        clock=lambda now=now: now)
            run_once(now, cfg, deps)
            tick += timedelta(minutes=10)
        rows = store.judged_rows()
        stories = len({story for _, decision, story in rows if decision in ("new", "follow_up")})
        store.close()
    for n, (at, msg) in enumerate(sent, 1):
        kind = "digest" if "모음]" in msg["Subject"] else "alert"
        (out_dir / f"{n:02d}_{at:%H%M}_{kind}.html").write_text(msg.get_body(("html",)).get_content(), encoding="utf-8")
    summary = {"articles": len(demo.articles), "dropped": sum(d == "drop" for _, d, _ in rows), "stories": stories,
               "alerts": sum("모음]" not in m["Subject"] for _, m in sent),
               "digests": sum("모음]" in m["Subject"] for _, m in sent)}
    return sent, summary
