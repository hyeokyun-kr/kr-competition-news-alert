"""한 회차 실행(정식·미리보기), 점검, 멈춤 풀기. 명령줄(newsalert.__main__)이 부른다.

  newsalert run       정식 한 회차(운영 시간 밖이면 조용히 끝). 예약 실행기가 10분마다 부른다
  newsalert dry-run   DB 사본으로 지금 바로 돌려 보고, 메일 대신 out/alert/ 에 미리보기 HTML
  newsalert check     키 이름·claude·설정·DB 만 확인(값은 찍지 않음)
  newsalert resume    멈춤(차단·한도·로그인 오류)을 지금 풀기 — 원인을 고친 뒤에만
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import replace
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin

from newsalert import REPO_URL, __version__
from newsalert.config import LLM_ENV_KEYS, OPTIONAL_KEYS, REQUIRED_KEYS, ConfigError, Env, Settings, load
from newsalert.cycle import AlertConfig, CollectError, Deps, RunReport, judge_stop, run_once
from newsalert.headline import RobotsCheck, fresh_title
from newsalert.hours import Hours
from newsalert.judge import judge
from newsalert.llm import run_claude
from newsalert.mailer import imap_bounced, notify_desktop, smtp_send
from newsalert.model import KST, Article
from newsalert.naver import ClientOptions, NaverClient, NaverError, RequestRejected
from newsalert.runlock import acquire, release
from newsalert.store import AlertStore
from newsalert.urls import canonical_url, outlet_name

USER_AGENT = f"kr-competition-news-alert/{__version__} (+{REPO_URL})"
ALWAYS_OPEN = Hours(weekdays=frozenset(range(7)), start=dtime(0, 0), end=dtime.max, holidays=frozenset())
RETITLE_BUDGET_SECONDS = 90  # 한 회차에 링크 확인에 쓰는 시간(넘으면 나머지는 그대로 보냄)
# 앞 회차가 살아 있으면 이만큼 기다린다(밤새 쌓인 첫 회차는 판단이 15분 넘게 걸림 — 짧으면 두 회차가 겹쳐
# 같은 소식을 두 번 보낼 수 있다). 죽은 회차의 잠금은 바로 인수한다.
LOCK_STALE_AFTER = timedelta(minutes=120)


def has_other_keyword(item: dict, queries: list[str], and_queries: list[str]) -> bool:
    """제목·요약에 queries 단어가 있는가. and_queries 단어 자체는 지우고 본다('불공정거래' 안의 '공정거래'는 세지 않음)."""
    text = f"{item['title']} {item.get('description', '')}"
    for word in and_queries:
        text = text.replace(word, " ")
    return any(query in text for query in queries)


def build_fetch(client, queries: list[str], outlets: dict[str, str], and_queries: list[str] = ()
                ) -> Callable[[datetime, datetime], list[Article]]:
    """검색어마다 최신순으로 since 까지. until 이후 발행은 다음 회차. 같은 기사(정규화 주소)는 한 번만.

    and_queries('불공정'처럼 넓은 말)로만 잡힌 기사는 제목·요약에 queries 단어가 같이 있을 때만 남긴다.
    """
    and_queries = list(and_queries)

    def fetch(since: datetime, until: datetime) -> list[Article]:
        found: dict[str, Article] = {}
        for query in [*queries, *and_queries]:
            needs_other = query in and_queries
            try:
                for item in client.iter_news(query, not_before=since):
                    if item["published_at"] >= until:
                        continue
                    item_id = canonical_url(item["url"])
                    if item_id in found or (needs_other and not has_other_keyword(item, queries, and_queries)):
                        continue
                    found.setdefault(item_id, Article(
                        item_id=item_id, title=item["title"], url=item["url"], naver_url=item.get("naver_url", ""),
                        outlet=outlet_name(item["url"], outlets), published_at=item["published_at"],
                        summary=item.get("description", "")))
            except RequestRejected:
                continue  # 검색어 자체가 거부됨 — 다시 해도 같다
            except NaverError as exc:
                raise CollectError(f"네이버 '{query}': {exc}") from None
        return list(found.values())

    return fetch


MAX_REDIRECTS = 3
SMTP_SECURITY = ("ssl", "starttls", "none")
NAVER_APIS = ("hub", "openapi")


def _requests_page(url: str) -> tuple[int, str, str]:
    """(상태 코드, 넘겨줄 주소, 본문). 넘겨주기(3xx)는 따라가지 않는다 — 넘어갈 곳의 robots.txt 를 먼저 보려고."""
    import requests

    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=8, allow_redirects=False)
    if 300 <= response.status_code < 400:
        return response.status_code, response.headers.get("Location", ""), ""
    response.raise_for_status()
    if (response.encoding or "").lower() in ("", "iso-8859-1"):
        response.encoding = response.apparent_encoding
    return response.status_code, "", response.text[:400_000]


def _requests_robots(url: str) -> str | None:
    import requests

    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=8)
    if 400 <= response.status_code < 500:
        return None            # robots.txt 없음 → 모두 허용
    response.raise_for_status()
    return response.text[:200_000]


def build_retitle(client, *, get_page: Callable[[str], tuple[int, str, str]] | None = None,
                  get_robots: Callable[[str], str | None] | None = None,
                  budget_seconds: float = RETITLE_BUDGET_SECONDS,
                  monotonic: Callable[[], float] = time.monotonic) -> Callable:
    """보내기 전 검색 링크 확인(headline.py). 네이버 검색 API + 언론사 기사 페이지(robots.txt 가 허용할 때만).

    get_page(url) → (상태, 넘겨줄 주소, 본문). 넘겨주기는 여기서 따라가며, 넘어갈 곳마다 robots.txt 를 먼저 본다."""
    get_page = get_page or _requests_page
    robots = RobotsCheck(USER_AGENT, get_robots or _requests_robots)

    def search(query: str) -> list[str]:
        items = client.search("news", query, display=30, sort="sim").get("items") or []
        return [i.get("originallink") or i.get("link") or "" for i in items]

    state = {"broken": False, "deadline": None}

    def checked_search(query: str) -> list[str]:
        try:
            return search(query)
        except Exception:
            state["broken"] = True   # 검색이 안 되면 이번 회차는 확인을 그만둔다(메일을 늦추지 않게)
            raise

    def fetch_html(url: str) -> str:
        for _ in range(MAX_REDIRECTS + 1):
            if not robots.allowed(url):
                raise PermissionError("robots.txt 가 허용하지 않음")
            status, location, text = get_page(url)
            if not location:
                return text
            url = urljoin(url, location)
        raise RuntimeError("넘겨주기가 너무 많음")

    def retitle(story):
        now = monotonic()
        if state["deadline"] is None:
            state["deadline"] = now + budget_seconds
        if state["broken"] or now > state["deadline"]:
            return None
        return fresh_title(story, search=checked_search, fetch_html=fetch_html, canonical=canonical_url)

    return retitle


def dry_run(now: datetime, cfg: AlertConfig, db_path: Path, *, fetch, judge, preview_dir: Path, retitle=None
            ) -> tuple[RunReport, list[Path]]:
    """DB 사본으로 한 회차를 돌린다. 운영 시간·마감·멈춤은 무시하고, 메일은 미리보기 HTML 로만 남긴다."""
    previews: list[Path] = []
    preview_dir.mkdir(parents=True, exist_ok=True)

    def save(msg) -> None:
        path = preview_dir / f"preview_{now:%m%d_%H%M%S}_{len(previews) + 1}.html"
        path.write_text(msg.get_body(("html",)).get_content(), encoding="utf-8")
        previews.append(path)

    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "alert.db"
        if db_path.exists():
            shutil.copy2(db_path, copy)
        store = AlertStore(copy)
        store.set_time("paused_until", None)
        deps = Deps(store=store, fetch=fetch, judge=judge, send=save, bounced=lambda ids: set(),
                    notify=lambda text: print("(화면 알림)", text), sleep=lambda seconds: None, retitle=retitle)
        report = run_once(now, replace(cfg, hours=ALWAYS_OPEN, finish_by=None), deps)
        store.close()
    return report, previews


def track_errors(path: Path, *, ok: bool, notify: Callable[[str], None]) -> int:
    """예상 못 한 오류가 연속 몇 번인지 파일로 센다(DB 가 원인일 수 있어 DB 밖에). 3번째에 화면 알림."""
    if ok:
        path.unlink(missing_ok=True)
        return 0
    try:
        count = int(path.read_text(encoding="utf-8").strip() or 0) + 1
    except (OSError, ValueError):
        count = 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{count}\n", encoding="utf-8")
    if count == 3:
        notify("기사 알림 프로그램이 3번 연속 오류로 멈췄습니다. logs/alert.log 를 확인해 주세요.")
    return count


def resume(db_path: Path) -> None:
    store = AlertStore(db_path)
    try:
        store.set_time("paused_until", None)
    finally:
        store.close()


def log_line(path: Path, now: datetime, report: RunReport, extra: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (f"{now:%Y-%m-%d %H:%M:%S} {report.status} 수집 {report.fetched} 판단 {report.judged} "
            f"새소식 {report.new_stories} 메일 {len(report.mails)}")
    if report.warnings:
        line += " | " + " / ".join(report.warnings)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + (f"\n{extra}" if extra else "") + "\n")


def judge_timeout(configured: int, stop: datetime | None, now: datetime) -> int:
    """LLM 판단 한 번의 시간 제한. finish_by 마감이 가까우면 남은 시간만큼."""
    if stop is None:
        return configured
    left = int((stop - now).total_seconds())
    if left < 30:
        raise TimeoutError("마감 시각이 가까워 LLM 판단을 하지 않음")
    return min(configured, left)


def naver_api(settings: Settings) -> str:
    api = (settings.env.get("NAVER_API") or str((settings.raw.get("naver") or {}).get("api", "hub"))).lower()
    if api not in NAVER_APIS:
        raise ConfigError(f"NAVER_API 는 {'·'.join(NAVER_APIS)} 중 하나여야 합니다.")
    return api


def naver_client(settings: Settings) -> NaverClient:
    naver = settings.raw.get("naver") or {}
    options = ClientOptions(
        api=naver_api(settings),
        base_url=str(naver.get("base_url") or ""),
        display=int(naver.get("display", 100)), max_start=int(naver.get("max_start", 1000)),
        request_interval_seconds=float(naver.get("request_interval_seconds", 0.2)))
    return NaverClient(settings.env.require("NAVER_CLIENT_ID"), settings.env.require("NAVER_CLIENT_SECRET"), options)


def make_judge(settings: Settings, now: datetime, stop: datetime | None,
               clock: Callable[[], datetime] = lambda: datetime.now(KST)):
    judge_cfg = settings.raw.get("judge") or {}
    guide = settings.guide_path.read_text(encoding="utf-8")
    claude_bin = settings.env.get("CLAUDE_BIN") or "claude"
    # .env 에 넣은 LLM 키는 claude 하위 프로세스에만 넘긴다(예약 실행에는 셸의 환경변수가 닿지 않음)
    llm_env = {name: settings.env.get(name) for name in LLM_ENV_KEYS if settings.env.get(name)}

    def runner(prompt: str, schema: dict) -> dict:
        return run_claude(prompt, schema, model=judge_cfg.get("model"), claude_bin=claude_bin, env=llm_env,
                          timeout=judge_timeout(int(judge_cfg.get("timeout_seconds", 600)), stop, clock()))

    def judge_fn(articles, recent):
        return judge(articles, recent, guide=guide, runner=runner, now=now,
                     attempts=int(judge_cfg.get("attempts", 2)))

    return judge_fn


def smtp_security(env: Env) -> str:
    security = (env.get("SMTP_SECURITY") or "ssl").lower()
    if security not in SMTP_SECURITY:
        raise ConfigError(f"SMTP_SECURITY 는 {'·'.join(SMTP_SECURITY)} 중 하나여야 합니다.")
    return security


def smtp_settings(env: Env) -> dict:
    """security=none(로그인 없는 사내 릴레이·시험 서버)이면 사용자·비밀번호를 비워 둘 수 있다(비우면 로그인하지 않음)."""
    security = smtp_security(env)
    default_port = {"ssl": 465, "starttls": 587}.get(security, 25)
    if security == "none":
        user, password = env.get("SMTP_USER") or "", env.get("SMTP_PASSWORD") or ""
    else:
        user, password = env.require("SMTP_USER"), env.require("SMTP_PASSWORD")
    return {"host": env.require("SMTP_HOST"), "port": int(env.get("SMTP_PORT") or default_port),
            "user": user, "password": password, "security": security}


def bounce_checker(env: Env) -> Callable[[set[str]], set[str]] | None:
    """IMAP_HOST 가 있으면 차단 안내 확인 함수, 없으면 None(확인하지 않음)."""
    host = env.get("IMAP_HOST")
    if not host:
        return None
    user = env.get("IMAP_USER") or env.require("SMTP_USER")
    password = env.get("IMAP_PASSWORD") or env.require("SMTP_PASSWORD")
    port = int(env.get("IMAP_PORT") or 993)
    return lambda ids: imap_bounced(ids, host=host, port=port, user=user, password=password)


def check(home: Path, config_path=None, *, which: Callable[[str], str | None] = shutil.which,
          out=sys.stdout) -> int:
    """키 이름이 있는지·claude·설정·DB 를 본다. 값은 찍지 않는다."""
    env = Env(home)
    ok = True
    no_tls = (env.get("SMTP_SECURITY") or "").lower() == "none"
    for name in REQUIRED_KEYS:
        present = bool(env.get(name))
        optional = no_tls and name in ("SMTP_USER", "SMTP_PASSWORD")   # 로그인 없는 서버
        ok &= present or optional
        print(f"{name}: {'있음' if present else '없음' if optional else '없음(필수)'}", file=out)
    for name in (*OPTIONAL_KEYS, *LLM_ENV_KEYS):
        print(f"{name}: {'있음' if env.get(name) else '없음'}", file=out)
    for name, allowed in (("SMTP_SECURITY", SMTP_SECURITY), ("NAVER_API", NAVER_APIS)):
        value = (env.get(name) or "").lower()
        if value and value not in allowed:
            print(f"{name}: 값이 {'·'.join(allowed)} 중 하나가 아님", file=out)
            ok = False
    print(f"차단 안내 확인(IMAP): {'켬' if env.get('IMAP_HOST') else '꺼짐 — IMAP_HOST 가 없음'}", file=out)
    claude = which(env.get("CLAUDE_BIN") or "claude")
    print(f"claude: {'있음' if claude else '없음'}", file=out)
    ok &= bool(claude)
    try:
        settings = load(home, config_path)
    except ConfigError as exc:
        print(f"설정: 오류 — {exc}", file=out)
        return 1
    print(f"설정: 읽음 (받는 사람 {len(settings.alert.recipients)}명, 검색어 {len(settings.raw.get('queries') or [])}개)",
          file=out)
    guide = settings.guide_path
    print(f"판단 지침: {'있음' if guide.exists() else '없음'} ({guide.name})", file=out)
    ok &= guide.exists()
    AlertStore(settings.paths["db"]).close()
    print("DB: 열림", file=out)
    return 0 if ok else 1


def run(home: Path, config_path=None, *, dry: bool = False, now: datetime | None = None) -> int:
    """한 회차. dry=True 면 미리보기만(DB 사본, 메일 안 보냄). now 를 주면(시험) 회차 안의 시계도 그 시각에 멈춘다."""
    fixed = now is not None
    now = now or datetime.now(KST)
    clock = (lambda: now) if fixed else (lambda: datetime.now(KST))
    settings = load(home, config_path)
    cfg, paths = settings.alert, settings.paths
    if not dry and not cfg.hours.is_open(now):
        return 0  # 운영 시간 밖 — 네트워크·키를 건드리지 않고 끝(기록도 남기지 않음)
    errors = paths["lock"].with_name("alert.errors")
    if acquire(paths["lock"], now=now, stale_after=LOCK_STALE_AFTER) == "busy":
        print("이전 회차가 아직 돌고 있어 건너뜀")
        return 0
    try:
        client = naver_client(settings)
        fetch = build_fetch(client, list(settings.raw.get("queries") or []), settings.outlets,
                            list(settings.raw.get("and_queries") or []))
        smtp = bounced = None
        if not dry:
            smtp = smtp_settings(settings.env)
            bounced = bounce_checker(settings.env)
            if bounced is None:
                cfg = replace(cfg, bounce_wait_seconds=0)   # 확인하지 않으면 기다릴 까닭이 없다(마감 계산도 이 값으로)
        stop = None if dry else judge_stop(now, cfg)
        judge_fn = make_judge(settings, now, stop, clock)
        if dry:
            report, previews = dry_run(now, cfg, paths["db"], fetch=fetch, judge=judge_fn,
                                       preview_dir=paths["preview_dir"], retitle=build_retitle(client))
            print(f"{report.status} 수집 {report.fetched} 판단 {report.judged} 새소식 {report.new_stories}")
            for warning in report.warnings:
                print(" -", warning)
            for path in previews:
                print("미리보기:", path)
            return 0
        store = AlertStore(paths["db"])
        try:
            deps = Deps(store=store, fetch=fetch, judge=judge_fn, send=lambda msg: smtp_send(msg, **smtp),
                        bounced=bounced or (lambda ids: set()), notify=notify_desktop, sleep=time.sleep,
                        clock=clock, retitle=build_retitle(client))
            report = run_once(now, cfg, deps)
        finally:
            store.close()
        log_line(paths["log"], now, report)
        track_errors(errors, ok=True, notify=notify_desktop)
        return 0
    except Exception:  # noqa: BLE001 — 예상 못 한 오류는 기록하고 다음 회차에 다시, 3번 연속이면 화면 알림
        detail = traceback.format_exc()
        log_line(paths["log"], now, RunReport(status="error"), detail)
        print(detail, file=sys.stderr)
        if not dry:
            track_errors(errors, ok=False, notify=notify_desktop)
        return 1
    finally:
        release(paths["lock"])
