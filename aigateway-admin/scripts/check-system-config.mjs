import { loginAdmin } from "./login-helper.mjs";
// M0.5：系统信息页的「运行配置项」卡——只显示是否已配置，永不显示值。
// 断言页面每一行与接口一致、状态只有两种；接口原文里不得出现本机网关的任何配置值。
import { chromium } from "./browser-runtime.mjs";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { tmpFile, validateBaseEnv } from "./regression-runtime.mjs";

const { adminBase: BASE } = validateBaseEnv();
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/system", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  await page.getByRole("heading", { name: "运行配置项", exact: true }).waitFor({ timeout: 15000 });
  await page.waitForTimeout(600);

  const card = page.locator("section.glass", { has: page.getByRole("heading", { name: "运行配置项", exact: true }) });
  out.rows = await card.evaluate((el) =>
    [...el.querySelectorAll("div.grid")].map((row) => ({
      name: row.querySelector("code")?.innerText.trim() ?? "",
      status: [...row.querySelectorAll(":scope > span")].pop()?.innerText.trim() ?? "",
      // 只认「必需」这个标记本身：有的说明文字里也写着「…时必需」，不能拿整行文字判断
      required: [...row.querySelectorAll("span")].some((span) => span.innerText.trim() === "必需"),
    })),
  );
  out.cardText = await card.innerText();
  // 截断发生在名字那个元素上（truncate 加在 code 上），要量它，不是量整行
  const clippedNames = () =>
    card.evaluate((el) =>
      [...el.querySelectorAll("div.grid")]
        .filter((row) => {
          const code = row.querySelector("code");
          return code && code.scrollWidth > code.clientWidth + 1;
        })
        .map((row) => row.querySelector("code")?.innerText.trim()),
    );
  out.clipped1440 = await clippedNames();
  out.apiRaw = await page.evaluate(() => fetch("/api/gateway/config").then((r) => r.text()));
  out.api = JSON.parse(out.apiRaw);
  await page.screenshot({ path: tmpFile("m05-config-1440.png") });
  await card.screenshot({ path: tmpFile("m05-config-card-1440.png") });

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  const drawer = page.locator('[role="dialog"]', { hasText: "Agent" });
  if (await drawer.count()) await drawer.getByRole("button", { name: "Close" }).first().click().catch(() => {});
  await page.waitForTimeout(600);
  out.drawerClosed = (await page.locator('[role="dialog"]', { hasText: "Agent" }).count()) === 0;
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  out.clipped1280 = await clippedNames();
  await page.screenshot({ path: tmpFile("m05-config-1280.png") });
  // 把列表滚到底：最长的名字都在后半段，顶部截图看不到它们
  await card.locator(".overflow-y-auto").evaluate((el) => {
    el.scrollTop = el.scrollHeight;
  });
  await page.waitForTimeout(300);
  await card.screenshot({ path: tmpFile("m05-config-card-bottom-1280.png") });
  out.longestName = apiLongest();
} finally {
  await browser.close();
}

// 本机网关实际生效的配置值：从启动用的环境文件里取，只用来确认它们没出现在接口原文里
const localValues = fs.existsSync(ENV_FILE)
  ? fs
      .readFileSync(ENV_FILE, "utf8")
      .split("\n")
      .map((line) => /^export ([A-Z_]+)=(.*)$/.exec(line.trim()))
      .filter((m) => m && m[1] !== "GATEWAY_KEYS_STORE" && m[1] !== "GATEWAY_USAGE_SINK")
      .map((m) => ({ name: m[1], value: m[2] }))
  : [];
out.leaked = localValues.filter(({ value }) => value && out.apiRaw.includes(value)).map(({ name }) => name);

function apiLongest() {
  const names = (out.api?.items ?? []).map((item) => item.name);
  return names.sort((a, b) => b.length - a.length)[0] ?? "";
}

const rows = out.rows ?? [];
const api = out.api ?? { items: [], credential_refs: [] };
const byName = Object.fromEntries(rows.map((row) => [row.name, row]));
const checks = {
  rowCountMatchesApi: rows.length === api.items.length && rows.length >= 20,
  namesInSameOrder: JSON.stringify(rows.map((row) => row.name)) === JSON.stringify(api.items.map((item) => item.name)),
  everyStatusMatchesApi: api.items.every((item) => byName[item.name]?.status === (item.configured ? "已配置" : "未配置")),
  onlyTwoStatuses: rows.every((row) => row.status === "已配置" || row.status === "未配置"),
  requiredTaggedExactly: api.items.every((item) => byName[item.name]?.required === item.required),
  secretsShownAsConfigured: ["GATEWAY_TOKEN", "DEEPSEEK_API_KEY", "GATEWAY_ADMIN_TOKEN"].every((name) => byName[name]?.status === "已配置"),
  noAssignmentOrPathInCard: !out.cardText?.includes("=") && !/\/tmp\/|\/Volumes\//.test(out.cardText ?? "x"),
  credentialRefsShown: /登记引用的凭证变量/.test(out.cardText ?? "") && /DEEPSEEK_API_KEY（已配置）/.test(out.cardText ?? ""),
  apiHasExactlyFiveFieldsPerItem: api.items.every((item) => Object.keys(item).sort().join() === "configured,description,name,required,secret"),
  apiCarriesNoLocalValue: out.leaked.length === 0,
  drawerClosedAt1280: out.drawerClosed === true,
  namesNotClipped: out.clipped1440?.length === 0 && out.clipped1280?.length === 0,
};
console.log(JSON.stringify({ rowCount: rows.length, sample: rows.slice(0, 4), leaked: out.leaked, overflow: out.overflow, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
