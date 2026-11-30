"""AI 판단: 주제에 맞나, 이미 보낸 소식인가, 같은 사건의 새 국면인가. claude 는 가짜 runner 로."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from newsalert.judge import SCHEMA, JudgeError, build_prompt, judge, parse_decisions
from newsalert.model import Article, Story
from newsalert.model import KST

T0 = datetime(2026, 11, 5, 10, 20, tzinfo=KST)
GUIDE = "# 판단 지침\n공정거래 관련만."


def _article(uid: str, title: str) -> Article:
    return Article(item_id=f"https://outlet.example/{uid}", title=title, url=f"https://outlet.example/{uid}",
                   naver_url="", outlet="연합뉴스", published_at=T0 - timedelta(minutes=5), summary="요약 " * 100)


def _story(sid: int, event: str) -> Story:
    return Story(id=sid, event=event, title=f"{event} 대표 제목", naver_url="", outlet="뉴스1",
                 published_at=T0 - timedelta(hours=2), follow_up=False, link_ok=True, status="sent",
                 created_at=T0 - timedelta(hours=2), sent_at=T0 - timedelta(hours=2))


ARTICLES = [_article("x", "공정위, 웨딩업체 17곳 과태료"), _article("y", "웨딩업체 과태료 부과"),
            _article("z", "오늘의 날씨")]
RECENT = [_story(12, "미 CCIA 공정위 과징금 차별 주장")]


def test_prompt_lists_articles_and_recent():
    prompt = build_prompt(GUIDE, ARTICLES, RECENT, T0)
    assert prompt.startswith(GUIDE)
    assert "a1 | 11/05 10:15 | 연합뉴스 | 공정위, 웨딩업체 17곳 과태료" in prompt
    assert "a3 | " in prompt and "S12 | " in prompt and "미 CCIA 공정위 과징금 차별 주장" in prompt
    assert ("요약 " * 100) not in prompt   # 요약은 잘라서 넣는다
    assert "(없음)" in build_prompt(GUIDE, ARTICLES, [], T0)


def test_parse_maps_ids_and_groups():
    output = {"items": [
        {"id": "a1", "decision": "new", "ref": None, "group": "g1", "event": "공정위, 웨딩업체 17곳 과태료", "reason": "제재"},
        {"id": "a2", "decision": "new", "ref": None, "group": "g1", "event": "공정위, 웨딩업체 17곳 과태료", "reason": "같음"},
        {"id": "a3", "decision": "drop", "ref": None, "group": "", "event": "", "reason": "무관"},
    ]}
    decisions = parse_decisions(output, ARTICLES, {12})
    assert [(d.item_id, d.decision, d.group) for d in decisions] == [
        ("https://outlet.example/x", "new", "g1"), ("https://outlet.example/y", "new", "g1"),
        ("https://outlet.example/z", "drop", "https://outlet.example/z")]


def test_parse_unknown_ref_becomes_new():
    output = {"items": [
        {"id": "a1", "decision": "same", "ref": "S99", "group": "g", "event": "e", "reason": ""},
        {"id": "a2", "decision": "follow_up", "ref": "S12", "group": "h", "event": "e2", "reason": ""},
        {"id": "a3", "decision": "same", "ref": "12", "group": "i", "event": "e3", "reason": ""},
    ]}
    d1, d2, d3 = parse_decisions(output, ARTICLES, {12})
    assert (d1.decision, d1.ref) == ("new", None)        # 없는 소식 → 놓치지 않게 새 소식으로
    assert (d2.decision, d2.ref) == ("follow_up", 12)
    assert (d3.decision, d3.ref) == ("same", 12)


@pytest.mark.parametrize("items", [
    [{"id": "a1", "decision": "new", "ref": None, "group": "g", "event": "e", "reason": ""}],          # 빠짐
    [{"id": f"a{i}", "decision": "new", "ref": None, "group": "g", "event": "e", "reason": ""} for i in (1, 2, 3, 4)],
    [{"id": f"a{i}", "decision": "maybe", "ref": None, "group": "g", "event": "e", "reason": ""} for i in (1, 2, 3)],
    [{"id": "a1", "decision": "new", "ref": None, "group": "g", "event": "e", "reason": ""}] * 3,      # 중복
])
def test_parse_rejects_missing_or_unknown_ids(items):
    with pytest.raises(JudgeError):
        parse_decisions({"items": items}, ARTICLES, {12})


def test_judge_retries_then_raises():
    calls = []

    def flaky(prompt, schema):
        calls.append(schema)
        if len(calls) == 1:
            return {"items": []}
        return {"items": [{"id": f"a{i}", "decision": "drop", "ref": None, "group": "", "event": "", "reason": ""}
                          for i in (1, 2, 3)]}

    assert [d.decision for d in judge(ARTICLES, RECENT, guide=GUIDE, runner=flaky, now=T0)] == ["drop"] * 3
    assert calls == [SCHEMA, SCHEMA]

    def broken(prompt, schema):
        raise RuntimeError("claude 실행 실패")

    with pytest.raises(JudgeError):
        judge(ARTICLES, RECENT, guide=GUIDE, runner=broken, now=T0)


def test_schema_asks_kind_and_urgent():
    item = SCHEMA["properties"]["items"]["items"]
    assert {"kind", "urgent"} <= set(item["required"])
    assert item["properties"]["kind"]["enum"] == ["news", "foreign", "opinion", "reaction", "firm", "corp", "local"]


def test_parse_kind_and_urgent_with_safe_defaults():
    output = {"items": [
        {"id": "a1", "decision": "new", "ref": None, "group": "g1", "event": "e", "reason": "", "kind": "news",
         "urgent": True},
        {"id": "a2", "decision": "new", "ref": None, "group": "g2", "event": "e2", "reason": "", "kind": "opinion",
         "urgent": "yes"},
        {"id": "a3", "decision": "new", "ref": None, "group": "g3", "event": "e3", "reason": ""},
    ]}
    d1, d2, d3 = parse_decisions(output, ARTICLES, {12})
    assert (d1.kind, d1.urgent) == ("news", True)
    assert (d2.kind, d2.urgent) == ("opinion", False)     # true 가 아니면 바로 보내지 않음(다음 정해진 시각에 간다)
    assert (d3.kind, d3.urgent) == ("news", False)        # 빠지면 새 소식 구역·기다림
    bad = {"items": [dict(output["items"][0], kind="column")] + output["items"][1:]}
    assert parse_decisions(bad, ARTICLES, {12})[0].kind == "news"
