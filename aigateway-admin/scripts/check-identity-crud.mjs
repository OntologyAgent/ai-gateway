// 身份模型页面交互回归：用户/团队/项目的界面新建、编辑、停用启用、组织/团队成员关系，以及用户/团队/项目配额表单。
// 夹具全部经真实界面 + 变更预览确认链路落库，收尾物理清理临时行，不依赖常驻数据。
// 用法：先 scripts/dev-gateway.sh、scripts/dev-admin.sh 起好常驻环境，再 node scripts/check-identity-crud.mjs

import fs from "node:fs";
import path from "node:path";
import { chromium } from "./browser-runtime.mjs";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { loginAdmin, TEST_PASSWORD } from "./login-helper.mjs";
import { validateBaseEnv } from "./regression-runtime.mjs";
import { postConfirmInPage } from "./confirm-helper.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const LOCAL = process.env.AGW_LOCAL_DIR ?? path.join(ROOT, ".local");
const ENV_FILE = path.join(LOCAL, "env.sh");
const KEYS_DB = path.join(LOCAL, "db", "gw-keys.db");
const ADMIN_DB = process.env.ADMIN_DB ?? path.join(LOCAL, "db", "gw-admin.db");
const REGISTRY_DB = path.join(LOCAL, "db", "gw-reg.db");
if (!fs.existsSync(ENV_FILE)) throw new Error("找不到 " + ENV_FILE + "：先跑 scripts/dev-init-env.sh");
const { adminBase: BASE } = validateBaseEnv();
const USER = "crud-user";
const USER_NAME = "交互回归用户";
const USER_EDITED = "交互回归用户改";
const TEAM = "crud-team";
const TEAM_NAME = "交互回归团队";
const TEAM_EDITED = "交互回归团队改";
const PROJECT = "crud-project";
const PROJECT_NAME = "交互回归项目";
const ORG = "org-int";
const AGENT = "crud-agent";
const sql = (statement) => execFileSync("sqlite3", [KEYS_DB, statement]).toString();
const cleanup = () => {
  sql(
    "DELETE FROM team_memberships WHERE team_id='" + TEAM + "' AND user_id='" + USER + "';" +
      "DELETE FROM organization_memberships WHERE user_id='" + USER + "' AND organization_id='" + ORG + "';" +
      "DELETE FROM virtual_keys WHERE user_id='" + USER + "' OR team_id='" + TEAM + "' OR project_id='" + PROJECT + "';" +
      "DELETE FROM projects WHERE id='" + PROJECT + "';" +
      "DELETE FROM teams WHERE id='" + TEAM + "';" +
      "DELETE FROM users WHERE id='" + USER + "';" +
      "DELETE FROM agents WHERE id='" + AGENT + "';"

  );
  try {
    execFileSync("sqlite3", [ADMIN_DB,
      "DELETE FROM admin_invitations WHERE account_id='" + USER + "';" +
      "DELETE FROM admin_sessions WHERE account_id='" + USER + "';" +
      "DELETE FROM admin_account_roles WHERE account_id='" + USER + "';" +
      "DELETE FROM admin_accounts WHERE id='" + USER + "';"
    ]);
  } catch {}
  try {
    execFileSync("sqlite3", [REGISTRY_DB,
      "DELETE FROM quota_policies WHERE scope_kind='user' AND scope_id='" + USER + "';" +
      "DELETE FROM quota_policies WHERE scope_kind='team_member' AND scope_id LIKE '%:" + USER + "';" +
      "DELETE FROM quota_policies WHERE scope_kind='team' AND scope_id='" + TEAM + "';" +
      "DELETE FROM quota_policies WHERE scope_kind='project' AND scope_id='" + PROJECT + "';"
    ]);
  } catch {}
};
const browser = await chromium.launch({ channel: "chrome" });
const out = {};
try {
  cleanup();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  await page.goto(BASE + "/", { waitUntil: "networkidle" });
  await loginAdmin(page, { waitMs: 1200 });
  const confirm = async () => {
    const btn = page.getByRole("button", { name: "确认并应用" });
    await btn.waitFor({ state: "visible", timeout: 20000 });
    // #240 起 quota.upsert / model_group.upsert 等为敏感操作：有二次验证密码框时先填当前密码，确认按钮才可用。
    // 计划返回前确认卡先渲染禁用按钮且不渲染二次验证框：等计划就绪（按钮可点或二次验证框出现）再填密码
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && (!found.disabled || Boolean(document.querySelector("#action-confirm-password")));
      },
      null,
      { timeout: 20000 }
    );
    const reauth = page.locator("#action-confirm-password");
    if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && !found.disabled;
      },
      null,
      { timeout: 20000 }
    );
    await btn.click();
    await page.getByText("已落库", { exact: false }).first().waitFor({ timeout: 30000 });
    const done = page.getByRole("button", { name: "完成", exact: true });
    if (await done.count()) await done.first().click();
    await page.waitForTimeout(400);
  };
  // 签发密钥是敏感操作：确认区需要输入当前密码，成功后明文卡单独出现。
  const confirmIssue = async () => {
    const btn = page.getByRole("button", { name: "确认并应用" });
    await btn.waitFor({ state: "visible", timeout: 20000 });
    // 计划返回前确认卡先渲染禁用按钮且不渲染二次验证框：等计划就绪（按钮可点或二次验证框出现）再填密码
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && (!found.disabled || Boolean(document.querySelector("#action-confirm-password")));
      },
      null,
      { timeout: 20000 }
    );
    const reauth = page.locator("#action-confirm-password");
    if (await reauth.count()) await reauth.fill(TEST_PASSWORD);
    await page.waitForFunction(
      () => {
        const found = [...document.querySelectorAll("button")].find((b) => b.textContent?.includes("确认并应用"));
        return found && !found.disabled;
      },
      null,
      { timeout: 20000 }
    );
    await btn.click();
    const card = page.locator('[role="dialog"]').filter({ hasText: "密钥已签发" });
    await card.waitFor({ timeout: 30000 });
    await page.waitForTimeout(300);
    const secret = (await card.locator(".break-all").innerText()).trim();
    await card.getByRole("button", { name: "复制并关闭" }).click();
    await page.locator('[role="dialog"]').filter({ hasText: "密钥已签发" }).waitFor({ state: "detached", timeout: 10000 });
    await page.waitForTimeout(400);
    return secret;
  };
  const getJson = (url) => page.evaluate((u) => fetch(u).then(async (r) => ({ status: r.status, body: await r.json().catch(() => ({})) })), url);

  // 1. 新建用户 + 编辑展示名
  await page.goto(BASE + "/users", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "新建用户" }).click();
  await page.locator("#user-form-id").fill(USER);
  await page.locator("#user-form-display").fill(USER_NAME);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText(USER_NAME).first().waitFor({ timeout: 15000 });
  await page.locator("tr", { hasText: USER }).getByRole("button", { name: "编辑" }).click();
  await page.locator("#user-form-display").fill(USER_EDITED);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText(USER_EDITED).first().waitFor({ timeout: 15000 });
  out.userCreatedAndEdited = true;

  // 2. 新建团队 + 编辑展示名
  await page.goto(BASE + "/teams", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "新建团队" }).click();
  await page.locator("#team-form-id").fill(TEAM);
  await page.locator("#team-form-name").fill(TEAM_NAME);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.locator("tr", { hasText: TEAM }).getByRole("button", { name: "编辑" }).click();
  await page.locator("#team-form-name").fill(TEAM_EDITED);
  await page.locator("#team-form-models").fill("deepseek-flash");
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText(TEAM_EDITED).first().waitFor({ timeout: 15000 });
  const teamModels = ((await getJson("/api/teams")).body.teams ?? []).find((t) => t.id === TEAM)?.models;
  out.teamCreatedAndEdited = true;
  out.teamModels = Array.isArray(teamModels) && teamModels.includes("deepseek-flash");

  // 3. 新建项目（必须选团队）
  await page.goto(BASE + "/projects", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "新建项目" }).click();
  await page.locator("#project-form-id").fill(PROJECT);
  await page.locator("#project-form-team").selectOption(TEAM);
  await page.locator("#project-form-name").fill(PROJECT_NAME);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText(PROJECT_NAME).first().waitFor({ timeout: 15000 });
  out.projectCreated = true;

  // 3b. Agent 管理页：新建、编辑、隔离/恢复、停用/启用与详情页
  await page.goto(BASE + "/agents", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "新建 Agent" }).click();
  await page.locator("#agent-form-id").fill(AGENT);
  await page.locator("#agent-form-name").fill("交互回归Agent");
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText("交互回归Agent").first().waitFor({ timeout: 15000 });
  await page.locator("tr", { hasText: AGENT }).getByRole("button", { name: "编辑" }).click();
  await page.locator("#agent-form-name").fill("交互回归Agent改");
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText("交互回归Agent改").first().waitFor({ timeout: 15000 });
  out.agentCreatedEdited = true;
  await page.locator("tr", { hasText: AGENT }).getByRole("button", { name: "隔离", exact: true }).click();
  await confirm();
  const agentIsolated = (await getJson("/api/agents")).body.agents?.find((a) => a.id === AGENT);
  await page.locator("tr", { hasText: AGENT }).getByRole("button", { name: "恢复", exact: true }).click();
  await confirm();
  const agentRestored = (await getJson("/api/agents")).body.agents?.find((a) => a.id === AGENT);
  await page.locator("tr", { hasText: AGENT }).getByRole("button", { name: "停用", exact: true }).click();
  await confirm();
  const agentDisabled = (await getJson("/api/agents")).body.agents?.find((a) => a.id === AGENT);
  await page.locator("tr", { hasText: AGENT }).getByRole("button", { name: "启用", exact: true }).click();
  await confirm();
  const agentEnabled = (await getJson("/api/agents")).body.agents?.find((a) => a.id === AGENT);
  out.agentKillSwitch = agentIsolated?.kill_switch === true && agentRestored?.kill_switch === false;
  out.agentDisabledEnabled = agentDisabled?.enabled === false && agentEnabled?.enabled === true;
  await page.goto(BASE + "/agents/" + AGENT, { waitUntil: "networkidle" });
  await page.getByText("交互回归Agent改").first().waitFor({ timeout: 15000 });
  await page.getByText("名下的密钥").first().waitFor({ timeout: 10000 });
  out.agentDetail = await page.evaluate(() => document.body.innerText.includes("活动时间线"));

  // 3c. 项目详情签发项目密钥（服务账号，团队/项目预选且不可改）；密钥页有独立服务账号入口
  await page.goto(BASE + "/projects/" + PROJECT, { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "签发项目密钥" }).click();
  await page.locator("#key-grant-type").waitFor({ timeout: 15000 });
  out.projectKeyPrefill = await page.evaluate(() => {
    const grant = document.querySelector("#key-grant-type");
    const team = document.querySelector("#key-team");
    const project = document.querySelector("#key-project");
    return {
      grant: grant?.value,
      team: team?.value,
      teamDisabled: team?.disabled,
      project: project?.value,
      projectDisabled: project?.disabled,
    };
  });
  await page.locator("#key-organization").selectOption(ORG);
  await page.getByRole("button", { name: "预览变更" }).click();
  const projectSecret = await confirmIssue();
  const projectKey = ((await getJson("/api/keys?project=" + PROJECT)).body.keys ?? [])[0];
  out.projectKeyIssued = Boolean(projectKey) && /^agw-t1-[0-9a-f]{64}$/.test(projectSecret) && projectKey.team_id === TEAM && projectKey.project_id === PROJECT && projectKey.is_service_account === true;
  await page.goto(BASE + "/keys", { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "签发服务账号" }).click();
  await page.locator("#key-grant-type").waitFor({ timeout: 15000 });
  out.serviceAccountEntry = await page.evaluate(() => {
    const grant = document.querySelector("#key-grant-type");
    const note = document.querySelector("#key-sa-note");
    const inputs = [...document.querySelectorAll('[role="dialog"] input')].map((el) => el.value);
    return { grant: grant?.value, hasNote: Boolean(note), inputs };
  });
  await page.getByRole("button", { name: "取消", exact: true }).click();
  await page.waitForTimeout(300);

  // 4. 用户详情加入组织
  await page.goto(BASE + "/users/" + USER, { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "加入组织" }).click();
  await page.locator("#member-form-org").selectOption(ORG);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  const userDetail = await getJson("/api/users/" + USER);
  out.orgMemberAdded = (userDetail.body.organizations ?? []).some((m) => m.organization_id === ORG && m.enabled);

  // 5. 团队详情加入成员（必须是组织成员）
  await page.goto(BASE + "/teams/" + TEAM, { waitUntil: "networkidle" });
  await page.getByRole("button", { name: "添加成员" }).click();
  await page.locator("#member-form-user").selectOption(USER);
  await page.getByRole("button", { name: "预览变更" }).click();
  await confirm();
  await page.getByText(USER_EDITED).first().waitFor({ timeout: 15000 });
  const teamDetail = await getJson("/api/teams/" + TEAM);
  out.teamMemberAdded = (teamDetail.body.members ?? []).some((m) => m.user_id === USER && m.enabled);

  // 6. 用户详情内开通登录账号、邀请、停用启用（账号管理页已并入用户详情）
  await page.goto(BASE + "/users/" + USER, { waitUntil: "networkidle" });
  await page.getByText("登录账号").first().waitFor({ timeout: 15000 });
  await page.getByRole("button", { name: "开通登录账号" }).click();
  await page.locator("#auth-create-login").fill(USER + "-login");
  await page.getByRole("button", { name: "创建并生成邀请" }).click();
  // #235：创建登录账号先弹共享确认卡，确认后才生成邀请；完成后关闭确认卡再读邀请框
  const createDialogs = page.locator('[role="dialog"]').filter({ hasText: "确认创建账号" }).last();
  await createDialogs.getByText("改了什么：").waitFor({ timeout: 20000 });
  await createDialogs.getByRole("button", { name: "确认创建", exact: true }).click();
  await createDialogs.getByText("已创建账号", { exact: false }).waitFor({ timeout: 20000 });
  await createDialogs.getByRole("button", { name: "完成", exact: true }).click();
  await page.waitForTimeout(200);
  await page.getByText(/的一次性邀请链接/).first().waitFor({ timeout: 15000 });
  const inviteShown = await page.evaluate(() => document.body.innerText.includes("/accept-invite#token="));
  await page.getByRole("button", { name: "关闭", exact: true }).first().click();
  await page.getByText("登录名：").first().waitFor({ timeout: 10000 });
  const linkedText = await page.evaluate(() => document.body.innerText);
  out.authLinked = linkedText.includes(USER + "-login") && linkedText.includes("待激活") && inviteShown;
  await page.getByRole("button", { name: "停用登录账号" }).click();
  const disableDialog = page.locator('[role="dialog"]').filter({ hasText: "确认停用登录账号" }).last();
  await disableDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  await disableDialog.getByRole("button", { name: "确认停用", exact: true }).click();
  await disableDialog.getByText("已停用账号", { exact: false }).waitFor({ timeout: 20000 });
  await disableDialog.getByRole("button", { name: "完成", exact: true }).click();
  await page.waitForTimeout(200);
  await page.getByText("已停用").first().waitFor({ timeout: 15000 });
  const disabledText = await page.evaluate(() => document.body.innerText);
  out.authDisabled = disabledText.includes(USER + "-login") && disabledText.includes("已停用");
  await page.getByRole("button", { name: "启用登录账号" }).click();
  const enableDialog = page.locator('[role="dialog"]').filter({ hasText: "确认启用登录账号" }).last();
  await enableDialog.getByText("改了什么：").waitFor({ timeout: 20000 });
  await enableDialog.getByRole("button", { name: "确认启用", exact: true }).click();
  await enableDialog.getByText("已启用账号", { exact: false }).waitFor({ timeout: 20000 });
  await enableDialog.getByRole("button", { name: "完成", exact: true }).click();
  await page.waitForTimeout(200);
  await page.getByText("待激活").first().waitFor({ timeout: 15000 });
  out.authEnabled = true;
  // 激活登录账号，让用户与登录账号都处于启用态，再验证停用/启用会同步
  // #235：重发邀请属独立写路由，先预览取一次性确认令牌再带 X-Confirm-Token 执行。
  const reinvited = await postConfirmInPage(page, "account_invite", USER, {}, "/api/auth/accounts/" + encodeURIComponent(USER) + "/invite");
  const inviteLink = String(reinvited.json?.invite?.link || "");
  const activated = await page.evaluate(async (link) => {
    const token = decodeURIComponent(link.split("#token=")[1] || "");
    const res = await fetch("/api/auth/invite/accept", {
      method: "POST",
      credentials: "omit",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token, password: "crud login password 1" }),
    });
    return res.status;
  }, inviteLink);
  out.authActivated = activated === 200;

  // 7. 停用用户后行内恢复/停用状态可见（并同步登录账号状态）
  await page.goto(BASE + "/users", { waitUntil: "networkidle" });
  await page.locator("tr", { hasText: USER }).getByRole("button", { name: "停用" }).click();
  await confirm();
  await page.locator("tr", { hasText: USER }).getByRole("button", { name: "启用" }).waitFor({ timeout: 15000 });
  const disabledAuth = await getJson("/api/auth/accounts/" + USER);
  await page.locator("tr", { hasText: USER }).getByRole("button", { name: "启用" }).click();
  await confirm();
  const enabledAuth = await getJson("/api/auth/accounts/" + USER);
  out.userToggle = disabledAuth.body.account?.status === "disabled" && enabledAuth.body.account?.status === "active";

  // 7b. 列表批量操作：勾选用户 → 批量停用 → 再勾选批量启用
  await page.goto(BASE + "/users", { waitUntil: "networkidle" });
  await page.getByLabel("选择用户 " + USER).check();
  await page.getByRole("button", { name: "批量停用", exact: true }).click();
  await confirm();
  const batchDisabled = ((await getJson("/api/users")).body.users ?? []).find((u) => u.id === USER);
  await page.getByLabel("选择用户 " + USER).check();
  await page.getByRole("button", { name: "批量启用", exact: true }).click();
  await confirm();
  const batchEnabled = ((await getJson("/api/users")).body.users ?? []).find((u) => u.id === USER);
  out.batchUserToggle = batchDisabled?.enabled === false && batchEnabled?.enabled === true;

  // 8. 配额与预算表单：用户（作用域选择 + 新建/编辑/移除）、团队、项目
  const quotaCard = () => page.locator(".glass", { hasText: "配额与预算余量" }).last();
  const quotaPolicy = async (kind, id) => {
    const quotas = await getJson("/api/quotas");
    return (quotas.body.policies ?? []).find((policy) => policy.scope_kind === kind && policy.scope_id === id) ?? null;
  };
  const openQuotaForm = async () => {
    await quotaCard().getByRole("button", { name: "配置配额" }).click();
    await page.locator("#quota-period").waitFor({ timeout: 10000 });
  };
  const previewQuota = async () => {
    await page.getByRole("button", { name: "预览变更" }).last().click();
    await confirm();
    await page.waitForTimeout(400);
  };
  const removeQuota = async (kind, id) => {
    await quotaCard().getByRole("button", { name: "移除", exact: true }).first().waitFor({ timeout: 15000 });
    await quotaCard().getByRole("button", { name: "移除", exact: true }).first().click();
    await confirm();
    await page.waitForTimeout(400);
    return (await quotaPolicy(kind, id)) === null;
  };

  await page.goto(BASE + "/users/" + USER, { waitUntil: "networkidle" });
  await openQuotaForm();
  if (await page.locator("#quota-scope").count()) await page.locator("#quota-scope").selectOption("user:" + USER);
  await page.locator("#quota-period").selectOption("month");
  await page.locator("#quota-max-requests").fill("50");
  await page.locator("#quota-max-tokens").fill("1000");
  await page.locator("#quota-max-amount").fill("12.5");
  await page.locator("#quota-rpm").fill("-1");
  await page.locator("#quota-concurrency").fill("2");
  await page.locator("#quota-limit-mode").selectOption("hard");
  await page.locator("#quota-overage").selectOption("reject");
  await page.locator("#quota-reason").fill("交互回归配额");
  await previewQuota();
  const userQuota = await quotaPolicy("user", USER);
  out.quotaUserCreated =
    userQuota?.max_requests === 50 &&
    userQuota?.max_tokens === 1000 &&
    userQuota?.max_amount_micros === 12500000 &&
    userQuota?.rpm === -1 &&
    userQuota?.concurrency === 2 &&
    userQuota?.limit_mode === "hard" &&
    userQuota?.overage_action === "reject" &&
    userQuota?.reason === "交互回归配额";

  await quotaCard().getByRole("button", { name: "编辑", exact: true }).first().click();
  await page.locator("#quota-max-requests").fill("80");
  await previewQuota();
  out.quotaUserEdited = (await quotaPolicy("user", USER))?.max_requests === 80;
  out.quotaUserRemoved = await removeQuota("user", USER);

  await page.goto(BASE + "/teams/" + TEAM, { waitUntil: "networkidle" });
  await openQuotaForm();
  await page.locator("#quota-max-tokens").fill("2000");
  await previewQuota();
  const teamQuota = await quotaPolicy("team", TEAM);
  out.quotaTeamCreated = teamQuota?.max_tokens === 2000;
  out.quotaTeamRemoved = await removeQuota("team", TEAM);

  await page.goto(BASE + "/projects/" + PROJECT, { waitUntil: "networkidle" });
  await openQuotaForm();
  await page.locator("#quota-max-requests").fill("10");
  await previewQuota();
  const projectQuota = await quotaPolicy("project", PROJECT);
  out.quotaProjectCreated = projectQuota?.max_requests === 10;
  out.quotaProjectRemoved = await removeQuota("project", PROJECT);
} finally {
  await browser.close();
  cleanup();
  out.cleaned = true;
}
const checks = {
  userCreatedAndEdited: out.userCreatedAndEdited === true,
  teamCreatedAndEdited: out.teamCreatedAndEdited === true,
  teamModelsSaved: out.teamModels === true,
  projectCreated: out.projectCreated === true,
  agentCreatedEdited: out.agentCreatedEdited === true,
  agentKillSwitch: out.agentKillSwitch === true,
  agentDisabledEnabled: out.agentDisabledEnabled === true,
  agentDetail: out.agentDetail === true,
  orgMemberAdded: out.orgMemberAdded === true,
  teamMemberAdded: out.teamMemberAdded === true,
  authLinked: out.authLinked === true,
  authDisabled: out.authDisabled === true,
  authEnabled: out.authEnabled === true,
  authActivated: out.authActivated === true,
  userToggle: out.userToggle === true,
  batchUserToggle: out.batchUserToggle === true,
  projectKeyPrefill: out.projectKeyPrefill?.grant === "service_account" && out.projectKeyPrefill?.team === TEAM && out.projectKeyPrefill?.teamDisabled === true && out.projectKeyPrefill?.project === PROJECT && out.projectKeyPrefill?.projectDisabled === true,
  projectKeyIssued: out.projectKeyIssued === true,
  serviceAccountEntry: out.serviceAccountEntry?.grant === "service_account" && out.serviceAccountEntry?.hasNote === true && out.serviceAccountEntry?.inputs?.includes("服务账号（无持有人）"),
  quotaUserCreated: out.quotaUserCreated === true,
  quotaUserEdited: out.quotaUserEdited === true,
  quotaUserRemoved: out.quotaUserRemoved === true,
  quotaTeamCreated: out.quotaTeamCreated === true,
  quotaTeamRemoved: out.quotaTeamRemoved === true,
  quotaProjectCreated: out.quotaProjectCreated === true,
  quotaProjectRemoved: out.quotaProjectRemoved === true,
  cleaned: out.cleaned === true,
};
console.log(JSON.stringify({ checks, out }, null, 2));
const failed = Object.entries(checks).filter(([, ok]) => ok !== true).map(([name]) => name);
if (failed.length) {
  console.error("FAILED: " + failed.join(", "));
  process.exit(1);
}
