import shutil
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog.importer import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
)
from medgate.coding.importer import import_code_links
from medgate.catalog.version import resolve_version_key
from medgate.cost import (
    PRICE_COMPLIANT,
    PRICE_MISSING_PRICE,
    PRICE_NOT_PUBLIC,
    PRICE_NO_PRICE_VERSION,
    PRICE_OVER_LIMIT,
    PRICE_SPEC_MISMATCH,
    PRICE_UNIT_MISMATCH,
    PRICE_UNIT_UNKNOWN,
    evaluate_price,
)
from medgate.models import CatalogEntry

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'price.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            import_catalog(SEED_DIR / "catalog_sample.csv", s)
            import_codes(SEED_DIR / "codes_sample.csv", s)
            import_aliases(SEED_DIR / "catalog_aliases.csv", s)
            import_code_links(SEED_DIR / "mappings_sample.csv", s)
            import_price_standards(SEED_DIR / "price_sample.csv", s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _entry(session, name, version="NRDL-2025"):
    return session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == name,
        CatalogEntry.catalog_version == version,
    ).one()


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _evaluate(session, name, price, unit="片", spec="0.5g", price_version="2026Q1"):
    entry = _entry(session, name)
    return evaluate_price(
        session,
        entry=entry,
        line_price=price,
        line_unit=unit,
        line_spec=spec,
        version_triple="t",
        price_version=price_version,
        region_codes=("江西", "CN"),
    )


def test_price_equal_to_limit_is_compliant(session):
    """价格恰好等于支付标准 → 合规（边界不误判）。"""
    result = _evaluate(session, "二甲双胍缓释片", 0.42)
    assert result.state == PRICE_COMPLIANT
    assert result.clue is None
    assert result.limit_price == Decimal("0.4200")


def test_price_above_limit_produces_clue(session):
    result = _evaluate(session, "二甲双胍缓释片", 0.50)
    assert result.state == PRICE_OVER_LIMIT
    assert result.clue is not None
    assert result.clue["category"] == "限价不符"
    assert result.clue["rule_code"] == "COST-LIMIT-003"
    assert "0.4200" in result.clue["quote"]


def test_decimal_precision_does_not_misjudge(session):
    """Decimal 精确比较：0.42 与 0.4200000001 不应因浮点误差被放大。"""
    result = _evaluate(session, "二甲双胍缓释片", "0.42000001")
    assert result.state == PRICE_OVER_LIMIT
    assert result.line_price == Decimal("0.42000001")


def test_not_public_price_is_undetermined(session):
    """目录限价不公开 → 受控未判定，不得估算（HB-2）。"""
    result = _evaluate(session, "注射用重组人干扰素", 90.0, unit="支", spec="100万IU")
    assert result.state == PRICE_NOT_PUBLIC
    assert result.clue is None
    assert result.undetermined is True
    assert "限价不可判定" in (result.reason or "")


def test_missing_price_version_is_undetermined(session):
    result = _evaluate(session, "二甲双胍缓释片", 0.50, price_version="2099Q9")
    assert result.state == PRICE_NO_PRICE_VERSION
    assert result.clue is None


def test_unit_mismatch_is_not_over_limit(session):
    """盒价 vs 片价不可比 → 不得判超限。"""
    result = _evaluate(session, "二甲双胍缓释片", 12.0, unit="盒")
    assert result.state == PRICE_UNIT_MISMATCH
    assert result.clue is None
    assert "不可比" in (result.reason or "")


def test_unit_missing_is_undetermined(session):
    result = _evaluate(session, "二甲双胍缓释片", 0.50, unit=None)
    assert result.state == PRICE_UNIT_UNKNOWN
    assert result.clue is None


def test_spec_mismatch_is_undetermined(session):
    result = _evaluate(session, "二甲双胍缓释片", 0.50, spec="0.85g")
    assert result.state == PRICE_SPEC_MISMATCH
    assert result.clue is None


def test_missing_line_price_is_undetermined(session):
    result = _evaluate(session, "二甲双胍缓释片", None)
    assert result.state == PRICE_MISSING_PRICE
    assert result.clue is None
