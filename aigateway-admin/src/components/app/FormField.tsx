import { cloneElement, isValidElement, type ReactElement, type ReactNode } from "react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { DatePicker } from "@/components/ui/date-picker";
import { cn } from "@/lib/utils";

/**
 * 表单字段统一外壳（UI 规范 §3.3）：标签、必填标识、帮助文案、字段级错误。
 * 单元素表单控件（原生 input/select/textarea、Input、Textarea）会自动注入
 * id / aria-invalid / aria-describedby / aria-required；包装容器不注入，避免 id 重复。
 */
export function FormField({
  id,
  label,
  required = false,
  help,
  error,
  children,
  className,
}: {
  id?: string;
  label: ReactNode;
  required?: boolean;
  help?: ReactNode;
  error?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const childProps = isValidElement(children) ? (children.props as { id?: string }) : null;
  const controlId = id ?? childProps?.id;
  const errorId = controlId ? `${controlId}-error` : undefined;
  const helpId = controlId ? `${controlId}-help` : undefined;
  const describedBy = error ? errorId : help ? helpId : undefined;
  // 控件类型看元素自身（children.type）并直接比较组件引用：不能看 props.type（Input/Textarea 通常不传 type），
  // 也不能看函数名（生产构建会压缩名字）
  const childType = isValidElement(children) ? (children.type as unknown) : null;
  const isDomControl = typeof childType === "string" && ["input", "textarea", "select"].includes(childType);
  const isWrappedControl = childType === Input || childType === Textarea || childType === DateTimePicker || childType === DatePicker;
  let control: ReactNode = children;
  if (isValidElement(children) && (isDomControl || isWrappedControl)) {
    const extra: Record<string, unknown> = {
      "aria-invalid": error ? true : undefined,
      "aria-describedby": describedBy,
      "aria-required": required || undefined,
    };
    if (controlId && !childProps?.id) extra.id = controlId;
    control = cloneElement(children as ReactElement<Record<string, unknown>>, extra);
  }
  return (
    <div className={cn("space-y-1.5", className)} data-invalid={error ? "true" : undefined}>
      <Label htmlFor={controlId} className="text-[length:var(--text-table)] text-ink-2">
        {label}
        {required ? (
          <>
            <span className="ml-0.5 text-destructive" aria-hidden="true">*</span>
            <span className="sr-only">（必填）</span>
          </>
        ) : null}
      </Label>
      {control}
      {error ? (
        <p id={errorId} role="alert" className="text-[length:var(--text-caption)] text-destructive">
          {error}
        </p>
      ) : help ? (
        <p id={helpId} className="text-[length:var(--text-caption)] text-muted-foreground">
          {help}
        </p>
      ) : null}
    </div>
  );
}
