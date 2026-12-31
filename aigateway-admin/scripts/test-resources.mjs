// #426：回归脚本并发资源隔离辅助（COO 2026-12-31 test-plan 新规）。
// 动态申请空闲端口、按运行创建独立临时目录，并把网关/不可达地址做成环境变量可覆盖；
// 并行 worktree 或 slot 同时跑回归时，脚本不共享固定端口与临时文件。
// 另提供相对当前时刻的时间窗口辅助（COO 2027-01-01 test-plan 新规）：回归脚本不得硬编码
// 绝对日期做「未来生效 / 已过期」断言，未来生效与过去夹具一律从运行时刻的锚点推算。
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

export const MINUTE_MS = 60 * 1000;
export const HOUR_MS = 60 * MINUTE_MS;
export const DAY_MS = 24 * HOUR_MS;

/** 本次运行的整分钟锚点（毫秒）；一次运行内多次取偏移用同一锚点，窗口不会漂移。 */
export function nowAnchor() {
  return Math.floor(Date.now() / MINUTE_MS) * MINUTE_MS;
}

/** 把毫秒时间戳格式化成 UTC 秒级 RFC 3339（YYYY-MM-DDTHH:MM:SSZ）。 */
export function utcSeconds(ms) {
  return new Date(ms).toISOString().replace(".000Z", "Z");
}

/** 申请一个本机空闲端口（监听 0 由系统分配后立即释放）。 */
export function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = address && typeof address === "object" ? address.port : 0;
      server.close(() => resolve(port));
    });
  });
}

/** 本次运行独占的临时目录（调用方负责清理）。 */
export function tempDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix + "-"));
}

/** 真实/隔离网关地址，可用 AGW_GATEWAY_BASE 覆盖。 */
export function gatewayBase() {
  return (process.env.AGW_GATEWAY_BASE ?? "http://127.0.0.1:18080").replace(/\/$/, "");
}

/** 预期不可达的管理面上游地址，可用 AGW_UNREACHABLE_URL 覆盖（默认 discards 端口，仅作目标不监听）。 */
export function unreachableUrl() {
  return process.env.AGW_UNREACHABLE_URL ?? "http://127.0.0.1:9";
}
