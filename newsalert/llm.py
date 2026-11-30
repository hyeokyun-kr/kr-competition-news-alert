"""LLM 호출: Claude Code 명령줄(`claude -p`)에 지침+기사 목록을 넣고 JSON 스키마에 맞는 답을 받는다.

판단 함수(judge.judge)는 runner(prompt, schema) -> dict 만 알면 되므로, 다른 LLM 을 쓰려면 같은 꼴의 함수를 넘기면 된다.
`claude` 는 로그인한 계정으로 돌거나, .env 의 ANTHROPIC_API_KEY·CLAUDE_CODE_OAUTH_TOKEN 을 넘겨받아 돈다
(app.make_judge 가 이 둘만 claude 하위 프로세스에 넘기고, 값은 찍지 않는다).
"""

from __future__ import annotations

import json
import os
import subprocess


class LLMError(RuntimeError):
    """LLM 실행 실패 또는 답 형식 오류."""


def run_claude(prompt: str, schema: dict, *, model: str | None = None, timeout: int = 900,
               claude_bin: str = "claude", env: dict[str, str] | None = None) -> dict:
    """도구 없이, 세션을 남기지 않고 한 번 묻는다. 답은 structured_output(스키마를 지킨 JSON).

    env 는 이 호출에만 더할 환경변수(ANTHROPIC_API_KEY·CLAUDE_CODE_OAUTH_TOKEN 등)."""
    command = [
        claude_bin, "-p", "--tools", "", "--no-session-persistence", "--output-format", "json",
        "--json-schema", json.dumps(schema, ensure_ascii=False),
    ]
    if model:
        command += ["--model", model]
    try:
        proc = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, **env} if env else None)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LLMError(f"claude 실행 실패: {type(exc).__name__}") from None
    if proc.returncode != 0:
        raise LLMError(f"claude 종료 코드 {proc.returncode}: {proc.stderr.strip()[:200]}")
    try:
        envelope = json.loads(proc.stdout)
    except ValueError:
        raise LLMError("claude 출력이 JSON 이 아닙니다") from None
    if not isinstance(envelope, dict) or envelope.get("is_error") or envelope.get("subtype") != "success":
        result = envelope.get("result") if isinstance(envelope, dict) else envelope
        raise LLMError(f"claude 오류: {str(result)[:200]}")
    output = envelope.get("structured_output")
    if not isinstance(output, dict):
        raise LLMError("structured_output 이 없습니다")
    return output
