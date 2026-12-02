"""增量 1.18：人工侧尾账（FR-GATE-02/04/05、FR-APPEAL-03/04/05）。

  FR-GATE-02 双岗签核的**双向提醒**：驳回要通知另一方，签完要告诉对方还有待办
  FR-GATE-04 案件回放：按任意时点重建规则版本 / 目录版本 / 签核轨迹
  FR-GATE-05 签核超时 → 升级**但不放行**（DG-9）
  FR-APPEAL-03 证据包六层内容补厚（目录条目含限价与甲乙类；编码层含映射链）
  FR-APPEAL-04 「撤销线索」要真正落到卷宗，界面不再把它当现行线索
  FR-APPEAL-05 申诉结果回流规则迭代看板，与误报清单共享口径
"""

import json
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from medgate import config, db
from medgate.codes import ROLE_CLINICAL_PHARMACIST, ROLE_COST_REVIEWER
from medgate.orchestration import run_case
from medgate.orchestration.appeal import (
    appeal_status,
    build_evidence_pack,
    decide_appeal,
    submit_appeal,
)
from medgate.orchestration.signoff import (
    can_archive,
    case_status,
    dispatch_notifications,
    notifications_for,
    open_case,
    register_signer,
    replay_case,
    scan_overdue_signoffs,
    sign,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
COST_ACTOR = "李医保"
DRUG_ACTOR = "张药师"
# 复议人（R10-B7③）：处理人不得是原签核人 → 需要第二个医保办
REVIEW_ACTOR = "赵医保"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fr18.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            from medgate.catalog.importer import (
                import_aliases, import_catalog, import_codes,
                import_price_standards, import_scope_elements,
            )
            from medgate.coding.importer import import_code_links
            from medgate.drugs import (
                import_ddi_libraries, import_ddi_rules, import_ddi_scope,
                import_drug_labels,
            )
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
            register_signer(s, REVIEW_ACTOR, ROLE_COST_REVIEWER)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _open(session, *, sign_both: bool = False):
    case = _case()
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    if sign_both:
        sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
             conclusion="agree", reason="费用侧已核")
        sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
             actor=DRUG_ACTOR, conclusion="agree", reason="用药侧已核")
        session.flush()
    return case_id, result


# ---------------------------------------------------------------- FR-GATE-02


def test_rejection_notifies_the_other_gate(session):
    """一方驳回 → 另一方要收到通知（FR-GATE-02）。"""
    case_id, _ = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion="reject", reason="该明细属合理用药")
    session.flush()
    notes = notifications_for(session, case_id)
    rejected = [n for n in notes if n["kind"] == "rejected"]
    assert rejected
    assert rejected[0]["recipient_role"] == ROLE_CLINICAL_PHARMACIST


def test_signing_notifies_the_pending_side(session):
    """签完一侧 → 另一侧收到待办通知。"""
    case_id, _ = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion="agree", reason="费用侧已核")
    session.flush()
    pending = [n for n in notifications_for(session, case_id) if n["kind"] == "pending"]
    assert pending
    assert any(n["recipient_role"] == ROLE_CLINICAL_PHARMACIST for n in pending)


def test_notifications_are_dispatched_only_with_a_channel(session):
    """没挂通知通道时不算投递成功。"""
    case_id, _ = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion="reject", reason="驳回")
    session.flush()
    without = dispatch_notifications(session)
    assert without["delivered"] == 0
    assert without["pending"] >= 1
    sent = []
    with_sink = dispatch_notifications(session, sent.append)
    assert with_sink["delivered"] >= 1
    assert sent


# ---------------------------------------------------------------- FR-GATE-05


def test_overdue_scan_escalates_but_does_not_release(session):
    """DG-9 / FR-GATE-05：超时升级但**不放行**。"""
    case_id, _ = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion="agree", reason="费用侧已核")
    session.flush()
    # 把待办到期时间拨到过去
    from medgate.models import CaseRecord
    from sqlalchemy import select
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    record.pending_actions_json = json.dumps([
        {"gate": "drug", "role": ROLE_CLINICAL_PHARMACIST,
         "due_at": (datetime.now() - timedelta(days=3)).isoformat(),
         "action": "签核"},
    ])
    session.flush()
    report = scan_overdue_signoffs(session, grace_hours=24)
    assert report["overdue_count"] == 1
    # 升级但**不放行**：仍待另一岗签核，不得归档
    status = case_status(session, case_id)
    assert status["status"] != "G1_BOTH_SIGNED"
    assert {"drug"} <= {p["gate"] for p in status["pending"]}
    assert can_archive(session, case_id)["allowed"] is False
    assert record.escalated_at is not None


# ---------------------------------------------------------------- FR-GATE-04


def test_replay_reconstructs_the_case_at_a_point_in_time(session):
    """案件回放：重建当时的版本键、规则发布与签核轨迹（FR-GATE-04）。"""
    case_id, _ = _open(session)
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER, actor=COST_ACTOR,
         conclusion="agree", reason="费用侧已核")
    session.flush()
    replay = replay_case(session, case_id)
    assert replay["found"] is True
    assert replay["version_key"]["catalog_version"] == "NRDL-2025"
    assert replay["version_triple"].endswith("@NRDL-2025")
    assert len(replay["signoffs"]) == 1
    assert replay["audit_trail"]
    # 回放到更早的时点：签核轨迹为空
    earlier = replay_case(session, case_id, at=datetime.now() - timedelta(days=1))
    assert earlier["signoffs"] == []


# ---------------------------------------------------------------- FR-APPEAL-03


def test_evidence_pack_layers_are_thicker(session):
    """证据包的目录条目层与编码层要能支撑回放（FR-APPEAL-03）。"""
    case_id, result = _open(session, sign_both=True)
    clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
    submitted = submit_appeal(
        session, case_id=case_id, clue_id=f"fee_line:{clue['subject_ref']}",
        appellant_role=ROLE_COST_REVIEWER, reason="合理用药",
        expected_action="撤销线索")
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is True, pack.get("missing_layers")
    entries = pack["layers"]["目录条目"]["entries"]
    assert entries
    assert "limit_prices" in entries[0] and "class_flag" in entries[0]
    assert pack["layers"]["编码"]["mapping"]["local_code"]


# ---------------------------------------------------------------- FR-APPEAL-04


def test_withdrawn_clue_is_removed_from_active_clues(session):
    """撤销线索要真正落到卷宗：不再作为现行线索展示（FR-APPEAL-04）。"""
    case_id, result = _open(session, sign_both=True)
    clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
    submitted = submit_appeal(
        session, case_id=case_id, clue_id=f"fee_line:{clue['subject_ref']}",
        appellant_role=ROLE_COST_REVIEWER, reason="合理用药",
        expected_action="撤销线索")
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is True, pack.get("missing_layers")
    decided = decide_appeal(
        session, submitted["appeal_id"], decision="撤销线索",
        decided_by=REVIEW_ACTOR, decided_role=ROLE_COST_REVIEWER, reason="临床必要性成立")
    assert decided["ok"] is True
    again = run_case(_case(), session=session)
    refs = [f"{c['subject_type']}:{c['subject_ref']}" for c in again.clues]
    assert f"fee_line:{clue['subject_ref']}" not in refs
    status = appeal_status(session, submitted["appeal_id"])
    assert status["status"] == "decided"


# ---------------------------------------------------------------- FR-APPEAL-05


def test_rule_iteration_board_joins_appeals(session):
    """申诉结果回流规则迭代看板（FR-APPEAL-05）。"""
    from medgate.rules import rule_iteration_board

    case_id, result = _open(session, sign_both=True)
    clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
    submitted = submit_appeal(
        session, case_id=case_id, clue_id=f"fee_line:{clue['subject_ref']}",
        appellant_role=ROLE_COST_REVIEWER, reason="合理用药",
        expected_action="撤销线索")
    build_evidence_pack(session, submitted["appeal_id"])
    decide_appeal(session, submitted["appeal_id"], decision="撤销线索",
                  decided_by=REVIEW_ACTOR, decided_role=ROLE_COST_REVIEWER,
                  reason="临床必要性成立")
    session.flush()
    board = rule_iteration_board(session)
    assert board["rules"]
    total_appeals = sum(r["appeals"] for r in board["rules"])
    assert total_appeals >= 1
    withdrawn = sum(r["appeals_withdrawn"] for r in board["rules"])
    assert withdrawn >= 1
