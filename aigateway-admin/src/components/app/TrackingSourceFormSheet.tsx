import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { Textarea } from "@/components/ui/textarea";
import { FormField } from "@/components/app/FormField";
import { SOURCE_KIND_LABEL, type TrackingSource } from "@/lib/tracking";

const SOURCE_ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

/** 跟踪数据源新增 / 覆盖表单（V1.2 WP5A）：直接调用 /api/tracking/providers/{id}/sources。 */
export function TrackingSourceFormSheet({
  open,
  onOpenChange,
  mode,
  providerId,
  source,
  onSubmit,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  mode: "create" | "override";
  providerId: string;
  source: TrackingSource | null;
  onSubmit: (values: Record<string, unknown>) => Promise<string | null>;
}) {
  const [sourceId, setSourceId] = useState("");
  const [kind, setKind] = useState("price");
  const [url, setUrl] = useState("");
  const [label, setLabel] = useState("");
  const [extractHint, setExtractHint] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; label?: string; url?: string; hint?: string }>({});
  const [saving, setSaving] = useState(false);

  const initialValues = useMemo(
    () =>
      mode === "override" && source
        ? {
            sourceId: source.source_id,
            kind: source.kind || "price",
            url: source.url || "",
            label: source.label || "",
            extractHint: source.extract_hint || "",
            enabled: Boolean(source.enabled),
          }
        : { sourceId: "", kind: "price", url: "", label: "", extractHint: "", enabled: true },
    [mode, source],
  );

  useEffect(() => {
    if (!open) return;
    setError(null);
    setFieldErrors({});
    setSaving(false);
    setSourceId(initialValues.sourceId);
    setKind(initialValues.kind);
    setUrl(initialValues.url);
    setLabel(initialValues.label);
    setExtractHint(initialValues.extractHint);
    setEnabled(initialValues.enabled);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { sourceId, kind, url, label, extractHint, enabled });

  const submit = async () => {
    setError(null);
    const next: { id?: string; label?: string; url?: string; hint?: string } = {};
    if (mode === "create" && !SOURCE_ID_RE.test(sourceId.trim())) {
      next.id = "数据源编号只能含小写字母、数字、- 和 _，且小写字母或数字开头，最长 64 个字符";
    }
    if (!label.trim()) next.label = "名称必填";
    else if (Array.from(label.trim()).length > 128) next.label = "名称最长 128 个字";
    if (!url.trim()) next.url = "网址必填（只允许 https）";
    if (Array.from(extractHint).length > 500) next.hint = "抽取提示最长 500 个字";
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    const payload: Record<string, unknown> =
      mode === "create"
        ? {
            source_id: sourceId.trim(),
            kind,
            url: url.trim(),
            label: label.trim(),
            extract_hint: extractHint.trim(),
            enabled_by_default: enabled,
          }
        : {
            kind,
            url: url.trim(),
            label: label.trim(),
            extract_hint: extractHint.trim(),
            enabled,
          };
    setSaving(true);
    try {
      const failure = await onSubmit(payload);
      if (failure) {
        setError(failure);
        return;
      }
      onOpenChange(false);
    } finally {
      setSaving(false);
    }
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="wide">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">
            {mode === "create" ? "新增自定义数据源" : "覆盖数据源 · " + source?.source_id}
          </SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            接入方 {providerId} · 网址只允许 https（测试环境可显式放开回环地址）；用户覆盖或自定义后模板同步不再覆盖该项。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="tracking-source-id" label="数据源编号" required error={fieldErrors.id}>
            <Input
              id="tracking-source-id"
              value={sourceId}
              onChange={(e) => setSourceId(e.target.value)}
              disabled={mode === "override"}
              placeholder="price"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>
          <div className="grid grid-cols-2 gap-3">
            <FormField id="tracking-source-kind" label="类型">
              <Select value={kind} onValueChange={setKind}>
                <SelectTrigger id="tracking-source-kind" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {Object.entries(SOURCE_KIND_LABEL).map(([value, text]) => (
                    <SelectItem key={value} value={value} className="text-[length:var(--text-control)]">{text}</SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <FormField id="tracking-source-enabled" label={mode === "create" ? "默认启用" : "启用状态"}>
              <Select value={enabled ? "true" : "false"} onValueChange={(value) => setEnabled(value === "true")}>
                <SelectTrigger id="tracking-source-enabled" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="true" className="text-[length:var(--text-control)]">启用</SelectItem>
                  <SelectItem value="false" className="text-[length:var(--text-control)]">停用</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>
          <FormField id="tracking-source-url" label="网址" required error={fieldErrors.url}>
            <Input
              id="tracking-source-url"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>
          <FormField id="tracking-source-label" label="名称" required error={fieldErrors.label}>
            <Input
              id="tracking-source-label"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              placeholder="DeepSeek 定价"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>
          <FormField id="tracking-source-hint" label="抽取提示（可选）" error={fieldErrors.hint} help="给分析器与页面查看人员使用，最长 500 字。">
            <Textarea
              id="tracking-source-hint"
              value={extractHint}
              onChange={(e) => setExtractHint(e.target.value)}
              rows={3}
              placeholder="提取模型输入、输出与缓存读取单价及生效时间"
              className="rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>
          {error ? <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{error}</p> : null}
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel disabled={saving} />
          <Button className="h-8.5 bg-primary" onClick={submit} disabled={saving}>
            {saving ? "保存中…" : mode === "create" ? "新增来源" : "保存覆盖"}
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
