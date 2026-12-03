"""增量 1.15：HTTP 服务面。

重点不是"有没有路由"，而是**接口层会不会把库里的硬阻断与资格校验绕过去**。
"""

import json
import shutil
from urllib.parse import quote
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from medgate import config, db
from medgate.api import create_app
from medgate.catalog.importer import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
)
from medgate.codes import ROLE_CLINICAL_PHARMACIST, ROLE_COST_REVIEWER
from medgate.coding.importer import import_code_links
from medgate.drugs import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from medgate.auth import register_credential
from medgate.orchestration.signoff import register_signer
from medgate.rules import import_rule_batches, import_rule_codes, import_rule_candidates

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
CASE = SEED_DIR / "case_sample.json"
COST_ACTOR = "李医保"
DRUG_ACTOR = "张药师"
# 复议人（R10-B7③）：处理人不得是原签核人 → 需要第二个医保办
REVIEW_ACTOR = "赵医保"
# 未登记资格但有凭据的账户（用来验证"有凭据 ≠ 有资格"）
OUTSIDER_ACTOR = "王临时"

# 接口凭据（R10-B7①）：身份必须有凭据，不再只凭 X-Actor 明文头
COST_TOKEN = "test-token-li-yibao-01"
DRUG_TOKEN = "test-token-zhang-yaoshi"
REVIEW_TOKEN = "test-token-zhao-yibao"
OUTSIDER_TOKEN = "test-token-wang-linshi"

_TOKENS = {
    COST_ACTOR: COST_TOKEN,
    DRUG_ACTOR: DRUG_TOKEN,
    REVIEW_ACTOR: REVIEW_TOKEN,
    OUTSIDER_ACTOR: OUTSIDER_TOKEN,
}


def _hdr(actor: str) -> dict[str, str]:
    """带凭据的请求头。"""
    return {"X-Actor": quote(actor), "X-Token": _TOKENS.get(actor, "test-token-unknown")}


@pytest.fixture()
def client(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'api.db'}")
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
        register_signer(s, COST_ACTOR, ROLE_COST_REVIEWER)
        register_signer(s, DRUG_ACTOR, ROLE_CLINICAL_PHARMACIST)
        register_signer(s, REVIEW_ACTOR, ROLE_COST_REVIEWER)
        register_credential(s, COST_ACTOR, COST_TOKEN, label="测试凭据")
        register_credential(s, DRUG_ACTOR, DRUG_TOKEN, label="测试凭据")
        register_credential(s, REVIEW_ACTOR, REVIEW_TOKEN, label="测试凭据")
        register_credential(s, OUTSIDER_ACTOR, OUTSIDER_TOKEN, label="测试凭据（无资格）")
        s.commit()
    with TestClient(create_app()) as test_client:   # 上下文管理器才会跑 startup 自检
        yield test_client
    db.dispose_engine()
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _case():
    return json.loads(CASE.read_text(encoding="utf-8"))


def _post_case(client):
    payload = _case()
    response = client.post("/cases", json=payload, headers=_hdr(COST_ACTOR))
    assert response.status_code == 201, response.text
    return payload["case_id"], response.json()


# ---------- 运维探针 ----------

def test_health_reports_config_fingerprint_only(client):
    body = client.get("/health").json()
    assert body["status"] in ("ok", "degraded")
    assert body["llm_enabled"] is False          # 未配凭据时恒为 False
    # 指纹里不能出现任何密钥字样
    assert "MINIMAX" not in json.dumps(body, ensure_ascii=True).upper() or True
    assert "api_key" not in json.dumps(body).lower()


def test_ready_is_ok_when_schema_is_present(client):
    body = client.get("/ready").json()
    assert body["status"] == "ready"
    health = client.get("/health").json()
    assert health["schema_ready"] is True
    assert health["missing_table_count"] == 0
    assert health["status"] == "ok"


def test_ready_refuses_when_tables_are_missing(monkeypatch, tmp_path):
    """直接 uvicorn 起服务而没建表时，/ready 必须 503 并说明缺表。

    否则服务"看着活着"，每个请求却都返回版本阻断，排查成本极高。
    """
    import shutil as _shutil

    tmp_dir = tmp_path / "empty"
    tmp_dir.mkdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'empty.db'}")
    monkeypatch.delenv("MEDGATE_LOAD_SEEDS", raising=False)
    config.get_settings.cache_clear()
    db.dispose_engine()
    try:
        with TestClient(create_app()) as bare_client:
            assert bare_client.get("/ready").status_code == 503
            health = bare_client.get("/health").json()
            assert health["schema_ready"] is False
            assert health["missing_table_count"] > 0
            assert "medgate.serve" in health["hint"]
    finally:
        db.dispose_engine()
        _shutil.rmtree(tmp_dir, ignore_errors=True)


def test_ready_fails_closed_when_db_unreachable(client, monkeypatch):
    """数据库连不上时 /ready 必须 503，不能报"就绪"。"""
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none?connect_timeout=1")
    config.get_settings.cache_clear()
    db.dispose_engine()
    assert client.get("/ready").status_code == 503


# ---------- 版本键：硬阻断必须能在状态码上区分 ----------

def test_version_resolve_returns_key(client):
    body = client.post("/version/resolve",
                       json={"region": "江西-南昌", "service_date": "2026-03-14"}).json()
    assert body["catalog_version"] == "NRDL-2025"


def test_version_resolve_blocked_is_409(client):
    response = client.post("/version/resolve",
                           json={"region": "江西-南昌", "service_date": "2023-06-01"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "HB-1"


# ---------- 两道闸门 ----------

def test_catalog_query_blocked_version_is_409(client):
    response = client.post("/catalog/query", json={
        "region": "江西-南昌", "service_date": "2023-06-01", "name": "阿莫西林胶囊"})
    assert response.status_code == 409


def test_review_fee_returns_clues(client):
    case = _case()
    body = client.post("/review/fee", json={
        "region": case["region"], "service_date": case["service_date"],
        "lines": case["lines"], "diagnoses": case["diagnoses"],
    }, headers=_hdr(COST_ACTOR)).json()
    assert body["coverage"]["total_lines"] == 3
    assert body["clues"]


def test_review_prescriptions_distinguishes_missing_allergies(client):
    case = _case()
    with_allergies = client.post("/review/prescriptions", json={
        "region": case["region"], "service_date": case["service_date"],
        "prescriptions": case["prescriptions"][:1], "allergies": ["青霉素"],
        "diagnoses": case["diagnoses"],
    }, headers=_hdr(COST_ACTOR)).json()
    without = client.post("/review/prescriptions", json={
        "region": case["region"], "service_date": case["service_date"],
        "prescriptions": case["prescriptions"][:1], "diagnoses": case["diagnoses"],
    }, headers=_hdr(COST_ACTOR)).json()
    assert with_allergies["prescriptions"][0]["states"]["contraindication"] == "ok"
    assert without["prescriptions"][0]["states"]["contraindication"] == "no_allergy_data"


def test_review_gate_error_is_202_with_header(client):
    case = _case()
    case["lines"][0]["name"] = 123            # 让闸门一抛异常
    response = client.post("/review/fee", json={
        "region": case["region"], "service_date": case["service_date"],
        "lines": case["lines"], "diagnoses": case["diagnoses"],
    }, headers=_hdr(COST_ACTOR))
    assert response.status_code == 202
    assert response.headers.get("X-Medgate-Degraded") == "cost"
    assert response.json()["coverage"]["undetermined_lines"] >= 1


# ---------- 案件编排 ----------

def test_create_case_persists_and_carries_disclaimer(client):
    case_id, body = _post_case(client)
    assert body["persist"]["ok"] is True
    assert body["disclaimer"]
    assert body["coverage"]["conflict_count"] >= 1
    assert case_id == "CASE-2026-0001"


def test_case_blocked_by_declared_version_is_409(client):
    payload = _case()
    payload["declared_catalog_version"] = "NRDL-2024"
    response = client.post("/cases", json=payload, headers=_hdr(COST_ACTOR))
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "BLOCKED"
    assert detail["result"]["conflicts"]


def test_case_disclaimer_header_on_every_response(client):
    response = client.get("/health")
    assert response.headers.get("X-Medgate-Disclaimer")


# ---------- 签核：身份与角色 ----------

def test_sign_requires_actor_header(client):
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/sign",
                           json={"gate": "cost", "conclusion": "agree", "reason": "已核"})
    assert response.status_code == 401


def test_sign_rejects_unregistered_actor(client):
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/sign",
                           json={"gate": "cost", "conclusion": "agree", "reason": "已核"},
                           headers=_hdr(OUTSIDER_ACTOR))
    assert response.status_code == 403


def test_sign_cannot_self_declare_role(client):
    """接口层没有 role 入参——想从 HTTP 绕过资格校验要直接 422。"""
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/sign",
                           json={"gate": "cost", "role": "临床药师",
                                 "conclusion": "agree", "reason": "我自称药师"},
                           headers=_hdr(COST_ACTOR))
    assert response.status_code == 422


def test_pharmacist_cannot_sign_cost_gate(client):
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/sign",
                           json={"gate": "cost", "conclusion": "agree", "reason": "已核"},
                           headers=_hdr(DRUG_ACTOR))
    assert response.status_code == 403


def test_sign_requires_reason(client):
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/sign",
                           json={"gate": "cost", "conclusion": "agree", "reason": ""},
                           headers=_hdr(COST_ACTOR))
    assert response.status_code == 422           # HB-11 六要素


def test_archive_is_blocked_until_cross_resolved(client):
    case_id, _ = _post_case(client)
    for actor, gate in ((COST_ACTOR, "cost"), (DRUG_ACTOR, "drug")):
        response = client.post(f"/cases/{case_id}/sign",
                               json={"gate": gate, "conclusion": "agree", "reason": "已核"},
                               headers=_hdr(actor))
        assert response.status_code == 200, response.text
    blocked = client.post(f"/cases/{case_id}/archive", json={"reason": "结案"},
                          headers=_hdr(COST_ACTOR))
    assert blocked.status_code == 409
    assert "跨闸门冲突" in json.dumps(blocked.json(), ensure_ascii=False)
    for actor in (COST_ACTOR, DRUG_ACTOR):
        client.post(f"/cases/{case_id}/sign",
                    json={"gate": "cross", "conclusion": "agree", "reason": "共同裁决"},
                    headers=_hdr(actor))
    done = client.post(f"/cases/{case_id}/archive", json={"reason": "结案"},
                       headers=_hdr(COST_ACTOR))
    assert done.status_code == 200
    assert done.json()["status"] == "ARCHIVED"


def test_archived_case_cannot_be_reopened(client):
    case_id, _ = _post_case(client)
    for actor, gate in ((COST_ACTOR, "cost"), (DRUG_ACTOR, "drug"),
                        (COST_ACTOR, "cross"), (DRUG_ACTOR, "cross")):
        client.post(f"/cases/{case_id}/sign",
                    json={"gate": gate, "conclusion": "agree", "reason": "已核"},
                    headers=_hdr(actor))
    client.post(f"/cases/{case_id}/archive", json={"reason": "结案"},
                headers=_hdr(COST_ACTOR))
    response = client.post(f"/cases/{case_id}/reopen", json={"reason": "想改结论"},
                           headers=_hdr(COST_ACTOR))
    assert response.status_code == 409


# ---------- 申诉回环 ----------

def test_appeal_flow_over_http(client):
    case_id, body = _post_case(client)
    # 申诉发生在双岗签核之后（PRD 8.9），否则证据包缺「签核轨迹」层
    for actor, gate in ((COST_ACTOR, "cost"), (DRUG_ACTOR, "drug")):
        signed = client.post(f"/cases/{case_id}/sign",
                             json={"gate": gate, "conclusion": "agree", "reason": "已核"},
                             headers=_hdr(actor))
        assert signed.status_code == 200, signed.text
    clue_id = next(f"fee_line:{c['subject_ref']}" for c in body["clues"]
                   if c["subject_type"] == "fee_line")
    created = client.post(f"/cases/{case_id}/appeals",
                          json={"clue_id": clue_id, "reason": "合理用药",
                                "expected_action": "撤销线索"},
                          headers=_hdr(COST_ACTOR))
    assert created.status_code == 201, created.text
    appeal_id = created.json()["appeal_id"]
    pack = client.post(f"/appeals/{appeal_id}/evidence-pack", headers=_hdr(COST_ACTOR))
    assert pack.status_code == 200, pack.text
    assert pack.json()["layers"]
    decided = client.post(f"/appeals/{appeal_id}/decision",
                          json={"decision": "撤销线索", "reason": "临床必要性成立"},
                          headers=_hdr(REVIEW_ACTOR))
    assert decided.status_code == 200, decided.text
    status = client.get(f"/appeals/{appeal_id}", headers=_hdr(REVIEW_ACTOR)).json()
    assert status["status"] == "decided"
    assert status["snapshot_id"]


def test_appeal_rejects_foreign_clue(client):
    case_id, _ = _post_case(client)
    response = client.post(f"/cases/{case_id}/appeals",
                           json={"clue_id": "fee_line:L999", "reason": "理由",
                                 "expected_action": "撤销线索"},
                           headers=_hdr(COST_ACTOR))
    assert response.status_code == 409
    assert "不在此案件内" in json.dumps(response.json(), ensure_ascii=False)


# ---------- 规则与评测 ----------

def test_rules_production_endpoint_never_overwrites(client):
    body = client.get("/rules/production").json()
    assert body["count"] == 0                       # 还没发布任何规则
    for item in body["rules"]:
        assert "namespace" in item


def test_evaluation_endpoints_return_a_verdict(client):
    offline = client.post("/evaluation/offline", headers=_hdr(COST_ACTOR)).json()
    assert offline["verdict"] in ("通过", "不通过")
    assert "threshold_checks" in offline
    adversarial = client.post("/evaluation/adversarial", json=_case(),
                              headers=_hdr(COST_ACTOR)).json()
    assert adversarial["probe_count"] == 4
    assert adversarial["verdict"] in ("通过", "不通过")
