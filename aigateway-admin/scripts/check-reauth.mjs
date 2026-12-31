// M9.4 敏感操作二次确认：计划标记敏感操作；apply 必须有一次性再认证凭证（绑定账号/会话/计划）；
// 密码错误不落库不进日志；换密钥/签发/吊销等敏感操作在确认框里要输当前密码二次验证。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-reauth.mjs

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { validateBaseEnv } from "./regression-runtime.mjs";
import { nowAnchor, utcSeconds, DAY_MS } from "./test-resources.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.resolve(ROOT, ".local");
const KEYS_DB = path.join(LOCAL, "db", "gw-keys.db");
const ADMIN_DB = process.env.ADMIN_DB ?? path.join(LOCAL, "db", "gw-admin.db");
const ADMIN_LOG = path.join(LOCAL, "run", "admin.log");
const { adminBase: BASE } = validateBaseEnv();
const TAG = crypto.randomBytes(3).toString("hex");
const ORG = "reauth-org-" + TAG;
const SUBJ = "reauth-subj-" + TAG;
const runSql = (db, sql) => execFileSync("sqlite3", [db, sql]).toString();
const sizeOf = (file) => (fs.existsSync(file) ? fs.statSync(file).size : 0);
const since = (file, start) => (fs.existsSync(file) ? fs.readFileSync(file).subarray(start).toString("utf8") : "");
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
// 相对当前时刻生成价格/规则发布的未来生效时间，不硬编码绝对日期。
const FUTURE_AT = utcSeconds(nowAnchor() + 30 * DAY_MS);
const cleanFixtures = () => {
  runSql(KEYS_DB, "DELETE FROM virtual_keys WHERE user_id='" + SUBJ + "'; DELETE FROM organization_memberships WHERE user_id='" + SUBJ + "'; DELETE FROM users WHERE id='" + SUBJ + "'; DELETE FROM organizations WHERE id='" + ORG + "';");
  try {
    if (fs.existsSync(ADMIN_DB)) {
      runSql(ADMIN_DB, "DELETE FROM model_prices WHERE id LIKE 'reauth-price-%'; DELETE FROM price_rules WHERE id LIKE 'reauth-rule-%'; DELETE FROM pricing_changes WHERE ops_json LIKE '%reauth-price-%' OR ops_json LIKE '%reauth-rule-%';");
    }
  } catch {}
};

const out = {};
const tokens = [];
const browser = await chromium.launch({ channel: "chrome" });
const logStart = sizeOf(ADMIN_LOG);
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage();
try {
  cleanFixtures();
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });

  const post = (url, body, headers = {}) =>
    page.evaluate(
      async ({ url, body, headers }) => {
        const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: JSON.stringify(body) });
        return { status: res.status, body: await res.json().catch(() => ({})) };
      },
      { url, body, headers }
    );
  const getJson = (url) => page.evaluate((u) => fetch(u).then((r) => r.json()), url);
  const plan = (ops, reason) => post("/api/change/plan", { ops, reason });
  const reauth = (password, changeToken) => post("/api/auth/reauth", { password, change_token: changeToken });
  const apply = (changeToken, proof = "") => post("/api/change/apply", { change_token: changeToken }, proof ? { "X-Reauth-Token": proof } : {});
  const getKey = async (id) => (await getJson("/api/keys")).keys?.find((k) => k.id === id);

  // 准备夹具：组织与主体（非敏感操作，不需要二次验证）
  const orgPlan = await plan([{ op: "org.upsert", id: ORG, tenant_id: "t1", kind: "external", enabled: true, name: "二次确认回归组织" }], "二次确认回归：组织");
  // 非敏感计划不能换再认证凭证（还没应用，计划令牌仍有效）
  const notNeeded = await reauth(TEST_PASSWORD, orgPlan.body.change_token);
  const orgApply = await apply(orgPlan.body.change_token);
  const subjPlan = await plan([
    { op: "user.upsert", id: SUBJ, tenant_id: "t1", kind: "internal", display_name: "二次确认回归用户", enabled: true, status: "active" },
  ], "二次确认回归：用户");
  const subjApply = await apply(subjPlan.body.change_token);
  const memberPlan = await plan([
    { op: "org.member.upsert", user_id: SUBJ, organization_id: ORG, user_role: "org_member", enabled: true },
  ], "二次确认回归：组织成员");
  const memberApply = await apply(memberPlan.body.change_token);
  out.nonSensitive = {
    orgExit: orgApply.body.exit_code,
    subjExit: subjApply.body.exit_code,
    memberExit: memberApply.body.exit_code,
    reauthRequired: orgPlan.body.reauth?.required,
    ops: orgPlan.body.reauth?.ops ?? [],
    reauthOnPlainPlan: { status: notNeeded.status, error: notNeeded.body.error },
  };

  // 敏感计划：key.create
  const planA = await plan([{ op: "key.create", user_id: SUBJ, organization_id: ORG, note: "二次确认 A" }], "二次确认回归：签发 A");
  const planB = await plan([{ op: "key.create", user_id: SUBJ, organization_id: ORG, note: "二次确认 B" }], "二次确认回归：签发 B");
  out.planFlag = {
    required: planA.body.reauth?.required,
    ops: planA.body.reauth?.ops ?? [],
    token: typeof planA.body.change_token === "string" && planA.body.change_token.length > 0,
  };
  // 没有凭证：403 reauth_required，计划本身不消耗
  const noProof = await apply(planA.body.change_token);
  out.noProof = { status: noProof.status, error: noProof.body.error, ops: noProof.body.ops ?? [] };

  // 密码错误：401 invalid_credentials，审计记 reauth_failed
  const wrong = await reauth(TEST_PASSWORD + "-wrong-password", planA.body.change_token);
  out.wrongPassword = { status: wrong.status, error: wrong.body.error };

  // 正确密码换凭证；凭证绑定这份计划，拿去应用另一份计划必须被拒
  const reauthA = await reauth(TEST_PASSWORD, planA.body.change_token);
  const tokenA = String(reauthA.body.reauth_token ?? "");
  if (tokenA) tokens.push(tokenA);
  const crossApply = await apply(planB.body.change_token, tokenA);
  out.tokenBinding = {
    reauthStatus: reauthA.status,
    tokenIssued: tokenA.length > 20,
    expiresIn: reauthA.body.expires_in,
    crossStatus: crossApply.status,
    crossError: crossApply.body.error,
  };

  // 原计划用凭证成功应用，拿到明文（只记长度，不打印）
  const appliedA = await apply(planA.body.change_token, tokenA);
  const key1 = appliedA.body.report?.changes?.[0]?.after?.id ?? null;
  out.applyWithProof = {
    status: appliedA.status,
    exit: appliedA.body.exit_code,
    secretLooksRight: typeof appliedA.body.secret === "string" && /^agw-t1-[0-9a-f]{64}$/.test(appliedA.body.secret),
    key1,
  };

  // B 计划重新正确验证后应用
  const reauthB = await reauth(TEST_PASSWORD, planB.body.change_token);
  const tokenB = String(reauthB.body.reauth_token ?? "");
  if (tokenB) tokens.push(tokenB);
  const appliedB = await apply(planB.body.change_token, tokenB);
  const key2 = appliedB.body.report?.changes?.[0]?.after?.id ?? null;
  out.applySecond = { status: appliedB.status, exit: appliedB.body.exit_code, key2 };

  // API 吊销 key2 也要二次验证
  const revokePlan = await plan([{ op: "key.revoke", id: key2 }], "二次确认回归：吊销 key2");
  const revokeNoProof = await apply(revokePlan.body.change_token);
  const revokeReauth = await reauth(TEST_PASSWORD, revokePlan.body.change_token);
  const tokenR = String(revokeReauth.body.reauth_token ?? "");
  if (tokenR) tokens.push(tokenR);
  const revoked = await apply(revokePlan.body.change_token, tokenR);
  await sleep(300);
  out.apiRevoke = {
    planRequired: revokePlan.body.reauth?.required === true,
    noProofStatus: revokeNoProof.status,
    exit: revoked.body.exit_code,
    revokedStatus: key2 ? (await getKey(key2))?.status : null,
  };

  // M5.4：价格发布同样是敏感操作，无凭证拒、正确凭证落库
  const PRICE_ID = "reauth-price-" + TAG;
  const pricePlan = await plan([
    {
      op: "price.publish", id: PRICE_ID, provider_id: "deepseek", model: "deepseek-flash",
      native_format: "anthropic_messages", currency: "USD",
      input_price_micros: 300000, output_price_micros: 1200000, cache_read_price_micros: 6000,
      effective_from: FUTURE_AT, note: "二次确认回归：价格发布",
    },
  ], "二次确认回归：价格发布");
  const priceNoProof = await apply(pricePlan.body.change_token);
  const priceReauth = await reauth(TEST_PASSWORD, pricePlan.body.change_token);
  const priceToken = String(priceReauth.body.reauth_token ?? "");
  if (priceToken) tokens.push(priceToken);
  const priceApplied = await apply(pricePlan.body.change_token, priceToken);
  await sleep(300);
  out.pricePublish = {
    planRequired: pricePlan.body.reauth?.required === true,
    ops: pricePlan.body.reauth?.ops ?? [],
    noProofStatus: priceNoProof.status,
    noProofError: priceNoProof.body.error,
    exit: priceApplied.body.exit_code,
    version: priceApplied.body.report?.changes?.[0]?.after?.version,
  };

  // V1.2 WP1：规则发布（price_rule.publish）同样是敏感操作，无凭证拒、正确凭证落库
  const RULE_ID = "reauth-rule-" + TAG;
  const rulePlan = await plan([
    {
      op: "price_rule.publish", id: RULE_ID, provider_id: "deepseek", model: "deepseek-flash",
      native_format: "anthropic_messages", currency: "USD", effective_from: FUTURE_AT,
      pricing_model_type: "rule_set",
      rule_json: { include_base_price: true, modifiers: [{ id: "half", effect: "multiply", params: { numerator: 1, denominator: 2 } }] },
      note: "二次确认回归：规则发布",
    },
  ], "二次确认回归：规则发布");
  const ruleNoProof = await apply(rulePlan.body.change_token);
  const ruleReauth = await reauth(TEST_PASSWORD, rulePlan.body.change_token);
  const ruleToken = String(ruleReauth.body.reauth_token ?? "");
  if (ruleToken) tokens.push(ruleToken);
  const ruleApplied = await apply(rulePlan.body.change_token, ruleToken);
  await sleep(300);
  out.rulePublish = {
    planRequired: rulePlan.body.reauth?.required === true,
    ops: rulePlan.body.reauth?.ops ?? [],
    noProofStatus: ruleNoProof.status,
    noProofError: ruleNoProof.body.error,
    exit: ruleApplied.body.exit_code,
    version: ruleApplied.body.report?.changes?.[0]?.after?.version,
  };

  // UI：吊销 key1，确认框要输当前密码；错一次保持预览，再输对才落库
  await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  await page.locator("tr", { hasText: key1 }).first().waitFor({ timeout: 20000 });
  await page.evaluate((id) => {
    const row = [...document.querySelectorAll("tr")].find((tr) => (tr.cells[0]?.innerText ?? "").includes(id) && tr.querySelectorAll("button").length > 0);
    [...(row?.querySelectorAll("button") ?? [])].find((b) => b.textContent?.trim() === "吊销")?.click();
  }, key1);
  await page.getByRole("button", { name: "确认吊销" }).click();
  const dialog = page.locator('[role="dialog"]').filter({ hasText: "吊销密钥 " });
  await dialog.locator("#action-confirm-password").waitFor({ timeout: 20000 });
  const confirmBtn = dialog.getByRole("button", { name: "确认并应用" });
  const disabledBefore = await confirmBtn.isDisabled();
  await dialog.locator("#action-confirm-password").fill(TEST_PASSWORD + "-wrong-password");
  await confirmBtn.click();
  await dialog.getByText("密码不正确。").waitFor({ timeout: 20000 });
  const stillReview = await dialog.getByRole("button", { name: "确认并应用" }).count();
  const activeAfterWrong = (await getKey(key1))?.status;
  // 改成正确密码：错误提示消失、按钮可点、落库成功
  await dialog.locator("#action-confirm-password").fill(TEST_PASSWORD);
  await confirmBtn.click();
  await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
  const doneButton = page.getByRole("button", { name: "完成" });
  if (await doneButton.count()) await doneButton.first().click();
  await page.waitForTimeout(500);
  const revokedUiStatus = (await getKey(key1))?.status;
  const bodyText = await page.evaluate(() => document.body.innerText);
  const storageText = await page.evaluate(() => JSON.stringify({ ...localStorage, ...sessionStorage }));
  out.ui = {
    passwordFieldShown: true,
    disabledBefore: disabledBefore === true,
    wrongStaysInReview: stillReview >= 1 && activeAfterWrong === "active",
    revokedAfterCorrect: revokedUiStatus === "revoked",
    passwordNotInPage: !bodyText.includes(TEST_PASSWORD) && !storageText.includes(TEST_PASSWORD),
  };

  // 审计与零明文：reauth_success / reauth_failed 都有；审计里没有密码与令牌明文
  const events = (await getJson("/api/auth/events?limit=50")).events ?? [];
  const reauthEvents = events.filter((e) => e.event === "reauth_success" || e.event === "reauth_failed");
  const eventsJson = JSON.stringify(reauthEvents);
  out.audit = {
    hasSuccess: reauthEvents.some((e) => e.event === "reauth_success" && e.result === "success"),
    hasFailed: reauthEvents.some((e) => e.event === "reauth_failed" && e.result === "failed"),
    noPassword: !eventsJson.includes(TEST_PASSWORD) && !eventsJson.includes("-wrong-password"),
    noToken: tokens.every((t) => !eventsJson.includes(t)),
  };
  // 存储里只留哈希
  const storedHashes = runSql(ADMIN_DB, "SELECT COALESCE(group_concat(token_hash, ','), '') FROM admin_reauth_tokens;").trim().split(",").filter(Boolean);
  out.storage = {
    onlyHashes: storedHashes.length > 0 && storedHashes.every((h) => /^[0-9a-f]{64}$/.test(h)),
    noPlainToken: tokens.every((t) => !storedHashes.includes(t)),
  };
  const adminLog = since(ADMIN_LOG, logStart);
  out.zeroLeak = {
    adminLogNoPassword: !adminLog.includes(TEST_PASSWORD) && !adminLog.includes("-wrong-password"),
    adminLogNoToken: tokens.every((t) => !adminLog.includes(t)),
  };
} finally {
  await browser.close();
  try {
    cleanFixtures();
    out.cleaned = true;
  } catch {
    out.cleaned = false;
  }
}

const checks = {
  nonSensitiveDoesNotAskReauth: out.nonSensitive?.orgExit === 0 && out.nonSensitive?.subjExit === 0 && out.nonSensitive?.memberExit === 0 && out.nonSensitive?.reauthRequired === false && (out.nonSensitive?.ops ?? []).length === 0 && out.nonSensitive?.reauthOnPlainPlan?.status === 422 && out.nonSensitive?.reauthOnPlainPlan?.error === "reauth_not_required",
  sensitivePlanIsFlagged: out.planFlag?.required === true && JSON.stringify(out.planFlag?.ops) === JSON.stringify(["key.create"]) && out.planFlag?.token === true,
  missingProofIsRejected: out.noProof?.status === 403 && out.noProof?.error === "reauth_required" && (out.noProof?.ops ?? []).includes("key.create"),
  wrongPasswordIsRejected: out.wrongPassword?.status === 401 && out.wrongPassword?.error === "invalid_credentials",
  proofIsBoundToOnePlan: out.tokenBinding?.reauthStatus === 200 && out.tokenBinding?.tokenIssued === true && out.tokenBinding?.expiresIn === 300 && out.tokenBinding?.crossStatus === 403 && out.tokenBinding?.crossError === "reauth_scope_mismatch",
  applyWithReauthIssuesKey: out.applyWithProof?.status === 200 && out.applyWithProof?.exit === 0 && out.applyWithProof?.secretLooksRight === true && typeof out.applyWithProof?.key1 === "string",
  secondKeyAndRevokeNeedReauth: out.applySecond?.exit === 0 && out.apiRevoke?.planRequired === true && out.apiRevoke?.noProofStatus === 403 && out.apiRevoke?.exit === 0 && out.apiRevoke?.revokedStatus === "revoked",
  pricePublishNeedsReauth: out.pricePublish?.planRequired === true && JSON.stringify(out.pricePublish?.ops) === JSON.stringify(["price.publish"]) && out.pricePublish?.noProofStatus === 403 && out.pricePublish?.noProofError === "reauth_required" && out.pricePublish?.exit === 0 && out.pricePublish?.version === 1,
  priceRulePublishNeedsReauth: out.rulePublish?.planRequired === true && JSON.stringify(out.rulePublish?.ops) === JSON.stringify(["price_rule.publish"]) && out.rulePublish?.noProofStatus === 403 && out.rulePublish?.noProofError === "reauth_required" && out.rulePublish?.exit === 0 && out.rulePublish?.version === 1,
  uiAsksPasswordAndRejectsWrong: out.ui?.passwordFieldShown === true && out.ui?.disabledBefore === true && out.ui?.wrongStaysInReview === true,
  uiAppliesWithCorrectPassword: out.ui?.revokedAfterCorrect === true && out.ui?.passwordNotInPage === true,
  reauthAuditedWithoutSecrets: out.audit?.hasSuccess === true && out.audit?.hasFailed === true && out.audit?.noPassword === true && out.audit?.noToken === true,
  tokenStoredHashedOnly: out.storage?.onlyHashes === true && out.storage?.noPlainToken === true,
  zeroLeakInAdminLog: out.zeroLeak?.adminLogNoPassword === true && out.zeroLeak?.adminLogNoToken === true,
};
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
out.ok = failed.length === 0;
console.log(JSON.stringify({ ok: out.ok, failed, out }, null, 2));
process.exit(out.ok ? 0 : 1);
