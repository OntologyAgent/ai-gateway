/**
 * 对话表单动作构建：把 A2UI 表单提交的字段校验成变更文档 ops 或确认动作描述符。
 * 校验、ops 拼装与描述符归一集中在这里（纯逻辑，不依赖 React/DOM、不写库）；
 * AgentPanel 只负责打开计划卡/共享确认卡与显示结果，不直接执行写接口。
 * 字段名与 admin apply 的 op 同名；表单文案、pending 标题与 ops 结构保持与拆分前逐字一致。
 */
import { splitAllowedModels } from "@/lib/keys";
import { fetchBillingPlans } from "@/lib/billingPlans";
import { parseJsonObjectField, RFC3339_SECONDS_RE } from "@/lib/formValidation";
import { TRACKING_ID_RE, trackingRunTargetLabel } from "@/lib/trackingChat";
import { deriveCredentialRef } from "@/lib/providers";
import { computeGraceDeadline, parseGraceHours } from "@/lib/keyRotation";
import { buildRoutingPolicyOps } from "@/lib/routingPolicy";
import { buildQuotaUpsertOp } from "@/lib/quotaForm";
import { orgCostCenterForOp } from "@/lib/organizations";
import {
  buildBillOp,
  buildBindingOp,
  buildSubscriptionOps,
  buildUnbindOp,
  fetchSubscriptionTemplates,
  parseMoneyToMicros,
} from "@/lib/subscriptions";

export type ConfirmActionDescriptor = {
  kind: string;
  target: string;
  params: Record<string, unknown>;
};

export type ChatFormOutcome =
  | { type: "notice"; text: string }
  | { type: "pending"; title: string; ops: Record<string, unknown>[]; proposalId?: string }
  | { type: "confirm"; title: string; action: ConfirmActionDescriptor; reauth?: boolean }
  | { type: "usageRebuild" }
  | { type: "modelSync"; providerId: string; providerName: string };

export type ChatFormValues = Record<string, string>;

export type ChatFormDeps = {
  fetchSubscriptionTemplates: typeof fetchSubscriptionTemplates;
  fetchBillingPlans: typeof fetchBillingPlans;
};

const DEFAULT_DEPS: ChatFormDeps = { fetchSubscriptionTemplates, fetchBillingPlans };

type FormContext = {
  name: string;
  kind: string;
  values: ChatFormValues;
  defaults: ChatFormValues;
  deps: ChatFormDeps;
  pick: (key: string) => string;
  number: (key: string) => number;
  flag: (key: string) => boolean;
  list: (key: string) => string[];
  optional: (target: Record<string, unknown>, pairs: [string, unknown][]) => Record<string, unknown>;
};

type OpsHandlerResult = { ops: Record<string, unknown>[]; title?: string } | { notice: string };
type OpsHandler = (ctx: FormContext) => OpsHandlerResult;
type OutcomeHandler = (ctx: FormContext) => ChatFormOutcome | Promise<ChatFormOutcome>;

function makeContext(name: string, values: ChatFormValues, defaults: ChatFormValues, deps: ChatFormDeps): FormContext {
  const pick = (key: string) => {
    const raw = values[key];
    return (raw === undefined || raw === null ? "" : String(raw)).trim();
  };
  const number = (key: string) => {
    const parsed = Number(pick(key));
    return Number.isFinite(parsed) ? parsed : 0;
  };
  // 表单里没有这个字段时按启用处理（新建默认启用）；有就照填的值来
  const flag = (key: string) => (pick(key) === "" ? true : pick(key) === "true");
  const list = (key: string) => pick(key).split(",").map((item) => item.trim()).filter(Boolean);
  const optional = (target: Record<string, unknown>, pairs: [string, unknown][]) => {
    for (const [key, value] of pairs) {
      if (Array.isArray(value) ? value.length > 0 : value !== "" && value !== undefined) target[key] = value;
    }
    return target;
  };
  const kind = name.startsWith("plan_") ? name.slice(5) : "";
  return { name, kind, values, defaults, deps, pick, number, flag, list, optional };
}

const unknownActionNotice = (name: string) => "这个动作我还不会处理：" + name;

/* ── 独立确认类写操作：统一产出确认动作描述符（kind / target / params） ─────── */

const confirmAction = (
  title: string,
  action: ConfirmActionDescriptor,
  options: { reauth?: boolean } = {},
): ChatFormOutcome => ({
  type: "confirm",
  title,
  action,
  ...(options.reauth ? { reauth: true } : {}),
});

const trackDecision: OutcomeHandler = (ctx) => {
  const proposalId = ctx.pick("proposal_id");
  if (!proposalId) return { type: "notice", text: "要给提案编号" };
  const reason = ctx.pick("reason");
  if (!reason) return { type: "notice", text: "忽略或驳回需要填写理由" };
  const ignore = ctx.kind === "tracking_proposal_ignore";
  return confirmAction(ignore ? "确认忽略跟踪提案" : "确认驳回跟踪提案", {
    kind: ignore ? "tracking_proposal_ignore" : "tracking_proposal_reject",
    target: proposalId,
    params: { reason },
  });
};

const trackingRun: OutcomeHandler = (ctx) => {
  const providerId = ctx.pick("provider_id");
  const sourceId = ctx.pick("source_id");
  if (providerId && !TRACKING_ID_RE.test(providerId)) {
    return { type: "notice", text: "接入方编号非法：只允许小写字母、数字、- 和 _（1–64 位）" };
  }
  if (sourceId && !TRACKING_ID_RE.test(sourceId)) {
    return { type: "notice", text: "数据源编号非法：只允许小写字母、数字、- 和 _（1–64 位）" };
  }
  if (sourceId && !providerId) {
    return { type: "notice", text: "重试单个数据源时必须同时填写接入方编号" };
  }
  if (providerId && sourceId) {
    const target = `${providerId}/${sourceId}`;
    return confirmAction("确认重试数据源 " + trackingRunTargetLabel(providerId, sourceId), {
      kind: "tracking_run",
      target,
      params: {},
    });
  }
  const params: Record<string, unknown> = providerId ? { provider_id: providerId } : {};
  return confirmAction("确认执行上游跟踪运行（" + trackingRunTargetLabel(providerId, sourceId) + "）", {
    kind: "tracking_run",
    target: providerId || "all",
    params,
  });
};

const accountCreate: OutcomeHandler = (ctx) => {
  const loginName = ctx.pick("login_name");
  if (!loginName) return { type: "notice", text: "要给登录名" };
  const accountKind = ctx.pick("kind") || "internal";
  const role = accountKind === "internal" ? ctx.pick("role") || "internal_readonly" : undefined;
  const params: Record<string, unknown> = {
    login_name: loginName,
    kind: accountKind,
    display_name: ctx.pick("display_name"),
    invite: true,
  };
  if (role !== undefined) params.role = role;
  return confirmAction("确认创建账号", {
    kind: "account_create",
    target: loginName,
    params,
  });
};

const accountActionTitle: Record<string, string> = {
  account_disable: "确认停用账号",
  account_enable: "确认启用账号",
  account_invite: "确认重发邀请",
  account_reset_password: "确认重置账号密码",
};

const accountToggle: OutcomeHandler = (ctx) => {
  const accountId = ctx.pick("id");
  if (!accountId) return { type: "notice", text: "要给账号编号" };
  return confirmAction(
    accountActionTitle[ctx.kind] ?? "确认账号操作",
    { kind: ctx.kind, target: accountId, params: {} },
    { reauth: ctx.kind === "account_reset_password" },
  );
};

const accountRole: OutcomeHandler = (ctx) => {
  const accountId = ctx.pick("id");
  const role = ctx.pick("role");
  if (!accountId || !role) return { type: "notice", text: "要给账号编号与新角色" };
  return confirmAction("确认修改账号角色", {
    kind: "account_role",
    target: accountId,
    params: { role },
  });
};

const subscriptionCreate: OutcomeHandler = async (ctx) => {
  const templateId = ctx.pick("template_id");
  const term = ctx.pick("term") || "month";
  const subscriptionId = ctx.pick("subscription_id");
  const date = ctx.pick("date");
  if (!templateId) return { type: "notice", text: "要选择订阅模板" };
  if (!subscriptionId) return { type: "notice", text: "要给订阅编号" };
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return { type: "notice", text: "起始日期格式应为 YYYY-MM-DD" };
  try {
    const [templatePayload, planPayload] = await Promise.all([ctx.deps.fetchSubscriptionTemplates(), ctx.deps.fetchBillingPlans()]);
    const template = templatePayload.templates.find((item) => item.template_id === templateId);
    if (!template) return { type: "notice", text: "没有这个订阅模板：" + templateId };
    if (!template.terms.some((item) => item.term === term)) {
      return { type: "notice", text: "该订阅模板不支持这个周期，可选：" + template.terms.map((item) => item.label).join(" / ") };
    }
    const ops = buildSubscriptionOps(template, {
      subscriptionId,
      accountRef: ctx.pick("account_ref"),
      date,
      term,
      plans: planPayload.plans,
      note: ctx.pick("note"),
    });
    const termLabel = template.terms.find((item) => item.term === term)?.label ?? term;
    return { type: "pending", title: "对话表单：新建订阅 " + template.name + " · " + termLabel, ops };
  } catch (error) {
    return { type: "notice", text: error instanceof Error ? error.message : "订阅模板读取失败" };
  }
};

const subscriptionBinding: OutcomeHandler = (ctx) => {
  const holdingId = ctx.pick("holding_id");
  const scopeKind = ctx.pick("scope_kind") || "provider_id";
  const scopeValue = ctx.pick("scope_value");
  if (!holdingId || !scopeValue) return { type: "notice", text: "要填订阅编号与范围取值" };
  const isUpsert = ctx.kind === "subscription_binding_upsert";
  const op = isUpsert ? buildBindingOp(holdingId, scopeKind, scopeValue) : buildUnbindOp(holdingId, scopeKind, scopeValue);
  return {
    type: "pending",
    title: (isUpsert ? "对话表单：绑定接入到订阅 " : "对话表单：解除订阅绑定 ") + holdingId,
    ops: [op],
  };
};

const subscriptionCostRecord: OutcomeHandler = (ctx) => {
  const period = ctx.pick("period");
  const holdingId = ctx.pick("holding_id");
  if (!/^\d{4}-\d{2}$/.test(period)) return { type: "notice", text: "账期格式应为 YYYY-MM" };
  if (!holdingId) return { type: "notice", text: "要给订阅编号" };
  const micros = parseMoneyToMicros(ctx.pick("amount"));
  if (micros === null) return { type: "notice", text: "本期实际金额要是非负数字（最多 6 位小数）" };
  return {
    type: "pending",
    title: "对话表单：录入订阅账单 " + period + " / " + holdingId,
    ops: [buildBillOp(period, holdingId, micros, ctx.pick("invoice_ref"), ctx.pick("note"))],
  };
};

const splitCsv = (text: string): string[] =>
  text.split(/[,，]/).map((item) => item.trim()).filter(Boolean);

const alertChannelUpsert: OutcomeHandler = (ctx) => {
  const id = ctx.pick("id");
  const name = ctx.pick("name");
  const kind = ctx.pick("kind") || "webhook";
  if (!id) return { type: "notice", text: "要给渠道编号" };
  if (!/^[a-z0-9_-]{1,64}$/.test(id)) return { type: "notice", text: "渠道编号只能用小写字母、数字、- 与 _（1–64 位）" };
  if (!name) return { type: "notice", text: "要给渠道名称" };
  let config: Record<string, unknown>;
  if (kind === "email") {
    const portText = ctx.pick("port") || "465";
    const port = Number(portText);
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      return { type: "notice", text: "SMTP 端口要是 1–65535 的整数" };
    }
    const host = ctx.pick("host");
    const passwordRef = ctx.pick("password_ref");
    const from = ctx.pick("from");
    if (!host || /\s/.test(host)) return { type: "notice", text: "SMTP 主机必填且不能含空白" };
    if (!/^[A-Z][A-Z0-9_]{0,63}$/.test(passwordRef)) return { type: "notice", text: "SMTP 口令环境变量名要填环境变量名（大写字母开头）" };
    const to = splitCsv(ctx.pick("to"));
    if (to.some((item) => !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(item))) {
      return { type: "notice", text: "收件人邮箱格式不正确" };
    }
    const username = ctx.pick("username");
    config = {
      host,
      port,
      password_ref: passwordRef,
      from,
      to,
      tls: ctx.pick("tls") || "ssl",
    };
    if (username) config.username = username;
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(from)) return { type: "notice", text: "发件人邮箱格式不正确" };
    if (!["ssl", "starttls", "none"].includes(String(config.tls))) return { type: "notice", text: "传输加密只能是 ssl / starttls / none" };
  } else if (["webhook", "feishu", "wecom"].includes(kind)) {
    const urlRef = ctx.pick("url_ref");
    if (!/^[A-Z][A-Z0-9_]{0,63}$/.test(urlRef)) return { type: "notice", text: "回调地址环境变量名要填环境变量名（大写字母开头）" };
    config = { url_ref: urlRef };
  } else {
    return { type: "notice", text: "渠道类型只能是 webhook / feishu / wecom / email" };
  }
  return confirmAction("确认保存通知渠道", {
    kind: "alert_channel_upsert",
    target: id,
    params: { id, kind, name, enabled: ctx.flag("enabled"), config },
  });
};

const alertRuleUpsert: OutcomeHandler = (ctx) => {
  const id = ctx.pick("id");
  const name = ctx.pick("name");
  const kind = ctx.pick("kind") || "quota_threshold";
  if (!id) return { type: "notice", text: "要给规则编号" };
  if (!/^[a-z0-9_-]{1,64}$/.test(id)) return { type: "notice", text: "规则编号只能用小写字母、数字、- 与 _（1–64 位）" };
  if (!name) return { type: "notice", text: "要给规则名称" };
  const parsed = parseJsonObjectField(ctx.pick("config_json") || "{}", "规则配置 JSON");
  if (!parsed.ok) return { type: "notice", text: parsed.error };
  const recipients = splitCsv(ctx.pick("recipients"));
  if (recipients.some((item) => !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(item))) {
    return { type: "notice", text: "收件人邮箱格式不正确" };
  }
  const roles = splitCsv(ctx.pick("subscriber_roles"));
  if (roles.some((role) => !["platform_admin", "ops", "cost_admin", "internal_readonly"].includes(role))) {
    return { type: "notice", text: "订阅角色只能是 platform_admin / ops / cost_admin / internal_readonly" };
  }
  return confirmAction("确认保存告警规则", {
    kind: "alert_rule_upsert",
    target: id,
    params: {
      id,
      kind,
      name,
      enabled: ctx.flag("enabled"),
      config: parsed.value,
      channel_ids: splitCsv(ctx.pick("channel_ids")),
      recipients,
      subscriber_roles: roles,
    },
  });
};

const alertSilenceAdd: OutcomeHandler = (ctx) => {
  const reason = ctx.pick("reason");
  if (!reason) return { type: "notice", text: "要填静默理由" };
  const hours = Number(ctx.pick("hours") || "1");
  if (!Number.isFinite(hours) || hours <= 0 || hours > 8760) {
    return { type: "notice", text: "持续小时数要在 0 到 8760 之间" };
  }
  const start = new Date();
  const end = new Date(start.getTime() + hours * 3_600_000);
  return confirmAction("确认创建告警静默窗口", {
    kind: "alert_silence_add",
    target: "silence",
    params: {
      reason,
      starts_at: start.toISOString(),
      ends_at: end.toISOString(),
      kinds: splitCsv(ctx.pick("kinds")),
      hours,
    },
  });
};

const alertSilenceEnd: OutcomeHandler = (ctx) => {
  const id = ctx.pick("silence_id");
  if (!id) return { type: "notice", text: "要给静默窗口编号" };
  return confirmAction("确认立即结束静默窗口", {
    kind: "alert_silence_end",
    target: id,
    params: {},
  });
};

const alertEventAck: OutcomeHandler = (ctx) => {
  const raw = ctx.pick("event_id");
  if (!/^[1-9][0-9]{0,11}$/.test(raw)) return { type: "notice", text: "告警事件编号必须是正整数" };
  return confirmAction("确认告警事件", {
    kind: "alert_event_ack",
    target: raw,
    params: {},
  });
};

const alertEvaluate: OutcomeHandler = () =>
  confirmAction("确认立即评估告警规则", { kind: "alert_evaluate", target: "alerts", params: {} });

const costAllocationRun: OutcomeHandler = (ctx) => {
  const period = ctx.pick("period");
  if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(period)) return { type: "notice", text: "账期格式应为 YYYY-MM" };
  return confirmAction("确认重算分摊草稿", {
    kind: "cost_allocation_run",
    target: period,
    params: { period },
  });
};

const lifecycleRun: OutcomeHandler = () =>
  confirmAction(
    "确认执行订阅生命周期检查",
    { kind: "subscription_lifecycle_run", target: "subscriptions", params: {} },
    { reauth: true },
  );

const reloadAction: OutcomeHandler = () =>
  confirmAction("确认重载网关", { kind: "reload", target: "gateway", params: {} });

const backupAction: OutcomeHandler = () =>
  confirmAction("确认立即备份", { kind: "backup", target: "backups", params: {} });

const modelSync: OutcomeHandler = (ctx) => {
  const providerId = ctx.pick("provider_id");
  if (!providerId) return { type: "notice", text: "要给接入方编号" };
  if (!/^[a-z0-9_-]{1,64}$/.test(providerId)) return { type: "notice", text: "接入方编号只能用小写字母、数字、- 与 _" };
  return { type: "modelSync", providerId, providerName: ctx.pick("provider_name") || providerId };
};

const DIRECT_HANDLERS: Record<string, OutcomeHandler> = {
  reload: reloadAction,
  backup: backupAction,
  usage_rebuild: () => ({ type: "usageRebuild" }),
  tracking_proposal_ignore: trackDecision,
  tracking_proposal_reject: trackDecision,
  tracking_run: trackingRun,
  account_create: accountCreate,
  account_disable: accountToggle,
  account_enable: accountToggle,
  account_invite: accountToggle,
  account_reset_password: accountToggle,
  account_role: accountRole,
  subscription_create: subscriptionCreate,
  subscription_binding_upsert: subscriptionBinding,
  subscription_binding_remove: subscriptionBinding,
  subscription_cost_record: subscriptionCostRecord,
  alert_channel_upsert: alertChannelUpsert,
  alert_rule_upsert: alertRuleUpsert,
  alert_silence_add: alertSilenceAdd,
  alert_silence_end: alertSilenceEnd,
  alert_event_ack: alertEventAck,
  alert_evaluate: alertEvaluate,
  cost_allocation_run: costAllocationRun,
  subscription_lifecycle_run: lifecycleRun,
  model_sync: modelSync,
};

/* ── ops 类表单分派（产出变更文档，标题由 TITLE_BUILDERS 拼接） ────────────── */

const TITLE_BUILDERS: Record<string, (ctx: FormContext) => string> = {
  quota_upsert: (ctx) => "对话表单：配置配额 " + (ctx.pick("scope_kind") || "org") + "/" + ctx.pick("scope_id"),
  quota_remove: (ctx) => "对话表单：移除配额 " + (ctx.pick("scope_kind") || "org") + "/" + ctx.pick("scope_id"),
  model_group_upsert: (ctx) => "对话表单：模型组 " + ctx.pick("id"),
  key_set_allowed_models: (ctx) => "对话表单：密钥可用模型 " + ctx.pick("id"),
  org_upsert: (ctx) => "对话表单：新建 / 修改组织 " + ctx.pick("id"),
  org_disable: (ctx) => "对话表单：停用组织 " + ctx.pick("id"),
  dictionary_upsert: (ctx) => "对话表单：新建 / 修改归属字典 " + (ctx.pick("kind") || "application") + "/" + ctx.pick("id"),
  dictionary_disable: (ctx) => "对话表单：停用归属字典 " + (ctx.pick("kind") || "application") + "/" + ctx.pick("id"),
  price_publish: (ctx) => "对话表单：发布价格版本 " + ctx.pick("id"),
  model_alias_upsert: (ctx) => "对话表单：保存模型别名 " + ctx.pick("alias"),
  endpoint_price_binding_upsert: (ctx) => "对话表单：绑定接入点 " + ctx.pick("endpoint_id") + " 价格",
  endpoint_price_binding_remove: (ctx) => "对话表单：解除接入点绑价 " + ctx.pick("endpoint_id"),
  price_rule_publish: (ctx) => "对话表单：发布计价规则版本 " + ctx.pick("id"),
  provider_fee_publish: (ctx) => "对话表单：发布平台费 / BYOK 费版本 " + ctx.pick("id"),
  credit_pack_publish: (ctx) => "对话表单：发布积分包版本 " + ctx.pick("id"),
  billing_plan_publish: (ctx) => "对话表单：发布订阅套餐版本 " + ctx.pick("id"),
  provider_upsert: (ctx) => "对话表单：新建 / 修改接入方 " + ctx.pick("id"),
  provider_set_secret: (ctx) => "对话表单：更换接入方 " + ctx.pick("id") + " 的上游密钥",
  provider_disable: (ctx) => "对话表单：停用接入方 " + ctx.pick("id"),
  endpoint_upsert: (ctx) => "对话表单：新建 / 修改接入点 " + ctx.pick("id"),
  endpoint_disable: (ctx) => "对话表单：停用接入点 " + ctx.pick("id"),
  key_create: (ctx) => "对话表单：签发密钥 " + (ctx.pick("user_id") || ctx.pick("team_id") || ctx.pick("agent_id") || ""),
  key_revoke: (ctx) => "对话表单：吊销密钥 " + ctx.pick("id"),
  key_rotate: () => "对话表单：轮换密钥",
  setting_upsert: () => "对话表单：修改统计时区",
  routing_policy_update: () => "对话表单：修改路由、超时与熔断策略",
  mcp_policy_update: () => "对话表单：修改 MCP 桥接治理策略",
  mcp_credential_set: (ctx) => "对话表单：设置 / 更换 MCP 凭证 " + ctx.pick("origin"),
  mcp_credential_remove: (ctx) => "对话表单：删除 MCP 凭证 " + ctx.pick("origin"),
  user_upsert: (ctx) => "对话表单：新建 / 修改用户 " + ctx.pick("id"),
  user_disable: (ctx) => "对话表单：停用用户 " + ctx.pick("id"),
  user_enable: (ctx) => "对话表单：启用用户 " + ctx.pick("id"),
  user_delete: (ctx) => "对话表单：删除用户 " + ctx.pick("id"),
  org_delete: (ctx) => "对话表单：删除组织 " + ctx.pick("id"),
  org_member_upsert: (ctx) => "对话表单：组织成员 " + ctx.pick("user_id") + "@" + ctx.pick("organization_id"),
  org_member_remove: (ctx) => "对话表单：移除组织成员 " + ctx.pick("user_id") + "@" + ctx.pick("organization_id"),
  team_upsert: (ctx) => "对话表单：新建 / 修改团队 " + ctx.pick("id"),
  team_disable: (ctx) => "对话表单：停用团队 " + ctx.pick("id"),
  team_enable: (ctx) => "对话表单：启用团队 " + ctx.pick("id"),
  team_delete: (ctx) => "对话表单：删除团队 " + ctx.pick("id"),
  team_member_upsert: (ctx) => "对话表单：团队成员 " + ctx.pick("user_id") + "@" + ctx.pick("team_id"),
  team_member_remove: (ctx) => "对话表单：移除团队成员 " + ctx.pick("user_id") + "@" + ctx.pick("team_id"),
  project_upsert: (ctx) => "对话表单：新建 / 修改项目 " + ctx.pick("id"),
  project_disable: (ctx) => "对话表单：停用项目 " + ctx.pick("id"),
  project_delete: (ctx) => "对话表单：删除项目 " + ctx.pick("id"),
  agent_upsert: (ctx) => "对话表单：新建 / 修改 Agent " + ctx.pick("id"),
  agent_disable: (ctx) => "对话表单：停用 Agent " + ctx.pick("id"),
  agent_enable: (ctx) => "对话表单：启用 Agent " + ctx.pick("id"),
  key_set_note: (ctx) => "对话表单：修改密钥备注 " + ctx.pick("id"),
  key_set_alias: (ctx) => "对话表单：修改密钥别名 " + ctx.pick("id"),
  key_block: (ctx) => "对话表单：封禁密钥 " + ctx.pick("id"),
  key_unblock: (ctx) => "对话表单：解封密钥 " + ctx.pick("id"),
  key_delete: (ctx) => "对话表单：删除密钥 " + ctx.pick("id"),
  key_set_expiry: (ctx) => "对话表单：修改密钥到期时间 " + ctx.pick("id"),
};

const orgUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  const op = ctx.optional({ op: "org.upsert", id, kind: ctx.pick("kind") || "internal", enabled: ctx.flag("enabled") }, [
    ["name", ctx.pick("name")],
  ]);
  // 留空（空串）＝清空：省略字段；仅空白原样带入，由网关预览拒绝，不能当清空
  const costCenter = orgCostCenterForOp(ctx.values.cost_center);
  if (costCenter !== undefined) op.cost_center = costCenter;
  // 对话表单不显示联系人，但网关按整组展示信息写入：原样带回存量值，不 trim、不校验、空值不伪造
  for (const key of ["contact_name", "contact_email"] as const) {
    const value = ctx.defaults[key];
    if (value !== undefined && value !== "") op[key] = value;
  }
  // 对话表单带 models 字段时才参与拼装（旧调用方不带该字段则保留原值）；
  // 旧库缺列（models_supported=0）且未填模型时不发 models，避免误清空；填写则交给网关缺列校验失败关闭
  const models = splitNameList(ctx.pick("models"));
  if ("models" in ctx.values && (ctx.defaults.models_supported !== "0" || models.length > 0)) op.models = models;
  return { ops: [op] };
};

const dictionaryUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  const dictKind = ctx.pick("kind") || "application";
  if (!id) return { notice: "要给归属字典条目编号" };
  return {
    ops: [
      ctx.optional({ op: "dictionary.upsert", kind: dictKind, id, enabled: ctx.flag("enabled") }, [["name", ctx.pick("name")]]),
    ],
  };
};

const providerUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  const credentialRef = ctx.pick("credential_ref") || (ctx.defaults.credential_ref ?? "").trim() || deriveCredentialRef(id);
  return {
    ops: [
      ctx.optional(
        { op: "provider.upsert", id, name: ctx.pick("name"), credential_ref: credentialRef, enabled: ctx.flag("enabled") },
        [
          ["logo", ctx.pick("logo")],
          ["logo_color", ctx.pick("logo_color")],
          ["type", ctx.pick("type")],
          ["website", ctx.pick("website")],
          ["api_key_url", ctx.pick("api_key_url")],
          ["sort_order", ctx.pick("sort_order") === "" ? "" : ctx.number("sort_order")],
        ]
      ),
    ],
  };
};

const endpointUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  const effortLevels = ctx.list("effort_levels");
  const op = ctx.optional(
    {
      op: "endpoint.upsert",
      id,
      provider_id: ctx.pick("provider_id"),
      model_name: ctx.pick("model_name"),
      native_format: ctx.pick("native_format") || "anthropic_messages",
      upstream_model: ctx.pick("upstream_model"),
      base_url: ctx.pick("base_url"),
      model_kind: ctx.pick("model_kind") || "chat",
      priority: ctx.number("priority"),
      enabled: ctx.flag("enabled"),
    },
    [
      ["model_version", ctx.pick("model_version")],
      ["context_window", ctx.pick("context_window") === "" ? "" : ctx.number("context_window")],
      ["max_output_tokens", ctx.pick("max_output_tokens") === "" ? "" : ctx.number("max_output_tokens")],
      ["input_modalities", ctx.list("input_modalities")],
      ["effort_levels", effortLevels],
      ["effort_default", ctx.pick("effort_default")],
    ]
  );
  // 已登记「不提供档位」的接入点在表单里显示为空：提交时没改动就仍写回 []，
  // 不能因为空列表被省略而被整行替换清成「未登记」；服务端用隐藏默认值 effort_levels_empty=1 标记。
  if (effortLevels.length === 0 && ctx.defaults.effort_levels_empty === "1") {
    op.effort_levels = [];
  }
  return { ops: [op] };
};

const pricePublish: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给价格条目编号" };
  const modelName = ctx.pick("model");
  if (!modelName) return { notice: "要给模型名" };
  let failure = "";
  const parsePriceValue = (key: string, label: string, required: boolean): number | null | undefined => {
    const raw = ctx.pick(key);
    if (!raw) {
      if (required) {
        failure = "要填" + label;
        return undefined;
      }
      return null;
    }
    if (!/^\d+$/.test(raw)) {
      failure = label + " 要是非负整数（1e-6 单位 / 百万 token）";
      return undefined;
    }
    const value = Number(raw);
    if (!Number.isSafeInteger(value) || value > 1_000_000_000) {
      failure = label + " 超出范围（0–1000000000）";
      return undefined;
    }
    return value;
  };
  const inputPrice = parsePriceValue("input_price_micros", "输入单价", true);
  if (inputPrice === undefined) return { notice: failure };
  const outputPrice = parsePriceValue("output_price_micros", "输出单价", true);
  if (outputPrice === undefined) return { notice: failure };
  const cacheReadPrice = parsePriceValue("cache_read_price_micros", "缓存读取单价", true);
  if (cacheReadPrice === undefined) return { notice: failure };
  const cacheWritePrice = parsePriceValue("cache_write_price_micros", "缓存写入单价", false);
  if (cacheWritePrice === undefined) return { notice: failure };
  const effectiveFrom = ctx.pick("effective_from");
  if (!effectiveFrom) return { notice: "请选择生效起" };
  const effectiveTo = ctx.pick("effective_to");
  return {
    ops: [
      ctx.optional(
        {
          op: "price.publish",
          id,
          provider_id: ctx.pick("provider_id"),
          model: modelName,
          native_format: ctx.pick("native_format"),
          currency: ctx.pick("currency") || "USD",
          input_price_micros: inputPrice,
          output_price_micros: outputPrice,
          cache_read_price_micros: cacheReadPrice,
          effective_from: effectiveFrom,
        },
        [
          ["cache_write_price_micros", cacheWritePrice === null ? "" : cacheWritePrice],
          ["effective_to", effectiveTo],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const modelAliasUpsert: OpsHandler = (ctx) => {
  const alias = ctx.pick("alias");
  if (!alias) return { notice: "要给别名" };
  const actualModel = ctx.pick("actual_model");
  if (!actualModel) return { notice: "要给实际模型" };
  return {
    ops: [
      ctx.optional(
        {
          op: "model_alias.upsert",
          alias,
          actual_model: actualModel,
          enabled: ctx.flag("enabled"),
        },
        [
          ["price_model", ctx.pick("price_model")],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const endpointPriceBindingUpsert: OpsHandler = (ctx) => {
  const endpointId = ctx.pick("endpoint_id");
  if (!endpointId) return { notice: "要给接入点编号" };
  const priceId = ctx.pick("price_id");
  if (!priceId) return { notice: "要给价格条目编号" };
  return {
    ops: [
      ctx.optional(
        {
          op: "endpoint_price_binding.upsert",
          endpoint_id: endpointId,
          price_id: priceId,
        },
        [["note", ctx.pick("note")]]
      ),
    ],
  };
};

const endpointPriceBindingRemove: OpsHandler = (ctx) => {
  const endpointId = ctx.pick("endpoint_id");
  if (!endpointId) return { notice: "要给接入点编号" };
  return { ops: [{ op: "endpoint_price_binding.remove", endpoint_id: endpointId }] };
};

const priceRulePublish: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给规则条目编号" };
  const modelName = ctx.pick("model");
  if (!modelName) return { notice: "要给模型名" };
  const modelType = ctx.pick("pricing_model_type") || "rule_set";
  const ruleText = ctx.pick("rule_json");
  if (!ruleText) return { notice: "要填规则 JSON" };
  const parsedRule = parseJsonObjectField(ruleText, "规则 JSON");
  if (!parsedRule.ok) return { notice: parsedRule.error };
  const effectiveFrom = ctx.pick("effective_from");
  if (!effectiveFrom) return { notice: "请选择生效起" };
  const effectiveTo = ctx.pick("effective_to");
  return {
    ops: [
      ctx.optional(
        {
          op: "price_rule.publish",
          id,
          provider_id: ctx.pick("provider_id"),
          model: modelName,
          native_format: ctx.pick("native_format"),
          currency: ctx.pick("currency") || "USD",
          pricing_model_type: modelType,
          rule_json: parsedRule.value,
          effective_from: effectiveFrom,
        },
        [
          ["base_price_id", ctx.pick("base_price_id")],
          ["effective_to", effectiveTo],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const providerFeePublish: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给费用条目编号" };
  const feeName = ctx.pick("name");
  if (!feeName) return { notice: "要给费用名称" };
  const parsedCondition = parseJsonObjectField(ctx.pick("condition_json") || "{}", "条件 JSON");
  if (!parsedCondition.ok) return { notice: parsedCondition.error };
  const effectText = ctx.pick("effect_json");
  if (!effectText) return { notice: "要填效果 JSON" };
  const parsedEffect = parseJsonObjectField(effectText, "效果 JSON");
  if (!parsedEffect.ok) return { notice: parsedEffect.error };
  const effectiveFrom = ctx.pick("effective_from");
  if (!effectiveFrom) return { notice: "请选择生效起" };
  const effectiveTo = ctx.pick("effective_to");
  return {
    ops: [
      ctx.optional(
        {
          op: "provider_fee.publish",
          id,
          provider_id: ctx.pick("provider_id"),
          name: feeName,
          fee_type: ctx.pick("fee_type") || "platform_fee",
          basis: ctx.pick("basis") || "topup_amount",
          currency: ctx.pick("currency") || "USD",
          charge_to: ctx.pick("charge_to") || "on_top",
          condition_json: parsedCondition.value,
          effect_json: parsedEffect.value,
          effective_from: effectiveFrom,
        },
        [
          ["stack_group", ctx.pick("stack_group")],
          ["effective_to", effectiveTo],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const billingPlanPublish: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给套餐条目编号" };
  const productLine = ctx.pick("product_line");
  if (!productLine) return { notice: "要填产品线" };
  const planName = ctx.pick("name");
  if (!planName) return { notice: "要给套餐名称" };
  const priceJson = parseJsonObjectField(ctx.pick("price_json") || "{}", "价格 JSON");
  if (!priceJson.ok) return { notice: priceJson.error };
  const quotasJson = parseJsonObjectField(ctx.pick("quotas_json") || "{}", "额度池 JSON");
  if (!quotasJson.ok) return { notice: quotasJson.error };
  const creditChargeJson = parseJsonObjectField(ctx.pick("credit_charge_json") || "{}", "抵扣规则 JSON");
  if (!creditChargeJson.ok) return { notice: creditChargeJson.error };
  const rateLimitsJson = parseJsonObjectField(ctx.pick("rate_limits_json") || "{}", "限速配置 JSON");
  if (!rateLimitsJson.ok) return { notice: rateLimitsJson.error };
  const overageJson = parseJsonObjectField(ctx.pick("overage_json") || "{}", "超限配置 JSON");
  if (!overageJson.ok) return { notice: overageJson.error };
  const eligibilityJson = parseJsonObjectField(ctx.pick("eligibility_json") || "{}", "资格配置 JSON");
  if (!eligibilityJson.ok) return { notice: eligibilityJson.error };
  const effectiveFrom = ctx.pick("effective_from");
  if (!effectiveFrom) return { notice: "请选择生效起" };
  const effectiveTo = ctx.pick("effective_to");
  return {
    ops: [
      ctx.optional(
        {
          op: "billing_plan.publish",
          id,
          provider_id: ctx.pick("provider_id"),
          product_line: productLine,
          name: planName,
          tier: ctx.pick("tier"),
          currency: ctx.pick("currency") || "USD",
          price_json: priceJson.value,
          quotas_json: quotasJson.value,
          credit_charge_json: creditChargeJson.value,
          rate_limits_json: rateLimitsJson.value,
          overage_json: overageJson.value,
          eligibility_json: eligibilityJson.value,
          effective_from: effectiveFrom,
        },
        [
          ["effective_to", effectiveTo],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const creditPackPublish: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给积分包条目编号" };
  const packName = ctx.pick("name");
  if (!packName) return { notice: "要给积分包名称" };
  const priceJson = parseJsonObjectField(ctx.pick("price_json") || "{}", "价格 JSON");
  if (!priceJson.ok) return { notice: priceJson.error };
  const creditsJson = parseJsonObjectField(ctx.pick("credits_json") || "{}", "面额 JSON");
  if (!creditsJson.ok) return { notice: creditsJson.error };
  const validityJson = parseJsonObjectField(ctx.pick("validity_json") || "{}", "有效期 JSON");
  if (!validityJson.ok) return { notice: validityJson.error };
  const limitsJson = parseJsonObjectField(ctx.pick("limits_json") || "{}", "购买限制 JSON");
  if (!limitsJson.ok) return { notice: limitsJson.error };
  const eligibilityJson = parseJsonObjectField(ctx.pick("eligibility_json") || "{}", "资格 JSON");
  if (!eligibilityJson.ok) return { notice: eligibilityJson.error };
  const applicationJson = parseJsonObjectField(ctx.pick("application_json") || "{}", "应用 JSON");
  if (!applicationJson.ok) return { notice: applicationJson.error };
  const refundJson = parseJsonObjectField(ctx.pick("refund_json") || "{}", "退款 JSON");
  if (!refundJson.ok) return { notice: refundJson.error };
  const effectiveFrom = ctx.pick("effective_from");
  if (!effectiveFrom) return { notice: "请选择生效起" };
  const effectiveTo = ctx.pick("effective_to");
  return {
    ops: [
      ctx.optional(
        {
          op: "credit_pack.publish",
          id,
          provider_id: ctx.pick("provider_id"),
          kind: ctx.pick("kind") || "pack",
          name: packName,
          currency: ctx.pick("currency") || "CNY",
          price_json: priceJson.value,
          credits_json: creditsJson.value,
          validity_json: validityJson.value,
          limits_json: limitsJson.value,
          eligibility_json: eligibilityJson.value,
          application_json: applicationJson.value,
          refund_json: refundJson.value,
          effective_from: effectiveFrom,
        },
        [
          ["effective_to", effectiveTo],
          ["note", ctx.pick("note")],
        ]
      ),
    ],
  };
};

const keyRotate: OpsHandler = (ctx) => {
  const targetId = (ctx.defaults.id ?? "").trim();
  const userId = (ctx.defaults.user_id ?? "").trim();
  const teamId = (ctx.defaults.team_id ?? "").trim();
  const organizationId = (ctx.defaults.organization_id ?? "").trim();
  const agentId = (ctx.defaults.agent_id ?? "").trim();
  const serviceAccount = (ctx.defaults.service_account ?? "") === "1";
  const targetLabel = ctx.pick("target") || targetId;
  if (!targetId || !(userId || teamId || agentId)) {
    return { notice: "轮换参数不完整：需要旧密钥编号、用户 / 团队 / Agent 归属之一和 0～8760 小时之间的宽限期" };
  }
  const parsedGrace = parseGraceHours(ctx.pick("grace_hours"));
  if (!parsedGrace.ok) return { notice: parsedGrace.error };
  const plan = computeGraceDeadline({
    oldExpiresAt: ctx.defaults.old_expires_at ?? "",
    graceHours: parsedGrace.hours,
    nowMs: Date.now(),
  });
  if (!plan.ok) return { notice: plan.error };
  const until = plan.until;
  const now = Date.now();
  const newExpires = ctx.pick("new_expires_at");
  if (newExpires) {
    const parsed = Date.parse(newExpires);
    if (!RFC3339_SECONDS_RE.test(newExpires) || !Number.isFinite(parsed) || parsed <= now) {
      return { notice: "新密钥到期时间要晚于当前时刻；留空表示永不过期" };
    }
  }
  const createOp: Record<string, unknown> = { op: "key.create" };
  for (const [field, value] of [
    ["user_id", userId],
    ["team_id", teamId],
    ["organization_id", organizationId],
    ["agent_id", agentId],
  ] as const) {
    if (value) createOp[field] = value;
  }
  if (serviceAccount) createOp.service_account = true;
  return {
    ops: [
      ctx.optional(createOp, [
        ["project_id", ctx.pick("project_id")],
        ["application_id", ctx.pick("application_id")],
        ["tool_id", ctx.pick("tool_id")],
        ["note", ctx.pick("note")],
        ["expires_at", newExpires],
      ]),
      { op: "key.set_expiry", id: targetId, expires_at: until },
    ],
    title: "对话表单：轮换密钥 " + targetLabel,
  };
};

const settingUpsert: OpsHandler = (ctx) => {
  const key = ctx.pick("key") || "usage.day_offset";
  const value = ctx.pick("value");
  if (!value) return { notice: "要填新的统计时区（UTC 或 ±HH:MM）" };
  return { ops: [{ op: "setting.upsert", key, value }] };
};

const routingPolicyUpdate: OpsHandler = (ctx) => {
  const built = buildRoutingPolicyOps(ctx.values);
  if (!built.ok) return { notice: built.error };
  return { ops: built.ops };
};

const MCP_POLICY_NUMBERS: ReadonlyArray<readonly [string, number]> = [
  ["max_tool_rounds", 8],
  ["request_timeout_ms", 15000],
  ["max_retries", 1],
  ["failure_threshold", 5],
  ["open_cooldown_ms", 30000],
  ["half_open_successes", 2],
  ["half_open_permits", 1],
];

const mcpPolicyUpdate: OpsHandler = (ctx) => {
  const origins = ctx
    .pick("allowed_origins")
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean);
  const value: Record<string, unknown> = { allowed_origins: origins };
  for (const [field, fallback] of MCP_POLICY_NUMBERS) {
    const raw = ctx.pick(field);
    if (!raw) {
      value[field] = fallback;
      continue;
    }
    const parsed = Number(raw);
    if (!Number.isFinite(parsed) || !Number.isInteger(parsed)) {
      return { notice: field + " 要填整数" };
    }
    value[field] = parsed;
  }
  return {
    ops: [{ op: "setting.upsert", key: "mcp.policy", value: JSON.stringify(value) }],
  };
};

const mcpCredentialSet: OpsHandler = (ctx) => {
  const origin = ctx.pick("origin");
  if (!origin) return { notice: "要给 MCP 来源" };
  const secret = ctx.pick("secret");
  if (!secret) return { notice: "要填 MCP 凭证密钥" };
  return { ops: [{ op: "mcp_credential.set", origin, secret }] };
};

const mcpCredentialRemove: OpsHandler = (ctx) => {
  const origin = ctx.pick("origin");
  if (!origin) return { notice: "要给 MCP 来源" };
  return { ops: [{ op: "mcp_credential.remove", origin }] };
};

const quotaUpsert: OpsHandler = (ctx) => {
  const scopeKind = ctx.pick("scope_kind") || "org";
  const scopeId = ctx.pick("scope_id");
  if (!scopeId) return { notice: "要给范围对象编号" };
  if (ctx.pick("max_amount_micros")) {
    return { notice: "金额上限字段已改为 max_amount（美元文本，最多 6 位小数），不再接受 max_amount_micros" };
  }
  const result = buildQuotaUpsertOp(scopeKind, scopeId, {
    period: ctx.pick("period") || "month",
    maxRequests: ctx.pick("max_requests"),
    maxTokens: ctx.pick("max_tokens"),
    maxAmount: ctx.pick("max_amount"),
    rpm: ctx.pick("rpm"),
    tpm: ctx.pick("tpm"),
    concurrency: ctx.pick("concurrency"),
    limitMode: ctx.pick("limit_mode") || "soft",
    overageAction: ctx.pick("overage_action") || "alert",
    reason: ctx.pick("reason"),
  });
  if (!result.ok) {
    return { notice: Object.values(result.errors).filter(Boolean).join("；") || "配额表单校验未通过" };
  }
  return { ops: [result.op] };
};

const modelGroupUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要填模型组名" };
  const visibility = ctx.pick("visibility_mode") || "all";
  const op: Record<string, unknown> = {
    op: "model_group.upsert", id, published: ctx.flag("published"),
    sort_strategy: ctx.pick("sort_strategy") || "priority", visibility_mode: visibility,
    visible_orgs: visibility === "selected" ? ctx.pick("visible_orgs").split(/[,，]/).map((s) => s.trim()).filter(Boolean) : [],
  };
  if (ctx.pick("display_name")) op.display_name = ctx.pick("display_name");
  if (ctx.pick("description")) op.description = ctx.pick("description");
  for (const [field, label] of [
    ["sort_order", "排序值"],
    ["default_context_window", "默认上下文窗口"],
    ["default_max_output_tokens", "默认输出上限"],
  ] as [string, string][]) {
    const raw = ctx.pick(field);
    if (!raw) continue;
    if (!/^\d+$/.test(raw)) return { notice: label + "要填非负整数" };
    op[field] = Number(raw);
  }
  return { ops: [op] };
};

const keySetAllowedModels: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给密钥编号" };
  const allowed = splitAllowedModels(ctx.pick("allowed_models"));
  return { ops: [{ op: "key.set_allowed_models", id, allowed_models: allowed }] };
};

const splitNameList = (text: string): string[] =>
  text.split(/[,，]/).map((item) => item.trim()).filter(Boolean);

const identityIdOnly = (op: string): OpsHandler => (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给编号" };
  return { ops: [{ op, id }] };
};

const userUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给用户编号" };
  const status = ctx.pick("status") || "active";
  const enabled = ctx.flag("enabled");
  if (enabled !== (status === "active")) {
    return {
      notice:
        "启用与状态不一致：只有状态为 active（启用中）时才能启用，invited（待激活）/ disabled（已停用）不能启用。请把启用与状态改成一致",
    };
  }
  return {
    ops: [
      {
        op: "user.upsert",
        id,
        kind: ctx.pick("kind") || "internal",
        login_name: ctx.pick("login_name") || null,
        display_name: ctx.pick("display_name") || null,
        enabled,
        status,
      },
    ],
  };
};

const orgMemberUpsert: OpsHandler = (ctx) => {
  const userId = ctx.pick("user_id");
  const organizationId = ctx.pick("organization_id");
  if (!userId || !organizationId) return { notice: "要给用户编号和组织编号" };
  return {
    ops: [
      {
        op: "org.member.upsert",
        user_id: userId,
        organization_id: organizationId,
        user_role: ctx.pick("user_role") || "org_member",
        enabled: ctx.flag("enabled"),
      },
    ],
  };
};

const orgMemberRemove: OpsHandler = (ctx) => {
  const userId = ctx.pick("user_id");
  const organizationId = ctx.pick("organization_id");
  if (!userId || !organizationId) return { notice: "要给用户编号和组织编号" };
  return { ops: [{ op: "org.member.remove", user_id: userId, organization_id: organizationId }] };
};

const teamUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给团队编号" };
  const op: Record<string, unknown> = {
    op: "team.upsert",
    id,
    organization_id: ctx.pick("organization_id") || null,
    name: ctx.pick("name") || null,
    team_alias: ctx.pick("team_alias") || null,
    description: ctx.pick("description") || null,
    enabled: ctx.flag("enabled"),
  };
  const models = splitNameList(ctx.pick("models"));
  if (ctx.defaults.models_supported !== "0" || models.length > 0) op.models = models;
  return { ops: [op] };
};

const teamMemberUpsert: OpsHandler = (ctx) => {
  const teamId = ctx.pick("team_id");
  const userId = ctx.pick("user_id");
  if (!teamId || !userId) return { notice: "要给团队编号和用户编号" };
  return {
    ops: [
      {
        op: "team.member.upsert",
        team_id: teamId,
        user_id: userId,
        role: ctx.pick("role") || "user",
        enabled: ctx.flag("enabled"),
      },
    ],
  };
};

const teamMemberRemove: OpsHandler = (ctx) => {
  const teamId = ctx.pick("team_id");
  const userId = ctx.pick("user_id");
  if (!teamId || !userId) return { notice: "要给团队编号和用户编号" };
  return { ops: [{ op: "team.member.remove", team_id: teamId, user_id: userId }] };
};

const projectUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  const teamId = ctx.pick("team_id");
  if (!id) return { notice: "要给项目编号" };
  if (!teamId) return { notice: "要给项目所属团队" };
  const op: Record<string, unknown> = {
    op: "project.upsert",
    id,
    team_id: teamId,
    project_alias: ctx.pick("project_alias") || null,
    name: ctx.pick("name") || null,
    description: ctx.pick("description") || null,
    enabled: ctx.flag("enabled"),
  };
  const models = splitNameList(ctx.pick("models"));
  if (ctx.defaults.models_supported !== "0" || models.length > 0) op.models = models;
  return { ops: [op] };
};

const agentUpsert: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给 Agent 编号" };
  return {
    ops: [
      {
        op: "agent.upsert",
        id,
        name: ctx.pick("name") || null,
        enabled: ctx.flag("enabled"),
        kill_switch: ctx.pick("kill_switch") === "true",
      },
    ],
  };
};

const keySetExpiry: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给密钥编号" };
  const expiresAt = ctx.pick("expires_at");
  if (expiresAt) {
    if (!RFC3339_SECONDS_RE.test(expiresAt)) {
      return { notice: "到期时间要填带时区的秒级 RFC 3339，例如 2030-01-01T00:00:00Z；留空表示永不过期" };
    }
    const parsed = Date.parse(expiresAt);
    if (!Number.isFinite(parsed) || parsed <= Date.now()) {
      return { notice: "到期时间必须晚于当前时刻；留空表示永不过期" };
    }
  }
  return { ops: [{ op: "key.set_expiry", id, expires_at: expiresAt || null }] };
};

const keySetNote: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给密钥编号" };
  return { ops: [{ op: "key.set_note", id, note: ctx.pick("note") || null }] };
};

const keySetAlias: OpsHandler = (ctx) => {
  const id = ctx.pick("id");
  if (!id) return { notice: "要给密钥编号" };
  return { ops: [{ op: "key.set_alias", id, key_alias: ctx.pick("key_alias") || null }] };
};

const OPS_HANDLERS: Record<string, OpsHandler> = {
  quota_upsert: quotaUpsert,
  quota_remove: (ctx) => ({ ops: [{ op: "quota.remove", scope_kind: ctx.pick("scope_kind") || "org", scope_id: ctx.pick("scope_id") }] }),
  model_group_upsert: modelGroupUpsert,
  key_set_allowed_models: keySetAllowedModels,
  org_upsert: orgUpsert,
  org_disable: (ctx) => ({ ops: [{ op: "org.disable", id: ctx.pick("id") }] }),
  dictionary_upsert: dictionaryUpsert,
  dictionary_disable: (ctx) => ({ ops: [{ op: "dictionary.disable", kind: ctx.pick("kind") || "application", id: ctx.pick("id") }] }),
  provider_upsert: providerUpsert,
  provider_set_secret: (ctx) => ({ ops: [{ op: "provider.set_secret", id: ctx.pick("id"), secret: ctx.values.secret ?? "" }] }),
  provider_disable: (ctx) => ({ ops: [{ op: "provider.disable", id: ctx.pick("id") }] }),
  endpoint_upsert: endpointUpsert,
  endpoint_disable: (ctx) => ({ ops: [{ op: "endpoint.disable", id: ctx.pick("id") }] }),
  price_publish: pricePublish,
  model_alias_upsert: modelAliasUpsert,
  endpoint_price_binding_upsert: endpointPriceBindingUpsert,
  endpoint_price_binding_remove: endpointPriceBindingRemove,
  price_rule_publish: priceRulePublish,
  provider_fee_publish: providerFeePublish,
  billing_plan_publish: billingPlanPublish,
  credit_pack_publish: creditPackPublish,
  key_create: (ctx) => {
    const op: Record<string, unknown> = { op: "key.create" };
    for (const field of ["user_id", "team_id", "organization_id", "agent_id"]) {
      const value = ctx.pick(field);
      if (value) op[field] = value;
    }
    const serviceAccount = ctx.pick("service_account");
    if (serviceAccount === "1" || serviceAccount === "true") op.service_account = true;
    return {
      ops: [
        ctx.optional(op, [
          ["id", ctx.pick("id")],
          ["project_id", ctx.pick("project_id")],
          ["application_id", ctx.pick("application_id")],
          ["tool_id", ctx.pick("tool_id")],
          ["note", ctx.pick("note")],
          ["expires_at", ctx.pick("expires_at")],
        ]),
      ],
    };
  },
  key_revoke: (ctx) => ({ ops: [{ op: "key.revoke", id: ctx.pick("id") }] }),
  key_rotate: keyRotate,
  setting_upsert: settingUpsert,
  routing_policy_update: routingPolicyUpdate,
  mcp_policy_update: mcpPolicyUpdate,
  mcp_credential_set: mcpCredentialSet,
  mcp_credential_remove: mcpCredentialRemove,
  user_upsert: userUpsert,
  user_disable: identityIdOnly("user.disable"),
  user_enable: identityIdOnly("user.enable"),
  user_delete: identityIdOnly("user.delete"),
  org_delete: identityIdOnly("org.delete"),
  org_member_upsert: orgMemberUpsert,
  org_member_remove: orgMemberRemove,
  team_upsert: teamUpsert,
  team_disable: identityIdOnly("team.disable"),
  team_enable: identityIdOnly("team.enable"),
  team_delete: identityIdOnly("team.delete"),
  team_member_upsert: teamMemberUpsert,
  team_member_remove: teamMemberRemove,
  project_upsert: projectUpsert,
  project_disable: identityIdOnly("project.disable"),
  project_delete: identityIdOnly("project.delete"),
  agent_upsert: agentUpsert,
  agent_disable: identityIdOnly("agent.disable"),
  agent_enable: identityIdOnly("agent.enable"),
  key_set_note: keySetNote,
  key_set_alias: keySetAlias,
  key_set_expiry: keySetExpiry,
  key_block: identityIdOnly("key.block"),
  key_unblock: identityIdOnly("key.unblock"),
  key_delete: identityIdOnly("key.delete"),
};

/**
 * 把对话表单（plan_* 动作名 + 表单字段）解析为结果：
 * 校验失败或未知动作给 notice；需要确认的变更给 pending；其余给要打开的对话框/确认框。
 */
export async function buildChatFormOutcome(
  name: string,
  values: ChatFormValues,
  defaults: ChatFormValues = {},
  deps: ChatFormDeps = DEFAULT_DEPS
): Promise<ChatFormOutcome> {
  const ctx = makeContext(name, values, defaults, deps);
  const direct = DIRECT_HANDLERS[ctx.kind];
  if (direct) return direct(ctx);
  const handler = OPS_HANDLERS[ctx.kind];
  if (!handler) return { type: "notice", text: unknownActionNotice(name) };
  const result = handler(ctx);
  if ("notice" in result) return { type: "notice", text: result.notice };
  if (result.ops.length === 0) return { type: "notice", text: unknownActionNotice(name) };
  const title = result.title ?? TITLE_BUILDERS[ctx.kind]?.(ctx) ?? "对话表单：" + ctx.kind;
  const proposalId = String(ctx.defaults.proposal_id ?? "").trim();
  if (proposalId) return { type: "pending", title, ops: result.ops, proposalId };
  return { type: "pending", title, ops: result.ops };
}
