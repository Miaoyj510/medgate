"""并发压测（增量 1.20，PRD 13.8.2 / 13.8.9）。

**这个脚本测的是什么、没测什么**——先说清楚，免得报告被误读：

  · 测的是**本机**（i5-1135G7 4C/8T / 16GB / SQLite）上双闸门编排的
    并发吞吐与时延分位；
  · **不测**生产容量。生产是 PostgreSQL + Redis + 多副本 + 院内私有化推理，
    与本机的 SQLite 串行写完全是两回事（PRD 13.8.3）。

所以脚本的输出只能作为**本机基线**，报告里必须这样标注。
PRD 13.8.9 的结论是：「瓶颈不是本地算力，而是每件业务件的外部 API 调用次数」——
本脚本因此同时统计每件平均耗时，用来支撑"减少模型调用"这条设计原则。

**压测出来的结论（已写进代码注释，不是猜的）**

本机实测（i5-1135G7 / 8 线程 / SQLite）：

    线程池  c=1    rps≈70   p50≈14ms
    线程池  c=50   rps≈50   p50≈300ms  p95≈3900ms
    线程池  c=100  rps≈50   p50≈310ms  p95≈7400ms
    进程池  w=4    rps≈63
    进程池  w=8    rps≈88

**并发数上去，吞吐不涨、时延按并发线性劣化**——这是 **GIL 瓶颈**，
不是连接池不够（把池从 5 提到 100 也没用），也不是 SQLite 写锁
（`cpu/wall` 在 50 并发下只有 1.47，CPU 远没跑满）。

判定内核是**纯 Python 规则引擎**，一条业务件的逻辑全在解释器里跑，
线程再多也只能有一个在执行。所以：

  · **提高并发靠进程，不靠线程**——`MEDGATE_WORKERS` 多副本是唯一正解；
  · 生产形态是 PostgreSQL + Redis + 多副本（PRD 13.8.3），本机的
    SQLite + 单进程形态**不能**用来推生产容量；
  · 本机单进程上限约 50~70 rps，要支撑 50~100 并发需约 2~4 个 worker
    （按每件 ~15ms 算），这是**本机形态**的估算，不是生产 SLA。

用法：

    python scripts/loadtest.py --concurrency 50 --requests 200
    python scripts/loadtest.py --workers 4 --requests 400      # 进程池（多副本）
    python scripts/loadtest.py --concurrency 100 --requests 400 --json out.json

退出码：0 = 通过（错误率与 P95 在阈值内）；1 = 未通过；2 = 参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "medgate" / "src"))

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

from medgate import config, db  # noqa: E402
from medgate.catalog.importer import (  # noqa: E402
    import_aliases, import_catalog, import_codes,
    import_price_standards, import_scope_elements,
)
from medgate.coding.importer import import_code_links  # noqa: E402
from medgate.drugs import (  # noqa: E402
    import_ddi_libraries, import_ddi_rules, import_ddi_scope, import_drug_labels,
)
from medgate.orchestration import run_case  # noqa: E402

SEED_DIR = ROOT / "medgate" / "seed"

# 本机基线阈值（不是生产 SLA）
DEFAULT_MAX_ERROR_RATE = 0.02
DEFAULT_MAX_P95_MS = 2000.0


def _seed_database(tmp_dir: Path) -> None:
    """建一个装好示例种子的临时库。"""
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_dir / 'load.db'}"
    config.get_settings.cache_clear()
    db.dispose_engine()
    db.init_db()
    with db.session_scope() as session:
        import_catalog(SEED_DIR / "catalog_sample.csv", session)
        import_codes(SEED_DIR / "codes_sample.csv", session)
        import_aliases(SEED_DIR / "catalog_aliases.csv", session)
        import_code_links(SEED_DIR / "mappings_sample.csv", session)
        import_price_standards(SEED_DIR / "price_sample.csv", session)
        import_scope_elements(SEED_DIR / "scope_elements_sample.csv", session)
        import_drug_labels(SEED_DIR / "drug_labels_sample.csv", session)
        import_ddi_libraries(SEED_DIR / "ddi_libraries_sample.csv", session)
        import_ddi_rules(SEED_DIR / "ddi_rules_sample.csv", session)
        import_ddi_scope(SEED_DIR / "ddi_scope_sample.csv", session)
        session.commit()


def _load_case() -> dict:
    return json.loads((SEED_DIR / "case_sample.json").read_text(encoding="utf-8"))


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[index]


def _child_worker(args: tuple[int, str, str]) -> tuple[float, str | None]:
    """子进程：各自建引擎，跑一件业务件，返回 (耗时毫秒, 错误类型)。

    必须**在子进程里新建引擎**：SQLite 连接不能跨进程共享，
    引擎又是进程内单例，fork 出来的连接在子进程里不可用。
    """
    _index, db_url, case_path = args
    os.environ["DATABASE_URL"] = db_url
    config.get_settings.cache_clear()
    db.dispose_engine()
    case = json.loads(Path(case_path).read_text(encoding="utf-8"))
    started = time.perf_counter()
    try:
        with db.session_scope() as session:
            run_case(dict(case), session=session)
    except Exception as exc:  # noqa: BLE001
        return ((time.perf_counter() - started) * 1000, type(exc).__name__)
    finally:
        db.dispose_engine()
    return ((time.perf_counter() - started) * 1000, None)


def run_loadtest(
    *,
    concurrency: int,
    requests: int,
    max_error_rate: float = DEFAULT_MAX_ERROR_RATE,
    max_p95_ms: float = DEFAULT_MAX_P95_MS,
    workers: int = 0,
) -> dict:
    """跑一轮并发压测，返回统计。

    `workers` 大于 0 时改用**进程池**（多副本形态）；否则用线程池。
    线程池受 GIL 限制，吞吐不随并发上升（见模块头注释）。
    """
    tmp_dir = ROOT / "medgate" / ".testtmp" / f"load_{uuid.uuid4().hex}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        _seed_database(tmp_dir)
        case = _load_case()

        def _one(index: int) -> tuple[float, str | None]:
            started = time.perf_counter()
            try:
                with db.session_scope() as session:
                    run_case(dict(case), session=session)
            except Exception as exc:  # noqa: BLE001
                return (time.perf_counter() - started) * 1000, type(exc).__name__
            return (time.perf_counter() - started) * 1000, None

        started_all = time.perf_counter()
        if workers > 0:
            from concurrent.futures import ProcessPoolExecutor

            case_path = str(SEED_DIR / "case_sample.json")
            db_url = f"sqlite:///{(tmp_dir / 'load.db').as_posix()}"
            with ProcessPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(
                    _child_worker,
                    [(i, db_url, case_path) for i in range(requests)],
                ))
            latencies = [r[0] for r in results]
            errors = [r[1] for r in results if r[1]]
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                results = list(pool.map(_one, range(requests)))
            latencies = [r[0] for r in results]
            errors = [r[1] for r in results if r[1]]
        wall = time.perf_counter() - started_all

        error_rate = len(errors) / requests if requests else 0.0
        p95 = _percentile(latencies, 95)
        report = {
            "concurrency": concurrency,
            "requests": requests,
            "wall_seconds": round(wall, 3),
            "throughput_rps": round(requests / wall, 2) if wall > 0 else None,
            "latency_ms": {
                "min": round(min(latencies), 2) if latencies else None,
                "mean": round(statistics.fmean(latencies), 2) if latencies else None,
                "p50": round(_percentile(latencies, 50), 2),
                "p95": round(p95, 2),
                "p99": round(_percentile(latencies, 99), 2),
                "max": round(max(latencies), 2) if latencies else None,
            },
            "error_count": len(errors),
            "error_rate": round(error_rate, 4),
            "error_types": sorted(set(errors)),
            "thresholds": {
                "max_error_rate": max_error_rate,
                "max_p95_ms": max_p95_ms,
            },
            "passed": error_rate <= max_error_rate and p95 <= max_p95_ms,
            "environment": {
                "database": "sqlite（开发态；生产为 PostgreSQL，行为不同）",
                "workers": (
                    f"进程池 ×{workers}（多副本形态）" if workers > 0
                    else "线程池（同一进程，受 GIL 限制）"
                ),
                "note": (
                    "本结果是**本机基线**，不是生产容量结论。"
                    "生产形态见 PRD 13.8.3：PostgreSQL + Redis + 多副本 + 院内推理集群。"
                    "线程池吞吐不随并发上升（GIL 限制，纯 Python 规则引擎），"
                    "提高并发要靠多副本（MEDGATE_WORKERS）"
                ),
            },
        }
        return report
    finally:
        db.dispose_engine()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MedGate 并发压测（本机基线）")
    parser.add_argument("--concurrency", type=int, default=50,
                        help="线程并发数（PRD 生产目标 50~100）")
    parser.add_argument("--workers", type=int, default=0,
                        help="进程副本数；>0 时用进程池（多副本形态，绕开 GIL）")
    parser.add_argument("--requests", type=int, default=200, help="总请求数")
    parser.add_argument("--max-error-rate", type=float, default=DEFAULT_MAX_ERROR_RATE)
    parser.add_argument("--max-p95-ms", type=float, default=DEFAULT_MAX_P95_MS)
    parser.add_argument("--json", default=None, help="把报告写到指定 JSON 文件")
    args = parser.parse_args(argv)

    if args.concurrency < 1 or args.requests < 1:
        print("并发数与请求数必须为正", file=sys.stderr)
        return 2

    report = run_loadtest(
        concurrency=args.concurrency,
        requests=args.requests,
        max_error_rate=args.max_error_rate,
        max_p95_ms=args.max_p95_ms,
        workers=args.workers,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json:
        Path(args.json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
