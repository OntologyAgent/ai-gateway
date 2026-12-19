#!/usr/bin/env bash
# 停掉本机联调的网关与管理面（dev-gateway.sh / dev-admin.sh 起的那两个）。只认 pid 文件，不依赖 env.sh——env.sh 坏了也要能停。
# 回归脚本自己起的临时管理面、临时网关不归这里管（它们用完会自己收），只在最后提醒一句。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN="$REPO/.local/run"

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

stop_pid_file "$RUN/gateway.pid" "网关"
stop_pid_file "$RUN/admin.pid" "管理面"

left=0
for port in 18080 8788; do
  pid="$(listener "$port")"
  if [ -n "$pid" ]; then
    echo "注意：端口 ${port} 还有进程在听（pid ${pid}），不是本脚本目录起的，没动它。" >&2
    left=1
  fi
done
[ "$left" -eq 0 ] && echo "网关与管理面都已停止。"
exit 0
