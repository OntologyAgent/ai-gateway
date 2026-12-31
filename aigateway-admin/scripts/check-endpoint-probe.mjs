import { loginAdmin } from "./login-helper.mjs";
// M2.4 连通性测试：上游页每行的「测试」。
// 不碰真实 DeepSeek：三个本地假上游（回 200 / 回 400 / 回 401）经真实的「预览 → 应用 → 重载」加进登记库再测；
// 连不上的样例用库里指向死端口的 e2e-dead。探测不落用量事件——探测前后用量汇总必须不变。
import { chromium } from "./browser-runtime.mjs";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { allocatePort, tmpFile, validateBaseEnv } from "./regression-runtime.mjs";

const { adminBase: BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
// 三个假上游用系统分配的空闲端口，避开正式验收 slot、生产管理面与本次回归自身地址
const UP_OK = await allocatePort();
const UP_AUTH = await allocatePort();
const UP_BADREQ = await allocatePort();
const LOG_OK = tmpFile("probe-upstream-ok.log");
const LOG_AUTH = tmpFile("probe-upstream-auth.log");
const LOG_BADREQ = tmpFile("probe-upstream-badreq.log");
const DEAD_ID = "e2e-dead";
const children = [];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const startUpstream = (port, status, logfile) => {
  fs.rmSync(logfile, { force: true });
  children.push(spawn("/usr/bin/python3", [path.join(ROOT, "scripts", "probe-upstream.py"), String(port), String(status), logfile], { stdio: "ignore" }));
};
const waitUpstream = async (port) => {
  for (let i = 0; i < 40; i++) {
    // 探活用自己的请求体，免得和网关发的最小请求混在一起
    if (await fetch("http://127.0.0.1:" + port + "/v1/messages", { method: "POST", body: "ready" }).then((r) => r.status === 200 || r.status === 400 || r.status === 401).catch(() => false)) return true;
    await sleep(250);
  }
  return false;
};

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  startUpstream(UP_OK, 200, LOG_OK);
  startUpstream(UP_AUTH, 401, LOG_AUTH);
  startUpstream(UP_BADREQ, 400, LOG_BADREQ);
  out.upstreamsUp = (await waitUpstream(UP_OK)) && (await waitUpstream(UP_AUTH)) && (await waitUpstream(UP_BADREQ));

  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  // 真实流程：预览 → 应用（自动重载），把两个指向假上游的接入点加进登记库
  const planApply = (ops, reason) =>
    page.evaluate(async (payload) => {
      const plan = await fetch("/api/change/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) }).then((r) => r.json());
      if (!plan.change_token) return { plan };
      const apply = await fetch("/api/change/apply", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ change_token: plan.change_token }) }).then((r) => r.json());
      return { plan: { ok: plan.report.ok }, apply: { exit_code: apply.exit_code, reload: apply.reload, errors: apply.report?.errors } };
    }, { ops, reason });
  const endpoint = (id, port, priority) => ({
    op: "endpoint.upsert", id, provider_id: "deepseek", model_name: "probe-test-model",
    native_format: "anthropic_messages", upstream_model: "probe-test-model",
    base_url: "http://127.0.0.1:" + port, model_kind: "chat", priority, enabled: true,
  });
  out.added = await planApply(
    [endpoint("probe-ok-1", UP_OK, 5), endpoint("probe-auth-1", UP_AUTH, 5), endpoint("probe-badreq-1", UP_BADREQ, 5)],
    "连通性测试：加三个指向本地假上游的接入点",
  );

  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  // 模型组默认折叠（设计 4.5）：先全部展开，行才会渲染出来
  const expandAll = page.getByRole("button", { name: "全部展开" });
  if (await expandAll.count()) {
    await expandAll.first().click();
    await page.waitForTimeout(400);
  }
  // 模型组表头的「实际尝试顺序」里也含接入点 id：等行时要限定到带「测试」按钮的接入点行
  await page
    .locator("tr", { hasText: "probe-ok-1" })
    .filter({ has: page.getByRole("button", { name: "测试" }) })
    .waitFor({ timeout: 15000 });

  // 模型组表头那一行也含模型名（如 e2e-dead），所以要限定到带「测试」按钮的接入点行
  const row = (id) => page.locator("tr", { hasText: id }).filter({ has: page.getByRole("button", { name: "测试" }) });
  const probeRow = async (id) => {
    await row(id).getByRole("button", { name: "测试" }).click();
    await row(id).getByText(/可达|不可达|测不了/).first().waitFor({ timeout: 15000 });
    return row(id).getByText(/可达|不可达|测不了/).first().innerText();
  };
  const summary = () => page.evaluate(() => fetch("/api/usage/summary").then((r) => r.json()));

  // ── 1. 连不上的接入点：显示不可达；探测不落用量事件 ──
  const before = await summary();
  out.dead = [await probeRow(DEAD_ID), await probeRow(DEAD_ID), await probeRow(DEAD_ID)];
  const after = await summary();
  out.usageUnchanged = { total: [before.total, after.total], failed: [before.failed, after.failed] };

  // ── 1b. 已停用的接入点不在网关的快照里：页面要说清楚「测不了」，而不是报一个假的可达 ──
  out.disabled = await probeRow("ds-missing-1");

  // ── 2. 最小合法请求：回 200 算通；回 401 提示凭证；回 400 提示请求被拒（两者分开） ──
  out.ok = await probeRow("probe-ok-1");
  out.auth = await probeRow("probe-auth-1");
  out.badreq = await probeRow("probe-badreq-1");

  // ── 3. 假上游收到的就是真实流量的那一套：带上游凭证、请求体是最小合法请求 ──
  const read = (file) => (fs.existsSync(file) ? fs.readFileSync(file, "utf8").trim().split("\n").filter(Boolean).map(JSON.parse) : []);
  const sentOf = (file) => read(file).filter((r) => r.body !== "ready"); // 探活那一次不算
  out.sent = { ok: sentOf(LOG_OK), auth: sentOf(LOG_AUTH), badreq: sentOf(LOG_BADREQ) };
  const env = fs.readFileSync(path.join(LOCAL, "env.sh"), "utf8");
  out.expectedKey = (((/export DEEPSEEK_API_KEY=(.*)/.exec(env) || [])[1] || "").trim().replace(/^(['"])(.*)\1$/, "$2"));

  // ── 4. 接口：不存在的接入点 → 404；非法 id → 422 ──
  out.api = await page.evaluate(async () => {
    const none = await fetch("/api/endpoints/no-such-endpoint/probe", { method: "POST" });
    const bad = await fetch("/api/endpoints/Bad%20Id/probe", { method: "POST" });
    return { none: none.status, bad: bad.status };
  });

  await page.screenshot({ path: tmpFile("m24-probe-1440.png") });
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    const table = document.querySelector("table")?.parentElement;
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth, tableScrollW: table?.scrollWidth, tableClientW: table?.clientWidth };
  });
  await page.screenshot({ path: tmpFile("m24-probe-1280.png") });

  // ── 5. 收尾：停用这三个接入点（经真实流程），库回到原样 ──
  out.cleanup = await planApply(
    [{ op: "endpoint.disable", id: "probe-ok-1" }, { op: "endpoint.disable", id: "probe-auth-1" }, { op: "endpoint.disable", id: "probe-badreq-1" }],
    "连通性测试：收尾",
  );
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
}

const sentAll = [...out.sent.ok, ...out.sent.auth, ...out.sent.badreq];
const sentBodies = sentAll.map((r) => {
  try {
    return JSON.parse(r.body);
  } catch {
    return null;
  }
});
const checks = {
  fakeUpstreamsUp: out.upstreamsUp === true,
  addedThroughRealFlow: out.added?.plan?.ok === true && out.added?.apply?.exit_code === 0 && out.added?.apply?.reload?.ok === true,
  unreachableShown: out.dead?.length === 3 && out.dead.every((text) => /不可达/.test(text) && /连不上/.test(text)),
  usageUntouchedByProbes: out.usageUnchanged.total[0] === out.usageUnchanged.total[1] && out.usageUnchanged.failed[0] === out.usageUnchanged.failed[1],
  disabledEndpointSaysCannotTest: /测不了：接入点不在网关已加载的快照里/.test(out.disabled ?? ""),
  reachableOn200IsOk: /可达 · HTTP 200/.test(out.ok ?? ""),
  reachableOn401FlagsCredential: /可达，但凭证被拒 · HTTP 401/.test(out.auth ?? ""),
  reachableOn400FlagsRequest: /可达，但请求被拒（模型名或参数可能不对） · HTTP 400/.test(out.badreq ?? ""),
  sentRealCredential: sentAll.length === 3 && sentAll.every((r) => r.path === "/v1/messages" && r.x_api_key === out.expectedKey && !r.authorization),
  sentMinimalRequest: sentBodies.every(
    (b) =>
      b &&
      b.model === "probe-test-model" &&
      b.max_tokens === 1 &&
      b.stream === undefined &&
      b.messages?.[0]?.role === "user" &&
      b.messages?.[0]?.content === "hi",
  ),
  notFoundIs404: out.api?.none === 404,
  invalidIdIs422: out.api?.bad === 422,
  cleanupDisabledBoth: out.cleanup?.plan?.ok === true && out.cleanup?.apply?.exit_code === 0,
  noOverflowAt1280: out.overflow?.scrollW === out.overflow?.clientW && out.overflow?.body <= 1280 && out.overflow?.tableScrollW <= out.overflow?.tableClientW,
};
console.log(JSON.stringify({ ...out, expectedKey: undefined, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
