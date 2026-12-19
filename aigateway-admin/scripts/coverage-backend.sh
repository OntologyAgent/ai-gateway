#!/usr/bin/env bash
# 跑管理面后端 unittest 并检查行覆盖率门（默认 79%，可用 COVERAGE_MIN 覆盖）。
# 用法：scripts/coverage-backend.sh [80]   或用环境变量 COVERAGE_MIN=80 scripts/coverage-backend.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || PY=python3
THRESHOLD="${1:-${COVERAGE_MIN:-79}}"
COV_FILE="$REPO/.coverage"
cleanup() { rm -f "$COV_FILE"; }
trap cleanup EXIT

if ! "$PY" -c "import coverage" >/dev/null 2>&1; then
  echo "缺少 coverage 模块：先执行 ./.venv/bin/pip install -r server/requirements-dev.txt" >&2
  exit 1
fi

"$PY" -m coverage run --source=server -m unittest discover -s tests/backend -p 'test_*.py'
"$PY" -m coverage report --fail-under="$THRESHOLD"
