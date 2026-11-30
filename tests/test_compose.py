"""메일 모양: 번호 + 제목(링크) + 매체·시각, 아래에 '오늘 앞서 보낸 기사'.

제목은 날짜만, 첫 줄은 '새 소식 x건', 그 밑에 시간대, 같은 날 메일은 Outlook 한 대화로 묶이는 머리글.
"""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta

from newsalert.compose import compose, lead_for, outlet_label, subject_for
from newsalert.links import search_url
from newsalert.model import Story
from newsalert.model import KST

T0 = datetime(2026, 11, 5, 12, 0, tzinfo=KST)
NAVER = "https://n.news.naver.com/mnews/article/055/1"


def _story(sid: int, title: str, *, naver: str = NAVER, link_ok: bool = True, follow_up: bool = False,
           minutes: int = 0) -> Story:
    at = T0 + timedelta(minutes=minutes)
    return Story(id=sid, event=title, title=title, naver_url=naver, outlet="SBS", published_at=at,
                 follow_up=follow_up, link_ok=link_ok, status="pending", created_at=at, sent_at=None)


def _html(msg) -> str:
    return msg.get_body(("html",)).get_content()


def _text(msg) -> str:
    return msg.get_body(("plain",)).get_content()


def _mail(new, **kw):
    kw.setdefault("start", T0.replace(hour=8))
    return compose(list(new), now=T0, sender="alert@example.com", sender_name="공정거래 기사 알림",
                   to=["team@example.com"], **kw)


def test_subject_is_date_only():
    assert subject_for(T0) == "[공정거래 기사] 2026/11/05(목)"          # 같은 날은 같은 제목 → 한 체인
    assert subject_for(T0.replace(day=9)) == "[공정거래 기사] 2026/11/09(월)"


def test_lead_shows_count_and_window():
    assert lead_for(3, T0.replace(hour=8), T0) == ("새 소식 3건", "오전 8:00 ~ 오후 12:00")
    assert lead_for(1, T0.replace(hour=0, minute=19, second=29), T0.replace(hour=9, minute=5, second=7), seq=2) \
        == ("#2 | 새 소식 1건", "오전 12:19 ~ 오전 9:05")
    friday = datetime(2026, 11, 6, 19, 0, tzinfo=KST)
    monday = datetime(2026, 11, 9, 8, 0, 3, tzinfo=KST)
    assert lead_for(9, friday, monday)[1] == "11/06(금) 오후 7:00 ~ 오전 8:00"   # 날이 바뀌면 시작에 날짜


def test_lead_is_first_line():
    msg = _mail([_story(1, "가"), _story(2, "나")])
    assert _text(msg).splitlines()[:2] == ["새 소식 2건", "오전 8:00 ~ 오후 12:00"]
    html = _html(msg)
    assert html.index("새 소식 2건<br>") < html.index("오전 8:00 ~ 오후 12:00</span></p>") < html.index("가")
    assert "color:#000;\">오전 8:00 ~ 오후 12:00</span>" in html   # 시간 줄은 검은 글씨
    assert msg["Subject"] == msg["Thread-Topic"] == "[공정거래 기사] 2026/11/05(목)"


def test_first_mail_of_day_starts_thread():
    msg = _mail([_story(1, "가")])
    assert msg["In-Reply-To"] is None and msg["References"] is None
    index = base64.b64decode(msg["Thread-Index"])
    assert len(index) == 22 and index[0] == 0x01                       # FILETIME 앞 6바이트 + GUID 16바이트


def test_later_mail_joins_chain():
    root = _mail([_story(1, "가")])["Thread-Index"]
    msg = _mail([_story(2, "나")], chain=["<a@gmail.com>", "<b@gmail.com>"], thread_root=root)
    assert msg["In-Reply-To"] == "<b@gmail.com>" and msg["References"] == "<a@gmail.com> <b@gmail.com>"
    index = base64.b64decode(msg["Thread-Index"])
    assert len(index) == 27 and index[:22] == base64.b64decode(root)   # 첫 메일 + 5바이트


def test_bcc_hidden_from_to():
    msg = _mail([_story(1, "가")], bcc=["lead@example.com"])
    assert msg["To"] == "team@example.com" and msg["Bcc"] == "lead@example.com"
    assert _mail([_story(1, "가")])["Bcc"] is None


def test_body_lists_new_then_earlier():
    msg = _mail([_story(3, "새 소식 하나"), _story(4, "새 소식 둘", naver="")],
                earlier=[_story(1, "아침 소식", minutes=-200)])
    assert msg["From"] == "공정거래 기사 알림 <alert@example.com>" and msg["To"] == "team@example.com"
    assert msg["Message-ID"].endswith("@example.com>")   # 보내는 주소의 도메인
    html = _html(msg)
    assert html.index("새 소식 하나") < html.index("새 소식 둘") < html.index("오늘 앞서 보낸 기사 (1건)") < html.index("아침 소식")
    assert f'href="{NAVER}"' in html
    assert search_url("새 소식 둘").replace("&", "&amp;") in html     # 네이버 주소 없으면 검색 주소
    assert "SBS · 11/05 12:00" in html
    text = _text(msg)
    assert "1. 새 소식 하나" in text and "3. 아침 소식" in text and NAVER in text


def test_earlier_rows_keep_daytime_look():
    """앞서 보낸 기사도 새 소식과 같은 모양 — 회색, 점선, 매체·시각 둘째 줄."""
    msg = _mail([_story(2, "새 소식")], earlier=[_story(1, "아침 소식", minutes=-200)])
    html = _html(msg)
    earlier = html[html.index("오늘 앞서 보낸 기사"):]
    assert "font-size:10pt" in earlier and "border-bottom:1px dotted #bbb;color:#888;" in earlier
    assert "아침 소식" in earlier and "SBS · 11/05 08:40" in earlier
    assert "2. 아침 소식 (SBS 11/05 08:40)" in _text(msg)


def test_no_earlier_section_when_first_mail():
    assert "앞서 보낸" not in _html(_mail([_story(1, "가")]))


def test_sequence_number_in_body_by_default():
    msg = _mail([_story(1, "가")], seq=3)
    assert _text(msg).splitlines()[:2] == ["#3 | 새 소식 1건", "오전 8:00 ~ 오후 12:00"]
    assert msg["Subject"] == msg["Thread-Topic"] == "[공정거래 기사] 2026/11/05(목)"


def test_sequence_number_in_subject_keeps_thread_topic():
    msg = _mail([_story(1, "가")], seq=3, seq_in_subject=True)
    assert msg["Subject"] == "[#3] [공정거래 기사] 2026/11/05(목)"
    assert msg["Thread-Topic"] == "[공정거래 기사] 2026/11/05(목)"
    assert _text(msg).splitlines()[:2] == ["새 소식 1건", "오전 8:00 ~ 오후 12:00"]


def test_cc_visible():
    msg = _mail([_story(1, "가")], cc=["lead@example.com"])
    assert msg["Cc"] == "lead@example.com" and msg["Bcc"] is None
    assert _mail([_story(1, "가")])["Cc"] is None


def test_no_link_for_blocked_story():
    msg = _mail([_story(1, "막혔던 소식", link_ok=False, naver=""), _story(2, "같이 막혔던 것", link_ok=False)])
    html, text = _html(msg), _text(msg)
    assert "href" not in html and "http" not in text
    assert "막혔던 소식" in html and "같이 막혔던 것" in html


def test_outlet_label_drops_domain_dots():
    assert outlet_label("newstomato.com") == "newstomato"
    assert outlet_label("news.einfomax.co.kr") == "einfomax"
    assert outlet_label("dream.kotra.or.kr") == "kotra"
    assert outlet_label("www.the-today.com") == "the-today"
    assert outlet_label("lkp.news") == "lkp"
    assert outlet_label("연합뉴스") == "연합뉴스" and outlet_label("SBS") == "SBS"
    assert outlet_label("대통령실 브리핑") == "대통령실 브리핑"


def test_domain_outlet_not_written_as_address():
    # 매체명 'newstomato.com' 을 그대로 실으면 메일 보안이 주소로 읽어 스팸함으로 보낼 수 있다
    msg = _mail([replace(_story(1, "가상협회-가상법무법인 MOU"), outlet="newstomato.com"),
                 replace(_story(2, "릴 기술 분쟁"), outlet="news.mtn.co.kr"), _story(3, "한글 매체")])
    html, text = _html(msg), _text(msg)
    for body in (html, text):
        assert "newstomato.com" not in body and "mtn.co.kr" not in body
    assert "newstomato · " in html and "mtn · " in html and "SBS · " in html
    assert "(newstomato " in text and "(mtn " in text and "(SBS " in text


def test_escapes_html_in_title():
    msg = _mail([_story(1, '"가나마켓 <로켓> & 공정위"')])
    html = _html(msg)
    assert "&lt;로켓&gt; &amp; 공정위" in html and "<로켓>" not in html


def test_follow_up_marked():
    msg = _mail([_story(1, "석화 담합 1심 판결", follow_up=True)])
    assert "[후속] 석화 담합 1심 판결" in _html(msg) and "[후속] 석화 담합 1심 판결" in _text(msg)


def test_sections_put_news_first_then_opinion_then_reaction():
    from dataclasses import replace

    from newsalert.compose import sections
    news, opinion, reaction = _story(1, "공정위 제재"), replace(_story(2, "[사설] 제재 평가"), kind="opinion"), \
        replace(_story(3, "단체 성명"), kind="reaction")
    assert [(label, [s.id for s in group]) for label, group in sections([reaction, opinion, news])] == [
        ("", [1]), ("사설·칼럼", [2]), ("반응", [3])]
    assert sections([opinion]) == [("사설·칼럼", [opinion])]            # 빈 구역은 머리말도 없음
    msg = _mail([reaction, opinion, news], earlier=[_story(9, "아침 소식")])
    html = _html(msg)
    assert html.index("공정위 제재") < html.index(">사설·칼럼</p>") < html.index("[사설] 제재 평가") \
        < html.index(">반응</p>") < html.index("단체 성명") < html.index("오늘 앞서 보낸 기사")
    text = _text(msg)
    assert "1. 공정위 제재" in text and "2. [사설] 제재 평가" in text and "3. 단체 성명" in text
    assert "4. 아침 소식" in text                                      # 앞서 보낸 기사 번호는 이어서
    assert "새 소식 3건" in text and "중요" not in html


def test_sections_order_with_foreign_and_firm():
    from dataclasses import replace

    from newsalert.compose import sections
    kinds = ["firm", "reaction", "news", "opinion", "foreign"]
    stories = [replace(_story(n, f"소식 {n}"), kind=k) for n, k in enumerate(kinds, 1)]
    assert [label for label, _ in sections(stories)] == ["", "해외", "사설·칼럼", "반응", "로펌·업계"]
    text = _text(_mail(stories))
    assert text.index("1. 소식 3") < text.index("[해외]") < text.index("2. 소식 5") < text.index("[로펌·업계]") \
        < text.index("5. 소식 1")


def test_digest_sections_and_subject():
    from newsalert.compose import compose_digest
    base = dict(title="t", naver_url="", outlet="연합뉴스", published_at=T0, follow_up=False, link_ok=True,
                status="pending", created_at=T0, sent_at=None)
    stories = [Story(id=1, event="e", kind="local", **base), Story(id=2, event="e", kind="opinion", **base),
               Story(id=3, event="e", kind="corp", **base)]
    msg = compose_digest(stories, now=T0, sender="s@example.com", sender_name="공정거래 기사 알림", to=["a@b"])
    lines = msg.get_body(("plain",)).get_content().splitlines()
    assert lines[0] == "기타 소식 3건"
    assert [line for line in lines if line.startswith("[")] == ["[사설·칼럼]", "[기업 내부거래·지배구조]", "[지방]"]
    assert msg["Subject"].startswith("[공정거래 기사 모음] ") and msg["In-Reply-To"] is None
