"""네이버 뉴스 검색 클라이언트 — 네트워크 없이 가짜 세션으로."""

from __future__ import annotations

from datetime import datetime, timedelta
from email.utils import format_datetime

import pytest

from newsalert.model import KST
from newsalert.naver import (
    AuthError, ClientOptions, NaverClient, NaverError, QuotaExceeded, RequestRejected, naver_news_link,
    normalize_news_item, strip_markup,
)

SECRET = "s3cr3t-value"
BASE = datetime(2026, 10, 8, 13, 0, tzinfo=KST)


class FakeResponse:
    def __init__(self, status_code: int, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, *, headers, params, timeout):
        self.calls.append({"url": url, "headers": headers, "params": dict(params)})
        return self.responses.pop(0)


def _client(responses, **options):
    session = FakeSession(responses)
    opts = ClientOptions(request_interval_seconds=0, **options)
    return NaverClient("client-id", SECRET, options=opts, session=session, sleep=lambda seconds: None), session


def _item(title: str, minutes_ago: int, uid: str) -> dict:
    return {
        "title": title,
        "originallink": f"https://outlet.example/view/{uid}",
        "link": "https://n.news.naver.com/mnews/article/999/0001",
        "description": f"<b>{title}</b> 요약",
        "pubDate": format_datetime(BASE - timedelta(minutes=minutes_ago)),
    }


def _page(*items) -> FakeResponse:
    return FakeResponse(200, {"items": list(items)})


def test_hub_search_uses_hub_url_headers_and_params():
    client, session = _client([_page()])
    client.search("news", "공정위", sort="date")
    call = session.calls[0]
    assert call["url"] == "https://naverapihub.apigw.ntruss.com/search/v1/news"
    assert call["headers"] == {"X-NCP-APIGW-API-KEY-ID": "client-id", "X-NCP-APIGW-API-KEY": SECRET}
    assert call["params"] == {"query": "공정위", "display": 100, "start": 1, "sort": "date"}


def test_openapi_style_url_and_headers():
    client, session = _client([_page()], api="openapi")
    client.search("news", "공정위", sort="date")
    call = session.calls[0]
    assert call["url"] == "https://openapi.naver.com/v1/search/news.json"
    assert call["headers"] == {"X-Naver-Client-Id": "client-id", "X-Naver-Client-Secret": SECRET}
    with pytest.raises(ValueError):
        NaverClient("a", "b", ClientOptions(api="other"))
    with pytest.raises(ValueError):
        NaverClient(" ", "b")


def test_base_url_override():
    client, session = _client([_page()], base_url="https://proxy.example/search/")
    client.search("news", "q")
    assert session.calls[0]["url"] == "https://proxy.example/search/news"


def test_auth_error_reports_code_without_secret():
    body = {"error": {"errorCode": "200", "message": "Authentication Failed", "details": "x"}}
    client, _ = _client([FakeResponse(401, body)])
    with pytest.raises(AuthError) as excinfo:
        client.search("news", "공정위")
    assert "errorCode=200" in str(excinfo.value)
    assert SECRET not in str(excinfo.value)


def test_openapi_error_body_and_rejected_query():
    client, _ = _client([FakeResponse(400, {"errorMessage": "Incorrect query request.", "errorCode": "SE01"})],
                        api="openapi")
    with pytest.raises(RequestRejected) as excinfo:
        client.search("news", "q")
    assert "SE01" in str(excinfo.value) and SECRET not in str(excinfo.value)


def test_429_is_retried_then_quota_exceeded():
    client, session = _client([FakeResponse(429, {})] * 2, max_attempts=2)
    with pytest.raises(QuotaExceeded):
        client.search("news", "공정위")
    assert len(session.calls) == 2


def test_server_error_retried_then_naver_error_and_bad_json():
    client, session = _client([FakeResponse(500, {}), _page(_item("a", 0, "a"))], max_attempts=2)
    assert client.search("news", "q")["items"]
    assert len(session.calls) == 2
    client, _ = _client([FakeResponse(200, ValueError("not json"))])
    with pytest.raises(NaverError):
        client.search("news", "q")


def test_iter_news_stops_at_not_before():
    client, _ = _client([_page(_item("a", 0, "a"), _item("b", 10, "b"), _item("c", 120, "c"))])
    items = list(client.iter_news("q", not_before=BASE - timedelta(minutes=60)))
    assert [i["title"] for i in items] == ["a", "b"]
    assert client.last_truncated is False


def test_iter_news_paginates_and_flags_truncation():
    client, session = _client(
        [_page(_item("a", 0, "a"), _item("b", 1, "b")), _page(_item("c", 2, "c"), _item("d", 3, "d"))],
        display=2,
        max_start=4,
    )
    items = list(client.iter_news("q", not_before=BASE - timedelta(minutes=60)))
    assert len(items) == 4
    assert client.last_truncated is True
    assert [c["params"]["start"] for c in session.calls] == [1, 3]


def test_iter_news_counts_unusable_items():
    broken = {"title": "날짜 없음", "originallink": "https://outlet.example/view/x"}
    client, _ = _client([_page(broken, _item("정상", 5, "ok"))])
    assert [i["title"] for i in client.iter_news("q", not_before=BASE - timedelta(hours=1))] == ["정상"]
    assert client.last_skipped == 1


def test_normalize_rejects_missing_date_and_strips_markup():
    assert normalize_news_item({"title": "a", "link": "https://x"}) is None
    assert strip_markup("<b>가나마켓</b>&quot;") == '가나마켓"'


def test_normalize_keeps_naver_link():
    item = normalize_news_item(_item("공정위, 가나마켓 제재", 5, "a"))
    assert item["url"] == "https://outlet.example/view/a"
    assert item["naver_url"] == "https://n.news.naver.com/mnews/article/999/0001"
    assert item["description"] == "공정위, 가나마켓 제재 요약"


def test_normalize_non_naver_link_empty():
    raw = _item("공정위, 가나마켓 제재", 5, "a") | {"link": "https://outlet.example/view/a"}
    assert normalize_news_item(raw)["naver_url"] == ""
    assert naver_news_link("https://m.news.naver.com/read?x=1") == "https://m.news.naver.com/read?x=1"
    assert naver_news_link("https://blog.naver.com/x") == ""
