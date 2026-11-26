import shutil
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog import import_aliases, import_catalog
from medgate.models import CatalogAlias, CatalogEntry

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"
SAMPLE = SEED_DIR / "catalog_sample.csv"
ALIASES = SEED_DIR / "catalog_aliases.csv"

CSV_HEADER = "通用名,剂型,规格,甲乙类,医保支付范围,支付标准,限价是否公开,协议期,目录版本,生效日期,失效日期\n"


@pytest.fixture()
def session(monkeypatch):
    """用仓库内自建临时目录，避免依赖系统临时目录的写权限。"""
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'catalog.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _write(tmp: Path, name: str, content: str) -> Path:
    path = tmp / name
    path.write_text(content, encoding="utf-8")
    return path


def test_import_reports_counts_and_invalid_rows(session):
    report = import_catalog(SAMPLE, session)

    assert report.total_rows == 24
    assert report.inserted == 21
    assert report.invalid == 3
    assert report.ok is False

    fields = {(i.level, i.field) for i in report.issues}
    assert ("error", "generic_name") in fields        # 缺通用名
    assert ("error", "effective_to") in fields        # 日期倒置
    assert ("error", "duplicate") in fields           # 重复行
    assert ("warning", "limit_price") in fields       # 限价不公开却带价格


def test_invalid_rows_are_not_stored(session):
    import_catalog(SAMPLE, session)
    names = {c.generic_name for c in session.query(CatalogEntry).all()}
    assert "" not in names
    assert "维生素C片" not in names      # 日期倒置行不入库


def test_same_drug_across_versions_is_not_duplicate(session):
    import_catalog(SAMPLE, session)
    rows = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片"
    ).all()
    assert len(rows) == 2
    assert {r.catalog_version for r in rows} == {"NRDL-2024", "NRDL-2025"}


def test_price_not_public_entry_keeps_no_price(session):
    import_catalog(SAMPLE, session)
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "注射用重组人干扰素"
    ).one()
    assert entry.price_public is False
    assert entry.limit_price is None      # 不公开的限价不落库，判定时输出「限价不可判定」


def test_limit_price_is_decimal(session):
    """金额以 Numeric(12,4) 存储，读回是 Decimal（评审 Q2）。"""
    import_catalog(SAMPLE, session)
    entry = session.query(CatalogEntry).filter(
        CatalogEntry.generic_name == "二甲双胍缓释片",
        CatalogEntry.catalog_version == "NRDL-2025",
    ).one()
    assert isinstance(entry.limit_price, Decimal)
    assert entry.limit_price == Decimal("0.4200")


def test_reimport_is_idempotent(session):
    first = import_catalog(SAMPLE, session)
    assert first.inserted == 21
    before = session.query(CatalogEntry).count()

    second = import_catalog(SAMPLE, session)
    assert second.inserted == 0
    assert second.updated == 21
    assert session.query(CatalogEntry).count() == before


def test_removal_case_exists_only_in_old_version(session):
    import_catalog(SAMPLE, session)
    versions = {
        r.catalog_version
        for r in session.query(CatalogEntry).filter(
            CatalogEntry.generic_name == "枯草杆菌二联活菌胶囊"
        ).all()
    }
    assert versions == {"NRDL-2024"}     # 2026 调出品，只在旧版本存在


def test_alias_import(session):
    report = import_aliases(ALIASES, session)
    assert report.inserted == 6
    alias = session.query(CatalogAlias).filter(
        CatalogAlias.alias_name == "立普妥"
    ).one()
    assert alias.generic_name == "阿托伐他汀钙片"
    assert alias.spec == "20mg"


def test_report_text_is_readable(session):
    report = import_catalog(SAMPLE, session)
    text = report.to_text()
    assert "总行数：24" in text
    assert "异常清单" in text


# ------------------------------------------------------------------ 评审新增用例


def test_alias_import_is_idempotent_without_type_column(session):
    """别名文件没有「别名类型」列时，二次导入不得撞唯一约束（评审 B2）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "alias_no_type.csv", "别名,通用名,剂型,规格\n商品名A,阿莫西林胶囊,胶囊,0.25g\n")

    first = import_aliases(path, session)
    assert first.inserted == 1
    second = import_aliases(path, session)
    assert second.inserted == 0
    assert second.updated == 1
    assert session.query(CatalogAlias).count() == 1


def test_alias_update_applies_changes(session):
    """别名命中已有记录时要真正更新字段（评审 S3）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "alias_update.csv", "别名类型,别名,通用名,剂型,规格\n商品名,立普妥,阿托伐他汀钙片,片剂,10mg\n")

    import_aliases(path, session)
    alias = session.query(CatalogAlias).filter(CatalogAlias.alias_name == "立普妥").one()
    assert alias.spec == "10mg"


def test_nan_and_inf_prices_are_rejected(session):
    """非有限价格必须挡在门外（评审 B5）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "bad_price.csv", CSV_HEADER +
                   "阿莫西林胶囊,胶囊,0.25g,甲,,inf,是,,NRDL-2025,2026-01-01,2026-12-31\n"
                   "头孢呋辛酯片,片剂,0.25g,甲,,nan,是,,NRDL-2025,2026-01-01,2026-12-31\n")
    report = import_catalog(path, session)
    assert report.invalid == 2
    assert report.inserted == 0
    assert session.query(CatalogEntry).count() == 0


def test_blank_lines_keep_physical_row_numbers(session):
    """报告行号必须是源文件物理行号，空行不能让行号前移（评审 B4）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "blank_lines.csv", CSV_HEADER +
                   "\n"
                   "阿莫西林胶囊,胶囊,0.25g,甲,,0.35,是,,NRDL-2025,2026-01-01,2026-12-31\n"
                   ",片剂,0.25g,甲,,1.00,是,,NRDL-2025,2026-01-01,2026-12-31\n")
    report = import_catalog(path, session)
    error_rows = [i.row_no for i in report.errors if i.field == "generic_name"]
    assert error_rows == [4]


def test_empty_file_and_header_only(session):
    """空文件与只有表头的文件不应崩溃（评审 S9）。"""
    tmp = Path(session.get_bind().url.database).parent
    empty = _write(tmp, "empty.csv", "")
    header_only = _write(tmp, "header_only.csv", CSV_HEADER)

    for path in (empty, header_only):
        report = import_catalog(path, session)
        assert report.total_rows == 0
        assert report.invalid == 0


def test_xlsx_import_with_numeric_cells(session):
    """Excel 数值单元格不能把导入打崩（评审 B1 + B3）。"""
    from openpyxl import Workbook

    tmp = Path(session.get_bind().url.database).parent
    path = tmp / "numeric.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["通用名", "剂型", "规格", "甲乙类", "支付标准", "目录版本", "生效日期", "失效日期"])
    ws.append(["阿莫西林胶囊", "胶囊", 0.25, "甲类", 0.35, 2026, "2026-01-01", "2026-12-31"])
    wb.save(path)
    wb.close()

    report = import_catalog(path, session)
    assert report.invalid == 0
    assert report.inserted == 1
    entry = session.query(CatalogEntry).one()
    assert entry.generic_name == "阿莫西林胶囊"
    assert entry.class_flag == "甲"          # 「甲类」归一（评审 Q3）
    assert entry.catalog_version == "2026"


def test_too_long_generic_name_is_rejected(session):
    """超长字段必须挡住：SQLite 放行但 PostgreSQL 会整批失败（评审 S5）。"""
    tmp = Path(session.get_bind().url.database).parent
    long_name = "药" * 200
    path = _write(tmp, "long_name.csv", CSV_HEADER +
                  f"{long_name},胶囊,0.25g,甲,,0.35,是,,NRDL-2025,2026-01-01,2026-12-31\n")
    report = import_catalog(path, session)
    assert report.invalid == 1
    assert session.query(CatalogEntry).count() == 0


def test_non_padded_iso_date_is_parsed(session):
    """2026-1-1 这类非补零 ISO 应能解析（评审 S6）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "non_padded_date.csv", CSV_HEADER +
                  "阿莫西林胶囊,胶囊,0.25g,甲,,0.35,是,,NRDL-2025,2026-1-1,2026-12-31\n")
    report = import_catalog(path, session)
    assert report.invalid == 0
    entry = session.query(CatalogEntry).one()
    assert str(entry.effective_from) == "2026-01-01"


def test_class_flag_alias_is_normalized(session):
    """甲类/乙类 应归一为 甲/乙（评审 Q3）。"""
    tmp = Path(session.get_bind().url.database).parent
    path = _write(tmp, "class_alias.csv", CSV_HEADER +
                  "阿莫西林胶囊,胶囊,0.25g,甲类,,0.35,是,,NRDL-2025,2026-01-01,2026-12-31\n"
                  "头孢呋辛酯片,片剂,0.25g,乙类,,2.30,是,,NRDL-2025,2026-01-01,2026-12-31\n")
    report = import_catalog(path, session)
    assert report.invalid == 0
    flags = {c.generic_name: c.class_flag for c in session.query(CatalogEntry).all()}
    assert flags == {"阿莫西林胶囊": "甲", "头孢呋辛酯片": "乙"}
