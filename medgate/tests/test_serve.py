"""增量 1.15：启动自检与运行形态。

启动器要能在**没有数据库**时明确报告不可用，而不是假装就绪；
种子灌入必须按依赖顺序，且能被重复调用而不炸。
"""

import os
import shutil
import uuid
from pathlib import Path

import pytest

from medgate import config, db
from medgate.serve import (
    SEED_CHAIN,
    bootstrap,
    load_seed_data,
    resolve_listen,
    resolve_workers,
    seed_dir,
)


@pytest.fixture()
def local_db(monkeypatch):
    tmp_dir = Path(__file__).resolve().parent.parent / ".testtmp" / uuid.uuid4().hex
    tmp_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_dir / 'serve.db'}")
    monkeypatch.delenv("MEDGATE_LOAD_SEEDS", raising=False)
    config.get_settings.cache_clear()
    db.dispose_engine()
    try:
        yield tmp_dir
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def test_bootstrap_marks_schema_ready(local_db):
    report = bootstrap(load_seeds=False)
    assert report["schema_ready"] is True


def test_bootstrap_creates_schema_without_seeds(local_db):
    report = bootstrap(load_seeds=False)
    assert report["connected"] is True
    assert report["seeds_loaded"] == []
    assert any("未灌入种子" in w for w in report["warnings"])
    # 表确实建出来了
    with db.session_scope() as s:
        from sqlalchemy import inspect
        assert "drug_catalog" in inspect(s.get_bind()).get_table_names()


def test_bootstrap_never_leaks_credentials(local_db):
    report = bootstrap(load_seeds=False)
    text = str(report)
    assert "MINIMAX_API_KEY=" not in text
    assert "secret" not in text.lower()
    assert report["llm_enabled"] is False     # 没配密钥 → 恒 False


def test_bootstrap_reports_failure_without_lie(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none?connect_timeout=1")
    monkeypatch.delenv("MEDGATE_LOAD_SEEDS", raising=False)
    config.get_settings.cache_clear()
    db.dispose_engine()
    try:
        report = bootstrap(load_seeds=False)
        assert report["connected"] is False
        assert report["seeds_loaded"] == []
        assert any("数据库不可用" in w for w in report["warnings"])
    finally:
        db.dispose_engine()


def test_seed_chain_matches_files(local_db):
    """种子链里声明的文件必须真的存在（防止清单与仓库漂移）。"""
    root = seed_dir()
    assert root.exists()
    missing = [name for _kind, name in SEED_CHAIN if not (root / name).exists()]
    assert missing == []


def test_load_seed_data_is_repeatable(local_db):
    bootstrap(load_seeds=False)
    first = load_seed_data()
    assert len(first) == len(SEED_CHAIN)
    second = load_seed_data()          # 幂等：更新而不是报错或翻倍
    assert len(second) == len(SEED_CHAIN)
    with db.session_scope() as s:
        from medgate.models import CatalogEntry
        assert s.query(CatalogEntry).count() == 21


def test_seed_kinds_all_have_importers(local_db):
    """链里的每种导入都能在 rules/catalog/drugs/coding 里找到对应函数。"""
    from medgate import auth, catalog, coding, drugs, rules
    from medgate.drugs import clinical_importer
    from medgate.orchestration import signoff

    namespace = {**vars(catalog), **vars(coding), **vars(drugs),
                 **vars(rules), **vars(signoff), **vars(clinical_importer),
                 **vars(auth)}
    expected = {
        "catalog": "import_catalog", "codes": "import_codes",
        "aliases": "import_aliases", "mappings": "import_code_links",
        "prices": "import_price_standards",
        "scope_elements": "import_scope_elements",
        "labels": "import_drug_labels", "ddi_libraries": "import_ddi_libraries",
        "ddi_rules": "import_ddi_rules", "ddi_scope": "import_ddi_scope",
        "rule_batches": "import_rule_batches",
        "rule_candidates": "import_rule_candidates",
        "rule_codes": "import_rule_codes",
        "signers": "import_signers",
        "credentials": "import_credentials",
        "price_item_mappings": "import_price_item_mappings",
        "indications": "import_indications",
        "high_alert": "import_high_alert_drugs",
        "severity_policies": "import_severity_policies",
        "hospital_constraints": "import_hospital_constraints",
    }
    assert [expected[kind] for kind, _name in SEED_CHAIN]
    for kind, func in expected.items():
        assert dict(SEED_CHAIN)[kind] and callable(namespace[func]), func
    assert set(expected) == {kind for kind, _name in SEED_CHAIN}


# ---------- 监听与并发配置必须真的被读到 ----------

def test_listen_reads_env(monkeypatch):
    """compose 与 .env.example 声明了 API_HOST/API_PORT，启动器必须真用它们。"""
    monkeypatch.setenv("API_HOST", "127.0.0.1")
    monkeypatch.setenv("API_PORT", "8765")
    assert resolve_listen() == ("127.0.0.1", 8765)
    # 显式入参优先于环境变量
    assert resolve_listen(port=9000) == ("127.0.0.1", 9000)


def test_listen_rejects_garbage(monkeypatch):
    monkeypatch.setenv("API_PORT", "not-a-port")
    with pytest.raises(ValueError):
        resolve_listen()
    monkeypatch.setenv("API_PORT", "70000")
    with pytest.raises(ValueError):
        resolve_listen()


def test_workers_auto_and_override(monkeypatch):
    monkeypatch.setenv("MEDGATE_WORKERS", "3")
    assert resolve_workers() == 3
    monkeypatch.setenv("MEDGATE_WORKERS", "0")
    assert resolve_workers() == (os.cpu_count() or 2) * 2 + 1
    monkeypatch.setenv("MEDGATE_WORKERS", "x")
    with pytest.raises(ValueError):
        resolve_workers()


# ---------- 种子定位必须能在安装态/容器态成立 ----------

def test_seed_dir_finds_csv_files(local_db):
    """种子目录必须真的能找到、且确实含 CSV（镜像内曾因相对层级错位而全量落空）。"""
    root = seed_dir()
    assert root.is_dir()
    assert list(root.glob("*.csv"))


def test_seed_dir_honours_explicit_override(monkeypatch, tmp_path):
    seed_path = tmp_path / "myseeds"
    seed_path.mkdir()
    (seed_path / "catalog_sample.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    monkeypatch.setenv("MEDGATE_SEED_DIR", str(seed_path))
    assert seed_dir() == seed_path
    # 空目录也算显式指定，不回退
    empty = tmp_path / "empty-dir"
    empty.mkdir()
    monkeypatch.setenv("MEDGATE_SEED_DIR", str(empty))
    assert seed_dir() == empty


def test_load_seed_data_fails_loudly_on_missing_files(monkeypatch, tmp_path):
    """缺种子文件必须抛错，不能"跳过"后让服务看起来已就绪。"""
    empty = tmp_path / "empty-seeds"
    empty.mkdir()
    (empty / "placeholder.csv").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("MEDGATE_SEED_DIR", str(empty))
    with pytest.raises(FileNotFoundError) as err:
        load_seed_data()
    assert "种子文件缺失" in str(err.value)


def test_bootstrap_reports_seed_failure_not_fake_ready(monkeypatch, local_db):
    """MEDGATE_LOAD_SEEDS=1 但灌不进去时，bootstrap 必须报 schema_ready=False。"""
    missing_dir = local_db / "nope"
    monkeypatch.setenv("MEDGATE_SEED_DIR", str(missing_dir))
    report = bootstrap(load_seeds=True)
    assert report["schema_ready"] is False
    assert any("种子灌入失败" in w for w in report["warnings"])


def test_explicit_seed_dir_is_not_silently_fallback(monkeypatch, tmp_path):
    """显式指定的种子目录无效时必须报错，不能悄悄改用仓库里那份。"""
    monkeypatch.setenv("MEDGATE_SEED_DIR", str(tmp_path / "typo-dir"))
    with pytest.raises(FileNotFoundError):
        seed_dir()
