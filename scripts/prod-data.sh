#!/usr/bin/env bash
# 生产数据的备份与恢复。发版（docs/release.md 第 4 步）和回滚（第 6 步）只通过本脚本动生产数据，
# 这样调用方的命令行里不出现数据目录路径，人和运维工程师用的是同一段逻辑。
#
# 用法（在仓库根目录）：
#   scripts/prod-data.sh backup <旧版本号>        停服务后调用；整目录复制，备份名 backup-v<版本>-<时间>
#   scripts/prod-data.sh restore <备份名>          停服务后调用；先确认备份存在，再把当前数据留档为 failed-<时间>
#
# 数据目录默认在管理面的本地运行态目录下，可用 AGW_PROD_DIR 覆盖（测试用）。
# 退出码：0 成功，2 前置条件不满足（没有数据、备份不存在、生产容器还在跑）。
set -uo pipefail

PROD_DIR="${AGW_PROD_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/aigateway-admin/.local/prod}"
DATA="$PROD_DIR/data"
TAG="[prod-data]"

fail() { echo "$TAG $*" >&2; exit 2; }

# 生产容器还在跑时不能动数据：库被打开着，复制出来的是半截文件
# docker 不可用视为「无法确认」，同样拒绝，不默认安全
if ! docker ps --format '{{.Names}}' >/dev/null 2>&1; then
  fail "docker 不可用，无法确认生产容器是否已停止"
fi
running="$(docker ps --format '{{.Names}}' | { grep -xE 'aigw-prod|aigw-admin-prod' || :; })"
# 变量一律写 ${name}：macOS 自带的 bash 3.2 在 set -u 下会把紧跟变量名的多字节字符
# （中文、全角标点）当成变量名的一部分，报「unbound variable」。
[ -z "${running}" ] || fail "生产容器还在运行（${running}），先执行 docker compose -f compose.prod.yaml down"

case "${1:-}" in
  backup)
    version="${2:-}"
    [ -n "${version}" ] || fail "用法：prod-data.sh backup <旧版本号>"
    [ -d "${DATA}" ] || fail "找不到生产数据目录"
    name="backup-v${version#v}-$(date +%Y%m%d-%H%M%S)"
    cp -a "${DATA}" "${PROD_DIR}/${name}" || fail "备份失败"
    echo "${name}"
    ;;
  restore)
    target="${2:-}"
    [ -n "${target}" ] || fail "用法：prod-data.sh restore <备份名>"
    # 只接受本目录下、以 backup- 开头的名字，拒绝任何带路径分隔符的输入
    case "${target}" in
      backup-*) ;;
      *) fail "备份名只能是以 backup- 开头的目录名：${target}" ;;
    esac
    src="${PROD_DIR}/${target}"
    [ -d "${src}" ] || fail "备份不存在：${target}"
    [ -d "${DATA}" ] || fail "找不到生产数据目录"
    # 回滚前的那份数据不直接丢，留档便于事后排查迁移问题
    keep="failed-$(date +%Y%m%d-%H%M%S)"
    mv "${DATA}" "${PROD_DIR}/${keep}" || fail "留档当前数据失败"
    cp -a "${src}" "${DATA}" || fail "恢复失败；当前数据已留档为 ${keep}"
    echo "已从 ${target} 恢复，回滚前的数据留档为 ${keep}"
    ;;
  *)
    fail "用法：prod-data.sh backup <旧版本号> | restore <备份名>"
    ;;
esac
