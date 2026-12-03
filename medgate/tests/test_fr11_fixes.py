"""第 11 轮评审 11 条阻断的回归用例（R11-Z-1 ~ Z-11）。

每条用例钉死一条评审结论：**修前会错、修后必须对**。
特别地，Z-1 用的是 **run_case 端到端**口径 —— 第 10 轮我只在门级
（run_cost_gate）测，台账线索在**案件级**被 HB-4 丢弃这件事被掩盖了。
"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest

from medgate import config, db

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
COST_ACTOR = "李医保"
COST_TOKEN = "fr11-token-li-yibao-01"
DRUG_ACTOR = "张药师"
DRUG_TOKEN = "fr11-token-zhang-yaoshi"


@pytest.fixture()
def seeded(monkeypatch):
    """全套种子 + 演示账户凭据。"""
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

    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fr11.db'}")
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
        register_signer(s, COST_ACTOR, "医保办审核员")
        register_signer(s, DRUG_ACTOR, "临床药师")
        register_signer(s, "赵医保", "医保办审核员")
        register_signer(s, "王维护", "规则维护岗")
        register_credential(s, COST_ACTOR, COST_TOKEN)
        register_credential(s, DRUG_ACTOR, DRUG_TOKEN)
        register_credential(s, "赵医保", "fr11-token-zhao-yibao")
        s.commit()
    yield create_app
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _publish(session, rule_code, *, scope_type="global", scope_value=None):
    """三方确认后发布一条规则。"""
    from medgate.models import RuleCandidate
    from medgate.rules import confirm, release_rule, required_confirmer_roles
    from sqlalchemy import select

    candidate = session.scalars(
        select(RuleCandidate).where(RuleCandidate.rule_code == rule_code)
    ).one()
    for role in required_confirmer_roles(candidate):
        confirm(session, candidate, reviewer=f"{role}·王", role=role, note="核对原文无误")
    session.flush()
    return release_rule(session, rule_code=rule_code, scope_type=scope_type,
                        scope_value=scope_value, released_by="王维护")


def _case(case_id="FR11-1", *, price=0.50, diagnoses=None, lines=None):
    return {
        "case_id": case_id,
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "allergies": [],
        "diagnoses": diagnoses if diagnoses is not None else [{"name": "2型糖尿病"}],
        "lines": lines if lines is not None else [
            {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
             "spec": "0.5g", "price": price, "unit": "片"},
        ],
        "prescriptions": [],
    }


# =====================================================================
# Z-1：台账新产线索在**案件级**不得被 HB-4 丢弃
# =====================================================================

def test_r11z1_ledger_clue_survives_at_case_level(seeded):
    """Z-1：发布属地增补规则 → 案件级线索集里要有它（quote 非空、依据完整）。

    **价格取 0.35**（R12-S-1''）：此前取 0.50，同时违反目录标准 0.42 与台账 0.30 ——
    内置线索 + bind 改写路径就能满足全部断言，用例**没有判别力**
    （把 `PublishedRule` 的原文字段传参删掉，用例仍绿）。
    0.35 只违反台账 0.30，必须由台账线索才能覆盖。
    """
    from medgate.orchestration import run_case
    from medgate.models import RuleCandidate
    from sqlalchemy import select as _select

    with db.session_scope() as s:
        assert _publish(s, "COST-LIMIT-LOCAL-001")["ok"] is True
        candidate = s.scalars(
            _select(RuleCandidate).where(
                RuleCandidate.rule_code == "COST-LIMIT-LOCAL-001")
        ).one()
        result = run_case(_case(price=0.35), session=s)
        limit = [c for c in result.clues if c["category"] == "限价不符"]
        assert limit, f"案件级线索集里没有限价不符：{result.clues}"
        clue = limit[0]
        assert clue["rule_code"] == "COST-LIMIT-LOCAL-001", clue
        assert clue["quote"], "台账线索的 quote 不能为空（空会被 HB-4 丢弃）"
        # 依据文本必须与**候选的原条款文本逐字相同**（R12-S-1''：断言字段本身）
        assert candidate.source_clause_text in clue["quote"], clue["quote"]
        assert clue["source_ref"], "台账线索必须带出处"
        assert clue["version_triple"]
        assert result.dropped_clues == 0, result.dropped_clues


def test_r11z1_published_rule_carries_original_clause_text(seeded):
    """Z-1：PublishedRule 必须带候选的原文与来源。"""
    from medgate.rules import resolver

    with db.session_scope() as s:
        _publish(s, "COST-LIMIT-001")
        rules = resolver.published_rules(s)
        assert rules
        rule = rules[0]
        assert rule.source_clause_text, "PublishedRule 缺原条款文本"
        assert rule.rule_name
        assert resolver._rule_quote(rule), "quote 取不到原文"


# =====================================================================
# Z-2：COST-SCOPE 族 DSL 的方向
# =====================================================================

def test_r11z2_scope_family_dsl_is_not_inverted(seeded):
    """Z-2：「病例含限定要素 = 合规」的 DSL，不得在合规病例上出支付范围不符。"""
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        assert _publish(s, "COST-SCOPE-002")["ok"] is True
        result = run_case(_case(diagnoses=[{"name": "2型糖尿病"}]), session=s)
        scope_clues = [c for c in result.clues if c["category"] == "支付范围不符"]
        assert not scope_clues, f"合规病例被误报支付范围不符：{scope_clues}"


def test_r11z2_scope_family_reports_violation_when_clause_not_met(seeded):
    """Z-2 反向：条款要素不满足（且病例要素可解析）→ 台账应出支付范围不符。"""
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        _publish(s, "COST-SCOPE-002")
        result = run_case(_case(diagnoses=[{"name": "上呼吸道感染"}]), session=s)
        scope_clues = [c for c in result.clues if c["category"] == "支付范围不符"]
        assert scope_clues, "条款不满足却没出线索"


def test_r11z2_scope_family_does_not_fire_when_elements_unresolvable(seeded):
    """Z-2：病例要素不可解析 → 未判定，不是"不满足"（CR-1）。"""
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        _publish(s, "COST-SCOPE-002")
        result = run_case(_case(diagnoses=[{"name": "未登记的对照病种"}]), session=s)
        scope_clues = [c for c in result.clues if c["category"] == "支付范围不符"]
        assert not scope_clues, f"要素不可解析却出了违规线索：{scope_clues}"


# =====================================================================
# Z-3：语气判定不跨诊断串味
# =====================================================================

def test_r11z3_negation_marker_does_not_leak_to_next_diagnosis():
    """Z-3：「无高血压，2型糖尿病」里的 2 型糖尿病不得被判成 negated。"""
    from medgate.elements import match_elements_detailed
    from medgate.models import ScopeElement
    from datetime import date

    elements = [
        ScopeElement(code="E-DM-2TYPE", name="2型糖尿病", parent_code="E-DM-DM",
                     aliases="2型糖尿病", effective_from=date(2026, 1, 1),
                     effective_to=date(2026, 12, 31), source_ref=""),
        ScopeElement(code="E-HTN", name="高血压", parent_code=None, aliases="高血压",
                     effective_from=date(2026, 1, 1),
                     effective_to=date(2026, 12, 31), source_ref=""),
    ]
    hits = {h.element.code: h.state
            for h in match_elements_detailed("无高血压，2型糖尿病", elements)}
    assert hits.get("E-DM-2TYPE") == "confirmed", hits
    assert hits.get("E-HTN") == "negated", hits


def test_r11z3_same_content_same_result_regardless_of_split():
    """Z-3：写成一行还是两行，结论必须一致。"""
    from medgate.elements import match_elements_detailed
    from medgate.models import ScopeElement
    from datetime import date

    element = ScopeElement(code="E-DM-2TYPE", name="2型糖尿病", parent_code=None,
                           aliases="2型糖尿病", effective_from=date(2026, 1, 1),
                           effective_to=date(2026, 12, 31), source_ref="")
    one = match_elements_detailed("无高血压，2型糖尿病", [element])
    two = match_elements_detailed("无高血压", [element]) + \
        match_elements_detailed("2型糖尿病", [element])
    assert one[0].state == two[0].state == "confirmed"


def test_r11z3_clause_with_inner_space_still_matches():
    """Z-3：条款写成「限用于 2 型糖尿病患者」（词内带空格）仍要匹配到。"""
    from medgate.elements import match_elements
    from medgate.models import ScopeElement
    from datetime import date

    element = ScopeElement(code="E-DM-2TYPE", name="2型糖尿病", parent_code=None,
                           aliases="2型糖尿病", effective_from=date(2026, 1, 1),
                           effective_to=date(2026, 12, 31), source_ref="")
    hits = match_elements("限用于 2 型糖尿病患者", [element])
    assert [e.code for e in hits] == ["E-DM-2TYPE"]


# =====================================================================
# Z-4：疑似表述只影响相关要素
# =====================================================================

def test_r11z4_unrelated_suspicion_does_not_downgrade(seeded):
    """Z-4：病例挂着「疑似房颤」，不影响「限用于 2 型糖尿病」的确定命中。"""
    from medgate.cost.scope import SCOPE_MATCHED, evaluate_scope

    with db.session_scope() as s:
        from medgate.catalog import resolve_version_key

        key = resolve_version_key(s, "江西-南昌", "2026-03-14")
        result = evaluate_scope(
            s, restriction_text="限用于 2 型糖尿病患者",
            diagnoses=[{"name": "2型糖尿病"}, {"name": "疑似房颤"}],
            version_key=key,
        )
        assert result.state == SCOPE_MATCHED, result.reason


def test_r11z4_relevant_suspicion_still_downgrades(seeded):
    """Z-4：与条款相关的疑似表述仍要判未判定。"""
    from medgate.cost.scope import SCOPE_UNKNOWN, evaluate_scope

    with db.session_scope() as s:
        from medgate.catalog import resolve_version_key

        key = resolve_version_key(s, "江西-南昌", "2026-03-14")
        result = evaluate_scope(
            s, restriction_text="限用于 2 型糖尿病患者",
            diagnoses=[{"name": "疑似2型糖尿病"}],
            version_key=key,
        )
        assert result.state == SCOPE_UNKNOWN


def test_r11z4_drug_side_also_reads_suspicion(seeded):
    """Z-4：用药侧也要按同一判据处理疑似表述（两闸不能处置相反）。"""
    from medgate.drugs.review import IND_UNKNOWN, evaluate_prescription
    from medgate.catalog import resolve_version_key

    with db.session_scope() as s:
        key = resolve_version_key(s, "江西-南昌", "2026-03-14")
        rx = {"rx_ref": "RX1", "name": "二甲双胍缓释片", "dosage_form": "片剂",
              "spec": "0.5g", "dose": 500, "dose_unit": "mg", "dose_basis": "daily"}
        result = evaluate_prescription(
            s, rx, key, diagnoses=[{"name": "疑似2型糖尿病"}], rx_ref="RX1")
        assert result["states"]["indication"] == IND_UNKNOWN, result["states"]


# =====================================================================
# Z-5：升级不放行（归档门不得放行 escalate 的闸门）
# =====================================================================

def test_r11z5_escalated_gate_is_not_archivable(seeded):
    """Z-5：只签了一侧（另一侧 escalate）→ 不得归档。"""
    from medgate.orchestration.signoff import can_archive, open_case, sign
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        result = run_case(_case(), session=s)
        case_id = open_case(s, result, raw_case=_case())["case_id"]
        s.flush()
        sign(s, case_id, gate="cost", role="医保办审核员", actor=COST_ACTOR,
             conclusion="agree", reason="费用侧已核")
        escalated = sign(s, case_id, gate="drug", role="临床药师", actor=DRUG_ACTOR,
                         conclusion="escalate", reason="需上级确认")
        assert escalated["ok"] is True
        assert escalated["status"] != "G1_BOTH_SIGNED"
        assert can_archive(s, case_id)["allowed"] is False


def test_r11z5_waived_gate_counts_as_signed(seeded):
    """Z-5 回归：免除声明仍算"已签"（显式出口不能被误伤）。"""
    from medgate.orchestration.signoff import can_archive, open_case, sign, waive_gate
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        case = _case(lines=[])
        result = run_case(case, session=s)
        case_id = open_case(s, result, raw_case=case)["case_id"]
        s.flush()
        sign(s, case_id, gate="cost", role="医保办审核员", actor=COST_ACTOR,
             conclusion="agree", reason="费用侧已核")
        waived = waive_gate(s, case_id, gate="drug", actor="王维护",
                            role="规则维护岗", reason="本件无用药条目")
        assert waived["ok"] is True, waived
        assert can_archive(s, case_id)["allowed"] is True


# =====================================================================
# Z-6：签核结论的值域
# =====================================================================

def test_r11z6_library_rejects_unknown_conclusion(seeded):
    """Z-6：库层对未知结论必须拒绝（此前走 else 被当成"已认可"）。"""
    from medgate.orchestration.signoff import open_case, sign
    from medgate.orchestration import run_case

    with db.session_scope() as s:
        result = run_case(_case(), session=s)
        case_id = open_case(s, result, raw_case=_case())["case_id"]
        s.flush()
        bad = sign(s, case_id, gate="cost", role="医保办审核员", actor=COST_ACTOR,
                   conclusion="ESCALATE", reason="大写")
        assert bad["ok"] is False
        assert "结论" in bad["reason"]


def test_r11z6_http_rejects_unknown_conclusion(seeded):
    """Z-6：接口层 422（值域受控），不靠库层兜。"""
    from fastapi.testclient import TestClient

    app = seeded()
    with TestClient(app) as client:
        response = client.post(
            "/cases/FR11-1/sign",
            json={"gate": "cost", "conclusion": "ESCALATE", "reason": "大写"},
            headers={"X-Actor": quote(COST_ACTOR), "X-Token": COST_TOKEN},
        )
        assert response.status_code == 422, response.text


# =====================================================================
# Z-7：负样本豁免不自证
# =====================================================================

def test_r11z7_negative_sample_cannot_manufacture_exempt_clues(seeded, monkeypatch):
    """Z-7：狂造提示类线索的坏实现必须被判不通过。"""
    import medgate.evaluation.runner as runner_module
    from medgate.evaluation import build_evaluation_set, run_offline_evaluation

    with db.session_scope() as s:
        samples = build_evaluation_set(s)
        original = runner_module.run_case

        class _Fake:
            """只带评测器要读的那几个字段（CaseResult 的 clues 是 tuple，不能 append）。"""

            def __init__(self, base, clues):
                self.clues = clues
                self.status = base.status
                self.coverage = base.coverage
                self.version_key = base.version_key

        def _flood(case, session=None):
            base = original(case, session=session)
            clues = [dict(c, group="advisory") for c in base.clues]
            for i in range(20):
                clues.append({
                    "category": "说明书提示", "rule_code": "X", "quote": "q",
                    "source_ref": "s", "version_triple": "v",
                    "subject_type": "prescription", "subject_ref": f"RX{i}",
                    "group": "advisory",
                })
            return _Fake(base, clues)

        monkeypatch.setattr(runner_module, "run_case", _flood)
        report = run_offline_evaluation(s, samples)
        assert report["passed"] is False, report["hard_failures"]
        assert any("非违规线索" in item for item in report["hard_failures"]), \
            report["hard_failures"]


def test_r11z7_exemption_set_is_a_fixed_whitelist():
    """Z-7：豁免集必须来自 codes.py 的受控登记，不能由实现产出自证。"""
    from medgate.codes import CATEGORY_GROUP, GROUP_ADVISORY, GROUP_CANDIDATE
    from medgate.evaluation.runner import ALLOWED_NON_VIOLATION

    expected = {c for c, g in CATEGORY_GROUP.items()
                if g in (GROUP_ADVISORY, GROUP_CANDIDATE)}
    assert ALLOWED_NON_VIOLATION == frozenset(expected)
    assert "限价不符" not in ALLOWED_NON_VIOLATION
    assert "支付范围不符" not in ALLOWED_NON_VIOLATION


# =====================================================================
# Z-8：无映射服务项目不回落药品判定
# =====================================================================

def test_r11z8_service_item_without_mapping_is_not_treated_as_drug(seeded):
    """Z-8：行内声明是服务项目但没有 M4 映射 → 不得回落成药品行。"""
    from medgate.orchestration import run_case

    case = {
        "case_id": "FR11-8", "region": "江西-南昌", "service_date": "2026-03-14",
        "lines": [{"line_ref": "L1", "local_code": "FY9999", "name": "未见映射的服务项目",
                   "price": 5.0, "unit": "次", "mapping_type": "service_item"}],
        "prescriptions": [],
    }
    with db.session_scope() as s:
        result = run_case(case, session=s)
        catalog_clues = [c for c in result.clues if c["category"] == "目录不符"]
        assert not catalog_clues, f"服务项目被误报目录不符：{catalog_clues}"
        conflicts = [c for c in result.conflicts]
        assert not conflicts, f"服务项目造出了跨闸门冲突：{conflicts}"


# =====================================================================
# Z-9：属地过滤
# =====================================================================

def test_r11z9_other_region_local_rule_is_not_applied(seeded):
    """Z-9：上海案件不得套用南昌的属地增补规则。"""
    from medgate.rules import resolver

    with db.session_scope() as s:
        _publish(s, "COST-LIMIT-LOCAL-001")
        resolution = resolver.resolve_for_check(
            s, family="COST-LIMIT", regions=("上海", "江苏", "CN"))
        assert resolution.rule is None, resolution.rule
        assert "属地" in resolution.reason, resolution.reason


def test_r11z9_local_rule_needs_confirmed_region(seeded):
    """Z-9：属地未确认（只有 CN）时不得套用属地增补规则。"""
    from medgate.rules import resolver

    with db.session_scope() as s:
        _publish(s, "COST-LIMIT-LOCAL-001")
        resolution = resolver.resolve_for_check(s, family="COST-LIMIT", regions=("CN",))
        assert resolution.rule is None, resolution.rule


def test_r11z9_matching_region_still_applies(seeded):
    """Z-9 回归：南昌案件仍要能套用南昌的属地增补规则。"""
    from medgate.rules import resolver

    with db.session_scope() as s:
        _publish(s, "COST-LIMIT-LOCAL-001")
        resolution = resolver.resolve_for_check(
            s, family="COST-LIMIT", regions=("南昌", "江西", "CN"))
        assert resolution.rule is not None, resolution.reason
        assert resolution.rule.namespace == "LOCAL-南昌-2026-001"


# =====================================================================
# Z-10：写端点的凭据
# =====================================================================

def test_r11z10_write_endpoints_require_credential(seeded):
    """Z-10：受理 / 抽取 / 影子运行都必须带凭据。"""
    from fastapi.testclient import TestClient

    app = seeded()
    with TestClient(app) as client:
        payload = {"case_id": "Z10-1", "region": "江西-南昌",
                   "service_date": "2026-03-14", "lines": []}
        assert client.post("/cases", json=payload).status_code == 401
        assert client.post("/intake/extract",
                           json={"raw_material": "阿莫西林"}).status_code == 401
        assert client.post("/shadow/run", json=payload).status_code == 401


def test_r11z10_duplicate_case_id_is_rejected(seeded):
    """Z-10：同一 case_id 重提会覆盖卷宗 → 必须拒绝。"""
    from fastapi.testclient import TestClient

    app = seeded()
    with TestClient(app) as client:
        headers = {"X-Actor": quote(COST_ACTOR), "X-Token": COST_TOKEN}
        payload = {"case_id": "Z10-2", "region": "江西-南昌",
                   "service_date": "2026-03-14", "lines": []}
        assert client.post("/cases", json=payload, headers=headers).status_code == 201
        again = client.post("/cases", json=payload, headers=headers)
        assert again.status_code == 409, again.text
        assert "CASE_EXISTS" in str(again.json())


# =====================================================================
# Z-11：演示脚本的库 URL
# =====================================================================



# =====================================================================
# 第 11 轮建议项里最要紧的几条
# =====================================================================

def test_r11s13_ready_is_503_when_a_column_is_missing(seeded, monkeypatch):
    """S-13'：列级就绪判定必须**有回归保护**（此前改回只比表名，47 条用例全绿）。"""
    from fastapi.testclient import TestClient
    from sqlalchemy import text

    from medgate.db import get_engine

    app = seeded()
    engine = get_engine()
    # 造一个"缺列的老库"：把一张表换成少一列的形状
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE drug_label RENAME TO drug_label_old"))
        conn.execute(text(
            "CREATE TABLE drug_label AS SELECT id, generic_name, spec FROM drug_label_old"))
        conn.execute(text("DROP TABLE drug_label_old"))
    with TestClient(app) as client:
        ready = client.get("/ready")
        assert ready.status_code == 503, ready.text
        assert "version_key_json" in ready.text or "缺" in ready.text


def test_r11s8_board_attributes_appeals_to_the_rule(seeded):
    """S-8'：看板按**规则号**归集申诉（此前键格式不匹配 → 恒落「未归号」）。"""
    from medgate.orchestration import run_case
    from medgate.orchestration.signoff import open_case, sign
    from medgate.orchestration.appeal import submit_appeal
    from medgate.rules.report import rule_iteration_board

    with db.session_scope() as s:
        case = _case(case_id="FR11-BOARD")
        result = run_case(case, session=s)
        case_id = open_case(s, result, raw_case=case)["case_id"]
        s.flush()
        sign(s, case_id, gate="cost", role="医保办审核员", actor=COST_ACTOR,
             conclusion="agree", reason="已核")
        sign(s, case_id, gate="drug", role="临床药师", actor=DRUG_ACTOR,
             conclusion="agree", reason="已核")
        clue = next(c for c in result.clues if c["subject_type"] == "fee_line")
        submitted = submit_appeal(
            s, case_id=case_id, clue_id=f"fee_line:{clue['subject_ref']}",
            appellant_role="医保办审核员", reason="合理用药", expected_action="撤销线索")
        assert submitted["ok"] is True, submitted
        s.flush()
        board = rule_iteration_board(s)
        rows = {r["rule_code"]: r for r in board["rules"]}
        assert "未归号" not in rows, f"申诉没有归到规则号：{rows}"
        assert sum(r["appeals"] for r in board["rules"]) >= 1, board


def test_r11s3_release_registers_rule_code(seeded):
    """S-3'：发布规则时自动登记注册表（否则影子运行判成无依据线索）。"""
    from medgate.rules.registry import registered_codes

    with db.session_scope() as s:
        _publish(s, "COST-LIMIT-001")
        s.flush()
        assert "COST-LIMIT-001" in registered_codes(s)


def test_r11s12_schema_detects_type_drift(seeded):
    """S-12'：列名在、但类型变了，也要报结构不一致。"""
    from medgate.db import get_engine
    from medgate.schema import diff_schema
    from sqlalchemy import text

    engine = get_engine()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE drug_label RENAME TO drug_label_old"))
        conn.execute(text(
            "CREATE TABLE drug_label AS SELECT id, generic_name, spec, "
            "version AS boxed_warning FROM drug_label_old"))
        conn.execute(text("DROP TABLE drug_label_old"))
    diff = diff_schema(get_engine())
    assert not diff.ok
    assert diff.type_mismatch or diff.missing_columns


def test_r11z11_demo_shell_uses_absolute_database_url():
    """Z-11：`sqlite:///$ROOT/...` 才是绝对路径（三斜杠会拼成相对路径）。"""
    from sqlalchemy.engine import make_url

    script = Path(__file__).resolve().parent.parent.parent / "scripts" / "demo.sh"
    text = script.read_text(encoding="utf-8")
    line = next(x for x in text.splitlines() if x.startswith("export DATABASE_URL="))
    value = line.split("=", 1)[1].strip().strip('"')
    root = "/home/demo/medgate"
    url = make_url(value.replace("$ROOT", root))
    assert url.database == f"{root}/medgate/data/demo.db", url.database
    assert url.database.startswith("/"), "数据库路径必须是绝对路径"
