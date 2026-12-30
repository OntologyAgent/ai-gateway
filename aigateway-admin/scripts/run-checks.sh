#!/usr/bin/env bash
# 逐支跑回归脚本，汇总退出码与耗时。会先把 .local/env.sh 里的口令与路径加载进环境，所以直接跑就行：
#   scripts/run-checks.sh                 跑常驻环境能跑的全部
#   scripts/run-checks.sh check-login …   只跑点名的几支（不带 .mjs）
# 前提：scripts/dev-gateway.sh 与 scripts/dev-admin.sh 已经把常驻环境起好；
#       check-ui 还需要 5177 前端开发服务在线（npm run dev -- --port 5177 --strictPort，/api 代理到 8788）。
#       端口被别的环境占用时，可用 AGW_ADMIN_BASE / AGW_WEB_BASE 把脚本指向另一套本机服务。
#       check-onboarding 自包含：自起临时 uvicorn / Vite 预览 / 本机 SMTP 与临时库，退出时清理全部子进程和目录，
#       不依赖常驻服务，也不访问外网；check-sso 同样自包含：本地假提供商/临时库/纯函数与契约检查，不访问真实 IdP。
#       check-ui-visual 与 check-ui-a11y 也自包含（临时库 + 假网关 + uvicorn + Vite 预览），需要先 npm run build。
# 单支超过 5 分钟按超时杀掉。退出码：全过 0，否则 1。各支的完整输出在 /tmp/regress-<脚本名>.out。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL="${AGW_LOCAL_DIR:-$REPO/.local}"
ENV_FILE="$LOCAL/env.sh"
cd "$REPO" || exit 1

[ -f "$ENV_FILE" ] || { echo "找不到 ${ENV_FILE}：先跑 scripts/dev-init-env.sh" >&2; exit 1; }
# 回归脚本统一用本机测试账号登录（login-helper.mjs 会调 bootstrap_admin 在管理库创建测试账号）。
# 只导出管理库路径与运行态目录，不把口令文件整个 source 进环境：有几支脚本靠「某个变量没设」制造场景。
export ADMIN_DB="${ADMIN_DB:-$LOCAL/db/gw-admin.db}"
export AGW_LOCAL_DIR="$LOCAL"
AGW_ADMIN_BASE="${AGW_ADMIN_BASE:-http://localhost:8788}"
export AGW_ADMIN_BASE
export AGW_ADMIN_URL="${AGW_ADMIN_URL:-$AGW_ADMIN_BASE}"
export AGW_SYSTEM_BASE="${AGW_SYSTEM_BASE:-$AGW_ADMIN_BASE}"
export AGW_WEB_BASE="${AGW_WEB_BASE:-http://localhost:5177}"
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost

ALL=(
  check-login check-logout check-kpi check-system-config check-real-keys check-reject-message check-system-version
  check-audit-trail check-change-impact check-endpoint-probe check-milestone-a check-pending-hashes check-real-endpoints
  check-real-gateway check-routes-order check-sidebar-badge check-sidebar-status check-system-schema check-usage-events
  check-display-and-org check-keys check-migrations check-chat check-chat-stream check-providers check-health check-overview
  check-authn check-onboarding check-sso check-sso-email check-permissions check-provider-balance check-usage-summary check-backup check-reauth check-dictionary check-prices
  check-pricing-drafts check-tracking check-playground check-ui check-ui-visual check-ui-a11y check-unsaved-close check-frontend-pure check-identity-model check-identity-crud check-system-usage-health check-pricing-lookup
)
if [ "$#" -gt 0 ]; then PICK=("$@"); else PICK=("${ALL[@]}"); fi

nfailed=0
failed_list=""
for name in "${PICK[@]}"; do
  start=$(date +%s)
  node "scripts/$name.mjs" > "/tmp/regress-$name.out" 2>&1 &
  pid=$!
  # 看门狗的输出必须丢到 /dev/null：不然它占着输出管道，调用方接到管道末尾（比如接了 tail）要等到它超时才返回
  ( sleep 300; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  watcher=$!
  wait "$pid"
  code=$?
  # 先收掉看门狗里的 sleep，它自己就会退出；直接杀它的话 bash 会打印一条 Terminated 提示
  pkill -P "$watcher" 2>/dev/null
  wait "$watcher" 2>/dev/null
  printf '%-26s 退出码 %-3s %ss\n' "$name" "$code" "$(( $(date +%s) - start ))"
  if [ "$code" -ne 0 ]; then
    nfailed=$((nfailed + 1))
    failed_list="$failed_list $name"
  fi
done
echo "----"
if [ "$nfailed" -eq 0 ]; then
  echo "全部通过（${#PICK[@]} 支）"
  exit 0
fi
echo "没过（$nfailed 支）：$failed_list"
exit 1
