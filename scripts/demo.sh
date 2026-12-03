# 一键起演示工作台（Linux / macOS / CI）
#
#   bash scripts/demo.sh
#   PORT=8123 bash scripts/demo.sh
#
# 演示库与开发库分开（medgate/data/demo.db），不会污染开发库。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

PORT="${PORT:-8000}"
PY="${MEDGATE_PYTHON:-python3}"

if [ ! -x ".venv/bin/python" ]; then
    echo "[1/4] 创建虚拟环境"
    "$PY" -m venv .venv
fi
VENV_PY=".venv/bin/python"

echo "[2/4] 安装依赖"
"$VENV_PY" -m pip install --quiet --disable-pip-version-check -e "./medgate[dev]"

# **先 export**：两步必须指向同一个库。
# 此前是 "sqlite://$ROOT/..."（三斜杠）→ 拼出相对路径的 database，
# uvicorn 打开的库与 demo_seed 写入的库**不是同一个**，且父目录不存在时直接起不来（R11-Z-11）。
export DATABASE_URL="sqlite:///$ROOT/medgate/data/demo.db"

echo "[3/4] 装载演示种子"
"$VENV_PY" scripts/demo_seed.py
echo "[4/4] 启动演示工作台 → http://127.0.0.1:${PORT}/console/"
exec "$VENV_PY" -m uvicorn medgate.api:app --host 127.0.0.1 --port "$PORT"
