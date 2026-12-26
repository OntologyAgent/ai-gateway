#!/usr/bin/env bash
# 一次构建两个镜像：数据面 ai-gateway-passthrough 和管理面 aigateway-admin，用同一个 tag。
# 测试环境用 :test，生产发版用版本号（如 v1.7.0，和 compose.prod.yaml 一致）。
#
# 用法：scripts/build-images.sh [tag]      tag 默认 test
#   scripts/build-images.sh test           → ai-gateway-passthrough:test / aigateway-admin:test
#   scripts/build-images.sh v1.7.0         → ai-gateway-passthrough:v1.7.0 / aigateway-admin:v1.7.0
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

COMMIT="$(git -C "$REPO" rev-parse HEAD)"
if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
  echo "注意：工作树有未提交改动，镜像会按工作树内容构建，但镜像里记的提交号只是 HEAD（$COMMIT）。" >&2
fi

GW_IMAGE="ai-gateway-passthrough:$TAG"
ADMIN_IMAGE="aigateway-admin:$TAG"

echo "构建 ${GW_IMAGE}（提交 ${COMMIT}）"
docker build --build-arg GATEWAY_BUILD_COMMIT="$COMMIT" -t "$GW_IMAGE" "$REPO/gateway"

echo "构建 ${ADMIN_IMAGE}（网关二进制取自 ${GW_IMAGE}）"
AGW_GATEWAY_IMAGE="$GW_IMAGE" AGW_ADMIN_IMAGE="$ADMIN_IMAGE" bash "$REPO/aigateway-admin/scripts/build-image.sh"

echo "已构建：${GW_IMAGE}、${ADMIN_IMAGE}"
