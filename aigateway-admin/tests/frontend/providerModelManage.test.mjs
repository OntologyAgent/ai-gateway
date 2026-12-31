import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { buildProviderWizardSubmit } from "../../src/lib/providerWizardOps.ts";
import { pendingReason } from "../../src/lib/pendingNotice.ts";

// 议题 #353：已有接入方模型管理与线路移除的前端纯函数与接线。
// 动态导入新模块：实现未完成时让本文件内的用例按条失败，不拖垮其余前端测试。
let manageModule = {};
try {
  manageModule = await import("../../src/lib/providerModelManage.ts");
} catch {
  manageModule = {};
}
let modelOpsModule = {};
try {
  modelOpsModule = await import("../../src/lib/providerModelOps.ts");
} catch {
  modelOpsModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function exported(name) {
  const value = manageModule[name];
  assert.equal(typeof value, "function", `providerModelManage.ts 尚未导出纯函数 ${name}`);
  return value;
}

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function endpoint(overrides = {}) {
  return {
    id: "d-1",
    provider_id: "deepseek",
    provider_name: "DeepSeek",
    credential_ref: "DEEPSEEK_API_KEY",
    model_name: "m",
    native_format: "anthropic_messages",
    upstream_model: "m",
    base_url: "https://api.deepseek.com/anthropic",
    model_kind: "chat",
    priority: 100,
    enabled: true,
    model_version: null,
    context_window: null,
    max_output_tokens: null,
    ...overrides,
  };
}

function preset(overrides = {}) {
  return {
    preset_id: "deepseek",
    name: "DeepSeek",
    family: null,
    protocols: ["anthropic_messages", "openai_chat"],
    base_urls: {
      anthropic_messages: "https://api.deepseek.com/anthropic",
      openai_chat: "https://api.deepseek.com",
    },
    icon_key: "deepseek",
    brand_color: "#4d6bfe",
    website: null,
    api_key_url: null,
    models_url: "https://api.deepseek.com/models",
    default_models: [
      {
        client: "deepseek-flash",
        upstream: "deepseek-flash",
        context_window: 1048576,
        max_output_tokens: 393216,
        input_modalities: ["text", "image"],
        effort_levels: ["low", "high"],
        effort_default: "high",
      },
    ],
    ...overrides,
  };
}

function parseOps(ops) {
  return JSON.parse(JSON.stringify(ops));
}

// ─── AC-1 查看已有模型与线路状态 ─────────────────────────────────────────────

test("AC-1 现有模型按模型名分组并列出全部线路及启停状态", () => {
  const groupProviderModels = exported("groupProviderModels");
  const groups = groupProviderModels([
    endpoint({ id: "d-live-a", model_name: "m-live", upstream_model: "m-live", native_format: "anthropic_messages", enabled: true }),
    endpoint({ id: "d-live-c", model_name: "m-live", upstream_model: "m-live", native_format: "openai_chat", enabled: false }),
    endpoint({ id: "d-off-c", model_name: "m-off", upstream_model: "m-off", native_format: "openai_chat", enabled: false }),
  ]);
  assert.equal(groups.length, 2, "按 model_name 分成两组");
  const byName = new Map(groups.map((group) => [group.modelName, group]));

  const live = byName.get("m-live");
  assert.ok(live, "应包含有启用线路的模型 m-live");
  assert.equal(live.checked, true, "至少有一条启用线路时勾选状态为已勾选");
  const liveLines = new Map(live.lines.map((line) => [line.endpointId, line]));
  assert.equal(liveLines.size, 2, "启用与停用的线路都要列出");
  assert.equal(liveLines.get("d-live-a").enabled, true);
  assert.equal(liveLines.get("d-live-a").nativeFormat, "anthropic_messages");
  assert.equal(liveLines.get("d-live-c").enabled, false);
  assert.equal(liveLines.get("d-live-c").nativeFormat, "openai_chat");

  const off = byName.get("m-off");
  assert.ok(off, "全部线路停用的模型仍要列出");
  assert.equal(off.checked, false, "全部线路停用时勾选状态为未勾选");
  assert.equal(off.lines.length, 1);
  assert.equal(off.lines[0].endpointId, "d-off-c");
  assert.equal(off.lines[0].enabled, false);
});

test("AC-1 管理模型入口与对话框接线：config.write 可见并按模型分组展示状态", () => {
  const detail = readSource("pages/ProviderDetail.tsx");
  assert.match(detail, /can\("config\.write"\)/, "管理模型入口按 config.write 权限控制可见");
  assert.match(detail, /管理模型/, "接入方详情页操作区应有「管理模型」入口");
  assert.match(detail, /ProviderModelManageDialog/, "接入方详情页应挂载模型管理对话框");

  const dialog = readSource("components/app/ProviderModelManageDialog.tsx");
  assert.match(dialog, /export function ProviderModelManageDialog/, "模型管理对话框导出 ProviderModelManageDialog");
  assert.match(dialog, /from "@\/lib\/providerModelManage"/, "对话框消费模型管理纯函数模块");
  assert.match(dialog, /groupProviderModels\(/, "对话框按模型分组展示已有线路");
  assert.match(dialog, /StatusBadge/, "线路启用/停用状态用状态徽标区分");
  assert.match(dialog, /TableState/, "加载、空、失败三态走 TableState");
  assert.match(dialog, /重试|onRetry/, "候选清单拉取失败时给出重试");
  assert.match(dialog, /fetchProviderModelSync/, "模板有 models_url 时候选复用只读检测接口");
  assert.match(dialog, /default_models/, "模板没有 models_url 时退回模板默认模型");
});

// ─── AC-2 勾选增加模型与开通线路 ─────────────────────────────────────────────

test("AC-2 候选模型按协议生成线路且编号字段优先级与新建向导一致", () => {
  const buildManageView = exported("buildManageView");
  const buildManageDiff = exported("buildManageDiff");
  const endpoints = [
    endpoint({ id: "d-existing-a", model_name: "m-existing", upstream_model: "m-existing-up" }),
  ];
  const template = preset();
  const remoteModels = [
    { id: "deepseek-flash", name: "Flash" },
    { id: "m-existing", name: "Existing" },
  ];
  const view = buildManageView({ providerId: "deepseek", preset: template, endpoints, remoteModels });
  assert.deepEqual(
    view.candidates.map((item) => item.id),
    ["deepseek-flash"],
    "本地已有匹配线路的模型不进入可新增候选",
  );
  const candidate = view.candidates[0];
  assert.equal(candidate.selectable, true);
  assert.equal(candidate.client, "deepseek-flash");
  assert.equal(candidate.upstream, "deepseek-flash");
  assert.deepEqual(
    candidate.lines.map((line) => line.endpointId),
    ["deepseek-deepseek-flash-anthropic", "deepseek-deepseek-flash-chat"],
    "按模板协议逐协议生成线路编号",
  );
  assert.deepEqual(
    candidate.lines.map((line) => line.nativeFormat),
    ["anthropic_messages", "openai_chat"],
  );
  assert.deepEqual(
    candidate.lines.map((line) => line.baseUrl),
    ["https://api.deepseek.com/anthropic", "https://api.deepseek.com"],
  );
  assert.equal(candidate.lines.every((line) => line.conflict === false), true);

  const diff = buildManageDiff({
    providerId: "deepseek",
    preset: template,
    endpoints,
    remoteModels,
    selectedModels: new Set(["m-existing", "deepseek-flash"]),
  });
  assert.equal(diff.ops.every((op) => op.op === "endpoint.upsert"), true, "已有启用线路不进入操作");
  assert.equal(diff.ops.length, 2, "只新增勾选的新模型线路");
  const first = diff.ops[0];
  assert.equal(first.id, "deepseek-deepseek-flash-anthropic");
  assert.equal(first.provider_id, "deepseek");
  assert.equal(first.model_name, "deepseek-flash");
  assert.equal(first.native_format, "anthropic_messages");
  assert.equal(first.upstream_model, "deepseek-flash");
  assert.equal(first.base_url, "https://api.deepseek.com/anthropic");
  assert.equal(first.model_kind, "chat");
  assert.equal(first.enabled, true);
  assert.equal(first.priority, 100);
  assert.equal(first.context_window, 1048576);
  assert.equal(first.max_output_tokens, 393216);
  assert.deepEqual(first.input_modalities, ["text", "image"]);
  assert.deepEqual(first.effort_levels, ["low", "high"]);
  assert.equal(first.effort_default, "high");
  assert.equal(diff.ops[1].id, "deepseek-deepseek-flash-chat");
  assert.equal(diff.ops[1].priority, 99, "优先级按线路顺序递减");

  // 与新建向导同源：同一模板、同一模型生成的 endpoint.upsert 完全一致。
  const wizard = buildProviderWizardSubmit({
    template,
    id: "deepseek",
    name: "DeepSeek",
    secret: "sk-test-secret",
    website: "",
    apiKeyUrl: "",
    sortOrder: "",
    models: [{ id: "deepseek-flash", name: "Flash" }],
    selectedModels: new Set(["deepseek-flash"]),
    subTemplates: [],
    subs: [],
    subscriptionId: "",
    providers: [],
    endpoints,
  });
  assert.ok("ops" in wizard, "向导提交应生成变更操作");
  const wizardEndpointOps = wizard.ops.filter((op) => op.op === "endpoint.upsert");
  assert.deepEqual(parseOps(diff.ops), parseOps(wizardEndpointOps), "模型管理新增线路与新建向导字段、编号、优先级一致");

  assert.equal(typeof modelOpsModule.buildEndpointLines, "function", "应抽出共享纯函数 buildEndpointLines 供向导与模型管理共用");
  const wizardSource = readSource("lib/providerWizardOps.ts");
  assert.match(wizardSource, /from "\.\/providerModelOps(\.ts)?"/, "向导复用共享线路生成纯函数，不两处维护");
  assert.match(wizardSource, /buildEndpointLines\(/, "向导调用共享线路生成纯函数");

  // 模板没有 models_url 时退回 default_models；两者都没有时候选为空。
  const fallbackPreset = preset({
    models_url: null,
    default_models: [{ client: "alias-client", upstream: "up-remote-1", context_window: 64000 }],
  });
  const fallbackView = buildManageView({ providerId: "deepseek", preset: fallbackPreset, endpoints: [], remoteModels: null });
  assert.deepEqual(fallbackView.candidates.map((item) => item.id), ["alias-client"]);
  assert.equal(fallbackView.candidates[0].lines[0].endpointId, "deepseek-alias-client-anthropic");
  const fallbackDiff = buildManageDiff({
    providerId: "deepseek",
    preset: fallbackPreset,
    endpoints: [],
    remoteModels: null,
    selectedModels: new Set(["alias-client"]),
  });
  assert.equal(fallbackDiff.ops[0].model_name, "alias-client");
  assert.equal(fallbackDiff.ops[0].upstream_model, "up-remote-1");
  assert.equal(fallbackDiff.ops[0].context_window, 64000);

  const emptyView = buildManageView({
    providerId: "deepseek",
    preset: preset({ models_url: null, default_models: [] }),
    endpoints: [],
    remoteModels: null,
  });
  assert.deepEqual(emptyView.candidates, [], "没有可选模型来源时不猜测模型");
});

test("AC-2 编号冲突或模板缺协议默认地址时候选模型不可选并注明原因", () => {
  const buildManageView = exported("buildManageView");
  const buildManageDiff = exported("buildManageDiff");

  const missingBase = buildManageView({
    providerId: "deepseek",
    preset: preset({
      base_urls: { anthropic_messages: "https://api.deepseek.com/anthropic", openai_chat: "https://" },
      default_models: [],
    }),
    endpoints: [],
    remoteModels: [{ id: "m-new", name: "" }],
  });
  const missing = missingBase.candidates[0];
  assert.equal(missing.selectable, false, "模板缺协议默认地址时模型不可选");
  assert.equal(missing.conflictReason, "base_url_missing");
  assert.equal(missing.lines.find((line) => line.nativeFormat === "openai_chat").conflict, true);
  const missingDiff = buildManageDiff({
    providerId: "deepseek",
    preset: preset({
      base_urls: { anthropic_messages: "https://api.deepseek.com/anthropic", openai_chat: "https://" },
      default_models: [],
    }),
    endpoints: [],
    remoteModels: [{ id: "m-new", name: "" }],
    selectedModels: new Set(["m-new"]),
  });
  assert.deepEqual(missingDiff.ops, [], "不可选模型即使传入勾选也不生成操作");

  const endpoints = [
    endpoint({ id: "deepseek-taken-anthropic", provider_id: "other-provider", model_name: "other" }),
  ];
  const conflictView = buildManageView({
    providerId: "deepseek",
    preset: preset({ default_models: [] }),
    endpoints,
    remoteModels: [{ id: "taken", name: "" }],
  });
  const conflict = conflictView.candidates[0];
  assert.equal(conflict.selectable, false, "生成编号与其他接入方已有线路冲突时不可选");
  assert.equal(conflict.conflictReason, "endpoint_id_exists");
  assert.equal(conflict.lines[0].conflictReason, "endpoint_id_exists");
  const conflictDiff = buildManageDiff({
    providerId: "deepseek",
    preset: preset({ default_models: [] }),
    endpoints,
    remoteModels: [{ id: "taken", name: "" }],
    selectedModels: new Set(["taken"]),
  });
  assert.deepEqual(conflictDiff.ops, [], "编号冲突不覆盖已有线路");
});

test("AC-2 相同选择再次计算为空差异且已开通模型不重复生成线路", () => {
  const buildManageView = exported("buildManageView");
  const buildManageDiff = exported("buildManageDiff");
  const modelManagePreview = exported("modelManagePreview");

  const endpoints = [
    endpoint({ id: "d-live-a", model_name: "m-live", upstream_model: "m-live", enabled: true }),
    endpoint({ id: "d-off-c", model_name: "m-off", upstream_model: "m-off", native_format: "openai_chat", base_url: "https://api.deepseek.com", enabled: false }),
  ];
  const remoteModels = [{ id: "deepseek-flash", name: "Flash" }];
  const template = preset();

  const initial = buildManageDiff({
    providerId: "deepseek",
    preset: template,
    endpoints,
    remoteModels,
    selectedModels: new Set(["m-live"]),
  });
  assert.deepEqual(initial.ops, [], "勾选状态与当前一致时差异为空");
  assert.equal(modelManagePreview(initial), "没有改动");

  const selected = new Set(["m-live", "deepseek-flash"]);
  const added = buildManageDiff({ providerId: "deepseek", preset: template, endpoints, remoteModels, selectedModels: selected });
  assert.equal(added.ops.length, 2);
  assert.equal(added.ops.every((op) => String(op.id).startsWith("deepseek-deepseek-flash-")), true);
  assert.equal(added.ops.some((op) => op.id === "d-live-a"), false, "已有启用线路不进入操作");
  const repeated = buildManageDiff({ providerId: "deepseek", preset: template, endpoints, remoteModels, selectedModels: selected });
  assert.deepEqual(repeated.ops, added.ops, "相同输入再次计算结果一致");

  // 应用后重新读取线路：新模型进入已有分组且勾选，再次提交同一选择为空差异。
  const nextEndpoints = [
    ...endpoints,
    ...added.ops.map((op) =>
      endpoint({
        id: op.id,
        provider_id: op.provider_id,
        model_name: op.model_name,
        native_format: op.native_format,
        upstream_model: op.upstream_model,
        base_url: op.base_url,
        priority: op.priority,
        enabled: true,
        context_window: op.context_window ?? null,
        max_output_tokens: op.max_output_tokens ?? null,
        input_modalities: op.input_modalities ?? null,
        effort_levels: op.effort_levels ?? null,
        effort_default: op.effort_default ?? null,
      }),
    ),
  ];
  const afterApplyView = buildManageView({ providerId: "deepseek", preset: template, endpoints: nextEndpoints, remoteModels });
  assert.deepEqual(afterApplyView.candidates, [], "已开通模型不再出现在候选清单");
  const group = afterApplyView.groups.find((item) => item.modelName === "deepseek-flash");
  assert.ok(group);
  assert.equal(group.checked, true);
  assert.equal(group.lines.length, 2);
  const afterApply = buildManageDiff({
    providerId: "deepseek",
    preset: template,
    endpoints: nextEndpoints,
    remoteModels,
    selectedModels: selected,
  });
  assert.deepEqual(afterApply.ops, [], "再次提交已开通模型不产生重复线路");
  assert.equal(modelManagePreview(afterApply), "没有改动");
});

// ─── AC-3 减少模型与删除线路 ─────────────────────────────────────────────────

test("AC-3 取消勾选只停用该模型启用线路，重新勾选整行带回原字段", () => {
  const buildManageDiff = exported("buildManageDiff");
  const endpoints = [
    endpoint({ id: "e1", model_name: "m-live", upstream_model: "m-live", native_format: "anthropic_messages", enabled: true }),
    endpoint({ id: "e2", model_name: "m-live", upstream_model: "m-live", native_format: "openai_chat", base_url: "https://api.deepseek.com", enabled: false }),
    endpoint({ id: "e3", model_name: "m-other", upstream_model: "m-other", native_format: "openai_chat", base_url: "https://api.deepseek.com", enabled: true }),
    endpoint({
      id: "e4",
      model_name: "m-off",
      upstream_model: "m-off-up",
      native_format: "openai_chat",
      base_url: "https://api.deepseek.com",
      priority: 88,
      enabled: false,
      model_version: "2026-01",
      context_window: 128000,
      max_output_tokens: 8192,
      input_modalities: ["text", "image"],
      effort_levels: ["low", "high"],
      effort_default: "high",
    }),
  ];
  const base = { providerId: "deepseek", preset: preset({ models_url: null, default_models: [] }), endpoints, remoteModels: null };

  const unchecked = buildManageDiff({ ...base, selectedModels: new Set(["m-other"]) });
  assert.deepEqual(
    unchecked.ops,
    [{ op: "endpoint.disable", id: "e1" }],
    "取消勾选只停用该模型当前启用的线路，不碰已停用线路和其他模型",
  );
  assert.equal(unchecked.ops.some((op) => op.op === "provider.upsert"), false, "不生成 provider.upsert");
  assert.equal(unchecked.ops.some((op) => op.op === "endpoint.delete"), false, "不出现物理删除操作");

  const rechecked = buildManageDiff({ ...base, selectedModels: new Set(["m-live", "m-other", "m-off"]) });
  assert.equal(rechecked.ops.length, 1, "重新勾选全部停用的模型只恢复它自己的线路");
  const restore = rechecked.ops[0];
  assert.equal(restore.op, "endpoint.upsert");
  assert.equal(restore.id, "e4");
  assert.equal(restore.provider_id, "deepseek");
  assert.equal(restore.model_name, "m-off");
  assert.equal(restore.native_format, "openai_chat");
  assert.equal(restore.upstream_model, "m-off-up");
  assert.equal(restore.base_url, "https://api.deepseek.com");
  assert.equal(restore.model_kind, "chat");
  assert.equal(restore.priority, 88, "保留原优先级");
  assert.equal(restore.enabled, true);
  assert.equal(restore.model_version, "2026-01");
  assert.equal(restore.context_window, 128000);
  assert.equal(restore.max_output_tokens, 8192);
  assert.deepEqual(restore.input_modalities, ["text", "image"]);
  assert.deepEqual(restore.effort_levels, ["low", "high"]);
  assert.equal(restore.effort_default, "high");
  assert.equal(rechecked.ops.some((op) => op.id === "e3" || op.id === "e1"), false, "已有启用线路不进入操作");
});

test("AC-3 单条删除只生成该线路的 endpoint.disable 且不产生其他操作", () => {
  const buildManageDiff = exported("buildManageDiff");
  const endpoints = [
    endpoint({ id: "e1", model_name: "m-live", enabled: true }),
    endpoint({ id: "e2", model_name: "m-live", enabled: false }),
    endpoint({ id: "other-1", provider_id: "other", model_name: "m-other", enabled: true }),
  ];
  const base = { providerId: "deepseek", preset: preset({ models_url: null, default_models: [] }), endpoints, remoteModels: null };

  const single = buildManageDiff({
    ...base,
    selectedModels: new Set(["m-live"]),
    removedLineIds: new Set(["e1", "other-1"]),
  });
  assert.deepEqual(
    single.ops,
    [{ op: "endpoint.disable", id: "e1" }],
    "单条删除只针对该接入方那条启用线路生成一条 endpoint.disable",
  );
  assert.equal(single.ops.every((op) => op.op === "endpoint.disable"), true, "不生成其他操作");

  const alreadyOff = buildManageDiff({
    ...base,
    selectedModels: new Set(["m-live"]),
    removedLineIds: new Set(["e2"]),
  });
  assert.deepEqual(alreadyOff.ops, [], "已是停用线路不重复生成操作");
});

test("AC-3 预览文案列出将新增与停用的模型及线路编号", () => {
  const buildManageDiff = exported("buildManageDiff");
  const modelManagePreview = exported("modelManagePreview");
  const endpoints = [
    endpoint({ id: "e1", model_name: "m-live", enabled: true }),
    endpoint({ id: "e3", model_name: "m-other", native_format: "openai_chat", base_url: "https://api.deepseek.com", enabled: true }),
  ];
  const diff = buildManageDiff({
    providerId: "deepseek",
    preset: preset(),
    endpoints,
    remoteModels: [{ id: "deepseek-flash", name: "Flash" }],
    selectedModels: new Set(["m-other", "deepseek-flash"]),
    removedLineIds: new Set(["e3"]),
  });
  assert.equal(diff.ops.some((op) => op.op === "endpoint.upsert" && op.id === "deepseek-deepseek-flash-anthropic"), true);
  const preview = modelManagePreview(diff);
  assert.equal(typeof preview, "string");
  assert.match(preview, /新增/, "预览须说明将新增哪些模型/线路");
  assert.match(preview, /deepseek-flash/);
  assert.match(preview, /deepseek-deepseek-flash-anthropic/);
  assert.match(preview, /deepseek-deepseek-flash-chat/);
  assert.match(preview, /停用/, "预览须说明将停用哪些模型/线路");
  assert.match(preview, /m-live/);
  assert.match(preview, /e1/);
  assert.match(preview, /m-other/);
  assert.match(preview, /e3/);
});

test("AC-3 超过 50 条操作按固定顺序拆段且每段不超过 50 条", () => {
  const chunkChangeOps = exported("chunkChangeOps");
  const ops = Array.from({ length: 101 }, (_, index) => ({
    op: "endpoint.disable",
    id: "e-" + String(index).padStart(3, "0"),
  }));
  const segments = chunkChangeOps(ops);
  assert.deepEqual(segments.map((segment) => segment.length), [50, 50, 1], "超过 50 条按固定顺序拆成每段不超过 50 条");
  assert.deepEqual(segments.flat(), ops, "拆段后顺序与内容不变");
  assert.equal(segments[1][0], ops[50], "段内保持原操作对象与顺序");

  assert.deepEqual(chunkChangeOps(ops.slice(0, 50)).map((segment) => segment.length), [50], "正好 50 条保持单段");
  assert.deepEqual(chunkChangeOps(ops.slice(0, 51)).map((segment) => segment.length), [50, 1], "51 条拆成 50 加 1");
});

// ─── AC-5 变更应用与重载提示 ─────────────────────────────────────────────────

test("AC-5 in_sync=false 时管理模型对话框显示待重载提示与接入点类原因", () => {
  const managePendingHint = exported("managePendingHint");
  const snapshot = (overrides = {}) => ({
    registry_loaded: true,
    in_sync: false,
    db_error: null,
    changed_categories: ["endpoints"],
    ...overrides,
  });

  const hint = managePendingHint(snapshot());
  assert.ok(hint, "in_sync=false 时须给出待重载提示");
  assert.equal(hint.link, "/pending", "待重载提示指向 /pending");
  assert.equal(hint.text.includes("接入点或接入方（含凭证来源）"), true, "提示带接入点类原因");
  assert.equal(hint.text.includes("重载"), true);
  assert.equal(hint.text.includes(pendingReason(["endpoints"]).slice(0, 6)), true);
  assert.equal(managePendingHint(snapshot({ in_sync: true })), null, "已同步时不提示待重载");
  assert.equal(managePendingHint(null), null);

  const dialog = readSource("components/app/ProviderModelManageDialog.tsx");
  assert.match(dialog, /managePendingHint\(/, "对话框使用待重载提示纯函数");
  assert.match(dialog, /\/pending/, "对话框提供跳转待重载页入口");
  assert.match(dialog, /chunkChangeOps\(/, "对话框按分段执行超过 50 条的操作");
  assert.match(dialog, /PlanApplyDialog/, "变更沿用现有计划卡/确认卡/结果卡流程");
  assert.match(dialog, /buildManageDiff\(/, "对话框按当前选择实时计算差异");
  assert.match(dialog, /modelManagePreview\(/, "对话框展示变更前预览文案");
});
