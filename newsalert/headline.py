"""보내기 전에 '네이버 뉴스 검색' 링크가 그 기사를 실제로 찾는지 확인하고, 못 찾으면 언론사의 지금 제목으로 바꾼다.

언론사가 기사를 낸 뒤 제목을 바꾸면, 네이버 API 가 처음 준 제목으로 만든 검색 링크가 0건이 된다.
네이버 뉴스 주소가 있는 기사(naver_url)는 링크가 바로 기사라 확인하지 않는다.

확인은 네이버 검색 API(수집에 쓰는 것과 같은 키)로 한다.
새 제목은 언론사 기사 페이지의 og:title 이고, 그 제목으로 검색해 같은 기사가 나올 때만 바꾼다(엉뚱한 제목 방지).
네트워크 오류 등으로 확인을 못 하면 그대로 둔다(메일을 늦추지 않음). 네이버 페이지는 가져오지 않는다.
언론사 페이지는 robots.txt 가 허용할 때만 가져온다(RobotsCheck).
"""

from __future__ import annotations

import html
import re
from typing import Callable
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from newsalert.links import search_query
from newsalert.model import Story

_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_RE = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_SEPARATORS = (" - ", " | ", " : ", " < ", " :: ")
_NAVER_HOSTS = ("naver.com",)

# search(query) -> 검색 결과 기사 주소들(originallink·link). 확인 못 하면 예외.
Search = Callable[[str], list[str]]
# fetch_html(url) -> 페이지 HTML. 못 가져오면 예외.
FetchHtml = Callable[[str], str]


def _meta(page: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for tag in _META_RE.findall(page):
        attrs = {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3))
                 for m in _ATTR_RE.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in ("og:title", "og:site_name") and "content" in attrs and key not in found:
            found[key] = html.unescape(attrs["content"]).strip()
    return found


def page_title(page: str) -> str:
    """기사 페이지의 og:title. 끝에 ' - 매체명'·' | 매체명' 이 붙어 있으면 뗀다. 없으면 빈 문자열."""
    meta = _meta(page)
    title = re.sub(r"\s+", " ", meta.get("og:title", "")).strip()
    site = meta.get("og:site_name", "")
    if site:
        for sep in _SEPARATORS:
            if title.endswith(sep + site):
                title = title[: -len(sep + site)].strip()
    return title


def finds(search: Search, title: str, url: str, canonical: Callable[[str], str]) -> bool:
    """제목으로 만든 검색어로 그 기사(같은 주소)가 나오는가."""
    target = canonical(url)
    return any(canonical(found) == target for found in search(search_query(title)) if found)


def is_naver_host(url: str) -> bool:
    host = urlsplit(url).netloc.lower().split(":")[0]
    return any(host == h or host.endswith("." + h) for h in _NAVER_HOSTS)


def fresh_title(story: Story, *, search: Search, fetch_html: FetchHtml, canonical: Callable[[str], str]) -> str | None:
    """검색 링크가 기사를 못 찾고, 언론사의 지금 제목으로는 찾으면 그 제목. 아니면 None(그대로 둠)."""
    if story.naver_url or not story.url or not story.link_ok:
        return None
    if is_naver_host(story.url):
        return None  # 네이버 페이지는 가져오지 않는다
    try:
        if finds(search, story.title, story.url, canonical):
            return None
        title = page_title(fetch_html(story.url))
        if not title or title == story.title or not finds(search, title, story.url, canonical):
            return None
    except Exception:  # noqa: BLE001 — 확인 못 하면 그대로 보낸다
        return None
    return title


class RobotsCheck:
    """언론사 robots.txt 가 이 프로그램(user_agent)에게 그 주소를 허용하는가. 호스트마다 한 번만 받는다.

    get_text(robots 주소) → 본문, 없으면(4xx) None. 예외(네트워크·5xx)는 '확인 못 함' → 가져오지 않는다.
    4xx 를 '모두 허용'으로 보는 것은 RFC 9309 를 따른 것이다. 한 번 만든 이 객체(한 회차) 안에서는 호스트마다 한 번만 묻는다."""

    def __init__(self, user_agent: str, get_text: Callable[[str], str | None]) -> None:
        self.user_agent = user_agent
        self._get_text = get_text
        self._parsers: dict[str, RobotFileParser | None] = {}
        self._failed: set[str] = set()

    def allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self._failed:
            return False
        if origin not in self._parsers:
            try:
                text = self._get_text(origin + "/robots.txt")
            except Exception:  # noqa: BLE001
                self._failed.add(origin)   # 이번 회차에는 다시 묻지 않는다(다음 회차가 새로 받아 봄)
                return False
            if text is None:
                self._parsers[origin] = None
            else:
                parser = RobotFileParser()
                parser.parse(text.splitlines())
                self._parsers[origin] = parser
        parser = self._parsers[origin]
        return True if parser is None else parser.can_fetch(self.user_agent, url)
