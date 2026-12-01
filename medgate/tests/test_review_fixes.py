"""第 2 / 第 3 轮评审阻断项的回归用例（每条阻断项一条，红→绿）。

评审报告：
  reviews/REVIEW-2026-11-30-round2.md（R2-B1~B4）
  reviews/REVIEW-2026-11-30-round3.md（R3-B1~B6）
"""

import shutil
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog.importer import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
)
from medgate.catalog.query import MATCH_CANDIDATE, PURPOSE_LIMIT_PRICE, query_catalog
from medgate.catalog.version import (
    VersionBlockedError,
    assert_resolved,
    resolve_version_key,
)
from medgate.coding.importer import import_code_links
from medgate.coding.review import review_fee_lines
from medgate.cost import PRICE_NO_PRICE_VERSION, evaluate_price
from medgate.models import (
    CatalogAlias,
    CatalogEntry,
    CatalogVersion,
    CodeMapping,
    PriceStandard,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def tmpfile():
    """仓库内临时文件目录（系统临时目录在本机 PermissionError）。"""
    base = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    base.mkdir(parents=True, exist_ok=True)
    try:
        yield base
    finally:
        shutil.rmtree(base, ignore_errors=True)


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fixes.db'}")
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
            import_scope_elements(SEED_DIR / "scope_elements_sample.csv", s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------- R2-B1


def test_r2b1_xlsx_real_date_cells_are_imported(session, tmpfile):
    """Excel 日期格式单元格（datetime）必须能导入，不能整批 error。"""
    from openpyxl import Workbook

    path = tmpfile / "dates.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["通用名", "剂型", "规格", "甲乙类", "支付标准", "限价是否公开",
               "目录版本", "生效日期", "失效日期"])
    ws.append(["测试药品甲", "片剂", "1g", "甲", 1.0, "是", "NRDL-2025",
               date(2026, 1, 1), date(2026, 12, 31)])
    ws.append(["测试药品乙", "片剂", "2g", "甲", 2.0, "是", "NRDL-2025",
               datetime(2026, 1, 1), datetime(2026, 12, 31)])
    wb.save(path)
    wb.close()

    report = import_catalog(path, session)
    assert report.invalid == 0
    assert report.inserted == 2


# ---------------------------------------------------------------- R2-B2


def test_r2b2_expired_price_row_is_not_matched(session):
    """价格行自身的生效区间必须参与筛选：过期价格行不得被当成现行版本。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "阿卡波糖片"
    ).one()
    for row in session.query(PriceStandard).all():
        if row.catalog_entry_id == entry.id:
            row.effective_from = date(2025, 1, 1)
            row.effective_to = date(2025, 12, 31)   # 早已失效
    session.flush()

    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    result = query_catalog(session, name="阿卡波糖片", spec="50mg",
                           purpose=PURPOSE_LIMIT_PRICE, version_key=key)
    assert result.limit_price_state == "no_price_version"
    assert result.limit_price is None


# ---------------------------------------------------------------- R2-B3


def test_r2b3_failed_version_import_blocks_instead_of_falling_back(session, tmpfile):
    """新版本导入失败（条目数为 0）→ 必须阻断，不得把旧版本判成唯一版本放行。"""
    bad = tmpfile / "broken_version.csv"
    bad.write_text(
        "通用名,剂型,规格,甲乙类,医保支付范围,支付标准,限价是否公开,协议期,目录版本,生效日期,失效日期\n"
        ",片剂,1g,甲,,1.00,是,,NRDL-2026,2026-01-01,2026-12-31\n",
        encoding="utf-8",
    )
    report = import_catalog(bad, session)
    assert report.invalid == 1
    registered = session.query(CatalogVersion).filter(
        CatalogVersion.catalog_version == "NRDL-2026"
    ).one()
    assert registered.entry_count == 0          # 版本在册，但一条都没进来

    key = resolve_version_key(session, "江西-南昌", "2026-06-01")
    assert key.resolved is False
    assert "NRDL-2026" in (key.blocked_reason or "")
    with pytest.raises(VersionBlockedError):
        assert_resolved(key)


def test_r2b3_registered_version_window_is_used(session):
    """版本区间以登记表为准。"""
    row = session.query(CatalogVersion).filter(
        CatalogVersion.catalog_version == "NRDL-2025"
    ).one()
    assert row.entry_count > 0
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.catalog_version == "NRDL-2025"
    assert key.catalog_effective_from == date(2026, 1, 1)
    assert key.catalog_effective_to == date(2026, 12, 31)


# ---------------------------------------------------------------- R2-B4


def test_r2b4_expired_code_library_is_not_current(session):
    """编码库全部过期时，不得把过期版本当现行版本（应降级）。"""
    session.query(CodeMapping).delete()
    session.add(CodeMapping(
        code_system="药品分类与代码", code="Z200701", name="阿莫西林胶囊",
        class_flag="甲", effective_from=date(2024, 1, 1),
        effective_to=date(2024, 12, 31), source_ref="过期样本",
    ))
    session.flush()
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    assert key.code_versions == ()
    assert any("编码库版本缺失" in f for f in key.degraded_flags)


# ---------------------------------------------------------------- R3-B1


def test_r3b1_expired_entry_is_not_in_catalog(session):
    """条目级生效区间必须参与查询：已失效条目不得判"在目录内"。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "阿莫西林胶囊",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    entry.effective_to = date(2025, 6, 30)      # 早已失效
    session.flush()
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    result = query_catalog(session, name="阿莫西林胶囊", spec="0.25g", version_key=key)
    assert result.found is False


# ---------------------------------------------------------------- R3-B2


def test_r3b2_no_price_version_never_known(session):
    """没有价格版本时不得判 known（降级出口必须可见）。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    result = evaluate_price(
        session, entry=entry, line_price=0.99, line_unit="片", line_spec="0.5g",
        version_triple="t", price_version=None, region_codes=("江西", "CN"),
        day=date(2026, 3, 14),
    )
    assert result.state == PRICE_NO_PRICE_VERSION
    assert result.clue is None


def test_r3b2_price_rows_follow_territory_priority(session):
    """多条价格标准命中时按属地优先级取（统筹区 > 省 > CN），不得随机取一条。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    session.add(PriceStandard(
        catalog_entry_id=entry.id, price_version="2026Q1", region_code="南昌",
        catalog_version="NRDL-2025", limit_price=Decimal("0.4000"), unit="片",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = evaluate_price(
        session, entry=entry, line_price=0.41, line_unit="片", line_spec="0.5g",
        version_triple="t", price_version="2026Q1",
        region_codes=("南昌", "江西", "CN"), day=date(2026, 3, 14),
    )
    # 统筹区 0.40 优先于省级 0.42：0.41 超的是统筹区标准 → 判超限
    assert result.state == "over_limit"
    assert str(result.limit_price) == "0.4000"


# ---------------------------------------------------------------- R3-B3


def test_r3b3_ambiguous_alias_is_not_silently_picked(session):
    """同一别名映射到多个通用名 → 判候选，不静默取第一条。"""
    existing = session.query(CatalogAlias).filter(
        CatalogAlias.alias_name == "立普妥"
    ).one()
    existing.is_primary = False                 # 取消主用标记
    session.add(CatalogAlias(
        alias_type="商品名", alias_name="立普妥", is_primary=False,
        norm_key="立普妥|片剂|10mg", generic_name="阿托伐他汀钙片（旧包装）",
        dosage_form="片剂", spec="10mg", source_ref="测试",
    ))
    session.flush()
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    result = query_catalog(session, name="立普妥", spec="20mg", version_key=key)
    assert result.match_type == MATCH_CANDIDATE
    assert result.found is False
    assert "归一不唯一" in (result.undetermined_reason or "")


# ---------------------------------------------------------------- R3-B4


def test_r3b4_code_without_system_is_undetermined(session):
    """明细自带编码但没带体系 → 判未判定（别猜）。"""
    lines = [{"line_ref": "L1", "code": "Z200702", "name": "二甲双胍缓释片", "price": 0.42}]
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    result = review_fee_lines(session, lines, key)
    assert result.lines[0].covered is False
    assert result.lines[0].clues[0].category == "信息缺失"
    assert result.mapping_backlog[0]["reason"] == "缺少编码体系"


def test_r3b4_code_in_two_systems_is_ambiguous(session):
    """同一编码在两个体系里都有 → 体系歧义，未判定并进待办池（不猜）。"""
    session.add(CodeMapping(
        code_system="ICD-10", code="Z200702", name="二甲双胍缓释片",
        class_flag="甲", effective_from=date(2026, 1, 1),
        effective_to=date(2026, 12, 31), source_ref="测试",
    ))
    session.flush()
    lines = [{"line_ref": "L1", "code": "Z200702", "name": "二甲双胍缓释片",
              "price": 0.42, "unit": "片"}]
    key = resolve_version_key(session, "江西-南昌", "2026-03-14")
    result = review_fee_lines(session, lines, key)
    assert result.lines[0].covered is False
    assert any("归属不唯一" in (c.undetermined_reason or "") for c in result.lines[0].clues)
    assert any(b["reason"] == "编码体系歧义" for b in result.mapping_backlog)


# ---------------------------------------------------------------- R3-B5


def test_r3b5_unresolved_version_blocks_fee_review(session):
    """版本未解析时，费用核查必须阻断，而不是两种行为。"""
    broken = resolve_version_key(session, "江西-南昌", "2023-06-01")
    assert broken.resolved is False
    with pytest.raises(VersionBlockedError):
        review_fee_lines(session, [{"line_ref": "L1", "name": "某药", "price": 1.0}], broken)


# ---------------------------------------------------------------- R3-B6


def test_r3b6_standard_name_is_stored_and_unknown_columns_warn(session, tmpfile):
    """映射表的「医保名称」要入库；未识别列要告警而不是静默吞掉。"""
    import csv

    from medgate.models import DiagnosisMapping

    header = ["映射类型", "院内编码", "院内名称", "医保编码体系", "医保编码", "医保名称",
              "要素标签", "旧项目编码", "价格版本", "主用映射", "生效日期", "失效日期",
              "来源", "错的列"]
    rows = [
        ["诊断", "DX0009", "院内诊断名", "ICD-10", "E11.901", "2型糖尿病不伴有并发症",
         "2型糖尿病", "", "", "是", "2026-01-01", "2026-12-31", "测试", "x"],
        ["药品", "XY9001", "院内药名", "药品分类与代码", "Z999998", "某标准名",
         "", "", "", "是", "2026-01-01", "2026-12-31", "测试", "y"],
    ]
    path = tmpfile / "mapping.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)

    report = import_code_links(path, session)
    assert report.inserted == 2
    assert report.invalid == 0
    row = session.query(DiagnosisMapping).filter(
        DiagnosisMapping.local_code == "DX0009"
    ).one()
    assert row.icd_name == "2型糖尿病不伴有并发症"     # 医保标准名，不是院内名
    assert any(i.field == "unknown_columns" for i in report.issues)

