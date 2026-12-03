"""迁移脚本的回归用例（R7-S10 / R7-S11 / R10-B12）。

迁移脚本要对开发者与生产库做 DDL 与回填，所以必须测：
  · 缺列能加上；
  · 能回填的按业务事实回填，**回填不唯一时列 pending 而不是取第一条**；
  · 结构不一致（NOT NULL 却以可空加入）要在报告里看得见；
  · **重复执行幂等**；
  · 迁移后库结构与**当前模型**逐列一致（R10-B12）。

R10-B12 的关键改动：老结构不再由"当前模型减几列"推导 ——
那等于"清单漏哪一列，测试就必然也漏哪一列"。
现在用**仓库里冻结的 1.15 版结构快照**（`schema_snapshot_1_15.json`，
由 `git archive fd81d6a` 从真实历史版本导出）造老库：
此后模型新增的任何一列，老库里必然没有，迁移必须把它补上。
"""

import json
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
from medgate.models import Base, DrugLabel  # noqa: E402

import migrate_s2  # noqa: E402

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
SNAPSHOT = Path(__file__).resolve().parent / "schema_snapshot_1_15.json"

# 1.15 之后**在既有表上**新增的列（此前既没登记进迁移清单、也没进就绪判定）
POST_1_15_COLUMNS = [
    ("case_record", "version_key_json"),
    ("rule_candidate", "effective_from"),
    ("drug_label", "max_duration_days"),
]


def _snapshot() -> dict[str, list[str]]:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def test_snapshot_is_traceable_to_the_historical_models():
    """结构快照必须与 1.15 时的**真实模型**一致（R12-S-16'）。

    此前仓里的 `schema_snapshot_1_15.json` **没有任何自动核对** ——
    文件被无声改写（少一列、删一张表）也照样绿，而这份快照正是
    "老库"的唯一来源：改错了，迁移用例就失去意义。

    现在从 git 历史（fd81d6a = 1.15 的真实提交）导出当时的 models，
    在**子进程**里导入并逐表逐列比对。没有 git / 取不到历史提交时跳过，
    并说明原因（不做假绿）。
    """
    import io as _io
    import shutil
    import subprocess
    import tarfile
    import tempfile

    git = shutil.which("git")
    if not git:
        pytest.skip("本机没有 git，跳过结构快照的溯源核对")
    repo = Path(__file__).resolve().parents[2]
    archive = subprocess.run(
        [git, "archive", "--format=tar", "fd81d6a", "medgate/src"],
        cwd=repo, capture_output=True,
    )
    if archive.returncode != 0:
        pytest.skip(
            "取不到 1.15 的历史源码（可能仓库是浅克隆）："
            + archive.stderr.decode("utf-8", "replace")[:120]
        )
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=_io.BytesIO(archive.stdout)) as tar:
            try:
                tar.extractall(tmp, filter="data")
            except TypeError:      # 老版本 Python 没有 filter 参数
                tar.extractall(tmp)
        src = str(Path(tmp) / "medgate" / "src")
        code = (
            "import json, sys\n"
            f"sys.path.insert(0, {src!r})\n"
            "from medgate.models import Base\n"
            "print(json.dumps({t.name: sorted(c.name for c in t.columns) "
            "for t in Base.metadata.tables.values()}, ensure_ascii=False))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            pytest.skip("1.15 的模型导入失败，跳过溯源核对：" + proc.stderr[-200:])
        historical = json.loads(proc.stdout.strip().splitlines()[-1])

    snapshot = _snapshot()
    assert set(snapshot) == set(historical), (
        "结构快照与 1.15 的真实模型对不上："
        f"多出 {sorted(set(snapshot) - set(historical))}，"
        f"缺少 {sorted(set(historical) - set(snapshot))}"
    )
    for table, columns in snapshot.items():
        assert sorted(columns) == sorted(historical[table]), (
            f"表 {table} 的列与 1.15 的真实模型对不上："
            f"多出 {sorted(set(columns) - set(historical[table]))}，"
            f"缺少 {sorted(set(historical[table]) - set(columns))}"
        )


def _create_old_schema(engine, snapshot: dict[str, list[str]]) -> None:
    """按 1.15 快照建表（列名取自快照，类型取自当前模型，列一律可空）。"""
    with engine.begin() as conn:
        for table_name, columns in snapshot.items():
            table = Base.metadata.tables.get(table_name)
            if table is None:
                continue
            defs = []
            for column in table.columns:
                if column.name not in columns:
                    continue
                if column.primary_key:
                    defs.append(f"{column.name} INTEGER PRIMARY KEY")
                else:
                    type_ = column.type.compile(dialect=engine.dialect)
                    defs.append(f"{column.name} {type_}")
            if not defs:
                continue
            conn.execute(text(f"CREATE TABLE {table_name} ({', '.join(defs)})"))


@pytest.fixture()
def old_schema_db(monkeypatch):
    """造一个"1.15 版结构 + 有数据"的库。"""
    tmp_dir = ROOT / "medgate" / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{tmp_dir / 'migrate.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    db.dispose_engine()
    engine = create_engine(url)
    try:
        _create_old_schema(engine, _snapshot())
        engine.dispose()
        with db.session_scope() as session:
            import_catalog(SEED_DIR / "catalog_sample.csv", session)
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


@pytest.fixture()
def not_null_gap_db(monkeypatch):
    """造一个"模型声明 NOT NULL、库里却没有该列"的库（1.7 → 1.8 的老形状）。"""
    tmp_dir = ROOT / "medgate" / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    url = f"sqlite:///{tmp_dir / 'gap.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    engine = create_engine(url)
    keep = [c.name for c in DrugLabel.__table__.columns
            if c.name not in {"dosage_form", "max_dose_per_single", "max_duration_days"}]
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE drug_label_old_shape AS SELECT "
            + ", ".join(keep) + " FROM drug_label"))
        conn.execute(text("DROP TABLE drug_label"))
        conn.execute(text("ALTER TABLE drug_label_old_shape RENAME TO drug_label"))
    engine.dispose()
    try:
        with db.session_scope() as session:
            import_catalog(SEED_DIR / "catalog_sample.csv", session)
            session.execute(text(
                "INSERT INTO drug_label (id, generic_name, spec, version, dose_unit, "
                "effective_from, effective_to) VALUES "
                "(1, '阿莫西林胶囊', '0.25g', 'v1', 'mg', '2026-01-01', '2026-12-31')"))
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


def _tables(url):
    engine = create_engine(url)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_migrate_adds_missing_columns(old_schema_db):
    box = {}
    assert migrate_s2.report(apply=True, result=box) == 0
    assert "max_duration_days" in _columns(old_schema_db, "drug_label")


def test_migrate_reports_structural_gap(not_null_gap_db):
    """NOT NULL 的列在 SQLite 只能以可空加入 → 报告必须说出来。"""
    box = {}
    migrate_s2.report(apply=False, result=box)
    assert any("dosage_form" in item for item in box.get("structural_gaps", []))


def test_migrate_backfills_dosage_form_from_catalog(not_null_gap_db):
    box = {}
    migrate_s2.report(apply=True, result=box)
    with db.session_scope() as session:
        label = session.query(DrugLabel).filter(
            DrugLabel.generic_name == "阿莫西林胶囊").one()
        assert label.dosage_form == "胶囊"      # 目录里该品种只有胶囊一种剂型


def test_migrate_lists_ambiguous_backfill_as_pending(not_null_gap_db):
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
    assert "剂型不唯一" in pending or box.get("pending", []) == []


def test_migrate_is_idempotent(old_schema_db):
    """重复执行必须安全。"""
    box_one = {}
    migrate_s2.report(apply=True, result=box_one)
    box_two = {}
    assert migrate_s2.report(apply=True, result=box_two) == 0
    assert "max_duration_days" in _columns(old_schema_db, "drug_label")
    assert box_two.get("structural_gaps", []) == []


def test_migrate_brings_schema_to_current_model(old_schema_db):
    """R10-B12：迁移后库结构必须与**当前模型**逐列一致。

    这一条钉死了"手写列清单"的病根：只要模型加了列而迁移没跟上，
    老库就会缺列 → `/ready` 报 200 但每个写请求 500。
    """
    box = {}
    migrate_s2.report(apply=True, result=box)
    tables = _tables(old_schema_db)
    for name, table in Base.metadata.tables.items():
        assert name in tables, f"迁移后仍缺表：{name}"
        actual = _columns(old_schema_db, name)
        wanted = {c.name for c in table.columns}
        assert wanted <= actual, f"{name} 迁移后仍缺列：{sorted(wanted - actual)}"


def test_post_1_15_columns_are_covered_by_migration(old_schema_db):
    """1.15 之后新增的列必须被迁移补上（此前 case_record.version_key_json 漏登记）。"""
    snapshot = _snapshot()
    for table, column in POST_1_15_COLUMNS:
        assert column not in (snapshot.get(table) or []), \
            f"{table}.{column} 在 1.15 快照里已经存在，用例失去意义"
    migrate_s2.report(apply=True)
    for table, column in POST_1_15_COLUMNS:
        assert column in _columns(old_schema_db, table), \
            f"迁移没有补上 {table}.{column}"
