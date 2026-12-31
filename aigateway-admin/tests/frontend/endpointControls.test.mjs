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

// 议题 #70：接入点启停与组内排序的前端纯函数与接线。
// 页面排序取值修复抽到 src/lib/endpointOrder.ts 的纯函数，页面接线用源码断言（React 组件不在此进程渲染）。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

let orderModule = {};
try {
  orderModule = await import("../../src/lib/endpointOrder.ts");
} catch {
  orderModule = {};
}

function exported(name) {
  const value = orderModule[name];
  assert.equal(
    typeof value,
    "function",
    `src/lib/endpointOrder.ts 尚未导出纯函数 ${name}（等优先级上下移取值修复应放到这个纯函数里供页面复用）`
  );
  return value;
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function endpoint(overrides = {}) {
  return {
    id: "ep-a",
    provider_id: "deepseek",
    provider_name: "DeepSeek",
    credential_ref: "DEEPSEEK_API_KEY",
    model_name: "deepseek-v4",
    native_format: "anthropic_messages",
    upstream_model: "deepseek-v4",
    base_url: "https://api.deepseek.com/anthropic",
    model_kind: "chat",
    priority: 100,
    enabled: true,
    model_version: "2026-01",
    context_window: 64000,
    max_output_tokens: 8192,
    mcp_bridge_enabled: false,
    input_modalities: ["text", "image"],
    effort_levels: ["low", "high"],
    effort_default: "high",
    ...overrides,
  };
}

const PREFILLED_ENDPOINT_FORM = {
  id: "e-empty",
  provider_id: "kimi",
  model_name: "deepseek-v4",
  native_format: "anthropic_messages",
  upstream_model: "deepseek-v4",
  base_url: "https://api.deepseek.com/anthropic",
  model_kind: "chat",
  priority: "30",
  enabled: "true",
  model_version: "2026-01",
  context_window: "64000",
  max_output_tokens: "8192",
  input_modalities: "text, image",
  effort_levels: "",
  effort_default: "",
};

function applyOps(rows, ops) {
  const priorities = new Map(ops.map((op) => [op.id, op.priority]));
  return rows.map((row) => (priorities.has(row.id) ? { ...row, priority: priorities.get(row.id) } : row));
}

function order(rows) {
  return [...rows]
    .sort((left, right) => right.priority - left.priority || (left.id < right.id ? -1 : left.id > right.id ? 1 : 0))
    .map((row) => row.id);
}

function byId(rows) {
  return new Map(rows.map((row) => [row.id, row]));
}

test("AC-1 对话停用与启用接入点走同一端点通道并保留整行字段", async () => {
  const disabled = await buildChatFormOutcome("plan_endpoint_disable", { id: "e-empty" });
  assert.deepEqual(disabled, {
    type: "pending",
    title: "对话表单：停用接入点 e-empty",
    ops: [{ op: "endpoint.disable", id: "e-empty" }],
  });

  const enabled = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, priority: "35", effort_levels: "" },
    { effort_levels_empty: "1" }
  );
  assert.equal(enabled.type, "pending");
  const op = enabled.ops[0];
  assert.equal(op.op, "endpoint.upsert");
  assert.equal(op.id, "e-empty");
  assert.equal(op.provider_id, "kimi");
  assert.equal(op.model_name, "deepseek-v4");
  assert.equal(op.native_format, "anthropic_messages");
  assert.equal(op.upstream_model, "deepseek-v4");
  assert.equal(op.base_url, "https://api.deepseek.com/anthropic");
  assert.equal(op.model_kind, "chat");
  assert.equal(op.priority, 35);
  assert.equal(op.enabled, true);
  assert.equal(op.model_version, "2026-01");
  assert.equal(op.context_window, 64000);
  assert.equal(op.max_output_tokens, 8192);
  assert.deepEqual(op.input_modalities, ["text", "image"]);

  const upstreams = readSource("pages/Upstreams.tsx");
  assert.match(upstreams, /op: "endpoint\.disable"/, "页面停用走 endpoint.disable");
  assert.match(upstreams, /op: "endpoint\.upsert"/, "页面启用走 endpoint.upsert 整行带回");
  assert.match(upstreams, /endpointOp\(endpoint, endpoint\.priority, true\)/, "启用保留原优先级并恢复原线路字段");
  assert.match(upstreams, /if \(endpoint\.effort_levels\) op\.effort_levels = endpoint\.effort_levels/, "页面保留 [] 档位登记");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const sharedDialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(dialog, /<ActionConfirmDialog/, "确认卡复用共享 ActionConfirmDialog（#235/#431）");
  for (const label of ["改了什么：", "影响哪些模型组：", "是否需要重载："]) {
    assert.ok(sharedDialog.includes(label), `共享确认卡必须展示「${label}」`);
  }
  const confirmAt = dialog.indexOf("const runApply = async");
  assert.ok(confirmAt > 0, "确认应用是单独入口");
  assert.ok(dialog.indexOf("applyChange(") > confirmAt, "应用只在确认后发生");
  assert.match(
    sharedDialog,
    /onClick=\{\(\) => onOpenChange\(false\)\}[\s\S]{0,80}?>\s*取消\s*<\/Button>/,
    "取消只关闭确认框，不调用 apply",
  );
});

test("AC-1 对话修改表单在 effort_levels=[] 登记状态下启用与改优先级不丢原字段", async () => {
  const enabled = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, enabled: "true", priority: "25", effort_levels: "" },
    { effort_levels_empty: "1" }
  );
  assert.equal(enabled.type, "pending");
  assert.equal(enabled.ops[0].enabled, true, "启用状态按表单值写入");
  assert.equal(enabled.ops[0].priority, 25, "优先级按表单值改写");
  assert.deepEqual(enabled.ops[0].effort_levels, [], "已登记的空档位不能因未改动而丢失");

  const noDefault = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, priority: "25", effort_levels: "" }
  );
  assert.equal(noDefault.type, "pending");
  assert.equal("effort_levels" in noDefault.ops[0], false, "没登记档位的接入点仍不写这个键");

  const unregistered = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, priority: "25", effort_levels: "" },
    { effort_levels_empty: "0" }
  );
  assert.equal("effort_levels" in unregistered.ops[0], false, "未登记档位的接入点不凭空写空数组");

  const levels = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, priority: "25", effort_levels: "low, high" },
    { effort_levels_empty: "0" }
  );
  assert.deepEqual(levels.ops[0].effort_levels, ["low", "high"], "有档位时照常解析并写回");
});

test("AC-2 页面等优先级上移与下移只交换相邻两行且不误动同组第三行", () => {
  const buildEndpointMoveOps = exported("buildEndpointMoveOps");

  const distinct = [
    endpoint({ id: "ep-b", priority: 20, effort_levels: [] }),
    endpoint({ id: "ep-a", priority: 10 }),
    endpoint({ id: "ep-c", priority: 5 }),
  ];
  const swapOps = buildEndpointMoveOps(distinct, 1, -1);
  assert.equal(swapOps.length, 2, "一次上下移只生成两条 endpoint.upsert");
  assert.deepEqual(swapOps.map((op) => op.id).sort(), ["ep-a", "ep-b"], "只改相邻两行");
  assert.ok(swapOps.every((op) => op.op === "endpoint.upsert"), "走既有整行 upsert 通道");
  const swapped = applyOps(distinct, swapOps);
  assert.deepEqual(order(swapped), ["ep-a", "ep-b", "ep-c"]);
  assert.equal(byId(swapped).get("ep-a").priority, 20, "上移后当前行拿到邻居优先级");
  assert.equal(byId(swapped).get("ep-b").priority, 10, "邻居让出原优先级");
  assert.equal(byId(swapped).get("ep-c").priority, 5, "同组第三行优先级不动");
  assert.deepEqual(byId(swapped).get("ep-b").effort_levels, [], "整行带回时保留空档位登记");

  // 同组第三行高于等优先级行：上移不能因为把 current 加 1 而与第三行撞优先级、凭 id 多跨一行。
  const equalUp = [
    endpoint({ id: "ep-z", priority: 101 }),
    endpoint({ id: "ep-a", priority: 100 }),
    endpoint({ id: "ep-b", priority: 100 }),
  ];
  const upOps = buildEndpointMoveOps(equalUp, 2, -1);
  assert.deepEqual(upOps.map((op) => op.id).sort(), ["ep-a", "ep-b"], "等优先级上移只改相邻两行");
  const upMoved = applyOps(equalUp, upOps);
  assert.deepEqual(order(upMoved), ["ep-z", "ep-b", "ep-a"], "上移只越过相邻一行，不越过第三行");
  assert.equal(byId(upMoved).get("ep-z").priority, 101, "同组第三行优先级不动");

  // 同组第三行低于等优先级行：下移必须真的把顺序换过来，且不越过第三行。
  const equalDown = [
    endpoint({ id: "ep-a", priority: 100 }),
    endpoint({ id: "ep-b", priority: 100 }),
    endpoint({ id: "ep-0", priority: 99 }),
  ];
  const downOps = buildEndpointMoveOps(equalDown, 0, 1);
  assert.deepEqual(downOps.map((op) => op.id).sort(), ["ep-a", "ep-b"], "等优先级下移只改相邻两行");
  const downMoved = applyOps(equalDown, downOps);
  assert.deepEqual(order(downMoved), ["ep-b", "ep-a", "ep-0"], "下移只越过相邻一行，不越过第三行");
  assert.equal(byId(downMoved).get("ep-0").priority, 99, "同组第三行优先级不动");
});

test("AC-2 页面上下移接线只取同组相邻两行，对话改优先级产出同一 endpoint.upsert", async () => {
  const upstreams = readSource("pages/Upstreams.tsx");
  assert.match(upstreams, /buildEndpointMoveOps/, "页面组内上下移复用纯函数");
  assert.match(upstreams, /from "@\/lib\/endpointOrder"/, "页面从纯函数模块导入组内排序");
  assert.match(upstreams, /list\.sort|\[\.\.\.list\]\.sort|b\.priority - a\.priority \|\| a\.id\.localeCompare\(b\.id\)/, "分组内按优先级降序、同优先级 id 升序");
  assert.match(upstreams, /disabled=\{index === 0\}/, "首行不能上移");
  assert.match(upstreams, /disabled=\{index === list\.length - 1\}/, "末行不能下移");
  assert.match(upstreams, /delta < 0 \? "上移 " : "下移 "/, "上下移共用一份计划标题");

  const changed = await buildChatFormOutcome(
    "plan_endpoint_upsert",
    { ...PREFILLED_ENDPOINT_FORM, priority: "25" },
    { effort_levels_empty: "1" }
  );
  assert.equal(changed.type, "pending");
  assert.equal(changed.ops[0].priority, 25, "对话改优先级产出同一条 endpoint.upsert");
  assert.equal(changed.ops[0].model_name, PREFILLED_ENDPOINT_FORM.model_name, "改优先级不丢同组模型与其余字段");
});

test("AC-3 只读角色页面不渲染启停与上下移入口且取消确认不调用应用接口", () => {
  const upstreams = readSource("pages/Upstreams.tsx");
  assert.match(upstreams, /const canWrite = can\("config\.write"\)/, "页面写入口按 config.write 权限决定");
  const controls = ['aria-label={"上移 "', 'aria-label={"下移 "', '{ep.enabled ? "停用" : "启用"'];
  for (const marker of controls) {
    const at = upstreams.indexOf(marker);
    assert.ok(at > 0, `缺少接入点写入口 ${marker}`);
    const gate = upstreams.lastIndexOf("{canWrite ? (", at);
    assert.ok(gate >= 0 && at - gate < 1200, `${marker} 必须在 canWrite 判断内渲染，只读角色看不到写按钮`);
  }

  const app = readSource("App.tsx");
  assert.match(app, /<Route path="upstreams" element=\{<RequireAction action="config\.read"><Upstreams \/><\/RequireAction>\}/, "模型与路由页按 config.read 进入");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  const sharedDialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.equal((dialog.match(/applyChange\(/g) ?? []).length, 1, "确认框只有确认操作调用应用接口");
  assert.match(
    dialog,
    /extraDisabled=\{!report\?\.ok \|\| !impact\?\.available \|\| !threeReady \|\| reason\.trim\(\)\.length === 0 \|\| !token \|\| !segmentReady\}/,
    "确认卡三项必填与计划就绪满足前不能确认（#431 extraDisabled）",
  );
  assert.match(sharedDialog, /Boolean\(extraDisabled\)/, "共享确认卡把 extraDisabled 纳入 blocked 门禁");
  assert.match(sharedDialog, /disabled=\{blocked\}/, "确认按钮按 blocked 禁用");
});
