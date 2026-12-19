#!/usr/bin/env bash
# 数据面 Rust 单元测试覆盖率门：用 -C instrument-coverage 只重编本包测试目标，
# 跑 622 条单元测试并用 llvm-cov 统计 gateway/src 行覆盖率（默认阈值 80%）。
# 用法：scripts/gateway-coverage.sh [阈值]   或 RUST_COVERAGE_MIN=80 scripts/gateway-coverage.sh
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO/gateway"
THRESHOLD="${1:-${RUST_COVERAGE_MIN:-80}}"
TMP="$(mktemp -d)"
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT

LLVM_PROFDATA="$(xcrun -f llvm-profdata 2>/dev/null || command -v llvm-profdata || true)"
LLVM_COV="$(xcrun -f llvm-cov 2>/dev/null || command -v llvm-cov || true)"
if [ -z "$LLVM_PROFDATA" ] || [ -z "$LLVM_COV" ]; then
  echo "缺少 llvm-profdata / llvm-cov（macOS 用 xcrun；Linux 装 rustup component add llvm-tools-preview）" >&2
  exit 1
fi

cargo rustc --locked --profile test --bin ai-gateway-passthrough \
  --message-format=json -- -C instrument-coverage >"$TMP/artifact.json"
BIN="$(python3 - "$TMP/artifact.json" <<'PY'
import json, sys
exes = []
for line in open(sys.argv[1], encoding="utf-8"):
    try:
        obj = json.loads(line)
    except ValueError:
        continue
    if obj.get("reason") == "compiler-artifact" and obj.get("executable"):
        if "bin" in (obj.get("target") or {}).get("kind", []):
            exes.append(obj["executable"])
print(exes[-1] if exes else "")
PY
)"
if [ -z "$BIN" ] || [ ! -x "$BIN" ]; then
  echo "没有拿到插桩后的测试二进制" >&2
  exit 1
fi

if ! LLVM_PROFILE_FILE="$TMP/unit-%p.profraw" "$BIN" >"$TMP/test.out" 2>&1; then
  cat "$TMP/test.out" >&2
  echo "网关单元测试未通过" >&2
  exit 1
fi
tail -n 2 "$TMP/test.out" | head -n 1

"$LLVM_PROFDATA" merge -sparse "$TMP"/*.profraw -o "$TMP/merged.profdata"
REPORT="$TMP/report.txt"
"$LLVM_COV" report "$BIN" -instr-profile="$TMP/merged.profdata" \
  --ignore-filename-regex='(\.cargo|\.rustup|/registry/)' >"$REPORT"
TOTAL_LINE="$(grep -E '^TOTAL ' "$REPORT" | tail -n 1)"
printf '%s\n' "$TOTAL_LINE"
COVER="$(printf '%s\n' "$TOTAL_LINE" | awk '{print $10}' | tr -d '%')"
if [ -z "$COVER" ]; then
  echo "无法解析覆盖率输出" >&2
  exit 1
fi
python3 - "$COVER" "$THRESHOLD" <<'PY'
import sys
cover, threshold = float(sys.argv[1]), float(sys.argv[2])
print(f"[gateway-coverage] 行覆盖率 {cover:.2f}%（门限 {threshold:.0f}%）")
if cover < threshold:
    print(f"[gateway-coverage] 未达门限：{cover:.2f}% < {threshold:.0f}%", file=sys.stderr)
    sys.exit(1)
PY
