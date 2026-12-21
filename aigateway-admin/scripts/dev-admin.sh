#!/usr/bin/env bash
# 起 / 重启本机联调管理面（默认 127.0.0.1:8788）。重复执行即重启：先停旧的，再后台起新的，等 /api/health 通过才返回。
# 网关管理令牌、网关地址与运行态路径来自仓库里的 .local/env.sh（不进版本库）。日志追加到 .local/run/admin.log，进程号记在 .local/run/admin.pid。
# 停用 scripts/dev-stop.sh。端口用 ADMIN_PORT 改（默认 8788）。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${AGW_LOCAL_DIR:-$REPO/.local}"
RUN="$DIR/run"
[ -f "$DIR/env.sh" ] || { echo "找不到 $DIR/env.sh：先执行 scripts/dev-init-env.sh" >&2; exit 1; }
mkdir -p "$RUN"
# shellcheck source=env.sh
source "$DIR/env.sh"
# 管理面独占的身份认证库（账号 / 邀请 / 服务端会话 / 认证审计）；网关不读
export ADMIN_DB="${ADMIN_DB:-$DIR/db/gw-admin.db}"

# 开发机带 HTTP_PROXY：管理面服务端要访问网关的回环地址，也得绕开代理。
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost

ADMIN_ROOT="${AGW_ADMIN_ROOT:-$REPO}"
PORT="${ADMIN_PORT:-8788}"
LOG="$RUN/admin.log"
PID_FILE="$RUN/admin.pid"

# 停掉 pid 文件里记的进程并等它退出；文件不在、或进程早没了，就只把文件清掉。
stop_pid_file() {
  local file="$1" label="$2" pid i
  [ -f "$file" ] || return 0
  pid="$(cat "$file" 2>/dev/null || true)"
  rm -f "$file"
  case "$pid" in '' | *[!0-9]*) return 0 ;; esac
  kill -0 "$pid" 2>/dev/null || return 0
  kill "$pid"
  for i in $(seq 1 50); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "已停止${label}（pid ${pid}）"
      return 0
    fi
    sleep 0.1
  done
  kill -9 "$pid"
  echo "已强制停止${label}（pid ${pid}）"
}

# 端口上现在是谁在听（只取第一个进程号）；没人听就输出空。
listener() {
# lsof 在「没人听」时返回非零，套上 pipefail 会把 set -e 触发掉，所以兜一层。
  { lsof -nP -iTCP:"$1" -sTCP:LISTEN -t 2>/dev/null || true; } | head -n 1
}

stop_pid_file "$PID_FILE" "管理面"
other="$(listener "$PORT")"
if [ -n "$other" ]; then
  echo "端口 ${PORT} 被别的进程占着（pid ${other}），不是本脚本起的，不自动杀。先处理它再重跑。" >&2
  exit 1
fi
[ -x "$ADMIN_ROOT/.venv/bin/uvicorn" ] || { echo "管理面虚拟环境里没有 uvicorn：$ADMIN_ROOT/.venv/bin/uvicorn" >&2; exit 1; }
[ -d "$ADMIN_ROOT/dist" ] || { echo "管理面前端产物不存在：$ADMIN_ROOT/dist（先 npm run build）" >&2; exit 1; }
[ -n "${GATEWAY_ADMIN_TOKEN:-}" ] || { echo "env.sh 里没有 GATEWAY_ADMIN_TOKEN" >&2; exit 1; }

echo "---- $(date '+%Y-%m-%d %H:%M:%S') 启动管理面 ----" >> "$LOG"
(
  cd "$ADMIN_ROOT"
  nohup "$ADMIN_ROOT/.venv/bin/uvicorn" server.main:app --host 127.0.0.1 --port "$PORT" >> "$LOG" 2>&1 &
  echo $! > "$PID_FILE"
)

ok=""
for i in $(seq 1 100); do
  if curl -fsS --noproxy '*' -o /dev/null "http://127.0.0.1:$PORT/api/health" 2>/dev/null; then
    ok=1
    break
  fi
  kill -0 "$(cat "$PID_FILE")" 2>/dev/null || break
  sleep 0.2
done
if [ -z "$ok" ]; then
  rm -f "$PID_FILE"
  echo "管理面没起来（http://127.0.0.1:${PORT}/api/health 不通），日志末尾：" >&2
  tail -n 20 "$LOG" >&2
  exit 1
fi
echo "管理面已就绪：http://127.0.0.1:${PORT}（pid $(cat "$PID_FILE")，日志 ${LOG}）"
