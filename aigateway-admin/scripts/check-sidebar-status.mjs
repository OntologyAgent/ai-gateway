// 侧栏底部状态：一行——圆点、状态、必要时一个操作。
// 正常（绿）没有操作；待重载（黄）给「重载」；不可达（红）给「重连」；折叠成图标时点要反映真实状态。
import path from "node:path";
import fs from "node:fs";
import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import { allocatePort, onExit, validateBaseEnv } from "./regression-runtime.mjs";
import { clickConfirmReload, postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";

const TMP_ARTIFACTS = tempDir("agw-sidebar");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const BIN = path.resolve(ROOT, "..", "gateway", "target", "debug", "ai-gateway-passthrough");
const { adminBase: BASE } = validateBaseEnv();
const DB = path.join(LOCAL, "db", "gw-reg.db");
const TMP = tempDir("agw-sidebar");
const TMP_DB = path.join(TMP, "sidebar-reg.db");
const GW_PORT = String(await allocatePort());
const API_PORT = String(await allocatePort());
const ADMIN = "sidebar-admin-placeholder";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const children = [];

// 读懂底部那一行：状态文字、圆点的色调（和同类样式类比对，不写死色值）、操作按钮
const readStatus = (page) =>
  page.evaluate(() => {
    const footer = document.querySelector('[data-slot="sidebar-footer"]');
    const line = footer?.querySelector("b")?.parentElement ?? null;
    const dot = line?.querySelector("span.rounded-full") ?? null;
    const button = line?.querySelector("button") ?? null;
    const toneOf = (el) => {
      if (!el) return null;
      const color = getComputedStyle(el).backgroundColor;
      const probe = document.createElement("span");
      document.body.appendChild(probe);
      const tones = {};
      for (const [name, cls] of [["ok", "bg-ok"], ["warn", "bg-warn"], ["bad", "bg-destructive"]]) {
        probe.className = cls + " inline-block size-1";
        tones[name] = getComputedStyle(probe).backgroundColor;
      }
      probe.remove();
      return Object.entries(tones).find(([, c]) => c === color)?.[0] ?? color;
    };
    const visible = (el) => !!el && el.getClientRects().length > 0;
    const lineShown = visible(line); // 折叠成图标时整行是 display:none
    const collapsedDot = lineShown ? null : ([...(footer?.querySelectorAll("span.rounded-full") ?? [])].find(visible) ?? null);
    return {
      label: lineShown ? (line.querySelector("b")?.innerText ?? null) : null,
      tone: toneOf(dot),
      action: lineShown ? (button?.innerText ?? null) : null,
      actionDisabled: lineShown && button ? button.disabled : null,
      title: lineShown ? (line?.getAttribute("title") ?? null) : null,
      text: footer?.innerText.replace(/\n+/g, " | ") ?? null,
      logout: !!footer?.querySelector('button[title="退出登录"]'),
      collapsedDotTone: line && visible(line) ? null : toneOf(collapsedDot),
    };
  });

const login = async (page, base) => {
  await page.goto(base + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
};
const waitHealthy = async (url, want) => {
  for (let i = 0; i < 60; i++) {
    const ok = await fetch(url + "/healthz").then((r) => r.ok).catch(() => false);
    if (ok === want) return true;
    await sleep(250);
  }
  return false;
};
const startGateway = () => {
  const child = spawn(BIN, [], {
      cwd: ROOT,
      stdio: "ignore",
      env: {
        ...process.env,
        GATEWAY_LISTEN_ADDR: "127.0.0.1:" + GW_PORT,
        GATEWAY_TOKEN: "sidebar-client-placeholder",
        GATEWAY_ADMIN_TOKEN: ADMIN,
        GATEWAY_REGISTRY_SQLITE_PATH: TMP_DB,
        GATEWAY_UPSTREAM_BASE_URL: "https://api.deepseek.com",
        DEEPSEEK_API_KEY: "placeholder",
      },
    });
  children.push(child);
  return child;
};

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  // ── 1. 正常：只有圆点和「在线」，没有任何操作与多余信息 ──
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  await page.reload({ waitUntil: "networkidle" });
  await page.waitForTimeout(900);
  out.normal = await readStatus(page);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "sidebar-normal.png"), clip: { x: 0, y: 560, width: 260, height: 340 } });

  // ── 2. 漂移：黄点 + 待重载 + 重载；点一下回到在线 ──
  // ds-cn-7 是漂移校验公用的样本行，别的脚本跑完会把它删掉：这里自己补上，并让网关先加载它，之后的改动才算漂移。
  execFileSync("sqlite3", [DB, "INSERT OR IGNORE INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled, model_version, context_window, max_output_tokens) VALUES ('ds-cn-7','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',50,1,NULL,NULL,NULL);"]);
  onExit(() => {
    try {
      execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority=55, base_url='https://api.deepseek.com' WHERE id='ds-cn-7';"]);
    } catch {
      // 退出恢复失败不掩盖原本错误
    }
  });
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  const now = execFileSync("sqlite3", [DB, "SELECT priority FROM endpoints WHERE id='ds-cn-7';"]).toString().trim();
  execFileSync("sqlite3", [DB, "UPDATE endpoints SET priority = " + (now === "55" ? 50 : 55) + " WHERE id='ds-cn-7';"]);
  await page.reload({ waitUntil: "networkidle" });
  await page.waitForTimeout(900);
  out.drift = await readStatus(page);
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "sidebar-drift.png"), clip: { x: 0, y: 560, width: 260, height: 340 } });
  await page.getByRole("button", { name: /^重载$/ }).click();
  await clickConfirmReload(page);
  await page.locator('[data-slot="sidebar-footer"] b', { hasText: "在线" }).waitFor({ timeout: 20000 });
  await page.waitForTimeout(500);
  out.afterReload = await readStatus(page);

  // ── 3. 网关挂了：红点 + 不可达 + 重连；折叠成图标时点也是红的 ──
  execFileSync("rm", ["-f", TMP_DB]);
  execFileSync("sqlite3", [DB, ".backup " + TMP_DB]);
  let gateway = startGateway();
  out.tempGatewayUp = await waitHealthy("http://127.0.0.1:" + GW_PORT, true);
  children.push(
    spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", API_PORT], {
      cwd: ROOT,
      stdio: "ignore",
      env: { ...process.env, GATEWAY_BASE_URL: "http://127.0.0.1:" + GW_PORT, GATEWAY_ADMIN_TOKEN: ADMIN },
    }),
  );
  for (let i = 0; i < 30 && !(await fetch("http://localhost:" + API_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) await sleep(300);

  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page2, "http://localhost:" + API_PORT);
  await page2.locator('[data-slot="sidebar-footer"] b', { hasText: "在线" }).waitFor({ timeout: 15000 });
  out.tempOnline = await readStatus(page2);

  gateway.kill("SIGTERM");
  out.tempGatewayDown = await waitHealthy("http://127.0.0.1:" + GW_PORT, false);
  await page2.reload({ waitUntil: "networkidle" });
  await page2.locator('[data-slot="sidebar-footer"] b', { hasText: "不可达" }).waitFor({ timeout: 15000 });
  await page2.waitForTimeout(400);
  out.unreachable = await readStatus(page2);
  await page2.screenshot({ path: path.join(TMP_ARTIFACTS, "sidebar-unreachable.png"), clip: { x: 0, y: 560, width: 260, height: 340 } });

  await page2.locator('[data-sidebar="rail"]').first().click();
  await page2.waitForTimeout(900);
  out.collapsed = await readStatus(page2);
  await page2.screenshot({ path: path.join(TMP_ARTIFACTS, "sidebar-collapsed-unreachable.png"), clip: { x: 0, y: 0, width: 200, height: 900 } });
  await page2.locator('[data-sidebar="rail"]').first().click();
  await page2.waitForTimeout(900);

  // ── 4. 网关回来，点「重连」不刷新页面就恢复在线 ──
  gateway = startGateway();
  out.tempGatewayBack = await waitHealthy("http://127.0.0.1:" + GW_PORT, true);
  await page2.evaluate(() => {
    window.__stayedOnPage = 1;
  });
  await page2.getByRole("button", { name: /^重连$/ }).click();
  await page2.locator('[data-slot="sidebar-footer"] b', { hasText: "在线" }).waitFor({ timeout: 15000 });
  await page2.waitForTimeout(400);
  out.reconnected = await readStatus(page2);
  out.stayedOnPage = await page2.evaluate(() => window.__stayedOnPage === 1);
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  fs.rmSync(TMP, { recursive: true, force: true });
}

const n = out.normal;
const d = out.drift;
const u = out.unreachable;
const quiet = !/个接入点|快照|配置已生效|共享口令|库与网关不一致/.test(n.text ?? "x");
const checks = {
  normalIsJustOnline: n.label === "在线" && n.tone === "ok" && n.action === null,
  normalHasNoExtraInfo: quiet,
  logoutStillThere: n.logout === true,
  driftIsWarnWithReload: d.label === "待重载" && d.tone === "warn" && d.action === "重载" && d.actionDisabled === false,
  reloadReturnsToOnline: out.afterReload.label === "在线" && out.afterReload.action === null,
  tempGatewayCameUpAndWentDown: out.tempGatewayUp && out.tempGatewayDown && out.tempOnline.label === "在线",
  unreachableIsBadWithReconnect: u.label === "不可达" && u.tone === "bad" && u.action === "重连" && /网关不可达/.test(u.title ?? ""),
  collapsedDotFollowsState: out.collapsed.label === null && out.collapsed.collapsedDotTone === "bad",
  reconnectRecoversWithoutReload: out.tempGatewayBack && out.reconnected.label === "在线" && out.reconnected.action === null && out.stayedOnPage,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
