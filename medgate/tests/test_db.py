import pytest
from sqlalchemy import text

from medgate import config, db


def test_connection_check_passes_on_sqlite():
    ok, detail = db.check_connection()
    assert ok is True, detail


def test_session_scope_can_query():
    with db.session_scope() as session:
        assert session.execute(text("SELECT 1")).scalar() == 1


def test_engine_is_reused():
    assert db.get_engine() is db.get_engine()


def test_session_scope_rolls_back_on_error():
    """异常时必须回滚，不得留下半截写入（评审 S9）。"""
    import uuid

    table = f"_rollback_probe_{uuid.uuid4().hex[:8]}"
    try:
        with db.session_scope() as session:
            session.execute(text(f"CREATE TABLE {table} (x INTEGER)"))
            session.execute(text(f"INSERT INTO {table} VALUES (1)"))
        with pytest.raises(RuntimeError):
            with db.session_scope() as session:
                session.execute(text(f"INSERT INTO {table} VALUES (2)"))
                raise RuntimeError("故意失败")
        with db.session_scope() as session:
            count = session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()
        assert count == 1
    finally:
        with db.session_scope() as session:
            session.execute(text(f"DROP TABLE IF EXISTS {table}"))


def test_check_connection_error_does_not_leak_credentials(monkeypatch):
    """连接串写错时异常里常带口令，返回值不能把它带出去（评审 S1）。"""
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg:medgate:supersecretpw@db:5432/medgate"
    )
    config.get_settings.cache_clear()
    db.dispose_engine()
    ok, detail = db.check_connection()
    assert ok is False
    assert "supersecretpw" not in detail
    assert "DATABASE_URL" not in detail


def test_ensure_sqlite_dir_handles_driver_prefix(tmp_path=None):
    """sqlite+pysqlite:/// 前缀不应在 cwd 下建出垃圾目录（评审 S7）。"""
    import os
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / ".testtmp"
    base.mkdir(parents=True, exist_ok=True)
    cwd = os.getcwd()
    os.chdir(base)
    try:
        db.ensure_sqlite_dir("sqlite+pysqlite:///./nested_dir/x.db")
        assert (base / "nested_dir").exists()
        assert not (base / "sqlite+pysqlite:").exists()
    finally:
        os.chdir(cwd)


def test_engine_creates_missing_sqlite_directory(monkeypatch):
    """全新检出时 data/ 目录不存在，引擎应自动创建（CI 场景）。"""
    import shutil
    import uuid
    from pathlib import Path

    from medgate import config

    base = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    missing = base / "fresh-checkout" / "nested"
    try:
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{missing / 'medgate.db'}")
        config.get_settings.cache_clear()
        db.dispose_engine()

        ok, detail = db.check_connection()
        assert ok is True, detail
        assert missing.exists()
    finally:
        db.dispose_engine()
        shutil.rmtree(base, ignore_errors=True)
