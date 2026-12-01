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
from medgate.coding import import_code_links, review_fee_lines  # noqa: E402
from medgate.cost import run_cost_gate  # noqa: E402
from medgate.drugs import import_drug_labels, review_prescriptions  # noqa: E402
from medgate.catalog import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
    resolve_version_key,
)  # noqa: E402
from medgate.models import CatalogEntry, CodeMapping  # noqa: E402

SEED = ROOT / "medgate" / "seed" / "catalog_sample.csv"
CODES = ROOT / "medgate" / "seed" / "codes_sample.csv"
ALIASES = ROOT / "medgate" / "seed" / "catalog_aliases.csv"
MAPPINGS = ROOT / "medgate" / "seed" / "mappings_sample.csv"
FEE_LINES = ROOT / "medgate" / "seed" / "fee_lines_sample.json"
PRICES = ROOT / "medgate" / "seed" / "price_sample.csv"
FEE_CASE = ROOT / "medgate" / "seed" / "fee_case_sample.json"
SCOPE_ELEMENTS = ROOT / "medgate" / "seed" / "scope_elements_sample.csv"
DRUG_LABELS = ROOT / "medgate" / "seed" / "drug_labels_sample.csv"
RX_CASE = ROOT / "medgate" / "seed" / "prescription_case_sample.json"
EXPECTED = {
    "total_rows": 24,
    "inserted": 21,
    "invalid": 3,
    "warnings": 1,
    "versions": {"NRDL-2024": 5, "NRDL-2025": 16},
    "codes_inserted": 11,
    "aliases_inserted": 6,
    "mappings_inserted": 12,
    "fee_covered": 2,
    "fee_undetermined": 2,
    "fee_backlog": 2,
    "prices_inserted": 12,
    "gate_covered": 3,
    "gate_total": 3,
    "gate_clues": 1,
    "scope_elements_inserted": 10,
    "drug_labels_inserted": 5,
    "rx_total": 3,
    "rx_covered": 3,
    "rx_clued": 3,
}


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
            fee_result = review_fee_lines(session, fee_lines, key_new)
            case = json.loads(FEE_CASE.read_text(encoding="utf-8"))
            gate_result = run_cost_gate(session, case["lines"], key_new,
                                        diagnoses=case.get("diagnoses"))
            rx_case = json.loads(RX_CASE.read_text(encoding="utf-8"))
            rx_result = review_prescriptions(
                session, rx_case["prescriptions"], key_new,
                allergies=rx_case.get("allergies", []),
                diagnoses=rx_case.get("diagnoses", []),
            )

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
            "rx_total": rx_result.coverage["total_prescriptions"],
            "rx_covered": rx_result.coverage["covered_prescriptions"],
            "rx_clued": rx_result.coverage["clued_prescriptions"],
        }
        for key_name, expected in EXPECTED.items():
            if actual[key_name] != expected:
                failures.append(f"{key_name}: 期望 {expected}，实际 {actual[key_name]}")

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
    print(
        "冒烟通过：目录 24 行 → 入库 21 / 异常 3 / 警告 1；"
        "编码 11 条；别名 6 条；映射 12 条；"
        "费用编码核查 覆盖 2 / 未判定 2 / 待办 2；价格标准 12 条；"
        "闸门一组合 覆盖 3/3、线索 1（支付范围不符）；"
        "要素词典 10 条、说明书 5 条、用药侧 3 张处方（已核 3、带线索 3）；"
        "版本键 2026-03-14→NRDL-2025、2025-12-31→NRDL-2024、2023-06-01 阻断。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
