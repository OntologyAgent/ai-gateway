import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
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

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { keyCreateOp } = await import("../../src/lib/keys.ts");
const { buildQuotaUpsertOp, emptyQuotaDraft } = await import("../../src/lib/quotaForm.ts");
const { buildBillOp, buildBindingOp, buildUnbindOp, parseMoneyToMicros } = await import("../../src/lib/subscriptions.ts");

// 议题 #121：页面与 ChatUI 双线写操作的全集全覆盖、页面入口一一对应守卫与代表类别一致性。
// 全集清单从后端 WRITE_KIND_ORDER 动态解析，不硬编码总数（#78 起新增表单自动纳入）。
const ADMIN_ROOT = fileURLToPath(new URL("../..", import.meta.url));
const SRC_ROOT = join(ADMIN_ROOT, "src");

function readRepo(path) {
  const full = join(ADMIN_ROOT, path);
  assert.equal(existsSync(full), true, `缺少文件 ${path}`);
  return readFileSync(full, "utf8");
}

function readSrc(path) {
  const full = join(SRC_ROOT, path);
  assert.equal(existsSync(full), true, `缺少前端源文件 src/${path}`);
  return readFileSync(full, "utf8");
}

/** 从后端写表单注册表解析写操作全集，保证前端守卫跟后端单一来源一致（不硬编码数量）。 */
function backendWriteKinds() {
  const text = readRepo("server/chat/forms/__init__.py");
  const block = /WRITE_KIND_ORDER\s*=\s*\(([\s\S]*?)\n\)/.exec(text);
  assert.ok(block, "server/chat/forms/__init__.py 应定义 WRITE_KIND_ORDER");
  return [...block[1].matchAll(/"([a-z0-9_]+)"/g)].map((match) => match[1]);
}

const SAMPLE_TEMPLATE = {
  template_id: "kimi-code-pro",
  preset_id: "kimi-coding",
  provider_name: "Kimi Code",
  product_line: "kimi_code",
  plan_id: "kimi-code-pro",
  tier: "Pro",
  name: "Kimi Code Pro",
  models: ["kimi-k3.1-pro"],
  currency: "CNY",
  terms: [{ term: "month", label: "连续包月", price_micros: 199000000 }],
  price_json: { cycle: "month", price_micros: 199000000 },
  quotas_json: { pools: [] },
  credit_charge_json: { mode: "coefficient", coefficient: "1" },
  rate_limits_json: { allowed_models: ["kimi-k3.1-pro"] },
  overage_json: { mode: "credit_pack" },
  eligibility_json: { key_isolation: "shared" },
  unmodeled_terms: [],
  source: { label: "test", url: "https://example.test", captured_at: "2026-12-23" },
};

const SAMPLE_DEPS = {
  fetchSubscriptionTemplates: async () => ({ template_version: "test", templates: [SAMPLE_TEMPLATE] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

const PRICE_FIELDS = {
  id: "ds-flash",
  provider_id: "deepseek",
  model: "deepseek-flash",
  native_format: "anthropic_messages",
  currency: "USD",
  input_price_micros: "300000",
  output_price_micros: "1200000",
  cache_read_price_micros: "6000",
  cache_write_price_micros: "",
  effective_from: "2027-01-01T00:00:00Z",
  effective_to: "",
  note: "回归样本",
};

/** 写表单全集各一份合法表单样本；key 与 WRITE_KIND_ORDER 必须一一对应。 */
const VALID_SAMPLES = {
  org_upsert: { values: { id: "org-fin", kind: "internal", enabled: "true", name: "财务部", cost_center: "CC-1001" } },
  org_disable: { values: { id: "org-fin" } },
  dictionary_upsert: { values: { kind: "application", id: "payment-ui", name: "支付页", enabled: "true" } },
  dictionary_disable: { values: { kind: "application", id: "payment-ui" } },
  price_publish: { values: PRICE_FIELDS },
  provider_upsert: { values: { id: "deepseek", name: "DeepSeek", credential_ref: "DEEPSEEK_API_KEY", enabled: "true", logo: "sparkles", logo_color: "#1f5fa8", type: "deepseek", website: "https://deepseek.example", api_key_url: "https://platform.example/keys", sort_order: "10" } },
  provider_set_secret: { values: { id: "deepseek", secret: "sk-test-secret" } },
  provider_disable: { values: { id: "deepseek" } },
  endpoint_upsert: { values: { id: "ds-anthropic-1", provider_id: "deepseek", model_name: "deepseek-flash", native_format: "anthropic_messages", upstream_model: "deepseek-flash", base_url: "https://api.deepseek.com/anthropic", model_kind: "chat", priority: "100", enabled: "true", context_window: "128000", input_modalities: "text,image" } },
  endpoint_disable: { values: { id: "ds-anthropic-1" } },
  key_create: { values: { user_id: "user-1", organization_id: "org-fin", project_id: "payment-gateway", application_id: "payment-ui", tool_id: "billing-bot", note: "回归密钥" } },
  key_revoke: { values: { id: "k-1" } },
  key_rotate: {
    values: { target: "k-1", grace_hours: "72", project_id: "payment-gateway", application_id: "", tool_id: "", note: "轮换回归", new_expires_at: "" },
    defaults: { id: "k-1", user_id: "user-1", team_id: "", organization_id: "org-fin", agent_id: "", service_account: "0", old_expires_at: "" },
  },
  reload: { values: {} },
  setting_upsert: { values: { key: "usage.day_offset", value: "+08:00" } },
  account_create: { values: { login_name: "zhangsan", kind: "internal", role: "internal_readonly", display_name: "张三" } },
  account_disable: { values: { id: "u-1", login_name: "zhangsan" } },
  account_enable: { values: { id: "u-1" } },
  account_role: { values: { id: "u-1", role: "ops" } },
  account_invite: { values: { id: "u-1" } },
  account_reset_password: { values: { id: "u-1", login_name: "zhangsan" } },
  backup: { values: {} },
  price_rule_publish: { values: { id: "ds-rule", provider_id: "deepseek", model: "deepseek-flash", currency: "USD", pricing_model_type: "rule_set", rule_json: '{"include_base_price": true}', effective_from: "2027-01-01T00:00:00Z" } },
  provider_fee_publish: { values: { id: "or-card-fee", provider_id: "openrouter", name: "平台费", fee_type: "platform_fee", basis: "topup_amount", currency: "USD", charge_to: "on_top", condition_json: "{}", effect_json: '{"percentage": "5"}', effective_from: "2027-01-01T00:00:00Z" } },
  billing_plan_publish: { values: { id: "glm-coding-lite", provider_id: "zhipu", product_line: "glm_coding", name: "GLM Coding Lite", tier: "lite", currency: "CNY", price_json: "{}", quotas_json: '{"pools": [{"id": "5h", "credits": 2000, "window": "5h"}]}', credit_charge_json: "{}", rate_limits_json: "{}", overage_json: "{}", eligibility_json: "{}", effective_from: "2027-01-01T00:00:00Z" } },
  subscription_create: { values: { template_id: "kimi-code-pro", term: "month", subscription_id: "sub-kimi-code-pro-month-20261217", date: "2026-12-17", account_ref: "acct-1", note: "" }, deps: SAMPLE_DEPS },
  subscription_binding_upsert: { values: { holding_id: "sub-1", scope_kind: "provider_id", scope_value: "deepseek" } },
  subscription_binding_remove: { values: { holding_id: "sub-1", scope_kind: "provider_id", scope_value: "deepseek" } },
  subscription_cost_record: { values: { period: "2026-12", holding_id: "sub-1", amount: "12.5", invoice_ref: "INV-1", note: "对账" } },
  credit_pack_publish: { values: { id: "glm-booster-10000", provider_id: "zhipu", kind: "pack", name: "GLM 加油包", currency: "CNY", price_json: "{}", credits_json: '{"mode": "fixed", "credits": 10000}', validity_json: '{"never_expires": true}', limits_json: "{}", eligibility_json: "{}", application_json: "{}", refund_json: "{}", effective_from: "2027-01-01T00:00:00Z" } },
  tracking_proposal_ignore: { values: { proposal_id: "tp_1", title: "提案", reason: "无需处理" } },
  tracking_proposal_reject: { values: { proposal_id: "tp_1", title: "提案", reason: "价格不实" } },
  tracking_run: { values: { provider_id: "deepseek", source_id: "pricing" } },
  quota_upsert: { values: { scope_kind: "org", scope_id: "org-fin", period: "month", max_requests: "100", max_tokens: "1000", max_amount_micros: "5000000", rpm: "10", limit_mode: "hard", overage_action: "reject", reason: "预算" } },
  quota_remove: { values: { scope_kind: "org", scope_id: "org-fin" } },
  model_group_upsert: { values: { id: "deepseek-chat", display_name: "聊天", description: "默认组", published: "true", sort_strategy: "priority", sort_order: "10", default_context_window: "128000", default_max_output_tokens: "8192", visibility_mode: "all", visible_orgs: "" } },
  key_set_allowed_models: { values: { id: "k-1", allowed_models: "deepseek-chat, deepseek-flash" } },
  user_upsert: { values: { id: "user-1", kind: "internal", login_name: "zhangsan", display_name: "张三", status: "active", enabled: "true" } },
  user_disable: { values: { id: "user-1" } },
  user_enable: { values: { id: "user-1" } },
  user_delete: { values: { id: "user-1" } },
  org_delete: { values: { id: "org-fin" } },
  org_member_upsert: { values: { user_id: "user-1", organization_id: "org-fin", user_role: "org_member", enabled: "true" } },
  org_member_remove: { values: { user_id: "user-1", organization_id: "org-fin" } },
  team_upsert: { values: { id: "team-1", organization_id: "org-fin", name: "研发组", team_alias: "dev", description: "研发", models: "deepseek-chat", enabled: "true" } },
  team_disable: { values: { id: "team-1" } },
  team_enable: { values: { id: "team-1" } },
  team_delete: { values: { id: "team-1" } },
  team_member_upsert: { values: { team_id: "team-1", user_id: "user-1", role: "user", enabled: "true" } },
  team_member_remove: { values: { team_id: "team-1", user_id: "user-1" } },
  project_upsert: { values: { id: "proj-1", team_id: "team-1", name: "支付网关", project_alias: "payment", description: "支付", models: "deepseek-chat", enabled: "true" } },
  project_disable: { values: { id: "proj-1" } },
  project_delete: { values: { id: "proj-1" } },
  agent_upsert: { values: { id: "agent-1", name: "客服", enabled: "true", kill_switch: "false" } },
  agent_disable: { values: { id: "agent-1" } },
  agent_enable: { values: { id: "agent-1" } },
  key_set_note: { values: { id: "k-1", note: "回归备注" } },
  key_set_alias: { values: { id: "k-1", key_alias: "生产密钥" } },
  key_block: { values: { id: "k-1" } },
  key_unblock: { values: { id: "k-1" } },
  key_delete: { values: { id: "k-1" } },
  model_alias_upsert: { values: { alias: "deepseek-v4-flash", actual_model: "DeepSeek-V4.1-Flash", price_model: "deepseek-flash", enabled: "true", note: "别名" } },
  endpoint_price_binding_upsert: { values: { endpoint_id: "ds-anthropic-1", price_id: "ds-flash", note: "绑价" } },
  endpoint_price_binding_remove: { values: { endpoint_id: "ds-anthropic-1" } },
  key_set_expiry: { values: { id: "k-1", expires_at: "2030-01-01T00:00:00Z" } },
  subscription_lifecycle_run: { values: {} },
  cost_allocation_run: { values: { period: "2026-12" } },
  model_sync: { values: { provider_id: "deepseek", provider_name: "DeepSeek" } },
  alert_channel_upsert: { values: { id: "ops-hook", kind: "webhook", name: "运维群", url_ref: "AGW_NOTIFY_WEBHOOK_URL", enabled: "true" } },
  alert_rule_upsert: { values: { id: "quota-default", kind: "quota_threshold", name: "配额阈值告警", config_json: '{"thresholds": [50, 80, 100]}', channel_ids: "ops-hook", recipients: "ops@example.com", subscriber_roles: "ops", enabled: "true" } },
  alert_silence_add: { values: { reason: "维护窗口", hours: "2.5", kinds: "quota_threshold,cost_anomaly" } },
  alert_silence_end: { values: { silence_id: "sil_1" } },
  alert_event_ack: { values: { event_id: "12" } },
  alert_evaluate: { values: {} },
  mcp_policy_update: { values: { allowed_origins: "mcp.example.test\n127.0.0.1:8443", max_tool_rounds: "8", request_timeout_ms: "15000", max_retries: "1", failure_threshold: "5", open_cooldown_ms: "30000", half_open_successes: "2", half_open_permits: "1" } },
  mcp_credential_set: { values: { origin: "mcp.example.test", secret: "sk-test-mcp-credential" } },
  mcp_credential_remove: { values: { origin: "mcp.example.test" } },
  routing_policy_update: { values: { failover_enabled: "false", allow_cross_provider: "false", candidate_order: "e2,e1", connect_timeout_ms: "1234", headers_timeout_ms: "2345", max_retries: "3", failure_threshold: "7", open_cooldown_ms: "888", half_open_successes: "4", half_open_permits: "2" } },
  usage_rebuild: { values: {} },
};

/** 写表单全集在管理面页面的入口：路由、页面文件、页面/组件内的可见入口标记。 */
const PAGE_ENTRIES = {
  org_upsert: { route: "organizations", page: "pages/Organizations.tsx", marker: 'op: "org.upsert"' },
  org_disable: { route: "organizations", page: "pages/Organizations.tsx", marker: 'op: "org.disable"' },
  dictionary_upsert: { route: "dictionary", page: "pages/Dictionary.tsx", marker: 'op: "dictionary.upsert"' },
  dictionary_disable: { route: "dictionary", page: "pages/Dictionary.tsx", marker: 'op: "dictionary.disable"' },
  price_publish: { route: "prices", page: "pages/Prices.tsx", component: "components/app/PriceFormSheet.tsx", marker: 'op: "price.publish"', pageMarker: "PriceFormSheet" },
  provider_upsert: { route: "providers", page: "pages/Providers.tsx", component: "components/app/ProviderEditSheet.tsx", marker: 'op: "provider.upsert"', pageMarker: "ProviderEditSheet" },
  provider_set_secret: { route: "providers/:id", page: "pages/ProviderDetail.tsx", component: "components/app/ProviderSecretSheet.tsx", marker: 'op: "provider.set_secret"', pageMarker: "ProviderSecretSheet" },
  provider_disable: { route: "providers", page: "pages/Providers.tsx", marker: 'op: "provider.disable"' },
  endpoint_upsert: { route: "upstreams", page: "pages/Upstreams.tsx", component: "components/app/EndpointFormSheet.tsx", marker: 'op: "endpoint.upsert"', pageMarker: "EndpointFormSheet" },
  endpoint_disable: { route: "upstreams", page: "pages/Upstreams.tsx", marker: 'op: "endpoint.disable"' },
  key_create: { route: "keys", page: "pages/Keys.tsx", component: "components/app/KeyFormSheet.tsx", marker: "keyCreateOp", pageMarker: "KeyFormSheet" },
  key_revoke: { route: "keys", page: "pages/Keys.tsx", marker: 'op: "key.revoke"' },
  key_rotate: { route: "keys", page: "pages/Keys.tsx", component: "components/app/KeyRotateSheet.tsx", marker: "keyCreateOp", pageMarker: "KeyRotateSheet" },
  reload: { route: "pending", page: "pages/Pending.tsx", marker: "立即重载" },
  setting_upsert: { route: "system", page: "pages/System.tsx", marker: 'op: "setting.upsert"' },
  account_create: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "createAccount", pageMarker: "UserAuthCard" },
  account_disable: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "disableAccount", pageMarker: "UserAuthCard" },
  account_enable: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "enableAccount", pageMarker: "UserAuthCard" },
  account_role: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "setAccountRole", pageMarker: "UserAuthCard" },
  account_invite: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "inviteAccount", pageMarker: "UserAuthCard" },
  account_reset_password: { route: "users/:id", page: "pages/UserDetail.tsx", component: "components/app/UserAuthCard.tsx", marker: "resetAccountPassword", pageMarker: "UserAuthCard" },
  backup: { route: "system", page: "pages/System.tsx", marker: "createSystemBackup" },
  price_rule_publish: { route: "price-rules", page: "pages/PriceRules.tsx", component: "components/app/RuleFormSheet.tsx", marker: 'op: "price_rule.publish"', pageMarker: "RuleFormSheet" },
  provider_fee_publish: { route: "provider-fees", page: "pages/ProviderFees.tsx", component: "components/app/ProviderFeeFormSheet.tsx", marker: 'op: "provider_fee.publish"', pageMarker: "ProviderFeeFormSheet" },
  billing_plan_publish: { route: "billing-plans", page: "pages/BillingPlans.tsx", component: "components/app/BillingPlanFormSheet.tsx", marker: 'op: "billing_plan.publish"', pageMarker: "BillingPlanFormSheet" },
  subscription_create: { route: "subscriptions", page: "pages/Subscriptions.tsx", marker: "buildSubscriptionOps" },
  subscription_binding_upsert: { route: "subscriptions", page: "pages/Subscriptions.tsx", marker: "buildBindingOp" },
  subscription_binding_remove: { route: "subscriptions", page: "pages/Subscriptions.tsx", marker: "buildUnbindOp" },
  subscription_cost_record: { route: "cost-allocation", page: "pages/CostAllocation.tsx", marker: "buildBillOp" },
  credit_pack_publish: { route: "credit-packs", page: "pages/CreditPacks.tsx", component: "components/app/CreditPackFormSheet.tsx", marker: 'op: "credit_pack.publish"', pageMarker: "CreditPackFormSheet" },
  tracking_proposal_ignore: { route: "tracking", page: "pages/Tracking.tsx", component: "components/app/TrackingProposalDetailSheet.tsx", marker: "ignoreTrackingProposal", pageMarker: "TrackingProposalDetailSheet" },
  tracking_proposal_reject: { route: "tracking", page: "pages/Tracking.tsx", component: "components/app/TrackingProposalDetailSheet.tsx", marker: "rejectTrackingProposal", pageMarker: "TrackingProposalDetailSheet" },
  tracking_run: { route: "tracking", page: "pages/Tracking.tsx", marker: "triggerTrackingRun" },
  quota_upsert: { route: "governance", page: "pages/Governance.tsx", marker: 'op: "quota.upsert"' },
  quota_remove: { route: "governance", page: "pages/Governance.tsx", marker: 'op: "quota.remove"' },
  model_group_upsert: { route: "governance", page: "pages/Governance.tsx", marker: 'op: "model_group.upsert"' },
  key_set_allowed_models: { route: "keys", page: "pages/Keys.tsx", marker: 'op: "key.set_allowed_models"' },
  user_upsert: { route: "users", page: "pages/Users.tsx", component: "components/app/UserFormSheet.tsx", marker: 'op: "user.upsert"', pageMarker: "UserFormSheet" },
  user_disable: { route: "users", page: "pages/Users.tsx", marker: 'op: "user.disable"' },
  user_enable: { route: "users", page: "pages/Users.tsx", marker: 'op: "user.enable"' },
  user_delete: { route: "users/:id", page: "pages/UserDetail.tsx", marker: 'op: "user.delete"' },
  org_delete: { route: "organizations/:id", page: "pages/OrganizationDetail.tsx", marker: 'op: "org.delete"' },
  org_member_upsert: { route: "organizations/:id", page: "pages/OrganizationDetail.tsx", component: "components/app/MembershipFormSheet.tsx", marker: 'op: "org.member.upsert"', pageMarker: "MembershipFormSheet" },
  org_member_remove: { route: "organizations/:id", page: "pages/OrganizationDetail.tsx", marker: 'op: "org.member.remove"' },
  team_upsert: { route: "teams", page: "pages/Teams.tsx", component: "components/app/TeamFormSheet.tsx", marker: 'op: "team.upsert"', pageMarker: "TeamFormSheet" },
  team_disable: { route: "teams", page: "pages/Teams.tsx", marker: 'op: "team.disable"' },
  team_enable: { route: "teams", page: "pages/Teams.tsx", marker: 'op: "team.enable"' },
  team_delete: { route: "teams/:id", page: "pages/TeamDetail.tsx", marker: 'op: "team.delete"' },
  team_member_upsert: { route: "teams/:id", page: "pages/TeamDetail.tsx", component: "components/app/MembershipFormSheet.tsx", marker: 'op: "team.member.upsert"', pageMarker: "MembershipFormSheet" },
  team_member_remove: { route: "teams/:id", page: "pages/TeamDetail.tsx", marker: 'op: "team.member.remove"' },
  project_upsert: { route: "projects", page: "pages/Projects.tsx", component: "components/app/ProjectFormSheet.tsx", marker: 'op: "project.upsert"', pageMarker: "ProjectFormSheet" },
  project_disable: { route: "projects", page: "pages/Projects.tsx", marker: 'op: "project.disable"' },
  project_delete: { route: "projects/:id", page: "pages/ProjectDetail.tsx", marker: 'op: "project.delete"' },
  agent_upsert: { route: "agents", page: "pages/Agents.tsx", component: "components/app/AgentFormSheet.tsx", marker: 'op: "agent.upsert"', pageMarker: "AgentFormSheet" },
  agent_disable: { route: "agents", page: "pages/Agents.tsx", marker: 'op: "agent.disable"' },
  agent_enable: { route: "agents", page: "pages/Agents.tsx", marker: 'op: "agent.enable"' },
  key_set_note: { route: "keys/:id", page: "pages/KeyDetail.tsx", component: "components/app/KeyEditSheet.tsx", marker: 'op: "key.set_note"', pageMarker: "KeyEditSheet" },
  key_set_alias: { route: "keys/:id", page: "pages/KeyDetail.tsx", component: "components/app/KeyEditSheet.tsx", marker: 'op: "key.set_alias"', pageMarker: "KeyEditSheet" },
  key_block: { route: "keys/:id", page: "pages/KeyDetail.tsx", marker: '"key.block"' },
  key_unblock: { route: "keys/:id", page: "pages/KeyDetail.tsx", marker: '"key.unblock"' },
  key_delete: { route: "keys/:id", page: "pages/KeyDetail.tsx", marker: 'op: "key.delete"' },
  model_alias_upsert: { route: "prices", page: "pages/Prices.tsx", component: "components/app/ModelAliasFormSheet.tsx", marker: 'op: "model_alias.upsert"', pageMarker: "ModelAliasFormSheet" },
  endpoint_price_binding_upsert: { route: "prices", page: "pages/Prices.tsx", component: "components/app/EndpointBindingFormSheet.tsx", marker: 'op: "endpoint_price_binding.upsert"', pageMarker: "EndpointBindingFormSheet" },
  endpoint_price_binding_remove: { route: "prices", page: "pages/Prices.tsx", marker: 'op: "endpoint_price_binding.remove"' },
  key_set_expiry: { route: "keys/:id", page: "pages/KeyDetail.tsx", component: "components/app/KeyEditSheet.tsx", marker: 'op: "key.set_expiry"', pageMarker: "KeyEditSheet" },
  subscription_lifecycle_run: { route: "subscriptions", page: "pages/Subscriptions.tsx", marker: "runSubscriptionLifecycle" },
  cost_allocation_run: { route: "cost-allocation", page: "pages/CostAllocation.tsx", marker: "runCostAllocation" },
  model_sync: { route: "providers/:id", page: "pages/ProviderDetail.tsx", component: "components/app/ProviderModelSyncDialog.tsx", marker: "model-sync", pageMarker: "ProviderModelSyncDialog" },
  alert_channel_upsert: { route: "alerts", page: "pages/Alerts.tsx", marker: "saveAlertChannel" },
  alert_rule_upsert: { route: "alerts", page: "pages/Alerts.tsx", marker: "saveAlertRule" },
  alert_silence_add: { route: "alerts", page: "pages/Alerts.tsx", marker: "createAlertSilence" },
  alert_silence_end: { route: "alerts", page: "pages/Alerts.tsx", marker: "endAlertSilence" },
  alert_event_ack: { route: "alerts", page: "pages/Alerts.tsx", marker: "ackAlert" },
  alert_evaluate: { route: "alerts", page: "pages/Alerts.tsx", marker: "evaluateAlerts" },
  mcp_policy_update: { route: "governance", page: "pages/Governance.tsx", marker: 'key: "mcp.policy"' },
  mcp_credential_set: { route: "governance", page: "pages/Governance.tsx", marker: 'op: "mcp_credential.set"' },
  mcp_credential_remove: { route: "governance", page: "pages/Governance.tsx", marker: 'op: "mcp_credential.remove"' },
  routing_policy_update: { route: "governance", page: "pages/Governance.tsx", marker: "routing_policy_update" },
  usage_rebuild: { route: "system", page: "pages/System.tsx", marker: "重试重建日汇总" },
};

const CHAT_DEPENDENCY_MARKERS = ["@/lib/chat", "AgentPanel", "/api/chat", "CHAT_LLM", "agw.chat.conversation"];

function assertNoChatDependency(path, source) {
  for (const marker of CHAT_DEPENDENCY_MARKERS) {
    assert.equal(
      source.includes(marker),
      false,
      `页面入口 ${path} 不应依赖对话通道（发现 ${marker}）`
    );
  }
}

test("AC-1 对话写表单全集全覆盖：每类都有处理器且产出预期结果", async () => {
  const kinds = backendWriteKinds();
  assert.ok(kinds.includes("routing_policy_update"), "后端写表单注册表应包含 #78 路由策略写表单");
  assert.deepEqual(Object.keys(VALID_SAMPLES).sort(), [...kinds].sort(), "写表单样本必须与 WRITE_KIND_ORDER 一一对应");

  const chatFormOps = readSrc("lib/chatFormOps.ts");
  const outcomes = {};
  for (const kind of kinds) {
    const sample = VALID_SAMPLES[kind];
    assert.ok(sample, `缺少 ${kind} 的样本`);
    const outcome = await buildChatFormOutcome("plan_" + kind, sample.values, sample.defaults ?? {}, sample.deps ?? SAMPLE_DEPS);
    outcomes[kind] = outcome;
    assert.notEqual(outcome.type, "notice", `${kind} 合法样本不应得到提示：${outcome.text}`);
    if (outcome.type === "pending") {
      assert.ok(Array.isArray(outcome.ops) && outcome.ops.length > 0, `${kind} 应产出变更操作`);
      for (const op of outcome.ops) assert.equal(typeof op.op, "string", `${kind} 的操作应有 op 字段`);
      assert.equal(typeof outcome.title, "string", `${kind} 应有确认标题`);
    } else if (outcome.type === "confirm") {
      assert.equal(outcome.action.kind, kind, `${kind} 确认描述符应指向同名动作`);
      assert.equal(typeof outcome.action.target, "string", `${kind} 确认描述符应有 target`);
      assert.equal(typeof outcome.action.params, "object", `${kind} 确认描述符应有 params`);
    }
    // 每个 kind 都能在对话分派器里找到显式处理器键
    assert.ok(
      chatFormOps.includes(`\n  ${kind}:`) || chatFormOps.includes(`\n    "${kind}":`),
      `chatFormOps.ts 缺少 ${kind} 的处理器注册`
    );
  }

  const expectedTypes = {
    reload: "confirm",
    backup: "confirm",
    tracking_proposal_ignore: "confirm",
    tracking_proposal_reject: "confirm",
    tracking_run: "confirm",
    account_create: "confirm",
    account_disable: "confirm",
    account_enable: "confirm",
    account_role: "confirm",
    account_invite: "confirm",
    account_reset_password: "confirm",
    subscription_lifecycle_run: "confirm",
    cost_allocation_run: "confirm",
    model_sync: "modelSync",
    alert_channel_upsert: "confirm",
    alert_rule_upsert: "confirm",
    alert_silence_add: "confirm",
    alert_silence_end: "confirm",
    alert_event_ack: "confirm",
    alert_evaluate: "confirm",
    usage_rebuild: "usageRebuild",
  };
  for (const kind of kinds) {
    const expected = expectedTypes[kind] ?? "pending";
    assert.equal(outcomes[kind].type, expected, `${kind} 的结果类型`);
  }
});

test("AC-1 写操作全集在管理面页面都有独立入口（页面 ↔ 对话表单一一对应守卫）", () => {
  const kinds = backendWriteKinds();
  assert.ok(kinds.includes("routing_policy_update"), "后端写表单注册表应包含 #78 路由策略写表单");
  assert.deepEqual(Object.keys(PAGE_ENTRIES).sort(), [...kinds].sort(), "页面入口映射必须恰好覆盖写表单全集");
  const appSource = readSrc("App.tsx");
  const uniqueRoutes = new Set();

  for (const kind of kinds) {
    const entry = PAGE_ENTRIES[kind];
    assert.ok(entry, `缺少 ${kind} 的页面入口映射`);
    uniqueRoutes.add(entry.route);
    const pageSource = readSrc(entry.page);
    assert.ok(
      pageSource.includes(entry.pageMarker ?? entry.marker),
      `${kind}: 页面 ${entry.page} 缺少入口标记 ${entry.pageMarker ?? entry.marker}`
    );
    assertNoChatDependency(entry.page, pageSource);
    if (entry.component) {
      const componentSource = readSrc(entry.component);
      assert.ok(componentSource.includes(entry.marker), `${kind}: 组件 ${entry.component} 缺少入口标记 ${entry.marker}`);
      assert.ok(pageSource.includes(entry.pageMarker), `${kind}: 页面 ${entry.page} 未引用组件 ${entry.pageMarker}`);
      assertNoChatDependency(entry.component, componentSource);
    }
  }
  for (const route of uniqueRoutes) {
    assert.ok(appSource.includes(`path="${route}"`), `App.tsx 缺少路由 ${route}`);
  }
});

test("AC-2 代表类别：密钥/订阅/配额/模型组页面与对话产出同一操作结构", async () => {
  // 密钥签发：页面的 keyCreateOp 与对话 key_create 对同一字段样本产出同一 key.create 操作
  const keyValues = {
    user_id: "user-1",
    organization_id: "org-fin",
    project_id: "payment-gateway",
    application_id: "payment-ui",
    tool_id: "billing-bot",
    note: "回归密钥",
  };
  const keyOutcome = await buildChatFormOutcome("plan_key_create", keyValues);
  assert.equal(keyOutcome.type, "pending");
  assert.deepEqual(keyOutcome.ops[0], keyCreateOp({
    user_id: "user-1",
    organization_id: "org-fin",
    project_id: "payment-gateway",
    application_id: "payment-ui",
    tool_id: "billing-bot",
    note: "回归密钥",
  }));
  assert.equal(keyOutcome.ops[0].application_id, "payment-ui", "两线签发的 key.create 带默认应用");
  assert.equal(keyOutcome.ops[0].tool_id, "billing-bot", "两线签发的 key.create 带默认工具");

  // 订阅账单/绑定/解绑：两条线都走 subscriptions 的共享构建函数，样本必须逐字段一致
  const billValues = { period: "2026-12", holding_id: "sub-1", amount: "12.5", invoice_ref: "INV-1", note: "对账" };
  const billOutcome = await buildChatFormOutcome("plan_subscription_cost_record", billValues);
  assert.equal(billOutcome.type, "pending");
  const micros = parseMoneyToMicros("12.5");
  assert.equal(micros, 12_500_000);
  assert.deepEqual(billOutcome.ops[0], buildBillOp("2026-12", "sub-1", micros, "INV-1", "对账"));

  const bindOutcome = await buildChatFormOutcome("plan_subscription_binding_upsert", { holding_id: "sub-1", scope_kind: "provider_id", scope_value: "deepseek" });
  assert.deepEqual(bindOutcome.ops[0], buildBindingOp("sub-1", "provider_id", "deepseek"));
  const unbindOutcome = await buildChatFormOutcome("plan_subscription_binding_remove", { holding_id: "sub-1", scope_kind: "provider_id", scope_value: "deepseek" });
  assert.deepEqual(unbindOutcome.ops[0], buildUnbindOp("sub-1", "provider_id", "deepseek"));

  // 配额：页面表单以美元填写金额，对话表单以 1e-6 单位填写；同一配额落库操作应一致
  const quotaDraft = { ...emptyQuotaDraft(), maxRequests: "100", maxTokens: "1000", maxAmount: "5", rpm: "10", limitMode: "hard", overageAction: "reject", reason: "预算" };
  const pageQuota = buildQuotaUpsertOp("org", "org-fin", quotaDraft);
  assert.equal(pageQuota.ok, true, JSON.stringify(pageQuota));
  const chatQuota = await buildChatFormOutcome("plan_quota_upsert", {
    scope_kind: "org", scope_id: "org-fin", period: "month", max_requests: "100", max_tokens: "1000",
    max_amount_micros: "5000000", rpm: "10", limit_mode: "hard", overage_action: "reject", reason: "预算",
  });
  assert.equal(chatQuota.type, "pending");
  assert.deepEqual(chatQuota.ops[0], pageQuota.op);

  // 配额非法样本：页面表单构建函数直接拒绝（-2 上限、非数字金额、超长理由），零操作产出
  assert.equal(buildQuotaUpsertOp("org", "org-fin", { ...quotaDraft, maxRequests: "-2" }).ok, false);
  assert.equal(buildQuotaUpsertOp("org", "org-fin", { ...quotaDraft, maxAmount: "abc" }).ok, false);
  assert.equal(buildQuotaUpsertOp("org", "org-fin", { ...quotaDraft, reason: "r".repeat(257) }).ok, false);

  // 模型组：页面与对话对同一模型组样本产出同一 upsert 操作
  const groupValues = {
    id: "deepseek-chat", display_name: "聊天", description: "默认组", published: "true",
    sort_strategy: "priority", sort_order: "10", default_context_window: "128000",
    default_max_output_tokens: "8192", visibility_mode: "all", visible_orgs: "",
  };
  const groupOutcome = await buildChatFormOutcome("plan_model_group_upsert", groupValues);
  assert.equal(groupOutcome.type, "pending");
  const pageGroupOp = {
    op: "model_group.upsert",
    id: "deepseek-chat",
    published: true,
    sort_strategy: "priority",
    visibility_mode: "all",
    visible_orgs: [],
    display_name: "聊天",
    description: "默认组",
    sort_order: 10,
    default_context_window: 128000,
    default_max_output_tokens: 8192,
  };
  assert.deepEqual(groupOutcome.ops[0], pageGroupOp);
});

test("AC-2 代表类别：告警/账号页面与对话确认链路和共享接口接线", () => {
  // 告警页面与对话统一确认执行入口调用同一组 lib/v12 接口，且覆盖渠道/规则/静默/确认/评估全部六类告警写操作
  const alertsPage = readSrc("pages/Alerts.tsx");
  const writeActions = readSrc("lib/writeActions.ts");
  const agentPanel = readSrc("components/app/AgentPanel.tsx");
  const alertApis = ["saveAlertChannel", "saveAlertRule", "createAlertSilence", "endAlertSilence", "ackAlert", "evaluateAlerts"];
  for (const api of alertApis) {
    assert.ok(alertsPage.includes(api), `Alerts 页面应调用 ${api}`);
    assert.ok(writeActions.includes(api), `对话统一确认执行入口应调用同一接口 ${api}`);
  }
  assert.ok(alertsPage.includes('can("alert.write")'), "Alerts 页面应按 alert.write 控制写入口");
  assert.ok(readSrc("lib/v12.ts").includes("/api/alerts/channels"), "告警渠道应走共享接口 /api/alerts/channels");

  // 账号页面与对话统一确认执行入口调用同一组 lib/accounts 接口
  const userAuth = readSrc("components/app/UserAuthCard.tsx");
  const accountApis = ["createAccount", "disableAccount", "enableAccount", "inviteAccount", "resetAccountPassword", "setAccountRole"];
  for (const api of accountApis) {
    assert.ok(userAuth.includes(api), `用户详情账号卡片应调用 ${api}`);
    assert.ok(writeActions.includes(api), `对话统一确认执行入口应调用同一接口 ${api}`);
  }
  assert.ok(userAuth.includes("if (!createLogin.trim()) return;"), "页面账号创建应拦截空登录名");
  assert.ok(readSrc("lib/accounts.ts").includes("/api/auth/accounts"), "账号写入应走共享接口 /api/auth/accounts");

  // 对话面板不再直接执行旧独立接口或使用旧独立确认框，统一经共享确认卡与 executeConfirmAction
  assert.match(agentPanel, /executeConfirmAction/, "对话确认执行应走 writeActions 入口");
  assert.match(agentPanel, /ActionConfirmDialog/, "对话确认应挂共享确认卡");
  for (const api of [...alertApis, ...accountApis]) {
    assert.ok(!agentPanel.includes(api), `AgentPanel 不得在表单提交后直接调用 ${api}`);
  }
  for (const oldDialog of ["AccountActionDialog", "BackupConfirmDialog", "ReloadConfirmDialog", "ChatLifecycleDialog", "TrackingDecisionDialog"]) {
    assert.ok(!agentPanel.includes(oldDialog), `AgentPanel 不应再使用旧独立确认框 ${oldDialog}`);
  }

  // 确认链路：页面写操作使用共享确认卡；计划类写操作经 PlanApplyDialog + ActionConfirmDialog（同一确认卡与二次验证）
  const actionDialog = readSrc("components/app/ActionConfirmDialog.tsx");
  for (const marker of ["当前密码（敏感操作二次验证）", "改了什么", "影响哪些模型组", "是否需要重载"]) {
    assert.ok(actionDialog.includes(marker), `ActionConfirmDialog 应包含共享确认/二次验证标记 ${marker}`);
  }
  const planDialog = readSrc("components/app/PlanApplyDialog.tsx");
  for (const marker of ["ActionConfirmDialog", "planChange", "applyChange", "reauthForChange", "需要，应用后会自动重载"]) {
    assert.ok(planDialog.includes(marker), `PlanApplyDialog 应包含共享确认/二次验证标记 ${marker}`);
  }
  for (const page of ["pages/Governance.tsx", "pages/Subscriptions.tsx", "pages/CostAllocation.tsx", "pages/Keys.tsx", "pages/Users.tsx", "pages/Providers.tsx"]) {
    assert.ok(readSrc(page).includes("PlanApplyDialog"), `${page} 的变更确认应走 PlanApplyDialog`);
  }
});

test("AC-1 页面回归缺口补齐：治理/订阅生命周期/成本分摊/告警/账号页面的写入口与权限接线", () => {
  const governance = readSrc("pages/Governance.tsx");
  for (const marker of ['op: "quota.upsert"', 'op: "quota.remove"', 'op: "model_group.upsert"', 'can("quota.write")', 'can("model_catalog.write")', 'can("config.write")', "新建配额策略", "新建模型组属性", "移除配额"]) {
    assert.ok(governance.includes(marker), `Governance 页面缺少 ${marker}`);
  }
  const subscriptions = readSrc("pages/Subscriptions.tsx");
  for (const marker of ["检查续费与失效", "runSubscriptionLifecycle", "reauthSubscriptionLifecycle", "buildSubscriptionOps", "buildBindingOp", "buildUnbindOp", "新建订阅"]) {
    assert.ok(subscriptions.includes(marker), `Subscriptions 页面缺少 ${marker}`);
  }
  const cost = readSrc("pages/CostAllocation.tsx");
  for (const marker of ["重算草稿", "runCostAllocation", "录入 / 更正账单", "buildBillOp", "账期格式应为 YYYY-MM", 'can("price.write")']) {
    assert.ok(cost.includes(marker), `CostAllocation 页面缺少 ${marker}`);
  }
  const alerts = readSrc("pages/Alerts.tsx");
  for (const marker of ["立即评估", "新建规则", "新建通知渠道", "新建静默窗口", "立即结束", "确认"]) {
    assert.ok(alerts.includes(marker), `Alerts 页面缺少 ${marker}`);
  }
  const userAuth = readSrc("components/app/UserAuthCard.tsx");
  for (const marker of ["createAccount", "disableAccount", "enableAccount", "inviteAccount", "resetAccountPassword", "setAccountRole"]) {
    assert.ok(userAuth.includes(marker), `UserAuthCard 缺少 ${marker}`);
  }
});
