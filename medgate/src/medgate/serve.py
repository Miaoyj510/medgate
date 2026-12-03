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
    ("credentials", "api_credentials_sample.csv"),
    ("price_item_mappings", "price_item_mappings_sample.csv"),
    ("indications", "indication_catalog_sample.csv"),
    ("high_alert", "high_alert_drugs_sample.csv"),
    ("severity_policies", "severity_policy_sample.csv"),
    ("hospital_constraints", "hospital_constraints_sample.csv"),
]


def seed_dir() -> Path:
    """定位种子目录。

    优先级：`MEDGATE_SEED_DIR` > 镜像内的 `/app/medgate/seed` >
    源码仓库里的 `medgate/seed`。

    真机踩过的坑：`pip install ./medgate` 之后包被装进 site-packages，
    按 `__file__` 的相对层级找种子**一个都找不到**，
    于是 `MEDGATE_LOAD_SEEDS=1` 静默什么都没灌，服务照样 healthy，
    但每个请求都返回"没有生效的目录版本"。所以这里必须支持显式路径，
    并由 `load_seed_data()` 在找不到时**直接报错**而不是跳过。
    """
    # 配置项与读取点一一对应（R10-S23③）：`seed_dir` 现在真的被读到，
    # 不再只有 `MEDGATE_SEED_DIR` 一条路。
    settings = config_module.get_settings()
    override = os.environ.get("MEDGATE_SEED_DIR")
    if not override:
        configured = settings.seed_path
        if configured.is_dir() and any(configured.glob("*.csv")):
            return configured
    if override:
        # 显式指定就**只用这个**：指错了要当场失败，
        # 悄悄回退到别处会让部署方以为灌的是自己准备的那套种子。
        path = Path(override)
        if not path.is_dir():
            raise FileNotFoundError(f"MEDGATE_SEED_DIR 指向的目录不存在：{path}")
        return path

    candidates: list[Path] = []
    here = Path(__file__).resolve()
    candidates.append(Path("/app/medgate/seed"))
    candidates.extend([
        here.parents[2] / "seed",
        here.parents[3] / "seed",
        Path.cwd() / "medgate" / "seed",
        Path.cwd() / "seed",
    ])
    for candidate in candidates:
        if candidate.is_dir() and any(candidate.glob("*.csv")):
            return candidate
    # 找不到时返回第一个候选，交给调用方报错（不要静默返回空目录）
    return candidates[-1]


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
        "schema_ready": False,
        "warnings": [],
    }
    if not ok:
        report["warnings"].append("数据库不可用，服务将以 degraded 状态启动")
        return report

    db_module.init_db()
    # 表结构自检：**表 + 列**两级（R10-B12）。
    # `create_all` 只建缺失的表、不给已有的表加列 —— 1.18 给 case_record
    # 加的 version_key_json 在老库上根本不存在，此前这里直接写 True，
    # 服务"正常启动但每个写请求都 500"。
    from .schema import check_schema

    ok_schema, detail, diff = check_schema(db_module.get_engine())
    report["schema_ready"] = ok_schema
    report["schema_detail"] = detail
    if not ok_schema:
        report["warnings"].append(
            f"表结构未就绪：{detail}；请跑 python scripts/migrate_s2.py --apply")
        return report
    if load_seeds is None:
        load_seeds = os.environ.get("MEDGATE_LOAD_SEEDS", "").lower() in ("1", "true", "yes")
    if load_seeds:
        try:
            report["seeds_loaded"] = load_seed_data()
        except OSError as exc:
            # 明确要求灌种子却灌不进去 = 部署故障，不能只留一行 stderr
            report["connected"] = report["connected"]
            report["schema_ready"] = False
            report["warnings"].append(f"种子灌入失败：{exc}")
            return report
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
    from .coding import import_code_links, import_price_item_mappings
    from .drugs import (
        import_ddi_libraries,
        import_ddi_rules,
        import_ddi_scope,
        import_drug_labels,
    )
    from .drugs.clinical_importer import (
        import_high_alert_drugs,
        import_hospital_constraints,
        import_indications,
        import_severity_policies,
    )
    from .auth import import_credentials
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
        "credentials": import_credentials,
        "price_item_mappings": import_price_item_mappings,
        "indications": import_indications,
        "high_alert": import_high_alert_drugs,
        "severity_policies": import_severity_policies,
        "hospital_constraints": import_hospital_constraints,
    }
    root = seed_dir()
    if not root.is_dir():
        raise FileNotFoundError(
            f"种子目录不存在：{root}（可用 MEDGATE_SEED_DIR 指定绝对路径）")
    missing = [name for _kind, name in SEED_CHAIN if not (root / name).exists()]
    if missing:
        # 静默跳过会让"灌了种子"的假象保留下来，必须当场失败
        raise FileNotFoundError(
            f"种子文件缺失 {len(missing)} 个：{'、'.join(missing)}（种子目录 {root}）")

    loaded: list[str] = []
    with db_module.session_scope() as session:
        for kind, filename in SEED_CHAIN:
            report = importers[kind](root / filename, session)
            loaded.append(f"{filename}:{report.inserted + report.updated}")
    return loaded


def resolve_listen(*, host: str | None = None, port: int | None = None) -> tuple[str, int]:
    """监听地址：显式入参 > 环境变量 > 默认值。

    `.env.example` 与 `docker-compose.yml` 里都声明了 `API_HOST` / `API_PORT`，
    启动器**必须真的读它们**——否则镜像里的端口配置是假的（第 9 轮自检发现）。
    """
    resolved_host = host or os.environ.get("API_HOST") or "0.0.0.0"
    settings = config_module.get_settings()
    raw_port = (port if port is not None
                else os.environ.get("API_PORT") or settings.api_port)
    try:
        resolved_port = int(str(raw_port))
    except ValueError as exc:
        raise ValueError(f"API_PORT 必须是整数，收到 {raw_port!r}") from exc
    if not 1 <= resolved_port <= 65535:
        raise ValueError(f"API_PORT 超出范围：{resolved_port}")
    return resolved_host, resolved_port


def _cgroup_cpu_quota() -> float | None:
    """容器里 cgroup 给的 CPU 配额（核数）；读不到返回 None。

    R12-S-28'：此前只看 `sched_getaffinity`（CPU 亲和度掩码），
    而 docker `--cpus=1` 走的是 **cfs quota**（不改亲和度掩码）——
    于是 `--cpus=1` 的容器里仍然按**宿主核数**起进程，OOM 风险照旧。
    cgroup v2 的 `/sys/fs/cgroup/cpu.max` 形如 "100000 100000"（quota period）；
    cgroup v1 是 `cpu.cfs_quota_us` / `cpu.cfs_period_us` 两个文件。
    """
    import pathlib

    try:
        v2 = pathlib.Path("/sys/fs/cgroup/cpu.max")
        if v2.exists():
            parts = v2.read_text(encoding="utf-8").split()
            if len(parts) == 2 and parts[0] != "max":
                quota, period = float(parts[0]), float(parts[1])
                if period > 0:
                    return quota / period
        quota_v1 = pathlib.Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        period_v1 = pathlib.Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if quota_v1.exists() and period_v1.exists():
            quota = float(quota_v1.read_text(encoding="utf-8").strip())
            period = float(period_v1.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return quota / period
    except (OSError, ValueError):
        return None
    return None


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
        # 感知 cgroup / CPU 亲和度：容器里 `os.cpu_count()` 报的是**宿主**核数，
        # `--cpus=1` 的容器会按宿主核数起进程，有 OOM 风险（R10-S24②）。
        try:
            usable = len(os.sched_getaffinity(0))
        except AttributeError:      # Windows / 老内核
            usable = os.cpu_count() or 2
        # cgroup 配额（cfs quota）**不改亲和度掩码**，`--cpus=1` 的容器里
        # sched_getaffinity 仍报宿主核数 —— 必须单独读配额再取小值（R12-S-28'）。
        quota = _cgroup_cpu_quota()
        if quota and quota > 0:
            usable = min(usable, max(1, int(quota)))
        workers = usable * 2 + 1
    return workers


def run(*, host: str | None = None, port: int | None = None) -> None:  # pragma: no cover
    import uvicorn

    settings = config_module.get_settings()
    # 服务端日志级别真正生效（R10-S23④）：此前只有 cli 传了 log_level，
    # 服务路径走 db.setup_logging() 的默认 INFO，改 LOG_LEVEL 没用。
    from .logging_setup import setup_logging

    setup_logging(settings.log_level)
    report = bootstrap()
    for warning in report["warnings"]:
        print(f"[warn] {warning}", file=sys.stderr)
    if not report.get("schema_ready"):
        # 结构没就绪就起服务 = 每个请求都 500/409，运维看不出来（R10-B12）。
        print("[error] 表结构未就绪，服务不启动。请先跑 "
              "python scripts/migrate_s2.py --apply", file=sys.stderr)
        raise SystemExit(1)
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
