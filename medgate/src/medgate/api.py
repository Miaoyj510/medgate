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
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from sqlalchemy import select
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from .codes import OUTPUT_DISCLAIMER, ROLE_RULE_MAINTAINER
from .config import get_settings
from .db import session_scope

DEFAULT_LIMIT = 500


# ============================= 请求/响应模型 =============================

class VersionKeyIn(BaseModel):
    region: str = Field(..., description="参保地，形如 江西-南昌")
    service_date: str = Field(..., description="就诊日期 YYYY-MM-DD")

    @field_validator("service_date")
    @classmethod
    def _check_service_date(cls, v: str) -> str:
        """日期格式错要返 422 + 可读原因，不是 500（R10-S22）。"""
        from .catalog.version import parse_service_date

        try:
            parse_service_date(v)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc
        return v


class CatalogQueryIn(VersionKeyIn):
    name: str
    spec: str | None = None
    purpose: str = "EXISTENCE"

    @field_validator("purpose")
    @classmethod
    def _check_purpose(cls, v: str) -> str:
        """非法用途要返 422 + 可读原因，不是 500（R14-S-9）。

        `query_catalog` 遇到未知用途会抛 `ValueError`，此前接口层没有接住，
        于是**公开面**上任意一个字符串都能打出 500。用途值域在接口边界
        就钉死，库层那道校验保留作纵深防御。
        """
        from .catalog.query import PURPOSES

        if v not in PURPOSES:
            raise ValueError(
                "未知的查询用途：" + str(v) + "；可选：" + " / ".join(PURPOSES))
        return v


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

    case_id: str = Field(
        ...,
        description="案件号（不得含路径分隔符等 URL 敏感字符）",
        pattern=r"^[A-Za-z0-9_.\-]{1,64}$",
    )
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
    # **值域受控**（R11-Z-6）：此前只是 description，任何字符串都能进库层，
    # 而库层的 if/elif 会把"非 reject / 非 escalate"一律算成**已认可**。
    conclusion: Literal["agree", "reject", "escalate"] = Field(..., description="签核结论")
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


class RuleConfirmIn(BaseModel):
    """规则候选的人工确认（PRD 9.5 S8 / FR-RULE-02）。

    **确认是发布的前置**：三方（费用类：医保办 + 规则维护岗；用药类：药师 +
    规则维护岗）确认齐了才能发布。此前这一步**没有任何接口入口**，
    只能从 Python 里调 `rules.confirm()` —— 治理链在接口面上断了一截。
    """

    model_config = ConfigDict(extra="forbid")

    role: str = Field(..., description="确认人角色（须在资格表登记）")
    conclusion: Literal["agree", "reject"] = Field(default="agree", description="确认结论")
    note: str = Field(default="", description="复核意见")
    namespace: str | None = Field(default=None, description="命名空间，同码多义时必填")


class RuleReleaseIn(BaseModel):
    """发布 / 灰度一条候选规则（R10-B1：此前 release() 无任何入口）。"""

    model_config = ConfigDict(extra="forbid")

    namespace: str | None = Field(default=None, description="命名空间，默认 CN")
    scope_type: str = Field(default="global", description="global / family / dept")
    scope_value: str | None = None
    effective_from: str | None = Field(default=None, description="默认取候选规则自身生效日")
    version: str | None = None


# ============================= 依赖与身份 =============================

def get_session():
    """每个请求一个会话（生产为 PostgreSQL；开发态 SQLite）。"""
    with session_scope() as session:
        yield session


def resolve_actor(
    session: Session = Depends(get_session),
    x_actor: str | None = Header(default=None, alias="X-Actor"),
    x_token: str | None = Header(default=None, alias="X-Token"),
) -> dict[str, Any]:
    """由服务端解析调用方身份与角色。

    **身份必须有凭据**（R10-B7）：此前只凭 `X-Actor` 明文头查资格表 ——
    任何人冒用已登记名（例如"李医保"）就能签 cost / drug。
    现在必须同时出示 `X-Token`，令牌解析出的账户就是调用方身份：
    不带令牌 → 401；令牌无效 / 停用 / 过期 → 403；
    `X-Actor` 与令牌对应账户不一致 → 403（不接受调用方自报身份）。

    角色**只来自服务端**（签核资格表），接口层没有 `role` 入参。
    """
    from .auth import resolve_credential
    from .orchestration.signoff import actor_roles

    if not x_token:
        raise HTTPException(status_code=401, detail=(
            "缺少接口凭据：请在请求头携带 X-Token"
            "（令牌由 medgate register-credential 签发）"))
    credential = resolve_credential(session, x_token)
    if credential is None:
        raise HTTPException(status_code=403, detail="接口凭据无效或已过期")
    actor = credential.actor
    if x_actor:
        # 请求头只能是 ASCII，中文账户名按百分号编码传输（RFC 8187 思路）
        declared = unquote(x_actor, encoding="utf-8", errors="replace").strip()
        if declared and declared != actor:
            raise HTTPException(status_code=403, detail=(
                "X-Actor 与凭据对应的账户不一致，拒绝按自报身份执行"))
    roles = actor_roles(session, actor)
    if not roles:
        raise HTTPException(
            status_code=403,
            detail=f"签核人「{actor}」未登记资格，不得执行签核类操作（HB-9）",
        )
    return {"actor": actor, "roles": roles}


# ============================= 应用工厂 =============================

def _check_schema() -> tuple[bool, str, list[str], list[str]]:
    """数据库可达性 + **表与列**齐备（启动时算一次基线，就绪探针每次复核）。

    只比表名是不够的：`create_all` 只建缺失的表、**不给已有的表加列**，
    老库升到 HEAD 后建表检查全绿，每个写请求却报 `no such column`（R10-B12）。
    """
    from .db import get_engine
    from .schema import check_schema

    ok, detail, diff = check_schema(get_engine())
    missing = list(diff.missing_tables)
    missing_columns = [
        f"{table}.{column}"
        for table, columns in sorted(diff.missing_columns.items())
        for column in columns
    ]
    return ok, detail, missing, missing_columns


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """启动自检。

    直接 `uvicorn medgate.api:app` 而**不走** `python -m medgate.serve` 时，
    建表与种子灌入都不会发生——服务会"正常启动但每个请求都返回阻断"，
    看起来像系统坏了，其实是 schema 没准备好。这里把这件事显式暴露：
    缺表即 `/ready` 返回 503，容器探针据此不放流量进来。
    """
    ok, detail, missing, missing_columns = _check_schema()
    app.state.db_ok = ok
    app.state.db_detail = detail
    app.state.missing_tables = missing
    app.state.missing_columns = missing_columns
    app.state.schema_ready = ok and not missing and not missing_columns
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
        missing = list(getattr(app.state, "missing_tables", []))
        missing_columns = list(getattr(app.state, "missing_columns", []))
        ready = bool(getattr(app.state, "schema_ready", False))
        return {
            "status": "ok" if ready else "degraded",
            # /health 是 **liveness**（进程还活着），/ready 才是 readiness
            # （库可达且表结构齐备，每次请求实时复核）。此前两者口径不一致，
            # 运维容易把 liveness 当 readiness（R10-S21）。
            "liveness": True,
            "readiness_endpoint": "/ready",
            "database": getattr(app.state, "db_detail", "未检查"),
            "schema_ready": ready,
            "missing_tables": missing[:8],
            "missing_table_count": len(missing),
            "missing_columns": missing_columns[:8],
            "missing_column_count": len(missing_columns),
            "app_env": settings.app_env,
            "llm_enabled": settings.llm_enabled,
            "config": settings.public_fingerprint(),
            "hint": ("" if ready else
                     "跑 python scripts/migrate_s2.py --apply 补齐表结构；"
                     "再跑 python -m medgate.serve 建表并按需灌种子"),
        }

    @app.get("/ready")
    def ready() -> dict[str, Any]:
        """就绪 = 数据库可达**且**表结构齐备；每次请求实时复核。

        不能只在启动时算一次：数据库启动后挂掉时，探针必须翻红。
        """
        ok, detail, missing, missing_columns = _check_schema()
        app.state.db_ok = ok
        app.state.db_detail = detail
        app.state.missing_tables = missing
        app.state.missing_columns = missing_columns
        app.state.schema_ready = ok and not missing and not missing_columns
        if not app.state.schema_ready:
            missing = list(getattr(app.state, "missing_tables", []))
            missing_columns = list(getattr(app.state, "missing_columns", []))
            parts: list[str] = []
            if missing:
                parts.append(f"缺 {len(missing)} 张表：" + "、".join(missing[:5])
                             + ("…" if len(missing) > 5 else ""))
            if missing_columns:
                parts.append(f"缺 {len(missing_columns)} 个列："
                             + "、".join(missing_columns[:5])
                             + ("…" if len(missing_columns) > 5 else "")
                             + "（请跑 python scripts/migrate_s2.py --apply）")
            raise HTTPException(status_code=503, detail=(
                detail if not ok else "表结构未就绪，" + "；".join(parts)))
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
                   identity: dict = Depends(resolve_actor),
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
        identity: dict = Depends(resolve_actor),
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
    def intake_extract(payload: ExtractIn, identity: dict = Depends(resolve_actor),
                       session: Session = Depends(get_session)):
        """只做要素抽取，不做判定。

        **必须带身份**（R11-Z-10）：这个端点会把材料送进大模型（出域），
        无凭据即可调用 = 任何人借我们的云端 Key 烧钱并把内容发出去。
        """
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

    @app.get("/cases")
    def list_cases_endpoint(status: str | None = None, limit: int = 100,
                           identity: dict = Depends(resolve_actor),
                           session: Session = Depends(get_session)):
        """案件列表（演示工作台用；只读）。"""
        from .orchestration.signoff import list_cases

        rows = list_cases(session, status=status, limit=limit)
        return {"count": len(rows), "cases": rows}

    @app.get("/cases/{case_id}/detail")
    def case_detail_endpoint(case_id: str, identity: dict = Depends(resolve_actor),
                             session: Session = Depends(get_session)):
        """案件完整详情（演示工作台用；只读，线索取自受理时固化的 handoff 快照）。"""
        from .orchestration.signoff import case_detail

        detail = case_detail(session, case_id)
        if not detail.get("found"):
            raise HTTPException(status_code=404, detail=f"案件 {case_id} 不存在")
        # 每条申诉标注"**当前身份**能不能做"（服务端判定）：
        # 前端不自己推导角色口径 —— 猜错就是"按钮能点但点了 403"。
        roles = set(identity["roles"])
        actor = identity["actor"]
        for appeal in detail.get("appeals", []):
            required = appeal.get("required_role") or ""
            appeal["can_decide"] = (
                appeal.get("status") != "decided"
                and any(row.get("actor") == actor
                        for row in appeal.get("eligible_reviewers") or [])
            )
            appeal["can_pack"] = (
                (not required) or (required in roles)
                or (ROLE_RULE_MAINTAINER in roles)
            )
        return detail


    @app.post("/cases", status_code=201)
    def create_case(payload: CaseIn, response: Response,
                    identity: dict = Depends(resolve_actor),
                    session: Session = Depends(get_session)):
        """受理一件案件。

        **必须带身份**（R11-Z-10）：受理会写卷宗与审计，无凭据可写库。
        另外**同一 case_id 不允许重提**（R11-Z-10）：重提会把已受理的
        卷宗与线索集覆盖掉，直接污染后续签核快照与证据包第一层；
        需要重新核对的走 `POST /cases/{case_id}/reopen`（留痕）。
        """
        from .orchestration import run_case
        from .orchestration.signoff import open_case

        from .models import CaseRecord

        exists = session.scalars(
            select(CaseRecord).where(CaseRecord.case_id == payload.case_id)
        ).first()
        if exists is not None:
            raise HTTPException(status_code=409, detail={
                "code": "CASE_EXISTS",
                "reason": (f"案件 {payload.case_id} 已受理；重复提交会覆盖卷宗与"
                           "签核快照，如需重新核对请走 POST /cases/"
                           f"{payload.case_id}/reopen"),
            })

        case = payload.model_dump()
        # 未声明字段**不混进**案件本体（R10-S20）：此前 `case.update(model_extra)`
        # 让调用方传的任意字段原样落进 case_record.raw_json（证据包第一层 + 回放）。
        # 现在单独收进 `extra_fields`，既保留原始材料，又不会与声明字段混淆。
        extra_fields = dict(payload.model_extra or {})
        if extra_fields:
            case["extra_fields"] = extra_fields
        result = run_case(case, session=session)
        body = result.to_dict()
        opened = open_case(session, result, raw_case=case)
        body["persist"] = opened
        if result.status == "blocked":
            # 硬阻断：409，且不返回可用结论。
            #
            # **阻断件也要留痕**（PRD 8.11「全部操作留痕」，R10-B13）：
            # 此前这里直接抛 409，异常沿 session_scope 退出 → `session.rollback()`，
            # 刚写的卷宗与审计**一个字节都没落库**，而响应体里的 `persist.ok`
            # 仍然是 true —— 调用方以为已挂卷，后续签核 / 申诉却"案件不存在"。
            # 现在先把事务提交，再返回 409；`persist` 如实反映提交结果。
            session.commit()
            if opened.get("ok"):
                body["persist"] = {
                    **opened,
                    "committed": True,
                    "note": "硬阻断件已入卷留痕（PRD 8.11），但不进入双岗签核流程",
                }
            else:
                # open_case 早退（已有签核记录等）→ **本次没有写任何行**，
                # 不能带 committed / note（否则声称"已入卷"而实际未写，R11-S-15'）
                body["persist"] = dict(opened)
            raise HTTPException(status_code=409, detail={
                "code": "BLOCKED", "hard_blocks": list(result.hard_blocks),
                "result": body, "persist": body["persist"],
            })
        if result.status == "degraded":
            response.status_code = 202
            response.headers["X-Medgate-Degraded"] = "true"
        return body

    @app.get("/cases/{case_id}")
    def get_case(case_id: str, identity: dict = Depends(resolve_actor),
                 session: Session = Depends(get_session)):
        from .orchestration.signoff import case_status

        status = case_status(session, case_id)
        if not status.get("found"):
            raise HTTPException(status_code=404, detail=f"案件 {case_id} 不存在")
        return status

    @app.get("/cases/{case_id}/audit")
    def get_case_audit(case_id: str, identity: dict = Depends(resolve_actor),
                       session: Session = Depends(get_session)):
        """审计轨迹（谁签核、谁阻断、谁申诉）—— **与 detail 同级，凭证必填**。

        R12-Z-5''：此前 audit 与 notifications 不挂凭据，而 detail 挂 ——
        同一案件的两种口径，攻击者枚举 case_id 就能读走全部操作留痕。
        """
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
        from .orchestration.signoff import GATE_ROLE, waive_gate

        # 免除声明由**对侧岗位或规则维护岗**作出（R10-B7④）：
        # 被免除那一岗自己声明"我没内容"等于自己给自己免签。
        if payload.gate not in GATE_ROLE:
            raise HTTPException(status_code=422, detail={
                "detail": f"免除声明的闸门只能是 cost / drug，收到 {payload.gate!r}"})
        other_role = (GATE_ROLE["drug"] if payload.gate == "cost" else GATE_ROLE["cost"])
        role = next((r for r in identity["roles"]
                     if r in (other_role, ROLE_RULE_MAINTAINER)), None)
        if role is None:
            raise HTTPException(status_code=403, detail={
                "detail": f"「{payload.gate}」侧的免除声明只能由对侧岗位「{other_role}」"
                          f"或规则维护岗作出，当前账户登记角色为 "
                          f"{'/'.join(identity['roles']) or '（无）'}"})
        result = waive_gate(session, case_id, gate=payload.gate,
                            actor=identity["actor"], role=role, reason=payload.reason)
        return _gate_response(result)

    @app.post("/cases/{case_id}/confirm-no-findings")
    def confirm_clean_case(case_id: str, payload: ReasonIn,
                           identity: dict = Depends(resolve_actor),
                           session: Session = Depends(get_session)):
        """简化确认（R14-B1 / Q-1'' 裁决）：双免除件归档前的人工出口。

        只能由**签核岗**作出；角色由服务端资格表推出，调用方无权自报。
        """
        from .codes import ROLE_CLINICAL_PHARMACIST, ROLE_COST_REVIEWER
        from .orchestration.signoff import confirm_no_findings

        role = next((r for r in identity["roles"]
                     if r in (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST)), None)
        if role is None:
            raise HTTPException(status_code=403, detail={
                "detail": "简化确认只能由医保办或临床药师作出，当前账户登记角色为 "
                          f"{'/'.join(identity['roles']) or '（无）'}"})
        result = confirm_no_findings(session, case_id, actor=identity["actor"],
                                     role=role, reason=payload.reason)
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

        result = archive_case(session, case_id, actor=identity["actor"],
                              reason=payload.reason)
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
    def build_pack(appeal_id: int, identity: dict = Depends(resolve_actor),
                   session: Session = Depends(get_session)):
        """组装证据包。

        **必须带身份**（R10-B7②）：此前这个端点**没有挂** `resolve_actor`，
        与相邻的 `/decision` 端点一比就能看出来 —— 任何人都能取证据包
        并推动案件状态。证据包是申诉复核的输入，不是公开数据。
        """
        from .orchestration.appeal import appeal_status, build_evidence_pack

        status = appeal_status(session, appeal_id)
        required_role = status.get("required_role")
        if required_role and required_role not in identity["roles"] \
                and ROLE_RULE_MAINTAINER not in identity["roles"]:
            raise HTTPException(status_code=403, detail=(
                f"组装该申诉的证据包要求角色「{required_role}」，"
                f"当前账户登记角色为 {'/'.join(identity['roles']) or '（无）'}"))
        result = build_evidence_pack(session, appeal_id)
        if not result.get("ok") and result.get("hard_block") == "HB-10":
            raise HTTPException(status_code=409, detail=result)
        return _gate_response(result)

    @app.post("/appeals/{appeal_id}/decision")
    def decide_appeal_endpoint(appeal_id: int, payload: AppealDecisionIn,
                               identity: dict = Depends(resolve_actor),
                               session: Session = Depends(get_session)):
        from .orchestration.appeal import appeal_status, decide_appeal

        # 复议角色**不能取申诉单自身的 required_role**（R10-B7③）：
        # 那样传进来的校验恒真 —— 任何在册账户都能终审。
        # 现在由服务端拿调用者在资格表里的**真实角色**去校验。
        current = appeal_status(session, appeal_id)
        role = next(
            (r for r in identity["roles"]
             if r == current.get("required_role") or r == ROLE_RULE_MAINTAINER),
            identity["roles"][0],
        )
        result = decide_appeal(
            session, appeal_id, decision=payload.decision,
            decided_by=identity["actor"], decided_role=role, reason=payload.reason,
        )
        return _gate_response(result)

    @app.get("/appeals/{appeal_id}")
    def get_appeal(appeal_id: int, identity: dict = Depends(resolve_actor),
                   session: Session = Depends(get_session)):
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
                    "release_id": item["release"].id,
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

    @app.get("/rules/candidates")
    def rules_candidates(identity: dict = Depends(resolve_actor),
                         session: Session = Depends(get_session)):
        """待人工确认的候选规则（FR-RULE-02 / PRD 9.5 S8）。

        演示工作台靠它把「候选 → 三方确认 → 发布 → 参与判定」这条治理链
        走通；没有它，规则台账页只能回滚、不能发布。
        """
        from .models import RuleCandidate
        from .rules import confirmations_for, required_confirmer_roles

        rows = session.scalars(
            select(RuleCandidate).order_by(RuleCandidate.id)
        ).all()
        out: list[dict[str, Any]] = []
        for candidate in rows:
            required = list(required_confirmer_roles(candidate))
            agreed = {
                row.role for row in confirmations_for(session, candidate)
                if row.conclusion == "agree"
            }
            pending = [role for role in required if role not in agreed]
            out.append({
                "rule_code": candidate.rule_code,
                "rule_name": candidate.rule_name,
                "namespace": candidate.namespace or "CN",
                "family": candidate.rule_family,
                "classification": candidate.classification,
                "status": candidate.status,
                "region_code": candidate.region_code,
                "binding_ok": bool(candidate.binding_ok),
                "boundary_flag": bool(candidate.boundary_flag),
                "source_clause_text": candidate.source_clause_text,
                "dsl": candidate.dsl_json,
                "required_roles": required,
                "agreed_roles": sorted(agreed),
                "pending_roles": pending,
                "confirmed": not pending,
            })
        return {"count": len(out), "candidates": out}

    @app.post("/rules/{rule_code}/confirm")
    def confirm_rule_endpoint(rule_code: str, payload: RuleConfirmIn,
                              identity: dict = Depends(resolve_actor),
                              session: Session = Depends(get_session)):
        """人工确认一条候选规则（三方确认，PRD 9.5 S8）。

        角色由服务端从**资格表**推出：自称的角色一律拒绝。
        """
        from .models import RuleCandidate
        from .rules import confirm

        if payload.role not in identity["roles"]:
            raise HTTPException(status_code=403, detail={
                "detail": f"你未登记「{payload.role}」角色，不得以该角色确认规则"
                           f"（当前角色：{'/'.join(identity['roles']) or '（无）'}）"})
        stmt = select(RuleCandidate).where(RuleCandidate.rule_code == rule_code)
        if payload.namespace and payload.namespace != "CN":
            stmt = stmt.where(RuleCandidate.namespace == payload.namespace)
        candidates = list(session.scalars(stmt.order_by(RuleCandidate.id)).all())
        if not candidates:
            raise HTTPException(status_code=404, detail={
                "detail": f"规则号 {rule_code} 没有对应的候选规则"})
        if len(candidates) > 1:
            raise HTTPException(status_code=409, detail={
                "detail": (f"规则号 {rule_code} 在多个命名空间下都有候选，"
                           "请指明 namespace")})
        result = confirm(
            session, candidates[0], reviewer=identity["actor"], role=payload.role,
            note=payload.note, conclusion=payload.conclusion,
        )
        return result

    @app.get("/rules/conflicts")
    def rules_conflicts(session: Session = Depends(get_session)):
        """属地增补规则与国家规则的覆盖冲突（FR-RULE-05）。"""
        from .rules import detect_local_conflicts

        conflicts = detect_local_conflicts(session)
        return {
            "count": len(conflicts),
            "conflicts": conflicts,
            "note": "属地优先是无条件覆盖关系；priority 只用于同属地内排序（R10-S6）",
        }

    @app.post("/rules/{rule_code}/release")
    def release_rule_endpoint(rule_code: str, payload: RuleReleaseIn,
                               identity: dict = Depends(resolve_actor),
                               session: Session = Depends(get_session)):
        """发布 / 灰度一条已确认的候选规则。

        只有**规则维护岗**可以发布：发布权与签核权必须分开（R10-B1）。
        """
        from .rules import release_rule

        _require_role(identity, ROLE_RULE_MAINTAINER)
        effective_from = None
        if payload.effective_from:
            from .catalog.importer import _parse_date

            effective_from = _parse_date(payload.effective_from)
            if effective_from is None:
                raise HTTPException(status_code=422, detail={
                    "detail": f"生效日期无法解析：{payload.effective_from!r}"})
        result = release_rule(
            session,
            rule_code=rule_code,
            namespace=payload.namespace,
            scope_type=payload.scope_type,
            scope_value=payload.scope_value,
            effective_from=effective_from,
            released_by=identity["actor"],
            version=payload.version,
            actor_roles=list(identity["roles"]),
        )
        return _gate_response(result)

    @app.post("/rules/releases/{release_id}/rollback")
    def rollback_rule_endpoint(release_id: int, payload: ReasonIn,
                               identity: dict = Depends(resolve_actor),
                               session: Session = Depends(get_session)):
        """回滚一条发布（FR-RULE-04）。"""
        from .rules import rollback_release

        _require_role(identity, ROLE_RULE_MAINTAINER)
        result = rollback_release(session, release_id=release_id, reason=payload.reason)
        return _gate_response(result)


    # ---------- 影子运行 / 看板 / 回放（R10-S9：这些能力此前"到库为止"）----------

    @app.get("/rules/board")
    def rules_board(identity: dict = Depends(resolve_actor),
                    session: Session = Depends(get_session)):
        """规则迭代看板（FR-APPEAL-05）。"""
        from .rules import rule_iteration_board

        return rule_iteration_board(session)

    @app.get("/rules/false-positives")
    def rules_false_positives(threshold: float = 0.3, min_samples: int = 3,
                              identity: dict = Depends(resolve_actor),
                              session: Session = Depends(get_session)):
        """疑似误报规则清单（FR-RULE-06）。"""
        from .rules import suspected_false_positives

        return {"rules": suspected_false_positives(
            session, threshold=threshold, min_samples=min_samples)}

    @app.post("/shadow/run")
    def shadow_run(payload: CaseIn, identity: dict = Depends(resolve_actor),
                   session: Session = Depends(get_session)):
        """影子运行一次。**必须带身份**：它会写命中记录（RuleHit）。

        只记录命中、不干预判定；命中分布是规则迭代看板与疑似误报清单的输入。
        """
        from .evaluation import run_shadow

        case = payload.model_dump()
        extra_fields = dict(payload.model_extra or {})
        if extra_fields:
            case["extra_fields"] = extra_fields
        return run_shadow(session, case)

    @app.post("/shadow/run/case/{case_id}")
    def shadow_run_case(case_id: str, identity: dict = Depends(resolve_actor),
                        session: Session = Depends(get_session)):
        """对**已受理**的案件跑一次影子（用受理时固化的原始材料）。

        影子运行需要完整案件（费用明细 / 处方 / 诊断），而列表接口不返回这些；
        这里从卷宗快照 `raw_json` 里取 —— 与 FR-GATE-04「按受理时点重建」同源。
        """
        import json as _json

        from .evaluation import run_shadow
        from .models import CaseRecord

        record = session.scalars(
            select(CaseRecord).where(CaseRecord.case_id == case_id)
        ).first()
        if record is None:
            raise HTTPException(status_code=404, detail={
                "detail": f"案件 {case_id} 不存在"})
        try:
            raw = _json.loads(record.raw_json or "{}")
        except ValueError:
            raw = {}
        if not raw:
            raise HTTPException(status_code=409, detail={
                "detail": f"案件 {case_id} 没有受理时的原始材料快照，无法跑影子"})
        return run_shadow(session, raw, case_id=case_id)

    @app.get("/shadow/summary")
    def shadow_summary_endpoint(identity: dict = Depends(resolve_actor),
                                session: Session = Depends(get_session)):
        """影子运行汇总（命中分布与差异统计）。"""
        from .evaluation import shadow_summary

        return shadow_summary(session)

    @app.get("/cases/{case_id}/notifications")
    def case_notifications(case_id: str, identity: dict = Depends(resolve_actor),
                           session: Session = Depends(get_session)):
        """某案件的通知清单（FR-GATE-02 双向提醒）—— 案件敏感面，凭证必填（R12-Z-5''）。"""
        from .orchestration.signoff import notifications_for

        return {"case_id": case_id, "notifications": notifications_for(session, case_id)}

    @app.post("/cases/{case_id}/replay")
    def replay_case_endpoint(case_id: str, identity: dict = Depends(resolve_actor),
                             session: Session = Depends(get_session)):
        """按任意时点重建当时的规则版本、目录版本与签核轨迹（FR-GATE-04）。"""
        from .orchestration.signoff import replay_case

        return replay_case(session, case_id)

    @app.post("/evaluation/offline")
    def evaluation_offline(identity: dict = Depends(resolve_actor),
                           session: Session = Depends(get_session)):
        from .evaluation import build_evaluation_set, run_offline_evaluation

        samples = build_evaluation_set(session)
        return run_offline_evaluation(session, samples)

    @app.post("/evaluation/adversarial")
    def evaluation_adversarial(payload: CaseIn,
                               identity: dict = Depends(resolve_actor)):
        from pathlib import Path as _Path

        from .evaluation import run_adversarial_suite

        src_root = _Path(__file__).resolve().parents[3]
        case = payload.model_dump()
        # 未声明字段**不混进**案件本体（R10-S20）：此前 `case.update(model_extra)`
        # 让调用方传的任意字段原样落进 case_record.raw_json（证据包第一层 + 回放）。
        # 现在单独收进 `extra_fields`，既保留原始材料，又不会与声明字段混淆。
        extra_fields = dict(payload.model_extra or {})
        if extra_fields:
            case["extra_fields"] = extra_fields
        with session_scope() as session:
            return run_adversarial_suite(session, case, src_root=src_root)

    # ---------- 演示工作台（静态页，零构建 / 零 npm / 离线可用）----------

    # api.py 在 medgate/src/medgate/ 下，webui 与它同级
    web_root = Path(__file__).resolve().parent / "webui"
    if web_root.is_dir():
        app.mount("/console", StaticFiles(directory=str(web_root), html=True),
                  name="console")

        @app.get("/", include_in_schema=False)
        def console_root():
            return RedirectResponse("/console/")

    # **CSP 头**（R12-S-24'）：此前 /console/ 的响应**没有**
    # content-security-policy —— 前端页面能被注入的 `<script>` 直接执行。
    # 演示工作台是零构建的静态页，不需要 unsafe-eval；
    # 样式用了内联 style 属性（布局用），故 style-src 放宽到 'unsafe-inline'，
    # 但 **script-src 严格禁止 inline** —— 前端所有脚本都是外链 ES module。
    @app.middleware("http")
    async def _content_security_policy(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/console"):
            response.headers.setdefault(
                "content-security-policy",
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "font-src 'self'; "
                "connect-src 'self'; "
                "object-src 'none'; "
                "base-uri 'none'; "
                "form-action 'self'; "
                "frame-ancestors 'none'",
            )
        return response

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


def _require_role(identity: dict[str, Any], role: str) -> str:
    """要求当前账户具备指定角色，否则 403（RB-9 / R10-B7）。"""
    roles = identity.get("roles") or []
    if role not in roles:
        raise HTTPException(status_code=403, detail={
            "detail": f"该操作要求角色「{role}」，"
                      f"当前账户登记角色为 {'/'.join(roles) or '（无）'}"})
    return role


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
