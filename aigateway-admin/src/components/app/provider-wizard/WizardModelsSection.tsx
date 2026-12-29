import { Label } from "@/components/ui/label";
import { modalityText } from "@/lib/endpoints";
import type { Preset, ProviderModel } from "@/lib/presets";
import { cn } from "@/lib/utils";

/** 能力标签的统一样式：模态、思考档位、上下文、输出上限都用它。 */
const TAG = "rounded-mark border border-border/70 bg-white px-1.5 py-px text-[length:var(--text-caption)] leading-4 text-ink-2";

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
  isModelAvailable = () => true,
  scopeEmpty = false,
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
  isModelAvailable?: (modelId: string) => boolean;
  scopeEmpty?: boolean;
}) {
  /** 模板推荐模型里带的能力元数据：接口返回的模型 id 对上哪个就带上哪个的上下文/模态/思考档位等。 */
  const metaFor = (modelId: string) =>
    template?.default_models.find((model) => model.client === modelId || model.upstream === modelId);
  const listedIds = new Set((models ?? []).map((item) => item.id));
  const selectableIds = (models ?? []).filter((item) => isModelAvailable(item.id)).map((item) => item.id);
  const allSelectableSelected = selectableIds.length > 0 && selectableIds.every((id) => selectedModels.has(id));
  const missingSelected = models === null ? [] : [...selectedModels].filter((id) => !listedIds.has(id));
  const unavailableSelected = [
    ...new Set([
      ...(models ?? [])
        .filter((item) => selectedModels.has(item.id) && !isModelAvailable(item.id))
        .map((item) => item.id),
      ...missingSelected,
    ]),
  ];

  return (
    <div className="space-y-1.5">
      <div className="flex items-center justify-between gap-2">
        <Label className="text-[length:var(--text-table)] text-ink-2">要开通的模型</Label>
        <div className="flex items-center gap-2">
          {models && models.length > 0 ? (
            <button
              type="button"
              className="text-[length:var(--text-table)] text-primary disabled:text-faint"
              disabled={selectableIds.length === 0}
              onClick={() => {
                const next = new Set(selectedModels);
                if (allSelectableSelected) {
                  for (const id of selectableIds) next.delete(id);
                } else {
                  for (const id of selectableIds) next.add(id);
                }
                onChangeSelectedModels(next);
              }}
            >
              {allSelectableSelected ? "全不选" : "全选"}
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
      {scopeEmpty ? (
        <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
          当前没有可用模型：订阅可用集为空或与上游返回模型没有交集，不能选择模型或提交。
        </p>
      ) : null}
      {unavailableSelected.length > 0 ? (
        <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
          已选但不可用的模型：{unavailableSelected.join("、")}（不在当前模型列表或可用范围内，请显式取消后再预览）
        </p>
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
            const available = isModelAvailable(item.id);
            const disabled = !available && !checked;
            const meta = metaFor(item.id);
            const modalities = meta?.input_modalities ?? [];
            const levels = meta?.effort_levels ?? [];
            return (
              <label
                key={item.id}
                data-model-id={item.id}
                className={cn(
                  "flex items-start gap-2 rounded-ctl border px-2 py-1.5 transition",
                  available ? "cursor-pointer" : "cursor-not-allowed opacity-80",
                  !available ? "border-warn/30 bg-warn/5" : checked ? "border-primary/40 bg-primary/8" : "border-border bg-white/70 hover:bg-white",
                )}
              >
                <input
                  type="checkbox"
                  aria-label={item.id}
                  checked={checked}
                  disabled={disabled}
                  onChange={() => onToggleModel(item.id)}
                  className="mt-0.5 size-3.5 shrink-0 accent-primary"
                />
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-1.5">
                    <b className="truncate font-mono text-[length:var(--text-mono)] font-medium">{item.id}</b>
                    {!available ? (
                      <span className="rounded-mark border border-warn/30 bg-warn/8 px-1.5 py-px text-[length:var(--text-caption)] leading-4 text-warn">
                        不可用
                      </span>
                    ) : null}
                  </span>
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
      {missingSelected.length > 0 ? (
        <div className="space-y-1 rounded-ctl border border-warn/30 bg-warn/8 px-2 py-1.5">
          <p className="text-[length:var(--text-caption)] text-warn">
            已选但不在当前模型列表中的模型（不可用，可取消勾选）：
          </p>
          {missingSelected.map((modelId) => (
            <label key={modelId} className="flex items-center gap-2 text-[length:var(--text-table)] text-ink-2">
              <input
                type="checkbox"
                aria-label={modelId}
                checked={selectedModels.has(modelId)}
                onChange={() => onToggleModel(modelId)}
                className="size-3.5 shrink-0 accent-primary"
              />
              <span className="font-mono">{modelId}</span>
              <span className="text-warn">不可用</span>
            </label>
          ))}
        </div>
      ) : null}
    </div>
  );
}
