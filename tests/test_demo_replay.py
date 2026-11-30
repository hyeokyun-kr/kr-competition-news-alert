"""시연(demo)과 재현 점검(replay): 지어낸 하루치 기사 + 대본 LLM. 실제 판단 지침으로 프롬프트를 만든다."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from newsalert.config import load_yaml
from newsalert.cycle import AlertConfig
from newsalert.demo import load_demo, run_demo, scripted_runner
from newsalert.judge import build_prompt, judge
from newsalert.model import KST
from newsalert.replay import load_articles, load_events, replay, report_text, score

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "criteria" / "alert_judge.md").read_text(encoding="utf-8")


def test_demo_day_mails(tmp_path):
    sent, summary = run_demo(ROOT, tmp_path / "out")
    assert summary == {"articles": 16, "dropped": 2, "stories": 11, "alerts": 7, "digests": 1}
    assert [f"{at:%H:%M}" for at, _ in sent] == ["08:20", "09:00", "12:00", "13:30", "15:20", "15:50", "16:50", "16:50"]
    texts = [m.get_body(("plain",)).get_content() for _, m in sent]
    assert "공정위, 가나제분 등 밀가루 3사 담합에 과징금 512억" in texts[0]       # 급한 소식: 09:00 을 기다리지 않음
    assert texts[0].count("밀가루") == 1 and "짬짜미" not in "".join(texts)       # 같은 소식 다른 기사는 안 감
    assert "[후속] [단독] 공정위, 다라전자 본사 현장조사" in texts[3] and "[반응]" in texts[3]   # 급한 후속 + 모아 둔 반응
    assert "[해외]" in texts[2] and "[로펌·업계]" in texts[4]
    assert "[후속] 가나제분" in texts[6]                                       # 마감 회차(16:45~)에 남은 것
    assert "사아증권" not in "".join(texts) and "가상밴드" not in "".join(texts)  # 주제 밖
    digest = texts[7].splitlines()
    assert digest[0] == "기타 소식 3건" and digest.index("[사설·칼럼]") < digest.index("[기업 내부거래·지배구조]") < digest.index("[지방]")
    for text in texts[:7]:
        assert "[사설]" not in text and "마바그룹" not in text                    # 모음 종류는 수시 알림에 없음
    assert "where=news&query=" in texts[2] and "%EA%B1%B0" not in texts[2]      # 잘린 낱말('거...')은 검색어에서 뺌
    assert len(list((tmp_path / "out").glob("*.html"))) == 8


def test_scripted_runner_reads_s_numbers_from_real_prompt():
    demo = load_demo(ROOT / "examples" / "demo_day.json")
    first, copy = demo.articles[0], demo.articles[1]
    runner = scripted_runner(demo.script)
    now = datetime(2026, 11, 5, 8, 30, tzinfo=KST)
    [d1] = judge([first], [], guide=GUIDE, runner=runner, now=now)
    assert d1.decision == "new" and d1.urgent is True and d1.kind == "news"
    from newsalert.model import Story
    sent = Story(id=7, event=d1.event, title=first.title, naver_url=first.naver_url, outlet=first.outlet,
                 published_at=first.published_at, follow_up=False, link_ok=True, status="sent", created_at=now,
                 sent_at=now)
    prompt = build_prompt(GUIDE, [copy], [sent], now)
    assert prompt.startswith(GUIDE.rstrip()) and "S7 | 11/05 08:30 | 공정위, 밀가루 3사 담합 과징금 512억" in prompt
    [d2] = judge([copy], [sent], guide=GUIDE, runner=runner, now=now)
    assert (d2.decision, d2.ref) == ("same", 7)


def test_replay_examples_score_against_hand_grouping():
    articles = load_articles(ROOT / "examples" / "replay_articles.json")
    hand = load_events(ROOT / "examples" / "replay_events.json", articles)
    demo = load_demo(ROOT / "examples" / "demo_day.json")
    runner = scripted_runner(demo.script)
    cfg = AlertConfig.from_config({**load_yaml(ROOT / "config" / "alert.yaml"), "sender": "a@example.com",
                                   "recipients": ["b@example.com"]})
    rows, sent, calls = replay(articles, cfg, lambda now: lambda arts, recent: judge(
        arts, recent, guide=GUIDE, runner=runner, now=now))
    result = score(rows, hand, [a.item_id for a in articles])
    assert result["stories"] == 11 and result["duplicates"] == {} and result["merged"] == {}
    assert sorted(result["dropped"]) == ["가상밴드 신곡 독점 공개", "사아증권 3분기 실적"]
    assert len(sent) == 8 and calls == 16                                       # 기사가 10분마다 하나씩 나옴
    text = report_text(articles, hand, rows, sent, calls)
    assert "기사 16건, 사람 판단 사건 13개" in text and "② 다른 사건에 묶여 안 나감: 0개 사건" in text


def test_score_counts_duplicates_merges_and_drops():
    hand = {"a1": "웨딩", "a2": "웨딩", "a3": "웨딩", "b1": "석화", "c1": "날씨", "d1": "가나마켓", "e1": "다라페이"}
    order = ["a1", "a2", "a3", "b1", "c1", "d1", "e1"]
    rows = [("a1", "new", 1), ("a2", "same", 1), ("a3", "new", 2),      # 웨딩이 두 번 나감
            ("b1", "new", 3), ("c1", "drop", None),                       # 날씨는 뺌
            ("d1", "new", 4), ("e1", "same", 4)]                          # 다라페이가 가나마켓에 묶여 안 나감
    result = score(rows, hand, order)
    assert result["stories"] == 4
    assert result["duplicates"] == {"웨딩": 2}
    assert result["merged"] == {"다라페이": ["가나마켓"]}
    assert result["dropped"] == ["날씨"]


def test_load_events_rejects_missing_or_unknown_numbers(tmp_path):
    articles = load_articles(ROOT / "examples" / "replay_articles.json")
    bad = tmp_path / "events.json"
    bad.write_text(json.dumps({"events": {"a": [1, 99]}}), encoding="utf-8")
    with pytest.raises(ValueError, match="99"):
        load_events(bad, articles)
    bad.write_text(json.dumps({"events": {"a": [1]}}), encoding="utf-8")
    with pytest.raises(ValueError, match="들어 있지 않은"):
        load_events(bad, articles)


def test_demo_fixture_is_fictional():
    data = json.loads((ROOT / "examples" / "demo_day.json").read_text(encoding="utf-8"))
    for item in data["articles"]:
        assert item["url"].split("/")[2].endswith(".example")
        assert not item["naver_url"] or "/article/999/" in item["naver_url"]
