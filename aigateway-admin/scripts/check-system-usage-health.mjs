import { chromium } from "./browser-runtime.mjs";
import { loginAdmin } from "./login-helper.mjs";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";
// M0.6 事件通道健康 + M13.4 容量与性能：系统信息页两张卡与接口一致、丢弃/失败高亮、降级与 1280 不溢出。
const { adminBase: BASE } = validateBaseEnv();
const browser = await chromium.launch({ channel: "chrome" });
const out = {};

async function readSection(page, title) {
  return page
    .locator("section.glass", { has: page.getByRole("heading", { name: title, exact: true }) })
    .evaluate((el) => {
      const rows = {};
      for (const row of el.querySelectorAll(".border-b")) {
        const spans = row.querySelectorAll(":scope > div > span");
        if (spans.length >= 2) {
          rows[spans[0].innerText.trim()] = {
            value: spans[1].innerText.trim(),
            warn: spans[1].classList.contains("text-warn"),
          };
        }
      }
      return rows;
    });
}

async function refreshCard(page, title) {
  await page
    .locator("section.glass", { has: page.getByRole("heading", { name: title, exact: true }) })
    .getByRole("button", { name: "刷新" })
    .click();
  await page.waitForTimeout(450);
}

try {
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/system", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.getByRole("heading", { name: "事件通道健康", exact: true }).waitFor({ timeout: 15000 });
  await page.waitForTimeout(600);

  out.api = await page.evaluate(() => fetch("/api/system/usage-health").then((r) => r.json()));
  out.channel = await readSection(page, "事件通道健康");
  out.capacity = await readSection(page, "容量与性能");

  // 丢弃 / 缺失 / 写入失败 > 0 时必须高亮；用路由拦截构造这些值，不依赖常驻环境的真实计数。
  const mocked = {
    sampled_at: "2026-12-21T12:00:00Z",
    gateway: {
      ok: true,
      sink: "sqlite",
      queue: { capacity: 64, queued: 5, dropped: 2, dropped_closed: 0, missing_model: 1, attribution_discards: 0 },
      write: { count: 5, failed: 1, last_ms: 3, max_ms: 12 },
    },
    usage_db: {
      configured: true,
      size_bytes: 2048,
      last_rebuilt_at: "2026-12-21T10:00:00Z",
      stored_offset_minutes: 480,
      stored_label: "UTC+08:00",
    },
  };
  await page.route("**/api/system/usage-health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(mocked) }),
  );
  await refreshCard(page, "事件通道健康");
  out.mockChannel = await readSection(page, "事件通道健康");
  out.mockCapacity = await readSection(page, "容量与性能");

  const degraded = {
    ...mocked,
    gateway: { ok: false, kind: "unreachable", detail: "网关不可达（ConnectError）" },
  };
  await page.unroute("**/api/system/usage-health");
  await page.route("**/api/system/usage-health", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(degraded) }),
  );
  await refreshCard(page, "事件通道健康");
  out.degradedChannel = await readSection(page, "事件通道健康");
  out.degradedCapacity = await readSection(page, "容量与性能");

  await page.unroute("**/api/system/usage-health");
  await refreshCard(page, "事件通道健康");
  await page.screenshot({ path: tmpFile("system-usage-health-1440.png") });

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  await page.screenshot({ path: tmpFile("system-usage-health-1280.png") });
} finally {
  await browser.close();
}

const api = out.api ?? {};
const gw = api.gateway ?? {};
const queue = gw.queue ?? {};
const write = gw.write ?? null;
const db = api.usage_db ?? {};
const ch = out.channel ?? {};
const cap = out.capacity ?? {};
const mockCh = out.mockChannel ?? {};
const mockCap = out.mockCapacity ?? {};
const degradedCh = out.degradedChannel ?? {};
const degradedCap = out.degradedCapacity ?? {};

const checks = {
  cardsRendered:
    Object.keys(ch).length >= 5 && ["队列容量", "当前排队", "已丢弃", "缺失模型计数"].every((key) => key in ch) &&
    ["用量库大小", "最近重建", "写库模式", "写入次数"].every((key) => key in cap),
  apiGatewayOk: gw.ok === true && typeof queue.capacity === "number",
  queueMatchesApi:
    !gw.ok ||
    (ch["队列容量"]?.value === String(queue.capacity) &&
      ch["当前排队"]?.value === String(queue.queued) &&
      ch["已丢弃"]?.value === String(queue.dropped) &&
      ch["缺失模型计数"]?.value === String(queue.missing_model) &&
      ch["通道关闭丢弃"]?.value === String(queue.dropped_closed) &&
      ch["归属丢弃"]?.value === String(queue.attribution_discards)),
  dropWarnMatchesApi: !gw.ok || ch["已丢弃"]?.warn === (queue.dropped > 0),
  dbMatchesApi:
    db.configured === false
      ? cap["用量库大小"]?.value === "未配置"
      : cap["用量库大小"]?.value !== "未配置" && cap["统计时区（已生成）"]?.value === db.stored_label,
  sinkLabel:
    !gw.ok ||
    (gw.sink === "log"
      ? cap["写库模式"]?.value === "日志模式（不写库）" && cap["写入次数"]?.value === "—"
      : cap["写入次数"]?.value === (write ? String(write.count) : "—")),
  mockDroppedHighlighted: mockCh["已丢弃"]?.value === "2" && mockCh["已丢弃"]?.warn === true,
  mockMissingHighlighted: mockCh["缺失模型计数"]?.value === "1" && mockCh["缺失模型计数"]?.warn === true,
  mockCapacityValues:
    mockCh["队列容量"]?.value === "64" &&
    mockCh["当前排队"]?.value === "5" &&
    mockCap["写库模式"]?.value === "SQLite" &&
    mockCap["写入次数"]?.value === "5" &&
    mockCap["写入失败"]?.value === "1" &&
    mockCap["写入失败"]?.warn === true &&
    mockCap["最近写库耗时"]?.value === "3 ms" &&
    mockCap["最大写库耗时"]?.value === "12 ms" &&
    mockCap["用量库大小"]?.value === "2.0 KB",
  mockNotWarnWhenZero: mockCh["通道关闭丢弃"]?.warn === false && mockCh["归属丢弃"]?.warn === false,
  degradedShown:
    degradedCh["状态"]?.value === "网关不可达（ConnectError）" &&
    degradedCh["状态"]?.warn === true &&
    degradedCap["写库模式"]?.value === "—" &&
    degradedCap["写库模式"]?.warn === true &&
    degradedCap["用量库大小"]?.value === "2.0 KB",
  noOverflowAt1280: out.overflow && out.overflow.scrollW <= out.overflow.clientW && out.overflow.body <= 1280,
};
console.log(JSON.stringify({ channel: ch, capacity: cap, overflow: out.overflow, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
