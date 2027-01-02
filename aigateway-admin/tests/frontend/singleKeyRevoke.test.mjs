import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #246：吊销一把密钥，立即生效（前端纯函数与页面/对话接线守卫）。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { keyStatusText, keyStatusHint, keyStatusTone } = await import("../../src/lib/keys.ts");
const { revocableRows } = await import("../../src/lib/batch.ts");
const { describeModelImpact, confirmCardReady } = await import("../../src/lib/impact.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

function assertSharedPlanConfirmWiring() {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /<ActionConfirmDialog/, "计划类吊销必须走共享确认卡");
  assert.match(dialog, /key=\{segmentKey\}/, "确认卡按段身份重挂载，状态不串段");
  assert.match(dialog, /<ChangeImpact changes=\{report\.changes\} impact=\{impact\} \/>/, "确认卡渲染共享影响面组件");
  assert.match(
    dialog,
    /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/,
    "敏感操作重新验证状态由计划响应驱动"
  );
  assert.match(dialog, /reauthForChange\(usableToken, password\)/, "二次验证凭证按计划令牌换取");
  assert.match(dialog, /applyChange\([\s\S]{0,160}?proof\s*\)/, "应用带二次验证凭证");
  assert.match(
    dialog,
    /if \(needReauth\) \{[\s\S]{0,160}?if \(!password\) return \{ ok: false, failure: "敏感操作需要输入当前密码再次验证。" \};/,
    "需要二次验证时未输入当前密码不得应用"
  );
  assert.match(
    dialog,
    /extraDisabled=\{!report\?\.ok \|\| !impact\?\.available \|\| !threeReady \|\| reason\.trim\(\)\.length === 0 \|\| !token \|\| !segmentReady\}/,
    "报告未通过、影响面不可用、三项不齐、缺原因或缺令牌时禁用确认"
  );
  assert.match(dialog, /onConfirm=\{runApply\}/, "确认提交才执行 runApply");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.ok(shared.includes("当前密码（敏感操作二次验证）"), "共享确认卡提供当前密码二次验证输入");
  assert.match(
    shared,
    /const submit = async \(\) => \{[\s\S]{0,200}?if \(running \|\| !confirm\?\.confirmable\) return;[\s\S]{0,120}?if \(reauth && !effectivePassword\) return;/,
    "共享确认卡在缺二次验证密码时拦截提交"
  );
  assert.match(
    shared,
    /onClick=\{\(\) => onOpenChange\(false\)\}[\s\S]{0,80}?取消/,
    "取消按钮只关闭确认卡"
  );
  assert.match(
    shared,
    /disabled=\{blocked\}[\s\S]{0,120}?onClick=\{\(\) => void submit\(\)\}/,
    "确认按钮受 blocked 门禁控制"
  );
  assert.match(shared, /\(reauth && !effectivePassword\)/, "未输入当前密码时确认按钮禁用");
}

test("AC-1 列表行内吊销与确认卡影响面接线：目标标识/主体/组织/调用数或算不出来/立即生效与不可恢复提示、已吊销无按钮", () => {
  const diff = readSource("components/app/ChangeDiff.tsx");
  // 目标标识：有前缀显示前缀加省略号（省略编号），无前缀显示编号（仅针对吊销分支，不复用其它操作分支）。
  assert.match(
    diff,
    /<span className="text-faint">吊销密钥 <\/span>\s*<b className="font-mono font-medium">\{item\.key_prefix \? item\.key_prefix \+ "…" : item\.id\}<\/b>/,
    "吊销目标标识按前缀或编号展示"
  );
  assert.ok(diff.includes("吊销密钥 "), "影响面写明吊销动作");
  assert.ok(diff.includes("（主体 "), "影响面展示对应主体");
  assert.ok(diff.includes("{item.subject_id}"), "主体取计划影响面的主体编号");
  assert.ok(diff.includes("所属组织 "), "影响面展示所属组织");
  assert.ok(diff.includes("{org.org_id}"), "所属组织取影响面组织清单");
  // 近 30 天调用数：算不出来明确提示，不显示 0 误导；真实 0 才显示 0。
  assert.match(diff, /impact\.calls === null \?/, "调用数是否算得出来按 null 判断");
  assert.ok(
    diff.includes("近 {impact.window_days} 天的调用数算不出来（没接用量库或读不了），只是少一个参考"),
    "算不出来必须有明确提示"
  );
  assert.ok(diff.includes("近 {impact.window_days} 天调用 "), "能算出来时展示近 N 天调用数");
  assert.ok(diff.includes("{impact.calls}"), "调用数展示真实数值");
  assert.equal(diff.includes("impact.calls ?? 0"), false, "不得把算不出来兜底成 0");
  // 立即认证失败、不可恢复、不需要重载提示；重复吊销说明不产生变化。
  assert.match(
    diff,
    /const revokingLive = impact\.key_ops\.some\(\(item\) => item\.op === "key\.revoke" && item\.enabled_before !== false\);/,
    "是否启用中吊销决定提示文案"
  );
  assert.ok(
    diff.includes("吊销后这把密钥立即认证失败，不需要重载。吊销不可逆，要恢复只能重新签发。"),
    "吊销提示含立即认证失败、无需重载与不可恢复"
  );
  assert.ok(
    diff.includes("已经是吊销状态，这次不产生变化"),
    "重复吊销提示不产生变化（#251 逐项文案为「已经是吊销状态，这次不产生变化」）"
  );

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /k\.status === "revoked" \? \(\s*<span[^>]*>已吊销<\/span>\s*\) :/s, "已吊销行只显示已吊销，不提供吊销按钮");
  assert.match(
    keysPage,
    /title: "吊销密钥 " \+ \(row\.key_prefix \? row\.key_prefix \+ "…" : row\.id\)/,
    "行内确认标题按前缀或编号展示目标"
  );
  assert.match(keysPage, /ops: \[\{ op: "key\.revoke", id: row\.id \}\]/, "列表行吊销产出单把 key.revoke");
  assert.ok(keysPage.includes("确认吊销"), "列表行内二次确认有确认吊销按钮");
  assert.match(keysPage, /onClick=\{\(\) => revoke\(k\)\}/, "行内确认后才进入统一确认卡");
  assert.match(keysPage, /onClick=\{\(\) => setConfirming\(null\)\}/, "行内取消只关闭原地确认");
  assert.match(keysPage, /onApplied=\{load\}/, "应用后刷新列表状态");
  assert.ok(keysPage.includes("<PlanApplyDialog"), "列表吊销走统一计划确认卡");

  assertSharedPlanConfirmWiring();

  // 纯函数：确认卡模型组一行把密钥变更归为身份库；状态文案与可吊销性。
  const modelLine = describeModelImpact(
    {
      available: true,
      model_groups: [],
      organizations: [{ org_id: "org-a" }],
      key_ops: [{ op: "key.revoke", id: "k-active", subject_id: "sub-1", enabled_before: true, key_prefix: "agw-test246-active" }],
      calls: 6,
    },
    [{ op: "key.revoke" }]
  );
  assert.match(modelLine, /不涉及（这份变更动的是身份库/);
  assert.equal(confirmCardReady("1 条——key.revoke k-active", modelLine, "不需要重载"), true);
  assert.equal(keyStatusText("revoked"), "已吊销");
  assert.equal(keyStatusHint("revoked"), "密钥已吊销");
  assert.equal(keyStatusTone.revoked, "off");

  const rows = [
    { id: "k-active", status: "active", enabled: true },
    { id: "k-expired", status: "expired", enabled: true },
    { id: "k-revoked", status: "revoked", enabled: false },
  ];
  assert.deepEqual(
    revocableRows(rows, new Set(["k-active", "k-expired", "k-revoked"])).map((row) => row.id),
    ["k-active"],
    "批量只取启用中（#251 C-1）：已过期与已吊销都在批量忽略；单把过期仍可吊销见 AC-3 行内与详情入口断言"
  );
});

test("AC-2 详情页与对话线同源：预填目标/共享确认卡/二次验证/两线同一操作结构", async () => {
  const outcome = await buildChatFormOutcome(
    "plan_key_revoke",
    { id: "k-active", key_prefix: "agw-test246-active" },
    {},
    deps
  );
  assert.deepEqual(outcome, {
    type: "pending",
    title: "对话表单：吊销密钥 k-active",
    ops: [{ op: "key.revoke", id: "k-active" }],
  });

  const keysPage = readSource("pages/Keys.tsx");
  const detailPage = readSource("pages/KeyDetail.tsx");
  assert.match(
    detailPage,
    /const label = key\.key_prefix \? key\.key_prefix \+ "…" : key\.id;/,
    "详情页标题按前缀或编号展示目标"
  );
  assert.match(
    detailPage,
    /title: "吊销密钥 " \+ label,[\s\S]{0,80}?ops: \[\{ op: "key\.revoke", id: key\.id \}\]/,
    "详情页吊销产出与列表一致的 key.revoke 与标题"
  );
  assert.match(detailPage, /disabled=\{!key\.enabled\}[\s\S]{0,60}?onClick=\{revoke\}/, "已吊销密钥详情页吊销按钮禁用");
  assert.ok(detailPage.includes("<PlanApplyDialog"), "详情页吊销走同一计划确认卡");
  assert.ok(detailPage.includes(": load}"), "详情页应用后刷新状态");
  assert.ok(detailPage.includes('op: "key.revoke"') && keysPage.includes('op: "key.revoke"'), "两入口同一操作");

  const agentPanel = readSource("components/app/AgentPanel.tsx");
  assert.ok(agentPanel.includes("buildChatFormOutcome"), "对话表单经 chatFormOps 归一");
  assert.match(
    agentPanel,
    /else if \(outcome\.type === "pending"\) \{\s*setPending\(\{\s*title: outcome\.title,\s*ops: outcome\.ops,\s*proposalId: outcome\.proposalId,\s*form: actionKind \? \{ kind: actionKind, values \} : undefined,\s*\}\);/s,
    "对话吊销表单打开同一计划确认卡而非直写"
  );
  assert.match(agentPanel, /<PlanApplyDialog/, "对话线复用共享 PlanApplyDialog");
  assert.ok(agentPanel.includes("ops={pending?.ops ?? null}"), "对话线把吊销操作交给共享确认卡");
  assert.ok(agentPanel.includes("form={pending?.form ?? null}"), "对话线把表单声明交给服务端校验");
  assert.ok(agentPanel.includes("onSecret="), "对话线保留一次性明文交接路径");

  const chatOps = readSource("lib/chatFormOps.ts");
  assert.ok(
    chatOps.includes('key_revoke: (ctx) => ({ ops: [{ op: "key.revoke", id: ctx.pick("id") }] })'),
    "对话表单产出与页面相同的 key.revoke 操作"
  );
  assert.ok(chatOps.includes('key_revoke: (ctx) => "对话表单：吊销密钥 " + ctx.pick("id")'), "对话确认标题含目标编号");

  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.ok(
    surface.includes("if (field.value !== undefined && field.value !== null) initial[field.name] = String(field.value);"),
    "对话表单必须把服务端预填的编号与脱敏前缀显示出来"
  );
  assert.ok(surface.includes("values[field.name]"), "控件值读取预填值");

  assertSharedPlanConfirmWiring();
});

test("AC-3 状态与可吊销性：已过期可吊销、已吊销显示已吊销且行内无按钮、不误伤其他密钥", () => {
  assert.equal(keyStatusText("active"), "启用中");
  assert.equal(keyStatusText("expired"), "已过期");
  assert.equal(keyStatusText("revoked"), "已吊销");
  assert.equal(keyStatusHint("expired"), "已过到期时间");
  assert.equal(keyStatusHint("revoked"), "密钥已吊销");
  assert.equal(keyStatusTone.expired, "off");
  assert.equal(keyStatusTone.revoked, "off");

  const rows = [
    { id: "k-active", status: "active", enabled: true },
    { id: "k-expired", status: "expired", enabled: true },
    { id: "k-revoked", status: "revoked", enabled: false },
  ];
  const selected = new Set(["k-active", "k-expired", "k-revoked"]);
  assert.deepEqual(
    revocableRows(rows, selected).map((row) => row.id),
    ["k-active"],
    "批量只取展示状态启用中（#251 C-1）：已过期与已吊销行都忽略；单把已过期仍可吊销由下方行内与详情入口断言保留"
  );

  const keysPage = readSource("pages/Keys.tsx");
  const revokedBranch = /k\.status === "revoked" \? \(\s*<span[^>]*>已吊销<\/span>\s*\) :/.exec(keysPage);
  assert.ok(revokedBranch, "已吊销行渲染固定文案分支");
  assert.equal(revokedBranch[0].replace("已吊销", "").includes("吊销"), false, "已吊销分支内不得出现吊销按钮");
  assert.equal(revokedBranch[0].includes("onClick"), false, "已吊销分支内不得有操作回调");
  assert.ok(keysPage.includes("keyStatusText(k.status)"), "列表状态徽标按统一状态文案展示");
  assert.match(keysPage, /title: "吊销密钥 " \+ \(row\.key_prefix \? row\.key_prefix \+ "…" : row\.id\)/, "过期密钥行仍可按前缀或编号吊销");

  const detailPage = readSource("pages/KeyDetail.tsx");
  assert.match(detailPage, /disabled=\{!key\.enabled\}[\s\S]{0,60}?onClick=\{revoke\}/, "已吊销密钥详情页按钮禁用；过期密钥 enabled 仍为真可吊销");
  assert.ok(detailPage.includes("keyStatusText(key.status)"), "详情页状态按统一状态文案展示");
});

test("AC-4 取消与二次验证门禁接线：取消只关闭不提交、未输入当前密码禁用确认", () => {
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}[\s\S]{0,80}?取消/, "取消按钮只调用 onOpenChange(false)");
  assert.match(shared, /const blocked =[\s\S]{0,300}?\(reauth && !effectivePassword\)[\s\S]{0,80}?Boolean\(extraDisabled\)/, "确认按钮在缺二次验证密码或额外禁用时不可用");
  assert.match(shared, /if \(reauth && !effectivePassword\) return;/, "提交函数本身也拦截缺密码提交");
  assert.match(shared, /onClick=\{\(\) => void submit\(\)\}/, "唯一提交入口是 submit");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.ok(dialog.includes("敏感操作（"), "二次验证提示说明敏感操作");
  assert.ok(dialog.includes("应用前要再次验证当前账号"), "二次验证提示说明应用前再次验证");
  assert.match(dialog, /proof = await reauthForChange\(usableToken, password\)/, "先验证当前密码再换取一次性凭证");
  assert.ok(
    dialog.includes('if (!usableToken) return { ok: false, failure: "这份计划不可确认：缺少变更令牌" };'),
    "缺少计划令牌不调用应用"
  );
  assert.match(
    dialog,
    /extraDisabled=\{!report\?\.ok \|\| !impact\?\.available \|\| !threeReady \|\| reason\.trim\(\)\.length === 0 \|\| !token \|\| !segmentReady\}/,
    "未填变更原因或状态未就绪时禁用确认"
  );
  assert.ok(dialog.includes("const result = await applyChange("), "应用只经 applyChange 执行");
  assert.equal((dialog.match(/applyChange\(/g) ?? []).length, 1, "确认卡只有一个落库调用点");
});
