"""알림 메일 만들기. 사람이 만드는 기사 스크랩처럼 번호 + 제목(링크) + 매체·시각.

위에는 이번에 새로 보내는 소식, 아래에는 '오늘 앞서 보낸 기사'를 회색으로 붙여 그날 마지막 메일만 열어도 하루치가 다 보이게 한다.
이번 소식은 사건·새 사실을 맨 위에, 그 아래 '해외'·'사설·칼럼'·'반응'·'로펌·업계'를 짧은 머리말로 나눈다. '중요' 같은 표시는 넣지 않는다.
사설·칼럼·기업 내부거래·지방(DIGEST_KINDS)은 digest_at 이 있으면 수시 알림에서 빼고 compose_digest 로 하루 한 통 따로 보낸다.
link_ok 가 False 인 소식(차단됐던 메일에 실렸던 것)은 링크 없이 제목만 싣는다.
매체명이 도메인 꼴(example.com)이면 점을 빼고 이름만 싣는다(outlet_label) — 메일 보안이 주소로 읽어 스팸함으로 보낸 일이 있다.

제목은 날짜만('[공정거래 기사] 2026/11/09(월)'), 첫 줄은 '#3 | 새 소식 x건', 그 밑 줄에 '앞 메일 시각 ~ 이번 확인 시각'.
같은 날 메일은 Outlook 에서 한 대화로 묶이게 같은 제목 + In-Reply-To·References + Thread-Topic·Thread-Index.
"""

from __future__ import annotations

import base64
import html
import random
import re
import uuid
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from newsalert.links import link_for
from newsalert.model import KIND_LABELS, KST, Story

WEEKDAYS = "월화수목금토일"
DEFAULT_PREFIX = "공정거래 기사"        # 메일 제목 '[공정거래 기사] 날짜'
DEFAULT_NAME = "공정거래 기사 알림"     # 보내는 사람 이름·맨 아래 안내 첫머리
LINK_NOTE = "제목을 누르면 네이버 뉴스(없으면 네이버 뉴스 검색)로 연결됩니다."
_DIGEST_NOTE = "사설·칼럼, 기업 내부거래·지배구조, 지방 소식은 하루 한 번 따로 모아 보냅니다. "
_FILETIME_EPOCH = 11644473600  # 1601-01-01 → 1970-01-01 초


def footer_text(name: str = DEFAULT_NAME, *, digest: bool) -> str:
    """수시 알림 맨 아래 안내(발송 간격 방식). digest=True 면 하루 모음 안내를 붙인다."""
    if digest:
        return f"{name} · 사건·새 사실이 있을 때만 보냅니다. {_DIGEST_NOTE}{LINK_NOTE}"
    return f"{name} · 새 소식이 있을 때만 보냅니다. {LINK_NOTE}"


def slot_footer(times, *, digest: bool, name: str = DEFAULT_NAME) -> str:
    """정해진 시각에 모아 보낼 때의 안내. times = 보내는 시각들(마감 포함)."""
    when = "·".join(f"{t:%H:%M}" for t in times)
    kinds = _DIGEST_NOTE if digest else ""
    return f"{name} · 사건·새 사실을 {when}에 모아 보내고, 급한 소식만 바로 보냅니다. {kinds}{LINK_NOTE}"


def digest_footer(name: str = DEFAULT_NAME) -> str:
    return f"{name} · 하루 모음: 사건·새 사실은 수시 알림으로 따로 갑니다. {LINK_NOTE}"


def _when(value: datetime) -> str:
    return value.astimezone(KST).strftime("%m/%d %H:%M")


def _title(story: Story) -> str:
    return ("[후속] " if story.follow_up else "") + story.title


def _msgid_domain(sender: str) -> str:
    domain = sender.rsplit("@", 1)[-1].strip().strip(">") if "@" in sender else ""
    return domain or "localhost"


# outlets.yaml 에 없는 매체는 호스트명(example.com)으로 저장된다. 그대로 실으면 Outlook 등 받는 쪽 메일 보안이
# 'http://example.com' 링크로 읽어 평판을 검사하고, 걸리면 메일 전체가 스팸함으로 간다.
# 링크는 원래 네이버 주소만 쓰므로(links.py) 매체명도 점 없는 이름만 남긴다.
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_SUFFIXES = {"com", "net", "org", "kr", "co", "or", "go", "ne", "re", "ac", "pe", "news", "tv", "biz", "info", "io",
             "me", "asia", "media", "today", "xyz", "site", "online", "press", "us", "jp", "cn", "uk", "eu"}


def outlet_label(outlet: str) -> str:
    """'newstomato.com'→'newstomato', 'news.einfomax.co.kr'→'einfomax'. 도메인 꼴이 아니면 그대로."""
    host = outlet.strip().lower()
    if not _DOMAIN.match(host):
        return outlet
    labels = host.removeprefix("www.").split(".")
    while len(labels) > 1 and labels[-1] in _SUFFIXES:
        labels.pop()
    return labels[-1]


def _date_label(now: datetime) -> str:
    day = now.astimezone(KST)
    return f"{day:%Y/%m/%d}({WEEKDAYS[day.weekday()]})"


def subject_for(now: datetime, prefix: str = DEFAULT_PREFIX) -> str:
    return f"[{prefix}] {_date_label(now)}"


def digest_subject_for(now: datetime, prefix: str = DEFAULT_PREFIX) -> str:
    return f"[{prefix} 모음] {_date_label(now)} 사설·칼럼·기업·지방"


def _clock(value: datetime) -> str:
    """'오전 9:10' — 분까지."""
    value = value.astimezone(KST)
    return f"{'오전' if value.hour < 12 else '오후'} {value.hour % 12 or 12}:{value:%M}"


def lead_for(count: int, start: datetime, now: datetime, seq: int | None = None) -> tuple[str, str]:
    """('#3 | 새 소식 3건', '오전 8:00 ~ 오전 9:10') — 두 줄. seq 가 없으면 '새 소식 3건'.

    시작이 다른 날이면 시작 앞에 '11/06(금) '."""
    s, e = start.astimezone(KST), now.astimezone(KST)
    day = "" if s.date() == e.date() else f"{s:%m/%d}({WEEKDAYS[s.weekday()]}) "
    head = f"새 소식 {count}건" if seq is None else f"#{seq} | 새 소식 {count}건"
    return head, f"{day}{_clock(s)} ~ {_clock(e)}"


def _filetime(value: datetime) -> int:
    return int((value.timestamp() + _FILETIME_EPOCH) * 10_000_000)


def thread_index_root(now: datetime) -> bytes:
    """Outlook Thread-Index 첫 메일: FILETIME(빅엔디언) 앞 6바이트 + GUID 16바이트 = 22바이트."""
    return _filetime(now).to_bytes(8, "big")[:6] + uuid.uuid4().bytes


def thread_index_child(root: bytes, now: datetime, seq: int) -> bytes:
    """답장: 뿌리 + 5바이트(뿌리 시각과의 차이 31비트 + 임의 4비트·순번 4비트)."""
    delta = max(0, _filetime(now) - int.from_bytes(root[:6] + b"\0\0", "big"))
    if delta & 0x00FE000000000000 == 0:
        head = (delta >> 18) & 0x7FFFFFFF
    else:
        head = (1 << 31) | ((delta >> 23) & 0x7FFFFFFF)
    return root + head.to_bytes(4, "big") + bytes([(random.randrange(16) << 4) | (seq & 0x0F)])


def _row(number: int, story: Story, *, grey: bool, links: bool) -> str:
    color = "#888" if grey else "#222"
    title = html.escape(_title(story))
    if links and story.link_ok:
        link = html.escape(link_for(story.title, story.naver_url))
        title = f'<a href="{link}" style="color:{"#7a9aa3" if grey else "#467886"};">{title}</a>'
    return (f'<tr><td style="width:28px;text-align:center;vertical-align:top;padding:8px 4px;'
            f'border-bottom:1px dotted #bbb;color:{color};">{number}</td>'
            f'<td style="padding:8px 4px;border-bottom:1px dotted #bbb;color:{color};">{title}'
            f'<div style="font-size:9pt;color:#888;margin-top:2px;">{html.escape(outlet_label(story.outlet))} · '
            f'{_when(story.published_at)}</div></td></tr>')


def _text_row(number: int, story: Story, *, links: bool) -> str:
    line = f"{number}. {_title(story)} ({outlet_label(story.outlet)} {_when(story.published_at)})"
    return line + (f"\n   {link_for(story.title, story.naver_url)}" if links and story.link_ok else "")


def sections(new: list[Story]) -> list[tuple[str, list[Story]]]:
    """[(머리말, 소식들)] — 새 소식(머리말 없음) → 해외 → 사설·칼럼 → 반응 → … 빈 구역은 뺀다. 구역 안은 받은 순서."""
    parts = [("", [s for s in new if s.kind not in KIND_LABELS])]
    parts += [(label, [s for s in new if s.kind == kind]) for kind, label in KIND_LABELS.items()]
    return [(label, stories) for label, stories in parts if stories]


def _section_head(label: str) -> str:
    return f'<p style="margin:18px 0 2px;font-size:10pt;font-weight:bold;color:#2F5597;">{html.escape(label)}</p>'


def earlier_html(earlier: list[Story], *, first_number: int, links: bool) -> str:
    return ('<p style="margin-top:20px;font-size:10pt;font-weight:bold;color:#888;">'
            f'오늘 앞서 보낸 기사 ({len(earlier)}건)</p>'
            '<table style="border-collapse:collapse;width:100%;font-size:10pt;">'
            + "".join(_row(n, s, grey=True, links=links) for n, s in enumerate(earlier, first_number))
            + "</table>")


def _headers(msg: EmailMessage, *, subject: str, sender: str, sender_name: str, to, cc, bcc) -> None:
    msg["From"] = formataddr((sender_name, sender))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)   # smtplib.send_message 가 받는 사람에 넣고 머리글은 지운다
    msg["Subject"] = subject


def _lead_html(head: str, span: str) -> str:
    return ('<html><head><meta charset="utf-8"></head><body>'
            '<div style="font-family:\'맑은 고딕\',sans-serif;font-size:11pt;max-width:640px;">'
            f'<p style="font-size:14pt;font-weight:bold;color:#2F5597;border-bottom:1px solid #007DA5;'
            f'padding-bottom:8px;">{html.escape(head)}<br>'
            f'<span style="font-size:11pt;font-weight:normal;color:#000;">{html.escape(span)}</span></p>')


def _numbered(stories: list[Story]) -> list[tuple[str, list[tuple[int, Story]]]]:
    groups, number = [], 1   # 구역 순서대로 번호를 잇는다
    for label, members in sections(list(stories)):
        groups.append((label, list(enumerate(members, number))))
        number += len(members)
    return groups


def _group_html(groups, *, links: bool) -> list[str]:
    return [(_section_head(label) if label else "") + '<table style="border-collapse:collapse;width:100%;">'
            + "".join(_row(n, s, grey=False, links=links) for n, s in numbered) + "</table>"
            for label, numbered in groups]


def compose(new: list[Story], *, now: datetime, start: datetime, sender: str, sender_name: str, to: list[str],
            earlier: list[Story] = (),
            cc: tuple[str, ...] | list[str] = (), bcc: tuple[str, ...] | list[str] = (), chain: list[str] = (),
            thread_root: str | None = None, links: bool = True, seq: int | None = None,
            seq_in_subject: bool = False, footer: str | None = None,
            subject_prefix: str = DEFAULT_PREFIX) -> EmailMessage:
    """수시 알림 한 통. start~now 는 첫 줄의 시간대(앞 메일 시각 ~ 이번 확인 시각).

    chain 은 그날 앞서 받은 사람에게 간 메일의 Message-ID(보낸 순서), thread_root 는 그날 첫 메일의 Thread-Index.
    chain 이 비면 그날 첫 메일(새 대화). links=False 면 어떤 소식에도 링크를 넣지 않는다(차단 뒤 다시 보내는 메일).
    seq 는 그날 몇 번째 메일인지 — 기본은 첫 줄 앞('#3 | 새 소식…'), seq_in_subject 면 제목 앞('[#3] [공정거래 기사]…').
    제목 앞에 넣어도 Thread-Topic 은 날짜 제목으로 고정한다(제목이 바뀌면 Outlook 이 안 묶을 수 있음).
    """
    footer = footer if footer is not None else footer_text(digest=False)
    msg = EmailMessage()
    subject = subject_for(now, subject_prefix)
    _headers(msg, subject=f"[#{seq}] {subject}" if seq and seq_in_subject else subject, sender=sender,
             sender_name=sender_name, to=to, cc=cc, bcc=bcc)
    msg["Message-ID"] = make_msgid(domain=_msgid_domain(sender))
    msg["Thread-Topic"] = subject
    chain = list(chain)
    if chain:
        msg["In-Reply-To"] = chain[-1]
        msg["References"] = " ".join(chain)
    root = base64.b64decode(thread_root) if chain and thread_root else b""
    index = thread_index_child(root, now, len(chain)) if len(root) == 22 else thread_index_root(now)
    msg["Thread-Index"] = base64.b64encode(index).decode()

    head, span = lead_for(len(new), start, now, seq=None if seq_in_subject else seq or None)
    groups = _numbered(list(new))
    earlier = list(earlier)
    text = [head, span]
    for label, numbered in groups:
        text += ["", *([f"[{label}]"] if label else []), *(_text_row(n, s, links=links) for n, s in numbered)]
    if earlier:
        text += ["", f"오늘 앞서 보낸 기사 ({len(earlier)}건)",
                 *(_text_row(n, s, links=links) for n, s in enumerate(earlier, len(new) + 1))]
    msg.set_content("\n".join([*text, "", footer]) + "\n")

    parts = [_lead_html(head, span), *_group_html(groups, links=links)]
    if earlier:
        parts.append(earlier_html(earlier, first_number=len(new) + 1, links=links))
    parts.append(f'<p style="margin-top:20px;font-size:8pt;color:#aaa;">{html.escape(footer)}</p></div></body></html>')
    msg.add_alternative("".join(parts), subtype="html")
    return msg


def compose_digest(stories: list[Story], *, now: datetime, sender: str, sender_name: str, to: list[str],
                   cc: tuple[str, ...] | list[str] = (), bcc: tuple[str, ...] | list[str] = (),
                   links: bool = True, subject_prefix: str = DEFAULT_PREFIX,
                   footer: str | None = None) -> EmailMessage:
    """하루 모음 한 통: 사설·칼럼 → 기업 내부거래·지배구조 → 지방 구역. 수시 알림과 제목이 달라 따로 묶인다(대화 없음)."""
    footer = footer if footer is not None else digest_footer()
    stories = list(stories)
    msg = EmailMessage()
    subject = digest_subject_for(now, subject_prefix)
    _headers(msg, subject=subject, sender=sender, sender_name=sender_name, to=to, cc=cc, bcc=bcc)
    msg["Message-ID"] = make_msgid(domain=_msgid_domain(sender))
    msg["Thread-Topic"] = subject
    msg["Thread-Index"] = base64.b64encode(thread_index_root(now)).decode()

    head = f"기타 소식 {len(stories)}건"
    start = min((s.published_at for s in stories), default=now)
    _, span = lead_for(len(stories), start, now)
    groups = _numbered(stories)
    text = [head, span]
    for label, numbered in groups:
        text += ["", *([f"[{label}]"] if label else []), *(_text_row(n, s, links=links) for n, s in numbered)]
    msg.set_content("\n".join([*text, "", footer]) + "\n")
    parts = [_lead_html(head, span), *_group_html(groups, links=links),
             f'<p style="margin-top:20px;font-size:8pt;color:#aaa;">{html.escape(footer)}</p></div></body></html>']
    msg.add_alternative("".join(parts), subtype="html")
    return msg
