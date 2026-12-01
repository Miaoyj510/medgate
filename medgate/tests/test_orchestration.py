"""增量 1.10：双闸门编排 —— 并行、汇合、硬阻断与跨闸门冲突检测。"""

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
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from medgate.orchestration import (
    CONFLICT_DATA,
    CONFLICT_SEMANTIC,
    CONFLICT_VERSION,
    STATUS_BLOCKED,
    STATUS_NEEDS_HUMAN,
    run_case,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'orch.db'}")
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
            import_drug_labels(SEED_DIR / "drug_labels_sample.csv", s)
            import_ddi_libraries(SEED_DIR / "ddi_libraries_sample.csv", s)
            import_ddi_rules(SEED_DIR / "ddi_rules_sample.csv", s)
            import_ddi_scope(SEED_DIR / "ddi_scope_sample.csv", s)
            # 提交后再 yield：编排层会用**自己的**会话并行跑两闸门，
            # 未提交的数据在另一个连接上看不到。
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def test_case_runs_both_gates_and_merges_clues(session):
    """编排跑通：两闸门都有结果，线索合并且带主体键。"""
    result = run_case(_case())
    assert result.status == STATUS_NEEDS_HUMAN
    assert result.cost["coverage"]["total_lines"] == 3
    assert result.drug["coverage"]["total_prescriptions"] == 2
    assert result.clues
    for clue in result.clues:
        assert clue["subject_type"] in {"fee_line", "prescription", "drug_pair"}
        assert clue["subject_ref"]
        assert clue["group"] in {"violation", "advisory", "candidate"}


def test_unresolvable_version_is_hard_blocked(session):
    """HB-1：版本不可唯一解析 → 不进入判定。"""
    case = _case()
    case["service_date"] = "2023-06-01"
    result = run_case(case)
    assert result.status == STATUS_BLOCKED
    assert result.hard_blocks[0]["code"] == "HB-1"
    assert result.clues == ()
    assert result.cost == {} and result.drug == {}


def test_declared_version_conflict_blocks_and_marks_conflict(session):
    """PRD 8.10 冲突类型 3：版本声明冲突 → 标记并硬阻断。"""
    case = _case()
    case["declared_catalog_version"] = "NRDL-2024"
    result = run_case(case)
    assert result.status == STATUS_BLOCKED
    assert any(c["type"] == CONFLICT_VERSION for c in result.conflicts)
    assert result.hard_blocks


def test_semantic_conflict_is_marked_not_resolved(session):
    """PRD 8.10 冲突类型 1：目录不支付 + 说明书无禁忌 → 标记需人工判断。"""
    result = run_case(_case())
    semantic = [c for c in result.conflicts if c["type"] == CONFLICT_SEMANTIC]
    assert semantic
    conflict = semantic[0]
    assert conflict["cost_ref"] and conflict["drug_ref"]
    assert "不自动消解" in conflict["detail"]


def test_data_conflict_is_detected(session):
    """PRD 8.10 冲突类型 2：处方与费用明细的规格不一致 → 要求补件。"""
    case = _case()
    case["prescriptions"][0]["spec"] = "0.25g"      # 费用明细是 0.5g
    result = run_case(case)
    data = [c for c in result.conflicts if c["type"] == CONFLICT_DATA]
    assert data
    assert "补件" in data[0]["detail"]


def test_conflicts_are_counted_separately_from_clues(session):
    """冲突独立于普通线索计数（PRD 8.10 冲突处置）。"""
    result = run_case(_case())
    assert result.coverage["conflict_count"] == len(result.conflicts)
    assert result.coverage["conflict_count"] > 0


def test_parallel_and_sequential_give_same_verdict(session):
    """并行与串行必须给出同样的结论（并行不能改变判定结果）。"""
    case = _case()
    parallel = run_case(case, parallel=True)
    sequential = run_case(case, parallel=False)
    assert parallel.status == sequential.status
    assert len(parallel.clues) == len(sequential.clues)
    assert sorted(c["subject_ref"] for c in parallel.clues) == \
           sorted(c["subject_ref"] for c in sequential.clues)
    assert len(parallel.conflicts) == len(sequential.conflicts)
