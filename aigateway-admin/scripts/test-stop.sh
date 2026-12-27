#!/usr/bin/env bash
# 停掉并删除本工作树启动的测试环境容器（compose 项目 aigateway-test，且 compose 记录的 working_dir 指向本工作树）。
# 只看容器标签：别的检出启动的测试容器、生产容器、本机联调进程都不碰；没启动过测试环境或 docker 不可用时安静退出。
# 由 orca.yaml 的 archive 调用，也可手动执行。
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(cd "${REPO}/.." && pwd)"
ROOT_PHYSICAL="$(cd "${REPO}/.." && pwd -P)"
PROJECT_FILTER="label=com.docker.compose.project=aigateway-test"
WORKDIR_LABEL="com.docker.compose.project.working_dir"

if ! command -v docker >/dev/null 2>&1; then
  echo "没找到 docker，跳过测试容器清理。"
  exit 0
fi

if ! ids="$(docker ps -aq --filter "${PROJECT_FILTER}" --format '{{.ID}}' 2>/dev/null)"; then
  echo "docker 不可用，跳过测试容器清理。" >&2
  exit 0
fi

removed=0
for id in ${ids}; do
  working_dir="$(docker inspect --format "{{index .Config.Labels \"${WORKDIR_LABEL}\"}}" "${id}" 2>/dev/null || true)"
  if [ "${working_dir}" != "${ROOT}" ] && [ "${working_dir}" != "${ROOT_PHYSICAL}" ]; then
    continue
  fi
  # 先正常停（等进程收尾），停不掉也继续删，别把挂着已删除目录的容器留下来
  docker stop -t 15 "${id}" >/dev/null 2>&1 || true
  if docker rm "${id}" >/dev/null 2>&1 || docker rm -f "${id}" >/dev/null 2>&1; then
    removed=$((removed + 1))
  else
    echo "测试容器 ${id} 没能删除，请检查 docker。" >&2
  fi
done

if [ "${removed}" -gt 0 ]; then
  echo "已停止并删除本工作树的 ${removed} 个测试容器。"
else
  echo "没有需要清理的测试容器。"
fi
exit 0
