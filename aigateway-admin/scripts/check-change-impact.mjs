import { loginAdmin } from "./login-helper.mjs";
// M2.8 / M8.2 变更影响面：确认卡上列出受影响的模型组、组织、密钥数量；算不出来不给确认按钮。
// 组织与密钥来自近 30 天的用量（种子带前缀 seed-impact-），接口层逐种变更核对，页面层看确认卡与门禁。
import { chromium } from "./browser-runtime.mjs";
import { execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { allocatePort, onExit, tmpFile, validateBaseEnv } from "./regression-runtime.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const { adminBase: BASE, gatewayBase: GATEWAY_BASE } = validateBaseEnv();
const children = [];
const seed = (mode) => JSON.parse(execFileSync("/usr/bin/python3", [path.join(ROOT, "scripts", "seed-usage-impact.py"), mode], { env: { ...process.env, AGW_LOCAL_DIR: LOCAL } }).toString());
// 用量种子只改 seed-impact- 前缀的行；退出（含失败/中断）时清理，避免残留影响后续脚本。
onExit(() => {
  try {
    execFileSync("/usr/bin/python3", [path.join(ROOT, "scripts", "seed-usage-impact.py"), "cleanup"], { env: { ...process.env, AGW_LOCAL_DIR: LOCAL } });
  } catch {
    // 退出清理失败不掩盖原本错误
  }
});
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);

const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  out.seeded = seed("seed").seeded;
  const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page.goto(BASE + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  // 只预览、不应用：影响面是预览接口给的
  const plan = (ops) =>
    page.evaluate((ops) => fetch("/api/change/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ops, reason: "影响面校验" }) }).then((r) => r.json()).then((body) => body.impact), ops);
  const endpoint = (id, extra) => ({
    op: "endpoint.upsert", id, provider_id: "deepseek", model_name: "deepseek-v4-pro",
    native_format: "anthropic_messages", upstream_model: "deepseek-v4-pro",
    base_url: "https://api.deepseek.com", model_kind: "chat", priority: 45, enabled: true, ...extra,
  });

  // ── 接口层 ──
  // 1. 改一条接入点的优先级：1 个模型组、2 个组织、3 把密钥
  out.edit = await plan([endpoint("ds-form-1", { priority: 46 })]);
  // 2. 改模型名：旧组和新组都受影响（A 阶段判据 2：影响两个模型组、一个外部组织）
  out.rename = await plan([endpoint("ds-form-e2e", { model_name: "deepseek-flash", priority: 44 })]);
  // 3. 停用接入方：落到它名下每一个接入点上
  out.provider = await plan([{ op: "provider.disable", id: "deepseek" }]);
  // 4. 没人调过的模型：0 个组织、0 把密钥，但影响面是算出来了的。
  //    用一个全新的模型名（只预览、不落库），不依赖库里现有模型有没有人调过。
  out.quiet = await plan([{
    op: "endpoint.upsert", id: "impact-quiet-1", provider_id: "deepseek", model_name: "impact-quiet-model",
    native_format: "anthropic_messages", upstream_model: "impact-quiet-model", base_url: "https://api.deepseek.com",
    model_kind: "chat", priority: 1, enabled: true,
  }]);
  // 4b. 编辑已有接入方（改个名）：落到它名下每一个接入点上，模型组要去登记库补全
  out.providerEdit = await plan([{ op: "provider.upsert", id: "deepseek", name: "DeepSeek 主（改名）", credential_ref: "DEEPSEEK_API_KEY", enabled: true }]);
  // 5. 新建接入方：不涉及任何模型
  out.fresh = await plan([{ op: "provider.upsert", id: "impact-new-provider", name: "新接入方", credential_ref: "IMPACT_NEW_KEY", enabled: true }]);

  // ── 页面层：确认卡的三行 + 按钮可点 ──
  await page.getByRole("button", { name: "新增接入点" }).click();
  await page.waitForTimeout(400);
  await page.getByLabel("接入点编号").fill("impact-ui-1");
  await page.getByLabel("客户端模型名").fill("deepseek-v4-pro");
  await page.getByLabel("上游模型名").fill("deepseek-v4-pro");
  await page.getByRole("button", { name: "预览变更" }).click();
  await page.getByText("影响客户端模型", { exact: false }).first().waitFor({ timeout: 15000 });
  await page.waitForTimeout(300);
  const dialog = page.locator('[role="dialog"]');
  out.card = await dialog.innerText();
  out.cardButtonEnabled = await dialog.getByRole("button", { name: "确认并应用" }).isEnabled();
  await page.screenshot({ path: tmpFile("m28-impact-1440.png") });
  // 改了原因：影响面这一块还在，按钮仍可点（真正重新预览发生在点确认时）
  await dialog.getByLabel("变更原因（进审计，谁看记录时都靠它）").fill("影响面校验：改了原因");
  await page.waitForTimeout(300);
  out.cardAfterReasonEdit = {
    impactStillShown: (await dialog.innerText()).includes("影响客户端模型"),
    buttonEnabled: await dialog.getByRole("button", { name: "确认并应用" }).isEnabled(),
  };
  await dialog.getByRole("button", { name: "取消" }).click();
  await page.waitForTimeout(400);

  // ── 页面层：用量库没接 → 算不出影响面 → 不给确认 ──
  const envFile = fs.readFileSync(path.join(LOCAL, "env.sh"), "utf8");
  const gatewayAdmin = (((/export GATEWAY_ADMIN_TOKEN=(.*)/.exec(envFile) || [])[1] || "").trim().replace(/^(['"])(.*)\1$/, "$2"));
  const BARE_PORT = await allocatePort();
  // 预览要调网关二进制；制造「算不出影响面」：去掉继承的用量库路径，模拟该变量未设
  const bareEnv = { ...process.env };
  delete bareEnv.GATEWAY_USAGE_SQLITE_PATH;
  const bare = spawn(path.join(ROOT, ".venv", "bin", "uvicorn"), ["server.main:app", "--port", String(BARE_PORT)], {
    cwd: ROOT,
    stdio: "ignore",
    env: {
      ...bareEnv,
      GATEWAY_BASE_URL: GATEWAY_BASE,
      GATEWAY_ADMIN_TOKEN: gatewayAdmin,
      GATEWAY_REGISTRY_SQLITE_PATH: path.join(LOCAL, "db", "gw-reg.db"),
      GATEWAY_BIN: path.resolve(ROOT, "..", "gateway", "target", "debug", "ai-gateway-passthrough"),
    },
  });
  children.push(bare);
  for (let i = 0; i < 40 && !(await fetch("http://localhost:" + BARE_PORT + "/api/health").then((r) => r.ok).catch(() => false)); i++) {
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  const page2 = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
  await page2.goto("http://localhost:" + BARE_PORT + "/upstreams", { waitUntil: "networkidle" });
  await loginAdmin(page2, { waitMs: 1200 });
  await page2.getByRole("button", { name: "新增接入点" }).click();
  await page2.waitForTimeout(400);
  await page2.getByLabel("接入点编号").fill("impact-ui-2");
  await page2.getByLabel("客户端模型名").fill("deepseek-v4-pro");
  await page2.getByLabel("上游模型名").fill("deepseek-v4-pro");
  await page2.getByRole("button", { name: "预览变更" }).click();
  await page2.getByText("影响面算不出来").first().waitFor({ timeout: 15000 });
  await page2.waitForTimeout(300);
  const dialog2 = page2.locator('[role="dialog"]');
  out.bareCard = await dialog2.innerText();
  out.bareButtonEnabled = await dialog2.getByRole("button", { name: "确认并应用" }).isEnabled();
  await page2.screenshot({ path: tmpFile("m28-impact-unavailable-1440.png") });
  out.bareApi = await page2.evaluate(() =>
    fetch("/api/change/plan", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ops: [{ op: "endpoint.disable", id: "ds-form-1" }] }) }).then((r) => r.json()).then((body) => body.impact),
  );
} finally {
  await browser.close();
  for (const child of children) child.kill("SIGTERM");
  out.cleaned = seed("cleanup").cleaned;
}

const orgsOf = (impact) => (impact?.organizations ?? []).map((o) => [o.org_id, o.org_kind, o.keys, o.calls]);
const checks = {
  seeded: out.seeded === 11,
  editPriorityHitsOneGroupTwoOrgsThreeKeys:
    same(out.edit?.model_groups, ["deepseek-v4-pro"]) &&
    same(orgsOf(out.edit), [["org-ext", "external", 2, 5], ["org-int", "internal", 1, 3]]) &&
    out.edit?.keys === 3 && out.edit?.calls === 8 && out.edit?.available === true && out.edit?.window_days === 30,
  renameHitsBothGroups: same(out.rename?.model_groups, ["deepseek-flash", "deepseek-v4-pro"]) && out.rename?.keys === 3,
  renameShowsOneExternalOrg: orgsOf(out.rename).filter((o) => o[1] === "external").length === 1 && orgsOf(out.rename).length === 2,
  providerDisableCoversAllItsModels: ["deepseek-flash", "deepseek-v4-pro", "e2e-dead", "e2e-model"].every((m) => out.provider?.model_groups.includes(m)),
  providerEditCoversAllItsModels: ["deepseek-flash", "deepseek-v4-pro", "e2e-dead", "e2e-model"].every((m) => out.providerEdit?.model_groups.includes(m)) && out.providerEdit?.available === true,
  reasonEditKeepsImpactAndButton: out.cardAfterReasonEdit?.impactStillShown === true && out.cardAfterReasonEdit?.buttonEnabled === true,
  quietModelIsKnownButEmpty: same(out.quiet?.model_groups, ["impact-quiet-model"]) && out.quiet?.available === true && out.quiet?.keys === 0 && orgsOf(out.quiet).length === 0,
  newProviderAffectsNoModel: same(out.fresh?.model_groups, []) && out.fresh?.available === true,
  oldRowOutsideWindow: !orgsOf(out.edit).some((o) => o[0] === "org-old"),
  cardListsGroupsOrgsKeys: /影响客户端模型\s*1/.test(out.card) && /组织\s*2/.test(out.card) && /密钥\s*3/.test(out.card) && /org-ext（外部，2 把密钥，5 次）/.test(out.card) && /org-int（内部，1 把密钥，3 次）/.test(out.card),
  cardAllowsConfirm: out.cardButtonEnabled === true,
  bareCardExplains: /影响面算不出来（管理面没有接用量库）/.test(out.bareCard ?? "") && /不能确认/.test(out.bareCard ?? ""),
  bareCardBlocksConfirm: out.bareButtonEnabled === false,
  bareApiReportsUnavailable: out.bareApi?.available === false && out.bareApi?.reason === "usage_db_not_configured",
  seedsCleaned: out.cleaned === true,
};
console.log(JSON.stringify({ ...out, checks }, null, 2));
const failed = Object.entries(checks).filter(([, v]) => v !== true).map(([k]) => k);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
