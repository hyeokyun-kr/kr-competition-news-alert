"""메일 링크: 네이버 뉴스 주소 우선, 없으면 네이버 뉴스 검색 주소. 언론사 주소는 쓰지 않는다."""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from newsalert.links import link_for, pick_representative, search_query, search_url
from newsalert.model import KST, Article

T0 = datetime(2026, 11, 5, 10, 0, tzinfo=KST)


def _article(uid: str, minutes: int, naver: str = "") -> Article:
    return Article(item_id=uid, title=f"제목 {uid}", url=f"https://small.example/{uid}", naver_url=naver,
                   outlet="작은매체", published_at=T0 + timedelta(minutes=minutes))


def test_search_url_strips_ellipsis():
    for title in ("공정위, 가나마켓 추가 제재 ...", "공정위, 가나마켓 추가 제재 …", "공정위, 가나마켓 추가 제재"):
        url = search_url(title)
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc, parts.path) == ("https", "search.naver.com", "/search.naver")
        assert parse_qs(parts.query) == {"where": ["news"], "query": ["공정위, 가나마켓 추가 제재"]}


def test_search_query_drops_word_cut_by_ellipsis():
    # 네이버가 긴 제목을 '...' 로 자르면 마지막 낱말이 반쪽('가처분'→'가...')이다. 반쪽 낱말을 넣으면 검색이 0건이 된다
    assert search_query("가나금속 경영권 분쟁 다시 불붙나 … 다라·마바, 이사 6명 직무정지 가...") == \
        "가나금속 경영권 분쟁 다시 불붙나 … 다라·마바, 이사 6명 직무정지"
    assert search_query("[차액가맹금소송] 가맹점주 233명, 가나치킨에 人당 1000만원으로 청구액 늘...") == \
        "[차액가맹금소송] 가맹점주 233명, 가나치킨에 人당 1000만원으로 청구액"
    assert search_query("공정위, 가나마켓 추가 제재…") == "공정위, 가나마켓 추가"
    assert search_query("공정위 가나마켓 제재, ...") == "공정위 가나마켓 제재"
    assert search_query("불붙나 … 다라...") == "불붙나"
    assert search_query("제재...") == "제재"
    assert search_query("공정위, 가나마켓 추가 제재") == "공정위, 가나마켓 추가 제재"


def test_link_for_prefers_naver():
    assert link_for("제목", "https://n.news.naver.com/mnews/article/999/1") == "https://n.news.naver.com/mnews/article/999/1"
    assert link_for("제목", "") == search_url("제목")


def test_pick_representative_prefers_naver_then_earliest():
    early, later_naver, latest_naver = _article("a", 0), _article("b", 5, "https://n.news.naver.com/b"), _article(
        "c", 9, "https://n.news.naver.com/c")
    assert pick_representative([latest_naver, early, later_naver]) is later_naver
    assert pick_representative([_article("y", 3), _article("x", 1)]).item_id == "x"


def test_article_cleans_linefeeds_and_surrogates():
    article = Article(item_id="x", title="공정위,\n가나마켓\r 제재 \ud83d끝", url="u", naver_url="", outlet="연합\n뉴스",
                      published_at=T0, summary="요약\t둘")
    assert (article.title, article.outlet, article.summary) == ("공정위, 가나마켓 제재 끝", "연합 뉴스", "요약 둘")
