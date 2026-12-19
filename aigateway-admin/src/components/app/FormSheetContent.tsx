import { useRef, type ComponentProps } from "react";
import { SheetContent } from "@/components/ui/sheet";
import { cn } from "@/lib/utils";

/**
 * 表单 Sheet 统一外壳（UI 规范 §3.4）：
 * - 单列表单 460px、复杂表单 640px（内联宽度覆盖 Sheet 默认的 data-[side=right]:w-3/4 / max-w-sm）；
 * - 关闭（Esc/关闭按钮）后把焦点归还打开它的触发元素（不依赖 SheetTrigger）。
 */
export function FormSheetContent({
  size = "single",
  className,
  onOpenAutoFocus,
  onCloseAutoFocus,
  children,
  style,
  ...props
}: ComponentProps<typeof SheetContent> & { size?: "single" | "wide" }) {
  const returnTo = useRef<HTMLElement | null>(null);
  const width = size === "wide" ? "min(640px, 100vw)" : "min(460px, 100vw)";
  return (
    <SheetContent
      side="right"
      className={cn("glass gap-0 border-l border-border p-0", className)}
      style={{ width, maxWidth: "100vw", ...style }}
      onOpenAutoFocus={(event) => {
        onOpenAutoFocus?.(event);
        const active = document.activeElement;
        if (active instanceof HTMLElement && !active.closest('[data-slot="sheet-content"]')) returnTo.current = active;
      }}
      onCloseAutoFocus={(event) => {
        onCloseAutoFocus?.(event);
        event.preventDefault();
        const target = returnTo.current;
        returnTo.current = null;
        if (target && target.isConnected) target.focus();
      }}
      {...props}
    >
      {children}
    </SheetContent>
  );
}
