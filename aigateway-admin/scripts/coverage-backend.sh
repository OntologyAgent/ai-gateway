#!/usr/bin/env bash
# 跑管理面后端 unittest，再把行覆盖率和基线比（scripts/quality-gate.conf 的 BACKEND_COVERAGE_MIN）。
# 门槛只在那个文件里：这里不接受参数或环境变量覆盖，否则 CI 和本机可以对不上。
# 用法：scripts/coverage-backend.sh   （PYTHON=/path/to/python 可指定解释器）
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || PY=python3
COV_FILE="$REPO/.coverage"
cleanup() { rm -f "$COV_FILE"; }
trap cleanup EXIT

if ! "$PY" -c "import coverage" >/dev/null 2>&1; then
  echo "缺少 coverage 模块：先在 aigateway-admin 目录下执行 uv sync" >&2
  exit 1
fi

"$PY" -m coverage run --source=server -m unittest discover -s tests/backend -p 'test_*.py'
"$PY" -m coverage report
python3 "$REPO/../scripts/quality_gate.py" check BACKEND_COVERAGE_MIN "$("$PY" -m coverage report --format=total)"
