# syntax=docker/dockerfile:1
# AiGateway Anthropic Messages 原样直通验证器 —— 多阶段构建。
# 运行镜像只含二进制：distroless、非 root、无 shell。
#
# 构建：docker build --build-arg GATEWAY_BUILD_COMMIT=$(git rev-parse HEAD) -t ai-gateway-passthrough ./gateway
#       构建上下文里没有 .git（见 .dockerignore），提交号只能这样传；不传则 /admin/version 报 unknown。
# 运行：docker run -p 127.0.0.1:8080:8080 -e DEEPSEEK_API_KEY -e GATEWAY_TOKEN \
#         -e GATEWAY_LISTEN_ADDR=0.0.0.0:8080 ai-gateway-passthrough

# ── build ────────────────────────────────────────────────────────────────────
FROM rust:1-bookworm AS build

# crates.io 镜像通过 build arg 注入，不写死；CI 可覆盖为官方源。
ARG RSPROXY_SPARSE=https://rsproxy.cn/index/

# 构建提交号：build.rs 在镜像里跑不了 git，只能由构建参数传入（编译期嵌进二进制，供 /admin/version）。
ARG GATEWAY_BUILD_COMMIT=unknown
ENV GATEWAY_BUILD_COMMIT=$GATEWAY_BUILD_COMMIT

WORKDIR /app

# aws-lc-sys（reqwest 的 rustls 后端）需要 C 编译器 + cmake。
# rust:1-bookworm 基于 buildpack-deps，已带 gcc；这里只补 cmake 保险。
RUN apt-get update \
 && apt-get install -y --no-install-recommends cmake \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p ~/.cargo \
 && printf '[source.crates-io]\nreplace-with = "rsproxy-sparse"\n[source.rsproxy-sparse]\nregistry = "sparse+%s"\n' "$RSPROXY_SPARSE" > ~/.cargo/config.toml

# 只拷 manifest + src + 模板目录：tests/ 由 .dockerignore 排除，cargo build 不需要它们。
# provider-presets.json 必须带上：presets.rs 用 include_str!("../provider-presets.json")
# 在编译期把它嵌进二进制，漏了就是编译失败（这个坑踩过一次）。
# 不用「先拷 manifest 预编译依赖」的 stub 技巧——本 crate 有多个模块，stub 阶段编不过；
# 直接全量拷贝，牺牲依赖层缓存换可靠。
COPY Cargo.toml Cargo.lock build.rs ./
COPY provider-presets.json ./
COPY src ./src

# --locked：Cargo.lock 必须与 Cargo.toml 一致，否则构建失败（不静默改锁文件）。
RUN cargo build --release --locked

# ── runtime ──────────────────────────────────────────────────────────────────
FROM gcr.io/distroless/cc-debian12:nonroot

COPY --from=build /app/target/release/ai-gateway-passthrough /usr/local/bin/ai-gateway-passthrough

EXPOSE 8080
USER nonroot:nonroot

# distroless 没有 shell / curl，所以这里写不了 HEALTHCHECK；
# 存活探针由外层编排或反代直接 GET /healthz（恒 200、不访问上游、cache-control: no-store）。
ENTRYPOINT ["/usr/local/bin/ai-gateway-passthrough"]
