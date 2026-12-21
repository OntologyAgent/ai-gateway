#!/usr/bin/env bash
# 生成本机联调环境的口令文件 .local/env.sh（不进版本库）。只在文件不存在时生成，绝不覆盖已有的——
# 里面的口令被网关、管理面和回归脚本共用，换了就得各处跟着换。口令全部是测试占位值，用 openssl 现生成。
# 生成后接着跑 scripts/dev-init-db.sh（它要读这里的 AGW_LOCAL_VIRTUAL_KEY 来造本机客户端用的密钥）。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${AGW_LOCAL_DIR:-$REPO/.local}"
ENV_FILE="$DIR/env.sh"
if [ -f "$ENV_FILE" ]; then
  echo "已经有一份了，不动它：${ENV_FILE}（要重建就先手工删掉，再跑本脚本和 scripts/dev-init-db.sh）"
  exit 0
fi
mkdir -p "$DIR/db" "$DIR/run"

GW="${AGW_GATEWAY_ROOT:-$(cd "$REPO/.." && pwd)}"
new_secret() { openssl rand -hex 32; }

# 网关管理令牌与网关客户端令牌互不相同
gateway_token="$(new_secret)"
gateway_admin_token="$(new_secret)"
while [ "$gateway_token" = "$gateway_admin_token" ]; do
  gateway_token="$(new_secret)"
done
virtual_key="$(new_secret)"
# 上游密钥存库用的总钥匙（M2.1）：网关拿它解密文，管理面不读
kek="$(new_secret)"

umask 077
cat > "$ENV_FILE" <<EOF
# 本机联调环境的口令与路径。测试占位值，不进版本库（.gitignore 忽略 .local/）。
# 由 scripts/dev-init-env.sh 生成。换口令：删掉本文件，重跑本脚本，再跑 scripts/dev-init-db.sh 重建密钥。
# 口令是不带引号的纯十六进制（回归脚本按行读取）；路径带空格所以加了引号。
# 看口令：source 本文件后 echo "\$GATEWAY_ADMIN_TOKEN"（别贴进聊天或提交）。
export GATEWAY_TOKEN="$gateway_token"
export GATEWAY_ADMIN_TOKEN="$gateway_admin_token"
export AGW_KEK="$kek"
export DEEPSEEK_API_KEY='local-placeholder-not-a-real-upstream-key'
export GATEWAY_LISTEN_ADDR=127.0.0.1:18080
export GATEWAY_KEYS_STORE=sqlite
export GATEWAY_USAGE_SINK=both
export GATEWAY_REGISTRY_SQLITE_PATH='$DIR/db/gw-reg.db'
export GATEWAY_KEYS_SQLITE_PATH='$DIR/db/gw-keys.db'
export GATEWAY_USAGE_SQLITE_PATH='$DIR/db/gw-usage.db'
# 管理面独占的认证库（账号 / 邀请 / 服务端会话 / 认证审计），管理面自建表，网关不读
export ADMIN_DB='$DIR/db/gw-admin.db'
export GATEWAY_UPSTREAM_BASE_URL=https://api.deepseek.com/anthropic
export GATEWAY_BIN='$GW/gateway/target/debug/ai-gateway-passthrough'
export GATEWAY_BASE_URL=http://127.0.0.1:18080
# 网关是虚拟 key 模式（GATEWAY_KEYS_STORE=sqlite），静态的 GATEWAY_TOKEN 会被 401；客户端的 Authorization: Bearer 后面填这一行。
export AGW_LOCAL_VIRTUAL_KEY="$virtual_key"
EOF
chmod 600 "$ENV_FILE"
echo "已生成 ${ENV_FILE}（权限 600）。下一步：scripts/dev-init-db.sh"
