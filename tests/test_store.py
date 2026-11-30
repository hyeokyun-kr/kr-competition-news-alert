"""수시 알림 상태: 판단한 기사, 소식(보낼 예정·보냄), 보낸 메일, 마지막 확인 시각."""

from __future__ import annotations

from datetime import datetime, timedelta

from newsalert.model import Article, Decision
from newsalert.store import AlertStore
from newsalert.model import KST

T0 = datetime(2026, 11, 5, 10, 0, tzinfo=KST)


def _article(uid: str, minutes: int = 0, naver: str = "https://n.news.naver.com/x") -> Article:
    return Article(item_id=uid, title=f"공정위 소식 {uid}", url=f"https://outlet.example/{uid}", naver_url=naver,
                   outlet="연합뉴스", published_at=T0 + timedelta(minutes=minutes), summary="요약")


def _store(tmp_path) -> AlertStore:
    return AlertStore(tmp_path / "alert.db")


def test_story_lifecycle_ok(tmp_path):
    store = _store(tmp_path)
    sid = store.add_story(_article("a"), event="공정위, 웨딩업체 과태료", follow_up=False, now=T0)
    [story] = store.pending_stories()
    assert (story.id, story.status, story.link_ok, story.sent_at, story.follow_up) == (sid, "pending", True, None, False)
    assert story.title == "공정위 소식 a" and story.naver_url == "https://n.news.naver.com/x"
    mail_id = store.add_mail("<m1@gmail.com>", "[공정거래 기사] …", [sid], now=T0)
    assert [m.status for m in store.mails_on(T0.date())] == ["checking"]
    store.mark_mail_ok(mail_id, now=T0 + timedelta(minutes=2))
    assert store.pending_stories() == []
    [sent] = store.sent_stories_on(T0.date())
    assert (sent.status, sent.sent_at) == ("sent", T0 + timedelta(minutes=2))
    assert [m.status for m in store.mails_on(T0.date())] == ["ok"]


def test_blocked_mail_returns_stories_without_links(tmp_path):
    store = _store(tmp_path)
    sid = store.add_story(_article("a"), event="e", follow_up=False, now=T0)
    mail_id = store.add_mail("<m1@gmail.com>", "s", [sid], now=T0)
    store.mark_mail_ok(mail_id, now=T0)
    store.mark_mail_blocked(mail_id)   # 늦게 온 차단 안내
    [story] = store.pending_stories()
    assert (story.status, story.link_ok, story.sent_at) == ("pending", False, None)
    assert [m.status for m in store.mails_on(T0.date())] == ["blocked"]


def test_recent_stories_includes_pending_and_window(tmp_path):
    store = _store(tmp_path)
    old = store.add_story(_article("old"), event="옛 소식", follow_up=False, now=T0 - timedelta(days=8))
    store.mark_mail_ok(store.add_mail("<o@g>", "s", [old], now=T0 - timedelta(days=8)), now=T0 - timedelta(days=8))
    sent = store.add_story(_article("s"), event="보낸 소식", follow_up=False, now=T0 - timedelta(days=1))
    store.mark_mail_ok(store.add_mail("<m@g>", "s", [sent], now=T0 - timedelta(days=1)), now=T0 - timedelta(days=1))
    pending = store.add_story(_article("p"), event="보낼 소식", follow_up=True, now=T0)
    ids = [s.id for s in store.recent_stories(T0 - timedelta(days=7))]
    assert ids == [sent, pending] and old not in ids


def test_judged_ids_and_meta_roundtrip(tmp_path):
    store = _store(tmp_path)
    store.record_judged(_article("a"), Decision("a1", "drop", None, "a1", "", "관련 없음"), None, now=T0)
    assert store.judged_ids(["https://x/a", "a", "b"]) == {"a"}
    assert store.get_time("last_checked") is None
    store.set_time("last_checked", T0)
    store.set_int("judge_failures", 2)
    store.close()
    again = AlertStore(tmp_path / "alert.db")
    assert again.get_time("last_checked") == T0 and again.get_int("judge_failures") == 2
    assert again.get_int("send_failures") == 0


def test_sent_stories_on_day_only(tmp_path):
    store = _store(tmp_path)
    yday = store.add_story(_article("y"), event="어제", follow_up=False, now=T0 - timedelta(days=1))
    store.mark_mail_ok(store.add_mail("<y@g>", "s", [yday], now=T0 - timedelta(days=1)), now=T0 - timedelta(days=1))
    today = store.add_story(_article("t"), event="오늘", follow_up=False, now=T0)
    store.mark_mail_ok(store.add_mail("<t@g>", "s", [today], now=T0), now=T0)
    assert [s.id for s in store.sent_stories_on(T0.date())] == [today]
    assert [m.message_id for m in store.mails_to_recheck(T0 - timedelta(minutes=30))] == ["<t@g>"]


def test_judged_rows_keep_decision_and_story(tmp_path):
    store = _store(tmp_path)
    sid = store.add_story(_article("a"), event="e", follow_up=False, now=T0)
    store.record_judged(_article("a"), Decision("a", "new", None, "g", "e", ""), sid, now=T0)
    store.record_judged(_article("b"), Decision("b", "same", sid, "g", "e", ""), sid, now=T0)
    store.record_judged(_article("c"), Decision("c", "drop", None, "c", "", ""), None, now=T0)
    assert store.judged_rows() == [("a", "new", sid), ("b", "same", sid), ("c", "drop", None)]


def test_chain_and_last_delivered_mail(tmp_path):
    store = _store(tmp_path)
    assert store.chain_on(T0.date()) == ([], None) and store.last_delivered_mail() is None
    store.mark_mail_ok(store.add_mail("<y@g>", "s", [], now=T0 - timedelta(days=1), thread_index="Y"),
                       now=T0 - timedelta(days=1))
    store.mark_mail_blocked(store.add_mail("<b@g>", "s", [], now=T0, thread_index="B"))
    store.mark_mail_ok(store.add_mail("<a@g>", "s", [], now=T0 + timedelta(minutes=1), thread_index="A"),
                       now=T0 + timedelta(minutes=1))
    store.add_mail("<c@g>", "s", [], now=T0 + timedelta(minutes=2), thread_index="AC")   # 확인 전(checking)도 받은 메일
    assert store.chain_on(T0.date()) == (["<a@g>", "<c@g>"], "A")    # 막힌 메일·어제 메일 제외, 뿌리는 그날 첫 메일
    assert store.last_delivered_mail().message_id == "<c@g>"


def test_story_keeps_kind_and_urgent(tmp_path):
    store = _store(tmp_path)
    store.add_story(_article("a"), event="e", follow_up=False, now=T0)
    store.add_story(_article("b"), event="사설", follow_up=False, now=T0, kind="opinion")
    store.add_story(_article("c"), event="심의 개시", follow_up=True, now=T0, urgent=True)
    assert [(s.kind, s.urgent) for s in store.pending_stories()] == [
        ("news", False), ("opinion", False), ("news", True)]


def test_digest_mail_kept_out_of_alert_chain(tmp_path):
    """하루 모음은 따로 가는 메일 — 수시 알림 대화·시간대 시작·간격 계산에 넣지 않는다."""
    store = AlertStore(tmp_path / "alert.db")
    store.mark_mail_ok(store.add_mail("<a@g>", "s", [], now=T0, thread_index="A"), now=T0)
    store.mark_mail_ok(store.add_mail("<d@g>", "d", [], now=T0 + timedelta(minutes=5), thread_index="D", kind="digest"),
                       now=T0 + timedelta(minutes=5))
    assert store.chain_on(T0.date()) == (["<a@g>"], "A")
    assert store.last_delivered_mail().message_id == "<a@g>"
    assert [m.kind for m in store.mails_on(T0.date())] == ["alert", "digest"]
    assert [m.message_id for m in store.mails_on(T0.date(), kind="digest")] == ["<d@g>"]


def test_story_keeps_url_and_title_can_change(tmp_path):
    store = _store(tmp_path)
    sid = store.add_story(_article("a", naver=""), event="e", follow_up=False, now=T0)
    [story] = store.pending_stories()
    assert story.url == "https://outlet.example/a"
    store.set_title(sid, "공정위 바뀐 제목")                     # 언론사가 제목을 바꿨을 때
    assert store.pending_stories()[0].title == "공정위 바뀐 제목"
