import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { buildProviderWizardSubmit } from "../../src/lib/providerWizardOps.ts";

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const readSource = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const preset = {
  preset_id: "kimi-coding",
  name: "Kimi Coding Plan",
  family: "Moonshot",
  category: "official",
  protocols: ["anthropic_messages", "openai_chat"],
  base_urls: {
    anthropic_messages: "https://api.kimi.com/coding",
    openai_chat: "https://api.kimi.com/coding/v1",
  },
  icon_key: "kimi",
  brand_color: "#000000",
  website: null,
  api_key_url: null,
  default_models: [
    { client: "kimi-k3.1-pro", upstream: "k3.1-pro", context_window: 1048576 },
    { client: "k3.2-flash", upstream: "k3.2-flash" },
    { client: "kimi-k3.3-new", upstream: "k3.3-new" },
    { client: "k3-old-b", upstream: "k3-old-b" },
  ],
};

const template = {
  template_id: "kimi-code-pro",
  preset_id: "kimi-coding",
  provider_name: "Kimi Code",
  product_line: "kimi_code",
  plan_id: "kimi-code-pro",
  tier: "Pro",
  name: "Kimi Code Pro",
  models: ["kimi-k3.1-pro", "k3.2-flash", "kimi-k3.3-new"],
  currency: "CNY",
  terms: [
    { term: "month", label: "连续包月", price_micros: 199000000 },
    { term: "year", label: "连续包年", price_micros: 1908000000 },
  ],
  price_json: { cycle: "month", price_micros: 199000000, term_prices: { year: 1908000000 } },
  quotas_json: { pools: [] },
  credit_charge_json: { mode: "coefficient", coefficient: "1" },
  rate_limits_json: { allowed_models: ["kimi-k3.1-pro", "k3.2-flash", "kimi-k3.3-new"] },
  overage_json: { mode: "credit_pack" },
  eligibility_json: { key_isolation: "shared" },
  unmodeled_terms: [],
  source: { label: "test", url: "https://example.test", captured_at: "2026-12-23" },
};

const subscription = (overrides = {}) => ({
  id: "sub-kimi-existing",
  provider_id: "kimi-coding",
  plan_id: "kimi-code-pro",
  plan_version: 1,
  provider_account_ref: "acct-1",
  starts_at: "2026-12-01T00:00:00Z",
  ends_at: null,
  paid_amount_micros: 199000000,
  currency: "CNY",
  auto_renew: true,
  status: "active",
  note: "",
  plan_name: "Kimi Code Pro",
  plan_tier: "Pro",
  product_line: "kimi_code",
  plan_currency: "CNY",
  price_json: template.price_json,
  quotas_json: template.quotas_json,
  credit_charge_json: template.credit_charge_json,
  allowed_models: ["kimi-k3.1-pro", "k3.2-flash", "kimi-k3.3-new"],
  provider_name: "Kimi Code",
  provider_type: "kimi-coding",
  preset_id: "kimi-coding",
  bindings: [],
  effective_state: "active",
  ...overrides,
});

const baseInput = (overrides = {}) => ({
  template: preset,
  id: "kimi-new-provider",
  name: "Kimi 主账号",
  secret: "sk-test-secret-123456",
  website: "",
  apiKeyUrl: "",
  sortOrder: "",
  models: [{ id: "k3.1-pro", name: "" }, { id: "k3.3-new", name: "" }],
  selectedModels: new Set(["k3.1-pro", "k3.3-new"]),
  subTemplates: [template],
  subs: [subscription()],
  subscriptionId: "sub-kimi-existing",
  subscriptionMode: "existing",
  newSubscription: null,
  subscriptionIds: ["sub-kimi-existing"],
  plans: [],
  providers: [],
  endpoints: [],
  ...overrides,
});

const allOps = (outcome) => [
  ...(outcome.ops ?? []),
  ...((outcome.postSteps ?? []).flatMap((step) => step.ops ?? [])),
];

test("AC-1/AC-3 既有 Kimi 订阅勾选模板新增模型提交成功，只生成绑定操作", () => {
  const outcome = buildProviderWizardSubmit(baseInput());
  assert.ok(!("notice" in outcome), outcome.notice);
  const endpoints = outcome.ops.filter((op) => op.op === "endpoint.upsert");
  assert.deepEqual(
    [...new Set(endpoints.map((op) => op.model_name))].sort(),
    ["kimi-k3.1-pro", "kimi-k3.3-new"],
    "模板新增模型按 client 别名归一后创建线路",
  );
  const ops = allOps(outcome);
  assert.equal(ops.filter((op) => String(op.op).startsWith("billing_plan")).length, 0,
    "既有订阅路径不得生成 billing_plan.publish 或 billing_plan_holding.upsert");
  assert.equal(outcome.postSteps.length, 1);
  assert.deepEqual(outcome.postSteps[0].ops, [{
    op: "subscription_binding.upsert",
    holding_id: "sub-kimi-existing",
    scope_kind: "provider_id",
    scope_value: "kimi-new-provider",
  }]);
});

test("AC-2 刷新后已不在上游返回列表的模型保留并阻止提交，不静默丢弃", () => {
  const outcome = buildProviderWizardSubmit(baseInput({
    models: [{ id: "k3.1-pro", name: "" }],
    selectedModels: new Set(["k3.1-pro", "k3.2-flash"]),
  }));
  assert.ok("notice" in outcome, "保留不在当前上游列表的已选模型时必须阻止预览与提交");
  assert.match(outcome.notice, /k3\.2-flash/);
  assert.match(outcome.notice, /不可用|不在|可用/);
});

test("AC-2 已选模型不在模板侧可用集时列出并阻止提交", () => {
  const outcome = buildProviderWizardSubmit(baseInput({
    subs: [subscription({ allowed_models: ["kimi-k3.1-pro"] })],
    models: [{ id: "k3.1-pro", name: "" }, { id: "k3.2-flash", name: "" }],
    selectedModels: new Set(["k3.1-pro", "k3.2-flash"]),
  }));
  assert.ok("notice" in outcome, "不在模板侧可用集的模型不得提交");
  assert.match(outcome.notice, /k3\.2-flash/);
});

test("AC-2 空可用集且无通配符按没有可用模型拦截，显式通配符才放行", () => {
  const blocked = buildProviderWizardSubmit(baseInput({
    subs: [subscription({ allowed_models: [] })],
    models: [{ id: "k3.1-pro", name: "" }],
    selectedModels: new Set(["k3.1-pro"]),
  }));
  assert.ok("notice" in blocked, "Kimi 订阅可用集为空且不含 * 时按没有可用模型拦截");

  const allowed = buildProviderWizardSubmit(baseInput({
    subs: [subscription({ allowed_models: ["*"] })],
    models: [{ id: "k3.1-pro", name: "" }],
    selectedModels: new Set(["k3.1-pro"]),
  }));
  assert.ok(!("notice" in allowed), allowed.notice);
  assert.ok(allowed.ops.some((op) => op.op === "endpoint.upsert"));
});

test("AC-3 新建订阅模式按当前模板模型校验，越界模型阻止", () => {
  const ok = buildProviderWizardSubmit(baseInput({
    subscriptionMode: "new",
    newSubscription: { template, term: "year", startDate: "2026-12-23", accountRef: "acct-1", autoRenew: true },
    models: [{ id: "k3.3-new", name: "" }],
    selectedModels: new Set(["k3.3-new"]),
    subscriptionIds: [],
  }));
  assert.ok(!("notice" in ok), ok.notice);
  assert.ok(allOps(ok).some((op) => op.op === "billing_plan.publish"));
  assert.ok(allOps(ok).some((op) => op.op === "billing_plan_holding.upsert"));

  const outside = buildProviderWizardSubmit(baseInput({
    subscriptionMode: "new",
    newSubscription: {
      template: { ...template, models: ["kimi-k3.1-pro"] },
      term: "year", startDate: "2026-12-23", accountRef: "acct-1", autoRenew: true,
    },
    models: [{ id: "k3.3-new", name: "" }],
    selectedModels: new Set(["k3.3-new"]),
    subscriptionIds: [],
  }));
  assert.ok("notice" in outside, "超出当前模板条目的模型不得新建订阅");
  assert.match(outside.notice, /kimi-k3\.3-new|k3\.3-new/);
});

test("AC-1/AC-2 向导接线：不从订阅列表隐藏旧订阅、选中即展示可用范围、模型区禁用不可用项并保留已选", () => {
  const wizard = readSource("components", "app", "ProviderWizard.tsx");
  const subSection = readSource("components", "app", "provider-wizard", "WizardSubscriptionSection.tsx");
  const modelsSection = readSource("components", "app", "provider-wizard", "WizardModelsSection.tsx");

  const eligibleStart = wizard.indexOf("const eligible =");
  assert.ok(eligibleStart >= 0, "ProviderWizard 应保留订阅候选计算");
  const eligibleEnd = wizard.indexOf("setSubs(", eligibleStart);
  assert.ok(eligibleEnd > eligibleStart);
  const eligibleBlock = wizard.slice(eligibleStart, eligibleEnd);
  assert.doesNotMatch(eligibleBlock, /allowed_models/,
    "加载既有订阅时不得再按旧白名单与模板交集隐藏 Kimi 订阅");

  assert.match(subSection, /allowed_models/,
    "所属订阅区须展示所选订阅当前可用模型范围");
  assert.match(subSection, /可用模型|可用范围|可选模型/,
    "订阅区须以文字展示可用范围");

  assert.match(modelsSection, /type="checkbox"[\s\S]{0,400}?disabled=/,
    "不在向导可用范围的模型复选框须禁用");
  assert.match(modelsSection, /不可用/,
    "不可用模型须有文字说明，不只靠颜色");

  const loadStart = wizard.indexOf("const loadModels = async");
  assert.ok(loadStart >= 0, "ProviderWizard 应保留模型列表获取逻辑");
  const loadEnd = wizard.indexOf("const toggleModel", loadStart);
  assert.ok(loadEnd > loadStart);
  const loadBlock = wizard.slice(loadStart, loadEnd);
  assert.match(loadBlock, /prev|models\s*===\s*null|已选|保留/,
    "刷新模型列表不得覆盖或静默删除已选模型集合");
});
