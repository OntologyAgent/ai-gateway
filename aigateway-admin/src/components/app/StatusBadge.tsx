import { cn } from "@/lib/utils";

export type Tone = "ok" | "pending" | "off" | "danger";

const map: Record<Tone, { label: string; text: string; dot: string }> = {
  ok: { label: "启用", text: "text-ok", dot: "bg-ok shadow-[0_0_0_3px_rgba(44,122,90,.14)]" },
  pending: { label: "待重载", text: "text-warn", dot: "bg-warn shadow-[0_0_0_3px_rgba(169,118,42,.16)]" },
  off: { label: "已停用", text: "text-faint", dot: "bg-off" },
  danger: { label: "异常", text: "text-destructive", dot: "bg-destructive shadow-[0_0_0_3px_rgba(220,38,38,.14)]" },
};

export function StatusBadge({ tone, children }: { tone: Tone; children?: React.ReactNode }) {
  const item = map[tone];
  return (
    <span className={cn("inline-flex items-center gap-2 text-[length:var(--text-table)] whitespace-nowrap", item.text)}>
      <span className={cn("size-1.5 shrink-0 rounded-full", item.dot)} />
      {children ?? item.label}
    </span>
  );
}
