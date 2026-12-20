import { useEffect, useState } from "react";
import { fetchUsageAggregate } from "@/lib/usage";
import { usageTrendSeries, type TrendPoint } from "@/lib/identity";

type TrendKind = "user" | "team" | "project" | "agent" | "customer" | "key";

/** 实体近 7 天调用趋势迷你条：只读 usage_daily 按天聚合，自己按实体维度过滤。 */
export function EntityUsageTrend({ kind, id }: { kind: TrendKind; id: string }) {
  const [points, setPoints] = useState<TrendPoint[] | null>(null);
  const [total, setTotal] = useState(0);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setPoints(null);
    setError(null);
    const filters =
      kind === "user" ? { user: id }
        : kind === "team" ? { team: id }
          : kind === "agent" ? { agent: id }
            : kind === "customer" ? { customer: id }
              : kind === "key" ? { key: id }
                : { project: id };
    fetchUsageAggregate({ windowDays: 7, groupBy: "day", limit: 7, filters })
      .then((payload) => {
        if (!alive) return;
        setPoints(usageTrendSeries(payload.rows));
        setTotal(payload.totals.calls);
      })
      .catch((e: Error) => alive && setError(e.message));
    return () => {
      alive = false;
    };
  }, [kind, id]);

  return (
    <div className="glass mt-4 rounded-card px-4.5 py-3.5">
      <div className="mb-2 flex items-center justify-between gap-2">
        <span className="text-[length:var(--text-section-title)] font-medium">近 7 天调用趋势</span>
        <span className="font-mono text-[length:var(--text-table)] text-muted-foreground">
          {points === null ? "…" : total + " 次"}
        </span>
      </div>
      {error ? (
        <div className="text-[length:var(--text-table)] text-faint">趋势算不出来：{error}</div>
      ) : points === null ? (
        <div className="text-[length:var(--text-table)] text-faint">正在读取用量日汇总…</div>
      ) : points.length === 0 ? (
        <div className="text-[length:var(--text-table)] text-faint">近 7 天没有调用记录</div>
      ) : (
        <div className="flex h-16 items-end gap-1.5">
          {points.map((point) => (
            <div key={point.day} className="flex h-full min-w-0 flex-1 flex-col justify-end" title={`${point.day} · ${point.calls} 次`}>
              <div
                className="w-full rounded-sm bg-primary/70"
                style={{ height: Math.max(point.percent, point.calls > 0 ? 4 : 0) + "%" }}
              />
              <span className="mt-1 truncate text-center font-mono text-[length:var(--text-caption)] text-faint">
                {point.day.slice(5)}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
