import shutil
import uuid
from pathlib import Path

import pytest

from medgate import config, db
from medgate.coding import (
    CATEGORY_CODE_INVALID,
    CATEGORY_INFO_MISSING,
    import_code_links,
    review_fee_lines,
)
from medgate.catalog.importer import import_aliases, import_catalog, import_codes
from medgate.catalog.version import resolve_version_key
from medgate.models import CodeMapping

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
SAMPLE = SEED_DIR / "catalog_sample.csv"
CODES = SEED_DIR / "codes_sample.csv"
ALIASES = SEED_DIR / "catalog_aliases.csv"
MAPPINGS = SEED_DIR / "mappings_sample.csv"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'coding.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            import_catalog(SAMPLE, s)
            import_codes(CODES, s)
            import_aliases(ALIASES, s)
            import_code_links(MAPPINGS, s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session, day="2026-03-14"):
    return resolve_version_key(session, "江西-南昌", day)


def test_mapped_and_valid_line_is_covered(session):
    lines = [{"line_ref": "L1", "local_code": "XY0001", "name": "阿莫西林胶囊", "price": 0.35}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is True
    assert line.mapped_code == "Z200701"
    assert line.clues == ()
    assert result.coverage["covered_lines"] == 1
    assert result.coverage["undetermined_lines"] == 0


def test_code_not_in_library_is_invalid(session):
    lines = [{"line_ref": "L1", "code": "Z999999", "code_system": "药品分类与代码",
              "name": "某药", "price": 1.0}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is False
    assert line.clues and line.clues[0].category == CATEGORY_CODE_INVALID
    assert "编码库" in line.clues[0].quote
    assert result.mapping_backlog and result.mapping_backlog[0]["reason"] == "医保编码不在生效期内"


def test_local_code_without_mapping_goes_to_backlog(session):
    lines = [{"line_ref": "L1", "local_code": "XY9999", "name": "院内新药", "price": 3.0}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is False
    assert line.clues[0].category == CATEGORY_CODE_INVALID
    assert "映射" in (line.clues[0].undetermined_reason or "")
    assert result.mapping_backlog[0]["reason"] == "映射缺失"
    assert result.coverage["undetermined_lines"] == 1


def test_multiple_mappings_without_primary_is_undetermined(session):
    """同一院内码映射到多个医保码且无主用标记 → 不自动择一（FR-CAT-06 精神）。"""
    lines = [{"line_ref": "L1", "local_code": "XY0007", "name": "复方甘草酸苷注射液", "price": 18.5}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is False
    assert line.mapped_code is None
    assert "未唯一确定" in (line.clues[0].undetermined_reason or "")
    assert result.mapping_backlog[0]["reason"] == "映射不唯一"


def test_missing_code_is_info_missing(session):
    lines = [{"line_ref": "L1", "name": "某无码项目", "price": 5.0}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.clues[0].category == CATEGORY_INFO_MISSING
    assert line.covered is False
    assert result.mapping_backlog[0]["reason"] == "要素缺失"


def test_class_flag_mismatch_is_invalid(session):
    """编码库甲乙类与目录条目不一致 → 编码不符（需人工确认）。"""
    row = session.query(CodeMapping).filter(
        CodeMapping.code == "Z200702"
    ).one()
    row.class_flag = "乙"
    session.flush()
    lines = [{"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片", "price": 0.42}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is False
    assert "甲乙类不一致" in line.clues[0].quote


def test_coverage_reasons_are_reported(session):
    lines = [
        {"line_ref": "L1", "local_code": "XY0001", "name": "阿莫西林胶囊", "price": 0.35},
        {"line_ref": "L2", "local_code": "XY9999", "name": "院内新药", "price": 3.0},
        {"line_ref": "L3", "name": "无码项目", "price": 5.0},
    ]
    result = review_fee_lines(session, lines, _key(session))
    assert result.coverage["total_lines"] == 3
    assert result.coverage["covered_lines"] == 1
    assert result.coverage["undetermined_lines"] == 2
    assert sum(result.coverage["reasons"].values()) == 2
    assert len(result.mapping_backlog) == 2


def test_mapping_import_rejects_unknown_type(session):
    tmp = Path(session.get_bind().url.database).parent
    path = tmp / "bad_mapping.csv"
    path.write_text(
        "映射类型,院内编码,院内名称,医保编码体系,医保编码,医保名称,要素标签,旧项目编码,价格版本,主用映射,生效日期,失效日期,来源\n"
        "未知,XX1,东西,,,,,,,,,2026-01-01,2026-12-31,x\n",
        encoding="utf-8",
    )
    report = import_code_links(path, session)
    assert report.invalid == 1
    assert "映射类型" in {i.field for i in report.issues}


def test_mapping_import_is_idempotent(session):
    """重复导入映射表应更新而非重复插入（与目录导入同一纪律）。"""
    report = import_code_links(MAPPINGS, session)
    assert report.inserted == 0
    assert report.updated == 13          # 含新增的 ICD-9-CM3 诊断映射
    assert report.total_rows == 13


def test_code_name_mismatch_is_invalid(session):
    """编码与明细名称对不上 → 编码不符（不能只看编码在不在库）。"""
    lines = [{"line_ref": "L1", "code": "Z200701", "code_system": "药品分类与代码",
              "name": "二甲双胍缓释片", "price": 0.42}]
    result = review_fee_lines(session, lines, _key(session))
    line = result.lines[0]
    assert line.covered is False
    assert any("编码与名称不一致" in c.quote for c in line.clues)
