"""增量 1.20：评测扩规模 + 外部标注通道 + 并发压测。

覆盖 PRD：
  · 9.9.3 分层目标规模（400/300/250/250）与**如实报告缺口**
  · 14.6 SY-2 样本可追溯（种子条目 + 变换操作链）
  · 14.6 SY-3 双人标注与仲裁（外部标注通道）
  · 9.9.2 C7 去重与泄漏检查（指纹去重 + 近重复报告）
  · 12.6 E1 离线评测的四项阈值型硬指标

以及两个**实现缺陷**的回归：
  · 评测器读错 coverage 层级 → "未判定"这一维从未真正参与比对；
  · 疗程超限线索被"剂量单位不可比"分支吞掉（违规线索被降级逻辑吃掉）。
"""

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog.importer import (
    import_aliases, import_catalog, import_codes,
    import_price_standards, import_scope_elements,
)
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries, import_ddi_rules, import_ddi_scope, import_drug_labels,
    import_high_alert_drugs, import_hospital_constraints, import_indications,
)
from medgate.evaluation import (
    LAYER_TARGETS,
    apply_external_gold,
    audit_samples,
    build_layered_evaluation_set,
    compare_annotations,
    gold_report,
    import_annotations,
    run_offline_evaluation,
)
from medgate.evaluation.gold import AnnotationFile

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fr20.db'}")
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
            import_high_alert_drugs(SEED_DIR / "high_alert_drugs_sample.csv", s)
            import_hospital_constraints(SEED_DIR / "hospital_constraints_sample.csv", s)
            import_indications(SEED_DIR / "indication_catalog_sample.csv", s)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------- 分层与配额


def test_layered_set_covers_all_four_layers(session):
    """PRD 9.9.3：四层都要有样本。"""
    samples, report = build_layered_evaluation_set(session)
    assert samples
    layers = {s.layer for s in samples}
    assert layers == set(LAYER_TARGETS)


def test_layer_targets_are_the_prd_numbers():
    """配额必须就是 PRD 9.9.3 的 400/300/250/250。"""
    assert LAYER_TARGETS == {
        "L1 目录对齐层": 400,
        "L2 支付范围层": 300,
        "L3 编码与费用层": 250,
        "L4 规则与用药层": 250,
    }


def test_gaps_are_reported_not_hidden(session):
    """样本量达不到配额时必须**如实报告缺口与原因**，不能装作达标。"""
    samples, report = build_layered_evaluation_set(session)
    gaps = report["gaps"]
    assert gaps, "示例种子数据规模不足，必须报缺口"
    for layer, gap in gaps.items():
        assert gap["shortfall"] > 0
        assert gap["actual"] < gap["target"]
        assert "种子数据" in gap["reason"]


def test_every_sample_is_traceable(session):
    """PRD 14.6 SY-2：每条样本带种子条目与变换操作链。"""
    samples, _ = build_layered_evaluation_set(session)
    for sample in samples:
        assert sample.provenance.get("seed")
        assert sample.provenance.get("chain")


def test_exact_duplicates_are_dropped_and_near_duplicates_reported(session):
    """PRD 9.9.2 C7：完全重复丢弃，近重复计数并报告。"""
    samples, report = build_layered_evaluation_set(session)
    assert report["dropped_exact_duplicates"] >= 0
    assert "near_duplicate_clusters" in report
    fingerprints = [s.fingerprint for s in samples]
    assert len(fingerprints) == len(set(fingerprints)), "指纹必须唯一"


def test_generation_is_deterministic(session):
    """同一份目录必须产出同一批评测集（金标才可冻结）。"""
    first, _ = build_layered_evaluation_set(session)
    second, _ = build_layered_evaluation_set(session)
    assert [s.to_dict() for s in first] == [s.to_dict() for s in second]


# ---------------------------------------------------------------- 金标可信


def test_gold_matches_implementation_on_the_whole_set(session):
    """金标（构造推出）与实现（实际判定）必须逐条一致。

    这是本增量最要紧的一条：金标由构造意图推出，若与实现不符，
    要么是金标写错，要么是实现错了——**由 audit_samples 报出来**，
    这里断言的是"当前没有分歧"。
    """
    samples, _ = build_layered_evaluation_set(session)
    report = audit_samples(session, samples)
    assert report["mismatch_rate"] == 0.0, report["mismatches"][:5]


def test_audit_reports_mismatch_without_changing_gold(session):
    """审计**只报告不改金标**（自动改金标 = 让实现给自己判卷）。"""
    samples, _ = build_layered_evaluation_set(session)
    target = next(s for s in samples if s.expectation["expect_clue_categories"])
    original = list(target.expectation["expect_clue_categories"])
    target.expectation["expect_clue_categories"] = ["绝不会出现的类别"]
    report = audit_samples(session, [target])
    assert report["mismatch_count"] == 1
    assert report["mismatches"][0]["kind"] == "category_mismatch"
    # 金标没有被审计改回去（还是审计前我们手动改的那个值）
    assert target.expectation["expect_clue_categories"] == ["绝不会出现的类别"]
    assert original != ["绝不会出现的类别"]


def test_offline_evaluation_runs_on_the_layered_set(session):
    """分层集也要能跑通完整评测流程并产出指标。"""
    samples, _ = build_layered_evaluation_set(session)
    report = run_offline_evaluation(session, [s.to_sample() for s in samples])
    assert report["sample_count"] == len(samples)
    assert report["denominator_entries"] > 0
    assert "threshold_checks" in report
    assert report["hard_metrics"]["hallucination"] == 0


def test_undetermined_dimension_is_actually_checked(session):
    """「未判定」这一维必须真的参与比对（此前读错 coverage 层级，恒为 False）。"""
    from medgate.orchestration import run_case

    samples, _ = build_layered_evaluation_set(session)
    # 找一条期望"未判定"的样本
    undetermined = [s for s in samples if s.expectation["expect_undetermined"]]
    assert undetermined, "评测集里应有未判定样本"
    sample = undetermined[0]
    result = run_case(dict(sample.case), session=session)
    cost_cov = result.coverage.get("cost") or {}
    drug_cov = result.coverage.get("drug") or {}
    actual = bool(
        (cost_cov.get("undetermined_lines") or 0)
        or (drug_cov.get("undetermined_prescriptions") or 0)
    )
    assert actual is True, "期望未判定的样本，实现必须真的判出未判定"


def test_duration_over_limit_is_not_swallowed_by_unit_mismatch(session):
    """疗程超限是独立维度，不能被"剂量单位不可比"顺带吞掉。

    此前疗程检查嵌在"单位可比"的 else 分支里，
    剂量单位缺失时**疗程超限这条违规线索整条消失**。
    """
    from medgate.orchestration import run_case

    case = {
        "case_id": "DUR",
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "lines": [],
        "prescriptions": [{
            "rx_ref": "RX1",
            "name": "注射用重组人干扰素", "spec": "100万IU", "dosage_form": "注射剂",
            "dose": 1, "dose_unit": "mg", "dose_basis": "daily", "frequency": 1,
            "duration_days": 190,     # 说明书上限 180 天
        }],
        "allergies": [],
        "diagnoses": [],
    }
    result = run_case(case, session=session)
    categories = [clue.get("category") for clue in result.clues]
    assert "剂量异常" in categories, categories


# ---------------------------------------------------------------- 外部标注通道


def test_annotation_channel_imports_and_compares(tmpfile):
    """双人标注 → 一致进入金标，不一致进入仲裁队列。"""
    (tmpfile / "a.json").write_text(json.dumps({
        "annotator": "标注员甲",
        "annotations": {"S1": ["限价不符"], "S2": ["配伍禁忌"]},
    }, ensure_ascii=False), encoding="utf-8")
    (tmpfile / "b.json").write_text(json.dumps({
        "annotator": "标注员乙",
        "annotations": {"S1": ["限价不符"], "S2": ["剂量异常"]},
    }, ensure_ascii=False), encoding="utf-8")
    ann_a = import_annotations(tmpfile / "a.json")
    ann_b = import_annotations(tmpfile / "b.json")
    agreed, conflicts, stats = compare_annotations(ann_a, ann_b)
    assert agreed == {"S1": ["限价不符"]}
    assert len(conflicts) == 1
    assert conflicts[0].sample_id == "S2"
    assert stats["agreement_rate"] == 0.5


def test_annotation_csv_is_supported(tmpfile):
    """CSV 标注文件也要能导入（标注员更可能用表格）。"""
    (tmpfile / "c.csv").write_text(
        "sample_id,categories\nS1,限价不符|配伍禁忌\nS2,\n", encoding="utf-8")
    ann = import_annotations(tmpfile / "c.csv")
    assert ann.annotations["S1"] == ["限价不符", "配伍禁忌"]
    assert ann.annotations["S2"] == []


def test_external_gold_overrides_synthetic_and_reports_coverage(session):
    """外部标注覆盖合成金标，并如实报告外部标注覆盖率。"""
    samples, _ = build_layered_evaluation_set(session)
    first = samples[0].sample_id
    second = samples[1].sample_id
    ann_a = AnnotationFile(
        annotator="甲",
        annotations={first: ["目录不符"], second: ["配伍禁忌"]},
    )
    ann_b = AnnotationFile(
        annotator="乙",
        annotations={first: ["目录不符"], second: ["剂量异常"]},
    )
    samples, report = apply_external_gold(samples, ann_a, ann_b)
    assert report["externally_annotated"] == 1      # 只有一致的 S1 生效
    assert report["pending_arbitration"] == 1      # S2 待仲裁
    assert samples[0].expectation["gold_source"] == "external"
    assert samples[1].expectation["gold_source"] == "synthetic"

    # 仲裁后可以补上
    samples, report2 = apply_external_gold(
        samples, ann_a, ann_b, arbitration={second: ["剂量异常"]})
    assert report2["externally_annotated"] == 2
    assert samples[1].expectation["gold_source"] == "external_arbitrated"


def test_gold_report_states_that_no_human_annotation_exists_yet(session):
    """通道建好 ≠ 金标已有。报告必须说清外部标注覆盖率为 0。"""
    samples, _ = build_layered_evaluation_set(session)
    report = gold_report(samples)
    assert report["externally_annotated"] == 0
    assert report["external_coverage_rate"] == 0.0
    assert "不能替代" in report["note"]


# ---------------------------------------------------------------- 并发压测


def test_loadtest_script_runs_and_reports_throughput():
    """压测脚本必须能跑出报告，并标明是本机基线而非生产容量。"""
    script = ROOT / "scripts" / "loadtest.py"
    assert script.exists()
    proc = subprocess.run(
        [sys.executable, str(script), "--concurrency", "4", "--requests", "8"],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(proc.stdout)
    assert report["requests"] == 8
    assert report["error_count"] == 0
    assert report["throughput_rps"] > 0
    assert "本机基线" in report["environment"]["note"]


# ---------------------------------------------------------------- 缺陷回归


def test_fee_only_case_has_no_spurious_cross_gate_conflict(session):
    """只有费用明细、没有处方 → **不得**凭空产生"收了没开"冲突。

    PRD 8.10 的数据冲突是"处方要素与费用明细中的药品/剂量不一致"——
    不一致要两方都在场才能比。一侧为空是"没有数据可比"，
    与 R4-B2「没有数据不等于不符合」同源：它该走未判定 / 补件，
    不该冒充跨闸门冲突。

    此前不区分"对侧没有这条"与"对侧根本没有数据"，
    纯费用件的**每一条**明细都被报成"收了没开"，
    逼双岗为不存在的冲突各签一次 cross 才准归档。
    """
    from medgate.orchestration import run_case

    case = {
        "case_id": "FEE-ONLY",
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "lines": [{
            "line_ref": "L1", "local_code": "XY0001",
            "name": "阿莫西林胶囊", "spec": "0.25g", "price": 0.35, "unit": "粒",
        }],
        "prescriptions": [], "allergies": [], "diagnoses": [],
    }
    result = run_case(case, session=session)
    missing = [c for c in result.conflicts if c["subtype"] == "missing_in_prescription"]
    assert not missing, missing
    assert result.status != "needs_human"


def test_prescription_only_case_has_no_spurious_cross_gate_conflict(session):
    """只有处方、没有费用明细 → 同理，不得报"开了没收"。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "RX-ONLY",
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "lines": [],
        "prescriptions": [{
            "rx_ref": "RX1", "name": "阿莫西林胶囊", "spec": "0.25g",
            "dosage_form": "胶囊", "dose": 500, "dose_unit": "mg",
            "dose_basis": "daily", "frequency": 3,
        }],
        "allergies": [], "diagnoses": [],
    }
    result = run_case(case, session=session)
    missing = [c for c in result.conflicts if c["subtype"] == "missing_in_fee"]
    assert not missing, missing


def test_service_item_charge_is_not_a_cross_gate_conflict(session):
    """服务项目收费本来就没有药品处方，不得报"收了没开"。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "SVC",
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "lines": [{
            "line_ref": "L1", "local_code": "FY0001", "name": "静脉输液",
            "mapping_type": "service_item", "price": 20.0, "unit": "次",
        }],
        "prescriptions": [], "allergies": [], "diagnoses": [],
    }
    result = run_case(case, session=session)
    assert not [c for c in result.conflicts if c["subtype"] == "missing_in_prescription"]


def test_both_sides_present_but_different_drugs_still_conflicts(session):
    """两侧都有数据、药品对不上 → **仍要**报冲突（不能把真冲突一起修掉）。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "BOTH",
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "lines": [{
            "line_ref": "L1", "local_code": "XY0001",
            "name": "阿莫西林胶囊", "spec": "0.25g", "price": 0.35, "unit": "粒",
        }],
        "prescriptions": [{
            "rx_ref": "RX1", "name": "地高辛片", "spec": "0.25mg",
            "dosage_form": "片剂", "dose": 0.25, "dose_unit": "mg",
            "dose_basis": "daily", "frequency": 1,
        }],
        "allergies": [], "diagnoses": [],
    }
    result = run_case(case, session=session)
    subtypes = {c["subtype"] for c in result.conflicts}
    assert "missing_in_prescription" in subtypes
    assert "missing_in_fee" in subtypes


def test_clause_with_space_resolves_to_the_specific_element(session):
    """条款里有空格（"限用于 2 型糖尿病患者"）时，取最具体的那个要素。

    按原文子串匹配会命中父要素"糖尿病"，构造出的期望就与实现对不上。
    """
    from medgate.evaluation.scale import collect_fee_seeds

    seeds = collect_fee_seeds(session, service_date="2026-03-14")
    metformin = next(s for s in seeds if "二甲双胍" in s.entry.generic_name)
    assert "2型糖尿病" in metformin.element_names, metformin.element_names
    assert "糖尿病" not in metformin.element_names, (
        "父要素不应与子要素同时命中——条款要的是更具体的那个"
    )


def test_clause_with_two_parallel_elements_keeps_both(session):
    """"限用于 心力衰竭、房颤患者"是两个并列要素，都要保留。"""
    from medgate.evaluation.scale import collect_fee_seeds

    seeds = collect_fee_seeds(session, service_date="2026-03-14")
    digoxin = next(s for s in seeds if "地高辛" in s.entry.generic_name)
    assert "心力衰竭" in digoxin.element_names, digoxin.element_names
    assert "房颤" in digoxin.element_names, digoxin.element_names


def test_offline_evaluation_on_layered_set_has_no_mismatch(session):
    """分层集跑完整评测：线索类别与未判定维度都要零分歧。"""
    from medgate.evaluation import build_layered_evaluation_set, run_offline_evaluation

    samples, _ = build_layered_evaluation_set(session)
    report = run_offline_evaluation(session, [s.to_sample() for s in samples])
    assert report["clue_level"]["missed_samples"] == 0
    assert report["clue_level"]["false_positive_samples"] == 0
    assert report["case_level"]["coverage_mismatch"] == 0
    assert report["case_level"]["blocked_mismatch"] == 0
    assert report["hard_metrics"] == {
        "hallucination": 0, "cross_gate_recall": 0, "version_misuse": 0,
    }
