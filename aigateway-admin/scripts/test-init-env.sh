#!/usr/bin/env bash
# 生成测试环境的口令文件 .local/test.env（不进版本库）。只在文件不存在时生成，绝不覆盖已有的——
# 里面的令牌被网关、管理面与验收账号共用，换了就得各处跟着换。口令全部是测试占位值，用 openssl 现生成。
# 只生成配置，不建数据目录、不启动容器；数据与验收账号由 scripts/test-init-db.sh 初始化。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${AGW_LOCAL_DIR:-$REPO/.local}"
ENV_FILE="${DIR}/test.env"
if [ -f "${ENV_FILE}" ]; then
  echo "已经有一份了，不动它：${ENV_FILE}"
  exit 0
fi
mkdir -p "${DIR}"

new_secret() { openssl rand -hex 32; }

# #438 测试侧缓解：总钥匙解码后末字节若是 ASCII 空白，旧版网关会把它裁成 31 字节。
# 生成时重采样避开这六类字节；只检查十六进制末两位，不打印生成值。
kek_tail_is_ascii_whitespace() {
  case "$(printf '%s' "${1: -2}" | tr '[:upper:]' '[:lower:]')" in
    09|0a|0b|0c|0d|20) return 0 ;;
    *) return 1 ;;
  esac
}

gateway_token="$(new_secret)"
gateway_admin_token="$(new_secret)"
while [ "${gateway_admin_token}" = "${gateway_token}" ]; do
  gateway_admin_token="$(new_secret)"
done
upstream_api_key="$(new_secret)"
while [ "${upstream_api_key}" = "${gateway_token}" ] || [ "${upstream_api_key}" = "${gateway_admin_token}" ]; do
  upstream_api_key="$(new_secret)"
done
kek="$(new_secret)"
while [ "${kek}" = "${gateway_token}" ] || [ "${kek}" = "${gateway_admin_token}" ] || [ "${kek}" = "${upstream_api_key}" ] || kek_tail_is_ascii_whitespace "${kek}"; do
  kek="$(new_secret)"
done
uat_password="$(openssl rand -hex 16)"
while [ "${uat_password}" = "${gateway_token}" ] || [ "${uat_password}" = "${gateway_admin_token}" ] || [ "${uat_password}" = "${upstream_api_key}" ] || [ "${uat_password}" = "${kek}" ]; do
  uat_password="$(openssl rand -hex 16)"
done

umask 077
cat > "${ENV_FILE}" <<EOF
# 测试环境的口令与变量。测试占位值，不进版本库（.gitignore 忽略 .local/）。
# 由 scripts/test-init-env.sh 生成，已存在就不覆盖；换口令要删掉本文件再重跑本脚本和 scripts/test-init-db.sh。
# 验收账号的登录名与口令也在这里（UAT_ADMIN_LOGIN / UAT_ADMIN_PASSWORD）；只看不贴，不进聊天或提交。
GATEWAY_TOKEN=${gateway_token}
GATEWAY_ADMIN_TOKEN=${gateway_admin_token}
DEEPSEEK_API_KEY=${upstream_api_key}
AGW_KEK=${kek}
UAT_ADMIN_LOGIN=uat-admin
UAT_ADMIN_PASSWORD=${uat_password}
EOF
chmod 600 "${ENV_FILE}"
echo "已生成 ${ENV_FILE}（权限 600）。数据与验收账号：scripts/test-init-db.sh"
