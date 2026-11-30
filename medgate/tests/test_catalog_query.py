import shutil
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog import (
    MATCH_CANDIDATE,
    MATCH_EXACT,
    MATCH_NOT_FOUND,
    PURPOSE_EXISTENCE,
    PURPOSE_LIMIT_PRICE,
    PURPOSE_REIMBURSEMENT_SCOPE,
    query_catalog,
)
from medgate.catalog.importer import import_aliases, import_catalog, import_codes
from medgate.catalog.version import resolve_version_key
from medgate.models import CatalogEntry, PriceStandard

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
SAMPLE = SEED_DIR / "catalog_sample.csv"
CODES = SEED_DIR / "codes_sample.csv"
ALIASES = SEED_DIR / "catalog_aliases.csv"
CSV_HEADER = "通用名,剂型,规格,甲乙类,医保支付范围,支付标准,限价是否公开,协议期,目录版本,生效日期,失效日期\n"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'query.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            import_catalog(SAMPLE, s)
            import_codes(CODES, s)
            import_aliases(ALIASES, s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session, region="江西-南昌", day="2026-03-14"):
    return resolve_version_key(session, region, day)


def test_exact_match_by_name_and_spec(session):
    key = _key(session)
    result = query_catalog(session, name="二甲双胍缓释片", spec="0.5g",
                           purpose=PURPOSE_EXISTENCE, version_key=key)
    assert result.match_type == MATCH_EXACT
    assert result.found is True
    assert result.entries[0].entry.class_flag == "甲"


def test_missing_spec_returns_candidates_not_single_pick(session):
    """规格对不上时返回候选集，**不得自动择一**（FR-CAT-06）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = tmp / "two_specs.csv"
    path.write_text(
        CSV_HEADER
        + "阿莫西林胶囊,胶囊,0.25g,甲,,0.35,是,,NRDL-2025,2026-01-01,2026-12-31\n"
        + "阿莫西林胶囊,胶囊,0.5g,甲,,0.60,是,,NRDL-2025,2026-01-01,2026-12-31\n",
        encoding="utf-8",
    )
    import_catalog(path, session)
    result = query_catalog(session, name="阿莫西林胶囊", spec="0.9g",
                           purpose=PURPOSE_EXISTENCE, version_key=_key(session))
    assert result.match_type == MATCH_CANDIDATE
    assert result.found is False
    assert len(result.candidates) == 2
    assert result.undetermined_reason and "候选集" in result.undetermined_reason


def test_unknown_generic_name_is_not_found(session):
    result = query_catalog(session, name="不存在的药品甲", purpose=PURPOSE_EXISTENCE,
                           version_key=_key(session))
    assert result.match_type == MATCH_NOT_FOUND
    assert result.entries == ()
    assert "不存在通用名" in (result.undetermined_reason or "")


def test_alias_name_resolves_to_catalog_entry(session):
    """商品名/院内名归一后应精确命中（FR-CAT-06 的另一半）。"""
    result = query_catalog(session, name="立普妥", spec="20mg",
                           purpose=PURPOSE_EXISTENCE, version_key=_key(session))
    assert result.found is True
    assert result.query_name == "阿托伐他汀钙片"
    assert result.entries[0].via_alias == "立普妥"


def test_unknown_alias_is_not_found(session):
    result = query_catalog(session, name="某个没登记的名字", purpose=PURPOSE_EXISTENCE,
                           version_key=_key(session))
    assert result.match_type == MATCH_NOT_FOUND


def test_version_isolation_no_cross_version_leak(session):
    """只查版本键解析出的那一个目录版本，跨版本不混用（NFR-03）。"""
    old_key = _key(session, day="2025-12-31")      # NRDL-2024
    new_key = _key(session, day="2026-03-14")      # NRDL-2025
    # 2026 新增品种在旧版本查不到
    assert query_catalog(session, name="注射用重组人干扰素", purpose=PURPOSE_EXISTENCE,
                         version_key=old_key).match_type == MATCH_NOT_FOUND
    # 2026 调出品在旧版本才存在
    assert query_catalog(session, name="枯草杆菌二联活菌胶囊", purpose=PURPOSE_EXISTENCE,
                         version_key=old_key).found is True
    assert query_catalog(session, name="枯草杆菌二联活菌胶囊", purpose=PURPOSE_EXISTENCE,
                         version_key=new_key).match_type == MATCH_NOT_FOUND


def test_purpose_reimbursement_scope_returns_restriction(session):
    result = query_catalog(session, name="二甲双胍缓释片", spec="0.5g",
                           purpose=PURPOSE_REIMBURSEMENT_SCOPE, version_key=_key(session))
    assert result.restriction_text == "限用于 2 型糖尿病患者"


def test_purpose_limit_price_uses_price_standard(session):
    """限价以 price_standard 为准（Q1 裁决），不读目录条目的暂存字段。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    session.add(PriceStandard(
        catalog_entry_id=entry.id, price_version="2026Q1", region_code="江西",
        limit_price=Decimal("0.4200"),
    ))
    session.flush()
    key = _key(session)
    key = key.__class__(**{**key.__dict__, "price_version": "2026Q1"})
    result = query_catalog(session, name="二甲双胍缓释片", spec="0.5g",
                           purpose=PURPOSE_LIMIT_PRICE, version_key=key)
    assert result.limit_price_state == "known"
    assert result.limit_price == "0.4200"


def test_limit_price_not_public_is_undetermined_not_estimated(session):
    """限价不公开 → 限价不可判定，**不得估算**（FR-COST-03 / HB-2）。"""
    result = query_catalog(session, name="注射用重组人干扰素", spec="100万IU",
                           purpose=PURPOSE_LIMIT_PRICE, version_key=_key(session))
    assert result.limit_price_state == "not_public"
    assert result.limit_price is None
    assert "限价不可判定" in (result.undetermined_reason or "")


def test_missing_price_version_degrades_without_blocking(session):
    """没有价格版本 → 降级为不可判定，但查询本身仍然返回命中（不阻断整件）。"""
    result = query_catalog(session, name="二甲双胍缓释片", spec="0.5g",
                           purpose=PURPOSE_LIMIT_PRICE, version_key=_key(session))
    assert result.found is True
    assert result.limit_price_state == "no_price_version"
    assert result.limit_price is None


def test_unknown_purpose_is_rejected(session):
    with pytest.raises(ValueError):
        query_catalog(session, name="二甲双胍缓释片", purpose="随便写",
                       version_key=_key(session))


def test_query_has_no_vector_similarity(session):
    """目录层是确定性查询，不得出现相似度/向量检索（FR-CAT-02）。"""
    result = query_catalog(session, name="阿莫西林胶囊", purpose=PURPOSE_EXISTENCE,
                           version_key=_key(session))
    payload = result.to_dict()
    assert not any("similarity" in key or "score" in key for key in payload)
    source = Path(__file__).resolve().parent.parent / "src" / "medgate" / "catalog" / "query.py"
    text = source.read_text(encoding="utf-8")
    assert "vector" not in text.lower()
    assert "embedding" not in text.lower()


def test_unique_generic_name_without_spec_is_exact(session):
    """未提供规格，但该通用名在当前目录版本下唯一 → 依据唯一性命中，不靠猜。"""
    result = query_catalog(session, name="枯草杆菌二联活菌胶囊", purpose=PURPOSE_EXISTENCE,
                           version_key=_key(session, day="2025-12-31"))
    assert result.found is True
    assert result.entries[0].matched_on == "通用名（该版本下唯一）"


def test_ambiguous_generic_name_without_spec_returns_candidates(session):
    """未提供规格且同名多条 → 候选集交人工确认（不得自动择一）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = tmp / "two_specs2.csv"
    path.write_text(
        CSV_HEADER
        + "阿莫西林克拉维酸钾片,片剂,875mg,乙,,12.60,是,,NRDL-2025,2026-01-01,2026-12-31\n"
        + "阿莫西林克拉维酸钾片,片剂,500mg,乙,,8.90,是,,NRDL-2025,2026-01-01,2026-12-31\n",
        encoding="utf-8",
    )
    import_catalog(path, session)
    result = query_catalog(session, name="阿莫西林克拉维酸钾片", purpose=PURPOSE_EXISTENCE,
                           version_key=_key(session))
    assert result.match_type == MATCH_CANDIDATE
    assert result.found is False
    assert len(result.candidates) == 2


def test_unresolved_version_key_is_rejected(session):
    """版本未唯一解析时必须抛 HB-1，不得静默当成"目录里没有"（HB-1 精神）。"""
    from medgate.catalog import VersionBlockedError

    broken = _key(session, day="2023-06-01")
    assert broken.resolved is False
    with pytest.raises(VersionBlockedError):
        query_catalog(session, name="阿莫西林胶囊", purpose=PURPOSE_EXISTENCE, version_key=broken)
