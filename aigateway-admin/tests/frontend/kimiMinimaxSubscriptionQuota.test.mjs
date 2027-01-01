import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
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

const { buildProviderWizardSubmit } = await import("../../src/lib/providerWizardOps.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { deriveCredentialRef } = await import("../../src/lib/providers.ts");

// 议题 #193 AC-1：页面新建向导与对话写表单在 kimi-coding / minimax-coding 订阅型模板下
// 产出同一份 provider.upsert / provider.set_secret / endpoint.upsert 变更文档。
// 模板数据直接读取网关模板目录，避免测试夹具与真实模板漂移。
const repoRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const presetCatalog = JSON.parse(readFileSync(join(repoRoot, "gateway", "provider-presets.json"), "utf8"));

function presetOf(presetId) {
  const preset = presetCatalog.presets.find((item) => item.preset_id === presetId);
  assert.ok(preset, `模板目录应包含 ${presetId}`);
  return preset;
}

function wizardInput(template, overrides = {}) {
  const models = template.default_models.map((model) => ({ id: model.client, name: "" }));
  return {
    template,
    id: "kimi-plan-1",
    name: "Kimi 主账号",
    secret: "sk-test-secret-123456",
    website: "",
    apiKeyUrl: "",
    sortOrder: "",
    models,
    selectedModels: new Set([models[0].id]),
    subTemplates: [],
    subs: [],
    subscriptionId: "",
    subscriptionIds: [],
    plans: [],
    providers: [],
    endpoints: [],
    ...overrides,
  };
}

function selectedOps(outcome, opName) {
  assert.ok(!("notice" in outcome), outcome.notice);
  return outcome.ops.filter((op) => op.op === opName);
}

test("AC-1 页面向导：kimi-coding 模板生成 provider.upsert type=模板键、加密密钥 op 与按模板协议/地址的启用线路", () => {
  const template = presetOf("kimi-coding");
  const [firstModel, secondModel] = template.default_models.slice(0, 2);
  const outcome = buildProviderWizardSubmit(
    wizardInput(template, {
      id: "kimi-plan-1",
      name: "Kimi 主账号",
      selectedModels: new Set([firstModel.client, secondModel.client]),
    }),
  );
  assert.ok(!("notice" in outcome), outcome.notice);

  const [providerOp] = selectedOps(outcome, "provider.upsert");
  assert.equal(providerOp.id, "kimi-plan-1");
  assert.equal(providerOp.name, "Kimi 主账号");
  assert.equal(providerOp.type, "kimi-coding");
  assert.equal(providerOp.enabled, true);
  assert.equal(providerOp.credential_ref, deriveCredentialRef("kimi-plan-1"));

  const [secretOp] = selectedOps(outcome, "provider.set_secret");
  assert.equal(secretOp.id, "kimi-plan-1");
  assert.equal(secretOp.secret, "sk-test-secret-123456");

  const endpoints = selectedOps(outcome, "endpoint.upsert");
  assert.equal(endpoints.length, 2 * template.protocols.length);
  assert.deepEqual(
    [...new Set(endpoints.map((op) => op.native_format))].sort(),
    [...template.protocols].sort(),
  );
  for (const op of endpoints) {
    assert.equal(op.provider_id, "kimi-plan-1");
    assert.equal(op.enabled, true);
    assert.equal(op.model_kind, "chat");
    assert.equal(op.base_url, template.base_urls[op.native_format]);
    assert.equal(op.model_version, undefined);
  }
  const proLines = endpoints.filter((op) => op.model_name === firstModel.client);
  assert.equal(proLines.length, template.protocols.length);
  for (const op of proLines) {
    assert.equal(op.upstream_model, firstModel.upstream ?? firstModel.client);
  }
});

test("AC-1 页面向导：minimax-coding 模板生成两条协议线路且地址取模板声明", () => {
  const template = presetOf("minimax-coding");
  const [firstModel] = template.default_models;
  const outcome = buildProviderWizardSubmit(
    wizardInput(template, {
      id: "minimax-plan-1",
      name: "MiniMax 主账号",
      selectedModels: new Set([firstModel.client]),
    }),
  );
  assert.ok(!("notice" in outcome), outcome.notice);

  const [providerOp] = selectedOps(outcome, "provider.upsert");
  assert.equal(providerOp.type, "minimax-coding");
  assert.equal(providerOp.id, "minimax-plan-1");

  const endpoints = selectedOps(outcome, "endpoint.upsert");
  assert.deepEqual(endpoints.map((op) => op.native_format).sort(), [...template.protocols].sort());
  for (const op of endpoints) {
    assert.equal(op.provider_id, "minimax-plan-1");
    assert.equal(op.enabled, true);
    assert.equal(op.model_name, firstModel.client);
    assert.equal(op.upstream_model, firstModel.upstream ?? firstModel.client);
    assert.equal(op.base_url, template.base_urls[op.native_format]);
    assert.equal(op.model_kind, "chat");
  }
  selectedOps(outcome, "provider.set_secret");
});

test("AC-1 页面向导：非法输入与模板缺默认地址被拦截且不产出 ops", () => {
  const template = presetOf("kimi-coding");
  const invalidId = buildProviderWizardSubmit(wizardInput(template, { id: "Bad ID" }));
  assert.ok("notice" in invalidId);
  assert.match(invalidId.notice, /编号/);

  const duplicate = buildProviderWizardSubmit(
    wizardInput(template, { providers: [{ id: "kimi-plan-1" }] }),
  );
  assert.ok("notice" in duplicate);
  assert.match(duplicate.notice, /已经有了/);

  const missingSecret = buildProviderWizardSubmit(wizardInput(template, { secret: "   " }));
  assert.ok("notice" in missingSecret);
  assert.match(missingSecret.notice, /密钥/);

  const badSort = buildProviderWizardSubmit(wizardInput(template, { sortOrder: "abc" }));
  assert.ok("notice" in badSort);
  assert.match(badSort.notice, /排序/);

  const missingBaseUrl = buildProviderWizardSubmit(
    wizardInput(
      {
        ...template,
        base_urls: { ...template.base_urls, anthropic_messages: "" },
      },
      { selectedModels: new Set([template.default_models[0].client]) },
    ),
  );
  assert.ok("notice" in missingBaseUrl);
  assert.match(missingBaseUrl.notice, /默认地址/);
});

test("AC-1 双线一致：对话表单与页面向导对 kimi-coding/minimax-coding 产出同一份 provider/secret/endpoint ops", async () => {
  for (const presetId of ["kimi-coding", "minimax-coding"]) {
    const template = presetOf(presetId);
    const providerId = `${presetId}-parity`;
    const secret = "sk-parity-secret-123456";
    const name = `${template.name} 对比`;
    const modelId = template.default_models[0].client;
    const wizard = buildProviderWizardSubmit(
      wizardInput(template, { id: providerId, name, secret, selectedModels: new Set([modelId]) }),
    );
    assert.ok(!("notice" in wizard), `${presetId}: ${wizard.notice}`);

    const credentialRef = deriveCredentialRef(providerId);
    const chatProvider = await buildChatFormOutcome(
      "plan_provider_upsert",
      {
        id: providerId,
        name,
        enabled: "true",
        type: template.preset_id,
        logo_color: template.brand_color ?? "",
      },
      { credential_ref: credentialRef },
    );
    assert.equal(chatProvider.type, "pending");
    assert.deepEqual(chatProvider.ops, [wizard.ops.find((op) => op.op === "provider.upsert")]);

    const chatSecret = await buildChatFormOutcome("plan_provider_set_secret", {
      id: providerId,
      secret,
    });
    assert.equal(chatSecret.type, "pending");
    assert.deepEqual(chatSecret.ops, [wizard.ops.find((op) => op.op === "provider.set_secret")]);

    const wizardEndpoints = wizard.ops.filter((op) => op.op === "endpoint.upsert");
    assert.ok(wizardEndpoints.length > 0);
    for (const endpoint of wizardEndpoints) {
      const outcome = await buildChatFormOutcome("plan_endpoint_upsert", {
        id: endpoint.id,
        provider_id: endpoint.provider_id,
        model_name: endpoint.model_name,
        native_format: endpoint.native_format,
        upstream_model: endpoint.upstream_model,
        base_url: endpoint.base_url,
        model_kind: endpoint.model_kind,
        priority: String(endpoint.priority),
        enabled: "true",
        context_window: endpoint.context_window === undefined ? "" : String(endpoint.context_window),
        max_output_tokens: endpoint.max_output_tokens === undefined ? "" : String(endpoint.max_output_tokens),
        input_modalities: (endpoint.input_modalities ?? []).join(","),
        effort_levels: (endpoint.effort_levels ?? []).join(","),
        effort_default: endpoint.effort_default ?? "",
      });
      assert.equal(outcome.type, "pending", `${presetId} ${endpoint.id}`);
      assert.deepEqual(outcome.ops, [endpoint], `${presetId} ${endpoint.id}`);
    }
  }
});
