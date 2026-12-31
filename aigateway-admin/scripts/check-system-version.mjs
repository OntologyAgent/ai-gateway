import { loginAdmin } from "./login-helper.mjs";
// M0.1：系统信息页的网关卡——版本、构建提交、启动时间、已运行。
// 断言界面上的提交号与网关仓库当前状态逐字一致；网关不可达时如实显示原因。
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { allocatePort, tmpFile, validateBaseEnv } from "./regression-runtime.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const GW = path.resolve(ROOT, "..", "gateway");
const { adminBase: BASE } = validateBaseEnv();
const DEAD_API_PORT = await allocatePort();
const DEAD_BASE = "http://localhost:" + DEAD_API_PORT;

// 界面应当显示的提交号：与 build.rs 同一套规则
const sha = execFileSync("git", ["-C", GW, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
const dirty =
  execFileSync("git", ["-C", GW, "status", "--porcelain", "-uno", "--", "Cargo.toml", "Cargo.lock", "build.rs", "src"], {
    encoding: "utf8",
  }).trim().length > 0;
const expected = sha + (dirty ? "-dirty" : "");

/** 「4 小时 42 分 7 秒」这样的文本换成秒数，用来和接口的 uptime_seconds 比对。 */
function parseUptime(text) {
  const s = text ?? "";
  const hours = Number((/(\d+)\s*小时/.exec(s) || [])[1] ?? 0);
  const minutes = Number((/(\d+)\s*分/.exec(s) || [])[1] ?? 0);
  const seconds = Number((/(\d+)\s*秒/.exec(s) || [])[1] ?? 0);
  return hours * 3600 + minutes * 60 + seconds;
}

async function readCard(page) {
  const card = page.locator("section", { has: page.getByRole("heading", { name: "网关", exact: true }) });
  return card.evaluate((el) => {
    const rows = {};
    for (const row of el.querySelectorAll(".border-b")) {
      const spans = row.querySelectorAll(":scope > div > span");
      if (spans.length >= 2) rows[spans[0].innerText.trim()] = spans[1].innerText.trim();
    }
    return rows;
  });
}

async function login(page, base) {
  await page.goto(base + "/system", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitForUrl: "**/system" });
  await page.getByText("构建提交").waitFor({ timeout: 15000 });
}

const browser = await chromium.launch({ channel: "chrome" });
const out = { expected };
try {
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await login(page, BASE);
  const first = await readCard(page);
  out.first = first;
  await page.waitForTimeout(3200);
  await page
    .locator("section", { has: page.getByRole("heading", { name: "网关", exact: true }) })
    .getByRole("button", { name: "刷新" })
    .click();
  await page.waitForTimeout(600);
  const second = await readCard(page);
  out.second = second;
  // 「已运行」的粒度跟着时长变：一分钟内显示秒，之后只到分、再往后只到小时。
  // 所以除了「两次数值不同」，还要拿网关自己报的秒数核对一次，长跑环境也验得动。
  out.uptimeApi = await page.evaluate(() => fetch("/api/gateway/version").then((r) => r.json()));
  out.hint = await page
    .locator("section", { has: page.getByRole("heading", { name: "网关", exact: true }) })
    .innerText()
    .then((t) => t.split("\n").filter((l) => l.startsWith("UTC "))[0] ?? null);
  await page.screenshot({ path: tmpFile("m01-system-1440.png") });

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.waitForTimeout(500);
  out.overflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
  });
  await page.screenshot({ path: tmpFile("m01-system-1280.png") });

  // 网关不可达：另起一个指向死端口的管理面，页面应当显示原因而不是崩
  const dead = spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(DEAD_API_PORT)], {
    cwd: ROOT,
    stdio: "ignore",
    env: {
      ...process.env,
      GATEWAY_BASE_URL: "http://127.0.0.1:9",
      GATEWAY_ADMIN_TOKEN: "placeholder-for-unreachable-check",
    },
  });
  try {
    let up = false;
    for (let i = 0; i < 30 && !up; i++) {
      await new Promise((r) => setTimeout(r, 400));
      up = await fetch(DEAD_BASE + "/api/health").then((r) => r.ok).catch(() => false);
    }
    const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
    await page2.goto(DEAD_BASE + "/system", { waitUntil: "networkidle" });
    await loginAdmin(page2, { waitMs: 1200 });
    // 不可达时卡片只有「状态」一行，没有「构建提交」——等标题出现再给请求一点时间
    await page2.getByRole("heading", { name: "网关", exact: true }).waitFor({ timeout: 15000 });
    await page2.getByText(/网关不可达|HTTP \d+/).first().waitFor({ timeout: 15000 });
    out.unreachable = await page2
      .locator("section", { has: page2.getByRole("heading", { name: "网关", exact: true }) })
      .innerText();
    await page2.screenshot({ path: tmpFile("m01-system-unreachable.png") });
  } finally {
    dead.kill("SIGTERM");
  }
} finally {
  await browser.close();
}

const cargoVersion = execFileSync("grep", ["-m1", "^version", path.join(GW, "Cargo.toml")], { encoding: "utf8" }).split('"')[1];
const checks = {
  commitMatches: out.first["构建提交"] === expected,
  versionMatchesCargo: out.first["版本"] === cargoVersion,
  startedShown: !!out.first["启动时间"] && out.first["启动时间"] !== "—",
  utcHintShown: /^UTC /.test(out.hint ?? ""),
  // 只有显示到秒时才要求两次读到的字符串不同；分/小时粒度下几秒内本来就不会变
  uptimeTicks: /秒/.test(out.first["已运行"] ?? "") ? out.first["已运行"] !== out.second["已运行"] : true,
  uptimeMatchesApi: Math.abs(parseUptime(out.first["已运行"]) - Number(out.uptimeApi?.uptime_seconds ?? -1)) <= 90,
  unreachableHonest: /网关不可达/.test(out.unreachable ?? ""),
  noOverflow: out.overflow.scrollW === out.overflow.clientW && out.overflow.body <= 1280,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (!checks.commitMatches) {
  console.error(
    `界面显示的提交号是 ${out.first["构建提交"]}，源码当前是 ${expected}。` +
      "多半是网关二进制不是从当前源码构建的（刚提交过、还没重新构建并重启网关）：" +
      "先在网关仓库 cargo build --locked 并重启网关，再跑本脚本。",
  );
}
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
