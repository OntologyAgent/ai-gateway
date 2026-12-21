#!/usr/bin/env bash
# 起 / 重启本机联调网关（默认 127.0.0.1:18080）。重复执行即重启：先停旧的，再后台起新的，等 /healthz 通过才返回。
# 口令、库路径、监听地址来自仓库里的 .local/env.sh（不进版本库）。日志追加到 .local/run/gateway.log，进程号记在 .local/run/gateway.pid。
# 第一次用：先跑 scripts/dev-init-env.sh 生成 env.sh，再跑 scripts/dev-init-db.sh 建三个库。停用 scripts/dev-stop.sh。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${AGW_LOCAL_DIR:-$REPO/.local}"
RUN="$DIR/run"
[ -f "$DIR/env.sh" ] || { echo "找不到 $DIR/env.sh：先执行 scripts/dev-init-env.sh" >&2; exit 1; }
mkdir -p "$RUN"
# shellcheck source=env.sh
source "$DIR/env.sh"

# 开发机带 HTTP_PROXY：回环地址必须绕开代理，否则发往 127.0.0.1 的请求会被送去代理。
export NO_PROXY=127.0.0.1,localhost
export no_proxy=127.0.0.1,localhost
# 下面两项不放 env.sh：值太短（"1"、"info"），回归脚本 check-system-config.mjs 会把它误判成「接口泄露了本机配置值」。
# 本机假上游是 http，只在回环监听时才放行。
export GATEWAY_UPSTREAM_ALLOW_HTTP=1
export RUST_LOG="${RUST_LOG:-info}"

LOG="$RUN/gateway.log"
PID_FILE="$RUN/gateway.pid"
PORT="${GATEWAY_LISTEN_ADDR##*:}"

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

stop_pid_file "$PID_FILE" "网关"
other="$(listener "$PORT")"
if [ -n "$other" ]; then
  echo "端口 ${PORT} 被别的进程占着（pid ${other}），不是本脚本起的，不自动杀。先处理它再重跑。" >&2
  exit 1
fi
[ -x "$GATEWAY_BIN" ] || { echo "GATEWAY_BIN 不可执行：$GATEWAY_BIN" >&2; exit 1; }
[ -f "$GATEWAY_REGISTRY_SQLITE_PATH" ] || { echo "登记库不存在：$GATEWAY_REGISTRY_SQLITE_PATH" >&2; exit 1; }

echo "---- $(date '+%Y-%m-%d %H:%M:%S') 启动网关 ----" >> "$LOG"
nohup "$GATEWAY_BIN" >> "$LOG" 2>&1 &
echo $! > "$PID_FILE"

ok=""
for i in $(seq 1 100); do
  if curl -fsS --noproxy '*' -o /dev/null "http://127.0.0.1:$PORT/healthz" 2>/dev/null; then
    ok=1
    break
  fi
  kill -0 "$(cat "$PID_FILE")" 2>/dev/null || break
  sleep 0.2
done
if [ -z "$ok" ]; then
  rm -f "$PID_FILE"
  echo "网关没起来（http://127.0.0.1:${PORT}/healthz 不通），日志末尾：" >&2
  tail -n 20 "$LOG" >&2
  exit 1
fi
echo "网关已就绪：http://127.0.0.1:${PORT}（pid $(cat "$PID_FILE")，日志 ${LOG}）"
