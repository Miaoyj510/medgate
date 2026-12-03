# -*- coding: utf-8 -*-
"""第 14 轮评审 2 条阻断的回归用例（R14-B1 / R14-B2）。

每条用例钉死一条评审结论：**修前会错、修后必须对**。

R14-B1：双免除件（两侧都声明"无判定内容"）此前**零人工结论**就能归档 ——
        归档是终态，不能由两条豁免声明自动产生。现在必须由任一签核岗
        做一次显式、留痕的「简化确认」。
R14-B2：语气窗口的两个组合缺口 ——
        ① 换行/空白不是分隔符 → 「无疟\\n2型糖尿病」把前项的「无」串到
           2 型糖尿病上，确定不符的**误拦**线索；
        ② after 窗口把**前置**标记也算进去 → 「2型糖尿病疑似房颤」里的
           「疑似」修饰的是房颤，却把 2 型糖尿病降级成疑似。
"""
from __future__ import annotations

import json
import shutil
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from medgate import config, db
from medgate.codes import (
    HB_SIGNOFF_FIELDS,
    HB_SIGNOFF_ROLE,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    ROLE_RULE_MAINTAINER,
    SIGNOFF_AGREE,
)
from medgate.models import CASE_G1_BOTH_SIGNED

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
COST_ACTOR = "李医保"
COST_TOKEN = "r14-token-li-yibao-0001"
DRUG_ACTOR = "张药师"
DRUG_TOKEN = "r14-token-zhang-yaoshi-01"
KEEPER_ACTOR = "王维护"
KEEPER_TOKEN = "r14-token-wang-weihu-0001"


@pytest.fixture()
def seeded(monkeypatch):
    """全套种子 + 演示账户 + 凭据；产出 app 工厂（库层用例自行开 session）。"""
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

    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'r14.db'}")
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
        for actor, role in (
            (COST_ACTOR, ROLE_COST_REVIEWER),
            (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST),
            (KEEPER_ACTOR, ROLE_RULE_MAINTAINER),
        ):
            register_signer(s, actor, role)
        for actor, token in (
            (COST_ACTOR, COST_TOKEN),
            (DRUG_ACTOR, DRUG_TOKEN),
            (KEEPER_ACTOR, KEEPER_TOKEN),
        ):
            assert register_credential(s, actor, token).get("ok")
        s.commit()
    yield create_app
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _h(actor: str, token: str) -> dict[str, str]:
    return {"X-Actor": quote(actor), "X-Token": token}


def _clean_case(case_id="R14-CLEAN"):
    """两侧都零线索的干净件：地高辛片 + 心力衰竭，价格/剂量/适应症全合规。"""
    return {
        "case_id": case_id,
        "region": "江西-南昌",
        "service_date": "2026-03-20",
        "allergies": [],
        "diagnoses": [{"name": "心力衰竭"}],
        "lines": [{"line_ref": "L1", "local_code": "XY0003", "name": "地高辛片",
                   "spec": "0.25mg", "price": 0.28, "unit": "片"}],
        "prescriptions": [{"rx_ref": "RX1", "name": "地高辛片", "dosage_form": "片剂",
                           "spec": "0.25mg", "dose": 0.25, "dose_unit": "mg",
                           "dose_basis": "single", "frequency": 1}],
    }


def _rich_case(case_id="R14-RICH"):
    """样例件：两侧都有线索。"""
    payload = json.loads((SEED_DIR / "case_sample.json").read_text(encoding="utf-8"))
    payload["case_id"] = case_id
    return payload


def _price_only_case(case_id="R14-MIX"):
    """只有费用侧一条线索（超限价）、用药侧干净的单侧件。"""
    payload = _clean_case(case_id)
    payload["lines"][0]["price"] = 0.50
    return payload


def _open(session, raw):
    from medgate.orchestration import run_case
    from medgate.orchestration.signoff import open_case

    result = run_case(raw, session=session)
    opened = open_case(session, result, raw_case=raw)
    session.flush()
    assert opened["ok"] is True, opened
    return opened["case_id"], result


def _waive_both(session, case_id):
    """两侧各由**对侧岗位**声明免除（免除声明不能自己给自己免）。"""
    from medgate.orchestration.signoff import waive_gate

    cost = waive_gate(session, case_id, gate="cost", actor=DRUG_ACTOR,
                      role=ROLE_CLINICAL_PHARMACIST, reason="费用侧无判定项")
    assert cost["ok"] is True, cost
    drug = waive_gate(session, case_id, gate="drug", actor=COST_ACTOR,
                      role=ROLE_COST_REVIEWER, reason="用药侧无判定项")
    assert drug["ok"] is True, drug


def _elements(session, day=date(2026, 3, 14)):
    from medgate.elements import load_index

    return list(load_index(session, day).elements)


def _states(session, text):
    from medgate.elements import match_elements_detailed

    return {hit.element.code: hit.state
            for hit in match_elements_detailed(text, _elements(session))}


# =====================================================================
# R14-B1：双免除件必须走一次人工「简化确认」才能归档
# =====================================================================

def test_r14b1_double_waived_case_cannot_archive(seeded):
    """两条豁免声明不能把零人工结论的案件送进归档终态。"""
    from medgate.orchestration.signoff import can_archive, case_status

    with db.session_scope() as s:
        case_id, result = _open(s, _clean_case())
        assert result.to_dict()["clues"] == [], "夹具件必须两侧零线索"
        _waive_both(s, case_id)

        archive = can_archive(s, case_id)
        assert archive["allowed"] is False, archive
        assert archive["hard_block"] == "HB-6", archive
        assert "简化确认" in archive["reason"], archive

        status = case_status(s, case_id)
        assert status["status"] == CASE_G1_BOTH_SIGNED
        assert status["clean_confirm_needed"] is True
        assert status["clean_confirmed"] is False


def test_r14b1_confirm_unblocks_archive_and_is_audited(seeded):
    """简化确认之后才可归档，且确认要进签核流与审计轨迹。"""
    from medgate.orchestration.signoff import (
        audit_trail,
        can_archive,
        case_status,
        confirm_no_findings,
    )

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)

        done = confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                   role=ROLE_COST_REVIEWER,
                                   reason="两侧确无可判定内容，人工确认")
        assert done["ok"] is True, done
        assert done["gate"] == "confirm"

        assert can_archive(s, case_id)["allowed"] is True
        status = case_status(s, case_id)
        assert status["clean_confirmed"] is True
        assert status["clean_confirm_needed"] is False
        # 确认不是闸门签核：signed 表里只有 cost / drug
        assert set(status["signed"]) == {"cost", "drug"}, status["signed"]
        assert any(row["gate"] == "confirm" for row in status["signoffs"])

        events = [e["event"] for e in audit_trail(s, case_id)]
        assert "human.case.confirmed_clean" in events, events


def test_r14b1_rule_maintainer_cannot_confirm(seeded):
    """规则维护岗不审案件，不能替签核岗做简化确认。"""
    from medgate.orchestration.signoff import can_archive, confirm_no_findings

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)
        refused = confirm_no_findings(s, case_id, actor=KEEPER_ACTOR,
                                      role=ROLE_RULE_MAINTAINER, reason="我确认")
        assert refused["ok"] is False, refused
        assert refused["hard_block"] == HB_SIGNOFF_ROLE
        assert can_archive(s, case_id)["allowed"] is False


def test_r14b1_unregistered_actor_cannot_confirm(seeded):
    """HB-9：没登记资格的人不得代签 —— 确认也是一次人工结论。"""
    from medgate.orchestration.signoff import confirm_no_findings

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)
        refused = confirm_no_findings(s, case_id, actor="路人甲",
                                      role=ROLE_COST_REVIEWER, reason="我确认")
        assert refused["ok"] is False, refused
        assert refused["hard_block"] == HB_SIGNOFF_ROLE


def test_r14b1_confirm_requires_actor_role_and_reason(seeded):
    """HB-11：确认记录同样要六要素齐备，理由不能空。"""
    from medgate.orchestration.signoff import confirm_no_findings

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)
        for kwargs in (
            {"actor": "", "role": ROLE_COST_REVIEWER, "reason": "确认"},
            {"actor": COST_ACTOR, "role": "", "reason": "确认"},
            {"actor": COST_ACTOR, "role": ROLE_COST_REVIEWER, "reason": ""},
        ):
            refused = confirm_no_findings(s, case_id, **kwargs)
            assert refused["ok"] is False, refused
            assert refused["hard_block"] == HB_SIGNOFF_FIELDS, refused


def test_r14b1_confirm_refused_when_a_side_has_clues(seeded):
    """有线索就不是「无判定项」，不得用简化确认代替正常签核。"""
    from medgate.orchestration.signoff import audit_trail, confirm_no_findings

    with db.session_scope() as s:
        case_id, result = _open(s, _rich_case())
        assert result.to_dict()["clues"], "样例件必须带线索"
        refused = confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                      role=ROLE_COST_REVIEWER, reason="想走捷径")
        assert refused["ok"] is False, refused
        assert refused["hard_block"] == "HB-6"
        assert "线索" in refused["reason"]
        events = [e["event"] for e in audit_trail(s, case_id)]
        assert "human.case.denied" in events, events


def test_r14b1_confirm_requires_both_sides_signed_first(seeded):
    """确认是最后一步：两侧没签完（含免除）之前不得确认。"""
    from medgate.orchestration.signoff import confirm_no_findings, waive_gate

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        assert waive_gate(s, case_id, gate="cost", actor=DRUG_ACTOR,
                          role=ROLE_CLINICAL_PHARMACIST,
                          reason="费用侧无判定项")["ok"] is True
        refused = confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                      role=ROLE_COST_REVIEWER, reason="先确认")
        assert refused["ok"] is False, refused
        assert refused["hard_block"] == "HB-6"
        assert "drug" in refused["reason"], refused


def test_r14b1_confirm_is_append_only_per_role(seeded):
    """同一岗位本轮只能确认一次（记录追加写，不可改）；另一岗可各自确认。"""
    from medgate.orchestration.signoff import confirm_no_findings

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)
        assert confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                   role=ROLE_COST_REVIEWER, reason="确认")["ok"] is True
        again = confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                    role=ROLE_COST_REVIEWER, reason="改主意")
        assert again["ok"] is False, again
        other = confirm_no_findings(s, case_id, actor=DRUG_ACTOR,
                                    role=ROLE_CLINICAL_PHARMACIST, reason="我也确认")
        assert other["ok"] is True, other


def test_r14b1_confirm_refused_after_archive(seeded):
    """ARCHIVED 是终态：归档后不得再补确认。"""
    from medgate.orchestration.signoff import archive_case, confirm_no_findings

    with db.session_scope() as s:
        case_id, _ = _open(s, _clean_case())
        _waive_both(s, case_id)
        assert confirm_no_findings(s, case_id, actor=COST_ACTOR,
                                   role=ROLE_COST_REVIEWER, reason="确认")["ok"] is True
        assert archive_case(s, case_id, actor=COST_ACTOR)["ok"] is True
        late = confirm_no_findings(s, case_id, actor=DRUG_ACTOR,
                                   role=ROLE_CLINICAL_PHARMACIST, reason="补确认")
        assert late["ok"] is False, late
        assert late["hard_block"] == "STATE"


def test_r14b1_one_side_agree_needs_no_confirm(seeded):
    """闸①' 只认人工「认可」：有一侧认可就不必再简化确认（不能过度阻断）。"""
    from medgate.orchestration.signoff import (
        can_archive,
        case_status,
        sign,
        waive_gate,
    )

    with db.session_scope() as s:
        case_id, result = _open(s, _price_only_case())
        clues = result.to_dict()["clues"]
        assert [c["subject_type"] for c in clues] == ["fee_line"], clues

        assert sign(s, case_id, gate="cost", role=ROLE_COST_REVIEWER,
                    actor=COST_ACTOR, conclusion=SIGNOFF_AGREE,
                    reason="超限价线索已核")["ok"] is True
        assert waive_gate(s, case_id, gate="drug", actor=KEEPER_ACTOR,
                          role=ROLE_RULE_MAINTAINER,
                          reason="用药侧无判定项")["ok"] is True
        # 本件带一处跨闸门冲突（价格超限），按规矩两岗各签一次 cross
        for actor, role in ((COST_ACTOR, ROLE_COST_REVIEWER),
                            (DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)):
            assert sign(s, case_id, gate="cross", role=role, actor=actor,
                        conclusion=SIGNOFF_AGREE, reason="共同裁决")["ok"] is True
        s.flush()

        archive = can_archive(s, case_id)
        assert archive["allowed"] is True, archive
        assert case_status(s, case_id)["clean_confirm_needed"] is False


def test_r14b1_api_requires_credentials_and_signing_role(seeded):
    """接口层：无凭据 401；规则维护岗 403；签核岗 200。"""
    client = TestClient(seeded())
    payload = _clean_case("R14-API")
    created = client.post("/cases", json=payload, headers=_h(COST_ACTOR, COST_TOKEN))
    assert created.status_code == 201, created.text
    case_id = payload["case_id"]

    assert client.post(f"/cases/{case_id}/waive",
                       json={"gate": "cost", "reason": "费用侧无判定项"},
                       headers=_h(DRUG_ACTOR, DRUG_TOKEN)).status_code == 200
    assert client.post(f"/cases/{case_id}/waive",
                       json={"gate": "drug", "reason": "用药侧无判定项"},
                       headers=_h(COST_ACTOR, COST_TOKEN)).status_code == 200

    url = f"/cases/{case_id}/confirm-no-findings"
    assert client.post(url, json={"reason": "确认"}).status_code == 401
    assert client.post(url, json={"reason": "确认"},
                       headers=_h(KEEPER_ACTOR, KEEPER_TOKEN)).status_code == 403
    ok = client.post(url, json={"reason": "两侧确无可判定内容"},
                     headers=_h(COST_ACTOR, COST_TOKEN))
    assert ok.status_code == 200, ok.text
    assert ok.json()["gate"] == "confirm"


# =====================================================================
# R14-B2：语气窗口 —— 换行/空白是分隔符；after 窗口只认后置标记
# =====================================================================

def test_r14b2_newline_is_a_hard_segment_break(seeded):
    """「无疟\\n2型糖尿病」：前项的「无」不能串到 2 型糖尿病上（修前=误拦）。"""
    with db.session_scope() as s:
        assert _states(s, "无疟\n2型糖尿病").get("E-DM-2TYPE") == "confirmed"
        assert _states(s, "无疟\r\n2型糖尿病").get("E-DM-2TYPE") == "confirmed"
        assert _states(s, "无发热\n2型糖尿病").get("E-DM-2TYPE") == "confirmed"


def test_r14b2_whitespace_is_a_soft_segment_break(seeded):
    """并列诊断之间的空白要截断；「否认 2型糖尿病」里的空白不能截断。"""
    with db.session_scope() as s:
        assert _states(s, "无疟 2型糖尿病").get("E-DM-2TYPE") == "confirmed"
        assert _states(s, "否认 2型糖尿病").get("E-DM-2TYPE") == "negated"
        assert _states(s, "无 2型糖尿病").get("E-DM-2TYPE") == "negated"
        assert _states(s, "患者否认患有2型糖尿病").get("E-DM-2TYPE") == "negated"


def test_r14b2_prefix_marker_belongs_to_the_following_element(seeded):
    """「2型糖尿病疑似房颤」：疑似修饰房颤，2 型糖尿病仍是确定。"""
    with db.session_scope() as s:
        states = _states(s, "2型糖尿病疑似房颤")
        assert states.get("E-DM-2TYPE") == "confirmed", states
        assert states.get("E-AF-AF") == "suspected", states

        states = _states(s, "2型糖尿病可能房颤")
        assert states.get("E-DM-2TYPE") == "confirmed", states
        assert states.get("E-AF-AF") == "suspected", states

        states = _states(s, "2型糖尿病 待查房颤")
        assert states.get("E-DM-2TYPE") == "confirmed", states
        assert states.get("E-AF-AF") == "suspected", states


def test_r14b2_postfix_marker_still_downgrades_its_own_element(seeded):
    """后置标记仍要生效：「2型糖尿病待排 / ？」→ 疑似。"""
    with db.session_scope() as s:
        for text in ("2型糖尿病待排", "2型糖尿病？", "2型糖尿病?", "2型糖尿病 待排"):
            assert _states(s, text).get("E-DM-2TYPE") == "suspected", text


def test_r14b2_postfix_marker_of_next_diagnosis_does_not_leak(seeded):
    """「2型糖尿病 疟疾待排」：待排属于疟疾，2 型糖尿病仍是确定。"""
    with db.session_scope() as s:
        assert _states(s, "2型糖尿病 疟疾待排").get("E-DM-2TYPE") == "confirmed"
        assert _states(s, "2型糖尿病 无高血压").get("E-DM-2TYPE") == "confirmed"


def test_r14b2_r12_shapes_are_not_regressed(seeded):
    """第 12 轮钉死的形状必须原样成立（修 B2 不能把 Z-1'' 修回去）。"""
    with db.session_scope() as s:
        assert _states(s, "2 型糖尿病").get("E-DM-2TYPE") == "confirmed"
        assert _states(s, "发热 咳嗽 无房颤").get("E-AF-AF") == "negated"
        states = _states(s, "无房颤 2型糖尿病")
        assert states.get("E-AF-AF") == "negated", states
        assert states.get("E-DM-2TYPE") == "confirmed", states
        assert _states(s, "无2型糖尿病").get("E-DM-2TYPE") == "negated"
        assert _states(s, "无2型糖尿病，2型糖尿病").get("E-DM-2TYPE") == "suspected"
        assert _states(s, "2型糖尿病，无2型糖尿病").get("E-DM-2TYPE") == "suspected"


# =====================================================================
# 第 14 轮评审方的收尾要求：给"裁决落地"加一条机械核对
# =====================================================================

def test_r14_claimed_landings_are_greppable_in_code():
    """文档里写"已落地"的每一项，必须能 grep 到它声称的代码。

    R14-B1 的根因不是缺功能，而是**文档声称已落地、代码零改动**。
    这条用例把"裁决 → 代码符号 / 成文位置"钉成机械核对：
    文档那一行一旦改口，或代码里的符号被删掉，用例立刻变红。
    """
    root = Path(__file__).resolve().parents[2]
    claims = [
        ("Q-1'' 简化确认（库层）", "medgate/src/medgate/orchestration/signoff.py",
         "def confirm_no_findings"),
        ("Q-1'' 简化确认（接口层）", "medgate/src/medgate/api.py",
         "/confirm-no-findings"),
        ("Q-1'' 简化确认（界面层）", "medgate/src/medgate/webui/views/workbench.js",
         "data-confirm-clean"),
        ("Q-2'' 读端点公开性口径", "README.md", "读端点的公开性口径"),
        ("Q-3'' 矛盾记载公共判据", "medgate/src/medgate/elements.py",
         "def contradicted_required"),
        ("Q-4'' 要素词典仅中文", "README.md", "只覆盖中文"),
    ]
    for claim, rel, needle in claims:
        text = (root / rel).read_text(encoding="utf-8")
        assert needle in text, f"{claim} 声称已落地，但 {rel} 里找不到 {needle!r}"

    # 文档也不能改回"至少一次人工签核（agree/reject）"这种与代码不符的说法
    progress = (root / "开发进度.md").read_text(encoding="utf-8")
    assert "confirm_no_findings" in progress, "开发进度.md 的 Q-1'' 落地列没写实际符号"
