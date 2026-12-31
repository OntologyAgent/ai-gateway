import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  buildModelSyncOps,
  buildModelSyncTitle,
  defaultModelSyncSelection,
  modelSyncConflictText,
  modelSyncErrorText,
} from "../../src/lib/providerModelSync.ts";
import { confirmCardReady, describeModelImpact } from "../../src/lib/impact.ts";

// 议题 #72：已有接入方上游模型清单检测与同步（AC-1 至 AC-3）。
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function result() {
  return {
    ok: true,
    provider_id: "deepseek",
    preset_id: "deepseek",
    preset_name: "DeepSeek",
    protocols: ["anthropic_messages", "openai_chat"],
    remote_count: 3,
    existing_count: 1,
    new_count: 2,
    local_only_count: 0,
    remote_models: [],
    existing_models: [],
    new_models: [
      {
        id: "deepseek-flash",
        name: "",
        client: "deepseek-flash",
        upstream: "deepseek-flash",
        selectable: true,
        lines: [
          {
            endpoint_id: "deepseek-deepseek-flash-anthropic",
            native_format: "anthropic_messages",
            base_url: "https://api.deepseek.com/anthropic",
            conflict: false,
            conflict_reason: null,
            op: { op: "endpoint.upsert", id: "deepseek-deepseek-flash-anthropic", priority: 100 },
          },
          {
            endpoint_id: "deepseek-deepseek-flash-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: false,
            conflict_reason: null,
            op: { op: "endpoint.upsert", id: "deepseek-deepseek-flash-chat", priority: 99 },
          },
        ],
      },
      {
        id: "deepseek-blocked",
        name: "",
        client: "deepseek-blocked",
        upstream: "deepseek-blocked",
        selectable: false,
        lines: [
          {
            endpoint_id: "deepseek-deepseek-blocked-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: true,
            conflict_reason: "endpoint_id_exists",
          },
        ],
      },
    ],
    local_only_models: [],
    sampled_at: "2026-12-22T00:00:00Z",
  };
}

test("默认勾选只包含可新增的模型，应用时只展开勾选模型的线路", () => {
  const data = result();
  const selected = defaultModelSyncSelection(data);
  assert.deepEqual([...selected], ["deepseek-flash"]);
  const ops = buildModelSyncOps(data, selected);
  assert.equal(ops.length, 2);
  assert.deepEqual(ops.map((op) => op.id), ["deepseek-deepseek-flash-anthropic", "deepseek-deepseek-flash-chat"]);
  assert.equal(buildModelSyncOps(data, new Set(["deepseek-blocked"])).length, 0);
  assert.equal(buildModelSyncTitle("DeepSeek", ops), "同步 DeepSeek 的模型清单（2 条线路）");
  assert.equal(buildModelSyncTitle("DeepSeek", []), "同步 DeepSeek 的模型清单");
});

test("错误文案与冲突提示覆盖稳定错误码", () => {
  assert.equal(modelSyncErrorText({ error: "models_http_error", status: 401 }), "模型列表接口返回 HTTP 401");
  assert.equal(modelSyncErrorText({ error: "credential_unavailable" }), "密钥不可用：确认密钥已入库，且网关总钥匙配置正确");
  assert.equal(modelSyncErrorText({ error: "custom_error", detail: "细节" }), "细节");
  assert.equal(modelSyncErrorText({ error: "unknown" }, 502), "unknown");
  assert.equal(modelSyncErrorText(null, 503), "检测失败（HTTP 503）");
  assert.equal(modelSyncConflictText("endpoint_id_exists"), "生成的线路编号已存在");
  assert.equal(modelSyncConflictText("base_url_missing"), "模板缺这个协议的默认地址");
  assert.equal(modelSyncConflictText(null), "有冲突");
});

function multiModelResult() {
  return {
    ok: true,
    provider_id: "deepseek",
    preset_id: "deepseek",
    preset_name: "DeepSeek",
    protocols: ["anthropic_messages", "openai_chat"],
    remote_count: 5,
    existing_count: 1,
    new_count: 3,
    local_only_count: 2,
    remote_models: [],
    existing_models: [{ id: "deepseek-v4-pro", name: "", endpoint_ids: ["deepseek-deepseek-v4-pro-anthropic"] }],
    new_models: [
      {
        id: "m-new",
        name: "New Model",
        client: "m-new",
        upstream: "m-new",
        selectable: true,
        lines: [
          {
            endpoint_id: "deepseek-m-new-anthropic",
            native_format: "anthropic_messages",
            base_url: "https://api.deepseek.com/anthropic",
            conflict: false,
            conflict_reason: null,
            op: {
              op: "endpoint.upsert",
              id: "deepseek-m-new-anthropic",
              provider_id: "deepseek",
              model_name: "m-new",
              native_format: "anthropic_messages",
              upstream_model: "m-new",
              base_url: "https://api.deepseek.com/anthropic",
              model_kind: "chat",
              priority: 100,
              enabled: true,
              context_window: 64000,
              max_output_tokens: 4096,
              input_modalities: ["text", "image"],
              effort_levels: ["low", "high"],
              effort_default: "high",
            },
          },
          {
            endpoint_id: "deepseek-m-new-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: false,
            conflict_reason: null,
            op: {
              op: "endpoint.upsert",
              id: "deepseek-m-new-chat",
              provider_id: "deepseek",
              model_name: "m-new",
              native_format: "openai_chat",
              upstream_model: "m-new",
              base_url: "https://api.deepseek.com",
              model_kind: "chat",
              priority: 99,
              enabled: true,
              context_window: 64000,
              max_output_tokens: 4096,
              input_modalities: ["text", "image"],
              effort_levels: ["low", "high"],
              effort_default: "high",
            },
          },
        ],
      },
      {
        id: "m-other",
        name: "Other Model",
        client: "m-other",
        upstream: "m-other",
        selectable: true,
        lines: [
          {
            endpoint_id: "deepseek-m-other-anthropic",
            native_format: "anthropic_messages",
            base_url: "https://api.deepseek.com/anthropic",
            conflict: false,
            conflict_reason: null,
            op: {
              op: "endpoint.upsert",
              id: "deepseek-m-other-anthropic",
              provider_id: "deepseek",
              model_name: "m-other",
              native_format: "anthropic_messages",
              upstream_model: "m-other",
              base_url: "https://api.deepseek.com/anthropic",
              model_kind: "chat",
              priority: 98,
              enabled: true,
            },
          },
        ],
      },
      {
        id: "m-blocked",
        name: "",
        client: "m-blocked",
        upstream: "m-blocked",
        selectable: false,
        lines: [
          {
            endpoint_id: "deepseek-m-blocked-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: true,
            conflict_reason: "endpoint_id_exists",
          },
        ],
      },
    ],
    local_only_models: [
      { model_name: "legacy", upstream_model: "legacy-up", endpoint_ids: ["deepseek-legacy-chat"] },
      { model_name: "other-local", upstream_model: "other-up", endpoint_ids: ["deepseek-other-local-chat"] },
    ],
    sampled_at: "2026-12-31T00:00:00Z",
  };
}

test("AC-1 页面与对话共用同步对话框，差异计数两线同源且检测只读", () => {
  const detail = readSource("pages/ProviderDetail.tsx");
  assert.match(detail, /canSyncModels =\s*canProbe && Boolean\(provider\?\.type\)/, "同步入口按 probe.run 权限与模板模型列表能力显示");
  assert.match(detail, /data-testid="provider-model-sync"/, "接入方详情页提供同步模型入口");
  assert.match(detail, /<ProviderModelSyncDialog/, "页面线挂载同步模型对话框");

  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /<ProviderModelSyncDialog/, "对话线复用同一同步模型对话框");
  const formOps = readSource("lib/chatFormOps.ts");
  assert.match(formOps, /model_sync:\s*modelSync/, "对话写表单 model_sync 转成模型同步动作");
  assert.match(formOps, /return \{ type: "modelSync", providerId, providerName/, "对话线把接入方编号交给同步对话框");

  const dialog = readSource("components/app/ProviderModelSyncDialog.tsx");
  for (const [label, key] of [
    ["上游返回", "remote_count"],
    ["本地已登记", "existing_count"],
    ["可新增模型", "new_count"],
    ["仅本地有", "local_only_count"],
  ]) {
    assert.ok(dialog.includes(label), `同步对话框缺少差异摘要项：${label}`);
    assert.ok(dialog.includes(`result?.${key}`), `同步对话框摘要应读取接口字段 ${key}`);
  }
  assert.ok(dialog.includes("仅本地有的模型（不会自动处理）"), "页面提示仅本地模型不会自动处理");
  assert.ok(dialog.includes("不会自动停用或删除本地已有模型"), "页面明确不自动删除本地专有线路");
  assert.doesNotMatch(dialog, /applyChange|planChange|\/api\/change/, "同步对话框只检测与生成候选，不直接调用变更接口");

  const lib = readSource("lib/providerModelSync.ts");
  assert.match(lib, /method:\s*"POST"/, "检测接口使用 POST");
  assert.ok(lib.includes("/model-sync"), "页面检测调用管理面 model-sync 接口");
});

test("AC-2 勾选新增只生成所选模型的 endpoint.upsert 线路", () => {
  const data = multiModelResult();
  const defaultSelected = defaultModelSyncSelection(data);
  assert.deepEqual([...defaultSelected].sort(), ["m-new", "m-other"], "默认只勾可新增模型，冲突模型不可选");

  const onlyNew = buildModelSyncOps(data, new Set(["m-new"]));
  assert.equal(onlyNew.length, 2, "只勾 m-new 时只生成它的两条协议线路");
  assert.deepEqual(onlyNew.map((op) => op.id), ["deepseek-m-new-anthropic", "deepseek-m-new-chat"]);
  assert.ok(onlyNew.every((op) => op.op === "endpoint.upsert"), "只生成 endpoint.upsert");
  assert.ok(onlyNew.every((op) => op.enabled === true && op.model_kind === "chat"), "新增线路启用且模型类型为 chat");
  assert.deepEqual(onlyNew.map((op) => op.priority), [100, 99]);
  assert.ok(onlyNew.every((op) => op.provider_id === "deepseek" && op.upstream_model === "m-new"));
  assert.equal(onlyNew[0].context_window, 64000, "模板字段带到线路");
  assert.equal(onlyNew[0].max_output_tokens, 4096);
  assert.deepEqual(onlyNew[0].input_modalities, ["text", "image"]);
  assert.deepEqual(onlyNew[0].effort_levels, ["low", "high"]);
  assert.equal(onlyNew[0].effort_default, "high");
  assert.ok(!JSON.stringify(onlyNew).includes("m-other"), "未勾选模型不得生成改动");
  assert.ok(!JSON.stringify(onlyNew).includes("legacy-up"), "仅本地模型不得生成改动");
  assert.ok(!onlyNew.some((op) => op.op !== "endpoint.upsert"), "不生成停用或删除操作");

  const onlyOther = buildModelSyncOps(data, new Set(["m-other"]));
  assert.deepEqual(onlyOther.map((op) => op.id), ["deepseek-m-other-anthropic"]);
  assert.equal(buildModelSyncOps(data, new Set()).length, 0, "一个都不勾时不生成操作");
  assert.equal(buildModelSyncOps(data, new Set(["m-blocked"])).length, 0, "冲突模型不可选");
  assert.equal(buildModelSyncTitle("DeepSeek", onlyNew), "同步 DeepSeek 的模型清单（2 条线路）");
});

test("AC-2 同步模型确认卡三项齐备：改了什么、影响哪些模型组、是否需要重载", () => {
  const changes = [
    { op: "endpoint.upsert", id: "deepseek-m-new-anthropic" },
    { op: "endpoint.upsert", id: "deepseek-m-new-chat" },
  ];
  const impact = { available: true, model_groups: ["m-new"], organizations: [], keys: 0, calls: 0 };
  const modelLine = describeModelImpact(impact, changes);
  assert.equal(modelLine, "m-new");
  const whatLine = "2 条——新增接入点 deepseek-m-new-anthropic；新增接入点 deepseek-m-new-chat";
  assert.equal(confirmCardReady(whatLine, modelLine, "需要，应用后会自动重载"), true);
  assert.equal(confirmCardReady(whatLine, describeModelImpact({ ...impact, available: false }, changes), "需要，应用后会自动重载"), false);
  assert.equal(confirmCardReady(whatLine, modelLine, ""), false);
});

test("AC-2 双线接线：同步候选交给既有确认卡，取消只关闭不落库", () => {
  const detail = readSource("pages/ProviderDetail.tsx");
  const panel = readSource("components/app/AgentPanel.tsx");
  const dialog = readSource("components/app/ProviderModelSyncDialog.tsx");
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const sharedConfirm = readSource("components/app/ActionConfirmDialog.tsx");

  assert.match(detail, /setPending\(\{ title, ops \}\)/, "页面线把勾选结果交给既有变更预览/确认卡");
  assert.match(detail, /<PlanApplyDialog/, "页面线使用同一确认卡");
  assert.match(panel, /setModelSync\(\{ providerId: outcome\.providerId, providerName: outcome\.providerName \}\)/, "对话线打开同一同步对话框");
  assert.match(panel, /setPending\(\{ title, ops \}\)/, "对话线把勾选结果交给同一变更预览/确认卡");
  assert.match(panel, /<PlanApplyDialog/, "对话线使用同一确认卡");
  assert.match(dialog, /onPropose\(buildModelSyncTitle\(providerName, ops\), ops\)/, "同步对话框只把所选 ops 交给 onPropose");
  assert.match(dialog, /disabled=\{!result \|\| ops\.length === 0\}/, "没有勾选线路时不能进入预览");
  assert.doesNotMatch(dialog, /applyChange|planChange|\/api\/change/, "同步对话框不直接触达计划或应用");

  assert.match(planDialog, /confirmCardReady\(whatLine, modelLine, reloadLine\)/, "确认卡三项齐备才可确认");
  // #235：三项标签迁到共享 ActionConfirmDialog；重载提示与禁用/apply 接线仍由 PlanApplyDialog 负责。
  for (const text of ["改了什么：", "影响哪些模型组：", "是否需要重载："]) {
    assert.ok(sharedConfirm.includes(text), `共享确认卡缺少内容：${text}`);
  }
  assert.ok(planDialog.includes("需要，应用后会自动重载"), "确认卡缺少内容：需要，应用后会自动重载");
  assert.match(planDialog, /<ActionConfirmDialog[\s\S]*onOpenChange=\{onOpenChange\}/, "PlanApplyDialog 复用共享确认卡");
  assert.match(sharedConfirm, /onClick=\{\(\) => onOpenChange\(false\)\}[^>]*>[\s\S]*?取消\s*<\/Button>/, "共享确认卡取消只关闭确认卡，不调用 apply");
  assert.match(planDialog, /applyChange\(/, "只有确认并应用才调用既有 apply 链路");
});

test("AC-3 页面错误文案覆盖检测稳定错误码，失败留在对话框给出原因", () => {
  const cases = [
    ["invalid_provider_id", "接入方编号不合法"],
    ["registry_not_configured", "管理面没有接登记库"],
    ["registry_unreadable", "登记库读不了"],
    ["provider_not_found", "找不到这个接入方"],
    ["models_url_missing", "这个接入方的模板没有模型列表接口，无法同步"],
    ["credential_unavailable", "密钥不可用：确认密钥已入库，且网关总钥匙配置正确"],
    ["models_unreachable", "模型列表接口连不上"],
    ["models_invalid_json", "模型列表接口返回的不是 JSON"],
    ["gateway_unreachable", "网关不可达"],
    ["gateway_invalid_json", "网关返回格式不对"],
    ["admin_token_not_configured", "管理面没配置网关令牌"],
  ];
  for (const [code, text] of cases) {
    assert.equal(modelSyncErrorText({ error: code }), text, code);
  }
  assert.equal(modelSyncErrorText({ error: "models_http_error", status: 500 }), "模型列表接口返回 HTTP 500");

  const dialog = readSource("components/app/ProviderModelSyncDialog.tsx");
  assert.ok(dialog.includes('kind="error"'), "检测失败展示错误态");
  assert.ok(dialog.includes('title="检测失败"'), "检测失败标题明确");
  assert.ok(dialog.includes("description={state.detail}"), "检测失败展示服务端原因");
  assert.ok(dialog.includes("onRetry"), "检测失败可重试");
  assert.ok(dialog.includes("只读外部模型列表，不写登记库"), "对话框注明检测只读");
  assert.match(dialog, /disabled=\{!result \|\| ops\.length === 0\}/, "失败时没有结果，不能生成新增线路");
});
