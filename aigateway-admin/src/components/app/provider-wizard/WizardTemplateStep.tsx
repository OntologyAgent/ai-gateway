import { ProviderLogo } from "@/components/app/ProviderLogo";
import { protocolLabel } from "@/lib/endpoints";
import { presetCategoryLabel, type Preset, type PresetsState } from "@/lib/presets";
import { cn } from "@/lib/utils";

/** 新建接入方向导第一步：挑模板（模板只带默认值，模型从模型列表接口里选）。 */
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
  return (
    <>
      {presetsState.kind === "unavailable" ? (
        <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{presetsState.detail}</p>
      ) : null}
      <div className="grid grid-cols-2 gap-2">
        {presets.map((preset) => {
          const active = template?.preset_id === preset.preset_id;
          return (
            <button
              key={preset.preset_id}
              type="button"
              onClick={() => onPick(preset)}
              className={cn(
                "flex items-center gap-2.5 rounded-ctl border px-3 py-2.5 text-left transition",
                active ? "border-primary bg-primary/8" : "border-border bg-white/70 hover:bg-white",
              )}
            >
              <ProviderLogo logo={preset.icon_key} name={preset.name} logoColor={preset.brand_color} className="size-7 rounded-[8px] text-[length:var(--text-section-title)]" />
              <span className="min-w-0">
                <b className="block truncate text-[length:var(--text-page-desc)] font-medium">{preset.name}</b>
                <small className="mt-0.5 flex flex-wrap items-center gap-x-1 gap-y-0.5 text-[length:var(--text-caption)] text-faint">
                  {presetCategoryLabel(preset) ? (
                    <span className="rounded-[4px] border border-border/70 px-1 leading-4">{presetCategoryLabel(preset)}</span>
                  ) : null}
                  <span>{preset.protocols.map((protocol) => protocolLabel[protocol] ?? protocol).join(" / ") || "三种协议面都自己填"}</span>
                </small>
              </span>
            </button>
          );
        })}
      </div>
      <p className="text-[length:var(--text-caption)] text-faint">模板只带默认值：支持协议与地址自动带上，模型从接入方的模型列表接口里选。</p>
    </>
  );
}
