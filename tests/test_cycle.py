"""한 회차: 운영 시간 → 늦은 차단 재확인 → 수집 → AI 판단 → 소식 → 발송 → 차단 확인. 바깥 의존은 모두 가짜."""

from __future__ import annotations

from base64 import b64decode
from datetime import datetime, timedelta

import pytest

from newsalert.cycle import AlertConfig, CollectError, Deps, run_once
from newsalert.judge import JudgeError
from newsalert.mailer import SendAuthError, SendLimitError
from newsalert.model import Article, Decision
from newsalert.store import AlertStore
from newsalert.model import KST

T0 = datetime(2026, 11, 5, 10, 0, tzinfo=KST)   # 목요일
RAW = {
    "sender": "alert@example.com", "sender_name": "공정거래 기사 알림", "recipients": ["team@example.com"],
    "hours": {"weekdays": [0, 1, 2, 3, 4], "start": "08:00", "end": "19:00", "holidays": []},
}
CFG = AlertConfig.from_config(RAW)
NAVER = "https://n.news.naver.com/mnews/article/001/"


def art(uid: str, title: str, minutes: float, *, naver: bool = True) -> Article:
    return Article(item_id=f"https://outlet.example/{uid}", title=title, url=f"https://outlet.example/{uid}",
                   naver_url=NAVER + uid if naver else "", outlet="연합뉴스",
                   published_at=T0 + timedelta(minutes=minutes))


# 제목 → (사건, 종류). 종류 follow 면 (사건, "follow", 기준 사건)
EVENTS = {
    "공정위, 웨딩업체 17곳 과태료": ("웨딩업체 과태료", "new"),
    "웨딩플래너 가격 미공개 무더기 제재": ("웨딩업체 과태료", "new"),
    "결혼 준비 업체 과태료 부과": ("웨딩업체 과태료", "new"),
    "석화 담합 1심 첫 공판": ("석화 담합 재판", "new"),
    "석화 담합 1심 판결": ("석화 담합 판결", "follow", "석화 담합 재판"),
    "오늘의 날씨": (None, "drop"),
}


class FakeJudge:
    def __init__(self, fail_times: int = 0):
        self.calls, self.fail_times = [], fail_times

    def __call__(self, articles, recent):
        self.calls.append([a.title for a in articles])
        if len(self.calls) <= self.fail_times:
            raise JudgeError("claude 실행 실패")
        by_event = {s.event: s.id for s in recent}
        out = []
        for a in articles:
            event, kind, *base = EVENTS[a.title]
            if event is None:
                out.append(Decision(a.item_id, "drop", None, "", "", "무관"))
            elif kind == "follow":
                out.append(Decision(a.item_id, "follow_up", by_event.get(base[0]), event, event, "판결"))
            elif event in by_event:
                out.append(Decision(a.item_id, "same", by_event[event], event, event, "같음"))
            else:
                out.append(Decision(a.item_id, "new", None, event, event, "새 소식"))
        return out


class World:
    def __init__(self, tmp_path, *, judge=None, block=lambda n: False, send_error=None):
        self.store = AlertStore(tmp_path / "alert.db")
        self.feed: list[Article] = []
        self.fetch_calls, self.sent, self.notes, self.sleeps = [], [], [], []
        self.judge = judge or FakeJudge()
        self.block, self.send_error, self.collect_error = block, send_error, None
        self.clock = None
        self.retitle = None

    def fetch(self, since, until):
        self.fetch_calls.append((since, until))
        if self.collect_error:
            raise self.collect_error
        return list(self.feed)

    def send(self, msg):
        if self.send_error:
            raise self.send_error
        self.sent.append(msg)

    def bounced(self, ids):
        return {m["Message-ID"] for n, m in enumerate(self.sent, 1) if m["Message-ID"] in ids and self.block(n)}

    def deps(self) -> Deps:
        return Deps(store=self.store, fetch=self.fetch, judge=self.judge, send=self.send, bounced=self.bounced,
                    notify=self.notes.append, sleep=self.sleeps.append, clock=self.clock, retitle=self.retitle)

    def run(self, at: datetime):
        return run_once(at, CFG, self.deps())


def html_of(msg) -> str:
    return msg.get_body(("html",)).get_content()


def text_of(msg) -> str:
    return msg.get_body(("plain",)).get_content()


def test_same_day_mails_form_one_chain_new_day_starts_another(tmp_path):
    world = World(tmp_path)
    world.feed = [art("p", "석화 담합 1심 첫 공판", -5)]
    world.run(T0)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", 5)]
    world.run(T0 + timedelta(minutes=10))
    world.feed = [art("q", "석화 담합 1심 판결", 15)]
    world.run(T0 + timedelta(minutes=20))
    first, second, third = world.sent
    assert first["In-Reply-To"] is None
    assert second["In-Reply-To"] == first["Message-ID"]
    assert third["In-Reply-To"] == second["Message-ID"]
    assert third["References"] == f'{first["Message-ID"]} {second["Message-ID"]}'
    assert text_of(third).startswith("#3 | ")
    root = b64decode(first["Thread-Index"])
    assert b64decode(second["Thread-Index"])[:22] == b64decode(third["Thread-Index"])[:22] == root   # 그날 첫 메일이 뿌리


def test_next_day_starts_new_chain_with_dated_window(tmp_path):
    world = World(tmp_path)
    world.feed = [art("p", "석화 담합 1심 첫 공판", -5)]
    world.run(T0)
    world.feed = [art("q", "석화 담합 1심 판결", 24 * 60 - 5)]
    world.run(T0 + timedelta(days=1))
    first, second = world.sent
    assert second["In-Reply-To"] is None and second["Subject"] == "[공정거래 기사] 2026/11/06(금)"
    assert second["Thread-Index"] != first["Thread-Index"]
    assert text_of(second).splitlines()[:2] == ["#1 | 새 소식 1건", "11/05(목) 오전 10:00 ~ 오전 10:00"]   # 날마다 1번부터


def test_cc_bcc_and_number_position_from_config():
    cfg = AlertConfig.from_config({"sender": "s@gmail.com", "recipients": ["a@b"], "cc": ["e@f"], "bcc": ["c@d", " "],
                                   "number_in_subject": True})
    assert cfg.cc == ("e@f",) and cfg.bcc == ("c@d",) and cfg.number_in_subject is True
    assert CFG.cc == () and CFG.bcc == () and CFG.number_in_subject is False


def test_cc_and_number_in_subject_reach_mail(tmp_path):
    world = World(tmp_path)
    cfg = AlertConfig.from_config({**RAW, "cc": ["lead@example.com"], "number_in_subject": True})
    world.feed = [art("p", "석화 담합 1심 첫 공판", -5)]
    run_once(T0, cfg, world.deps())
    [msg] = world.sent
    assert msg["Cc"] == "lead@example.com" and msg["Subject"] == "[#1] [공정거래 기사] 2026/11/05(목)"


def test_off_hours_does_nothing(tmp_path):
    world = World(tmp_path)
    world.feed = [art("a", "공정위, 웨딩업체 17곳 과태료", -5)]
    assert world.run(T0.replace(hour=21)).status == "off_hours"
    assert world.fetch_calls == [] and world.sent == []


def test_paused_does_nothing(tmp_path):
    world = World(tmp_path)
    world.store.set_time("paused_until", T0 + timedelta(hours=1))
    assert world.run(T0).status == "paused" and world.fetch_calls == []
    world.feed = [art("a", "공정위, 웨딩업체 17곳 과태료", 50)]
    assert world.run(T0 + timedelta(hours=1)).status == "ok" and len(world.sent) == 1
    assert world.store.get_time("paused_until") is None


def test_sends_new_story_once(tmp_path):
    world = World(tmp_path)
    world.feed = [art("a", "결혼 준비 업체 과태료 부과", -9, naver=False), art("b", "공정위, 웨딩업체 17곳 과태료", -7),
                  art("c", "웨딩플래너 가격 미공개 무더기 제재", -3), art("d", "오늘의 날씨", -2)]
    report = world.run(T0)
    assert (report.status, report.fetched, report.judged, report.new_stories) == ("ok", 4, 4, 1)
    assert world.fetch_calls == [(T0 - timedelta(hours=2), T0)]
    [msg] = world.sent
    assert msg["To"] == "team@example.com" and msg["Subject"] == "[공정거래 기사] 2026/11/05(목)"
    assert text_of(msg).splitlines()[:2] == ["#1 | 새 소식 1건", "오전 8:00 ~ 오전 10:00"]   # 앞 메일이 없으면 처음 보는 시각부터
    assert f'href="{NAVER}b"' in html_of(msg)
    assert world.sleeps == [90]
    assert world.store.pending_stories() == [] and world.store.get_time("last_checked") == T0
    assert report.mails == [msg["Message-ID"]]


def test_same_story_next_run_not_sent(tmp_path):
    world = World(tmp_path)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    world.run(T0)
    world.feed.append(art("c", "웨딩플래너 가격 미공개 무더기 제재", 5))
    report = world.run(T0 + timedelta(minutes=10))
    assert world.fetch_calls[-1] == (T0 - timedelta(minutes=60), T0 + timedelta(minutes=10))   # 늦게 올라온 기사 대비 60분 겹침
    assert world.judge.calls[-1] == ["웨딩플래너 가격 미공개 무더기 제재"]     # 이미 판단한 기사는 다시 묻지 않음
    assert len(world.sent) == 1 and report.new_stories == 0


def test_follow_up_sent_with_mark(tmp_path):
    world = World(tmp_path)
    world.feed = [art("p", "석화 담합 1심 첫 공판", -5)]
    world.run(T0)
    world.feed = [art("q", "석화 담합 1심 판결", 25)]
    world.run(T0 + timedelta(minutes=30))
    first, second = world.sent
    assert second["Subject"] == first["Subject"] == "[공정거래 기사] 2026/11/05(목)"
    assert text_of(second).splitlines()[:2] == ["#2 | 새 소식 1건", "오전 10:00 ~ 오전 10:30"]   # 앞 메일 ~ 이번 확인
    body = html_of(second)
    assert body.index("[후속] 석화 담합 1심 판결") < body.index("오늘 앞서 보낸 기사") < body.index("석화 담합 1심 첫 공판")


def test_first_block_resends_without_links(tmp_path):
    world = World(tmp_path, block=lambda n: n == 1)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    report = world.run(T0)
    assert len(world.sent) == 2 and "href" not in html_of(world.sent[1])
    assert world.sent[1]["In-Reply-To"] is None      # 막힌 메일은 받은 사람이 없으니 체인에 넣지 않는다
    assert text_of(world.sent[1]).startswith("#1 | ")   # 번호도 막힌 메일을 세지 않는다
    assert [m.status for m in world.store.mails_on(T0.date())] == ["blocked", "ok"]
    [story] = world.store.sent_stories_on(T0.date())
    assert story.link_ok is False and report.status == "ok" and world.notes == []


def test_second_block_pauses_and_notifies(tmp_path):
    world = World(tmp_path, block=lambda n: True)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    report = world.run(T0)
    assert len(world.sent) == 2 and report.status == "paused"
    assert world.store.get_time("paused_until") == datetime(2026, 11, 6, 8, 0, tzinfo=KST)
    assert len(world.notes) == 1 and "11/06 08:00" in world.notes[0]
    assert len(world.store.pending_stories()) == 1


def test_limit_error_pauses_and_keeps_pending(tmp_path):
    world = World(tmp_path, send_error=SendLimitError("5.4.5"))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    assert world.run(T0).status == "paused"
    assert world.store.get_time("paused_until") == datetime(2026, 11, 6, 8, 0, tzinfo=KST)
    assert len(world.notes) == 1 and len(world.store.pending_stories()) == 1
    world.send_error, world.feed = None, []
    world.run(datetime(2026, 11, 6, 8, 0, tzinfo=KST))
    assert len(world.sent) == 1 and world.store.pending_stories() == []


def test_judge_failure_keeps_articles_unjudged(tmp_path):
    world = World(tmp_path, judge=FakeJudge(fail_times=3))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    for step in range(3):
        report = world.run(T0 + timedelta(minutes=10 * step))
        assert report.status == "judge_failed"
    assert world.store.judged_ids([world.feed[0].item_id]) == set() and world.store.get_time("last_checked") is None
    assert len(world.notes) == 1 and world.sent == []
    assert world.run(T0 + timedelta(minutes=30)).status == "ok" and len(world.sent) == 1
    assert world.store.get_int("judge_failures") == 0


def test_collect_failure_still_sends_pending(tmp_path):
    world = World(tmp_path, send_error=SendLimitError("5.4.5"))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    world.run(T0)
    world.store.set_time("paused_until", None)
    world.send_error, world.collect_error = None, CollectError("네이버 인증 실패")
    report = world.run(T0 + timedelta(minutes=10))
    assert report.status == "collect_failed" and len(world.sent) == 1
    assert world.store.get_time("last_checked") == T0


def test_future_article_left_for_next_run(tmp_path):
    world = World(tmp_path)
    world.feed = [art("f", "공정위, 웨딩업체 17곳 과태료", 1)]
    report = world.run(T0)
    assert (report.fetched, report.judged, world.sent) == (0, 0, [])
    world.run(T0 + timedelta(minutes=10))
    assert len(world.sent) == 1


def test_daily_cap_waits_an_hour(tmp_path):
    world = World(tmp_path)
    for n in range(50):
        world.store.add_mail(f"<old{n}@gmail.com>", "s", [], now=T0 - timedelta(minutes=20))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    report = world.run(T0)
    assert world.sent == [] and len(world.store.pending_stories()) == 1 and report.warnings
    world.run(T0 + timedelta(minutes=41))
    assert len(world.sent) == 1


def test_late_bounce_rechecked_next_run(tmp_path):
    late = {"blocked": False}
    world = World(tmp_path, block=lambda n: n == 1 and late["blocked"])
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    world.run(T0)
    assert [m.status for m in world.store.mails_on(T0.date())] == ["ok"]
    late["blocked"] = True                       # 90초 뒤에 늦게 온 차단 안내
    world.run(T0 + timedelta(minutes=10))
    assert [m.status for m in world.store.mails_on(T0.date())] == ["blocked", "ok"]
    assert len(world.sent) == 2 and "href" not in html_of(world.sent[1])
    assert world.sent[1]["In-Reply-To"] is None      # 막힌 메일은 받은 사람이 없으니 체인에 넣지 않는다


def test_config_keeps_fractional_hours_and_requires_recipients():
    cfg = AlertConfig.from_config({"sender": "s@gmail.com", "recipients": ["a@b"], "first_run_hours": 1.5,
                                   "bounce_wait_seconds": 45, "daily_cap": "30"})
    assert (cfg.first_run_hours, cfg.bounce_wait_seconds, cfg.daily_cap, cfg.recent_days) == (1.5, 45.0, 30, 7)
    with pytest.raises(ValueError):
        AlertConfig.from_config({"sender": "s@gmail.com", "recipients": []})


class ChunkJudge:
    """한 번에 40건 넘게 받으면 실패(시간 초과 흉내). 제목 '사건 n' 은 사건 n, 같은 사건이 recent 에 있으면 same."""

    def __init__(self, fail_on_call: int | None = None):
        self.sizes, self.fail_on_call = [], fail_on_call

    def __call__(self, articles, recent):
        self.sizes.append(len(articles))
        if len(articles) > 40 or len(self.sizes) == self.fail_on_call:
            raise JudgeError("시간 초과")
        by_event = {s.event: s.id for s in recent}
        return [Decision(a.item_id, "same", by_event[a.title], a.title, a.title, "") if a.title in by_event
                else Decision(a.item_id, "new", None, a.title, a.title, "") for a in articles]


def _backlog(n: int) -> list[Article]:
    # 1~n 번 기사, 마지막 기사는 1번과 같은 사건(앞 묶음에서 만든 소식과 견줘 same 이 돼야 함)
    items = [art(f"k{i}", f"사건 {i}", -100 + i * 0.5) for i in range(1, n)]
    return items + [art("dup", "사건 1", -1)]


def test_large_backlog_judged_in_chunks(tmp_path):
    world = World(tmp_path, judge=ChunkJudge())
    world.feed = _backlog(150)
    report = world.run(T0)
    assert max(world.judge.sizes) <= 40 and sum(world.judge.sizes) == 150
    assert (report.status, report.judged, report.new_stories) == ("ok", 150, 149)
    assert world.store.get_time("last_checked") == T0 and len(world.sent) == 1


def test_chunk_failure_keeps_progress(tmp_path):
    world = World(tmp_path, judge=ChunkJudge(fail_on_call=2))
    world.feed = _backlog(100)
    report = world.run(T0)
    assert report.status == "judge_failed" and world.store.get_time("last_checked") is None
    assert len(world.store.judged_ids(a.item_id for a in world.feed)) == 40      # 첫 묶음은 남음
    world.run(T0 + timedelta(minutes=10))
    assert sum(world.judge.sizes[2:]) == 60 and world.store.get_time("last_checked") == T0 + timedelta(minutes=10)


def test_auth_error_pauses_without_marking_blocked(tmp_path):
    world = World(tmp_path, send_error=SendAuthError("535 5.7.8"))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    report = world.run(T0)
    assert report.status == "paused" and world.store.mails_on(T0.date()) == []
    [story] = world.store.pending_stories()
    assert story.link_ok is True
    assert len(world.notes) == 1 and "비밀번호" in world.notes[0]


def test_crash_during_wait_does_not_resend(tmp_path):
    world = World(tmp_path)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    deps = world.deps()

    def killed(seconds):
        raise RuntimeError("노트북 꺼짐")

    deps.sleep = killed
    with pytest.raises(RuntimeError):
        run_once(T0, CFG, deps)
    world.run(T0 + timedelta(minutes=10))
    assert len(world.sent) == 1 and world.store.pending_stories() == []
    assert [m.status for m in world.store.mails_on(T0.date())] == ["ok"]


def test_block_resend_in_middle_of_day_stays_in_chain(tmp_path):
    world = World(tmp_path, block=lambda n: n == 2)
    world.feed = [art("p", "석화 담합 1심 첫 공판", -5)]
    world.run(T0)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", 5)]
    world.run(T0 + timedelta(minutes=10))
    assert len(world.sent) == 3
    first, resend = world.sent[0], world.sent[2]
    body = html_of(resend)
    assert "href" not in body and body.index("웨딩업체") < body.index("석화 담합 1심 첫 공판")   # 링크 없이, 앞서 보낸 것도
    assert resend["In-Reply-To"] == first["Message-ID"] and text_of(resend).startswith("#2 | ")


def test_collect_failure_notifies_after_three(tmp_path):
    world = World(tmp_path)
    world.collect_error = CollectError("네이버 인증 실패")
    for step in range(4):
        assert world.run(T0 + timedelta(minutes=10 * step)).status == "collect_failed"
    assert len(world.notes) == 1 and "수집" in world.notes[0]
    world.collect_error = None
    world.run(T0 + timedelta(minutes=40))
    assert world.store.get_int("collect_failures") == 0


def test_mixed_group_follows_existing_story(tmp_path):
    world = World(tmp_path)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -7)]
    world.run(T0)
    [first] = world.store.sent_stories_on(T0.date())

    def mixed(articles, recent):   # 같은 group 인데 하나는 same, 하나는 new 로 답함
        a, b = articles
        return [Decision(a.item_id, "same", first.id, "g", "웨딩", ""), Decision(b.item_id, "new", None, "g", "웨딩", "")]

    world.judge = mixed
    world.feed += [art("c", "웨딩플래너 가격 미공개 무더기 제재", 3), art("d", "결혼 준비 업체 과태료 부과", 4)]
    report = world.run(T0 + timedelta(minutes=10))
    assert report.new_stories == 0 and len(world.sent) == 1


# 발송 간격(send_gap_minutes 30): 바로 보낼 소식(urgent)은 기다리지 않음, 마감 직전엔 남은 것 다 보냄
GAP_CFG = AlertConfig.from_config({**RAW, "send_gap_minutes": 30, "closing_minutes": 15})


class KindJudge:
    """제목으로 종류·바로 보낼지를 정하는 가짜 판단: '[사설]' → opinion, '성명' → reaction, '[속보]' → urgent."""

    def __call__(self, articles, recent):
        return [Decision(a.item_id, "new", None, a.item_id, a.title, "새 소식",
                         kind="opinion" if "[사설]" in a.title else "reaction" if "성명" in a.title else "news",
                         urgent="[속보]" in a.title)
                for a in articles]


def _gap_world(tmp_path):
    world = World(tmp_path, judge=KindJudge())
    world.run = lambda at: run_once(at, GAP_CFG, world.deps())
    return world


def test_gap_config_defaults_off():
    assert (CFG.send_gap_minutes, CFG.closing_minutes) == (0, 15)      # 설정이 없으면 예전처럼 소식마다
    assert (GAP_CFG.send_gap_minutes, GAP_CFG.closing_minutes) == (30, 15)


def test_first_mail_of_day_goes_then_waits_thirty_minutes(tmp_path):
    world = _gap_world(tmp_path)
    world.feed = [art("a", "공정위 소식 가", -5)]
    world.run(T0)
    assert len(world.sent) == 1                                          # 그날 첫 메일은 바로
    world.feed = [art("b", "공정위 소식 나", 5)]
    report = world.run(T0 + timedelta(minutes=10))
    assert len(world.sent) == 1 and len(world.store.pending_stories()) == 1
    assert "1건 모아 둠(30분 간격)" in report.warnings
    world.feed = [art("c", "[사설] 공정위 소식 다", 15)]
    world.run(T0 + timedelta(minutes=20))
    assert len(world.sent) == 1
    world.feed = []
    world.run(T0 + timedelta(minutes=30))
    assert len(world.sent) == 2                                          # 30분 지나면 모은 것 한 통
    second = text_of(world.sent[1])
    assert "공정위 소식 나" in second and "공정위 소식 다" in second and world.store.pending_stories() == []


def test_urgent_story_goes_right_away_with_waiting_ones(tmp_path):
    world = _gap_world(tmp_path)
    world.feed = [art("a", "공정위 소식 가", -5)]
    world.run(T0)
    world.feed = [art("b", "단체 성명", 3)]
    world.run(T0 + timedelta(minutes=5))
    assert len(world.sent) == 1
    world.feed = [art("c", "[속보] 공정위, 심의 개시", 8)]
    world.run(T0 + timedelta(minutes=10))
    assert len(world.sent) == 2                                          # 30분 안 됐어도 바로
    text = text_of(world.sent[1])
    assert "[속보] 공정위, 심의 개시" in text and "단체 성명" in text   # 모아 둔 것도 같이
    assert "중요" not in text and "중요" not in html_of(world.sent[1])   # 메일에 '중요' 표시는 없음


def test_closing_run_sends_everything_left(tmp_path):
    world = _gap_world(tmp_path)
    late = T0.replace(hour=18, minute=40)                                # 운영 끝 19:00
    world.feed = [art("a", "공정위 소식 가", -5)]
    world.run(T0)
    world.feed = [art("x", "공정위 소식 마감 전", 0)]
    world.store.add_mail("<m@gmail.com>", "s", [], now=late)
    world.run(late + timedelta(minutes=5))                               # 끝까지 15분 → 간격 무시
    assert len(world.sent) == 2 and world.store.pending_stories() == []


def test_mail_sections_follow_kind(tmp_path):
    world = _gap_world(tmp_path)
    world.feed = [art("o", "[사설] 배달앱 제재", -9), art("r", "시민단체 성명", -8), art("n", "공정위 소식 가", -7)]
    world.run(T0)
    lines = text_of(world.sent[0]).splitlines()
    assert lines[3].startswith("1. 공정위 소식 가")                       # 새 소식이 맨 위
    assert lines.index("[사설·칼럼]") < lines.index("[반응]")
    assert any(line.startswith("2. [사설] 배달앱 제재") for line in lines)
    assert any(line.startswith("3. 시민단체 성명") for line in lines)


# 하루 모음(digest_at): 사설·칼럼·기업 내부거래·지방은 수시 알림에서 빼고 17:30 뒤 하루 한 통
DIGEST_CFG = AlertConfig.from_config({**RAW, "send_gap_minutes": 30, "closing_minutes": 15, "digest_at": "17:30"})
EVENING = T0.replace(hour=17, minute=30)


class DigestJudge:
    """'[사설]' → opinion, '내부거래' → corp, '도의원' → local, '성명' → reaction, 나머지 news."""

    def __call__(self, articles, recent):
        def kind(title):
            return ("opinion" if "[사설]" in title else "corp" if "내부거래" in title else
                    "local" if "도의원" in title else "reaction" if "성명" in title else "news")
        return [Decision(a.item_id, "new", None, a.item_id, a.title, "새 소식", kind=kind(a.title)) for a in articles]


def _digest_world(tmp_path, **kw):
    world = World(tmp_path, judge=DigestJudge(), **kw)
    world.run = lambda at: run_once(at, DIGEST_CFG, world.deps())
    return world


DIGEST_FEED = [art("o", "[사설] 배달앱 제재", -9), art("c", "가나그룹 내부거래 사용료 논란", -8),
               art("l", "○○도의원 교복 담합 대응 촉구", -7), art("n", "공정위, 웨딩업체 17곳 과태료", -6),
               art("r", "시민단체 성명", -5)]


def test_digest_config():
    assert DIGEST_CFG.digest_at.strftime("%H:%M") == "17:30" and CFG.digest_at is None


def test_digest_kinds_leave_alert_and_go_once_after_digest_time(tmp_path):
    world = _digest_world(tmp_path)
    world.feed = list(DIGEST_FEED)
    world.run(T0)
    [alert] = world.sent
    text = text_of(alert)
    assert "공정위, 웨딩업체 17곳 과태료" in text and "시민단체 성명" in text      # 사건·반응은 수시 알림
    assert "배달앱" not in text and "가나그룹" not in text and "교복" not in text       # 모음 종류는 빠짐
    assert "하루 한 번 따로 모아 보냅니다" in text
    assert len(world.store.pending_stories()) == 3
    world.feed = []
    world.run(EVENING - timedelta(minutes=10))
    assert len(world.sent) == 1                                                  # 17:30 전에는 모음 안 감
    world.run(EVENING)
    assert len(world.sent) == 2 and world.store.pending_stories() == []
    digest = world.sent[1]
    assert digest["Subject"] == "[공정거래 기사 모음] 2026/11/05(목) 사설·칼럼·기업·지방"
    assert digest["In-Reply-To"] is None                                           # 수시 알림 체인과 따로
    lines = text_of(digest).splitlines()
    assert lines[0] == "기타 소식 3건"
    assert lines.index("[사설·칼럼]") < lines.index("[기업 내부거래·지배구조]") < lines.index("[지방]")
    assert [m.kind for m in world.store.mails_on(T0.date())] == ["alert", "digest"]


def test_digest_only_once_per_day_rest_waits_for_next_day(tmp_path):
    world = _digest_world(tmp_path)
    world.feed = [art("o", "[사설] 배달앱 제재", -9)]
    world.run(EVENING)
    assert [m["Subject"].startswith("[공정거래 기사 모음]") for m in world.sent] == [True]
    world.feed = [art("o2", "[사설] 국고채 담합", 455)]                     # 17:35
    world.run(EVENING + timedelta(minutes=10))
    assert len(world.sent) == 1 and len(world.store.pending_stories()) == 1     # 그날 두 번째 모음은 없음
    world.feed = []
    world.run(EVENING + timedelta(days=1))
    assert len(world.sent) == 2 and "국고채 담합" in text_of(world.sent[1])


def test_alert_after_digest_keeps_its_chain_and_skips_digest_stories(tmp_path):
    world = _digest_world(tmp_path)
    world.feed = [art("n", "공정위, 웨딩업체 17곳 과태료", -6), art("o", "[사설] 배달앱 제재", -5)]
    world.run(T0)
    world.feed = []
    world.run(EVENING)
    world.feed = [art("q", "석화 담합 1심 판결", 465)]                            # 17:45
    world.run(EVENING + timedelta(minutes=20))
    first, digest, second = world.sent
    assert second["In-Reply-To"] == first["Message-ID"] and text_of(second).startswith("#2 | ")
    assert "배달앱" not in text_of(second)                                          # '앞서 보낸 기사'에도 모음은 없음
    assert "공정위, 웨딩업체 17곳 과태료" in text_of(second)


def test_digest_block_resends_without_links(tmp_path):
    world = _digest_world(tmp_path, block=lambda n: n == 1)
    world.feed = [art("o", "[사설] 배달앱 제재", -5)]
    world.run(EVENING)
    first, again = world.sent
    assert f'href="{NAVER}o"' in html_of(first) and "href" not in html_of(again)
    assert [m.status for m in world.store.mails_on(T0.date(), kind="digest")] == ["blocked", "ok"]


def test_no_digest_mail_without_digest_stories(tmp_path):
    world = _digest_world(tmp_path)
    world.feed = [art("n", "공정위, 웨딩업체 17곳 과태료", -6)]
    world.run(EVENING)
    assert len(world.sent) == 1 and not world.sent[0]["Subject"].startswith("[공정거래 기사 모음]")


def test_earlier_list_skips_stories_sent_before_criteria_change(tmp_path):
    world = _digest_world(tmp_path)
    world.feed = [art("n", "공정위, 웨딩업체 17곳 과태료", -6)]
    world.run(T0)
    world.store.set_time("earlier_from", T0 + timedelta(minutes=5))      # 기준을 바꾼 시각
    world.feed = [art("q", "석화 담합 1심 판결", 30)]
    world.run(T0 + timedelta(minutes=40))
    world.feed = [art("p", "석화 담합 1심 첫 공판", 75)]
    world.run(T0 + timedelta(minutes=80))
    third = text_of(world.sent[2])
    assert "석화 담합 1심 판결" in third and "웨딩업체" not in third       # 바꾸기 전 소식은 다시 안 실음
    assert third.startswith("#3 | ")                                       # 체인·번호는 그대로 이어짐


# finish_by 17:15: 17:00부터 새 회차 없음, 모음은 16:45 뒤, 판단은 메일 두 통 보낼 시간을 남기고 17:10에 멈춤
FINISH_CFG = AlertConfig.from_config({**RAW, "hours": {**RAW["hours"], "end": "17:00"}, "send_gap_minutes": 30,
                                      "closing_minutes": 15, "digest_at": "16:45", "finish_by": "17:15", "judge_chunk": 1})
LATE = T0.replace(hour=16, minute=55)


def _ticks(*times):
    left = list(times)
    return lambda: left.pop(0) if len(left) > 1 else left[0]


def test_finish_by_config_checks():
    assert f"{FINISH_CFG.finish_by:%H:%M}" == "17:15" and CFG.finish_by is None
    hours = {**RAW["hours"], "end": "17:00"}
    with pytest.raises(ValueError):
        AlertConfig.from_config({**RAW, "hours": hours, "digest_at": "17:30"})     # 운영 끝 뒤 모음은 안 나감
    with pytest.raises(ValueError):
        AlertConfig.from_config({**RAW, "hours": hours, "finish_by": "16:50"})


def test_no_run_starts_after_end(tmp_path):
    world = World(tmp_path)
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -5)]
    report = run_once(T0.replace(hour=17), FINISH_CFG, world.deps())
    assert report.status == "off_hours" and world.fetch_calls == [] and world.sent == []


def test_judging_stops_before_finish_and_mails_still_go(tmp_path):
    world = _digest_world(tmp_path)
    world.clock = _ticks(T0.replace(hour=16, minute=57), T0.replace(hour=17, minute=10))
    world.feed = [art("n", "공정위, 웨딩업체 17곳 과태료", -6), art("o", "[사설] 배달앱 제재", -5)]
    report = run_once(LATE, FINISH_CFG, world.deps())
    assert report.status == "ok" and report.judged == 1
    assert report.warnings == ["17:15까지 끝내려고 판단을 멈춤(남은 1건은 다음 운영일)"]
    [alert] = world.sent
    assert "웨딩업체" in text_of(alert)                                  # 판단한 것은 마감 전에 보냄
    assert world.store.get_int("judge_failures") == 0 and world.store.get_time("last_checked") is None
    world.clock = _ticks(T0 + timedelta(days=1, minutes=1))
    run_once(T0 + timedelta(days=1), FINISH_CFG, world.deps())          # 다음 날 첫 회차가 남은 기사를 봄
    assert [s.kind for s in world.store.pending_stories()] == ["opinion"]


def test_judge_cut_by_finish_is_not_counted_as_failure(tmp_path):
    world = World(tmp_path, judge=FakeJudge(fail_times=1))
    world.clock = _ticks(T0.replace(hour=16, minute=57), T0.replace(hour=17, minute=10, second=30))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -5)]
    report = run_once(LATE, FINISH_CFG, world.deps())
    assert report.status == "ok" and "판단을 멈춤" in report.warnings[0]
    assert world.store.get_int("judge_failures") == 0 and world.notes == []


def test_judge_failure_far_from_finish_still_counts(tmp_path):
    world = World(tmp_path, judge=FakeJudge(fail_times=1))
    world.clock = _ticks(T0 + timedelta(minutes=1))
    world.feed = [art("b", "공정위, 웨딩업체 17곳 과태료", -5)]
    report = run_once(T0, FINISH_CFG, world.deps())
    assert report.status == "judge_failed" and world.store.get_int("judge_failures") == 1


# send_times: 수시 알림은 09·12·15시 뒤 첫 회차와 마감(끝 15분 전~)에만, 급한 소식만 바로
SLOT_CFG = AlertConfig.from_config({**RAW, "send_gap_minutes": 30, "closing_minutes": 15,
                                    "send_times": ["15:00", "09:00", "12:00"]})


def _slot_world(tmp_path):
    world = World(tmp_path, judge=KindJudge())
    world.run = lambda at: run_once(at, SLOT_CFG, world.deps())
    return world


def _at(hour: int, minute: int = 0) -> datetime:
    return T0.replace(hour=hour, minute=minute)


def test_slot_config_sorted_and_inside_hours():
    assert [f"{t:%H:%M}" for t in SLOT_CFG.send_times] == ["09:00", "12:00", "15:00"]
    assert CFG.send_times == ()                                            # 없으면 예전처럼 간격
    with pytest.raises(ValueError, match="send_times"):
        AlertConfig.from_config({**RAW, "send_times": ["07:30"]})
    with pytest.raises(ValueError, match="send_times"):
        AlertConfig.from_config({**RAW, "send_times": ["19:00"]})


def test_slots_wait_for_next_time_and_send_once_per_slot(tmp_path):
    world = _slot_world(tmp_path)
    world.feed = [art("a", "공정위 소식 가", -180)]
    report = world.run(_at(8, 30))
    assert world.sent == [] and "1건 모아 둠(다음 09:00)" in report.warnings   # 첫 시각 전엔 그날 첫 메일도 기다림
    world.feed = []
    world.run(_at(9, 5))
    assert len(world.sent) == 1                                            # 09:00 뒤 첫 회차
    world.feed = [art("b", "공정위 소식 나", -180)]
    world.run(_at(9, 40))
    report = world.run(_at(11, 55))
    assert len(world.sent) == 1 and "1건 모아 둠(다음 12:00)" in report.warnings
    world.feed = []
    world.run(_at(12, 10))
    assert len(world.sent) == 2 and world.store.pending_stories() == []
    world.feed = [art("c", "공정위 소식 다", -180)]
    report = world.run(_at(15, 30))                                        # 15:00 뒤 아직 안 보냄 → 보냄
    assert len(world.sent) == 3
    world.feed = [art("d", "공정위 소식 라", -180)]
    report = world.run(_at(16, 0))
    assert len(world.sent) == 3 and "1건 모아 둠(다음 18:45)" in report.warnings  # 다음은 마감(19:00-15분)


def test_slots_nothing_pending_sends_nothing(tmp_path):
    world = _slot_world(tmp_path)
    world.run(_at(9, 5))
    assert world.sent == []
    world.feed = [art("a", "공정위 소식 가", -180)]
    world.run(_at(9, 15))                                                  # 09:00 뒤 아직 안 보냈으니 보냄
    assert len(world.sent) == 1


def test_slots_urgent_goes_right_away(tmp_path):
    world = _slot_world(tmp_path)
    world.feed = [art("a", "단체 성명", -180)]
    world.run(_at(8, 20))
    assert world.sent == []
    world.feed = [art("b", "[속보] 공정위, 심의 개시", -180)]
    world.run(_at(8, 30))
    assert len(world.sent) == 1                                            # 급한 소식은 09:00 전에도 바로
    text = text_of(world.sent[0])
    assert "[속보] 공정위, 심의 개시" in text and "단체 성명" in text
    world.feed = [art("c", "공정위 소식 다", -180)]
    world.run(_at(9, 5))
    assert len(world.sent) == 2                                            # 09:00 시각 메일은 따로 감


def test_slots_closing_sends_everything_left(tmp_path):
    world = _slot_world(tmp_path)
    world.feed = [art("a", "공정위 소식 가", -180)]
    world.run(_at(15, 5))
    world.feed = [art("b", "공정위 소식 나", -180)]
    world.run(_at(16, 0))
    assert len(world.sent) == 1
    world.feed = []
    world.run(_at(18, 50))
    assert len(world.sent) == 2 and world.store.pending_stories() == []


def test_slot_footer_tells_times(tmp_path):
    world = _slot_world(tmp_path)
    world.feed = [art("a", "공정위 소식 가", -180)]
    world.run(_at(9, 5))
    text = text_of(world.sent[0])
    assert "09:00·12:00·15:00·18:45에 모아 보내고, 급한 소식만 바로 보냅니다" in text


# 보내기 전 검색 링크가 기사를 못 찾으면 언론사의 지금 제목으로(headline.py)
def test_retitle_before_sending_also_fixes_earlier_list(tmp_path):
    world = _gap_world(tmp_path)
    renamed: dict[str, str] = {}
    seen: list[str] = []

    def retitle(story):
        seen.append(story.url)
        return renamed.get(story.title)

    world.retitle = retitle
    world.feed = [art("a", "공정위 옛 제목", -5, naver=False)]
    world.run(T0)
    assert "공정위 옛 제목" in text_of(world.sent[0]) and seen == ["https://outlet.example/a"]
    renamed["공정위 옛 제목"] = "공정위 바뀐 제목"                          # 보낸 뒤 언론사가 제목을 바꿈
    world.feed = [art("b", "공정위 소식 나", 35)]
    world.run(T0 + timedelta(minutes=40))
    second = text_of(world.sent[1])
    assert "공정위 바뀐 제목" in second and "공정위 옛 제목" not in second  # 앞서 보낸 기사 줄·링크도 지금 제목
    assert "%EB%B0%94%EB%80%90" in second                                  # 검색 링크 검색어도 '바뀐'
