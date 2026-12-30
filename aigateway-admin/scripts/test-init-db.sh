#!/usr/bin/env bash
# 初始化测试环境的数据目录（.local/test/data）：配置缺失时补齐，空的三个库建成网关与管理面能启动的结构，
# 没有验收账号时建一个平台超管验收账号。已有配置、已有库里的数据、已有账号一律不动，可重复执行。
# 只读写文件，不构建镜像、不启动容器；起容器见 /Users/luofisher/.orca/process-rules/environments.md。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIR="${AGW_LOCAL_DIR:-$REPO/.local}"
ENV_FILE="${DIR}/test.env"
DATA="${DIR}/test/data"
DB="${DATA}/db"
ADMIN_DB="${DB}/gw-admin.db"
GW_ROOT="${AGW_GATEWAY_ROOT:-$(cd "$REPO/.." && pwd)}"
PY="${PYTHON:-$REPO/.venv/bin/python}"
[ -x "${PY}" ] || PY=python3

bash "${REPO}/scripts/test-init-env.sh" >/dev/null
mkdir -p "${DB}" "${DATA}/backups"

# 配置缺失时补齐验收账号变量；已有配置行保持原样。
set +u
# shellcheck source=/dev/null
source "${ENV_FILE}"
set -u
uat_login="${UAT_ADMIN_LOGIN:-uat-admin}"
uat_password="${UAT_ADMIN_PASSWORD:-}"
if [ -z "${uat_password}" ]; then
  uat_password="$(openssl rand -hex 16)"
  umask 077
  if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?UAT_ADMIN_LOGIN=' "${ENV_FILE}"; then
    printf 'UAT_ADMIN_LOGIN=%s\n' "${uat_login}" >> "${ENV_FILE}"
  fi
  printf 'UAT_ADMIN_PASSWORD=%s\n' "${uat_password}" >> "${ENV_FILE}"
fi
case "${uat_login}" in
  '' | *[!A-Za-z0-9._-]*)
    echo "验收账号登录名只能含字母、数字、点、下划线和连字符：${uat_login}" >&2
    exit 2
    ;;
esac
chmod 600 "${ENV_FILE}"

# ── 登记库：空文件时用仓库里的建表脚本（自带 DeepSeek 示例）──
if [ ! -s "${DB}/gw-reg.db" ]; then
  schema="${GW_ROOT}/gateway/registry-schema.sql"
  [ -f "${schema}" ] || { echo "找不到登记表结构：${schema}" >&2; exit 1; }
  rm -f "${DB}/gw-reg.db" "${DB}/gw-reg.db-journal" "${DB}/gw-reg.db-wal" "${DB}/gw-reg.db-shm"
  sqlite3 "${DB}/gw-reg.db" < "${schema}"
fi

# ── 身份库：空文件时建表，不写夹具数据 ──
if [ ! -s "${DB}/gw-keys.db" ]; then
  rm -f "${DB}/gw-keys.db" "${DB}/gw-keys.db-journal" "${DB}/gw-keys.db-wal" "${DB}/gw-keys.db-shm"
  sqlite3 "${DB}/gw-keys.db" < "${REPO}/scripts/identity-schema.sql"
fi

# ── 用量库：空文件，表由网关启动时自己建 ──
if [ ! -e "${DB}/gw-usage.db" ]; then
  : > "${DB}/gw-usage.db"
fi

# ── 验收账号：已存在（启用中）就不动；管理库为空时由 bootstrap_admin 建库建号 ──
account_exists() {
  [ -s "${ADMIN_DB}" ] || return 1
  local found
  found="$(sqlite3 -readonly "${ADMIN_DB}" "SELECT 1 FROM admin_accounts WHERE lower(login_name)=lower('${uat_login}') AND status='active' LIMIT 1;" 2>/dev/null || true)"
  [ "${found}" = "1" ]
}
if ! account_exists; then
  (cd "${REPO}" && printf '%s\n' "${uat_password}" | "${PY}" -m server.bootstrap_admin \
    --db "${ADMIN_DB}" --login-name "${uat_login}" --display-name "验收账号" --password-stdin >/dev/null)
fi

echo "测试环境数据已就绪：${DATA}（已有配置、数据和账号保持不变）"
echo "验收账号：${uat_login}（登录名与口令在 ${ENV_FILE} 的 UAT_ADMIN_LOGIN / UAT_ADMIN_PASSWORD，文档不展示口令）"
