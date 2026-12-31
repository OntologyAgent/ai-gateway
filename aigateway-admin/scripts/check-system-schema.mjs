// M0.4：系统信息页的「数据库」卡，以及写前守卫。
// 覆盖：两库齐全时的显示、库被改坏一列后的显示、通过管理面提交变更被拦下且库保持原样。
import fs from "node:fs";
import path from "node:path";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, validateBaseEnv } from "./regression-runtime.mjs";
import { tempDir } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-m04");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const GW = path.resolve(ROOT, "..", "gateway");
const BIN = path.join(GW, "target", "debug", "ai-gateway-passthrough");
const { adminBase: BASE } = validateBaseEnv();
const DB = path.join(LOCAL, "db", "gw-reg.db");
const ADMIN = "m04-admin-placeholder";
const TMP = tempDir("agw-m04");
const TMP_DB = path.join(TMP, "schema.db");
const BLOCKED_DB = path.join(TMP, "blocked.db");
const GW_PORT = String(await allocatePort());
const MISMATCH_API_PORT = String(await allocatePort());
const BLOCKED_API_PORT = String(await allocatePort());
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const children = [];
const start = (cmd, args, env) => {
  const child = spawn(cmd, args, { cwd: ROOT, stdio: "ignore", env: { ...process.env, ...env } });
  children.push(child);
  return child;
};
const waitHealthy = async (url, want) => {
  for (let i = 0; i < 60; i++) {
    if ((await fetch(url + "/healthz").then((r) => r.ok).catch(() => false)) === want) return true;
    await sleep(250);
  }
  return false;
};
const waitApi = async (port) => {
  for (let i = 0; i < 40; i++) {
    if (await fetch("http://localhost:" + port + "/api/health").then((r) => r.ok).catch(() => false)) return true;
    await sleep(300);
  }
  return false;
};
const sql = (db, statement) => execFileSync("sqlite3", [db, statement]).toString().trim();
// 审计表的行数。全新的库里这张表要等第一次写入才建出来，而 SQLite 在准备语句时就要求表存在，
// 所以分两步：表不在回 absent，在才数行数。被拦下的写入前后必须相同。
const auditState = (db) =>
  sql(db, "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='admin_changes';") === "0"
    ? "absent"
    : sql(db, "SELECT count(*) FROM admin_changes;");

// 读「数据库」卡：每个库一行——值、是否标黄、说明
const readDb = (page) =>
  page.evaluate(() => {
    const card = [...document.querySelectorAll("main section.glass")].find((el) =>
      [...el.querySelectorAll("h2")].some((h) => h.innerText.trim() === "数据库"),
    );
    if (!card) return null;
    const rows = {};
    for (const row of card.querySelectorAll(".border-b")) {
      const spans = row.querySelectorAll(":scope > div > span");
      if (spans.length >= 2) {
        rows[spans[0].innerText.trim()] = {
          value: spans[1].innerText.trim(),
          warn: spans[1].className.includes("text-warn"),
          hint: row.querySelector("p")?.innerText.trim() ?? "",
        };
      }
    }
    return rows;
  });

async function login(page, base) {
  await page.goto(base + "/system", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.getByRole("heading", { name: "数据库", exact: true }).waitFor({ timeout: 15000 });
  await page.waitForTimeout(600);
}

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  // ── A. 两库齐全 ──
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);
  out.ok = await readDb(page);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m04-schema-ok-1440.png") });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  // 1280 下 Agent 面板是盖在右侧的抽屉，关掉才算真正看过并排布局
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.drawerClosed = (await page.locator('[role="dialog"]', { hasText: "Agent" }).count()) === 0;
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "m04-schema-ok-1280.png") });

  // ── B. 网关跑着的时候，登记库被改坏一列 ──
  execFileSync("rm", ["-f", TMP_DB]);
  execFileSync("sqlite3", [DB, ".backup " + TMP_DB]);
  // 启起来的网关进程在本脚本里不用引用，退出时由 children 统一收掉
  start(BIN, [], {
    GATEWAY_LISTEN_ADDR: "127.0.0.1:" + GW_PORT,
    GATEWAY_TOKEN: "m04-client-placeholder",
    GATEWAY_ADMIN_TOKEN: ADMIN,
    GATEWAY_REGISTRY_SQLITE_PATH: TMP_DB,
    GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
    DEEPSEEK_API_KEY: "placeholder",
  });
  out.tempGatewayUp = await waitHealthy("http://127.0.0.1:" + GW_PORT, true);
  sql(TMP_DB, "ALTER TABLE endpoints DROP COLUMN max_output_tokens;");
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", MISMATCH_API_PORT], {
    GATEWAY_BASE_URL: "http://127.0.0.1:" + GW_PORT,
    GATEWAY_ADMIN_TOKEN: ADMIN,
  });
  out.tempApiUp = await waitApi(Number(MISMATCH_API_PORT));
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page2, "http://localhost:" + MISMATCH_API_PORT);
  await page2.getByText("结构不齐", { exact: true }).waitFor({ timeout: 15000 });
  out.mismatch = await readDb(page2);
  await page2.screenshot({ path: path.join(TMP_ARTIFACTS, "m04-schema-mismatch-1440.png") });

  // ── C. 通过管理面提交变更：库不匹配 → 拦下，库保持原样 ──
  execFileSync("rm", ["-f", BLOCKED_DB]);
  execFileSync("sqlite3", [DB, ".backup " + BLOCKED_DB]);
  sql(BLOCKED_DB, "ALTER TABLE endpoints DROP COLUMN max_output_tokens;");
  // 这个库是真实登记库的副本，审计表本来就在：要看的是「行数没变」，不是「表没出现」
  const before = {
    providers: sql(BLOCKED_DB, "SELECT count(*) FROM providers;"),
    endpoints: sql(BLOCKED_DB, "SELECT count(*) FROM endpoints;"),
    audit: auditState(BLOCKED_DB),
  };
  start(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", BLOCKED_API_PORT], {
    GATEWAY_BASE_URL: "http://127.0.0.1:" + GW_PORT,
    GATEWAY_ADMIN_TOKEN: ADMIN,
    GATEWAY_BIN: BIN,
    GATEWAY_REGISTRY_SQLITE_PATH: BLOCKED_DB,
  });
  out.blockedApiUp = await waitApi(Number(BLOCKED_API_PORT));
  const page3 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page3.goto("http://localhost:" + BLOCKED_API_PORT + "/system", { waitUntil: "networkidle" });
  await loginAdmin(page3, { waitMs: 1200 });
  out.plan = await page3.evaluate(() =>
    fetch("/api/change/plan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        reason: "守卫测试",
        ops: [
          {
            op: "endpoint.upsert",
            id: "should-never-land",
            provider_id: "deepseek",
            model_name: "m",
            native_format: "anthropic_messages",
            upstream_model: "m",
            base_url: "https://api.example.com",
            model_kind: "chat",
            priority: 1,
            enabled: true,
          },
        ],
      }),
    }).then(async (r) => ({ status: r.status, body: await r.json() })),
  );
  // 全新的库里审计表要等第一次写入才建出来，所以上面的查询在表不在时回 absent；被拦下的写入前后必须相同
  out.after = {
    audit: auditState(BLOCKED_DB),
    providers: sql(BLOCKED_DB, "SELECT count(*) FROM providers;"),
    endpoints: sql(BLOCKED_DB, "SELECT count(*) FROM endpoints;"),
  };
  out.before = before;
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  fs.rmSync(TMP, { recursive: true, force: true });
}

const ok = out.ok ?? {};
const mm = out.mismatch ?? {};
const plan = out.plan ?? {};
const detail = typeof plan.body?.detail === "string" ? plan.body.detail : "";
const checks = {
  registryOkAndWritable: ok["登记库"]?.value === "结构齐全，可写入" && !ok["登记库"]?.warn,
  keysOk: ok["密钥库"]?.value === "结构齐全" && !ok["密钥库"]?.warn,
  // 联调库可能已经跑过迁移：最近迁移可以是「无迁移记录」（#40 后的当前页面文案），也可以是具体时间
  infoShownWithoutMigration:
    /指纹 .{16}/.test(ok["登记库"]?.hint ?? "") &&
    /迁移版本 (v\d+|无记录)/.test(ok["登记库"]?.hint ?? "") &&
    !/未声明/.test(ok["登记库"]?.hint ?? "") &&
    /最近迁移：(无迁移记录|\d{4})/.test(ok["登记库"]?.hint ?? ""),
  noOverflow: out.overflow?.scrollW === out.overflow?.clientW && out.overflow?.body <= 1280,
  drawerClosedAt1280: out.drawerClosed === true,
  tempStackUp: out.tempGatewayUp === true && out.tempApiUp === true,
  mismatchShown: mm["登记库"]?.value === "结构不齐" && mm["登记库"]?.warn === true,
  mismatchNamesColumnAndBlock: /endpoints\.max_output_tokens/.test(mm["登记库"]?.hint ?? "") && /已禁止写入/.test(mm["登记库"]?.hint ?? ""),
  planRefused: plan.status === 500 && plan.body?.error === "plan_failed" && plan.body?.write_blocked === "schema_mismatch",
  planExplainsWhy: /已禁止写入/.test(detail) && /endpoints\.max_output_tokens/.test(detail),
  refusedWriteLeftNoTrace:
    out.after?.audit === out.before?.audit && out.after?.providers === out.before?.providers && out.after?.endpoints === out.before?.endpoints,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
