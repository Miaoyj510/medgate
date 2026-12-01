"""测试全局夹具。

R6-S5：此前用例**各自记得**改 `DATABASE_URL`，漏改的用例会连到工作区默认库
（`medgate/data/medgate.db`），静默读写开发者本地数据。现在由 autouse 夹具
统一隔离：每个用例一个独立的仓库内临时库，不依赖用例自己记得改。

约定：**不要用 pytest 的 `tmp_path`**（本机 Temp 目录 PermissionError），
用本文件提供的 `tmpfile` 夹具（仓库内 `.testtmp/<uuid>`）。
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from medgate import config, db

TESTS_DIR = Path(__file__).resolve().parent
TMP_ROOT = TESTS_DIR.parent / ".testtmp"


@pytest.fixture(autouse=True)
def _reset_settings():
    """每个用例前后重置配置单例与连接池，避免用例之间互相污染。"""
    config.get_settings.cache_clear()
    db.dispose_engine()
    yield
    config.get_settings.cache_clear()
    db.dispose_engine()


@pytest.fixture(autouse=True)
def _isolated_database(monkeypatch, request):
    """默认库隔离：每个用例一个独立的仓库内临时 SQLite（R6-S5）。

    用例自己覆盖 `DATABASE_URL` 时（例如要跑在指定库上）依然生效——
    monkeypatch 的设置顺序决定最终值。
    """
    tmp_dir = TMP_ROOT / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'case.db'}")
    try:
        yield tmp_dir
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture()
def tmpfile():
    """仓库内临时目录（不用 pytest 的 tmp_path：本机 Temp 不可写）。"""
    d = TMP_ROOT / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)
