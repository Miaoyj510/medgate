import shutil
import uuid
from datetime import date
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
from medgate.cost import (
    SCOPE_MATCHED,
    SCOPE_NOT_MATCHED,
    SCOPE_NOT_RESTRICTED,
    SCOPE_UNKNOWN,
    evaluate_scope,
)
from medgate.models import DiagnosisMapping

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
            import_scope_elements(SEED_DIR / "scope_elements_sample.csv", s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def test_no_restriction_means_no_clue(session):
    result = evaluate_scope(session, restriction_text="", diagnoses=[{"name": "2型糖尿病"}],
                            version_key=_key(session))
    assert result.state == SCOPE_NOT_RESTRICTED
    assert result.clue is None
    assert result.determined is True


def test_matched_elements(session):
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_MATCHED
    assert result.clue is None


def test_not_matched_produces_scope_clue(session):
    result = evaluate_scope(
        session,
        restriction_text="限用于 心力衰竭、房颤患者",
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_NOT_MATCHED
    assert result.clue is not None
    assert result.clue["category"] == "支付范围不符"
    assert result.clue["rule_code"] == "COST-SCOPE-002"
    assert set(result.clue["detail"]["missed_elements"]) == {"E-HF-HF", "E-AF-AF"}


def test_unregistered_clause_elements_are_unknown(session):
    """条款要素未登记 → 未判定，不出结论。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 某种未登记罕见病 X 患者",
        diagnoses=[{"local_code": "DX0001"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None


def test_missing_case_elements_are_unknown_not_mismatch(session):
    """病例侧没有数据 ≠ 病例不符合（R4-B2）。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None
    assert result.determined is False


def test_unresolvable_case_diagnosis_is_unknown(session):
    """病例诊断解析不到已登记要素 → 未判定，不出"不符合"。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"name": "原发性高血压"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None


def test_broad_tag_does_not_satisfy_narrow_clause(session):
    """宽标签「糖尿病」不能顶替窄要求「2型糖尿病」（R4-B3①）。

    第 6 轮评审 R6-Q4②：条款要子要素、病例只登记了上位要素时，
    属于**病例诊断粒度不足**，判未判定而不是"支付范围不符"（误拒）。
    """
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"tags": "糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None
    assert "粒度不足" in (result.reason or "")


def test_type1_diabetes_does_not_satisfy_type2_clause(session):
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"tags": "1型糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_NOT_MATCHED


def test_icd_code_only_case_resolves_elements(session):
    """病例只给 ICD 码也要能解析出要素（R4-B3②）。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"icd_code": "E11.900"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_MATCHED


def test_and_relationship_is_not_treated_as_or(session):
    """条款含「且/合并」→ 关系不是"或"，不做判定（R4-B3③）。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 心力衰竭且房颤患者",
        diagnoses=[{"local_code": "DX0003"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.relation == "AND?"
    assert result.clue is None


def test_multiple_elements_without_enumeration_is_unknown(session):
    """多个要素但没有明确枚举分隔 → 关系不明，未判定。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2型糖尿病 妊娠期糖尿病患者",
        diagnoses=[{"local_code": "DX0001"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.relation == "AND?"


def test_explicit_enumeration_is_treated_as_or(session):
    """顿号枚举 = 或关系，命中其一即满足。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 心力衰竭、房颤患者",
        diagnoses=[{"local_code": "DX0003"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_MATCHED


def test_ambiguous_diagnosis_mapping_is_unknown(session):
    """同一 local_code 命中多行有效映射 → 要素归属不唯一，未判定（R4-B4）。"""
    session.add(DiagnosisMapping(
        local_code="DX0001", local_name="2型糖尿病", icd_code="E11.901",
        icd_name="2型糖尿病（不伴并发症）", scope_tags="2型糖尿病,妊娠期糖尿病",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
        source_ref="测试",
    ))
    session.flush()
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"local_code": "DX0001"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None


def test_expired_mapping_is_not_used(session):
    """诊断映射的生效区间参与判定：过期映射不作为依据（R4-B4）。"""
    row = session.query(DiagnosisMapping).filter(
        DiagnosisMapping.local_code == "DX0001"
    ).one()
    row.effective_to = date(2025, 6, 30)
    session.flush()
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"local_code": "DX0001"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
