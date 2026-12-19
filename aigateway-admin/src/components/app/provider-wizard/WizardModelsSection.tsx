import { Label } from "@/components/ui/label";
import { modalityText } from "@/lib/endpoints";
import type { Preset, ProviderModel } from "@/lib/presets";
import { cn } from "@/lib/utils";

/** 能力标签的统一样式：模态、思考档位、上下文、输出上限都用它。 */
const TAG = "rounded-[4px] border border-border/70 bg-white px-1.5 py-px text-[length:var(--text-caption)] leading-4 text-ink-2";

/** 新建接入方向导第二步：要开通的模型（含全选/重新获取与能力标签）。 */
export function WizardModelsSection({
  template,
  models,
  modelsLoading,
  modelsError,
  secret,
  selectedModels,
  onToggleModel,
  onChangeSelectedModels,
  onLoadModels,
}: {
  template: Preset | null;
  models: ProviderModel[] | null;
  modelsLoading: boolean;
  modelsError: string;
  secret: string;
  selectedModels: Set<string>;
  onToggleModel: (modelId: string) => void;
  onChangeSelectedModels: (next: Set<string>) => void;
  onLoadModels: () => void | Promise<void>;
}) {
  /** 模板推荐模型里带的能力元数据：接口返回的模型 id 对上哪个就带上哪个的上下文/模态/思考档位等。 */
  const metaFor = (modelId: string) =>
    template?.default_models.find((model) => model.client === modelId || model.upstream === modelId);

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-[length:var(--text-table)] text-ink-2">要开通的模型</Label>
        <div className="flex items-center gap-2">
          {models && models.length > 0 ? (
            <button
              type="button"
              className="text-[length:var(--text-table)] text-primary"
              onClick={() =>
                onChangeSelectedModels(selectedModels.size === models.length ? new Set() : new Set(models.map((item) => item.id)))
              }
            >
              {selectedModels.size === models.length ? "全不选" : "全选"}
            </button>
          ) : null}
          {template?.models_url ? (
            <button
              type="button"
              data-action="fetch-models"
              onClick={() => void onLoadModels()}
              disabled={modelsLoading}
              className="text-[length:var(--text-table)] text-primary disabled:text-faint"
            >
              {modelsLoading ? "获取中…" : models === null ? "获取模型列表" : "重新获取模型列表"}
            </button>
          ) : null}
        </div>
      </div>
      {template?.models_url && template.models_auth !== "none" && !secret.trim() ? (
        <p className="text-[length:var(--text-caption)] text-faint">这个模型列表接口要密钥：先填上面的密钥，再点「获取模型列表」。</p>
      ) : null}
      {modelsError ? (
        <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{modelsError}</p>
      ) : null}
      {models === null ? (
        <p className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">
          {modelsLoading ? "正在向接入方获取模型列表…" : "点右上角「获取模型列表」，从接口返回的模型里勾选要开通的。"}
        </p>
      ) : models.length === 0 ? (
        <p className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">
          {template?.models_url ? "模型列表接口返回了空列表，没法选模型。" : "这个模板没有模型列表接口，也没有推荐模型：先建接入方，再去详情页加线路。"}
        </p>
      ) : (
        <div className="max-h-[260px] space-y-1 overflow-y-auto rounded-ctl border border-border bg-white/50 p-1.5">
          {models.map((item) => {
            const checked = selectedModels.has(item.id);
            const meta = metaFor(item.id);
            const modalities = meta?.input_modalities ?? [];
            const levels = meta?.effort_levels ?? [];
            return (
              <label
                key={item.id}
                data-model-id={item.id}
                className={cn(
                  "flex cursor-pointer items-start gap-2 rounded-ctl border px-2 py-1.5 transition",
                  checked ? "border-primary/40 bg-primary/8" : "border-border bg-white/70 hover:bg-white",
                )}
              >
                <input
                  type="checkbox"
                  aria-label={item.id}
                  checked={checked}
                  onChange={() => onToggleModel(item.id)}
                  className="mt-0.5 size-3.5 shrink-0 accent-primary"
                />
                <span className="min-w-0 flex-1">
                  <b className="block truncate font-mono text-[length:var(--text-mono)] font-medium">{item.id}</b>
                  {item.name ? <small className="block truncate text-[length:var(--text-caption)] text-faint">{item.name}</small> : null}
                  {meta && (meta.context_window || levels.length || modalities.length) ? (
                    <span className="mt-1 flex flex-wrap items-center gap-1">
                      {modalities.length ? <span className={TAG}>{modalityText(modalities)}</span> : null}
                      {levels.length ? (
                        <span className={TAG}>
                          {"思考 " + levels.join("/") + (meta.effort_default ? "，默认 " + meta.effort_default : "")}
                        </span>
                      ) : null}
                      {meta.context_window ? <span className={TAG}>{"上下文 " + Math.round(meta.context_window / 1000) + "k"}</span> : null}
                      {meta.max_output_tokens ? <span className={TAG}>{"输出 " + Math.round(meta.max_output_tokens / 1000) + "k"}</span> : null}
                    </span>
                  ) : null}
                </span>
              </label>
            );
          })}
        </div>
      )}
    </div>
  );
}
