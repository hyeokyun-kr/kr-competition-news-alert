"""수시 알림 한 회차. 예약 실행기가 10분마다 부른다(`newsalert run`).

순서: 운영 시간·멈춤 확인 → 최근 메일의 늦은 차단 안내 재확인 → 수집 → 처음 보는 기사만 LLM 판단 → 소식 만들기
      → 보낼 소식이 있으면 메일 1통 → 잠깐 기다려 차단 안내 확인 → (digest_at 뒤 그날 첫 회차) 하루 모음 1통.

- digest_at 이 있으면 사설·칼럼·기업 내부거래·지방 소식(DIGEST_KINDS)은 수시 알림에서 빼고 하루 모음으로 보낸다.
- send_times 가 있으면 수시 알림은 그 시각 뒤 첫 회차와 마감(운영 끝 closing_minutes 전~)에만 보낸다.
  급한 소식(urgent)은 바로. 없으면 send_gap_minutes 간격(0 이면 소식이 있을 때마다).
- 보내기 전 검색 링크가 기사를 찾는지 확인한다(headline.py, deps.retitle).
- finish_by 가 있으면 그날 회차가 그 시각까지 다 끝나게 한다(컴퓨터를 정해진 시각에 끄거나 재우는 경우).
  판단은 메일 두 통(수시 알림·모음)과 차단 확인 시간을 남기고 멈추고, 못 본 기사는 다음 운영일 첫 회차가 본다.
- 차단: 그날 첫 차단이면 그 소식들을 링크 없이 바로 다시 보내고, 두 번째 차단·하루 발송 한도·로그인 오류면 다음 운영일
  시작 시각까지 멈추고 화면 알림을 띄운다. 못 보낸 소식은 pending 으로 남아 다음 메일에 같이 간다.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from typing import Callable

from newsalert.compose import (DEFAULT_NAME, DEFAULT_PREFIX, compose, compose_digest, digest_footer, footer_text,
                               slot_footer)
from newsalert.hours import Hours, hm
from newsalert.judge import JudgeError
from newsalert.links import pick_representative
from newsalert.mailer import SendAuthError, SendBlockedError, SendError, SendLimitError
from newsalert.model import DIGEST_KINDS, KST, Article, Decision, Story
from newsalert.store import AlertStore

FAILURE_ALERT_AT = 3


class CollectError(RuntimeError):
    """수집 실패(네트워크·인증·한도). 이번 기간은 다음 회차가 다시 본다."""


@dataclass(frozen=True)
class AlertConfig:
    hours: Hours
    sender: str
    sender_name: str
    recipients: list[str]
    cc: tuple[str, ...] = ()   # 참조(드러남)
    bcc: tuple[str, ...] = ()  # 숨은참조
    number_in_subject: bool = False  # 그날 몇 번째 메일인지 — False 면 첫 줄 앞, True 면 제목 앞
    overlap_minutes: int = 60
    first_run_hours: float = 2
    max_hours: float = 120
    recent_days: int = 7
    bounce_wait_seconds: float = 90
    recheck_minutes: int = 30
    daily_cap: int = 50
    capped_gap_minutes: int = 60
    judge_chunk: int = 40      # LLM 한 번에 넘기는 기사 수(주말·연휴 뒤 수백 건이 한 번에 가면 시간 초과)
    send_gap_minutes: int = 0  # 앞 메일에서 이만큼 지나야 보낸다(0 이면 소식이 있을 때마다). 바로 보낼 소식은 기다리지 않음
    send_times: tuple[time, ...] = ()  # 있으면 간격 대신 이 시각 뒤 첫 회차에만 보냄(급한 소식·마감 직전은 바로)
    closing_minutes: int = 15  # 운영 끝나기 이만큼 전부터는 간격과 상관없이 보낸다(남은 소식이 다음 날로 넘어가지 않게)
    digest_at: time | None = None  # 이 시각 뒤 첫 회차에 사설·칼럼·기업·지방(DIGEST_KINDS)을 하루 한 통. None 이면 수시 알림에 같이
    finish_by: time | None = None  # 이 시각까지 그날 회차가 다 끝나게. None 이면 제한 없음
    subject_prefix: str = DEFAULT_PREFIX  # 메일 제목 '[공정거래 기사] 날짜'
    footer_name: str = DEFAULT_NAME       # 맨 아래 안내 첫머리

    @classmethod
    def from_config(cls, data: dict) -> "AlertConfig":
        casts = {"overlap_minutes": int, "first_run_hours": float, "max_hours": float, "recent_days": int,
                 "bounce_wait_seconds": float, "recheck_minutes": int, "daily_cap": int, "capped_gap_minutes": int,
                 "judge_chunk": int, "send_gap_minutes": int, "closing_minutes": int}
        recipients = [str(r).strip() for r in data.get("recipients") or [] if str(r).strip()]
        if not recipients:
            raise ValueError("받는 사람이 없습니다. .env 의 ALERT_TO(쉼표로 여러 명)를 채우세요.")
        if not str(data.get("sender") or "").strip():
            raise ValueError("보내는 주소가 없습니다. .env 의 ALERT_FROM 을 채우세요.")
        cc = tuple(str(r).strip() for r in data.get("cc") or [] if str(r).strip())
        bcc = tuple(str(r).strip() for r in data.get("bcc") or [] if str(r).strip())
        hours = Hours.from_config(data.get("hours") or {})
        digest_at = hm(data["digest_at"]) if data.get("digest_at") else None
        finish_by = hm(data["finish_by"]) if data.get("finish_by") else None
        send_times = tuple(sorted(hm(t) for t in data.get("send_times") or []))
        for slot in send_times:
            if not hours.start <= slot < hours.end:
                raise ValueError(f"send_times {slot:%H:%M} 이 운영 시간({hours.start:%H:%M}~{hours.end:%H:%M}) 밖입니다.")
        if digest_at is not None and digest_at >= hours.end:
            raise ValueError(f"digest_at({digest_at:%H:%M})이 운영 끝({hours.end:%H:%M})보다 앞이어야 모음이 나갑니다.")
        if finish_by is not None and finish_by <= hours.end:
            raise ValueError(f"finish_by({finish_by:%H:%M})는 운영 끝({hours.end:%H:%M})보다 뒤여야 합니다.")
        texts = {n: str(data[n]) for n in ("subject_prefix", "footer_name") if data.get(n)}
        return cls(hours=hours, sender=str(data["sender"]).strip(),
                   sender_name=str(data.get("sender_name") or DEFAULT_NAME), recipients=recipients, cc=cc, bcc=bcc,
                   number_in_subject=bool(data.get("number_in_subject", False)), digest_at=digest_at,
                   finish_by=finish_by, send_times=send_times, **texts,
                   **{n: cast(data[n]) for n, cast in casts.items() if data.get(n) is not None})


@dataclass
class Deps:
    store: AlertStore
    fetch: Callable[[datetime, datetime], list[Article]]
    judge: Callable[[list[Article], list[Story]], list[Decision]]
    send: Callable  # (EmailMessage) -> None, mailer 예외를 던진다
    bounced: Callable[[set[str]], set[str]]
    notify: Callable[[str], None]
    sleep: Callable[[float], None]
    clock: Callable[[], datetime] | None = None  # 지금 실제 시각(회차 시작 시각 now 와 다름). None 이면 시스템 시계
    retitle: Callable[[Story], str | None] | None = None  # 검색 링크가 못 찾는 제목이면 언론사의 지금 제목(headline.py)


@dataclass
class RunReport:
    status: str  # off_hours | paused | collect_failed | judge_failed | ok
    fetched: int = 0
    judged: int = 0
    new_stories: int = 0
    mails: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _when(value: datetime) -> str:
    return value.astimezone(KST).strftime("%m/%d %H:%M")


def _pause(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport, why: str) -> None:
    until = cfg.hours.next_day_open(now)
    deps.store.set_time("paused_until", until)
    report.status = "paused"
    report.warnings.append(f"{why} — {_when(until)}까지 발송 멈춤")
    deps.notify(f"{why}. 오늘 발송을 멈췄습니다. 못 보낸 기사는 {_when(until)}에 보냅니다.")


def _blocks_today(store: AlertStore, now: datetime) -> int:
    return sum(m.status == "blocked" for m in store.mails_on(now.astimezone(KST).date()))


def _bounced(deps: Deps, ids: set[str], report: RunReport) -> set[str]:
    try:
        return deps.bounced(ids)
    except Exception as exc:  # noqa: BLE001 — 확인 실패는 다음 회차 재확인이 메운다
        report.warnings.append(f"차단 안내 확인 실패({type(exc).__name__}) — 다음 회차에 다시 확인")
        return set()


def _resolve_unchecked(now: datetime, deps: Deps, report: RunReport) -> None:
    """보낸 뒤 차단 확인 전에 회차가 끊긴 메일: 지금 확인해 ok/blocked 로 정한다(같은 소식을 다시 보내지 않게)."""
    mails = deps.store.unchecked_mails()
    hit = _bounced(deps, {m.message_id for m in mails}, report) if mails else set()
    for mail in mails:
        if mail.message_id in hit:
            deps.store.mark_mail_blocked(mail.id)
            report.warnings.append(f"차단 확인 전에 끊겼던 메일이 차단됨: {mail.subject}")
        else:
            deps.store.mark_mail_ok(mail.id, now=mail.sent_at)


def _recheck_late_bounces(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport) -> None:
    mails = deps.store.mails_to_recheck(now - timedelta(minutes=cfg.recheck_minutes))
    hit = _bounced(deps, {m.message_id for m in mails}, report) if mails else set()
    for mail in mails:
        if mail.message_id in hit:
            deps.store.mark_mail_blocked(mail.id)
            report.warnings.append(f"늦게 온 차단 안내: {mail.subject}")


def _apply(articles: list[Article], decisions: list[Decision], now: datetime, store: AlertStore) -> int:
    """같은 group 은 한 소식. 묶음 안에 기존 소식을 가리키는 same 이 있으면 묶음 전체를 그 소식으로 본다(중복 방지)."""
    by_id = {a.item_id: a for a in articles}
    groups: dict[str, list[Decision]] = {}
    for d in decisions:
        if d.decision == "drop":
            store.record_judged(by_id[d.item_id], d, None, now=now)
        else:
            groups.setdefault(d.group, []).append(d)
    created = 0
    for members in groups.values():
        same_ref = next((d.ref for d in members if d.decision == "same" and d.ref is not None), None)
        if same_ref is not None:
            for d in members:
                store.record_judged(by_id[d.item_id], replace(d, decision="same", ref=same_ref), same_ref, now=now)
            continue
        rep = pick_representative([by_id[d.item_id] for d in members])
        lead = next(d for d in members if d.item_id == rep.item_id)
        event = lead.event or next((d.event for d in members if d.event), "") or rep.title
        follow_up = any(d.decision == "follow_up" for d in members)
        urgent = any(d.urgent for d in members)
        story_id = store.add_story(rep, event=event, follow_up=follow_up, now=now, kind=lead.kind, urgent=urgent)
        created += 1
        for d in members:
            store.record_judged(by_id[d.item_id], d, story_id, now=now)
    return created


def judge_stop(now: datetime, cfg: AlertConfig) -> datetime | None:
    """finish_by 까지 회차가 끝나도록 LLM 판단을 멈출 시각 — 메일 두 통(수시 알림·모음)을 보내고 차단 안내를 기다릴 시간을 남긴다."""
    if cfg.finish_by is None:
        return None
    reserve = timedelta(seconds=2 * (cfg.bounce_wait_seconds + 60))
    return datetime.combine(now.astimezone(KST).date(), cfg.finish_by, tzinfo=KST) - reserve


def _collect_and_judge(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport) -> None:
    store = deps.store
    stop = judge_stop(now, cfg)
    clock = deps.clock or (lambda: datetime.now(KST))
    last = store.get_time("last_checked")
    since = last - timedelta(minutes=cfg.overlap_minutes) if last else now - timedelta(hours=cfg.first_run_hours)
    floor = now - timedelta(hours=cfg.max_hours)
    if since < floor:
        report.warnings.append(f"공백이 {cfg.max_hours:g}시간을 넘어 {_when(floor)} 이후만 봄")
        since = floor
    try:
        fetched = deps.fetch(since, now)
    except CollectError as exc:
        failures = store.get_int("collect_failures") + 1
        store.set_int("collect_failures", failures)
        report.status = "collect_failed"
        report.warnings.append(f"수집 실패 {failures}번째: {exc}")
        if failures == FAILURE_ALERT_AT:
            deps.notify(f"기사 수집이 {failures}번 연속 실패했습니다. 네이버 키·인터넷을 확인해 주세요.")
        return
    store.set_int("collect_failures", 0)
    articles = list({a.item_id: a for a in fetched if a.published_at < now}.values())  # 발행 시각이 지금 뒤면 다음 회차
    report.fetched = len(articles)
    seen = store.judged_ids(a.item_id for a in articles)
    fresh = sorted((a for a in articles if a.item_id not in seen), key=lambda a: (a.published_at, a.item_id))
    size = max(1, cfg.judge_chunk)

    def stopped(start: int) -> None:  # 실패로 세지 않는다. last_checked 를 그대로 두어 다음 운영일 첫 회차가 다시 본다
        report.warnings.append(f"{cfg.finish_by:%H:%M}까지 끝내려고 판단을 멈춤(남은 {len(fresh) - start}건은 다음 운영일)")

    for start in range(0, len(fresh), size):  # 앞 묶음에서 만든 소식을 다음 묶음이 보도록 하나씩
        chunk = fresh[start:start + size]
        if stop is not None and clock() >= stop:
            return stopped(start)
        recent = store.recent_stories(now - timedelta(days=cfg.recent_days))
        try:
            decisions = deps.judge(chunk, recent)
        except JudgeError as exc:
            if stop is not None and clock() >= stop:  # 마감에 맞춰 줄인 시간이 다 된 것
                return stopped(start)
            failures = store.get_int("judge_failures") + 1
            store.set_int("judge_failures", failures)
            report.status = "judge_failed"
            report.warnings.append(f"LLM 판단 실패 {failures}번째: {exc}")
            if failures == FAILURE_ALERT_AT:
                deps.notify(f"LLM 판단이 {failures}번 연속 실패했습니다. 기사 알림이 멈춰 있습니다.")
            return  # 판단한 묶음은 남고, 나머지는 다음 회차가 다시 본다
        store.set_int("judge_failures", 0)
        report.judged += len(chunk)
        report.new_stories += _apply(chunk, decisions, now, store)
    store.set_time("last_checked", now)


def _due_slot(now: datetime, cfg: AlertConfig) -> datetime | None:
    """오늘 이미 지난 발송 시각 중 마지막(없으면 None)."""
    local = now.astimezone(KST)
    passed = [s for s in cfg.send_times if s <= local.time()]
    return datetime.combine(local.date(), passed[-1], tzinfo=KST) if passed else None


def _next_slot(now: datetime, cfg: AlertConfig) -> str:
    local = now.astimezone(KST)
    later = [s for s in cfg.send_times if s > local.time()]
    if later:
        return f"{later[0]:%H:%M}"
    closing = datetime.combine(local.date(), cfg.hours.end, tzinfo=KST) - timedelta(minutes=cfg.closing_minutes)
    return f"{closing:%H:%M}"


def _hold(now: datetime, cfg: AlertConfig, pending: list[Story], mails: list) -> bool:
    """모아 둘까. 바로 보낼 소식(urgent)·운영 마감 직전은 기다리지 않는다.

    send_times 가 있으면 그 시각이 지나고 아직 안 보냈을 때만 보낸다(첫 시각 전에는 그날 첫 메일도 기다림).
    없으면 send_gap_minutes 간격 — 그날 첫 메일은 바로."""
    if any(s.urgent for s in pending):
        return False
    if cfg.hours.closing_within(now, timedelta(minutes=cfg.closing_minutes)):
        return False
    if cfg.send_times:
        slot = _due_slot(now, cfg)
        return slot is None or (bool(mails) and mails[-1].sent_at >= slot)
    if cfg.send_gap_minutes <= 0 or not mails:
        return False
    return now - mails[-1].sent_at < timedelta(minutes=cfg.send_gap_minutes)


def _alert_footer(cfg: AlertConfig) -> str:
    if cfg.send_times:
        end = cfg.hours.end
        closing = datetime(2000, 1, 1, end.hour, end.minute) - timedelta(minutes=cfg.closing_minutes)
        return slot_footer([*cfg.send_times, closing.time()], digest=cfg.digest_at is not None, name=cfg.footer_name)
    return footer_text(cfg.footer_name, digest=cfg.digest_at is not None)


def _refresh_titles(deps: Deps, stories: list[Story]) -> None:
    """검색 링크가 기사를 못 찾는 소식은 언론사의 지금 제목으로 바꿔 둔다. 앞서 보낸 기사도 — 마지막 메일 링크가 맞게."""
    if deps.retitle is None:
        return
    for story in stories:
        title = deps.retitle(story)
        if title:
            deps.store.set_title(story.id, title)


def _in_digest(cfg: AlertConfig, story: Story) -> bool:
    return cfg.digest_at is not None and story.kind in DIGEST_KINDS


def _deliver(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport, *, pick: Callable[[], list[Story]],
             gate: Callable[[list[Story], int], bool], build: Callable[[list[Story], bool], object],
             mail_kind: str) -> None:
    """pick() 의 소식을 한 통으로 보낸다. gate(소식, 시도) 가 True 면 이번엔 안 보냄.

    처음 + 첫 차단 뒤 링크 없이 한 번. 한도·로그인 오류·그날 두 번째 차단이면 멈춤. 못 보낸 소식은 pending 으로 남는다."""
    store = deps.store
    for attempt in range(2):
        pending = pick()
        if not pending or gate(pending, attempt):
            return
        if attempt == 0:
            today = now.astimezone(KST).date()
            earlier = deps.store.sent_stories_on(today) if mail_kind == "alert" else []
            _refresh_titles(deps, [*pending, *earlier])
            pending = pick()
        msg = build(pending, attempt == 0)
        thread_index = str(msg["Thread-Index"])
        ids = [s.id for s in pending]
        try:
            deps.send(msg)
        except SendLimitError:
            _pause(now, cfg, deps, report, "메일 서버의 하루 발송 한도에 걸렸습니다")
            return
        except SendAuthError:
            _pause(now, cfg, deps, report, "메일 서버 로그인이 안 됩니다(SMTP 비밀번호 확인)")
            return
        except SendBlockedError:
            store.mark_mail_blocked(store.add_mail(msg["Message-ID"], msg["Subject"], ids, now=now,
                                                   thread_index=thread_index, kind=mail_kind))
        except SendError as exc:
            failures = store.get_int("send_failures") + 1
            store.set_int("send_failures", failures)
            report.warnings.append(f"발송 실패 {failures}번째: {exc}")
            if failures == FAILURE_ALERT_AT:
                deps.notify(f"메일 발송이 {failures}번 연속 실패했습니다.")
            return
        else:
            store.set_int("send_failures", 0)
            mail_id = store.add_mail(msg["Message-ID"], msg["Subject"], ids, now=now, thread_index=thread_index,
                                     kind=mail_kind)
            deps.sleep(cfg.bounce_wait_seconds)
            if msg["Message-ID"] not in _bounced(deps, {msg["Message-ID"]}, report):
                store.mark_mail_ok(mail_id, now=now)
                report.mails.append(msg["Message-ID"])
                return
            store.mark_mail_blocked(mail_id)
        report.warnings.append(f"메일 차단: {msg['Subject']}")
        if _blocks_today(store, now) >= 2:
            _pause(now, cfg, deps, report, "오늘 메일이 두 번 차단됐습니다")
            return


def _send_pending(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport) -> None:
    """수시 알림. 하루 모음 종류(사설·칼럼·기업·지방)는 digest_at 이 있으면 빼고 _send_digest 로."""
    store = deps.store
    today = now.astimezone(KST).date()

    def pick() -> list[Story]:
        return [s for s in store.pending_stories() if not _in_digest(cfg, s)]

    def gate(pending: list[Story], attempt: int) -> bool:
        mails = store.mails_on(today, kind="alert")
        if attempt == 0 and _hold(now, cfg, pending, mails):
            report.warnings.append(f"{len(pending)}건 모아 둠(다음 {_next_slot(now, cfg)})" if cfg.send_times
                                   else f"{len(pending)}건 모아 둠({cfg.send_gap_minutes}분 간격)")
            return True
        if len(mails) >= cfg.daily_cap and now - mails[-1].sent_at < timedelta(minutes=cfg.capped_gap_minutes):
            report.warnings.append(f"오늘 {len(mails)}통 — 하루 {cfg.daily_cap}통을 넘어 {cfg.capped_gap_minutes}분 간격으로 보냄")
            return True
        return False

    def build(pending: list[Story], links: bool):
        # 기준을 바꾼 날 'earlier_from'(meta)을 넣어 두면, 그 전에 보낸 소식은 '앞서 보낸 기사'에 다시 싣지 않는다
        cutoff = store.get_time("earlier_from")
        earlier = sorted((s for s in store.sent_stories_on(today)
                          if not _in_digest(cfg, s) and (cutoff is None or s.sent_at >= cutoff)),
                         key=lambda s: (s.sent_at, s.id), reverse=True)
        chain, root = store.chain_on(today)   # 막힌 메일은 빼고 그날 메일에 답장으로 이어 붙인다(Outlook 한 대화)
        previous = store.last_delivered_mail()
        start = previous.sent_at if previous else now - timedelta(hours=cfg.first_run_hours)
        return compose(pending, earlier=earlier, now=now, start=start, sender=cfg.sender, sender_name=cfg.sender_name,
                       to=cfg.recipients, cc=cfg.cc, bcc=cfg.bcc, chain=chain, thread_root=root, links=links,
                       seq=len(chain) + 1, seq_in_subject=cfg.number_in_subject,
                       footer=_alert_footer(cfg), subject_prefix=cfg.subject_prefix)

    _deliver(now, cfg, deps, report, pick=pick, gate=gate, build=build, mail_kind="alert")


def _send_digest(now: datetime, cfg: AlertConfig, deps: Deps, report: RunReport) -> None:
    """하루 모음: digest_at 뒤 첫 회차에 한 통. 그날 이미 받은 사람에게 간 모음이 있으면 남은 것은 다음 운영일로."""
    if cfg.digest_at is None:
        return
    store = deps.store
    local = now.astimezone(KST)
    if local.time() < cfg.digest_at:
        return
    if any(m.status != "blocked" for m in store.mails_on(local.date(), kind="digest")):
        return

    def pick() -> list[Story]:
        return [s for s in store.pending_stories() if _in_digest(cfg, s)]

    def build(pending: list[Story], links: bool):
        return compose_digest(pending, now=now, sender=cfg.sender, sender_name=cfg.sender_name, to=cfg.recipients,
                              cc=cfg.cc, bcc=cfg.bcc, links=links, subject_prefix=cfg.subject_prefix,
                              footer=digest_footer(cfg.footer_name))

    _deliver(now, cfg, deps, report, pick=pick, gate=lambda pending, attempt: False, build=build, mail_kind="digest")


def run_once(now: datetime, cfg: AlertConfig, deps: Deps) -> RunReport:
    store = deps.store
    if not cfg.hours.is_open(now):
        return RunReport(status="off_hours")
    paused = store.get_time("paused_until")
    if paused and now < paused:
        return RunReport(status="paused")
    if paused:
        store.set_time("paused_until", None)
    report = RunReport(status="ok")
    _resolve_unchecked(now, deps, report)
    _recheck_late_bounces(now, cfg, deps, report)
    if _blocks_today(store, now) >= 2:
        _pause(now, cfg, deps, report, "오늘 메일이 두 번 차단됐습니다")
        return report
    _collect_and_judge(now, cfg, deps, report)
    _send_pending(now, cfg, deps, report)
    if report.status != "paused":   # 수시 알림이 한도·차단으로 멈췄으면 모음도 다음으로
        _send_digest(now, cfg, deps, report)
    return report
