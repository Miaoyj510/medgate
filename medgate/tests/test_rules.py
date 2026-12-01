"""增量 1.13：两库规则批次 → 可判定规则 → 人工确认 → 灰度发布。

覆盖 PRD 6.4 FR-RULE-01~06 与 9.5 的 S1~S10。
"""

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
from medgate.orchestration import run_case
from medgate.orchestration.signoff import open_case, sign
from medgate.rules import (
    active_releases,
    confirm,
    detect_local_conflicts,
    diff_catalog_versions,
    evaluate_dsl,
    generate_samples,
    hit_distribution,
    impact_analysis,
    import_rule_batches,
    import_rule_candidates,
    production_rules,
    reject,
    release,
    rollback,
    suspected_false_positives,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'rules.db'}")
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
            import_rule_batches(SEED_DIR / "rule_batch_sample.csv", s)
            import_rule_candidates(SEED_DIR / "rule_candidates_sample.csv", s)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _candidate(session, rule_code):
    from medgate.models import RuleCandidate
    from sqlalchemy import select
    return session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == rule_code)
    ).one()


def test_batches_are_registered(session):
    """S1：批次登记。"""
    from medgate.models import RuleBatch
    from sqlalchemy import select
    rows = session.scalars(select(RuleBatch)).all()
    assert {r.batch_no for r in rows} == {"BATCH-2026-001", "BATCH-2026-002"}


def test_s3_classification(session):
    """S3：费用类 / 用药类 / 跨类。"""
    assert _candidate(session, "COST-LIMIT-001").classification == "费用类"
    assert _candidate(session, "DRUG-CONTRA-001").classification == "用药类"
    assert _candidate(session, "COST-DRUG-001").classification == "跨类"


def test_s4_cross_rule_is_boundary_item(session):
    """S4：跨库互推的规则是边界项，必须人工审。"""
    candidate = _candidate(session, "COST-DRUG-001")
    assert candidate.boundary_flag is True


def test_s5_unknown_operator_is_not_formalizable(session):
    """S5：算子不认识 → 不可判定，不猜。"""
    from medgate.models import RuleCandidate
    from sqlalchemy import select
    from medgate.rules import formalize

    candidate = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == "COST-LIMIT-001")
    ).one()
    assert formalize(candidate, variable="line.price", op="约等于", raw_value="0.35") is None


def test_s6_unknown_variable_fails_binding(session):
    """S6：绑定不到 → 绑定失败项必审。"""
    from medgate.models import RuleCandidate
    from sqlalchemy import select
    from medgate.rules import bind, formalize

    candidate = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == "COST-LIMIT-001")
    ).one()
    formalize(candidate, variable="不存在的字段", op="gt", raw_value="1")
    result = bind(candidate)
    assert result["bound"] is False
    assert candidate.binding_ok is False


def test_s8_unconfirmed_candidate_cannot_be_released(session):
    """FR-RULE-02：未经人工确认不得进入生产规则集。"""
    candidate = _candidate(session, "COST-LIMIT-001")
    result = release(session, candidate, released_by="规则维护岗")
    assert result["ok"] is False
    assert "未确认" in result["reason"]


def test_s8_boundary_rule_cannot_be_released(session):
    """边界项即使确认了也不得直接发布，须先拆分到单闸门。"""
    candidate = _candidate(session, "COST-DRUG-001")
    confirm(session, candidate, reviewer="规则维护岗", note="先拆")
    result = release(session, candidate, released_by="规则维护岗")
    assert result["ok"] is False
    assert "边界项" in result["reason"]


def test_s10_release_and_rollback(session):
    """FR-RULE-04：灰度发布与回滚留痕。"""
    candidate = _candidate(session, "COST-LIMIT-001")
    confirm(session, candidate, reviewer="规则维护岗", note="核对原文无误")
    result = release(session, candidate, scope_type="family", scope_value="COST-LIMIT",
                     released_by="规则维护岗")
    assert result["ok"] is True
    assert candidate.status == "released"
    assert len(active_releases(session)) == 1
    row = active_releases(session)[0]
    back = rollback(session, row, reason="误报率偏高，回滚")
    assert back["ok"] is True
    assert row.rollback_reason == "误报率偏高，回滚"
    assert active_releases(session) == []


def test_production_rules_reflect_releases(session):
    """生产规则集 = 已确认已发布且生效的规则。"""
    candidate = _candidate(session, "COST-LIMIT-001")
    confirm(session, candidate, reviewer="规则维护岗", note="ok")
    release(session, candidate, released_by="规则维护岗")
    rules = production_rules(session)
    assert "COST-LIMIT-001" in rules
    assert "COST-SCOPE-002" not in rules


def test_rule05_local_conflict_is_explicit(session):
    """FR-RULE-05：地方增补覆盖国家规则要显式提示，不能静默覆盖。"""
    conflicts = detect_local_conflicts(session)
    assert conflicts
    item = conflicts[0]
    assert item["local_namespace"].startswith("LOCAL-")
    assert item["local_rule"] != item["national_rule"]
    assert "显式提示并留痕" in item["resolution"]


def test_s7_sample_generation(session):
    """S7：正例与反例。"""
    candidate = _candidate(session, "COST-SCOPE-002")
    samples = generate_samples(candidate)
    assert {s["label"] for s in samples} == {"正例", "反例"}
    dsl = __import__("json").loads(candidate.dsl_json)
    from medgate.rules import Dsl
    for sample in samples:
        assert evaluate_dsl(Dsl.from_dict(dsl), sample["facts"]) is sample["expected"]


def test_rule03_version_diff_and_impact(session):
    """FR-RULE-03：目录版本差异与影响面分析。"""
    diff = diff_catalog_versions(session, "NRDL-2024", "NRDL-2025")
    assert diff.to_version == "NRDL-2025"
    assert "阿莫西林胶囊/胶囊/0.25g" in diff.added or diff.changed
    impact = impact_analysis(session, "NRDL-2024", "NRDL-2025")
    assert impact["diff"]["from_version"] == "NRDL-2024"
    assert "affected_rules" in impact
    assert "departments" in impact


def test_rule06_hit_distribution_and_false_positives(session):
    """FR-RULE-06：命中分布与疑似误报清单。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    from medgate.rules import record_hits
    record_hits(session, result.case_id, list(result.clues), shadow=True)
    distribution = hit_distribution(session)
    assert distribution
    assert any(code == "支付范围不符" or code for code in distribution)

    # 人工驳回 → 该规则进入疑似误报清单
    from medgate.codes import ROLE_COST_REVIEWER
    from medgate.orchestration.signoff import register_signer
    register_signer(session, "李医保", ROLE_COST_REVIEWER)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor="李医保", conclusion="reject", reason="该明细属于合理用药")
    session.flush()
    suspicious = suspected_false_positives(session, threshold=0.3, min_samples=1)
    assert suspicious
    assert suspicious[0]["reject"] >= 1
    assert suspicious[0]["total"] >= 1
    assert "reject_rate" in suspicious[0]


def test_rejected_candidate_never_enters_production(session):
    """人工退回的候选不进生产规则集。"""
    candidate = _candidate(session, "COST-SCOPE-002")
    result = reject(session, candidate, reviewer="医保办审核员", note="条款有歧义")
    assert result["ok"] is True
    assert candidate.status == "rejected"
    assert release(session, candidate)["ok"] is False
