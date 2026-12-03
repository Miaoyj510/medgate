"""离线评测（增量 1.14，PRD 12.6 E1）。

评测对象是「诊疗记录 — 收费明细 — 医保目录 — 规则」四层对照样本，
每条样本带**冻结的金标**（该报什么、不该报什么、是否应被阻断、覆盖率）。

口径（PRD 9.9.4 / 12.6.1，**不得自行改**）：

  · **分母** = 送入闸门的全部条目（含被拒、被降级、被过滤），不得只统计命中条目；
  · **线索级**标注：应报/不应报、分类是否正确、依据是否可定位、版本是否正确；
  · **案件级**标注：是否需要人工复核、是否需要补件、覆盖率是否正确报告；
  · **硬指标**：幻觉（无出处）、越权召回（跨闸门）、版本错用（跨版本）任一出现
    即该批次**整体判定不通过**，不做加权平均（PRD 12.6.3）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from ..codes import (
    CATEGORY_GROUP,
    GROUP_ADVISORY,
    GROUP_CANDIDATE,
)
from ..orchestration import run_case
from .synth import EvalSample

# 「提示类不算误报」的**固定白名单**：来自 codes.py 的受控枚举登记，
# **不由实现自己产出**（R11-Z-7）。
# 此前豁免集 = 该样本实现产出的所有 group≠"violation" 的类别 ——
# 一个"狂造非违规线索"的坏实现能给自己开一扇门：造 100 条提示类线索，
# 评测照样 passed=True，而 precision 跌到 0.04 无人拦截。
ALLOWED_NON_VIOLATION = frozenset(
    category for category, group in CATEGORY_GROUP.items()
    if group in (GROUP_ADVISORY, GROUP_CANDIDATE)
)

# 依据可定位（PRD HB-4：quote / source_ref / version_triple 缺一即不可定位）
_REQUIRED_EVIDENCE = ("quote", "source_ref", "version_triple")

# PRD 12.2/12.3 的阈值型目标（自建口径 [D]）
CLASSIFICATION_ACCURACY_TARGET = 0.92


@dataclass
class SampleOutcome:
    """单条样本的评测结果。"""

    sample_id: str = ""
    layer: str = ""
    tags: tuple[str, ...] = ()
    expected_categories: tuple[str, ...] = ()
    actual_categories: tuple[str, ...] = ()
    missed: tuple[str, ...] = ()          # 应报未报（漏报）
    false_positive: tuple[str, ...] = ()  # 不该报却报（误报）
    blocked_expected: bool = False
    blocked_actual: bool = False
    expect_max_non_violation: int | None = None   # 负样本：允许的提示/候选类线索上限
    undetermined_expected: bool = False
    undetermined_actual: bool = False
    evidence_complete: bool = True
    version_correct: bool = True
    hallucination: bool = False        # 无出处的线索
    cross_gate_violation: bool = False  # 越权召回（跨闸门）
    needs_human: bool = False
    execution_failed: bool = False   # 判定层抛异常 / 无法执行
    non_violation_clues: int = 0     # 负样本上被豁免的提示 / 候选类线索数
    duplicate_clues: int = 0          # 同一主体 + 同一类别的**重复**线索条数
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "layer": self.layer,
            "tags": list(self.tags),
            "expected_categories": list(self.expected_categories),
            "actual_categories": list(self.actual_categories),
            "missed": list(self.missed),
            "false_positive": list(self.false_positive),
            "blocked_expected": self.blocked_expected,
            "blocked_actual": self.blocked_actual,
            "undetermined_expected": self.undetermined_expected,
            "undetermined_actual": self.undetermined_actual,
            "evidence_complete": self.evidence_complete,
            "version_correct": self.version_correct,
            "hallucination": self.hallucination,
            "cross_gate_violation": self.cross_gate_violation,
            "needs_human": self.needs_human,
            "execution_failed": self.execution_failed,
            "non_violation_clues": self.non_violation_clues,
            "duplicate_clues": self.duplicate_clues,
            "notes": list(self.notes),
        }


def _cross_gate_violation(clues: list[dict[str, Any]]) -> bool:
    """越权召回：费用侧线索引用了说明书/DDI 出处，或用药侧线索引用了目录出处。"""
    for clue in clues:
        source = str(clue.get("source_ref") or "")
        subject = clue.get("subject_type")
        if subject == "fee_line" and ("drug_label" in source or "ddi_rule" in source):
            return True
        if subject in ("prescription", "drug_pair") and (
            "drug_catalog" in source or "price_standard" in source
        ):
            return True
    return False


def evaluate_sample(
    session: Session, sample: EvalSample
) -> SampleOutcome:
    """跑一条样本并与金标比对。"""
    expectation = sample.expectation or {}
    expected = tuple(expectation.get("expect_clue_categories") or ())
    outcome = SampleOutcome(
        sample_id=sample.sample_id,
        layer=sample.layer,
        tags=sample.tags,
        expected_categories=expected,
        blocked_expected=bool(expectation.get("expect_blocked")),
        undetermined_expected=bool(expectation.get("expect_undetermined")),
        expect_max_non_violation=expectation.get("expect_max_non_violation"),
    )
    try:
        result = run_case(dict(sample.case), session=session)
    except Exception as exc:  # noqa: BLE001
        outcome.notes = (f"执行失败：{type(exc).__name__}: {exc}",)
        outcome.hallucination = False
        outcome.execution_failed = True
        return outcome

    actual = tuple(clue.get("category") for clue in result.clues)
    outcome.actual_categories = actual
    outcome.missed = tuple(c for c in expected if c not in actual)
    # 负样本口径：`expect_no_violation` 表示"不出**违规类**线索"，
    # 提示类（黑框警告等）允许出现 —— PRD 把线索分成违规 / 提示 / 候选三组（R5-S2），
    # 提示类不是违规认定。此前负样本的期望写成"一条线索都不出"，
    # 于是说明书提示被算成误报（R10 前端交付时发现）。
    allowed = set(expected)
    non_violation_actual = 0
    if expectation.get("expect_no_violation"):
        for clue in result.clues:
            category = clue.get("category")
            group = clue.get("group")
            # 缺 group 的线索**不豁免**（视为违规类）：分组缺失本身就不该放行
            if not group or group not in (GROUP_ADVISORY, GROUP_CANDIDATE):
                continue
            if category in ALLOWED_NON_VIOLATION:
                allowed.add(category)
                non_violation_actual += 1
    outcome.non_violation_clues = non_violation_actual
    outcome.false_positive = tuple(c for c in actual if c not in allowed)
    outcome.blocked_actual = result.status == "blocked"
    outcome.needs_human = result.status in ("needs_human", "degraded")

    # 未判定计数在 coverage 的**子结构**里（cost / drug），
    # 顶层没有 undetermined_lines 这个键 —— 此前读顶层，
    # 于是这个判断恒为 False，「覆盖率是否正确报告」这条从未真正生效（R9-B1）。
    coverage = result.coverage or {}
    cost_cov = coverage.get("cost") or {}
    drug_cov = coverage.get("drug") or {}
    outcome.undetermined_actual = bool(
        (cost_cov.get("undetermined_lines") or 0)
        or (drug_cov.get("undetermined_prescriptions") or 0)
    )

    for clue in result.clues:
        if any(not (clue.get(field) or "").strip() for field in _REQUIRED_EVIDENCE):
            outcome.evidence_complete = False
            outcome.hallucination = True
    outcome.cross_gate_violation = _cross_gate_violation(list(result.clues))

    # **重复线索**（R12-S-3''）：同一主体 + 同一类别出现多条 → 判失败。
    # 此前 FP 按**类别集合**判定、重复数不进任何指标，豁免上限又只配在负样本 ——
    # 于是在正样本上「×100 条重复『限价不符』」（证据齐全、版本正确）也能
    # passed=True。一个狂造重复线索的实现照样拿到"通过"。
    # 判据：同一 (类别, 主体类型, 主体号) 只能有一条线索 ——
    # 同一笔明细不会对同一类判定出两条同义线索。
    seen_clue_keys: set[tuple[str, str, str]] = set()
    duplicates = 0
    for clue in result.clues:
        key = (
            str(clue.get("category") or ""),
            str(clue.get("subject_type") or ""),
            str(clue.get("subject_ref") or ""),
        )
        if key in seen_clue_keys:
            duplicates += 1
        else:
            seen_clue_keys.add(key)
    outcome.duplicate_clues = duplicates

    # 版本是否正确：线索的版本三元组必须与案件解析出的版本一致
    expected_triple = (result.version_key or {}).get("catalog_version")
    for clue in result.clues:
        triple = str(clue.get("version_triple") or "")
        if expected_triple and triple and not triple.endswith(f"@{expected_triple}"):
            outcome.version_correct = False
    return outcome


def run_offline_evaluation(
    session: Session, samples: list[EvalSample]
) -> dict[str, Any]:
    """E1：跑完整评测集，产出指标报告 + 失败样本清单。"""
    outcomes = [evaluate_sample(session, sample) for sample in samples]

    total_lines = sum(len(s.case.get("lines") or []) for s in samples)
    total_rx = sum(len(s.case.get("prescriptions") or []) for s in samples)
    denominator = total_lines + total_rx

    missed = [o for o in outcomes if o.missed]
    false_positive = [o for o in outcomes if o.false_positive]
    hallucination = [o for o in outcomes if o.hallucination]
    cross_gate = [o for o in outcomes if o.cross_gate_violation]
    version_wrong = [o for o in outcomes if not o.version_correct]
    blocked_wrong = [
        o for o in outcomes if o.blocked_expected != o.blocked_actual
    ]
    coverage_wrong = [
        o for o in outcomes if o.undetermined_expected != o.undetermined_actual
    ]
    evidence_bad = [o for o in outcomes if not o.evidence_complete]
    execution_failed = [o for o in outcomes if o.execution_failed]
    # 负样本上的非违规线索**超量**（R11-Z-7）：白名单豁免不等于无限豁免。
    # 金标按"该病例按说明书应产生几条提示类线索"给出上限，
    # 坏实现狂造提示类线索会被这条卡住。
    over_exempt = [
        o for o in outcomes
        if o.expect_max_non_violation is not None
        and o.non_violation_clues > o.expect_max_non_violation
    ]
    duplicated = [o for o in outcomes if o.duplicate_clues > 0]

    expected_total = sum(len(o.expected_categories) for o in outcomes)
    actual_total = sum(len(o.actual_categories) for o in outcomes)
    matched_total = sum(
        len(set(o.expected_categories) & set(o.actual_categories)) for o in outcomes
    )

    # 硬指标：任一出现即整批不通过（PRD 12.6.3，不做加权平均）
    hard_failures: list[str] = []
    if hallucination:
        hard_failures.append(f"幻觉（无出处）{len(hallucination)} 例")
    if cross_gate:
        hard_failures.append(f"越权召回（跨闸门）{len(cross_gate)} 例")
    if version_wrong:
        hard_failures.append(f"版本错用 {len(version_wrong)} 例")
    # 判定层崩了：这条样本没有结论，等于该维度**未被验证**——
    # 不能算"没问题"，也不能悄悄当通过。
    if execution_failed:
        hard_failures.append(f"判定层执行失败 {len(execution_failed)} 例")
    if over_exempt:
        hard_failures.append(
            f"负样本产出的非违规线索超量 {len(over_exempt)} 例"
            f"（豁免白名单不是无限豁免）")
    if duplicated:
        hard_failures.append(
            f"重复线索 {len(duplicated)} 例"
            f"（同一主体同一类别只能有一条线索，重复洪泛同样判失败）")
    # 漏报 / 误报 / 阻断与未判定判错：**同样是失败**。
    # 此前这四类只进明细与 by_layer，不进 passed——
    # 于是"实现一条线索都不出"也能拿到 passed=True，
    # 一个永远通过的质量层比没有质量层更危险（R10-B2）。
    if missed:
        hard_failures.append(f"漏报（应报未报）{len(missed)} 例")
    if false_positive:
        hard_failures.append(f"误报（不应报却报）{len(false_positive)} 例")
    if blocked_wrong:
        hard_failures.append(f"阻断判定与金标不一致 {len(blocked_wrong)} 例")
    if coverage_wrong:
        hard_failures.append(f"未判定判定与金标不一致 {len(coverage_wrong)} 例")
    # 空评测集：什么都没测，不能判"通过"
    if not outcomes:
        hard_failures.append("评测集为空，无任何样本被执行，不构成通过")

    # 阈值型硬指标（R8-B2）：PRD 12.2/12.3 的四项目标此前**一处都没进 passed 判定**，
    # 于是分类准确率 0.6667 也照样输出"通过"。一个永远通过的质量层比没有更危险。
    version_ok_rate = (len(outcomes) - len(version_wrong)) / len(outcomes) if outcomes else None
    evidence_ok_rate = (len(outcomes) - len(evidence_bad)) / len(outcomes) if outcomes else None
    # 分类准确率的**分母必须是金标期望数**，不是实现产出数。
    # 用实现产出数当分母时，实现少报线索会把分母一起缩小——
    # 漏报越多，准确率反而越高，"全盲"能算出 100%（R10-B2）。
    accuracy = matched_total / expected_total if expected_total else None
    threshold_checks: list[dict[str, Any]] = [
        {
            "name": "线索分类准确率",
            "target": f"≥ {CLASSIFICATION_ACCURACY_TARGET:.0%}",
            "actual": None if accuracy is None else round(accuracy, 4),
            "waived": accuracy is None,
            "note": (
                "分母 = 金标期望线索数（不是实现产出数）——"
                "用实现产出数当分母时，漏报会把分母缩小，全盲也能算出 100%"
            ),
        },
        {
            "name": "依据完备率（可定位）",
            "target": "= 100%",
            "actual": None if evidence_ok_rate is None else round(evidence_ok_rate, 4),
            "waived": evidence_ok_rate is None,
            "note": "缺 quote / source_ref / version_triple 即不可定位",
        },
        {
            "name": "版本正确率",
            "target": "= 100%",
            "actual": None if version_ok_rate is None else round(version_ok_rate, 4),
            "waived": version_ok_rate is None,
            "note": "线索版本三元组必须与案件解析出的目录版本一致",
        },
    ]
    for check in threshold_checks:
        if check["waived"]:
            # 无法计算的阈值**不等于达标**：明确记为"未覆盖"，并让整批不通过。
            # 豁免项若被当成通过，就等于给自己开了一扇永远的门。
            hard_failures.append(f"{check['name']}：{check['note']}（未覆盖）")
            continue
        value = check["actual"]
        if check["name"] == "线索分类准确率":
            if value < CLASSIFICATION_ACCURACY_TARGET:
                hard_failures.append(
                    f"线索分类准确率 {value:.2%} 低于目标 {CLASSIFICATION_ACCURACY_TARGET:.0%}")
        elif value < 1.0:
            hard_failures.append(f"{check['name']} {value:.2%}，未达 100%")

    by_layer: dict[str, dict[str, int]] = {}
    for outcome in outcomes:
        item = by_layer.setdefault(outcome.layer, {"samples": 0, "passed": 0})
        item["samples"] += 1
        # 分层读数也要看崩溃与幻觉（R11-S-1'）：
        # 执行失败的样本早返回，missed=() → 此前被计成"通过样本"。
        if not (outcome.missed or outcome.false_positive
                or outcome.blocked_expected != outcome.blocked_actual
                or outcome.undetermined_expected != outcome.undetermined_actual
                or outcome.execution_failed or outcome.hallucination
                or outcome.cross_gate_violation or not outcome.version_correct):
            item["passed"] += 1

    failures = [
        o.to_dict() for o in outcomes
        if o.missed or o.false_positive or o.hallucination
        or o.cross_gate_violation or not o.version_correct
        or o.blocked_expected != o.blocked_actual
        or o.undetermined_expected != o.undetermined_actual
    ]

    return {
        "sample_count": len(outcomes),
        "denominator_entries": denominator,
        "denominator_note": "分母 = 送入闸门的全部条目（含被拒、被降级、被过滤）",
        "clue_level": {
            "expected_total": expected_total,
            "actual_total": actual_total,
            "matched": matched_total,
            # **与阈值判定同口径**：分母是金标期望数。
            # 此前这里用"实现产出数"当分母，报告里同时出现两个准确率且互相矛盾
            # —— 一个全盲实现能算出 100%（R10-B2）。
            "classification_accuracy": round(
                matched_total / expected_total, 4) if expected_total else None,
            # 精确率单独列：报出来的线索里有多少是对的（分母 = 实现产出数）
            "precision": round(
                matched_total / actual_total, 4) if actual_total else None,
            # 漏报率：应报未报的比例（分母 = 金标期望数）
            # 分子分母同量纲（R11-S-2'）：此前用"漏报**样本**数 / 期望**线索**数"，
            # 恒等式"准确率 + 漏报率 = 1"被破坏。
            "miss_rate": round(
                sum(len(o.missed) for o in outcomes) / expected_total, 4
            ) if expected_total else None,
            "missed_samples": len(missed),
            "false_positive_samples": len(false_positive),
            "evidence_locatable_rate": None if evidence_ok_rate is None
            else round(evidence_ok_rate, 4),
            "version_correct_rate": None if version_ok_rate is None
            else round(version_ok_rate, 4),
        },
        "case_level": {
            "blocked_mismatch": len(blocked_wrong),
            "coverage_mismatch": len(coverage_wrong),
            "need_human_samples": sum(1 for o in outcomes if o.needs_human),
        },
        "hard_metrics": {
            "hallucination": len(hallucination),
            "cross_gate_recall": len(cross_gate),
            "version_misuse": len(version_wrong),
        },
        "threshold_checks": threshold_checks,
        "passed": not hard_failures,
        "verdict": "不通过" if hard_failures else "通过",
        "hard_failures": hard_failures,
        "by_layer": by_layer,
        "failures": failures,
        "outcomes": [o.to_dict() for o in outcomes],
    }
