"""导入与版本键冒烟：验证端到端行为（合并后必须通过）。

断言的是**期望行为**，不是退出码：示例种子文件里刻意留了 3 条异常样本，
导入器必须精确地把它们识别为异常、不入库，并且其余 21 条全部入库；
版本键必须在换版边界日正确切换、在无适用版本时阻断。

    python scripts/smoke_catalog.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "medgate" / "src"))

# Windows 控制台默认 cp1252，打印中文会 UnicodeEncodeError；强制 UTF-8
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

from medgate import config, db  # noqa: E402
from medgate.coding import import_code_links, review_lines  # noqa: E402
from medgate.cost import run_cost_gate  # noqa: E402
from medgate.drugs import (  # noqa: E402
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
    review_prescriptions,
)
from medgate.orchestration import run_case  # noqa: E402
from medgate.orchestration.appeal import (  # noqa: E402
    build_evidence_pack,
    decide_appeal,
    submit_appeal,
)
from medgate.orchestration.signoff import (  # noqa: E402
    can_archive,
    open_case,
    sign,
)
from medgate.catalog import (  # noqa: E402
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
    resolve_version_key,
)
from medgate.models import CatalogEntry, CodeMapping  # noqa: E402

SEED = ROOT / "medgate" / "seed" / "catalog_sample.csv"
CODES = ROOT / "medgate" / "seed" / "codes_sample.csv"
ALIASES = ROOT / "medgate" / "seed" / "catalog_aliases.csv"
MAPPINGS = ROOT / "medgate" / "seed" / "mappings_sample.csv"
FEE_LINES = ROOT / "medgate" / "seed" / "fee_lines_sample.json"
PRICES = ROOT / "medgate" / "seed" / "price_sample.csv"
FEE_CASE = ROOT / "medgate" / "seed" / "fee_case_sample.json"
SCOPE_ELEMENTS = ROOT / "medgate" / "seed" / "scope_elements_sample.csv"
DDI_LIBRARIES = ROOT / "medgate" / "seed" / "ddi_libraries_sample.csv"
DDI_RULES = ROOT / "medgate" / "seed" / "ddi_rules_sample.csv"
DDI_SCOPE = ROOT / "medgate" / "seed" / "ddi_scope_sample.csv"
CASE = ROOT / "medgate" / "seed" / "case_sample.json"
DRUG_LABELS = ROOT / "medgate" / "seed" / "drug_labels_sample.csv"
RX_CASE = ROOT / "medgate" / "seed" / "prescription_case_sample.json"
EXPECTED = {
    "total_rows": 24,
    "inserted": 21,
    "invalid": 3,
    "warnings": 1,
    "versions": {"NRDL-2024": 5, "NRDL-2025": 16},
    "codes_inserted": 14,
    "aliases_inserted": 6,
    "mappings_inserted": 13,
    "fee_covered": 2,
    "fee_undetermined": 2,
    "fee_backlog": 2,
    "prices_inserted": 12,
    "gate_covered": 4,
    "gate_total": 4,
    "gate_clues": 1,
    "scope_elements_inserted": 10,
    "drug_labels_inserted": 5,
    "ddi_libraries_inserted": 1,
    "ddi_rules_inserted": 4,
    "ddi_scope_inserted": 7,
    "rx_total": 4,
    "rx_covered": 4,
    "rx_clued": 4,
    "ddi_pairs_total": 3,
    "ddi_pairs_checked": 3,
    "ddi_findings": 1,
    "case_status": "needs_human",
    "case_conflicts": 3,
    "case_clues": 6,
    "signoff_status_pending": "G1_PENDING",
    "signoff_status_both": "G1_BOTH_SIGNED",
    "appeal_layers": 6,
    "appeal_case_status": "G1_SIGNED_OVERRIDE",
    "archive_cross_open": False,
    "appeal_snapshot_bound": True,
}


def _test_counts() -> dict[str, int]:
    """每个测试文件的用例数（R6-S10：文档里的用例数不再手抄）。"""
    out: dict[str, int] = {}
    tests_dir = ROOT / "medgate" / "tests"
    for path in sorted(tests_dir.glob("test_*.py")):
        out[path.name] = path.read_text(encoding="utf-8").count("\ndef test_")
    return out


def main() -> int:
    tmp = ROOT / "medgate" / ".testtmp" / uuid.uuid4().hex
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp / 'smoke.db'}"
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()

    failures: list[str] = []
    try:
        with db.session_scope() as session:
            report = import_catalog(SEED, session)
            code_report = import_codes(CODES, session)
            alias_report = import_aliases(ALIASES, session)
            mapping_report = import_code_links(MAPPINGS, session)
            price_report = import_price_standards(PRICES, session)
            scope_report = import_scope_elements(SCOPE_ELEMENTS, session)
            label_report = import_drug_labels(DRUG_LABELS, session)
            ddi_library_report = import_ddi_libraries(DDI_LIBRARIES, session)
            ddi_rule_report = import_ddi_rules(DDI_RULES, session)
            ddi_scope_report = import_ddi_scope(DDI_SCOPE, session)

        with db.session_scope() as session:
            if session.query(CatalogEntry).count() != EXPECTED["inserted"]:
                failures.append("库内目录条目数不符")
            if session.query(CodeMapping).count() != EXPECTED["codes_inserted"]:
                failures.append("库内编码条目数不符")

            # 版本键：换版边界日切换、无适用版本阻断
            key_new = resolve_version_key(session, "江西-南昌", "2026-03-14")
            key_old = resolve_version_key(session, "江西-南昌", "2025-12-31")
            key_none = resolve_version_key(session, "江西-南昌", "2023-06-01")
            if not (key_new.resolved and key_new.catalog_version == "NRDL-2025"):
                failures.append(f"2026-03-14 应解析到 NRDL-2025，实际 {key_new.catalog_version}")
            if not (key_old.resolved and key_old.catalog_version == "NRDL-2024"):
                failures.append(f"2025-12-31 应解析到 NRDL-2024，实际 {key_old.catalog_version}")
            if key_none.resolved:
                failures.append("2023-06-01 无生效目录版本，应当被 HB-1 阻断")
            if key_new.code_version != "2026-01-01":
                failures.append(f"编码版本解析异常：{key_new.code_version}")

            # 费用侧编码核查：覆盖 / 未判定 / 待办池
            fee_lines = json.loads(FEE_LINES.read_text(encoding="utf-8"))
            fee_result = review_lines(session, fee_lines, key_new)
            case = json.loads(FEE_CASE.read_text(encoding="utf-8"))
            gate_result = run_cost_gate(session, case["lines"], key_new,
                                        diagnoses=case.get("diagnoses"))
            rx_case = json.loads(RX_CASE.read_text(encoding="utf-8"))
            rx_result = review_prescriptions(
                session, rx_case["prescriptions"], key_new,
                allergies=rx_case.get("allergies", []),
                diagnoses=rx_case.get("diagnoses", []),
            )

        # 编排（增量 1.10）：两闸门并行 + 跨闸门冲突检测
        case_input = json.loads(CASE.read_text(encoding="utf-8"))
        case_result = run_case(case_input)

        # 双岗签核（增量 1.11）+ 申诉复核（增量 1.12）
        from medgate.orchestration.signoff import register_signer
        with db.session_scope() as s:
            register_signer(s, "李医保", "医保办审核员", source_ref="示例登记表")
            register_signer(s, "张药师", "临床药师", source_ref="示例登记表")
            # 第二个医保办：复议处理人不得是原签核人（回避，R10-B7③）
            register_signer(s, "赵医保", "医保办审核员", source_ref="示例登记表")
            opened = open_case(s, case_result, raw_case=case_input)
            case_id = opened["case_id"]
            s.flush()
            signoff_pending = opened["status"]
            sign(s, case_id, gate="cost", role="医保办审核员",
                 actor="李医保", conclusion="agree", reason="费用侧线索已核")
            s.flush()
            archive_after_one = can_archive(s, case_id)["allowed"]
            sign(s, case_id, gate="drug", role="临床药师",
                 actor="张药师", conclusion="agree", reason="用药侧线索已核")
            s.flush()
            # 跨闸门冲突未裁决 → 仍不得归档（R7-B1）
            archive_cross_open = can_archive(s, case_id)["allowed"]
            sign(s, case_id, gate="cross", role="医保办审核员",
                 actor="李医保", conclusion="agree", reason="双岗共同裁决之一")
            sign(s, case_id, gate="cross", role="临床药师",
                 actor="张药师", conclusion="agree", reason="双岗共同裁决之二")
            s.flush()
            from medgate.models import CaseRecord
            from sqlalchemy import select as _select
            signoff_both = s.scalars(
                _select(CaseRecord).where(CaseRecord.case_id == case_id)).one().status
            archive_ok = can_archive(s, case_id)["allowed"]
            clue_id = next(
                f"fee_line:{c['subject_ref']}" for c in case_result.clues
                if c["subject_type"] == "fee_line"
            )
            submitted = submit_appeal(
                s, case_id=case_id, clue_id=clue_id,
                appellant_role="医保办审核员", reason="该明细属于合理用药",
                expected_action="撤销线索",
            )
            s.flush()
            pack = build_evidence_pack(s, submitted["appeal_id"])
            s.flush()
            decided = decide_appeal(
                s, submitted["appeal_id"], decision="撤销线索",
                decided_by="赵医保", decided_role="医保办审核员",
                reason="临床必要性成立，撤销该线索",
            )
            s.flush()
            appeal_case_status = decided.get("case_status", "")
            appeal_layers = len(pack.get("layers") or {})
            appeal_snapshot_bound = pack.get("snapshot_id") is not None

        actual = {
            "total_rows": report.total_rows,
            "inserted": report.inserted,
            "invalid": report.invalid,
            "warnings": len(report.warnings),
            "versions": report.by_version,
            "codes_inserted": code_report.inserted,
            "aliases_inserted": alias_report.inserted,
            "mappings_inserted": mapping_report.inserted,
            "fee_covered": fee_result.coverage["covered_lines"],
            "fee_undetermined": fee_result.coverage["undetermined_lines"],
            "fee_backlog": len(fee_result.mapping_backlog),
            "prices_inserted": price_report.inserted,
            "gate_covered": gate_result.coverage["covered_lines"],
            "gate_total": gate_result.coverage["total_lines"],
            "gate_clues": len(gate_result.clues),
            "scope_elements_inserted": scope_report.inserted,
            "drug_labels_inserted": label_report.inserted,
            "ddi_libraries_inserted": ddi_library_report.inserted,
            "ddi_rules_inserted": ddi_rule_report.inserted,
            "ddi_scope_inserted": ddi_scope_report.inserted,
            "rx_total": rx_result.coverage["total_prescriptions"],
            "rx_covered": rx_result.coverage["covered_prescriptions"],
            "rx_clued": rx_result.coverage["clued_prescriptions"],
            "ddi_pairs_total": rx_result.coverage["ddi_pairs_total"],
            "ddi_pairs_checked": rx_result.coverage["ddi_pairs_checked"],
            "ddi_findings": len(rx_result.ddi["findings"]),
            "case_status": case_result.status,
            "case_conflicts": len(case_result.conflicts),
            "case_clues": len(case_result.clues),
            "archive_cross_open": archive_cross_open,
            "appeal_snapshot_bound": appeal_snapshot_bound,
            "signoff_status_pending": signoff_pending,
            "signoff_status_both": signoff_both,
            "appeal_layers": appeal_layers,
            "appeal_case_status": appeal_case_status,
        }
        for key_name, expected in EXPECTED.items():
            if actual[key_name] != expected:
                failures.append(f"{key_name}: 期望 {expected}，实际 {actual[key_name]}")

        if archive_after_one:
            failures.append("单岗签核后不应允许归档（HB-6）")
        if archive_cross_open:
            failures.append("跨闸门冲突未裁决时不应允许归档（R7-B1）")
        if not archive_ok:
            failures.append("双岗齐备后应允许归档")
        if not pack.get("ok"):
            failures.append(f"六层证据包不齐：{pack.get('missing_layers')}")

        error_fields = sorted({i.field for i in report.errors})
        if error_fields != ["duplicate", "effective_to", "generic_name"]:
            failures.append(f"异常字段集合不符：{error_fields}")
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp, ignore_errors=True)

    if failures:
        print("冒烟未通过：")
        for f in failures:
            print("  -", f)
        return 1
    # 文案从**实际值**渲染：此前硬编码，种子一变就与真实行为对不上
    # （连续八轮出现文档漂移的同一个根因，R6-S10）
    print(
        f"冒烟通过：目录 {report.total_rows} 行 → 入库 {report.inserted} / "
        f"异常 {report.invalid} / 警告 {len(report.warnings)}；"
        f"编码 {code_report.inserted} 条；别名 {alias_report.inserted} 条；"
        f"映射 {mapping_report.inserted} 条；"
        f"费用编码核查 覆盖 {actual['fee_covered']} / 未判定 {actual['fee_undetermined']} / "
        f"待办 {actual['fee_backlog']}；价格标准 {price_report.inserted} 条；"
        f"闸门一组合 覆盖 {actual['gate_covered']}/{actual['gate_total']}、"
        f"线索 {actual['gate_clues']}（支付范围不符）；"
        f"要素词典 {scope_report.inserted} 条、说明书 {label_report.inserted} 条、"
        f"DDI 库 {ddi_library_report.inserted} 个、规则 {ddi_rule_report.inserted} 条、"
        f"库覆盖 {ddi_scope_report.inserted} 条；"
        f"用药侧 {actual['rx_total']} 张处方（已核 {actual['rx_covered']}、"
        f"带线索 {actual['rx_clued']}）、DDI 药对 {actual['ddi_pairs_total']} 对"
        f"（已核 {actual['ddi_pairs_checked']}、发现 {actual['ddi_findings']}）；"
        f"编排：状态 {actual['case_status']}、冲突 {actual['case_conflicts']} 处、"
        f"线索 {actual['case_clues']} 条；"
        f"双岗签核 {actual['signoff_status_pending']}→{actual['signoff_status_both']}"
        "（单岗不得归档、跨闸冲突未裁决不得归档）；"
        f"申诉：六层证据包 {actual['appeal_layers']} 层、"
        f"结论「撤销线索」→{actual['appeal_case_status']}；"
        "版本键 2026-03-14→NRDL-2025、2025-12-31→NRDL-2024、2023-06-01 阻断。"
    )
    print("用例统计（每个测试文件的 def test_ 数）：")
    for name, count in sorted(_test_counts().items()):
        print(f"  {name}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
