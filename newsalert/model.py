"""수시 알림이 주고받는 값."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")

# 소식 종류. 메일에서 새 소식(news)은 맨 위, 나머지는 아래에 짧은 머리말로 나눈다(이 순서대로).
# DIGEST_KINDS 는 수시 알림에서 빼고 하루 한 통 모음(alert.yaml digest_at)으로 보낸다.
KINDS = ("news", "foreign", "opinion", "reaction", "firm", "corp", "local")
KIND_LABELS = {"foreign": "해외", "opinion": "사설·칼럼", "reaction": "반응", "firm": "로펌·업계",
               "corp": "기업 내부거래·지배구조", "local": "지방"}
DIGEST_KINDS = frozenset({"opinion", "corp", "local"})

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(text: str) -> str:
    """제어 문자와 짝 없는 서로게이트를 지운다 — 메일 제목·SQLite·LLM 입력에서 회차 전체를 멈추게 한다."""
    if not text:
        return text
    return "".join(ch for ch in _CONTROL.sub("", text) if not "\ud800" <= ch <= "\udfff")


def tidy(text: str) -> str:
    """줄바꿈·탭을 빈칸 하나로, 제어 문자·짝 없는 서로게이트는 지운다."""
    return clean_text(" ".join((text or "").split()))


@dataclass(frozen=True)
class Article:
    """수집한 기사 하나. url 은 언론사 주소(매체 이름·중복 판단용), 메일 링크는 naver_url 또는 검색 주소."""

    item_id: str
    title: str
    url: str
    naver_url: str
    outlet: str
    published_at: datetime
    summary: str = ""

    def __post_init__(self) -> None:
        for name in ("title", "outlet", "summary"):
            object.__setattr__(self, name, tidy(getattr(self, name)))


@dataclass(frozen=True)
class Decision:
    """LLM 판단 한 건. decision: drop(주제 밖)·same(이미 보낸/보낼 소식)·follow_up(같은 사건 새 국면)·new.

    ref 는 same·follow_up 의 기준 소식 번호, group 은 이번 회차에서 같은 소식끼리 같은 값.
    kind 는 news(사건·새 사실)·foreign(해외)·opinion(사설·칼럼)·reaction(반응)·firm(로펌·업계)·corp(기업 내부거래·지배구조
    의혹)·local(지방), urgent 는 정해진 발송 시각(send_times)을 기다리지 않고 바로 보낼 소식.
    """

    item_id: str
    decision: str
    ref: int | None
    group: str
    event: str
    reason: str
    kind: str = "news"
    urgent: bool = False


@dataclass(frozen=True)
class Story:
    """소식 하나 = 메일의 한 줄(대표 기사). status: pending(보낼 예정)·sent. link_ok 가 False 면 링크 없이 싣는다."""

    id: int
    event: str
    title: str
    naver_url: str
    outlet: str
    published_at: datetime
    follow_up: bool
    link_ok: bool
    status: str
    created_at: datetime
    sent_at: datetime | None
    kind: str = "news"       # KINDS — 메일 안 구역
    urgent: bool = False     # 바로 보낼 소식(메일에는 표시하지 않음)
    url: str = ""            # 언론사 원문 주소(메일에는 안 씀 — 보내기 전 검색 링크 확인용)


@dataclass(frozen=True)
class Mail:
    """보낸 메일. status: checking(차단 확인 전)·ok·blocked. kind: alert(수시 알림)·digest(하루 모음)."""

    id: int
    message_id: str
    subject: str
    sent_at: datetime
    status: str
    thread_index: str = ""   # Outlook Thread-Index(base64). 그날 첫 메일의 것이 체인의 뿌리
    kind: str = "alert"
