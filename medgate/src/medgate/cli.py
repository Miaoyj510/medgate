"""命令行入口。

    python -m medgate.cli init-db
    python -m medgate.cli import-catalog --file seed/catalog_sample.csv
    python -m medgate.cli import-aliases --file seed/catalog_aliases.csv
    python -m medgate.cli catalog-stats
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import case, func, select

from .catalog import import_aliases, import_catalog
from .config import get_settings
from .db import init_db, session_scope
from .logging_setup import setup_logging
from .models import CatalogAlias, CatalogEntry


def _cmd_init_db(args: argparse.Namespace) -> int:
    init_db()
    print("已建表。")
    return 0


def _cmd_import_catalog(args: argparse.Namespace) -> int:
    with session_scope() as session:
        report = import_catalog(
            args.file,
            session,
            default_version=args.version,
            default_effective_from=args.effective_from,
            default_effective_to=args.effective_to,
        )
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.ok else 1


def _cmd_import_aliases(args: argparse.Namespace) -> int:
    with session_scope() as session:
        report = import_aliases(args.file, session)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.ok else 1


def _cmd_import_codes(args: argparse.Namespace) -> int:
    from .catalog import import_codes

    with session_scope() as session:
        report = import_codes(args.file, session)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.ok else 1


def _cmd_resolve_version(args: argparse.Namespace) -> int:
    """解析版本键（省份 × 就诊日期 × 年度）；解析不唯一即 HB-1 硬阻断。"""
    from .catalog import resolve_version_key

    with session_scope() as session:
        key = resolve_version_key(session, args.region, args.date)
    if args.json:
        print(json.dumps(key.to_dict(), ensure_ascii=False, indent=2))
    else:
        for name, value in key.to_dict().items():
            print(f"{name}: {value}")
    if not key.resolved:
        print("结论：版本未唯一解析，已按 HB-1 阻断（不得取最新兜底）", file=sys.stderr)
        return 1
    return 0


def _cmd_import_mappings(args: argparse.Namespace) -> int:
    from .coding import import_code_links

    with session_scope() as session:
        report = import_code_links(args.file, session)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.ok else 1


def _cmd_review_codes(args: argparse.Namespace) -> int:
    """费用明细的编码有效性核查（增量 1.5）。"""
    from .coding import review_fee_lines
    from .catalog import resolve_version_key

    lines = json.loads(Path(args.file).read_text(encoding="utf-8"))
    with session_scope() as session:
        key = resolve_version_key(session, args.region, args.date)
        if not key.resolved:
            print(f"版本未唯一解析，已按 HB-1 阻断：{key.blocked_reason}", file=sys.stderr)
            return 1
        result = review_fee_lines(session, lines, key)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    # 有未判定条目时以非零退出，便于脚本判断
    return 0 if result.coverage.get("undetermined_lines", 0) == 0 else 1


def _cmd_import_prices(args: argparse.Namespace) -> int:
    from .catalog import import_price_standards

    with session_scope() as session:
        report = import_price_standards(args.file, session)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if report.ok else 1


def _cmd_review_fee(args: argparse.Namespace) -> int:
    """费用侧（闸门一）整体核对：编码 + 支付范围 + 限价。"""
    from .cost import run_cost_gate
    from .catalog import resolve_version_key

    case = json.loads(Path(args.file).read_text(encoding="utf-8"))
    region = args.region or case.get("region")
    service_date = args.date or case.get("service_date")
    if not region or not service_date:
        # 示例值只放在 seed 文件里，CLI 不替业务件补参保地与服务日期（R4-B8）
        print("错误：业务件必须自带参保地（region）与服务日期（service_date），CLI 不做默认值",
              file=sys.stderr)
        return 1
    with session_scope() as session:
        key = resolve_version_key(session, region, service_date)
        if not key.resolved:
            print(f"版本未唯一解析，已按 HB-1 阻断：{key.blocked_reason}", file=sys.stderr)
            return 1
        result = run_cost_gate(session, case.get("lines", []), key,
                               diagnoses=case.get("diagnoses"))
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.coverage.get("undetermined_lines", 0) == 0 else 1


def _cmd_import_scope_elements(args: argparse.Namespace) -> int:
    from .catalog import import_scope_elements

    with session_scope() as session:
        report = import_scope_elements(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_import_labels(args: argparse.Namespace) -> int:
    from .drugs import import_drug_labels

    with session_scope() as session:
        report = import_drug_labels(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_import_ddi_rules(args: argparse.Namespace) -> int:
    """导入 DDI 药品对规则（增量 1.9）。"""
    from .drugs import import_ddi_rules

    with session_scope() as session:
        report = import_ddi_rules(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_import_ddi_libraries(args: argparse.Namespace) -> int:
    """导入 DDI 库版本元信息（优先级 / 生效区间）。"""
    from .drugs import import_ddi_libraries

    with session_scope() as session:
        report = import_ddi_libraries(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_import_ddi_scope(args: argparse.Namespace) -> int:
    """导入 DDI 库覆盖范围（增量 1.9）。"""
    from .drugs import import_ddi_scope

    with session_scope() as session:
        report = import_ddi_scope(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_review_case(args: argparse.Namespace) -> int:
    """双闸门编排（增量 1.10）：并行核对 + 跨闸门冲突检测。

    同时把案件与 handoff 快照**落库**，让后续的 `case-status` / `sign` /
    `appeal-*` 能接上同一件——不落库的话这些命令永远是"案件不存在"。
    加 `--no-persist` 可以只看结果不写卷宗。
    """
    from .orchestration import run_case
    from .orchestration.signoff import open_case

    case = json.loads(Path(args.file).read_text(encoding="utf-8"))
    result = run_case(case, parallel=not args.sequential)
    payload = result.to_dict()
    if not args.no_persist:
        with session_scope() as session:
            opened = open_case(session, result, raw_case=case)
        payload["persist"] = opened
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if result.status == "blocked":
        return 2
    return 0 if not result.coverage.get("conflict_count") else 1


def _cmd_sign(args: argparse.Namespace) -> int:
    """双岗签核（增量 1.11）。"""
    from .orchestration.signoff import sign

    with session_scope() as session:
        result = sign(
            session, args.case,
            gate=args.gate, role=args.role, actor=args.actor,
            conclusion=args.conclusion, reason=args.reason,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _cmd_case_status(args) -> int:
    """案件状态、双岗签核情况与待办。"""
    from .orchestration.signoff import case_status

    with session_scope() as session:
        result = case_status(session, args.case)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("found") else 1


def _cmd_appeal_submit(args) -> int:
    """发起申诉（增量 1.12，PRD 8.9 A1）。"""
    from .orchestration.appeal import submit_appeal

    with session_scope() as session:
        result = submit_appeal(
            session, case_id=args.case, clue_id=args.clue,
            appellant_role=args.role, reason=args.reason,
            expected_action=args.action,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _cmd_appeal_pack(args) -> int:
    """组装六层证据包（PRD 8.9 A3）。"""
    from .orchestration.appeal import build_evidence_pack

    with session_scope() as session:
        result = build_evidence_pack(session, args.appeal)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _cmd_appeal_decide(args) -> int:
    """复议签核并分类结论（PRD 8.9 A4/A5）。"""
    from .orchestration.appeal import decide_appeal

    with session_scope() as session:
        result = decide_appeal(
            session, args.appeal, decision=args.decision,
            decided_by=args.actor, decided_role=args.role, reason=args.reason,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _cmd_import_signers(args: argparse.Namespace) -> int:
    """从登记表批量导入签核人资格（运维侧初始化）。

    服务面**故意不提供** `POST /signers`：权限模型接入前，
    开一个无鉴权的资格写入接口等于让任何人都能自造签核资格。
    资格只能由库外（本命令或种子灌入）供给。
    """
    from .orchestration.signoff import import_signers

    with session_scope() as session:
        report = import_signers(args.file, session)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json
          else report.to_text())
    return 0 if report.ok else 1


def _cmd_register_signer(args: argparse.Namespace) -> int:
    """登记签核人资格（HB-9「含代签」的前置，权限模型接入前的唯一入口）。

    未登记的账户签核会被直接拒绝；同一自然人签满两岗也会被拦下。
    """
    from .orchestration.signoff import register_signer

    with session_scope() as session:
        result = register_signer(session, args.actor, args.role, source_ref=args.source)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


def _cmd_review_prescriptions(args: argparse.Namespace) -> int:
    """用药侧（闸门二）核查：禁忌 / 剂量 / 黑框警告 / 适应症候选。"""
    from .drugs import review_prescriptions
    from .catalog import resolve_version_key

    case = json.loads(Path(args.file).read_text(encoding="utf-8"))
    region = args.region or case.get("region")
    service_date = args.date or case.get("service_date")
    if not region or not service_date:
        print("错误：业务件必须自带参保地（region）与服务日期（service_date），CLI 不做默认值",
              file=sys.stderr)
        return 1
    with session_scope() as session:
        key = resolve_version_key(session, region, service_date)
        if not key.resolved:
            print(f"版本未唯一解析，已按 HB-1 阻断：{key.blocked_reason}", file=sys.stderr)
            return 1
        result = review_prescriptions(
            session, case.get("prescriptions", []), key,
            allergies=case.get("allergies", []),
            diagnoses=case.get("diagnoses", []),
        )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0 if result.coverage.get("undetermined_prescriptions", 0) == 0 else 1


def _cmd_extract_elements(args: argparse.Namespace) -> int:
    """要素抽取（增量 1.19）：只抽要素，不做判定。

    模型未启用（LLM_MODE=stub 或没配 API Key）时按 DG-10 走纯规则模式，
    本命令直接打印降级说明并返回非零 —— 不假装抽过。
    """
    from .orchestration.intake import run_intake

    material = Path(args.file).read_text(encoding="utf-8")
    case_id = args.case_id
    with session_scope() as session:
        result = run_intake(
            {"raw_material": material},
            session=session,
            case_id=case_id,
        )
    body = result.to_dict()
    print(json.dumps(body, ensure_ascii=False, indent=2))
    status = (body.get("extraction") or {}).get("status")
    if status in ("disabled", "failed"):
        return 1
    if status == "degraded":
        return 2
    return 0


def _cmd_query_catalog(args: argparse.Namespace) -> int:
    """目录确定性查询（精确匹配 / 候选集 / 未判定原因）。"""
    from .catalog import query_catalog, resolve_version_key

    with session_scope() as session:
        key = resolve_version_key(session, args.region, args.date)
        if not key.resolved:
            print(f"版本未唯一解析，已按 HB-1 阻断：{key.blocked_reason}", file=sys.stderr)
            return 1
        result = query_catalog(session, name=args.name, spec=args.spec,
                               purpose=args.purpose, version_key=key)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        for name, value in result.to_dict().items():
            print(f"{name}: {value}")
    # 未命中或只有候选集 → 未判定，退出码 1
    return 0 if result.found else 1


def _cmd_catalog_stats(args: argparse.Namespace) -> int:
    with session_scope() as session:
        rows = session.execute(
            select(
                CatalogEntry.catalog_version,
                func.count(CatalogEntry.id),
                func.coalesce(func.sum(case((CatalogEntry.price_public.is_(False), 1), else_=0)), 0),
            ).group_by(CatalogEntry.catalog_version)
        ).all()
        alias_count = session.scalar(select(func.count(CatalogAlias.id)))
    print(f"别名条目：{alias_count}")
    print("目录版本 | 条目数 | 限价不公开条数")
    for version, total, not_public in rows:
        print(f"{version} | {total} | {not_public or 0}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="medgate", description="MedGate 双闸门平台 CLI")
    parser.add_argument("--log-level", default=None, help="覆盖 LOG_LEVEL")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="建表").set_defaults(func=_cmd_init_db)

    p = sub.add_parser("import-catalog", help="导入医保目录")
    p.add_argument("--file", required=True)
    p.add_argument("--version", default=None, help="文件缺目录版本列时使用")
    p.add_argument("--effective-from", default=None)
    p.add_argument("--effective-to", default=None)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_catalog)

    p = sub.add_parser("import-aliases", help="导入名称别名")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_aliases)

    sub.add_parser("catalog-stats", help="目录统计").set_defaults(func=_cmd_catalog_stats)

    p = sub.add_parser("import-codes", help="导入医保编码库")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_codes)

    p = sub.add_parser("import-mappings", help="导入院内码 ↔ 医保码映射")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_mappings)

    p = sub.add_parser("review-codes", help="费用明细编码有效性核查")
    p.add_argument("--file", required=True, help="费用明细 JSON")
    p.add_argument("--region", default="江西-南昌")
    p.add_argument("--date", default="2026-03-14")
    p.set_defaults(func=_cmd_review_codes)

    p = sub.add_parser("import-prices", help="导入价格标准")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_prices)

    p = sub.add_parser("review-fee", help="费用侧核对（编码 + 支付范围 + 限价）")
    p.add_argument("--file", required=True, help="案件 JSON（含 lines 与 diagnoses）")
    p.add_argument("--region", default=None)
    p.add_argument("--date", default=None)
    p.set_defaults(func=_cmd_review_fee)

    p = sub.add_parser("import-scope-elements", help="导入限定支付范围要素词典")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_scope_elements)

    p = sub.add_parser("import-labels", help="导入药品说明书结构化字段")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_labels)

    p = sub.add_parser("import-ddi-libraries", help="导入 DDI 库版本元信息（优先级）")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_ddi_libraries)

    p = sub.add_parser("import-ddi-rules", help="导入 DDI 药品对规则")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_ddi_rules)

    p = sub.add_parser("import-ddi-scope", help="导入 DDI 库覆盖范围")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_ddi_scope)

    p = sub.add_parser("review-case", help="双闸门编排核对（并行 + 冲突检测）")
    p.add_argument("--file", required=True, help="案件 JSON（含 lines / prescriptions）")
    p.add_argument("--sequential", action="store_true", help="串行执行两闸门（调试用）")
    p.add_argument("--no-persist", action="store_true",
                   help="只出结果，不写案件卷宗（默认会落库供签核与申诉使用）")
    p.set_defaults(func=_cmd_review_case)

    p = sub.add_parser("sign", help="双岗签核（费用侧医保办 / 用药侧药师）")
    p.add_argument("--case", required=True)
    p.add_argument("--gate", required=True, choices=["cost", "drug", "cross"],
                   help="cost=费用侧（医保办）drug=用药侧（药师）"
                        "cross=跨闸门冲突裁决（两岗各签一次才算裁决完成）")
    p.add_argument("--role", required=True, help="签核角色：医保办审核员 / 临床药师")
    p.add_argument("--actor", required=True, help="签核人")
    p.add_argument("--conclusion", required=True, choices=["agree", "reject", "escalate"])
    p.add_argument("--reason", required=True, help="签核理由（必填）")
    p.set_defaults(func=_cmd_sign)

    p = sub.add_parser("import-signers", help="批量导入签核人资格登记表")
    p.add_argument("--file", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_import_signers)

    p = sub.add_parser("register-signer", help="登记签核人资格（签核前置）")
    p.add_argument("--actor", required=True, help="签核人")
    p.add_argument("--role", required=True, help="角色：医保办审核员 / 临床药师")
    p.add_argument("--source", default=None, help="资格来源说明")
    p.set_defaults(func=_cmd_register_signer)

    p = sub.add_parser("case-status", help="案件状态与双岗待办")
    p.add_argument("--case", required=True)
    p.set_defaults(func=_cmd_case_status)

    p = sub.add_parser("appeal-submit", help="对某条线索发起申诉")
    p.add_argument("--case", required=True)
    p.add_argument("--clue", required=True, help="线索 ID，如 fee_line:L1")
    p.add_argument("--role", required=True, help="申诉人角色")
    p.add_argument("--reason", required=True)
    p.add_argument("--action", required=True, help="期望处置")
    p.set_defaults(func=_cmd_appeal_submit)

    p = sub.add_parser("appeal-pack", help="组装六层证据包")
    p.add_argument("--appeal", required=True, type=int)
    p.set_defaults(func=_cmd_appeal_pack)

    p = sub.add_parser("appeal-decide", help="复议签核并给出分类结论")
    p.add_argument("--appeal", required=True, type=int)
    p.add_argument("--decision", required=True,
                   choices=["维持", "撤销线索", "修正规则", "升级人工"])
    p.add_argument("--actor", required=True)
    p.add_argument("--role", required=True)
    p.add_argument("--reason", required=True)
    p.set_defaults(func=_cmd_appeal_decide)

    p = sub.add_parser("review-prescriptions", help="用药侧核查（禁忌/剂量/黑框/适应症候选）")
    p.add_argument("--file", required=True, help="案件 JSON（含 prescriptions）")
    p.add_argument("--region", default=None)
    p.add_argument("--date", default=None)
    p.set_defaults(func=_cmd_review_prescriptions)

    p = sub.add_parser("extract-elements",
                       help="要素抽取（只抽要素，不判定；模型未启用时报降级）")
    p.add_argument("--file", required=True, help="原始病程 / 处方文本文件")
    p.add_argument("--case-id", default=None)
    p.set_defaults(func=_cmd_extract_elements)

    p = sub.add_parser("query-catalog", help="目录确定性查询")
    p.add_argument("--name", required=True, help="通用名 / 商品名 / 院内名")
    p.add_argument("--spec", default=None, help="剂型规格")
    p.add_argument("--purpose", default="EXISTENCE",
                   help="EXISTENCE / REIMBURSEMENT_SCOPE / LIMIT_PRICE / CLASS")
    p.add_argument("--region", default="江西-南昌")
    p.add_argument("--date", default="2026-03-14")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_query_catalog)

    p = sub.add_parser("resolve-version", help="解析版本键（省份 × 就诊日期 × 年度）")
    p.add_argument("--region", default="江西-南昌", help="省份-统筹区")
    p.add_argument("--date", default="2026-03-14", help="就诊日期")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_resolve_version)
    return parser


def main(argv: list[str] | None = None) -> int:
    # 管道/重定向时按 UTF-8 输出，避免中文在非 GBK 控制台下乱码
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level or get_settings().log_level)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, UnicodeDecodeError) as exc:
        # 面向用户的干净错误，不抛 traceback（traceback 会带内部路径）（评审 S12）
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
