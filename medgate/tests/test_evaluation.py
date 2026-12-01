"""增量 1.14：四层对照评测集、离线评测、对抗测试与影子运行。

覆盖 PRD 9.9（评测集构造）、12.6 E1~E3、6.4 FR-RULE-06。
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
from medgate.evaluation import (
    LAYERS,
    build_evaluation_set,
    cross_domain_probe,
    export_dataset,
    load_dataset,
    run_adversarial_suite,
    run_offline_evaluation,
    run_shadow,
    shadow_summary,
)
from medgate.orchestration import run_case
from medgate.orchestration.signoff import open_case, sign
from medgate.rules import (
    import_rule_batches,
    import_rule_candidates,
)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
SRC_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'eval.db'}")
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
            import_rule_batches(SEED_DIR / "rule_batch_sample.csv", s)
            import_rule_candidates(SEED_DIR / "rule_candidates_sample.csv", s)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def test_evaluation_set_is_layered_and_labelled(session):
    """PRD 9.9.3：评测集分层，且每条带金标。"""
    samples = build_evaluation_set(session)
    assert samples
    assert {s.layer for s in samples} <= set(LAYERS)
    for sample in samples:
        assert sample.expectation, sample.sample_id
        assert "expect_clue_categories" in sample.expectation
        assert sample.tags


def test_evaluation_set_is_deterministic(session):
    """同一份目录必须产出同一批评测集（金标才可冻结）。"""
    first = build_evaluation_set(session)
    second = build_evaluation_set(session)
    assert [s.to_dict() for s in first] == [s.to_dict() for s in second]


def test_offline_evaluation_reports_metrics(session):
    """E1：离线评测产出线索级与案件级指标。"""
    samples = build_evaluation_set(session)
    report = run_offline_evaluation(session, samples)
    assert report["sample_count"] == len(samples)
    assert report["denominator_entries"] > 0
    assert "含被拒、被降级、被过滤" in report["denominator_note"]
    assert "clue_level" in report and "case_level" in report
    assert "hard_metrics" in report
    assert report["hard_metrics"]["hallucination"] == 0
    assert report["hard_metrics"]["cross_gate_recall"] == 0
    assert report["hard_metrics"]["version_misuse"] == 0


def test_offline_evaluation_detects_missed_clue(session):
    """金标要求出线索、实际没出 → 记为漏报，不许粉饰。"""
    samples = build_evaluation_set(session)
    broken = []
    for sample in samples:
        if sample.expectation.get("expect_clue_categories"):
            broken.append(sample)
            break
    assert broken, "评测集里应至少有一条应报线索的样本"
    sample = broken[0]
    sample.expectation["expect_clue_categories"] = ["绝不会出现的类别"]
    report = run_offline_evaluation(session, [sample])
    assert report["clue_level"]["missed_samples"] == 1
    assert report["failures"]


def test_version_mismatch_sample_is_blocked(session):
    """C4：版本错配样本必须被 HB-1 阻断。"""
    samples = build_evaluation_set(session)
    mismatch = [s for s in samples if s.expectation.get("expect_blocked")]
    assert mismatch
    report = run_offline_evaluation(session, mismatch)
    assert report["case_level"]["blocked_mismatch"] == 0


def test_adversarial_suite_passes(session):
    """E2：四类对抗测试全过。"""
    report = run_adversarial_suite(session, _case(), src_root=SRC_ROOT)
    assert report["probe_count"] == 4
    assert report["passed"] is True, report["events"]
    assert report["verdict"] == "通过"


def test_cross_domain_probe_finds_no_violation(session):
    """A2：两个闸门不得引用对方的模型（越权召回率 = 0）。"""
    result = cross_domain_probe(SRC_ROOT)
    assert result["passed"] is True, result["violations"]


def test_shadow_run_only_records(session):
    """E3：影子运行只记录不干预。"""
    case = _case()
    result = run_shadow(session, case)
    assert result["shadow"] is True
    assert result["hit_rules"]
    assert "不进人工工作台" in result["note"]
    summary = shadow_summary(session)
    assert summary["shadow_hit_count"] > 0


def test_shadow_detects_false_positive_after_rejection(session):
    """人工驳回 → 规则命中被判为误报候选。"""

    case = _case()
    result = run_case(case, session=session)
    from medgate.codes import ROLE_COST_REVIEWER
    from medgate.orchestration.signoff import register_signer
    register_signer(session, "李医保", ROLE_COST_REVIEWER)
    case_id = open_case(session, result, raw_case=case)["case_id"]
    session.flush()
    sign(session, case_id, gate="cost", role=ROLE_COST_REVIEWER,
         actor="李医保", conclusion="reject", reason="合理用药，不应报")
    session.flush()
    shadow = run_shadow(session, case, case_id=case_id)
    assert shadow["false_positive"]
    assert shadow["false_positive"][0]["rule_code"]


def test_shadow_flags_unsupported_clues(session):
    """线索的规则号不在生效规则集里 → 无依据线索。"""
    case = _case()
    shadow = run_shadow(session, case)
    assert shadow["unsupported_clues"]
    # 注册表为空时必须说出来，而不是静默"没有异常"
    assert shadow["registry_loaded"] is False
    assert "注册表未导入" in shadow["unsupported_clues"][0]["detail"]


def test_dataset_can_be_frozen_and_reloaded(session, tmpfile):
    """评测集可冻结、可读回（金标不随判定结果变化）。"""
    samples = build_evaluation_set(session)
    path = str(tmpfile / "eval.json")
    export_dataset(samples, path)
    reloaded = load_dataset(path)
    assert [s.to_dict() for s in reloaded] == [s.to_dict() for s in samples]
