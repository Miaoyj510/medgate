"""第 6 轮评审阻断项的回归用例（R6-B1~B6 / S1 / S2 / S3 / S6 / Q4）。

每条用例对应评审报告里的一个编号，方便回溯"这条改动当初是为了解决什么"。
"""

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
from medgate.cost.scope import SCOPE_UNKNOWN, evaluate_scope
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
    review_prescriptions,
)
from medgate.models import DdiRule, DrugLabel, ScopeElement
from medgate.orchestration import STATUS_DEGRADED, run_case

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r6.db'}")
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
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _rx(name="二甲双胍缓释片", spec="0.5g", **kw):
    rx = {"name": name, "spec": spec, "dose": 500, "dose_unit": "mg",
          "dose_basis": "daily"}
    rx.update(kw)
    return rx


def _case():
    import json
    return json.loads(CASE.read_text(encoding="utf-8"))


# ---------------------------------------------------------------- R6-B1


def test_r6b1_gate_failure_degrades_the_case(session):
    """R6-B1：闸门执行失败必须影响案件状态，不能被读成"核完且没问题"。"""
    case = _case()
    case["lines"][0]["name"] = 123          # 非字符串 → 闸门一抛异常
    result = run_case(case)
    assert result.status == STATUS_DEGRADED
    assert result.hard_blocks
    assert result.hard_blocks[0]["code"] == "GATE_ERROR"
    assert result.degradation_flags
    assert result.degradation_flags[0]["scope"] == "cost_gate"
    assert result.coverage["cost"]["undetermined_lines"] >= 1


def test_r6b1_degradation_flags_are_prd_shaped(session):
    """R6-B1：降级声明要有 PRD 8.8 的编号与范围。"""
    result = run_case(_case())
    assert isinstance(result.degradation_flags, tuple)
    for flag in result.degradation_flags:
        assert {"code", "scope", "reason"} <= set(flag)


def test_r6b1_handoff_has_prd_required_fields(session):
    """PRD 8.6：Handoff 必填字段一个都不能少。"""
    result = run_case(_case())
    required = {"case_id", "from_agent", "to_agent", "stage_from", "stage_to",
                "version_key", "clue_ids", "coverage_report", "evidence_refs",
                "gate_requirements", "open_questions", "audit_ref"}
    assert required <= set(result.handoff)
    assert result.handoff["audit_ref"]
    assert result.audit_ref


def test_r6b1_gate_requirements_name_the_roles(session):
    """PRD 8.6 / FR-GATE-01：需要哪个人工闸门、哪个角色要说清。"""
    result = run_case(_case())
    roles = {g["role"] for g in result.gate_requirements}
    assert any("医保办" in r for r in roles)
    assert any("药师" in r for r in roles)


# ---------------------------------------------------------------- R6-B4


def test_r6b4_catalog_not_found_triggers_semantic_conflict(session):
    """R6-B4①："目录不符"也是不支付，要触发语义冲突。"""
    session.add(DrugLabel(
        generic_name="目录外药品", dosage_form="片剂", spec="1g", version="v1",
        contraindication_text="禁用于对该药过敏者", allergen_keywords="特殊过敏原",
        dosage_text="单日剂量不得超过 2g", max_dose_per_day=None, dose_unit="g",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    case = _case()
    case["lines"].append({
        "line_ref": "L4", "name": "目录外药品", "spec": "1g",
        "price": 1.0, "unit": "片",
    })
    case["prescriptions"].append({
        "rx_ref": "RX3", "name": "目录外药品", "dosage_form": "片剂", "spec": "1g",
        "dose": 1, "dose_unit": "g", "dose_basis": "daily",
    })
    result = run_case(case, session=session)
    semantic = [c for c in result.conflicts if c["type"] == "语义冲突"]
    assert any(c["subtype"] == "catalog_not_found" for c in semantic)


def test_r6b4_dose_mismatch_is_a_data_conflict(session):
    """R6-B4②：剂量不一致也要算数据冲突。"""
    case = _case()
    case["lines"][0]["dose"] = 500
    case["lines"][0]["dose_unit"] = "mg"
    case["lines"][0]["dose_basis"] = "daily"
    case["prescriptions"][0]["dose"] = 1000
    result = run_case(case, session=session)
    data = [c for c in result.conflicts if c["type"] == "数据冲突"]
    assert any(c["subtype"] == "dose_mismatch" for c in data)


def test_r6b4_missing_on_one_side_is_a_data_conflict(session):
    """R6-B4②：处方有药而明细没有（收了没开）也要标。"""
    result = run_case(_case())
    data = [c for c in result.conflicts if c["type"] == "数据冲突"]
    assert any(c["subtype"] in ("missing_in_fee", "missing_in_prescription")
               for c in data)


def test_r6b4_conflicts_carry_both_sides_evidence(session):
    """R6-S8：冲突对象要带两侧依据（P6 面板要用）。"""
    result = run_case(_case())
    for conflict in result.conflicts:
        assert "cost_evidence" in conflict
        assert "drug_evidence" in conflict


def test_r6b4_alignment_uses_normalized_names(session):
    """R6-B4③：两侧按归一后的通用名对齐，不按原始名称字符串。"""
    case = _case()
    case["lines"][0]["name"] = "格华止"        # 商品名 → 二甲双胍缓释片
    case["lines"][0]["spec"] = "0.5g"
    result = run_case(case, session=session)
    # 明细用商品名、处方用通用名，两侧应能对齐（不产生"对侧缺项"）
    missing = [c for c in result.conflicts if c["subtype"] == "missing_in_fee"]
    assert not missing


# ---------------------------------------------------------------- R6-B5


def test_r6b5_interaction_is_a_check_line(session):
    """R6-B5：相互作用必须进判定线矩阵，不能整块未跑还报"已核完"。"""
    result = review_prescriptions(
        session,
        [_rx(), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    matrix = result.coverage["check_matrix"]
    assert "interaction" in matrix
    assert matrix["interaction"]["determined"] == 2


def test_r6b5_no_ddi_library_means_not_clean(session):
    """R6-B5：没导 DDI 库时，用药侧不得报"已核完且无问题"。"""
    from medgate.models import DdiLibrary as Lib

    session.query(Lib).delete()
    session.query(DdiRule).delete()
    session.flush()
    result = review_prescriptions(
        session, [_rx()], _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert result.coverage["clean_prescriptions"] == 0
    assert result.coverage["undetermined_prescriptions"] == 1


# ---------------------------------------------------------------- R6-B6


def test_r6b6_clue_carries_library_version_and_effective_range(session):
    """R6-B6②：线索要带依据库版本与生效区间（HB-10 回放）。"""
    result = review_prescriptions(
        session,
        [_rx(), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clue = [c for c in result.clues if c["category"] == "药物相互作用"][0]
    assert clue["evidence_version"].endswith("@DDInter-示例-2025")
    assert clue["detail"]["library_version"] == "DDInter-示例-2025"
    assert clue["detail"]["effective_from"] == "2026-01-01"
    assert clue["detail"]["effective_to"] == "2026-12-31"


def test_r6b6_reimport_clearing_mechanism_warns(session, tmpfile):
    """R6-B6④：重导把依据原文清空必须报 warning。"""
    from medgate.drugs import import_ddi_rules

    path = tmpfile / "clear.csv"
    path.write_text(
        "药品A,药品B,严重程度,机制描述,管理策略,库版本,生效日期,失效日期,来源\n"
        "阿莫西林胶囊,二甲双胍缓释片,轻微,,,DDInter-示例-2025,2026-01-01,2026-12-31,样例\n",
        encoding="utf-8",
    )
    report = import_ddi_rules(path, session)
    assert report.updated == 1
    assert any(i.level == "warning" and i.field == "机制描述" for i in report.issues)


# ---------------------------------------------------------------- R6-S1 / S2 / S3 / S6 / Q4


def test_r6s1_empty_allergy_list_means_recorded_none(session):
    """R6-S1：显式空数组 = 已登记"无过敏史"，与"未提供"要分开。"""
    result = review_prescriptions(
        session, [_rx()], _key(session), allergies=[], diagnoses=[],
    )
    assert result.prescriptions[0]["states"]["contraindication"] == "ok"
    result_none = review_prescriptions(
        session, [_rx()], _key(session), allergies=None, diagnoses=[],
    )
    assert result_none.prescriptions[0]["states"]["contraindication"] == "no_allergy_data"


def test_r6s2_keyword_inconsistent_is_undetermined(session):
    """R6-S2：说明书字段自相矛盾 → 判未判定，不替它圆场。"""
    session.query(DrugLabel).filter(
        DrugLabel.generic_name == "二甲双胍缓释片").one().contraindication_text = "无特殊禁忌"
    session.flush()
    result = review_prescriptions(
        session, [_rx()], _key(session), allergies=["碘造影剂"], diagnoses=[],
    )
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "keyword_inconsistent"
    assert item["covered"] is False


def test_r6s3_unresolved_name_is_excluded_from_ddi_pairs(session):
    """R6-S3：归一不唯一的处方不参与 DDI 配对（拿原名去查是查了个不存在的东西）。"""
    from medgate.models import CatalogAlias

    for generic in ("阿莫西林胶囊", "阿莫西林克拉维酸钾片"):
        session.add(CatalogAlias(
            alias_type="商品名", alias_name="复方XX", generic_name=generic,
            dosage_form="胶囊", spec="0.25g", is_primary=False,
            norm_key="复方xx", source_ref="样例",
        ))
    session.flush()
    result = review_prescriptions(
        session, [_rx("复方XX", "0.25g")], _key(session),
        allergies=["青霉素"], diagnoses=[],
    )
    item = result.prescriptions[0]
    assert item["states"]["label"] == "name_unresolved"
    assert item["states"]["interaction"] == "undetermined"
    assert result.coverage["ddi_pairs_total"] == 0


def test_r6s6_fullwidth_digits_are_matched(session):
    """R6-S6：全角数字也要能匹配要素。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"name": "２型糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == "matched"


def test_r6q4_coarser_case_diagnosis_is_undetermined(session):
    """R6-Q4②：条款要子要素、病例只写父要素 → 粒度不足，未判定。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"tags": "糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.clue is None


def test_r5b6_gate_two_also_rejects_broken_parent_chain(session):
    """R5-B6 残留：父要素断裂时，闸门二同样要判未判定。"""
    session.add(ScopeElement(
        code="E-YY-Y", name="另一新病种", parent_code="E-MISSING-PARENT",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    session.query(DrugLabel).filter(
        DrugLabel.generic_name == "阿莫西林胶囊").one().indication_elements = "另一新病种"
    session.flush()
    result = review_prescriptions(
        session, [_rx("阿莫西林胶囊", "0.25g")], _key(session),
        allergies=["青霉素"], diagnoses=[{"name": "另一新病种"}],
    )
    item = result.prescriptions[0]
    assert item["states"]["indication"] == "unknown"
    assert item["covered"] is False
