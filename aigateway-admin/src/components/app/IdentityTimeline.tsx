import { fmtTime } from "@/lib/keys";
import { timelineEventText, timelineSourceText, type TimelineEvent } from "@/lib/identity";

export function IdentityTimeline({ events }: { events: TimelineEvent[] }) {
  if (events.length === 0) {
    return <div className="px-4.5 py-6 text-[length:var(--text-table)] text-faint">暂无活动记录</div>;
  }
  return (
    <ul className="divide-y divide-border/60">
      {events.map((event, index) => (
        <li key={(event.change_id ?? event.request_id ?? event.event ?? "event") + index} className="flex items-start gap-3 px-4.5 py-2.5">
          <span className="mt-0.5 w-[52px] shrink-0 rounded-[5px] border border-border/70 px-1.5 text-center text-[length:var(--text-caption)] text-muted-foreground">
            {timelineSourceText(event.source)}
          </span>
          <div className="min-w-0 flex-1">
            <div className="truncate text-[length:var(--text-table)] text-ink-2" title={timelineEventText(event)}>
              {timelineEventText(event)}
            </div>
            <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">
              {fmtTime(event.ts)}
              {event.actor ? " · " + event.actor : ""}
              {event.result ? " · " + event.result : ""}
            </div>
          </div>
        </li>
      ))}
    </ul>
  );
}
