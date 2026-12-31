// 全量回归运行期共享辅助（议题 #302）：动态端口与保留端口校验、临时目录、
// 浏览器启动互斥锁与启动超时重试、共享夹具修复。所有回归脚本与 verify-app 共用。
//
// 模块导入本身没有副作用（不读文件、不注册信号、不改环境）；只有显式调用才动作。
import {
  closeSync,
  existsSync,
  linkSync,
  mkdirSync,
  mkdtempSync,
  openSync,
  readFileSync,
  readdirSync,
  realpathSync,
  rmSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

/** 正式验收两套 slot、生产管理面与本地联调/生产重叠的管理面端口：回归脚本一律避开。 */
export const RESERVED_PORTS = Object.freeze([8788, 8790, 8792, 18081, 18091]);

/** 浏览器锁等待上限：300 秒。 */
export const BROWSER_LOCK_WAIT_MS = 300_000;

/** 锁持有时间超过它即判残留（大于单支脚本 5 分钟超时，留出宽限；最多 15 分钟）。 */
export const BROWSER_LOCK_STALE_MS = 600_000;

const BASE_ENV_VARS = ["AGW_ADMIN_BASE", "AGW_GATEWAY_BASE"];
const DEFAULT_LOCK_POLL_MS = 100;
const TAKEOVER_CLAIM_STALE_MS = 10_000;
const SEED_COLUMNS = [
  "id",
  "provider_id",
  "model_name",
  "native_format",
  "upstream_model",
  "base_url",
  "model_kind",
  "priority",
  "enabled",
  "context_window",
  "max_output_tokens",
];

const RUNTIME_DIR = path.dirname(fileURLToPath(import.meta.url));
const MANIFEST_PATH = path.join(RUNTIME_DIR, "regression-fixtures.json");

// ── 退出清理钩子 ─────────────────────────────────────────────────────────────

const exitCallbacks = new Set();
let exitHooked = false;

function runExitCallbacks() {
  for (const callback of [...exitCallbacks]) {
    exitCallbacks.delete(callback);
    try {
      callback();
    } catch {
      // 清理失败不掩盖原本的错误
    }
  }
}

function hookExitOnce() {
  if (exitHooked) return;
  exitHooked = true;
  process.on("exit", runExitCallbacks);
  for (const [signal, code] of [
    ["SIGINT", 130],
    ["SIGTERM", 143],
  ]) {
    process.on(signal, () => {
      runExitCallbacks();
      process.exit(code);
    });
  }
}

/** 登记一条「正常退出 / 异常退出 / SIGINT / SIGTERM 都执行」的清理回调。 */
export function onExit(callback) {
  hookExitOnce();
  exitCallbacks.add(callback);
  return () => exitCallbacks.delete(callback);
}

// ── 临时目录 ──────────────────────────────────────────────────────────────────

let processTempDir = null;

/** 每次运行新建的临时目录；进程退出或收到中断信号时整个删除。 */
export function createTempDir(prefix = "agw-check-") {
  const dir = mkdtempSync(path.join(os.tmpdir(), prefix));
  hookExitOnce();
  exitCallbacks.add(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

/** 本进程独占的临时文件路径（截图、临时库、日志），不再共用固定 /tmp 文件名。 */
export function tmpFile(name) {
  if (!processTempDir) processTempDir = createTempDir("agw-check-");
  return path.join(processTempDir, name);
}

// ── 地址校验与动态端口 ────────────────────────────────────────────────────────

function parseBase(raw, varName) {
  if (typeof raw !== "string" || raw.trim() === "") {
    throw new Error(
      `${varName} 未设置：回归脚本必须显式指向隔离回归环境，不能指向保留端口 ${RESERVED_PORTS.join("/")}`
    );
  }
  const value = raw.trim();
  if (!/^https?:\/\//i.test(value)) {
    throw new Error(`${varName} 不是合法的 http(s) 地址：${value}`);
  }
  let url;
  try {
    url = new URL(value);
  } catch (error) {
    throw new Error(`${varName} 不是合法的地址（${value}）：${error?.message ?? error}`);
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error(`${varName} 协议必须是 http 或 https：${value}`);
  }
  if (!url.hostname) {
    throw new Error(`${varName} 缺少主机名：${value}`);
  }
  const portText = url.port || (url.protocol === "https:" ? "443" : "80");
  if (!/^\d+$/.test(portText)) {
    throw new Error(`${varName} 端口非法：${value}`);
  }
  const port = Number(portText);
  if (!Number.isInteger(port) || port <= 0 || port > 65535) {
    throw new Error(`${varName} 端口超出范围：${value}`);
  }
  if (RESERVED_PORTS.includes(port)) {
    throw new Error(
      `${varName} 指向保留端口 ${port}（${value}）：保留端口 ${RESERVED_PORTS.join("/")} 禁止用于回归脚本`
    );
  }
  return { value, port };
}

/**
 * 校验 `AGW_ADMIN_BASE` / `AGW_GATEWAY_BASE`：缺失、非法或指向保留端口一律抛错。
 * 返回值只含原始地址字符串，消息里点出变量名与端口。
 */
export function validateBaseEnv(env) {
  const source = env ?? process.env;
  const admin = parseBase(source.AGW_ADMIN_BASE, "AGW_ADMIN_BASE");
  const gateway = parseBase(source.AGW_GATEWAY_BASE, "AGW_GATEWAY_BASE");
  return { adminBase: admin.value, gatewayBase: gateway.value };
}

const allocatedPorts = new Set();

function configuredPorts(env) {
  const source = env ?? process.env;
  const ports = new Set(RESERVED_PORTS);
  for (const name of BASE_ENV_VARS) {
    const raw = source[name];
    if (typeof raw !== "string" || raw.trim() === "") continue;
    try {
      const url = new URL(raw.trim());
      const port = Number(url.port || (url.protocol === "https:" ? 443 : 80));
      if (Number.isInteger(port) && port > 0) ports.add(port);
    } catch {
      // 地址非法由 validateBaseEnv 负责拒绝；这里只做排除
    }
  }
  return ports;
}

function listenOnEphemeral() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(address.port));
    });
  });
}

/** 向系统申请一个空闲端口，排除保留端口与本次回归自身地址的端口。 */
export async function allocatePort({ env } = {}) {
  const excluded = configuredPorts(env);
  for (let attempt = 0; attempt < 200; attempt += 1) {
    const port = await listenOnEphemeral();
    if (excluded.has(port) || allocatedPorts.has(port)) continue;
    allocatedPorts.add(port);
    return port;
  }
  throw new Error("allocatePort: 连续 200 次都没有拿到可用空闲端口");
}

// ── 浏览器启动互斥锁 ──────────────────────────────────────────────────────────

function defaultLockDir() {
  if (process.env.AGW_BROWSER_LOCK_DIR) return process.env.AGW_BROWSER_LOCK_DIR;
  const user = typeof process.getuid === "function" ? process.getuid() : os.userInfo().username;
  return path.join(os.tmpdir(), `agw-browser-lock-${user}`);
}

/** 浏览器锁文件路径；`lockDir` 省略时用 `AGW_BROWSER_LOCK_DIR` 或按用户隔离的共享临时目录。 */
export function browserLockPath(lockDir) {
  return path.join(lockDir || defaultLockDir(), "browser.lock");
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, Math.max(0, ms)));
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error?.code === "EPERM";
  }
}

function readLock(lockPath) {
  try {
    const raw = readFileSync(lockPath, "utf8");
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return null;
    return parsed;
  } catch {
    return null;
  }
}

function lockIsStale(holder, lockPath, staleMs) {
  if (!holder) return true;
  if (!Number.isInteger(holder.pid) || holder.pid <= 0) return true;
  if (!pidAlive(holder.pid)) return true;
  const started = Date.parse(holder.startedAt);
  if (!Number.isFinite(started)) return true;
  if (Date.now() - started > staleMs) return true;
  // 兜底：内容无法解析但文件很新，按文件修改时间判断避免误抢正在创建的锁
  try {
    const age = Date.now() - statSync(lockPath).mtimeMs;
    return age > staleMs;
  } catch {
    return true;
  }
}

function writeLockExclusive(lockPath, payload) {
  const tmp = `${lockPath}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`;
  writeFileSync(tmp, JSON.stringify(payload), { encoding: "utf8", mode: 0o600 });
  try {
    linkSync(tmp, lockPath);
    return true;
  } catch (error) {
    if (error?.code === "EEXIST") return false;
    throw error;
  } finally {
    try {
      unlinkSync(tmp);
    } catch {
      // 已删除
    }
  }
}

function claimTakeover(claimPath) {
  try {
    const fd = openSync(claimPath, "wx", 0o600);
    try {
      writeFileSync(fd, JSON.stringify({ pid: process.pid, at: new Date().toISOString() }));
    } finally {
      closeSync(fd);
    }
    return true;
  } catch (error) {
    if (error?.code !== "EEXIST") throw error;
    try {
      const age = Date.now() - statSync(claimPath).mtimeMs;
      if (age > TAKEOVER_CLAIM_STALE_MS) unlinkSync(claimPath);
    } catch {
      // 可能已被删
    }
    return false;
  }
}

/**
 * 获取浏览器启动互斥锁。存活且未超龄的持有者会阻塞等待（上限 `waitMs`，超时抛错并打印持有者）；
 * 持有 PID 已死或超龄时视为残留，用独立的接管声明文件串行化，只有一个等待者能接管。
 * 返回 `{ path, startedAt, release() }`。
 */
export async function acquireBrowserLock({
  script = "unknown",
  lockDir,
  waitMs = BROWSER_LOCK_WAIT_MS,
  staleMs = BROWSER_LOCK_STALE_MS,
  pollMs = DEFAULT_LOCK_POLL_MS,
} = {}) {
  const directory = lockDir || defaultLockDir();
  mkdirSync(directory, { recursive: true });
  const lockPath = browserLockPath(directory);
  const claimPath = `${lockPath}.takeover`;
  const startedAt = new Date().toISOString();
  const payload = { pid: process.pid, script, startedAt };
  const deadline = Date.now() + waitMs;
  let lastOwner = null;

  for (;;) {
    if (writeLockExclusive(lockPath, payload)) {
      return makeLockHandle(lockPath, payload);
    }
    const existing = readLock(lockPath);
    if (!existing) {
      // 刚被释放或内容尚未写完：短暂重试
      if (Date.now() >= deadline) {
        throw new Error(
          `等待浏览器锁超时（${waitMs}ms）：锁文件 ${lockPath} 无法读取或已被释放，请重试`
        );
      }
      await sleep(Math.min(pollMs, Math.max(1, deadline - Date.now())));
      continue;
    }
    lastOwner = existing;
    if (lockIsStale(existing, lockPath, staleMs)) {
      if (claimTakeover(claimPath)) {
        try {
          const current = readLock(lockPath);
          if (!current || lockIsStale(current, lockPath, staleMs)) {
            try {
              unlinkSync(lockPath);
            } catch {
              // 已被删除
            }
            console.error(
              `[browser-lock] 接管残留锁（原持有者 script=${existing.script ?? "?"} pid=${existing.pid ?? "?"} startedAt=${existing.startedAt ?? "?"}）`
            );
            if (writeLockExclusive(lockPath, payload)) {
              return makeLockHandle(lockPath, payload);
            }
          }
        } finally {
          try {
            unlinkSync(claimPath);
          } catch {
            // 已删除
          }
        }
      }
    }
    if (Date.now() >= deadline) {
      const owner =
        lastOwner ?? readLock(lockPath) ?? { script: "unknown", pid: "unknown", startedAt: "unknown" };
      throw new Error(
        `等待浏览器锁超时（${waitMs}ms）：持有者 script=${owner.script ?? "unknown"} pid=${owner.pid ?? "unknown"} startedAt=${owner.startedAt ?? "unknown"}，锁文件 ${lockPath}`
      );
    }
    await sleep(Math.min(pollMs, Math.max(1, deadline - Date.now())));
  }
}

function makeLockHandle(lockPath, payload) {
  let released = false;
  const release = () => {
    if (released) return;
    released = true;
    const current = readLock(lockPath);
    if (
      current &&
      current.pid === payload.pid &&
      current.startedAt === payload.startedAt &&
      current.script === payload.script
    ) {
      try {
        unlinkSync(lockPath);
      } catch {
        // 已删除
      }
    }
  };
  return { path: lockPath, startedAt: payload.startedAt, release };
}

// ── 浏览器启动重试 ────────────────────────────────────────────────────────────

function isLaunchTimeoutError(error) {
  const message = String(error?.message ?? error ?? "");
  if (/browserType\.launch[^\n]*timeout/i.test(message)) return true;
  return /timeout\s+\d*\s*ms\s+exceeded/i.test(message);
}

/**
 * 只对「浏览器进程启动超时」做有上限重试并记录尝试；其它失败（缺浏览器、页面断言）不重试。
 */
export async function launchBrowserWithRetry({
  launch,
  maxAttempts = 3,
  retryDelayMs = 500,
} = {}) {
  const attempts = Math.max(1, Number(maxAttempts) || 1);
  let lastError;
  for (let attempt = 1; attempt <= attempts; attempt += 1) {
    try {
      return await launch();
    } catch (error) {
      lastError = error;
      if (attempt >= attempts || !isLaunchTimeoutError(error)) throw error;
      console.error(
        `[browser-launch] 第 ${attempt}/${attempts} 次启动超时，${retryDelayMs * attempt}ms 后重试：${String(error?.message ?? error)}`
      );
      await sleep(retryDelayMs * attempt);
    }
  }
  throw lastError;
}

// ── 共享夹具修复 ──────────────────────────────────────────────────────────────

export function loadFixtureManifest() {
  return JSON.parse(readFileSync(MANIFEST_PATH, "utf8"));
}

function sqlLiteral(value) {
  if (value === null || value === undefined) return "NULL";
  if (typeof value === "number") return String(value);
  return `'${String(value).replaceAll("'", "''")}'`;
}

/** 生成与 `dev-init-db.sh` 共用的种子行 SQL。 */
export function fixtureSeedSql() {
  const manifest = loadFixtureManifest();
  return manifest.seeds
    .map(
      (seed) =>
        `INSERT OR REPLACE INTO endpoints (${SEED_COLUMNS.join(",")}) VALUES (${SEED_COLUMNS.map((column) => sqlLiteral(seed[column])).join(",")});`
    )
    .join("\n");
}

/**
 * 幂等修复登记库：补齐缺失的种子行、清理本仓库脚本按前缀命名的临时行；
 * 不整库重建，不动无关行、账号与密钥库。
 */
export function repairRegressionFixtures(dbPath) {
  if (!dbPath || !existsSync(dbPath)) {
    return { repaired: false, inserted: 0, removedTemp: 0, reason: "登记库不存在" };
  }
  const manifest = loadFixtureManifest();
  const db = new DatabaseSync(dbPath);
  try {
    db.exec("PRAGMA busy_timeout = 5000;");
    const hasEndpoints = db
      .prepare("SELECT count(*) AS n FROM sqlite_master WHERE type='table' AND name='endpoints'")
      .get();
    if (!hasEndpoints || Number(hasEndpoints.n) === 0) {
      return { repaired: false, inserted: 0, removedTemp: 0, reason: "endpoints 表不存在" };
    }
    let removedTemp = 0;
    for (const prefix of manifest.tempEndpointPrefixes ?? []) {
      const escaped = String(prefix).replaceAll("\\", "\\\\").replaceAll("%", "\\%").replaceAll("_", "\\_");
      const result = db
        .prepare("DELETE FROM endpoints WHERE id LIKE ? ESCAPE '\\'")
        .run(`${escaped}%`);
      removedTemp += Number(result.changes ?? 0);
    }
    const insert = db.prepare(
      `INSERT OR REPLACE INTO endpoints (${SEED_COLUMNS.join(",")}) VALUES (${SEED_COLUMNS.map(() => "?").join(",")})`
    );
    let inserted = 0;
    for (const seed of manifest.seeds) {
      const result = insert.run(...SEED_COLUMNS.map((column) => seed[column] ?? null));
      inserted += Number(result.changes ?? 0);
    }
    return { repaired: true, inserted, removedTemp };
  } finally {
    db.close();
  }
}

// ── 锁目录辅助（run-checks.sh 用）─────────────────────────────────────────────

function processGroupOf(pid) {
  try {
    const output = execFileSync("ps", ["-o", "pgid=", "-p", String(pid)], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
    }).trim();
    const pgid = Number(output);
    return Number.isInteger(pgid) ? pgid : null;
  } catch {
    return null;
  }
}

function listLocksHeldByGroup(pgid) {
  const directory = defaultLockDir();
  if (!existsSync(directory)) return [];
  const matches = [];
  for (const entry of readdirSync(directory)) {
    if (!entry.endsWith(".lock")) continue;
    const file = path.join(directory, entry);
    const holder = readLock(file);
    if (!holder || !Number.isInteger(holder.pid)) continue;
    const holderGroup = processGroupOf(holder.pid);
    if (holder.pid === pgid || holderGroup === pgid) matches.push(file);
  }
  return matches;
}

// ── 命令行入口 ────────────────────────────────────────────────────────────────

function isMainModule() {
  // `node -e` 时进程参数里也带着导入路径，不能只看 argv[1]；-e 模式下永远不算直接运行。
  if (process.execArgv.includes("-e") || process.execArgv.some((arg) => arg.startsWith("--eval"))) {
    return false;
  }
  if (!process.argv[1]) return false;
  try {
    // macOS 的 /var 等是符号链接，ESM 的 import.meta.url 走真实路径；两边都取真实路径再比。
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

if (isMainModule()) {
  const [command, argument] = process.argv.slice(2);
  try {
    if (command === "--fixtures-sql") {
      process.stdout.write(`${fixtureSeedSql()}\n`);
    } else if (command === "--validate-env") {
      validateBaseEnv(process.env);
    } else if (command === "--repair-fixtures") {
      const result = repairRegressionFixtures(argument);
      process.stdout.write(`${JSON.stringify(result)}\n`);
    } else if (command === "--list-group-locks") {
      const pgid = Number(argument);
      for (const file of listLocksHeldByGroup(pgid)) process.stdout.write(`${file}\n`);
    } else {
      console.error(
        "用法：regression-runtime.mjs [--fixtures-sql | --validate-env | --repair-fixtures <db> | --list-group-locks <pgid>]"
      );
      process.exit(2);
    }
  } catch (error) {
    console.error(String(error?.message ?? error));
    process.exit(1);
  }
}
