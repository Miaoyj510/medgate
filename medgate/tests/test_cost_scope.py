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
)
from medgate.coding.importer import import_code_links
from medgate.catalog.version import resolve_version_key
from medgate.cost import (
    SCOPE_MATCHED,
    SCOPE_NOT_MATCHED,
    SCOPE_NOT_RESTRICTED,
    SCOPE_UNKNOWN,
    evaluate_scope,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'scope.db'}")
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


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def test_no_restriction_means_no_clue(session):
    """目录条目没有限定支付范围 → 无条件，不出任何线索。"""
    result = evaluate_scope(session, restriction_text="", diagnoses=[{"name": "2型糖尿病"}],
                            version_triple="t")
    assert result.state == SCOPE_NOT_RESTRICTED
    assert result.clue is None
    assert result.determined is True


def test_matched_elements(session):
    """限定要素命中 → 条件满足，不出线索。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_triple="t",
    )
    assert result.state == SCOPE_MATCHED
    assert result.clue is None
    assert "2型糖尿病" in result.hit


def test_not_matched_produces_scope_clue(session):
    """限定要素已覆盖但无交集 → 支付范围不符线索，且要给出具体未命中要素。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 心力衰竭、房颤患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_triple="t",
    )
    assert result.state == SCOPE_NOT_MATCHED
    assert result.clue is not None
    assert result.clue["category"] == "支付范围不符"
    assert result.clue["rule_code"] == "COST-SCOPE-002"
    assert set(result.clue["detail"]["missed_elements"]) == {"心力衰竭", "房颤"}
    assert result.clue["detail"]["required_elements"]


def test_unregistered_elements_are_unknown_not_mismatch(session):
    """限定要素涉及未登记病种 → 未判定，**不得出"不符"结论**。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 病毒性肝炎患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_triple="t",
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None
    assert result.determined is False
    assert "未判定" in (result.reason or "")


def test_space_insensitive_matching(session):
    """「2 型糖尿病」与「2型糖尿病」应视为同一要素。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_triple="t",
    )
    assert result.state == SCOPE_MATCHED


def test_multiple_required_elements_hit_by_one(session):
    """地高辛的限定要素有两个，命中其一即视为满足（限定是「或」关系）。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 心力衰竭、房颤患者",
        diagnoses=[{"local_code": "DX0003", "name": "心力衰竭"}],
        version_triple="t",
    )
    assert result.state == SCOPE_MATCHED
    assert "心力衰竭" in result.hit


def test_diagnosis_mapping_tags_are_used(session):
    """诊断映射带出的 scope_tags 参与匹配，不只靠诊断名。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 房颤患者",
        diagnoses=[{"local_code": "DX0003"}],
        version_triple="t",
    )
    assert result.state == SCOPE_MATCHED
    assert "房颤" in result.hit
