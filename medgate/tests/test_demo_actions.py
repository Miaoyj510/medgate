# -*- coding: utf-8 -*-
"""增量 1.24：演示工作台的六个动作（后端入口 + 前端接线）。

这一批做的是**演示闭环**：此前工作台只能"看"，不能"做"——
复议裁定、归档、证据包、审计轨迹、规则人工确认与发布、跑影子
这六件事在后端**有或没有**接口，前端**一个都接不上**。

用例钉死两件事：
  ① **后端入口可用**：每个动作都有真实的 HTTP 入口，且角色/状态守卫
     由服务端把关（自称角色一律拒绝、发布权与签核权分离）。
  ② **前端真的接上了**：用 node --check 实跑语法检查，并静态钉死
     api.js 里存在这些方法 —— 否则"接口有了但前端没调"照样全绿。
"""
from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from medgate import config, db

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
WEBUI_DIR = Path(__file__).resolve().parent.parent / "src" / "medgate" / "webui"

COST_ACTOR = "李医保"
COST_TOKEN = "d24-token-li-yibao-01"
DRUG_ACTOR = "张药师"
DRUG_TOKEN = "d24-token-zhang-yaoshi"
REVIEW_ACTOR = "赵医保"
REVIEW_TOKEN = "d24-token-zhao-yibao"
KEEPER_ACTOR = "王维护"
KEEPER_TOKEN = "d24-token-wang-weihu"


@pytest.fixture()
def app_env(monkeypatch):
    """全套种子 + 演示账户（凭据是公开的演示令牌，非真实凭据）。"""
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
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'd24.db'}")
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
        for actor, role in (
            (COST_ACTOR, "医保办审核员"),
            (DRUG_ACTOR, "临床药师"),
            (REVIEW_ACTOR, "医保办审核员"),
            ("孙药师", "临床药师"),
            (KEEPER_ACTOR, "规则维护岗"),
        ):
            register_signer(s, actor, role)
        for actor, token in (
            (COST_ACTOR, COST_TOKEN),
            (DRUG_ACTOR, DRUG_TOKEN),
            (REVIEW_ACTOR, REVIEW_TOKEN),
            (KEEPER_ACTOR, KEEPER_TOKEN),
        ):
            register_credential(s, actor, token)
        s.commit()
    yield create_app
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _h(actor: str, token: str) -> dict[str, str]:
    return {"X-Actor": quote(actor), "X-Token": token}


def _demo_case(case_id: str = "D24-1") -> dict:
    return {
        "case_id": case_id,
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "allergies": ["青霉素"],
        "diagnoses": [{"name": "2型糖尿病"}],
        "lines": [
            {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
             "spec": "0.5g", "price": 0.50, "unit": "片"},
        ],
        "prescriptions": [
            {"rx_ref": "RX1", "name": "二甲双胍缓释片", "dosage_form": "片剂",
             "spec": "0.5g", "dose": 500, "dose_unit": "mg", "dose_basis": "daily"},
        ],
    }


def _signed_case(client: TestClient, case_id: str = "D24-1") -> dict:
    """受理 → 双岗签核 → 跨闸门冲突两岗各裁决一次。"""
    client.post("/cases", json=_demo_case(case_id), headers=_h(COST_ACTOR, COST_TOKEN))
    client.post(f"/cases/{case_id}/sign",
                json={"gate": "cost", "conclusion": "agree", "reason": "费用侧已核"},
                headers=_h(COST_ACTOR, COST_TOKEN))
    client.post(f"/cases/{case_id}/sign",
                json={"gate": "drug", "conclusion": "agree", "reason": "用药侧已核"},
                headers=_h(DRUG_ACTOR, DRUG_TOKEN))
    detail = client.get(f"/cases/{case_id}/detail", headers=_h(COST_ACTOR, COST_TOKEN)).json()
    if detail["handoff"].get("cross_gate_flags"):
        client.post(f"/cases/{case_id}/sign",
                    json={"gate": "cross", "conclusion": "agree", "reason": "双岗已裁决"},
                    headers=_h(COST_ACTOR, COST_TOKEN))
        client.post(f"/cases/{case_id}/sign",
                    json={"gate": "cross", "conclusion": "agree", "reason": "双岗已裁决"},
                    headers=_h(DRUG_ACTOR, DRUG_TOKEN))
    return client.get(f"/cases/{case_id}/detail", headers=_h(COST_ACTOR, COST_TOKEN)).json()


# ============================== ① 候选规则 / 人工确认 ==============================

def test_rule_candidates_endpoint_lists_pending_roles(app_env):
    client = TestClient(app_env())
    response = client.get("/rules/candidates", headers=_h(KEEPER_ACTOR, KEEPER_TOKEN))
    assert response.status_code == 200
    body = response.json()
    assert body["count"] >= 1
    row = next(c for c in body["candidates"] if c["rule_code"] == "COST-SCOPE-002")
    assert row["required_roles"] == ["医保办审核员", "规则维护岗"]
    assert row["agreed_roles"] == []
    assert set(row["pending_roles"]) == {"医保办审核员", "规则维护岗"}
    assert row["confirmed"] is False


def test_confirm_rule_rejects_self_declared_role(app_env):
    """自称角色一律拒绝：角色由服务端从资格表解析（HB-9）。"""
    client = TestClient(app_env())
    response = client.post(
        "/rules/COST-SCOPE-002/confirm",
        json={"role": "规则维护岗", "conclusion": "agree", "note": "自称维护岗"},
        headers=_h(COST_ACTOR, COST_TOKEN),
    )
    assert response.status_code == 403
    assert "规则维护岗" in response.text


def test_confirm_rule_twice_marks_candidate_confirmed(app_env):
    client = TestClient(app_env())
    first = client.post(
        "/rules/COST-SCOPE-002/confirm",
        json={"role": "医保办审核员", "conclusion": "agree", "note": "核对原文一致"},
        headers=_h(COST_ACTOR, COST_TOKEN),
    )
    assert first.status_code == 200, first.text
    second = client.post(
        "/rules/COST-SCOPE-002/confirm",
        json={"role": "规则维护岗", "conclusion": "agree", "note": "可发布"},
        headers=_h(KEEPER_ACTOR, KEEPER_TOKEN),
    )
    assert second.status_code == 200, second.text
    row = next(c for c in client.get("/rules/candidates",
                                     headers=_h(KEEPER_ACTOR, KEEPER_TOKEN)
                                     ).json()["candidates"]
               if c["rule_code"] == "COST-SCOPE-002")
    assert row["confirmed"] is True
    assert row["pending_roles"] == []
    assert set(row["agreed_roles"]) == {"医保办审核员", "规则维护岗"}


def test_release_rule_requires_maintainer_role(app_env):
    """发布权与签核权必须分离（R10-B1）。"""
    client = TestClient(app_env())
    response = client.post("/rules/COST-SCOPE-002/release",
                            json={"namespace": "CN"},
                            headers=_h(COST_ACTOR, COST_TOKEN))
    assert response.status_code == 403


def test_release_rule_publishes_after_confirmation(app_env):
    client = TestClient(app_env())
    for role, actor, token in (
        ("医保办审核员", COST_ACTOR, COST_TOKEN),
        ("规则维护岗", KEEPER_ACTOR, KEEPER_TOKEN),
    ):
        resp = client.post("/rules/COST-SCOPE-002/confirm",
                            json={"role": role, "conclusion": "agree", "note": "核对无误"},
                            headers=_h(actor, token))
        assert resp.status_code == 200, resp.text
    released = client.post("/rules/COST-SCOPE-002/release",
                           json={"namespace": "CN", "scope_type": "global"},
                           headers=_h(KEEPER_ACTOR, KEEPER_TOKEN))
    assert released.status_code == 200, released.text
    production = client.get("/rules/production", headers=_h(KEEPER_ACTOR, KEEPER_TOKEN)).json()
    assert any(r["rule_code"] == "COST-SCOPE-002" for r in production["rules"])


# ============================== ② 影子运行 ==============================

def test_shadow_run_case_endpoint_runs_on_accepted_case(app_env):
    client = TestClient(app_env())
    client.post("/cases", json=_demo_case(), headers=_h(COST_ACTOR, COST_TOKEN))
    response = client.post("/shadow/run/case/D24-1", headers=_h(COST_ACTOR, COST_TOKEN))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["shadow"] is True
    assert body["case_id"] == "D24-1"
    assert body["hit_count"] >= 1


def test_shadow_run_case_rejects_unknown_case(app_env):
    client = TestClient(app_env())
    response = client.post("/shadow/run/case/NOPE", headers=_h(COST_ACTOR, COST_TOKEN))
    assert response.status_code == 404


# ============================== ③ 归档 ==============================

def test_archive_case_records_reason_in_audit_trail(app_env):
    client = TestClient(app_env())
    detail = _signed_case(client)
    assert detail["status"]["archivable"] is True, detail["status"]
    response = client.post("/cases/D24-1/archive",
                            json={"reason": "双岗已核，无异议，归档"},
                            headers=_h(COST_ACTOR, COST_TOKEN))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ARCHIVED"
    trail = client.get("/cases/D24-1/audit", headers=_h(COST_ACTOR, COST_TOKEN)).json()
    archived = [e for e in trail["events"] if e["event"] == "case.archived"]
    assert archived, trail["events"]
    assert archived[-1]["payload"]["reason"] == "双岗已核，无异议，归档"


def test_archive_case_is_rejected_before_both_signatures(app_env):
    client = TestClient(app_env())
    client.post("/cases", json=_demo_case(), headers=_h(COST_ACTOR, COST_TOKEN))
    client.post("/cases/D24-1/sign",
                json={"gate": "cost", "conclusion": "agree", "reason": "费用侧已核"},
                headers=_h(COST_ACTOR, COST_TOKEN))
    response = client.post("/cases/D24-1/archive", json={"reason": "抢跑"},
                            headers=_h(COST_ACTOR, COST_TOKEN))
    assert response.status_code == 409
    assert "HB-6" in response.text


# ============================== ④ 申诉：证据包 / 裁定 / 审计 ==============================

def _appealed(client: TestClient) -> tuple[int, dict]:
    """走到"有一件待复议的申诉"。"""
    detail = _signed_case(client)
    refs = detail["handoff"]["evidence_refs"]
    clue = next(r for r in refs if r["subject_type"] == "fee_line")
    clue_id = f"{clue['subject_type']}:{clue['subject_ref']}"
    created = client.post("/cases/D24-1/appeals",
                           json={"clue_id": clue_id, "reason": "临床必要性说明",
                                 "expected_action": "撤销线索"},
                           headers=_h(COST_ACTOR, COST_TOKEN))
    assert created.status_code == 201, created.text
    appeal_id = created.json()["appeal_id"]
    return appeal_id, client.get("/cases/D24-1/detail",
                                  headers=_h(COST_ACTOR, COST_TOKEN)).json()


def test_case_detail_exposes_appeal_reviewers_and_role(app_env):
    client = TestClient(app_env())
    _appeal_id, detail = _appealed(client)
    appeal = detail["appeals"][0]
    assert appeal["required_role"] == "医保办审核员"
    actors = [r["actor"] for r in appeal["eligible_reviewers"]]
    assert REVIEW_ACTOR in actors, actors
    assert COST_ACTOR not in actors, "原签核人必须回避"
    assert KEEPER_ACTOR not in actors, \
        "规则维护岗提交会被 HB-9 打回，列进来等于把死路藏起来"
    assert appeal["pack_ready"] is False


def test_eligible_reviewers_excludes_maintainer_and_original_signer(app_env):
    """口径对齐（1.24）：名单只列**真能提交通过**的人。

    `decide_appeal` 对"角色与线索主体对口"的校验（HB-9）会拒绝规则维护岗，
    名单却把他列进去 —— 那等于告诉运维"有人能裁"，实际提交必被打回。
    """
    from medgate.models import AppealRecord
    from medgate.orchestration.appeal import eligible_reviewers
    from sqlalchemy import select

    client = TestClient(app_env())
    appeal_id, _detail = _appealed(client)
    with db.session_scope() as session:
        appeal = session.scalars(
            select(AppealRecord).where(AppealRecord.id == appeal_id)
        ).one()
        reviewers = eligible_reviewers(session, appeal)
    roles = {r["role"] for r in reviewers}
    assert roles == {"医保办审核员"}, reviewers
    assert all(r["actor"] != KEEPER_ACTOR for r in reviewers)


def test_evidence_pack_then_decide_appeal_flow(app_env):
    client = TestClient(app_env())
    appeal_id, _detail = _appealed(client)
    pack = client.post(f"/appeals/{appeal_id}/evidence-pack",
                        headers=_h(REVIEW_ACTOR, REVIEW_TOKEN))
    assert pack.status_code == 200, pack.text
    body = pack.json()
    assert body["ok"] is True
    assert body["missing_layers"] == []
    assert set(body["layers"]) == {"原始记录", "编码", "目录条目", "规则条款",
                                    "判定链路", "人工签核轨迹"}

    decided = client.post(f"/appeals/{appeal_id}/decision",
                           json={"decision": "维持", "reason": "限价标准核对无误，维持原结论"},
                           headers=_h(REVIEW_ACTOR, REVIEW_TOKEN))
    assert decided.status_code == 200, decided.text
    trail = client.get("/cases/D24-1/audit", headers=_h(COST_ACTOR, COST_TOKEN)).json()
    assert any(e["event"] == "appeal.decided" for e in trail["events"]), trail["events"]


def test_case_detail_marks_who_can_act_on_each_appeal(app_env):
    """「能不能裁 / 能不能看证据包」由**服务端**按调用者身份判定。

    前端自己推导角色口径 = 猜错就变成"按钮能点但点了 403"。
    """
    client = TestClient(app_env())
    _appeal_id, _detail = _appealed(client)

    def flags(actor: str, token: str) -> dict:
        detail = client.get("/cases/D24-1/detail", headers=_h(actor, token)).json()
        return detail["appeals"][0]

    signer = flags(COST_ACTOR, COST_TOKEN)
    assert signer["can_decide"] is False, "原签核人不得复议自己签的案子"
    assert signer["can_pack"] is True, "费用线索的证据包医保办可取"

    pharmacist = flags(DRUG_ACTOR, DRUG_TOKEN)
    assert pharmacist["can_decide"] is False
    assert pharmacist["can_pack"] is False, "药师取不了费用线索的证据包"

    reviewer = flags(REVIEW_ACTOR, REVIEW_TOKEN)
    assert reviewer["can_decide"] is True
    assert reviewer["can_pack"] is True


def test_evidence_pack_requires_matching_role(app_env):
    """费用线索的证据包只有医保办（或规则维护岗）能取。"""
    client = TestClient(app_env())
    appeal_id, _detail = _appealed(client)
    response = client.post(f"/appeals/{appeal_id}/evidence-pack",
                            headers=_h(DRUG_ACTOR, DRUG_TOKEN))
    assert response.status_code == 403


# ============================== ⑤ 前端接线 ==============================

def test_webui_javascript_files_are_syntactically_valid():
    """零构建的前端没有编译期，语法错 = 整页白屏 —— 用 node 实跑检查。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，跳过 JS 语法检查")
    for path in sorted(WEBUI_DIR.rglob("*.js")):
        result = subprocess.run([node, "--check", str(path)],
                                capture_output=True, text=True,
                                encoding="utf-8", errors="replace")
        assert result.returncode == 0, f"{path.name}: {result.stdout}{result.stderr}"


def test_frontend_api_layer_exposes_new_actions():
    """接口有了但前端没调 = 演示断链；这里把方法名钉死。"""
    api_js = (WEBUI_DIR / "api.js").read_text(encoding="utf-8")
    for name in ("decideAppeal", "archiveCase", "ruleCandidates", "confirmRule",
                 "shadowRunCase"):
        assert name in api_js, name


# ============================== ⑥ 前端弹窗结构 ==============================

def _top_level_elements(markup: str) -> int:
    """数一段 HTML 里**顶层**元素有几个（只看第一层）。"""
    depth = 0
    count = 0
    i = 0
    while i < len(markup):
        if markup[i] != "<":
            i += 1
            continue
        end = markup.find(">", i)
        if end == -1:
            break
        tag = markup[i + 1:end]
        closing = tag.startswith("/")
        self_closing = tag.endswith("/")
        name = tag.lstrip("/").split()[0].lower() if tag.strip("/ ") else ""
        if closing:
            depth -= 1
        elif self_closing:
            if depth == 0:
                count += 1
        else:
            if depth == 0:
                count += 1
            depth += 1
        i = end + 1
        if name in ("input", "br", "img", "hr", "meta", "link"):
            if not closing:
                depth -= 1
    return count


def _el_calls(src: str) -> list[tuple[int, str, str]]:
    """找出所有 `el(` / `elAll(` 调用：返回 (行号, 函数名, 模板内容)。"""
    out: list[tuple[int, str, str]] = []
    for marker in ("elAll(", "el("):
        idx = 0
        while True:
            pos = src.find(marker, idx)
            if pos == -1:
                break
            idx = pos + len(marker)
            # elAll 必须排在 el 之前匹配，否则 el( 会命中 elAll( 的尾巴
            if marker == "el(" and src[pos - 2:pos] == "Al":
                continue
            if src[pos - 2:pos] == "el":
                continue
            start = src.find("`", pos)
            if start == -1:
                continue
            depth = 0
            j = start + 1
            while j < len(src):
                if src[j] == "{" and src[j - 1] == "$":
                    depth += 1
                elif src[j] == "}" and depth:
                    depth -= 1
                elif src[j] == "`" and depth == 0:
                    break
                j += 1
            body = src[start + 1:j]
            line = src[:pos].count("\n") + 1
            out.append((line, marker[:-1], body))
    return out


def test_dialog_bodies_with_multiple_roots_use_elall():
    """`el()` 只保留**第一个**根节点 —— 多根结构必须用 `elAll()`。

    这是实测踩到的坑：申诉弹窗的「期望处置」下拉被静默丢掉，
    提交时 querySelector 抛空指针，整个申诉动作在界面上毫无反应。
    """
    violations: list[str] = []
    for path in sorted(WEBUI_DIR.rglob("*.js")):
        src = path.read_text(encoding="utf-8")
        for line, func, body in _el_calls(src):
            if func != "el":
                continue
            if _top_level_elements(body) > 1:
                violations.append(f"{path.name}:{line}  el() 里有多根元素")
    assert not violations, "多根结构必须用 elAll()：\n" + "\n".join(violations)


def test_multiroot_scanner_actually_catches_it():
    """扫描器本身要有发现力：把一处 elAll 改成 el，它必须报出来。"""
    target = WEBUI_DIR / "views" / "workbench.js"
    original = target.read_text(encoding="utf-8")
    marker = "const body = elAll(`<div class=\"field\">"
    assert marker in original, "用例所依赖的调用点不存在，需同步更新"
    try:
        target.write_text(original.replace(marker, "const body = el(`<div class=\"field\">"),
                           encoding="utf-8", newline="\n")
        violations: list[str] = []
        for path in sorted(WEBUI_DIR.rglob("*.js")):
            src = path.read_text(encoding="utf-8")
            for line, func, body in _el_calls(src):
                if func == "el" and _top_level_elements(body) > 1:
                    violations.append(f"{path.name}:{line}")
        assert violations, "把 elAll 改成 el 后扫描器仍报 0 处 → 扫描器没有发现力"
    finally:
        target.write_text(original, encoding="utf-8", newline="\n")


def test_frontend_views_wire_new_actions():
    """工作台四个动作 + 台账两个动作，钉在前端源码里。"""
    workbench = (WEBUI_DIR / "views" / "workbench.js").read_text(encoding="utf-8")
    for token in ("data-decide", "data-pack", "data-archive", "data-audit",
                  "api.decideAppeal", "api.evidencePack", "api.archiveCase", "api.audit"):
        assert token in workbench, token
    ledger = (WEBUI_DIR / "views" / "ledger.js").read_text(encoding="utf-8")
    for token in ("data-confirm", "data-release", "api.confirmRule",
                  "api.releaseRule", "api.shadowRunCase"):
        assert token in ledger, token


# ============================== ⑦ 演示包 ==============================

def test_demo_seed_builds_cases_in_every_lifecycle_state(tmpfile):
    """演示库必须自带**不同状态**的案件（否则演示看不出生命周期）。

    用**子进程**跑种子脚本：它会改全局的 DATABASE_URL 与连接池，
    在测试进程里直接跑会污染别的用例。
    """
    import sqlite3
    import subprocess
    import sys

    db_path = Path(tmpfile) / "demo.db"
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(root / "scripts" / "demo_seed.py"),
         "--db", str(db_path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=root,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    con = sqlite3.connect(db_path)
    try:
        states = dict(con.execute("select case_id, status from case_record"))
        appeals = con.execute("select count(*) from appeal_record").fetchone()[0]
    finally:
        con.close()
    assert len(states) >= 7, states
    for expected in ("ARCHIVED", "G1_REJECTED", "APPEAL_PACKET", "BLOCKED",
                     "G1_PENDING"):
        assert expected in states.values(), (expected, states)
    assert appeals >= 1, "演示库应当有一件待复议的申诉（否则点不到「裁定」）"


def test_demo_tokens_are_long_enough_and_shared():
    """演示令牌三处一致且 ≥20 字符（R12-S-9'' 的回归）。"""
    import csv
    import re

    from medgate.auth import MIN_TOKEN_LENGTH

    root = Path(__file__).resolve().parents[2]
    with (root / "medgate" / "seed" / "api_credentials_sample.csv").open(
        encoding="utf-8"
    ) as fh:
        csv_tokens = {row["账户"]: row["令牌"] for row in csv.DictReader(fh)}
    app_js = (root / "medgate" / "src" / "medgate" / "webui" / "app.js").read_text(
        encoding="utf-8")
    js_tokens = dict(re.findall(r"actor: '([^']+)'.*?token: '([^']+)'", app_js))
    assert csv_tokens == js_tokens, "前端与种子 CSV 的演示令牌不一致"
    for actor, token in csv_tokens.items():
        assert len(token) >= MIN_TOKEN_LENGTH, f"{actor} 的演示令牌短于 {MIN_TOKEN_LENGTH}"
