import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";

/** A2UI 1.0 的一小份渲染器：只认目录 aigw.chat 里的七个组件，别的什么都不画。 */
export type A2uiComponent = { id: string; component: string; [key: string]: unknown };

export type A2uiState = {
  surfaceId: string | null;
  components: Record<string, A2uiComponent>;
  data: Record<string, unknown>;
};

export const emptySurface: A2uiState = { surfaceId: null, components: {}, data: {} };

/** 把一条 A2UI 信封并进本地状态。认不出的消息原样忽略（协议允许扩展）。 */
export function applyA2ui(state: A2uiState, message: Record<string, unknown>): A2uiState {
  const create = message.createSurface as { surfaceId?: string; components?: A2uiComponent[] } | undefined;
  if (create?.surfaceId) {
    const components: Record<string, A2uiComponent> = {};
    for (const item of create.components ?? []) components[item.id] = item;
    return { surfaceId: create.surfaceId, components, data: {} };
  }
  const update = message.updateComponents as { components?: A2uiComponent[] } | undefined;
  if (update?.components) {
    const components = { ...state.components };
    for (const item of update.components) components[item.id] = item;
    return { ...state, components };
  }
  const data = message.updateDataModel as { value?: Record<string, unknown> } | undefined;
  if (data?.value) {
    return { ...state, data: { ...state.data, ...data.value } };
  }
  return state;
}

type FormField = { name: string; label: string; placeholder?: string; required?: boolean; value?: string; type?: string; options?: { value: string; label: string }[]; help?: string };

/** 渲染一块面。root 是 Column，children 是组件 id 列表。 */
export function A2uiSurface({
  state,
  onAction,
}: {
  state: A2uiState;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
}) {
  const root = state.components["root"];
  if (!root) return null;
  const children = (root.children as string[] | undefined) ?? [];
  return (
    <div className="space-y-2.5">
      {children.map((id) => {
        const item = state.components[id];
        return item ? <A2uiNode key={id} item={item} onAction={onAction} /> : null;
      })}
    </div>
  );
}

function A2uiNode({
  item,
  onAction,
}: {
  item: A2uiComponent;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
}) {
  switch (item.component) {
    case "Text":
      return (
        <p className={cn("text-[length:var(--text-page-desc)] leading-relaxed", item.tone === "warn" ? "text-warn" : "text-ink-2")}>
          {String(item.text ?? "")}
        </p>
      );
    case "Table":
      return <A2uiTable item={item} />;
    case "BarChart":
      return <A2uiBarChart item={item} />;
    case "Form":
      return <A2uiForm item={item} onAction={onAction} />;
    case "Button":
      return (
        <Button
          size="sm"
          className="h-7.5 rounded-ctl text-[length:var(--text-section-title)]"
          onClick={() => onAction(String(item.action ?? ""), {}, {})}
        >
          {String(item.label ?? "执行")}
        </Button>
      );
    case "Column":
      // 嵌套的 Column 这一版不展开：根 Column 的 children 由 A2uiSurface 渲染。
      return null;
    default:
      return null;
  }
}

function A2uiTable({ item }: { item: A2uiComponent }) {
  const columns = (item.columns as string[] | undefined) ?? [];
  const rows = (item.rows as string[][] | undefined) ?? [];
  return (
    <div className="overflow-hidden rounded-ctl border border-border bg-white/80">
      {item.title ? <div className="border-b border-border/60 px-3 py-2 text-[length:var(--text-table)] font-medium">{String(item.title)}</div> : null}
      <div className="overflow-x-auto">
        <table className="w-full text-left text-[length:var(--text-table)]">
          <thead>
            <tr className="text-faint">
              {columns.map((column) => (
                <th key={column} className="whitespace-nowrap px-2.5 py-1.5 font-normal">
                  {column}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 ? (
              <tr>
                <td className="px-2.5 py-2 text-faint" colSpan={Math.max(1, columns.length)}>
                  没有数据
                </td>
              </tr>
            ) : (
              rows.map((row, index) => (
                <tr key={index} className="border-t border-border/40">
                  {row.map((cell, cellIndex) => (
                    <td key={cellIndex} className="whitespace-nowrap px-2.5 py-1.5 font-mono text-[length:var(--text-mono)]">
                      {cell}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {item.truncated ? <div className="border-t border-border/40 px-2.5 py-1 text-[length:var(--text-caption)] text-faint">已截断</div> : null}
    </div>
  );
}

function A2uiBarChart({ item }: { item: A2uiComponent }) {
  const series = (item.series as { label: string; value: number }[] | undefined) ?? [];
  const max = Math.max(1, ...series.map((point) => Number(point.value) || 0));
  return (
    <div className="rounded-ctl border border-border bg-white/80 p-2.5">
      {item.title ? <div className="mb-1.5 text-[length:var(--text-table)] font-medium">{String(item.title)}</div> : null}
      {series.length === 0 ? <div className="text-[length:var(--text-table)] text-faint">没有数据</div> : null}
      <div className="space-y-1">
        {series.map((point) => (
          <div key={point.label} className="flex items-center gap-2">
            <span className="w-[92px] shrink-0 truncate font-mono text-[length:var(--text-caption)] text-faint" title={point.label}>
              {point.label}
            </span>
            <span className="h-2.5 rounded-sm bg-primary/70" style={{ width: Math.max(2, (Number(point.value) / max) * 100) + "%" }} />
            <span className="shrink-0 text-[length:var(--text-caption)] tabular-nums text-ink-2">
              {point.value}
              {item.unit ? String(item.unit) : ""}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}

function A2uiForm({
  item,
  onAction,
}: {
  item: A2uiComponent;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
}) {
  const fields = (item.fields as FormField[] | undefined) ?? [];
  // 预填：服务端按库现状给出的 value 必须出现在表单里，否则「整行替换」会拿空值把字段清掉
  const [values, setValues] = useState<Record<string, string>>(() => {
    const initial: Record<string, string> = {};
    for (const field of fields) {
      if (field.value !== undefined && field.value !== null) initial[field.name] = String(field.value);
    }
    return initial;
  });
  const [error, setError] = useState<string | null>(null);

  const submit = () => {
    for (const field of fields) {
      if (field.required !== false && !String(values[field.name] ?? "").trim()) {
        setError("「" + field.label + "」不能空");
        return;
      }
    }
    setError(null);
    const submitted = { ...values };
    onAction(String(item.action ?? ""), submitted, (item.defaults as Record<string, string> | undefined) ?? {});
    // 密码框提交后立刻清空，别把明文留在面板状态里
    const cleared = { ...values };
    for (const field of fields) {
      if (field.type === "password") cleared[field.name] = "";
    }
    setValues(cleared);
  };

  return (
    <div className="space-y-2 rounded-ctl border border-border bg-white/85 p-3" data-testid="a2ui-form">
      {item.title ? <div className="text-[length:var(--text-section-title)] font-medium">{String(item.title)}</div> : null}
      {item.description ? <p className="text-[length:var(--text-table)] text-faint">{String(item.description)}</p> : null}
      {fields.map((field) => {
        const value = values[field.name] ?? "";
        const set = (next: string) => setValues((current) => ({ ...current, [field.name]: next }));
        return (
          <label key={field.name} className="block space-y-1">
            <span className="text-[length:var(--text-table)] text-ink-2">{field.label}</span>
            {field.type === "select" && field.options ? (
              <select
                id={"a2ui-" + field.name}
                value={value}
                onChange={(event) => set(event.target.value)}
                className="h-8 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
              >
                {field.options.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            ) : field.type === "textarea" ? (
              <Textarea
                id={"a2ui-" + field.name}
                value={value}
                placeholder={field.placeholder}
                onChange={(event) => set(event.target.value)}
                rows={8}
                spellCheck={false}
                className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
              />
            ) : field.type === "checkbox" ? (
              <button
                type="button"
                id={"a2ui-" + field.name}
                aria-pressed={value === "true"}
                onClick={() => set(value === "true" ? "false" : "true")}
                className="flex h-8 items-center gap-2 rounded-ctl border border-border bg-white px-2.5 text-[length:var(--text-section-title)]"
              >
                <span
                  className={"size-3.5 rounded-[4px] border " + (value === "true" ? "border-primary bg-primary" : "border-border bg-white")}
                />
                {value === "true" ? "是" : "否"}
              </button>
            ) : field.type === "datetime" ? (
              <DateTimePicker
                id={"a2ui-" + field.name}
                value={value}
                onChange={set}
                placeholder={field.placeholder || "选择日期时间"}
                clearable={field.required === false}
              />
            ) : (
              <Input
                id={"a2ui-" + field.name}
                type={field.type === "password" ? "password" : undefined}
                autoComplete={field.type === "password" ? "new-password" : undefined}
                value={value}
                placeholder={field.placeholder}
                onChange={(event) => set(event.target.value)}
                className="h-8 rounded-ctl text-[length:var(--text-control)]"
              />
            )}
            {field.help ? <span className="text-[length:var(--text-caption)] text-faint">{field.help}</span> : null}
          </label>
        );
      })}
      {error ? <p className="text-[length:var(--text-table)] text-warn">{error}</p> : null}
      <Button size="sm" className="h-7.5 rounded-ctl text-[length:var(--text-section-title)]" onClick={submit}>
        {String(item.submitLabel ?? "出变更计划")}
      </Button>
    </div>
  );
}
