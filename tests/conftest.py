"""설치하지 않아도 저장소 맨 위의 newsalert 패키지를 import 하게 한다. 시험은 네트워크·LLM·메일 서버에 접속하지 않는다."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
