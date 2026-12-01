"""第 7 轮评审阻断项的回归用例（R7-B1~B7 / S3 / S9）。

每条用例对应评审报告里的一个编号，方便回溯"这条改动当初是为了解决什么"。
断言一律引用 `medgate.codes` / `medgate.models` 的常量（R7-S12）。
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
    HB_SIGNOFF_ROLE,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    SIGNOFF_AGREE,
    SIGNOFF_REJECT,
)
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
    review_prescriptions,
)
from medgate.models import (
    CASE_G1_BOTH_SIGNED,
    CASE_G1_PENDING,
    CASE_G1_REJECTED,
    DdiLibrary,
    DdiRule,
)
from medgate.orchestration import run_case
from medgate.orchestration.signoff import (
    can_archive,
    case_status,
    open_case,
    register_signer,
    sign,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
COST_ACTOR = "李医保"
DRUG_ACTOR = "张药师"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r7.db'}")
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
            register_signer(s, COST_ACTOR, ROLE_COST_REVIEWER)
            register_signer(s, DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    from medgate.catalog.version import resolve_version_key
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _rx(name, spec, **kw):
    rx = {"name": name, "spec": spec, "dose": 500, "dose_unit": "mg",
          "dose_basis": "daily"}
    rx.update(kw)
    return rx


# ---------------------------------------------------------------- R7-B1


def test_r7b1_both_gates_required_even_with_one_side_clues(session):
    """R7-B1②：只有一侧有线索时，另一侧仍需签核（不按线索推导）。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    case["prescriptions"] = []          # 用药侧无线索
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="费用侧已核")
    session.flush()
    assert can_archive(session, case_id)["allowed"] is False
    assert "drug" in can_archive(session, case_id)["reason"]


def test_r7b1_failed_gate_still_requires_signoff(session):
    """R7-B1③：闸门执行失败的一侧不得因"没线索"而免签。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    case["lines"][0]["name"] = 123      # 让闸门一抛异常
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
         actor=DRUG_ACTOR, conclusion=SIGNOFF_AGREE, reason="用药侧已核")
    session.flush()
    archive = can_archive(session, case_id)
    assert archive["allowed"] is False


def test_r7b1_evidence_refs_are_checked_before_archive(session):
    """R7-B1④ / FR-GATE-06：证据引用缺项时不得归档。"""
    from medgate.models import CaseRecord
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    _sign_all(session, case_id)
    record = session.scalars(select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    handoff = json.loads(record.handoff_json)
    handoff["evidence_refs"][0]["quote"] = ""
    record.handoff_json = json.dumps(handoff, ensure_ascii=False)
    session.flush()
    archive = can_archive(session, case_id)
    assert archive["allowed"] is False
    assert archive["hard_block"] == "HB-4"


def _sign_all(session, case_id):
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="费用侧已核")
    sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
         actor=DRUG_ACTOR, conclusion=SIGNOFF_AGREE, reason="用药侧已核")
    sign(session, case_id, gate="cross", role=ROLE_COST_REVIEWER,
         actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="裁决之一")
    sign(session, case_id, gate="cross", role=ROLE_CLINICAL_PHARMACIST,
         actor=DRUG_ACTOR, conclusion=SIGNOFF_AGREE, reason="裁决之二")
    session.flush()


# ---------------------------------------------------------------- R7-B2


def test_r7b2_archive_after_full_resolution(session):
    """两岗 + 冲突裁决齐备 → 可归档（对照组，证明上一条不是永远拦）。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    _sign_all(session, case_id)
    assert case_status(session, case_id)["status"] == CASE_G1_BOTH_SIGNED
    assert can_archive(session, case_id)["allowed"] is True


# ---------------------------------------------------------------- R7-B4


def test_r7b4_self_declared_role_without_registry_is_refused(session):
    """R7-B4：没登记资格的人自报角色也不能签（HB-9 含代签）。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    result_one = sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                      actor="赵临时", conclusion=SIGNOFF_AGREE, reason="自报")
    assert result_one["ok"] is False
    assert result_one["hard_block"] == HB_SIGNOFF_ROLE


def test_r7b4_same_person_cannot_complete_both_gates(session):
    """R7-B4：一个账户签满两岗 → 双岗齐备永远达不成。"""
    register_signer(session, COST_ACTOR, ROLE_CLINICAL_PHARMACIST)
    session.flush()
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="费用侧")
    second = sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
                  actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="用药侧")
    assert second["ok"] is False
    assert case_status(session, case_id)["status"] != CASE_G1_BOTH_SIGNED


# ---------------------------------------------------------------- R7-B3


def test_r7b3_rejected_case_cannot_be_overwritten(session):
    """R7-B3：驳回后另一岗再签不能把状态洗成已签。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_REJECT, reason="驳回")
    session.flush()
    assert case_status(session, case_id)["status"] == CASE_G1_REJECTED
    later = sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
                 actor=DRUG_ACTOR, conclusion=SIGNOFF_AGREE, reason="我签我的")
    assert later["ok"] is False
    assert case_status(session, case_id)["status"] == CASE_G1_REJECTED


# ---------------------------------------------------------------- R7-B7


def test_r7b7_unregistered_library_is_not_silently_ignored(session):
    """R7-B7②：未登记优先级的库与已登记库并存 → 未判定，不是"取登记那个"。"""
    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="禁用",
        mechanism="未登记库给出禁忌级别", management="禁止合用",
        library_version="B-未登记库",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]
    assert any("未登记优先级" in r for r in result.coverage["reasons"].keys())


def test_r7b7_conflicting_severity_takes_conservative_side(session):
    """R7-B7① / CR-1：两库分级不一致 → 取更严重的一侧。"""
    session.add(DdiLibrary(
        library_version="C-低优先库", priority=90,
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="禁忌",
        mechanism="低优先级库判为禁忌", management="避免合用",
        library_version="C-低优先库",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "药物相互作用"]
    assert len(clues) == 1
    assert clues[0]["detail"]["severity"] == "禁忌"      # 保守侧
    assert clues[0]["group"] == "violation"
    assert "更保守的一侧" in clues[0]["detail"]["conflict_note"]
    assert clues[0]["detail"]["library_severities"]["DDInter-示例-2025"] == "轻微"


def test_r7b7_library_severities_are_visible(session):
    """R7-B7：药师要看得见每个库分别说了什么。"""
    session.add(DdiLibrary(
        library_version="D-同级别库", priority=90,
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="中等",
        mechanism="另一库的机制描述", management="另一库的管理策略",
        library_version="D-同级别库",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clue = [c for c in result.clues if c["category"] == "药物相互作用"][0]
    assert set(clue["detail"]["library_severities"]) == {"DDInter-示例-2025", "D-同级别库"}


# ---------------------------------------------------------------- R7-S9


def test_r7s9_every_rule_code_resolves_in_registry(session):
    """R7-S9：代码在用的规则号必须能在注册表里查到（历史卷宗不能悬空）。"""
    from medgate.rules import import_rule_codes, unregistered_codes

    report = import_rule_codes(SEED_DIR / "rule_codes_sample.csv", session)
    assert report.inserted > 0
    assert unregistered_codes(session, day=date(2026, 6, 1)) == []


def test_r7s9_missing_registry_entry_is_reported(session):
    """注册表漏登记时要能查出来。"""
    from medgate.rules import unregistered_codes

    missing = unregistered_codes(session, day=date(2026, 6, 1))
    assert missing                      # 还没导入注册表 → 全部缺登记


# ---------------------------------------------------------------- R7-S8


def test_r7s8_pending_actions_are_persisted(session):
    """R7-S8：待办（谁、做什么、到期）要落到案件记录上。"""
    from medgate.models import CaseRecord
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    record = session.scalars(select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    pending = json.loads(record.pending_actions_json or "[]")
    assert pending
    assert {"gate", "role", "due_at", "action"} <= set(pending[0])
    assert record.status == CASE_G1_PENDING


def test_r7s8_rejection_notifies_other_gate(session):
    """FR-GATE-02：驳回要有通知另一岗的产出。"""
    inbox = []
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_REJECT, reason="驳回", notification_sink=inbox.append)
    session.flush()
    assert inbox and inbox[-1]["type"] == "signoff.rejected"
