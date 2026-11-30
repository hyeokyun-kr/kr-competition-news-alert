"""SMTP 발송·차단 안내 확인·화면 알림 — 네트워크 없이 가짜 SMTP/IMAP 으로."""

from __future__ import annotations

import smtplib
from datetime import date
from email.message import EmailMessage

import pytest

from newsalert.mailer import (
    GMAIL_BOUNCE_QUERY, SendAuthError, SendBlockedError, SendError, SendLimitError, bounce_reasons, imap_bounced,
    imap_date, notify_desktop, smtp_send, standard_bounce_criteria,
)

SMTP = {"host": "smtp.example.com", "port": 465, "user": "u@example.com", "password": "pw"}


def _msg() -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"], msg["Message-ID"] = "s", "<ours@example.com>"
    msg.set_content("x")
    return msg


class FakeSMTP:
    def __init__(self, error=None, login_error=None):
        self.error, self.login_error, self.sent, self.login_args = error, login_error, [], None
        self.connect_kwargs, self.tls = None, False

    def __call__(self, host, port, **kwargs):
        self.host, self.connect_kwargs = (host, port), kwargs
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.tls = True

    def login(self, user, password):
        if self.login_error:
            raise self.login_error
        self.login_args = (user, password)

    def send_message(self, msg):
        if self.error:
            raise self.error
        self.sent.append(msg)


def test_smtp_ssl_logs_in_and_sends():
    smtp = FakeSMTP()
    smtp_send(_msg(), **SMTP, smtp_factory=smtp)
    assert smtp.host == ("smtp.example.com", 465) and smtp.login_args == ("u@example.com", "pw") and len(smtp.sent) == 1
    assert "context" in smtp.connect_kwargs and smtp.tls is False


def test_smtp_starttls():
    smtp = FakeSMTP()
    smtp_send(_msg(), **{**SMTP, "port": 587}, security="starttls", smtp_factory=smtp)
    assert smtp.host == ("smtp.example.com", 587) and smtp.tls is True and len(smtp.sent) == 1
    assert "context" not in smtp.connect_kwargs          # 평문으로 붙은 뒤 STARTTLS
    with pytest.raises(ValueError):
        smtp_send(_msg(), **SMTP, security="tls", smtp_factory=FakeSMTP())


def test_limit_error_classified():
    error = smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded. For more information")
    with pytest.raises(SendLimitError):
        smtp_send(_msg(), **SMTP, smtp_factory=FakeSMTP(error))


def test_other_smtp_error_is_send_error():
    for error in (smtplib.SMTPServerDisconnected("bye"), OSError("network down")):
        with pytest.raises(SendError) as info:
            smtp_send(_msg(), **SMTP, smtp_factory=FakeSMTP(error))
        assert not isinstance(info.value, (SendLimitError, SendBlockedError))
    with pytest.raises(SendBlockedError):   # 받는 자리에서 바로 거절(5.7.x)도 차단으로 본다
        smtp_send(_msg(), **SMTP, smtp_factory=FakeSMTP(smtplib.SMTPDataError(550, b"5.7.1 Message rejected")))


def test_auth_error_is_not_a_block():
    error = smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    with pytest.raises(SendAuthError) as info:
        smtp_send(_msg(), **SMTP, smtp_factory=FakeSMTP(login_error=error))
    assert not isinstance(info.value, SendBlockedError)
    assert "pw" not in str(info.value)


BOUNCE = (b"From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
          b"Content-Type: text/plain\r\n\r\n"
          b"Reporting-MTA: dns; googlemail.com\r\n"
          b"X-Original-Message-ID: <ours@example.com>\r\n"
          b"Diagnostic-Code: smtp; Message rejected. For more information, go to answer/69585\r\n")
FOREIGN = BOUNCE.replace(b"<ours@example.com>", b"<manual@mail.example.com>")


def test_bounce_reasons_parses_original_id():
    assert bounce_reasons([BOUNCE]) == {
        "<ours@example.com>": "smtp; Message rejected. For more information, go to answer/69585"}
    assert bounce_reasons([b"no headers here"]) == {}


EXCHANGE_NDR = (b"From: Microsoft Outlook <postmaster@corp.example.com>\r\n"
                b"Subject: Undeliverable: [\xea\xb3\xb5\xec\xa0\x95] test\r\n"
                b"MIME-Version: 1.0\r\n"
                b'Content-Type: multipart/report; report-type=delivery-status; boundary="b1"\r\n\r\n'
                b"--b1\r\nContent-Type: text/plain\r\n\r\nYour message couldn't be delivered.\r\n"
                b"--b1\r\nContent-Type: message/delivery-status\r\n\r\n"
                b"Reporting-MTA: dns;mx.corp.example.com\r\n\r\n"
                b"Final-recipient: rfc822;group@corp.example.com\r\nAction: failed\r\nStatus: 5.7.133\r\n"
                b"Diagnostic-code: smtp;550 5.7.133 RESOLVER.RST.SenderNotAuthenticatedForGroup\r\n"
                b"--b1\r\nContent-Type: text/rfc822-headers\r\n\r\n"
                b"From: Alert <alert@example.com>\r\nMessage-ID: <ours@example.com>\r\nSubject: x\r\n"
                b"--b1--\r\n")
REPLY = (b"From: Reader <reader@corp.example.com>\r\nSubject: RE: test\r\nIn-Reply-To: <ours@example.com>\r\n"
         b"References: <ours@example.com>\r\nContent-Type: text/plain\r\n\r\nMessage-ID: <ours@example.com> quoted\r\n")


def test_bounce_reasons_reads_company_server_report_but_not_replies():
    """회사(Exchange) 반송: 그룹 주소가 외부 발신을 막으면 postmaster 가 보고서(multipart/report)로 돌려보낸다."""
    assert bounce_reasons([EXCHANGE_NDR]) == {
        "<ours@example.com>": "smtp;550 5.7.133 RESOLVER.RST.SenderNotAuthenticatedForGroup"}
    assert bounce_reasons([REPLY]) == {}          # 사람이 회신한 메일은 우리 Message-ID 를 담아도 반송이 아니다


class FakeIMAP:
    def __init__(self, raws):
        self.raws, self.calls = raws, []

    def __call__(self, host, port=None, timeout=None):
        self.calls.append(("connect", host, port))
        return self

    def login(self, user, password):
        self.calls.append(("login", user))

    def select(self, box, readonly=False):
        self.calls.append(("select", box, readonly))
        return "OK", [b"1"]

    def search(self, charset, *criteria):
        self.calls.append(("search", criteria))
        return "OK", [b" ".join(str(i).encode() for i in range(1, len(self.raws) + 1))]

    def fetch(self, num, what):
        return "OK", [(b"1 (BODY[] {10}", self.raws[int(num) - 1])]

    def logout(self):
        self.calls.append(("logout",))


def _search(imap: FakeIMAP) -> tuple:
    return next(c[1] for c in imap.calls if c[0] == "search")


def test_gmail_bounces_use_gmail_search_and_ignore_foreign_ids():
    imap = FakeIMAP([BOUNCE, FOREIGN])
    found = imap_bounced({"<ours@example.com>", "<other@example.com>"}, host="imap.gmail.com", user="u", password="p",
                         imap_factory=imap)
    assert found == {"<ours@example.com>"}
    assert ("connect", "imap.gmail.com", 993) in imap.calls
    assert ("select", "INBOX", True) in imap.calls and imap.calls[-1] == ("logout",)   # 읽기 전용
    assert _search(imap) == ("X-GM-RAW", GMAIL_BOUNCE_QUERY)
    assert "mailer-daemon" in GMAIL_BOUNCE_QUERY and "postmaster" in GMAIL_BOUNCE_QUERY   # 회사 서버 반송도 찾는다


def test_other_servers_use_standard_imap_search():
    imap = FakeIMAP([EXCHANGE_NDR, REPLY])
    found = imap_bounced({"<ours@example.com>"}, host="imap.example.com", user="u", password="p", imap_factory=imap,
                         today=date(2026, 11, 5))
    assert found == {"<ours@example.com>"}
    criteria = _search(imap)
    assert criteria[:2] == ("SINCE", "04-Nov-2026") and "X-GM-RAW" not in criteria
    assert criteria == standard_bounce_criteria(date(2026, 11, 5))
    assert criteria.count("OR") == 3 and criteria.count("FROM") == 3 and "SUBJECT" in criteria   # OR 3개 = 조건 4개


def test_imap_date_is_english_and_padded():
    assert imap_date(date(2026, 1, 3)) == "03-Jan-2026" and imap_date(date(2026, 12, 25)) == "25-Dec-2026"


def test_no_ids_means_no_connection():
    untouched = FakeIMAP([BOUNCE])
    assert imap_bounced(set(), host="imap.gmail.com", user="u", password="p", imap_factory=untouched) == set()
    assert untouched.calls == []


def test_notify_desktop_calls_osascript_on_mac():
    calls = []
    notify_desktop('발송 멈춤 "두 번째 차단"', runner=lambda cmd, **kw: calls.append(cmd), platform="darwin")
    [cmd] = calls
    assert cmd[0] == "/usr/bin/osascript" and cmd[1] == "-e"
    assert cmd[2] == 'display notification "발송 멈춤 \\"두 번째 차단\\"" with title "기사 알림"'


def test_notify_desktop_prints_elsewhere(capsys):
    calls = []
    notify_desktop("발송 멈춤", runner=lambda cmd, **kw: calls.append(cmd), platform="linux")
    assert calls == [] and "발송 멈춤" in capsys.readouterr().err


def test_no_login_without_user():
    """로그인 없는 서버(SMTP_SECURITY=none 의 사내 릴레이·시험 서버): 사용자가 비면 login 을 부르지 않는다."""
    smtp = FakeSMTP(login_error=AssertionError("login 을 부르면 안 됨"))
    smtp_send(_msg(), host="localhost", port=25, user="", password="", security="none", smtp_factory=smtp)
    assert smtp.login_args is None and len(smtp.sent) == 1 and smtp.tls is False
