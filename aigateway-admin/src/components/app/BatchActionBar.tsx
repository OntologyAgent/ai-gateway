import { Button } from "@/components/ui/button";

export type BatchAction = {
  label: string;
  onClick: () => void;
  tone?: "default" | "warn";
  disabled?: boolean;
  title?: string;
};

/** 列表批量选择后出现的操作条：显示已选数量、批量动作与取消选择。 */
export function BatchActionBar({
  count,
  summary,
  actions,
  onClear,
  note,
}: {
  count: number;
  summary?: string;
  actions: BatchAction[];
  onClear: () => void;
  note?: string;
}) {
  if (count <= 0) return null;
  return (
    <div className="mb-3 flex flex-wrap items-center gap-2 rounded-ctl border border-primary/25 bg-primary/5 px-3 py-2 text-[length:var(--text-table)]">
      {summary ? <span className="text-ink-2">{summary}</span> : <span className="text-ink-2">已选 {count} 项</span>}
      {actions.map((action) => (
        <Button
          key={action.label}
          variant="ghost"
          className={action.tone === "warn" ? "h-7 px-2 text-warn" : "h-7 px-2 text-primary"}
          onClick={action.onClick}
          disabled={action.disabled}
          title={action.title}
        >
          {action.label}
        </Button>
      ))}
      {note ? <span className="text-[length:var(--text-caption)] text-warn">{note}</span> : null}
      <Button variant="ghost" className="ml-auto h-7 px-2 text-muted-foreground" onClick={onClear}>
        取消选择
      </Button>
    </div>
  );
}
