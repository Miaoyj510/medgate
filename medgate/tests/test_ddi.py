"""增量 1.9：DDI 相互作用图谱 —— 药品对判定、严重程度分级与库覆盖范围。"""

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
from medgate.drugs import import_ddi_rules, import_ddi_scope, import_drug_labels
from medgate.drugs.review import review_prescriptions
from medgate.models import DrugLabel

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'ddi.db'}")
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
            import_ddi_rules(SEED_DIR / "ddi_rules_sample.csv", s)
            import_ddi_scope(SEED_DIR / "ddi_scope_sample.csv", s)
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


@pytest.fixture()
def tmpfile():
    """仓库内临时目录（本机 Temp 目录不可写，不用 pytest 的 tmp_path）。"""
    d = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _rx(name, spec, dose=500, unit="mg", basis="daily"):
    return {"name": name, "spec": spec, "dose": dose, "dose_unit": unit,
            "dose_basis": basis}


def test_ddi_pair_produces_clue_with_severity_and_management(session):
    """药品对有规则 → 线索带严重程度、机制与管理策略（FR-DRUG-05）。"""
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    clues = [c for c in result.clues if c["category"] == "药物相互作用"]
    assert len(clues) == 1
    clue = clues[0]
    assert clue["detail"]["severity"] == "轻微"
    assert clue["detail"]["mechanism"]
    assert clue["detail"]["management"]
    assert clue["detail"]["field"] == "drug_interactions"
    assert clue["subject_type"] == "drug_pair"


def test_severity_maps_to_group_and_confidence(session):
    """禁用/禁忌/严重 → 违规类；中等/轻微 → 提示类。"""
    from medgate.drugs.ddi import SEVERITY_PROFILE

    assert SEVERITY_PROFILE["严重"][0] == "violation"
    assert SEVERITY_PROFILE["禁用"][1] >= 0.9
    assert SEVERITY_PROFILE["轻微"][0] == "advisory"


def test_pair_in_scope_without_rule_is_checked_and_silent(session):
    """库覆盖范围内、查不到规则 = 已核且无已知相互作用（不是未判定）。"""
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("地高辛片", "0.25mg", 0.25)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert result.coverage["ddi_pairs_total"] == 1
    assert result.coverage["ddi_pairs_checked"] == 1
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]


def test_pair_outside_library_scope_is_undetermined(session):
    """R5：库没覆盖的药对 → 未判定 + 治理待办，不得说"没有相互作用"。"""
    session.add(DrugLabel(
        generic_name="硝苯地平控释片", dosage_form="片剂", spec="30mg", version="v1",
        contraindication_text="禁用于对硝苯地平过敏者", allergen_keywords="硝苯地平",
        dosage_text="单日剂量不得超过 60mg", max_dose_per_day=None, dose_unit="mg",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("硝苯地平控释片", "30mg", 30)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert result.coverage["ddi_pairs_checked"] == 0
    assert result.coverage["ddi_pairs_total"] == 1
    assert any("DDI" in g["category"] for g in result.governance_backlog)
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]


def test_conflicting_severities_are_undetermined(session):
    """同日命中多条规则且严重程度不一致 → 未判定，不择一。"""
    from medgate.models import DdiRule

    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="严重",
        mechanism="同日另一版本给出更高级别", management="按最高级别处置",
        library_version="DDInter-示例-2024",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]
    assert any("未判定" in r for r in result.coverage["reasons"].keys())


def test_import_rejects_unknown_severity(tmpfile):
    """严重程度必须落在受控分级内。"""
    path = tmpfile / "bad_severity.csv"
    path.write_text(
        "药品A,药品B,严重程度,机制描述,管理策略,库版本,生效日期,失效日期,来源\n"
        "甲药,乙药,很严重,机制,策略,DDI-2025,2026-01-01,2026-12-31,样例\n",
        encoding="utf-8",
    )
    with db.session_scope() as s:
        report = import_ddi_rules(path, s)
    assert report.invalid == 1
    assert any(i.field == "严重程度" for i in report.errors)


def test_import_rejects_reversed_interval(tmpfile):
    path = tmpfile / "bad_interval.csv"
    path.write_text(
        "药品A,药品B,严重程度,机制描述,管理策略,库版本,生效日期,失效日期,来源\n"
        "甲药,乙药,严重,机制,策略,DDI-2025,2026-12-31,2026-01-01,样例\n",
        encoding="utf-8",
    )
    with db.session_scope() as s:
        report = import_ddi_rules(path, s)
    assert report.invalid == 1
    assert any(i.field == "生效日期" for i in report.errors)


def test_import_scope_duplicate_is_error(tmpfile, session):
    path = tmpfile / "dup_scope.csv"
    path.write_text(
        "库版本,通用名,来源\nDDI-2025,甲药,样例\nDDI-2025,甲药,样例\n", encoding="utf-8"
    )
    report = import_ddi_scope(path, session)
    assert report.invalid == 1
