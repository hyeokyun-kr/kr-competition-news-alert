"""명령줄: newsalert [--home 폴더] [--config 파일] <명령>

  demo                  키·네트워크 없이 지어낸 하루치 기사로 메일 미리보기 만들기(out/demo/)
  check                 키 이름·claude·설정·DB 확인(값은 찍지 않음)
  dry-run               지금 바로 한 회차(DB 사본, 메일 대신 out/alert/ 에 미리보기)
  run                   정식 한 회차(운영 시간 밖이면 조용히 끝). 예약 실행기가 10분마다 부른다
  resume                발송 멈춤(차단·한도·로그인 오류)을 지금 풀기 — 원인을 고친 뒤에만
  replay 기사 사건      지난 기사를 실제 LLM 판단에 넣어 사람이 묶은 사건과 견주기 [--report 파일]
  schedule 동작         macOS launchd 예약: install [--keep-awake] | uninstall | print | run-now
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="newsalert", description="공정거래 기사 수시 알림")
    parser.add_argument("--home", help="작업 폴더(config/·criteria/·data/ 가 있는 곳). 기본: NEWSALERT_HOME 또는 지금 폴더")
    parser.add_argument("--config", help="설정 파일(기본 config/alert.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="오프라인 시연(지어낸 기사, 가짜 LLM)")
    demo.add_argument("--out", help="미리보기 폴더(기본 out/demo)")
    sub.add_parser("check", help="설정·키 이름 확인")
    sub.add_parser("dry-run", help="미리보기 한 회차")
    sub.add_parser("run", help="정식 한 회차")
    sub.add_parser("resume", help="발송 멈춤 풀기")
    replay = sub.add_parser("replay", help="재현 점검(실제 LLM 호출)")
    replay.add_argument("articles")
    replay.add_argument("events")
    replay.add_argument("--report", help="보고서(.md)를 쓸 곳")
    schedule = sub.add_parser("schedule", help="macOS launchd 예약")
    schedule.add_argument("action", choices=["install", "uninstall", "print", "run-now"])
    schedule.add_argument("--keep-awake", action="store_true", help="등록할 때 잠자기 막기도 함께")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    from newsalert.config import ConfigError, find_home

    home = find_home(args.home)
    try:
        if args.command == "demo":
            from newsalert.demo import run_demo

            out = Path(args.out) if args.out else home / "out" / "demo"
            sent, summary = run_demo(home, out, config_path=args.config)
            for at, msg in sent:
                print(f"{at:%H:%M}  {msg['Subject']}")
            print(f"기사 {summary['articles']}건 → 주제 밖 {summary['dropped']}건, 소식 {summary['stories']}건 → "
                  f"수시 알림 {summary['alerts']}통 + 하루 모음 {summary['digests']}통")
            print(f"미리보기: {out}")
            return 0
        if args.command == "check":
            from newsalert.app import check

            return check(home, args.config)
        if args.command in ("run", "dry-run"):
            from newsalert.app import run

            return run(home, args.config, dry=args.command == "dry-run")
        if args.command == "resume":
            from newsalert.app import resume
            from newsalert.config import load

            settings = load(home, args.config)
            resume(settings.paths["db"])
            print("멈춤을 풀었습니다. 다음 회차부터 보냅니다.")
            return 0
        if args.command == "replay":
            return _replay(home, args)
        if args.command == "schedule":
            from newsalert.schedule import main as schedule_main

            return schedule_main(args.action, home=home, keep_awake=args.keep_awake)
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return 2
    return 2


def _replay(home: Path, args) -> int:
    from newsalert.app import make_judge
    from newsalert.config import load
    from newsalert.replay import load_articles, load_events, replay, report_text

    import os

    # 재현 점검은 메일을 보내지 않으므로 주소가 없어도 돈다
    environ = {**os.environ, "ALERT_FROM": "replay@example.com", "ALERT_TO": "replay@example.com"}
    settings = load(home, args.config, environ)
    articles = load_articles(Path(args.articles))
    hand = load_events(Path(args.events), articles)
    rows, sent, calls = replay(articles, settings.alert, lambda now: make_judge(settings, now, None))
    text = report_text(articles, hand, rows, sent, calls)
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
