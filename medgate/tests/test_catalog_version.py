import shutil
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog import VersionBlockedError, assert_resolved, parse_region, resolve_version_key
from medgate.catalog.importer import import_catalog, import_codes
from medgate.models import CatalogEntry

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
SAMPLE = SEED_DIR / "catalog_sample.csv"
CODES = SEED_DIR / "codes_sample.csv"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'version.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            import_catalog(SAMPLE, s)
            import_codes(CODES, s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_parse_region():
    assert parse_region("江西-南昌") == ("江西", "南昌")
    assert parse_region("江西") == ("江西", "江西")
    assert parse_region(" 江西-南昌 ") == ("江西", "南昌")


def test_resolves_single_catalog_version(session):
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.resolved is True
    assert key.catalog_version == "NRDL-2025"
    assert key.province == "江西"
    assert key.region == "南昌"
    assert key.service_date == date(2026, 3, 14)


def test_boundary_date_switches_catalog_version(session):
    """换版边界日：2025-12-31 走旧版，2026-01-01 走新版（PRD 9.6）。"""
    old = resolve_version_key(session, "江西-南昌", "2025-12-31")
    new = resolve_version_key(session, "江西-南昌", "2026-01-01")
    assert old.catalog_version == "NRDL-2024"
    assert new.catalog_version == "NRDL-2025"
    assert old.resolved and new.resolved


def test_date_outside_all_versions_is_blocked(session):
    key = resolve_version_key(session, "江西-南昌", "2023-06-01")
    assert key.resolved is False
    assert "没有任何生效的医保目录版本" in (key.blocked_reason or "")
    assert key.catalog_version is None


def test_ambiguous_catalog_versions_block(session):
    """换版过渡期出现两个候选版本 → 必须阻断，不得取最新（HB-1）。"""
    session.add(CatalogEntry(
        catalog_version="NRDL-2026",
        effective_from=date(2026, 1, 1),
        effective_to=date(2026, 12, 31),
        generic_name="阿莫西林胶囊",
        dosage_form="胶囊",
        spec="0.25g",
        class_flag="甲",
        restriction_text=None,
        limit_price=Decimal("0.36"),
        price_public=True,
        protocol_period=None,
        source_ref="重叠版本样本",
    ))
    session.flush()
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.resolved is False
    assert "目录版本不唯一" in (key.blocked_reason or "")
    assert set(key.catalog_candidates) == {"NRDL-2025", "NRDL-2026"}


def test_cross_region_same_catalog_but_different_territory(session):
    """跨省样本：目录版本相同，属地不同（版本键的省份维度）。"""
    a = resolve_version_key(session, "江西-南昌", "2026-03-14")
    b = resolve_version_key(session, "广东-广州", "2026-03-14")
    assert a.catalog_version == b.catalog_version == "NRDL-2025"
    assert (a.province, a.region) != (b.province, b.region)


def test_missing_price_version_degrades_without_blocking(session):
    """价格版本缺失只降级（限价判定不可判定），不阻断整件。"""
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.resolved is True
    assert key.price_version is None
    assert any("价格版本缺失" in flag for flag in key.degraded_flags)


def test_grouping_version_not_available_yet(session):
    """DRG/DIP 分组版本尚未接入，必须显式标降级而不是静默当作有。"""
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.grouping_version is None
    assert any("分组版本" in flag for flag in key.degraded_flags)


def test_code_version_is_resolved(session):
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.code_version == "2026-01-01"


def test_assert_resolved_raises_on_blocked(session):
    key = resolve_version_key(session, "江西-南昌", "2023-06-01")
    with pytest.raises(VersionBlockedError) as exc:
        assert_resolved(key)
    assert "没有任何生效" in str(exc.value)


def test_assert_resolved_passes_when_resolved(session):
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert assert_resolved(key) is key


def test_version_triple_format(session):
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    # 三元组里的两个日期是**目录版本自身的有效区间**，不是就诊日期（R2-S6）
    assert key.version_triple == "2026-01-01~2026-12-31@NRDL-2025"


def test_invalid_date_raises(session):
    with pytest.raises(ValueError):
        resolve_version_key(session, "江西-南昌", "不是日期")
