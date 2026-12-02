"""外部标注金标通道（增量 1.20，PRD 9.9.2 C6 / 12.6.2）。

**为什么需要这一层**：合成金标（`scale.py` 造的）是由**构造意图**推出来的，
它能防住"实现给自己出题"，但它**不能替代人工标注**——
PRD 12.6.2 要求的是「两名标注者独立标注，第三人仲裁」。

本模块提供的是那条**通道**：

  · 导入外部双人标注结果（每人一份 JSON/CSV）；
  · 逐条比对两人的标注，**一致**的进入金标；
  · **不一致**的进入仲裁队列（必须由第三人裁定后才能用）；
  · **单边标注**的同样进仲裁队列（R10-B6①：只统计不仲裁 = 最该仲裁的样本被丢掉）；
  · 仲裁结果可单独导入，**按 sample_id 全量接收**（不限于分歧样本，R10-B6②）；
  · 报告里给出：外部标注覆盖率、双人一致率、仲裁待办条数。

R10-B6③：外部标注不只给"应当出现的线索类别"，还可以给
`expect_undetermined` / `expect_blocked`（"这条应当判未判定 / 应当被阻断"）。
这两维**也**必须能被外部标注替换 —— 否则外部金标只覆盖了一半维度，
"混合金标"里哪一半来自外部无从判断。

**必须如实说明的**：本模块**不含**任何人工标注数据。
标注需要真实标注者（外部输入），项目当前无法自产。
所以 `gold_report()` 会明确报出 `externally_annotated = 0`，
而不是让"通道建好了"看起来像"金标已经有了"。

用法：

    from medgate.evaluation.gold import import_annotations, apply_external_gold

    ann_a = import_annotations("reviews/gold/annotator_a.json")
    ann_b = import_annotations("reviews/gold/annotator_b.json")
    samples, report = apply_external_gold(samples, ann_a, ann_b)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 标注结果的最小结构：一条样本 → 应当出现的线索类别集合
Annotation = dict[str, list[str]]

# 除类别之外还能标的期望维度（未判定 / 阻断）
EXTRA_FIELDS = ("expect_undetermined", "expect_blocked", "expect_no_clue")


@dataclass(frozen=True)
class AnnotationFile:
    """一份标注文件。

    `annotations` 是类别标注；`extras` 承载"应当判未判定 / 应当被阻断"
    这两个维度（R10-B6③）。
    """

    annotator: str
    annotations: dict[str, list[str]] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    extras: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.annotations)


def _extras_of(value: Any) -> dict[str, Any]:
    """从标注值里抽出未判定 / 阻断等期望维度。"""
    if not isinstance(value, dict):
        return {}
    out: dict[str, Any] = {}
    for key in EXTRA_FIELDS:
        if key in value and value[key] is not None:
            out[key] = bool(value[key])
    return out


def import_annotations(path: str | Path) -> AnnotationFile:
    """导入一份标注文件。

    支持 JSON（对象或数组）与 CSV（两列：sample_id, categories）。
    类别之间用 `|` 或 `,` 分隔。

    JSON 的值可以是数组，也可以是对象：
    `{"sample_id": {"categories": [...], "expect_undetermined": true}}`。
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    annotator = path.stem
    annotations: dict[str, list[str]] = {}
    notes: dict[str, str] = {}
    extras: dict[str, dict[str, Any]] = {}

    if path.suffix.lower() == ".csv":
        import csv

        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                sample_id = (row.get("sample_id") or "").strip()
                if not sample_id:
                    continue
                annotations[sample_id] = _split_categories(
                    row.get("categories") or row.get("expect_clue_categories") or "")
                if row.get("note"):
                    notes[sample_id] = row["note"].strip()
                row_extras = {
                    key: row.get(key) for key in EXTRA_FIELDS if row.get(key)
                }
                if row_extras:
                    extras[sample_id] = {
                        key: str(value).strip().lower() in ("1", "true", "yes", "是")
                        for key, value in row_extras.items()
                    }
        return AnnotationFile(annotator=annotator, annotations=annotations,
                              notes=notes, extras=extras)

    data = json.loads(text)
    if isinstance(data, dict) and "annotations" in data:
        annotator = str(data.get("annotator") or annotator)
        payload = data["annotations"]
        notes = {str(k): str(v) for k, v in (data.get("notes") or {}).items()}
    else:
        payload = data
    if isinstance(payload, list):
        for item in payload:
            sample_id = str(item.get("sample_id") or "").strip()
            if not sample_id:
                continue
            annotations[sample_id] = _split_categories(item.get("expect_clue_categories"))
            if item.get("note"):
                notes[sample_id] = str(item["note"])
            item_extras = _extras_of(item)
            if item_extras:
                extras[sample_id] = item_extras
    elif isinstance(payload, dict):
        for sample_id, value in payload.items():
            annotations[str(sample_id)] = _split_categories(value)
            value_extras = _extras_of(value)
            if value_extras:
                extras[str(sample_id)] = value_extras
    return AnnotationFile(annotator=annotator, annotations=annotations,
                          notes=notes, extras=extras)


def _split_categories(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get("categories") or value.get("expect_clue_categories")
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).strip()
    if not text:
        return []
    for sep in ("|", ",", "、", ";"):
        if sep in text:
            return [part.strip() for part in text.split(sep) if part.strip()]
    return [text]


@dataclass
class ArbitrationItem:
    """一条需要第三人仲裁的标注分歧。"""

    sample_id: str
    label_a: list[str]
    label_b: list[str]
    annotator_a: str = ""
    annotator_b: str = ""
    note: str = ""
    kind: str = "conflict"      # conflict / only_a / only_b

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "label_a": self.label_a,
            "label_b": self.label_b,
            "annotator_a": self.annotator_a,
            "annotator_b": self.annotator_b,
            "note": self.note,
            "kind": self.kind,
        }


@dataclass
class AnnotationComparison:
    """双人标注比对结果。"""

    agreed: dict[str, list[str]] = field(default_factory=dict)
    agreed_extras: dict[str, dict[str, Any]] = field(default_factory=dict)
    conflicts: list[ArbitrationItem] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)


def compare_annotations_full(
    ann_a: AnnotationFile,
    ann_b: AnnotationFile,
) -> AnnotationComparison:
    """比对两名标注者的结果（完整版）。"""
    agreed: dict[str, list[str]] = {}
    agreed_extras: dict[str, dict[str, Any]] = {}
    conflicts: list[ArbitrationItem] = []
    only_a = 0
    only_b = 0

    for sample_id in sorted(set(ann_a.annotations) | set(ann_b.annotations)):
        label_a = ann_a.annotations.get(sample_id)
        label_b = ann_b.annotations.get(sample_id)
        extra_a = ann_a.extras.get(sample_id, {})
        extra_b = ann_b.extras.get(sample_id, {})
        if label_a is None and label_b is None:
            # 只有 extras 没有类别的样本：仍按"单边/双边"处理
            continue
        if label_a is None:
            only_b += 1
            # 单边标注**进仲裁队列**（R10-B6①）：只统计不仲裁，
            # 等于把最该仲裁的样本直接丢掉。
            conflicts.append(ArbitrationItem(
                sample_id=sample_id,
                label_a=[],
                label_b=list(label_b or []),
                annotator_a=ann_a.annotator,
                annotator_b=ann_b.annotator,
                note=(f"仅 {ann_b.annotator} 单方标注，"
                      + (ann_b.notes.get(sample_id) or "需第三人仲裁")),
                kind="only_b",
            ))
            continue
        if label_b is None:
            only_a += 1
            conflicts.append(ArbitrationItem(
                sample_id=sample_id,
                label_a=list(label_a),
                label_b=[],
                annotator_a=ann_a.annotator,
                annotator_b=ann_b.annotator,
                note=(f"仅 {ann_a.annotator} 单方标注，"
                      + (ann_a.notes.get(sample_id) or "需第三人仲裁")),
                kind="only_a",
            ))
            continue
        extra_conflict = any(
            key in extra_a and key in extra_b and extra_a[key] != extra_b[key]
            for key in EXTRA_FIELDS
        )
        if sorted(label_a) == sorted(label_b) and not extra_conflict:
            agreed[sample_id] = sorted(label_a)
            merged = {**extra_b, **extra_a}
            for key in EXTRA_FIELDS:
                if key in merged:
                    merged[key] = bool(merged[key])
            if merged:
                agreed_extras[sample_id] = merged
        else:
            conflicts.append(ArbitrationItem(
                sample_id=sample_id,
                label_a=list(label_a),
                label_b=list(label_b),
                annotator_a=ann_a.annotator,
                annotator_b=ann_b.annotator,
                note=(ann_a.notes.get(sample_id) or ann_b.notes.get(sample_id)
                      or ("未判定/阻断期望不一致" if extra_conflict else "")),
                kind="conflict",
            ))

    total = len(set(ann_a.annotations) | set(ann_b.annotations))
    stats = {
        "annotated_by_a": len(ann_a.annotations),
        "annotated_by_b": len(ann_b.annotations),
        "union": total,
        "agreed": len(agreed),
        "conflicts": len(conflicts),
        "agreement_rate": round(len(agreed) / total, 4) if total else None,
        "only_annotated_by_a": only_a,
        "only_annotated_by_b": only_b,
        "single_annotated_queued_for_arbitration": only_a + only_b,
    }
    return AnnotationComparison(
        agreed=agreed, agreed_extras=agreed_extras, conflicts=conflicts, stats=stats)


def compare_annotations(
    ann_a: AnnotationFile,
    ann_b: AnnotationFile,
) -> tuple[dict[str, list[str]], list[ArbitrationItem], dict[str, Any]]:
    """对两名标注者的结果（兼容入口）。返回 (一致部分, 待仲裁清单, 统计)。"""
    full = compare_annotations_full(ann_a, ann_b)
    return full.agreed, full.conflicts, full.stats


def _arbitration_entry(value: Any) -> tuple[list[str], dict[str, Any]]:
    """仲裁裁决：值可以是类别列表，也可以是带期望维度的对象。"""
    categories = _split_categories(value)
    return categories, _extras_of(value)


def apply_external_gold(
    samples: list[Any],
    ann_a: AnnotationFile,
    ann_b: AnnotationFile,
    arbitration: dict[str, Any] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """把外部标注应用到样本上。

    `samples` 里的每条样本会被替换成外部金标（`expect_clue_categories`，
    以及可选的 `expect_undetermined` / `expect_blocked`），
    并在 `expectation` 里记下金标来源（`synthetic` / `external` / `external_arbitrated`）。

    **只有双人一致**或**已仲裁**的样本才会被替换；
    其余样本保持合成金标，并进入待仲裁清单。
    """
    full = compare_annotations_full(ann_a, ann_b)
    agreed = full.agreed
    agreed_extras = full.agreed_extras
    conflicts = full.conflicts
    stats = full.stats
    arbitration = arbitration or {}

    # 仲裁裁决**按 sample_id 全量接收**（R10-B6②）：
    # 此前只从 conflicts 里取，两名一致但仲裁推翻、或单边样本的裁决被静默丢弃。
    arbitrated: dict[str, tuple[list[str], dict[str, Any]]] = {}
    for sample_id, value in arbitration.items():
        arbitrated[str(sample_id)] = _arbitration_entry(value)
    pending = [item for item in conflicts if item.sample_id not in arbitrated]
    # 仲裁给了裁决、但两名标注根本没分歧的样本：也算"已仲裁"（允许推翻）
    arbitrated_extra = [
        sid for sid in arbitrated
        if sid not in agreed and sid not in {item.sample_id for item in conflicts}
    ]

    replaced = 0
    for sample in samples:
        sample_id = getattr(sample, "sample_id", None)
        expectation = getattr(sample, "expectation", None)
        if expectation is None:
            continue
        if sample_id in arbitrated:
            # 仲裁裁决**优先于**双人一致：第三人推翻两人的结论也是合法结果，
            # 此前"一致"的分支排在前面，推翻被静默忽略（R10-B6②）。
            categories, extras = arbitrated[sample_id]
            expectation["expect_clue_categories"] = list(categories)
            expectation["expect_no_clue"] = not categories
            _apply_extras(expectation, extras)
            expectation["gold_source"] = "external_arbitrated"
            replaced += 1
        elif sample_id in agreed:
            expectation["expect_clue_categories"] = list(agreed[sample_id])
            expectation["expect_no_clue"] = not agreed[sample_id]
            _apply_extras(expectation, agreed_extras.get(sample_id or ""))
            expectation["gold_source"] = "external"
            replaced += 1
        else:
            expectation["gold_source"] = "synthetic"

    report = {
        "externally_annotated": replaced,
        "total_samples": len(samples),
        "external_coverage_rate": round(replaced / len(samples), 4) if samples else None,
        "agreement_rate": stats["agreement_rate"],
        "double_annotated_samples": stats["union"],
        "pending_arbitration": len(pending),
        "pending_arbitration_items": [item.to_dict() for item in pending[:20]],
        "arbitration_applied": len(arbitrated),
        "arbitration_for_undisputed_samples": arbitrated_extra,
        "stats": stats,
        "note": (
            "本模块只提供**通道**，不含任何人工标注数据。"
            "标注需要真实标注者（外部输入）；"
            "external_coverage_rate 为 0 表示当前金标仍全部来自合成构造"
        ),
    }
    return samples, report


def _apply_extras(expectation: dict[str, Any], extras: dict[str, Any] | None) -> None:
    """把外部标注的未判定 / 阻断期望写进样本期望（R10-B6③）。"""
    for key in EXTRA_FIELDS:
        if extras and key in extras:
            expectation[key] = bool(extras[key])


def gold_report(samples: list[Any]) -> dict[str, Any]:
    """统计当前样本集的金标来源分布。"""
    counts: dict[str, int] = {}
    applied = False
    for sample in samples:
        expectation = getattr(sample, "expectation", None) or {}
        if "gold_source" in expectation:
            applied = True
        source = expectation.get("gold_source") or "synthetic"
        counts[source] = counts.get(source, 0) + 1
    total = len(samples)
    external = counts.get("external", 0) + counts.get("external_arbitrated", 0)
    return {
        "total": total,
        "by_source": counts,
        "externally_annotated": external,
        "external_coverage_rate": round(external / total, 4) if total else None,
        # R10-B6④：区分"从未调用 apply"与"确实没有外部标注"。
        # 两者此前都读作 external_coverage_rate=0。
        "external_applied": applied,
        "synthetic_only": applied and external == 0,
        "note": (
            "synthetic = 合成构造金标；external = 双人标注一致；"
            "external_arbitrated = 双人不一致但已仲裁。"
            "external_applied=false 表示从未调用过 apply_external_gold（不等于没有外部标注）；"
            "synthetic_only=true 表示调用过、但没有任何一条被外部标注替换。"
            "合成金标可用于回归比对，**不能替代** PRD 12.6.2 要求的人工标注与仲裁"
        ),
    }
