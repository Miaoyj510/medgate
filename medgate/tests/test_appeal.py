"""增量 1.12：申诉复核与六层证据包。

覆盖 PRD FR-APPEAL-01~05、8.9 申诉回环、HB-7（证据包不齐）、HB-10（依据不可复现）。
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
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from medgate.models import AppealSnapshot
from medgate.orchestration import run_case
from medgate.orchestration.appeal import (
    appeal_status,
    build_evidence_pack,
    decide_appeal,
    submit_appeal,
)
from medgate.orchestration.signoff import open_case, sign

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"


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
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _signed_case(session):
    """走完编排 → 受理 → 双岗签核，返回 (案件号, 一条费用侧线索 id)。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = run_case(case, session=session)
    record = open_case(session, result, raw_case=case)
    session.flush()
    sign(session, record.case_id, gate="cost", role="医保办审核员",
         actor="李医保", conclusion="agree", reason="费用侧线索已核")
    sign(session, record.case_id, gate="drug", role="临床药师",
         actor="张药师", conclusion="agree", reason="用药侧线索已核")
    session.flush()
    clue_id = next(c for c in result.clues if c["subject_type"] == "fee_line")
    return record.case_id, f"fee_line:{clue_id['subject_ref']}", result


def test_appeal_requires_reason_and_expected_action(session):
    """FR-APPEAL-01：申诉理由与期望处置强制填写。"""
    case_id, clue_id, _ = _signed_case(session)
    result = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                           appellant_role="临床药师", reason="", expected_action="撤销线索")
    assert result["ok"] is False
    assert "必填" in result["reason"]


def test_submit_appeal_moves_case_to_appealed(session):
    """A1：申诉锚定到具体线索，案件进入 APPEALED（原结论冻结）。"""
    case_id, clue_id, _ = _signed_case(session)
    result = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                           appellant_role="临床药师", reason="该用药有临床必要性",
                           expected_action="撤销线索")
    assert result["ok"] is True
    from medgate.models import CaseRecord
    from sqlalchemy import select
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)).one()
    assert record.status == "APPEALED"


def test_evidence_pack_has_six_layers(session):
    """A3 / FR-APPEAL-03：六层证据包齐备。"""
    case_id, clue_id, _ = _signed_case(session)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role="临床药师", reason="理由",
                              expected_action="撤销线索")
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is True
    assert pack["missing_layers"] == []
    assert set(pack["layers"]) == {
        "原始记录", "编码", "目录条目", "规则条款", "判定链路", "人工签核轨迹",
    }
    assert pack["layers"]["人工签核轨迹"]


def test_evidence_pack_missing_layer_blocks_review(session):
    """HB-7：证据包六层不齐 → 不得进入复议。"""
    case_id, clue_id, _ = _signed_case(session)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role="临床药师", reason="理由",
                              expected_action="撤销线索")
    # 拆掉签核轨迹这一层 → 证据包不齐
    from medgate.models import SignoffRecord
    from sqlalchemy import select
    for row in session.scalars(
            select(SignoffRecord).where(SignoffRecord.case_id == case_id)).all():
        session.delete(row)
    session.flush()
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is False
    assert "人工签核轨迹" in pack["missing_layers"]
    decision = decide_appeal(session, submitted["appeal_id"], decision="维持",
                             decided_by="张药师", decided_role="临床药师", reason="维持原判")
    assert decision["ok"] is False
    assert decision["hard_block"] == "HB-7"


def test_unavailable_snapshot_degrades_to_human(session):
    """HB-10 / DG-8：快照不可用 → 依据不可复现，转人工，不得用最新版重算。"""
    case_id, clue_id, _ = _signed_case(session)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role="临床药师", reason="理由",
                              expected_action="撤销线索")
    for row in session.scalars(
            select(AppealSnapshot).where(AppealSnapshot.case_id == case_id)).all():
        session.delete(row)
    session.flush()
    pack = build_evidence_pack(session, submitted["appeal_id"])
    assert pack["ok"] is False
    assert pack["hard_block"] == "HB-10"
    status = appeal_status(session, submitted["appeal_id"])
    assert status["status"] == "replay_unavailable"


def test_four_decisions_map_to_case_status(session):
    """FR-APPEAL-04：四类结论。"""
    case_id, clue_id, _ = _signed_case(session)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role="临床药师", reason="理由",
                              expected_action="撤销线索")
    build_evidence_pack(session, submitted["appeal_id"])
    result = decide_appeal(session, submitted["appeal_id"], decision="撤销线索",
                            decided_by="张药师", decided_role="临床药师", reason="临床必要")
    assert result["ok"] is True
    assert result["decision"] == "撤销线索"
    assert result["case_status"] == "G1_SIGNED_OVERRIDE"


def test_rule_fix_does_not_publish_automatically(session):
    """FR-RULE-02 / A6：修正规则只登记，不自动发布。"""
    from medgate.orchestration.signoff import audit_trail

    case_id, clue_id, _ = _signed_case(session)
    submitted = submit_appeal(session, case_id=case_id, clue_id=clue_id,
                              appellant_role="临床药师", reason="规则写错了",
                              expected_action="修正规则")
    build_evidence_pack(session, submitted["appeal_id"])
    decide_appeal(session, submitted["appeal_id"], decision="修正规则",
                  decided_by="规则维护岗", decided_role="规则维护岗", reason="规则有误")
    decided = [e for e in audit_trail(session, case_id)
               if e["event"] == "appeal.decided"][0]
    assert decided["payload"]["rule_fix_published"] is False
