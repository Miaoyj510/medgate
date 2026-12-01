"""增量 1.8：药品说明书结构化 + 禁忌/剂量/黑框/适应症候选。"""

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
from medgate.catalog.version import resolve_version_key
from medgate.coding.importer import import_code_links
from medgate.drugs import import_drug_labels, review_prescriptions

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
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def test_label_missing_is_undetermined_not_ok(session):
    """说明书缺失 = 未判定，不是"没发现问题"。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    case["prescriptions"] = [{"name": "某未收录药品", "spec": "1g", "dose": 1, "dose_unit": "mg"}]
    result = review_prescriptions(session, case["prescriptions"], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["covered"] is False
    assert item["states"]["label"] == "missing"
    assert item["clues"][0]["category"] == "说明书缺失"
    assert result.coverage["undetermined_prescriptions"] == 1


def test_contraindication_hit(session):
    """过敏史命中说明书过敏原关键词 → 配伍禁忌线索。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                 allergies=case["allergies"], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "hit"
    clue = [c for c in item["clues"] if c["category"] == "配伍禁忌"][0]
    assert "碘造影剂" in clue["detail"]["allergens"]
    assert clue["source_ref"].startswith("drug_label.contraindications")


def test_dose_over_limit(session):
    """剂量超过说明书上限 → 剂量异常线索。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, [case["prescriptions"][1]], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "over"
    clue = [c for c in item["clues"] if c["category"] == "剂量异常"][0]
    assert clue["detail"]["max_dose_per_day"] == "2000.0000"
    assert item["covered"] is True      # 已判定（有线索也算判定完成）


def test_dose_within_limit_is_clean(session):
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "ok"
    assert [c for c in item["clues"] if c["category"] == "剂量异常"] == []


def test_dose_unit_mismatch_is_undetermined(session):
    """剂量单位不可比 → 未判定（不做折算）。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    rx = dict(case["prescriptions"][0])
    rx["dose_unit"] = "片"
    result = review_prescriptions(session, [rx], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    assert item["states"]["dose"] == "unknown"
    assert item["covered"] is False


def test_boxed_warning_is_a_hint_not_a_violation(session):
    """黑框警告是提示，不是违规结论。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, [case["prescriptions"][0]], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    hint = [c for c in item["clues"] if c["category"] == "说明书提示"]
    assert hint and "乳酸酸中毒" in hint[0]["quote"]
    assert item["covered"] is True


def test_indication_candidate_is_not_a_conclusion(session):
    """适应症越界只出候选线索，必须标注需人工判定。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, [case["prescriptions"][2]], _key(session),
                                 allergies=[], diagnoses=case["diagnoses"])
    item = result.prescriptions[0]
    clue = [c for c in item["clues"] if c["category"] == "适应症候选越界"][0]
    assert clue["confidence"] <= 0.5
    assert "需人工判定" in (clue["undetermined_reason"] or "")
    assert clue["detail"]["required_elements"]


def test_indication_matched_produces_no_clue(session):
    """适应症命中 → 无适应症线索。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(
        session, [case["prescriptions"][2]], _key(session),
        allergies=[], diagnoses=[{"tags": "呼吸道感染"}],
    )
    item = result.prescriptions[0]
    assert [c for c in item["clues"] if c["category"] == "适应症候选越界"] == []
    assert item["states"]["indication"] == "matched"


def test_coverage_split_clean_clued_undetermined(session):
    """覆盖率三栏：已核完且无线索 / 已核完但有线索 / 未判定。"""
    case = json.loads(CASE.read_text(encoding="utf-8"))
    result = review_prescriptions(session, case["prescriptions"], _key(session),
                                 allergies=case["allergies"], diagnoses=case["diagnoses"])
    cov = result.coverage
    assert cov["total_prescriptions"] == 3
    assert cov["covered_prescriptions"] == 3
    assert cov["clued_prescriptions"] >= 2
    assert cov["undetermined_prescriptions"] == 0


def test_drug_label_import_rejects_duplicate(session):
    """同一药品同一版本重复 → error，保留首条。"""
    import csv

    from medgate.drugs import import_drug_labels as imp

    tmp = Path(session.get_bind().url.database).parent
    path = tmp / "dup.csv"
    header = ["通用名", "剂型", "规格", "版本", "禁忌", "过敏原关键词", "相互作用",
              "剂量说明", "每日最大剂量", "剂量单位", "适应症", "适应症要素",
              "黑框警告", "生效日期", "失效日期", "来源"]
    row = ["测试药", "片剂", "1g", "v1", "", "", "", "", "", "mg", "", "", "",
           "2026-01-01", "2026-12-31", "x"]
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerow(row)
        writer.writerow([*row[:-1], "y"])

    report = imp(path, session)
    assert report.inserted == 1
    assert report.invalid == 1
    assert any(i.field == "duplicate" for i in report.issues)
