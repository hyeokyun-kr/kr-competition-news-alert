"""LLM 판단: 새 기사마다 주제에 맞나, 최근 보낸 소식과 같은가, 같은 사건의 새 국면인가.

같은 소식이라도 언론사마다 제목이 달라 제목 비교로는 못 묶는다(한 사건에 제목 24개가 나온 적이 있다).
그래서 LLM 이 최근 보낸 소식 목록과 견준다. 기사는 a1..aN, 소식은 S<번호> 로 보여 주고, 답은 SCHEMA 형식 JSON 으로 받는다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from newsalert.model import KINDS, KST, Article, Decision, Story, clean_text

DECISIONS = ("drop", "same", "follow_up", "new")
SUMMARY_CHARS = 120

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "decision": {"type": "string", "enum": list(DECISIONS)},
                    "ref": {"type": ["string", "null"]},
                    "group": {"type": "string"},
                    "event": {"type": "string"},
                    "reason": {"type": "string"},
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "urgent": {"type": "boolean"},
                },
                "required": ["id", "decision", "ref", "group", "event", "reason", "kind", "urgent"],
            },
        }
    },
    "required": ["items"],
}


class JudgeError(RuntimeError):
    """LLM 호출 실패 또는 답 형식 오류."""


def _when(value: datetime) -> str:
    return value.astimezone(KST).strftime("%m/%d %H:%M")


def _line(text: str) -> str:
    return clean_text(" ".join((text or "").split()))


def build_prompt(guide: str, articles: list[Article], recent: list[Story], now: datetime) -> str:
    stories = [
        f"S{s.id} | {_when(s.sent_at or s.created_at)} | {_line(s.event)} | 대표 제목: {_line(s.title)}"
        + (" | 후속" if s.follow_up else "")
        for s in recent
    ] or ["(없음)"]
    items = [
        f"a{i} | {_when(a.published_at)} | {_line(a.outlet)} | {_line(a.title)} | 요약: {_line(a.summary)[:SUMMARY_CHARS]}"
        for i, a in enumerate(articles, 1)
    ]
    return "\n".join([
        guide.rstrip(), "",
        f"## 지금\n{_when(now)} (한국 시각)", "",
        "## 최근 보낸(또는 보낼) 소식", *stories, "",
        f"## 새 기사 ({len(articles)}건)", *items, "",
        "새 기사마다 하나씩, 모든 a 번호에 대해 답하라.",
    ])


def _ref_number(ref) -> int | None:
    text = str(ref or "").strip().upper().removeprefix("S")
    return int(text) if text.isdigit() else None


def parse_decisions(output: dict, articles: list[Article], recent_ids: set[int]) -> list[Decision]:
    items = output.get("items") if isinstance(output, dict) else None
    if not isinstance(items, list):
        raise JudgeError("items 배열이 없습니다")
    by_label = {f"a{i}": a for i, a in enumerate(articles, 1)}
    found: dict[str, Decision] = {}
    for raw in items:
        if not isinstance(raw, dict):
            raise JudgeError("판단 항목 형식이 다릅니다")
        label = str(raw.get("id") or "")
        if label not in by_label:
            raise JudgeError(f"입력에 없는 기사 번호: {label}")
        if label in found:
            raise JudgeError(f"중복 판단: {label}")
        decision = raw.get("decision")
        if decision not in DECISIONS:
            raise JudgeError(f"{label}: decision 값이 다릅니다")
        ref = _ref_number(raw.get("ref"))
        if decision in ("same", "follow_up") and ref not in recent_ids:
            decision, ref = "new", None  # 기준 소식이 없으면 놓치지 않게 새 소식으로
        if decision in ("new", "drop"):
            ref = None
        article = by_label[label]
        kind = raw.get("kind") if raw.get("kind") in KINDS else "news"   # 모르는 값·빠짐은 새 소식 구역으로
        found[label] = Decision(
            item_id=article.item_id, decision=decision, ref=ref,
            group=_line(str(raw.get("group") or "")) or article.item_id,
            event=_line(str(raw.get("event") or "")), reason=_line(str(raw.get("reason") or "")),
            kind=kind, urgent=raw.get("urgent") is True,
        )
    missing = [label for label in by_label if label not in found]
    if missing:
        raise JudgeError(f"판단 누락 {len(missing)}건")
    return [found[label] for label in by_label]


def judge(
    articles: list[Article], recent: list[Story], *, guide: str, runner: Callable[[str, dict], dict],
    now: datetime, attempts: int = 2,
) -> list[Decision]:
    prompt = build_prompt(guide, articles, recent, now)
    recent_ids = {s.id for s in recent}
    error: Exception | None = None
    for _ in range(max(1, attempts)):
        try:
            return parse_decisions(runner(prompt, SCHEMA), articles, recent_ids)
        except Exception as exc:  # noqa: BLE001 — 형식 오류·LLM 실패 모두 다시 시도
            error = exc
    raise JudgeError(f"LLM 판단 실패: {error}")
