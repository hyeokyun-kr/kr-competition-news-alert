"""메일에 넣는 링크. 언론사 주소는 Gmail 등 메일 보안에 걸려서(README 'Why' 절의 시험 결과) 네이버 주소만 쓴다."""

from __future__ import annotations

import re
from urllib.parse import quote

from newsalert.model import Article

_SEARCH = "https://search.naver.com/search.naver?where=news&query="
_TRAILING_ELLIPSIS = re.compile(r"\s*(\.{2,}|…)+\s*$")


def search_query(title: str) -> str:
    """검색어. 제목 끝의 '...'·'…' 는 뺀다.

    네이버가 긴 제목을 '...' 로 자르면 마지막 낱말이 반쪽('가처분'→'가...', '늘려'→'늘...')이라
    그대로 넣으면 검색 결과가 0건이다. 그래서 '...' 에 붙은 낱말까지 뺀다."""
    text = title.strip()
    cut = _TRAILING_ELLIPSIS.search(text)
    if cut is None:
        return text
    head = text[:cut.start()]
    words = head.split()
    if not cut.group(0)[0].isspace() and len(words) > 1:   # '...' 앞에 띄어쓰기가 없으면 잘린 낱말
        head = " ".join(words[:-1])
    return _TRAILING_ELLIPSIS.sub("", head).strip().rstrip(",·").strip()


def search_url(title: str) -> str:
    """네이버 뉴스 검색 결과 주소."""
    return _SEARCH + quote(search_query(title))


def link_for(title: str, naver_url: str) -> str:
    return naver_url or search_url(title)


def pick_representative(articles: list[Article]) -> Article:
    """같은 소식 기사 중 메일에 넣을 1건: 네이버 주소 있는 것 → 먼저 나온 것 → item_id."""
    return min(articles, key=lambda a: (not a.naver_url, a.published_at, a.item_id))
