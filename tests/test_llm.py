"""claude 명령줄 호출 — 진짜 claude 대신 같은 모양으로 답하는 가짜 실행 파일로(LLM 호출 없음)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from newsalert.judge import SCHEMA
from newsalert.llm import LLMError, run_claude

FAKE = """import json, os, sys, time
args = sys.argv[1:]
prompt = sys.stdin.read()
mode = {mode!r}
log = {log!r}
with open(log, "w", encoding="utf-8") as f:
    json.dump({{"args": args, "prompt": prompt, "key": os.environ.get("ANTHROPIC_API_KEY")}}, f, ensure_ascii=False)
if mode == "ok":
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                      "structured_output": {{"items": [{{"id": "a1", "decision": "drop"}}]}}}}))
elif mode == "error":
    print(json.dumps({{"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "한도"}}))
elif mode == "no_output":
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "글로만 답함"}}))
elif mode == "garbage":
    print("not json")
elif mode == "exit":
    sys.stderr.write("로그인 필요")
    sys.exit(3)
elif mode == "slow":
    time.sleep(5)
"""


def _fake(tmp_path: Path, mode: str) -> tuple[str, Path]:
    """가짜 claude: 셸 래퍼가 파이썬 대본을 부른다(경로에 빈칸이 있어도 되게 따옴표로)."""
    log = tmp_path / f"{mode}.json"
    script = tmp_path / f"fake_claude_{mode}.py"
    script.write_text(FAKE.format(mode=mode, log=str(log)), encoding="utf-8")
    path = tmp_path / f"claude_{mode}"
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return str(path), log


def test_success_returns_structured_output_and_passes_schema(tmp_path):
    claude, log = _fake(tmp_path, "ok")
    out = run_claude("지침\n새 기사", SCHEMA, model="sonnet", claude_bin=claude, timeout=30,
                     env={"ANTHROPIC_API_KEY": "key-from-dotenv"})
    assert out == {"items": [{"id": "a1", "decision": "drop"}]}
    seen = json.loads(log.read_text(encoding="utf-8"))
    assert seen["prompt"] == "지침\n새 기사"                                     # 프롬프트는 표준 입력으로
    args = seen["args"]
    assert args[:6] == ["-p", "--tools", "", "--no-session-persistence", "--output-format", "json"]
    assert json.loads(args[args.index("--json-schema") + 1]) == SCHEMA
    assert args[-2:] == ["--model", "sonnet"]
    assert seen["key"] == "key-from-dotenv"                                     # .env 의 키가 하위 프로세스에만 감


@pytest.mark.parametrize("mode, words", [("error", "한도"), ("no_output", "structured_output"),
                                         ("garbage", "JSON"), ("exit", "종료 코드 3")])
def test_failures_raise_llm_error(tmp_path, mode, words):
    claude, _ = _fake(tmp_path, mode)
    with pytest.raises(LLMError, match=words):
        run_claude("p", SCHEMA, claude_bin=claude, timeout=30)


def test_timeout_and_missing_binary(tmp_path):
    claude, _ = _fake(tmp_path, "slow")
    with pytest.raises(LLMError, match="TimeoutExpired"):
        run_claude("p", SCHEMA, claude_bin=claude, timeout=1)
    with pytest.raises(LLMError, match="실행 실패"):
        run_claude("p", SCHEMA, claude_bin=str(tmp_path / "없는 claude"), timeout=5)
