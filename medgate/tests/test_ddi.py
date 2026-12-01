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
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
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
            import_ddi_libraries(SEED_DIR / "ddi_libraries_sample.csv", s)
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
    assert clue["detail"]["field"] == "ddi_rule.mechanism"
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
    """同一库内同日命中多条不一致的规则 → 未判定，不择一。"""
    from medgate.models import DdiRule

    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="严重",
        mechanism="同日另一版本给出更高级别", management="按最高级别处置",
        library_version="DDInter-示例-2025",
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


def test_library_priority_decides_between_libraries(session):
    """R6-B2 / R6-Q2：多库并存按声明的优先级取，依据来自哪几库要留痕。"""
    from medgate.models import DdiLibrary, DdiRule

    session.add(DdiLibrary(
        library_version="A-院内库", priority=50,
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="轻微",
        mechanism="院内库机制描述", management="院内库管理策略",
        library_version="A-院内库",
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
    detail = clues[0]["detail"]
    assert detail["chosen_library"] == "DDInter-示例-2025"   # 优先级 10 < 50
    assert set(detail["all_libraries"]) == {"DDInter-示例-2025", "A-院内库"}
    assert clues[0]["evidence_version"].endswith("@DDInter-示例-2025")


def test_same_priority_libraries_are_undetermined(session):
    """R6-B2：同优先级的两个库同时命中 → 未判定，不得静默择一。"""
    from medgate.models import DdiLibrary, DdiRule

    session.add(DdiLibrary(
        library_version="B-同优先级库", priority=10,
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.add(DdiRule(
        drug_a="阿莫西林胶囊", drug_b="二甲双胍缓释片", severity="轻微",
        mechanism="同优先级库机制描述", management="同优先级库管理策略",
        library_version="B-同优先级库",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("阿莫西林胶囊", "0.25g")],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]
    assert any("同优先级" in r for r in result.coverage["reasons"].keys())


def test_rule_without_mechanism_yields_no_clue(session):
    """R6-B6① / HB-4：缺依据原文即不出线索（空原文的违规线索是幻觉）。"""
    from medgate.models import DdiRule

    session.add(DdiRule(
        drug_a="地高辛片", drug_b="二甲双胍缓释片", severity="严重",
        mechanism=None, management="按最高级别处置",
        library_version="DDInter-示例-2025",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(
        session,
        [_rx("二甲双胍缓释片", "0.5g"), _rx("地高辛片", "0.25mg", 0.25)],
        _key(session), allergies=["青霉素"], diagnoses=[],
    )
    assert not [c for c in result.clues if c["category"] == "药物相互作用"]
    assert any("机制原文" in r for r in result.coverage["reasons"].keys())


def test_scope_claiming_coverage_without_rules_warns(session):
    """R6-B3：声称覆盖但该库该药没有任何规则 → 导入期就要报 warning。"""
    from medgate.drugs import import_ddi_scope

    path = SEED_DIR.parent / ".testtmp"
    path.mkdir(parents=True, exist_ok=True)
    file = path / "scope_no_rule.csv"
    file.write_text(
        "库版本,通用名,生效日期,失效日期,来源\n"
        "DDInter-示例-2025,某未导规则的药,2026-01-01,2026-12-31,样例\n",
        encoding="utf-8",
    )
    try:
        report = import_ddi_scope(file, session)
        assert report.inserted == 1
        assert any(i.level == "warning" for i in report.issues)
    finally:
        file.unlink(missing_ok=True)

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
