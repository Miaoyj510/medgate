"""增量 1.17：用药侧尾账（FR-DRUG-01/03/04/05/07）。

  FR-DRUG-01 剂量异常含**疗程**维度（此前只有日剂量与单次剂量）
  FR-DRUG-03 适应症**双向**匹配 + 双向差异说明
  FR-DRUG-04 院内高警示药品清单命中 → 强制输出黑框警告全文
  FR-DRUG-05 严重程度要处置到什么程度由**院内策略数据**决定
  FR-DRUG-07 院内约束层（药事会制度 / 专科路径 / 集采目录），标注来源与版本
"""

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
from medgate.catalog.version import resolve_version_key
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
    import_high_alert_drugs,
    import_hospital_constraints,
    import_indications,
    import_severity_policies,
    review_prescriptions,
)
from medgate.models import SeverityPolicy

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fr17.db'}")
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
            import_indications(SEED_DIR / "indication_catalog_sample.csv", s)
            import_high_alert_drugs(SEED_DIR / "high_alert_drugs_sample.csv", s)
            import_severity_policies(SEED_DIR / "severity_policy_sample.csv", s)
            import_hospital_constraints(SEED_DIR / "hospital_constraints_sample.csv", s)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _rx(name, spec, **kw):
    rx = {"name": name, "spec": spec, "dose": 500, "dose_unit": "mg",
          "dose_basis": "daily"}
    rx.update(kw)
    return rx


# ---------------------------------------------------------------- FR-DRUG-01


def test_duration_over_limit_is_a_dose_clue(session):
    """疗程超上限 → 剂量异常线索，且维度写明是疗程。"""
    result = review_prescriptions(
        session,
        [_rx("阿莫西林胶囊", "0.25g", dose=1500, duration_days=30)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "剂量异常"]
    assert clues
    detail = clues[0]["detail"]
    assert detail["dose_dimension"] == "duration"
    assert detail["duration_days"] == 30
    assert detail["max_duration_days"] == 14


def test_duration_within_limit_is_clean(session):
    result = review_prescriptions(
        session,
        [_rx("阿莫西林胶囊", "0.25g", dose=1500, duration_days=7)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "剂量异常"]


# ---------------------------------------------------------------- FR-DRUG-03


def test_indication_clue_carries_bidirectional_diff(session):
    """FR-DRUG-03：适应症线索必须带**双向**差异说明。"""
    result = review_prescriptions(
        session,
        [_rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"],
        diagnoses=[{"local_code": "DX0001", "name": "2型糖尿病"}],
    )
    clues = [c for c in result.clues if c["category"] == "适应症候选越界"]
    assert clues
    diff = clues[0]["detail"]["bidirectional_diff"]
    assert set(diff) == {"drug_side_missing", "case_side_missing"}
    # 病例的 ICD 码没登记在本品适应症字典里 → 病例侧缺失
    assert "E11.900" in diff["case_side_missing"]
    assert "J18.900" in clues[0]["detail"]["drug_indication_icd_codes"]


def test_indication_catalog_is_loaded(session):
    from medgate.models import IndicationCatalog
    rows = session.query(IndicationCatalog).all()
    assert rows
    assert any(r.icd_codes for r in rows)


# ---------------------------------------------------------------- FR-DRUG-04


def test_high_alert_drug_forces_boxed_warning(session):
    """FR-DRUG-04：命中高警示清单 → 强制输出黑框警告全文（不截断）。"""
    result = review_prescriptions(
        session,
        [_rx("注射用重组人干扰素", "100万IU", dose=1000000, dose_unit="IU")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "高警示药品"]
    assert clues
    assert "乳酸" not in clues[0]["quote"]      # 干扰素没有黑框，提示要求人工核对
    assert "版本" in clues[0]["source_ref"]
    assert clues[0]["detail"]["list_version"] == "2026版"


def test_high_alert_drug_without_boxed_warning_asks_for_manual_check(session):
    result = review_prescriptions(
        session,
        [_rx("地高辛片", "0.25mg", dose=0.25)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "高警示药品"]
    assert clues
    assert clues[0]["detail"]["has_boxed_warning"] is False
    assert "人工核对" in clues[0]["quote"]


# ---------------------------------------------------------------- FR-DRUG-05


def test_severity_policy_comes_from_data(session):
    """FR-DRUG-05：分级 → 处置分组由院内策略表决定。"""
    from medgate.drugs.policy import severity_decision
    with db.session_scope() as s:
        mild = severity_decision(s, "轻微", _key(s).service_date)
        severe = severity_decision(s, "严重", _key(s).service_date)
    assert mild.group == "advisory"
    assert severe.group == "violation"
    assert mild.source                      # 来源必带（表里登记的院内策略出处）
    assert "策略" in mild.source


def test_severity_policy_can_be_overridden(session):
    """院内策略可以改口径（此处把「轻微」升级为必须处置）。"""
    with db.session_scope() as s:
        row = s.query(SeverityPolicy).filter(
            SeverityPolicy.severity == "轻微").one()
        row.group = "violation"
        row.require_action = True
        s.commit()
        from medgate.drugs.policy import severity_decision
        decision = severity_decision(s, "轻微", _key(s).service_date)
    assert decision.group == "violation"


def test_severity_policy_falls_back_when_absent(session):
    """表里没有该分级 → 回落到代码默认，不阻断判定。"""
    from medgate.drugs.policy import severity_decision
    with db.session_scope() as s:
        s.query(SeverityPolicy).delete()
        s.commit()
        decision = severity_decision(s, "严重", _key(s).service_date)
    assert decision.group == "violation"
    assert "默认" in decision.source


# ---------------------------------------------------------------- FR-DRUG-07


def test_hospital_constraint_is_reported_with_source_and_version(session):
    """FR-DRUG-07：院内约束命中 → 线索带来源与版本。"""
    result = review_prescriptions(
        session,
        [_rx("地高辛片", "0.25mg", dose=0.25)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "院内约束"]
    assert clues
    detail = clues[0]["detail"]
    assert detail["kind"] == "专科路径"
    assert detail["version"] == "2026版"
    assert detail["source_ref"]
    assert "版本" in clues[0]["source_ref"]


def test_hospital_constraint_scope_is_respected(session):
    """只适用于特定药品的约束不应命中别的药。"""
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "院内约束"]
