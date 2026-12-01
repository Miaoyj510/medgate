"""增量 1.16：目录与编码尾账（FR-CAT-03/04/07、FR-COST-07/08）。

对应 PRD：
  FR-CAT-03 五大编码库映射（含 ICD-9-CM3）
  FR-CAT-04 编码库月度版本快照与差异比对，**不自动替换生产映射**
  FR-CAT-07 协议期药品在协议期外的支付状态判定 + 协议期依据
  FR-COST-07 属地优先与冲突提示
  FR-COST-08 立项指南新旧项目映射，用于价格项目版本对齐
"""

import shutil
import uuid
from datetime import date
from pathlib import Path

import pytest

from medgate import config, db
from medgate.catalog.diff import (
    CHANGE_ADDED,
    CHANGE_CHANGED,
    CHANGE_REMOVED,
    STATUS_APPROVED,
    approve_code_diff,
    diff_code_versions,
    list_code_diff,
    persist_code_diff,
)
from medgate.catalog.importer import (
    import_aliases,
    import_catalog,
    import_codes,
    import_price_standards,
    import_scope_elements,
)
from medgate.catalog.version import resolve_version_key
from medgate.coding.importer import import_code_links, import_price_item_mappings
from medgate.cost import run_cost_gate
from medgate.cost.protocol import (
    PROTOCOL_NONE,
    PROTOCOL_WITHIN,
    evaluate_protocol_status,
)
from medgate.models import CodeMapping, CodeMappingLink, ServiceItemMapping

SEED_DIR = Path(__file__).resolve().parent.parent / "seed"


@pytest.fixture()
def session(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'fr16.db'}")
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    try:
        with db.session_scope() as s:
            import_catalog(SEED_DIR / "catalog_sample.csv", s)
            import_codes(SEED_DIR / "codes_sample.csv", s)
            import_aliases(SEED_DIR / "catalog_aliases.csv", s)
            import_code_links(SEED_DIR / "mappings_sample.csv", s)
            import_price_standards(SEED_DIR / "price_sample.csv", s)
            import_scope_elements(SEED_DIR / "scope_elements_sample.csv", s)
            import_price_item_mappings(
                SEED_DIR / "price_item_mappings_sample.csv", s)
            s.commit()
            yield s
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _key(session, day="2026-03-14"):
    return resolve_version_key(session, "江西-南昌", day)


# ---------------------------------------------------------------- FR-CAT-03


def test_five_code_systems_present(session):
    """FR-CAT-03：五大编码库映射齐全（ICD-9-CM3 此前缺种子）。"""
    systems = {row.code_system for row in session.query(CodeMapping).all()}
    assert systems == {
        "药品分类与代码", "医用耗材", "ICD-10", "ICD-9-CM3", "医疗服务项目",
    }
    # 诊断类映射走 M3（diagnosis_mapping），不在药品映射表
    from medgate.models import DiagnosisMapping
    diag = session.query(DiagnosisMapping).all()
    icd9 = [r for r in diag if r.icd_code == "250.00"]
    assert icd9, "ICD-9-CM3 应有院内码映射"
    assert icd9[0].scope_tags


# ---------------------------------------------------------------- FR-CAT-04


def test_code_version_diff_finds_added_changed_removed(session):
    """FR-CAT-04：月度版本差异给出新增 / 变更 / 停用。"""
    with db.session_scope() as s:
        # 造一个"上一月"的编码库快照
        s.add(CodeMapping(code_system="药品分类与代码", code="Z999999",
                          name="上月存在的药", class_flag="甲",
                          effective_from=date(2025, 12, 1),
                          effective_to=date(2025, 12, 31)))
        s.commit()
        diffs = diff_code_versions(s, "2025-12", "2026-01")
    kinds = {(d["change_type"], d["code"]) for d in diffs}
    assert (CHANGE_REMOVED, "Z999999") in kinds
    # 编码库里 07010201 是 2026-01 才出现的 → 相对 2025-11 是新增
    diffs2 = diff_code_versions(s, "2025-11", "2026-01")
    added = {d["code"] for d in diffs2 if d["change_type"] == CHANGE_ADDED}
    assert "07010201" in added


def test_code_diff_change_type_detected(session):
    """名称或甲乙类变化 → 变更（需要两个月的快照才有"变化"可比）。"""
    with db.session_scope() as s:
        s.add(CodeMapping(code_system="医疗服务项目", code="07010200",
                          name="静脉输液（次月改名）", class_flag="甲",
                          effective_from=date(2026, 2, 1),
                          effective_to=date(2026, 12, 31)))
        s.commit()
        diffs = diff_code_versions(s, "2026-01", "2026-02")
    assert any(d["change_type"] == CHANGE_CHANGED and d["code"] == "07010200"
               for d in diffs)


def test_code_diff_persists_and_requires_human_confirmation(session):
    """FR-CAT-04：差异落库为待确认，且**不自动替换生产映射**。"""
    with db.session_scope() as s:
        before_links = s.query(CodeMappingLink).count()
        diffs = diff_code_versions(s, "2025-12", "2026-01")
        written = persist_code_diff(s, diffs, from_version="2025-12",
                                   to_version="2026-01")
        assert written == len(diffs)
        rows = list_code_diff(s)
        assert rows and all(r["status"] == "pending" for r in rows)
        # 生产映射一条都没动
        assert s.query(CodeMappingLink).count() == before_links
        first = rows[0]
        result = approve_code_diff(s, first["id"], reviewer="医保办·王",
                                   decision=STATUS_APPROVED, note="已核对")
        assert result["ok"] is True
        after = {r["id"]: r for r in list_code_diff(s)}
        assert after[first["id"]]["status"] == STATUS_APPROVED
        assert after[first["id"]]["reviewed_by"] == "医保办·王"


def test_code_diff_persist_is_idempotent(session):
    with db.session_scope() as s:
        diffs = diff_code_versions(s, "2025-12", "2026-01")
        first = persist_code_diff(s, diffs, from_version="2025-12", to_version="2026-01")
        second = persist_code_diff(s, diffs, from_version="2025-12", to_version="2026-01")
    assert first > 0
    assert second == 0


# ---------------------------------------------------------------- FR-CAT-07


def test_protocol_status_within_period(session):
    """协议期内 → 正常判定。"""
    with db.session_scope() as s:
        from medgate.models import CatalogEntry
        entry = s.query(CatalogEntry).filter(
            CatalogEntry.generic_name == "阿莫西林胶囊",
            CatalogEntry.catalog_version == "NRDL-2025").one()
        result = evaluate_protocol_status(s, entry, date(2026, 3, 14))
    assert result.state == PROTOCOL_WITHIN
    assert result.determined is True
    assert result.protocol_end == date(2026, 6, 30)


def test_protocol_expired_gives_clue_and_undetermined(session):
    """FR-CAT-07：协议期外 → 支付状态不可判定 + 输出协议期依据。"""
    key = _key(session, "2026-07-01")
    lines = [{"line_ref": "L1", "local_code": "XY0001", "name": "阿莫西林胶囊",
              "spec": "0.25g", "price": 0.35, "unit": "粒"}]
    with db.session_scope() as s:
        result = run_cost_gate(s, lines, key, diagnoses=[])
    line = result.lines[0]
    assert line["covered"] is False
    assert any("协议期" in r for r in line["undetermined_reasons"])
    clues = [c for c in result.clues if c["category"] == "协议期外"]
    assert clues
    detail = clues[0]["detail"]["protocol"]
    assert detail["state"] == "expired"
    assert detail["protocol_end"] == "2026-06-30"


def test_protocol_absent_is_not_assumed_free(session):
    """没登记协议期 ≠ 没有约束：不能默认判"正常"。"""
    with db.session_scope() as s:
        from medgate.models import CatalogEntry
        entry = s.query(CatalogEntry).filter(
            CatalogEntry.generic_name == "地高辛片",
            CatalogEntry.catalog_version == "NRDL-2025").one()
        result = evaluate_protocol_status(s, entry, date(2026, 3, 14))
    assert result.state == PROTOCOL_NONE
    assert result.determined is False


def test_protocol_row_is_written_on_import(session):
    """导入目录时必须落 drug_protocol 行（此前该表从未被写入过）。"""
    with db.session_scope() as s:
        from medgate.models import CatalogEntry, DrugProtocol
        entry = s.query(CatalogEntry).filter(
            CatalogEntry.generic_name == "阿莫西林胶囊",
            CatalogEntry.catalog_version == "NRDL-2025").one()
        protocol = s.query(DrugProtocol).filter(
            DrugProtocol.catalog_entry_id == entry.id).one()
        assert protocol.protocol_end == date(2026, 6, 30)
        assert protocol.protocol_start == entry.effective_from


# ---------------------------------------------------------------- FR-COST-08


def test_service_item_line_is_aligned_not_flagged(session):
    """FR-COST-08：服务项目明细对齐后不误报，也不被当药品查目录。"""
    key = _key(session)
    lines = [{"line_ref": "L4", "local_code": "FY0001", "name": "静脉输液",
              "spec": "", "price": 5.0, "unit": "次",
              "mapping_type": "service_item"}]
    with db.session_scope() as s:
        result = run_cost_gate(s, lines, key, diagnoses=[])
    line = result.lines[0]
    assert line["covered"] is True
    assert line["catalog_match"] == "not_applicable"
    assert not [c for c in result.clues if c["category"] == "目录不符"]


def test_service_item_with_retired_project_is_undetermined(session):
    """旧项目已停用而新项目未生效 → 未判定 + 需补件对齐。"""
    key = _key(session)
    lines = [{"line_ref": "L4", "local_code": "FY0001", "name": "静脉输液",
              "spec": "", "price": 5.0, "unit": "次",
              "mapping_type": "service_item"}]
    with db.session_scope() as s:
        # 把院内映射指向一个"旧项目号"，而它对应的新项目在编码库里不存在
        link = s.query(ServiceItemMapping).filter(
            ServiceItemMapping.local_code == "FY0001").one()
        link.old_service_code = "07019999"
        s.commit()
        result = run_cost_gate(s, lines, key, diagnoses=[])
    line = result.lines[0]
    assert line["covered"] is False
    assert any("换版" in r or "登记" in r for r in line["undetermined_reasons"])
    assert [c for c in result.clues if c["category"] == "价格项目版本不对齐"]


def test_price_item_mapping_import_is_idempotent(session):
    from medgate.models import PriceItemMapping
    with db.session_scope() as s:
        before = s.query(PriceItemMapping).count()
        report = import_price_item_mappings(
            SEED_DIR / "price_item_mappings_sample.csv", s)
        after = s.query(PriceItemMapping).count()
    assert report.inserted == 0        # 种子在夹具里已导入过一次
    assert after == before
