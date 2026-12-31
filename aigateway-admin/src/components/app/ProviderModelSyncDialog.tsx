import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { TableState } from "@/components/app/TableState";
import {
  buildModelSyncOps,
  buildModelSyncTitle,
  defaultModelSyncSelection,
  fetchProviderModelSync,
  modelSyncConflictText,
  type ProviderModelSyncResult,
} from "@/lib/providerModelSync";
import { cn } from "@/lib/utils";

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; detail: string }
  | { kind: "ready"; result: ProviderModelSyncResult };

/** M2.5：已有接入方同步上游模型清单——检测差异 → 勾选新增 → 交给既有变更预览与确认。 */
export function ProviderModelSyncDialog({
  open,
  onOpenChange,
  providerId,
  providerName,
  onPropose,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  providerId: string;
  providerName: string;
  onPropose: (title: string, ops: Record<string, unknown>[]) => void;
}) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const requestId = useRef(0);

  const load = useCallback(async () => {
    const seq = ++requestId.current;
    setState({ kind: "loading" });
    setSelected(new Set());
    const res = await fetchProviderModelSync(providerId);
    if (seq !== requestId.current) return;
    if (res.kind === "error") {
      setState({ kind: "error", detail: res.detail });
      return;
    }
    setState({ kind: "ready", result: res.data });
    setSelected(defaultModelSyncSelection(res.data));
  }, [providerId]);

  useEffect(() => {
    if (!open) {
      requestId.current += 1;
      return;
    }
    void load();
  }, [open, load]);

  const result = state.kind === "ready" ? state.result : null;
  const ops = useMemo(() => (result ? buildModelSyncOps(result, selected) : []), [result, selected]);
  const selectableIds = useMemo(
    () => (result ? result.new_models.filter((item) => item.selectable).map((item) => item.id) : []),
    [result],
  );
  const allSelected = selectableIds.length > 0 && selectableIds.every((id) => selected.has(id));

  const toggle = (modelId: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(modelId)) next.delete(modelId);
      else next.add(modelId);
      return next;
    });
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="provider-model-sync-dialog"
        className="glass max-w-[760px] rounded-card border-border sm:max-w-[760px]"
      >
        <DialogHeader>
          <DialogTitle className="text-[length:var(--text-dialog-title)]">同步 {providerName} 的上游模型清单</DialogTitle>
          <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
            用接入方已保存的密钥向模板的模型列表接口拉取，再和本地线路对比。这里只生成待确认的新增线路，不会自动停用或删除本地已有模型。
          </DialogDescription>
        </DialogHeader>

        <div className="max-h-[56vh] min-h-[180px] overflow-y-auto pr-1">
          {state.kind === "loading" ? (
            <TableState kind="loading" title="正在检测上游模型清单…" compact />
          ) : state.kind === "error" ? (
            <TableState
              kind="error"
              title="检测失败"
              description={state.detail}
              onRetry={() => void load()}
              compact
            />
          ) : (
            <div className="space-y-3">
              <div className="grid grid-cols-4 gap-2" data-testid="model-sync-summary">
                {[
                  ["上游返回", result?.remote_count ?? 0],
                  ["本地已登记", result?.existing_count ?? 0],
                  ["可新增模型", result?.new_count ?? 0],
                  ["仅本地有", result?.local_only_count ?? 0],
                ].map(([label, value]) => (
                  <div key={label} className="rounded-ctl border border-border bg-white/60 px-3 py-2">
                    <div className="text-[length:var(--text-caption)] text-faint">{label}</div>
                    <div className="mt-0.5 font-mono text-[length:var(--text-page-title)] leading-tight font-semibold tabular-nums">
                      {value}
                    </div>
                  </div>
                ))}
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[length:var(--text-table)] font-medium text-ink-2">上游有、本地未登记的模型</span>
                  {selectableIds.length > 0 ? (
                    <button
                      type="button"
                      className="text-[length:var(--text-table)] text-primary"
                      onClick={() => setSelected(allSelected ? new Set() : new Set(selectableIds))}
                    >
                      {allSelected ? "全不选" : "全选可新增"}
                    </button>
                  ) : null}
                </div>
                {result && result.new_models.length > 0 ? (
                  <div className="space-y-1 rounded-ctl border border-border bg-white/50 p-1.5">
                    {result.new_models.map((model) => {
                      const checked = selected.has(model.id);
                      const blocked = !model.selectable;
                      const conflict = model.lines.find((line) => line.conflict);
                      return (
                        <label
                          key={model.id}
                          data-model-id={model.id}
                          className={cn(
                            "flex items-start gap-2 rounded-ctl border px-2.5 py-2 transition",
                            blocked
                              ? "cursor-not-allowed border-warn/30 bg-warn/8"
                              : checked
                                ? "cursor-pointer border-primary/40 bg-primary/8"
                                : "cursor-pointer border-border bg-white/70 hover:bg-white",
                          )}
                        >
                          <input
                            type="checkbox"
                            aria-label={model.id}
                            checked={checked}
                            disabled={blocked}
                            onChange={() => toggle(model.id)}
                            className="mt-0.5 size-3.5 shrink-0 accent-primary"
                          />
                          <span className="min-w-0 flex-1">
                            <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                              <b className="font-mono text-[length:var(--text-mono)] font-medium">{model.id}</b>
                              {model.name ? (
                                <small className="text-[length:var(--text-caption)] text-faint">{model.name}</small>
                              ) : null}
                            </span>
                            <small className="mt-0.5 block text-[length:var(--text-caption)] text-muted-foreground">
                              {model.client === model.upstream
                                ? "客户端与上游同名"
                                : "客户端 " + model.client + " / 上游 " + model.upstream}
                            </small>
                            {blocked ? (
                              <small className="mt-0.5 block text-[length:var(--text-caption)] text-warn">
                                {modelSyncConflictText(conflict?.conflict_reason)}，请先处理冲突或手动添加线路
                              </small>
                            ) : (
                              <small className="mt-0.5 block text-[length:var(--text-caption)] text-faint">
                                将按模板新增 {model.lines.length} 条线路：
                                {model.lines.map((line) => line.endpoint_id).join("、")}
                              </small>
                            )}
                          </span>
                        </label>
                      );
                    })}
                  </div>
                ) : (
                  <p className="rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">
                    上游模型都已经在本地登记，没有需要新增的线路。
                  </p>
                )}
              </div>

              {result && result.local_only_models.length > 0 ? (
                <div className="space-y-1.5">
                  <span className="text-[length:var(--text-table)] font-medium text-ink-2">仅本地有的模型（不会自动处理）</span>
                  <div className="rounded-ctl border border-border bg-white/50 p-1.5">
                    {result.local_only_models.map((item) => (
                      <div
                        key={item.model_name + "|" + item.upstream_model}
                        className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 px-2 py-1 text-[length:var(--text-table)]"
                      >
                        <span className="font-mono text-[length:var(--text-mono)]">{item.upstream_model}</span>
                        <span className="text-faint">
                          {item.model_name === item.upstream_model ? "" : "客户端 " + item.model_name + " · "}
                          {item.endpoint_ids.join("、")}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              ) : null}
            </div>
          )}
        </div>

        <DialogFooter className="items-center justify-between gap-2 sm:justify-between">
          <span className="text-[length:var(--text-table)] text-muted-foreground">
            {state.kind === "ready"
              ? ops.length > 0
                ? "已选 " + ops.length + " 条待新增线路；下一步会先预览 diff 再确认"
                : "没有勾选可新增的线路"
              : "检测只读外部模型列表，不写登记库"}
          </span>
          <span className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              className="h-8.5"
              onClick={() => void load()}
              disabled={state.kind === "loading"}
            >
              <RefreshCw className="mr-1 size-3.5" /> 重新检测
            </Button>
            <Button variant="outline" className="h-8.5" onClick={() => onOpenChange(false)}>
              关闭
            </Button>
            <Button
              className="h-8.5 bg-primary"
              disabled={!result || ops.length === 0}
              onClick={() => {
                if (!result || ops.length === 0) return;
                onPropose(buildModelSyncTitle(providerName, ops), ops);
              }}
            >
              预览新增线路
            </Button>
          </span>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
