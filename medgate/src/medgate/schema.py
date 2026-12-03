"""库表结构自检（增量 1.15 的就绪判定补强，R10-B12）。

就绪判定此前**只比表名**：1.18 给 `case_record` 加了 `version_key_json`，
而 `create_all` 只建缺失的表、**不给已有的表加列** ——
老库升到 HEAD 后建表检查全绿、`/ready` 报 200，
`POST /cases` 却报 `no such column: case_record.version_key_json`。

本模块给出「表 + 列」两级差异，供 `/ready`、启动自检与迁移脚本共用：

  · 迁移脚本**不再手写列清单**，而是从模型与库的实际结构 diff 推导 ——
    手写清单漏登记哪一列，迁移与测试就会**一起漏**；
  · 就绪探针按列级差异判 503，并在 detail 里提示跑迁移脚本。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from .models import Base


@dataclass(frozen=True)
class SchemaDiff:
    """模型结构 ↔ 实际库结构的差异。"""

    missing_tables: tuple[str, ...] = ()
    missing_columns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    extra_columns: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 类型 / 可空性漂移（R11-S-12'）：只比列名时，"VARCHAR 改成 Numeric"、
    # "可空改成 NOT NULL"全都不可见。
    type_mismatch: dict[str, tuple[str, ...]] = field(default_factory=dict)
    nullable_mismatch: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return (not self.missing_tables and not self.missing_columns
                and not self.type_mismatch and not self.nullable_mismatch)

    def to_dict(self) -> dict[str, Any]:
        return {
            "missing_tables": list(self.missing_tables),
            "missing_columns": {k: list(v) for k, v in self.missing_columns.items()},
            "extra_columns": {k: list(v) for k, v in self.extra_columns.items()},
            "type_mismatch": {k: list(v) for k, v in self.type_mismatch.items()},
            "nullable_mismatch": {k: list(v) for k, v in self.nullable_mismatch.items()},
            "ok": self.ok,
        }

    def summary(self) -> str:
        if self.ok:
            return "表结构与模型一致"
        parts: list[str] = []
        if self.missing_tables:
            parts.append(f"缺 {len(self.missing_tables)} 张表")
        if self.missing_columns:
            total = sum(len(v) for v in self.missing_columns.values())
            parts.append(f"缺 {total} 个列（{len(self.missing_columns)} 张表）")
        return "、".join(parts)


def diff_schema(engine: Engine) -> SchemaDiff:
    """比对模型声明与实际库结构（表 + 列）。"""
    inspector = inspect(engine)
    try:
        existing_tables = set(inspector.get_table_names())
    except Exception:  # noqa: BLE001 —— 连表都读不到时按"全缺"处理
        return SchemaDiff(missing_tables=tuple(sorted(Base.metadata.tables)))
    missing_tables = tuple(sorted(
        name for name in Base.metadata.tables if name not in existing_tables))
    missing_columns: dict[str, tuple[str, ...]] = {}
    extra_columns: dict[str, tuple[str, ...]] = {}
    type_mismatch: dict[str, tuple[str, ...]] = {}
    nullable_mismatch: dict[str, tuple[str, ...]] = {}
    for name, table in Base.metadata.tables.items():
        if name not in existing_tables:
            continue
        try:
            actual_cols = {c["name"]: c for c in inspector.get_columns(name)}
        except Exception:  # noqa: BLE001
            actual_cols = {}
        actual = set(actual_cols)
        wanted = {c.name for c in table.columns}
        miss = tuple(sorted(wanted - actual))
        extra = tuple(sorted(actual - wanted))
        if miss:
            missing_columns[name] = miss
        if extra:
            extra_columns[name] = extra
        # 类型 / 可空性（R11-S-12'）：列名在、但类型或可空性漂移，同样是结构不一致
        type_diff: list[str] = []
        nullable_diff: list[str] = []
        for column in table.columns:
            if column.name not in actual_cols:
                continue
            try:
                expected_type = column.type.compile(dialect=engine.dialect).upper()
            except Exception:  # noqa: BLE001
                continue
            actual_type = str(actual_cols[column.name].get("type", "")).upper()
            if actual_type and actual_type != expected_type:
                type_diff.append(f"{column.name}({actual_type}≠{expected_type})")
            actual_nullable = bool(actual_cols[column.name].get("nullable", True))
            if actual_nullable != bool(column.nullable):
                nullable_diff.append(
                    f"{column.name}(可空={actual_nullable}≠{bool(column.nullable)})")
        if type_diff:
            type_mismatch[name] = tuple(type_diff)
        if nullable_diff:
            nullable_mismatch[name] = tuple(nullable_diff)
    return SchemaDiff(
        missing_tables=missing_tables,
        missing_columns=missing_columns,
        extra_columns=extra_columns,
        type_mismatch=type_mismatch,
        nullable_mismatch=nullable_mismatch,
    )


def check_schema(engine: Engine) -> tuple[bool, str, SchemaDiff]:
    """就绪判定：库可达 + 表齐备 + **列齐备**。"""
    from .db import check_connection

    ok, detail = check_connection()
    if not ok:
        return False, detail, SchemaDiff(
            missing_tables=tuple(sorted(Base.metadata.tables)))
    try:
        diff = diff_schema(engine)
    except Exception as exc:  # noqa: BLE001
        return False, f"表结构检查失败（{type(exc).__name__}）", SchemaDiff(
            missing_tables=tuple(sorted(Base.metadata.tables)))
    if diff.ok:
        return True, detail, diff
    return False, f"表结构未就绪：{diff.summary()}", diff
