/**
 * 新建接入方向导的提交构建（M2.1）：校验字段、按模板协议与勾选模型拼出 provider.upsert +
 * provider.set_secret + 每条线路的 endpoint.upsert，以及可选的订阅绑定 postOps。
 * 纯逻辑，不依赖 React/DOM、不写库；错误文案与提交标题保持与拆分前逐字一致。
 */
import { type Endpoint } from "./endpoints.ts";
import { buildEndpointLines } from "./providerModelOps.ts";
import { ITEM_ID_RE } from "./formValidation.ts";
import type { Preset, ProviderModel } from "./presets.ts";
import { deriveCredentialRef } from "./providers.ts";
import type { PlanRow } from "./billingPlans.ts";
import { buildSubscriptionOps, nextSubscriptionId, templateTermOption, type SubscriptionRow, type SubscriptionTemplate } from "./subscriptions.ts";

export type WizardNewSubscription = {
  template: SubscriptionTemplate;
  term: string;
  startDate: string;
  accountRef: string;
  autoRenew: boolean;
};

export type WizardPostStep = { title: string; ops: Record<string, unknown>[] };

export type WizardSubmitInput = {
  template: Preset;
  id: string;
  name: string;
  secret: string;
  website: string;
  apiKeyUrl: string;
  sortOrder: string;
  models: ProviderModel[] | null;
  selectedModels: Set<string>;
  subTemplates: SubscriptionTemplate[];
  subs: SubscriptionRow[];
  subscriptionId: string;
  /** 订阅型模板：existing=选择已有订阅，new=在向导里直接填订阅信息新建。 */
  subscriptionMode?: "existing" | "new";
  newSubscription?: WizardNewSubscription | null;
  /** 已有订阅编号（用于新订阅编号查重）；不传时退回 subs。 */
  subscriptionIds?: string[];
  /** 已有套餐版本（用于决定是否发布套餐）；不传视为没有已发布套餐。 */
  plans?: PlanRow[];
  /** 读取套餐版本失败时，不允许向导内新建订阅，避免误用 v1。 */
  plansLoadFailed?: boolean;
  providers: { id: string }[];
  endpoints: Endpoint[];
};

export type WizardSubmitOutcome =
  | { notice: string }
  | { ops: Record<string, unknown>[]; title: string; postSteps?: WizardPostStep[] };

/** 校验并拼出新建接入方的变更文档；失败返回给用户看的 notice。 */
export function buildProviderWizardSubmit(input: WizardSubmitInput): WizardSubmitOutcome {
  const { template } = input;
  const providerId = input.id.trim();
  if (!ITEM_ID_RE.test(providerId)) {
    return { notice: "编号只能用小写字母、数字、- 和 _，最长 64 个字符" };
  }
  if (input.providers.some((provider) => provider.id === providerId)) {
    return { notice: "这个编号已经有了" };
  }
  if (!input.name.trim()) {
    return { notice: "展示名不能空" };
  }
  if (!input.secret.trim()) {
    return { notice: "密钥先填上：接入方一律按「密钥存库」建，没有密钥的线路网关不会加载" };
  }
  if (input.sortOrder.trim() && !Number.isInteger(Number(input.sortOrder))) {
    return { notice: "排序要填整数，留空表示按名称排" };
  }

  const ops: Record<string, unknown>[] = [
    {
      op: "provider.upsert",
      id: providerId,
      name: input.name.trim(),
      credential_ref: deriveCredentialRef(providerId),
      enabled: true,
      type: template.preset_id,
      ...(input.website.trim() ? { website: input.website.trim() } : {}),
      ...(input.apiKeyUrl.trim() ? { api_key_url: input.apiKeyUrl.trim() } : {}),
      ...(input.sortOrder.trim() ? { sort_order: Number(input.sortOrder) } : {}),
    },
  ];

  // 图标与品牌色：模板给的键不在内置图标集里就不带图标（页面按首字兜底），品牌色照带。
  if (template.brand_color) ops[0].logo_color = template.brand_color;

  ops.push({ op: "provider.set_secret", id: providerId, secret: input.secret.trim() });

  /** 模板推荐模型里带的能力元数据：接口返回的模型 id 对上哪个就带上哪个的上下文/模态/思考档位等。 */
  const metaFor = (modelId: string) =>
    template.default_models.find((model) => model.client === modelId || model.upstream === modelId);

  // 选中的模型 × 模板支持的全部协议，每个组合一条线路；地址取模板里该协议的默认地址
  const chosen = (input.models ?? []).filter((item) => input.selectedModels.has(item.id));
  const takenEndpoints = new Set(input.endpoints.map((endpoint) => endpoint.id));
  let lineIndex = 0;
  for (const item of chosen) {
    const lines = buildEndpointLines({
      providerId,
      template,
      modelId: item.id,
      firstPriority: 100 - lineIndex,
    });
    for (const line of lines) {
      if (line.baseUrlMissing) {
        return {
          notice: "模板里 " + line.protocolLabel + " 没有默认地址，先在模板里补上再来一键开通",
        };
      }
      if (takenEndpoints.has(line.endpointId)) {
        return { notice: "接入点编号 " + line.endpointId + " 已经有了，换个名称或先删掉旧的" };
      }
      takenEndpoints.add(line.endpointId);
      ops.push(line.op);
      lineIndex += 1;
    }
  }

  let postSteps: WizardPostStep[] | undefined;
  if (input.subTemplates.length > 0) {
    const chosenModels = chosen.map((item) => metaFor(item.id)?.client ?? item.id);
    if (input.subscriptionMode === "new") {
      if (input.plansLoadFailed) {
        return { notice: "读取套餐版本失败，请刷新页面后重试" };
      }
      const newSub = input.newSubscription;
      if (!newSub) {
        return { notice: "请选择订阅档位、周期和订阅日期" };
      }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(newSub.startDate)) {
        return { notice: "订阅日期格式应为 YYYY-MM-DD" };
      }
      if (!newSub.template.terms.some((item) => item.term === newSub.term)) {
        return { notice: "所选订阅模板不支持这个周期" };
      }
      const termOption = templateTermOption(newSub.template, newSub.term);
      const allowed = newSub.template.models;
      if (allowed.length > 0 && !allowed.includes("*")) {
        const outside = chosenModels.filter((model) => !allowed.includes(model));
        if (outside.length > 0) {
          return { notice: "所选模型不在该订阅档位的可用模型白名单内：" + outside.join("、") };
        }
      }
      const subscriptionId = nextSubscriptionId(
        newSub.template,
        termOption.term,
        newSub.startDate,
        input.subscriptionIds ?? input.subs.map((item) => item.id),
      );
      const subscriptionOps = buildSubscriptionOps(newSub.template, {
        subscriptionId,
        providerId,
        accountRef: newSub.accountRef,
        date: newSub.startDate,
        term: termOption.term,
        plans: input.plans ?? [],
        autoRenew: newSub.autoRenew,
      });
      postSteps = [
        {
          title: "新建订阅 " + newSub.template.name + " · " + termOption.label,
          ops: subscriptionOps,
        },
        {
          title: "绑定接入方到订阅 " + subscriptionId,
          ops: [{ op: "subscription_binding.upsert", holding_id: subscriptionId, scope_kind: "provider_id", scope_value: providerId }],
        },
      ];
    } else {
      if (!input.subscriptionId) {
        return { notice: "先选择所属订阅；还没有订阅请在向导里直接新建订阅，或先到「订阅管理」创建" };
      }
      const selectedSub = input.subs.find((item) => item.id === input.subscriptionId);
      const allowed = selectedSub?.allowed_models ?? [];
      if (allowed.length > 0 && !allowed.includes("*")) {
        const outside = chosenModels.filter((model) => !allowed.includes(model));
        if (outside.length > 0) {
          return { notice: "所选模型不在该订阅的可用模型白名单内：" + outside.join("、") };
        }
      }
      postSteps = [{
        title: "绑定所属订阅",
        ops: [{ op: "subscription_binding.upsert", holding_id: input.subscriptionId, scope_kind: "provider_id", scope_value: providerId }],
      }];
    }
  }

  return {
    ops,
    title: "新建接入方 " + input.name.trim() + (lineIndex ? "（" + lineIndex + " 条线路）" : ""),
    postSteps,
  };
}
