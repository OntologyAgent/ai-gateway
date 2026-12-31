#!/usr/bin/env bash
# 逐支跑回归脚本，汇总退出码与耗时。会先把 .local/env.sh 里的口径与路径加载进环境：
#   scripts/run-checks.sh                 跑常驻环境能跑的全部
#   scripts/run-checks.sh check-login …   只跑点名的几支（不带 .mjs）
# 前提：scripts/dev-gateway.sh 与 scripts/dev-admin.sh 已经把常驻环境起好，并显式导出
#       AGW_ADMIN_BASE 与 AGW_GATEWAY_BASE 指向隔离回归环境；缺失、非法或指向保留端口
#       （8790/8792/18081/18091/8788）时拒绝运行。check-ui 还需要 5177 前端开发服务在线。
# 单支在独立进程组内运行，超过 5 分钟或收到中断时整组回收（含 uvicorn、临时网关与浏览器），
# 并同步删除该组持有的浏览器锁。每支输出放本次运行独立目录，退出时删除；每支开始前按
# 共享夹具清单补齐缺失的种子行（第二层自愈）。退出码：全过 0，否则 1。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$REPO/scripts/regression-runtime.mjs"
LOCAL="${AGW_LOCAL_DIR:-$REPO/.local}"
ENV_FILE="$LOCAL/env.sh"
cd "$REPO" || exit 1

# 地址校验必须在任何脚本或清理动作之前：拒绝缺失、非法与保留端口。
if ! node "$RUNTIME" --validate-env; then
  echo "回归地址校验失败：请把 AGW_ADMIN_BASE 与 AGW_GATEWAY_BASE 指向隔离回归环境，不能指向保留端口 8788/8790/8792/18081/18091。" >&2
  exit 1
fi

[ -f "$ENV_FILE" ] || { echo "找不到 ${ENV_FILE}：先跑 scripts/dev-init-env.sh" >&2; exit 1; }
# 回归脚本统一用本机测试账号登录（login-helper.mjs 会调 bootstrap_admin 在管理库创建测试账号）。
# 只导出管理库路径、用量库路径与运行态目录，不把口令文件整个 source 进环境：有几支脚本靠「某个变量没设」制造场景
# （例如 check-change-impact 故意在没有用量库路径的临时管理面上模拟影响面不可用，脚本内自行排除该变量）。
export ADMIN_DB="${ADMIN_DB:-$LOCAL/db/gw-admin.db}"
export AGW_LOCAL_DIR="$LOCAL"
export GATEWAY_USAGE_SQLITE_PATH="${GATEWAY_USAGE_SQLITE_PATH:-$LOCAL/db/gw-usage.db}"
export AGW_ADMIN_BASE AGW_GATEWAY_BASE
export AGW_ADMIN_URL="${AGW_ADMIN_URL:-$AGW_ADMIN_BASE}"
export AGW_SYSTEM_BASE="${AGW_SYSTEM_BASE:-$AGW_ADMIN_BASE}"
export AGW_WEB_BASE="${AGW_WEB_BASE:-http://localhost:5177}"
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost

# 浏览器锁目录必须同机共享（与 verify-app 同一协议）：先固定下来，再把子脚本的
# 临时库 / 日志 / 截图收进本次运行目录（退出时一并删除，含被强杀留下的临时文件）。
export AGW_BROWSER_LOCK_DIR="${AGW_BROWSER_LOCK_DIR:-${TMPDIR:-/tmp}/agw-browser-lock-$(id -u)}"
RUN_DIR="$(mktemp -d "${TMPDIR:-/tmp}/agw-regress-XXXXXX")" || exit 1
export TMPDIR="$RUN_DIR/tmp"
mkdir -p "$TMPDIR"
current_pid=""
current_pgid=""

cleanup_run_dir() {
  [ -n "$RUN_DIR" ] && rm -rf "$RUN_DIR"
}

# 回收一个脚本进程组：先记录该组持有的浏览器锁，再 TERM、宽限后 KILL，最后删锁。
cleanup_group() {
  local pid="${1:-}" pgid="${2:-}"
  local locks=""
  if [ -n "$pgid" ]; then
    locks="$(node "$RUNTIME" --list-group-locks "$pgid" 2>/dev/null || true)"
    if kill -0 -- "-$pgid" 2>/dev/null; then
      kill -TERM -- "-$pgid" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 -- "-$pgid" 2>/dev/null || break
        sleep 0.2
      done
      kill -KILL -- "-$pgid" 2>/dev/null || true
    fi
  fi
  if [ -n "$pid" ]; then
    wait "$pid" 2>/dev/null || true
  fi
  if [ -n "$locks" ]; then
    while IFS= read -r lockfile; do
      [ -n "$lockfile" ] && rm -f "$lockfile"
    done <<< "$locks"
  fi
}

on_interrupt() {
  local code="${1:-130}"
  if [ -n "$current_pid" ]; then
    cleanup_group "$current_pid" "$current_pgid"
  fi
  exit "$code"
}
trap 'on_interrupt 130' INT
trap 'on_interrupt 143' TERM
trap cleanup_run_dir EXIT

ALL=(
  check-login check-logout check-kpi check-system-config check-real-keys check-reject-message check-system-version
  check-audit-trail check-change-impact check-endpoint-probe check-milestone-a check-pending-hashes check-real-endpoints
  check-real-gateway check-routes-order check-sidebar-badge check-sidebar-status check-system-schema check-usage-events
  check-display-and-org check-keys check-migrations check-chat check-chat-stream check-providers check-health check-overview
  check-authn check-onboarding check-sso check-sso-email check-permissions check-provider-balance check-usage-summary check-backup check-reauth check-dictionary check-prices
  check-pricing-drafts check-tracking check-playground check-ui check-ui-visual check-ui-a11y check-unsaved-close check-frontend-pure check-identity-model check-identity-crud check-system-usage-health check-pricing-lookup
)
if [ "$#" -gt 0 ]; then PICK=("$@"); else PICK=("${ALL[@]}"); fi

repair_fixtures() {
  local db="$LOCAL/db/gw-reg.db"
  if [ -f "$db" ]; then
    node "$RUNTIME" --repair-fixtures "$db" >/dev/null 2>&1 || true
  fi
}

nfailed=0
failed_list=""
for name in "${PICK[@]}"; do
  # 第二层自愈：前一支出问题时来不及自己清理，下一支开始前补齐缺失的共享种子行
  repair_fixtures
  start=$(date +%s)
  out="$RUN_DIR/$name.out"
  set -m
  node "scripts/$name.mjs" > "$out" 2>&1 &
  current_pid=$!
  set +m
  current_pgid="$current_pid"
  # 看门狗的输出必须丢到 /dev/null：不然它占着输出管道，调用方接到管道末尾（比如接了 tail）要等到它超时才返回
  ( sleep 300; kill -TERM -- "-$current_pgid" 2>/dev/null ) >/dev/null 2>&1 &
  watcher=$!
  wait "$current_pid"
  code=$?
  # 先收掉看门狗里的 sleep，它自己就会退出；直接杀它的话 bash 会打印一条 Terminated 提示
  pkill -P "$watcher" 2>/dev/null
  kill "$watcher" 2>/dev/null
  wait "$watcher" 2>/dev/null
  # 收尾整个进程组（超时、失败留下的子进程或忽略 SIGTERM 的孙进程）并清掉该组持有的浏览器锁
  cleanup_group "$current_pid" "$current_pgid"
  current_pid=""
  current_pgid=""
  printf '%-26s 退出码 %-3s %ss\n' "$name" "$code" "$(( $(date +%s) - start ))"
  if [ "$code" -ne 0 ]; then
    nfailed=$((nfailed + 1))
    failed_list="$failed_list $name"
    if [ -s "$out" ]; then
      echo "---- $name 输出末 20 行 ----"
      tail -n 20 "$out"
    fi
  fi
done
echo "----"
if [ "$nfailed" -eq 0 ]; then
  echo "全部通过（${#PICK[@]} 支）"
  exit 0
fi
echo "没过（$nfailed 支）：$failed_list"
exit 1
