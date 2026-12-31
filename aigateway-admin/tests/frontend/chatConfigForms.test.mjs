import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const adminRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const sourceRoot = join(adminRoot, "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

function pythonFormBlock(source, kind, nextKind) {
  const start = source.indexOf(`"${kind}": {`);
  const end = source.indexOf(`"${nextKind}": {`, start + 1);
  assert.ok(start >= 0 && end > start, `config_forms.py 缺少 ${kind} 表单定义`);
  return source.slice(start, end);
}

function pythonFieldNames(block) {
  return [...block.matchAll(/_field\("([a-z_]+)"/g)].map((match) => match[1]);
}

test("AC-1 plan_provider_upsert 未指定编号新建与已有停用接入方都产出 provider.upsert 预览计划", async () => {
  const created = await buildChatFormOutcome("plan_provider_upsert", {
    id: "verify-120",
    name: "测试接入方",
    enabled: "true",
  });
  assert.deepEqual(created, {
    type: "pending",
    title: "对话表单：新建 / 修改接入方 verify-120",
    ops: [
      {
        op: "provider.upsert",
        id: "verify-120",
        name: "测试接入方",
        credential_ref: "VERIFY_120_API_KEY",
        enabled: true,
      },
    ],
  });

  const edited = await buildChatFormOutcome(
    "plan_provider_upsert",
    {
      id: "deepseek",
      name: "DeepSeek",
      enabled: "false",
      logo: "logo.svg",
      logo_color: "#4d6bfe",
      type: "deepseek",
      website: "https://www.deepseek.com",
      api_key_url: "https://platform.deepseek.com/api_keys",
      sort_order: "5",
    },
    { credential_ref: "DEEPSEEK_API_KEY" }
  );
  assert.deepEqual(edited, {
    type: "pending",
    title: "对话表单：新建 / 修改接入方 deepseek",
    ops: [
      {
        op: "provider.upsert",
        id: "deepseek",
        name: "DeepSeek",
        credential_ref: "DEEPSEEK_API_KEY",
        enabled: false,
        logo: "logo.svg",
        logo_color: "#4d6bfe",
        type: "deepseek",
        website: "https://www.deepseek.com",
        api_key_url: "https://platform.deepseek.com/api_keys",
        sort_order: 5,
      },
    ],
  });
});

test("AC-1 plan_endpoint_upsert 预填值产出 endpoint.upsert 预览计划，停用状态与可选字段带入", async () => {
  const edited = await buildChatFormOutcome("plan_endpoint_upsert", {
    id: "e-off",
    provider_id: "deepseek",
    model_name: "deepseek-v4",
    native_format: "anthropic_messages",
    upstream_model: "deepseek-v4",
    base_url: "https://api.deepseek.com/anthropic",
    model_kind: "chat",
    priority: "10",
    enabled: "false",
    model_version: "2026-12-01",
    context_window: "64000",
    max_output_tokens: "8192",
    input_modalities: "text, image",
    effort_levels: "low, high",
    effort_default: "high",
  });
  assert.deepEqual(edited, {
    type: "pending",
    title: "对话表单：新建 / 修改接入点 e-off",
    ops: [
      {
        op: "endpoint.upsert",
        id: "e-off",
        provider_id: "deepseek",
        model_name: "deepseek-v4",
        native_format: "anthropic_messages",
        upstream_model: "deepseek-v4",
        base_url: "https://api.deepseek.com/anthropic",
        model_kind: "chat",
        priority: 10,
        enabled: false,
        model_version: "2026-12-01",
        context_window: 64000,
        max_output_tokens: 8192,
        input_modalities: ["text", "image"],
        effort_levels: ["low", "high"],
        effort_default: "high",
      },
    ],
  });

  const created = await buildChatFormOutcome("plan_endpoint_upsert", {
    id: "verify-120-ep",
    provider_id: "kimi",
    model_name: "verify-120-model",
    native_format: "openai_chat",
    upstream_model: "verify-120-model",
    base_url: "https://example.test/v1",
    model_kind: "chat",
    priority: "100",
    enabled: "true",
  });
  assert.deepEqual(created, {
    type: "pending",
    title: "对话表单：新建 / 修改接入点 verify-120-ep",
    ops: [
      {
        op: "endpoint.upsert",
        id: "verify-120-ep",
        provider_id: "kimi",
        model_name: "verify-120-model",
        native_format: "openai_chat",
        upstream_model: "verify-120-model",
        base_url: "https://example.test/v1",
        model_kind: "chat",
        priority: 100,
        enabled: true,
      },
    ],
  });
});

test("AC-1 A2UI 表单必填拦截、字段预填与帮助渲染接线", () => {
  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /data-testid="a2ui-form"/, "对话表单有可识别的表单渲染区");
  assert.match(surface, /field\.value !== undefined && field\.value !== null/, "预填值来自服务端字段 value");
  assert.match(surface, /initial\[field\.name\] = String\(field\.value\)/, "预填值进入表单初始状态");
  assert.match(surface, /errors\?: Record<string, string>/, "逐字段错误由服务端 /api/forms/validate 传入");
  assert.match(surface, /const fieldErrors = errors \?\? \{\}/, "字段错误按字段名回填到表单");
  assert.match(surface, /aria-invalid=\{fieldError \? true : undefined\}/, "校验失败字段标出 aria-invalid");
  assert.match(surface, /role="alert"[\s\S]*?\{fieldError\}/, "字段错误以中文提示显示在字段下方");
  assert.match(surface, /field\.type === "select" && field\.options/, "枚举字段按 options 渲染为下拉选择");
  assert.match(surface, /field\.type === "checkbox"/, "复选框字段单独渲染");
  assert.match(surface, /field\.type === "textarea"/, "文本域字段单独渲染");
  assert.match(surface, /field\.type === "datetime"/, "日期时间字段单独渲染");
  assert.match(surface, /field\.type === "password"/, "密码框字段单独渲染");
  assert.match(surface, /field\.help \?/, "字段格式帮助提示渲染（无错误时显示）");
  assert.match(surface, /onAction\(String\(item\.action \?\? ""\), submitted,/, "提交把表单动作、值与默认字段交给回调");

  const panel = readSource("components/app/AgentPanel.tsx");
  assert.match(panel, /import \{ A2uiSurface.*\} from "@\/components\/app\/a2ui\/A2uiSurface"/, "AgentPanel 渲染 A2UI 表单");
  assert.match(panel, /validateForm\(actionKind, values\)/, "提交前调用服务端 /api/forms/validate 校验");
  assert.match(panel, /const errors = formErrorMap\(validation\.errors\)[\s\S]*?setFieldErrors\(errors\)/, "必填与字段错误映射回表单");
  assert.match(panel, /<A2uiSurface state=\{turn\.surface\} onAction=\{onAction\} errors=\{fieldErrors\} \/>/, "表单提交走 onAction 并接收字段错误");
  assert.match(panel, /const outcome = await buildChatFormOutcome\(name, values, defaults\)/, "提交先由纯函数拼变更结果");
  assert.match(panel, /setPending\(\{[\s\S]*?title: outcome\.title,[\s\S]*?ops: outcome\.ops,[\s\S]*?form: actionKind \? \{ kind: actionKind, values \} : undefined,/, "待确认计划连同表单值交给预览确认框");
  assert.match(panel, /<PlanApplyDialog[\s\S]*?ops=\{pending\?\.ops \?\? null\}/, "待确认 ops 传入 PlanApplyDialog");
});

test("AC-1/AC-2 对话表单与页面表单字段含义一致并走同一预览确认链路", () => {
  const configForms = readFileSync(join(adminRoot, "server/chat/forms/config_forms.py"), "utf8");
  const providerServerFields = pythonFieldNames(pythonFormBlock(configForms, "provider_upsert", "provider_set_secret"));
  const endpointServerFields = pythonFieldNames(pythonFormBlock(configForms, "endpoint_upsert", "endpoint_disable"));

  const providerPageKeys = ["id", "name", "enabled", "logo", "logo_color", "type", "website", "api_key_url", "sort_order"];
  for (const key of providerPageKeys) {
    assert.ok(providerServerFields.includes(key), `对话接入方表单缺少字段 ${key}`);
  }
  const endpointPageKeys = [
    "id",
    "provider_id",
    "model_name",
    "native_format",
    "upstream_model",
    "base_url",
    "model_kind",
    "priority",
    "enabled",
    "model_version",
    "context_window",
    "max_output_tokens",
    "input_modalities",
    "effort_levels",
    "effort_default",
  ];
  for (const key of endpointPageKeys) {
    assert.ok(endpointServerFields.includes(key), `对话接入点表单缺少字段 ${key}`);
  }

  const providerSheet = readSource("components/app/ProviderEditSheet.tsx");
  assert.match(providerSheet, /op: "provider\.upsert"/, "页面编辑接入方产出同一 provider.upsert 操作");
  assert.match(providerSheet, /credential_ref: provider\.credential_ref/, "页面保留已有 credential_ref");
  for (const key of ["name", "logo", "logo_color", "type", "website", "api_key_url", "sort_order", "enabled"]) {
    assert.ok(providerSheet.includes(key), `页面接入方表单缺少与对话表单一致的字段 ${key}`);
  }
  assert.match(providerSheet, /onSubmit\(\[op\], \{ kind: "provider_upsert", values \}\)/, "页面接入方提交变更文档与表单值");

  const endpointSheet = readSource("components/app/EndpointFormSheet.tsx");
  assert.match(endpointSheet, /op: "endpoint\.upsert"/, "页面接入点产出同一 endpoint.upsert 操作");
  for (const key of endpointPageKeys) {
    assert.ok(endpointSheet.includes(key), `页面接入点表单缺少与对话表单一致的字段 ${key}`);
  }
  assert.match(endpointSheet, /onSubmit\(\[op\], \{ kind: "endpoint_upsert", values \}\)/, "页面接入点提交变更文档与表单值");

  const providersPage = readSource("pages/Providers.tsx");
  assert.match(providersPage, /<ProviderEditSheet[\s\S]*?onSubmit=\{\(ops, form\) => \{[\s\S]*?setPending\(\{ title, ops, form \}\)/, "接入方页面表单连同表单值提交进预览确认框");
  assert.match(providersPage, /<PlanApplyDialog[\s\S]*?ops=\{pending\?\.ops \?\? null\}/, "接入方页面走 PlanApplyDialog");

  const upstreamsPage = readSource("pages/Upstreams.tsx");
  assert.match(upstreamsPage, /<EndpointFormSheet[\s\S]*?onSubmit=\{\(ops, form\) => \{[\s\S]*?setPending\(\{ title, ops, form \}\)/, "接入点页面表单连同表单值提交进预览确认框");
  assert.match(upstreamsPage, /<PlanApplyDialog[\s\S]*?ops=\{pending\?\.ops \?\? null\}/, "接入点页面走 PlanApplyDialog");

  const changes = readSource("lib/changes.ts");
  assert.match(changes, /"\/api\/change\/plan"/, "预览调用共用变更计划接口");
  assert.match(changes, /"\/api\/change\/apply"/, "确认调用共用变更应用接口");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /planChange\(ops, title, proposalId, form\)/, "打开确认框先预览（plan）并携带表单值");
  assert.match(dialog, /ActionConfirmDialog/, "计划确认框复用共享确认卡");
  assert.match(dialog, /onConfirm=\{runApply\}/, "确认由共享确认卡回调触发");
  assert.match(dialog, /const runApply = async \(password: string\)/, "确认操作单独入口");
  assert.ok(dialog.indexOf("applyChange(") > dialog.indexOf("const runApply = async"), "应用（apply）只在确认后发生");
  assert.match(dialog, /await applyChange\(/, "确认后调用共用变更应用接口");
});

test("AC-2 模型未出表单或不可用时对话侧零变更，预览确认先 plan 后 apply", () => {
  const chatFormOps = readSource("lib/chatFormOps.ts");
  assert.ok(!chatFormOps.includes("/api/change/apply"), "对话表单拼装不直接调用应用接口");
  assert.ok(!chatFormOps.includes("applyChange("), "对话表单拼装不直接应用变更");
  assert.match(chatFormOps, /const providerUpsert: OpsHandler = \(ctx\) =>/, "对话接入方表单只产出 ops");
  assert.match(chatFormOps, /const endpointUpsert: OpsHandler = \(ctx\) =>/, "对话接入点表单只产出 ops");

  const panel = readSource("components/app/AgentPanel.tsx");
  assert.ok(!panel.includes("applyChange("), "对话面板不直接应用变更");
  assert.match(panel, /outcome\.type === "pending"[\s\S]*?setPending\(\{[\s\S]*?title: outcome\.title,[\s\S]*?ops: outcome\.ops,[\s\S]*?form: actionKind/, "对话提交仅进入待确认预览并携带表单值");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.equal((dialog.match(/applyChange\(/g) ?? []).length, 1, "整个确认框只有确认操作会调用 applyChange");
  assert.match(dialog, /planChange\(ops, title, proposalId, form\)/, "预览调用共用 plan 接口并携带表单值");
  assert.match(dialog, /ActionConfirmDialog/, "确认框复用共享确认卡");
  assert.match(dialog, /onConfirm=\{runApply\}/, "确认由共享确认卡回调触发");
  assert.match(dialog, /const runApply = async[\s\S]*?await applyChange\(/, "确认后才进入应用步骤");

  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /case "Form":\s*\n\s*return <A2uiForm item=\{item\} onAction=\{onAction\} errors=\{errors\} \/>/, "只有对话返回 Form 组件时渲染表单");
  assert.match(surface, /const submit = \(\) => \{[\s\S]*?onAction\(String\(item\.action \?\? ""\), submitted,/, "表单只在用户点击提交时才触发动作");
});
