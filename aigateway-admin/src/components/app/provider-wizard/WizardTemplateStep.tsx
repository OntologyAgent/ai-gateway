import { useState } from "react";
import { ProviderLogo } from "@/components/app/ProviderLogo";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { protocolLabel } from "@/lib/endpoints";
import { groupPresetsForWizard, type Preset, type PresetTabKey, type PresetsState } from "@/lib/presets";
import { cn } from "@/lib/utils";

function TemplateGrid({
  presets,
  template,
  onPick,
}: {
  presets: Preset[];
  template: Preset | null;
  onPick: (preset: Preset) => void;
}) {
  return (
    <div className="grid grid-cols-2 gap-2">
      {presets.map((preset) => {
        const active = template?.preset_id === preset.preset_id;
        return (
          <button
            key={preset.preset_id}
            type="button"
            data-preset-id={preset.preset_id}
            data-testid="wizard-template-card"
            onClick={() => onPick(preset)}
            className={cn(
              "flex items-center gap-2.5 rounded-ctl border px-3 py-2.5 text-left transition",
              active ? "border-primary bg-primary/8" : "border-border bg-white/70 hover:bg-white",
            )}
          >
            <ProviderLogo logo={preset.icon_key} name={preset.name} logoColor={preset.brand_color} className="size-7 rounded-md text-[length:var(--text-section-title)]" />
            <span className="min-w-0">
              <b className="block truncate text-[length:var(--text-page-desc)] font-medium">{preset.name}</b>
              <small className="mt-0.5 flex flex-wrap items-center gap-x-1 gap-y-0.5 text-[length:var(--text-caption)] text-faint">
                <span>{preset.protocols.map((protocol) => protocolLabel[protocol] ?? protocol).join(" / ") || "三种协议面都自己填"}</span>
              </small>
            </span>
          </button>
        );
      })}
    </div>
  );
}

/** 新建接入方向导第一步：按官方 / 云厂商 / 聚合网关分 tab 挑模板（模板只带默认值，模型从模型列表接口里选）。 */
export function WizardTemplateStep({
  presets,
  presetsState,
  template,
  onPick,
}: {
  presets: Preset[];
  presetsState: PresetsState;
  template: Preset | null;
  onPick: (preset: Preset) => void;
}) {
  const groups = groupPresetsForWizard(presets);
  const hasTabs = groups.tabs.some((tab) => tab.presets.length > 0);
  const selectedTab = groups.tabs.find(
    (tab) => tab.key === (template?.category ?? "") && tab.presets.length > 0,
  );
  const defaultTab = selectedTab?.key ?? groups.tabs.find((tab) => tab.presets.length > 0)?.key ?? "official";
  const [activeTab, setActiveTab] = useState<PresetTabKey>(defaultTab);

  // 模板目录读到了但为空：不显示误导性的空白页签，给明确空态（关闭/返回由抽屉自身处理，不受影响）
  if (presetsState.kind === "ok" && presets.length === 0) {
    return (
      <p data-testid="wizard-template-empty" className="rounded-ctl border border-border bg-white/60 px-3 py-6 text-center text-[length:var(--text-section-title)] text-muted-foreground">
        模板目录为空：网关没下发任何模板，先联系管理员检查模板目录，或关闭向导在接入方详情里自定义配置。
      </p>
    );
  }

  return (
    <>
      {presetsState.kind === "unavailable" ? (
        <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{presetsState.detail}</p>
      ) : null}
      {hasTabs ? (
        <Tabs
          value={activeTab}
          onValueChange={(value) => setActiveTab(value as PresetTabKey)}
          className="gap-2"
        >
          <TabsList aria-label="接入方分类" data-testid="wizard-template-tabs" className="w-full justify-start">
            {groups.tabs.map((tab) => (
              <TabsTrigger
                key={tab.key}
                value={tab.key}
                data-testid={"wizard-template-tab-" + tab.key}
                data-count={tab.presets.length}
              >
                {tab.label}
                <span className="font-mono text-[length:var(--text-caption)] tabular-nums">{tab.presets.length}</span>
              </TabsTrigger>
            ))}
          </TabsList>
          {groups.tabs.map((tab) => (
            <TabsContent key={tab.key} value={tab.key} data-testid={"wizard-template-panel-" + tab.key}>
              {tab.presets.length > 0 ? (
                <TemplateGrid presets={tab.presets} template={template} onPick={onPick} />
              ) : (
                <p className="rounded-ctl border border-border bg-white/60 px-3 py-6 text-center text-[length:var(--text-section-title)] text-muted-foreground">
                  这个分类还没有模板
                </p>
              )}
            </TabsContent>
          ))}
        </Tabs>
      ) : null}
      {groups.extras.length > 0 ? (
        <div className="space-y-1.5" data-testid="wizard-template-extras">
          {hasTabs ? <div className="text-[length:var(--text-table)] font-medium text-ink-2">其他模板</div> : null}
          <TemplateGrid presets={groups.extras} template={template} onPick={onPick} />
        </div>
      ) : null}
      <p className="text-[length:var(--text-caption)] text-faint">模板只带默认值：支持协议与地址自动带上，模型从接入方的模型列表接口里选。</p>
    </>
  );
}
