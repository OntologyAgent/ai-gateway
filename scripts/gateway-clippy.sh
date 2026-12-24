#!/usr/bin/env bash
# 数据面 Rust 的 unwrap() / expect() 计数门：只看非测试代码，数量和 scripts/quality-gate.conf 里的基线比。
# 不加 --all-targets：测试代码里用 unwrap / expect 是正常的，不统计。
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO/gateway"
cargo clippy --locked --message-format=json -- -W clippy::unwrap_used -W clippy::expect_used \
  | python3 "$REPO/scripts/quality_gate.py" clippy
