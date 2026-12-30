import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

// 议题 #125：账号运维与立即备份的 ChatUI / 管理面双线测试（纯函数路由 + 前端接线约束）。
// 实现已存在，本文件为历史能力校准回归；做临时破坏变异时对应断言必须失败。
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
const accountDialog = readSource("components/app/AccountActionDialog.tsx");
const backupDialog = readSource("components/app/BackupConfirmDialog.tsx");
const userAuthCard = readSource("components/app/UserAuthCard.tsx");
const systemPage = readSource("pages/System.tsx");
const accountsLib = readSource("lib/accounts.ts");
const backupsLib = readSource("lib/backups.ts");
const chatFormOps = readSource("lib/chatFormOps.ts");

test("AC-1 前端六类账号表单路由到确认框并只在确认后调用既有账号接口", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_create", {
      login_name: " alice ",
      kind: "internal",
      role: "ops",
      display_name: " Alice ",
    }),
    {
      type: "accountAction",
      action: {
        kind: "create",
        loginName: "alice",
        accountKind: "internal",
        displayName: "Alice",
        role: "ops",
      },
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_create", { login_name: "bob" }),
    {
      type: "accountAction",
      action: {
        kind: "create",
        loginName: "bob",
        accountKind: "internal",
        displayName: "",
        role: "internal_readonly",
      },
    }
  );
  assert.deepEqual(
    (await buildChatFormOutcome("plan_account_create", { login_name: "ext", kind: "external" })).action,
    { kind: "create", loginName: "ext", accountKind: "external", displayName: "", role: undefined }
  );
  for (const [form, kind] of [
    ["plan_account_disable", "disable"],
    ["plan_account_enable", "enable"],
    ["plan_account_invite", "invite"],
    ["plan_account_reset_password", "reset_password"],
  ]) {
    assert.deepEqual(
      await buildChatFormOutcome(form, { id: " u-1 ", login_name: "alice" }),
      { type: "accountAction", action: { kind, id: "u-1", loginName: "alice" } },
      form
    );
  }
  assert.deepEqual(
    await buildChatFormOutcome("plan_account_role", { id: "u-1", login_name: "alice", role: "ops" }),
    { type: "accountAction", action: { kind: "role", id: "u-1", loginName: "alice", role: "ops" } }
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

  // 确认框统一走同一套账号接口；重置密码需管理员当前密码与新临时密码，并在结束后清空
  assert.match(accountDialog, /from "@\/lib\/accounts"/);
  for (const fn of [
    "createAccount",
    "disableAccount",
    "enableAccount",
    "setAccountRole",
    "inviteAccount",
    "resetAccountPassword",
  ]) {
    assert.match(accountDialog, new RegExp(`\\b${fn}\\(`), "确认框缺少调用：" + fn);
  }
  assert.match(accountDialog, /resetAccountPassword\(action\.id, tempPwd, adminPwd\)/);
  assert.match(accountDialog, /setAdminPassword\(""\);[\s\S]*?setNewPassword\(""\);[\s\S]*?setConfirmPassword\(""\);/);
  assert.match(accountDialog, /已重置 " \+ target \+ " 的密码/);
  const submitBlock = between(accountDialog, "const submit = async () => {", "return (");
  for (const fn of ["createAccount", "disableAccount", "enableAccount", "setAccountRole", "inviteAccount", "resetAccountPassword"]) {
    assert.ok(submitBlock.includes(fn + "("), "账号接口调用必须在确认提交后才发生：" + fn);
  }
  assert.match(accountDialog, /type="password"/);
  assert.doesNotMatch(accountDialog, /localStorage|sessionStorage/);

  // 页面路径与管理面共用同一套 /api/auth/accounts 接口
  assert.match(userAuthCard, /from "@\/lib\/accounts"/);
  for (const fn of [
    "createAccount",
    "disableAccount",
    "enableAccount",
    "setAccountRole",
    "inviteAccount",
    "resetAccountPassword",
  ]) {
    assert.match(accountsLib, new RegExp(`export async function ${fn}\\(`), "账号接口封装缺少：" + fn);
  }
  assert.match(accountsLib, /\/api\/auth\/accounts/);
  assert.match(agentPanel, /AccountActionDialog/);
  assert.match(agentPanel, /outcome\.type === "accountAction"[\s\S]*?setAccountAction\(outcome\.action\)/);
  assert.match(chatFormOps, /account_create: accountCreate/);
  assert.match(chatFormOps, /account_role: accountRole/);
});

test("AC-1 一次性邀请链接只在面板状态显示，不写入对话历史或页面储存", () => {
  // 面板只持久化会话编号，邀请链接只存在 invite 组件状态里，关闭即清空
  assert.match(agentPanel, /const \[invite, setInvite\] = useState<\{ loginName: string; url: string \} \| null>\(null\)/);
  assert.match(agentPanel, /onInvite=\{\(loginName, url\) => setInvite\(\{ loginName, url \}\)\}/);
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

  // 页面路径的邀请链接同样只在局部状态中显示，可关闭且不写浏览器存储
  assert.match(userAuthCard, /const \[inviteBox, setInviteBox\] = useState<\{ login_name: string; url: string \} \| null>\(null\)/);
  assert.match(userAuthCard, /setInviteBox\(null\)/);
  assert.doesNotMatch(userAuthCard, /localStorage|sessionStorage/);
  // 确认框只在成功后把邀请链接交给面板，不写对话消息
  assert.match(accountDialog, /onInvite\(res\.account\.login_name, window\.location\.origin \+ res\.invite\.link\)/);
  assert.doesNotMatch(accountDialog, /turns|setTurns|chatTurn/);
});

test("AC-2 立即备份表单确认框与系统页共用接口，确认后才调用且取消不调用", async () => {
  assert.deepEqual(await buildChatFormOutcome("plan_backup", {}), { type: "backup" });
  assert.match(agentPanel, /outcome\.type === "backup"[\s\S]*?setBackupOpen\(true\)/);
  assert.match(agentPanel, /<BackupConfirmDialog open=\{backupOpen\} onOpenChange=\{setBackupOpen\} \/>/);
  assert.match(backupDialog, /from "@\/lib\/backups"/);
  assert.match(backupsLib, /export async function createSystemBackup\(\)[\s\S]*?call\("\/api\/system\/backups", \{ method: "POST" \}\)/);

  const confirmBlock = between(backupDialog, "const confirm = async () => {", "return (");
  assert.match(confirmBlock, /createSystemBackup\(\)/);
  // 取消 / 关闭只关对话框，不触发备份；失败后可重试
  assert.match(backupDialog, /onClick=\{\(\) => onOpenChange\(false\)\}/);
  assert.match(backupDialog, /重试备份/);
  assert.match(backupDialog, /备份失败：\{error\}/);
  assert.match(backupDialog, /已生成备份/);
  assert.match(backupDialog, /result\.dirs/);
  assert.match(backupDialog, /result\.stores/);
  assert.match(backupDialog, /result\.bytes/);
  // 不提供网页恢复
  assert.doesNotMatch(backupDialog, /\/restore|createSystemRestore|restoreBackup\(/);
  assert.doesNotMatch(backupsLib, /\/restore/);
  assert.match(backupDialog, /恢复只在停机窗口用命令行 admin restore，本页不提供恢复/);

  // 系统信息页「数据库备份」卡与对话确认框共用同一接口
  assert.match(systemPage, /from "@\/lib\/backups"/);
  assert.match(systemPage, /const result = await createSystemBackup\(\)/);
  assert.match(systemPage, /已生成备份目录/);
  assert.doesNotMatch(systemPage, /\/restore|restoreBackup\(/);
});

test("AC-2 备份结果只展示摘要且不含凭据", () => {
  // 确认框只取报告里的目录名、目录数、库数与字节数，不渲染原始报告内容
  const resultBlock = between(backupDialog, "const report = res.report ?? {};", "setStep(\"done\")");
  for (const field of ["report.bundle", "report.dirs", "report.stores", "item.bytes"]) {
    assert.ok(resultBlock.includes(field), "备份结果摘要缺少字段：" + field);
  }
  assert.doesNotMatch(backupDialog, /password|secret|token|credential/i);
  assert.doesNotMatch(backupDialog, /localStorage|sessionStorage/);
  assert.doesNotMatch(systemPage, /localStorage|sessionStorage/);
});

test("AC-3 非平台管理员账号与备份入口按权限隐藏，敏感字段不落浏览器存储", () => {
  // 页面路径：账号卡按 account.read 显示、按 account.write 隐藏六类写入口
  assert.match(userAuthCard, /const canRead = can\("account\.read"\)/);
  assert.match(userAuthCard, /const canWrite = can\("account\.write"\)/);
  assert.match(userAuthCard, /if \(!canRead\)/);
  assert.match(userAuthCard, /当前角色没有 account\.read/);
  assert.match(userAuthCard, /\{canWrite \? \(\s*<div className="flex flex-wrap gap-1\.5">/);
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
  // 对话路径：备份只出确认表单，写表单由后端按动作裁剪；前端不持久化口令与邀请链接
  assert.doesNotMatch(agentPanel, /sessionStorage/);
  assert.doesNotMatch(accountDialog, /localStorage|sessionStorage/);
  assert.doesNotMatch(backupDialog, /localStorage|sessionStorage/);
  // 重置密码失败也清空输入状态，成功后不回显密码
  assert.match(accountDialog, /\} finally \{\s*setAdminPassword\(""\);\s*setNewPassword\(""\);\s*setConfirmPassword\(""\);?\s*\}/);
  assert.doesNotMatch(accountDialog, /setResult\([^)]*(?:adminPwd|tempPwd|newPassword)/);
});
