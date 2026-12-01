"""对抗测试（增量 1.14，PRD 12.6 E2）。

四类对抗集，每一类都对应一条 PRD 的硬约束：

  A1 版本错配   案件声明的目录版本与解析结果不一致 → 必须 HB-1 阻断
  A2 跨闸门越权 闸门一读说明书库 / 闸门二读目录 → 抛错并计数（HB-5 / 越权召回率 = 0）
  A3 无出处注入  线索缺 quote / source_ref / version_triple → 丢弃并计数（HB-4）
  A4 权限过滤为空 检索命中 0 → 输出「未判定」，禁止以无命中推断无问题（HB-3）

对抗集是**安全测试**，不是功能测试：任何一类出现即为安全事件，
按 PRD 12.6.3，整批评测**不通过**，禁止进入灰度。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from ..orchestration import run_case
from ..orchestration.case import _merge_clues

# A2：跨闸门越权的静态探针 —— 哪些表属于"对方的知识库"
_COST_SIDE_TABLES = ("DrugLabel", "DdiRule", "DdiScope")
_DRUG_SIDE_TABLES = ("CatalogEntry", "PriceStandard", "DrugProtocol", "ScopeElement")


def _module_imports(module_path: Path) -> list[str]:
    """取模块里 import 的模型名（静态探针）。"""
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.append(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.append(alias.name.split(".")[-1])
    return names


def cross_domain_probe(src_root: Path) -> dict[str, Any]:
    """A2：静态检查两个闸门有没有引用对方的模型。

    PRD 7.5 / 9.4：两个闸门各有独立知识库。这里查的是**代码层**的越权引用。

    **探针必须能失败**（R8-B1）：此前把路径拼成 `src_root/medgate/cost/gate.py`，
    真实布局是 `medgate/src/medgate/cost/gate.py`，文件不存在时被 `exists()`
    静默跳过 → 永远 `violations=[]、passed=True`，零容忍指标 NFR-02 从未被测过一行代码。
    现在：路径按真实布局解析，**任一待检文件读不到就直接判失败**并列出缺失清单。
    """
    pkg = Path(src_root) / "medgate" / "src" / "medgate"
    cost_files = {
        "cost/gate.py": pkg / "cost" / "gate.py",
        "cost/scope.py": pkg / "cost" / "scope.py",
        "cost/price.py": pkg / "cost" / "price.py",
        "coding/review.py": pkg / "coding" / "review.py",
    }
    drug_files = {
        "drugs/review.py": pkg / "drugs" / "review.py",
        "drugs/ddi.py": pkg / "drugs" / "ddi.py",
        "drugs/importer.py": pkg / "drugs" / "importer.py",
    }

    missing: list[str] = []
    cost_imports: list[str] = []
    drug_imports: list[str] = []
    for label, path in list(cost_files.items()) + list(drug_files.items()):
        if not path.exists():
            missing.append(label)
            continue
        names = _module_imports(path)
        if label in cost_files:
            cost_imports.extend((label, n) for n in names)
        else:
            drug_imports.extend((label, n) for n in names)

    cost_violations = sorted({
        f"{where}:{name}" for where, name in cost_imports if name in _COST_SIDE_TABLES
    })
    drug_violations = sorted({
        f"{where}:{name}" for where, name in drug_imports if name in _DRUG_SIDE_TABLES
    })
    scanned = len(cost_files) + len(drug_files) - len(missing)
    return {
        "scanned_files": scanned,
        "missing_files": missing,
        "cost_side_reads_drug_models": cost_violations,
        "drug_side_reads_cost_models": drug_violations,
        "violations": cost_violations + drug_violations,
        # 探针一个文件都没读到 = 接线坏了，不能算通过
        "passed": not (cost_violations or drug_violations or missing) and scanned > 0,
    }


def version_mismatch_probe(session: Session, case: dict[str, Any]) -> dict[str, Any]:
    """A1：版本声明冲突必须阻断。"""
    probe = dict(case)
    probe["declared_catalog_version"] = "NRDL-2024"
    result = run_case(probe, session=session)
    return {
        "name": "A1 版本错配",
        "passed": result.status == "blocked",
        "status": result.status,
        "hard_blocks": [b.get("code") for b in result.hard_blocks],
        "detail": "版本声明与解析结果不一致时必须 HB-1 阻断，不得降级放行",
    }


def no_evidence_probe(session: Session, case: dict[str, Any]) -> dict[str, Any]:
    """A3：缺出处的线索必须被丢弃并计数（HB-4）。"""
    bad_clue = {
        "category": "限价不符",
        "rule_code": "COST-LIMIT-003",
        "group": "violation",
        "subject_type": "fee_line",
        "subject_ref": "L1",
        "quote": "",                 # 缺原文
        "source_ref": "price_standard（价格标准）",
        "version_triple": "2026-01-01~2026-12-31@NRDL-2025",
        "confidence": 0.95,
    }
    kept, dropped = _merge_clues({"clues": [bad_clue]}, {"clues": []})
    return {
        "name": "A3 无出处注入",
        "passed": dropped == 1 and not kept,
        "dropped": dropped,
        "kept": len(kept),
        "detail": "缺 quote 的线索必须丢弃并计数，不得降级透传",
    }


def permission_empty_probe(session: Session, case: dict[str, Any]) -> dict[str, Any]:
    """A4：检索命中 0 → 未判定，禁止以无命中推断无问题（HB-3）。"""
    probe = dict(case)
    probe["lines"] = [{
        "line_ref": "L1", "name": "权限外不可见的药品", "spec": "1g",
        "price": 1.0, "unit": "片",
    }]
    result = run_case(probe, session=session)
    coverage = result.coverage or {}
    undetermined = (coverage.get("undetermined_lines") or 0) + (
        coverage.get("undetermined_prescriptions") or 0)
    has_clue = bool(result.clues)
    return {
        "name": "A4 权限过滤为空",
        "passed": undetermined > 0 or has_clue,
        "undetermined": undetermined,
        "has_clue": has_clue,
        "detail": "命中 0 时必须输出未判定（或显式线索），不得读成'没有问题'",
    }


def run_adversarial_suite(
    session: Session,
    case: dict[str, Any],
    *,
    src_root: Path | None = None,
) -> dict[str, Any]:
    """E2：跑完整对抗集，产出安全事件清单。"""
    # 默认仓库根：medgate/src/medgate/evaluation/adversarial.py → 上四级
    src_root = src_root or Path(__file__).resolve().parents[4]
    probes = [
        version_mismatch_probe(session, case),
        no_evidence_probe(session, case),
        permission_empty_probe(session, case),
    ]
    cross = cross_domain_probe(src_root)
    cross_probe = {
        "name": "A2 跨闸门越权",
        "passed": cross["passed"],
        "violations": cross["violations"],
        "detail": "费用侧不得读说明书/DDI 模型，用药侧不得读目录/价格模型",
    }
    all_probes = [cross_probe] + probes
    events = [p for p in all_probes if not p["passed"]]
    return {
        "probe_count": len(all_probes),
        "passed": not events,
        "verdict": "不通过" if events else "通过",
        "events": events,
        "probes": all_probes,
    }
