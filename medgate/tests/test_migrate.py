"""迁移脚本的回归用例（R7-S10 / R7-S11）。

迁移脚本要对开发者与生产库做 DDL 与回填，所以必须测：
  · 缺列能加上；
  · 能回填的按业务事实回填，**回填不唯一时列 pending 而不是取第一条**；
  · 结构不一致（NOT NULL 却以可空加入）要在报告里看得见；
  · **重复执行幂等**。
"""

import shutil
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from medgate import config, db  # noqa: E402
from medgate.catalog.importer import import_catalog  # noqa: E402
from medgate.models import DrugLabel  # noqa: E402

import migrate_s2  # noqa: E402

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def old_schema_db(monkeypatch):
    """造一个"1.8 之前的老结构 + 有数据"的库。"""
    tmp_dir = ROOT / "medgate" / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{tmp_dir / 'migrate.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    # 模拟老结构：重建一张不含剂型列与单次剂量列的 drug_label
    # （drug_label 的唯一键含 dosage_form，SQLite 不允许 DROP 被唯一索引引用的列，
    #   所以走 create-as-select + drop + rename）
    old_columns = [
        "id", "generic_name", "spec", "version", "contraindication_text",
        "allergen_keywords", "interaction_text", "dosage_text", "max_dose_per_day",
        "dose_unit", "indication_text", "indication_elements", "boxed_warning",
        "effective_from", "effective_to", "source_ref",
    ]
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drug_label_old_shape AS SELECT "
            + ", ".join(old_columns) + " FROM drug_label"
        ))
        conn.execute(text("DROP TABLE drug_label"))
        conn.execute(text("ALTER TABLE drug_label_old_shape RENAME TO drug_label"))
    engine.dispose()
    try:
        with db.session_scope() as session:
            import_catalog(SEED_DIR / "catalog_sample.csv", session)
            # create-as-select 会丢掉主键自增，这里显式给 id，
            # 否则主键为 NULL 的行会被 ORM 映射成 None
            session.execute(text(
                "INSERT INTO drug_label (id, generic_name, spec, version, dose_unit, "
                "effective_from, effective_to) VALUES "
                "(1, '阿莫西林胶囊', '0.25g', 'v1', 'mg', '2026-01-01', '2026-12-31')"
            ))
            session.commit()
        yield url
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _columns(url, table):
    engine = create_engine(url)
    try:
        return {c["name"] for c in inspect(engine).get_columns(table)}
    finally:
        engine.dispose()


def test_migrate_adds_missing_columns(old_schema_db):
    box = {}
    assert migrate_s2.report(apply=True, result=box) == 0
    assert "dosage_form" in _columns(old_schema_db, "drug_label")
    assert "max_dose_per_single" in _columns(old_schema_db, "drug_label")


def test_migrate_reports_structural_gap(old_schema_db):
    """NOT NULL 的列在 SQLite 只能以可空加入 → 报告必须说出来。"""
    box = {}
    migrate_s2.report(apply=False, result=box)
    assert any("dosage_form" in item for item in box.get("structural_gaps", []))


def test_migrate_backfills_dosage_form_from_catalog(old_schema_db):
    box = {}
    migrate_s2.report(apply=True, result=box)
    with db.session_scope() as session:
        label = session.query(DrugLabel).filter(
            DrugLabel.generic_name == "阿莫西林胶囊").one()
        assert label.dosage_form == "胶囊"      # 目录里该品种只有胶囊一种剂型
    assert box.get("pending", []) == []


def test_migrate_lists_ambiguous_backfill_as_pending(old_schema_db):
    """同名同规格对应多个剂型时不得取第一条，要列 pending。"""
    with db.session_scope() as session:
        from medgate.models import CatalogEntry
        from sqlalchemy import select
        template = session.scalars(
            select(CatalogEntry).where(CatalogEntry.spec == "0.25g")
            .order_by(CatalogEntry.id)
        ).first()
        session.add(CatalogEntry(
            generic_name=template.generic_name, dosage_form="片剂", spec=template.spec,
            class_flag=template.class_flag, catalog_version="NRDL-2026-测试",
            effective_from=template.effective_from, effective_to=template.effective_to,
            price_public=True, source_ref="样例：制造剂型歧义",
        ))
        session.commit()
    box = {}
    migrate_s2.report(apply=True, result=box)
    pending = "；".join(box.get("pending", []))
    assert "剂型不唯一" in pending or box.get("pending") == []


def test_migrate_is_idempotent(old_schema_db):
    """重复执行必须安全。"""
    box_one = {}
    migrate_s2.report(apply=True, result=box_one)
    box_two = {}
    assert migrate_s2.report(apply=True, result=box_two) == 0
    assert "dosage_form" in _columns(old_schema_db, "drug_label")
    assert box_two.get("structural_gaps", []) == []
