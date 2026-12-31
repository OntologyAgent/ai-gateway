import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Loader2, Plus, RefreshCw, Unplug } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { DatePicker } from "@/components/ui/date-picker";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";

const BIND_INITIAL = { scopeKind: "provider_id", scopeValue: "" };
import { FormField } from "@/components/app/FormField";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { TableState } from "@/components/app/TableState";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { reauthSubscriptionLifecycle } from "@/lib/auth";
import { useCan } from "@/lib/permissions";
import {
  canReadProviderBalance,
  fetchProviderBalanceLatestWithAutoRefresh,
  formatPercent,
  subscriptionQuotaSummary,
  type ProviderBalanceLatestEntry,
} from "@/lib/providerBalance";
import { utcStamp } from "@/lib/time";
import { fetchProviders, type Provider } from "@/lib/changes";
import { fetchEndpoints, type Endpoint } from "@/lib/endpoints";
import { fetchLatestBillingPlans, formatPlanMoney, planPoolsSummary, type PlanRow } from "@/lib/billingPlans";
import {
  HOLDING_STATE_TEXT,
  SCOPE_KIND_TEXT,
  TERM_UNIT_LABEL,
  buildBindingOp,
  buildSubscriptionAccessOps,
  buildSubscriptionOps,
  buildUnbindOp,
  fetchSubscriptionTemplates,
  fetchSubscriptions,
  formatMicros,
  nextProviderId,
  runSubscriptionLifecycle,
  nextSubscriptionId,
  templateTermOption,
  verifySubscriptionKey,
  type SubscriptionKeyCheck,
  type SubscriptionRow,
  type SubscriptionTemplate,
} from "@/lib/subscriptions";

type Pending = { title: string; ops: Record<string, unknown>[]; after?: "create" | "bind" | "unbind" };

function today(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0") + "-" + String(now.getDate()).padStart(2, "0");
}

function stateTone(state: string): string {
  if (state === "active") return "bg-primary/10 text-primary";
  if (state === "scheduled") return "bg-warn/10 text-warn";
  if (state === "invalid") return "bg-destructive/10 text-destructive";
  return "bg-foreground/6 text-faint";
}

const TERM_ORDER = ["month", "quarter", "year"];

type SubscriptionQuotaState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "ok"; entries: ProviderBalanceLatestEntry[] }
  | { kind: "error"; detail: string };

/** 订阅行「上游套餐额度」列：读取 latest 摘要（打开页面自动刷新过期快照）；无权限时整列不渲染。 */
function SubscriptionQuotaCell({ providerIds, state }: { providerIds: string[]; state: SubscriptionQuotaState }) {
  if (state.kind === "idle" || state.kind === "loading") {
    return (
      <span data-testid="subscription-quota-loading" className="text-[length:var(--text-table)] text-faint">
        读取中…
      </span>
    );
  }
  if (state.kind === "error") {
    return (
      <span data-testid="subscription-quota-error" title={state.detail} className="text-[length:var(--text-table)] text-warn">
        余额摘要读取失败
      </span>
    );
  }
  const summary = subscriptionQuotaSummary(providerIds, state.entries);
  if (summary.empty) {
    return (
      <span data-testid="subscription-quota-empty" className="text-[length:var(--text-table)] text-faint">
        未绑定接入方
      </span>
    );
  }
  return (
    <div data-testid="subscription-quota-cell" className="min-w-0 space-y-1.5">
      {summary.items.map((item) => (
        <div key={item.providerId} data-testid="subscription-quota-item" data-provider-id={item.providerId} className="min-w-0">
          <Link
            to={item.href}
            data-testid="subscription-quota-provider-link"
            className="font-mono text-[length:var(--text-table)] text-primary hover:underline"
          >
            {item.providerId}
          </Link>
          {item.kind === "ok" && item.pools.length > 0 ? (
            <ul className="mt-0.5 space-y-0.5">
              {item.pools.map((pool, index) => (
                <li
                  key={(pool.poolId || pool.window) + ":" + index}
                  data-testid="subscription-quota-pool"
                  className="break-words text-[length:var(--text-caption)] text-ink-2"
                >
                  {pool.window} · 已用 {formatPercent(pool.usedPercent)} · 剩余 {formatPercent(pool.remainingPercent)}
                  {pool.resetText ? " · " + pool.resetText : " · 重置时间未知"}
                </li>
              ))}
            </ul>
          ) : (
            <span
              data-testid="subscription-quota-state"
              className="mt-0.5 block break-words text-[length:var(--text-caption)] text-muted-foreground"
            >
              {item.text}
            </span>
          )}
        </div>
      ))}
      {summary.more > 0 ? (
        <span data-testid="subscription-quota-more" className="block text-[length:var(--text-caption)] text-faint">
          {summary.moreText}
        </span>
      ) : null}
    </div>
  );
}

export function Subscriptions() {
  const can = useCan();
  const canPrice = can("price.write");
  const canBind = can("config.write");
  const canReload = can("reload.run");
  const canLifecycle = canPrice && canBind && canReload;
  const canAccess = canBind;
  const canReadBalance = canReadProviderBalance(can);
  const [templates, setTemplates] = useState<SubscriptionTemplate[]>([]);
  const [subscriptions, setSubscriptions] = useState<SubscriptionRow[]>([]);
  const [providers, setProviders] = useState<Provider[]>([]);
  const [endpoints, setEndpoints] = useState<Endpoint[]>([]);
  const [plans, setPlans] = useState<PlanRow[]>([]);
  const [plansFailed, setPlansFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [quotaState, setQuotaState] = useState<SubscriptionQuotaState>({ kind: "idle" });
  const [createOpen, setCreateOpen] = useState(false);
  const [providerPreset, setProviderPreset] = useState("");
  const [term, setTerm] = useState("month");
  const [templateId, setTemplateId] = useState("");
  const [startDate, setStartDate] = useState(today());
  const [accountRef, setAccountRef] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);
  const [createFieldErrors, setCreateFieldErrors] = useState<{ template?: string; start?: string; apiKey?: string }>({});
  const [createBaseline, setCreateBaseline] = useState({
    providerPreset: "",
    term: "month",
    templateId: "",
    startDate: "",
    accountRef: "",
    apiKey: "",
    addAccess: false,
  });
  const [bindTarget, setBindTarget] = useState<SubscriptionRow | null>(null);
  const [scopeKind, setScopeKind] = useState("provider_id");
  const [scopeValue, setScopeValue] = useState("");
  const [queue, setQueue] = useState<Pending[]>([]);
  const pending = queue[0] ?? null;
  const [apiKey, setApiKey] = useState("");
  const [keyCheck, setKeyCheck] = useState<SubscriptionKeyCheck | null>(null);
  const [keyChecking, setKeyChecking] = useState(false);
  const [keyError, setKeyError] = useState<string | null>(null);
  const [addAccess, setAddAccess] = useState(false);
  const [accessModels, setAccessModels] = useState<Set<string>>(new Set());
  const [lifecycleRunning, setLifecycleRunning] = useState(false);
  const [lifecycleMessage, setLifecycleMessage] = useState<string | null>(null);
  const [lifecycleReauthOpen, setLifecycleReauthOpen] = useState(false);
  const [lifecyclePassword, setLifecyclePassword] = useState("");
  const [lifecycleReauthError, setLifecycleReauthError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchSubscriptionTemplates()
      .then((tpl) =>
        Promise.all([
          fetchSubscriptions(),
          fetchProviders(),
          fetchEndpoints(),
          fetchLatestBillingPlans(tpl.templates.map((item) => item.plan_id)),
        ]).then(([subs, provs, ep, planPayload]) => ({ tpl, subs, provs, ep, planPayload })),
      )
      .then(({ tpl, subs, provs, ep, planPayload }) => {
        setTemplates(tpl.templates);
        setSubscriptions(subs.subscriptions);
        setProviders(provs);
        setEndpoints(ep.endpoints);
        setPlans(planPayload.plans);
        setPlansFailed(planPayload.failedIds.length > 0);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  // 打开页面读取 latest 摘要并对过期快照自动批量刷新；无 provider_balance.read 时不请求。
  useEffect(() => {
    if (!canReadBalance) {
      setQuotaState({ kind: "idle" });
      return;
    }
    let alive = true;
    setQuotaState({ kind: "loading" });
    fetchProviderBalanceLatestWithAutoRefresh(undefined, {
      onUpdate: (data) => {
        if (alive) setQuotaState({ kind: "ok", entries: data.providers });
      },
    }).then((res) => {
      if (!alive) return;
      if (res.kind === "error") setQuotaState({ kind: "error", detail: res.detail });
      else setQuotaState({ kind: "ok", entries: res.data.providers });
    });
    return () => {
      alive = false;
    };
  }, [canReadBalance]);

  const providerGroups = useMemo(() => {
    const map = new Map<string, string>();
    for (const item of templates) {
      if (!map.has(item.preset_id)) map.set(item.preset_id, item.provider_name || item.preset_id);
    }
    return [...map.entries()].map(([presetId, name]) => ({ presetId, name }));
  }, [templates]);

  useEffect(() => {
    if (providerGroups.length === 0) return;
    if (!providerGroups.some((item) => item.presetId === providerPreset)) {
      setProviderPreset(providerGroups[0].presetId);
    }
  }, [providerGroups, providerPreset]);

  const providerTemplates = useMemo(
    () => templates.filter((item) => item.preset_id === providerPreset),
    [templates, providerPreset],
  );

  const availableTerms = useMemo(() => {
    const set = new Set<string>();
    for (const item of providerTemplates) {
      for (const option of item.terms) set.add(option.term);
    }
    return TERM_ORDER.filter((item) => set.has(item)).map((termKey) => {
      const sample = providerTemplates.flatMap((item) => item.terms).find((option) => option.term === termKey);
      return { term: termKey, label: sample?.label ?? termKey, discount_label: sample?.discount_label };
    });
  }, [providerTemplates]);

  useEffect(() => {
    if (availableTerms.length === 0) return;
    if (!availableTerms.some((item) => item.term === term)) setTerm(availableTerms[0].term);
  }, [availableTerms, term]);

  useEffect(() => {
    if (providerTemplates.length === 0) return;
    if (!providerTemplates.some((item) => item.template_id === templateId)) {
      setTemplateId(providerTemplates[0].template_id);
    }
  }, [providerTemplates, templateId]);

  const selectedTemplate = useMemo(
    () => providerTemplates.find((item) => item.template_id === templateId) ?? providerTemplates[0] ?? null,
    [providerTemplates, templateId],
  );

  const openCreate = () => {
    const start = today();
    setStartDate(start);
    setAccountRef("");
    setCreateError(null);
    setCreateFieldErrors({});
    setApiKey("");
    setKeyCheck(null);
    setKeyChecking(false);
    setKeyError(null);
    setAddAccess(false);
    setAccessModels(new Set());
    setCreateBaseline({ providerPreset, term, templateId, startDate: start, accountRef: "", apiKey: "", addAccess: false });
    setCreateOpen(true);
  };

  const createDirty = isFormDirty(createOpen, createBaseline, {
    providerPreset,
    term,
    templateId,
    startDate,
    accountRef,
    apiKey,
    addAccess,
  });
  const bindDirty = isFormDirty(bindTarget !== null, BIND_INITIAL, { scopeKind, scopeValue });

  const checkLifecycle = async (password: string) => {
    setLifecycleRunning(true);
    setLifecycleMessage(null);
    setLifecycleReauthError(null);
    try {
      const auth = await reauthSubscriptionLifecycle(password);
      if (!auth.ok) {
        setLifecycleReauthError(auth.error);
        return;
      }
      setLifecycleReauthOpen(false);
      setLifecyclePassword("");
      const report = await runSubscriptionLifecycle(auth.token);
      if (report.status === "busy") {
        setLifecycleMessage("已有一轮订阅检查正在执行，请稍后再试。");
      } else if (!report.ok) {
        setLifecycleMessage("订阅检查失败：" + (report.detail || report.status || "未知错误"));
      } else {
        setLifecycleMessage(
          "检查完成：检查 " + (report.checked ?? 0) + " 个订阅，续期 " + (report.renewed ?? 0)
          + " 个，失效 " + (report.invalidated ?? 0) + " 个，跳过 " + (report.skipped ?? 0)
          + " 个，失败 " + (report.failed ?? 0) + " 个。",
        );
        load();
      }
    } catch (e) {
      setLifecycleMessage("订阅检查失败：" + (e instanceof Error ? e.message : "未知错误"));
    } finally {
      setLifecycleRunning(false);
    }
  };

  const invalidateKeyCheck = () => {
    setKeyCheck(null);
    setKeyError(null);
    setAddAccess(false);
    setAccessModels(new Set());
  };

  const toggleAccessModel = (model: string) => {
    setAccessModels((prev) => {
      const next = new Set(prev);
      if (next.has(model)) next.delete(model);
      else next.add(model);
      return next;
    });
  };

  const checkSubscriptionKey = async () => {
    if (!selectedTemplate) return;
    const value = apiKey.trim();
    if (!value) {
      setKeyError("先填 API-Key");
      setKeyCheck(null);
      return;
    }
    setKeyChecking(true);
    setKeyError(null);
    setKeyCheck(null);
    setAddAccess(false);
    try {
      const result = await verifySubscriptionKey(selectedTemplate.template_id, value);
      setKeyCheck(result);
      const candidates = result.matched_models.length > 0 ? result.matched_models : selectedTemplate.models;
      setAccessModels(new Set(candidates));
      setAddAccess(canAccess);
    } catch (e) {
      setKeyError(e instanceof Error ? e.message : "验证失败");
    } finally {
      setKeyChecking(false);
    }
  };

  const submitCreate = () => {
    const next: { template?: string; start?: string; apiKey?: string } = {};
    if (!selectedTemplate) next.template = "先选择档位";
    if (!/^\d{4}-\d{2}-\d{2}$/.test(startDate)) next.start = "订阅日期格式应为 YYYY-MM-DD";
    const keyText = apiKey.trim();
    if (keyText && (!keyCheck || keyCheck.template_id !== selectedTemplate?.template_id)) {
      next.apiKey = "API-Key 还没通过验证：先点「验证 Key」，或清空 API-Key 只创建订阅";
    }
    setCreateFieldErrors(next);
    if (Object.keys(next).length > 0 || !selectedTemplate) return;
    if (plansFailed) {
      setCreateError("读取套餐版本失败，请刷新页面后重试");
      return;
    }
    setCreateError(null);
    const termOption = templateTermOption(selectedTemplate, term);
    const subscriptionId = nextSubscriptionId(
      selectedTemplate,
      term,
      startDate,
      subscriptions.map((item) => item.id),
    );
    const subscriptionStep: Pending = {
      title: "新建订阅 " + selectedTemplate.name + " · " + termOption.label,
      ops: buildSubscriptionOps(selectedTemplate, {
        subscriptionId,
        accountRef,
        date: startDate,
        term,
        plans,
      }),
      after: "create",
    };
    const steps: Pending[] = [subscriptionStep];
    if (keyCheck && addAccess) {
      if (!canAccess) {
        setCreateError("当前账号没有接入配置写权限（config.write），不能同时添加接入");
        return;
      }
      const candidates = keyCheck.matched_models.length > 0 ? keyCheck.matched_models : selectedTemplate.models;
      const models = candidates.filter((model) => accessModels.has(model));
      if (models.length === 0) {
        setCreateError("同时添加接入至少要勾选 1 个模型");
        return;
      }
      const providerId = nextProviderId(selectedTemplate.preset_id, providers.map((item) => item.id));
      const providerName = selectedTemplate.provider_name + (selectedTemplate.tier ? " " + selectedTemplate.tier : "");
      try {
        const plan = buildSubscriptionAccessOps(selectedTemplate, keyCheck.access, {
          apiKey: keyText,
          providerId,
          providerName,
          subscriptionId,
          models,
          takenEndpointIds: endpoints.map((item) => item.id),
        });
        const accessSteps: Pending[] = [
          { title: "新建接入方 " + providerName, ops: [plan.providerOp] },
          { title: "录入 " + providerName + " 的密钥与 " + plan.endpointCount + " 条线路", ops: plan.credentialOps },
        ];
        const bindingStep: Pending = { title: "绑定接入到订阅 " + subscriptionId, ops: [plan.bindingOp] };
        // 订阅套餐要求服务商已登记：模板厂商还没有接入方时先建接入，已有则先建订阅
        const providerExists = providers.some((item) => item.id === selectedTemplate.preset_id);
        steps.splice(0, steps.length, ...(providerExists ? [subscriptionStep, ...accessSteps, bindingStep] : [...accessSteps, subscriptionStep, bindingStep]));
      } catch (e) {
        setCreateError(e instanceof Error ? e.message : "接入配置生成失败");
        return;
      }
    }
    setCreateOpen(false);
    setApiKey("");
    invalidateKeyCheck();
    setQueue(steps);
  };

  const submitBind = () => {
    if (!bindTarget) return;
    const value = scopeValue.trim();
    if (!value) return;
    setBindTarget(null);
    setQueue([{ title: "绑定接入到订阅 " + bindTarget.id, ops: [buildBindingOp(bindTarget.id, scopeKind, value)], after: "bind" }]);
  };

  const removeBinding = (sub: SubscriptionRow, binding: { scope_kind: string; scope_value: string }) => {
    setQueue([
      {
        title: "解除绑定 " + SCOPE_KIND_TEXT[binding.scope_kind] + " " + binding.scope_value,
        ops: [buildUnbindOp(sub.id, binding.scope_kind, binding.scope_value)],
        after: "unbind",
      },
    ]);
  };

  const scopeOptions = useMemo(() => {
    if (scopeKind === "provider_id") return providers.map((p) => ({ value: p.id, label: p.name + "（" + p.id + "）" }));
    if (scopeKind === "endpoint_id") return endpoints.map((ep) => ({ value: ep.id, label: ep.model_name + " · " + ep.id }));
    return [];
  }, [scopeKind, providers, endpoints]);

  const activeCount = subscriptions.filter((item) => item.effective_state === "active").length;
  const boundCount = subscriptions.filter((item) => item.bindings.length > 0).length;

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">订阅管理</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            独立管理订阅实例：支持智谱 Coding Plan、Kimi Code、MiniMax M Plan 等订阅方案，档位与周期（连续包月 / 包季 / 包年）金额由订阅方案模板固定、不可修改。新建订阅只需选择厂商、周期、档位并填写订阅日期；接入方 / 接入点 / 上游 key 绑定到同一订阅后共享一个固定费成本池，多把 API key 与虚拟密钥共同分摊。
          </p>
        </div>
        {canPrice ? (
          <div className="ml-auto flex gap-2">
            {canLifecycle ? (
              <Button variant="outline" className="h-8.5" onClick={() => setLifecycleReauthOpen(true)} disabled={lifecycleRunning}>
                {lifecycleRunning ? <Loader2 animated={false} className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />}
                检查续费与失效
              </Button>
            ) : null}
            <Button className="h-8.5 bg-primary" onClick={openCreate} disabled={loading || templates.length === 0}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新建订阅
            </Button>
          </div>
        ) : null}
      </div>
      {lifecycleMessage ? (
        <p data-testid="subscription-lifecycle-message" className="mb-3 rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
          {lifecycleMessage}
        </p>
      ) : null}

      <div className="mb-4 grid grid-cols-3 gap-3">
        <div className="glass rounded-card px-4 py-3">
          <div className="text-[length:var(--text-table)] text-faint">订阅实例</div>
          <div className="mt-1 text-[20px] font-semibold">{loading ? "—" : subscriptions.length}</div>
        </div>
        <div className="glass rounded-card px-4 py-3">
          <div className="text-[length:var(--text-table)] text-faint">生效中</div>
          <div className="mt-1 text-[20px] font-semibold">{loading ? "—" : activeCount}</div>
        </div>
        <div className="glass rounded-card px-4 py-3">
          <div className="text-[length:var(--text-table)] text-faint">已绑定接入</div>
          <div className="mt-1 text-[20px] font-semibold">{loading ? "—" : boundCount}</div>
        </div>
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">订阅实例</span>
          <span className="text-[length:var(--text-table)] text-faint">一个订阅 = 一个订阅账户/成本池；可绑定多个接入方、接入点与上游 key</span>
        </div>
        {loading && subscriptions.length === 0 ? (
          <TableState kind="loading" title="读取订阅…" />
        ) : error ? (
          <TableState kind="error" title="读取失败" description={error} />
        ) : subscriptions.length === 0 ? (
          <TableState
            kind="empty"
            title="还没有订阅实例。点右上角「新建订阅」，选择厂商（智谱 / Kimi / MiniMax）、周期与档位并填写订阅日期即可。"
          />
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>订阅</TableHead>
                <TableHead>接入方 / 档位</TableHead>
                <TableHead>固定金额</TableHead>
                <TableHead>订阅日期</TableHead>
                <TableHead>状态</TableHead>
                <TableHead>已绑定接入</TableHead>
                {canReadBalance ? <TableHead>上游套餐额度</TableHead> : null}
                <TableHead className="text-right">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {subscriptions.map((sub) => (
                <TableRow key={sub.id}>
                  <TableCell className="align-top">
                    <div className="font-mono text-[length:var(--text-mono)]">{sub.id}</div>
                    <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{sub.provider_name || sub.provider_id}</div>
                    {sub.provider_account_ref ? <div className="text-[length:var(--text-caption)] text-faint">账号 {sub.provider_account_ref}</div> : null}
                  </TableCell>
                  <TableCell className="align-top">
                    <div className="text-[length:var(--text-section-title)] font-medium">{sub.plan_name || sub.plan_id}</div>
                    <div className="text-[length:var(--text-caption)] text-faint">{sub.product_line || "—"} / {sub.plan_tier || "—"} · v{sub.plan_version}</div>
                    <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">模型：{sub.allowed_models.length ? sub.allowed_models.join("、") : "不限"}</div>
                  </TableCell>
                  <TableCell className="align-top text-[length:var(--text-table)]">
                    <div>{formatMicros(sub.paid_amount_micros, sub.currency)}</div>
                    <div className="text-[length:var(--text-caption)] text-faint">{planPoolsSummary({ quotas_json: sub.quotas_json })}</div>
                    {sub.note ? <div className="text-[length:var(--text-caption)] text-faint">{sub.note}</div> : null}
                  </TableCell>
                  <TableCell className="align-top text-[length:var(--text-table)]">
                    <div>{utcStamp(sub.starts_at)}</div>
                    <div className="text-[length:var(--text-caption)] text-faint">至 {sub.ends_at ? utcStamp(sub.ends_at) : "持续订阅"}</div>
                  </TableCell>
                  <TableCell className="align-top">
                    <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + stateTone(sub.effective_state)}>
                      {HOLDING_STATE_TEXT[sub.effective_state] ?? sub.effective_state}
                    </span>
                  </TableCell>
                  <TableCell className="align-top">
                    {sub.bindings.length === 0 ? (
                      <span className="text-[length:var(--text-table)] text-warn">未绑定接入（请求将记未评级）</span>
                    ) : (
                      <div className="flex flex-wrap gap-1">
                        {sub.bindings.map((b) => (
                          <span key={b.scope_kind + ":" + b.scope_value} className="inline-flex items-center gap-1 rounded-mark border border-border/70 bg-white px-1.5 py-px font-mono text-[length:var(--text-caption)]">
                            {SCOPE_KIND_TEXT[b.scope_kind] ?? b.scope_kind}:{b.scope_value}
                            {canBind ? (
                              <button type="button" className="text-faint hover:text-destructive" aria-label="解除绑定" onClick={() => removeBinding(sub, b)}>
                                ×
                              </button>
                            ) : null}
                          </span>
                        ))}
                      </div>
                    )}
                  </TableCell>
                  {canReadBalance ? (
                    <TableCell className="align-top">
                      <SubscriptionQuotaCell
                        providerIds={sub.bindings
                          .filter((binding) => binding.scope_kind === "provider_id")
                          .map((binding) => binding.scope_value)}
                        state={quotaState}
                      />
                    </TableCell>
                  ) : null}
                  <TableCell className="align-top text-right">
                    {canBind ? (
                      <Button
                        variant="outline"
                        size="sm"
                        className="h-7 text-[length:var(--text-table)]"
                        onClick={() => {
                          setBindTarget(sub);
                          setScopeKind("provider_id");
                          setScopeValue("");
                        }}
                      >
                        <Unplug className="mr-1 size-3" /> 绑定接入
                      </Button>
                    ) : (
                      <span className="text-[length:var(--text-caption)] text-faint">需配置写权限</span>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <FormSheet open={createOpen} onOpenChange={setCreateOpen} dirty={createDirty}>
        <FormSheetContent side="right" size="wide">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">新建订阅</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              按厂商选择订阅方案：连续包月 / 包季 / 包年由模板固定档位与金额（只读）。只需选周期、选档位、填订阅日期；可选粘贴 API-Key 验证，可用后勾选同时添加接入。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <Tabs
              value={providerPreset}
              onValueChange={(value) => {
                setProviderPreset(value);
                invalidateKeyCheck();
              }}
              className="contents"
            >
              <TabsList aria-label="订阅厂商" className="max-w-full flex-wrap justify-start">
                {providerGroups.map((group) => (
                  <TabsTrigger key={group.presetId} value={group.presetId}>
                    {group.name}
                  </TabsTrigger>
                ))}
              </TabsList>
            </Tabs>

            <Tabs value={term} onValueChange={setTerm} className="contents">
              <TabsList aria-label="订阅周期" className="max-w-full flex-wrap justify-start">
                {availableTerms.map((option) => (
                  <TabsTrigger key={option.term} value={option.term}>
                    {option.label}
                    {option.discount_label ? <span className="text-[length:var(--text-caption)] text-primary">{option.discount_label}</span> : null}
                  </TabsTrigger>
                ))}
              </TabsList>
            </Tabs>

            <div className={"grid gap-2 " + (providerTemplates.length >= 4 ? "grid-cols-2" : "grid-cols-3")}>
              {providerTemplates.map((tpl) => {
                const active = tpl.template_id === selectedTemplate?.template_id;
                const termOption = tpl.terms.find((item) => item.term === term) ?? tpl.terms.find((item) => item.term === "month") ?? tpl.terms[0];
                const cycleLabel = TERM_UNIT_LABEL[termOption.term] ?? termOption.term;
                return (
                  <button
                    key={tpl.template_id}
                    type="button"
                    onClick={() => {
                      setTemplateId(tpl.template_id);
                      setCreateError(null);
                      setCreateFieldErrors({});
                      invalidateKeyCheck();
                    }}
                    className={
                      "rounded-ctl border px-3 py-2.5 text-left transition " +
                      (active ? "border-primary/50 bg-primary/8 shadow-sm" : "border-border bg-white/70 hover:bg-white")
                    }
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <b className="text-[length:var(--text-sheet-title)]">{tpl.tier}</b>
                        <div className="text-[length:var(--text-caption)] text-faint">{tpl.name}</div>
                      </div>
                      {termOption.discount_label ? (
                        <span className="rounded-mark border border-primary/30 bg-primary/8 px-1.5 py-px text-[length:var(--text-caption)] text-primary">{termOption.discount_label}</span>
                      ) : null}
                    </div>
                    <div className="mt-2 flex items-baseline gap-1.5">
                      <span className="font-mono text-[17px] font-semibold">{formatPlanMoney(termOption.price_micros, tpl.currency)}</span>
                      <span className="text-[length:var(--text-table)] text-faint">/{cycleLabel}</span>
                      {termOption.original_price_micros ? (
                        <span className="text-[length:var(--text-caption)] text-faint line-through">{formatPlanMoney(termOption.original_price_micros, tpl.currency)}</span>
                      ) : null}
                    </div>
                    <div className="mt-1.5 text-[length:var(--text-caption)] leading-relaxed text-faint">
                      {planPoolsSummary({ quotas_json: tpl.quotas_json })}
                    </div>
                    <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">模型：{tpl.models.join("、")}</div>
                    <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{tpl.source.label}（{tpl.source.captured_at}）</div>
                  </button>
                );
              })}
            </div>
            <p className="text-[length:var(--text-caption)] text-faint">
              档位与金额由模板固定，表单不提供改价；所选周期决定服务期与持有金额，年付/季付按服务期直线摊销到各月。实际对账单有差异时在订阅分摊页按账期更正。
            </p>

            <div className="grid grid-cols-2 gap-2">
              <FormField id="sub-start" label="订阅日期" required error={createFieldErrors.start}>
                <DatePicker id="sub-start" value={startDate} onChange={setStartDate} />
              </FormField>
              <FormField id="sub-account" label="订阅账号（可选）">
                <Input
                  id="sub-account"
                  value={accountRef}
                  onChange={(e) => setAccountRef(e.target.value)}
                  placeholder="如 team-acct / 手机号备注"
                  className="h-9 rounded-ctl text-[length:var(--text-control)]"
                />
              </FormField>
            </div>
            <FormField
              id="sub-api-key"
              label="API-Key（可选）"
              error={createFieldErrors.apiKey ?? keyError}
              help="验证可用后可选择同时添加接入。API-Key 只用于这一次验证与（可选）写入接入方密钥；验证请求不落库、不进日志，界面永不回显明文，保存后只显示掩码与指纹。"
            >
              <div className="space-y-2 rounded-ctl border border-border bg-white/60 px-3 py-2.5">
                <div className="flex gap-2">
                  <Input
                    id="sub-api-key"
                    type="password"
                    autoComplete="off"
                    spellCheck={false}
                    value={apiKey}
                    onChange={(e) => {
                      setApiKey(e.target.value);
                      setKeyCheck(null);
                      setKeyError(null);
                      setAddAccess(false);
                      setAccessModels(new Set());
                    }}
                    placeholder="粘贴已购订阅的 API Key（不填则只建订阅）"
                    aria-invalid={createFieldErrors.apiKey || keyError ? true : undefined}
                    aria-describedby={createFieldErrors.apiKey || keyError ? "sub-api-key-error" : "sub-api-key-help"}
                    className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                  />
                  <Button
                    type="button"
                    variant="outline"
                    className="h-9 shrink-0"
                    onClick={() => void checkSubscriptionKey()}
                    disabled={keyChecking || !apiKey.trim() || !selectedTemplate}
                  >
                    {keyChecking ? <Loader2 animated={false} className="mr-1 size-3.5 animate-spin" /> : null}
                    {keyChecking ? "验证中…" : "验证 Key"}
                  </Button>
                </div>
                {keyCheck ? (
                  <div className="space-y-1.5" data-testid="sub-key-ok">
                    <p className="text-[length:var(--text-table)] text-ok">
                      Key 可用：上游返回 {keyCheck.model_count} 个模型
                      {keyCheck.matched_models.length > 0
                        ? "，命中模板模型：" + keyCheck.matched_models.join("、")
                        : "（未命中模板模型，将按模板模型创建接入）"}
                    </p>
                    {canAccess ? (
                      <>
                        <label className="flex items-start gap-2 text-[length:var(--text-table)] leading-relaxed text-ink-2">
                          <input
                            type="checkbox"
                            checked={addAccess}
                            onChange={(e) => setAddAccess(e.target.checked)}
                            className="mt-0.5 size-3.5 shrink-0 accent-primary"
                          />
                          <span>
                            同时添加接入：新建接入方 <b>{selectedTemplate?.provider_name}</b>，写入密钥并按所选模型与协议开通线路，最后绑定到本订阅（接下来按预览确认框依次确认订阅、接入方、密钥与线路、绑定）
                          </span>
                        </label>
                        {addAccess ? (
                          <div data-testid="sub-access-models" className="rounded-ctl border border-border bg-white/70 px-2.5 py-2">
                            <div className="mb-1.5 flex items-center justify-between gap-2">
                              <span className="text-[length:var(--text-table)] text-ink-2">要开通的模型</span>
                              <div className="flex gap-2 text-[length:var(--text-table)]">
                                <button
                                  type="button"
                                  className="text-primary"
                                  onClick={() =>
                                    setAccessModels(new Set((keyCheck.matched_models.length > 0 ? keyCheck.matched_models : selectedTemplate?.models ?? [])))
                                  }
                                >
                                  全选
                                </button>
                                <button type="button" className="text-primary" onClick={() => setAccessModels(new Set())}>
                                  全不选
                                </button>
                              </div>
                            </div>
                            <div className="max-h-40 space-y-1 overflow-y-auto">
                              {(keyCheck.matched_models.length > 0 ? keyCheck.matched_models : selectedTemplate?.models ?? []).map((model) => (
                                <label key={model} className="flex items-center gap-2 font-mono text-[length:var(--text-mono)] text-ink-2">
                                  <input
                                    type="checkbox"
                                    aria-label={model}
                                    checked={accessModels.has(model)}
                                    onChange={() => toggleAccessModel(model)}
                                    className="size-3.5 accent-primary"
                                  />
                                  {model}
                                </label>
                              ))}
                            </div>
                            <p className="mt-1 text-[length:var(--text-caption)] text-faint">
                              优先列出上游模型列表里命中当前订阅档位模板的模型；未命中时按模板模型兜底列出。至少勾选 1 个。
                            </p>
                          </div>
                        ) : null}
                      </>
                    ) : (
                      <p className="text-[length:var(--text-table)] text-faint">当前账号没有接入配置写权限（config.write），只能验证 Key，不能添加接入。</p>
                    )}
                  </div>
                ) : null}
              </div>
            </FormField>
            {selectedTemplate ? (
              <div className="rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
                将创建：<b>{selectedTemplate.provider_name}</b> · {selectedTemplate.name} · {templateTermOption(selectedTemplate, term).label} ·{" "}
                {formatPlanMoney(templateTermOption(selectedTemplate, term).price_micros, selectedTemplate.currency)}/{TERM_UNIT_LABEL[term] ?? term}
              </div>
            ) : null}
            {selectedTemplate?.unmodeled_terms?.length ? (
              <div className="rounded-ctl border border-warn/25 bg-warn/6 px-3 py-2 text-[length:var(--text-caption)] leading-relaxed text-warn">
                {selectedTemplate.unmodeled_terms.map((item) => <div key={item}>· {item}</div>)}
              </div>
            ) : null}
            {createFieldErrors.template ? (
              <p role="alert" className="text-[length:var(--text-caption)] text-destructive">
                {createFieldErrors.template}
              </p>
            ) : null}
            {createError ? <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{createError}</p> : null}
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <FormSheetCancel />
            <Button className="h-8.5 bg-primary" onClick={submitCreate} disabled={!selectedTemplate || keyChecking}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <FormSheet open={bindTarget !== null} onOpenChange={(open) => { if (!open) setBindTarget(null); }} dirty={bindDirty}>
        <FormSheetContent side="right" size="single">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">绑定接入到订阅</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              选择接入方、接入点、虚拟密钥、组织或主体；同一接入只能绑定一个订阅。多把上游 API key / 接入点绑定到同一订阅后共享成本池。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <div className="text-[length:var(--text-mono)] text-faint">目标订阅：<span className="font-mono">{bindTarget?.id}</span> · {bindTarget?.plan_name}</div>
            <FormField id="bind-kind" label="绑定对象类型">
              <select
                id="bind-kind"
                value={scopeKind}
                onChange={(e) => { setScopeKind(e.target.value); setScopeValue(""); }}
                className="h-9 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
              >
                {Object.entries(SCOPE_KIND_TEXT).map(([value, label]) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
            </FormField>
            <FormField id="bind-value" label="绑定对象" required>
              {scopeOptions.length > 0 ? (
                <select
                  id="bind-value"
                  value={scopeValue}
                  onChange={(e) => setScopeValue(e.target.value)}
                  className="h-9 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
                >
                  <option value="">请选择…</option>
                  {scopeOptions.map((opt) => <option key={opt.value} value={opt.value}>{opt.label}</option>)}
                </select>
              ) : (
                <Input
                  id="bind-value"
                  value={scopeValue}
                  onChange={(e) => setScopeValue(e.target.value)}
                  placeholder="填编号，如 vk_xxx / org-id"
                  className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                />
              )}
            </FormField>
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <FormSheetCancel />
            <Button className="h-8.5 bg-primary" onClick={submitBind} disabled={!scopeValue.trim()}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setQueue([]); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={() => {
          // 多步接入：上一段落库后继续打开下一段确认框；最后一段落库后保留结果直到用户关闭
          if (queue.length > 1) {
            setQueue((prev) => prev.slice(1));
            return;
          }
          if (pending?.after === "create") setCreateOpen(false);
          load();
        }}
      />
      <Dialog
        open={lifecycleReauthOpen}
        onOpenChange={(open) => {
          if (!open && !lifecycleRunning) {
            setLifecycleReauthOpen(false);
            setLifecyclePassword("");
            setLifecycleReauthError(null);
          }
        }}
      >
        <DialogContent className="glass max-w-[440px] rounded-card border-border sm:max-w-[440px]">
          <form
            onSubmit={(event) => {
              event.preventDefault();
              if (!lifecyclePassword || lifecycleRunning) return;
              void checkLifecycle(lifecyclePassword);
            }}
            className="space-y-4"
          >
            <DialogHeader>
              <DialogTitle className="text-[length:var(--text-dialog-title)]">二次验证</DialogTitle>
              <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
                检查续费与失效可能续期订阅、停用接入方与线路并重载网关，需要输入当前账号密码再次验证。
              </DialogDescription>
            </DialogHeader>
            <div>
              <Label htmlFor="lifecycle-reauth-password" className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground">
                当前密码
              </Label>
              <Input
                id="lifecycle-reauth-password"
                type="password"
                autoComplete="current-password"
                autoFocus
                value={lifecyclePassword}
                onChange={(event) => {
                  setLifecyclePassword(event.target.value);
                  if (lifecycleReauthError) setLifecycleReauthError(null);
                }}
                placeholder="输入当前账号密码"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
              <p className="mt-1.5 text-[length:var(--text-caption)] text-faint">
                验证凭证一次性使用，只对本次操作有效；页面不保存密码与凭证。
              </p>
            </div>
            {lifecycleReauthError ? (
              <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                {lifecycleReauthError}
              </div>
            ) : null}
            <DialogFooter className="gap-2">
              <Button
                type="button"
                variant="outline"
                className="h-8.5"
                onClick={() => {
                  setLifecycleReauthOpen(false);
                  setLifecyclePassword("");
                  setLifecycleReauthError(null);
                }}
                disabled={lifecycleRunning}
              >
                取消
              </Button>
              <Button type="submit" className="h-8.5 bg-primary" disabled={lifecycleRunning || !lifecyclePassword}>
                {lifecycleRunning ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                {lifecycleRunning ? "检查中…" : "确认检查"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </>
  );
}
