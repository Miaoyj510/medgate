"""用药侧（闸门二）：说明书结构化 + 禁忌 / 剂量 / 黑框 / 适应症候选。

覆盖第 5 轮评审 R5-B1~B5 的整改语义。
"""

import json
import shutil
import uuid
from decimal import Decimal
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
    review_prescriptions,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "prescription_case_sample.json"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'drugs.db'}")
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
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def test_label_missing_is_undetermined_not_ok(session):
    """说明书缺失 = 未判定，不是"没发现问题"；且只进治理待办，不进临床线索。"""
    case = _case()
    case["prescriptions"] = [{"name": "某未收录药品", "spec": "1g", "dose": 1,
                               "dose_unit": "mg", "dose_basis": "daily"}]
    result = review_prescriptions(session, case["prescriptions"], _key(session),
                                  allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["covered"] is False
    assert item["states"]["label"] == "missing"
    assert item["clues"] == []                      # 数据缺口不是临床线索（R5-Q1）
    assert any("说明书缺失" in g["category"] for g in result.governance_backlog)


def test_contraindication_hit(session):
    """过敏史命中说明书过敏原关键词 → 配伍禁忌线索。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                  allergies=case["allergies"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "hit"
    clue = [c for c in item["clues"] if c["category"] == "配伍禁忌"][0]
    assert "碘造影剂" in clue["detail"]["allergens"]
    assert clue["group"] == "violation"


def test_no_allergy_data_is_undetermined_not_ok(session):
    """R5-B1：没有过敏史 = 未判定，不得记成"禁忌无问题"。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                  allergies=None, diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "no_allergy_data"
    assert item["covered"] is False
    assert any("过敏史" in r for r in item["undetermined_reasons"])


def test_no_keywords_is_undetermined_and_goes_to_backlog(session):
    """R5-B1：说明书没登记过敏原关键词 → 未判定 + 治理待办。"""
    case = _case()
    from medgate.models import DrugLabel
    label = session.query(DrugLabel).filter(
        DrugLabel.generic_name == "阿莫西林胶囊").one()
    label.allergen_keywords = None
    session.flush()
    result = review_prescriptions(session, [case["prescriptions"][2]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "no_keywords"
    assert item["covered"] is False
    assert any("过敏原关键词" in g["category"] for g in result.governance_backlog)


def test_dose_over_limit(session):
    """日总量超过说明书每日最大剂量 → 剂量异常。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][1]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "over"
    clue = [c for c in item["clues"] if c["category"] == "剂量异常"][0]
    assert clue["detail"]["dose_basis"] == "daily"
    assert Decimal(clue["detail"]["limit"]) == Decimal("2000")


def test_single_dose_times_frequency_is_daily_total(session):
    """R5-B4：单次剂量 × 频次 = 日总量，超过上限才判超限。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][3]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "over"
    clue = [c for c in item["clues"] if c["category"] == "剂量异常"][0]
    assert Decimal(clue["detail"]["compare_value"]) == Decimal("1")
    assert Decimal(clue["detail"]["limit"]) == Decimal("0.5")


def test_missing_dose_basis_is_undetermined(session):
    """R5-B4：缺剂量口径不猜 → 未判定。"""
    case = _case()
    rx = dict(case["prescriptions"][0])
    rx.pop("dose_basis")
    result = review_prescriptions(session, [rx], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "unknown"
    assert any("剂量口径" in r for r in item["undetermined_reasons"])


def test_dose_within_limit_is_ok(session):
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "ok"


def test_dose_unit_alias_is_normalized(session):
    """R5-Q2：MG / 毫克 / mg 是别名，归一后可比较。"""
    case = _case()
    rx = dict(case["prescriptions"][0])
    rx["dose_unit"] = "毫克"
    result = review_prescriptions(session, [rx], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    assert result.prescriptions[0]["states"]["dose"] == "ok"


def test_dose_unit_conversion_is_refused(session):
    """R5-Q2：g ↔ mg 是换算不是别名 → 不可比 → 未判定 + 治理待办。"""
    case = _case()
    rx = dict(case["prescriptions"][0])
    rx["dose_unit"] = "g"
    rx["dose"] = 0.5
    result = review_prescriptions(session, [rx], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "unknown"
    assert any("剂量单位不可比" in g["category"] for g in result.governance_backlog)


def test_spec_mismatch_does_not_fall_back(session):
    """R5-B2：规格对不上不得回落到别的规格。"""
    case = _case()
    rx = dict(case["prescriptions"][0])
    rx["spec"] = "0.125g"
    result = review_prescriptions(session, [rx], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["label"] == "spec_unmatched"
    assert item["covered"] is False
    assert any("规格" in g["category"] for g in result.governance_backlog)


def test_alias_name_resolves_to_label(session):
    """R5-B5：商品名「格华止」要能归一到二甲双胍缓释片的说明书。"""
    case = _case()
    rx = dict(case["prescriptions"][0])
    rx["name"] = "格华止"
    rx["spec"] = None
    rx["dosage_form"] = None
    result = review_prescriptions(session, [rx], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["label"] == "ok"
    assert item["generic_name"] == "二甲双胍缓释片"


def test_boxed_warning_is_a_hint_not_a_violation(session):
    """黑框警告是提示（advisory），不是违规。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    hints = [c for c in result.prescriptions[0]["clues"] if c["category"] == "说明书提示"]
    assert hints and hints[0]["group"] == "advisory"
    assert hints[0]["confidence"] < 0.9


def test_indication_candidate_is_not_a_conclusion(session):
    """适应症越界只出候选线索，不作结论。"""
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][2]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    clue = [c for c in result.prescriptions[0]["clues"]
            if c["category"] == "适应症候选越界"][0]
    assert clue["group"] == "candidate"
    assert clue["confidence"] <= 0.5
    assert clue["undetermined_reason"]


def test_indication_matched_produces_no_clue(session):
    case = _case()
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    assert result.prescriptions[0]["states"]["indication"] == "matched"
    assert not [c for c in result.prescriptions[0]["clues"]
                if c["category"] == "适应症候选越界"]


def test_coverage_split_and_check_matrix(session):
    """R5-Q5：覆盖率四拆 + 每条判定线的判定矩阵。"""
    case = _case()
    result = review_prescriptions(session, case["prescriptions"], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    cov = result.coverage
    assert cov["total_prescriptions"] == 4
    assert cov["covered_prescriptions"] == 4
    assert cov["undetermined_prescriptions"] == 0
    assert cov["check_matrix"]["dose"]["determined"] == 4
    assert cov["violation_clues"] >= 1
    assert cov["candidate_clues"] >= 1


def test_rx_ref_and_subject_keys(session):
    """R5-S3：每张处方有 rx_ref，线索带主体键。"""
    case = _case()
    result = review_prescriptions(session, case["prescriptions"], _key(session),
                                  allergies=["青霉素"], diagnoses=case["diagnoses"])
    refs = [item["rx_ref"] for item in result.prescriptions]
    assert refs == ["RX1", "RX2", "RX3", "RX4"]
    for clue in result.clues:
        assert clue["subject_type"] in {"prescription", "drug_pair"}
        if clue["subject_type"] == "prescription":
            assert clue["subject_ref"] in refs
