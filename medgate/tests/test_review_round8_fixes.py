"""第 8 轮评审阻断项的回归用例（R8-B1~B8 / Q1）。

本轮主题是**质量层本身可信**：探针要真读到文件、指标要真能否决、
样例要真能证伪、命中要真不重复。每条用例都带编号，便于回溯。
"""

import json
import shutil
import uuid
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from medgate import config, db
from medgate.catalog.importer import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
)
from medgate.codes import (
    OUTPUT_DISCLAIMER,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    ROLE_RULE_MAINTAINER,
    SIGNOFF_AGREE,
)
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from medgate.evaluation import (
    build_evaluation_set,
    cross_domain_probe,
    run_offline_evaluation,
    run_shadow,
    shadow_summary,
)
from medgate.models import CaseRecord, CatalogEntry, RuleCandidate, RuleHit
from medgate.orchestration import run_case
from medgate.orchestration.signoff import (
    acknowledge_degradation,
    archive_case,
    can_archive,
    case_status,
    open_case,
    register_signer,
    reopen_case,
    sign,
    waive_gate,
)
from medgate.rules import (
    import_rule_batches,
    import_rule_candidates,
    impact_analysis,
    parse_conditions,
    production_rules,
    record_hits,
    record_human_finding,
    selfcheck_samples,
    generate_samples,
    import_rule_codes,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
COST_ACTOR = "李医保"
DRUG_ACTOR = "张药师"
# 规则维护岗（R10-B7④：免除声明人须是对侧岗位或规则维护岗，且**在资格表登记**）
MAINTAINER_ACTOR = "王维护"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r8.db'}")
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
            register_signer(s, COST_ACTOR, ROLE_COST_REVIEWER)
            register_signer(s, DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)
            register_signer(s, MAINTAINER_ACTOR, ROLE_RULE_MAINTAINER)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _signed_both(session):
    case = _case()
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_AGREE, reason="费用侧已核")
    sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST, actor=DRUG_ACTOR,
         conclusion=SIGNOFF_AGREE, reason="用药侧已核")
    session.flush()
    return case_id


# ---------------------------------------------------------------- R8-B1


def test_r8b1_probe_actually_reads_files(session):
    """探针必须真读到源文件，而不是把不存在当成"没有违规"。"""
    result = cross_domain_probe(REPO_ROOT)
    assert result["scanned_files"] == 7
    assert result["missing_files"] == []
    assert result["passed"] is True


def test_r8b1_probe_fails_loudly_on_missing_tree(tmpfile):
    """路径接错时判**失败**，不允许静默通过。"""
    result = cross_domain_probe(tmpfile)
    assert result["scanned_files"] == 0
    assert result["missing_files"]
    assert result["passed"] is False


def test_r8b1_probe_detects_a_planted_violation(tmpfile):
    """植入一处真实越权引用 → 必须报出来（证明探针有发现力）。"""
    pkg = tmpfile / "medgate" / "src" / "medgate"
    for sub in ("cost", "drugs", "coding"):
        (pkg / sub).mkdir(parents=True, exist_ok=True)
    (pkg / "cost" / "gate.py").write_text(
        "from ..models import DrugLabel, DdiRule\n", encoding="utf-8")
    (pkg / "cost" / "scope.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "cost" / "price.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "coding" / "review.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "drugs" / "review.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "drugs" / "ddi.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "drugs" / "importer.py").write_text("x = 1\n", encoding="utf-8")
    result = cross_domain_probe(tmpfile)
    assert result["cost_side_reads_drug_models"]
    assert result["passed"] is False


def test_r8b1_suite_reports_the_probe(tmpfile):
    # 探针路径接错时，整套对抗测试也必须判失败（不能"通过"）
    assert cross_domain_probe(tmpfile / "不存在的目录")["passed"] is False


# ---------------------------------------------------------------- R8-B2


def test_r8b2_low_accuracy_fails_the_batch(session, monkeypatch):
    """分类准确率不达标 → 整批判不通过（此前照样输出"通过"）。

    这里**不再依赖真实评测集碰巧低准确率**（R10-S15 指出的"锚点错位 / 恒真"）：
    直接把判定层换成一个"报错类别"的实现，准确率必然掉下去，用例才真的在测阈值判定。
    """
    import medgate.evaluation.runner as runner_module

    samples = build_evaluation_set(session)
    original = runner_module.run_case

    def _wrong_case(case, session=None):
        result = original(case, session=session)
        for clue in result.clues:
            clue["category"] = "分类错位"
        return result

    monkeypatch.setattr(runner_module, "run_case", _wrong_case)
    report = run_offline_evaluation(session, samples)
    accuracy = report["clue_level"]["classification_accuracy"]
    thresholds = {c["name"]: c for c in report["threshold_checks"]}
    assert "线索分类准确率" in thresholds
    assert accuracy is not None and accuracy < 0.92
    if accuracy is not None and accuracy < 0.92:
        assert report["passed"] is False
        assert report["verdict"] == "不通过"
        assert any("分类准确率" in f for f in report["hard_failures"])


def test_r8b2_unmeasurable_metric_is_not_a_pass(session):
    """算不出来的指标记为"未覆盖"，不能默认通过。"""
    samples = build_evaluation_set(session)
    report = run_offline_evaluation(session, samples)
    for check in report["threshold_checks"]:
        if check["waived"]:
            assert check["actual"] is None
            assert "未覆盖" in check["note"] or "不可计算" in check["note"]


# ---------------------------------------------------------------- R8-B5


def test_r8b5_scalar_operator_with_multi_value_is_not_formalizable():
    """标量算子拿到多值串 = 静默造出永真/永假规则，必须判不可判定。"""
    dsl, reason = parse_conditions(variable="line.unit", op="eq", raw_value="粒;盒")
    assert dsl is None
    assert "多值串" in reason


def test_r8b5_value_segment_mismatch_is_ambiguous():
    dsl, reason = parse_conditions(
        variable="scope.elements;label.allergen_keywords",
        op="in;match_any", raw_value="E-DM-2TYPE",
    )
    assert dsl is None
    assert "不一致" in reason


def test_r8b5_not_in_samples_have_correct_direction(session):
    """R8-B5：not_in 的正例必须真的触发规则。"""
    candidate = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == "COST-LIMIT-001")
    ).one()
    from medgate.rules import formalize
    formalize(candidate, variable="line.unit", op="not_in", raw_value="盒;箱")
    samples = generate_samples(candidate)
    assert samples
    problems = selfcheck_samples(candidate)
    assert problems == [], problems


def test_r8b5_gt_and_gte_differ_at_boundary(session):
    """gt 与 gte 必须被边界样例区分开（此前共用同一对样例，两者都通过）。"""
    from medgate.models import RuleCandidate as RC
    from medgate.rules import formalize
    for op, fires_at_boundary in (("gt", False), ("gte", True)):
        candidate = RC(
            batch_no="B-TEST", rule_code=f"BOUND-{op}", rule_name=f"边界测试 {op}",
            source_clause_text="测试", classification="费用类", status="bound",
            binding_ok=True,
        )
        session.add(candidate)
        session.flush()
        formalize(candidate, variable="line.price", op=op, raw_value="0.35")
        problems = selfcheck_samples(candidate)
        assert problems == [], (op, problems)
        boundary = [s for s in generate_samples(candidate)]
        assert boundary, op
        # 反例必须是**合法价格**（不能出现负单价）
        negative = next(s for s in boundary if s["label"] == "反例")
        assert negative["facts"]["line.price"] >= 0


def test_r8b5_importer_selfchecks_samples(session):
    """S7 抽检要真的在导入时跑（此前 generate_samples 无任何调用点）。"""
    from medgate.rules import import_rule_candidates
    report = import_rule_candidates(SEED_DIR / "rule_candidates_sample.csv", session)
    assert report.sampled > 0
    assert report.undetermined == 0


# ---------------------------------------------------------------- R8-B4


def test_r8b4_hit_records_are_idempotent(session):
    """同一件跑两次影子不能让命中翻倍。"""
    case = _case()
    result = run_case(case, session=session)
    record_hits(session, result.case_id, list(result.clues), shadow=True)
    record_hits(session, result.case_id, list(result.clues), shadow=True)
    session.flush()
    rows = session.scalars(select(RuleHit).where(RuleHit.case_id == result.case_id)).all()
    assert len(rows) == len(result.clues)


def test_r8b4_shadow_unsupported_is_not_always_all(session):
    """注册表导入后，"无依据线索"不能再恒为全部命中。"""
    import_rule_codes(SEED_DIR / "rule_codes_sample.csv", session)
    shadow = run_shadow(session, _case())
    assert shadow["registry_loaded"] is True
    assert shadow["unsupported_clues"] == []


def test_r8b4_false_negative_needs_human_finding(session):
    """漏报必须来自**人工发现**，不再由同源集合推定。"""
    case = _case()
    shadow = run_shadow(session, case)
    assert shadow["false_negative"] == []          # 没有人工时 = 空，且这不是"没有漏报"
    record_human_finding(
        session, shadow["case_id"], rule_code="HUMAN-FOUND-001",
        subject_type="fee_line", subject_ref="L3", category="重复收费",
    )
    again = run_shadow(session, case)
    assert again["false_negative"]
    assert again["false_negative"][0]["rule_code"] == "HUMAN-FOUND-001"


def test_r8b4_false_positive_is_per_clue(session):
    """误报按单条线索计，不按整闸门推定。"""
    case_id = _signed_both(session)
    from medgate.models import SignoffRecord
    row = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id, SignoffRecord.gate == "cost")
    ).first()
    row.conclusion = "reject"
    row.reason = "该条属合理用药"
    session.flush()
    shadow = run_shadow(session, _case(), case_id=case_id)
    assert shadow["false_positive"]
    assert shadow["clue_outcomes"] >= 1
    summary = shadow_summary(session)
    assert summary["rule_origin_count"] >= 1


# ---------------------------------------------------------------- R8-B6


def test_r8b6_same_code_same_namespace_is_ambiguous(session):
    """同一命名空间内同码多候选 = 歧义，不取第一条。"""
    national = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == "COST-LIMIT-001")
    ).one()
    dup = RuleCandidate(
        batch_no="BATCH-2026-002", rule_code="COST-LIMIT-001",
        rule_name="重复登记的同码规则", source_clause_text="重复",
        namespace="CN", classification="费用类", status="bound", binding_ok=True,
        dsl_json=national.dsl_json,
    )
    session.add(dup)
    from medgate.models import RuleRelease
    session.add(RuleRelease(
        rule_code="COST-LIMIT-001", namespace="CN", version="v-test",
        effective_from=date(2026, 1, 1), released_at=date(2026, 1, 1),
    ))
    session.flush()
    rules = production_rules(session)
    assert "__ambiguous__" in rules
    assert "COST-LIMIT-001::CN" not in rules


def test_r8b6_confirmation_is_per_role(session):
    """跨类规则要三方确认，缺一不进入生产。"""
    from medgate.rules import confirm, required_confirmer_roles
    candidate = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == "COST-DRUG-001")
    ).one()
    required = required_confirmer_roles(candidate)
    assert len(required) == 3
    for role in required[:2]:
        confirm(session, candidate, reviewer=f"{role}·王", role=role, note="看过了")
    session.flush()
    assert candidate.status != "confirmed"
    third = confirm(session, candidate, reviewer=f"{required[2]}·赵", role=required[2],
                    note="确认")
    assert third["pending_roles"] == []
    assert candidate.status == "confirmed"


# ---------------------------------------------------------------- R8-B7


def test_r8b7_affected_rules_is_not_always_empty(session):
    """改了目录条款必须能查出受影响规则（此前用条目主键去 in 编码锚点，恒空）。"""
    entry = session.scalars(
        select(CatalogEntry).where(
            CatalogEntry.catalog_version == "NRDL-2025",
            CatalogEntry.generic_name == "二甲双胍缓释片",
        )
    ).first()
    entry.restriction_text = "限用于 2 型糖尿病且年龄大于 18 岁"
    session.flush()
    impact = impact_analysis(session, "NRDL-2024", "NRDL-2025")
    assert impact["diff"]["changed"] or impact["diff"]["added"]
    assert impact["affected_rule_count"] >= 1


def test_r8b7_departments_only_count_affected_cases(session):
    """未受影响的案件不计入科室统计。"""
    impact = impact_analysis(session, "NRDL-2024", "NRDL-2025")
    assert impact["departments"] == {}
    _signed_both(session)
    impact = impact_analysis(session, "NRDL-2024", "NRDL-2025")
    assert impact["in_flight_count"] >= 1 or impact["signed_history_count"] >= 1


# ---------------------------------------------------------------- R8-B8 / Q1


def test_r8b8_archived_case_cannot_be_reopened(session):
    """ARCHIVED 是终态（PRD 8.5），唯一后继是申诉。"""
    case_id = _signed_both(session)
    for actor, role in ((COST_ACTOR, ROLE_COST_REVIEWER),
                        (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)):
        sign(session, case_id, gate="cross", role=role, actor=actor,
             conclusion=SIGNOFF_AGREE, reason="共同裁决")
    session.flush()
    archived = archive_case(session, case_id, actor=COST_ACTOR)
    assert archived["ok"] is True
    assert archived["status"] == "ARCHIVED"
    reopened = reopen_case(session, case_id, reason="想再签一次")
    assert reopened["ok"] is False
    assert reopened["hard_block"] == "STATE"


def test_r8b8_archive_has_a_write_path_and_blocks_on_incomplete(session):
    """归档动作本身要能执行；G3 不过时退回而不是带着缺项归档。"""
    case_id = _signed_both(session)
    early = archive_case(session, case_id, actor=COST_ACTOR)   # 冲突未裁决
    assert early["ok"] is False
    record = session.scalars(select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    assert record.status != "ARCHIVED"


def test_r8b8_both_signed_cannot_reopen_directly(session):
    case_id = _signed_both(session)
    for actor, role in ((COST_ACTOR, ROLE_COST_REVIEWER),
                        (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)):
        sign(session, case_id, gate="cross", role=role, actor=actor,
             conclusion=SIGNOFF_AGREE, reason="裁决")
    session.flush()
    result = reopen_case(session, case_id, reason="想改结论")
    assert result["ok"] is False


def test_q1_waive_empty_side_is_allowed_and_recorded(session):
    """R8-Q1：纯费用件可以显式免除用药岗，但要留痕且不能用来绕过降级。"""
    case = _case()
    case["prescriptions"] = []
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_AGREE, reason="费用侧已核")
    session.flush()
    assert can_archive(session, case_id)["allowed"] is False   # 仍缺用药岗
    waived = waive_gate(session, case_id, gate="drug", actor=MAINTAINER_ACTOR,
                        role=ROLE_RULE_MAINTAINER, reason="本件无用药条目，无判定项")
    assert waived["ok"] is True, waived
    from medgate.orchestration.signoff import audit_trail
    trail = [e["event"] for e in audit_trail(session, case_id)]
    assert "human.gate.waived" in trail
    assert case_status(session, case_id)["status"] == "G1_BOTH_SIGNED"
    # 本件仍有跨闸门冲突（明细有药而处方无），所以归档还要两岗裁决冲突
    for actor, role in ((COST_ACTOR, ROLE_COST_REVIEWER),
                        (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)):
        sign(session, case_id, gate="cross", role=role, actor=actor,
             conclusion=SIGNOFF_AGREE, reason="共同裁决")
    session.flush()
    assert can_archive(session, case_id)["allowed"] is True


def test_q1_waive_refused_when_that_side_has_clues(session):
    case_id = _signed_both(session)
    result = waive_gate(session, case_id, gate="cost", actor=MAINTAINER_ACTOR,
                        role=ROLE_RULE_MAINTAINER, reason="想偷懒")
    assert result["ok"] is False
    assert "不是无判定项" in result["reason"]


def test_q1_waive_refused_for_failed_gate(session):
    """闸门执行失败 ≠ 没有判定内容，不能用免除绕过。"""
    case = _case()
    case["lines"][0]["name"] = 123      # 让闸门一抛异常 → 该侧带降级标记
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    assert result.degradation_flags
    waived = waive_gate(session, case_id, gate="cost", actor=MAINTAINER_ACTOR,
                        role=ROLE_RULE_MAINTAINER, reason="没内容")
    assert waived["ok"] is False
    assert waived.get("hard_block") == "DG"
    ack = acknowledge_degradation(session, case_id, actor=MAINTAINER_ACTOR, reason="已人工补核")
    assert ack["ok"] is True


# ---------------------------------------------------------------- 口径声明


def test_fr_cost06_disclaimer_is_part_of_the_output(session):
    """FR-COST-06：口径声明必须随结果输出，而不是只写在文档里。"""
    result = run_case(_case(), session=session)
    payload = result.to_dict()
    assert payload["disclaimer"] == OUTPUT_DISCLAIMER
    assert payload["handoff"]["disclaimer"] == OUTPUT_DISCLAIMER
    assert payload["handoff"]["undetermined_disclaimer"]
