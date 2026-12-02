"""评测金标的构造口径用例（R10 前端交付时发现的金标缺陷）。

这四条缺陷让**离线评测长期是"不通过"的**，但此前没人看见 ——
因为 R10-B2 之前的评测门对漏报 / 误报 / 未判定判错一律不判失败。

本文件钉死金标构造的四处口径修正（每条都给出 PRD 依据，不是"照抄实现"）：

  1. 超限样本的明细单位必须取**价格标准的计价单位** —— 单位不可比则限价
     **不可判定**（FR-COST-03），样本要测的是"超限"，必须先可比；
  2. C3「限定条件未满足」的诊断必须落在**已登记**的要素上 —— 解析不出来
     判未判定，"没有数据 ≠ 不符合"（R4-B2 / CR-1）；
  3. 目录不在册的明细必然同时出「信息缺失」（编码层规则），金标不能漏标；
  4. 负样本的期望是"不出**违规类**线索"，提示类（黑框警告）允许出现（PRD 分组口径）。
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest

from medgate import config, db

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    from medgate.catalog import (
        import_aliases,
        import_catalog,
        import_codes,
        import_price_standards,
        import_scope_elements,
    )
    from medgate.coding.importer import import_code_links
    from medgate.drugs.importer import (
        import_ddi_libraries,
        import_ddi_rules,
        import_ddi_scope,
        import_drug_labels,
    )

    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    import os

    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_dir / 'gold.db'}"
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


def test_over_limit_sample_uses_comparable_unit(session):
    """缺陷 1：单位必须可比，否则限价不可判定（FR-COST-03）。"""
    from medgate.evaluation import build_evaluation_set

    samples = build_evaluation_set(session)
    over = [s for s in samples if s.expectation.get("expect_clue_categories") == ["限价不符"]]
    assert over, "应当有超限样本"
    from medgate.models import CatalogEntry, PriceStandard
    from sqlalchemy import select

    names = {
        entry.id: entry.generic_name
        for entry in session.scalars(select(CatalogEntry)).all()
    }
    standards = {
        names[row.catalog_entry_id]: row.unit
        for row in session.scalars(select(PriceStandard)).all()
        if row.catalog_entry_id in names
    }
    for sample in over:
        line = sample.case["lines"][0]
        assert line["unit"] == standards.get(line["name"], "片"), \
            f"{sample.sample_id} 的单位与价格标准的计价单位不一致 → 不可比"
        assert sample.expectation["expect_undetermined"] is False


def test_cross_layer_mismatch_diagnosis_is_registered(session):
    """缺陷 2：诊断必须解析得出要素，否则应判未判定而不是支付范围不符。"""
    from medgate.evaluation import build_evaluation_set
    from medgate.elements import case_elements, load_index
    import datetime

    samples = build_evaluation_set(session)
    miss = [s for s in samples
            if s.expectation.get("expect_clue_categories") == ["支付范围不符"]]
    assert miss, "应当有限定条件未满足的样本"
    index = load_index(session, datetime.date(2026, 3, 14))
    for sample in miss:
        diagnoses = sample.case.get("diagnoses") or []
        assert diagnoses
        parsed = case_elements(session, diagnoses, datetime.date(2026, 3, 14), index)
        assert parsed.codes, \
            f"{sample.sample_id} 的诊断解析不出任何要素 → 应判未判定而非支付范围不符"


def test_not_in_catalog_sample_expects_info_missing(session):
    """缺陷 3：无院内码也无医保码 → 编码层必然出「信息缺失」。"""
    from medgate.evaluation import build_evaluation_set

    samples = build_evaluation_set(session)
    notfound = [s for s in samples if "目录不符" in (s.expectation.get("expect_clue_categories") or [])]
    assert notfound
    for sample in notfound:
        assert "信息缺失" in sample.expectation["expect_clue_categories"], \
            f"{sample.sample_id} 漏标了「信息缺失」"


def test_negative_samples_allow_advisory_clues(session):
    """缺陷 4：负样本的期望是"不出违规类线索"，提示类允许（PRD 分组口径）。"""
    from medgate.evaluation import build_evaluation_set

    samples = build_evaluation_set(session)
    negative = [s for s in samples if "C5 负样本" in s.tags]
    assert negative
    for sample in negative:
        assert sample.expectation.get("expect_no_violation") is True


def test_offline_evaluation_passes_on_the_real_seed_set(session):
    """修正后：真实种子集上离线评测必须**通过**，且零漏报零误报。

    修前是 7 条失败（准确率 57%）—— R10-B2 之前这些失败不参与 passed 判定，
    于是"不通过"这件事一直藏着。
    """
    from medgate.evaluation import build_evaluation_set, run_offline_evaluation

    samples = build_evaluation_set(session)
    report = run_offline_evaluation(session, samples)
    assert report["hard_failures"] == [], report["hard_failures"]
    assert report["passed"] is True
    assert report["verdict"] == "通过"
    assert report["clue_level"]["missed_samples"] == 0
    assert report["clue_level"]["false_positive_samples"] == 0
    assert report["case_level"]["coverage_mismatch"] == 0


def test_accuracy_metric_has_one_denominator(session):
    """准确率只有一个分母口径（金标期望数），否则报告里两个数自相矛盾。"""
    from medgate.evaluation import build_evaluation_set, run_offline_evaluation

    samples = build_evaluation_set(session)
    report = run_offline_evaluation(session, samples)
    clue_level = report["clue_level"]
    check = next(c for c in report["threshold_checks"] if c["name"] == "线索分类准确率")
    assert clue_level["classification_accuracy"] == check["actual"]
    assert "precision" in clue_level and "miss_rate" in clue_level
