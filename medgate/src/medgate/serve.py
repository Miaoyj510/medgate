"""进程启动与健康自检（增量 1.15，PRD 14.8 运行形态）。

**为什么用 Python 而不是 `entrypoint.sh`**：本项目在 Windows 上开发，
shell 脚本极易带着 CRLF 进镜像导致容器起不来（`/bin/bash^M`）。
启动逻辑放在 Python 里，跨平台一致且能被测试覆盖。

启动顺序（任一步失败都**不静默降级**）：

  1. 读配置并输出指纹（不含任何凭据）；
  2. 数据库连通性自检；
  3. 建缺失的表（生产应改用迁移工具，这里只做兜底并如实说明）；
  4. 可选灌入脱敏种子（`MEDGATE_LOAD_SEEDS=1`，仅供试点与演示）；
  5. 起 HTTP 服务（uvicorn，worker 数由 `MEDGATE_WORKERS` 控制）。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from . import config as config_module
from . import db as db_module

SEED_CHAIN: list[tuple[str, str]] = [
    # (导入命令, 种子文件名) —— 顺序即依赖顺序：目录 → 编码 → 别名 → 映射 → 价格
    ("catalog", "catalog_sample.csv"),
    ("codes", "codes_sample.csv"),
    ("aliases", "catalog_aliases.csv"),
    ("mappings", "mappings_sample.csv"),
    ("prices", "price_sample.csv"),
    ("scope_elements", "scope_elements_sample.csv"),
    ("labels", "drug_labels_sample.csv"),
    ("ddi_libraries", "ddi_libraries_sample.csv"),
    ("ddi_rules", "ddi_rules_sample.csv"),
    ("ddi_scope", "ddi_scope_sample.csv"),
    ("rule_batches", "rule_batch_sample.csv"),
    ("rule_candidates", "rule_candidates_sample.csv"),
    ("rule_codes", "rule_codes_sample.csv"),
    ("signers", "signers_sample.csv"),
]


def seed_dir() -> Path:
    """种子目录：容器内 `/app/medgate/seed`，本机为仓库内 `medgate/seed`。"""
    here = Path(__file__).resolve()
    for candidate in (here.parents[2] / "seed", here.parents[3] / "seed"):
        if candidate.exists():
            return candidate
    return here.parents[2] / "seed"


def bootstrap(*, load_seeds: bool | None = None) -> dict[str, Any]:
    """启动自检，返回一份可直接给 `/health` 用的摘要。"""
    settings = config_module.get_settings()
    ok, detail = db_module.check_connection()
    report: dict[str, Any] = {
        "app_env": settings.app_env,
        "database": detail,
        "connected": ok,
        "llm_enabled": settings.llm_enabled,
        "config": settings.public_fingerprint(),
        "seeds_loaded": [],
        "warnings": [],
    }
    if not ok:
        report["warnings"].append("数据库不可用，服务将以 degraded 状态启动")
        return report

    db_module.init_db()
    if load_seeds is None:
        load_seeds = os.environ.get("MEDGATE_LOAD_SEEDS", "").lower() in ("1", "true", "yes")
    if load_seeds:
        report["seeds_loaded"] = load_seed_data()
    else:
        report["warnings"].append(
            "未灌入种子数据（MEDGATE_LOAD_SEEDS=1 可灌入脱敏样例）")
    return report


def load_seed_data() -> list[str]:
    """按依赖顺序灌入脱敏种子，返回成功导入的文件名。"""
    from .catalog import (
        import_aliases,
        import_catalog,
        import_codes,
        import_price_standards,
        import_scope_elements,
    )
    from .coding import import_code_links
    from .drugs import (
        import_ddi_libraries,
        import_ddi_rules,
        import_ddi_scope,
        import_drug_labels,
    )
    from .orchestration.signoff import import_signers
    from .rules import import_rule_batches, import_rule_candidates, import_rule_codes

    importers = {
        "catalog": import_catalog,
        "codes": import_codes,
        "aliases": import_aliases,
        "mappings": import_code_links,
        "prices": import_price_standards,
        "scope_elements": import_scope_elements,
        "labels": import_drug_labels,
        "ddi_libraries": import_ddi_libraries,
        "ddi_rules": import_ddi_rules,
        "ddi_scope": import_ddi_scope,
        "rule_batches": import_rule_batches,
        "rule_candidates": import_rule_candidates,
        "rule_codes": import_rule_codes,
        "signers": import_signers,
    }
    loaded: list[str] = []
    root = seed_dir()
    with db_module.session_scope() as session:
        for kind, filename in SEED_CHAIN:
            path = root / filename
            if not path.exists():
                print(f"跳过（文件不存在）：{filename}", file=sys.stderr)
                continue
            report = importers[kind](path, session)
            loaded.append(f"{filename}:{report.inserted + report.updated}")
    return loaded


def resolve_listen(*, host: str | None = None, port: int | None = None) -> tuple[str, int]:
    """监听地址：显式入参 > 环境变量 > 默认值。

    `.env.example` 与 `docker-compose.yml` 里都声明了 `API_HOST` / `API_PORT`，
    启动器**必须真的读它们**——否则镜像里的端口配置是假的（第 9 轮自检发现）。
    """
    resolved_host = host or os.environ.get("API_HOST") or "0.0.0.0"
    raw_port = port if port is not None else os.environ.get("API_PORT") or "8000"
    try:
        resolved_port = int(str(raw_port))
    except ValueError as exc:
        raise ValueError(f"API_PORT 必须是整数，收到 {raw_port!r}") from exc
    if not 1 <= resolved_port <= 65535:
        raise ValueError(f"API_PORT 超出范围：{resolved_port}")
    return resolved_host, resolved_port


def resolve_workers() -> int:
    """worker 数：`MEDGATE_WORKERS`，0 表示按 (2×CPU+1) 自动。"""
    raw = os.environ.get("MEDGATE_WORKERS", "1")
    try:
        workers = int(str(raw))
    except ValueError as exc:
        raise ValueError(f"MEDGATE_WORKERS 必须是整数，收到 {raw!r}") from exc
    if workers <= 0:
        # 并发目标 50~100（PRD 13.8.6）：单机按 (2×CPU+1) 起，
        # 生产仍要靠多副本横向扩，而不是把 worker 开到把内存压爆。
        workers = (os.cpu_count() or 2) * 2 + 1
    return workers


def run(*, host: str | None = None, port: int | None = None) -> None:  # pragma: no cover
    import uvicorn

    report = bootstrap()
    for warning in report["warnings"]:
        print(f"[warn] {warning}", file=sys.stderr)
    resolved_host, resolved_port = resolve_listen(host=host, port=port)
    workers = resolve_workers()
    dev = report["app_env"] == "dev"
    uvicorn.run(
        "medgate.api:app",
        host=resolved_host,
        port=resolved_port,
        workers=workers if workers > 1 else None,
        # reload 只在开发态且单 worker 时开，且只盯包目录，避免整仓监听
        reload=dev and workers == 1,
        reload_dirs=[str(Path(__file__).resolve().parent)] if (dev and workers == 1) else None,
    )


if __name__ == "__main__":  # pragma: no cover
    run()
