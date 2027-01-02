import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import {
  applyA2ui,
  buildA2uiTree,
  emptySurface,
  type A2uiComponent,
  type A2uiState,
  type A2uiTreeNode,
} from "@/lib/a2ui";

export { applyA2ui, emptySurface };
export type { A2uiComponent, A2uiState };

/** A2UI 1.0 的一小份渲染器：只认目录 aigw.chat 里的七个组件，别的什么都不画。 */

type FormField = { name: string; label: string; placeholder?: string; required?: boolean; value?: string; type?: string; options?: { value: string; label: string }[]; help?: string };

/** 渲染一块面。root 是 Column，children 是组件 id 列表；嵌套 Column 逐层展开（有深度与环保护）。 */
export function A2uiSurface({
  state,
  onAction,
  errors,
}: {
  state: A2uiState;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
  /** #237：服务端校验返回的逐字段错误（字段名 → 可读原因），显示在对应控件下方。 */
  errors?: Record<string, string>;
}) {
  const tree = buildA2uiTree(state);
  if (!tree || tree.item.component !== "Column") return null;
  return (
    <div className="space-y-2.5">
      {tree.children.map((node) => (
        <A2uiNode key={node.id} node={node} onAction={onAction} errors={errors} />
      ))}
    </div>
  );
}

function A2uiNode({
  node,
  onAction,
  errors,
}: {
  node: A2uiTreeNode;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
  errors?: Record<string, string>;
}) {
  const item = node.item;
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
      return <A2uiForm item={item} onAction={onAction} errors={errors} />;
    case "TextField":
      return <A2uiTextField item={item} />;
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
      return (
        <div className="space-y-2">
          {node.children.map((child) => (
            <A2uiNode key={child.id} node={child} onAction={onAction} errors={errors} />
          ))}
        </div>
      );
    default:
      return null;
  }
}

function A2uiTextField({ item }: { item: A2uiComponent }) {
  const [value, setValue] = useState(() => String(item.value ?? ""));
  const label = String(item.label ?? "");
  return (
    <label className="block space-y-1">
      {label ? (
        <span className="text-[length:var(--text-table)] text-ink-2">
          {label}
          {item.required ? " *" : ""}
        </span>
      ) : null}
      <Input
        value={value}
        placeholder={typeof item.placeholder === "string" ? item.placeholder : undefined}
        onChange={(event) => setValue(event.target.value)}
        className="h-8 rounded-ctl text-[length:var(--text-control)]"
      />
    </label>
  );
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
                  {row.map((cell, cellIndex) => {
                    // #247：备注列值不截断下发，展示时限制最大宽度并单行省略，悬浮显示全文
                    const isNote = columns[cellIndex] === "备注";
                    return (
                      <td
                        key={cellIndex}
                        className={
                          isNote
                            ? "max-w-[240px] truncate whitespace-nowrap px-2.5 py-1.5 font-mono text-[length:var(--text-mono)]"
                            : "whitespace-nowrap px-2.5 py-1.5 font-mono text-[length:var(--text-mono)]"
                        }
                        title={isNote ? cell : undefined}
                      >
                        {cell}
                      </td>
                    );
                  })}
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
      {item.truncated ? (
        <div className="mt-1.5 border-t border-border/40 pt-1 text-[length:var(--text-caption)] text-faint">已截断</div>
      ) : null}
    </div>
  );
}

function A2uiForm({
  item,
  onAction,
  errors,
}: {
  item: A2uiComponent;
  onAction: (name: string, values: Record<string, string>, defaults: Record<string, string>) => void;
  errors?: Record<string, string>;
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
  const fieldErrors = errors ?? {};

  const submit = () => {
    // #237：完整字段校验交给服务端 /api/forms/validate（由 AgentPanel 拦截），
    // 这里只把当前值连同 defaults 交出去；校验失败按 errors[field] 回填并停在表单。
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
        const fieldError = fieldErrors[field.name];
        return (
          <label key={field.name} className="block space-y-1">
            <span className="text-[length:var(--text-table)] text-ink-2">{field.label}</span>
            {field.type === "select" && field.options ? (
              <select
                id={"a2ui-" + field.name}
                value={value}
                onChange={(event) => set(event.target.value)}
                aria-invalid={fieldError ? true : undefined}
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
                aria-invalid={fieldError ? true : undefined}
                className="rounded-ctl font-mono text-[length:var(--text-control)] leading-relaxed"
              />
            ) : field.type === "checkbox" ? (
              <button
                type="button"
                id={"a2ui-" + field.name}
                aria-pressed={value === "true"}
                aria-invalid={fieldError ? true : undefined}
                onClick={() => set(value === "true" ? "false" : "true")}
                className="flex h-8 items-center gap-2 rounded-ctl border border-border bg-white px-2.5 text-[length:var(--text-section-title)]"
              >
                <span
                  className={"size-3.5 rounded-mark border " + (value === "true" ? "border-primary bg-primary" : "border-border bg-white")}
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
                aria-invalid={fieldError ? true : undefined}
                className="h-8 rounded-ctl text-[length:var(--text-control)]"
              />
            )}
            {fieldError ? (
              <span role="alert" className="block text-[length:var(--text-caption)] text-destructive">
                {fieldError}
              </span>
            ) : field.help ? (
              <span className="text-[length:var(--text-caption)] text-faint">{field.help}</span>
            ) : null}
          </label>
        );
      })}
      <Button size="sm" className="h-7.5 rounded-ctl text-[length:var(--text-section-title)]" onClick={submit}>
        {String(item.submitLabel ?? "出变更计划")}
      </Button>
    </div>
  );
}
