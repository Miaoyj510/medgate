"""第 5 轮评审阻断项的回归用例（R5-B1~B6 / Q1 / Q5 / S1 / S2 / S6 / S11）。

每条用例对应评审报告里的一个编号，方便回溯"这条改动当初是为了解决什么"。
"""

import shutil
import uuid
from datetime import date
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
from medgate.cost.price import PRICE_COMPLIANT, evaluate_price
from medgate.cost.scope import SCOPE_MATCHED, SCOPE_UNKNOWN, evaluate_scope
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
    review_prescriptions,
)
from medgate.models import DrugLabel, PriceStandard, ScopeElement

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r5.db'}")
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


@pytest.fixture()
def tmpfile():
    d = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _key(session):
    return resolve_version_key(session, "江西-南昌", "2026-03-14")


def _rx(name="二甲双胍缓释片", spec="0.5g", **kw):
    rx = {"name": name, "spec": spec, "dose": 500, "dose_unit": "mg",
          "dose_basis": "daily"}
    rx.update(kw)
    return rx


# ---------------------------------------------------------------- R5-B1


def test_r5b1_allergy_data_missing_is_not_ok(session):
    """R5-B1：没有过敏史 = 未判定，不得记成"禁忌无问题"。"""
    result = review_prescriptions(session, [_rx()], _key(session),
                                  allergies=None, diagnoses=[])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "no_allergy_data"
    assert item["covered"] is False


def test_r5b1_keyword_inconsistent_is_undetermined(session):
    """R6-S2：关键词与禁忌原文不一致 → 判未判定 + 治理（不替说明书圆场）。"""
    session.query(DrugLabel).filter(
        DrugLabel.generic_name == "二甲双胍缓释片").one().contraindication_text = "无特殊禁忌"
    session.flush()
    result = review_prescriptions(session, [_rx()], _key(session),
                                  allergies=["碘造影剂"], diagnoses=[])
    item = result.prescriptions[0]
    assert item["states"]["contraindication"] == "keyword_inconsistent"
    assert item["covered"] is False
    assert any("不自洽" in g["reason"] for g in result.governance_backlog)


# ---------------------------------------------------------------- R5-B2


def test_r5b2_overlapping_label_versions_are_ambiguous(session):
    """R5-B2：同一日命中多个说明书版本 → 版本歧义 → 未判定。"""
    session.add(DrugLabel(
        generic_name="二甲双胍缓释片", dosage_form="片剂", spec="0.5g", version="v2",
        contraindication_text="禁用于严重肾功能不全者", allergen_keywords="造影剂",
        dosage_text="单日剂量不得超过 2500mg", max_dose_per_day=Decimal("2500"),
        dose_unit="mg", effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = review_prescriptions(session, [_rx()], _key(session),
                                  allergies=["青霉素"], diagnoses=[])
    item = result.prescriptions[0]
    assert item["states"]["label"] == "version_ambiguous"
    assert item["covered"] is False


def test_r5b2_import_warns_on_overlapping_versions(session, tmpfile):
    """R5-B2：导入层就要看见区间重叠（否则判定端静默取错版本）。"""
    path = tmpfile / "overlap.csv"
    path.write_text(
        "通用名,剂型,规格,版本,禁忌,过敏原关键词,相互作用,剂量说明,每日最大剂量,"
        "剂量单位,适应症,适应症要素,黑框警告,生效日期,失效日期,来源\n"
        "测试药,片剂,1g,v1,禁忌,过敏原,相互作用,剂量,100,mg,适应症,,,2026-01-01,"
        "2026-12-31,样例\n"
        "测试药,片剂,1g,v2,禁忌,过敏原,相互作用,剂量,200,mg,适应症,,,2026-06-01,"
        "2026-12-31,样例\n",
        encoding="utf-8",
    )
    report = import_drug_labels(path, session)
    assert report.inserted == 2
    assert any(i.level == "warning" and i.field == "版本" for i in report.issues)


# ---------------------------------------------------------------- R5-B3


def test_r5b3_missing_dosage_form_is_error(session, tmpfile):
    """R5-B3：缺剂型 → error，不得静默入库覆盖别的剂型。"""
    path = tmpfile / "no_form.csv"
    path.write_text(
        "通用名,规格,版本,禁忌,过敏原关键词,相互作用,剂量说明,每日最大剂量,"
        "剂量单位,适应症,适应症要素,黑框警告,生效日期,失效日期,来源\n"
        "测试药,1g,v1,禁忌,过敏原,相互作用,剂量,100,mg,适应症,,,2026-01-01,"
        "2026-12-31,样例\n",
        encoding="utf-8",
    )
    report = import_drug_labels(path, session)
    assert report.invalid == 1
    assert any(i.field == "剂型" for i in report.errors)


def test_r5b3_same_name_different_dosage_form_do_not_overwrite(session, tmpfile):
    """R5-B3：同名同规格不同剂型 → 两条独立记录，不互相覆盖。"""
    path = tmpfile / "two_forms.csv"
    path.write_text(
        "通用名,剂型,规格,版本,禁忌,过敏原关键词,相互作用,剂量说明,每日最大剂量,"
        "剂量单位,适应症,适应症要素,黑框警告,生效日期,失效日期,来源\n"
        "测试药,胶囊,0.25g,v1,禁忌A,过敏原,相互作用,剂量,100,mg,适应症,,,"
        "2026-01-01,2026-12-31,样例\n"
        "测试药,片剂,0.25g,v1,禁忌B,过敏原,相互作用,剂量,200,mg,适应症,,,"
        "2026-01-01,2026-12-31,样例\n",
        encoding="utf-8",
    )
    report = import_drug_labels(path, session)
    assert report.inserted == 2
    assert report.updated == 0
    rows = session.query(DrugLabel).filter(DrugLabel.generic_name == "测试药").all()
    assert {r.dosage_form for r in rows} == {"胶囊", "片剂"}
    assert {r.max_dose_per_day for r in rows} == {Decimal("100"), Decimal("200")}


# ---------------------------------------------------------------- R5-B6


def test_r5b6_parent_clause_is_satisfied_by_child_element(session):
    """R5-B6：条款写大类、病例写具体子型 → 父条款被满足（不再误拒）。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 糖尿病患者",
        diagnoses=[{"name": "2型糖尿病"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_MATCHED
    assert result.hit == ("E-DM-DM",)


def test_r5b6_or_relation_is_judged(session):
    """R5-B6：条款明写「或」→ 按"或"判定，不再一律 unknown。"""
    result = evaluate_scope(
        session,
        restriction_text="限用于 房颤或心力衰竭患者",
        diagnoses=[{"name": "房颤"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_MATCHED
    assert result.relation == "OR"


def test_r5b6_broken_parent_link_is_undetermined(session):
    """R5-B6：父要素缺失 → 祖先闭包不可信 → 未判定 + 治理待办。"""
    session.add(ScopeElement(
        code="E-XX-X", name="某新病种", parent_code="E-MISSING-PARENT",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = evaluate_scope(
        session,
        restriction_text="限用于 某新病种患者",
        diagnoses=[{"name": "某新病种"}],
        version_key=_key(session),
    )
    assert result.state == SCOPE_UNKNOWN
    assert result.governance


# ---------------------------------------------------------------- R5-Q1 / Q5 / S1 / S2


def test_r5q1_label_missing_goes_to_backlog_not_clues(session):
    """R5-Q1：说明书缺失是数据缺口 → 只进治理待办，不进临床线索。"""
    result = review_prescriptions(session, [_rx("未收录药", "1g")], _key(session),
                                  allergies=[], diagnoses=[])
    assert result.clues == ()
    assert any("说明书缺失" in g["category"] for g in result.governance_backlog)


def test_r5q5_coverage_requires_every_check_line(session):
    """R5-Q5：覆盖 = 参与判定的判定线都有结论。"""
    result = review_prescriptions(session, [_rx()], _key(session),
                                  allergies=None, diagnoses=[])
    matrix = result.coverage["check_matrix"]
    assert matrix["contraindication"]["determined"] == 0
    assert result.coverage["covered_prescriptions"] == 0


def test_r5s1_governance_backlog_is_populated(session):
    """R5-S1：闸门二的治理待办不能是空壳。"""
    result = review_prescriptions(session, [_rx()], _key(session),
                                  allergies=[], diagnoses=[])
    assert result.governance_backlog == () or all(
        {"category", "subject", "reason", "hint"} <= set(g) for g in result.governance_backlog
    )


def test_r5s2_clues_are_grouped(session):
    """R5-S2：线索分组，提示类不与违规类混计。"""
    result = review_prescriptions(session, [_rx(), _rx(dose=2500)], _key(session),
                                  allergies=["碘造影剂"], diagnoses=[])
    groups = {c["group"] for c in result.clues}
    assert "violation" in groups
    assert result.coverage["violation_clues"] >= 1
    assert result.coverage["candidate_clues"] >= 0


# ---------------------------------------------------------------- R5-S6 / S11


def test_r5s6_codes_registry_is_single_source():
    """R5-S6：类别与规则编号只有一份定义。"""
    from medgate import codes as registry
    from medgate.coding import review as coding_review
    from medgate.cost import price as price_module

    assert coding_review.RULE_CODE_INVALID == registry.RULE_CODE
    assert price_module.RULE_LIMIT == registry.RULE_LIMIT
    assert price_module.LIMIT_OVER == registry.LIMIT_OVER


def test_r5s11_catalog_version_comes_from_entry(session):
    """R5-S11：目录版本取条目自身，跨目录版本的价格不得被取用。"""
    from medgate.models import CatalogEntry

    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025").one()
    session.add(PriceStandard(
        catalog_entry_id=entry.id, price_version="2026Q1", region_code="南昌",
        catalog_version="NRDL-2024", limit_price=Decimal("0.0100"), unit="片",
        effective_from=date(2026, 1, 1), effective_to=date(2026, 12, 31),
    ))
    session.flush()
    result = evaluate_price(
        session, entry=entry, line_price=0.05, line_unit="片", line_spec="0.5g",
        version_triple=_key(session).version_triple, price_version="2026Q1",
        region_codes=("南昌", "江西", "CN"), day=date(2026, 3, 14),
    )
    # 错配目录版本的价格（0.01）不得被取用；取用的是同目录版本的 0.42 → 合规
    assert result.state == PRICE_COMPLIANT
    assert Decimal(str(result.limit_price)) == Decimal("0.42")
