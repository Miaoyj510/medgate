"""增量 1.12：申诉复核与六层证据包。

覆盖 PRD FR-APPEAL-01~04、8.9 申诉回环、HB-7（证据包不齐）、HB-10（依据不可复现），
以及第 7 轮评审的 R7-B5 / R7-B6 / S3 / S4。
"""

import json
import shutil
import uuid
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
from medgate.codes import ROLE_CLINICAL_PHARMACIST, ROLE_COST_REVIEWER
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from medgate.models import (
    APPEAL_REPLAY_UNAVAILABLE,
    CASE_APPEALED,
    CASE_G1_SIGNED_OVERRIDE,
    CASE_G2_UPHELD,
    CASE_RULE_FIX,
    AppealSnapshot,
    CaseRecord,
)
from medgate.orchestration import run_case
from medgate.orchestration.appeal import (
    appeal_status,
    build_evidence_pack,
    decide_appeal,
    submit_appeal,
)
from medgate.orchestration.signoff import open_case, register_signer, sign

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
COST_ACTOR = "李医保"
DRUG_ACTOR = "张药师"
# 复议人（R10-B7③）：处理人必须是**原签核人之外**的同岗人员（回避），
# 且角色来自资格表 —— 因此需要登记第二个医保办 / 药师。
REVIEW_COST_ACTOR = "赵医保"
REVIEW_DRUG_ACTOR = "孙药师"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'appeal.db'}")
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
            register_signer(s, REVIEW_COST_ACTOR, ROLE_COST_REVIEWER)
            register_signer(s, REVIEW_DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _signed_case(session, subject="fee_line"):
    """走完编排 → 受理 → 双岗签核，返回 (案件号, 线索 id, 该线索的复议角色)。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor=COST_ACTOR, conclusion="agree", reason="费用侧线索已核")
    sign(session, case_id, gate="drug", role=ROLE_CLINICAL_PHARMACIST,
         actor=DRUG_ACTOR, conclusion="agree", reason="用药侧线索已核")
    session.flush()
    wanted = {"fee_line": "fee_line", "prescription": "prescription",
              "drug_pair": "drug_pair"}[subject]
    clue = next((c for c in result.clues if c["subject_type"] == wanted), None)
    if clue is None:
        pytest.skip(f"样本案件没有 {wanted} 类线索")
    role = {"fee_line": ROLE_COST_REVIEWER,
            "prescription": ROLE_CLINICAL_PHARMACIST,
            "drug_pair": ROLE_CLINICAL_PHARMACIST}[subject]
    return case_id, f"{clue['subject_type']}:{clue['subject_ref']}", role


def _appeal(session, subject="fee_line"):
    case_id, clue_id, role = _signed_case(session, subject)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role=role, reason="该用药有临床必要性",
                              expected_action="撤销线索")
    assert submitted["ok"] is True, submitted
    return case_id, submitted["appeal_id"], role


def test_appeal_requires_reason_and_expected_action(session):
    """FR-APPEAL-01：申诉理由与期望处置强制填写。"""
    case_id, clue_id, role = _signed_case(session)
    result = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                           appellant_role=role, reason="", expected_action="撤销线索")
    assert result["ok"] is False
    assert "必填" in result["reason"]


def test_submit_appeal_moves_case_to_appealed(session):
    """A1：申诉锚定到具体线索，案件进入 APPEALED。"""
    case_id, clue_id, role = _signed_case(session)
    submit_appeal(session, case_id=case_id, clue_id=clue_id, appellant_role=role,
                  reason="有临床必要性", expected_action="撤销线索")
    record = session.scalars(select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    assert record.status == CASE_APPEALED


def test_appeal_rejects_clue_not_in_case(session):
    """R7-S3：不存在的线索要当场拒掉，不要伪装成数据缺口。"""
    case_id, _clue_id, role = _signed_case(session)
    result = submit_appeal(session, case_id=case_id, clue_id="fee_line:不存在",
                           appellant_role=role, reason="理由",
                           expected_action="撤销线索")
    assert result["ok"] is False
    assert "不在此案件内" in result["reason"]


def test_evidence_pack_has_six_layers(session):
    """A3 / FR-APPEAL-03：六层证据包齐备。"""
    _case_id, appeal_id, _role = _appeal(session)
    pack = build_evidence_pack(session, appeal_id)
    assert pack["ok"] is True, pack
    assert pack["missing_layers"] == []
    assert set(pack["layers"]) == {
        "原始记录", "编码", "目录条目", "规则条款", "判定链路", "人工签核轨迹",
    }
    assert pack["layers"]["人工签核轨迹"]
    assert pack["layers"]["目录条目"]["entries"]
    assert pack["layers"]["判定链路"]["clue_ids"]


def test_prescription_clue_can_appeal(session):
    """R7-B5：用药侧线索也要能申诉（『编码』层按主体类型分支）。"""
    _case_id, appeal_id, _role = _appeal(session, "prescription")
    pack = build_evidence_pack(session, appeal_id)
    assert pack["ok"] is True, pack
    assert "编码" not in pack["missing_layers"]
    assert pack["layers"]["编码"]["prescription"] is not None
    assert pack["layers"]["编码"]["chain"]


def test_pack_reads_snapshot_not_live_tables(session):
    """R7-B6：证据包只读快照，申诉之后的补签不得混进证据包。"""
    case_id, appeal_id, role = _appeal(session)
    sign(session, case_id, gate="cross", role=role,
         actor=COST_ACTOR if role == ROLE_COST_REVIEWER else DRUG_ACTOR,
         conclusion="agree", reason="申诉后又补签一次")
    session.flush()
    pack = build_evidence_pack(session, appeal_id)
    assert pack["ok"] is True
    gates = {row["gate"] for row in pack["layers"]["人工签核轨迹"]}
    assert "cross" not in gates


def test_missing_evidence_version_degrades_to_human(session):
    """R7-B6：换版后旧目录条目被删 → 依据不可复现（HB-10 的真触发）。"""
    from medgate.models import CatalogEntry
    case_id, appeal_id, _role = _appeal(session)
    for row in session.scalars(select(CatalogEntry)).all():
        session.delete(row)
    session.flush()
    pack = build_evidence_pack(session, appeal_id)
    assert pack["ok"] is False
    assert pack["hard_block"] == "HB-10"
    assert appeal_status(session, appeal_id)["status"] == APPEAL_REPLAY_UNAVAILABLE


def test_missing_snapshot_row_also_degrades(session):
    """快照行本身丢失同样按 HB-10 处理。"""
    case_id, appeal_id, _role = _appeal(session)
    for row in session.scalars(
            select(AppealSnapshot).where(AppealSnapshot.case_id == case_id)).all():
        session.delete(row)
    session.flush()
    pack = build_evidence_pack(session, appeal_id)
    assert pack["ok"] is False
    assert pack["hard_block"] == "HB-10"


def test_incomplete_pack_blocks_review(session):
    """HB-7：双岗还没签就申诉 → 证据包缺「人工签核轨迹」→ 不得进入复议。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
    submitted = submit_appeal(session, case_id=case_id,
                              clue_id=f"fee_line:{clue['subject_ref']}",
                              appellant_role=ROLE_COST_REVIEWER, reason="理由",
                              expected_action="撤销线索")
    assert submitted["ok"] is True
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is False
    assert "人工签核轨迹" in pack["missing_layers"]
    decision = decide_appeal(session, submitted["appeal_id"], decision="维持",
                             decided_by="张药师", decided_role=ROLE_COST_REVIEWER,
                             reason="维持原判")
    assert decision["ok"] is False
    assert decision["hard_block"] == "HB-7"


def test_undecided_before_pack_is_refused(session):
    """证据包未就绪就下结论 → 拒绝。"""
    _case_id, appeal_id, role = _appeal(session)
    decision = decide_appeal(session, appeal_id, decision="维持",
                             decided_by="李医保", decided_role=role, reason="还没组包")
    assert decision["ok"] is False
    assert decision["hard_block"] == "HB-7"


def test_four_decisions_map_to_case_status(session):
    """FR-APPEAL-04：四类结论。"""
    from medgate.orchestration.signoff import audit_trail  # noqa: F401
    case_id, appeal_id, role = _appeal(session)
    build_evidence_pack(session, appeal_id)
    result = decide_appeal(session, appeal_id, decision="撤销线索",
                           decided_by=(REVIEW_DRUG_ACTOR if role == ROLE_CLINICAL_PHARMACIST
                                       else REVIEW_COST_ACTOR),
                           decided_role=role, reason="临床必要性成立")
    assert result["ok"] is True
    assert result["case_status"] == CASE_G1_SIGNED_OVERRIDE


def test_upheld_decision_keeps_clue(session):
    """「维持」→ 案件进入 G2_UPHELD。"""
    _case_id, appeal_id, role = _appeal(session)
    build_evidence_pack(session, appeal_id)
    result = decide_appeal(session, appeal_id, decision="维持",
                           decided_by=REVIEW_COST_ACTOR, decided_role=role, reason="原判成立")
    assert result["ok"] is True
    assert result["case_status"] == CASE_G2_UPHELD


def test_wrong_review_role_is_refused(session):
    """R7-S4：复议角色必须与线索主体对口。"""
    _case_id, appeal_id, role = _appeal(session)
    build_evidence_pack(session, appeal_id)
    wrong = (ROLE_COST_REVIEWER if role == ROLE_CLINICAL_PHARMACIST
             else ROLE_CLINICAL_PHARMACIST)
    result = decide_appeal(session, appeal_id, decision="维持",
                           decided_by="王 whoever", decided_role=wrong, reason="我路过的")
    assert result["ok"] is False
    assert result["hard_block"] == "HB-9"


def test_rule_fix_does_not_publish_automatically(session):
    """FR-RULE-02 / A6：修正规则只登记，不自动发布。"""
    from medgate.orchestration.signoff import audit_trail

    case_id, appeal_id, role = _appeal(session)
    build_evidence_pack(session, appeal_id)
    decide_appeal(session, appeal_id, decision="修正规则",
                  decided_by=REVIEW_COST_ACTOR, decided_role=role, reason="规则有误")
    decided = [e for e in audit_trail(session, case_id)
               if e["event"] == "appeal.decided"][0]
    assert decided["payload"]["rule_fix_published"] is False
    assert decided["payload"]["snapshot_id"]
    record = session.scalars(select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    assert record.status == CASE_RULE_FIX
