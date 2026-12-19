import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";

/**
 * 表格统一分页条（UI 规范 §3.1）：总数范围 + 上一页/下一页；每页条数选择器由调用方作为 children 传入。
 */
export function TablePagination({
  total,
  offset,
  limit,
  disabled = false,
  onChange,
  children,
}: {
  total: number;
  offset: number;
  limit: number;
  disabled?: boolean;
  onChange: (nextOffset: number) => void;
  children?: ReactNode;
}) {
  const last = Math.min(offset + limit, total);
  return (
    <div className="mt-3 flex items-center gap-3 text-[length:var(--text-table)] text-muted-foreground">
      <span>
        第 {total === 0 ? 0 : offset + 1}–{last} 条，共 {total} 条
      </span>
      <div className="ml-auto flex items-center gap-2">
        {children}
        <Button
          variant="outline"
          className="h-7.5"
          disabled={disabled || offset === 0}
          onClick={() => onChange(Math.max(0, offset - limit))}
        >
          上一页
        </Button>
        <Button
          variant="outline"
          className="h-7.5"
          disabled={disabled || last >= total}
          onClick={() => onChange(offset + limit)}
        >
          下一页
        </Button>
      </div>
    </div>
  );
}
