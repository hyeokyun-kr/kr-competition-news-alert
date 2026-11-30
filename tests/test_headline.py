"""보내기 전 검색 링크 확인(언론사가 기사를 낸 뒤 제목을 바꾼 경우). 네이버 검색·언론사 페이지·robots.txt 는 가짜."""

from __future__ import annotations

from datetime import datetime

from newsalert.headline import RobotsCheck, fresh_title, page_title
from newsalert.model import KST, Story
from newsalert.urls import canonical_url

URL = "https://news.yesi-economy.example/news/articleView.html?idxno=1234567"
OLD = "가상부-업계 릴레이 면담서 나온 건의사항은"
NEW = "입찰 담합 제재 이후…업계가 건의한 내용은"
PAGE = (f'<html><head><meta property="og:site_name" content="예시경제">'
        f'<meta property="og:title" content="{NEW.replace("…", "&hellip;")} - 예시경제"></head></html>')
T = datetime(2026, 11, 25, 10, 8, tzinfo=KST)


def story(title=OLD, *, url=URL, naver_url="", link_ok=True) -> Story:
    return Story(id=1, event="e", title=title, naver_url=naver_url, outlet="예시경제", published_at=T,
                 follow_up=True, link_ok=link_ok, status="pending", created_at=T, sent_at=None, url=url)


class FakeSearch:
    """제목에 NEW 의 핵심 낱말이 있을 때만 그 기사를 돌려줌(옛 제목 0건, 새 제목 찾음)."""

    def __init__(self, error=None):
        self.queries, self.error = [], error

    def __call__(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return [URL.replace("https", "http"), "https://other.example/1"] if "건의한 내용" in query else []


def test_page_title_unescapes_and_drops_site_name():
    assert page_title(PAGE) == NEW
    assert page_title("<meta content='제목 | 샘플경제' property='og:title'><meta name='og:site_name' content='샘플경제'>") == "제목"
    assert page_title("<title>제목 - 매체</title>") == ""                       # og:title 없으면 빈 값(그대로 둠)
    assert page_title('<meta property="og:title" content="A - B">') == "A - B"   # 사이트 이름 모르면 떼지 않음


def test_title_changed_by_outlet_is_replaced():
    search = FakeSearch()
    assert fresh_title(story(), search=search, fetch_html=lambda url: PAGE, canonical=canonical_url) == NEW
    assert len(search.queries) == 2                                              # 옛 제목(0건) → 새 제목(찾음)


def test_found_title_left_alone_without_fetching_page():
    def no_fetch(url):
        raise AssertionError("찾히면 언론사 페이지를 가져오지 않는다")
    assert fresh_title(story(NEW), search=FakeSearch(), fetch_html=no_fetch, canonical=canonical_url) is None


def test_page_title_that_search_cannot_find_is_not_used():
    page = '<meta property="og:title" content="엉뚱한 제목">'
    assert fresh_title(story(), search=FakeSearch(), fetch_html=lambda url: page, canonical=canonical_url) is None


def test_skip_naver_links_hidden_links_and_naver_pages():
    def boom(*args):
        raise AssertionError("확인하지 않아야 함")
    for s in (story(naver_url="https://n.news.naver.com/mnews/article/999/1"), story(link_ok=False),
              story(url=""), story(url="https://news.naver.com/main/read.naver?oid=1")):
        assert fresh_title(s, search=boom, fetch_html=boom, canonical=canonical_url) is None


def test_errors_leave_title_as_is():
    assert fresh_title(story(), search=FakeSearch(error=RuntimeError("API 오류")), fetch_html=lambda url: PAGE,
                       canonical=canonical_url) is None

    def down(url):
        raise OSError("timeout")
    assert fresh_title(story(), search=FakeSearch(), fetch_html=down, canonical=canonical_url) is None


def test_robots_rules_are_followed_and_cached_per_host():
    asked = []

    def robots(url):
        asked.append(url)
        return "User-agent: *\nDisallow: /news/\n" if "yesi" in url else None

    check = RobotsCheck("kr-competition-news-alert/0.1", robots)
    assert check.allowed(URL) is False                                           # /news/ 막힘
    assert check.allowed("https://news.yesi-economy.example/about") is True
    assert check.allowed("https://other.example/a/1") is True                    # robots.txt 없음(404) → 허용
    assert asked == ["https://news.yesi-economy.example/robots.txt", "https://other.example/robots.txt"]


def test_robots_agent_specific_block_and_unreachable_robots():
    check = RobotsCheck("kr-competition-news-alert/0.1",
                        lambda url: "User-agent: kr-competition-news-alert\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    assert check.allowed("https://x.example/a") is False

    def broken(url):
        raise OSError("503")
    assert RobotsCheck("ua", broken).allowed("https://y.example/a") is False    # 확인 못 하면 가져오지 않는다


def test_unreachable_robots_is_asked_once_per_cycle():
    asked = []

    def broken(url):
        asked.append(url)
        raise OSError("timeout")
    check = RobotsCheck("ua", broken)
    assert check.allowed("https://y.example/a") is False and check.allowed("https://y.example/b") is False
    assert asked == ["https://y.example/robots.txt"]
