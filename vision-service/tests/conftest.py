from __future__ import annotations

import os
import sys
from pathlib import Path

# app.main 在模块导入时构造默认 app；测试进程不依赖本地 .env。
os.environ.setdefault("ENV", "test")
os.environ.setdefault("VISION_ALLOW_NO_AUTH", "true")

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fakes import make_client, make_settings  # noqa: E402


@pytest.fixture
def client(tmp_path):
    with make_client(make_settings(tmp_path)) as test_client:
        yield test_client
