import test from "node:test";
import assert from "node:assert/strict";
import { buildProviderWizardSubmit } from "../../src/lib/providerWizardOps.ts";
import {
  buildSubscriptionAccessOps,
  buildSubscriptionOps,
  effectiveSubscriptionMode,
  nextSubscriptionId,
  resolveSubscriptionPlan,
} from "../../src/lib/subscriptions.ts";

const target = {
  client: "kimi-k3.1-pro",
  upstream: "k3.1-pro",
  context_window: 1048576,
  effort_levels: ["low", "high", "max"],
  effort_default: "high",
};
const flash = { client: "k3.2-flash", upstream: "k3.2-flash" };

const tpl = {
  template_id: "kimi-code-pro",
  preset_id: "kimi-coding",
  provider_name: "Kimi Code",
  product_line: "kimi_code",
  plan_id: "kimi-code-pro",
  tier: "Pro",
  name: "Kimi Code Pro",
  models: ["kimi-k3.1-pro", "k3.2-flash"],
  currency: "CNY",
  terms: [
    { term: "month", label: "连续包月", price_micros: 199000000 },
    { term: "year", label: "连续包年", price_micros: 1908000000 },
  ],
  price_json: { cycle: "month", price_micros: 199000000, term_prices: { year: 1908000000 } },
  quotas_json: { pools: [] },
  credit_charge_json: { mode: "coefficient", coefficient: "1" },
  rate_limits_json: { allowed_models: ["kimi-k3.1-pro", "k3.2-flash"] },
  overage_json: { mode: "credit_pack" },
  eligibility_json: { key_isolation: "shared" },
  unmodeled_terms: [],
  source: { label: "test", url: "https://example.test", captured_at: "2026-12-23" },
};

const planFromTpl = (overrides = {}) => ({
  id: tpl.plan_id,
  version: 2,
  provider_id: tpl.preset_id,
  product_line: tpl.product_line,
  name: tpl.name,
  tier: tpl.tier,
  currency: tpl.currency,
  effective_from: "2026-12-01T00:00:00Z",
  effective_to: null,
  price_json: tpl.price_json,
  quotas_json: tpl.quotas_json,
  credit_charge_json: tpl.credit_charge_json,
  rate_limits_json: tpl.rate_limits_json,
  overage_json: tpl.overage_json,
  eligibility_json: tpl.eligibility_json,
  note: null,
  state: "active",
  ...overrides,
});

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
    { client: "kimi-k3.1-pro", upstream: "k3.1-pro" },
    { client: "k3.2-flash", upstream: "k3.2-flash" },
  ],
};

const baseInput = () => ({
  template: preset,
  id: "kimi-main",
  name: "Kimi 主账号",
  secret: "sk-test-secret-123456",
  website: "",
  apiKeyUrl: "",
  sortOrder: "",
  models: [
    { id: "k3.1-pro", name: "" },
    { id: "k3.2-flash", name: "" },
  ],
  selectedModels: new Set(["k3.1-pro", "k3.2-flash"]),
  subTemplates: [tpl],
  subs: [],
  subscriptionId: "",
  subscriptionMode: "new",
  newSubscription: {
    template: tpl,
    term: "year",
    startDate: "2026-12-23",
    accountRef: "acct-1",
    autoRenew: true,
  },
  subscriptionIds: [],
  plans: [],
  providers: [],
  endpoints: [],
});

test("UT-SUB-01 向导直接新建订阅：先建接入方，再建订阅，最后绑定", () => {
  const outcome = buildProviderWizardSubmit(baseInput());
  assert.ok(!("notice" in outcome), outcome.notice);
  const created = outcome.ops.filter((op) => op.op === "endpoint.upsert");
  assert.equal(created.length, 4, "2 个模型 × 2 个协议面");
  assert.deepEqual(created.map((op) => [op.model_name, op.upstream_model, op.native_format]), [
    ["kimi-k3.1-pro", "k3.1-pro", "anthropic_messages"],
    ["kimi-k3.1-pro", "k3.1-pro", "openai_chat"],
    ["k3.2-flash", "k3.2-flash", "anthropic_messages"],
    ["k3.2-flash", "k3.2-flash", "openai_chat"],
  ]);
  assert.equal(outcome.postSteps.length, 2);
  const subOps = outcome.postSteps[0].ops;
  assert.equal(subOps[0].op, "billing_plan.publish");
  const holding = subOps.find((op) => op.op === "billing_plan_holding.upsert");
  assert.equal(holding.id, "sub-kimi-code-pro-year-20261223");
  assert.equal(holding.auto_renew, true);
  assert.equal(holding.paid_amount_micros, 1908000000);
  assert.equal(holding.provider_account_ref, "acct-1");
  assert.equal(outcome.postSteps[1].ops[0].op, "subscription_binding.upsert");
  assert.equal(outcome.postSteps[1].ops[0].holding_id, holding.id);
});

test("UT-SUB-02 已有套餐版本时不再发布套餐；auto_renew=false 原样带入", () => {
  const input = baseInput();
  input.newSubscription = { ...input.newSubscription, term: "month", autoRenew: false };
  input.plans = [planFromTpl({ version: 3 })];
  input.subscriptionIds = ["sub-kimi-code-pro-month-20261223"];
  const outcome = buildProviderWizardSubmit(input);
  assert.ok(!("notice" in outcome), outcome.notice);
  const subOps = outcome.postSteps[0].ops;
  assert.equal(subOps.length, 1);
  const holding = subOps[0];
  assert.equal(holding.plan_version, 3);
  assert.equal(holding.auto_renew, false);
  assert.equal(holding.id, "sub-kimi-code-pro-month-20261223-2", "编号冲突自动加后缀");
});

test("UT-SUB-03 所选模型超出新订阅档位白名单时拒绝", () => {
  const input = baseInput();
  input.selectedModels = new Set(["k3.1-pro"]);
  input.newSubscription = { ...input.newSubscription, template: { ...tpl, models: ["k3.2-flash"] } };
  const outcome = buildProviderWizardSubmit(input);
  assert.ok("notice" in outcome);
  assert.match(outcome.notice, /白名单/);
});

test("UT-SUB-04 订阅自动接入只建所选模型（不再默认单一模型）", () => {
  const plan = buildSubscriptionAccessOps(tpl, {
    preset_id: "kimi-coding",
    provider_name: "Kimi Coding Plan",
    protocols: ["anthropic_messages", "openai_chat"],
    base_urls: preset.base_urls,
    default_models: [target, flash],
  }, {
    apiKey: "sk-test-secret-123456",
    providerId: "kimi-main",
    providerName: "Kimi 主账号",
    subscriptionId: "sub-1",
    models: ["kimi-k3.1-pro", "k3.2-flash"],
    takenEndpointIds: [],
  });
  assert.equal(plan.endpointCount, 4);
  assert.deepEqual(plan.models, ["kimi-k3.1-pro", "k3.2-flash"]);
  assert.equal(plan.credentialOps.filter((op) => op.op === "endpoint.upsert").length, 4);
});

test("UT-SUB-06 模板模型白名单或套餐字段变化时发布新套餐版本", () => {
  const oldPlan = planFromTpl({
    version: 2,
    effective_from: "2026-12-23T00:00:00Z",
    rate_limits_json: { allowed_models: ["kimi-k3.1-pro"] },
  });
  const ops = buildSubscriptionOps(tpl, {
    subscriptionId: "sub-kimi-code-pro-month-20261223",
    date: "2026-12-23",
    term: "month",
    plans: [oldPlan],
  });
  assert.equal(ops[0].op, "billing_plan.publish");
  assert.equal(ops[0].effective_from, "2026-12-23T00:00:01Z");
  const holding = ops.find((op) => op.op === "billing_plan_holding.upsert");
  assert.equal(holding.plan_version, 3);
  const sameOps = buildSubscriptionOps(tpl, {
    subscriptionId: "sub-kimi-code-pro-month-20261223",
    date: "2026-12-23",
    term: "month",
    plans: [planFromTpl({ version: 2, effective_from: "2026-12-23T00:00:00Z" })],
  });
  assert.equal(sameOps.length, 1);
  assert.equal(sameOps[0].plan_version, 2);
  // 白名单不变，但额度变化，也必须发布新版本
  const quotaChanged = resolveSubscriptionPlan(
    tpl,
    [planFromTpl({ version: 2, quotas_json: { pools: [{ id: "changed", credits: 1, window: "month" }] } })],
    "2026-12-23T00:00:00Z",
  );
  assert.equal(quotaChanged.publish, true);
  assert.equal(quotaChanged.planVersion, 3);
  // 旧版本缺少 allowed_models 也不能误判为无需刷新
  const missingLimits = resolveSubscriptionPlan(
    tpl,
    [planFromTpl({ version: 2, rate_limits_json: {} })],
    "2026-12-23T00:00:00Z",
  );
  assert.equal(missingLimits.publish, true);
});

test("UT-SUB-05 订阅编号生成与 buildSubscriptionOps autoRenew 开关", () => {
  assert.equal(nextSubscriptionId(tpl, "month", "2026-12-23", []), "sub-kimi-code-pro-month-20261223");
  assert.equal(
    nextSubscriptionId(tpl, "month", "2026-12-23", ["sub-kimi-code-pro-month-20261223"]),
    "sub-kimi-code-pro-month-20261223-2",
  );
  const ops = buildSubscriptionOps(tpl, {
    subscriptionId: "sub-x",
    date: "2026-12-23",
    term: "year",
    autoRenew: false,
  });
  const holding = ops.find((op) => op.op === "billing_plan_holding.upsert");
  assert.equal(holding.auto_renew, false);
});

test("UT-SUB-07 向导内改过接入方编号时，订阅 provider_id 指向实际新建的接入方", () => {
  const input = baseInput();
  input.id = "kimi-main-2";
  const outcome = buildProviderWizardSubmit(input);
  assert.ok(!("notice" in outcome), outcome.notice);
  const subOps = outcome.postSteps[0].ops;
  assert.equal(subOps.find((op) => op.op === "billing_plan.publish").provider_id, "kimi-main-2");
  assert.equal(subOps.find((op) => op.op === "billing_plan_holding.upsert").provider_id, "kimi-main-2");
  assert.equal(outcome.postSteps[1].ops[0].scope_value, "kimi-main-2");
});

test("UT-SUB-08 无 price.write 时不能走新建订阅；套餐版本读取失败时拒绝新建", () => {
  assert.equal(effectiveSubscriptionMode(false, "new", false), "existing");
  assert.equal(effectiveSubscriptionMode(true, "new", false), "existing");
  assert.equal(effectiveSubscriptionMode(false, "existing", true), "new");
  assert.equal(effectiveSubscriptionMode(true, "new", true), "new");
  const input = baseInput();
  input.plansLoadFailed = true;
  const outcome = buildProviderWizardSubmit(input);
  assert.ok("notice" in outcome);
  assert.match(outcome.notice, /套餐版本/);
});

test("UT-SUB-09 订阅编号达到 64 字符上限时加后缀仍能生成且不重复", () => {
  const longTpl = { plan_id: "p".repeat(45) };
  const first = nextSubscriptionId(longTpl, "month", "2026-12-23", []);
  assert.equal(first.length, 64);
  const second = nextSubscriptionId(longTpl, "month", "2026-12-23", [first]);
  assert.notEqual(second, first);
  assert.ok(second.length <= 64);
  assert.ok(second.endsWith("-2"));
  const third = nextSubscriptionId(longTpl, "month", "2026-12-23", [first, second]);
  assert.notEqual(third, first);
  assert.notEqual(third, second);
  assert.ok(third.endsWith("-3"));
});
