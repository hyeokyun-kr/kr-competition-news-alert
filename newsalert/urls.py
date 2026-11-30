"""기사 주소 정규화와 매체 이름."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_KEYS = frozenset({"fbclid", "gclid"})


def canonical_url(url: str) -> str:
    """같은 기사를 같은 키로: https 고정, 호스트 소문자, 추적 파라미터·조각·끝 슬래시 제거."""
    parts = urlsplit(url.strip())
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in _TRACKING_KEYS
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", parts.netloc.lower(), path, urlencode(query), ""))


def outlet_name(url: str, outlets: dict[str, str]) -> str:
    """도메인 → 매체명(config/outlets.yaml). 가장 긴 접미사가 이긴다(biz.chosun.com 이 chosun.com 보다 먼저).

    표에 없으면 호스트명 그대로(메일에 실을 때는 compose.outlet_label 이 점을 뺀다)."""
    host = urlsplit(url).netloc.lower().split(":")[0]
    for domain in sorted(outlets, key=len, reverse=True):
        if host == domain or host.endswith("." + domain):
            return outlets[domain]
    return host.removeprefix("www.")
