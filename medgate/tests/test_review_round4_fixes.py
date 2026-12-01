"""第 4 轮评审阻断项的回归用例（R4-B1~B8 与 R4-Q1/Q4）。

评审报告：reviews/REVIEW-2026-12-01-round4.md
"""

import csv
import shutil
import uuid
from datetime import date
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
from medgate.catalog.query import PURPOSE_LIMIT_PRICE, query_catalog
from medgate.catalog.version import resolve_version_key
from medgate.coding.importer import import_code_links
from medgate.cost import run_cost_gate
from medgate.cost.price import evaluate_price
from medgate.models import CatalogEntry, PriceStandard

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
PRICE_HEADER = ["通用名", "剂型", "规格", "目录版本", "价格版本", "地区", "支付标准",
                "计价单位", "生效日期", "失效日期", "来源"]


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
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r4.db'}")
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


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _write_price_csv(path: Path, rows: list[list[str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PRICE_HEADER)
        writer.writerows(rows)
    return path


# ---------------------------------------------------------------- R4-B1


def test_r4b1_price_lookup_is_consistent_across_two_paths(session):
    """目录查询与限价判定必须给出同一个限价（属地优先级只有一份实现）。"""
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    session.add(PriceStandard(
        catalog_entry_id=entry.id, price_version="2026Q1", region_code="南昌",
        catalog_version="NRDL-2025", limit_price=Decimal("0.3000"), unit="片",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()

    key = _key(session)
    by_query = query_catalog(session, name="二甲双胍缓释片", spec="0.5g",
                             purpose=PURPOSE_LIMIT_PRICE, version_key=key)
    by_price = evaluate_price(
        session, entry=entry, line_price=0.35, line_unit="片", line_spec="0.5g",
        version_triple=key.version_triple, price_version=key.price_version,
        region_codes=("南昌", "江西", "CN"), day=key.service_date,
        catalog_version=key.catalog_version,
    )
    assert by_query.limit_price == "0.3000"
    assert str(by_price.limit_price) == "0.3000"
    assert by_price.state == "over_limit"      # 0.35 > 统筹区 0.30 → 超限


# ---------------------------------------------------------------- R4-B2


def test_r4b2_missing_diagnosis_gives_no_scope_clue(session):
    """病例没有诊断要素 → 支付范围未判定，不出"不符"线索，且不计覆盖。"""
    lines = [{"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
              "spec": "0.5g", "price": 0.42, "unit": "片"}]
    result = run_cost_gate(session, lines, _key(session), diagnoses=[])
    assert result.coverage["covered_lines"] == 0
    assert "支付范围不符" not in [c["category"] for c in result.clues]
    assert result.lines[0]["scope_state"] == "unknown"


# ---------------------------------------------------------------- R4-B5


def test_r4b5_price_file_without_catalog_version_is_error(session, tmpfile):
    """价格文件缺「目录版本」列 → error，不得用 desc() 兜底猜版本。"""
    path = tmpfile / "no_version.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([h for h in PRICE_HEADER if h != "目录版本"])
        writer.writerow(["阿莫西林胶囊", "胶囊", "0.25g", "2026Q1", "江西", "0.35",
                        "粒", "2026-01-01", "2026-12-31", "测试"])
    report = import_price_standards(path, session)
    assert report.invalid == 1
    assert any(i.field == "目录版本" for i in report.issues)


def test_r4b5_price_row_with_unknown_catalog_version_is_error(session, tmpfile):
    """价格行的目录版本不存在 → error，不静默取别的版本。"""
    path = tmpfile / "unknown_version.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PRICE_HEADER)
        writer.writerow(["阿莫西林胶囊", "胶囊", "0.25g", "NRDL-2099", "2026Q1", "江西",
                         "0.35", "粒", "2026-01-01", "2026-12-31", "测试"])
    report = import_price_standards(path, session)
    assert report.invalid == 1
    assert any(i.field == "catalog_entry" for i in report.issues)


# ---------------------------------------------------------------- R4-B6


def test_r4b6_duplicate_price_key_in_file_is_error(session, tmpfile):
    """同一文件内同键重复 → error，保留首条并指出行号。"""
    path = tmpfile / "dup_price.csv"
    row = ["阿莫西林胶囊", "胶囊", "0.25g", "NRDL-2025", "2026Q9", "江西", "0.35",
           "粒", "2026-01-01", "2026-12-31", "测试"]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PRICE_HEADER)
        writer.writerow(row)
        writer.writerow(row)
    report = import_price_standards(path, session)
    assert report.inserted == 1
    assert report.invalid == 1
    assert any(i.field == "duplicate" for i in report.issues)


def test_r4b6_price_change_across_files_warns(session, tmpfile):
    """跨文件改价 → warning，写明旧值→新值。"""
    path = tmpfile / "changed.csv"
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(PRICE_HEADER)
        writer.writerow(["阿莫西林胶囊", "胶囊", "0.25g", "NRDL-2025", "2026Q1", "江西",
                         "0.99", "粒", "2026-01-01", "2026-06-30", "测试"])
    report = import_price_standards(path, session)
    assert report.updated == 1
    assert any(i.field == "price_changed" for i in report.issues)


# ---------------------------------------------------------------- R4-B7


def test_r4b7_catalog_mismatch_produces_clue(session):
    """目录未精确命中 → 出「目录不符」线索（不能只进覆盖率计数）。"""
    lines = [{"line_ref": "L1", "local_code": "XY9999", "name": "目录里没有的药",
              "spec": "1g", "price": 3.0, "unit": "片"}]
    result = run_cost_gate(session, lines, _key(session), diagnoses=[])
    categories = [c["category"] for c in result.clues]
    assert "目录不符" in categories
    assert result.coverage["covered_lines"] == 0
    assert result.lines[0]["undetermined_reasons"]


# ---------------------------------------------------------------- R4-B8


def test_r4b8_cli_review_fee_requires_region_and_date(tmpfile):
    """CLI 不给业务件补默认参保地与服务日期。"""
    from medgate.cli import main

    case = tmpfile / "case.json"
    case.write_text('{"lines": []}', encoding="utf-8")
    assert main(["review-fee", "--file", str(case)]) == 1


# ---------------------------------------------------------------- R4-Q1 / Q4


def test_r4q1_coverage_separates_clean_and_clued(session):
    """覆盖率三栏：已核完但有线索 ≠ 已核完且无线索。"""
    lines = [
        {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
         "spec": "0.5g", "price": 0.42, "unit": "片"},
        {"line_ref": "L2", "local_code": "XY0003", "name": "地高辛片",
         "spec": "0.25mg", "price": 0.28, "unit": "片"},
    ]
    result = run_cost_gate(session, lines, _key(session),
                           diagnoses=[{"local_code": "DX0001"}])
    cov = result.coverage
    assert cov["covered_lines"] == 2
    assert cov["clued_lines"] == 1      # 地高辛：限定要素未命中
    assert cov["clean_lines"] == 1      # 二甲双胍：限定要素命中


def test_r4q4_unit_mismatch_goes_to_governance_backlog(session):
    """单位不可比是数据治理问题，要单列待办，不能只体现在覆盖率计数里。"""
    lines = [{"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
              "spec": "0.5g", "price": 12.0, "unit": "盒"}]
    result = run_cost_gate(session, lines, _key(session),
                           diagnoses=[{"local_code": "DX0001"}])
    assert result.governance_backlog
    assert result.governance_backlog[0]["reason"] == "计价单位或规格不可比"
    assert result.coverage["covered_lines"] == 0
