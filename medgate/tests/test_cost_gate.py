import json
import shutil
import uuid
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
from medgate.catalog.version import resolve_version_key
from medgate.coding.importer import import_code_links
from medgate.cost import run_cost_gate

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "fee_case_sample.json"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'gate.db'}")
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


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _run(session, case):
    key = resolve_version_key(session, case["region"], case["service_date"])
    return run_cost_gate(session, case["lines"], key, diagnoses=case.get("diagnoses"))


def test_gate_combines_three_checks(session):
    """编码 + 支付范围 + 限价 三块合起来跑，覆盖率与线索都要对得上。"""
    case = _case()
    result = _run(session, case)

    # L4 是医疗服务项目：目录/限价不适用，但编码与价格项目对齐要核（FR-COST-08）
    assert result.coverage["total_lines"] == 4
    assert result.coverage["covered_lines"] == 4
    assert result.coverage["undetermined_lines"] == 0
    assert result.coverage["clean_lines"] == 3
    assert result.coverage["clued_lines"] == 1

    categories = [c["category"] for c in result.clues]
    assert categories == ["支付范围不符"]        # 地高辛片：限定要素未命中
    clue = result.clues[0]
    assert clue["rule_code"] == "COST-SCOPE-002"
    assert "心力衰竭" in clue["detail"]["missed_names"]
    assert "E-HF-HF" in clue["detail"]["missed_elements"]
    assert clue["version_triple"].endswith("@NRDL-2025")


def test_over_limit_is_a_clue_but_still_covered(session):
    """超限是"已判定"：算覆盖，但出线索——覆盖不等于没问题。"""
    case = _case()
    case["lines"][0]["price"] = 5.00
    result = _run(session, case)
    categories = [c["category"] for c in result.clues]
    assert "限价不符" in categories
    assert result.coverage["covered_lines"] == 4


def test_unknown_scope_blocks_coverage_without_clue(session):
    """限定要素未登记 → 未判定：算未覆盖，且**不出**"支付范围不符"。"""
    case = _case()
    # 病例侧没有诊断要素 → 支付范围未判定（没有数据 ≠ 不符合，R4-B2）
    case["diagnoses"] = []
    case["lines"] = [{
        "line_ref": "L1", "local_code": "XY0005", "name": "注射用重组人干扰素",
        "spec": "100万IU", "price": 90.0, "unit": "支",
    }]
    result = _run(session, case)
    assert result.coverage["covered_lines"] == 0
    assert result.coverage["reasons"]
    assert "支付范围不符" not in [c["category"] for c in result.clues]
    line = result.lines[0]
    assert line["scope_state"] == "unknown"
    assert line["price_state"] == "not_public"


def test_unit_mismatch_leaves_line_uncovered(session):
    """计价单位不可比 → 限价未判定 → 该条未覆盖，且不判超限。"""
    case = _case()
    case["lines"] = [{
        "line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
        "spec": "0.5g", "price": 12.0, "unit": "盒",
    }]
    result = _run(session, case)
    assert result.coverage["covered_lines"] == 0
    assert result.lines[0]["price_state"] == "unit_mismatch"
    assert "限价不符" not in [c["category"] for c in result.clues]
