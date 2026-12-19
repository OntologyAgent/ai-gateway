import { cn } from "@/lib/utils";

export function MetricCard({
  label,
  value,
  hint,
  tone = "neutral",
}: {
  label: string;
  value: string;
  hint: string;
  tone?: "neutral" | "warn";
}) {
  return (
    <div className="glass rounded-card px-4 py-4">
      <span className="block text-[length:var(--text-table)] text-muted-foreground">{label}</span>
      <b
        className={cn(
          "mt-2 mb-1.5 block text-[27px] leading-none font-semibold tracking-tight tabular-nums",
          tone === "warn" ? "text-warn" : "text-foreground",
        )}
      >
        {value}
      </b>
      <i className="text-[length:var(--text-caption)] font-normal not-italic text-faint">{hint}</i>
    </div>
  );
}
