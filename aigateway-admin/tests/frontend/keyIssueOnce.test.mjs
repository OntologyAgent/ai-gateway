import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #244：签发一把密钥，明文只拿到一次（前端纯函数与源码接线）。
// React 组件不在本进程渲染；行为与截图由测试方案的人工验收/浏览器步骤覆盖。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { keyCreateOp, fmtTime, fmtTimeShort, keyStatusText } = await import("../../src/lib/keys.ts");

let changesModule = {};
try {
  const raw = readFileSync(new URL("../../src/lib/changes.ts", import.meta.url), "utf8")
    .replaceAll("import.meta.env", "({})");
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  changesModule = await import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
} catch {
  changesModule = {};
}

let playgroundHandoffModule = {};
try {
  playgroundHandoffModule = await import("../../src/lib/playgroundHandoff.ts");
} catch {
  playgroundHandoffModule = {};
}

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

function futureStamp(daysFromNow) {
  const date = new Date(Date.now() + daysFromNow * 24 * 3600 * 1000);
  return date.toISOString().slice(0, 19) + "Z";
}

test("AC-1 KeyFormSheet 主体与组织联动、启用过滤、组织随主体带出且不可单独选择", () => {
  const sheet = readSource("components/app/KeyFormSheet.tsx");

  // 归属类型四选一：个人 / 团队成员 / 团队服务账号 / Agent
  assert.match(sheet, /GRANT_TYPES:\s*GrantType\[\]\s*=\s*\["personal",\s*"team_member",\s*"service_account",\s*"agent"\]/);
  for (const label of ["个人密钥", "团队成员密钥", "团队服务账号", "Agent 密钥"]) {
    assert.ok(sheet.includes(label), `缺少归属类型标签：${label}`);
  }

  // 只列出启用中的用户、团队、项目与组织（#101 Q6：个人/Agent/团队成员选项按归属类型与可见启用范围限定，
  // 不再直接把全量 enabledOrgs 暴露给表单；语义强度保持为「只列启用且范围内」）
  assert.match(sheet, /fetchUsers\(\{\s*status:\s*"active"\s*\}\)/);
  assert.match(sheet, /userPayload\.users\.filter\(\(user\)\s*=>\s*user\.enabled\)/);
  assert.match(sheet, /teamPayload\.teams\.filter\(\(team\)\s*=>\s*team\.enabled\)/);
  assert.match(sheet, /projectPayload\.projects\.filter\(\(project\)\s*=>\s*project\.enabled\)/);
  assert.match(sheet, /keyFormOrgOptions\(permissions,\s*orgs\)/, "启用组织选项按管理范围限定（#101 Q6）");
  assert.match(sheet, /keyFormUserOptions\(permissions,\s*grantType,/, "用户选项按归属类型与可见启用范围限定（#101 Q6）");
  assert.doesNotMatch(sheet, /enabledOrgs\.map\(/, "不得直接渲染全量启用组织（#101 Q6）");

  // 个人：组织选项只能来自所选用户已加入的组织，未选用户或无组织时禁用；单一组织自动带出
  assert.match(sheet, /const userOrgOptions\s*=\s*\(selectedUser\?\.org_ids\s*\?\?\s*\[\]\)\.map/);
  assert.match(sheet, /setOrganizationId\(nextUser\s*&&\s*nextUser\.org_ids\.length\s*===\s*1\s*\?\s*nextUser\.org_ids\[0\]\s*:\s*""\)/);
  assert.match(sheet, /disabled=\{!selectedUser \|\| userOrgOptions\.length === 0\}/);
  assert.match(sheet, /userOrgOptions\.map\(\(org\)\s*=>/);
  assert.match(sheet, /该用户还没有加入任何组织/);
  assert.match(sheet, /要选一个用户所属的组织/);

  // 团队成员：团队限定为该用户已加入的启用团队；团队带出组织并禁用组织选择；独立团队才要求选组织
  assert.match(
    sheet,
    /grantType === "team_member"[\s\S]{0,140}?teams\.filter\(\(team\)\s*=>\s*\(selectedUser \? selectedUser\.team_ids\.includes\(team\.id\) : false\)\)/
  );
  assert.match(sheet, /const teamOrgId\s*=\s*selectedTeam\?\.organization_id\s*\?\?\s*""/);
  assert.match(sheet, /const effectiveOrgId\s*=\s*teamOrgId \|\| organizationId/);
  assert.match(sheet, /setOrganizationId\(nextTeam\?\.organization_id\s*\?\?\s*""\)/);
  assert.match(sheet, /value=\{effectiveOrgId\}/);
  assert.match(sheet, /disabled=\{Boolean\(teamOrgId\)\}/);
  assert.match(sheet, /团队已归属组织，密钥自动继承该组织。/);
  assert.match(sheet, /团队没有归属组织（独立团队），要选一个启用中的组织给密钥归属。/);
  assert.match(sheet, /只能选该用户已加入的启用团队/);

  // 服务账号：必须选团队、无用户下拉；Agent：填 Agent 编号并从启用组织里选组织
  assert.match(sheet, /服务账号必须选一个团队/);
  assert.match(sheet, /label=\{labelOf\("agent_id", "Agent 编号"\)\}/);
  assert.match(sheet, /要填一个 Agent 编号/);
  assert.match(sheet, /要选一个组织/);
  // 旧主体模型字段不再出现在签发抽屉
  assert.equal(sheet.includes("key-subject"), false, "签发抽屉不应回退到旧主体选择");
  assert.equal(sheet.includes("subject_id"), false, "签发抽屉不应提交旧 subject_id");
});

test("AC-1 KeyFormSheet 校验与提交：失败停在表单、字段映射、别名超长、到期门控", () => {
  const sheet = readSource("components/app/KeyFormSheet.tsx");

  // 提交前调用服务端同一份校验，并逐字段映射错误
  assert.match(sheet, /const checked = await validateForm\("key_create", values\)/);
  for (const mapping of [
    "next.user = mapped.user_id",
    "next.team = mapped.team_id",
    "next.organization = mapped.organization_id",
    "next.agent = mapped.agent_id",
    "next.project = mapped.project_id",
    "next.application = mapped.application_id",
    "next.tool = mapped.tool_id",
    "next.note = mapped.note",
    "next.expires = mapped.expires_at",
  ]) {
    assert.ok(sheet.includes(mapping), `缺少字段错误映射：${mapping}`);
  }

  // 跨库归属关系规则
  for (const needle of [
    "要选一个启用中的用户",
    "该用户还没有加入任何组织",
    "要选一个用户所属的组织",
    "要选一个团队",
    "只能选该用户已加入的启用团队",
    "服务账号必须选一个团队",
    "要填一个 Agent 编号",
    "要选一个组织",
    "项目必须属于已选团队",
  ]) {
    assert.ok(sheet.includes(needle), `缺少签发校验提示：${needle}`);
  }
  assert.match(sheet, /if \(project !== fixedProjectId && !teamProjects\.some\(\(item\) => item\.id === project\)\)/);
  assert.match(sheet, /if \(trimmedAlias\.length > 128\) next\.keyAlias = "密钥别名最长 128 字"/);

  // 有错误或新模型未就绪时不发 onSubmit；值传给共享计划/确认卡
  assert.match(sheet, /if \(Object\.keys\(next\)\.length > 0 \|\| !op\) return;/);
  assert.match(sheet, /onSubmit\(\[op\], \{ kind: "key_create", values \}\)/);

  // 到期时间：网关没看到列就收不到、不提交；确认按钮在探测未完成或旧库时禁用
  assert.match(sheet, /expires_at: expirySupported === true \? expiresAt\.trim\(\) : ""/);
  assert.match(sheet, /if \(expiresAt && expirySupported === true\) op\.expires_at = expiresAt\.trim\(\)/);
  assert.match(sheet, /disabled=\{expirySupported === null \|\| newModel !== true\}/);
  assert.match(sheet, /disabled=\{expirySupported !== true\}/);
  assert.match(sheet, /expirySupported === false\s*\?/);

  // 纯函数：keyCreateOp 只带非空可选项，服务账号/别名/可用模型/到期按入参产出
  const expires = futureStamp(30);
  assert.deepEqual(
    keyCreateOp({
      user_id: "sub-a",
      team_id: "tm-a",
      organization_id: "org-a",
      project_id: "p-a",
      application_id: "app-a",
      tool_id: "tool-a",
      expires_at: expires,
      note: "备注",
      key_alias: "别名",
      allowed_models: ["m-alpha", "m-beta"],
    }),
    {
      op: "key.create",
      user_id: "sub-a",
      team_id: "tm-a",
      organization_id: "org-a",
      project_id: "p-a",
      application_id: "app-a",
      tool_id: "tool-a",
      expires_at: expires,
      note: "备注",
      key_alias: "别名",
      allowed_models: ["m-alpha", "m-beta"],
    }
  );
  assert.deepEqual(keyCreateOp({ team_id: "tm-a", service_account: true, organization_id: "org-a" }), {
    op: "key.create",
    team_id: "tm-a",
    organization_id: "org-a",
    service_account: true,
  });
  assert.deepEqual(keyCreateOp({ user_id: "sub-a" }), { op: "key.create", user_id: "sub-a" });
});

test("AC-1 页面签发接线：一次性明文卡提示/复制/关闭清空且不落浏览器存储", () => {
  const keysPage = readSource("pages/Keys.tsx");
  const card = readSource("components/app/OneTimeKeyCard.tsx");
  const handoff = readSource("lib/playgroundHandoff.ts");

  // 明文只放在页面组件状态里，关闭明文卡即清空；只有签发流程才接明文回调
  assert.match(keysPage, /const \[issued, setIssued\] = useState<\{ secret: string; label: string \} \| null>\(null\)/);
  assert.match(keysPage, /onSecret=\{pending\?\.issuing \? \(secret\) => setIssued\(\{ secret, label: pending\.label \}\) : undefined\}/);
  assert.match(keysPage, /<OneTimeKeyCard issued=\{issued\} onClose=\{\(\) => setIssued\(null\)\} \/>/);

  // 明文卡：明确「只显示这一次/关掉找不回」，可复制，关闭/复制并关闭都清空
  assert.match(card, /密钥已签发/);
  assert.match(card, /明文只显示这一次，关掉就找不回。/);
  assert.match(card, /复制密钥/);
  assert.match(card, /复制并关闭/);
  assert.match(card, /navigator\.clipboard\.writeText\(text\)/);
  assert.match(card, /if \(!open\) onClose\(\);/);
  assert.match(card, /onClick=\{\(\) => void copy\("secret"\)\.then\(onClose\)\}/);
  assert.match(card, /库只存哈希|库里只存哈希/);
  assert.match(card, /setPlaygroundHandoffKey\(issued\.secret\)/);
  assert.match(card, /navigate\("\/playground"\)/);

  // 明文卡、密钥页与 Playground 交接不写浏览器持久存储、不进 URL
  for (const [name, source] of [
    ["Keys.tsx", keysPage],
    ["OneTimeKeyCard.tsx", card],
    ["playgroundHandoff.ts", handoff],
  ]) {
    assert.equal(source.includes("localStorage"), false, `${name} 不得写入 localStorage`);
    assert.equal(source.includes("sessionStorage"), false, `${name} 不得写入 sessionStorage`);
    assert.equal(source.includes("indexedDB"), false, `${name} 不得写入 indexedDB`);
  }
  assert.equal(handoff.includes("location"), false, "Playground 明文交接不得进 URL");

  // 内存交接只取一次
  const setKey = playgroundHandoffModule.setPlaygroundHandoffKey;
  const takeKey = playgroundHandoffModule.takePlaygroundHandoffKey;
  assert.equal(typeof setKey, "function");
  assert.equal(typeof takeKey, "function");
  setKey("sentinel-244-handoff");
  assert.equal(takeKey(), "sentinel-244-handoff");
  assert.equal(takeKey(), null, "内存交接取出后即清空");
});

test("AC-1 密钥列表与详情展示前缀、主体、组织、创建时间与启用中", () => {
  const keysPage = readSource("pages/Keys.tsx");
  const detail = readSource("pages/KeyDetail.tsx");

  assert.equal(keyStatusText("active"), "启用中");
  assert.match(keysPage, /k\.key_prefix\}\s*…/);
  assert.match(keysPage, /fmtTimeShort\(k\.created_at\)/);
  assert.match(keysPage, /keyStatusText\(k\.status\)/);
  assert.match(keysPage, /keyTypeText\(keyTypeOf\(k\)\)/);
  assert.match(keysPage, /k\.organization_id/);
  assert.match(keysPage, /k\.user_id/);
  assert.match(keysPage, /k\.team_id/);
  assert.match(keysPage, /k\.agent_id/);

  for (const label of ["基本信息", "别名", "备注", "到期时间", "可用模型", "创建时间", "用户", "团队", "项目", "Agent", "所属组织"]) {
    assert.ok(detail.includes(label), `密钥详情缺少字段：${label}`);
  }
  assert.match(detail, /keyStatusText\(key\.status\)/);
  assert.match(detail, /fmtTimeShort\(key\.created_at\)/);
  // 列表与详情都不存在明文回显或哈希字段
  for (const [name, source] of [
    ["Keys.tsx", keysPage],
    ["KeyDetail.tsx", detail],
  ]) {
    assert.equal(source.includes("key_hash"), false, `${name} 不得展示哈希`);
    assert.equal(source.includes("OneTimeKeyCard"), name === "Keys.tsx");
  }
});

test("AC-1 到期时间不同时区偏移显示同一时刻", () => {
  const now = new Date();
  const utc = now.toISOString().slice(0, 19) + "Z";
  const shifted = new Date(now.getTime() + 8 * 3600 * 1000).toISOString().slice(0, 19) + "+08:00";
  const negative = new Date(now.getTime() - 5 * 3600 * 1000).toISOString().slice(0, 19) + "-05:00";
  assert.equal(Date.parse(utc), Date.parse(shifted));
  assert.equal(fmtTimeShort(utc), fmtTimeShort(shifted), "列表短时间对同一时刻的不同时区写法显示一致");
  assert.equal(fmtTime(utc), fmtTime(shifted), "详情时间对同一时刻的不同时区写法显示一致");
  assert.equal(fmtTimeShort(utc), fmtTimeShort(negative));
});

test("AC-2 对话 key_create 表单与页面产出同一 key.create 操作", async () => {
  const expires = futureStamp(30);
  const values = {
    user_id: "sub-a",
    organization_id: "org-a",
    project_id: "p-a",
    application_id: "app-a",
    tool_id: "tool-a",
    note: "对话签发",
    expires_at: expires,
  };
  const outcome = await buildChatFormOutcome("plan_key_create", values, {}, deps);
  assert.equal(outcome.type, "pending");
  assert.equal(outcome.title, "对话表单：签发密钥 sub-a");
  assert.deepEqual(
    outcome.ops[0],
    keyCreateOp({
      user_id: "sub-a",
      organization_id: "org-a",
      project_id: "p-a",
      application_id: "app-a",
      tool_id: "tool-a",
      note: "对话签发",
      expires_at: expires,
    }),
    "页面 keyCreateOp 与对话 key_create 对同一组字段产出同一操作结构"
  );

  const serviceAccount = await buildChatFormOutcome(
    "plan_key_create",
    { team_id: "tm-a", organization_id: "org-a", service_account: "1" },
    {},
    deps
  );
  assert.deepEqual(serviceAccount.ops[0], {
    op: "key.create",
    team_id: "tm-a",
    organization_id: "org-a",
    service_account: true,
  });
  const notServiceAccount = await buildChatFormOutcome(
    "plan_key_create",
    { user_id: "sub-a", organization_id: "org-a", service_account: "0" },
    {},
    deps
  );
  assert.equal("service_account" in notServiceAccount.ops[0], false, "未勾选服务账号不得带 service_account");

  const agent = await buildChatFormOutcome(
    "plan_key_create",
    { agent_id: "agent-1", organization_id: "org-a", note: "" },
    {},
    deps
  );
  assert.deepEqual(agent.ops[0], { op: "key.create", agent_id: "agent-1", organization_id: "org-a" });
  assert.equal(agent.title, "对话表单：签发密钥 agent-1");

  // 对话表单字段规格与页面必需项对齐（页面扩展项别名/可用模型/编号不判双线同等）
  const formSpec = readFileSync(new URL("../../server/chat/forms/config_forms.py", import.meta.url), "utf8");
  for (const field of ["user_id", "team_id", "organization_id", "agent_id", "project_id", "note", "expires_at"]) {
    assert.ok(formSpec.includes(`_field("${field}"`), `对话 key_create 表单缺少字段：${field}`);
  }
  const sheet = readSource("components/app/KeyFormSheet.tsx");
  assert.match(sheet, /validateForm\("key_create", values\)/);
  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /validateForm\(actionKind, values\)/, "对话表单提交前走同一 /api/forms/validate 校验");
  assert.match(panel, /<PlanApplyDialog[\s\S]{0,600}?onSecret=\{\(value\) => setSecret\(value\)\}/);
});

test("AC-2 对话明文区域只显示一次：我已保存清空、不进入后续对话与本地存储", async () => {
  const panel = readSource("components/app/AgentPanel.tsx");
  const chatLib = readSource("lib/chat.ts");

  // 明文只在面板组件状态里，绝不存入 localStorage/sessionStorage
  assert.match(panel, /const \[secret, setSecret\] = useState<string \| null>\(null\)/);
  assert.match(panel, /密钥明文，只显示这一次/);
  assert.match(panel, /关掉或刷新就再也拿不回来；库里只存哈希。/);
  assert.match(panel, /<code className="[^"]*">\s*\{secret\}\s*<\/code>/, "明文用 code 文本展示，可选中复制");
  assert.match(panel, /onClick=\{\(\) => setSecret\(null\)\}\s*>\s*我已保存/, "「我已保存」清空明文");
  assert.equal(panel.includes("navigator.clipboard.writeText(secret)"), false, "不要求新增一键复制按钮（选中复制即可）");

  // 本地存储只保存会话编号，不保存明文或消息正文
  const storageWrites = [...panel.matchAll(/localStorage\.setItem\(([^)]*)\)/g)].map((m) => m[1]);
  assert.equal(storageWrites.length, 1, "面板只应有会话编号写入");
  assert.match(storageWrites[0], /STORAGE_KEY,\s*id/);
  assert.equal(panel.includes("localStorage.setItem(STORAGE_KEY, secret)"), false);
  assert.equal(panel.includes("sessionStorage"), false);

  // 后续对话只发送用户输入文本与会话编号，不携带 secret 状态
  const sendStart = panel.indexOf("const send = async");
  const sendEnd = panel.indexOf("const stop =", sendStart);
  const sendBody = panel.slice(sendStart, sendEnd);
  assert.ok(sendStart >= 0 && sendEnd > sendStart, "AgentPanel 应有 send 函数");
  assert.match(sendBody, /postChat\(\s*message,\s*conversationRef\.current,/);
  assert.equal(/\bsecret\b/.test(sendBody), false, "发送后续对话不得引用明文状态");
  assert.match(chatLib, /body:\s*JSON\.stringify\(conversationId \? \{ message, conversation_id: conversationId \} : \{ message \}\)/);

  // 对话历史恢复只取回文字/A2UI 记录，不恢复明文状态
  const restoreStart = panel.indexOf("if (stored) {");
  const restoreEnd = panel.indexOf("}, []);", restoreStart);
  const restoreBody = panel.slice(restoreStart, restoreEnd);
  assert.match(restoreBody, /fetchConversation\(stored\)/);
  assert.equal(restoreBody.includes("setSecret"), false, "刷新后不恢复明文状态");
  assert.match(panel, /setTurns\(messages\.map\(\(message\) => \(\{ role: message\.role, text: message\.content/);
});

test("AC-3 确认卡二次验证与失败关闭接线：缺/错密码不调用 apply、明文只在成功回调交出", async () => {
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const applyChange = changesModule.applyChange;
  const reauthForChange = changesModule.reauthForChange;
  assert.equal(typeof applyChange, "function", "changes.ts 应导出 applyChange");
  assert.equal(typeof reauthForChange, "function", "changes.ts 应导出 reauthForChange");

  // 确认卡：需要二次验证时先校验密码换凭证，再把凭证交给 apply；明文只经 onSecret 回调
  assert.match(dialog, /if \(needReauth\) \{[\s\S]*?if \(!password\) return \{ ok: false, failure: "敏感操作需要输入当前密码再次验证。" \};[\s\S]*?proof = await reauthForChange\(usableToken, password\)/);
  assert.match(dialog, /applyChange\([\s\S]*?\(secret\) => \{[\s\S]*?handedOver = true;[\s\S]*?onSecret\?\.\(secret\);[\s\S]*?\},[\s\S]*?proof\s*\)/);
  assert.match(dialog, /if \(handedOver\) onOpenChange\(false\)/);
  assert.match(dialog, /明文不进这个对话框的状态|onSecret\?: \(secret: string\) => void/);

  const originalFetch = globalThis.fetch;
  const calls = [];
  const successSecret = "agw-t2-244-" + "cd34".repeat(16);
  const sentinelResponse = (body, status = 200) => new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
  try {
    // 1) 成功应用：明文只回调一次，返回值与请求体都不含明文
    globalThis.fetch = async (url, init) => {
      calls.push({ url: String(url), init });
      return sentinelResponse({
        exit_code: 0,
        report: { ok: true, changes: [{ op: "key.create", id: "vk-244" }], reload_required: false },
        secret: successSecret,
      });
    };
    let handed = [];
    const result = await applyChange("token-244", (value) => handed.push(value), "proof-244");
    assert.deepEqual(handed, [successSecret], "明文只通过 onSecret 交出一次");
    assert.equal("secret" in result, false, "apply 返回值不得保留 secret");
    assert.equal(JSON.stringify(result).includes(successSecret), false, "apply 结果不含明文");
    assert.equal(calls[0].init.headers["X-Reauth-Token"], "proof-244");
    assert.equal(calls[0].init.body, JSON.stringify({ change_token: "token-244" }), "请求体只带变更令牌");

    // 2) 失败关闭（校验拒绝/未生效）：不回调明文，保留失败结果
    globalThis.fetch = async () =>
      sentinelResponse({
        exit_code: 2,
        report: { ok: false, errors: ["用户已停用，不能给它签发密钥：sub-a"], changes: [] },
        detail: null,
      }, 422);
    handed = [];
    const rejected = await applyChange("token-244-bad", (value) => handed.push(value));
    assert.deepEqual(handed, [], "未生效不交明文");
    assert.equal(rejected.exit_code, 2);
    assert.equal("secret" in rejected, false);

    // 3) 空明文不回调；服务端 5xx 抛出且不回调
    globalThis.fetch = async () =>
      sentinelResponse({ exit_code: 0, report: { ok: true, changes: [] }, secret: "" });
    handed = [];
    const empty = await applyChange("token-244-empty", (value) => handed.push(value));
    assert.deepEqual(handed, [], "空明文不触发 onSecret");
    assert.equal(empty.exit_code, 0);

    globalThis.fetch = async () => sentinelResponse({ error: "apply_failed", detail: "boom" }, 500);
    handed = [];
    await assert.rejects(() => applyChange("token-244-500", (value) => handed.push(value)));
    assert.deepEqual(handed, [], "5xx 不得交出明文");
  } finally {
    globalThis.fetch = originalFetch;
  }
});
