import type { ReactNode } from "react";
import { AlertTriangle, Loader2, Lock, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export type TableStateKind = "loading" | "empty" | "error" | "forbidden";

/**
 * 表格/数据列表统一状态块（UI 规范 §3.1 / §4）：加载、空、错误（带重试）、无权限。
 * 页面只传文案与动作，不再各自手写容器样式与四态。
 */
export function TableState({
  kind,
  title,
  description,
  detail,
  onRetry,
  retryLabel = "重试",
  action,
  compact = false,
  className,
}: {
  kind: TableStateKind;
  title?: ReactNode;
  description?: ReactNode;
  detail?: ReactNode;
  onRetry?: () => void;
  retryLabel?: string;
  action?: ReactNode;
  compact?: boolean;
  className?: string;
}) {
  if (kind === "loading") {
    return (
      <div
        className={cn(
          "flex items-center justify-center gap-2 text-[length:var(--text-page-desc)] text-muted-foreground",
          compact ? "py-8" : "py-16",
          className,
        )}
      >
        <Loader2 animated={false} className="size-4 animate-spin" /> {title ?? "加载中…"}
      </div>
    );
  }
  if (kind === "empty") {
    return (
      <div
        className={cn(
          "px-6 text-center text-[length:var(--text-page-desc)] text-muted-foreground",
          compact ? "py-8" : "py-16",
          className,
        )}
      >
        <div>{title ?? "暂无数据"}</div>
        {description ? <p className="mt-1.5 text-[length:var(--text-section-title)]">{description}</p> : null}
        {action ? <div className="mt-3 flex justify-center">{action}</div> : null}
      </div>
    );
  }
  if (kind === "forbidden") {
    return (
      <div className={cn("px-6 text-center", compact ? "py-8" : "py-16", className)}>
        <div className="flex items-center justify-center gap-1.5 text-[length:var(--text-body)] font-medium text-ink-2">
          <Lock className="size-4" /> {title ?? "无权限查看"}
        </div>
        {description ? (
          <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">{description}</p>
        ) : null}
        {action ? <div className="mt-3 flex justify-center">{action}</div> : null}
      </div>
    );
  }
  return (
    <div className={cn("px-6 text-center", compact ? "py-6" : "py-16", className)}>
      <div className="flex items-center justify-center gap-1.5 text-[length:var(--text-body)] font-medium text-destructive">
        <AlertTriangle className="size-4" /> {title ?? "读取失败"}
      </div>
      {description ? (
        <p className="mt-1.5 text-[length:var(--text-section-title)] text-muted-foreground">{description}</p>
      ) : null}
      {detail ? (
        <small className="mt-0.5 block font-mono text-[length:var(--text-caption)] text-faint">{detail}</small>
      ) : null}
      {onRetry ? (
        <Button variant="outline" className="mt-3 h-7.5" onClick={onRetry}>
          <RefreshCw className="mr-1.5 size-3.5" /> {retryLabel}
        </Button>
      ) : null}
    </div>
  );
}
