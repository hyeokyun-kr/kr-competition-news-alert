"""설정 읽기.

- config/alert.yaml : 검색어·운영 시간·발송 방식처럼 비밀이 아닌 설정(저장소에 들어 있음)
- 환경변수 또는 작업 폴더의 .env : 키·비밀번호·보내는 주소·받는 사람(.env.example 참고, 저장소에 넣지 않음)
  같은 이름이 둘 다 있으면 환경변수가 이긴다. 값은 어디에도 찍지 않는다.

작업 폴더(home): --home → 환경변수 NEWSALERT_HOME → 지금 폴더. config/·criteria/·data/·logs/·out/ 이 그 아래에 있다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import yaml

from newsalert.cycle import AlertConfig

DEFAULT_CONFIG = "config/alert.yaml"
DEFAULT_PATHS = {"db": "data/alert.db", "lock": "data/alert.lock", "log": "logs/alert.log",
                 "preview_dir": "out/alert"}
# .env 이름 → alert.yaml 키. 받는 사람은 쉼표(,)나 세미콜론(;)으로 여러 명.
ENV_TEXT = {"ALERT_FROM": "sender", "ALERT_FROM_NAME": "sender_name"}
ENV_LISTS = {"ALERT_TO": "recipients", "ALERT_CC": "cc", "ALERT_BCC": "bcc"}
REQUIRED_KEYS = ("NAVER_CLIENT_ID", "NAVER_CLIENT_SECRET", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD",
                 "ALERT_FROM", "ALERT_TO")
OPTIONAL_KEYS = ("SMTP_PORT", "SMTP_SECURITY", "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD",
                 "ALERT_CC", "ALERT_BCC", "ALERT_FROM_NAME", "NAVER_API", "CLAUDE_BIN")
LLM_ENV_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")   # 있으면 claude 하위 프로세스에만 넘긴다


class ConfigError(RuntimeError):
    """설정 파일·키 문제. 문장에 값은 넣지 않고 이름만 넣는다."""


def find_home(explicit: str | os.PathLike | None = None, environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    chosen = explicit or environ.get("NEWSALERT_HOME") or os.getcwd()
    return Path(chosen).expanduser().resolve()


def _env_value(raw: str) -> str:
    """따옴표로 싼 값은 따옴표 안만, 아니면 ' #' 뒤(줄 끝 주석)를 뗀다."""
    value = raw.strip()
    if value[:1] in {"'", '"'}:
        end = value.find(value[0], 1)
        if end > 0:
            return value[1:end]
    cut = min((i for i in (value.find(" #"), value.find("\t#")) if i >= 0), default=-1)
    return (value[:cut] if cut >= 0 else value).strip()


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE 줄만. '#' 주석·빈 줄은 건너뛰고, 값 양끝의 따옴표 한 쌍은 벗기고, 줄 끝 ' # 주석'은 뗀다."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        values[key] = _env_value(value).strip()
    return values


class Env:
    """환경변수 > .env."""

    def __init__(self, home: Path, environ: Mapping[str, str] | None = None) -> None:
        self._environ = os.environ if environ is None else environ
        self._file = read_env_file(home / ".env")

    def get(self, name: str, default: str | None = None) -> str | None:
        value = (self._environ.get(name) or "").strip() or self._file.get(name, "").strip()
        return value or default

    def require(self, name: str) -> str:
        value = self.get(name)
        if not value:
            raise ConfigError(f"{name} 가 비어 있습니다. 환경변수나 .env 에 넣으세요(.env.example 참고).")
        return value


def split_list(text: str | None) -> list[str]:
    return [part.strip() for part in (text or "").replace(";", ",").split(",") if part.strip()]


def load_yaml(path: Path) -> dict:
    if not path.exists():
        raise ConfigError(f"설정 파일이 없습니다: {path}")
    with path.open(encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} 의 맨 위는 키: 값 모양이어야 합니다.")
    return data


def merge_env(raw: dict, env: Env) -> dict:
    """alert.yaml 값 위에 .env 의 보내는 주소·받는 사람을 덮는다."""
    merged = dict(raw)
    for name, key in ENV_TEXT.items():
        if env.get(name):
            merged[key] = env.get(name)
    for name, key in ENV_LISTS.items():
        if env.get(name):
            merged[key] = split_list(env.get(name))
    return merged


@dataclass
class Settings:
    home: Path
    raw: dict
    alert: AlertConfig
    env: Env
    paths: dict[str, Path] = field(default_factory=dict)

    def resolve(self, relative: str | os.PathLike) -> Path:
        path = Path(relative).expanduser()
        return path if path.is_absolute() else (self.home / path).resolve()

    @property
    def guide_path(self) -> Path:
        return self.resolve((self.raw.get("judge") or {}).get("prompt", "criteria/alert_judge.md"))

    @property
    def outlets(self) -> dict[str, str]:
        source = self.raw.get("outlets_file", "config/outlets.yaml")
        path = self.resolve(source)
        return (load_yaml(path).get("outlets") or {}) if path.exists() else {}


def load(home: Path, config_path: str | os.PathLike | None = None,
         environ: Mapping[str, str] | None = None) -> Settings:
    env = Env(home, environ)
    config_file = Path(config_path) if config_path else home / DEFAULT_CONFIG
    if not config_file.is_absolute():
        config_file = home / config_file
    raw = merge_env(load_yaml(config_file), env)
    try:
        alert = AlertConfig.from_config(raw)
    except (KeyError, ValueError) as exc:
        raise ConfigError(str(exc)) from None
    settings = Settings(home=home, raw=raw, alert=alert, env=env)
    settings.paths = {key: settings.resolve(value)
                      for key, value in {**DEFAULT_PATHS, **(raw.get("paths") or {})}.items()}
    return settings
