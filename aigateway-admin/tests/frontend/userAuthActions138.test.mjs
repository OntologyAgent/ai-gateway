import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #138：用户详情管理登录账号与认证动作的前端纯函数与源码接线测试。
// 设计：docs/design/138-用户详情管理登录账号与认证动作.md；测试方案：docs/test/138-用户详情管理登录账号与认证动作.md。
// 纯函数契约（由开发按此实现）：src/lib/userAuthActions.ts 导出
//   userAuthActionVisibility({ canRead, canWrite, account }) 与 classifyResetLinkResult(status, body)。
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, "找不到片段起点：" + startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, "找不到片段终点：" + endMarker);
  return source.slice(start, end);
}

function beforeMarker(source, marker, regex, window = 600, label = marker) {
  const index = source.lastIndexOf(marker);
  assert.ok(index >= 0, "找不到标记：" + marker);
  const slice = source.slice(Math.max(0, index - window), index);
  assert.match(slice, regex, `${label} 必须在前约 ${window} 个字符内有对应门控/接线`);
}

let userAuthActions = {};
try {
  userAuthActions = await import("../../src/lib/userAuthActions.ts");
} catch {
  userAuthActions = {};
}

function visibility(input) {
  assert.equal(
    typeof userAuthActions.userAuthActionVisibility,
    "function",
    "lib/userAuthActions.ts 需导出 userAuthActionVisibility({ canRead, canWrite, account })",
  );
  return userAuthActions.userAuthActionVisibility(input);
}

function classify(status, body) {
  assert.equal(
    typeof userAuthActions.classifyResetLinkResult,
    "function",
    "lib/userAuthActions.ts 需导出 classifyResetLinkResult(status, body)",
  );
  return userAuthActions.classifyResetLinkResult(status, body);
}

const userAuthCard = readSource("components/app/UserAuthCard.tsx");
const userDetail = readSource("pages/UserDetail.tsx");
const invitationsLib = readSource("lib/invitations.ts");
const accountsLib = readSource("lib/accounts.ts");
const invitationDialog = readSource("components/app/InvitationDialog.tsx");
const actionDialog = readSource("components/app/ActionConfirmDialog.tsx");
const writeConfirmHook = readSource("hooks/use-write-confirm.ts");
const writeActions = readSource("lib/writeActions.ts");
const chatFormOps = readSource("lib/chatFormOps.ts");
const appSource = readSource("App.tsx");
const sidebarSource = readSource("components/app/AppSidebar.tsx");
const accountEmailCard = between(userDetail, "function AccountEmailInvitationsCard(", "function AccountIdentitiesCard(");

test("AC-1/AC-4 无 account.read 时登录账号卡与账号邮箱邀请卡整块不渲染", () => {
  const hidden = visibility({
    canRead: false,
    canWrite: false,
    account: { kind: "internal", status: "active" },
  });
  assert.equal(hidden.renderBlock, false);
  for (const key of [
    "createAccount",
    "changeRole",
    "resendInvite",
    "resetPassword",
    "resetLink",
    "resetLinkDisabled",
    "toggleAccount",
    "revokeSessions",
  ]) {
    assert.equal(hidden[key], false, `无 account.read 时 ${key} 必须为 false`);
  }
  assert.equal(hidden.resetLinkHint, null);

  const readonlyPlatform = visibility({
    canRead: true,
    canWrite: false,
    account: { kind: "internal", status: "active" },
  });
  assert.equal(readonlyPlatform.renderBlock, true);
  for (const key of [
    "createAccount",
    "changeRole",
    "resendInvite",
    "resetPassword",
    "resetLink",
    "resetLinkDisabled",
    "toggleAccount",
    "revokeSessions",
  ]) {
    assert.equal(readonlyPlatform[key], false, `无 account.write 时 ${key} 必须为 false`);
  }
  assert.equal(readonlyPlatform.resetLinkHint, null);

  // 整块不渲染：不输出占位卡与旧占位文案
  assert.match(userAuthCard, /if\s*\(\s*!canRead\s*\)\s*\{?\s*return\s+null\s*;?/);
  assert.doesNotMatch(userAuthCard, /当前角色没有 account\.read/);
  assert.doesNotMatch(userAuthCard, /不能查看或维护登录账号/);
  assert.match(accountEmailCard, /if\s*\(\s*!canRead\s*\)\s*\{?\s*return\s+null\s*;?/);
  assert.doesNotMatch(accountEmailCard, /当前角色没有 account\.read/);
  assert.doesNotMatch(accountEmailCard, /不能查看或维护账号邮箱/);
});

test("AC-1/AC-2/AC-3 写按钮可见性矩阵按 account.write、账号类型与状态收敛", () => {
  const noAccountWrite = visibility({ canRead: true, canWrite: true, account: null });
  assert.equal(noAccountWrite.renderBlock, true);
  assert.equal(noAccountWrite.createAccount, true);
  for (const key of [
    "changeRole",
    "resendInvite",
    "resetPassword",
    "resetLink",
    "resetLinkDisabled",
    "toggleAccount",
    "revokeSessions",
  ]) {
    assert.equal(noAccountWrite[key], false, `无登录账号时 ${key} 必须为 false`);
  }
  assert.equal(noAccountWrite.resetLinkHint, null);
  assert.equal(
    visibility({ canRead: true, canWrite: false, account: null }).createAccount,
    false,
  );

  const internalActive = visibility({
    canRead: true,
    canWrite: true,
    account: { kind: "internal", status: "active" },
  });
  assert.equal(internalActive.changeRole, true);
  assert.equal(internalActive.resendInvite, false);
  assert.equal(internalActive.resetPassword, true);
  assert.equal(internalActive.resetLink, false, "内部账号不显示生成重置链接按钮");
  assert.equal(internalActive.resetLinkDisabled, false);
  assert.match(internalActive.resetLinkHint ?? "", /内部账号不提供自助找回/);
  assert.match(internalActive.resetLinkHint ?? "", /管理员重置密码/);
  assert.match(internalActive.resetLinkHint ?? "", /单点登录/);
  assert.equal(internalActive.toggleAccount, true);
  assert.equal(internalActive.revokeSessions, true);

  for (const status of ["invited", "disabled"]) {
    const internalInactive = visibility({
      canRead: true,
      canWrite: true,
      account: { kind: "internal", status },
    });
    assert.equal(internalInactive.changeRole, true, `内部 ${status} 仍可改角色`);
    assert.equal(internalInactive.resendInvite, true, `内部 ${status} 可重发邀请`);
    assert.equal(internalInactive.resetPassword, false);
    assert.equal(internalInactive.resetLink, false);
    assert.ok(internalInactive.resetLinkHint, `内部 ${status} 仍展示说明`);
  }

  const externalActive = visibility({
    canRead: true,
    canWrite: true,
    account: { kind: "external", status: "active" },
  });
  assert.equal(externalActive.changeRole, false, "外部账号不出现改角色");
  assert.equal(externalActive.resendInvite, false);
  assert.equal(externalActive.resetPassword, true);
  assert.equal(externalActive.resetLink, true, "仅外部已激活可生成重置链接");
  assert.equal(externalActive.resetLinkDisabled, false);
  assert.equal(externalActive.resetLinkHint, null);
  assert.equal(externalActive.toggleAccount, true);
  assert.equal(externalActive.revokeSessions, true);

  for (const status of ["invited", "disabled"]) {
    const externalInactive = visibility({
      canRead: true,
      canWrite: true,
      account: { kind: "external", status },
    });
    assert.equal(externalInactive.changeRole, false);
    assert.equal(externalInactive.resendInvite, true);
    assert.equal(externalInactive.resetPassword, false);
    assert.equal(externalInactive.resetLink, false);
    assert.equal(externalInactive.resetLinkDisabled, true, `外部 ${status} 沿用按钮禁用`);
  }

  // 组件接线：按纯函数结果门控各写按钮，内部账号展示说明
  assert.match(userAuthCard, /import\s*\{[^}]*userAuthActionVisibility[^}]*\}\s*from\s*"@\/lib\/userAuthActions"/);
  assert.match(userAuthCard, /const\s+visibility\s*=\s*userAuthActionVisibility\(\{[\s\S]{0,220}?canRead[\s\S]{0,220}?canWrite/);
  beforeMarker(userAuthCard, "onClick={openCreate}", /visibility\.createAccount/);
  beforeMarker(userAuthCard, "setRoleOpen(true)", /visibility\.changeRole/);
  beforeMarker(userAuthCard, "onClick={reissueInvite}", /visibility\.resendInvite/);
  beforeMarker(userAuthCard, "onClick={openReset}", /visibility\.resetPassword/);
  beforeMarker(userAuthCard, "onClick={generateResetLink}", /visibility\.(?:resetLink|resetLinkDisabled)/);
  beforeMarker(userAuthCard, "onClick={toggleAccount}", /visibility\.toggleAccount/);
  beforeMarker(userAuthCard, "onClick={revokeAll}", /visibility\.revokeSessions/);
  beforeMarker(userAuthCard, "revokeAccountSession(userId, session.id)", /visibility\.revokeSessions/, 800);
  assert.match(userAuthCard, /visibility\.resetLinkHint/);
  assert.match(userAuthCard, /visibility\.resetLinkDisabled/);
});

test("AC-1 邀请发送与重发统一走共享确认层并带确认令牌，一次性链接只显示一次", () => {
  // 账号邀请请求带确认令牌头，不再用二次验证令牌头裸调
  const sendInviteBlock = between(
    invitationsLib,
    "export async function sendAccountInvite(",
    "export async function revokeAccountInvitation(",
  );
  assert.match(sendInviteBlock, /export async function sendAccountInvite\([^)]*confirmToken/);
  assert.match(sendInviteBlock, /confirmHeaders\(confirmToken\)/);
  assert.doesNotMatch(sendInviteBlock, /reauthToken|x-reauth-token/);
  // invitations.ts 被 Node 纯函数测试直接导入，须用相对导入（与 subscriptions.ts 的 "./confirm.ts" 同口径；@/ 别名不被 Node 解析）。
  assert.match(invitationsLib, /import\s*\{[^}]*confirmHeaders[^}]*\}\s*from\s*"\.\/confirm\.ts"/);

  // 「账号邮箱与邀请」卡的发送邀请与重发都经共享确认层：kind account_invite、确认后带 token
  assert.match(accountEmailCard, /useWriteConfirm/);
  assert.match(accountEmailCard, /ActionConfirmDialog/);
  assert.match(accountEmailCard, /writer\.dialogProps/);
  assert.match(accountEmailCard, /kind:\s*"account_invite"/);
  assert.doesNotMatch(accountEmailCard, /sendAccountInvite\(\s*userId\s*\)/);
  const inviteCalls = [...accountEmailCard.matchAll(/sendAccountInvite\(/g)].length;
  const tokenInviteCalls = [...accountEmailCard.matchAll(/sendAccountInvite\([^)]*token[^)]*\)/g)].length;
  assert.ok(inviteCalls >= 1, "账号邮箱与邀请卡必须调用 sendAccountInvite");
  assert.equal(tokenInviteCalls, inviteCalls, "账号邀请请求必须带确认令牌");
  // 成功后刷新邀请记录与账号，结果区承载一次性链接与投递状态
  assert.match(accountEmailCard, /loadInvitations\(\)/);
  assert.match(accountEmailCard, /onAccountChanged\(\)/);
  assert.match(accountEmailCard, /InvitationLinkBox|InvitationDialog/);
  assert.doesNotMatch(accountEmailCard, /localStorage|sessionStorage/);
  assert.doesNotMatch(invitationDialog, /sendAccountInvite\(\s*targetId\s*\)/);

  // 「登录账号」卡重发邀请同样走共享确认层并带令牌
  assert.match(userAuthCard, /kind:\s*"account_invite"/);
  assert.match(userAuthCard, /inviteAccount\(userId,\s*token\)/);
  assert.match(userAuthCard, /inviteBox/);
  assert.match(userAuthCard, /setInviteBox\(null\)/);
  assert.match(userAuthCard, /const \[inviteBox, setInviteBox\] = useState/);
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);
});

test("AC-2 内部账号无生成重置链接按钮并说明；重置链接按投递状态分类且仅未投递显示一次性链接", () => {
  const expiresAt = new Date(Date.now() + 600 * 1000).toISOString();
  const link = "/reset-password#token=SENTINEL-RESET-LINK-138";
  const hintRegex = [/10\s*分钟/, /只能使用一次/, /重新生成/];

  const pending = classify(200, {
    ok: true,
    link,
    expires_at: expiresAt,
    delivered: true,
    email_channel_configured: true,
    delivery: { id: "del-138", status: "pending" },
  });
  assert.equal(pending.kind, "pending");
  assert.match(pending.statusText, /处理中/);
  assert.equal(pending.showLink, false, "投递处理中不显示一次性链接");
  assert.equal(pending.link, null);
  assert.equal(pending.expiresAt, expiresAt);
  assert.equal(pending.hint, null);

  const sending = classify(200, {
    ok: true,
    link,
    expires_at: expiresAt,
    delivered: true,
    delivery: { id: "del-138", status: "sending" },
  });
  assert.equal(sending.kind, "pending");
  assert.equal(sending.showLink, false);

  for (const body of [
    { ok: true, link, expires_at: expiresAt, delivered: true, delivery: { id: "del-138", status: "sent" } },
    { ok: true, link, expires_at: expiresAt, delivered: true },
  ]) {
    const sent = classify(200, body);
    assert.equal(sent.kind, "sent");
    assert.match(sent.statusText, /已发送/);
    assert.equal(sent.showLink, false, "已发送不显示一次性链接");
    assert.equal(sent.link, null);
    assert.equal(sent.expiresAt, expiresAt);
    assert.equal(sent.hint, null);
  }

  const mailFailed = classify(200, {
    ok: true,
    link,
    expires_at: expiresAt,
    delivered: true,
    delivery: { id: "del-138", status: "failed" },
  });
  assert.equal(mailFailed.kind, "undelivered");
  assert.match(mailFailed.statusText, /未投递/);
  assert.equal(mailFailed.showLink, true);
  assert.equal(mailFailed.link, link);
  for (const re of hintRegex) assert.match(mailFailed.hint ?? "", re);

  const noChannel = classify(200, {
    ok: true,
    link,
    expires_at: expiresAt,
    delivered: false,
    email_channel_configured: false,
  });
  assert.equal(noChannel.kind, "undelivered");
  assert.match(noChannel.statusText, /未投递/);
  assert.match(noChannel.statusText, /人工转发/);
  assert.equal(noChannel.showLink, true);
  assert.equal(noChannel.link, link);
  for (const re of hintRegex) assert.match(noChannel.hint ?? "", re);

  const legacyFailed = classify(502, {
    error: "reset_email_failed",
    detail: "重置链接邮件发送失败：SMTP 发送超时",
    link,
    expires_at: expiresAt,
    delivered: false,
  });
  assert.equal(legacyFailed.kind, "undelivered");
  assert.match(legacyFailed.statusText, /未投递/);
  assert.equal(legacyFailed.showLink, true);
  assert.equal(legacyFailed.link, link);
  assert.match(legacyFailed.detail ?? "", /SMTP 发送超时/);
  for (const re of hintRegex) assert.match(legacyFailed.hint ?? "", re);

  const notApplicable = classify(400, {
    error: "reset_not_applicable",
    message: "内部账号不提供自助找回，请由管理员重置密码或走单点登录。",
  });
  assert.equal(notApplicable.kind, "error");
  assert.match(notApplicable.statusText, /内部账号不提供自助找回/);
  assert.equal(notApplicable.showLink, false);
  assert.equal(notApplicable.link, null);
  assert.equal(notApplicable.hint, null);

  const forbidden = classify(403, { error: "forbidden", message: "当前账号无权执行该操作。" });
  assert.equal(forbidden.kind, "error");
  assert.match(forbidden.statusText, /无权/);
  assert.equal(forbidden.showLink, false);

  const bare502 = classify(502, { error: "bad_gateway" });
  assert.equal(bare502.kind, "error");
  assert.equal(bare502.showLink, false);
  assert.equal(bare502.link, null);

  // accounts.ts 读取 502 响应体并交给分类函数，不再把带链接的响应当普通错误丢弃
  const resetLinkFn = between(accountsLib, "export async function issueResetLink", "export async function revokeAccountSession");
  assert.match(resetLinkFn, /classifyResetLinkResult\(/);
  assert.match(resetLinkFn, /res\.status/);
  assert.match(resetLinkFn, /\.json\(\)/);
  assert.doesNotMatch(resetLinkFn, /throw new Error/);

  // 组件只消费分类结果：按 showLink 显示链接、展示状态与 10 分钟/一次性说明
  assert.match(userAuthCard, /resetLink\.showLink/);
  assert.match(userAuthCard, /resetLink\.statusText/);
  assert.match(userAuthCard, /resetLink\.hint/);
  assert.match(userAuthCard, /resetLink\.expiresAt|resetLink\.expires_at/);
  assert.doesNotMatch(userAuthCard, /resetLink\.delivered/);
  assert.doesNotMatch(userAuthCard, /未配置邮件渠道，请人工转发/);
});

test("AC-2 管理员重置密码走二次验证与确认卡，错误可读、成功强制改密提示且不回显密码", () => {
  assert.match(userAuthCard, /kind:\s*"account_reset_password"/);
  assert.match(userAuthCard, /reauth:\s*true/);
  assert.match(userAuthCard, /重置账号密码/);
  assert.match(userAuthCard, /resetAccountPassword\(userId,\s*next,\s*password,\s*token\)/);
  assert.match(userAuthCard, /下次登录必须改密/);
  assert.match(userAuthCard, /id="auth-reset-new"[\s\S]{0,200}?type="password"/);
  assert.match(userAuthCard, /id="auth-reset-confirm"[\s\S]{0,200}?type="password"/);
  assert.match(userAuthCard, /setResetNew\(""\)/);
  assert.match(userAuthCard, /setResetConfirm\(""\)/);
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);

  // 失败与 409 可读原因在确认卡内展示；取消只关闭不执行
  assert.match(actionDialog, /setError\(e instanceof Error \? e\.message : "执行失败"\)/);
  assert.match(actionDialog, /\{error\}/);
  assert.match(accountsLib, /typeof body\.message === "string" \? body\.message/);
  assert.match(writeConfirmHook, /if\s*\(!spec \|\| !preview\.confirm\?\.confirmable \|\| !preview\.token\)/);
  assert.match(writeConfirmHook, /if\s*\(spec\.reauth && !pwd\)/);
  const submitBlock = between(actionDialog, "const submit = async () => {", "const retryReload = async () => {");
  assert.match(submitBlock, /await onConfirm\(effectivePassword\)/);
  assert.match(actionDialog, /onClick=\{\(\) => onOpenChange\(false\)\}/);
});

test("AC-3 停用/启用与最后平台管理员：前端不预判、409 可读原因由后端返回并在确认卡展示", () => {
  assert.match(userAuthCard, /kind:\s*disabled \? "account_enable" : "account_disable"/);
  assert.match(userAuthCard, /disableAccount\(userId,\s*token\)/);
  assert.match(userAuthCard, /enableAccount\(userId,\s*token\)/);
  assert.match(userAuthCard, /不会自动恢复/);
  assert.doesNotMatch(userAuthCard, /last_platform_admin|active_platform_admin/);
  assert.doesNotMatch(userDetail, /last_platform_admin|active_platform_admin/);
  assert.doesNotMatch(writeActions, /last_platform_admin|active_platform_admin/);
  // 确认卡错误区展示后端可读消息（409 等非 2xx 的 message 经抛出错误进入确认卡）
  assert.match(actionDialog, /setError\(e instanceof Error \? e\.message : "执行失败"\)/);
  assert.match(actionDialog, /className="[^"]*text-warn[^"]*"[^>]*>\s*\{error\}/);
});

test("AC-4 会话列表字段、当前会话标记与单条/全部撤销接线", () => {
  for (const label of ["创建时间", "最近活动", "来源地址", "客户端", "当前会话"]) {
    assert.ok(userAuthCard.includes(label), "会话列表缺少字段或标记：" + label);
  }
  assert.match(userAuthCard, /revokeAccountSession\(userId,\s*session\.id\)/);
  assert.match(userAuthCard, /revokeAllAccountSessions\(userId\)/);
  assert.match(userAuthCard, /session\.is_current/);
  beforeMarker(userAuthCard, "onClick={revokeAll}", /visibility\.revokeSessions/);
  beforeMarker(userAuthCard, "revokeAccountSession(userId, session.id)", /visibility\.revokeSessions/, 800);
  // 单条/全部撤销先原地确认，取消不调用撤销接口
  assert.match(userAuthCard, /title:\s*"踢出该会话"/);
  assert.match(userAuthCard, /title:\s*"踢出全部会话"/);
});

test("AC-4 旧账号管理页与侧栏入口退场，对话不新增高敏感账号表单", () => {
  assert.doesNotMatch(appSource, /path="accounts"|path="\/accounts"/);
  assert.doesNotMatch(appSource, /import\s*\{[^}]*\bAccounts\b[^}]*\}/);
  assert.equal(existsSync(join(sourceRoot, "pages/Accounts.tsx")), false, "旧账号管理页应已退场");
  assert.doesNotMatch(sidebarSource, /to:\s*"\/accounts"/);
  assert.doesNotMatch(sidebarSource, /账号管理/);

  // 对话仍走既有六类账号生命周期表单与共享执行器；不新增开通/重置链接/会话撤销对话动作
  assert.match(writeActions, /inviteAccount\(target,\s*token\)/);
  assert.match(writeActions, /resetAccountPassword\(target,\s*newPassword,\s*ctx\.password,\s*token\)/);
  assert.doesNotMatch(writeActions, /issueResetLink|revokeAccountSession|revokeAllAccountSessions/);
  assert.doesNotMatch(chatFormOps, /plan_account_reset_link|plan_account_sessions|reset_link|revoke_session/);
});
