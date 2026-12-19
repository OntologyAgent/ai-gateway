#!/usr/bin/env bash
# 本地/内网起管理面。口令一律从环境变量读，缺了直接退出——脚本里不留任何默认口令。
#
#   export GATEWAY_ADMIN_TOKEN=$(openssl rand -hex 32)    # 网关管理令牌（管理面调网关管理接口用）
#   npm run api
#
# 管理面登录只认个人账号（登录名 + 密码），不再有共享口令。首次用本机命令初始化首个管理员：
#   ADMIN_DB=$AGW_LOCAL_DIR/db/gw-admin.db ./.venv/bin/python -m server.bootstrap_admin --login-name admin
# 输出的一次性邀请链接交给本人打开设密。管理库 ADMIN_DB 默认 $AGW_LOCAL_DIR/db/gw-admin.db，
# 管理面首次访问时自建表；网关不读。
set -euo pipefail

cd "$(dirname "$0")/.."

missing=()
[ -n "${GATEWAY_ADMIN_TOKEN:-}" ] || missing+=("GATEWAY_ADMIN_TOKEN")
if [ "${#missing[@]}" -gt 0 ]; then
  printf '缺少环境变量：%s\n' "${missing[*]}" >&2
  echo "它不提供默认值。生成方式：" >&2
  echo '  export GATEWAY_ADMIN_TOKEN=$(openssl rand -hex 32)' >&2
  exit 1
fi


# 非口令项给本地默认值，仍可用环境变量覆盖
export GATEWAY_BASE_URL="${GATEWAY_BASE_URL:-http://127.0.0.1:18080}"
export GATEWAY_BIN="${GATEWAY_BIN:-../gateway/target/debug/ai-gateway-passthrough}"
# 三个库默认放本仓库的 .local/db（已忽略，不进版本库），与各回归脚本的 LOCAL 一致；用 AGW_LOCAL_DIR 改运行态目录
AGW_LOCAL_DIR="${AGW_LOCAL_DIR:-.local}"
export GATEWAY_REGISTRY_SQLITE_PATH="${GATEWAY_REGISTRY_SQLITE_PATH:-$AGW_LOCAL_DIR/db/gw-reg.db}"
export GATEWAY_KEYS_SQLITE_PATH="${GATEWAY_KEYS_SQLITE_PATH:-$AGW_LOCAL_DIR/db/gw-keys.db}"
export GATEWAY_USAGE_SQLITE_PATH="${GATEWAY_USAGE_SQLITE_PATH:-$AGW_LOCAL_DIR/db/gw-usage.db}"
# 管理面独占的身份认证库（账号 / 邀请 / 服务端会话 / 认证审计）；网关不读
export ADMIN_DB="${ADMIN_DB:-$AGW_LOCAL_DIR/db/gw-admin.db}"

if [ ! -x "${GATEWAY_BIN}" ]; then
  echo "GATEWAY_BIN 指向的二进制不存在或不可执行：${GATEWAY_BIN}" >&2
  echo "先在网关仓库 cargo build --locked，或用 GATEWAY_BIN 显式指定" >&2
  exit 1
fi

exec ./.venv/bin/uvicorn server.main:app --port "${ADMIN_PORT:-8788}"
