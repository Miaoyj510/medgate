#!/usr/bin/env bash
# 合并后必须跑（CI 与 Linux/macOS 同源；Windows 上由 Git Bash 执行）
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"

# 统一 UTF-8：Windows 控制台默认 cp1252，中文输出会 UnicodeEncodeError
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8
cd "$root"

VENV="${root}/.venv"

# **先看已有的虚拟环境**（R12-S-29''）：此前是"先在 PATH 上找 python>=3.11，
# 找不到就直接 exit 1"——于是**明明有 .venv**（里面就有合规解释器）也跑不了。
# 顺序反过来：venv 在就直接用。
if [ -x "${VENV}/bin/python" ]; then
  PY="${VENV}/bin/python"
elif [ -x "${VENV}/Scripts/python.exe" ]; then
  PY="${VENV}/Scripts/python.exe"
else
  # 选一个 >= 3.11 的解释器（Windows 上只有 python，Linux 上通常 python3）
  PY_BIN="${PYTHON:-}"
  if [ -z "${PY_BIN}" ]; then
    for cand in python3 python; do
      if command -v "${cand}" >/dev/null 2>&1 && \
         "${cand}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PY_BIN="${cand}"
        break
      fi
    done
  fi
  if [ -z "${PY_BIN}" ]; then
    echo "需要 Python >= 3.11，请设置 PYTHON 环境变量" >&2
    exit 1
  fi
  echo "[1/5] 创建虚拟环境"
  "${PY_BIN}" -m venv "${VENV}"
  if [ -x "${VENV}/bin/python" ]; then
    PY="${VENV}/bin/python"
  else
    PY="${VENV}/Scripts/python.exe"
  fi
fi
echo "使用解释器：${PY} ($("${PY}" -c 'import sys;print(sys.version.split()[0])'))"

echo "[2/5] 安装依赖"
"${PY}" -m pip install --quiet --disable-pip-version-check -e "./medgate[dev]"

echo "[3/5] 静态检查 ruff"
"${PY}" -m ruff check medgate/src medgate/tests

echo "[4/5] 全量单元测试"
"${PY}" -m pytest medgate/tests -q

echo "[5/5] 目录导入冒烟"
"${PY}" scripts/smoke_catalog.py

echo "全部通过。"
