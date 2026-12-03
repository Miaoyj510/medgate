"""演示工作台（静态页 + 只读接口）的回归用例。

前端是**零构建**的原生 HTML/CSS/ES 模块，由 FastAPI 直接托管；
本文件钉死两件事：
  · 静态资源能被正确取到（MIME 类型要对，否则 ES module 会被浏览器拒绝执行）；
  · 前端要用的只读接口返回的形状**与前端代码读到的字段名一致**。
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from medgate import config, db

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
WEBUI_DIR = Path(__file__).resolve().parent.parent / "src" / "medgate" / "webui"

COST_ACTOR = "李医保"
COST_TOKEN = "webui-token-li-yibao-01"
# 规则维护岗（发布权归属；R12-S-4''：库层自查发布权，发布人须在资格表登记）
KEEPER_ACTOR = "王维护"


@pytest.fixture()
def client(monkeypatch):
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
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_dir / 'webui.db'}"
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
        register_signer(s, KEEPER_ACTOR, "规则维护岗")
        register_credential(s, COST_ACTOR, COST_TOKEN)
        s.commit()
    with TestClient(create_app()) as test_client:
        yield test_client
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _headers() -> dict[str, str]:
    return {"X-Actor": quote(COST_ACTOR), "X-Token": COST_TOKEN}


def _demo_case(case_id: str = "WEB-1") -> dict:
    return {
        "case_id": case_id,
        "region": "江西-南昌",
        "service_date": "2026-03-14",
        "allergies": ["青霉素"],
        "diagnoses": [{"name": "2型糖尿病"}],
        "lines": [
            {"line_ref": "L1", "local_code": "XY0002", "name": "二甲双胍缓释片",
             "spec": "0.5g", "price": 0.50, "unit": "片"},
            {"line_ref": "L2", "local_code": "XY0001", "name": "阿莫西林胶囊",
             "spec": "0.25g", "price": 0.35, "unit": "粒"},
        ],
        "prescriptions": [
            {"rx_ref": "RX1", "name": "二甲双胍缓释片", "dosage_form": "片剂",
             "spec": "0.5g", "dose": 500, "dose_unit": "mg", "dose_basis": "daily"},
        ],
    }


# ---------- 静态资源 ----------

def test_console_index_is_served(client):
    response = client.get("/console/")
    assert response.status_code == 200
    assert "MedGate" in response.text
    assert 'type="module"' in response.text


@pytest.mark.parametrize("path,content_type", [
    ("/console/styles.css", "text/css"),
    ("/console/app.js", "javascript"),
    ("/console/api.js", "javascript"),
    ("/console/icons.js", "javascript"),
    ("/console/views/workbench.js", "javascript"),
    ("/console/views/ledger.js", "javascript"),
    ("/console/views/evaluation.js", "javascript"),
])
def test_static_assets_have_usable_content_type(client, path, content_type):
    """ES module 的 MIME 类型错了浏览器会**拒绝执行**，页面直接白屏。"""
    response = client.get(path)
    assert response.status_code == 200, path
    assert content_type in response.headers.get("content-type", ""), path


def test_root_redirects_to_console(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "MedGate" in response.text


# ---------- 只读接口 ----------

def test_case_list_endpoint_returns_expected_shape(client):
    response = client.get("/cases", headers=_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 0
    assert body["cases"] == []

    created = client.post("/cases", json=_demo_case(), headers=_headers())
    assert created.status_code == 201

    listed = client.get("/cases", headers=_headers()).json()
    assert listed["count"] == 1
    row = listed["cases"][0]
    for key in ("case_id", "status", "region", "service_date", "catalog_version",
                "version_triple", "clue_count", "violation_count",
                "advisory_count", "candidate_count", "conflict_count"):
        assert key in row, key
    assert row["case_id"] == "WEB-1"


def test_case_detail_carries_clue_classification(client):
    """前端要靠 category / group 区分「违规 / 提示 / 候选」，没有就分不出来。"""
    client.post("/cases", json=_demo_case(), headers=_headers())
    response = client.get("/cases/WEB-1/detail", headers=_headers())
    assert response.status_code == 200
    detail = response.json()
    assert detail["found"] is True
    refs = detail["handoff"]["evidence_refs"]
    assert refs, "示例件应当至少产出一条线索"
    for ref in refs:
        for key in ("rule_id", "quote", "source_ref", "version_triple",
                    "category", "group", "subject_type", "subject_ref"):
            assert key in ref, key
    assert any(ref["group"] == "violation" for ref in refs), \
        [r["group"] for r in refs]
    assert detail["status"]["archivable"] is False


def test_case_detail_404_for_unknown_case(client):
    response = client.get("/cases/NOPE/detail", headers=_headers())
    assert response.status_code == 404


def test_rule_conflicts_endpoint_reports_local_overrides(client):
    response = client.get("/rules/conflicts", headers=_headers())
    assert response.status_code == 200
    body = response.json()
    assert "conflicts" in body
    # 示例台账里有一条南昌属地增补规则覆盖国家规则
    assert body["count"] >= 1
    item = body["conflicts"][0]
    assert item["local_namespace"].startswith("LOCAL-")
    assert item["national_rule"]


def test_production_rules_carry_release_id(client):
    """前端要靠 release_id 调回滚接口。"""
    response = client.get("/rules/production", headers=_headers())
    assert response.status_code == 200
    assert response.json()["count"] == 0      # 还没发布

    from medgate.rules import confirm, release_rule, required_confirmer_roles
    from medgate.models import RuleCandidate
    from sqlalchemy import select

    with db.session_scope() as session:
        candidate = session.scalars(
            select(RuleCandidate).where(
                RuleCandidate.rule_code == "COST-LIMIT-001")
        ).one()
        for role in required_confirmer_roles(candidate):
            confirm(session, candidate, reviewer=f"{role}·王", role=role, note="ok")
        session.flush()
        result = release_rule(session, rule_code="COST-LIMIT-001",
                              released_by=KEEPER_ACTOR)
        assert result["ok"] is True, result

    listed = client.get("/rules/production", headers=_headers()).json()
    assert listed["count"] == 1
    assert listed["rules"][0]["release"]["release_id"] == result["release_id"]


def test_read_only_endpoints_do_not_change_case_state(client):
    """列表与详情是**只读**的：连着调几次，案件状态与签核都不应变化。"""
    client.post("/cases", json=_demo_case(), headers=_headers())
    before = client.get("/cases/WEB-1/detail", headers=_headers()).json()
    for _ in range(3):
        client.get("/cases", headers=_headers())
        client.get("/cases/WEB-1/detail", headers=_headers())
    after = client.get("/cases/WEB-1/detail", headers=_headers()).json()
    assert before["case"]["status"] == after["case"]["status"]
    assert before["status"]["signed"] == after["status"]["signed"]
    assert before["status"]["pending"] == after["status"]["pending"]
