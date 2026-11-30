"""SMTP 발송, 차단 안내 확인(IMAP 읽기 전용), 화면 알림.

Gmail 은 의심스러운 메일을 SMTP 에서는 받아 놓고 몇 초 뒤 mailer-daemon 안내로 돌려보낸다.
그래서 보낸 뒤 보내는 계정의 받은편지함에서 우리 메일(Message-ID)에 대한 차단·반송 안내를 찾는다.
Gmail 은 X-Original-Message-ID 머리글이 있는 안내를, 회사 Exchange 서버 등은 배달 보고서(multipart/report)를 보낸다.
"""

from __future__ import annotations

import imaplib
import re
import smtplib
import ssl
import subprocess
import sys
from datetime import date, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from typing import Callable, Iterable

NOTIFY_TITLE = "기사 알림"
_ORIGINAL_ID = re.compile(rb"X-Original-Message-ID:\s*(<[^>\s]+>)", re.I)
_DIAGNOSTIC = re.compile(rb"Diagnostic-Code:\s*([^\r\n]+)", re.I)
_REPORT_DIAGNOSTIC = re.compile(r"(?:Diagnostic-Code|Status):\s*([^\r\n]+)", re.I)
_HEADER_ID = re.compile(r"^Message-ID:\s*(<[^>\s]+>)", re.I | re.M)
# Exchange 가 반송 안내를 보낼 때 쓰는 시스템 사서함 이름(모든 Exchange 조직에서 같다)
EXCHANGE_SYSTEM_SENDER = "MicrosoftExchange329e71ec88ae4615bbc36ab6ce41109e"
# Gmail 전용 검색(X-GM-RAW): 하루 안에 온 mailer-daemon·postmaster·Exchange 반송·'Undeliverable' 제목
GMAIL_BOUNCE_QUERY = ('"newer_than:1d (from:mailer-daemon OR from:postmaster OR '
                      f'from:{EXCHANGE_SYSTEM_SENDER} OR subject:undeliverable)"')
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class SendError(RuntimeError):
    """발송 실패(네트워크·서버). 소식은 남겨 두고 다음 회차에 다시 보낸다."""


class SendLimitError(SendError):
    """하루 발송 한도 오류(Gmail 550 5.4.5). 다음 운영일까지 멈춘다."""


class SendBlockedError(SendError):
    """서버가 메일을 받는 자리에서 바로 거절(5.7.x). 차단 안내와 같게 다룬다."""


class SendAuthError(SendError):
    """로그인 실패(비밀번호 틀림·만료). 메일은 나가지 않았으므로 차단으로 세지 않는다."""


def _reply(exc: smtplib.SMTPResponseException) -> str:
    error = exc.smtp_error
    return error.decode("utf-8", "replace") if isinstance(error, bytes) else str(error)


def smtp_send(msg: EmailMessage, *, host: str, port: int, user: str, password: str, security: str = "ssl",
              smtp_factory=None) -> None:
    """security: ssl(465, 처음부터 암호화)·starttls(587)·none(암호화 없음: 사내 릴레이·시험 서버).

    user 가 비어 있으면 로그인하지 않는다(로그인 없는 서버)."""
    if security not in ("ssl", "starttls", "none"):
        raise ValueError(f"SMTP_SECURITY 는 ssl·starttls·none 중 하나여야 합니다: {security!r}")
    context = ssl.create_default_context()
    try:
        if security == "ssl":
            factory = smtp_factory or smtplib.SMTP_SSL
            connection = factory(host, port, context=context, timeout=30)
        else:
            factory = smtp_factory or smtplib.SMTP
            connection = factory(host, port, timeout=30)
        with connection as smtp:
            if security == "starttls":
                smtp.starttls(context=context)
            try:
                if user:
                    smtp.login(user, password)
            except smtplib.SMTPAuthenticationError as exc:
                raise SendAuthError(f"SMTP 로그인 실패: {exc.smtp_code} {_reply(exc)[:120]}") from None
            try:
                smtp.send_message(msg)
            except smtplib.SMTPResponseException as exc:
                text = _reply(exc)
                if "5.4.5" in text or "sending limit" in text.lower():
                    raise SendLimitError(f"하루 발송 한도: {exc.smtp_code} {text[:120]}") from None
                if text.startswith("5.7.") or " 5.7." in text:
                    raise SendBlockedError(f"서버 거절: {exc.smtp_code} {text[:120]}") from None
                raise SendError(f"SMTP 오류 {exc.smtp_code}: {text[:120]}") from None
    except SendError:
        raise
    except (smtplib.SMTPException, OSError) as exc:
        raise SendError(f"발송 실패: {type(exc).__name__}") from None


def _report_original(raw: bytes) -> tuple[str, str] | None:
    """배달 보고서(multipart/report, 회사 Exchange 반송 등) → (원래 Message-ID, 진단). 보고서가 아니면 None.

    사람이 회신한 메일도 In-Reply-To 에 우리 Message-ID 를 담으므로, 보고서 형식인 것만 본다.
    """
    msg = message_from_bytes(raw)
    if msg.get_content_type() != "multipart/report":
        return None
    original, diagnostic = None, "?"
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/rfc822" and original is None:
            inner = part.get_payload()
            original = inner[0].get("Message-ID") if isinstance(inner, list) and inner else None
        elif ctype == "text/rfc822-headers" and original is None:
            found = _HEADER_ID.search(part.get_payload(decode=True).decode("utf-8", "replace"))
            original = found.group(1) if found else None
        elif ctype == "message/delivery-status":
            codes = _REPORT_DIAGNOSTIC.findall(part.as_string())
            if codes:
                diagnostic = next((c for c in codes if " " in c.strip()), codes[0]).strip()
    return (str(original).strip(), diagnostic) if original else None


def bounce_reasons(raw_messages: Iterable[bytes]) -> dict[str, str]:
    """차단·반송 안내 원문들 → {원래 Message-ID: 진단 문구}. Gmail 안내(X-Original-Message-ID)와 배달 보고서 둘 다."""
    found: dict[str, str] = {}
    for raw in raw_messages:
        original = _ORIGINAL_ID.search(raw)
        if original:
            diagnostic = _DIAGNOSTIC.search(raw)
            found[original.group(1).decode()] = (diagnostic.group(1).decode("utf-8", "replace").strip()
                                                 if diagnostic else "?")
            continue
        report = _report_original(raw)
        if report:
            found[report[0]] = report[1]
    return found


def imap_date(day: date) -> str:
    """IMAP SINCE 날짜('29-Nov-2026'). 지역 설정과 상관없이 영어 달 이름."""
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def standard_bounce_criteria(today: date) -> tuple[str, ...]:
    """Gmail 이 아닌 서버용 표준 IMAP SEARCH: 어제부터 온 mailer-daemon·postmaster·Exchange 반송·'Undeliverable' 제목."""
    return ("SINCE", imap_date(today - timedelta(days=1)), "OR", "OR", "OR",
            "FROM", "mailer-daemon", "FROM", "postmaster", "FROM", EXCHANGE_SYSTEM_SENDER,
            "SUBJECT", "Undeliverable")


def is_gmail(host: str) -> bool:
    host = host.lower().strip()
    return host.endswith("gmail.com") or host.endswith("googlemail.com")


def imap_bounced(message_ids: set[str], *, host: str, user: str, password: str, port: int = 993,
                 gmail_search: bool | None = None, imap_factory=imaplib.IMAP4_SSL,
                 today: date | None = None) -> set[str]:
    """message_ids 중 차단 안내가 온 것. 우리 메일이 아닌 안내(사람이 직접 보낸 메일 등)는 무시한다.

    gmail_search: None 이면 호스트가 Gmail 일 때만 X-GM-RAW 검색, 아니면 표준 IMAP SEARCH."""
    if not message_ids:
        return set()
    use_gmail = is_gmail(host) if gmail_search is None else gmail_search
    imap = imap_factory(host, port, timeout=20)
    try:
        imap.login(user, password)
        imap.select("INBOX", readonly=True)
        if use_gmail:
            _, data = imap.search(None, "X-GM-RAW", GMAIL_BOUNCE_QUERY)
        else:
            _, data = imap.search(None, *standard_bounce_criteria(today or date.today()))
        raws = []
        for num in (data[0] or b"").split():
            _, parts = imap.fetch(num, "(BODY.PEEK[])")
            raws += [part[1] for part in parts if isinstance(part, tuple) and len(part) > 1]
    finally:
        try:
            imap.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return set(bounce_reasons(raws)) & set(message_ids)


def notify_desktop(text: str, runner: Callable = subprocess.run, platform: str = sys.platform) -> None:
    """화면 알림(macOS). 메일이 막혔을 수 있어 메일 대신 쓴다. 다른 운영체제에서는 표준 오류로 찍는다."""
    if platform != "darwin":
        print(f"[{NOTIFY_TITLE}] {text}", file=sys.stderr)
        return
    safe = text.replace("\\", "\\\\").replace('"', '\\"')
    runner(["/usr/bin/osascript", "-e", f'display notification "{safe}" with title "{NOTIFY_TITLE}"'], check=False)
