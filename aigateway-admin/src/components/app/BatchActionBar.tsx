import { Button } from "@/components/ui/button";

export type BatchAction = {
  label: string;
  onClick: () => void;
  tone?: "default" | "warn";
};

/** 列表批量选择后出现的操作条：显示已选数量、批量动作与取消选择。 */
export function BatchActionBar({
  count,
  actions,
  onClear,
}: {
  count: number;
  actions: BatchAction[];
  onClear: () => void;
}) {
  if (count <= 0) return null;
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2 rounded-ctl border border-primary/25 bg-primary/5 px-3 py-2 text-[length:var(--text-table)]">
      <span className="text-ink-2">已选 {count} 项</span>
      {actions.map((action) => (
        <Button
          key={action.label}
          variant="ghost"
          className={action.tone === "warn" ? "h-7 px-2 text-warn" : "h-7 px-2 text-primary"}
          onClick={action.onClick}
        >
          {action.label}
        </Button>
      ))}
      <Button variant="ghost" className="ml-auto h-7 px-2 text-muted-foreground" onClick={onClear}>
        取消选择
      </Button>
    </div>
  );
}
