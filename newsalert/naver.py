"""네이버 뉴스 검색 API 클라이언트.

- 인증키는 머리글에만 넣고 주소·기록·오류 문장에는 넣지 않는다.
- 요청 사이 최소 간격 + 지수 백오프(429·5xx).
- 뉴스 검색에는 날짜 거르기가 없어서 sort=date(최신순)로 받다가 기간보다 오래된 기사가 나오면 멈춘다.
- start + display - 1 이 1,000 을 넘으면 더 볼 수 없다 → last_truncated 로 알린다.

두 가지 접속 방식을 쓸 수 있다(응답 형식은 같다).
  hub     — 네이버 클라우드 NAVER API HUB (naverapihub.apigw.ntruss.com). 운영에서 쓴 방식
  openapi — 네이버 개발자센터 검색 API (openapi.naver.com)
"""

from __future__ import annotations

import html
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Callable, Iterator
from urllib.parse import urlsplit

import requests

_TAG_RE = re.compile(r"<[^>]+>")
_NAVER_NEWS_HOSTS = frozenset({"n.news.naver.com", "news.naver.com", "m.news.naver.com"})

# 방식 → (기본 주소, 경로 모양, (ID 머리글, 비밀값 머리글))
API_STYLES = {
    "hub": ("https://naverapihub.apigw.ntruss.com/search/v1", "{base}/{kind}",
            ("X-NCP-APIGW-API-KEY-ID", "X-NCP-APIGW-API-KEY")),
    "openapi": ("https://openapi.naver.com/v1/search", "{base}/{kind}.json",
                ("X-Naver-Client-Id", "X-Naver-Client-Secret")),
}


class NaverError(RuntimeError):
    """정리된 API 실패."""


class AuthError(NaverError):
    """401/403 — 키가 틀렸거나 그 API 를 쓰도록 등록하지 않음."""


class QuotaExceeded(NaverError):
    """429 가 다시 시도한 뒤에도 계속됨."""


class RequestRejected(NaverError):
    """그 밖의 4xx — 검색어 자체가 거부됨. 다시 해도 같다."""


@dataclass(frozen=True)
class ClientOptions:
    api: str = "hub"
    base_url: str = ""            # 비우면 api 방식의 기본 주소
    display: int = 100
    max_start: int = 1000
    timeout_seconds: float = 20.0
    max_attempts: int = 4
    backoff_initial_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    request_interval_seconds: float = 0.2


def strip_markup(text: str) -> str:
    """<b> 강조 태그와 HTML 엔티티 제거."""
    return html.unescape(_TAG_RE.sub("", text or "")).strip()


def naver_news_link(link: str) -> str:
    """네이버 뉴스에 실린 기사 주소면 그대로, 아니면 빈 문자열(메일 링크용)."""
    host = urlsplit(link or "").netloc.lower().split(":")[0]
    return link if host in _NAVER_NEWS_HOSTS else ""


def normalize_news_item(raw: dict) -> dict | None:
    """뉴스 항목 → {title, url, naver_url, description, published_at}. 날짜·링크가 없으면 None."""
    try:
        published_at = parsedate_to_datetime(raw.get("pubDate") or "")
    except (TypeError, ValueError):
        return None
    if published_at.tzinfo is None:
        return None
    url = raw.get("originallink") or raw.get("link") or ""
    if not url:
        return None
    return {
        "title": strip_markup(raw.get("title", "")),
        "url": url,
        "naver_url": naver_news_link(raw.get("link") or ""),
        "description": strip_markup(raw.get("description", "")),
        "published_at": published_at,
    }


class NaverClient:
    """요청 간격을 지키는 검색 클라이언트. 인증키를 기록하지 않는다."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        options: ClientOptions | None = None,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not client_id.strip() or not client_secret.strip():
            raise ValueError("NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 이 비어 있습니다.")
        self.options = options or ClientOptions()
        if self.options.api not in API_STYLES:
            raise ValueError(f"naver.api 는 {sorted(API_STYLES)} 중 하나여야 합니다: {self.options.api!r}")
        default_base, self._path, (id_header, secret_header) = API_STYLES[self.options.api]
        self._base = (self.options.base_url or default_base).rstrip("/")
        self._headers = {id_header: client_id, secret_header: client_secret}
        self.session = session or requests.Session()
        self._sleep = sleep
        self._last_request_at: float | None = None
        self.calls_made = 0
        self.last_truncated = False
        self.last_skipped = 0

    def search(
        self, kind: str, query: str, *, start: int = 1, display: int | None = None, sort: str | None = None
    ) -> dict:
        display = display or self.options.display
        if start < 1 or start + display - 1 > self.options.max_start:
            raise ValueError(f"start={start}, display={display} 는 열람 상한({self.options.max_start})을 넘습니다.")
        params: dict = {"query": query, "display": display, "start": start}
        if sort:
            params["sort"] = sort
        public = f"{kind} query={query!r} start={start}"
        url = self._path.format(base=self._base, kind=kind)
        for attempt in range(1, self.options.max_attempts + 1):
            self._respect_interval()
            try:
                response = self.session.get(url, headers=self._headers, params=params,
                                            timeout=self.options.timeout_seconds)
            except requests.RequestException as exc:
                self._last_request_at = time.monotonic()
                if attempt == self.options.max_attempts:
                    raise NaverError(f"네트워크 실패({type(exc).__name__}); {public}") from None
                self._backoff(attempt)
                continue
            self._last_request_at = time.monotonic()
            self.calls_made += 1
            status = response.status_code
            if status == 200:
                return self._payload(response, public)
            hint = self._error_hint(response)
            if status in (401, 403):
                raise AuthError(f"HTTP {status} {hint}; {public}")
            if status == 429 or status >= 500:
                if attempt == self.options.max_attempts:
                    error = QuotaExceeded if status == 429 else NaverError
                    raise error(f"HTTP {status} {hint}; {public}")
                self._backoff(attempt)
                continue
            raise RequestRejected(f"HTTP {status} {hint}; {public}")
        raise AssertionError("unreachable")

    def iter_news(self, query: str, *, not_before: datetime) -> Iterator[dict]:
        """sort=date 최신순. not_before 보다 오래된 기사가 나오면 멈춘다.

        끝나면 last_truncated(1,000건 상한 도달)와 last_skipped(날짜·링크 없음)가 갱신된다.
        """
        self.last_truncated = False
        self.last_skipped = 0
        display = self.options.display
        start = 1
        while True:
            if start + display - 1 > self.options.max_start:
                self.last_truncated = True
                return
            payload = self.search("news", query, start=start, sort="date")
            items = payload.get("items") or []
            for raw in items:
                item = normalize_news_item(raw)
                if item is None:
                    self.last_skipped += 1
                    continue
                if item["published_at"] < not_before:
                    return  # 최신순이라 이후 항목은 모두 더 오래됐다
                yield item
            if len(items) < display:
                return
            start += display

    @staticmethod
    def _payload(response, public: str) -> dict:
        try:
            payload = response.json()
        except ValueError:
            raise NaverError(f"응답이 JSON 이 아닙니다; {public}") from None
        if not isinstance(payload, dict) or "items" not in payload:
            raise NaverError(f"응답에 items 가 없습니다; {public}")
        return payload

    @staticmethod
    def _error_hint(response) -> str:
        """오류 본문에서 코드·메시지만. 머리글(키)은 넣지 않는다.

        hub: {"error": {"errorCode", "message"}}, openapi: {"errorCode", "errorMessage"}."""
        try:
            body = response.json()
        except ValueError:
            return ""
        if not isinstance(body, dict):
            return ""
        error = body.get("error")
        if isinstance(error, dict):
            return f"(errorCode={error.get('errorCode', '')}, message={error.get('message', '')!r})"
        if "errorCode" in body or "errorMessage" in body:
            return f"(errorCode={body.get('errorCode', '')}, message={body.get('errorMessage', '')!r})"
        return ""

    def _respect_interval(self) -> None:
        if self._last_request_at is None:
            return
        remaining = self.options.request_interval_seconds - (time.monotonic() - self._last_request_at)
        if remaining > 0:
            self._sleep(remaining)

    def _backoff(self, attempt: int) -> None:
        base = min(self.options.backoff_initial_seconds * (2 ** (attempt - 1)), self.options.backoff_max_seconds)
        self._sleep(base + random.uniform(0, min(0.5, base * 0.1)))
