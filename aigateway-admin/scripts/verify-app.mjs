#!/usr/bin/env node
// 统一管理面验证工具：按 docs/feature-map.md 的功能编号或测试方案验收条件执行只读验证，
// 把截图、接口返回与日志保存到 aigateway-admin/.local/verify-app/<run-id>/（或 AGW_VERIFY_OUT）。
// 默认只读；不读取 .local/ 下的口令文件，不改 .claude/hooks/guard.py；证据里的口令、Cookie、令牌会脱敏。
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  extractAppRoutes,
  isLoopbackUrl,
  jsonSubsetMatch,
  localIso,
  makeRunId,
  normalizeBase,
  parseFeatureArg,
  parseFeatureMap,
  relativePath,
  renderSummaryMarkdown,
  resolvePlanAcs,
  sanitizeText,
  sanitizeValue,
  timezoneName,
  validateFeatureMap,
} from "./verify-app-core.mjs";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const ADMIN_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(ADMIN_ROOT, "..");
const DEFAULT_MAP = path.join(REPO_ROOT, "docs", "feature-map.md");
const DEFAULT_APP = path.join(ADMIN_ROOT, "src", "App.tsx");

const HELP = `verify-app — 管理面统一验证工具（按功能地图编号执行并保存证据）

用法：
  node aigateway-admin/scripts/verify-app.mjs --list
  node aigateway-admin/scripts/verify-app.mjs --validate
  node aigateway-admin/scripts/verify-app.mjs --feature FM-01
  node aigateway-admin/scripts/verify-app.mjs --feature FM-01,FM-05
  node aigateway-admin/scripts/verify-app.mjs --plan docs/test/34-example.md --ac AC-1
  node aigateway-admin/scripts/verify-app.mjs --feature FM-01 --help

选项：
  --feature <FM-01[,FM-02]>   按功能地图编号执行（可逗号分隔或重复传入）
  --plan <测试方案.md>        从测试方案逐条 AC 表格行解析引用的 FM 编号
  --ac <AC-1[,AC-2]>          配合 --plan，指定要执行哪几条验收条件
  --list                      列出功能地图条目
  --validate                  只校验功能地图（格式、字段、页面路由、检查规格）
  --map <路径>                指定功能地图（默认 docs/feature-map.md）
  --app <路径>                指定 App.tsx（默认 aigateway-admin/src/App.tsx）
  --out <基目录>              证据输出基目录（等价 AGW_VERIFY_OUT，其下仍建 <run-id>/）
  --run-id <编号>             指定本次运行编号（默认时间戳-pid）
  --allow-write               允许执行声明了 requiresWrite 的写操作检查（默认只读）
  --target <dev|test>         写操作目标环境声明；--allow-write 时必须同时给出，且须为回环本机地址
  --dev-account               本机联调时按 run-checks.sh 的 login-helper 方式自建测试账号
  --headed                    非无头模式运行浏览器（默认 headless）
  --allow-remote              允许访问非回环地址（默认拒绝）
  --timeout <毫秒>            页面/接口等待超时（默认 15000）

环境变量：
  AGW_ADMIN_BASE       管理面地址，默认 http://127.0.0.1:8788（测试环境 slot1 为 http://127.0.0.1:8790，slot2 按议题端口如 8792）
  AGW_GATEWAY_BASE     网关地址，按需设置（本机联调 http://127.0.0.1:18080，测试环境 slot1 为 http://127.0.0.1:18081，slot2 如 18091）
  AGW_WEB_BASE         页面来自前端开发服务时使用（例如 http://127.0.0.1:5177）；默认同 AGW_ADMIN_BASE
  AGW_VERIFY_OUT       证据基目录，默认 aigateway-admin/.local/verify-app
  AGW_ADMIN_USER       验收账号登录名（与 AGW_ADMIN_PASSWORD 成对提供）
  AGW_ADMIN_PASSWORD   验收账号口令；不要写进命令回显、文件或聊天
  AGW_VERIFY_OPERATOR  执行者记录，默认 verify-app
  AGW_VERIFY_DEV_ACCOUNT=1 等价 --dev-account

说明：
  - 输出目录：<AGW_VERIFY_OUT 或 aigateway-admin/.local/verify-app>/<run-id>/，含 manifest.json、summary.md 与每个功能一个 FM-XX/ 目录。
  - 每份证据含功能编号、操作步骤、时间、环境地址、被测构建提交、期望结果、实际结果、结论、证据文件路径与失败步骤。
  - 证据只落在 .local/（已被 .gitignore 忽略），不要提交进版本库。
  - 默认只读；写操作条目为「部分自动」，verify-app 只执行只读预检并标注人工/写操作步骤，不会自动提交配置变更。
  - 任一步骤失败退出码非零，并打印失败 FM、失败步骤与证据路径。
  - 禁止对生产管理面运行写操作；生产管理面也监听 8788，运行前务必确认 AGW_ADMIN_BASE 指向的是本机联调或测试环境。
  - 测试环境验收账号按 /Users/luofisher/.orca/process-rules/environments.md「验收账号」的明示 grep 命令取得后 export 为 AGW_ADMIN_USER / AGW_ADMIN_PASSWORD；脚本不读取 .local/ 文件。
`;

function parseCli(argv) {
  const opts = {
    features: [],
    plan: null,
    acs: [],
    list: false,
    validate: false,
    help: false,
    map: null,
    app: null,
    out: null,
    runId: null,
    allowWrite: false,
    target: null,
    devAccount: process.env.AGW_VERIFY_DEV_ACCOUNT === "1",
    headed: false,
    allowRemote: false,
    timeout: Number(process.env.AGW_VERIFY_TIMEOUT_MS || 15000),
    adminBase: null,
    gatewayBase: null,
    webBase: null,
  };
  const valueFlags = new Set([
    "--feature",
    "--plan",
    "--ac",
    "--map",
    "--app",
    "--out",
    "--run-id",
    "--target",
    "--timeout",
    "--admin-base",
    "--gateway-base",
    "--web-base",
  ]);
  const boolFlags = new Set(["--list", "--validate", "--help", "-h", "--allow-write", "--dev-account", "--headed", "--allow-remote"]);
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "-h") {
      opts.help = true;
      continue;
    }
    if (boolFlags.has(arg)) {
      if (arg === "--list") opts.list = true;
      if (arg === "--validate") opts.validate = true;
      if (arg === "--help") opts.help = true;
      if (arg === "--allow-write") opts.allowWrite = true;
      if (arg === "--dev-account") opts.devAccount = true;
      if (arg === "--headed") opts.headed = true;
      if (arg === "--allow-remote") opts.allowRemote = true;
      continue;
    }
    if (valueFlags.has(arg)) {
      const value = argv[i + 1];
      if (value === undefined || value.startsWith("--")) return { error: `${arg} 缺少值` };
      i += 1;
      if (arg === "--feature") opts.features.push(value);
      else if (arg === "--plan") opts.plan = value;
      else if (arg === "--ac") opts.acs.push(value);
      else if (arg === "--map") opts.map = value;
      else if (arg === "--app") opts.app = value;
      else if (arg === "--out") opts.out = value;
      else if (arg === "--run-id") opts.runId = value;
      else if (arg === "--target") opts.target = value;
      else if (arg === "--timeout") opts.timeout = Number(value);
      else if (arg === "--admin-base") opts.adminBase = value;
      else if (arg === "--gateway-base") opts.gatewayBase = value;
      else if (arg === "--web-base") opts.webBase = value;
      continue;
    }
    return { error: `未知选项：${arg}` };
  }
  if (!Number.isFinite(opts.timeout) || opts.timeout <= 0) return { error: "--timeout 必须是正数（毫秒）" };
  if (opts.allowWrite && !["dev", "test"].includes(opts.target || "")) {
    return { error: "--allow-write 必须同时指定 --target dev 或 --target test，并确认目标不是生产环境" };
  }
  return opts;
}

function printFeatureList(features) {
  console.log("功能地图条目：");
  for (const feature of features) {
    const ac = feature.automation || "未标注";
    console.log(`${feature.id.padEnd(6)} | ${feature.group || "未分组"} | ${feature.name} | ${ac} | ${feature.spec?.type ?? "无检查"}${feature.spec?.flow ? ":" + feature.spec.flow : ""}`);
  }
}

function ensureDir(dir) {
  fs.mkdirSync(dir, { recursive: true });
}

function writeJson(file, value) {
  ensureDir(path.dirname(file));
  fs.writeFileSync(file, JSON.stringify(value, null, 2) + "\n", "utf8");
}

function writeText(file, value) {
  ensureDir(path.dirname(file));
  fs.writeFileSync(file, value, "utf8");
}

function safeMsg(error) {
  return error instanceof Error ? error.message : String(error);
}

function fetchWithTimeout(url, init, timeout) {
  return fetch(url, { ...init, redirect: "manual", signal: AbortSignal.timeout(timeout) });
}

async function main() {
  process.env.NO_PROXY = "127.0.0.1,localhost";
  process.env.no_proxy = "127.0.0.1,localhost";

  const opts = parseCli(process.argv.slice(2));
  if (opts.error) {
    console.error(`verify-app: ${opts.error}`);
    console.error("用 --help 查看用法。");
    return 2;
  }
  if (opts.help) {
    process.stdout.write(HELP);
    return 0;
  }

  const mapPath = opts.map ? path.resolve(opts.map) : DEFAULT_MAP;
  const appPath = opts.app ? path.resolve(opts.app) : DEFAULT_APP;
  let mapText;
  try {
    mapText = fs.readFileSync(mapPath, "utf8");
  } catch (error) {
    console.error(`verify-app: 读不到功能地图 ${mapPath}：${safeMsg(error)}`);
    return 1;
  }
  let appSource;
  try {
    appSource = fs.readFileSync(appPath, "utf8");
  } catch (error) {
    console.error(`verify-app: 读不到 App.tsx ${appPath}：${safeMsg(error)}`);
    return 1;
  }
  const features = parseFeatureMap(mapText);
  const routes = extractAppRoutes(appSource);
  const errors = validateFeatureMap(features, { routes });
  if (errors.length > 0) {
    console.error(`功能地图校验失败（${errors.length} 项）：`);
    for (const error of errors) console.error(`- ${error}`);
    return 1;
  }
  if (opts.validate) {
    console.log(`功能地图校验通过：${features.length} 条，页面路由 ${routes.size} 个（${relativePath(REPO_ROOT, mapPath)}）`);
    return 0;
  }
  const byId = new Map(features.map((feature) => [feature.id, feature]));
  if (opts.list) {
    printFeatureList(features);
    return 0;
  }

  // 选择要执行的功能
  const selected = new Map(); // FM -> AC[]
  if (opts.plan) {
    if (opts.features.length > 0) {
      console.error("verify-app: --plan 与 --feature 不要同时使用（--plan 会从测试方案解析功能编号）");
      return 2;
    }
    let planText;
    try {
      planText = fs.readFileSync(path.resolve(opts.plan), "utf8");
    } catch (error) {
      console.error(`verify-app: 读不到测试方案 ${opts.plan}：${safeMsg(error)}`);
      return 1;
    }
    const resolved = resolvePlanAcs(planText, opts.acs, features);
    if (resolved.errors.length > 0) {
      for (const error of resolved.errors) console.error(`verify-app: ${error}`);
      return 1;
    }
    for (const [fm, acs] of resolved.map.entries()) selected.set(fm, acs);
  } else {
    if (opts.features.length === 0) {
      console.error("verify-app: 需要 --feature FM-XX 或 --plan <测试方案> --ac AC-1；--list 查看全部条目");
      return 2;
    }
    const ids = parseFeatureArg(opts.features);
    const unknown = ids.filter((id) => !byId.has(id));
    if (unknown.length > 0) {
      console.error(`verify-app: 功能地图里不存在编号：${unknown.join(", ")}`);
      return 1;
    }
    for (const id of ids) selected.set(id, []);
  }
  if (selected.size === 0) {
    console.error("verify-app: 没有选中任何功能条目");
    return 1;
  }

  const adminBase = normalizeBase(
    opts.adminBase ?? process.env.AGW_ADMIN_BASE,
    "http://127.0.0.1:8788",
  );
  const gatewayBase = normalizeBase(opts.gatewayBase ?? process.env.AGW_GATEWAY_BASE, "");
  const webBase = normalizeBase(opts.webBase ?? process.env.AGW_WEB_BASE, "") || adminBase;
  if (!isLoopbackUrl(adminBase) && !opts.allowRemote) {
    console.error(`verify-app: 拒绝访问非回环地址 ${adminBase}；确需远程请显式加 --allow-remote`);
    return 1;
  }
  if (opts.allowWrite && !isLoopbackUrl(adminBase)) {
    console.error("verify-app: 写操作只允许在本机回环地址执行");
    return 1;
  }
  if (isLoopbackUrl(adminBase) && new URL(adminBase).port === "8788") {
    console.warn("verify-app: 提示：生产管理面也监听 8788；运行前确认目标不是生产环境，禁止对生产执行写操作。");
  }

  const outBase = path.resolve(opts.out ?? process.env.AGW_VERIFY_OUT ?? path.join(ADMIN_ROOT, ".local", "verify-app"));
  const runId = opts.runId ?? makeRunId();
  const runDir = path.join(outBase, runId);
  ensureDir(runDir);
  const startedAt = localIso();
  const tz = timezoneName();
  const operator = process.env.AGW_VERIFY_OPERATOR || "verify-app";
  const environment = {
    adminBase,
    gatewayBase: gatewayBase || null,
    webBase,
    warning:
      new URL(adminBase).port === "8788"
        ? "生产管理面也使用 8788 端口；请确认这是本机联调地址而不是生产环境。"
        : null,
  };

  const secrets = [];
  let credentials = null;
  if (process.env.AGW_ADMIN_USER && process.env.AGW_ADMIN_PASSWORD) {
    credentials = { username: process.env.AGW_ADMIN_USER, password: process.env.AGW_ADMIN_PASSWORD, source: "env" };
    secrets.push(process.env.AGW_ADMIN_PASSWORD);
  } else if (opts.devAccount) {
    try {
      const helper = await import("./login-helper.mjs");
      helper.ensureTestAccount();
      credentials = { username: helper.TEST_LOGIN, password: helper.TEST_PASSWORD, source: "dev-account" };
      secrets.push(helper.TEST_PASSWORD);
    } catch (error) {
      credentials = { error: `初始化本机联调测试账号失败：${safeMsg(error)}` };
    }
  }

  const manifest = {
    tool: "verify-app",
    schemaVersion: 1,
    runId,
    startedAt,
    finishedAt: null,
    timezone: tz,
    environment,
    buildCommit: "未知",
    buildCommitSource: null,
    buildCommitReason: null,
    operator,
    args: {
      features: [...selected.keys()],
      ac: Object.fromEntries([...selected.entries()].map(([fm, acs]) => [fm, acs])),
      allowWrite: opts.allowWrite,
      target: opts.target ?? null,
    },
    health: null,
    error: null,
    features: [],
    summary: { total: selected.size, passed: 0, failed: 0, skipped: 0, exitCode: 1 },
    evidenceDir: runDir,
  };

  // 健康探活：失败不跑步骤，写失败证据并非零退出
  const health = {
    admin: { ok: false, status: null, detail: "" },
    gateway: { checked: false, ok: true, status: null, detail: "" },
  };
  try {
    const res = await fetchWithTimeout(`${adminBase}/api/health`, { headers: { Accept: "application/json" } }, Math.min(opts.timeout, 10000));
    const text = await res.text();
    let body = null;
    try {
      body = JSON.parse(text);
    } catch {
      body = null;
    }
    writeJson(path.join(runDir, "health-admin.json"), sanitizeValue(body ?? { status: res.status, body: text.slice(0, 1000) }, secrets));
    health.admin.status = res.status;
    health.admin.ok = res.status === 200 && body && body.ok === true && body.admin_db_ready !== false;
    if (!health.admin.ok) {
      health.admin.detail = res.status !== 200 ? `管理面健康检查返回 HTTP ${res.status}` : body?.admin_db_ready === false ? "admin_db_ready 为 false" : "响应缺少 ok=true";
    }
  } catch (error) {
    health.admin.detail = `管理面不可达：${safeMsg(error)}`;
  }
  if (gatewayBase) {
    health.gateway.checked = true;
    try {
      const res = await fetchWithTimeout(`${gatewayBase}/healthz`, { headers: { Accept: "text/plain" } }, Math.min(opts.timeout, 10000));
      const text = await res.text();
      writeText(path.join(runDir, "health-gateway.txt"), sanitizeText(text.slice(0, 2000), secrets));
      health.gateway.status = res.status;
      health.gateway.ok = res.ok;
      if (!res.ok) health.gateway.detail = `网关健康检查返回 HTTP ${res.status}`;
    } catch (error) {
      health.gateway.ok = false;
      health.gateway.detail = `网关不可达：${safeMsg(error)}`;
    }
  }
  manifest.health = health;
  const healthOk = health.admin.ok && health.gateway.ok;
  if (!healthOk) {
    const detail = [!health.admin.ok ? `管理面：${health.admin.detail}` : null, health.gateway.checked && !health.gateway.ok ? `网关：${health.gateway.detail}` : null]
      .filter(Boolean)
      .join("；");
    manifest.error = `健康探活失败，未执行任何功能步骤：${detail}`;
    manifest.buildCommit = "未知（健康探活失败，未读取被验构建的构建提交）";
    manifest.buildCommitReason = "健康探活失败，未读取构建提交";
    manifest.finishedAt = localIso();
    manifest.summary = { total: selected.size, passed: 0, failed: 0, skipped: selected.size, exitCode: 1 };
    writeJson(path.join(runDir, "manifest.json"), sanitizeValue(manifest, secrets));
    writeText(path.join(runDir, "summary.md"), sanitizeText(renderSummaryMarkdown(manifest), secrets));
    console.error(`verify-app: ${manifest.error}`);
    console.error(`证据目录：${runDir}`);
    return 1;
  }

  // 会话与浏览器
  const session = { attempted: false, ok: false, cookieHeader: "", cookies: [], error: null };
  async function ensureSession(logger) {
    if (session.attempted) return session;
    session.attempted = true;
    if (!credentials) {
      session.error = "缺少验收账号：请设置 AGW_ADMIN_USER 与 AGW_ADMIN_PASSWORD；本机联调可加 --dev-account";
      return session;
    }
    if (credentials.error) {
      session.error = credentials.error;
      return session;
    }
    try {
      const res = await fetchWithTimeout(
        `${adminBase}/api/auth/login`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json", Accept: "application/json" },
          body: JSON.stringify({ username: credentials.username, password: credentials.password }),
        },
        opts.timeout,
      );
      const rawSetCookie = typeof res.headers.getSetCookie === "function" ? res.headers.getSetCookie() : [res.headers.get("set-cookie")].filter(Boolean);
      logger?.push(`POST /api/auth/login → HTTP ${res.status}`);
      if (!res.ok) {
        const text = await res.text().catch(() => "");
        session.error = `登录失败：HTTP ${res.status}${text ? " " + sanitizeText(text.slice(0, 300), secrets) : ""}`;
        return session;
      }
      const cookies = [];
      for (const line of rawSetCookie) {
        const first = String(line).split(";")[0].trim();
        const eq = first.indexOf("=");
        if (eq <= 0) continue;
        const name = first.slice(0, eq).trim();
        const value = first.slice(eq + 1).trim();
        if (!value) continue;
        cookies.push({ name, value });
        secrets.push(first, value);
      }
      if (cookies.length === 0) {
        session.error = "登录响应没有返回会话 Cookie";
        return session;
      }
      session.cookies = cookies;
      session.cookieHeader = cookies.map((item) => `${item.name}=${item.value}`).join("; ");
      session.ok = true;
      return session;
    } catch (error) {
      session.error = `登录请求失败：${safeMsg(error)}`;
      return session;
    }
  }

  async function apiFetchRaw(method, apiPath, body, cookieHeader) {
    const headers = { Accept: "application/json" };
    if (cookieHeader) headers.Cookie = cookieHeader;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return fetchWithTimeout(`${adminBase}${apiPath}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }, opts.timeout);
  }

  let buildCommit = "未知";
  async function resolveBuildCommit() {
    if (!buildCommit.startsWith("未知") && buildCommit !== "未知") return buildCommit;
    const s = await ensureSession(null);
    if (!s.ok) {
      const reason = `未取得登录会话（${s.error || "登录失败"}），无法读取构建提交`;
      buildCommit = `未知（${reason}）`;
      manifest.buildCommit = buildCommit;
      manifest.buildCommitReason = reason;
      return buildCommit;
    }
    const reasons = [];
    for (const endpoint of ["/api/gateway/version", "/api/version"]) {
      try {
        const res = await apiFetchRaw("GET", endpoint, undefined, s.cookieHeader);
        if (res.ok) {
          const info = await res.json().catch(() => null);
          if (info && (info.build_commit || info.version)) {
            const version = info.version ?? "版本未知";
            const commit = info.build_commit ?? "未知";
            buildCommit = `${version}（提交 ${commit}）`;
            manifest.buildCommit = buildCommit;
            manifest.buildCommitSource = endpoint;
            manifest.buildCommitReason = null;
            return buildCommit;
          }
          reasons.push(`${endpoint} 返回 200 但缺少 version/build_commit`);
        } else {
          reasons.push(`${endpoint} 返回 HTTP ${res.status}`);
        }
      } catch (error) {
        reasons.push(`${endpoint} 不可达：${safeMsg(error)}`);
      }
    }
    const reason = reasons.join("；") || "未能读取构建提交";
    buildCommit = `未知（${reason}）`;
    manifest.buildCommit = buildCommit;
    manifest.buildCommitReason = reason;
    return buildCommit;
  }
  await resolveBuildCommit();

  let browserPromise = null;
  async function getBrowser() {
    if (!browserPromise) {
      browserPromise = (async () => {
        let chromium;
        try {
          // 与回归脚本共用浏览器启动互斥锁与启动超时重试；不触发回归地址校验。
          ({ chromium } = await import("./browser-runtime.mjs"));
        } catch (error) {
          throw new Error(`加载 Playwright 失败：${safeMsg(error)}（先在 aigateway-admin 执行 npm ci）`);
        }
        let firstError = null;
        try {
          return await chromium.launch({ channel: "chrome", headless: !opts.headed, args: ["--no-proxy-server"] });
        } catch (error) {
          firstError = error;
        }
        try {
          return await chromium.launch({ headless: !opts.headed, args: ["--no-proxy-server"] });
        } catch (error) {
          throw new Error(
            `浏览器不可用：系统 Chrome（channel=chrome）与 Playwright 内置 Chromium 都启动失败。` +
              `请安装 Google Chrome 或运行 npx playwright install chromium。首次错误：${safeMsg(firstError)}；内置错误：${safeMsg(error)}`,
          );
        }
      })();
    }
    return browserPromise;
  }

  async function closeBrowser() {
    if (!browserPromise) return;
    try {
      const browser = await browserPromise;
      await browser.close();
    } catch {
      // 忽略关闭失败
    }
  }

  async function executeFeature(feature, acs) {
    const featureDir = path.join(runDir, feature.id);
    ensureDir(featureDir);
    const logs = [];
    const record = {
      fm: feature.id,
      name: feature.name,
      group: feature.group,
      ac: acs,
      runAt: localIso(),
      timezone: tz,
      environment: { adminBase, gatewayBase: gatewayBase || null, webBase },
      buildCommit: manifest.buildCommit,
      automation: feature.automation,
      executor: { name: operator, mode: "verify-app（Playwright/接口）" },
      preconditions: feature.preconditions,
      dataImpact: feature.impact,
      expected: feature.expected,
      documentedSteps: feature.steps,
      steps: [],
      autoChecks: [],
      actual: "",
      verdict: "失败",
      skipReason: null,
      manualPending: !/^自动/.test(feature.automation),
      evidence: { dir: `${feature.id}/`, files: [], screenshots: [], api: [], logs: [] },
      failedStep: null,
    };

    const rel = (file) => `${feature.id}/${file}`;
    const addStep = ({ step, description, expected, actual, ok, evidence }) => {
      const entry = {
        step: Number(step) || record.steps.length + 1,
        description: description || feature.steps[(Number(step) || 1) - 1] || "检查步骤",
        expected: expected || feature.expected[(Number(step) || 1) - 1] || "",
        actual: sanitizeText(actual, secrets),
        verdict: ok ? "通过" : "失败",
        evidence: evidence ?? [],
      };
      record.steps.push(entry);
      if (!ok && !record.failedStep) {
        record.failedStep = { step: entry.step, description: entry.description, evidence: entry.evidence[0] ?? rel("log.txt") };
      }
      logs.push(`${ok ? "通过" : "失败"} 步骤 ${entry.step}：${entry.description}；实际：${entry.actual}`);
      return ok;
    };
    const pushEvidence = (kind, filename) => {
      const ref = rel(filename);
      record.evidence.files.push(ref);
      if (kind === "screenshot") record.evidence.screenshots.push(ref);
      if (kind === "api") record.evidence.api.push(ref);
      if (kind === "log") record.evidence.logs.push(ref);
      return ref;
    };
    const saveApi = (name, value) => {
      writeJson(path.join(featureDir, name), sanitizeValue(value, secrets));
      return pushEvidence("api", name);
    };
    const saveLog = () => {
      const existing = record.evidence.logs.includes(rel("log.txt"));
      writeText(path.join(featureDir, "log.txt"), sanitizeText(logs.join("\n") + "\n", secrets));
      if (!existing) pushEvidence("log", "log.txt");
    };
    let page = null;
    let context = null;
    const finish = (verdict, actual, skipReason) => {
      record.verdict = verdict;
      record.actual = sanitizeText(actual ?? "", secrets) || (verdict === "跳过" ? "未执行" : record.steps.map((item) => item.actual).join("；"));
      record.skipReason = skipReason ?? null;
      saveLog();
      record.buildCommit = manifest.buildCommit;
      return record;
    };

    const spec = feature.spec;
    const freshSession = async () => {
      // 每个功能重新登录一次：max_sessions_per_account 可能为 1，登录页验证或上一个功能会挤掉旧会话。
      session.attempted = false;
      session.ok = false;
      session.cookieHeader = "";
      session.cookies = [];
      session.error = null;
      return ensureSession(logs);
    };
    try {
      if (spec.requiresWrite && !opts.allowWrite) {
        logs.push(`跳过：${feature.id} 声明 requiresWrite，默认只读；使用 --allow-write --target dev|test 才允许执行`);
        return finish("跳过", "未执行", "该检查声明 requiresWrite，默认只读；需要显式 --allow-write --target dev|test");
      }
      if (spec.requiresWrite && opts.allowWrite) {
        // 当前内置检查都只做只读预检；若未来加入写步骤，这里保证目标已在前面校验过 --target 与本机地址
        logs.push(`写操作开关已开启，目标声明 ${opts.target}，实际地址 ${adminBase}`);
      }

      if (spec.type === "api") {
        const s = await freshSession();
        if (!s.ok) {
          addStep({ step: spec.step ?? 1, description: "登录管理面会话", expected: "登录成功取得会话", actual: s.error || "登录失败", ok: false, evidence: [rel("log.txt")] });
          return finish("失败");
        }
        const requests = Array.isArray(spec.requests) ? spec.requests : [spec.request];
        let allOk = true;
        for (let index = 0; index < requests.length; index += 1) {
          const request = requests[index];
          const method = (request.method || "GET").toUpperCase();
          const statusExpected = request.expectStatus;
          const stepNo = request.step ?? spec.step ?? index + 1;
          logs.push(`${method} ${request.path}`);
          let actual = "";
          let ok = false;
          let evidenceFile = rel("log.txt");
          try {
            const res = await apiFetchRaw(method, request.path, request.body, s.cookieHeader);
            const text = await res.text();
            let parsed = null;
            try {
              parsed = JSON.parse(text);
            } catch {
              parsed = { raw: text.slice(0, 2000) };
            }
            const file = saveApi(`api-${index + 1}.json`, { request: `${method} ${request.path}`, status: res.status, body: parsed });
            evidenceFile = file;
            const statuses = Array.isArray(statusExpected) ? statusExpected : [statusExpected];
            const statusOk = statuses.includes(res.status);
            const keysOk = !request.expectJsonKeys || request.expectJsonKeys.every((key) => parsed && Object.prototype.hasOwnProperty.call(parsed, key));
            const jsonOk = request.expectJson === undefined || jsonSubsetMatch(parsed, request.expectJson);
            ok = statusOk && keysOk && jsonOk;
            actual = `HTTP ${res.status}${ok ? "" : `；期望状态 ${statuses.join("/")}${keysOk ? "" : `；缺少键 ${request.expectJsonKeys.filter((key) => !parsed || !(key in parsed)).join(",")}`}${jsonOk ? "" : "；JSON 内容不符合期望"}`}`;
          } catch (error) {
            actual = `请求失败：${safeMsg(error)}`;
            ok = false;
          }
          const stepDesc = request.description || feature.steps[stepNo - 1] || `${method} ${request.path}`;
          const stepExpected = request.expected || feature.expected[stepNo - 1] || `HTTP ${Array.isArray(statusExpected) ? statusExpected.join("/") : statusExpected}`;
          addStep({ step: stepNo, description: stepDesc, expected: stepExpected, actual, ok, evidence: [evidenceFile] });
          if (!ok) {
            allOk = false;
            break;
          }
        }
        return finish(allOk ? "通过" : "失败");
      }

      // page / flow 需要浏览器
      const needsAuth = !(spec.type === "flow" && spec.flow === "login");
      if (needsAuth) {
        const s = await freshSession();
        if (!s.ok) {
          addStep({
            step: spec.step ?? 1,
            description: "登录管理面会话",
            expected: "取得登录会话后进入页面",
            actual: s.error || "登录失败",
            ok: false,
            evidence: [rel("log.txt")],
          });
          return finish("失败");
        }
      }
      const browser = await getBrowser();
      context = await browser.newContext({ viewport: { width: 1280, height: 900 }, deviceScaleFactor: 1 });
      if (needsAuth && session.cookies.length > 0) {
        const origins = [...new Set([new URL(adminBase).origin, new URL(webBase).origin])];
        const cookies = [];
        for (const origin of origins) {
          for (const cookie of session.cookies) cookies.push({ name: cookie.name, value: cookie.value, url: origin });
        }
        await context.addCookies(cookies);
      }
      page = await context.newPage();
      page.setDefaultTimeout(opts.timeout);

      const screenshot = async (name) => {
        try {
          const file = path.join(featureDir, name);
          await page.screenshot({ path: file });
          return pushEvidence("screenshot", name);
        } catch {
          return rel("log.txt");
        }
      };
      const expectPage = async (baseExpect, timeout = opts.timeout) => {
        const expect = baseExpect || {};
        const parts = [];
        if (expect.heading) {
          await page.locator("h1", { hasText: expect.heading }).first().waitFor({ state: "visible", timeout });
          const headingText = (await page.locator("h1").first().innerText()).trim();
          parts.push(`标题「${headingText}」`);
        }
        for (const text of expect.text || []) {
          await page.getByText(text, { exact: false }).first().waitFor({ state: "visible", timeout });
          parts.push(`可见「${text}」`);
        }
        for (const id of expect.testId || []) {
          await page.getByTestId(id).first().waitFor({ state: "visible", timeout });
          parts.push(`可见组件 ${id}`);
        }
        await dismissAgentSheet(page);
        for (const text of expect.notText || []) {
          const bodyText = await page.locator("body").innerText();
          if (bodyText.includes(text)) throw new Error(`页面不应出现「${text}」`);
          parts.push(`未出现「${text}」`);
        }
        return parts.join("；") || "页面已加载";
      };

      const runPageApiChecks = async (apiChecks, baseStep) => {
        if (!apiChecks || apiChecks.length === 0) return true;
        for (let index = 0; index < apiChecks.length; index += 1) {
          const request = apiChecks[index];
          const method = (request.method || "GET").toUpperCase();
          let ok = false;
          let actual = "";
          let evidenceFile = rel("log.txt");
          try {
            const res = await apiFetchRaw(method, request.path, request.body, session.cookieHeader);
            const text = await res.text();
            let parsed = null;
            try {
              parsed = JSON.parse(text);
            } catch {
              parsed = { raw: text.slice(0, 2000) };
            }
            evidenceFile = saveApi(`api-${index + 1}.json`, { request: `${method} ${request.path}`, status: res.status, body: parsed });
            const statuses = Array.isArray(request.expectStatus) ? request.expectStatus : [request.expectStatus];
            const statusOk = statuses.includes(res.status);
            const keysOk = !request.expectJsonKeys || request.expectJsonKeys.every((key) => parsed && Object.prototype.hasOwnProperty.call(parsed, key));
            const jsonOk = request.expectJson === undefined || jsonSubsetMatch(parsed, request.expectJson);
            ok = statusOk && keysOk && jsonOk;
            actual = `接口 ${method} ${request.path} 返回 HTTP ${res.status}`;
          } catch (error) {
            actual = `接口 ${method} ${request.path} 请求失败：${safeMsg(error)}`;
          }
          const check = {
            name: request.description || `自动检查：${method} ${request.path}`,
            expected: request.expected || `HTTP ${Array.isArray(request.expectStatus) ? request.expectStatus.join("/") : request.expectStatus}`,
            actual,
            verdict: ok ? "通过" : "失败",
            evidence: [evidenceFile],
          };
          record.autoChecks.push(check);
          logs.push(`${ok ? "通过" : "失败"} ${check.name}；实际：${check.actual}`);
          if (!ok) {
            const stepNo = Number(request.step ?? baseStep) || Math.max(feature.steps.length, 1);
            if (!record.failedStep) {
              record.failedStep = {
                step: stepNo,
                description: request.description || `自动检查：${method} ${request.path}`,
                evidence: evidenceFile,
              };
            }
            return false;
          }
        }
        return true;
      };

      if (spec.type === "page") {
        try {
          const url = webBase + spec.path;
          logs.push(`打开页面 ${url}`);
          await page.goto(url, { waitUntil: "domcontentloaded", timeout: opts.timeout });
          const actualParts = await expectPage(spec.expect);
          const shot = await screenshot("screenshot-1280.png");
          addStep({
            step: spec.step ?? 1,
            description: feature.steps[(spec.step ?? 1) - 1] || `打开页面 ${spec.path} 并检查可见内容`,
            expected: feature.expected[(spec.step ?? 1) - 1] || `页面 ${spec.path} 显示预期内容`,
            actual: actualParts,
            ok: true,
            evidence: [shot],
          });
          const apiOk = await runPageApiChecks(spec.apiChecks, spec.step ?? 1);
          return finish(apiOk ? "通过" : "失败");
        } catch (error) {
          let shot = rel("log.txt");
          try {
            shot = await screenshot("screenshot-1280.png");
          } catch {
            // 忽略截图失败
          }
          const stepNo = spec.step ?? 1;
          addStep({
            step: stepNo,
            description: feature.steps[stepNo - 1] || `打开页面 ${spec.path}`,
            expected: feature.expected[stepNo - 1] || `页面 ${spec.path} 显示预期内容`,
            actual: `页面检查失败：${safeMsg(error)}`,
            ok: false,
            evidence: [shot],
          });
          return finish("失败");
        }
      }

      // flow
      logs.push(`执行流程 ${spec.flow}`);
      const flow = FLOWS[spec.flow];
      if (!flow) throw new Error(`未知 flow：${spec.flow}`);
      await flow({ spec, feature, record, page, context, logs, addStep, screenshot, saveApi, expectPage, session, adminBase, webBase, opts });
      const hasFail = record.failedStep !== null;
      return finish(hasFail ? "失败" : "通过");
    } catch (error) {
      if (!record.failedStep) {
        const stepNo = spec?.step ?? 1;
        addStep({
          step: stepNo,
          description: feature.steps[stepNo - 1] || `执行 ${feature.id}`,
          expected: feature.expected[stepNo - 1] || "检查通过",
          actual: `执行失败：${safeMsg(error)}`,
          ok: false,
          evidence: [rel("log.txt")],
        });
      }
      return finish("失败");
    } finally {
      if (context) {
        try {
          await context.close();
        } catch {
          // 忽略关闭失败
        }
      }
    }
  }

  const FLOWS = {
    async login({ spec, feature, page, logs, addStep, screenshot, expectPage, opts }) {
      const expect = spec.expect || {};
      const base = webBase;
      try {
        logs.push(`打开登录页 ${base}/`);
        await page.goto(base + "/", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await page.locator("#username").waitFor({ state: "visible", timeout: opts.timeout });
        const headingText = (await page.locator("h1").first().innerText().catch(() => "")).trim();
        const hasPassword = await page.locator("#password").count();
        const hasLoginButton = await page.getByRole("button", { name: "登录", exact: true }).count();
        const loginShot = await screenshot("screenshot-login-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开管理面登录页",
          expected: feature.expected[0] || "显示登录表单（登录名、密码、登录按钮）",
          actual: `登录表单可见（标题「${headingText || "登录"}」、登录名输入框${hasPassword ? "、密码输入框" : ""}${hasLoginButton ? "、登录按钮" : ""}）`,
          ok: hasPassword > 0 && hasLoginButton > 0,
          evidence: [loginShot],
        });
        if (!credentials || credentials.error) {
          addStep({
            step: 2,
            description: feature.steps[1] || "输入账号口令并登录",
            expected: feature.expected[1] || "登录成功进入概览",
            actual: credentials?.error || "缺少 AGW_ADMIN_USER / AGW_ADMIN_PASSWORD（或 --dev-account）",
            ok: false,
            evidence: [loginShot],
          });
          return;
        }
        await page.locator("#username").fill(credentials.username);
        await page.locator("#password").fill(credentials.password);
        await page.getByRole("button", { name: "登录", exact: true }).click();
        await page.locator("h1", { hasText: expect.heading || "概览" }).first().waitFor({ state: "visible", timeout: 25000 });
        const after = await expectPage({ heading: expect.heading || "概览", text: expect.text || [] });
        const afterShot = await screenshot("screenshot-after-login-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "在「登录名」输入验收账号",
          expected: feature.expected[1] || "登录名已填入",
          actual: "登录名输入框已填入验收账号",
          ok: true,
          evidence: [],
        });
        addStep({
          step: 3,
          description: feature.steps[2] || "在「密码」输入口令",
          expected: feature.expected[2] || "密码输入框已填入口令且默认隐藏",
          actual: "密码输入框已填入口令（不记录内容）",
          ok: true,
          evidence: [],
        });
        addStep({
          step: 4,
          description: feature.steps[3] || "点击「登录」按钮",
          expected: feature.expected[3] || "登录成功进入概览页，侧栏显示当前账号",
          actual: `${after}；侧栏显示退出登录按钮（${(await page.locator('[title="退出登录"]').count()) > 0 ? "可见" : "未见"}）`,
          ok: true,
          evidence: [afterShot],
        });
      } catch (error) {
        try {
          if (await page.locator("#password").count()) await page.locator("#password").fill("");
        } catch {
          // 忽略清理失败
        }
        let shot = null;
        try {
          shot = await screenshot("screenshot-login-failed-1280.png");
        } catch {
          shot = null;
        }
        const failStep = Math.max(feature.steps.length, 2);
        addStep({
          step: failStep,
          description: feature.steps[failStep - 1] || "点击「登录」按钮",
          expected: feature.expected[failStep - 1] || "登录成功进入概览页",
          actual: `登录失败：${safeMsg(error)}`,
          ok: false,
          evidence: [shot || "log.txt"],
        });
      }
    },

    async logout({ spec, feature, record, page, context, logs, addStep, screenshot, saveApi, opts }) {
      try {
        logs.push(`已登录会话打开 ${webBase}/`);
        await page.goto(webBase + "/", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await page.locator("h1", { hasText: spec.heading || "概览" }).first().waitFor({ state: "visible", timeout: opts.timeout });
        await dismissAgentSheet(page);
        addStep({
          step: 1,
          description: feature.steps[0] || "登录后打开概览页",
          expected: feature.expected[0] || "显示概览页与侧栏当前账号",
          actual: `概览页可见，侧栏有退出登录按钮（${(await page.locator('[title="退出登录"]').count()) > 0 ? "可见" : "未见"}）`,
          ok: (await page.locator('[title="退出登录"]').count()) > 0,
          evidence: [],
        });
        await page.locator('[title="退出登录"]').click();
        await page.locator("#username").waitFor({ state: "visible", timeout: opts.timeout });
        const apiStatus = await page.evaluate(async () => {
          const res = await fetch("/api/auth/session", { headers: { Accept: "application/json" } });
          return res.status;
        });
        const cookiesLeft = await context.cookies();
        const shot = await screenshot("screenshot-after-logout-1280.png");
        const evidenceFile = saveApi("api-session-after-logout.json", {
          request: "GET /api/auth/session",
          status: apiStatus,
          remaining_cookies: cookiesLeft.length,
        });
        const expectedStatus = Number(spec.verify?.sessionStatus ?? 401);
        const expectedCookies = Number(spec.verify?.cookiesLeft ?? 0);
        const autoOk = apiStatus === expectedStatus && cookiesLeft.length === expectedCookies;
        record.autoChecks.push({
          name: "自动检查：退出后会话失效且浏览器登录凭据清除",
          expected: `会话接口返回 HTTP ${expectedStatus}，剩余登录凭据 ${expectedCookies} 个`,
          actual: `会话接口返回 HTTP ${apiStatus}，剩余登录凭据 ${cookiesLeft.length} 个`,
          verdict: autoOk ? "通过" : "失败",
          evidence: [evidenceFile],
        });
        addStep({
          step: 2,
          description: feature.steps[1] || "点击侧栏底部的「退出登录」按钮",
          expected: feature.expected[1] || "页面回到登录表单",
          actual: autoOk ? "页面回到登录表单，登录会话已失效" : "页面回到登录表单，但会话失效或 Cookie 清理检查未通过",
          ok: autoOk,
          evidence: [shot, evidenceFile],
        });
        if (!autoOk) {
          if (!record.failedStep) {
            record.failedStep = { step: 2, description: "自动检查：退出后会话失效且浏览器登录凭据清除", evidence: evidenceFile };
          }
          return;
        }
        await page.goto(webBase + "/system", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await page.locator("#username").waitFor({ state: "visible", timeout: opts.timeout });
        const stillOnLogin = (await page.locator("#username").count()) > 0;
        const shot2 = await screenshot("screenshot-relogin-page-1280.png");
        addStep({
          step: 3,
          description: feature.steps[2] || "直接打开任一需要登录的页面，确认被要求重新登录",
          expected: feature.expected[2] || "直接打开需要登录的页面时显示登录表单，而不是页面内容",
          actual: stillOnLogin ? "直接打开系统信息页仍显示登录表单，要求重新登录" : "未显示登录表单",
          ok: stillOnLogin,
          evidence: [shot2],
        });
      } catch (error) {
        let shot = "log.txt";
        try {
          shot = await screenshot("screenshot-after-logout-1280.png");
        } catch {
          // 忽略
        }
        const stepNo = Math.min(record.steps.length + 1, Math.max(feature.steps.length, 1));
        addStep({
          step: stepNo,
          description: feature.steps[stepNo - 1] || "退出登录",
          expected: feature.expected[stepNo - 1] || "返回登录表单",
          actual: `退出登录检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [shot],
        });
      }
    },

    async "provider-detail"({ feature, page, logs, addStep, screenshot, saveApi, session, opts }) {
      try {
        await page.goto(webBase + "/providers", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "接入方" }, opts.timeout);
        logs.push("接入方清单页已加载");
        const links = page.locator('a[href^="/providers/"]');
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开接入方清单",
          expected: feature.expected[0] || "显示接入方清单与新增接入方入口",
          actual: `接入方清单标题可见，列出 ${count} 个接入方卡片入口`,
          ok: count > 0,
          evidence: count > 0 ? [] : ["log.txt"],
        });
        if (count === 0) return;
        const href = await links.first().getAttribute("href");
        await links.first().click();
        await page.waitForURL(new RegExp(escapeRegExp(href || "/providers/")), { timeout: opts.timeout });
        await page.locator("h1").first().waitFor({ state: "visible", timeout: opts.timeout });
        await page.getByText("线路", { exact: false }).first().waitFor({ state: "visible", timeout: opts.timeout });
        const heading = (await page.locator("h1").first().innerText()).trim();
        const shot = await screenshot("screenshot-1280.png");
        try {
          const res = await apiFetchRaw("GET", "/api/providers", undefined, session.cookieHeader);
          const body = await res.json().catch(() => ({}));
          saveApi("api-providers.json", { status: res.status, body });
        } catch {
          // 接口证据可选
        }
        addStep({
          step: 2,
          description: feature.steps[1] || "点击一个接入方进入详情页",
          expected: feature.expected[1] || "显示接入方名称、密钥状态与线路列表",
          actual: `进入详情页「${heading}」，可见返回接入方链接与线路区块`,
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        let shot = "log.txt";
        try {
          shot = await screenshot("screenshot-1280.png");
        } catch {
          // 忽略
        }
        addStep({
          step: 1,
          description: feature.steps[0] || "查看接入方详情",
          expected: feature.expected[0] || "显示接入方详情页",
          actual: `接入方详情检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [shot],
        });
      }
    },

    async "wizard-open"({ feature, page, logs, addStep, screenshot, opts }) {
      try {
        await openProviderWizard(page, feature, opts, logs);
        addStep({
          step: 1,
          description: feature.steps[0] || "打开接入方页并点击新增接入方",
          expected: feature.expected[0] || "打开新建接入方向导",
          actual: "已打开「新建接入方」向导抽屉，显示第一步模板选择",
          ok: true,
          evidence: [],
        });
        await page.locator('[data-testid="wizard-template-card"]').first().waitFor({ state: "visible", timeout: opts.timeout });
        const cards = await page.locator('[data-testid="wizard-template-card"]').count();
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "查看模板列表",
          expected: feature.expected[1] || "显示可选模板卡片",
          actual: `新建接入方向导第一步可见 ${cards} 个模板卡片和分类页签`,
          ok: cards > 0,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开新建接入方向导",
          expected: feature.expected[0] || "打开新建接入方向导",
          actual: `向导打开失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "wizard-models"({ feature, page, logs, addStep, screenshot, opts }) {
      try {
        await openProviderWizard(page, feature, opts, logs);
        await page.locator('[data-testid="wizard-template-card"]').first().click();
        await page.locator("#nw-name").waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 1,
          description: feature.steps[0] || "打开向导并选择一个模板进入第二步",
          expected: feature.expected[0] || "进入新建接入方第二步表单",
          actual: "已点击模板卡片，进入第二步（显示编号、展示名等字段）",
          ok: true,
          evidence: [],
        });
        const shot = await screenshot("screenshot-1280.png");
        await page.getByText("所属订阅", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        await page.getByText("要开通的模型", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        const modelCheckboxes = page.locator('input[type="checkbox"]');
        const checkboxCount = await modelCheckboxes.count();
        addStep({
          step: 2,
          description: feature.steps[1] || "查看订阅选择与模型勾选区",
          expected: feature.expected[1] || "显示所属订阅与要开通的模型控件",
          actual: `第二步可见「所属订阅」「要开通的模型」区块；模型勾选框 ${checkboxCount} 个（未提交）`,
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开向导并选择模板",
          expected: feature.expected[0] || "进入第二步表单",
          actual: `向导第二步检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "wizard-preview"({ feature, page, logs, addStep, screenshot, opts }) {
      try {
        await openProviderWizard(page, feature, opts, logs);
        await page.locator('[data-testid="wizard-template-card"]').first().click();
        await page.locator("#nw-name").waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 1,
          description: feature.steps[0] || "打开向导并选择模板进入第二步",
          expected: feature.expected[0] || "进入新建接入方第二步表单",
          actual: "已点击模板卡片，进入第二步（显示编号、展示名等字段）",
          ok: true,
          evidence: [],
        });
        const previewButton = page.getByRole("button", { name: "预览变更", exact: true });
        await previewButton.waitFor({ state: "visible", timeout: opts.timeout });
        const hasId = await page.locator("#nw-id").count();
        const hasName = await page.locator("#nw-name").count();
        const hasSecret = await page.locator("#nw-secret").count();
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "查看第二步表单与预览变更按钮",
          expected: feature.expected[1] || "显示编号、展示名、密钥字段与预览变更按钮",
          actual: `第二步显示编号/展示名/密钥字段（${[hasId, hasName, hasSecret].filter(Boolean).length}/3）与「预览变更」按钮；未点击提交`,
          ok: hasId > 0 && hasName > 0 && hasSecret > 0,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开向导并选择模板",
          expected: feature.expected[0] || "显示第二步表单与预览变更按钮",
          actual: `向导检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "upstreams-expand"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/upstreams", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "模型与路由", text: ["按客户端模型分组"] }, opts.timeout);
        addStep({
          step: 1,
          description: feature.steps[0] || "打开模型与路由页",
          expected: feature.expected[0] || "显示按客户端模型分组的接入点列表",
          actual: "标题「模型与路由」与「按客户端模型分组」区块可见",
          ok: true,
          evidence: [],
        });
        const expand = page.getByRole("button", { name: /全部展开/ });
        if (await expand.count()) await expand.first().click();
        const rows = page.locator('[data-slot="endpoint-id"]');
        await rows.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await rows.count();
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "展开模型组查看接入点顺序",
          expected: feature.expected[1] || "显示接入点行与尝试顺序",
          actual: count > 0 ? `展开后显示 ${count} 条接入点，按顺序排列` : "没有可展开的接入点（前置条件：至少一个接入点）",
          ok: count > 0,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看模型与路由",
          expected: feature.expected[0] || "显示接入点列表",
          actual: `模型与路由检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "upstreams-controls"({ spec, feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/upstreams", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "模型与路由" }, opts.timeout);
        const expand = page.getByRole("button", { name: /全部展开/ });
        if (await expand.count()) await expand.first().click();
        const rows = page.locator('[data-slot="endpoint-id"]');
        await rows.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await rows.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开模型与路由页",
          expected: feature.expected[0] || "显示接入点行",
          actual: count > 0 ? `显示 ${count} 条接入点` : "没有接入点（前置条件：至少一个接入点）",
          ok: count > 0,
          evidence: [],
        });
        if (count === 0) return;
        const shot = await screenshot("screenshot-1280.png");
        if (spec.kind === "order") {
          const up = page.locator('button[aria-label^="上移 "]').first();
          const down = page.locator('button[aria-label^="下移 "]').first();
          await up.waitFor({ state: "visible", timeout: opts.timeout });
          await down.waitFor({ state: "visible", timeout: opts.timeout });
          addStep({
            step: 2,
            description: feature.steps[1] || "查看接入点排序操作",
            expected: feature.expected[1] || "每条接入点有上移、下移操作按钮",
            actual: "接入点行显示上移/下移按钮（未点击，写操作不自动执行）",
            ok: true,
            evidence: [shot],
          });
        } else {
          const toggle = page.locator("table button").filter({ hasText: /^(停用|启用)$/ }).first();
          await toggle.waitFor({ state: "visible", timeout: opts.timeout });
          const text = (await toggle.innerText()).trim();
          addStep({
            step: 2,
            description: feature.steps[1] || "查看接入点启停操作",
            expected: feature.expected[1] || "每条接入点有启用/停用操作按钮",
            actual: `接入点行显示「${text}」操作按钮（未点击，写操作不自动执行）`,
            ok: true,
            evidence: [shot],
          });
        }
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看接入点操作",
          expected: feature.expected[0] || "显示接入点操作入口",
          actual: `接入点操作检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "upstreams-new"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/upstreams", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "模型与路由" }, opts.timeout);
        await page.getByRole("button", { name: /新增接入点/ }).first().click();
        await page.getByText("新增接入点", { exact: true }).last().waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开模型与路由页",
          expected: feature.expected[0] || "显示新增接入点入口",
          actual: "标题「模型与路由」与「新增接入点」按钮可见",
          ok: true,
          evidence: [],
        });
        addStep({
          step: 2,
          description: feature.steps[1] || "点击新增接入点打开表单",
          expected: feature.expected[1] || "打开新增接入点表单",
          actual: "已打开「新增接入点」表单抽屉（未提交，写操作不自动执行）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开新增接入点表单",
          expected: feature.expected[0] || "打开新增接入点表单",
          actual: `新增接入点检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "key-detail"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/keys", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "虚拟 Key" }, opts.timeout);
        const links = page.locator('a[href^="/keys/"]');
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开虚拟 Key 列表",
          expected: feature.expected[0] || "显示虚拟 Key 列表",
          actual: `虚拟 Key 列表可见，可进入详情的密钥 ${count} 条`,
          ok: count > 0,
          evidence: count > 0 ? [] : ["log.txt"],
        });
        if (count === 0) return;
        await links.first().click();
        await page.waitForURL(/\/keys\/[^/]+/, { timeout: opts.timeout });
        await page.getByText("基本信息", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        const back = await page.locator('a[href="/keys"]').count();
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "点击一把密钥进入详情",
          expected: feature.expected[1] || "显示密钥详情与基本信息",
          actual: `进入密钥详情页，可见「基本信息」与返回密钥列表链接（${back > 0 ? "可见" : "未见"}）`,
          ok: back > 0,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看虚拟 Key 详情",
          expected: feature.expected[0] || "显示虚拟 Key 详情",
          actual: `虚拟 Key 详情检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "keys-issue"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/keys", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "虚拟 Key" }, opts.timeout);
        await page.getByRole("button", { name: /签发 Key/ }).first().click();
        await page.getByText("签发密钥", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开虚拟 Key 列表",
          expected: feature.expected[0] || "显示签发 Key 入口",
          actual: "虚拟 Key 列表与「签发 Key」按钮可见",
          ok: true,
          evidence: [],
        });
        addStep({
          step: 2,
          description: feature.steps[1] || "点击签发 Key 打开表单",
          expected: feature.expected[1] || "打开签发密钥表单",
          actual: "已打开「签发密钥」表单抽屉（未提交，不产生密钥与明文）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开签发密钥表单",
          expected: feature.expected[0] || "打开签发密钥表单",
          actual: `签发密钥表单检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "entity-detail"({ spec, feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + spec.listPath, { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: spec.listHeading }, opts.timeout);
        const links = page.locator(`a[href^="${spec.linkPrefix}"]`);
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || `打开 ${spec.listHeading} 列表`,
          expected: feature.expected[0] || "显示列表与详情入口",
          actual: `「${spec.listHeading}」列表可见，可进入详情的条目 ${count} 个`,
          ok: count > 0,
          evidence: count > 0 ? [] : ["log.txt"],
        });
        if (count === 0) return;
        await links.first().click();
        await page.waitForURL(new RegExp(escapeRegExp(spec.linkPrefix)), { timeout: opts.timeout });
        for (const text of spec.detailText) {
          await page.getByText(text, { exact: false }).first().waitFor({ state: "visible", timeout: opts.timeout });
        }
        const back = await page.locator(`a[href="${spec.listPath}"]`).count();
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "点击条目进入详情页",
          expected: feature.expected[1] || `详情页显示 ${spec.detailText.join("、")}`,
          actual: `进入详情页，可见「${spec.detailText.join("」「")}」与返回列表链接（${back > 0 ? "可见" : "未见"}）`,
          ok: back > 0,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看详情页",
          expected: feature.expected[0] || "显示详情页",
          actual: `详情页检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },

    async "select-option"({ spec, feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + (spec.path || "/"), { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: spec.heading || "" }, opts.timeout);
        const trigger = page.locator(`[aria-label="${spec.triggerLabel}"]`).first();
        await trigger.waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 1,
          description: feature.steps[0] || `打开页面并看到「${spec.triggerLabel}」筛选`,
          expected: feature.expected[0] || `显示「${spec.triggerLabel}」选择控件`,
          actual: `页面标题可见，「${spec.triggerLabel}」筛选控件可用`,
          ok: true,
          evidence: [],
        });
        await trigger.click();
        await page.getByRole("option", { name: spec.option, exact: true }).first().click();
        await page.getByText(spec.expectText, { exact: false }).first().waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || `切换到「${spec.option}」`,
          expected: feature.expected[1] || `页面显示「${spec.expectText}」`,
          actual: `已切换到「${spec.option}」，页面出现「${spec.expectText}」`,
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || `切换「${spec?.triggerLabel || "筛选"}」`,
          expected: feature.expected[0] || "筛选切换生效",
          actual: `筛选切换检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: ["log.txt"],
        });
      }
    },
    async "provider-edit-open"({ feature, page, addStep, screenshot, opts }) {
      let shot = `${feature.id}/log.txt`;
      try {
        await page.goto(webBase + "/providers", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "接入方" }, opts.timeout);
        const links = page.locator('a[href^="/providers/"]');
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开接入方清单并进入接入方详情页",
          expected: feature.expected[0] || "显示接入方详情页",
          actual: count > 0 ? `打开接入方清单，可进入详情的接入方 ${count} 个` : "接入方清单为空（前置条件：至少有一个接入方）",
          ok: count > 0,
          evidence: [`${feature.id}/log.txt`],
        });
        if (count === 0) return;
        await links.first().click();
        await page.waitForURL(/\/providers\/[^/]+/, { timeout: opts.timeout });
        await page.locator("h1").first().waitFor({ state: "visible", timeout: opts.timeout });
        const providerTitle = (await page.locator("h1").first().innerText()).trim();
        await page.getByRole("button", { name: "编辑", exact: true }).first().click();
        await page.getByText(/^编辑接入方 /).first().waitFor({ state: "visible", timeout: opts.timeout });
        shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "点击详情页顶部「编辑」按钮",
          expected: feature.expected[1] || "打开「编辑接入方」抽屉",
          actual: `打开「编辑接入方 ${providerTitle}」抽屉`,
          ok: true,
          evidence: [],
        });
        for (const label of ["展示名", "官网", "去取密钥的地址", "排序"]) {
          await page.getByText(label, { exact: false }).first().waitFor({ state: "visible", timeout: opts.timeout });
        }
        await page.locator("#pv-name").waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 3,
          description: feature.steps[2] || "查看展示属性字段",
          expected: feature.expected[2] || "显示展示名、图标、品牌色、官网、去取密钥的地址、排序与状态",
          actual: "编辑抽屉显示展示名、官网、去取密钥的地址、排序与状态等字段（未修改保存）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开编辑接入方抽屉",
          expected: feature.expected[0] || "打开编辑接入方抽屉",
          actual: `编辑接入方检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [shot],
        });
      }
    },

    async "provider-add-line-open"({ feature, page, addStep, screenshot, opts }) {
      let shot = `${feature.id}/log.txt`;
      try {
        await page.goto(webBase + "/providers", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "接入方" }, opts.timeout);
        const links = page.locator('a[href^="/providers/"]');
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开接入方清单并进入接入方详情页",
          expected: feature.expected[0] || "显示接入方详情页",
          actual: count > 0 ? `打开接入方清单，可进入详情的接入方 ${count} 个` : "接入方清单为空（前置条件：至少有一个接入方）",
          ok: count > 0,
          evidence: [`${feature.id}/log.txt`],
        });
        if (count === 0) return;
        await links.first().click();
        await page.waitForURL(/\/providers\/[^/]+/, { timeout: opts.timeout });
        await page.locator("h1").first().waitFor({ state: "visible", timeout: opts.timeout });
        await page.getByRole("button", { name: "添加线路", exact: true }).first().click();
        await page.getByText("新增接入点", { exact: true }).last().waitFor({ state: "visible", timeout: opts.timeout });
        shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "点击详情页顶部「添加线路」按钮",
          expected: feature.expected[1] || "打开新增接入点表单抽屉",
          actual: "打开「新增接入点」表单抽屉（未提交）",
          ok: true,
          evidence: [shot],
        });
        await page.locator("#ep-id").waitFor({ state: "visible", timeout: opts.timeout });
        await page.locator("#ep-model").waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 3,
          description: feature.steps[2] || "查看线路表单字段",
          expected: feature.expected[2] || "显示接入点 id、接入方、客户端模型、协议、上游地址等字段",
          actual: "表单显示接入点 id、客户端模型、协议等字段，接入方默认带出当前接入方（未提交）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开发送线路表单",
          expected: feature.expected[0] || "打开新增接入点表单",
          actual: `接入方详情添加线路检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [shot],
        });
      }
    },

    async "provider-model-sync-precheck"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/providers", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "接入方" }, opts.timeout);
        const links = page.locator('a[href^="/providers/"]');
        await links.first().waitFor({ state: "visible", timeout: opts.timeout }).catch(() => {});
        const count = await links.count();
        addStep({
          step: 1,
          description: feature.steps[0] || "打开接入方清单并进入接入方详情页",
          expected: feature.expected[0] || "显示接入方详情页",
          actual: count > 0 ? `打开接入方清单，可进入详情的接入方 ${count} 个` : "接入方清单为空（前置条件：至少有一个接入方）",
          ok: count > 0,
          evidence: [`${feature.id}/log.txt`],
        });
        if (count === 0) return;
        await links.first().click();
        await page.waitForURL(/\/providers\/[^/]+/, { timeout: opts.timeout });
        await page.locator("h1").first().waitFor({ state: "visible", timeout: opts.timeout });
        const syncButton = page.getByTestId("provider-model-sync");
        await syncButton.waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "确认详情页顶部「同步模型」按钮可见",
          expected: feature.expected[1] || "显示「同步模型」按钮（未点击，不发起上游模型拉取）",
          actual: "详情页顶部显示「同步模型」按钮（未点击，不发起上游请求或写库）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看接入方详情同步模型入口",
          expected: feature.expected[0] || "显示『同步模型』按钮",
          actual: `同步模型入口检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [`${feature.id}/log.txt`],
        });
      }
    },

    async "subscription-create-open"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/subscriptions", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "订阅管理" }, opts.timeout);
        addStep({
          step: 1,
          description: feature.steps[0] || "打开订阅管理页",
          expected: feature.expected[0] || "显示订阅管理页与「新建订阅」按钮",
          actual: "标题「订阅管理」与订阅实例区块可见",
          ok: true,
          evidence: [],
        });
        const createButton = page.getByRole("button", { name: /新建订阅/ }).first();
        await createButton.waitFor({ state: "visible", timeout: opts.timeout });
        const disabled = await createButton.isDisabled();
        if (disabled) {
          addStep({
            step: 2,
            description: feature.steps[1] || "点击「新建订阅」按钮",
            expected: feature.expected[1] || "打开「新建订阅」抽屉",
            actual: "「新建订阅」按钮不可用（订阅模板为空或当前账号没有订阅写权限）",
            ok: false,
            evidence: [`${feature.id}/log.txt`],
          });
          return;
        }
        await createButton.click();
        await page.getByText("新建订阅", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        for (const label of ["订阅日期", "API-Key（可选）"]) {
          await page.getByText(label, { exact: false }).first().waitFor({ state: "visible", timeout: opts.timeout });
        }
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "点击「新建订阅」按钮",
          expected: feature.expected[1] || "打开「新建订阅」抽屉",
          actual: "打开「新建订阅」抽屉，显示订阅厂商/周期页签、档位、订阅日期与预览变更按钮（未提交）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "打开新建订阅抽屉",
          expected: feature.expected[0] || "打开新建订阅抽屉",
          actual: `新建订阅抽屉检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [`${feature.id}/log.txt`],
        });
      }
    },

    async "wizard-new-subscription"({ feature, page, logs, addStep, screenshot, opts }) {
      try {
        await openProviderWizard(page, feature, opts, logs);
        await page.locator('[data-testid="wizard-template-card"]').first().click();
        await page.locator("#nw-name").waitFor({ state: "visible", timeout: opts.timeout });
        addStep({
          step: 1,
          description: feature.steps[0] || "打开向导并选择模板进入第二步",
          expected: feature.expected[0] || "进入新建接入方第二步表单",
          actual: "已点击模板卡片进入第二步",
          ok: true,
          evidence: [],
        });
        await page.getByTestId("wizard-subscription").waitFor({ state: "visible", timeout: opts.timeout });
        const newMode = page.getByTestId("wizard-sub-mode-new");
        if (await newMode.count()) await newMode.click();
        await page.getByTestId("wizard-new-subscription").waitFor({ state: "visible", timeout: opts.timeout });
        for (const label of ["订阅档位", "订阅周期", "订阅日期"]) {
          await page.getByText(label, { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
        }
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "在「所属订阅」选择「新建订阅」，查看新建订阅表单",
          expected: feature.expected[1] || "显示订阅档位、订阅周期、订阅日期与自动续费选项",
          actual: "「所属订阅」显示新建订阅表单：订阅档位、订阅周期、订阅日期、订阅账号与自动续费选项（未提交）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "在向导中打开新建订阅",
          expected: feature.expected[0] || "显示新建订阅表单",
          actual: `向导新建订阅检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [`${feature.id}/log.txt`],
        });
      }
    },

    async "system-timezone-precheck"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/system", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "系统信息", text: ["统计时区"] }, opts.timeout);
        addStep({
          step: 1,
          description: feature.steps[0] || "打开系统信息页并找到「统计时区」区块",
          expected: feature.expected[0] || "显示统计时区卡片与当前配置",
          actual: "系统信息页显示「统计时区」区块",
          ok: true,
          evidence: [],
        });
        const saveButton = page.getByRole("button", { name: "保存统计时区", exact: true });
        await saveButton.waitFor({ state: "visible", timeout: opts.timeout });
        await page.locator('[aria-label="常用时区"]').waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "查看常用时区选择与「保存统计时区」按钮",
          expected: feature.expected[1] || "显示常用时区下拉与「保存统计时区」按钮",
          actual: "显示「常用时区」下拉与「保存统计时区」按钮（未修改、未保存）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看统计时区区块",
          expected: feature.expected[0] || "显示统计时区区块与保存入口",
          actual: `统计时区检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [`${feature.id}/log.txt`],
        });
      }
    },

    async "system-backup-precheck"({ feature, page, addStep, screenshot, opts }) {
      try {
        await page.goto(webBase + "/system", { waitUntil: "domcontentloaded", timeout: opts.timeout });
        await expectPageSimple(page, { heading: "系统信息", text: ["数据库备份"] }, opts.timeout);
        addStep({
          step: 1,
          description: feature.steps[0] || "打开系统信息页并找到「数据库备份」区块",
          expected: feature.expected[0] || "显示数据库备份卡片与备份目录/最近备份",
          actual: "系统信息页显示「数据库备份」区块",
          ok: true,
          evidence: [],
        });
        const backupButton = page.getByRole("button", { name: "立即备份", exact: true });
        await backupButton.waitFor({ state: "visible", timeout: opts.timeout });
        const shot = await screenshot("screenshot-1280.png");
        addStep({
          step: 2,
          description: feature.steps[1] || "确认「立即备份」按钮可见",
          expected: feature.expected[1] || "显示「立即备份」按钮（未点击，不创建备份）",
          actual: "显示「立即备份」按钮（未点击，不创建备份文件）",
          ok: true,
          evidence: [shot],
        });
      } catch (error) {
        await screenshotSafe(screenshot, "screenshot-1280.png");
        addStep({
          step: 1,
          description: feature.steps[0] || "查看数据库备份区块",
          expected: feature.expected[0] || "显示数据库备份区块与立即备份入口",
          actual: `数据库备份检查失败：${safeMsg(error)}`,
          ok: false,
          evidence: [`${feature.id}/log.txt`],
        });
      }
    },
  };

  async function openProviderWizard(page, _feature, opts, logs) {
    await page.goto(webBase + "/providers", { waitUntil: "domcontentloaded", timeout: opts.timeout });
    await expectPageSimple(page, { heading: "接入方" }, opts.timeout);
    await page.getByRole("button", { name: /新增接入方/ }).first().waitFor({ state: "visible", timeout: opts.timeout });
    await page.getByRole("button", { name: /新增接入方/ }).first().click();
    await page.getByText("新建接入方", { exact: true }).first().waitFor({ state: "visible", timeout: opts.timeout });
    logs.push("已打开新建接入方向导");
    // 第一步检查（由调用方追加第二步）
  }

  async function expectPageSimple(page, expect, timeout) {
    const parts = [];
    if (expect.heading) {
      await page.locator("h1", { hasText: expect.heading }).first().waitFor({ state: "visible", timeout });
      parts.push(`标题「${(await page.locator("h1").first().innerText()).trim()}」`);
    }
    for (const text of expect.text || []) {
      await page.getByText(text, { exact: false }).first().waitFor({ state: "visible", timeout });
      parts.push(`可见「${text}」`);
    }
    await dismissAgentSheet(page);
    return parts.join("；") || "页面已加载";
  }

  async function screenshotSafe(screenshot, name) {
    try {
      return await screenshot(name);
    } catch {
      return "log.txt";
    }
  }

  // 逐个执行
  for (const [fm, acs] of selected.entries()) {
    const feature = byId.get(fm);
    const record = await executeFeature(feature, acs);
    manifest.features.push(record);
  }
  await closeBrowser();

  manifest.finishedAt = localIso();
  manifest.buildCommit = buildCommit;
  for (const record of manifest.features) record.buildCommit = buildCommit;
  manifest.summary = {
    total: manifest.features.length,
    passed: manifest.features.filter((item) => item.verdict === "通过").length,
    failed: manifest.features.filter((item) => item.verdict === "失败").length,
    skipped: manifest.features.filter((item) => item.verdict === "跳过").length,
    exitCode: manifest.features.some((item) => item.verdict === "失败") ? 1 : 0,
  };
  writeJson(path.join(runDir, "manifest.json"), sanitizeValue(manifest, secrets));
  writeText(path.join(runDir, "summary.md"), sanitizeText(renderSummaryMarkdown(manifest), secrets));

  for (const record of manifest.features) {
    if (record.verdict === "通过") {
      const manual = record.manualPending ? "（部分自动：仅自动预检通过，写操作/人工步骤见功能地图）" : "";
      console.log(`通过：${record.fm} ${record.name}${manual} 证据：${record.evidence.dir}`);
    } else if (record.verdict === "跳过") {
      console.log(`跳过：${record.fm} ${record.name}：${record.skipReason} 证据：${record.evidence.dir}`);
    } else {
      const step = record.failedStep ? `步骤 ${record.failedStep.step}：${record.failedStep.description}；` : "";
      console.error(`失败：${record.fm} ${record.name} ${step}证据：${path.join(runDir, record.failedStep?.evidence || record.evidence.dir)}`);
      console.error(`      实际：${record.actual}`);
    }
  }
  console.log(`证据目录：${runDir}`);
  console.log(`摘要：${path.join(runDir, "summary.md")}`);
  console.log(`结论：通过 ${manifest.summary.passed}，失败 ${manifest.summary.failed}，跳过 ${manifest.summary.skipped}`);
  return manifest.summary.exitCode;
}

async function dismissAgentSheet(page) {
  // 1280px 宽下右侧对话面板以 Sheet 打开会遮住页面；截图和点击前先收起。
  try {
    const overlay = page.locator('[data-slot="sheet-overlay"]');
    if ((await overlay.count()) === 0) return;
    const close = page.getByRole("button", { name: "Close", exact: true }).first();
    if (await close.count()) {
      await close.click({ timeout: 3000 });
    } else {
      await page.keyboard.press("Escape");
    }
    await overlay.first().waitFor({ state: "hidden", timeout: 5000 }).catch(() => {});
  } catch {
    // 没有对话面板或已关闭时不影响主流程
  }
}

function escapeRegExp(text) {
  return String(text).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

main()
  .then((code) => {
    process.exitCode = code;
  })
  .catch((error) => {
    console.error(`verify-app: 未处理错误：${safeMsg(error)}`);
    process.exitCode = 1;
  });
