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

// 议题 #210：轮换继承归属与默认归属、独立修改/清空到期、文案与预填、老库/权限入口门控。
// 测试方案：docs/test/210-轮换继承与到期独立编辑.md；时间全部按当前时间相对生成，不写死绝对日期。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const keys = await import("../../src/lib/keys.ts");
const { utcStamp } = await import("../../src/lib/time.ts");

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

const pad = (n) => String(n).padStart(2, "0");
function utcZ(ms) {
  const d = new Date(ms);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}T${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}Z`;
}

const NOW = Date.now();
const FUTURE_Z = utcZ(NOW + 30 * 86400 * 1000);
const PAST_Z = utcZ(NOW - 86400 * 1000);

async function loadChangeFormat() {
  // changeFormat.ts 只依赖 @/lib 与两个展示辅助；在 node 里用桩替换 ProviderLogo/dictionary 的浏览器模块导入。
  const raw = readFileSync(new URL("../../src/components/app/changeFormat.ts", import.meta.url), "utf8")
    .replace(
      /import \{[^}]*logoGlyphLabel[^}]*\} from "@\/components\/app\/ProviderLogo";/,
      "const logoGlyphLabel = (logo) => String(logo);"
    )
    .replace(
      /import \{[^}]*dictionaryKindText[^}]*\} from "@\/lib\/dictionary";/,
      "const dictionaryKindText = (value) => String(value);"
    );
  const js = stripTypeScriptTypes(raw, { mode: "strip" });
  return import("data:text/javascript;base64," + Buffer.from(js).toString("base64"));
}

test("AC-1 页面轮换只继承旧归属与默认归属，对话轮换预填继承并可改默认归属", async () => {
  // 1) 纯函数 keyCreateOp：继承字段原样透传，空字段不带键
  const createOp = keys.keyCreateOp({
    user_id: "u-on",
    team_id: "tm-on",
    organization_id: "o-on",
    service_account: true,
    project_id: "p-on",
    application_id: "app-1",
    tool_id: "tool-1",
    note: "轮换自 k-old",
  });
  assert.deepEqual(createOp, {
    op: "key.create",
    user_id: "u-on",
    team_id: "tm-on",
    organization_id: "o-on",
    service_account: true,
    project_id: "p-on",
    application_id: "app-1",
    tool_id: "tool-1",
    note: "轮换自 k-old",
  });
  assert.deepEqual(keys.keyCreateOp({ agent_id: "a-on", organization_id: "o-on" }), {
    op: "key.create",
    organization_id: "o-on",
    agent_id: "a-on",
  });

  // 2) 页面轮换抽屉源码接线：继承五项身份归属 + 项目（先 project_id 后 default_project_id）+ 默认应用/工具；
  //    备注默认「轮换自 旧编号」可改；只继承、不提供默认归属编辑；旧密钥 key.set_expiry 设宽限截止。
  const rotateSheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.match(rotateSheet, /note:\s*"轮换自 "\s*\+\s*keyRow\.id/, "页面轮换备注默认「轮换自 旧编号」");
  assert.match(rotateSheet, /value=\{note\}[\s\S]{0,120}setNote\(/, "新密钥备注可改");
  const createCallStart = rotateSheet.indexOf("keyCreateOp({");
  assert.notEqual(createCallStart, -1, "页面轮换通过 keyCreateOp 组装 key.create");
  const createCall = rotateSheet.slice(createCallStart, createCallStart + 900);
  for (const [label, pattern] of [
    ["用户归属", /user_id:\s*keyRow\.user_id/],
    ["团队归属", /team_id:\s*keyRow\.team_id/],
    ["组织归属", /organization_id:\s*keyRow\.organization_id/],
    ["Agent 归属", /agent_id:\s*keyRow\.agent_id/],
    ["服务账号标志", /service_account:\s*keyRow\.is_service_account === true/],
    ["项目先归属列后默认项目列", /project_id:\s*keyRow\.project_id \?\? keyRow\.default_project_id/],
    ["默认应用", /application_id:\s*keyRow\.default_application_id/],
    ["默认工具", /tool_id:\s*keyRow\.default_tool_id/],
  ]) {
    assert.match(createCall, pattern, `页面轮换应继承${label}`);
  }
  assert.match(
    rotateSheet,
    /op:\s*"key\.set_expiry"[\s\S]{0,120}id:\s*keyRow\.id[\s\S]{0,80}expires_at:\s*until/,
    "页面轮换把旧密钥到期设到宽限截止"
  );
  assert.doesNotMatch(rotateSheet, /set(Project|Application|Tool)Id/, "页面轮换只继承，不提供默认归属编辑");
  assert.doesNotMatch(rotateSheet, /id="rotate-(project|application|tool)"/, "页面轮换没有默认归属输入项");

  // 3) 对话轮换：隐藏默认字段继承五项归属与原到期；三项默认归属与备注预填自旧值且可改。
  const combos = [
    {
      label: "团队成员（带项目）",
      defaults: {
        id: "k-team-proj",
        user_id: "u-on",
        team_id: "tm-on",
        organization_id: "o-on",
        service_account: "0",
        old_expires_at: FUTURE_Z,
      },
      values: {
        project_id: "p-on",
        application_id: "app-1",
        tool_id: "tool-1",
        note: "轮换自 k-team-proj",
      },
      expected: {
        user_id: "u-on",
        team_id: "tm-on",
        organization_id: "o-on",
        project_id: "p-on",
        application_id: "app-1",
        tool_id: "tool-1",
        note: "轮换自 k-team-proj",
      },
    },
    {
      label: "团队服务账号（带项目）",
      defaults: {
        id: "k-sa-proj",
        team_id: "tm-on",
        organization_id: "o-on",
        service_account: "1",
        old_expires_at: FUTURE_Z,
      },
      values: {
        project_id: "p-on",
        application_id: "app-1",
        tool_id: "tool-1",
        note: "轮换自 k-sa-proj",
      },
      expected: {
        team_id: "tm-on",
        organization_id: "o-on",
        service_account: true,
        project_id: "p-on",
        application_id: "app-1",
        tool_id: "tool-1",
        note: "轮换自 k-sa-proj",
      },
    },
    {
      label: "个人（不带项目）",
      defaults: {
        id: "k-personal",
        user_id: "u-on",
        organization_id: "o-on",
        service_account: "0",
        old_expires_at: FUTURE_Z,
      },
      values: { project_id: "", application_id: "", tool_id: "", note: "轮换自 k-personal" },
      expected: { user_id: "u-on", organization_id: "o-on", note: "轮换自 k-personal" },
    },
    {
      label: "Agent（不带项目）",
      defaults: {
        id: "k-agent",
        agent_id: "a-on",
        organization_id: "o-on",
        service_account: "0",
        old_expires_at: "",
      },
      values: { project_id: "", application_id: "app-1", tool_id: "tool-1", note: "轮换自 k-agent" },
      expected: {
        agent_id: "a-on",
        organization_id: "o-on",
        application_id: "app-1",
        tool_id: "tool-1",
        note: "轮换自 k-agent",
      },
    },
  ];
  for (const combo of combos) {
    const before = Date.now();
    const outcome = await buildChatFormOutcome(
      "plan_key_rotate",
      { target: "旧密钥…（" + combo.defaults.id + "）", grace_hours: "72", new_expires_at: "", ...combo.values },
      combo.defaults,
      deps
    );
    assert.equal(outcome.type, "pending", combo.label);
    assert.equal(outcome.ops.length, 2, combo.label);
    const create = outcome.ops[0];
    assert.equal(create.op, "key.create", combo.label);
    for (const [field, value] of Object.entries(combo.expected)) {
      assert.equal(create[field], value, `${combo.label} 新密钥应继承/携带 ${field}`);
    }
    if (combo.label.includes("不带项目")) {
      assert.equal("project_id" in create, false, `${combo.label} 不带项目`);
    }
    if (combo.label.includes("个人")) assert.equal("service_account" in create, false);
    assert.equal(outcome.ops[1].op, "key.set_expiry");
    assert.equal(outcome.ops[1].id, combo.defaults.id);
    const graceMs = Date.parse(outcome.ops[1].expires_at);
    assert.ok(graceMs >= before + 71 * 3600 * 1000 && graceMs <= Date.now() + 73 * 3600 * 1000, "旧密钥宽限截止约 72 小时");
  }

  // 4) 对话轮换可改默认归属与备注（显式覆盖值生效）
  const edited = await buildChatFormOutcome(
    "plan_key_rotate",
    {
      target: "agw-tm…（k-team-proj）",
      grace_hours: "24",
      project_id: "",
      application_id: "app-9",
      tool_id: "tool-9",
      note: "换归属备注-210",
      new_expires_at: FUTURE_Z,
    },
    {
      id: "k-team-proj",
      user_id: "u-on",
      team_id: "tm-on",
      organization_id: "o-on",
      old_expires_at: FUTURE_Z,
    },
    deps
  );
  assert.equal(edited.type, "pending");
  assert.equal(edited.ops[0].project_id, undefined, "对话可清空默认项目");
  assert.equal(edited.ops[0].application_id, "app-9");
  assert.equal(edited.ops[0].tool_id, "tool-9");
  assert.equal(edited.ops[0].note, "换归属备注-210");
  assert.equal(edited.ops[0].expires_at, FUTURE_Z);
});

test("AC-2 页面编辑只改到期产出单条 key.set_expiry，清空预览显示永不过期", async () => {
  const { formatValue } = await loadChangeFormat();
  // #210：密钥类 expires_at 空值显示「永不过期」，不再显示「—」
  assert.equal(formatValue("expires_at", null, "key.set_expiry"), "永不过期");
  assert.equal(formatValue("expires_at", undefined, "key.set_expiry"), "永不过期");
  assert.equal(formatValue("expires_at", FUTURE_Z, "key.set_expiry"), utcStamp(FUTURE_Z));

  const diff = readSource("components/app/ChangeDiff.tsx");
  const expiryBranchStart = diff.indexOf('item.op === "key.set_expiry"');
  assert.notEqual(expiryBranchStart, -1, "确认卡应处理 key.set_expiry 差异");
  const expiryBranch = diff.slice(expiryBranchStart, expiryBranchStart + 600);
  assert.match(expiryBranch, /永不过期/, "key.set_expiry 到期为空时确认卡显示永不过期");
  assert.doesNotMatch(expiryBranch, /宽限截止/, "不得把清空到期显示成宽限截止");
  assert.match(diff, /改到期后立即生效，不需要重载/, "改到期说明立即生效、不需重载");
  assert.match(
    diff,
    /清空[^\n]{0,50}永不过期|永不过期[^\n]{0,40}(立即生效|不需要重载)/,
    "清空到期要单独说明为永不过期、立即生效且不需重载"
  );

  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(editSheet, /expiresAt:\s*row\?\.expires_at \?\? ""/, "页面编辑预填当前到期（含已过期原值）");
  assert.match(
    editSheet,
    /setExpiresAt\(expirySupported \? initialValues\.expiresAt : ""\)/,
    "只有网关识别到期能力时才预填/提交到期"
  );
  const submitBlock = editSheet.slice(editSheet.indexOf("const submit ="));
  assert.match(
    submitBlock,
    /expirySupported && expiresAt !== initialValues\.expiresAt[\s\S]{0,400}op:\s*"key\.set_expiry"[\s\S]{0,120}expires_at:\s*expiresAt \|\| null/,
    "只有到期变化产出单条 key.set_expiry，留空为 null（永不过期）"
  );
  assert.doesNotMatch(submitBlock, /op:\s*"key\.set_expiry"[\s\S]{0,120}expires_at:\s*expiresAt\s*}/, "清空必须是 null");

  // 对话完整提交：清空留空产出 null，将来时间产出到期，过去/非法被拒
  const cleared = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-1", expires_at: "   " }, {}, deps);
  assert.deepEqual(cleared, {
    type: "pending",
    title: "对话表单：修改密钥到期时间 k-1",
    ops: [{ op: "key.set_expiry", id: "k-1", expires_at: null }],
  });
  const updated = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-1", expires_at: FUTURE_Z }, {}, deps);
  assert.deepEqual(updated, {
    type: "pending",
    title: "对话表单：修改密钥到期时间 k-1",
    ops: [{ op: "key.set_expiry", id: "k-1", expires_at: FUTURE_Z }],
  });
});

test("AC-3 页面与对话到期文案纠正为可独立修改或清空，已过期密钥不误导清空", () => {
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.doesNotMatch(editSheet, /到期时间由轮换宽限设置维护/, "删除「到期由轮换宽限设置维护」误导文案");
  assert.match(editSheet, /归属不可原地修改/, "说明归属不可原地修改");
  assert.match(editSheet, /到期时间可(?:在此)?独立修改或清空/, "说明到期可独立修改或清空");
  assert.match(editSheet, /留空为永不过期/, "写明留空为永不过期");
  const expiryFieldStart = editSheet.indexOf('id="key-edit-expires"');
  assert.notEqual(expiryFieldStart, -1, "编辑抽屉应有到期字段");
  const helpBlock = editSheet.slice(Math.max(0, expiryFieldStart - 250), expiryFieldStart + 700);
  assert.match(helpBlock, /改到将来/, "到期帮助写明改到将来");
  assert.match(helpBlock, /清空/, "到期帮助写明清空路径");
  assert.match(helpBlock, /(重新可用|恢复可用)/, "到期帮助写明改期或清空后已过期密钥恢复可用");
  assert.match(helpBlock, /永不过期/, "到期帮助写明清空为永不过期");

  const formSheet = readSource("components/app/KeyFormSheet.tsx");
  assert.doesNotMatch(formSheet, /创建后不能改/, "签发表单删除「创建后不能改」误导文案");
  assert.match(formSheet, /创建后可在密钥详情或对话独立修改或清空到期/, "签发表单说明创建后可独立修改或清空到期");

  const rotateSheet = readSource("components/app/KeyRotateSheet.tsx");
  assert.doesNotMatch(rotateSheet, /创建后不能改/, "轮换表单删除「创建后不能改」误导文案");
  assert.match(rotateSheet, /创建后可在密钥详情或对话独立修改或清空到期/, "轮换表单说明创建后可独立修改或清空到期");
});

test("AC-3 对话到期完整提交仍拒绝过去时间，清空留空产出 null，取消零变化", async () => {
  const past = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-expired", expires_at: PAST_Z }, {}, deps);
  assert.deepEqual(past, { type: "notice", text: "到期时间必须晚于当前时刻；留空表示永不过期" });

  const dateOnly = FUTURE_Z.slice(0, 10);
  const badFormat = await buildChatFormOutcome("plan_key_set_expiry", { id: "k-expired", expires_at: dateOnly }, {}, deps);
  assert.deepEqual(badFormat, {
    type: "notice",
    text: "到期时间要填带时区的秒级 RFC 3339，例如 2030-01-01T00:00:00Z；留空表示永不过期",
  });

  const missingId = await buildChatFormOutcome("plan_key_set_expiry", { expires_at: FUTURE_Z }, {}, deps);
  assert.deepEqual(missingId, { type: "notice", text: "要给密钥编号" });

  // 未改动/清空留空都只产出 key.set_expiry，不额外改归属；完整校验在 AgentPanel 走 /api/forms/validate
  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /validateForm\(actionKind, values\)/, "对话表单提交前走服务端完整字段校验");
  // 取消/返回零变化由表单不提交实现：KeyEditSheet 关闭不调用 onSubmit
  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(editSheet, /if \(!open\) return;/, "抽屉关闭只重置表单状态，不产出变更");
});

test("AC-4 页面按到期能力与写权限门控轮换和到期编辑入口，三类老库不提供入口", () => {
  const keysPage = readSource("pages/Keys.tsx");
  assert.match(keysPage, /const canWrite = can\("key\.write"\)/, "密钥写权限决定页面入口");
  assert.match(
    keysPage,
    /expirySupported === true && k\.status === "active"[\s\S]{0,700}setRotateFor/,
    "网关未认到期能力、缺到期列或探测未完成时不显示轮换入口"
  );
  // #145：操作列按 quota.write/key.write 分权，不再整格只按 key.write 门控；轮换按钮仍只对 key.write 显示。
  assert.doesNotMatch(keysPage, /!\s*canWrite\s*\?\s*null/, "操作列不得整格只按 key.write 门控（quota.write 仍需配额入口）");
  assert.match(
    keysPage,
    /canWrite\s*&&\s*expirySupported\s*===\s*true\s*&&\s*k\.status\s*===\s*"active"[\s\S]{0,650}setRotateFor\(k\)/,
    "无 key.write 不显示轮换入口"
  );

  const keyDetail = readSource("pages/KeyDetail.tsx");
  assert.match(keyDetail, /const canWrite = can\("key\.write"\)/, "详情页入口按 key.write 门控");
  assert.match(keyDetail, /canWrite \?[\s\S]{0,260}编辑密钥/, "无 key.write 不显示编辑密钥入口");
  assert.match(keyDetail, /expirySupported=\{expirySupported\}/, "详情页把到期能力探测结果传给编辑抽屉");

  const editSheet = readSource("components/app/KeyEditSheet.tsx");
  assert.match(
    editSheet,
    /\{expirySupported(?:\s*===\s*true)?\s*\?[\s\S]{0,600}?id="key-edit-expires"/,
    "只有网关确认识别到期能力时才渲染到期编辑项（能力未确认/未识别时无入口）"
  );
  assert.doesNotMatch(editSheet, /\{expirySupported !== false \?/, "能力未确认时不得渲染到期编辑项");
  assert.match(
    editSheet,
    /expirySupported === false[\s\S]{0,500}不会生效/,
    "网关未识别到期能力时给出可读提示并说明不会生效"
  );

  // 缺到期列时页面列表/详情不渲染到期项（#245 守卫，重述为 #210 AC-4 对照）
  assert.match(keysPage, /k\.expires_at !== undefined \?/, "缺到期列页面列表不渲染到期行");
  assert.match(
    keyDetail,
    /key\.expires_at === undefined \? "库缺到期列"/,
    "缺到期列页面详情不展示可编辑到期值"
  );
});
