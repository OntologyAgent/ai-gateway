#!/usr/bin/env bash
# 一次构建两个镜像：数据面 ai-gateway-passthrough 和管理面 aigateway-admin，用同一个 tag。
# 测试环境用 :test，生产发版用版本号（如 v1.7.0，和 compose.prod.yaml 一致）。
#
# 用法：scripts/build-images.sh [tag]      tag 默认 test
#   scripts/build-images.sh test           → ai-gateway-passthrough:test / aigateway-admin:test
#   scripts/build-images.sh v1.7.0         → ai-gateway-passthrough:v1.7.0 / aigateway-admin:v1.7.0
#
# 镜像构建代理开关（环境变量 AGW_BUILD_PROXY，默认关闭，不设时不传任何代理相关 build-arg）：
#   AGW_BUILD_PROXY=1 scripts/build-images.sh test
#       清空构建容器里的 NO_PROXY / no_proxy，让 BuildKit 注入的 HTTP_PROXY / HTTPS_PROXY
#       （Docker Desktop 默认是 http://host.docker.internal:7897）对 apt、npm、uv、cargo 生效。
#       Docker Desktop 默认注入的 NO_PROXY 含 deb.debian.org，不关掉的话 apt 会绕过代理直连，
#       慢到超时。网关镜像和管理面镜像都会带上这两项 build-arg。
#   AGW_BUILD_PROXY=http://host.docker.internal:7897 scripts/build-images.sh test
#       显式指定代理地址：传入 HTTP_PROXY / HTTPS_PROXY 及小写版本，并同样清空 NO_PROXY / no_proxy。
#       容器里 127.0.0.1 是容器自己，连宿主机上的代理请写宿主机可达地址（Docker Desktop 用 host.docker.internal）。
#   不设、为空或为 0 时行为与未加开关完全一致，无代理环境默认直连。
#   这些都是 BuildKit 预定义的代理参数，不写进镜像，也不进层缓存键（切换开关仍可命中已有层缓存）。
#
# 管理面镜像复用刚构建好的网关镜像取 Linux 二进制，不重复构建。镜像里的提交号记的是当前 HEAD；
# 工作树有未提交改动时会提示，但这不改变镜像内容与提交号不一致的事实。
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TAG="${1:-test}"
if [ "$#" -gt 1 ]; then
  echo "用法：scripts/build-images.sh [tag]" >&2
  exit 2
fi
case "$TAG" in
  '' | *[!A-Za-z0-9._-]*)
    echo "镜像 tag 只能含字母、数字、点、下划线和连字符：$TAG" >&2
    exit 2
    ;;
esac

# 代理 build-arg：默认什么都不传，保持无代理环境原样；开关细节见文件头注释。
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

COMMIT="$(git -C "$REPO" rev-parse HEAD)"
if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
  echo "注意：工作树有未提交改动，镜像会按工作树内容构建，但镜像里记的提交号只是 HEAD（${COMMIT}）。" >&2
fi

GW_IMAGE="ai-gateway-passthrough:$TAG"
ADMIN_IMAGE="aigateway-admin:$TAG"

echo "构建 ${GW_IMAGE}（提交 ${COMMIT}）"
docker build ${PROXY_ARGS[@]+"${PROXY_ARGS[@]}"} --build-arg GATEWAY_BUILD_COMMIT="$COMMIT" -t "$GW_IMAGE" "$REPO/gateway"

echo "构建 ${ADMIN_IMAGE}（网关二进制取自 ${GW_IMAGE}）"
AGW_BUILD_PROXY="${AGW_BUILD_PROXY:-}" \
  AGW_GATEWAY_IMAGE="$GW_IMAGE" \
  AGW_ADMIN_IMAGE="$ADMIN_IMAGE" \
  bash "$REPO/aigateway-admin/scripts/build-image.sh"

echo "已构建：${GW_IMAGE}、${ADMIN_IMAGE}"
