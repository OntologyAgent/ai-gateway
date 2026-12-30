import { Link } from "react-router-dom";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { DatePicker } from "@/components/ui/date-picker";
import { formatPlanMoney } from "@/lib/billingPlans";
import { isKimiWizardContext, resolveWizardModelScope } from "@/lib/providerWizardOps";
import type { Preset, ProviderModel } from "@/lib/presets";
import { effectiveSubscriptionMode, templateTermOption, type SubscriptionRow, type SubscriptionTemplate } from "@/lib/subscriptions";

/** 新建接入方向导第二步：所属订阅。Code Plan 这类订阅型模板既可选已有订阅，也可直接填写订阅档位与周期新建。 */
export function WizardSubscriptionSection({
  template,
  subTemplates,
  subs,
  models,
  subLoading,
  subscriptionId,
  onSubscriptionChange,
  mode,
  onModeChange,
  canPrice,
  newSubTemplateId,
  onNewSubTemplateChange,
  newSubTerm,
  onNewSubTermChange,
  newSubStartDate,
  onNewSubStartDateChange,
  newSubAccountRef,
  onNewSubAccountRefChange,
  newSubAutoRenew,
  onNewSubAutoRenewChange,
  onCloseSheet,
}: {
  template: Preset | null;
  subTemplates: SubscriptionTemplate[];
  subs: SubscriptionRow[];
  models: ProviderModel[] | null;
  subLoading: boolean;
  subscriptionId: string;
  onSubscriptionChange: (subscriptionId: string) => void;
  mode: "existing" | "new";
  onModeChange: (mode: "existing" | "new") => void;
  canPrice: boolean;
  newSubTemplateId: string;
  onNewSubTemplateChange: (templateId: string) => void;
  newSubTerm: string;
  onNewSubTermChange: (term: string) => void;
  newSubStartDate: string;
  onNewSubStartDateChange: (date: string) => void;
  newSubAccountRef: string;
  onNewSubAccountRefChange: (accountRef: string) => void;
  newSubAutoRenew: boolean;
  onNewSubAutoRenewChange: (autoRenew: boolean) => void;
  onCloseSheet: () => void;
}) {
  if (subTemplates.length === 0) return null;
  const selectedNewTemplate = subTemplates.find((item) => item.template_id === newSubTemplateId) ?? subTemplates[0] ?? null;
  const termOptions = selectedNewTemplate?.terms ?? [];
  const termOption = selectedNewTemplate ? templateTermOption(selectedNewTemplate, newSubTerm) : null;
  const canCreateNew = canPrice && selectedNewTemplate !== null;
  const effectiveMode = effectiveSubscriptionMode(subs.length > 0, mode, canPrice);
  const selectedSub = subs.find((item) => item.id === subscriptionId) ?? null;
  const selectedSubTemplate = selectedSub
    ? subTemplates.find((item) => item.plan_id === selectedSub.plan_id) ?? null
    : null;
  const availableModels = selectedSub?.allowed_models ?? [];
  const availableScope = effectiveMode === "existing"
    && selectedSub
    && isKimiWizardContext(template, selectedSub, selectedSubTemplate)
    ? resolveWizardModelScope(template, availableModels, models)
    : null;
  const availableScopeText = availableScope
    ? (availableScope.wildcard && availableScope.available.length === 0
        ? "全部模型"
        : availableScope.available.length > 0
          ? availableScope.available.join("、")
          : "无可用模型")
    : "";

  return (
    <div data-testid="wizard-subscription" className="space-y-2 rounded-ctl border border-primary/25 bg-primary/5 px-3 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-[length:var(--text-table)] text-ink-2">所属订阅</Label>
        <span className="text-[length:var(--text-caption)] text-faint">{subLoading ? "读取中…" : "多把 API key 绑定同一订阅共同分摊"}</span>
      </div>

      {subs.length > 0 && canPrice ? (
        <div className="flex gap-1.5" role="group" aria-label="订阅来源">
          <button
            type="button"
            data-testid="wizard-sub-mode-existing"
            aria-pressed={effectiveMode === "existing"}
            onClick={() => onModeChange("existing")}
            className={"rounded-ctl border px-2.5 py-1 text-[length:var(--text-table)] transition " + (effectiveMode === "existing" ? "border-primary/50 bg-white text-primary" : "border-border bg-white/60 text-ink-2")}
          >
            使用已有订阅
          </button>
          <button
            type="button"
            data-testid="wizard-sub-mode-new"
            aria-pressed={effectiveMode === "new"}
            onClick={() => onModeChange("new")}
            className={"rounded-ctl border px-2.5 py-1 text-[length:var(--text-table)] transition " + (effectiveMode === "new" ? "border-primary/50 bg-white text-primary" : "border-border bg-white/60 text-ink-2")}
          >
            新建订阅
          </button>
        </div>
      ) : null}

      {effectiveMode === "existing" ? (
        subs.length === 0 ? (
          <p className="text-[length:var(--text-table)] leading-relaxed text-warn">
            {!canPrice ? (
              <>
                当前账号没有订阅写权限（price.write），不能直接新建订阅；请先到{" "}
                <Link to="/subscriptions" className="underline" onClick={onCloseSheet}>
                  订阅管理
                </Link>{" "}
                创建后再回来选择。
              </>
            ) : (
              <>
                还没有可用的 {template?.name} 订阅。请先在向导里新建订阅，或到{" "}
                <Link to="/subscriptions" className="underline" onClick={onCloseSheet}>
                  订阅管理
                </Link>{" "}
                选择档位并填写订阅日期，再回来选择所属订阅。
              </>
            )}
          </p>
        ) : (
          <Select value={subscriptionId || undefined} onValueChange={onSubscriptionChange}>
            <SelectTrigger
              aria-label="所属订阅"
              className="h-9 w-full rounded-ctl border-border bg-white px-2 font-mono text-[length:var(--text-control)]"
            >
              <SelectValue placeholder="请选择…" />
            </SelectTrigger>
            <SelectContent
              position="popper"
              className="min-w-[var(--radix-select-trigger-width)] max-w-[min(560px,calc(100vw-2rem))] font-mono"
            >
              {subs.map((sub) => (
                <SelectItem key={sub.id} value={sub.id}>
                  {(sub.plan_name || sub.plan_id) + " · " + (sub.plan_tier || "") + " · " + sub.id + "（" + sub.starts_at.slice(0, 10) + " 起）"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )
      ) : !canCreateNew ? (
        <p className="text-[length:var(--text-table)] leading-relaxed text-warn">
          当前账号没有订阅写权限（price.write），不能直接新建订阅；请先到{" "}
          <Link to="/subscriptions" className="underline" onClick={onCloseSheet}>
            订阅管理
          </Link>{" "}
          创建后再回来选择。
        </p>
      ) : (
        <div data-testid="wizard-new-subscription" className="space-y-2 rounded-ctl border border-border bg-white/70 p-2.5">
          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1">
              <Label htmlFor="nw-sub-plan" className="text-[length:var(--text-caption)] text-ink-2">订阅档位</Label>
              <Select
                value={selectedNewTemplate?.template_id ?? undefined}
                onValueChange={onNewSubTemplateChange}
              >
                <SelectTrigger
                  id="nw-sub-plan"
                  className="h-8 w-full rounded-ctl border-border bg-white px-2 text-[length:var(--text-table)]"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent
                  position="popper"
                  className="min-w-[var(--radix-select-trigger-width)] max-w-[min(360px,calc(100vw-2rem))]"
                >
                  {subTemplates.map((item) => (
                    <SelectItem key={item.template_id} value={item.template_id}>
                      {item.tier} · {item.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1">
              <Label htmlFor="nw-sub-term" className="text-[length:var(--text-caption)] text-ink-2">订阅周期</Label>
              <Select value={termOption?.term ?? undefined} onValueChange={onNewSubTermChange}>
                <SelectTrigger
                  id="nw-sub-term"
                  className="h-8 w-full rounded-ctl border-border bg-white px-2 text-[length:var(--text-table)]"
                >
                  <SelectValue placeholder="请选择周期" />
                </SelectTrigger>
                <SelectContent
                  position="popper"
                  className="min-w-[var(--radix-select-trigger-width)] max-w-[min(360px,calc(100vw-2rem))]"
                >
                  {termOptions.map((item) => (
                    <SelectItem key={item.term} value={item.term}>
                      {item.label}
                      {item.discount_label ? "（" + item.discount_label + "）" : ""}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="grid grid-cols-2 gap-2">
            <div className="space-y-1">
              <Label htmlFor="nw-sub-start" className="text-[length:var(--text-caption)] text-ink-2">订阅日期</Label>
              <DatePicker id="nw-sub-start" value={newSubStartDate} onChange={onNewSubStartDateChange} />
            </div>
            <div className="space-y-1">
              <Label htmlFor="nw-sub-account" className="text-[length:var(--text-caption)] text-ink-2">订阅账号（可选）</Label>
              <Input
                id="nw-sub-account"
                value={newSubAccountRef}
                onChange={(e) => onNewSubAccountRefChange(e.target.value)}
                placeholder="如 team-acct / 手机号备注"
                className="h-8 rounded-ctl text-[length:var(--text-table)]"
              />
            </div>
          </div>
          <label className="flex items-start gap-2 text-[length:var(--text-table)] leading-relaxed text-ink-2">
            <input
              id="nw-sub-auto-renew"
              type="checkbox"
              checked={newSubAutoRenew}
              onChange={(e) => onNewSubAutoRenewChange(e.target.checked)}
              className="mt-0.5 size-3.5 shrink-0 accent-primary"
            />
            <span>自动续费：到期前检查上游仍有有效套餐时，自动顺延订阅结束日期。</span>
          </label>
          {selectedNewTemplate && termOption ? (
            <p className="text-[length:var(--text-caption)] text-faint">
              将创建：{selectedNewTemplate.name} · {termOption.label} · {formatPlanMoney(termOption.price_micros, selectedNewTemplate.currency)}
              {"；覆盖模型：" + selectedNewTemplate.models.join("、")}
            </p>
          ) : null}
        </div>
      )}

      {availableScope ? (
        <p data-testid="wizard-available-models" className="rounded-ctl border border-border bg-white/70 px-2.5 py-1.5 text-[length:var(--text-caption)] leading-relaxed text-ink-2">
          当前可用模型（可用范围）：{availableScopeText}
          {models === null ? "；获取模型列表后将与上游返回模型取交集校准" : ""}
        </p>
      ) : null}

      <p className="text-[length:var(--text-caption)] leading-relaxed text-faint">
        档位与金额已在订阅模板中固定；接入的模型限定在当前订阅可用范围内，绑定后多把上游 key / 虚拟密钥共享同一成本池。
      </p>
    </div>
  );
}
