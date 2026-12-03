# -*- coding: utf-8 -*-
"""R10 评审阻断项的回归用例。

每条用例钉死一条评审结论：**修前会错、修后必须对**。
用例名沿用评审编号，便于回溯。
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import select

from medgate import config, db

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"

COST_TOKEN = "fr10-token-li-yibao-01"
DRUG_TOKEN = "fr10-token-zhang-yaoshi"
REVIEW_TOKEN = "fr10-token-zhao-yibao"
MAINTAINER_TOKEN = "fr10-token-wang-weihu"


@pytest.fixture()
def seeded_session():
    """载入全套示例种子数据的独立会话。"""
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
    from medgate.rules import import_rule_batches, import_rule_candidates, import_rule_codes

    tmp_dir = SEED_DIR.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_dir / 'fr10.db'}"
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
            import_rule_codes(SEED_DIR / "rule_codes_sample.csv", s)
            # 发布权在**库层**按资格表自查（R12-S-4''），发布人必须是登记过的自然人
            from medgate.orchestration.signoff import register_signer

            register_signer(s, "王维护", "规则维护岗")
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


@pytest.fixture()
def api_client(monkeypatch):
    """带凭据的 HTTP 客户端（凭据机制见 R10-B7）。"""
    from fastapi.testclient import TestClient

    from medgate.api import create_app
    from medgate.auth import register_credential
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
    from medgate.orchestration.signoff import register_signer
    from medgate.rules import import_rule_batches, import_rule_candidates, import_rule_codes

    tmp_dir = SEED_DIR.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_dir / 'api.db'}"
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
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
        import_rule_codes(SEED_DIR / "rule_codes_sample.csv", s)
        register_signer(s, "李医保", "医保办审核员")
        register_signer(s, "张药师", "临床药师")
        register_signer(s, "赵医保", "医保办审核员")
        register_signer(s, "王维护", "规则维护岗")
        register_credential(s, "李医保", COST_TOKEN)
        register_credential(s, "张药师", DRUG_TOKEN)
        register_credential(s, "赵医保", REVIEW_TOKEN)
        register_credential(s, "王维护", MAINTAINER_TOKEN)
        s.commit()

    class _Client:
        def __init__(self, client):
            self._client = client

        def __getattr__(self, name):
            return getattr(self._client, name)

        @staticmethod
        def db_session():
            from medgate.db import session_scope

            return session_scope()

    with TestClient(create_app()) as client:
        yield _Client(client)
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _version_key(session, region="江西-南昌", day="2026-03-14"):
    from medgate.catalog import resolve_version_key

    return resolve_version_key(session, region, day)


# =====================================================================
# B-1：规则台账与判定层接线
# =====================================================================

def _publish(session, rule_code):
    from medgate.rules import confirm, release_rule, required_confirmer_roles

    candidate = session.scalars(
        select(_candidate_model()).where(_candidate_model().rule_code == rule_code)
    ).one()
    for role in required_confirmer_roles(candidate):
        confirm(session, candidate, reviewer=f"{role}·王", role=role, note="核对原文无误")
    session.flush()
    return release_rule(session, rule_code=rule_code, released_by="王维护")


def _candidate_model():
    from medgate.models import RuleCandidate

    return RuleCandidate


def test_r10b1_published_ledger_rule_governs_the_limit_check(seeded_session):
    """B-1：发布台账规则后，判定层真的用它判，并写台账规则号。

    修前：发布前后线索集逐字段相同（台账与判定层完全脱节）。
    """
    from medgate.cost.gate import run_cost_gate

    session = seeded_session
    key = _version_key(session)
    lines = [{"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
              "spec": "0.5g", "price": 0.42, "unit": "片"}]
    before = run_cost_gate(session, lines, key)
    assert not [c for c in before.clues if c["category"] == "限价不符"]

    result = _publish(session, "COST-LIMIT-LOCAL-001")
    assert result["ok"] is True, result

    after = run_cost_gate(session, lines, key)
    limit_clues = [c for c in after.clues if c["category"] == "限价不符"]
    assert limit_clues, "属地增补限价规则发布后应当出线索"
    clue = limit_clues[0]
    assert clue["rule_code"] == "COST-LIMIT-LOCAL-001"
    assert clue["rule_namespace"] == "LOCAL-南昌-2026-001"
    assert clue["rule_dsl_hit"] is True
    assert after.rule_binding["resolved"]["COST-LIMIT"]["rule_code"] == \
        "COST-LIMIT-LOCAL-001"


def test_r10b1_release_has_a_cli_and_api_entry_point(seeded_session):
    """B-1：release / rollback 不能只存在于库里，必须有入口。"""
    from medgate.cli import build_parser
    from medgate.rules import rollback_release

    parser = build_parser()
    actions = [a for a in parser._actions if hasattr(a, "choices") and a.choices]
    commands = set()
    for action in actions:
        commands |= set(action.choices or {})
    assert "rules-release" in commands
    assert "rules-rollback" in commands

    session = seeded_session
    result = _publish(session, "COST-LIMIT-001")
    assert result["ok"] is True, result
    back = rollback_release(session, release_id=result["release_id"], reason="误报偏高")
    assert back["ok"] is True, back


def test_r10b1_scope_filter_is_applied(seeded_session):
    """B-1：灰度范围只写不读 → "灰度发布"名不副实。"""
    from medgate.rules import production_rules, release_rule

    session = seeded_session
    from medgate.rules import confirm, required_confirmer_roles

    candidate = session.scalars(
        select(_candidate_model()).where(
            _candidate_model().rule_code == "COST-LIMIT-001")
    ).one()
    for role in required_confirmer_roles(candidate):
        confirm(session, candidate, reviewer=f"{role}·王", role=role, note="ok")
    session.flush()
    # 科室灰度：案件科室不明时**不得**套用
    release_rule(session, rule_code="COST-LIMIT-001", scope_type="dept",
                 scope_value="心内科", released_by="王维护")
    assert production_rules(session) == {}
    assert production_rules(session, department="心内科")


def test_r10b1_release_effective_from_defaults_to_candidate_date(seeded_session):
    """B-1：发布默认生效日取候选规则自身生效日，而不是"今天"。"""

    session = seeded_session
    result = _publish(session, "COST-LIMIT-001")
    assert result["effective_from"] == "2026-01-01"


# =====================================================================
# B-2：离线评测门必须有发现力
# =====================================================================

def _sample(sample_id="S1", categories=("限价不符",), undetermined=False, blocked=False):
    from medgate.evaluation.synth import EvalSample

    return EvalSample(
        sample_id=sample_id,
        layer="L1",
        case={
            "case_id": sample_id,
            "region": "江西-南昌",
            "service_date": "2026-03-14",
            "lines": [{"line_ref": "L1", "local_code": "XY0001",
                       "name": "阿莫西林胶囊", "spec": "0.25g",
                       "price": 9.99, "unit": "粒"}],
            "prescriptions": [],
        },
        expectation={
            "expect_clue_categories": list(categories),
            "expect_no_clue": not categories,
            "expect_undetermined": undetermined,
            "expect_blocked": blocked,
        },
    )


def test_r10b2_all_blind_implementation_fails_the_batch(seeded_session, monkeypatch):
    """B-2：一个全盲实现不能拿到"通过"。"""
    from medgate.evaluation import runner

    monkeypatch.setattr(runner, "run_case", lambda *a, **k: _blind_result())
    report = runner.run_offline_evaluation(seeded_session, [_sample()])
    assert report["passed"] is False
    assert report["verdict"] == "不通过"
    assert any("漏报" in item for item in report["hard_failures"])


def _blind_result():
    from medgate.orchestration.case import CaseResult

    return CaseResult(
        case_id="S1", status="completed", version_key={}, clues=(), coverage={})


def test_r10b2_empty_sample_set_is_not_a_pass(seeded_session):
    """B-2：什么都没测 ≠ 通过。"""
    from medgate.evaluation import runner

    report = runner.run_offline_evaluation(seeded_session, [])
    assert report["passed"] is False
    assert any("评测集为空" in item for item in report["hard_failures"])


def test_r10b2_execution_failure_is_not_a_pass(seeded_session, monkeypatch):
    """B-2：判定层抛异常的样本不得被计为通过样本。"""
    from medgate.evaluation import runner

    def _boom(*args, **kwargs):
        raise RuntimeError("判定层炸了")

    monkeypatch.setattr(runner, "run_case", _boom)
    report = runner.run_offline_evaluation(seeded_session, [_sample()])
    assert report["passed"] is False
    assert any("执行失败" in item for item in report["hard_failures"])


def test_r10b2_accuracy_denominator_is_gold_not_output(seeded_session, monkeypatch):
    """B-2：准确率分母必须是金标期望数（用实现产出数当分母，全盲能算 100%）。"""
    from medgate.evaluation import runner

    monkeypatch.setattr(runner, "run_case", lambda *a, **k: _blind_result())
    report = runner.run_offline_evaluation(seeded_session, [_sample()])
    check = next(c for c in report["threshold_checks"] if c["name"] == "线索分类准确率")
    assert check["actual"] == 0.0
    assert check["waived"] is False


def test_r10b2_waived_threshold_is_not_a_pass(seeded_session):
    """B-2：不可计算的阈值（豁免）不得等价于达标。"""
    from medgate.evaluation import runner

    sample = _sample(categories=())
    sample.expectation["expect_clue_categories"] = []
    report = runner.run_offline_evaluation(seeded_session, [sample])
    assert report["passed"] is False


# =====================================================================
# B-3：阻断路径的覆盖率形状
# =====================================================================

def test_r10b3_blocked_path_coverage_has_same_shape(seeded_session):
    """B-3：blocked 路径的 coverage 必须是 {cost:{}, drug:{}}，不能是平铺结构。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "B3-1", "region": "江西-南昌", "service_date": "2026-03-14",
        "declared_catalog_version": "NRDL-2024",
        "lines": [{"line_ref": "L1", "local_code": "XY0001",
                   "name": "阿莫西林胶囊", "spec": "0.25g", "price": 0.35, "unit": "粒"}],
        "prescriptions": [],
    }
    result = run_case(case, session=seeded_session)
    assert result.status == "blocked"
    coverage = result.coverage
    assert "cost" in coverage and "drug" in coverage
    assert coverage["cost"]["undetermined_lines"] >= 0


# =====================================================================
# B-4：混合件里的服务项目不得被报成"收了没开"
# =====================================================================

def test_r10b4_service_item_in_mixed_case_is_not_a_cross_gate_conflict(seeded_session):
    """B-4：1 张阿莫西林处方 + 阿莫西林收费 + 静脉输液服务项。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "B4-1", "region": "江西-南昌", "service_date": "2026-03-14",
        "lines": [
            {"line_ref": "L1", "local_code": "XY0001", "name": "阿莫西林胶囊",
             "spec": "0.25g", "price": 0.35, "unit": "粒"},
            {"line_ref": "L2", "local_code": "FY0001", "name": "静脉输液",
             "price": 5.0, "unit": "次", "mapping_type": "service_item"},
        ],
        "prescriptions": [
            {"rx_ref": "RX1", "name": "阿莫西林胶囊", "dosage_form": "胶囊",
             "spec": "0.25g", "dose": 0.25, "dose_unit": "g", "dose_basis": "single"},
        ],
    }
    result = run_case(case, session=seeded_session)
    assert not [c for c in result.conflicts if c.get("subject") == "静脉输液"], \
        result.conflicts


# =====================================================================
# B-5：未知编码体系不得被静默当成"非药品行"
# =====================================================================

def test_r10b5_unknown_code_system_is_flagged_not_skipped(seeded_session):
    """B-5：体系认不出来 → 出线索 + 计入未判定（不得默认放行）。"""
    from medgate.cost.gate import run_cost_gate

    session = seeded_session
    key = _version_key(session)
    # 把在册药品的编码体系改成无法识别的取值
    from medgate.models import CodeMapping

    row = session.scalars(
        select(CodeMapping).where(CodeMapping.code == "Z200701")
    ).one()
    row.code_system = "药品分类与代码X"
    session.flush()

    # 明细自带医保码与体系 → 编码层判有效，体系不可识别的问题只会在
    # **闸门分流**处暴露（这正是评审探针的形状）。
    lines = [{"line_ref": "L1", "code": "Z200701",
              "code_system": "药品分类与代码", "name": "阿莫西林胶囊",
              "spec": "0.25g", "price": 9999.0, "unit": "粒"}]
    result = run_cost_gate(session, lines, key)
    assert result.coverage["undetermined_lines"] == 1
    assert any(c["category"] == "信息缺失" for c in result.clues)
    assert any("无法识别" in (c.get("quote") or "") for c in result.clues)


# =====================================================================
# B-9：否定 / 疑似诊断
# =====================================================================

def test_r10b9_negated_diagnosis_is_not_a_hit(seeded_session):
    """B-9：「无2型糖尿病」「排除2型糖尿病」不得被当成命中。"""
    from medgate.elements import case_elements, load_index

    session = seeded_session
    import datetime

    day = datetime.date(2026, 3, 14)
    index = load_index(session, day)
    case = case_elements(session, [{"name": "无2型糖尿病"}], day, index)
    assert "E-DM-2TYPE" not in case.codes
    assert "E-DM-2TYPE" in case.negated_codes


def test_r10b9_suspected_diagnosis_is_undetermined_not_violation(seeded_session):
    """B-9：疑似表述 → 支付范围判未判定（不是"不符"）。"""
    from medgate.cost.scope import SCOPE_UNKNOWN, evaluate_scope

    session = seeded_session
    key = _version_key(session)
    result = evaluate_scope(
        session,
        restriction_text="限用于 2 型糖尿病患者",
        diagnoses=[{"name": "2型糖尿病?"}],
        version_key=key,
    )
    assert result.state == SCOPE_UNKNOWN


# =====================================================================
# B-10：导入与协议期的"不确定被静默当成确定"
# =====================================================================

def test_r10b10_blank_primary_flag_is_not_treated_as_primary(seeded_session):
    """B-10②：主用映射留空 = 未声明主用，不得默认"是"。"""
    from medgate.coding.importer import import_code_links

    session = seeded_session
    path = SEED_DIR.parent / ".testtmp" / f"map_{uuid.uuid4().hex}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "映射类型,院内编码,院内名称,医保编码体系,医保编码,医保名称,要素标签,"
        "旧项目编码,价格版本,主用映射,生效日期,失效日期,来源\n"
        "药品,XY0001,阿莫西林胶囊,药品分类与代码,Z200701,,,,,否,2026-01-01,2026-12-31,示例\n"
        "药品,XY0001,阿莫西林胶囊,药品分类与代码,Z200702,,,,,,2026-01-01,2026-12-31,示例\n",
        encoding="utf-8")
    try:
        report = import_code_links(path, session)
        assert any(i.level == "warning" and "主用映射" in i.field
                   for i in report.issues), report.issues
    finally:
        path.unlink(missing_ok=True)


def test_r10b10_price_item_mapping_is_not_silently_last(seeded_session):
    """B-10①：新旧项目映射一对多时不得静默取末条。"""
    from medgate.coding.review import _price_item_alignment

    session = seeded_session
    import datetime

    day = datetime.date(2026, 3, 14)
    from medgate.models import PriceItemMapping

    session.add(PriceItemMapping(
        old_code="07010200", new_code="07010201", old_name="静脉输液",
        new_name="静脉注射", guide_batch="第17批",
        effective_from=datetime.date(2026, 1, 1),
        effective_to=datetime.date(2026, 12, 31), source_ref="示例"))
    session.add(PriceItemMapping(
        old_code="07010200", new_code="07010202", old_name="静脉输液",
        new_name="静脉输注", guide_batch="第18批",
        effective_from=datetime.date(2026, 1, 1),
        effective_to=datetime.date(2026, 12, 31), source_ref="示例"))
    session.flush()
    alignment = _price_item_alignment(session, "07010200", day)
    assert alignment is not None
    assert alignment.get("ambiguous") is True
    assert len(alignment.get("candidates") or []) == 2


def test_r10b10_unparsable_protocol_is_not_treated_as_forever_valid(seeded_session):
    """B-10③：协议期写成一句人话 → 不得落成"永远在协议期内"。"""
    import datetime

    from medgate.catalog.importer import import_catalog
    from medgate.cost.protocol import PROTOCOL_NONE, evaluate_protocol_status
    from medgate.models import CatalogEntry

    session = seeded_session
    path = SEED_DIR.parent / ".testtmp" / f"cat_{uuid.uuid4().hex}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "通用名,剂型,规格,甲乙类,医保支付范围,支付标准,限价是否公开,协议期,"
        "目录版本,生效日期,失效日期,来源\n"
        "测试药品片,片剂,0.5g,甲,,0.35,是,详见协议,NRDL-2025,2026-01-01,2026-12-31,示例\n",
        encoding="utf-8")
    try:
        report = import_catalog(path, session)
        assert any(i.level == "warning" and i.field == "protocol_period"
                   for i in report.issues), report.issues
        entry = session.scalars(
            select(CatalogEntry).where(CatalogEntry.generic_name == "测试药品片")
        ).one()
        evaluation = evaluate_protocol_status(
            session, entry, datetime.date(2026, 3, 14))
        assert evaluation.state == PROTOCOL_NONE
        assert evaluation.determined is False
    finally:
        path.unlink(missing_ok=True)


# =====================================================================
# B-11：耗材行
# =====================================================================

def test_r10b11_consumable_line_does_not_report_drug_violations(seeded_session):
    """B-11：耗材行恒走药品映射 → 误出"编码不符 + 目录不符"。"""
    from medgate.cost.gate import run_cost_gate

    session = seeded_session
    key = _version_key(session)
    lines = [{"line_ref": "L1", "local_code": "CL0001", "name": "一次性输液器",
              "price": 3.0, "unit": "个", "mapping_type": "consumable"}]
    result = run_cost_gate(session, lines, key)
    assert not [c for c in result.clues if c["category"] == "目录不符"]

# =====================================================================
# B-6：外部标注通道不得静默丢数据
# =====================================================================

def test_r10b6_single_annotated_sample_goes_to_arbitration():
    """B-6①：单边标注的样本必须进仲裁队列（只统计不仲裁 = 把它丢掉）。"""
    from medgate.evaluation.gold import AnnotationFile, compare_annotations_full

    ann_a = AnnotationFile(annotator="A", annotations={"S1": ["限价不符"]})
    ann_b = AnnotationFile(annotator="B", annotations={})
    full = compare_annotations_full(ann_a, ann_b)
    assert full.stats["only_annotated_by_a"] == 1
    assert [item.sample_id for item in full.conflicts] == ["S1"]
    assert full.conflicts[0].kind == "only_a"


def test_r10b6_arbitration_is_accepted_for_any_sample_id():
    """B-6②：仲裁裁决按 sample_id 全量接收（不限于两人分歧的样本）。"""
    from medgate.evaluation.gold import AnnotationFile, apply_external_gold

    class _Sample:
        def __init__(self, sample_id, expectation):
            self.sample_id = sample_id
            self.expectation = expectation

    samples = [_Sample("S1", {"expect_clue_categories": ["限价不符"]}),
               _Sample("S2", {"expect_clue_categories": ["限价不符"]})]
    ann_a = AnnotationFile(annotator="A", annotations={
        "S1": ["限价不符"], "S2": ["限价不符"]})
    ann_b = AnnotationFile(annotator="B", annotations={
        "S1": ["限价不符"], "S2": ["限价不符"]})
    _, report = apply_external_gold(
        samples, ann_a, ann_b,
        arbitration={"S2": ["支付范围不符"]},   # 两人一致，但仲裁推翻
    )
    assert report["arbitration_applied"] == 1
    assert samples[1].expectation["expect_clue_categories"] == ["支付范围不符"]
    assert samples[1].expectation["gold_source"] == "external_arbitrated"


def test_r10b6_external_gold_replaces_undetermined_and_blocked():
    """B-6③：外部标注也能给未判定 / 阻断期望。"""
    from medgate.evaluation.gold import AnnotationFile, apply_external_gold

    class _Sample:
        def __init__(self, sample_id, expectation):
            self.sample_id = sample_id
            self.expectation = expectation

    samples = [_Sample("S1", {"expect_clue_categories": [],
                              "expect_undetermined": False,
                              "expect_blocked": False})]
    ann_a = AnnotationFile(
        annotator="A",
        annotations={"S1": {"categories": [], "expect_undetermined": True,
                            "expect_blocked": True}},
        extras={"S1": {"expect_undetermined": True, "expect_blocked": True}},
    )
    ann_b = AnnotationFile(
        annotator="B",
        annotations={"S1": {"categories": [], "expect_undetermined": True,
                            "expect_blocked": True}},
        extras={"S1": {"expect_undetermined": True, "expect_blocked": True}},
    )
    apply_external_gold(samples, ann_a, ann_b)
    assert samples[0].expectation["expect_undetermined"] is True
    assert samples[0].expectation["expect_blocked"] is True


def test_r10b6_gold_report_distinguishes_never_applied():
    """B-6④：external_coverage_rate=0 有两种情形，必须区分。"""
    from medgate.evaluation.gold import gold_report

    class _Sample:
        def __init__(self, expectation):
            self.expectation = expectation

    never = gold_report([_Sample({"expect_clue_categories": []})])
    assert never["external_applied"] is False
    applied = gold_report([_Sample({"expect_clue_categories": [],
                                    "gold_source": "synthetic"})])
    assert applied["external_applied"] is True
    assert applied["synthetic_only"] is True


# =====================================================================
# B-7：身份凭据与资格自证
# =====================================================================

def test_r10b7_api_requires_a_credential(api_client):
    """B-7①：只带 X-Actor 不带凭据 → 401（此前明文头即可冒名）。"""
    signed = api_client.post(
        "/cases/B7-1/sign",
        json={"gate": "cost", "conclusion": "agree", "reason": "冒名"},
        headers={"X-Actor": quote("李医保")})
    assert signed.status_code == 401


def test_r10b7_write_endpoints_require_a_credential(api_client):
    """R11-Z-10：受理与抽取（会写库 / 会出域）必须带凭据。"""
    payload = {"case_id": "B7-1w", "region": "江西-南昌",
               "service_date": "2026-03-14", "lines": []}
    assert api_client.post("/cases", json=payload).status_code == 401
    assert api_client.post("/intake/extract",
                           json={"raw_material": "阿莫西林胶囊"}).status_code == 401


def test_r10b7_credential_and_declared_actor_must_match(api_client):
    """B-7①：令牌与 X-Actor 不一致 → 403。"""
    response = api_client.post(
        "/cases", json={"case_id": "B7-2", "region": "江西-南昌",
                        "service_date": "2026-03-14", "lines": []},
        headers={"X-Actor": quote("李医保"), "X-Token": COST_TOKEN})
    assert response.status_code == 201
    case_id = response.json()["case_id"]
    signed = api_client.post(
        f"/cases/{case_id}/sign",
        json={"gate": "cost", "conclusion": "agree", "reason": "冒名"},
        headers={"X-Actor": quote("张药师"), "X-Token": COST_TOKEN})
    assert signed.status_code == 403


def test_r10b7_evidence_pack_endpoint_requires_identity(api_client):
    """B-7②：证据包端点必须挂身份校验。"""
    response = api_client.post("/appeals/1/evidence-pack")
    assert response.status_code == 401


def test_r10b7_appeal_role_is_checked_against_registry(api_client):
    """B-7③：复议角色不得取申诉单自身的 required_role（校验恒真）。"""
    from medgate.orchestration.appeal import build_evidence_pack, submit_appeal
    from medgate.orchestration.signoff import open_case, sign

    with api_client.db_session() as session:
        case = json.loads((SEED_DIR / "case_sample.json").read_text(encoding="utf-8"))
        case["case_id"] = "B7-3"
        from medgate.orchestration import run_case

        result = run_case(case, session=session)
        case_id = open_case(session, result, raw_case=case)["case_id"]
        session.flush()
        sign(session, case_id, gate="cost", role="医保办审核员",
             actor="李医保", conclusion="agree", reason="已核")
        sign(session, case_id, gate="drug", role="临床药师",
             actor="张药师", conclusion="agree", reason="已核")
        session.flush()
        clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
        submitted = submit_appeal(
            session, case_id=case_id, clue_id=f"fee_line:{clue['subject_ref']}",
            appellant_role="医保办审核员", reason="合理用药", expected_action="撤销线索")
        build_evidence_pack(session, submitted["appeal_id"])
        session.commit()
        appeal_id = submitted["appeal_id"]

    # 规则维护岗不在该线索主体对应的角色里 → 不得终审
    decided = api_client.post(
        f"/appeals/{appeal_id}/decision",
        json={"decision": "撤销线索", "reason": "我路过的"},
        headers={"X-Actor": quote("王维护"), "X-Token": MAINTAINER_TOKEN})
    assert decided.status_code == 403
    assert "HB-9" in json.dumps(decided.json(), ensure_ascii=False)


# =====================================================================
# B-8：升级不放行
# =====================================================================

def test_r10b8_escalated_gate_cannot_be_archived(api_client):
    """B-8：cost=escalate → 另一侧签完也不得归档。"""
    from medgate.orchestration import run_case
    from medgate.orchestration.signoff import open_case, sign

    with api_client.db_session() as session:
        case = json.loads((SEED_DIR / "case_sample.json").read_text(encoding="utf-8"))
        case["case_id"] = "B8-1"
        result = run_case(case, session=session)
        case_id = open_case(session, result, raw_case=case)["case_id"]
        session.flush()
        escalated = sign(session, case_id, gate="cost", role="医保办审核员",
                         actor="李医保", conclusion="escalate", reason="需上级确认")
        assert escalated["ok"] is True, escalated
        assert escalated["status"] == "G1_PENDING"
        signed = sign(session, case_id, gate="drug", role="临床药师",
                      actor="张药师", conclusion="agree", reason="已核")
        assert signed["status"] != "G1_BOTH_SIGNED", signed
        session.commit()

    archived = api_client.post(f"/cases/{case_id}/archive",
                                json={"reason": "结案"},
                                headers={"X-Actor": quote("李医保"),
                                         "X-Token": COST_TOKEN})
    assert archived.status_code == 409


# =====================================================================
# B-12 / B-13：就绪判定与阻断留痕
# =====================================================================

def test_r10b13_blocked_case_is_still_recorded(api_client):
    """B-13：硬阻断的 409 也必须入卷留痕（此前一个字节都没落库）。"""
    payload = {"case_id": "B13-1", "region": "江西-南昌",
               "service_date": "2026-03-14",
               "declared_catalog_version": "NRDL-2024",
               "lines": [{"line_ref": "L1", "local_code": "XY0001",
                          "name": "阿莫西林胶囊", "spec": "0.25g",
                          "price": 0.35, "unit": "粒"}],
               "prescriptions": []}
    response = api_client.post("/cases", json=payload,
                               headers={"X-Actor": quote("李医保"),
                                        "X-Token": "fr10-token-li-yibao-01"})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "BLOCKED"
    assert detail["persist"]["committed"] is True
    stored = api_client.get("/cases/B13-1", headers={
        "X-Actor": quote("李医保"), "X-Token": "fr10-token-li-yibao-01"})
    assert stored.status_code == 200
    assert stored.json()["status"] == "BLOCKED"
    trail = api_client.get("/cases/B13-1/audit", headers={
        "X-Actor": quote("李医保"), "X-Token": "fr10-token-li-yibao-01"}).json()
    assert trail["events"], "阻断件也必须有审计留痕"


def test_r10b12_ready_is_column_level(api_client):
    """B-12：就绪判定必须到列级（老库缺列时 /ready 不能报 200）。"""
    from medgate.db import get_engine
    from medgate.schema import diff_schema

    diff = diff_schema(get_engine())
    assert diff.ok, diff.to_dict()
    ready = api_client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
