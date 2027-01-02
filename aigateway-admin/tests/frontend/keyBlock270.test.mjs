import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    // changeFormat.ts 只从 ProviderLogo / dictionary 取展示辅助；测试不渲染 React，给最小桩即可执行真实纯函数。
    if (specifier === "@/components/app/ProviderLogo" || /\/ProviderLogo(?:\.tsx?)?$/.test(specifier)) {
      return {
        url: "data:text/javascript,export function logoGlyphLabel(value) { return value; }",
        shortCircuit: true,
      };
    }
    if (specifier === "@/lib/dictionary" || /\/dictionary(?:\.ts)?$/.test(specifier)) {
      return {
        url: "data:text/javascript,export function dictionaryKindText(value) { return value; }",
        shortCircuit: true,
      };
    }
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #270：临时封禁与解封密钥（确认卡分支、差异文案、详情入口按状态启禁用、徽标与文案、对话表单）。
// 设计：docs/design/270-临时封禁与解封密钥.md；测试方案：docs/test/270-临时封禁与解封密钥.md。
// #250 统一状态映射与徽标：blocked 用 danger、revoked 用 off；#270 直接引用并验证可区分。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const keys = await import("../../src/lib/keys.ts");
const changeFormat = await import("../../src/components/app/changeFormat.ts");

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

/** 截取共享确认卡底部说明文案区域（<p className="text-[length:var(--text-caption)] text-faint">...</p>）。 */
function changeImpactFooter(source) {
  const match = /<p className="text-\[length:var\(--text-caption\)\] text-faint">([\s\S]*?)<\/p>/.exec(source);
  assert.ok(match, "ChangeImpact 应有底部说明文案段落");
  return match[1];
}

test("AC-1/AC-2 变更差异：操作名封禁/解封、字段封禁状态与值保持", () => {
  // 「密钥 封禁 / 密钥 解封」保持既有投影（操作名动词分别为封禁/解封，不误写为吊销）
  assert.equal(changeFormat.opLabels["key.block"].verb, "封禁");
  assert.equal(changeFormat.opLabels["key.unblock"].verb, "解封");
  assert.equal(changeFormat.operationLabel("key.block"), "密钥 封禁");
  assert.equal(changeFormat.operationLabel("key.unblock"), "密钥 解封");
  assert.equal(changeFormat.operationLabel("key.block").includes("吊销"), false);
  assert.equal(changeFormat.operationLabel("key.unblock").includes("吊销"), false);
  assert.equal(changeFormat.fieldLabel("blocked"), "封禁状态");
  assert.equal(changeFormat.formatValue("blocked", true, "key.block"), "已封禁");
  assert.equal(changeFormat.formatValue("blocked", false, "key.block"), "正常");
  assert.equal(changeFormat.formatValue("blocked", true, "key.unblock"), "已封禁");
  assert.equal(changeFormat.formatValue("blocked", false, "key.unblock"), "正常");

  const row = {
    id: "k-active",
    tenant_id: "t1",
    enabled: true,
    blocked: false,
    key_prefix: "agw-test270-active",
    user_id: "sub-1",
    organization_id: "org-a",
  };
  assert.deepEqual(
    changeFormat.changedFields(row, { ...row, blocked: true }, "key.block"),
    ["blocked"],
    "封禁差异只显示封禁状态"
  );
  assert.deepEqual(
    changeFormat.changedFields({ ...row, blocked: true }, row, "key.unblock"),
    ["blocked"],
    "解封差异只显示封禁状态"
  );
});

test("AC-1/AC-2 共享确认卡 ChangeImpact：封禁/解封独立分支与准确文案，不误入吊销分支，吊销分支文案保持", () => {
  const diff = readSource("components/app/ChangeDiff.tsx");

  // 独立的封禁/解封分支：按操作名区分并展示目标前缀或编号与主体
  assert.match(diff, /item\.op\s*===\s*"key\.block"/, "ChangeImpact 必须为 key.block 提供独立分支");
  assert.match(diff, /item\.op\s*===\s*"key\.unblock"/, "ChangeImpact 必须为 key.unblock 提供独立分支");
  assert.ok(diff.includes("封禁密钥 "), "封禁分支展示「封禁密钥」动作名");
  assert.ok(diff.includes("解封密钥 "), "解封分支展示「解封密钥」动作名");
  assert.match(
    diff,
    /(?:封禁密钥|解封密钥)[\s\S]{0,300}?(?:item\.key_prefix|\blabel\b|\btarget\b)/,
    "封禁/解封分支按前缀或编号展示目标"
  );
  assert.match(
    diff,
    /(?:封禁密钥|解封密钥)[\s\S]{0,600}?(?:subject_id|主体)/,
    "封禁/解封分支展示主体"
  );

  // 所属组织与调用数或「算不出来」沿用共享影响面段落
  assert.ok(diff.includes("所属组织 "), "影响面展示所属组织");
  assert.ok(diff.includes("{org.org_id}"), "所属组织取影响面组织清单");
  assert.match(diff, /impact\.calls === null \?/, "调用数是否算得出来按 null 判断");
  assert.ok(
    diff.includes("近 {impact.window_days} 天的调用数算不出来（没接用量库或读不了），只是少一个参考"),
    "算不出来必须有明确提示"
  );
  assert.ok(diff.includes("近 {impact.window_days} 天调用 "), "能算出来时展示近 N 天调用数");
  assert.ok(diff.includes("{impact.calls}"), "调用数展示真实数值");
  assert.equal(diff.includes("impact.calls ?? 0"), false, "不得把算不出来兜底成 0");

  // 底部说明：封禁与解封各自文案，且绑定到对应操作分支（不得落入吊销兜底）
  const footer = changeImpactFooter(diff);
  const blockCopy = "封禁后立即认证失败，不需要重载；保留密钥记录，可解封；不是吊销，吊销不可逆";
  const unblockCopy = "解封后按启用、到期与归属校验决定是否恢复可用（如已过期仍不可用），不需要重载";
  assert.ok(footer.includes(blockCopy), `封禁说明文案必须逐字一致：${blockCopy}`);
  assert.ok(footer.includes(unblockCopy), `解封说明文案必须逐字一致：${unblockCopy}`);
  function assertCopyBranch(copy, marker, label) {
    const direct = new RegExp(`${marker}[^?]{0,120}?\\?\\s*"${copy.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}"`);
    if (direct.test(footer)) return;
    const token = /([A-Za-z_$][\w$]*)\s*\?\s*\n?\s*"/.exec(footer.slice(footer.indexOf(copy) - 80, footer.indexOf(copy) + 2));
    assert.ok(token, `${label}说明必须有条件分支选择`);
    const name = token[1];
    assert.match(
      diff,
      new RegExp(`(?:const|let)\\s+${name}\\s*=[^;]*?(?:key\\.${marker}|${marker})`),
      `${label}说明按 ${marker} 分支选择，不落到吊销兜底（条件变量 ${name}）`
    );
  }
  assertCopyBranch(blockCopy, "block", "封禁");
  assertCopyBranch(unblockCopy, "unblock", "解封");

  // 吊销既有分支文案与语义强度保持原文
  const revokeCopy = "吊销后这把密钥立即认证失败，不需要重载。吊销不可逆，要恢复只能重新签发。";
  const alreadyRevokedCopy = "这把密钥已经是吊销状态，这次不产生变化。";
  assert.ok(footer.includes(revokeCopy), `吊销说明必须保持原文：${revokeCopy}`);
  assert.ok(footer.includes(alreadyRevokedCopy), `重复吊销说明必须保持原文：${alreadyRevokedCopy}`);
  assert.match(
    diff,
    /const revokingLive = impact\.key_ops\.some\(\(item\) => item\.op === "key\.revoke" && item\.enabled_before !== false\);/,
    "吊销是否启用中决定提示文案"
  );
  assert.match(
    diff,
    /<span className="text-faint">吊销密钥 <\/span>\s*<b className="font-mono font-medium">\{item\.key_prefix \? item\.key_prefix \+ "…" : item\.id\}<\/b>/,
    "吊销分支目标标识保持原文"
  );
  assert.match(
    footer,
    /(?:revokingLive|key\.revoke)[^?]{0,80}\?\s*\n?\s*"吊销后这把密钥立即认证失败，不需要重载。吊销不可逆，要恢复只能重新签发。/,
    "吊销说明仍绑定在 key.revoke / revokingLive 分支"
  );
  // 封禁/解封分支不能让吊销专属文案成为其选项：吊销兜底只在非封禁/解封时进入
  const fallbackIndex = footer.search(/这把密钥已经是吊销状态，这次不产生变化。/);
  const blockIndex = footer.indexOf(blockCopy);
  const unblockIndex = footer.indexOf(unblockCopy);
  assert.ok(blockIndex >= 0 && unblockIndex >= 0 && fallbackIndex >= 0);
  assert.ok(
    blockIndex < fallbackIndex && unblockIndex < fallbackIndex,
    "封禁/解封说明位于吊销兜底之前，按条件先命中"
  );
});

test("AC-1/AC-2 对话 key_block / key_unblock 表单：动作语义与标题与页面同源", async () => {
  const block = await buildChatFormOutcome("plan_key_block", { id: "k-active" }, {}, deps);
  assert.deepEqual(block, {
    type: "pending",
    title: "对话表单：封禁密钥 k-active",
    ops: [{ op: "key.block", id: "k-active" }],
  });
  const unblock = await buildChatFormOutcome("plan_key_unblock", { id: "k-blocked" }, {}, deps);
  assert.deepEqual(unblock, {
    type: "pending",
    title: "对话表单：解封密钥 k-blocked",
    ops: [{ op: "key.unblock", id: "k-blocked" }],
  });

  const chatOps = readSource("lib/chatFormOps.ts");
  assert.ok(chatOps.includes('key_block: (ctx) => "对话表单：封禁密钥 " + ctx.pick("id")'), "对话封禁标题");
  assert.ok(chatOps.includes('key_unblock: (ctx) => "对话表单：解封密钥 " + ctx.pick("id")'), "对话解封标题");
  assert.ok(chatOps.includes('key_block: identityIdOnly("key.block")'), "对话封禁产出 key.block");
  assert.ok(chatOps.includes('key_unblock: identityIdOnly("key.unblock")'), "对话解封产出 key.unblock");
});

test("AC-1/AC-3 徽标与状态文案：blocked 用 danger、revoked 用 off，列表/详情/对话同一文案", () => {
  assert.equal(keys.keyStatusText("active"), "启用中");
  assert.equal(keys.keyStatusText("blocked"), "已封禁");
  assert.equal(keys.keyStatusText("revoked"), "已吊销");
  assert.equal(keys.keyStatusHint("blocked"), "已临时封禁，解封后恢复");
  assert.equal(keys.keyStatusHint("revoked"), "密钥已吊销");
  assert.equal(keys.keyStatusTone.blocked, "danger", "已封禁徽标用 danger（#250 映射）");
  assert.equal(keys.keyStatusTone.revoked, "off", "已吊销徽标用 off（#250 映射）");
  assert.notEqual(
    keys.keyStatusTone.blocked,
    keys.keyStatusTone.revoked,
    "封禁与吊销徽标必须可区分"
  );

  const badge = readSource("components/app/StatusBadge.tsx");
  assert.match(badge, /danger/, "StatusBadge 支持 danger 色调");
  assert.match(
    badge,
    /danger:[\s\S]{0,200}?text-destructive[\s\S]{0,200}?bg-destructive|danger:[\s\S]{0,200}?bg-destructive[\s\S]{0,200}?text-destructive/,
    "danger 色调使用 destructive 样式（#250 映射）"
  );

  // 列表与详情共用同一状态文案与色调映射（对话 list_keys 的 status_text 由后端测试守卫同一文案）
  const keysPage = readSource("pages/Keys.tsx");
  assert.ok(keysPage.includes("keyStatusText(k.status)"), "列表状态文案取共享映射");
  assert.match(keysPage, /keyStatusTone\[k\.status\]/, "列表徽标色调取共享映射");
  const detailPage = readSource("pages/KeyDetail.tsx");
  assert.ok(detailPage.includes("keyStatusText(key.status)"), "详情状态文案取共享映射");
  assert.match(detailPage, /keyStatusTone\[key\.status\]/, "详情徽标色调取共享映射");
});

test("AC-3 详情页入口按状态启禁用：仅 active 可封禁、仅 blocked 可解封，其余禁用并说明原因", () => {
  // 列表不加封禁/解封入口，不做批量
  const keysPage = readSource("pages/Keys.tsx");
  for (const marker of ["key.block", "key.unblock", "toggleBlocked", "解除封禁", "封禁密钥"]) {
    assert.equal(keysPage.includes(marker), false, `列表页不得加入封禁/解封入口：${marker}`);
  }
  for (const file of ["components/app/BatchActionBar.tsx", "lib/batch.ts"]) {
    const source = readSource(file);
    assert.equal(source.includes("key.block"), false, `${file} 不得加入批量封禁`);
    assert.equal(source.includes("key.unblock"), false, `${file} 不得加入批量解封`);
  }
  const detailPage = readSource("pages/KeyDetail.tsx");

  // AC-4：无写权限或绑定范围外账号看不到封禁/解封入口（写入口按 key.write 与 canManageKey 显隐）。
  // #251 合入 main 后 KeyDetail 组参改为 key.organization_id || key.org_id 回退（由 #251 的
  // batchKeyRevoke251 断言强制回退写法）；这里允许可选回退，保持语义强度：
  // 仍要求 canWrite = can("key.write") && canManageKey(...) 存在且组参首项为 organization_id。
  assert.match(
    detailPage,
    /const canWrite = can\("key\.write"\) && canManageKey\(permissions, key\.organization_id(?:\s*\|\|\s*key\.org_id)?, key\.team_id\);/,
    "详情写入口按 key.write 与绑定范围显隐（兼容 #251 organization_id || org_id 回退）"
  );
  assert.match(
    detailPage,
    /canWrite \? \([\s\S]{0,1400}?toggleBlocked/,
    "封禁/解封入口位于 canWrite 分支内，无写权限不可见"
  );

  // 旧的错误条件：只按 !key.enabled 禁用封禁/解封按钮（已过期、归属链停用仍可点，违规）
  assert.equal(
    /disabled=\{!key\.enabled\}[\s\S]{0,80}?onClick=\{toggleBlocked\}/.test(detailPage),
    false,
    "封禁/解封按钮不得只按 !key.enabled 禁用"
  );

  // 按读侧状态：active 才可封禁、blocked 才可解封（已吊销带封禁标记时 status=revoked，不提供解封）
  const statusLogic = detailPage + "\n" + readSource("lib/keys.ts");
  assert.match(statusLogic, /key\.status\s*===\s*"active"/, "封禁入口按读侧状态 active 判定");
  assert.match(statusLogic, /key\.status\s*===\s*"blocked"/, "解封入口按读侧状态 blocked 判定");
  assert.ok(detailPage.includes("解除封禁"), "已封禁显示「解除封禁」");
  assert.ok(detailPage.includes("封禁"), "启用中显示「封禁」");

  // 按钮禁用条件必须绑定状态/可操作判定，而不是启用标志
  assert.match(
    detailPage,
    /disabled=\{(?![^}]*!key\.enabled)[^}]*(?:status|block|Block|can|Can|allow|Allow)[^}]*\}[^>]{0,240}?onClick=\{toggleBlocked\}/,
    "封禁/解封按钮禁用条件按状态/可操作判定"
  );

  // 其余状态禁用并说明原因（已吊销、已过期、已停用等不可封禁或解封；已吊销带封禁标记不提供解封）
  assert.match(
    statusLogic,
    /(?:不可封禁|不能封禁|不可解封|不能解封)/,
    "禁用封禁/解封时必须给出可读原因"
  );
  assert.match(
    statusLogic,
    /已吊销/,
    "已吊销状态（含带封禁标记）必须说明不能封禁或解封"
  );
  assert.match(
    statusLogic,
    /(?:已过期|已停用|keyStatusText\(key\.status\)|keyStatusHint\(key\.status\))/,
    "其余不可用状态按状态文案说明原因"
  );
  assert.match(
    detailPage,
    /(?:title=\{|aria-label=\{|\{[^}]{0,40}(?:Hint|Reason|hint|reason|Disabled|disabled|Blocked|blocked)[^}]{0,40}\})/,
    "禁用原因要渲染在按钮提示或可见说明中"
  );

});
