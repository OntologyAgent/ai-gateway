import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { utcStamp } from "@/lib/time";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PriceFormSheet } from "@/components/app/PriceFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import {
  fetchPrices,
  formatPeriod,
  formatPrice,
  nativeFormatLabel,
  PRICE_STATE_LABEL,
  providerLabel,
  type PriceRow,
} from "@/lib/prices";

type Pending = { title: string; ops: Record<string, unknown>[] };

const STORE_ERRORS: Record<string, [string, string]> = {
  registry_not_configured: [
    "管理面没有接登记库",
    "把 GATEWAY_REGISTRY_SQLITE_PATH 指向网关用的登记库，刷新后就能在这里维护价格表。",
  ],
  registry_unreadable: ["登记库读不了", "检查文件在不在、管理面有没有读权限。"],
};

const NOT_READY: [string, string] = [
  "管理库还没有价格表",
  "先运行 python -m server.pricing_migration --registry <登记库路径> --admin-db <管理库路径> 迁入旧价格，再运行 admin migrate --registry 升到 v7；迁入前不能发布新价格。",
];

function StatePill({ state }: { state: string }) {
  const tone =
    state === "active"
      ? "bg-primary/10 text-primary"
      : state === "scheduled"
        ? "bg-warn/10 text-warn"
        : "bg-foreground/6 text-faint";
  return <span className={"rounded-[7px] px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{PRICE_STATE_LABEL[state] ?? state}</span>;
}

/** 价格表（M5.4）：按条目分组展示版本历史，写入走 price.publish（改价即新版本、不可删）。 */
export function Prices() {
  const can = useCan();
  const canWrite = can("price.write");
  const [rows, setRows] = useState<PriceRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<PriceRow | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchPrices()
      .then((payload) => {
        setRows(payload.prices);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, PriceRow[]>();
    for (const row of rows) {
      const list = map.get(row.id) ?? [];
      list.push(row);
      map.set(row.id, list);
    }
    return [...map.entries()]
      .map(([id, versions]) => {
        const sorted = [...versions].sort((a, b) => b.version - a.version);
        const current = sorted.find((item) => item.state === "active") ?? sorted[0];
        return { id, versions: sorted, current };
      })
      .sort((a, b) => a.id.localeCompare(b.id));
  }, [rows]);

  const toggle = (id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const notReady = error === "prices_not_ready" || Boolean(error && (error.includes("价格表") || error.includes("model_prices")));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">价格表</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            按模型、服务商、协议面、生效期维护 API 按量 token 价格：改价即发布新版本，旧版本保留且不可删除，生效期不允许重叠。改价不需要重载网关。
          </p>
        </div>
        {canWrite && error === null ? (
          <div className="ml-auto flex gap-2">
            <Button
              className="h-8.5 bg-primary"
              onClick={() => {
                setEditing(null);
                setFormOpen(true);
              }}
              disabled={loading}
            >
              <Plus className="mr-1.5 size-3.5" /> 发布价格版本
            </Button>
          </div>
        ) : null}
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">价格条目</span>
          <span className="text-[length:var(--text-table)] text-faint">共 {loading ? "—" : groups.length} 个条目 · 原始单价 = 币种 1e-6 单位 / 百万 token</span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取管理库…" />
        ) : error ? (
          (() => {
            const mapped = notReady ? NOT_READY : (STORE_ERRORS[error] ?? null);
            return (
              <TableState
                kind="error"
                title={mapped ? mapped[0] : "读取失败"}
                description={mapped ? mapped[1] : error}
                detail={error}
              />
            );
          })()
        ) : groups.length === 0 ? (
          <TableState kind="empty" title="管理库里还没有价格条目。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号 / 模型</TableHead>
                  <TableHead>服务商 / 协议面</TableHead>
                  <TableHead>当前 / 最新版本</TableHead>
                  <TableHead className="text-right">输入（原币/1M）</TableHead>
                  <TableHead className="text-right">输出</TableHead>
                  <TableHead className="text-right">缓存读 / 写</TableHead>
                  <TableHead>生效期</TableHead>
                  <TableHead className="w-[170px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {groups.map(({ id, versions, current }) => {
                  const isOpen = expanded.has(id);
                  return (
                    <FragmentRow
                      key={id}
                      id={id}
                      versions={versions}
                      current={current}
                      isOpen={isOpen}
                      canWrite={canWrite}
                      onToggle={() => toggle(id)}
                      onPublish={() => {
                        setEditing(versions[0]);
                        setFormOpen(true);
                      }}
                    />
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <PriceFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        entry={editing}
        onSubmit={(ops) => {
          const title = editing ? "发布价格版本 " + editing.id + " 新版本" : "发布价格版本";
          setFormOpen(false);
          setPending({ title, ops });
        }}
      />

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={load}
      />
    </>
  );
}

function FragmentRow({
  id,
  versions,
  current,
  isOpen,
  canWrite,
  onToggle,
  onPublish,
}: {
  id: string;
  versions: PriceRow[];
  current: PriceRow;
  isOpen: boolean;
  canWrite: boolean;
  onToggle: () => void;
  onPublish: () => void;
}) {
  return (
    <>
      <TableRow key={id} className="border-border/60 hover:bg-white/60">
        <TableCell className="px-4.5 py-3">
          <div className="font-mono text-[length:var(--text-page-desc)]">{id}</div>
          <div className="font-mono text-[length:var(--text-mono)] text-faint">{current.model}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-section-title)] text-ink-2">{providerLabel(current.provider_id, current.provider_name)}</div>
          <div className="text-[length:var(--text-table)] text-faint">{nativeFormatLabel(current.native_format)} · {current.currency}</div>
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-[length:var(--text-section-title)]">v{current.version}</span>
            <StatePill state={current.state} />
          </div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{versions.length} 个版本</div>
        </TableCell>
        <TableCell className="text-right font-mono text-[length:var(--text-section-title)] tabular-nums">{formatPrice(current.input_price_micros, current.currency)}</TableCell>
        <TableCell className="text-right font-mono text-[length:var(--text-section-title)] tabular-nums">{formatPrice(current.output_price_micros, current.currency)}</TableCell>
        <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">
          {formatPrice(current.cache_read_price_micros, current.currency)}
          <div className="text-faint">{current.cache_write_price_micros === null || current.cache_write_price_micros === undefined ? "写：—" : "写：" + formatPrice(current.cache_write_price_micros, current.currency)}</div>
        </TableCell>
        <TableCell className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{formatPeriod(current.effective_from, current.effective_to)}</TableCell>
        <TableCell className="pr-4.5 text-right">
          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground" onClick={onToggle}>
            {isOpen ? <ChevronDown className="mr-1 size-3.5" /> : <ChevronRight className="mr-1 size-3.5" />}版本历史
          </Button>
          {canWrite ? (
            <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={onPublish}>
              发布新版本
            </Button>
          ) : null}
        </TableCell>
      </TableRow>
      {isOpen ? (
        <TableRow className="border-border/60 bg-white/40 hover:bg-white/40">
          <TableCell colSpan={8} className="px-4.5 py-3">
            <div className="overflow-x-auto rounded-ctl border border-border/70 bg-white/60">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-8">版本</TableHead>
                    <TableHead className="h-8">状态</TableHead>
                    <TableHead className="h-8">生效期</TableHead>
                    <TableHead className="h-8 text-right">输入</TableHead>
                    <TableHead className="h-8 text-right">输出</TableHead>
                    <TableHead className="h-8 text-right">缓存读 / 写</TableHead>
                    <TableHead className="h-8">变更说明 / 创建时间</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {versions.map((item) => (
                    <TableRow key={item.version} className="border-border/50">
                      <TableCell className="py-2 font-mono text-[length:var(--text-mono)]">v{item.version}</TableCell>
                      <TableCell><StatePill state={item.state} /></TableCell>
                      <TableCell className="text-[length:var(--text-table)]">{formatPeriod(item.effective_from, item.effective_to)}</TableCell>
                      <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{formatPrice(item.input_price_micros, item.currency)}</TableCell>
                      <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{formatPrice(item.output_price_micros, item.currency)}</TableCell>
                      <TableCell className="font-mono text-[length:var(--text-mono)]">
                        {formatPrice(item.cache_read_price_micros, item.currency)} / {item.cache_write_price_micros === null || item.cache_write_price_micros === undefined ? "—" : formatPrice(item.cache_write_price_micros, item.currency)}
                      </TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">
                        {item.note || "—"}
                        <div className="text-[length:var(--text-caption)] text-faint">{item.created_at ? utcStamp(item.created_at) : ""}</div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          </TableCell>
        </TableRow>
      ) : null}
    </>
  );
}
