import { useEffect, useState, type ReactNode } from "react";
import { RotateCcw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { TableState } from "@/components/app/TableState";
import { TablePagination } from "@/components/app/TablePagination";
import {
  fetchUsageEvents,
  fetchUsageFacets,
  type UsageEvent,
  type UsageEventPage,
  type UsageFacets,
} from "@/lib/usage";
import { cn } from "@/lib/utils";
import { keyTypeText } from "@/lib/keys";

const ALL = "all";
const RANGES = [
  { hours: 1, label: "近 1 小时" },
  { hours: 24, label: "近 24 小时" },
  { hours: 168, label: "近 7 天" },
  { hours: 720, label: "近 30 天" },
];
const PAGE_SIZES = [10, 20, 50];
const selectClass = "h-8 rounded-ctl text-[length:var(--text-section-title)]";

function clock(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleTimeString("zh-CN", { hour12: false });
}

function StatusCell({ code }: { code: number | null }) {
  if (code === null) return <span className="text-faint">—</span>;
  const tone = code >= 500 ? "text-destructive" : code >= 400 ? "text-warn" : "text-ok";
  return <span className={cn("font-mono text-[length:var(--text-section-title)] font-medium tabular-nums", tone)}>{code}</span>;
}

function ProbeBadge({ probe }: { probe: UsageEvent["circuit_probe"] }) {
  if (probe === "recovered") {
    return <span className="inline-flex items-center rounded-ctl bg-ok/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-ok">半开探测·已恢复</span>;
  }
  if (probe === "unrecovered") {
    return <span className="inline-flex items-center rounded-ctl bg-warn/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-warn">半开探测·成功未恢复</span>;
  }
  if (probe === "reopened") {
    return <span className="inline-flex items-center rounded-ctl bg-destructive/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-destructive">半开探测·再熔断</span>;
  }
  return null;
}

const SOURCE_LABEL: Record<string, string> = { key: "密钥", request: "请求" };

/** #98/#280：项目 / 应用 / 工具归属与来源；空值「—」，来源为空不显示来源标签；
 * key_project_id 非空且与有效项目不同时追加后缀。 */
function attributionText(event: UsageEvent): string {
  const parts = [
    { label: "项目", value: event.project_id, source: event.project_source },
    { label: "应用", value: event.application_id, source: event.application_source },
    { label: "工具", value: event.tool_id, source: event.tool_source },
  ];
  const texts = parts.map((part) => {
    const source = part.source ? SOURCE_LABEL[part.source] : "";
    return `${part.label} ${part.value ?? "—"}${source ? `（${source}）` : ""}`;
  });
  if (event.key_project_id && event.key_project_id !== event.project_id) {
    texts[0] += ` · 密钥项目 ${event.key_project_id}`;
  }
  return texts.join(" · ");
}

/** #280：组织 / 主体第二行：有归属类别显示中文，否则回退既有 subject_kind · subject_id。 */
function subjectText(event: UsageEvent): string {
  if (event.key_type) return keyTypeText(event.key_type);
  return `${event.subject_kind ? event.subject_kind + " · " : ""}${event.subject_id ?? "—"}`;
}

function Filter({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
      <span className="shrink-0">{label}</span>
      {children}
    </div>
  );
}

function Pick({ label, value, onChange, items }: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  items: { id: string | number; total: number }[];
}) {
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger aria-label={label} className={selectClass}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>全部</SelectItem>
        {items.map((item) => (
          <SelectItem key={item.id} value={String(item.id)}>
            <span className="font-mono">{item.id}</span>
            <span className="ml-2 text-faint">{item.total}</span>
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

/** M5.1 用量事件检索 + M9.2 访问审计：谁、用哪把密钥、调什么模型、多少令牌、结果如何。 */
export function UsageEvents() {
  const [facets, setFacets] = useState<UsageFacets | null>(null);
  const [hours, setHours] = useState(24);
  const [org, setOrg] = useState(ALL);
  const [model, setModel] = useState(ALL);
  const [key, setKey] = useState(ALL);
  const [status, setStatus] = useState(ALL);
  const [project, setProject] = useState("");
  const [requestId, setRequestId] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [pageSize, setPageSize] = useState(20);
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<UsageEventPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    fetchUsageFacets()
      .then((data) => alive && setFacets(data))
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    fetchUsageEvents({
      hours,
      org: org === ALL ? undefined : org,
      model: model === ALL ? undefined : model,
      key: key === ALL ? undefined : key,
      status: status === ALL ? undefined : status,
      project: project.trim() || undefined,
      requestId: requestId.trim() || undefined,
      from: from || undefined,
      to: to || undefined,
      limit: pageSize,
      offset,
    })
      .then((data) => {
        if (!alive) return;
        setPage(data);
        setError(null);
      })
      .catch((e: Error) => alive && setError(e.message))
      .finally(() => alive && setLoading(false));
    return () => {
      alive = false;
    };
  }, [hours, org, model, key, status, project, requestId, from, to, pageSize, offset]);

  const total = page?.total ?? 0;

  const reset = () => {
    setHours(24);
    setOrg(ALL);
    setModel(ALL);
    setKey(ALL);
    setStatus(ALL);
    setProject("");
    setRequestId("");
    setFrom("");
    setTo("");
    setPageSize(20);
    setOffset(0);
  };

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">用量事件</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            每次调用一行：谁、用哪把密钥、调什么模型、多少令牌、结果如何。只有归属与计量，不含任何请求内容。
          </p>
        </div>
        <div className="ml-auto flex gap-2">
          <Button variant="outline" className="h-8.5" onClick={reset}>
            <RotateCcw className="mr-1.5 size-3.5" /> 重置筛选
          </Button>
        </div>
      </div>

      <div className="glass mb-4 flex flex-wrap items-center gap-x-4 gap-y-2.5 rounded-card px-4.5 py-3">
        <Filter label="时间范围">
          <Select value={String(hours)} onValueChange={(v) => { setHours(Number(v)); setOffset(0); }}>
            <SelectTrigger aria-label="时间范围" className={selectClass}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {RANGES.map((range) => (
                <SelectItem key={range.hours} value={String(range.hours)}>{range.label}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Filter>
        <Filter label="组织">
          <Pick label="组织" value={org} onChange={(v) => { setOrg(v); setOffset(0); }} items={facets?.orgs ?? []} />
        </Filter>
        <Filter label="模型">
          <Pick label="模型" value={model} onChange={(v) => { setModel(v); setOffset(0); }} items={facets?.models ?? []} />
        </Filter>
        <Filter label="密钥">
          <Pick label="密钥" value={key} onChange={(v) => { setKey(v); setOffset(0); }} items={facets?.keys ?? []} />
        </Filter>
        <Filter label="状态">
          <Select value={status} onValueChange={(v) => { setStatus(v); setOffset(0); }}>
            <SelectTrigger aria-label="状态" className={selectClass}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>全部</SelectItem>
              <SelectItem value="2xx">2xx 成功</SelectItem>
              <SelectItem value="4xx">4xx 被拒</SelectItem>
              <SelectItem value="5xx">5xx 失败</SelectItem>
              {(facets?.statuses ?? []).map((item) => (
                <SelectItem key={item.code} value={String(item.code)}>
                  <span className="font-mono">{item.code}</span>
                  <span className="ml-2 text-faint">{item.total}</span>
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Filter>
        <Filter label="项目">
          <Input
            aria-label="项目"
            value={project}
            onChange={(e) => { setProject(e.target.value); setOffset(0); }}
            placeholder="全部"
            className="h-8 w-[120px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
        </Filter>
        <Filter label="请求编号">
          <Input
            aria-label="请求编号"
            value={requestId}
            onChange={(e) => { setRequestId(e.target.value); setOffset(0); }}
            placeholder="全部"
            className="h-8 w-[150px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
        </Filter>
        <Filter label="日期范围">
          <div className="flex items-center gap-1.5">
            <div className="w-[168px] [&_[data-slot=date-time-picker]]:h-8">
              <DateTimePicker
                id="usage-events-from"
                value={from}
                onChange={(value) => { setFrom(value); setOffset(0); }}
                placeholder="起始时间"
                clearable
              />
            </div>
            <span className="text-faint">至</span>
            <div className="w-[168px] [&_[data-slot=date-time-picker]]:h-8">
              <DateTimePicker
                id="usage-events-to"
                value={to}
                onChange={(value) => { setTo(value); setOffset(0); }}
                placeholder="结束时间"
                clearable
              />
            </div>
          </div>
        </Filter>
      </div>

      <div className="mb-3 flex items-center gap-4 text-[length:var(--text-section-title)] text-muted-foreground">
        {error ? (
          <span className="text-destructive">读取失败：{error}</span>
        ) : (
          <>
            <span>
              共 <b className="font-mono tabular-nums text-foreground">{total}</b> 条
            </span>
            <span className="text-destructive">5xx {page?.failed ?? "—"}</span>
            <span className="text-warn">4xx {page?.rejected ?? "—"}</span>
            <span>
              输入 <b className="font-mono tabular-nums text-foreground">{page?.tokens_in ?? "—"}</b> / 输出{" "}
              <b className="font-mono tabular-nums text-foreground">{page?.tokens_out ?? "—"}</b> 令牌
            </span>
          </>
        )}
      </div>

      <div className="glass overflow-hidden rounded-card">
        {loading && !page ? (
          <TableState kind="loading" title="读取中…" />
        ) : !page || page.rows.length === 0 ? (
          <TableState kind="empty" title="这个条件下没有调用记录。" />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 px-4.5">时间</TableHead>
                <TableHead>组织 / 主体</TableHead>
                <TableHead className="w-[150px]">归属（来源）</TableHead>
                <TableHead>密钥</TableHead>
                <TableHead>模型</TableHead>
                <TableHead className="w-[56px]">状态</TableHead>
                <TableHead className="w-[132px]">令牌 入 → 出</TableHead>
                <TableHead className="w-[96px]">MCP 调用 / 轮数</TableHead>
                <TableHead className="w-[128px]">上游尝试</TableHead>
                <TableHead className="w-[84px] pr-4.5 text-right">耗时</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {page.rows.map((event: UsageEvent) => (
                <TableRow key={event.request_id} className="border-border/60 hover:bg-white/60">
                  <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2" title={event.ts}>
                    {clock(event.ts)}
                  </TableCell>
                  <TableCell className="py-2.5">
                    <div className="truncate font-mono text-[length:var(--text-mono)] text-ink-2" title={event.org_id ?? ""}>{event.org_id ?? "—"}</div>
                    <div className="truncate text-[length:var(--text-caption)] text-faint" title={event.subject_id ?? ""}>
                      {subjectText(event)}
                    </div>
                  </TableCell>
                  <TableCell className="py-2.5">
                    <div
                      className="truncate font-mono text-[length:var(--text-mono)] text-ink-2"
                      title={attributionText(event)}
                    >
                      {attributionText(event)}
                    </div>
                  </TableCell>
                  <TableCell className="py-2.5">
                    <div className="truncate font-mono text-[length:var(--text-mono)] text-ink-2" title={event.virtual_key_id ?? ""}>{event.virtual_key_id ?? "—"}</div>
                  </TableCell>
                  <TableCell className="py-2.5">
                    <div className="truncate font-mono text-[length:var(--text-mono)] text-ink-2" title={event.model ?? ""}>{event.model ?? "—"}</div>
                  </TableCell>
                  <TableCell className="py-2.5">
                    <StatusCell code={event.status_code} />
                  </TableCell>
                  <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">
                    {event.tokens_in ?? "—"} → {event.tokens_out ?? "—"}
                  </TableCell>
                  <TableCell className="py-2.5 font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2" title="MCP 工具调用次数 / 上游轮数（非桥接请求为空）">
                    {event.mcp_tool_calls ?? "—"} / {event.mcp_rounds ?? "—"}
                  </TableCell>
                  <TableCell className="py-2.5">
                    <div className="font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">
                      {event.upstream_attempts === null || event.upstream_attempts === undefined ? "—" : `${event.upstream_attempts} 次`}
                    </div>
                    {event.circuit_probe ? <ProbeBadge probe={event.circuit_probe} /> : null}
                  </TableCell>
                  <TableCell
                    className="py-2.5 pr-4.5 text-right font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2"
                    title={"首字 " + (event.ttft_ms ?? "—") + " ms"}
                  >
                    {event.latency_ms ?? "—"} ms
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </div>

      <TablePagination total={total} offset={offset} limit={pageSize} disabled={loading} onChange={setOffset}>
        <span>每页</span>
        <Select value={String(pageSize)} onValueChange={(v) => { setPageSize(Number(v)); setOffset(0); }}>
          <SelectTrigger aria-label="每页条数" className="h-7 rounded-ctl text-[length:var(--text-control)]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {PAGE_SIZES.map((size) => (
              <SelectItem key={size} value={String(size)}>{size}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      </TablePagination>
    </>
  );
}
