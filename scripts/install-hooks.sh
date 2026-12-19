#!/usr/bin/env bash
# 安装本仓库的 git 钩子（.githooks：pre-commit 快检查 + pre-push 单测/覆盖率门）。
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
git -C "$REPO" config core.hooksPath .githooks
chmod +x "$REPO/.githooks/pre-commit" "$REPO/.githooks/pre-push"
echo "已安装 git 钩子：core.hooksPath=.githooks"
if ! "$REPO/aigateway-admin/.venv/bin/python" -c "import coverage" >/dev/null 2>&1; then
  echo "提示：管理面 .venv 里还没有 coverage，先跑："
  echo "  cd $REPO/aigateway-admin && ./.venv/bin/pip install -r server/requirements-dev.txt"
fi
