import { loginAdmin } from "./login-helper.mjs";
import { chromium } from "playwright";
import fs from "node:fs";
import { execFileSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { tempDir } from "./test-resources.mjs";
const TMP_ARTIFACTS = tempDir("agw-milestone-a");

const BASE = process.env.AGW_ADMIN_BASE ?? "http://localhost:8788";
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const DB = path.join(LOCAL, "db", "gw-reg.db");
const EP = "ds-form-e2e";
const PV = "ds2-test";
const PV_MISSING = "pv-missing";
const EP_MISSING = "ds-missing-1";

// 夹具复位：直接删测试行只是为了每次跑都从「新增」开始，产品路径不提供物理删除
execFileSync("sqlite3", [DB, "DELETE FROM endpoints WHERE id IN ('" + EP + "','" + EP_MISSING + "');"]);
execFileSync("sqlite3", [DB, "DELETE FROM providers WHERE id IN ('" + PV + "','" + PV_MISSING + "');"]);

/** 收尾：夹具物理删除，页面上不留「已停用」的空卡片。
 *  ds-missing-1 是种子夹具（check-endpoint-probe 要用「停用的接入点测不了」那条），删完要放回 deepseek 名下。
 *  挂在 process 的 exit 上，脚本中途抛错也会清，不会把脏数据留给下一支。 */
const cleanupFixtures = () => {
  try {
    execFileSync("sqlite3", [
      DB,
      "DELETE FROM endpoints WHERE provider_id IN ('" + PV + "','" + PV_MISSING + "');" +
        "DELETE FROM providers WHERE id IN ('" + PV + "','" + PV_MISSING + "');" +
        "INSERT OR REPLACE INTO endpoints (id,provider_id,model_name,native_format,upstream_model,base_url,model_kind,priority,enabled,context_window,max_output_tokens)" +
        " VALUES ('" + EP_MISSING + "','deepseek','deepseek-v4-pro','anthropic_messages','deepseek-v4-pro','https://api.deepseek.com','chat',1,0,NULL,NULL);",
    ]);
  } catch {
    // 收尾失败不掩盖原本的错误，下一支脚本开跑时还会再复位一次
  }
};
process.on("exit", cleanupFixtures);

const browser = await chromium.launch({ channel: "chrome" });
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
const out = {};

const dialogText = () => page.evaluate(() => document.querySelector('[role="dialog"]')?.innerText.replace(/\n+/g, " | ") ?? null);
const mainText = () => page.evaluate(() => document.querySelector("main")?.innerText.replace(/\n+/g, " | ") ?? null);
// 设计 4.5 起接入方不在这页：建 / 改名 / 停用走变更接口（接入方页自己的回归是 check-providers）
const applyOps = (ops, reason) =>
  page.evaluate(
    async ({ ops, reason }) => {
      const post = (url, body) =>
        fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(async (r) => ({
          status: r.status,
          body: await r.json().catch(() => ({})),
        }));
      const plan = await post("/api/change/plan", { ops, reason });
      if (!plan.body.change_token) return { ok: false, errors: plan.body.report?.errors ?? plan.body.detail };
      const applied = await post("/api/change/apply", { change_token: plan.body.change_token });
      return { ok: applied.body.exit_code === 0, errors: applied.body.report?.errors, reload: applied.body.reload };
    },
    { ops, reason }
  );
// 模型组默认折叠：点行的操作之前先全部展开
const expandAll = async () => {
  const expand = page.getByRole("button", { name: "全部展开" });
  for (let i = 0; i < 24; i++) {
    if ((await expand.count()) > 0) break;
    await page.waitForTimeout(250);
  }
  if ((await expand.count()) > 0) {
    await expand.first().click();
    await page.waitForTimeout(400);
  }
};

async function login() {
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1500 });
}

async function confirmApply(shot) {
  await page.getByText("确认并应用").waitFor({ timeout: 20000 });
  await page.waitForTimeout(300);
  if (shot) await page.screenshot({ path: shot });
  await page.getByRole("button", { name: "确认并应用" }).click();
  await page.getByText(/^已落库 · 变更号/).waitFor({ timeout: 25000 });
  await page.waitForTimeout(500);
  const text = await dialogText();
  await page.getByRole("button", { name: "完成" }).click();
  await page.waitForTimeout(1000);
  return text;
}

await login();
await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(800);

// ── 1. 新增接入点 ──
await page.getByRole("button", { name: "新增接入点" }).click();
await page.waitForTimeout(500);
await page.getByLabel("接入点编号").fill(EP);
await page.getByLabel("客户端模型名").fill("deepseek-v4-pro");
await page.getByLabel("上游模型名").fill("deepseek-v4-pro");
await page.getByLabel("优先级").fill("44");
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-form.png") });
await page.getByRole("button", { name: "预览变更" }).click();
await page.getByText("确认并应用").waitFor({ timeout: 15000 });
await page.waitForTimeout(300);
out.preview = (await dialogText())?.slice(0, 260);
await page.getByLabel("变更原因").fill("表单新增接入点");
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-preview.png") });
out.create = (await confirmApply())?.slice(0, 200);
// WP5D-1 起：新增接入点命中官方计价模板时会自动打开官方计价草案 Sheet；本脚本不验证草案，打开时先关掉再继续
const draftSheet = page.locator("[data-testid=official-pricing-draft-sheet]");
const draftOpened = await draftSheet.waitFor({ state: "visible", timeout: 2500 }).then(() => true).catch(() => false);
if (draftOpened) {
  await draftSheet.locator("xpath=ancestor::div[@data-slot='sheet-content']").locator("button").filter({ hasText: /^取消$/ }).click();
  await page.waitForTimeout(400);
}

// ── 2. 停用 ──
await expandAll();
await page.locator("tr", { hasText: EP }).getByRole("button", { name: "停用" }).click();
out.disable = (await confirmApply())?.slice(0, 160);

// ── 3. 重新启用 ──
await page.locator("tr", { hasText: EP }).getByRole("button", { name: "启用" }).click();
await page.getByText("确认并应用").waitFor({ timeout: 15000 });
await page.waitForTimeout(250);
out.enableDiff = (await dialogText())?.slice(0, 200);
out.enable = (await confirmApply())?.slice(0, 160);
out.rowAfterEnable = await page.locator("tr", { hasText: EP }).innerText();

// ── 4. 新增接入方（走变更接口；这一页只管接入点）──
out.providerCreated = JSON.stringify(
  await applyOps([{ op: "provider.upsert", id: PV, name: "DeepSeek 备用", credential_ref: "DEEPSEEK_API_KEY", enabled: true }], "新增备用接入方")
).slice(0, 160);

// ── 5. 编辑接入方（改名）──
out.providerEditUpdate = JSON.stringify(
  await applyOps([{ op: "provider.upsert", id: PV, name: "DeepSeek 备用B", credential_ref: "DEEPSEEK_API_KEY", enabled: true }], "接入方改名")
).slice(0, 160);
out.providerRow = (await page.evaluate(() => fetch("/api/providers").then((r) => r.json()))).providers?.find((p) => p.id === PV);

// ── 6. 接入方停用 ──
out.providerDisabled = JSON.stringify(await applyOps([{ op: "provider.disable", id: PV }], "停用备用接入方")).slice(0, 160);

// ── 7. 校验失败路径 ──
await page.getByRole("button", { name: "新增接入点" }).click();
await page.waitForTimeout(400);
await page.getByLabel("接入点编号").fill("ds-bad-url");
await page.getByLabel("客户端模型名").fill("m");
await page.getByLabel("上游模型名").fill("m");
await page.getByLabel("基础地址").fill("http://api.example.com");
await page.getByRole("button", { name: "预览变更" }).click();
await page.waitForTimeout(1500);
out.rejected = (await dialogText())?.slice(0, 320);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-rejected.png") });
await page.getByRole("button", { name: "取消" }).first().click();
await page.waitForTimeout(400);

// ── 8. 真实故障：凭证变量不存在 → 落库成功、重载成功，但该线路被跳过并记诊断 ──
out.missingProvider = JSON.stringify(
  await applyOps(
    [{ op: "provider.upsert", id: PV_MISSING, name: "缺密钥的接入方", credential_ref: "MISSING_KEY_FOR_TEST", enabled: true }],
    "建一个缺密钥的接入方"
  )
).slice(0, 200);

// 接入方是走接口建的，页面的 provider 列表要重新拉一次，下拉里才有它
await page.reload({ waitUntil: "networkidle" });
await page.waitForTimeout(900);
await page.getByRole("button", { name: "新增接入点" }).click();
await page.waitForTimeout(400);
await page.getByLabel("接入点编号").fill(EP_MISSING);
await page.getByLabel("客户端模型名").fill("deepseek-v4-pro");
await page.getByLabel("上游模型名").fill("deepseek-v4-pro");
// 选第二个接入方
await page.locator('[role="dialog"]').getByRole("combobox").first().click();
await page.getByRole("option", { name: "缺密钥的接入方" }).click();
await page.getByRole("button", { name: "预览变更" }).click();
await page.getByText("确认并应用").waitFor({ timeout: 15000 });
await page.waitForTimeout(250);
await page.getByLabel("变更原因").fill("故障演示：凭证缺失");
await page.getByRole("button", { name: "确认并应用" }).click();
// M1.1 之后：凭证缺失不再让重载失败——网关跳过这条线路、在快照里记一条诊断，网关照常起。
// 老断言等的是「已落库、未重载」（那时缺环境变量会让重载 exit 2），现在改成等落库成功 + 诊断里点名。
await page.getByText(/已落库/).waitFor({ timeout: 25000 });
await page.waitForTimeout(600);
out.missingKeyApply = (await dialogText())?.slice(0, 320);
const snapshot = await page.evaluate(() => fetch("/api/gateway/status").then((r) => r.json()));
out.missingKeyDiagnostics = (snapshot.diagnostics ?? []).filter((line) => line.includes("MISSING_KEY_FOR_TEST")).slice(0, 2);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-missing-key.png") });
// 重载成功时确认卡的最后一步是「完成」；只有重载失败才会出现「关闭 / 重试重载」
await page.getByRole("button", { name: "完成" }).first().click();
await page.waitForTimeout(600);

// ── 9. 停掉那个接入点，重载恢复 ──
await expandAll();
await page.locator("tr", { hasText: EP_MISSING }).getByRole("button", { name: "停用" }).click();
await page.getByText("确认并应用").waitFor({ timeout: 15000 });
await page.waitForTimeout(250);
out.recovered = (await confirmApply())?.slice(0, 200);

// ── 10. 清理：停用缺密钥的接入方（走变更接口）──
out.cleanup = JSON.stringify(await applyOps([{ op: "provider.disable", id: PV_MISSING }], "停用缺密钥的接入方")).slice(0, 160);

// ── 11. 变更记录 / 待重载 / 系统信息 ──
await page.goto(BASE + "/changes", { waitUntil: "networkidle" });
await page.waitForTimeout(900);
out.changes = (await mainText())?.slice(0, 700);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-changes.png") });

await page.goto(BASE + "/pending", { waitUntil: "networkidle" });
await page.waitForTimeout(900);
out.pending = (await mainText())?.slice(0, 260);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-pending.png") });

await page.goto(BASE + "/system", { waitUntil: "networkidle" });
await page.waitForTimeout(600);
out.system = (await mainText())?.slice(0, 200);
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-system.png") });

// ── 12. 1280 宽度 ──
await page.setViewportSize({ width: 1280, height: 900 });
await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(900);
out.overflow = await page.evaluate(() => {
  const main = document.querySelector("main");
  return { scrollW: main?.scrollWidth, clientW: main?.clientWidth, body: document.body.scrollWidth };
});
await page.screenshot({ path: path.join(TMP_ARTIFACTS, "a-1280.png") });

// ── 13. 收尾：物理删除夹具并重载，库里只剩种子数据 ──
cleanupFixtures();
await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
await page.waitForTimeout(900);
// 接入方不在这页了（设计 4.5），收尾直接问接口：库里应当只剩种子那一家
out.providersAfterCleanup = (await page.evaluate(() => fetch("/api/providers").then((r) => r.json()))).providers?.map((p) => p.id) ?? [];
out.cleanupDone = true;

console.log(JSON.stringify(out, null, 2));
await browser.close();
