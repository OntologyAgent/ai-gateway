import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

// 议题 #204：接入点基础字段维护、启停排序共用变更链路与接入方详情线路展示。
// 启停/排序规则本身与只读拒绝归 #70（endpointControls.test.mjs），多模态/思考档位登记归 #198，
// 本文件只核对 #204 的基础字段、编号语义、详情展示与错误边界，不重复验收。

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { buildEndpointMoveOps } = await import("../../src/lib/endpointOrder.ts");
const { buildEndpointLines, endpointLineId } = await import("../../src/lib/providerModelOps.ts");
const { capabilitySummary, probeEndpoint, protocolLabel } = await import("../../src/lib/endpoints.ts");
const { credentialDetail, credentialStateOf, skippedEndpointIds } = await import("../../src/lib/providers.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const VALID_ENDPOINT_VALUES = {
  id: "e-204",
  provider_id: "deepseek",
  model_name: "deepseek-v4",
  native_format: "anthropic_messages",
  upstream_model: "deepseek-v4",
  base_url: "https://api.deepseek.com/anthropic",
  model_kind: "chat",
  priority: "100",
  enabled: "true",
};

test("AC-1 页面接入点表单覆盖基础字段，校验失败按字段报错，编辑锁编号、新增入口清空编辑态", () => {
  const sheet = readSource("components/app/EndpointFormSheet.tsx");
  for (const marker of [
    'id="ep-id"',
    'id="ep-provider"',
    'id="ep-model"',
    'id="ep-upstream"',
    'id="ep-format"',
    'id="ep-base"',
    'id="ep-priority"',
    'id="ep-ctx"',
    'id="ep-max"',
  ]) {
    assert.ok(sheet.includes(marker), `接入点表单缺少字段 ${marker}`);
  }
  assert.match(sheet, /labelOf\("context_window", "上下文窗口"\)/, "上下文窗口字段标签来自表单规格");
  assert.match(sheet, /labelOf\("max_output_tokens", "输出上限"\)/, "输出上限字段标签来自表单规格");
  assert.match(sheet, /help="只接受 https，或本机 loopback 的 http。"/, "基础地址校验口径提示");

  const validateAt = sheet.indexOf('validateForm("endpoint_upsert", values)');
  const opAt = sheet.indexOf('op: "endpoint.upsert"');
  assert.ok(validateAt >= 0 && opAt > validateAt, "先调用服务端表单校验再拼 endpoint.upsert");
  assert.match(
    sheet,
    /if \(!checked\.ok\) \{[\s\S]*?setFieldErrors\(\{[\s\S]*?context_window: mapped\.context_window[\s\S]*?max_output_tokens: mapped\.max_output_tokens[\s\S]*?\}\);\s*return;/
  );
  assert.match(sheet, /disabled=\{editing\}/, "编辑已存在接入点时编号只读锁定");
  assert.match(sheet, /const editing = endpoint !== null;/, "编辑态由已存在接入点决定");
  assert.match(sheet, /editing \? "编辑接入点" : "新增接入点"/, "新增与编辑标题区分");
  assert.match(sheet, /if \(form\.context_window\.trim\(\)\) op\.context_window = Number\(form\.context_window\);/, "上下文窗口按数字提交");
  assert.match(sheet, /if \(form\.max_output_tokens\.trim\(\)\) op\.max_output_tokens = Number\(form\.max_output_tokens\);/, "输出上限按数字提交");

  const upstreams = readSource("pages/Upstreams.tsx");
  assert.match(
    upstreams,
    /<Button[^>]*onClick=\{openNew\}>\s*<Plus[^>]*\/>\s*新增接入点\s*<\/Button>/,
    "模型与路由页提供新增接入点入口"
  );
  assert.match(upstreams, /const openNew = \(\) => \{\s*setEditing\(null\);\s*setFormOpen\(true\);\s*\};/, "新增入口不带编辑对象");
  assert.match(upstreams, /const openEdit = \(endpoint: Endpoint\) => \{\s*setEditing\(endpoint\);\s*setFormOpen\(true\);\s*\};/, "编辑入口只从已存在接入点进入");
  assert.match(upstreams, /<EndpointFormSheet[\s\S]*?endpoint=\{editing\}[\s\S]*?<PlanApplyDialog/, "表单结果进入统一确认框");

  const toggles = readSource("components/app/EndpointFormSheet.tsx");
  assert.doesNotMatch(toggles, /op: "endpoint\.delete"/, "接入点表单不产生删除操作");
});

test("AC-1 对话接入点写表单与向导自动编号共用 endpoint.upsert，可选边界留空不提交假值", async () => {
  const edited = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...VALID_ENDPOINT_VALUES,
    enabled: "false",
    context_window: "128000",
    max_output_tokens: "8192",
  });
  assert.equal(edited.type, "pending");
  assert.equal(edited.ops[0].op, "endpoint.upsert");
  assert.equal(edited.ops[0].id, "e-204");
  assert.equal(edited.ops[0].context_window, 128000);
  assert.equal(edited.ops[0].max_output_tokens, 8192);
  assert.equal(edited.ops[0].enabled, false);
  assert.equal(edited.ops[0].priority, 100);

  const created = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...VALID_ENDPOINT_VALUES,
    id: "verify-204-new",
    context_window: "",
    max_output_tokens: "",
  });
  assert.equal(created.type, "pending");
  assert.equal(created.ops[0].op, "endpoint.upsert");
  assert.equal(created.ops[0].id, "verify-204-new");
  assert.ok(!("context_window" in created.ops[0]), "留空上下文窗口不提交该字段");
  assert.ok(!("max_output_tokens" in created.ops[0]), "留空输出上限不提交该字段");

  assert.equal(endpointLineId("deepseek", "DeepSeek-V4.Pro", "anthropic_messages"), "deepseek-deepseek-v4-pro-anthropic");
  const template = {
    protocols: ["anthropic_messages", "openai_chat"],
    base_urls: {
      anthropic_messages: "https://api.deepseek.com/anthropic",
      openai_chat: "https://api.deepseek.com",
    },
    default_models: [
      {
        client: "deepseek-v4-pro",
        upstream: "deepseek-v4-pro",
        context_window: 128000,
        max_output_tokens: 8192,
      },
    ],
  };
  const lines = buildEndpointLines({ providerId: "deepseek", template, modelId: "deepseek-v4-pro" });
  assert.equal(lines.length, 2);
  for (const line of lines) {
    assert.equal(line.op.op, "endpoint.upsert");
    assert.equal(line.op.provider_id, "deepseek");
    assert.equal(line.op.model_name, "deepseek-v4-pro");
    assert.equal(line.op.upstream_model, "deepseek-v4-pro");
    assert.equal(line.op.context_window, 128000);
    assert.equal(line.op.max_output_tokens, 8192);
    assert.match(String(line.op.id), /^[a-z0-9_-]{1,64}$/, "自动生成的接入点编号合法");
  }
  assert.deepEqual(
    lines.map((line) => line.endpointId),
    ["deepseek-deepseek-v4-pro-anthropic", "deepseek-deepseek-v4-pro-chat"]
  );

  const agent = readSource("components/app/AgentPanel.tsx");
  assert.match(agent, /validateForm\(actionKind, values\)/, "对话表单提交前先走服务端校验");
  assert.match(agent, /buildChatFormOutcome\(name, values, defaults\)/, "对话表单产出与页面同源的变更操作");
  assert.match(agent, /<PlanApplyDialog[\s\S]*?ops=\{pending\?\.ops \?\? null\}/, "对话线共用确认框");
});

test("AC-2 页面启停/上下移与对话改优先级/停用产出同一类变更计划并走同一确认链路", async () => {
  const upstreams = readSource("pages/Upstreams.tsx");
  assert.match(
    upstreams,
    /setPending\(\{ title: "停用接入点 " \+ endpoint\.id, ops: \[\{ op: "endpoint\.disable", id: endpoint\.id \}\] \}\)/
  );
  assert.match(upstreams, /import \{ buildEndpointMoveOps \} from "@\/lib\/endpointOrder"/, "页面上下移复用共享纯函数");
  assert.match(
    upstreams,
    /const moveEndpoint = \(list: Endpoint\[\], index: number, delta: number\) => \{[\s\S]{0,260}?title: \(delta < 0 \? "上移 " : "下移 "\) \+ current\.id,[\s\S]{0,120}?ops: buildEndpointMoveOps\(list, index, delta\)/,
    "上下移只生成同组相邻两行的 endpoint.upsert（复用 buildEndpointMoveOps）"
  );
  const group = [
    { id: "e-204-a", priority: 100, enabled: true },
    { id: "e-204-b", priority: 50, enabled: true },
    { id: "e-204-c", priority: 10, enabled: true },
  ];
  const moved = buildEndpointMoveOps(group, 0, 1);
  assert.equal(moved.length, 2, "上下移只生成相邻两行两条操作");
  assert.deepEqual(moved.map((op) => op.id), ["e-204-a", "e-204-b"], "只交换相邻两行");
  assert.ok(moved.every((op) => op.op === "endpoint.upsert"), "每条都是 endpoint.upsert");
  assert.deepEqual(moved.map((op) => op.priority), [50, 100], "相邻两行优先级互换");
  assert.deepEqual(buildEndpointMoveOps(group, 0, -1), [], "首行不能上移（边界不变）");
  assert.deepEqual(buildEndpointMoveOps(group, 2, 1), [], "末行不能下移（边界不变）");
  assert.match(upstreams, /<EndpointFormSheet[\s\S]*?<PlanApplyDialog/, "页面变更进入共用预览确认框");
  assert.match(upstreams, /<PlanApplyDialog[\s\S]*?ops=\{pending\?\.ops \?\? null\}/, "页面把变更操作直接交给确认框");

  const disabled = await buildChatFormOutcome("plan_endpoint_disable", { id: "e-204" });
  assert.deepEqual(disabled, {
    type: "pending",
    title: "对话表单：停用接入点 e-204",
    ops: [{ op: "endpoint.disable", id: "e-204" }],
  });
  const priorityChanged = await buildChatFormOutcome("plan_endpoint_upsert", {
    ...VALID_ENDPOINT_VALUES,
    priority: "20",
    enabled: "true",
  });
  assert.equal(priorityChanged.type, "pending");
  assert.equal(priorityChanged.ops[0].op, "endpoint.upsert");
  assert.equal(priorityChanged.ops[0].priority, 20);
  assert.equal(priorityChanged.ops[0].enabled, true);

  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.match(chatFormOps, /endpoint_disable: \(ctx\) => \(\{ ops: \[\{ op: "endpoint\.disable", id: ctx\.pick\("id"\) \}\] \}\)/, "对话停用产出同一 endpoint.disable");
  const changes = readSource("lib/changes.ts");
  assert.match(changes, /"\/api\/change\/plan"/, "两线共用变更计划接口");
  assert.match(changes, /"\/api\/change\/apply"/, "两线共用变更应用接口");
});

test("AC-3 接入方详情展示每条线路的协议、地址、能力摘要与启停状态，缺凭证线路单独标出", () => {
  assert.equal(protocolLabel.anthropic_messages, "Anthropic");
  assert.equal(protocolLabel.openai_chat, "OpenAI Chat");
  assert.equal(protocolLabel.openai_responses, "OpenAI Responses");

  assert.equal(capabilitySummary({ input_modalities: null, effort_levels: null }), "多模态与思考强度未登记");
  assert.equal(capabilitySummary({ input_modalities: ["text"], effort_levels: [] }), "仅文本 · 无思考档位");
  assert.equal(
    capabilitySummary({ input_modalities: ["text", "image"], effort_levels: ["low", "high"], effort_default: "high" }),
    "文本+图片 · 思考 low/high，默认 high"
  );
  assert.equal(capabilitySummary({ input_modalities: ["text"], effort_levels: ["low"], effort_default: null }), "仅文本 · 思考 low");

  const detail = readSource("pages/ProviderDetail.tsx");
  assert.match(detail, /endpoints\s*\.filter\(\(endpoint\) => endpoint\.provider_id === id\)/, "详情列出该接入方全部线路（含停用）");
  assert.match(detail, /capabilitySummary\(endpoint\)/, "线路显示能力摘要");
  assert.match(detail, /protocolLabel\[endpoint\.native_format\] \?\? endpoint\.native_format/, "线路显示协议面");
  assert.match(detail, /endpoint\.base_url\.replace\(\/\^https\?:\\\/\\\/\/, ""\)/, "线路显示基础地址");
  assert.match(detail, /StatusBadge tone=\{endpoint\.enabled \? "ok" : "off"\}/, "线路显示启停状态");
  assert.match(detail, /skippedEndpointIds\(snapshot\?\.diagnostics, endpoints\)/, "缺凭证线路按网关跳过诊断标出");
  assert.match(detail, /credentialStateOf\(provider, skipped, own, refConfigured\)/, "凭证状态结合网关诊断计算");
  assert.match(detail, /CREDENTIAL_TEXT\[credential\]/, "详情如实显示凭证状态文案");
  assert.match(detail, /credentialDetail\(provider, credential, credentialDiagnostic\)/, "详情显示缺凭证原因（含网关跳过诊断第三参）");

  const endpoints = [
    { id: "e-o", provider_id: "deepseek" },
    { id: "e-off", provider_id: "kimi" },
  ];
  const skipped = skippedEndpointIds(
    ["接入点 e-off 的凭证环境变量 KIMI_API_KEY 没设：已跳过"],
    endpoints
  );
  assert.deepEqual([...skipped], ["e-off"], "缺凭证诊断只命中被跳过的那条线路");
  const storedProvider = {
    id: "deepseek",
    credential_mode: "stored",
    credential_fingerprint: "fp1",
    credential_hint: "sk-…abcd",
    credential_ref: "DEEPSEEK_API_KEY",
  };
  const envProvider = {
    id: "kimi",
    credential_mode: "env",
    credential_fingerprint: null,
    credential_hint: "",
    credential_ref: "KIMI_API_KEY",
  };
  assert.equal(
    credentialStateOf(storedProvider, skipped, [endpoints[0]], new Map([["DEEPSEEK_API_KEY", true]])),
    "stored",
    "其他线路缺凭证不影响这条线路的状态"
  );
  assert.equal(
    credentialStateOf(envProvider, skipped, [endpoints[1]], new Map([["KIMI_API_KEY", false]])),
    "missing"
  );
  assert.equal(credentialDetail(envProvider, "missing"), "环境变量 KIMI_API_KEY 没设");
  assert.equal(credentialDetail(storedProvider, "stored"), "sk-…abcd");
});

test("AC-3 探测不存在接入点被拒：404 endpoint_not_found 映射为明确提示且只发探测请求", async () => {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), method: init?.method ?? "GET" });
    return { status: 404, ok: false, json: async () => ({ error: "endpoint_not_found" }) };
  };
  try {
    await assert.rejects(
      () => probeEndpoint("missing-ep"),
      /测不了：接入点不在网关已加载的快照里（停用，或改了还没重载）/
    );
  } finally {
    globalThis.fetch = original;
  }
  assert.deepEqual(calls, [{ url: "/api/endpoints/missing-ep/probe", method: "POST" }]);
});
