# syntax=docker/dockerfile:1
# AiGateway 管理面镜像 —— 多阶段构建：node 编前端，python 跑 FastAPI（同源托管 dist + /api）。
#
# 构建：bash scripts/build-image.sh
#   脚本会把前端与网关二进制一起备进上下文；镜像里的写路径（/api/change/*）靠那个二进制落库，
#   少了它管理面只能读、不能改，所以脚本宁可构建失败也不产出半成品镜像。
# 运行（令牌只从环境变量来，不进镜像、不写文件）：
#   docker run --rm -p 127.0.0.1:8788:8788 \
#     -e ADMIN_TOKEN -e GATEWAY_ADMIN_TOKEN -e SESSION_SECRET \
#     -e GATEWAY_BASE_URL=http://host.docker.internal:8080 \
#     -e GATEWAY_REGISTRY_SQLITE_PATH=/data/gw-reg.db \
#     -e GATEWAY_KEYS_SQLITE_PATH=/data/gw-keys.db \
#     -e GATEWAY_USAGE_SQLITE_PATH=/data/gw-usage.db \
#     -e AGW_KEK \
#     -v /path/to/db:/data:ro ai-gateway-admin:dev
#   三个库和网关二进制都在镜像外：库按上面的路径挂进来（只读），网关是另一个容器。
#
# 版本对齐：两个基础镜像分别和 aigateway-admin/.nvmrc、.python-version 一致，
# uv 的版本要落在 pyproject.toml 的 required-version 区间里；升级时一起改。
ARG UV_VERSION=0.14.0

# ── 前端 ──────────────────────────────────────────────────────────────────────
FROM node:26.5.0-alpine AS web

# 依赖源可覆盖：企业内网或镜像站改这两个参数即可（另一个是下面的 UV_INDEX_URL），不写死在镜像里。
ARG NPM_REGISTRY=https://registry.npmjs.org/

WORKDIR /app
COPY package.json package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm config set registry "${NPM_REGISTRY}" && npm ci
COPY tsconfig.json tsconfig.app.json tsconfig.node.json vite.config.ts index.html ./
COPY src ./src
COPY public ./public
RUN npm run build

# ── 取 uv ──────────────────────────────────────────────────────────────────────
# COPY --from 里不能用变量，所以单独起一个阶段按 UV_VERSION 取镜像（变量要写在第一个 FROM 之前）；
# 运行阶段只在装依赖那一步临时挂载它
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# ── 运行 ──────────────────────────────────────────────────────────────────────
FROM python:3.14.4-slim

ARG UV_INDEX_URL=https://pypi.org/simple

# UV_PYTHON_DOWNLOADS=never：只用镜像自带的 Python。基础镜像和 .python-version 对不上时构建直接失败，
# 而不是悄悄再下载一个解释器塞进镜像。
ENV PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    ADMIN_DIST=/app/dist \
    GATEWAY_BIN=/app/bin/ai-gateway-passthrough \
    GATEWAY_BASE_URL=http://127.0.0.1:8080

WORKDIR /app

# 依赖按 uv.lock 装。uv.lock 里记的是官方下载地址，换源要绕一步：先导出成带哈希校验的清单，
# 再按 UV_INDEX_URL 指定的源装进镜像自带的 Python。--locked：pyproject.toml 改了却没重新 uv lock 时构建失败。
# 用 install 而不是 sync：sync 会把清单之外的包（镜像自带的 pip）卸掉。
# uv 只在下面这一步里临时挂载进来用（--mount=from=uv），不拷进镜像层，运行镜像里不留安装工具。
COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=from=uv,source=/uv,target=/bin/uv \
    uv export --quiet --locked --no-dev --no-emit-project -o /tmp/requirements.txt \
 && uv pip install --system --index-url "${UV_INDEX_URL}" -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY server ./server
COPY --from=web /app/dist ./dist
# 写路径要用的网关二进制：由 scripts/build-image.sh 备到 bin/ 里
COPY bin/ai-gateway-passthrough ./bin/ai-gateway-passthrough

# 非 root 运行；/app/bin 归 app 所有，二进制要可执行
RUN useradd --create-home --uid 10001 app \
 && chmod 0755 /app/bin/ai-gateway-passthrough \
 && chown -R app:app /app/bin
USER app

EXPOSE 8788

# 存活探针：/api/health 不依赖令牌与库，进程活着就 200（slim 镜像里没有 curl，用 python 探）
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=12 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8788/api/health').read()"]

CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8788"]
