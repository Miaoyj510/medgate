"""外部标注金标通道（增量 1.20，PRD 9.9.2 C6 / 12.6.2）。

**为什么需要这一层**：合成金标（`scale.py` 造的）是由**构造意图**推出来的，
它能防住"实现给自己出题"，但它**不能替代人工标注**——
PRD 12.6.2 要求的是「两名标注者独立标注，第三人仲裁」。

本模块提供的是那条**通道**：

  · 导入外部双人标注结果（每人一份 JSON/CSV）；
  · 逐条比对两人的标注，**一致**的进入金标；
  · **不一致**的进入仲裁队列（必须由第三人裁定后才能用）；
  · 仲裁结果可单独导入；
  · 报告里给出：外部标注覆盖率、双人一致率、仲裁待办条数。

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


@dataclass(frozen=True)
class AnnotationFile:
    """一份标注文件。"""

    annotator: str
    annotations: dict[str, list[str]] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.annotations)


def import_annotations(path: str | Path) -> AnnotationFile:
    """导入一份标注文件。

    支持 JSON（对象或数组）与 CSV（两列：sample_id, categories）。
    类别之间用 `|` 或 `,` 分隔。
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    annotator = path.stem
    annotations: dict[str, list[str]] = {}
    notes: dict[str, str] = {}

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
        return AnnotationFile(annotator=annotator, annotations=annotations, notes=notes)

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
    elif isinstance(payload, dict):
        for sample_id, value in payload.items():
            annotations[str(sample_id)] = _split_categories(value)
    return AnnotationFile(annotator=annotator, annotations=annotations, notes=notes)


def _split_categories(value: Any) -> list[str]:
    if value is None:
        return []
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "label_a": self.label_a,
            "label_b": self.label_b,
            "annotator_a": self.annotator_a,
            "annotator_b": self.annotator_b,
            "note": self.note,
        }


def compare_annotations(
    ann_a: AnnotationFile,
    ann_b: AnnotationFile,
) -> tuple[dict[str, list[str]], list[ArbitrationItem], dict[str, Any]]:
    """比对两名标注者的结果。

    返回 (一致部分的金标, 待仲裁的分歧清单, 统计)。
    """
    agreed: dict[str, list[str]] = {}
    conflicts: list[ArbitrationItem] = []
    only_a = 0
    only_b = 0

    for sample_id in sorted(set(ann_a.annotations) | set(ann_b.annotations)):
        label_a = ann_a.annotations.get(sample_id)
        label_b = ann_b.annotations.get(sample_id)
        if label_a is None:
            only_b += 1
            continue
        if label_b is None:
            only_a += 1
            continue
        if sorted(label_a) == sorted(label_b):
            agreed[sample_id] = sorted(label_a)
        else:
            conflicts.append(ArbitrationItem(
                sample_id=sample_id,
                label_a=list(label_a),
                label_b=list(label_b),
                annotator_a=ann_a.annotator,
                annotator_b=ann_b.annotator,
                note=ann_a.notes.get(sample_id) or ann_b.notes.get(sample_id),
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
    }
    return agreed, conflicts, stats


def apply_external_gold(
    samples: list[Any],
    ann_a: AnnotationFile,
    ann_b: AnnotationFile,
    arbitration: dict[str, list[str]] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """把外部标注应用到样本上。

    `samples` 里的每条样本会被替换成外部金标（`expect_clue_categories`），
    并在 `expectation` 里记下金标来源（`synthetic` / `external` / `external_arbitrated`）。

    **只有双人一致**或**已仲裁**的样本才会被替换；
    其余样本保持合成金标，并进入待仲裁清单。
    """
    agreed, conflicts, stats = compare_annotations(ann_a, ann_b)
    arbitration = arbitration or {}
    arbitrated = {
        item.sample_id: list(arbitration.get(item.sample_id, []))
        for item in conflicts
        if item.sample_id in arbitration
    }
    pending = [item for item in conflicts if item.sample_id not in arbitration]

    replaced = 0
    for sample in samples:
        sample_id = getattr(sample, "sample_id", None)
        expectation = getattr(sample, "expectation", None)
        if expectation is None:
            continue
        if sample_id in agreed:
            expectation["expect_clue_categories"] = list(agreed[sample_id])
            expectation["expect_no_clue"] = not agreed[sample_id]
            expectation["gold_source"] = "external"
            replaced += 1
        elif sample_id in arbitrated:
            expectation["expect_clue_categories"] = list(arbitrated[sample_id])
            expectation["expect_no_clue"] = not arbitrated[sample_id]
            expectation["gold_source"] = "external_arbitrated"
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
        "stats": stats,
        "note": (
            "本模块只提供**通道**，不含任何人工标注数据。"
            "标注需要真实标注者（外部输入）；"
            "external_coverage_rate 为 0 表示当前金标仍全部来自合成构造"
        ),
    }
    return samples, report


def gold_report(samples: list[Any]) -> dict[str, Any]:
    """统计当前样本集的金标来源分布。"""
    counts: dict[str, int] = {}
    for sample in samples:
        expectation = getattr(sample, "expectation", None) or {}
        source = expectation.get("gold_source") or "synthetic"
        counts[source] = counts.get(source, 0) + 1
    total = len(samples)
    external = counts.get("external", 0) + counts.get("external_arbitrated", 0)
    return {
        "total": total,
        "by_source": counts,
        "externally_annotated": external,
        "external_coverage_rate": round(external / total, 4) if total else None,
        "note": (
            "synthetic = 合成构造金标；external = 双人标注一致；"
            "external_arbitrated = 双人不一致但已仲裁。"
            "合成金标可用于回归比对，**不能替代** PRD 12.6.2 要求的人工标注与仲裁"
        ),
    }
