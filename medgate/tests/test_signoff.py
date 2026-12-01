"""增量 1.11：双岗签核与留痕。

覆盖 PRD FR-GATE-01~05、HB-6（双岗未齐不得归档）、HB-9（角色不符）、
HB-11（签核记录六要素不齐）。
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
from medgate.orchestration.signoff import (
    audit_trail,
    can_archive,
    case_status,
    escalate,
    open_case,
    sign,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"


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
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _open(session):
    case = _case()
    result = run_case(case, session=session)
    record = open_case(session, result, raw_case=case)
    session.flush()
    return record


def test_open_case_enters_pending_signoff(session):
    """受理后进入 G1_PENDING，等待双岗签核。"""
    record = _open(session)
    assert record.status == "G1_PENDING"
    status = case_status(session, record.case_id)
    assert status["found"] is True
    assert {p["gate"] for p in status["pending"]} == {"cost", "drug"}


def test_role_mismatch_is_refused(session):
    """HB-9：签核人角色与闸门要求不符（含代签）→ 拒绝签核。"""
    record = _open(session)
    result = sign(session, record.case_id, gate="cost", role="临床药师",
                  actor="张药师", conclusion="agree", reason="看过")
    assert result["ok"] is False
    assert result["hard_block"] == "HB-9"
    ok = sign(session, record.case_id, gate="cost", role="医保办审核员",
              actor="李医保", conclusion="agree", reason="已核")
    assert ok["ok"] is True


def test_missing_reason_is_refused(session):
    """HB-11：六要素不齐 → 拒绝签核。"""
    record = _open(session)
    result = sign(session, record.case_id, gate="cost", role="医保办审核员",
                  actor="李医保", conclusion="agree", reason="")
    assert result["ok"] is False
    assert result["hard_block"] == "HB-11"
    assert "理由" in result["reason"]


def test_single_signoff_cannot_archive(session):
    """HB-6：单岗签完不得归档。"""
    record = _open(session)
    ok = sign(session, record.case_id, gate="cost", role="医保办审核员",
              actor="李医保", conclusion="agree", reason="费用侧线索已核")
    assert ok["ok"] is True
    assert ok["status"] == "G1_COST_SIGNED"
    archive = can_archive(session, record.case_id)
    assert archive["allowed"] is False
    assert archive["hard_block"] == "HB-6"


def test_both_signoffs_allow_archive(session):
    """双岗齐备 → 可归档。"""
    record = _open(session)
    sign(session, record.case_id, gate="cost", role="医保办审核员",
         actor="李医保", conclusion="agree", reason="费用侧线索已核")
    result = sign(session, record.case_id, gate="drug", role="临床药师",
                  actor="张药师", conclusion="agree", reason="用药侧线索已核")
    assert result["ok"] is True
    assert result["status"] == "G1_BOTH_SIGNED"
    assert can_archive(session, record.case_id)["allowed"] is True


def test_rejection_suspends_the_case(session):
    """一方驳回 → 整件挂起（PRD 8.5 G1_REJECTED）。"""
    record = _open(session)
    result = sign(session, record.case_id, gate="cost", role="医保办审核员",
                  actor="李医保", conclusion="reject", reason="该明细属于超说明书用药")
    assert result["status"] == "G1_REJECTED"
    assert can_archive(session, record.case_id)["allowed"] is False


def test_escalation_does_not_release_the_case(session):
    """DG-9：升级只是升级，**不放行**。"""
    record = _open(session)
    result = escalate(session, record.case_id, actor="李医保",
                      role="医保办审核员", reason="超时未签")
    assert result["ok"] is True
    assert can_archive(session, record.case_id)["allowed"] is False


def test_signoff_record_is_append_only(session):
    """PRD 11.5：签核记录追加写不可改。"""
    record = _open(session)
    sign(session, record.case_id, gate="cost", role="医保办审核员",
         actor="李医保", conclusion="agree", reason="第一次")
    again = sign(session, record.case_id, gate="cost", role="医保办审核员",
                 actor="李医保", conclusion="reject", reason="改主意")
    assert again["ok"] is False


def test_signoff_record_has_six_elements(session):
    """FR-GATE-03：签核记录六要素齐备。"""
    record = _open(session)
    sign(session, record.case_id, gate="cost", role="医保办审核员",
         actor="李医保", conclusion="agree", reason="已核")
    status = case_status(session, record.case_id)
    item = status["signoffs"][0]
    assert item["actor"] and item["role"] and item["conclusion"]
    assert item["reason"] and item["clue_snapshot"]
    assert item["created_at"]


def test_audit_trail_records_signoff(session):
    """PRD 8.11：签核写审计事件。"""
    record = _open(session)
    sign(session, record.case_id, gate="cost", role="医保办审核员",
         actor="李医保", conclusion="agree", reason="已核")
    events = [e["event"] for e in audit_trail(session, record.case_id)]
    assert "human.gate.signed" in events
    assert "case.opened" in events
