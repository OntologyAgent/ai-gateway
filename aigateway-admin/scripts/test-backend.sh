#!/usr/bin/env bash
# 跑管理面后端 unittest（tests/backend，纯内存/临时库，不依赖常驻服务）。
# 用法：scripts/test-backend.sh           全量
#       scripts/test-backend.sh -v        透传 unittest 参数
#       scripts/test-backend.sh -p 'test_auth*.py'
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || PY=python3
exec "$PY" -m unittest discover -s tests/backend -p 'test_*.py' "$@"
