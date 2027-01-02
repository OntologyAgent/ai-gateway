import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #146：登记 Agent、管理 Agent 密钥、花费与隔离（页面纯函数与源码接线）。
// 设计：docs/design/146-登记Agent与密钥隔离.md。
// 本文件只放测试与断言，不改实现。新增纯函数契约见各用例注释。
const identity = await import("../../src/lib/identity.ts");
const keysLib = await import("../../src/lib/keys.ts");
const playgroundTrace = await import("../../src/lib/playgroundTrace.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exported(mod, name, moduleLabel) {
  const value = mod[name];
  assert.equal(
    typeof value,
    "function",
    `${moduleLabel} 尚未导出纯函数 ${name}（#146 设计契约，供页面与测试共用）`,
  );
  return value;
}

function assertCanWriteGated(source, marker, label) {
  const index = source.indexOf(marker);
  assert.ok(index >= 0, `未找到 ${label}`);
  const derived = /const\s+(\w+)\s*=\s*canWrite\b/.exec(source);
  const gate = derived ? `(?:canWrite|${derived[1]})` : "canWrite";
  const before = source.slice(Math.max(0, index - 600), index);
  assert.match(
    before,
    new RegExp(`${gate}\\s*(?:\\?|&&)`),
    `${label} 必须在 canWrite 条件内渲染`,
  );
}

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

// ── AC-1 表单规则、两线一致与入口门控 ───────────────────────────────────────

test("AC-1 Agent 表单规则与错误提示：编号/名称规则、重复编号按修改提示", () => {
  // 契约：lib/identity.ts 导出 validateAgentForm({ id, name }) → { id?, name? }
  const validateAgentForm = exported(identity, "validateAgentForm", "src/lib/identity.ts");
  assert.deepEqual(validateAgentForm({ id: "agent-1", name: "客服机器人" }), {});
  assert.deepEqual(validateAgentForm({ id: " agent_1 ", name: "  " }), {}, "去首尾空白后合法");
  assert.deepEqual(validateAgentForm({ id: "a".repeat(64), name: "名".repeat(64) }), {}, "64 边界合法");
  assert.deepEqual(validateAgentForm({ id: "a-b_9", name: "😀".repeat(64) }), {}, "名称按字符数算");

  for (const bad of ["", "Agent-1", "agent 1", "agent/1", "代理", "a".repeat(65)]) {
    assert.deepEqual(
      validateAgentForm({ id: bad, name: "ok" }),
      { id: "Agent 编号只能用小写字母、数字、- 和 _，最长 64 个字符" },
      `非法编号应报可读提示：${bad}`,
    );
  }
  assert.deepEqual(
    validateAgentForm({ id: "agent-1", name: "名".repeat(65) }),
    { name: "名称最长 64 个字" },
  );
  assert.deepEqual(
    validateAgentForm({ id: "bad id", name: "名".repeat(65) }),
    { id: "Agent 编号只能用小写字母、数字、- 和 _，最长 64 个字符", name: "名称最长 64 个字" },
    "两个字段同时非法时都要提示",
  );

  const sheet = readSource("components/app/AgentFormSheet.tsx");
  assert.match(sheet, /validateAgentForm\(/, "AgentFormSheet 必须复用 validateAgentForm，两线校验口径一致");
  assert.ok(
    sheet.includes("编号已登记时按修改处理，不会新建重复 Agent"),
    "新建表单帮助文字必须写明重复编号按修改处理",
  );
  assert.ok(sheet.includes("编号建好后不可改"), "编辑时仍提示编号不可改");
  assert.match(sheet, /disabled=\{editing\}/, "编辑已有 Agent 时编号输入禁用");
  assert.match(sheet, /op: "agent\.upsert"/);
  assert.match(sheet, /enabled:\s*editing\s*\?\s*agent\.enabled\s*:\s*true/, "新建默认启用");
  assert.match(sheet, /kill_switch:\s*editing\s*\?\s*agent\.kill_switch\s*:\s*false/, "新建默认未隔离");
});

test("AC-1 两线 Agent 登记/停用/启用/隔离/恢复产出同一组操作", async () => {
  const created = await buildChatFormOutcome(
    "plan_agent_upsert",
    { id: "agent-1", name: "客服机器人", enabled: "true", kill_switch: "false" },
    {},
    deps,
  );
  assert.equal(created.type, "pending");
  assert.deepEqual(created.ops, [
    { op: "agent.upsert", id: "agent-1", name: "客服机器人", enabled: true, kill_switch: false },
  ]);
  const isolated = await buildChatFormOutcome(
    "plan_agent_upsert",
    { id: "agent-1", name: "客服机器人", enabled: "true", kill_switch: "true" },
    {},
    deps,
  );
  assert.equal(isolated.type, "pending");
  assert.equal(isolated.ops[0].op, "agent.upsert");
  assert.equal(isolated.ops[0].kill_switch, true);
  assert.deepEqual((await buildChatFormOutcome("plan_agent_disable", { id: "agent-1" }, {}, deps)).ops, [
    { op: "agent.disable", id: "agent-1" },
  ]);
  assert.deepEqual((await buildChatFormOutcome("plan_agent_enable", { id: "agent-1" }, {}, deps)).ops, [
    { op: "agent.enable", id: "agent-1" },
  ]);

  const agents = readSource("pages/Agents.tsx");
  for (const marker of ['op: "agent.disable"', 'op: "agent.enable"', 'op: "agent.upsert"']) {
    assert.ok(agents.includes(marker), `Agent 列表页缺操作 ${marker}`);
  }
  const missing = await buildChatFormOutcome("plan_agent_disable", { id: "" }, {}, deps);
  assert.equal(missing.type, "notice", "缺编号在对话表单给提示，不产出操作");
  const column = readSource("components/app/AgentPanel.tsx");
  assert.match(column, /validateForm\(actionKind, values\)/, "对话 Agent 表单提交前走服务端统一校验（编号/名称规则）");
});

test("AC-1 无 identity.write 账号 Agent 列表隐藏勾选列与批量条，错误态走共享映射", () => {
  const agents = readSource("pages/Agents.tsx");
  assert.match(agents, /const canWrite = can\("identity\.write"\)/, "Agent 写权限来自 identity.write");
  assertCanWriteGated(agents, "<BatchActionBar", "批量停用/启用条");
  assertCanWriteGated(agents, 'aria-label="全选 Agent"', "表头全选复选框");
  assertCanWriteGated(agents, 'aria-label={"选择 Agent " + agent.id}', "行选择复选框");
  assertCanWriteGated(agents, "新建 Agent", "新建 Agent 按钮");
  assert.ok(agents.includes("identityErrorText("), "Agent 列表错误态使用共享错误文案映射");
  const detail = readSource("pages/AgentDetail.tsx");
  assert.ok(detail.includes("identityErrorText("), "Agent 详情错误态使用共享错误文案映射");
  assert.match(detail, /\.code\b/, "错误态读取错误 code 再映射");

  const handled = typeof identity.identityErrorText === "function" ? identity.identityErrorText : null;
  assert.ok(handled, "lib/identity.ts 需导出 identityErrorText");
  const mapped = handled("agent_not_found");
  assert.ok(Array.isArray(mapped) && mapped.length === 2, "agent_not_found 必须有可读映射 [标题, 怎么办]");
  const [title, description] = mapped;
  assert.ok(title.includes("未找到") && title.includes("Agent"), `标题应为未找到该 Agent：${title}`);
  assert.match(description, /不存在|无权|权限/, `描述应说明不存在或无权：${description}`);
  assert.notEqual(title, "agent_not_found");
});

// ── AC-2 隔离/停用/恢复的文案与派生展示 ───────────────────────────────────

test("AC-2 页面文案：Agent 列表说明、列头、可用数派生与确认卡提示", () => {
  const listAvailable = exported(identity, "agentListAvailableKeyCount", "src/lib/identity.ts");
  assert.equal(listAvailable({ enabled: true, kill_switch: false, enabled_key_count: 3 }), 3);
  assert.equal(listAvailable({ enabled: false, kill_switch: false, enabled_key_count: 3 }), 0, "停用时可用数 0");
  assert.equal(listAvailable({ enabled: true, kill_switch: true, enabled_key_count: 3 }), 0, "隔离时可用数 0");
  assert.equal(listAvailable({ enabled: false, kill_switch: true, enabled_key_count: 3 }), 0);
  assert.equal(listAvailable({ enabled: true, kill_switch: false, enabled_key_count: 0 }), 0);

  const agents = readSource("pages/Agents.tsx");
  assert.equal(agents.includes("重载网关后生效"), false, "页面不得再写「重载网关后生效」");
  assert.ok(
    agents.includes("停用或隔离后名下密钥立即认证失败，不需要重载网关"),
    "页面说明必须写明立即认证失败、不需要重载网关",
  );
  assert.ok(agents.includes("密钥数（可用/合计）"), "列表列头改为「密钥数（可用/合计）」");
  assert.ok(agents.includes("agentListAvailableKeyCount(agent)"), "列表可用数按 enabled/kill_switch 派生");
  assert.match(agents, /\/\s*\{agent\.key_count\}/, "合计仍展示 key_count");

  const changeDiff = readSource("components/app/ChangeDiff.tsx");
  assert.ok(
    changeDiff.includes("Agent 的停用或隔离立即影响名下密钥认证，不删除密钥，不需要重载网关"),
    "确认卡 Agent 变更说明必须写明立即影响认证、不删密钥、不需重载",
  );
  assert.match(changeDiff, /agent\./, "确认卡按 agent. 前缀选用 Agent 提示");
});

test("AC-2 密钥状态文案三处同步：agent_disabled 为「Agent 已停用或已隔离」", () => {
  assert.equal(keysLib.keyStatusLabel.agent_disabled, "Agent 已停用或已隔离");
  assert.equal(keysLib.keyStatusText("agent_disabled"), "Agent 已停用或已隔离");
  assert.equal(playgroundTrace.REJECTION_REASON_LABELS.agent_disabled, "Agent 已停用或已隔离");
  assert.ok(
    playgroundTrace.rejectionReasonText("agent_disabled").includes("Agent 已停用或已隔离"),
    "playground 拒绝原因文案同步",
  );
  const toolsSource = readFileSync(
    new URL("../../server/chat/tools.py", import.meta.url),
    "utf8",
  );
  assert.ok(
    toolsSource.includes('"agent_disabled": "Agent 已停用或已隔离"'),
    "server/chat/tools.py 的 STATUS_TEXT 必须与前端同一文案",
  );
});

test("AC-2 Agent 详情名下密钥派生状态与指标「当前可用密钥」", () => {
  // 契约：lib/keys.ts 导出 agentKeyStatusText(key, agent) 与 agentAvailableKeyCount(keys, agent)
  const keyStatus = exported(keysLib, "agentKeyStatusText", "src/lib/keys.ts");
  const availableCount = exported(keysLib, "agentAvailableKeyCount", "src/lib/keys.ts");
  const activeAgent = { enabled: true, kill_switch: false };
  const disabledAgent = { enabled: false, kill_switch: false };
  const isolatedAgent = { enabled: true, kill_switch: true };
  const bothAgent = { enabled: false, kill_switch: true };
  const usable = { enabled: true, status: "active" };
  const offKey = { enabled: false, status: "revoked" };
  const expiredKey = { enabled: true, status: "expired" };
  const agentDisabledKey = { enabled: true, status: "agent_disabled" };

  assert.equal(keyStatus(usable, activeAgent), "启用中");
  assert.equal(keyStatus(offKey, activeAgent), "已停用", "密钥自身未启用优先显示已停用");
  assert.equal(keyStatus(offKey, isolatedAgent), "已停用", "密钥自身未启用仍优先显示已停用");
  assert.equal(keyStatus(agentDisabledKey, isolatedAgent), "因 Agent 隔离不可用");
  assert.equal(keyStatus(agentDisabledKey, disabledAgent), "因 Agent 停用不可用");
  assert.equal(keyStatus(expiredKey, activeAgent), "已过期", "其余沿用既有状态文案");
  assert.equal(keyStatus(agentDisabledKey, bothAgent), "因 Agent 隔离不可用", "同时隔离与停用按隔离展示");

  assert.equal(availableCount([usable, offKey, expiredKey], activeAgent), 1);
  assert.equal(availableCount([usable, agentDisabledKey], isolatedAgent), 0, "隔离 Agent 当前可用密钥为 0");
  assert.equal(availableCount([usable, agentDisabledKey], disabledAgent), 0, "停用 Agent 当前可用密钥为 0");
  assert.equal(availableCount([agentDisabledKey], bothAgent), 0);
  assert.equal(availableCount([], activeAgent), 0);

  const detail = readSource("pages/AgentDetail.tsx");
  assert.match(detail, /fetchKeys\(\s*\{\s*agent\s*:\s*id/, "详情名下密钥改读 /api/keys?agent=<id>");
  // #250：Agent 详情内嵌密钥状态展示与页面/对话共用同一文案与色调映射
  assert.match(detail, /keyStatusTone\[key\.status\]/, "名下密钥徽标共用 keyStatusTone[key.status]");
  assert.match(detail, /keyStatusText\(key\.status\)/, "名下密钥文案共用 keyStatusText(key.status)");
  assert.match(detail, /agentAvailableKeyCount\(/, "指标按派生为 active 的密钥计数");
  assert.ok(detail.includes("当前可用密钥"), "指标卡改名为「当前可用密钥」");
  assert.equal(detail.includes('label="启用中密钥"'), false, "不再用只数密钥自身启用的旧指标");
});

test("AC-2 Agent 详情接线：估算口径非账单、趋势、配额、时间线与错误态", () => {
  const detail = readSource("pages/AgentDetail.tsx");
  assert.ok(detail.includes("估算口径，非账单"), "本月估算花费必须标注估算口径、非账单");
  assert.ok(detail.includes("未计价令牌"), "估算卡体现未计价令牌");
  assert.ok(detail.includes("data.usage.requests"), "展示调用次数");
  assert.ok(detail.includes("data.usage.unpriced_tokens"), "展示未计价令牌数");
  assert.ok(detail.includes("formatMicrosAmount"), "花费按估算金额格式化");
  assert.match(detail, /<EntityUsageTrend\s+kind="agent"/, "保留 Agent 近 7 天趋势");
  assert.match(detail, /<EntityQuotaCard[\s\S]{0,300}?kind:\s*"agent"/, "保留 Agent 配额卡");
  assert.match(detail, /can\("quota\.write"\)/, "配额写入口按 quota.write 独立门控");
  assert.match(detail, /<IdentityTimeline\s+events=\{data\.timeline\}/, "保留活动时间线");
  const errorState = detail.indexOf('kind="error"');
  const detailUse = detail.indexOf("const { agent } = data");
  assert.ok(errorState >= 0 && errorState < detailUse, "错误态先于详情渲染，不渲染空详情");
  assert.match(detail, /identityErrorText\(/, "详情错误态使用共享映射");
});

// ── AC-4 签发约束与权限边界 ────────────────────────────────────────────────

test("AC-4 签发密钥 Agent 选择契约：选项文案、平台超管选择、失败退回手填", () => {
  // 契约：lib/identity.ts 导出 agentKeyOptionLabel(agent) 与 agentPickerMode(scope, loadFailed)
  const optionLabel = exported(identity, "agentKeyOptionLabel", "src/lib/identity.ts");
  const pickerMode = exported(identity, "agentPickerMode", "src/lib/identity.ts");

  const active = optionLabel({ id: "agent-on", name: "客服机器人", enabled: true, kill_switch: false });
  assert.ok(active.includes("客服机器人") && active.includes("agent-on"), "选项显示名称与编号");
  assert.ok(active.includes("启用中"), `启用 Agent 标注启用中：${active}`);
  assert.equal(active.includes("不可签发"), false);
  const unnamed = optionLabel({ id: "agent-no-name", name: "", enabled: true, kill_switch: false });
  assert.ok(unnamed.includes("agent-no-name") && unnamed.includes("启用中"));

  const disabled = optionLabel({ id: "agent-off", name: "停用机器人", enabled: false, kill_switch: false });
  assert.ok(disabled.includes("停用机器人") && disabled.includes("agent-off"));
  assert.ok(disabled.includes("已停用，不可签发"), `停用 Agent 标注不可签发：${disabled}`);
  const isolated = optionLabel({ id: "agent-iso", name: "隔离机器人", enabled: true, kill_switch: true });
  assert.ok(isolated.includes("隔离机器人") && isolated.includes("agent-iso"));
  assert.ok(isolated.includes("已隔离，不可签发"), `隔离 Agent 标注不可签发：${isolated}`);

  assert.equal(pickerMode("tenant", false), "select", "平台超管（scope=tenant）读取 Agent 清单给选择器");
  assert.equal(pickerMode("tenant", true), "input", "Agent 清单读取失败退回手填输入");
  assert.equal(pickerMode("org", false), "input", "绑定组织管理员保持手填编号");
  assert.equal(pickerMode("org", true), "input");
  assert.equal(pickerMode(null, false), "input");
  assert.equal(pickerMode(undefined, false), "input");

  const sheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(sheet, /usePermissions/, "读取当前账号权限范围（scope）");
  assert.match(sheet, /fetchAgents\(/, "平台超管读取已登记 Agent 清单");
  assert.match(sheet, /agentPickerMode\(/, "按 scope 与读取结果选择选择器或手填");
  assert.match(sheet, /agentKeyOptionLabel\(/, "选项显示名称、编号与状态");
  const agentIdMarkers = sheet.split('id="key-agent"').length - 1;
  assert.ok(agentIdMarkers >= 2, "保留 key-agent 标识：选择器与手填回退各一处");
  assert.match(sheet, /<select[\s\S]{0,400}?id="key-agent"/, "选择模式渲染下拉选择已登记 Agent");
  assert.equal(/disabled=\{[^}]*kill_switch/.test(sheet), false, "停用/隔离 Agent 仍可选中，不在表单提前拦");
  assert.equal(/disabled=\{[^}]*agent\.enabled/.test(sheet), false, "停用 Agent 仍可选中，由预览拒绝");
  assert.match(
    sheet,
    /if\s*\(\s*!agentId\.trim\(\)\s*\)\s*next\.agent\s*=\s*next\.agent\s*\?\?\s*"要填一个 Agent 编号"/,
    "提交校验只拦空编号；停用/隔离的 Agent 由预览/应用拒绝，不在表单提前拦",
  );
});

test("AC-4 对话 propose_key_create 保持手填与平铺字段，无 Agent/密钥写权限无签发入口", async () => {
  const agentOutcome = await buildChatFormOutcome(
    "plan_key_create",
    { agent_id: "agent-on", organization_id: "org-a" },
    {},
    deps,
  );
  assert.equal(agentOutcome.type, "pending");
  assert.deepEqual(agentOutcome.ops[0], {
    op: "key.create",
    agent_id: "agent-on",
    organization_id: "org-a",
  });
  const chatForm = readFileSync(new URL("../../server/chat/forms/config_forms.py", import.meta.url), "utf8");
  assert.match(chatForm, /_field\("agent_id", "Agent 编号（Agent 密钥）", placeholder="agent-1"\)/, "对话表单 Agent 编号保持平铺手填字段");
  assert.equal(/agent_id[^\n]*options/.test(chatForm), false, "对话表单不新增 Agent 可选列表字段");

  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\)/, "签发入口按 key.write 门控");
  assertCanWriteGated(keysPage, "签发 Key", "签发 Key 按钮");
  assertCanWriteGated(keysPage, "签发服务账号", "签发服务账号按钮");
});

test("AC-3 Agent 详情写入口按 identity.write 门控且不渲染凭据明文", () => {
  const detail = readSource("pages/AgentDetail.tsx");
  assert.match(detail, /const canWrite = can\("identity\.write"\)/, "Agent 管理写入口按 identity.write 门控");
  const gateStart = detail.indexOf("canWrite ?");
  assert.ok(gateStart >= 0, "详情写按钮需按 canWrite 门控");
  const gateEnd = detail.indexOf(") : null}", gateStart);
  assert.ok(gateEnd > gateStart, "详情写按钮门控块需完整闭合");
  const gated = detail.slice(gateStart, gateEnd);
  for (const label of ["编辑 Agent", "隔离", "停用"]) {
    assert.ok(gated.includes(label), `写按钮「${label}」必须在 identity.write 门控块内`);
  }
  for (const source of [detail, readSource("pages/Agents.tsx")]) {
    assert.equal(source.includes("key_hash"), false, "Agent 页面不得渲染密钥哈希字段");
  }
});
