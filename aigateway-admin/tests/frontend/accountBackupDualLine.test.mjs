import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #125：账号运维与立即备份的 ChatUI / 管理面双线测试（纯函数路由 + 前端接线约束）。
// #235 统一确认层合并后：对话六类账号与立即备份统一产出 confirm 动作描述符，
// 经 AgentPanel 的 useWriteConfirm + ActionConfirmDialog + lib/writeActions.ts 执行，
// 写接口先预览取 X-Confirm-Token 后调用；原有 AC-1/AC-2/AC-3 覆盖意图不变。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (relativePath) => readFileSync(join(sourceRoot, relativePath), "utf8");

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, "找不到片段起点：" + startMarker);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, "找不到片段终点：" + endMarker);
  return source.slice(start, end);
}

const agentPanel = readSource("components/app/AgentPanel.tsx");
const actionDialog = readSource("components/app/ActionConfirmDialog.tsx");
const writeActions = readSource("lib/writeActions.ts");
const userAuthCard = readSource("components/app/UserAuthCard.tsx");
const systemPage = readSource("pages/System.tsx");
const accountsLib = readSource("lib/accounts.ts");
const backupsLib = readSource("lib/backups.ts");
const chatFormOps = readSource("lib/chatFormOps.ts");

const ACCOUNT_FNS = [
  "createAccount",
  "disableAccount",
  "enableAccount",
  "setAccountRole",
  "inviteAccount",
  "resetAccountPassword",
];

test("AC-1 前端六类账号表单路由到确认框并只在确认后调用既有账号接口", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_create", {
      login_name: " alice ",
      kind: "internal",
      role: "ops",
      display_name: " Alice ",
    }),
    {
      type: "confirm",
      title: "确认创建账号",
      action: {
        kind: "account_create",
        target: "alice",
        params: {
          login_name: "alice",
          kind: "internal",
          display_name: "Alice",
          invite: true,
          role: "ops",
        },
      },
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_create", { login_name: "bob" }),
    {
      type: "confirm",
      title: "确认创建账号",
      action: {
        kind: "account_create",
        target: "bob",
        params: { login_name: "bob", kind: "internal", display_name: "", invite: true, role: "internal_readonly" },
      },
    }
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_account_create", { login_name: "ext", kind: "external" })).action,
    {
      kind: "account_create",
      target: "ext",
      params: { login_name: "ext", kind: "external", display_name: "", invite: true },
    }
  );
  for (const [form, kind, title] of [
    ["plan_account_disable", "account_disable", "确认停用账号"],
    ["plan_account_enable", "account_enable", "确认启用账号"],
    ["plan_account_invite", "account_invite", "确认重发邀请"],
  ]) {
    assert.deepEqual(
      await buildChatFormOutcome(form, { id: " u-1 ", login_name: "alice" }),
      { type: "confirm", title, action: { kind, target: "u-1", params: {} } },
      form
    );
  }
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_reset_password", { id: " u-1 ", login_name: "alice" }),
    {
      type: "confirm",
      title: "确认重置账号密码",
      action: { kind: "account_reset_password", target: "u-1", params: {} },
      reauth: true,
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_role", { id: "u-1", login_name: "alice", role: "ops" }),
    {
      type: "confirm",
      title: "确认修改账号角色",
      action: { kind: "account_role", target: "u-1", params: { role: "ops" } },
    }
  );
  assert.deepEqual(await buildChatFormOutcome("plan_account_create", {}), {
    type: "notice",
    text: "要给登录名",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_account_disable", {}), {
    type: "notice",
    text: "要给账号编号",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_account_role", { id: "u-1" }), {
    type: "notice",
    text: "要给账号编号与新角色",
  });

  // 统一确认执行器只在确认后调用同一套账号接口；写接口带确认令牌
  assert.match(writeActions, /from "@\/lib\/accounts"/);
  for (const fn of ACCOUNT_FNS) {
    assert.match(writeActions, new RegExp(`\\b${fn}\\(`), "统一确认执行器缺少调用：" + fn);
  }
  for (const fn of ACCOUNT_FNS) {
    assert.match(accountsLib, new RegExp(`export async function ${fn}\\(`), "账号接口封装缺少：" + fn);
  }
  assert.match(accountsLib, /\/api\/auth\/accounts/);
  assert.match(writeActions, /resetAccountPassword\(target, newPassword, ctx\.password, token\)/);
  assert.match(writeActions, /已重置 " \+ target \+ " 的密码/);
  assert.match(writeActions, /createAccount\(\s*\{/);

  // 对话经共享确认卡执行：只在 submit 中调用 onConfirm；重置密码收集当前密码与新临时密码（输入框 password、结束清空）
  assert.match(agentPanel, /import \{ ActionConfirmDialog \} from "@\/components\/app\/ActionConfirmDialog"/);
  assert.match(agentPanel, /import \{ executeConfirmAction \} from "@\/lib\/writeActions"/);
  assert.match(agentPanel, /outcome\.type === "confirm"[\s\S]*?executeConfirmAction\(action,/);
  assert.match(agentPanel, /<ActionConfirmDialog \{\.\.\.writer\.dialogProps\}/);
  const submitBlock = between(actionDialog, "const submit = async () => {", "const retryReload = async () => {");
  assert.match(submitBlock, /await onConfirm\(effectivePassword\)/, "确认动作只应在确认提交时调用 onConfirm");
  assert.match(actionDialog, /type="password"/);
  assert.match(agentPanel, /id="chat-reset-new-password"[\s\S]{0,200}type="password"/);
  assert.match(agentPanel, /id="chat-reset-confirm-password"[\s\S]{0,200}type="password"/);
  const resetFn = between(agentPanel, "const resetPasswordInputs = () => {", "const handleConfirmResult");
  assert.match(resetFn, /setResetNew\(""\)/);
  assert.match(resetFn, /setResetConfirm\(""\)/);
  assert.match(agentPanel, /if \(kind === "account_reset_password"\) resetPasswordInputs\(\)/);
  assert.match(agentPanel, /action\.kind === "account_reset_password"[\s\S]{0,120}resetPasswordInputs\(\)/);
  assert.doesNotMatch(actionDialog, /localStorage|sessionStorage/);
  assert.doesNotMatch(agentPanel, /sessionStorage/);

  // 页面路径与管理面共用同一套 /api/auth/accounts 接口与共享确认卡
  assert.match(userAuthCard, /from "@\/lib\/accounts"/);
  assert.match(userAuthCard, /useWriteConfirm/);
  assert.match(userAuthCard, /ActionConfirmDialog/);
  for (const fn of ACCOUNT_FNS) {
    assert.match(userAuthCard, new RegExp(`\\b${fn}\\(`), "页面账号卡缺少调用：" + fn);
  }
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);
  assert.match(chatFormOps, /account_create: accountCreate/);
  assert.match(chatFormOps, /account_role: accountRole/);
});

test("AC-1 一次性邀请链接只在面板状态显示，不写入对话历史或页面储存", () => {
  // 面板只持久化会话编号，邀请链接只存在 invite 组件状态里，关闭即清空
  assert.match(agentPanel, /const \[invite, setInvite\] = useState<\{ loginName: string; url: string \} \| null>\(null\)/);
  assert.match(agentPanel, /const inviteInfo = result\.data\?\.invite as \{ loginName: string; url: string \} \| undefined/);
  assert.match(agentPanel, /if \(inviteInfo\) setInvite\(inviteInfo\)/);
  assert.match(agentPanel, /onClick=\{\(\) => setInvite\(null\)\}/);
  assert.match(agentPanel, /一次性邀请链接，只显示这一次/);
  assert.doesNotMatch(agentPanel, /sessionStorage/);
  const localStorageCalls = [...agentPanel.matchAll(/window\.localStorage\.setItem\(([^)]*)\)/g)];
  assert.equal(localStorageCalls.length, 1, "面板只能写入会话编号到 localStorage");
  assert.equal(localStorageCalls[0][1], "STORAGE_KEY, id");
  assert.doesNotMatch(agentPanel, /localStorage\.setItem\([^)]*(invite|url|password)/i);
  // 对话历史只保存纯文本消息，不保存邀请链接或密码
  assert.match(agentPanel, /setTurns\(messages\.map\(\(message\) => \(\{ role: message\.role, text: message\.content/);
  assert.doesNotMatch(agentPanel, /turns[^\n]*invite/i);
  assert.doesNotMatch(agentPanel, /setTurns\([^)]*url/);

  // 邀请链接由统一确认执行器只放进结果 data（面板状态承接），不写对话消息或浏览器存储
  assert.match(writeActions, /url: window\.location\.origin \+ res\.invite\.link/);
  assert.match(writeActions, /data: inviteData\(res\)/);
  assert.doesNotMatch(writeActions, /localStorage|sessionStorage|turns|setTurns/);

  // 页面路径的邀请链接同样只在局部状态中显示，可关闭且不写浏览器存储
  assert.match(userAuthCard, /const \[inviteBox, setInviteBox\] = useState<\{ login_name: string; url: string \} \| null>\(null\)/);
  assert.match(userAuthCard, /setInviteBox\(null\)/);
  assert.match(userAuthCard, /setInviteBox\(\{ login_name: invite\.loginName, url: invite\.url \}\)/);
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);
});

test("AC-2 立即备份表单确认框与系统页共用接口，确认后才调用且取消不调用", async () => {
  assert.deepEqual(await buildChatFormOutcome("plan_backup", {}), {
    type: "confirm",
    title: "确认立即备份",
    action: { kind: "backup", target: "backups", params: {} },
  });
  assert.match(agentPanel, /outcome\.type === "confirm"[\s\S]*?executeConfirmAction\(action,/);
  assert.match(agentPanel, /<ActionConfirmDialog \{\.\.\.writer\.dialogProps\}/);
  assert.match(writeActions, /from "@\/lib\/backups"/);
  assert.match(writeActions, /createSystemBackup\(token\)/);
  assert.match(writeActions, /已生成备份 " \+ bundle/);
  assert.match(backupsLib, /export async function createSystemBackup\(confirmToken\?: string\)/);
  assert.match(backupsLib, /call\("\/api\/system\/backups", \{[\s\S]*?headers: confirmHeaders\(confirmToken\)/);

  // 取消 / 关闭只关对话框，不触发 onConfirm；失败时在确认卡内展示原因，不需要重载的操作不出现重试重载入口
  const submitBlock = between(actionDialog, "const submit = async () => {", "const retryReload = async () => {");
  assert.match(submitBlock, /await onConfirm\(effectivePassword\)/);
  assert.match(actionDialog, /onOpenChange\(next\)/);
  assert.match(actionDialog, /result && !result\.ok[\s\S]*?result\.failure \?\? result\.message \?\? "执行失败"/);
  assert.match(actionDialog, /reloadFailedOf\(result\)/);
  assert.match(actionDialog, /onRetryReload/);
  // 不提供网页恢复
  assert.doesNotMatch(writeActions, /\/restore|createSystemRestore|restoreBackup\(/);
  assert.doesNotMatch(backupsLib, /\/restore/);
  assert.match(systemPage, /恢复只在停机窗口用命令行 admin restore，本页不提供恢复/);

  // 系统信息页「数据库备份」卡与对话确认卡共用同一接口与共享确认卡
  assert.match(systemPage, /from "@\/lib\/backups"/);
  assert.match(systemPage, /useWriteConfirm/);
  assert.match(systemPage, /ActionConfirmDialog/);
  assert.match(systemPage, /const result = await createSystemBackup\(token\)/);
  assert.match(systemPage, /已生成备份目录 " \+ result\.report\.bundle/);
  assert.doesNotMatch(systemPage, /\/restore|restoreBackup\(/);
});

test("AC-2 备份结果只展示摘要且不含凭据", () => {
  // 对话与系统页只展示备份目录名摘要（不渲染原始报告/凭据/快照内容）
  assert.match(writeActions, /const bundle = res\.report\?\.bundle/);
  assert.match(writeActions, /message: bundle \? "已生成备份 " \+ bundle : "备份完成"/);
  assert.match(systemPage, /result\.report\.bundle \? "已生成备份目录 " \+ result\.report\.bundle : "备份完成"/);
  const backupCase = between(writeActions, 'case "backup": {', "case \"account_create\"");
  assert.doesNotMatch(backupCase, /password|secret|credential/i);
  assert.doesNotMatch(backupCase, /localStorage|sessionStorage/);
  assert.doesNotMatch(systemPage, /localStorage|sessionStorage/);
  assert.doesNotMatch(agentPanel, /localStorage\.setItem\([^)]*(backup|password|invite)/i);
});

test("AC-3 非平台管理员账号与备份入口按权限隐藏，敏感字段不落浏览器存储", () => {
  // 页面路径：账号卡按 account.read 显示、按 account.write 隐藏六类写入口
  assert.match(userAuthCard, /const canRead = can\("account\.read"\)/);
  assert.match(userAuthCard, /const canWrite = can\("account\.write"\)/);
  // #138：无 account.read 时整块不渲染（不再输出占位卡与占位文案），写入口仍按 account.write 门控
  assert.match(userAuthCard, /if \(!canRead\)\s*\{?\s*return null/);
  assert.doesNotMatch(userAuthCard, /当前角色没有 account\.read/);
  assert.match(userAuthCard, /\{canWrite \? \(/);
  assert.match(userAuthCard, /改角色/);
  assert.match(userAuthCard, /重发邀请/);
  assert.match(userAuthCard, /重置密码/);
  assert.match(userAuthCard, /停用登录账号/);
  assert.match(userAuthCard, /启用登录账号/);
  assert.match(userAuthCard, /开通登录账号/);
  // 系统页：立即备份按钮按 ops.run 启用，无权限时显示说明
  assert.match(systemPage, /const canWrite = can\("ops\.run"\)/);
  assert.match(systemPage, /disabled=\{!canWrite \|\| busy\}/);
  assert.match(systemPage, /需要 ops\.run 权限（平台超管）/);
  // 对话路径：备份只出确认描述符，写表单由后端按动作裁剪；前端不持久化口令与邀请链接
  assert.doesNotMatch(agentPanel, /sessionStorage/);
  assert.doesNotMatch(actionDialog, /localStorage|sessionStorage/);
  assert.doesNotMatch(writeActions, /localStorage|sessionStorage/);
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);
  assert.doesNotMatch(systemPage, /localStorage|sessionStorage/);
  // 重置密码表单使用 password 输入，结束时清空输入状态，成功后不回显密码
  assert.match(agentPanel, /const resetPasswordInputs = \(\) => \{[\s\S]*?setResetNew\(""\);[\s\S]*?setResetConfirm\(""\);[\s\S]*?\};/);
  assert.match(agentPanel, /if \(kind === "account_reset_password"\) resetPasswordInputs\(\)/);
  assert.match(writeActions, /已重置 " \+ target \+ " 的密码并撤销其全部会话；对方下次登录必须改密/);
  assert.doesNotMatch(writeActions, /setResult\([^)]*(?:adminPwd|tempPwd|newPassword)/);
});
