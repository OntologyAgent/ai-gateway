import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { FormField } from "@/components/app/FormField";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { MODALITIES, modalityText, protocolLabel, type Endpoint } from "@/lib/endpoints";
import { cn } from "@/lib/utils";
import type { Provider } from "@/lib/changes";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";

/** 档位名的形状，和网关一致：小写字母开头，之后只能是小写字母、数字、- 和 _，最长 32 个字符。 */
const MAX_EFFORT_LEVELS = 16;
/** 默认档位下拉里「未设」的值。档位名必须以字母开头，所以不会和它撞。 */
const NO_DEFAULT = "__none__";

/** 「low, high, max」这样的文本拆成档位：中英文逗号、空白都算分隔，空项丢掉。 */
function parseEffortLevels(text: string): string[] {
  return text.split(/[,，\s]+/).filter(Boolean);
}

type Form = {
  id: string;
  provider_id: string;
  model_name: string;
  native_format: string;
  upstream_model: string;
  base_url: string;
  priority: string;
  model_version: string;
  context_window: string;
  max_output_tokens: string;
  enabled: string;
  mcp_bridge_enabled: string;
};

type FieldErrors = Partial<
  Record<
    | "id"
    | "provider_id"
    | "model_name"
    | "native_format"
    | "model_kind"
    | "upstream_model"
    | "base_url"
    | "priority"
    | "context_window"
    | "max_output_tokens"
    | "effort"
    | "effortDefault",
    string
  >
>;

const EMPTY: Form = {
  id: "",
  provider_id: "",
  model_name: "",
  native_format: "anthropic_messages",
  upstream_model: "",
  base_url: "https://api.deepseek.com",
  priority: "100",
  model_version: "",
  context_window: "",
  max_output_tokens: "",
  enabled: "1",
  mcp_bridge_enabled: "0",
};

/** 表单只产出变更文档（ops），校验与落库都在网关二进制里做。 */
export function EndpointFormSheet({
  open,
  onOpenChange,
  endpoint,
  providers,
  onSubmit,
  displayColumns = true,
  defaultProviderId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  endpoint: Endpoint | null;
  providers: Provider[];
  onSubmit: (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => void;
  /** 从接入方详情页「添加线路」进来时指定这家；不传就按列表第一个。 */
  defaultProviderId?: string;
  /** 登记库有没有多模态与思考档位这三列。老库可以缺，缺了就先不让填（填了网关也存不进去）。 */
  displayColumns?: boolean;
}) {
  const [form, setForm] = useState<Form>(EMPTY);
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  // 多模态：null = 没登记（提交时不带这个键）；登记过的至少含 text。
  const [modalities, setModalities] = useState<string[] | null>(null);
  // 思考档位有三种状态，都要原样带回去：null = 没登记；[] = 登记过、这个模型不提供档位；有值 = 有档位。
  const [effortLevels, setEffortLevels] = useState<string[] | null>(null);
  const [effortText, setEffortText] = useState("");
  const [effortDefault, setEffortDefault] = useState("");
  const [spec, setSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchFormSpec("endpoint_upsert")
      .then((result) => {
        if (alive) setSpec(result);
      })
      .catch(() => {
        if (alive) setSpec(null);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  const specField = (name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (name: string, fallback: string) => specField(name)?.label ?? fallback;
  const requiredOf = (name: string, fallback: boolean) => specField(name)?.required ?? fallback;
  const formatSpecOptions = specField("native_format")?.options;
  const formatOptions = formatSpecOptions && formatSpecOptions.length > 0
    ? formatSpecOptions
    : Object.entries(protocolLabel).map(([value, label]) => ({ value, label }));

  const initialValues = useMemo(() => {
    if (endpoint) {
      const levels = endpoint.effort_levels ?? null;
      return {
        form: {
          id: endpoint.id,
          provider_id: endpoint.provider_id,
          model_name: endpoint.model_name,
          native_format: endpoint.native_format,
          upstream_model: endpoint.upstream_model,
          base_url: endpoint.base_url,
          priority: String(endpoint.priority),
          model_version: endpoint.model_version ?? "",
          context_window: endpoint.context_window ? String(endpoint.context_window) : "",
          max_output_tokens: endpoint.max_output_tokens ? String(endpoint.max_output_tokens) : "",
          enabled: endpoint.enabled ? "1" : "0",
          mcp_bridge_enabled: endpoint.mcp_bridge_enabled ? "1" : "0",
        } as Form,
        // 模态的空数组过不了网关校验（必须含文本），不可能是正常登记，按没登记回填
        modalities: endpoint.input_modalities?.length ? endpoint.input_modalities : null,
        // 原样回填：[] 就是 []。用户没动档位，提交时就该还是 []，不能变成「没登记」
        effortLevels: levels,
        effortText: levels?.length ? levels.join(", ") : "",
        // 默认档位必须真是档位之一。对不上的只可能是绕过网关写进去的，不回填，免得表单卡在「选不了又清不掉」
        effortDefault: levels?.includes(endpoint.effort_default ?? "") ? (endpoint.effort_default ?? "") : "",
      };
    }
    return {
      form: { ...EMPTY, provider_id: defaultProviderId ?? providers[0]?.id ?? "" } as Form,
      modalities: null as string[] | null,
      effortLevels: null as string[] | null,
      effortText: "",
      effortDefault: "",
    };
  }, [endpoint, providers, defaultProviderId]);

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setForm(initialValues.form);
    setModalities(initialValues.modalities);
    setEffortLevels(initialValues.effortLevels);
    setEffortText(initialValues.effortText);
    setEffortDefault(initialValues.effortDefault);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { form, modalities, effortLevels, effortText, effortDefault });

  const editing = endpoint !== null;
  const modelNames = useMemo(() => [...new Set(providers.map((p) => p.id))], [providers]);

  const patch = (key: keyof Form, value: string) => setForm((prev) => ({ ...prev, [key]: value }));

  const toggleModality = (value: string) => {
    if (value === "text") return;
    setModalities((prev) => {
      const current = prev ?? ["text"];
      return current.includes(value) ? current.filter((item) => item !== value) : [...current, value];
    });
  };

  // 档位文本动了就按文本重算：留空 = 没登记，填了内容就按填的算
  const changeEffortText = (text: string) => {
    setEffortText(text);
    const parsed = parseEffortLevels(text);
    setEffortLevels(parsed.length ? parsed : null);
    // 默认档位只能从现有档位里选：那个档位没了，默认档位跟着回「未设」
    if (effortDefault && !parsed.includes(effortDefault)) setEffortDefault("");
  };

  // 现在是三种状态里的哪一种
  const effortState: "none" | "empty" | "levels" = effortLevels === null ? "none" : effortLevels.length === 0 ? "empty" : "levels";

  const submit = async () => {
    const id = form.id.trim();
    const modalityList = modalities
      ? MODALITIES.map((item) => item.value).filter((value) => value === "text" || modalities.includes(value))
      : null;
    const values: Record<string, unknown> = {
      id,
      provider_id: form.provider_id,
      model_name: form.model_name.trim(),
      native_format: form.native_format,
      upstream_model: form.upstream_model.trim(),
      base_url: form.base_url.trim(),
      model_kind: "chat",
      priority: form.priority.trim(),
      enabled: form.enabled === "1" ? "true" : "false",
      model_version: form.model_version.trim(),
      context_window: form.context_window.trim(),
      max_output_tokens: form.max_output_tokens.trim(),
      input_modalities: modalityList ?? "",
      effort_levels: effortLevels ?? "",
      effort_default: effortDefault,
    };
    const checked = await validateForm("endpoint_upsert", values);
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      setFieldErrors({
        id: mapped.id,
        provider_id: mapped.provider_id,
        model_name: mapped.model_name,
        native_format: mapped.native_format,
        model_kind: mapped.model_kind,
        upstream_model: mapped.upstream_model,
        base_url: mapped.base_url,
        priority: mapped.priority,
        context_window: mapped.context_window,
        max_output_tokens: mapped.max_output_tokens,
        effort: mapped.effort_levels,
        effortDefault: mapped.effort_default,
      });
      return;
    }
    setFieldErrors({});
    const op: Record<string, unknown> = {
      op: "endpoint.upsert",
      id,
      provider_id: form.provider_id,
      model_name: form.model_name.trim(),
      native_format: form.native_format,
      upstream_model: form.upstream_model.trim(),
      base_url: form.base_url.trim(),
      model_kind: "chat",
      priority: Number(form.priority.trim()),
      enabled: form.enabled === "1",
    };
    if (form.model_version.trim()) op.model_version = form.model_version.trim();
    if (form.context_window.trim()) op.context_window = Number(form.context_window);
    if (form.max_output_tokens.trim()) op.max_output_tokens = Number(form.max_output_tokens);
    if (modalityList) op.input_modalities = modalityList;
    if (effortLevels) op.effort_levels = effortLevels;
    if (effortDefault) op.effort_default = effortDefault;
    // 只在 openai_chat 显示与提交；其它协议不传这个键，避免把库里的旧值带成非法开启。
    if (form.native_format === "openai_chat") op.mcp_bridge_enabled = form.mcp_bridge_enabled === "1";
    onSubmit([op], { kind: "endpoint_upsert", values });
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑接入点" : "新增接入点"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            提交后先 dry-run 看差异，确认才落库；落库后需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="ep-id"
            label={labelOf("id", "接入点 id")}
            required={requiredOf("id", true)}
            error={fieldErrors.id}
            help="库里唯一；停用不删行，历史用量靠它回溯。"
          >
            <Input
              id="ep-id"
              value={form.id}
              onChange={(e) => patch("id", e.target.value)}
              disabled={editing}
              placeholder="ds-cn-2"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="ep-provider" label={labelOf("provider_id", "接入方")} required={requiredOf("provider_id", true)} error={fieldErrors.provider_id}>
            <Select value={form.provider_id} onValueChange={(v) => patch("provider_id", v)}>
              <SelectTrigger id="ep-provider" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue placeholder="选择接入方" />
              </SelectTrigger>
              <SelectContent>
                {modelNames.map((id) => (
                  <SelectItem key={id} value={id} className="text-[length:var(--text-control)]">
                    {providers.find((p) => p.id === id)?.name ?? id}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="ep-model" label={labelOf("model_name", "客户端模型")} required={requiredOf("model_name", true)} error={fieldErrors.model_name}>
              <Input
                id="ep-model"
                value={form.model_name}
                onChange={(e) => patch("model_name", e.target.value)}
                placeholder="deepseek-v4-pro"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="ep-upstream" label={labelOf("upstream_model", "接入方的模型 ID")} required={requiredOf("upstream_model", true)} error={fieldErrors.upstream_model}>
              <Input
                id="ep-upstream"
                value={form.upstream_model}
                onChange={(e) => patch("upstream_model", e.target.value)}
                placeholder="deepseek-v4-pro"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>

          <FormField id="ep-format" label={labelOf("native_format", "协议")} required={requiredOf("native_format", true)} error={fieldErrors.native_format}>
            <Select value={form.native_format} onValueChange={(v) => patch("native_format", v)}>
              <SelectTrigger id="ep-format" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {formatOptions.map((option) => (
                  <SelectItem key={option.value} value={option.value} className="text-[length:var(--text-control)]">
                    {option.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          {form.native_format === "openai_chat" ? (
            <FormField
              id="ep-bridge"
              label="MCP 桥接"
              help="仅 OpenAI Chat 接入点可开；开启后带 mcp_servers / mcp_toolset 的请求由网关连接 HTTPS MCP 服务器并执行工具循环。"
            >
              <Select value={form.mcp_bridge_enabled} onValueChange={(v) => patch("mcp_bridge_enabled", v)}>
                <SelectTrigger id="ep-bridge" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="0" className="text-[length:var(--text-control)]">关闭</SelectItem>
                  <SelectItem value="1" className="text-[length:var(--text-control)]">开启</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          ) : null}

          <FormField
            id="ep-base"
            label={labelOf("base_url", "上游地址")}
            required={requiredOf("base_url", true)}
            error={fieldErrors.base_url}
            help="只接受 https，或本机 loopback 的 http。"
          >
            <Input
              id="ep-base"
              value={form.base_url}
              onChange={(e) => patch("base_url", e.target.value)}
              placeholder="https://api.deepseek.com"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <div className="grid grid-cols-2 gap-3">
            <FormField id="ep-priority" label={labelOf("priority", "优先级")} required={requiredOf("priority", true)} error={fieldErrors.priority}>
              <Input
                id="ep-priority"
                value={form.priority}
                onChange={(e) => patch("priority", e.target.value)}
                inputMode="numeric"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)] tabular-nums"
              />
            </FormField>
            <FormField id="ep-enabled" label="状态">
              <Select value={form.enabled} onValueChange={(v) => patch("enabled", v)}>
                <SelectTrigger id="ep-enabled" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="1" className="text-[length:var(--text-control)]">启用</SelectItem>
                  <SelectItem value="0" className="text-[length:var(--text-control)]">停用</SelectItem>
                </SelectContent>
              </Select>
            </FormField>
          </div>

          <div className="grid grid-cols-3 gap-3">
            <FormField id="ep-ctx" label={labelOf("context_window", "上下文窗口")} error={fieldErrors.context_window}>
              <Input
                id="ep-ctx"
                value={form.context_window}
                onChange={(e) => patch("context_window", e.target.value)}
                inputMode="numeric"
                placeholder="可选"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="ep-max" label={labelOf("max_output_tokens", "输出上限")} error={fieldErrors.max_output_tokens}>
              <Input
                id="ep-max"
                value={form.max_output_tokens}
                onChange={(e) => patch("max_output_tokens", e.target.value)}
                inputMode="numeric"
                placeholder="可选"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="ep-version" label="模型版本">
              <Input
                id="ep-version"
                value={form.model_version}
                onChange={(e) => patch("model_version", e.target.value)}
                placeholder="可选"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          </div>

          <div className="space-y-1.5">
            <div className="flex h-5 items-center justify-between">
              <Label className="text-[length:var(--text-table)] text-ink-2">多模态能力</Label>
              {modalities ? (
                <Button
                  variant="ghost"
                  className="h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-warn"
                  disabled={!displayColumns}
                  onClick={() => setModalities(null)}
                >
                  清除登记
                </Button>
              ) : (
                <Button
                  variant="ghost"
                  className="h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                  disabled={!displayColumns}
                  onClick={() => setModalities(["text"])}
                >
                  登记为仅文本
                </Button>
              )}
            </div>
            <div className="flex flex-wrap gap-1.5">
              {MODALITIES.map((item) => {
                // 文本固定选中、取消不了：对话模型至少收文本
                const fixed = item.value === "text";
                const checked = fixed || (modalities?.includes(item.value) ?? false);
                return (
                  <button
                    key={item.value}
                    type="button"
                    aria-pressed={checked}
                    disabled={!displayColumns || fixed}
                    onClick={() => toggleModality(item.value)}
                    className={cn(
                      "h-7 rounded-full border px-2.5 text-[length:var(--text-table)] transition",
                      checked ? "border-primary/40 bg-primary/10 text-primary" : "border-border bg-white/60 text-ink-2 hover:bg-white",
                      fixed && "cursor-default",
                    )}
                  >
                    {item.label}
                  </button>
                );
              })}
            </div>
            <p className="text-[length:var(--text-caption)] text-faint">
              {modalities
                ? `已登记：${modalityText(modalities)}。文本固定在，取消不了。`
                : "还没登记，保存时不写入这一项。点一下要加的能力，或登记为仅文本。"}
            </p>
          </div>

          <div className="space-y-1.5">
            <div className="flex h-5 items-center justify-between">
              <Label htmlFor="ep-effort" className="text-[length:var(--text-table)] text-ink-2">
                思考档位
              </Label>
              {effortState === "none" ? (
                <Button
                  variant="ghost"
                  className="h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                  disabled={!displayColumns}
                  onClick={() => {
                    setEffortLevels([]);
                    setEffortText("");
                    setEffortDefault("");
                  }}
                >
                  登记为不提供档位
                </Button>
              ) : (
                <Button
                  variant="ghost"
                  className="h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-warn"
                  disabled={!displayColumns}
                  onClick={() => {
                    setEffortLevels(null);
                    setEffortText("");
                    setEffortDefault("");
                  }}
                >
                  清除登记
                </Button>
              )}
            </div>
            <Input
              id="ep-effort"
              value={effortText}
              onChange={(e) => changeEffortText(e.target.value)}
              disabled={!displayColumns}
              placeholder="low, high, max（留空表示没登记）"
              spellCheck={false}
              aria-invalid={fieldErrors.effort ? true : undefined}
              aria-describedby={fieldErrors.effort ? "ep-effort-error" : "ep-effort-help"}
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
            {fieldErrors.effort ? (
              <p id="ep-effort-error" role="alert" className="text-[length:var(--text-caption)] text-destructive">
                {fieldErrors.effort}
              </p>
            ) : null}
            <p id="ep-effort-help" className="text-[length:var(--text-caption)] text-faint">
              {effortState === "none"
                ? "还没登记，保存时不写入这一项。"
                : effortState === "empty"
                  ? "已登记：这个模型不提供档位。"
                  : `已登记 ${effortLevels?.length ?? 0} 个档位，用逗号分隔，最多 ${MAX_EFFORT_LEVELS} 个。`}
            </p>
          </div>

          <FormField
            id="ep-effort-default"
            label="默认档位"
            error={fieldErrors.effortDefault}
            help="只能从上面填的档位里选；没有档位时选不了。"
          >
            <Select
              value={effortDefault || NO_DEFAULT}
              onValueChange={(value) => setEffortDefault(value === NO_DEFAULT ? "" : value)}
              disabled={!displayColumns || effortState !== "levels"}
            >
              <SelectTrigger
                id="ep-effort-default"
                className="h-9 w-full rounded-ctl font-mono text-[length:var(--text-control)]"
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NO_DEFAULT} className="text-[length:var(--text-control)]">
                  未设
                </SelectItem>
                {(effortLevels ?? []).map((level) => (
                  <SelectItem key={level} value={level} className="font-mono text-[length:var(--text-control)]">
                    {level}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          {!displayColumns ? (
            <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
              登记库还没有多模态与思考档位这三列（endpoints.input_modalities / effort_levels / effort_default），按
              registry-schema.sql 给 endpoints 补上后才能设置。
            </p>
          ) : null}
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={() => void submit()}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
