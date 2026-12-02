"""S2 迁移脚本：把既有开发库升级到当前表结构（R6-S11）。

背景：本项目**没有迁移框架**，建表走 `Base.metadata.create_all`，
而 `create_all` **只建缺失的表，不会给已有的表加列**。增量 1.8/1.9 之后新增了
`drug_label.dosage_form`、`max_dose_per_single`、`price_standard.catalog_version`
以及 DDI 的三张表，老库一查就 `OperationalError`。

用法：

    python scripts/migrate_s2.py                 # 只报告，不改
    python scripts/migrate_s2.py --apply         # 执行迁移

做法（尽量保守，改不回来的就列出来让人处理）：

  1. 缺表 → `create_all` 补建；
  2. 缺列 → `ALTER TABLE ... ADD COLUMN`（SQLite 支持），可空的先留空；
  3. 能回填的按业务事实回填：
     · `drug_label.dosage_form` ← 目录条目（同通用名 + 同规格）的剂型；
     · `drug_label.max_dose_per_single` ← 留空（无可靠来源，**不猜**）；
     · `price_standard.catalog_version` ← 所属目录条目的目录版本；
  4. 回填不出来的行**列成清单**，交人工处理，不静默填默认值。

**S2 之前不保证升级路径**：迁移只覆盖 1.8/1.9/1.10/1.11/1.12 引入的结构变化，
更早的库建议删掉 `medgate/data/*.db` 重建。
"""

from __future__ import annotations

import argparse
import sys
from typing import Any
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "medgate" / "src"))

from sqlalchemy import inspect, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from medgate import db  # noqa: E402
from medgate.models import Base  # noqa: E402

def model_columns(engine) -> dict[str, list[tuple[str, str, bool]]]:
    """模型声明的列 → (列名, SQL 类型, 是否可空)。

    **不再手写列清单**（R10-B12）：此前 `NEW_COLUMNS` 只列了 4 张表，
    `case_record.version_key_json`（1.18 加）等列压根没登记 ——
    清单漏哪一列，迁移就漏哪一列，测试也测不到哪一列。
    现在列清单直接由**模型**推导，模型加了列，迁移就一定会看到。
    """
    out: dict[str, list[tuple[str, str, bool]]] = {}
    dialect = engine.dialect
    for name, table in Base.metadata.tables.items():
        cols: list[tuple[str, str, bool]] = []
        for col in table.columns:
            try:
                type_ = col.type.compile(dialect=dialect)
            except Exception:  # noqa: BLE001 —— 拿不到类型就退回 TEXT
                type_ = "TEXT"
            cols.append((col.name, type_, bool(col.nullable)))
        out[name] = cols
    return out


def report(apply: bool, *, result: dict[str, Any] | None = None) -> int:
    engine = db.get_engine()
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    print(f"库：{engine.url}")
    print(f"现有表 {len(tables)} 张")

    # 1) 缺表 → 补建
    missing_tables = [
        t for t in Base.metadata.tables
        if t not in tables
    ]
    if missing_tables:
        print(f"缺表 {len(missing_tables)} 张：{'、'.join(sorted(missing_tables))}")
        if apply:
            Base.metadata.create_all(engine)
            print("  → 已补建")
    else:
        print("缺表：无")

    # 2) 缺列 → 加列（列清单由模型推导，不是手写）
    structural_gaps: list[str] = []
    for table, columns in model_columns(engine).items():
        if table not in tables:
            continue
        existing = {c["name"] for c in inspector.get_columns(table)}
        for name, type_, nullable in columns:
            if name in existing:
                continue
            print(f"缺列：{table}.{name} {type_}")
            if not nullable:
                # SQLite 不允许给已有行加无默认值的 NOT NULL 列，
                # 因此实际是**以可空列加入**，与模型声明的 NOT NULL 不一致（R7-S10①）
                print("  ⚠ 该列以可空加入，模型声明 NOT NULL，"
                      "历史行必须回填或人工处理")
                structural_gaps.append(
                    f"{table}.{name}：模型 NOT NULL / 实际可空，历史行为 NULL")
            if apply:
                with engine.begin() as conn:
                    conn.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {name} {type_}"
                    ))
                print("  → 已加列（历史行留空，需回填或人工确认）")

    if structural_gaps:
        print("结构不一致（需回填或人工处理）：")
        for item in structural_gaps:
            print("  -", item)

    if result is not None:
        result["structural_gaps"] = structural_gaps
    if not apply:
        print("\n以上为报告（未改动任何数据）。加 --apply 执行。")
        return 0

    # 3) 回填
    with db.session_scope() as session:
        pending = _backfill(session)
    if pending:
        print("\n无法自动回填、需人工确认的行：")
        for item in pending:
            print("  -", item)
    if result is not None:
        result["pending"] = pending
    print("\n迁移完成。")
    return 0


def _backfill(session: Session) -> list[str]:
    """能回填的回填，回填不了的列清单。"""
    from sqlalchemy import select

    from medgate.models import CatalogEntry, DrugLabel, PriceStandard

    pending: list[str] = []
    inspector = inspect(session.get_bind())
    tables = set(inspector.get_table_names())

    # drug_label.dosage_form ← 目录条目（同通用名 + 同规格）
    if "drug_label" in tables:
        columns = {c["name"] for c in inspector.get_columns("drug_label")}
        if "dosage_form" in columns:
            for label in session.scalars(
                select(DrugLabel).where(DrugLabel.dosage_form.is_(None))
                .order_by(DrugLabel.id)
            ).all():
                forms = {
                    row.dosage_form for row in session.scalars(
                        select(CatalogEntry).where(
                            CatalogEntry.generic_name == label.generic_name,
                            CatalogEntry.spec == label.spec,
                        ).order_by(CatalogEntry.catalog_version, CatalogEntry.id)
                    ).all()
                }
                if len(forms) == 1:
                    label.dosage_form = next(iter(forms))
                elif not forms:
                    pending.append(
                        f"drug_label {label.generic_name}/{label.spec}：目录中找不到同规格条目，"
                        "剂型需人工补录"
                    )
                else:
                    # 同名同规格对应多个剂型 → 不能取第一条（R7-S10②）
                    pending.append(
                        f"drug_label {label.generic_name}/{label.spec}：目录里剂型不唯一"
                        f"（{'/'.join(sorted(forms))}），需人工指定"
                    )

    # price_standard.catalog_version ← 所属目录条目
    if "price_standard" in tables:
        columns = {c["name"] for c in inspector.get_columns("price_standard")}
        if "catalog_version" in columns:
            for std in session.scalars(
                select(PriceStandard).where(PriceStandard.catalog_version.is_(None))
            ).all():
                entry = session.get(CatalogEntry, std.catalog_entry_id)
                if entry is not None:
                    std.catalog_version = entry.catalog_version
                else:
                    pending.append(
                        f"price_standard id={std.id}：所属目录条目不存在，目录版本需人工补录"
                    )

    session.flush()
    return pending


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MedGate S2 迁移脚本")
    parser.add_argument("--apply", action="store_true", help="真正执行迁移（默认只报告）")
    args = parser.parse_args(argv)
    return report(args.apply)


if __name__ == "__main__":
    raise SystemExit(main())
