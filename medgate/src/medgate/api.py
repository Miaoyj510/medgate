"""HTTP 服务面（增量 1.15，PRD 14.4 接口清单 / 14.8 运行形态）。

三条接口层纪律：

  1. **身份由服务端解析**：调用方只声明 `X-Actor`；角色一律由服务端从
     签核资格表查出。**接口层不接受调用方自报 `role`**——
     否则等于把第 7 轮刚补上的代签校验（HB-9）从门缝里又放回去了。
  2. **硬阻断与降级在 HTTP 语义上可区分**：
     版本不可解析 / 版本声明冲突 → `409 Conflict`（不是 200 空结果）；
     闸门执行失败 → `202 Accepted` + `X-Medgate-Degraded: true`，
     响应体里 `status=degraded` 且 `degradation_flags` 非空。
     只看 HTTP 状态码或只看线索数的下游都不会误读成"核完且没问题"。
  3. **不外发患者数据、不回显凭据**：判定全在库内完成；
     配置只输出指纹（PRD 13.8.4）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from .codes import OUTPUT_DISCLAIMER, ROLE_RULE_MAINTAINER
from .config import get_settings
from .db import check_connection, session_scope

DEFAULT_LIMIT = 500


# ============================= 请求/响应模型 =============================

class VersionKeyIn(BaseModel):
    region: str = Field(..., description="参保地，形如 江西-南昌")
    service_date: str = Field(..., description="就诊日期 YYYY-MM-DD")


class CatalogQueryIn(VersionKeyIn):
    name: str
    spec: str | None = None
    purpose: str = "EXISTENCE"


class FeeReviewIn(VersionKeyIn):
    lines: list[dict[str, Any]] = Field(default_factory=list)
    diagnoses: list[dict[str, Any]] = Field(default_factory=list)


class PrescriptionReviewIn(VersionKeyIn):
    prescriptions: list[dict[str, Any]] = Field(default_factory=list)
    # None = 未提供过敏史（判未判定）；[] = 已登记"无过敏史"
    allergies: list[str] | None = None
    diagnoses: list[dict[str, Any]] = Field(default_factory=list)


class CaseIn(VersionKeyIn):
    model_config = ConfigDict(extra="allow")

    case_id: str
    lines: list[dict[str, Any]] = Field(default_factory=list)
    prescriptions: list[dict[str, Any]] = Field(default_factory=list)
    allergies: list[str] | None = None
    diagnoses: list[dict[str, Any]] = Field(default_factory=list)
    declared_catalog_version: str | None = None
    # 原始病程 / 处方文本（增量 1.19）。给了就走"受理与要素抽取"，
    # 抽出的要素只作为闸门输入，判定结论仍由规则层产生。
    raw_material: str | None = None


class ExtractIn(BaseModel):
    """独立的要素抽取请求（受理页 P1 的预览与补件用）。"""

    model_config = ConfigDict(extra="forbid")

    raw_material: str = Field(..., min_length=1, description="原始病程 / 处方文本")
    case_id: str | None = None


class SignIn(BaseModel):
    # 不接受 `role` 字段：角色只能由服务端资格表推出（HB-9）
    model_config = ConfigDict(extra="forbid")

    gate: str = Field(..., description="cost / drug / cross")
    conclusion: str = Field(..., description="agree / reject / escalate")
    reason: str = Field(..., min_length=1, description="签核理由（必填，HB-11）")
    covers: list[str] | None = None


class WaiveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    gate: str
    reason: str = Field(..., min_length=1)


class ReasonIn(BaseModel):
    reason: str = Field(..., min_length=1)


class AppealIn(BaseModel):
    clue_id: str = Field(..., description="线索 ID，如 fee_line:L1")
    reason: str = Field(..., min_length=1)
    expected_action: str = Field(..., min_length=1)


class AppealDecisionIn(BaseModel):
    decision: str = Field(..., description="维持 / 撤销线索 / 修正规则 / 升级人工")
    reason: str = Field(..., min_length=1)


# ============================= 依赖与身份 =============================

def get_session():
    """每个请求一个会话（生产为 PostgreSQL；开发态 SQLite）。"""
    with session_scope() as session:
        yield session


def resolve_actor(
    session: Session = Depends(get_session),
    x_actor: str | None = Header(default=None, alias="X-Actor"),
) -> dict[str, Any]:
    """由服务端解析调用方身份与角色。

    没带 `X-Actor` → 401；带了但资格表里没有 → 403。
    角色**只来自服务端**，接口层没有 `role` 入参。
    """
    if not x_actor:
        raise HTTPException(status_code=401, detail="缺少 X-Actor 请求头")
    from .orchestration.signoff import actor_roles

    # 请求头只能是 ASCII，中文账户名按百分号编码传输（RFC 8187 思路）
    actor = unquote(x_actor, encoding="utf-8", errors="replace").strip()
    roles = actor_roles(session, actor)
    if not roles:
        raise HTTPException(
            status_code=403,
            detail=f"签核人「{actor}」未登记资格，不得执行签核类操作（HB-9）",
        )
    return {"actor": actor, "roles": roles}


# ============================= 应用工厂 =============================

def _check_schema() -> tuple[bool, str, list[str]]:
    """数据库可达性 + 关键表齐备（启动时算一次基线，就绪探针每次复核）。"""
    from sqlalchemy import inspect as sa_inspect

    from .models import Base

    ok, detail = check_connection()
    if not ok:
        return False, detail, []
    try:
        with session_scope() as session:
            existing = set(sa_inspect(session.get_bind()).get_table_names())
        return True, detail, sorted(set(Base.metadata.tables) - existing)
    except Exception as exc:  # noqa: BLE001
        # 读不到表结构本身就是一种不可就绪状态，原因要带出来（只给异常类型，不带连接串）
        return False, f"表结构检查失败（{type(exc).__name__}）", sorted(Base.metadata.tables)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """启动自检。

    直接 `uvicorn medgate.api:app` 而**不走** `python -m medgate.serve` 时，
    建表与种子灌入都不会发生——服务会"正常启动但每个请求都返回阻断"，
    看起来像系统坏了，其实是 schema 没准备好。这里把这件事显式暴露：
    缺表即 `/ready` 返回 503，容器探针据此不放流量进来。
    """
    ok, detail, missing = _check_schema()
    app.state.db_ok = ok
    app.state.db_detail = detail
    app.state.missing_tables = missing
    app.state.schema_ready = ok and not missing
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title="MedGate 双闸门前置核查",
        version="0.1.0",
        description=OUTPUT_DISCLAIMER,
        lifespan=_lifespan,
    )

    def _startup_check_unused() -> None:
        """启动自检：数据库可达 + 关键表存在。

        直接 `uvicorn medgate.api:app` 而**不走** `python -m medgate.serve` 时，
        建表与种子灌入都不会发生——服务会"正常启动但每个请求都返回阻断"，
        看起来像系统坏了，其实是 schema 没准备好。这里把这件事显式暴露出来：
        缺表即 `/ready` 返回 503（容器探针据此判不健康）。
        """
        raise NotImplementedError  # 已由 _lifespan 取代

    @app.middleware("http")
    async def disclaimer_header(request: Request, call_next):
        response: Response = await call_next(request)
        # 响应头必须是 ASCII（Starlette 用 latin-1 编码），
        # 所以头里只放标记，完整口径声明放**响应体** `disclaimer` 字段。
        response.headers.setdefault("X-Medgate-Disclaimer", "pending-review-clues")
        return response

    # ---------- 运维探针 ----------

    @app.get("/health")
    def health() -> dict[str, Any]:
        settings = get_settings()
        ok = bool(getattr(app.state, "db_ok", False))
        missing = list(getattr(app.state, "missing_tables", []))
        return {
            "status": "ok" if (ok and not missing) else "degraded",
            "database": getattr(app.state, "db_detail", "未检查"),
            "schema_ready": bool(getattr(app.state, "schema_ready", False)),
            "missing_tables": missing[:8],
            "missing_table_count": len(missing),
            "app_env": settings.app_env,
            "llm_enabled": settings.llm_enabled,
            "config": settings.public_fingerprint(),
            "hint": "" if not missing else "跑 python -m medgate.serve 建表并按需灌种子",
        }

    @app.get("/ready")
    def ready() -> dict[str, Any]:
        """就绪 = 数据库可达**且**表结构齐备；每次请求实时复核。

        不能只在启动时算一次：数据库启动后挂掉时，探针必须翻红。
        """
        ok, detail, missing = _check_schema()
        app.state.db_ok = ok
        app.state.db_detail = detail
        app.state.missing_tables = missing
        app.state.schema_ready = ok and not missing
        if not app.state.schema_ready:
            missing = list(getattr(app.state, "missing_tables", []))
            raise HTTPException(status_code=503, detail=(
                detail if not ok
                else f"表结构未就绪，缺 {len(missing)} 张表："
                     + "、".join(missing[:5]) + ("…" if len(missing) > 5 else "")
            ))
        return {"status": "ready"}

    # ---------- 版本键与目录 ----------

    @app.post("/version/resolve")
    def resolve_version(payload: VersionKeyIn, session: Session = Depends(get_session)):
        from .catalog import resolve_version_key

        key = resolve_version_key(session, payload.region, payload.service_date)
        body = key.to_dict()
        if not key.resolved:
            # 硬阻断要用 409 表达，不能返回 200 + 空结果
            raise HTTPException(status_code=409, detail={
                "code": "HB-1", "reason": key.blocked_reason,
                "candidates": list(key.catalog_candidates), "version_key": body,
            })
        return body

    @app.post("/catalog/query")
    def catalog_query(payload: CatalogQueryIn, session: Session = Depends(get_session)):
        from .catalog import query_catalog, resolve_version_key

        key = resolve_version_key(session, payload.region, payload.service_date)
        if not key.resolved:
            raise HTTPException(status_code=409, detail={
                "code": "HB-1", "reason": key.blocked_reason})
        return query_catalog(
            session, name=payload.name, spec=payload.spec,
            purpose=payload.purpose, version_key=key,
        ).to_dict()

    # ---------- 两道闸门 ----------

    @app.post("/review/fee")
    def review_fee(payload: FeeReviewIn, response: Response,
                   session: Session = Depends(get_session)):
        from .cost import run_cost_gate

        key = _require_version(session, payload.region, payload.service_date)
        if len(payload.lines) > DEFAULT_LIMIT:
            raise HTTPException(status_code=413,
                                detail=f"单请求明细条数上限 {DEFAULT_LIMIT}")
        try:
            result = run_cost_gate(session, payload.lines, key,
                                   diagnoses=payload.diagnoses)
            body = result.to_dict()
        except Exception as exc:  # noqa: BLE001
            # PRD 8.8：闸门异常 = 降级为未判定，不是 500 也不是"没问题"
            total = len(payload.lines)
            body = {
                "lines": [], "clues": [],
                "coverage": {"total_lines": total, "covered_lines": 0,
                             "clean_lines": 0, "clued_lines": 0,
                             "undetermined_lines": total,
                             "reasons": {f"费用侧执行失败（{type(exc).__name__}）": total}},
                "mapping_backlog": [], "governance_backlog": [],
                "error": f"{type(exc).__name__}",
            }
        body["disclaimer"] = OUTPUT_DISCLAIMER
        _flag_degraded(response, body, "cost")
        return body

    @app.post("/review/prescriptions")
    def review_prescriptions_endpoint(
        payload: PrescriptionReviewIn, response: Response,
        session: Session = Depends(get_session),
    ):
        from .drugs import review_prescriptions

        key = _require_version(session, payload.region, payload.service_date)
        if len(payload.prescriptions) > DEFAULT_LIMIT:
            raise HTTPException(status_code=413,
                                detail=f"单请求处方条数上限 {DEFAULT_LIMIT}")
        try:
            result = review_prescriptions(
                session, payload.prescriptions, key,
                allergies=payload.allergies, diagnoses=payload.diagnoses,
            )
            body = result.to_dict()
        except Exception as exc:  # noqa: BLE001
            total = len(payload.prescriptions)
            body = {
                "prescriptions": [], "clues": [],
                "coverage": {"total_prescriptions": total,
                             "covered_prescriptions": 0, "clean_prescriptions": 0,
                             "clued_prescriptions": 0,
                             "undetermined_prescriptions": total,
                             "reasons": {f"用药侧执行失败（{type(exc).__name__}）": total}},
                "governance_backlog": [], "ddi": {},
                "error": f"{type(exc).__name__}",
            }
        body["disclaimer"] = OUTPUT_DISCLAIMER
        _flag_degraded(response, body, "drug")
        return body

    # ---------- 受理与要素抽取（增量 1.19）----------

    @app.post("/intake/extract")
    def intake_extract(payload: ExtractIn, session: Session = Depends(get_session)):
        """只做要素抽取，不做判定。

        受理页（P1）要先给人看"抽到了哪些要素、哪些没抽到"，
        确认或补件之后才进闸门。这个接口只跑抽取那一段。
        """
        from .orchestration.intake import run_intake

        result = run_intake(
            {"raw_material": payload.raw_material},
            session=session,
            case_id=payload.case_id,
        )
        body = result.to_dict()
        body["disclaimer"] = OUTPUT_DISCLAIMER
        return body

    # ---------- 案件编排 ----------

    @app.post("/cases", status_code=201)
    def create_case(payload: CaseIn, response: Response,
                    session: Session = Depends(get_session)):
        from .orchestration import run_case
        from .orchestration.signoff import open_case

        case = payload.model_dump()
        case.update(payload.model_extra or {})
        result = run_case(case, session=session)
        body = result.to_dict()
        opened = open_case(session, result, raw_case=case)
        body["persist"] = opened
        if result.status == "blocked":
            # 硬阻断：409，且不返回可用结论
            raise HTTPException(status_code=409, detail={
                "code": "BLOCKED", "hard_blocks": list(result.hard_blocks),
                "result": body,
            })
        if result.status == "degraded":
            response.status_code = 202
            response.headers["X-Medgate-Degraded"] = "true"
        return body

    @app.get("/cases/{case_id}")
    def get_case(case_id: str, session: Session = Depends(get_session)):
        from .orchestration.signoff import case_status

        status = case_status(session, case_id)
        if not status.get("found"):
            raise HTTPException(status_code=404, detail=f"案件 {case_id} 不存在")
        return status

    @app.get("/cases/{case_id}/audit")
    def get_case_audit(case_id: str, session: Session = Depends(get_session)):
        from .orchestration.signoff import audit_trail

        return {"case_id": case_id, "events": audit_trail(session, case_id)}

    # ---------- 双岗签核 ----------

    @app.post("/cases/{case_id}/sign")
    def sign_case(case_id: str, payload: SignIn, identity: dict = Depends(resolve_actor),
                  session: Session = Depends(get_session)):
        from .orchestration.signoff import sign

        # 角色由服务端资格表推出：调用方无权自报
        roles = identity["roles"]
        role = _role_for_gate(payload.gate, roles)
        result = sign(
            session, case_id, gate=payload.gate, role=role,
            actor=identity["actor"], conclusion=payload.conclusion,
            reason=payload.reason, covers=payload.covers,
        )
        return _gate_response(result)

    @app.post("/cases/{case_id}/waive")
    def waive_case(case_id: str, payload: WaiveIn,
                   identity: dict = Depends(resolve_actor),
                   session: Session = Depends(get_session)):
        from .orchestration.signoff import waive_gate

        role = _role_for_gate(payload.gate, identity["roles"])
        result = waive_gate(session, case_id, gate=payload.gate,
                            actor=identity["actor"], role=role, reason=payload.reason)
        return _gate_response(result)

    @app.post("/cases/{case_id}/acknowledge-degradation")
    def ack_degradation(case_id: str, payload: ReasonIn,
                        identity: dict = Depends(resolve_actor),
                        session: Session = Depends(get_session)):
        from .orchestration.signoff import acknowledge_degradation

        result = acknowledge_degradation(session, case_id, actor=identity["actor"],
                                         reason=payload.reason)
        return _gate_response(result)

    @app.post("/cases/{case_id}/reopen")
    def reopen_case_endpoint(case_id: str, payload: ReasonIn,
                             identity: dict = Depends(resolve_actor),
                             session: Session = Depends(get_session)):
        from .orchestration.signoff import reopen_case

        result = reopen_case(session, case_id, reason=payload.reason,
                             actor=identity["actor"])
        return _gate_response(result)

    @app.post("/cases/{case_id}/archive")
    def archive_case_endpoint(case_id: str, payload: ReasonIn,
                              identity: dict = Depends(resolve_actor),
                              session: Session = Depends(get_session)):
        from .orchestration.signoff import archive_case

        result = archive_case(session, case_id, actor=identity["actor"])
        return _gate_response(result)

    # ---------- 申诉回环 ----------

    @app.post("/cases/{case_id}/appeals", status_code=201)
    def create_appeal(case_id: str, payload: AppealIn,
                      identity: dict = Depends(resolve_actor),
                      session: Session = Depends(get_session)):
        from .orchestration.appeal import submit_appeal

        role = identity["roles"][0]
        result = submit_appeal(
            session, case_id=case_id, clue_id=payload.clue_id,
            appellant_role=role, reason=payload.reason,
            expected_action=payload.expected_action,
        )
        return _gate_response(result, created=True)

    @app.post("/appeals/{appeal_id}/evidence-pack")
    def build_pack(appeal_id: int, session: Session = Depends(get_session)):
        from .orchestration.appeal import build_evidence_pack

        result = build_evidence_pack(session, appeal_id)
        if not result.get("ok") and result.get("hard_block") == "HB-10":
            raise HTTPException(status_code=409, detail=result)
        return _gate_response(result)

    @app.post("/appeals/{appeal_id}/decision")
    def decide_appeal_endpoint(appeal_id: int, payload: AppealDecisionIn,
                               identity: dict = Depends(resolve_actor),
                               session: Session = Depends(get_session)):
        from .orchestration.appeal import appeal_status, decide_appeal

        current = appeal_status(session, appeal_id)
        role = current.get("required_role") or identity["roles"][0]
        result = decide_appeal(
            session, appeal_id, decision=payload.decision,
            decided_by=identity["actor"], decided_role=role, reason=payload.reason,
        )
        return _gate_response(result)

    @app.get("/appeals/{appeal_id}")
    def get_appeal(appeal_id: int, session: Session = Depends(get_session)):
        from .orchestration.appeal import appeal_status

        status = appeal_status(session, appeal_id)
        if not status.get("found"):
            raise HTTPException(status_code=404, detail=f"申诉 {appeal_id} 不存在")
        return status

    # ---------- 规则与评测 ----------

    @app.get("/rules/production")
    def rules_production(session: Session = Depends(get_session)):
        from .rules import production_rules

        rules = production_rules(session)
        ambiguous = rules.pop("__ambiguous__", None)
        return {
            "count": len(rules),
            "rules": [
                {k: v for k, v in item.items() if k != "release"}
                | {"release": {
                    "version": item["release"].version,
                    "scope_type": item["release"].scope_type,
                    "scope_value": item["release"].scope_value,
                    "effective_from": item["release"].effective_from.isoformat(),
                }}
                for k, item in rules.items()
            ],
            "ambiguous": ambiguous,
            "note": "同码不同命名空间并存；同命名空间多候选不纳入并列出（R8-B6）",
        }

    @app.post("/evaluation/offline")
    def evaluation_offline(session: Session = Depends(get_session)):
        from .evaluation import build_evaluation_set, run_offline_evaluation

        samples = build_evaluation_set(session)
        return run_offline_evaluation(session, samples)

    @app.post("/evaluation/adversarial")
    def evaluation_adversarial(payload: CaseIn):
        from pathlib import Path as _Path

        from .evaluation import run_adversarial_suite

        src_root = _Path(__file__).resolve().parents[3]
        case = payload.model_dump()
        case.update(payload.model_extra or {})
        with session_scope() as session:
            return run_adversarial_suite(session, case, src_root=src_root)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # pragma: no cover
        # 不往外抛 traceback（会带内部路径与连接信息），只给异常类型
        return JSONResponse(status_code=500,
                            content={"detail": f"内部错误（{type(exc).__name__}）"})

    return app


# ============================= 小工具 =============================

def _require_version(session: Session, region: str, service_date: str):
    from .catalog import resolve_version_key

    key = resolve_version_key(session, region, service_date)
    if not key.resolved:
        raise HTTPException(status_code=409, detail={
            "code": "HB-1", "reason": key.blocked_reason,
            "candidates": list(key.catalog_candidates),
        })
    return key


def _role_for_gate(gate: str, roles: list[str]) -> str:
    """把服务端查得的角色映射到该闸门要求的角色。"""
    from .codes import ROLE_CLINICAL_PHARMACIST, ROLE_COST_REVIEWER

    wanted = {"cost": ROLE_COST_REVIEWER, "drug": ROLE_CLINICAL_PHARMACIST,
              "cross": None}.get(gate, ROLE_RULE_MAINTAINER)
    if wanted is None:
        wanted = next((r for r in (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST)
                       if r in roles), None)
    if wanted is None or wanted not in roles:
        raise HTTPException(status_code=403, detail=(
            f"该操作要求角色「{wanted or '医保办审核员 / 临床药师'}」，"
            f"当前账户登记角色为 {'/'.join(roles) or '（无）'}（HB-9）"
        ))
    return wanted


def _gate_response(result: dict[str, Any], *, created: bool = False) -> dict[str, Any]:
    """把库层的拒绝语义映射成 HTTP 语义。"""
    if not result.get("ok"):
        hard = result.get("hard_block")
        detail = {"detail": result.get("reason", "被拒绝"), **{"hard_block": hard}}
        status = {
            "STATE": 409, "HB-6": 409, "HB-7": 409, "HB-4": 409,
            "HB-9": 403, "ROLE": 403, "HB-10": 409, "DG": 409,
            "HB-11": 422,
        }.get(hard or "", 409 if hard else (404 if "不存在" in str(result.get("reason")) else 409))
        raise HTTPException(status_code=status, detail=detail)
    return result


def _flag_degraded(response: Response, body: dict[str, Any], side: str) -> None:
    error = str(body.get("error") or "")
    if error:
        response.headers["X-Medgate-Degraded"] = side
        response.status_code = 202


app = create_app()


def main() -> None:  # pragma: no cover
    import uvicorn

    settings = get_settings()
    uvicorn.run("medgate.api:app", host="0.0.0.0", port=8000,
                reload=(settings.app_env == "dev"))


if __name__ == "__main__":  # pragma: no cover
    main()
