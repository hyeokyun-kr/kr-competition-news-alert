"""app: 네이버 수집 → Article, 미리보기가 실제 DB 를 건드리지 않음, 점검이 값을 찍지 않음, 잠금,
그리고 `run` 한 회차를 하루치(가짜 네이버·가짜 LLM·가짜 SMTP)로 끝까지."""

from __future__ import annotations

import io
import os
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from newsalert import app
from newsalert.app import (build_fetch, build_retitle, check, dry_run, judge_timeout, resume, run, track_errors)
from newsalert.cycle import AlertConfig, CollectError
from newsalert.demo import load_demo, scripted_runner
from newsalert.links import search_query
from newsalert.model import KST, Article, Decision, Story
from newsalert.naver import AuthError, RequestRejected
from newsalert.store import AlertStore

ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 5, 10, 0, tzinfo=KST)   # 목요일
SECRETS = {"NAVER_CLIENT_ID": "naver-id-value", "NAVER_CLIENT_SECRET": "naver-secret-value",
           "SMTP_HOST": "smtp.example.com", "SMTP_USER": "alert@example.com", "SMTP_PASSWORD": "smtp-pass-value",
           "ALERT_FROM": "alert@example.com", "ALERT_TO": "team@example.com"}


def _home(tmp_path: Path, env: dict | None = None) -> Path:
    shutil.copytree(ROOT / "config", tmp_path / "config")
    shutil.copytree(ROOT / "criteria", tmp_path / "criteria")
    if env:
        (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """시험이 이 컴퓨터의 진짜 키·주소 환경변수를 읽지 않게."""
    for name in [*SECRETS, "SMTP_PORT", "SMTP_SECURITY", "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD",
                 "ALERT_CC", "ALERT_BCC", "ALERT_FROM_NAME", "NAVER_API", "CLAUDE_BIN", "NEWSALERT_HOME"]:
        monkeypatch.delenv(name, raising=False)


def test_judge_timeout_shrinks_near_finish():
    stop = T0.replace(hour=17, minute=10)
    assert judge_timeout(600, None, stop) == 600
    assert judge_timeout(600, stop, T0) == 600                                   # 마감이 멀면 그대로
    assert judge_timeout(600, stop, stop - timedelta(minutes=2)) == 120         # 남은 시간만큼
    with pytest.raises(TimeoutError):
        judge_timeout(600, stop, stop - timedelta(seconds=10))                  # 30초도 안 남으면 부르지 않음


class FakeClient:
    def __init__(self, pages: dict, errors: dict | None = None):
        self.pages, self.errors, self.asked = pages, errors or {}, []

    def iter_news(self, query, *, not_before):
        self.asked.append((query, not_before))
        if query in self.errors:
            raise self.errors[query]
        yield from self.pages.get(query, [])


def _item(uid: str, minutes: int, naver: str = "") -> dict:
    return {"title": f"공정위 기사 {uid}", "url": f"https://www.yna.co.kr/view/{uid}?utm_source=x", "naver_url": naver,
            "description": "요약", "published_at": T0 + timedelta(minutes=minutes)}


def test_build_fetch_dedups_and_maps_articles():
    client = FakeClient({"공정위": [_item("a", -5, "https://n.news.naver.com/a"), _item("late", 3)],
                         "담합": [_item("a", -5, "https://n.news.naver.com/a"), _item("b", -8)]},
                        errors={"이상한검색어": RequestRejected("400")})
    fetch = build_fetch(client, ["공정위", "담합", "이상한검색어"], {"yna.co.kr": "연합뉴스"})
    articles = fetch(T0 - timedelta(hours=1), T0)
    assert [a.item_id for a in articles] == ["https://www.yna.co.kr/view/a", "https://www.yna.co.kr/view/b"]
    first = articles[0]
    assert isinstance(first, Article) and first.outlet == "연합뉴스" and first.naver_url == "https://n.news.naver.com/a"
    assert client.asked[0] == ("공정위", T0 - timedelta(hours=1))
    with pytest.raises(CollectError):
        build_fetch(FakeClient({}, errors={"공정위": AuthError("401")}), ["공정위"], {})(T0 - timedelta(hours=1), T0)


def test_build_fetch_and_query_needs_other_keyword():
    """'불공정'처럼 넓은 검색어는 제목·요약에 다른 검색어가 같이 있어야 남긴다."""
    def item(uid, title, desc="요약"):
        return {**_item(uid, -5), "title": title, "description": desc}

    main = item("f", "불공정 약관 시정", "공정위")
    client = FakeClient({"공정위": [main], "불공정": [
        item("c", "불공정 하도급 관행 손본다"),                # 제목에 하도급
        item("d", "불공정 거래 근절 나선다", "가맹본부 조사"),  # 요약에 가맹
        item("e", "불공정한 판정에 팬들 분노", "심판 판정"),    # 다른 검색어 없음
        item("g", "증시 불공정거래 적발", "금감원 조사"),       # '불공정거래' 안의 '공정거래'는 세지 않음
        main,                                                  # 공정위로도 잡힌 기사
    ]})
    fetch = build_fetch(client, ["공정위", "공정거래", "하도급", "가맹"], {}, and_queries=["불공정"])
    ids = sorted(a.item_id.rsplit("/", 1)[-1] for a in fetch(T0 - timedelta(hours=1), T0))
    assert ids == ["c", "d", "f"]
    assert [q for q, _ in client.asked] == ["공정위", "공정거래", "하도급", "가맹", "불공정"]


def _cfg() -> AlertConfig:
    from newsalert.config import load_yaml
    return AlertConfig.from_config({**load_yaml(ROOT / "config" / "alert.yaml"), "sender": "alert@example.com",
                                    "recipients": ["team@example.com"]})


def test_dry_run_does_not_touch_db(tmp_path):
    db = tmp_path / "alert.db"
    store = AlertStore(db)
    store.set_time("last_checked", T0 - timedelta(minutes=10))
    store.close()
    before = db.read_bytes()
    article = Article("https://x.example/1", "공정위, 웨딩업체 17곳 과태료", "https://x.example/1", "", "연합뉴스",
                      T0 - timedelta(minutes=3))
    judge = lambda arts, recent: [Decision(a.item_id, "new", None, "g", "웨딩", "", urgent=True) for a in arts]
    report, previews = dry_run(T0.replace(hour=21), _cfg(), db, fetch=lambda s, u: [article], judge=judge,
                               preview_dir=tmp_path / "preview")
    assert report.status == "ok" and len(previews) == 1 and "웨딩업체" in previews[0].read_text(encoding="utf-8")
    assert db.read_bytes() == before


def test_error_counter_notifies_at_three(tmp_path):
    counter, notes = tmp_path / "alert.errors", []
    for _ in range(4):
        track_errors(counter, ok=False, notify=notes.append)
    assert len(notes) == 1 and counter.read_text().strip() == "4"
    track_errors(counter, ok=True, notify=notes.append)
    assert not counter.exists()


def test_resume_clears_pause(tmp_path):
    db = tmp_path / "alert.db"
    store = AlertStore(db)
    store.set_time("paused_until", T0 + timedelta(days=1))
    store.close()
    resume(db)
    assert AlertStore(db).get_time("paused_until") is None


class SearchClient:
    """retitle 용 네이버 검색 가짜: found 에 있는 검색어면 그 주소를 돌려준다."""

    def __init__(self, found: dict[str, str], error: Exception | None = None):
        self.found, self.error, self.queries = found, error, []

    def search(self, kind, query, *, display=None, sort=None):
        self.queries.append(query)
        if self.error:
            raise self.error
        return {"items": [{"originallink": self.found[query]}] if query in self.found else []}


def _story(title: str, url: str) -> Story:
    return Story(id=1, event="e", title=title, naver_url="", outlet="예시", published_at=T0, follow_up=False,
                 link_ok=True, status="pending", created_at=T0, sent_at=None, url=url)


def test_retitle_reads_page_only_when_robots_allows():
    url = "https://outlet.example/news/1"
    page = '<meta property="og:title" content="바뀐 제목">'
    pages = []
    client = SearchClient({"바뀐 제목": url})
    allow = build_retitle(client, get_page=lambda u: pages.append(u) or (200, "", page), get_robots=lambda u: None)
    assert allow(_story("옛 제목", url)) == "바뀐 제목" and pages == [url]
    block = build_retitle(client, get_page=lambda u: pages.append(u) or (200, "", page),
                          get_robots=lambda u: "User-agent: *\nDisallow: /news/\n")
    assert block(_story("옛 제목", url)) is None and pages == [url]              # 막히면 페이지를 가져오지 않음


def test_retitle_stops_after_search_error_or_budget():
    client = SearchClient({}, error=RuntimeError("API down"))
    retitle = build_retitle(client, get_page=lambda u: (200, "", ""), get_robots=lambda u: None)
    assert retitle(_story("가", "https://o.example/1")) is None
    assert retitle(_story("나", "https://o.example/2")) is None and client.queries == ["가"]   # 두 번째는 묻지도 않음
    ticks = iter([0.0, 100.0])
    slow = SearchClient({})
    retitle = build_retitle(slow, get_page=lambda u: (200, "", ""), get_robots=lambda u: None, budget_seconds=90,
                            monotonic=lambda: next(ticks))
    retitle(_story("가", "https://o.example/1"))
    assert retitle(_story("나", "https://o.example/2")) is None and slow.queries == ["가"]      # 90초를 넘김


def test_check_prints_names_never_values(tmp_path):
    home = _home(tmp_path, SECRETS)
    out = io.StringIO()
    code = check(home, which=lambda name: "/usr/local/bin/claude", out=out)
    text = out.getvalue()
    assert code == 0, text
    assert "NAVER_CLIENT_ID: 있음" in text and "IMAP_HOST: 없음" in text and "차단 안내 확인(IMAP): 꺼짐" in text
    assert "받는 사람 1명" in text and "DB: 열림" in text
    for value in ("naver-id-value", "naver-secret-value", "smtp-pass-value", "team@example.com"):
        assert value not in text


def test_check_reports_missing_keys_and_claude(tmp_path):
    home = _home(tmp_path)
    out = io.StringIO()
    assert check(home, which=lambda name: None, out=out) == 1
    text = out.getvalue()
    assert "SMTP_PASSWORD: 없음(필수)" in text and "claude: 없음" in text and "ALERT_TO" in text


def test_run_off_hours_touches_nothing(tmp_path, monkeypatch):
    home = _home(tmp_path, SECRETS)
    monkeypatch.setattr(app, "naver_client", lambda settings: pytest.fail("운영 시간 밖에는 네이버를 부르지 않는다"))
    assert run(home, now=T0.replace(hour=21)) == 0
    assert not (home / "data").exists() and not (home / "logs").exists()


def test_run_skips_when_previous_run_is_alive(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path, SECRETS)
    lock = home / "data" / "alert.lock"
    lock.parent.mkdir()
    lock.write_text(f"{os.getpid()} {T0.isoformat()}", encoding="utf-8")
    monkeypatch.setattr(app, "naver_client", lambda settings: pytest.fail("앞 회차가 살아 있으면 건너뛴다"))
    assert run(home, now=T0 + timedelta(minutes=10)) == 0
    assert "건너뜀" in capsys.readouterr().out and lock.exists()               # 남의 잠금은 지우지 않는다


def test_unexpected_error_is_logged_and_counted(tmp_path, monkeypatch):
    home = _home(tmp_path, SECRETS)
    notes = []
    monkeypatch.setattr(app, "notify_desktop", notes.append)

    def broken(settings):
        raise RuntimeError("예상 못 한 오류")

    monkeypatch.setattr(app, "naver_client", broken)
    for step in range(3):
        assert run(home, now=T0 + timedelta(minutes=10 * step)) == 1
    log = (home / "logs" / "alert.log").read_text(encoding="utf-8")
    assert log.count(" error ") == 3 and "RuntimeError: 예상 못 한 오류" in log
    assert len(notes) == 1 and not (home / "data" / "alert.lock").exists()


class DayClient:
    """하루치 지어낸 기사를 네이버 응답처럼 돌려준다(검색어와 상관없이 같은 기사 → 수집 쪽 중복 제거도 시험)."""

    def __init__(self, articles: list[Article]):
        self.articles = articles

    def iter_news(self, query, *, not_before):
        for a in sorted(self.articles, key=lambda a: a.published_at, reverse=True):
            if a.published_at < not_before:
                return
            yield {"title": a.title, "url": a.url, "naver_url": a.naver_url, "description": a.summary,
                   "published_at": a.published_at}

    def search(self, kind, query, *, display=None, sort=None):   # 보내기 전 링크 확인: 제목으로 그 기사가 찾힘
        return {"items": [{"originallink": a.url} for a in self.articles if search_query(a.title) == query]}


def test_run_whole_day_with_fake_naver_llm_and_smtp(tmp_path, monkeypatch):
    """`newsalert run` 을 10분마다 54번: 판단 지침으로 만든 프롬프트 → 대본 LLM → 소식 → 메일. 바깥 접속은 모두 가짜."""
    home = _home(tmp_path, {**SECRETS, "SMTP_SECURITY": "starttls", "ALERT_CC": "lead@example.com"})
    demo = load_demo(ROOT / "examples" / "demo_day.json")
    prompts, sent = [], []
    runner = scripted_runner(demo.script)
    monkeypatch.setattr(app, "naver_client", lambda settings: DayClient(demo.articles))
    monkeypatch.setattr(app, "run_claude", lambda prompt, schema, **kw: prompts.append(prompt) or runner(prompt, schema))
    monkeypatch.setattr(app, "smtp_send", lambda msg, **kw: sent.append((msg, kw)))
    monkeypatch.setattr(app, "_requests_page", lambda url: pytest.fail(f"언론사 페이지를 가져오면 안 됨: {url}"))
    monkeypatch.setattr(app, "_requests_robots", lambda url: pytest.fail("robots.txt 를 가져오면 안 됨"))
    tick = datetime(2026, 11, 5, 8, 0, tzinfo=KST)
    while tick < datetime(2026, 11, 5, 17, 0, tzinfo=KST):
        assert run(home, now=tick) == 0
        tick += timedelta(minutes=10)
    subjects = [m["Subject"] for m, _ in sent]
    assert subjects.count("[공정거래 기사] 2026/11/05(목)") == 7
    assert subjects[-1] == "[공정거래 기사 모음] 2026/11/05(목) 사설·칼럼·기업·지방"
    assert {kw["security"] for _, kw in sent} == {"starttls"} and {kw["port"] for _, kw in sent} == {587}
    assert all(m["Cc"] == "lead@example.com" and m["To"] == "team@example.com" for m, _ in sent)
    assert prompts and all(p.startswith("# 공정거래 기사 수시 알림 — 판단 지침") for p in prompts)
    log = (home / "logs" / "alert.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 54 and not any(" error " in line for line in log)
    store = AlertStore(home / "data" / "alert.db")
    assert store.pending_stories() == [] and len(store.sent_stories_on(tick.date())) == 11
    store.close()


def test_smtp_and_naver_settings_are_checked(tmp_path):
    from newsalert.app import naver_api, smtp_settings
    from newsalert.config import ConfigError, Env
    env = Env(tmp_path, {"SMTP_HOST": "relay.example", "SMTP_SECURITY": "none"})
    assert smtp_settings(env) == {"host": "relay.example", "port": 25, "user": "", "password": "", "security": "none"}
    with pytest.raises(ConfigError, match="SMTP_SECURITY"):
        smtp_settings(Env(tmp_path, {"SMTP_HOST": "h", "SMTP_SECURITY": "tls"}))
    with pytest.raises(ConfigError, match="SMTP_USER"):
        smtp_settings(Env(tmp_path, {"SMTP_HOST": "h", "SMTP_SECURITY": "STARTTLS"}))
    assert smtp_settings(Env(tmp_path, {"SMTP_HOST": "h", "SMTP_SECURITY": "STARTTLS", "SMTP_USER": "u",
                                         "SMTP_PASSWORD": "p"}))["port"] == 587
    home = _home(tmp_path / "h", SECRETS)
    from newsalert.config import load
    assert naver_api(load(home, environ={"NAVER_API": "OpenAPI"})) == "openapi"
    with pytest.raises(ConfigError, match="NAVER_API"):
        naver_api(load(home, environ={"NAVER_API": "web"}))


def test_retitle_follows_redirects_only_where_robots_allows():
    old, new = "https://outlet.example/a/1", "https://m.outlet.example/news/1"
    page = '<meta property="og:title" content="바뀐 제목">'
    asked = []

    def get(url):
        asked.append(url)
        return (301, "https://m.outlet.example/news/1", "") if url == old else (200, "", page)

    client = SearchClient({"바뀐 제목": old})
    allow = build_retitle(client, get_page=get, get_robots=lambda u: None)
    assert allow(_story("옛 제목", old)) == "바뀐 제목" and asked == [old, new]
    asked.clear()
    block = build_retitle(client, get_page=get,
                          get_robots=lambda u: "User-agent: *\nDisallow: /news/\n" if "m.outlet" in u else None)
    assert block(_story("옛 제목", old)) is None and asked == [old]            # 넘어갈 곳이 막혀 있으면 안 감


def test_llm_keys_from_dotenv_reach_claude_and_deadline_uses_no_bounce_wait(tmp_path, monkeypatch):
    """.env 의 ANTHROPIC_API_KEY 는 claude 호출에만 넘어가고, IMAP 이 없으면 판단 마감도 기다림 0 으로 계산한다."""
    home = _home(tmp_path, {**SECRETS, "ANTHROPIC_API_KEY": "anthropic-key-value"})
    demo = load_demo(ROOT / "examples" / "demo_day.json")
    runner = scripted_runner(demo.script)
    seen, stops = [], []
    monkeypatch.setattr(app, "naver_client", lambda settings: DayClient(demo.articles))
    monkeypatch.setattr(app, "smtp_send", lambda msg, **kw: None)
    monkeypatch.setattr(app, "run_claude", lambda prompt, schema, **kw: seen.append(kw["env"]) or runner(prompt, schema))
    real_stop = app.judge_stop
    monkeypatch.setattr(app, "judge_stop", lambda now, cfg: stops.append(cfg.bounce_wait_seconds) or real_stop(now, cfg))
    assert run(home, now=datetime(2026, 11, 5, 8, 20, tzinfo=KST)) == 0
    assert seen == [{"ANTHROPIC_API_KEY": "anthropic-key-value"}] and stops == [0]
    assert "anthropic-key-value" not in (home / "logs" / "alert.log").read_text(encoding="utf-8")
