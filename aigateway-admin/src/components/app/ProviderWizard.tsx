import { useEffect, useState } from "react";
import { ArrowLeft, ExternalLink } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { ProviderLogo } from "@/components/app/ProviderLogo";
import { WizardModelsSection } from "@/components/app/provider-wizard/WizardModelsSection";
import { WizardPricingDraftsSection } from "@/components/app/provider-wizard/WizardPricingDraftsSection";
import { WizardSubscriptionSection } from "@/components/app/provider-wizard/WizardSubscriptionSection";
import { WizardTemplateStep } from "@/components/app/provider-wizard/WizardTemplateStep";
import { protocolLabel, type Endpoint } from "@/lib/endpoints";
import { fetchLatestBillingPlans, type PlanRow } from "@/lib/billingPlans";
import { useCan } from "@/lib/permissions";
import {
  buildProviderWizardSubmit,
  filterWizardSubscriptions,
  isKimiWizardContext,
  resolveWizardModelScope,
  type WizardModelScope,
  type WizardPostStep,
} from "@/lib/providerWizardOps";
import { draftKey, fetchDraftsForWizard, type PricingDraft } from "@/lib/pricingDrafts";
import {
  fetchProviderModels,
  slugFromName,
  type Preset,
  type PresetsState,
  type ProviderModel,
} from "@/lib/presets";
import { effectiveSubscriptionMode, fetchSubscriptionTemplates, fetchSubscriptions, type SubscriptionRow, type SubscriptionTemplate } from "@/lib/subscriptions";

function today(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0") + "-" + String(now.getDate()).padStart(2, "0");
}

/** 网关这版没有模板目录时的兜底：只留一个「自定义」，模型与地址都得建好后在详情页加。 */
const CUSTOM: Preset = {
  preset_id: "custom",
  name: "自定义",
  family: null,
  protocols: ["anthropic_messages", "openai_chat", "openai_responses"],
  base_urls: {},
  icon_key: "custom",
  brand_color: "#8A8F98",
  website: null,
  api_key_url: null,
  default_models: [],
};

/** 新建接入方（M2.1，设计 4.3）：第一步挑模板，第二步填这台机器、拉模型列表并勾要开通的模型。
 *  协议不再逐个勾选：模板支持哪几种协议就按哪几种各开一条线路；协议面在这里只作为说明展示。 */
export function ProviderWizard({
  open,
  onOpenChange,
  presetsState,
  providers,
  endpoints,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  presetsState: PresetsState;
  providers: { id: string }[];
  endpoints: Endpoint[];
  onSubmit: (ops: Record<string, unknown>[], title: string, pricingDrafts?: PricingDraft[], postSteps?: WizardPostStep[]) => void;
}) {
  const canPrice = useCan()("price.write");
  const [step, setStep] = useState<1 | 2>(1);
  const [template, setTemplate] = useState<Preset | null>(null);
  const [id, setId] = useState("");
  const [name, setName] = useState("");
  const [secret, setSecret] = useState("");
  const [website, setWebsite] = useState("");
  const [apiKeyUrl, setApiKeyUrl] = useState("");
  const [sortOrder, setSortOrder] = useState("");
  /** 官网默认只读，点地址旁的铅笔才切成输入框。 */
  const [websiteEditing, setWebsiteEditing] = useState(false);
  /** 从模型列表接口拿回来的全部模型；null 表示还没获取。 */
  const [models, setModels] = useState<ProviderModel[] | null>(null);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState("");
  const [selectedModels, setSelectedModels] = useState<Set<string>>(new Set());
  const [pricingDrafts, setPricingDrafts] = useState<PricingDraft[]>([]);
  const [draftsLoading, setDraftsLoading] = useState(false);
  const [selectedDraftKeys, setSelectedDraftKeys] = useState<Set<string>>(new Set());
  const [subTemplates, setSubTemplates] = useState<SubscriptionTemplate[]>([]);
  const [subs, setSubs] = useState<SubscriptionRow[]>([]);
  const [allSubIds, setAllSubIds] = useState<string[]>([]);
  const [plans, setPlans] = useState<PlanRow[]>([]);
  const [plansFailed, setPlansFailed] = useState(false);
  const [subscriptionId, setSubscriptionId] = useState("");
  const [subMode, setSubMode] = useState<"existing" | "new">("existing");
  const [newSubTemplateId, setNewSubTemplateId] = useState("");
  const [newSubTerm, setNewSubTerm] = useState("month");
  const [newSubStartDate, setNewSubStartDate] = useState(today());
  const [newSubAccountRef, setNewSubAccountRef] = useState("");
  const [newSubAutoRenew, setNewSubAutoRenew] = useState(true);
  const [subLoading, setSubLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const presets = presetsState.kind === "ok" ? presetsState.presets : [CUSTOM];

  useEffect(() => {
    if (!open) return;
    setStep(1);
    setTemplate(null);
    setError(null);
    setSecret("");
    setWebsiteEditing(false);
    setModels(null);
    setModelsLoading(false);
    setModelsError("");
    setSelectedModels(new Set());
    setPricingDrafts([]);
    setDraftsLoading(false);
    setSelectedDraftKeys(new Set());
    setSubTemplates([]);
    setSubs([]);
    setAllSubIds([]);
    setPlans([]);
    setPlansFailed(false);
    setSubscriptionId("");
    setSubMode("existing");
    setNewSubTemplateId("");
    setNewSubTerm("month");
    setNewSubStartDate(today());
    setNewSubAccountRef("");
    setNewSubAutoRenew(true);
    setSubLoading(false);
  }, [open]);

  useEffect(() => {
    if (!open || !template) {
      setSubTemplates([]);
      setSubs([]);
      setAllSubIds([]);
      setPlans([]);
      setPlansFailed(false);
      setSubscriptionId("");
      return;
    }
    let cancelled = false;
    setSubLoading(true);
    const effectivePreset = template.preset_id === "custom" ? id.trim() : template.preset_id;
    fetchSubscriptionTemplates()
      .then((payload) => {
        if (cancelled) return null;
        const list = payload.templates.filter((item) => item.preset_id === effectivePreset);
        setSubTemplates(list);
        if (list.length === 0) {
          setSubs([]);
          setAllSubIds([]);
          setPlans([]);
          setPlansFailed(false);
          setSubscriptionId("");
          return null;
        }
        return Promise.all([
          fetchSubscriptions({ preset_id: effectivePreset }).then((subPayload) => subPayload.subscriptions),
          fetchLatestBillingPlans(list.map((item) => item.plan_id)),
        ]).then(([allRows, planPayload]) => {
          if (cancelled) return;
          const eligible = filterWizardSubscriptions(allRows, list, effectivePreset);
          setSubs(eligible);
          setAllSubIds(allRows.map((item) => item.id));
          setPlans(planPayload.plans);
          setPlansFailed(planPayload.failedIds.length > 0);
          setSubscriptionId(eligible.length === 1 ? eligible[0].id : "");
          setSubMode(eligible.length > 0 ? "existing" : "new");
          const firstTemplate = list[0];
          setNewSubTemplateId(firstTemplate.template_id);
          const firstTerms = firstTemplate.terms.map((item) => item.term);
          setNewSubTerm(firstTerms.includes("month") ? "month" : firstTerms[0] ?? "month");
          setNewSubStartDate(today());
          setNewSubAccountRef("");
          setNewSubAutoRenew(true);
        });
      })
      .catch(() => {
        if (cancelled) return;
        setSubTemplates([]);
        setSubs([]);
        setAllSubIds([]);
        setPlans([]);
        setPlansFailed(false);
        setSubscriptionId("");
      })
      .finally(() => {
        if (!cancelled) setSubLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, template, template?.preset_id === "custom" ? id.trim() : ""]);

  useEffect(() => {
    const selected = subTemplates.find((item) => item.template_id === newSubTemplateId);
    if (!selected) return;
    if (!selected.terms.some((item) => item.term === newSubTerm)) {
      setNewSubTerm(selected.terms.some((item) => item.term === "month") ? "month" : selected.terms[0]?.term ?? "month");
    }
  }, [newSubTemplateId, newSubTerm, subTemplates]);

  const pick = (preset: Preset) => {
    setTemplate(preset);
    setName(preset.name === "自定义" ? "" : preset.name);
    setWebsite(preset.website ?? "");
    setApiKeyUrl(preset.api_key_url ?? "");
    // 编号按模板键建议，撞了就在后面加 -2、-3
    const taken = new Set(providers.map((provider) => provider.id));
    let candidate = preset.preset_id;
    let suffix = 2;
    while (taken.has(candidate)) candidate = preset.preset_id + "-" + suffix++;
    setId(candidate);
    setError(null);
    setModelsError("");
    setModelsLoading(false);
    setPricingDrafts([]);
    setDraftsLoading(false);
    setSelectedDraftKeys(new Set());
    if (preset.models_url) {
      // 有模型列表接口：等第二步填完密钥后再点「获取模型列表」
      setModels(null);
      setSelectedModels(new Set());
    } else {
      // 没有模型列表接口的模板（例如自定义）退回模板推荐模型
      const fallback: ProviderModel[] = preset.default_models.map((model) => ({ id: model.client, name: "" }));
      setModels(fallback);
      setSelectedModels(new Set(fallback.map((item) => item.id)));
    }
    setStep(2);
  };

  const loadModels = async () => {
    if (!template || !template.models_url) return;
    if (template.models_auth !== "none" && !secret.trim()) {
      setModelsError("这个模型列表接口要密钥：先在上面填好密钥，再点「获取模型列表」。");
      return;
    }
    setModelsLoading(true);
    setModelsError("");
    const result = await fetchProviderModels(template.preset_id, secret.trim());
    setModelsLoading(false);
    if (result.kind === "error") {
      setModelsError(result.detail);
      return;
    }
    setModels(result.models);
    // 首次获取可沿用模板推荐勾选；刷新模型列表保留已选集合，不覆盖也不静默删除
    const recommended = new Set<string>();
    for (const item of result.models) {
      if (template.default_models.some((model) => model.client === item.id || model.upstream === item.id)) {
        recommended.add(item.id);
      }
    }
    setSelectedModels((prev) => {
      if (models === null && prev.size === 0) return recommended;
      return prev;
    });
  };

  const toggleModel = (modelId: string) => {
    setSelectedModels((prev) => {
      const next = new Set(prev);
      if (next.has(modelId)) next.delete(modelId);
      else next.add(modelId);
      return next;
    });
  };

  const toggleDraft = (key: string) => {
    setSelectedDraftKeys((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  /** 官方计价草案预填（WP5D-1）：所选模型变化时按 200ms 防抖重新匹配；匹配不到或失败时不显示区块，不阻断接入。 */
  useEffect(() => {
    if (!open || step !== 2 || !template || !id.trim() || !models) {
      setPricingDrafts([]);
      setDraftsLoading(false);
      return;
    }
    const chosen = models
      .filter((item) => selectedModels.has(item.id))
      .map((item) => {
        const meta = template.default_models.find((model) => model.client === item.id || model.upstream === item.id);
        return meta?.client ?? item.id;
      });
    const uniqueModels = [...new Set(chosen)];
    if (uniqueModels.length === 0) {
      setPricingDrafts([]);
      setSelectedDraftKeys(new Set());
      setDraftsLoading(false);
      return;
    }
    let cancelled = false;
    setDraftsLoading(true);
    const timer = window.setTimeout(() => {
      fetchDraftsForWizard(id.trim(), template.preset_id, uniqueModels)
        .then((list) => {
          if (cancelled) return;
          setPricingDrafts(list);
          setSelectedDraftKeys(new Set(list.filter((draft) => !draft.needs_review).map((draft) => draftKey(draft))));
        })
        .catch(() => {
          if (cancelled) return;
          setPricingDrafts([]);
          setSelectedDraftKeys(new Set());
        })
        .finally(() => {
          if (!cancelled) setDraftsLoading(false);
        });
    }, 200);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [open, step, template, id, models, selectedModels]);

  const submit = () => {
    if (!template) return;
    const effectiveMode = effectiveSubscriptionMode(subs.length > 0, subMode, canPrice);
    const selectedNewTemplate = subTemplates.find((item) => item.template_id === newSubTemplateId) ?? subTemplates[0] ?? null;
    const outcome = buildProviderWizardSubmit({
      template,
      id,
      name,
      secret,
      website,
      apiKeyUrl,
      sortOrder,
      models,
      selectedModels,
      subTemplates,
      subs,
      subscriptionId,
      subscriptionMode: effectiveMode,
      newSubscription: effectiveMode === "new" && selectedNewTemplate
        ? {
            template: selectedNewTemplate,
            term: newSubTerm,
            startDate: newSubStartDate,
            accountRef: newSubAccountRef,
            autoRenew: newSubAutoRenew,
          }
        : null,
      subscriptionIds: allSubIds,
      plans,
      plansLoadFailed: plansFailed,
      providers,
      endpoints,
    });
    if ("notice" in outcome) {
      setError(outcome.notice);
      return;
    }
    const chosenDrafts = pricingDrafts.filter((draft) => selectedDraftKeys.has(draftKey(draft)));
    onSubmit(outcome.ops, outcome.title, chosenDrafts.length ? chosenDrafts : undefined, outcome.postSteps);
  };

  const fieldError = {
    id: error && (error.startsWith("编号") || error.includes("这个编号") || error.includes("接入点编号")) ? error : undefined,
    name: error?.includes("展示名") ? error : undefined,
    secret: error?.includes("密钥") ? error : undefined,
  };

  const effectiveModeForUi = effectiveSubscriptionMode(subs.length > 0, subMode, canPrice);
  const selectedSubForScope = subs.find((item) => item.id === subscriptionId) ?? null;
  const selectedSubTemplateForScope = selectedSubForScope
    ? subTemplates.find((item) => item.plan_id === selectedSubForScope.plan_id) ?? null
    : null;
  const selectedNewTemplateForScope = subTemplates.find((item) => item.template_id === newSubTemplateId) ?? subTemplates[0] ?? null;
  let wizardModelScope: WizardModelScope | null = null;
  if (
    template
    && isKimiWizardContext(template, selectedSubForScope, selectedSubTemplateForScope ?? selectedNewTemplateForScope)
  ) {
    if (effectiveModeForUi === "existing") {
      if (selectedSubForScope) {
        wizardModelScope = resolveWizardModelScope(template, selectedSubForScope.allowed_models ?? [], models);
      }
    } else if (selectedNewTemplateForScope) {
      wizardModelScope = resolveWizardModelScope(template, selectedNewTemplateForScope.models, models);
    }
  }

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={template !== null}>
      <FormSheetContent
        side="right"
        size="wide"
        onEscapeKeyDown={(e) => {
          // 正在改官网时，Esc 只收起编辑态，别把整个抽屉关了
          if (websiteEditing) e.preventDefault();
        }}
      >
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">新建接入方</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            {step === 1 ? "第一步：这家是谁。" : "第二步：把机器登记进来，密钥只写不读。"}
            <span className="ml-2 text-faint">{"（" + step + "/2）"}</span>
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          {step === 1 ? (
            <WizardTemplateStep presets={presets} presetsState={presetsState} template={template} onPick={pick} />
          ) : (
            <>
              <div className="flex items-center gap-2">
                <Button variant="ghost" className="h-7 px-1.5 text-[length:var(--text-table)] text-muted-foreground" onClick={() => setStep(1)}>
                  <ArrowLeft className="mr-1 size-3.5" /> 换个模板
                </Button>
                {template ? (
                  <span className="flex items-center gap-1.5 text-[length:var(--text-table)] text-ink-2">
                    <ProviderLogo logo={template.icon_key} name={template.name} logoColor={template.brand_color} />
                    {template.name}
                  </span>
                ) : null}
              </div>

              <div className="grid grid-cols-2 gap-3">
                <FormField id="nw-id" label="编号" required error={fieldError.id}>
                  <div className="space-y-1.5">
                    <Input id="nw-id" value={id} onChange={(e) => setId(e.target.value)} placeholder="deepseek-2" aria-invalid={fieldError.id ? true : undefined} aria-describedby={fieldError.id ? "nw-id-error" : undefined} className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
                    <button
                      type="button"
                      className="text-left text-[length:var(--text-caption)] text-primary disabled:text-faint"
                      disabled={!slugFromName(name)}
                      title={slugFromName(name) ? "按展示名生成小写编号" : "展示名里没有能当编号的字母或数字（中文名请自己填）"}
                      onClick={() => {
                        const slug = slugFromName(name);
                        if (slug) setId(slug);
                      }}
                    >
                      按名称生成编号
                    </button>
                  </div>
                </FormField>
                <FormField id="nw-name" label="展示名" required error={fieldError.name}>
                  <Input id="nw-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="DeepSeek 官方" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
                </FormField>
              </div>
              <p className="text-[length:var(--text-caption)] text-faint">编号建好后不可改，也是接入点编号的前缀；名称建议写成「谁 · 哪条通道」。</p>

              <FormField id="nw-website" label="官网">
                {websiteEditing ? (
                  <div className="flex items-center gap-1.5">
                    <Input
                      id="nw-website"
                      autoFocus
                      value={website}
                      onChange={(e) => setWebsite(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === "Escape") {
                          e.stopPropagation();
                          setWebsiteEditing(false);
                        }
                      }}
                      placeholder="https://（可选）"
                      className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                    />
                    <Button variant="outline" className="h-9 shrink-0 px-2.5 text-[length:var(--text-table)]" onClick={() => setWebsiteEditing(false)}>
                      完成
                    </Button>
                  </div>
                ) : (
                  <button
                    type="button"
                    aria-label="点击编辑官网地址"
                    title="点击编辑官网地址"
                    onClick={() => setWebsiteEditing(true)}
                    className="block max-w-full truncate text-left font-mono text-[length:var(--text-mono)] text-primary underline decoration-primary/40 decoration-dashed underline-offset-4 transition hover:decoration-primary"
                  >
                    {website || "未填（点击填写）"}
                  </button>
                )}
              </FormField>

              <FormField
                id="nw-secret"
                label="密钥"
                required
                error={fieldError.secret}
                help="保存后只显示掩码与指纹，之后要换随时能在详情页换。新接入方一律按「密钥存库」建，所以密钥必填。"
              >
                <div className="space-y-1.5">
                  <Input
                    id="nw-secret"
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    value={secret}
                    onChange={(e) => setSecret(e.target.value)}
                    placeholder="粘贴接入方给的 API key（必填）"
                    aria-invalid={fieldError.secret ? true : undefined}
                    aria-describedby={fieldError.secret ? "nw-secret-error" : "nw-secret-help"}
                    className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                  />
                {apiKeyUrl ? (
                  <a
                    href={apiKeyUrl}
                    target="_blank"
                    rel="noreferrer"
                    title={apiKeyUrl}
                    className="inline-flex max-w-full items-center gap-1 text-[length:var(--text-caption)] text-primary hover:underline"
                  >
                    <ExternalLink className="size-3 shrink-0" />
                    <span className="truncate">去取密钥</span>
                  </a>
                ) : null}
                </div>
              </FormField>

              <div className="space-y-1.5">
                <Label className="text-[length:var(--text-table)] text-ink-2">支持的协议</Label>
                <p className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                  {template?.protocols.map((protocol) => protocolLabel[protocol] ?? protocol).join(" / ") || "—"}
                </p>
                <p className="text-[length:var(--text-caption)] text-faint">选中的每个模型都会按以上协议各开一条线路，地址用模板里的默认地址。</p>
              </div>

              <WizardModelsSection
                template={template}
                models={models}
                modelsLoading={modelsLoading}
                modelsError={modelsError}
                secret={secret}
                selectedModels={selectedModels}
                onToggleModel={toggleModel}
                onChangeSelectedModels={setSelectedModels}
                onLoadModels={loadModels}
                isModelAvailable={(modelId) => (wizardModelScope ? wizardModelScope.isAvailable(modelId) : true)}
                scopeEmpty={wizardModelScope?.empty ?? false}
              />

              <WizardSubscriptionSection
                template={template}
                subTemplates={subTemplates}
                subs={subs}
                models={models}
                subLoading={subLoading}
                subscriptionId={subscriptionId}
                onSubscriptionChange={setSubscriptionId}
                mode={subMode}
                onModeChange={setSubMode}
                canPrice={canPrice}
                newSubTemplateId={newSubTemplateId}
                onNewSubTemplateChange={setNewSubTemplateId}
                newSubTerm={newSubTerm}
                onNewSubTermChange={setNewSubTerm}
                newSubStartDate={newSubStartDate}
                onNewSubStartDateChange={setNewSubStartDate}
                newSubAccountRef={newSubAccountRef}
                onNewSubAccountRefChange={setNewSubAccountRef}
                newSubAutoRenew={newSubAutoRenew}
                onNewSubAutoRenewChange={setNewSubAutoRenew}
                onCloseSheet={() => onOpenChange(false)}
              />

              <WizardPricingDraftsSection
                pricingDrafts={pricingDrafts}
                draftsLoading={draftsLoading}
                selectedDraftKeys={selectedDraftKeys}
                onToggleDraft={toggleDraft}
              />

              <FormField id="nw-sort" label="排序" help="高级项：留空按名称排。">
                <Input
                  id="nw-sort"
                  value={sortOrder}
                  onChange={(e) => setSortOrder(e.target.value)}
                  inputMode="numeric"
                  placeholder="可选，留空按名称排"
                  className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                />
              </FormField>

              {error && !fieldError.id && !fieldError.name && !fieldError.secret ? (
                <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{error}</p>
              ) : null}
            </>
          )}
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          {step === 1 ? (
            <span className="text-[length:var(--text-table)] text-faint">点一个模板就进下一步</span>
          ) : (
            <Button className="h-8.5 bg-primary" onClick={submit}>
              预览变更
            </Button>
          )}
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
