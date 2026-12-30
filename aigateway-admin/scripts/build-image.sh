#!/usr/bin/env bash
# 构建管理面镜像（aigateway-admin）。默认打 aigateway-admin:dev，可用 AGW_ADMIN_IMAGE 改。
#
# 镜像里的写路径（/api/change/*）要靠网关二进制落库，所以构建前先把它备进上下文 bin/：
#   1) AGW_GATEWAY_BIN 指定了就直接用（调用方自己保证是 Linux 可执行文件）；
#   2) 否则从网关镜像里取：AGW_GATEWAY_IMAGE 显式指定就用它；不指定就按兄弟仓库当前的
#      Dockerfile 现建 ai-gateway-passthrough:local（docker 层缓存了，重跑很快）。
#      不捡本机已有的同名镜像——旧镜像里的二进制可能是旧代码，admin apply 的行为会跟仓库不一致；
#   3) 取出来不是 ELF（比如误用了本机 macOS 编的二进制）就报错退出——
#      镜像里跑不了它，宁可构建失败也不产出「只能读不能改」的半成品。
# 构建完把 bin/ 里的副本删掉（它只是构建输入，不该留在仓库里）。
#
# 构建代理开关 AGW_BUILD_PROXY（默认关闭；细节同仓库根 scripts/build-images.sh）：
#   不设 / 空 / 0：不传任何代理相关 build-arg，行为不变。
#   1：清空 NO_PROXY / no_proxy，沿用 BuildKit 注入的 HTTP_PROXY / HTTPS_PROXY（Docker Desktop 默认
#      host.docker.internal:7897），避免 apt/npm/uv 被 NO_PROXY 绕开代理直连超时。
#   代理地址（如 http://host.docker.internal:7897）：显式传入 HTTP_PROXY / HTTPS_PROXY 及小写版本，
#      并清空 NO_PROXY / no_proxy。
#   开关作用于本脚本里的两次 docker build（缺省时现建网关镜像、管理面镜像本身）。
#
# 用法：bash scripts/build-image.sh
#       AGW_ADMIN_IMAGE=aigateway-admin:0.1 bash scripts/build-image.sh
#       AGW_GATEWAY_IMAGE=ai-gateway-passthrough:dev bash scripts/build-image.sh
#       AGW_BUILD_PROXY=1 bash scripts/build-image.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TAG="${AGW_ADMIN_IMAGE:-aigateway-admin:dev}"
GW_ROOT="${AGW_GATEWAY_ROOT:-$(cd "$REPO/.." && pwd)/gateway}"
GW_IMAGE="${AGW_GATEWAY_IMAGE:-}"
BIN_OUT="$REPO/bin/ai-gateway-passthrough"
CONTAINER_PATH=/usr/local/bin/ai-gateway-passthrough
TMP_CONTAINER="agw-admin-bin-$$"

PROXY_ARGS=()
case "${AGW_BUILD_PROXY:-}" in
  '' | 0)
    ;;
  1)
    PROXY_ARGS=(--build-arg NO_PROXY= --build-arg no_proxy=)
    ;;
  *://*)
    PROXY_URL="${AGW_BUILD_PROXY%/}"
    PROXY_ARGS=(
      --build-arg "HTTP_PROXY=${PROXY_URL}"
      --build-arg "HTTPS_PROXY=${PROXY_URL}"
      --build-arg "http_proxy=${PROXY_URL}"
      --build-arg "https_proxy=${PROXY_URL}"
      --build-arg NO_PROXY=
      --build-arg no_proxy=
    )
    ;;
  *)
    echo "AGW_BUILD_PROXY 只支持 1 或代理地址（如 http://host.docker.internal:7897）：${AGW_BUILD_PROXY}" >&2
    exit 2
    ;;
esac

cleanup() {
  docker rm -f "$TMP_CONTAINER" >/dev/null 2>&1 || true
  rm -f "$BIN_OUT"
  rmdir "$REPO/bin" 2>/dev/null || true
}
trap cleanup EXIT

mkdir -p "$REPO/bin"

if [ -n "${AGW_GATEWAY_BIN:-}" ]; then
  cp "${AGW_GATEWAY_BIN}" "$BIN_OUT"
else
  if [ -z "$GW_IMAGE" ]; then
    GW_IMAGE="ai-gateway-passthrough:local"
    echo "按网关仓库当前源码构建 ${GW_IMAGE}"
    docker build ${PROXY_ARGS[@]+"${PROXY_ARGS[@]}"} --build-arg GATEWAY_BUILD_COMMIT="$(git -C "$GW_ROOT" rev-parse HEAD)" -t "$GW_IMAGE" "$GW_ROOT"
  fi
  echo "从网关镜像取二进制：${GW_IMAGE}"
  docker create --name "$TMP_CONTAINER" "$GW_IMAGE" >/dev/null
  docker cp "$TMP_CONTAINER:$CONTAINER_PATH" "$BIN_OUT" >/dev/null
  docker rm -f "$TMP_CONTAINER" >/dev/null
fi

# 必须是 Linux 可执行文件，否则镜像里会 exec format error（本机 macOS 编的二进制就是这种）
if ! file "$BIN_OUT" | grep -q 'ELF'; then
  echo "取到的二进制不是 Linux ELF，镜像里跑不了：$(file -b "$BIN_OUT")" >&2
  echo "用 AGW_GATEWAY_BIN 指向一个 Linux 版，或先建网关镜像再重跑。" >&2
  exit 1
fi

echo "构建 ${TAG}（网关二进制来自 ${BIN_OUT}）"
docker build ${PROXY_ARGS[@]+"${PROXY_ARGS[@]}"} -t "$TAG" "$REPO"
echo "已构建 ${TAG}"
