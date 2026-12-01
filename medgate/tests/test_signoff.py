"""增量 1.11：双岗签核与留痕。

覆盖 PRD FR-GATE-01~06、HB-6（双岗未齐不得归档）、HB-9（角色不符 / 代签）、
HB-11（签核记录六要素不齐），以及第 7 轮评审的 R7-B1~B4。
断言一律引用 `medgate.codes` / `medgate.models` 的常量（R7-S12）。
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
from medgate.codes import (
    EVENT_HUMAN_SIGNED,
    HB_SIGNOFF_FIELDS,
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
)
from medgate.models import (
    CASE_G1_BOTH_SIGNED,
    CASE_G1_COST_SIGNED,
    CASE_G1_PENDING,
    CASE_G1_REJECTED,
)
from medgate.orchestration import run_case
from medgate.orchestration.signoff import (
    acknowledge_degradation,
    audit_trail,
    can_archive,
    case_status,
    escalate,
    open_case,
    register_signer,
    reopen_case,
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
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'signoff.db'}")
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
            register_signer(s, COST_ACTOR, ROLE_COST_REVIEWER, source_ref="样例登记表")
            register_signer(s, DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST, source_ref="样例登记表")
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _open(session):
    """受理一件并返回案件号。"""
    case = _case()
    result = run_case(case, session=session)
    opened = open_case(session, result, raw_case=case)
    session.flush()
    assert opened["ok"] is True
    return opened["case_id"]


def _sign_cost(session, case_id, conclusion=SIGNOFF_AGREE, actor=COST_ACTOR):
    return sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                actor=actor, conclusion=conclusion, reason="费用侧线索已核")


def _sign_drug(session, case_id, conclusion=SIGNOFF_AGREE, actor=DRUG_ACTOR):
    return sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
                actor=actor, conclusion=conclusion, reason="用药侧线索已核")


def _resolve_cross(session, case_id):
    """两岗共同裁决跨闸门冲突。"""
    for actor, role in ((COST_ACTOR, ROLE_COST_REVIEWER),
                        (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)):
        result = sign(session, case_id, gate="cross", role=role, actor=actor,
                      conclusion=SIGNOFF_AGREE, reason="双岗已共同裁决")
        assert result["ok"] is True, result
    session.flush()


def test_open_case_enters_pending_signoff(session):
    """受理后进入 G1_PENDING，两岗都在待办里。"""
    case_id = _open(session)
    status = case_status(session, case_id)
    assert status["status"] == CASE_G1_PENDING
    assert {p["gate"] for p in status["pending"]} == {"cost", "drug", "cross"}


def test_role_mismatch_is_refused(session):
    """HB-9：签核人角色与闸门要求不符 → 拒绝签核。"""
    case_id = _open(session)
    result = sign(session, case_id, gate="cost", role=ROLE_CLINICAL_PHARMACIST,
                  actor=DRUG_ACTOR, conclusion=SIGNOFF_AGREE, reason="看过")
    assert result["ok"] is False
    assert result["hard_block"] == HB_SIGNOFF_ROLE


def test_unregistered_signer_is_refused(session):
    """R7-B4：没登记资格的签核人不得签（不接受自报角色）。"""
    case_id = _open(session)
    result = sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                  actor="王临时", conclusion=SIGNOFF_AGREE, reason="我说我有资格")
    assert result["ok"] is False
    assert result["hard_block"] == HB_SIGNOFF_ROLE
    assert "未登记" in result["reason"]


def test_same_person_cannot_sign_both_gates(session):
    """R7-B4 / FR-GATE-01：一个账户签满两岗 = 代签，必须拦下。"""
    register_signer(session, COST_ACTOR, ROLE_CLINICAL_PHARMACIST)
    session.flush()
    case_id = _open(session)
    assert _sign_cost(session, case_id)["ok"] is True
    result = sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
                  actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="同一个人顺手签了")
    assert result["ok"] is False
    assert result["hard_block"] == HB_SIGNOFF_ROLE
    assert case_status(session, case_id)["status"] != CASE_G1_BOTH_SIGNED


def test_missing_reason_is_refused(session):
    """HB-11：六要素不齐 → 拒绝签核。"""
    case_id = _open(session)
    result = sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                  actor=COST_ACTOR, conclusion=SIGNOFF_AGREE, reason="")
    assert result["ok"] is False
    assert result["hard_block"] == HB_SIGNOFF_FIELDS
    assert "理由" in result["reason"]


def test_single_signoff_cannot_archive(session):
    """HB-6 / R7-B1②：单岗签完不得归档。"""
    case_id = _open(session)
    result = _sign_cost(session, case_id)
    assert result["ok"] is True
    assert result["status"] == CASE_G1_COST_SIGNED
    archive = can_archive(session, case_id)
    assert archive["allowed"] is False
    assert archive["hard_block"] == "HB-6"


def test_unresolved_cross_conflict_blocks_archive(session):
    """R7-B1①：跨闸门冲突无人裁决 → 不得归档。"""
    case_id = _open(session)
    _sign_cost(session, case_id)
    _sign_drug(session, case_id)
    session.flush()
    archive = can_archive(session, case_id)
    assert archive["allowed"] is False
    assert "跨闸门冲突" in archive["reason"]


def test_both_signoffs_plus_cross_resolution_allow_archive(session):
    """R7-B1：两岗签核 + 冲突裁决齐备 → 可归档。"""
    case_id = _open(session)
    _sign_cost(session, case_id)
    _sign_drug(session, case_id)
    _resolve_cross(session, case_id)
    status = case_status(session, case_id)
    assert status["status"] == CASE_G1_BOTH_SIGNED
    assert can_archive(session, case_id)["allowed"] is True


def test_degraded_case_cannot_archive_without_ack(session):
    """R7-B1③：带降级标记的案件未经人工确认不得归档。"""
    case = _case()
    case["lines"][0]["name"] = 123          # 让闸门一抛异常
    result = run_case(case, session=session)
    opened = open_case(session, result, raw_case=case)
    session.flush()
    case_id = opened["case_id"]
    assert result.degradation_flags
    _sign_cost(session, case_id)
    _sign_drug(session, case_id)
    _resolve_cross(session, case_id)
    assert can_archive(session, case_id)["allowed"] is False
    assert acknowledge_degradation(session, case_id, actor=COST_ACTOR,
                                   reason="已人工补核费用侧")["ok"] is True
    assert can_archive(session, case_id)["allowed"] is True


def test_rejection_suspends_the_case(session):
    """一方驳回 → 整件挂起（PRD 8.5 G1_REJECTED）。"""
    case_id = _open(session)
    result = sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                  actor=COST_ACTOR, conclusion=SIGNOFF_REJECT,
                  reason="该明细属于合理用药")
    assert result["status"] == CASE_G1_REJECTED
    assert can_archive(session, case_id)["allowed"] is False


def test_signing_after_rejection_is_blocked(session):
    """R7-B2：驳回后另一岗不能再签（整件挂起有载体）。"""
    case_id = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_REJECT, reason="驳回")
    session.flush()
    result = _sign_drug(session, case_id)
    assert result["ok"] is False
    assert result["hard_block"] == "STATE"


def test_signing_during_appeal_is_blocked(session):
    """R7-B2 / PRD 8.5：申诉期间原结论冻结，不得再签。"""
    from medgate.models import CASE_APPEALED
    case_id = _open(session)
    _sign_cost(session, case_id)
    _sign_drug(session, case_id)
    record_case = session.get.__self__  # noqa: F841  （仅为可读性）
    from medgate.models import CaseRecord
    from sqlalchemy import select
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    record.status = CASE_APPEALED
    session.flush()
    result = _sign_cost(session, case_id)
    assert result["ok"] is False
    assert "冻结" in result["reason"]


def test_reopen_starts_a_new_round(session):
    """R7-B3：驳回 → 退回 → 重提开新一轮，旧签核不参与归档。"""
    case_id = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_REJECT, reason="驳回")
    reopened = reopen_case(session, case_id, reason="医师已修改处方")
    assert reopened["ok"] is True
    assert reopened["round"] == 2
    status = case_status(session, case_id)
    assert status["status"] == CASE_G1_PENDING
    assert status["signoffs"] == []          # 旧轮次不参与当前轮
    assert can_archive(session, case_id)["allowed"] is False


def test_cannot_reopen_case_with_signoffs(session):
    """R7-B3：已签核的件不得被 open_case 直接覆盖卷宗。"""
    case = _case()
    result = run_case(case, session=session)
    case_id = _open(session)
    _sign_cost(session, case_id)
    again = open_case(session, result, raw_case=case)
    assert again["ok"] is False
    assert "reopen_case" in again["reason"]


def test_signoff_record_is_append_only(session):
    """PRD 11.5：签核记录追加写不可改。"""
    case_id = _open(session)
    assert _sign_cost(session, case_id)["ok"] is True
    again = sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                 actor=COST_ACTOR, conclusion=SIGNOFF_REJECT, reason="改主意")
    assert again["ok"] is False


def test_signoff_record_has_six_elements(session):
    """FR-GATE-03：签核记录六要素齐备。"""
    case_id = _open(session)
    _sign_cost(session, case_id)
    status = case_status(session, case_id)
    item = status["signoffs"][0]
    assert item["actor"] and item["role"] and item["conclusion"]
    assert item["reason"] and item["clue_snapshot"]
    assert item["version_triple"]
    assert item["created_at"]


def test_signoff_can_declare_clue_subset(session):
    """R7-Q2：签核人能声明"我只处置这几条线索"。"""
    case_id = _open(session)
    handoff = json.loads(_case_clue_ids(session, case_id))
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_AGREE, reason="只核这一条", covers=[handoff[0]])
    session.flush()
    item = case_status(session, case_id)["signoffs"][0]
    assert json.loads(item["covers"]) == [handoff[0]]


def _case_clue_ids(session, case_id):
    from medgate.models import CaseRecord
    from sqlalchemy import select
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    handoff = json.loads(record.handoff_json or "{}")
    return json.dumps(handoff.get("clue_ids") or [])


def test_escalation_does_not_release_the_case(session):
    """DG-9：升级只是升级，**不放行**。"""
    case_id = _open(session)
    result = escalate(session, case_id, actor=COST_ACTOR,
                      role=ROLE_COST_REVIEWER, reason="超时未签")
    assert result["ok"] is True
    assert can_archive(session, case_id)["allowed"] is False


def test_rejection_notifies_the_other_gate(session):
    """FR-GATE-02：驳回要有"通知另一岗"的出口。"""
    inbox = []
    case = _case()
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion=SIGNOFF_REJECT, reason="驳回", notification_sink=inbox.append)
    session.flush()
    assert inbox and inbox[-1]["type"] == "signoff.rejected"


def test_audit_trail_records_signoff(session):
    """PRD 8.11：签核写审计事件。"""
    case_id = _open(session)
    _sign_cost(session, case_id)
    events = [e["event"] for e in audit_trail(session, case_id)]
    assert EVENT_HUMAN_SIGNED in events
    assert "case.opened" in events


def test_case_service_date_and_triple_are_persisted(session):
    """R7-S5：service_date 与 version_triple 要落库且与版本键一致。"""
    from medgate.models import CaseRecord
    from sqlalchemy import select
    case_id = _open(session)
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    assert record.service_date is not None
    assert record.version_triple
    assert record.version_triple.endswith("@NRDL-2025")
