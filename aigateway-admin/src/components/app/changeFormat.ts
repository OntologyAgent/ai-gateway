/** 变更差异的字段中文名与值格式化（预览确认框与变更记录页共用）。纯展示规则，不依赖 React 组件状态。 */
import { modalityLabel, protocolLabel } from "@/lib/endpoints";
import { orgKindLabel, subjectKindLabel } from "@/lib/keys";
import { dictionaryKindText } from "@/lib/dictionary";
import { logoGlyphLabel } from "@/components/app/ProviderLogo";
import { utcStamp } from "@/lib/time";

export const fieldLabels: Record<string, string> = {
  provider_id: "接入方",
  model_name: "客户端模型",
  upstream_model: "接入方的模型 ID",
  native_format: "协议",
  base_url: "地址",
  priority: "优先级",
  enabled: "状态",
  model_kind: "类型",
  context_window: "上下文窗口",
  max_output_tokens: "输出上限",
  model_version: "模型版本",
  name: "名称",
  // 只留 stored 之后这列只是「从哪个环境变量搬过来的」备注，别让人以为还得配环境变量
  credential_ref: "凭证变量（迁移备注）",
  logo: "图标",
  logo_color: "品牌色",
  input_modalities: "输入模态",
  effort_levels: "思考档位",
  effort_default: "默认档位",
  kind: "组织类型",
  org_id: "所属组织",
  subject_id: "主体",
  // M5.4 价格表
  model: "模型",
  alias: "别名",
  actual_model: "实际模型",
  price_model: "计价模型",
  price_id: "价格条目",
  endpoint_id: "接入点",
  version: "版本",
  currency: "币种",
  input_price_micros: "输入单价（原币 / 百万 token）",
  output_price_micros: "输出单价（原币 / 百万 token）",
  cache_read_price_micros: "缓存读取单价（原币 / 百万 token）",
  cache_write_price_micros: "缓存写入单价（原币 / 百万 token）",
  base_price_id: "基础价格条目",
  pricing_model_type: "定价模型类型",
  rule_json: "规则内容",
  fee_type: "费用类型",
  basis: "费用基数",
  charge_to: "收费去向",
  stack_group: "分组",
  condition_json: "条件",
  effect_json: "效果",
  price_json: "价格配置",
  credits_json: "面额配置",
  validity_json: "有效期",
  limits_json: "购买限制",
  eligibility_json: "资格",
  application_json: "应用",
  refund_json: "退款",
  wallet_id: "钱包",
  block_id: "批次",
  entry_type: "流水类型",
  source_kind: "来源类型",
  source_id: "来源编号",
  source_version: "来源版本",
  api_lines: "API 明细行数",
  subscription_lines: "订阅分摊行数",
  adjustments: "调整项数",
  unpriced_ratio: "未计价占比",
  credits: "积分",
  amount_micros: "金额（1e-6 原币）",
  scope_json: "适用范围",
  cost_basis: "成本基础",
  created_by: "创建人",
  effective_from: "生效起",
  effective_to: "生效止",
  closed_previous_version: "自动关闭的上一版本",
  closed_previous_effective_to: "上一版本关闭至",
  expires_at: "到期时间",
  key_prefix: "脱敏前缀",
  created_at: "创建时间",
  note: "备注",
  default_project_id: "默认项目",
  cost_center: "成本中心",
  // M2.1 接入方目录四列与凭证三列（以前这些键会原样露在差异卡上）
  type: "接入方类型",
  website: "官网",
  api_key_url: "取密钥地址",
  sort_order: "排序",
  credential_mode: "凭证模式",
  credential_hint: "密钥掩码",
  credential_fingerprint: "密钥指纹",
  // M9.10 权限审计的差异字段
  role: "角色",
  status: "状态",
  must_change_password: "下次登录须改密",
  binding: "组织绑定",
  // V1.2：模型组、配额、组织联系人、运行时设置
  display_name: "展示名",
  description: "简介",
  published: "对外发布",
  default_context_window: "默认上下文窗口",
  default_max_output_tokens: "默认输出上限",
  sort_strategy: "排序策略",
  visibility_mode: "可见性",
  visible_orgs: "可见组织",
  scope_kind: "范围类型",
  scope_id: "范围对象",
  period: "配额周期",
  max_amount_micros: "金额上限（1e-6）",
  max_tokens: "令牌上限",
  max_requests: "请求上限",
  rpm: "每分钟请求数",
  tpm: "每分钟令牌数",
  concurrency: "并发上限",
  limit_mode: "软限 / 硬限",
  overage_action: "超额行为",
  allowed_models: "可用模型",
  kill_switch: "隔离状态",
  blocked: "封禁状态",
  key_alias: "密钥别名",
  contact_name: "联系人",
  contact_email: "联系人邮箱",
  key: "设置项",
  value: "设置值",
};

export const opLabels: Record<string, { label: string; verb: string }> = {
  "endpoint.upsert": { label: "接入点", verb: "" },
  "model_group.upsert": { label: "模型组", verb: "修改" },
  "quota.upsert": { label: "配额策略", verb: "配置" },
  "quota.remove": { label: "配额策略", verb: "移除" },
  "key.set_allowed_models": { label: "密钥可用模型", verb: "修改" },
  "endpoint.disable": { label: "接入点", verb: "停用" },
  "provider.upsert": { label: "接入方", verb: "" },
  "provider.disable": { label: "接入方", verb: "停用" },
  "provider.set_secret": { label: "换密钥", verb: "" },
  "agent.upsert": { label: "Agent", verb: "" },
  "agent.disable": { label: "Agent", verb: "停用" },
  "agent.enable": { label: "Agent", verb: "启用" },
  "user.upsert": { label: "用户", verb: "" },
  "user.disable": { label: "用户", verb: "停用" },
  "user.enable": { label: "用户", verb: "启用" },
  "team.upsert": { label: "团队", verb: "" },
  "team.disable": { label: "团队", verb: "停用" },
  "team.enable": { label: "团队", verb: "启用" },
  "project.upsert": { label: "项目", verb: "" },
  "project.disable": { label: "项目", verb: "停用" },
  "org.member.upsert": { label: "组织成员", verb: "" },
  "org.member.remove": { label: "组织成员", verb: "移除" },
  "team.member.upsert": { label: "团队成员", verb: "" },
  "team.member.remove": { label: "团队成员", verb: "移除" },
  "org.upsert": { label: "组织", verb: "" },
  "org.disable": { label: "组织", verb: "停用" },
  "subject.upsert": { label: "主体", verb: "" },
  "subject.disable": { label: "主体", verb: "停用" },
  "dictionary.upsert": { label: "归属字典", verb: "" },
  "dictionary.disable": { label: "归属字典", verb: "停用" },
  "key.create": { label: "密钥", verb: "" },
  "key.revoke": { label: "密钥", verb: "吊销" },
  "key.set_expiry": { label: "密钥", verb: "改到期" },
  "key.set_note": { label: "密钥备注", verb: "修改" },
  "key.set_alias": { label: "密钥别名", verb: "修改" },
  "key.block": { label: "密钥", verb: "封禁" },
  "org.delete": { label: "组织", verb: "删除" },
  "user.delete": { label: "用户", verb: "删除" },
  "team.delete": { label: "团队", verb: "删除" },
  "project.delete": { label: "项目", verb: "删除" },
  "key.unblock": { label: "密钥", verb: "解封" },
  "key.delete": { label: "密钥", verb: "删除" },
  "setting.upsert": { label: "统计设置", verb: "" },
  "price.publish": { label: "价格表", verb: "发布版本" },
  "model_alias.upsert": { label: "模型别名", verb: "保存" },
  "endpoint_price_binding.upsert": { label: "接入点绑价", verb: "绑定" },
  "endpoint_price_binding.remove": { label: "接入点绑价", verb: "解除绑定" },
  "price_rule.publish": { label: "计价规则", verb: "发布版本" },
  "provider_fee.publish": { label: "平台费", verb: "发布版本" },
  "credit_pack.publish": { label: "积分包", verb: "发布版本" },
  "credit_ledger.append": { label: "积分账本", verb: "追加流水" },
  "billing_plan.publish": { label: "订阅套餐", verb: "发布版本" },
  "billing_plan_holding.upsert": { label: "套餐持有", verb: "登记 / 更新" },
  "subscription_binding.upsert": { label: "订阅绑定", verb: "绑定接入" },
  "subscription_binding.remove": { label: "订阅绑定", verb: "解除绑定" },
  "subscription_cost.record": { label: "订阅账单", verb: "录入" },
  "cost_adjustment.create": { label: "成本调整单", verb: "新增" },
  "cost_period.lock": { label: "成本账期", verb: "锁定" },
  "cost_recompute.run": { label: "账期成本", verb: "重算" },
  "settlement.generate": { label: "组织结算单", verb: "生成" },
  "account.role": { label: "账号", verb: "改角色" },
  "account.create": { label: "账号", verb: "新建" },
  "account.disable": { label: "账号", verb: "停用" },
  "account.enable": { label: "账号", verb: "启用" },
  "account.reset_password": { label: "账号", verb: "重置密码" },
  "account.invite": { label: "账号", verb: "重发邀请" },
  "session.revoke": { label: "会话", verb: "撤销" },
};

/** 主体类操作。kind、name 这两个字段名组织和主体都有，含义不同，要按操作分开翻译。 */
const isSubjectOp = (op?: string) => Boolean(op && op.startsWith("subject."));
const isDictionaryOp = (op?: string) => Boolean(op && op.startsWith("dictionary."));

/** 密钥类操作。密钥的启用标志由真变假就是「吊销」，没有恢复这个动作。 */
const isKeyOp = (op?: string) => Boolean(op && op.startsWith("key."));
const isPriceOp = (op?: string) => Boolean(op && (op.startsWith("price.") || op.startsWith("price_rule.") || op.startsWith("provider_fee.") || op.startsWith("credit_pack.") || op.startsWith("credit_ledger.") || op.startsWith("billing_plan.") || op.startsWith("billing_plan_holding.") || op.startsWith("subscription_cost.") || op.startsWith("cost_adjustment.") || op.startsWith("cost_period.") || op.startsWith("cost_recompute.") || op.startsWith("settlement.") || op.startsWith("model_alias.") || op.startsWith("endpoint_price_binding.")));

/** 字段的中文名。主体里的 kind 是主体类型（人 / Agent），name 是展示名。 */
/** 操作的中文名（「改了什么」这行与差异卡标题共用）。认不出来的原样返回。 */
export function operationLabel(op: string): string {
  const meta = opLabels[op];
  if (!meta) return op;
  return meta.verb ? meta.label + " " + meta.verb : meta.label;
}

export function fieldLabel(field: string, op?: string): string {
  if (isSubjectOp(op)) {
    if (field === "kind") return "类型";
    if (field === "name") return "展示名";
  }
  if (op && op.startsWith("account.") && field === "kind") return "账号类型";
  if (isDictionaryOp(op) && field === "kind") return "字典类型";
  if (op && op.startsWith("subscription_binding.")) {
    if (field === "holding_id") return "订阅";
    if (field === "scope_kind") return "绑定对象类型";
    if (field === "scope_value") return "绑定对象";
  }
  if (isPriceOp(op)) {
    if (field === "provider_id") return "服务商";
    if (field === "model") return "模型";
    if (field === "native_format") return "协议面";
    if (field === "note") return "变更说明";
    if (field === "kind") return "积分包类型";
    if (field === "product_line") return "产品线";
    if (field === "tier") return "档位";
    if (field === "price_json") return "价格配置";
    if (field === "quotas_json") return "额度池";
    if (field === "credit_charge_json") return "抵扣规则";
    if (field === "rate_limits_json") return "限速配置";
    if (field === "overage_json") return "超限配置";
    if (field === "eligibility_json") return "资格配置";
    if (field === "plan_id") return "套餐编号";
    if (field === "plan_version") return "套餐版本";
    if (field === "provider_account_ref") return "服务商账号";
    if (field === "paid_amount_micros") return "支付金额（1e-6 原币）";
    if (field === "auto_renew") return "自动续费";
    if (field === "starts_at") return "开始时间";
    if (field === "ends_at") return "结束时间";
    if (op?.startsWith("billing_plan_holding.") && field === "status") return "持有状态";
  }
  return fieldLabels[field] ?? field;
}

const FIELD_VALUE_LABELS: Record<string, Record<string, string>> = {
  visibility_mode: { all: "所有组织可见", selected: "仅选定组织可见" },
  sort_strategy: { priority: "优先级降序", alphabetical: "按编号升序" },
  limit_mode: { soft: "软限（仅告警）", hard: "硬限（拒绝请求）" },
  overage_action: { reject: "拒绝", alert: "只告警", downgrade: "降级（预留）" },
  period: { day: "按日", month: "按月", total: "按总量" },
  scope_kind: { org: "组织", project: "项目", key: "密钥" },
};

function show(field: string, value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") {
    if (field === "published") return value ? "已发布" : "未发布";
    if (field === "kill_switch") return value ? "已隔离" : "正常";
    if (field === "blocked") return value ? "已封禁" : "正常";
    return value ? "启用" : "停用";
  }
  if (typeof value === "string" && FIELD_VALUE_LABELS[field]?.[value]) return FIELD_VALUE_LABELS[field][value];
  return String(value);
}

/** 值写成人话。预览和变更记录页共用这一套，改前改后两边也按它比：
 *  数组用「、」连，模态、组织类型和主体类型显示中文；空数组写「无」——它是「登记过、但一项都没有」，和「—」（没登记）是两回事。
 *  kind 组织和主体都有：按操作区分，主体的显示「人 / Agent」。 */
export function formatValue(field: string, value: unknown, op?: string): string {
  if (field.endsWith("_json") && value && typeof value === "object" && !Array.isArray(value)) {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    if (value.length === 0) return "无";
    return value.map((item) => (field === "input_modalities" ? modalityLabel[String(item)] ?? String(item) : String(item))).join("、");
  }
  if (isKeyOp(op) && field === "enabled" && value === false) return "已吊销";
  if ((field === "expires_at" || field === "created_at" || field === "effective_from" || field === "effective_to" || field === "closed_previous_effective_to") && typeof value === "string") {
    return utcStamp(value);
  }
  if (isPriceOp(op) && field === "native_format" && typeof value === "string") {
    return value ? (protocolLabel[value] ?? value) : "不限协议";
  }
  if (isPriceOp(op) && field === "provider_id" && typeof value === "string") {
    return value || "通用";
  }
  if (isPriceOp(op) && field.endsWith("_price_micros") && (typeof value === "number" || typeof value === "string")) {
    const number = Number(value);
    if (Number.isFinite(number)) return (number / 1_000_000).toLocaleString("en-US", { maximumFractionDigits: 6 }) + " / 1M（原币）";
  }
  if (isPriceOp(op) && field === "closed_previous_version" && (typeof value === "number" || typeof value === "string")) {
    return "v" + value;
  }
  if (isPriceOp(op) && field === "plan_version" && (typeof value === "number" || typeof value === "string")) {
    return "v" + value;
  }
  if (op === "settlement.generate" && field === "totals" && value && typeof value === "object") {
    const byCurrency = ((value as Record<string, unknown>).by_currency ?? {}) as Record<string, { total_micros?: number }>;
    const parts = Object.keys(byCurrency)
      .sort()
      .map((currency) => currency + " " + (Number(byCurrency[currency]?.total_micros ?? 0) / 1_000_000));
    return parts.length ? "按币种合计：" + parts.join("、") : "无金额";
  }
  if (op === "cost_recompute.run" && field === "totals" && value && typeof value === "object") {
    const totals = value as Record<string, unknown>;
    const byCurrency = (totals.by_currency ?? {}) as Record<string, { amount_micros?: number }>;
    const money = Object.keys(byCurrency)
      .sort()
      .map((currency) => currency + " " + ((Number(byCurrency[currency]?.amount_micros ?? 0)) / 1_000_000) + " ")
      .join("、");
    const ratio = totals.unpriced_ratio;
    const ratioText = typeof ratio === "number" ? " · 未计价占比 " + (ratio * 100).toFixed(1) + "%" : "";
    return "事件 " + String(totals.event_count ?? 0) + "（已计价 " + String(totals.priced_events ?? 0) + " / 未计价 " + String(totals.unpriced_events ?? 0) + "）" + (money ? " · 金额 " + money.trim() : "") + ratioText;
  }
  if (op === "cost_recompute.run" && field === "diff" && value && typeof value === "object") {
    const diff = value as Record<string, unknown>;
    const baseline = diff.baseline === "none" ? "首次重算（无上一版本）" : "对比上一版本";
    return baseline + " · 新增 " + String(diff.added_lines ?? 0) + " 行 / 消失 " + String(diff.removed_lines ?? 0) + " 行 / 变更 " + String(diff.changed_lines ?? 0) + " 行";
  }
  if (op === "cost_recompute.run" && (field === "before_run_id" || field === "lines") && (value === null || value === undefined)) {
    return "无";
  }
  if (field === "native_format" && typeof value === "string") return protocolLabel[value] ?? value;
  if (field === "kind" && typeof value === "string") {
    if (isSubjectOp(op)) return subjectKindLabel[value] ?? value;
    if (isDictionaryOp(op)) return dictionaryKindText(value);
    return orgKindLabel[value] ?? value;
  }
  if (field === "logo" && typeof value === "string") return logoGlyphLabel(value);
  if (field === "rule_json" && value !== null && typeof value === "object") return JSON.stringify(value);
  return show(field, value);
}

/** 只展示人关心的字段：id 在标题里，model_kind 现在恒为 chat。顺序按人读的习惯排，不按字母。 */
const FIELD_ORDER = [
  "version",
  "name",
  "cost_center",
  "kind",
  "org_id",
  "provider_id",
  "model",
  "currency",
  "input_price_micros",
  "output_price_micros",
  "cache_read_price_micros",
  "cache_write_price_micros",
  "base_price_id",
  "pricing_model_type",
  "rule_json",
  "product_line",
  "tier",
  "price_json",
  "quotas_json",
  "credit_charge_json",
  "rate_limits_json",
  "overage_json",
  "eligibility_json",
  "plan_id",
  "plan_version",
  "provider_account_ref",
  "paid_amount_micros",
  "auto_renew",
  "status",
  "starts_at",
  "ends_at",
  "effective_from",
  "effective_to",
  "note",
  "closed_previous_version",
  "closed_previous_effective_to",
  "credential_ref",
  "model_name",
  "native_format",
  "upstream_model",
  "base_url",
  "priority",
  "enabled",
  // 展示用字段排在各自的核心字段后面：接入方是图标与品牌色，接入点是模态与思考档位
  "logo",
  "logo_color",
  "input_modalities",
  "effort_levels",
  "effort_default",
  "context_window",
  "max_output_tokens",
  "model_version",
];

const COST_RECOMPUTE_FIELDS = new Set([
  "period",
  "day_offset_minutes",
  "event_count",
  "priced_events",
  "unpriced_events",
  "totals",
  "diff",
  "note",
]);

export function changedFields(before: Record<string, unknown> | null, after: Record<string, unknown> | null, op?: string): string[] {
  const keys = new Set([...Object.keys(before ?? {}), ...Object.keys(after ?? {})]);
  const ignored = new Set(["id", "model_kind", "tenant_id", "change_id"]);
  return [...keys]
    .filter((k) => !ignored.has(k) && formatValue(k, before?.[k], op) !== formatValue(k, after?.[k], op))
    .filter((k) => (op === "cost_recompute.run" ? COST_RECOMPUTE_FIELDS.has(k) : true))
    .filter((k) => (op === "settlement.generate" ? ["period", "org_id", "version", "totals", "note"].includes(k) : true))
    .sort((a, b) => {
      const ai = FIELD_ORDER.indexOf(a);
      const bi = FIELD_ORDER.indexOf(b);
      return (ai < 0 ? 99 : ai) - (bi < 0 ? 99 : bi);
    });
}
