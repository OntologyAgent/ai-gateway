import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
// M1.4 / 7.4 熔断与失败页 + GET /api/gateway/circuits：
// 真接口、真网关：造一条指向死端口的线路，用临时密钥打几次请求把熔断器打开，
// 验证 /api/gateway/circuits 的字段与只读、/health 页面的熔断表与最近失败区块。
// 夹具（组织/主体/密钥/接入点）经真实变更文档创建，收尾从库里物理删除并重载。
import { chromium } from "playwright";
import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { postConfirmInPage } from "./confirm-helper.mjs";
import { freePort, gatewayBase, tempDir } from "./test-resources.mjs";
const TMP_ARTIFACTS = tempDir("agw-health");

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const REGISTRY = path.join(LOCAL, "db", "gw-reg.db");
const KEYS_DB = path.join(LOCAL, "db", "gw-keys.db");
const USAGE_DB = path.join(LOCAL, "db", "gw-usage.db");
const envText = fs.existsSync(ENV_FILE) ? fs.readFileSync(ENV_FILE, "utf8") : "";
const pick = (name) =>
  (new RegExp("^export " + name + "=(.*)$", "m").exec(envText)?.[1] ?? "").trim().replace(/^['"]|['"]$/g, "");
const GW_ADDR = pick("GATEWAY_LISTEN_ADDR") || new URL(gatewayBase()).host;
const GW = "http://" + GW_ADDR;
const BASE = process.env.AGW_ADMIN_BASE ?? "http://localhost:8788";
const TAG = crypto.randomBytes(3).toString("hex");
const ORG = "check-health-org-" + TAG;
const SUBJ = "check-health-subj-" + TAG;
const ENDPOINT = "check-health-ep-" + TAG;
const MODEL = "check-health-model-" + TAG;
const DEAD_PORT = await freePort();
const runSql = (db, sql) => execFileSync("sqlite3", [db, sql]).toString();

const browser = await chromium.launch({ channel: "chrome" });
const out = { ok: false, checks: {} };
let page;
try {
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  page = await ctx.newPage();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const planApply = (ops, reason) =>
    page.evaluate(async ({ ops, reason, password }) => {
      const post = (url, body, headers = {}) =>
        fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) }).then(async (r) => ({
          status: r.status,
          body: await r.json().catch(() => ({})),
        }));
      const plan = await post("/api/change/plan", { ops, reason });
      if (!plan.body.change_token) return { ok: false, status: plan.status, plan: plan.body };
      let proof = "";
      if (plan.body.reauth?.required) {
        const reauthed = await post("/api/auth/reauth", { password, change_token: plan.body.change_token });
        if (reauthed.status !== 200) return { ok: false, status: reauthed.status, applied: reauthed.body };
        proof = reauthed.body.reauth_token;
      }
      const applied = await post("/api/change/apply", { change_token: plan.body.change_token }, proof ? { "X-Reauth-Token": proof } : {});
      return { ok: applied.body.exit_code === 0, applied: applied.body };
    }, { ops, reason, password: TEST_PASSWORD });

  const providers = await page.evaluate(() => fetch("/api/providers").then((r) => r.json())).then((b) => b.providers ?? []);
  const provider = (providers.find((p) => p.enabled) ?? providers[0])?.id;
  if (!provider) throw new Error("没有可用的接入方来挂临时接入点");
  const org = await planApply(
    [{ op: "org.upsert", id: ORG, tenant_id: "t1", kind: "external", enabled: true, name: "熔断回归组织" }],
    "熔断回归：临时组织",
  );
  const subjUser = await planApply(
    [{ op: "user.upsert", id: SUBJ, tenant_id: "t1", kind: "internal", display_name: "熔断回归用户", enabled: true, status: "active" }],
    "熔断回归：临时用户",
  );
  const subjMember = await planApply(
    [{ op: "org.member.upsert", user_id: SUBJ, organization_id: ORG, user_role: "org_member", enabled: true }],
    "熔断回归：临时组织成员",
  );
  const subj = { ok: subjUser.ok && subjMember.ok };
  const endpoint = await planApply(
    [{
      op: "endpoint.upsert", id: ENDPOINT, provider_id: provider, model_name: MODEL,
      native_format: "anthropic_messages", upstream_model: MODEL,
      base_url: "http://127.0.0.1:" + DEAD_PORT, model_kind: "chat", priority: 1, enabled: true,
    }],
    "熔断回归：指向死端口的临时接入点",
  );
  const issued = await planApply([{ op: "key.create", user_id: SUBJ, organization_id: ORG, note: "熔断回归" }], "熔断回归：临时密钥");
  const secret = issued.applied?.secret;
  if (!secret) throw new Error("临时密钥没签出来：" + JSON.stringify(issued).slice(0, 300));
  if (!(org.ok && subj.ok && endpoint.ok && issued.ok)) throw new Error("夹具创建失败：" + JSON.stringify({ org, subj, endpoint, issued }).slice(0, 400));

  // 打几次让熔断器打开（默认阈值 5；死端口连接被拒很快）
  const statuses = [];
  for (let i = 0; i < 8; i++) {
    const res = await fetch(GW + "/v1/messages", {
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer " + secret },
      body: JSON.stringify({ model: MODEL, max_tokens: 1, messages: [{ role: "user", content: "hi" }] }),
    });
    await res.text();
    statuses.push(res.status);
    if (res.status === 503) break;
  }
  const api = await page.evaluate(() => fetch("/api/gateway/circuits").then(async (r) => ({ status: r.status, body: await r.json() })));
  const item = api.body?.circuits?.find?.((c) => c.key === ENDPOINT);
  const apiAgain = await page.evaluate(() => fetch("/api/gateway/circuits").then((r) => r.json()));
  const itemAgain = apiAgain?.circuits?.find?.((c) => c.key === ENDPOINT);
  out.statuses = statuses;
  out.checks.circuitApi = api.status === 200 && !!item;
  out.checks.openWithTimes =
    item?.state === "open" &&
    typeof item?.opened_at === "string" &&
    typeof item?.open_until === "string" &&
    typeof item?.cooldown_remaining_ms === "number" &&
    typeof item?.last_failure_at === "string" &&
    item?.loaded === true &&
    item?.model_name === MODEL;
  out.checks.readOnly =
    itemAgain?.state === item?.state &&
    itemAgain?.opened_at === item?.opened_at &&
    itemAgain?.consecutive_failures === item?.consecutive_failures;
  out.checks.configPresent = typeof api.body?.config?.failure_threshold === "number" && typeof api.body?.config?.open_cooldown_ms === "number";

  // 没登录的直连必须 401：用无 cookie 的新 context 调接口
  const anon = await browser.newContext();
  const anonRes = await anon.request.get(BASE + "/api/gateway/circuits");
  out.checks.requiresSession = anonRes.status() === 401;
  await anon.close();

  await page.goto(BASE + "/health", { waitUntil: "networkidle" });
  await page.locator("tr", { hasText: ENDPOINT }).first().waitFor({ timeout: 20000 });
  const text = await page.evaluate(() => document.body.innerText);
  out.checks.pageShowsCircuit = text.includes("熔断与失败") && text.includes(ENDPOINT) && text.includes("熔断") && text.includes("剩余冷却");
  out.checks.pageHasFailuresSection = text.includes("近 24 小时失败请求");
  out.checks.pageHasRollingSummary = text.includes("近 24 小时 5xx");
  out.checks.pageHasNoTodoBadge = !text.includes("这一页还没做");
  out.checks.pageNoOverflow = await page.evaluate(() => {
    const main = document.querySelector("main");
    return !!main && main.scrollWidth <= main.clientWidth + 1;
  });
  await page.screenshot({ path: path.join(TMP_ARTIFACTS, "health-1440.png") });

  // 收尾：删除夹具并重载
  runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "';");
  runSql(KEYS_DB, "DELETE FROM virtual_keys WHERE user_id='" + SUBJ + "'; DELETE FROM organization_memberships WHERE user_id='" + SUBJ + "'; DELETE FROM users WHERE id='" + SUBJ + "'; DELETE FROM organizations WHERE id='" + ORG + "';");
  // 这次失败请求落下的用量事件也清掉：它们带独特模型名，删掉不会误伤别的行
  runSql(USAGE_DB, "DELETE FROM usage_events WHERE model='" + MODEL + "'; DELETE FROM usage_daily WHERE model='" + MODEL + "';");
  await postConfirmInPage(page, "reload", "gateway", {}, "/api/gateway/reload");
  out.checks.cleaned = true;
  out.ok = Object.values(out.checks).every(Boolean);
} catch (err) {
  out.error = String(err?.stack ?? err).slice(0, 1200);
  try {
    runSql(REGISTRY, "DELETE FROM endpoints WHERE id='" + ENDPOINT + "';");
    runSql(KEYS_DB, "DELETE FROM virtual_keys WHERE user_id='" + SUBJ + "'; DELETE FROM organization_memberships WHERE user_id='" + SUBJ + "'; DELETE FROM users WHERE id='" + SUBJ + "'; DELETE FROM organizations WHERE id='" + ORG + "';");
    runSql(USAGE_DB, "DELETE FROM usage_events WHERE model='" + MODEL + "'; DELETE FROM usage_daily WHERE model='" + MODEL + "';");
  } catch {}
} finally {
  await browser.close();
}
console.log(JSON.stringify(out, null, 2));
process.exit(out.ok ? 0 : 1);
