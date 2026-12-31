import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Loader2, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { utcStamp } from "@/lib/time";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { Sheet, SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { ProviderFeeFormSheet } from "@/components/app/ProviderFeeFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { PRICE_STATE_LABEL, formatPeriod, providerLabel } from "@/lib/prices";
import {
  chargeToLabel,
  feeBasisLabel,
  feeEffectSummary,
  feeTypeLabel,
  fetchProviderFee,
  fetchProviderFees,
  prettyFeeJson,
  type FeeRow,
} from "@/lib/pricingFees";

type Pending = { title: string; ops: Record<string, unknown>[] };

const NOT_READY: [string, string] = [
  "管理库还没有平台费表",
  "请确认管理库已升级到 v5（provider_fees 表）后再刷新；未升级前不能维护平台费与 BYOK 费。",
];

function StatePill({ state }: { state: string }) {
  const tone =
    state === "active"
      ? "bg-primary/10 text-primary"
      : state === "scheduled"
        ? "bg-warn/10 text-warn"
        : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{PRICE_STATE_LABEL[state] ?? state}</span>;
}

/** 平台费与 BYOK 费（V1.2 WP2）：按编号分组展示版本历史与状态；写入走 provider_fee.publish（改配置即新版本、不可删）。 */
export function ProviderFees() {
  const can = useCan();
  const canWrite = can("price.write");
  const [rows, setRows] = useState<FeeRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<FeeRow | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailTarget, setDetailTarget] = useState<FeeRow | null>(null);
  const [detail, setDetail] = useState<FeeRow | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchProviderFees()
      .then((payload) => {
        setRows(payload.fees);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, FeeRow[]>();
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

  const viewDetail = async (row: FeeRow) => {
    setDetailTarget(row);
    setDetailOpen(true);
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    try {
      const payload = await fetchProviderFee(row.id, row.version);
      setDetail(payload.fee);
    } catch (e) {
      setDetailError(e instanceof Error ? e.message : "平台费详情读取失败");
    } finally {
      setDetailLoading(false);
    }
  };

  const notReady = error === "provider_fees_not_ready" || Boolean(error && (error.includes("平台费") || error.includes("provider_fees")));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">平台费与 BYOK 费</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            按服务商、费用类型、基数与生效期维护平台费与 BYOK 费：百分比 / 固定费、最低额 / 上限、免额阈值与日 / 月 / 年周期，支持加在所购金额之上或从余额扣除；改配置即发布新版本，旧版本保留且不可删除，生效期不允许重叠。改平台费不需要重载网关。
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
              <Plus animated={false} className="mr-1.5 size-3.5" /> 发布平台费版本
            </Button>
          </div>
        ) : null}
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">费用条目</span>
          <span className="text-[length:var(--text-table)] text-faint">共 {loading ? "—" : groups.length} 个费用条目 · 按编号分组展示版本历史与生效状态</span>
        </div>

        {loading && rows.length === 0 ? (
          <TableState kind="loading" title="读取管理库…" />
        ) : error ? (
          <TableState
            kind="error"
            title={notReady ? NOT_READY[0] : "读取失败"}
            description={notReady ? NOT_READY[1] : error}
            detail={error}
          />
        ) : groups.length === 0 ? (
          <TableState kind="empty" title="管理库里还没有平台费条目。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号 / 名称</TableHead>
                  <TableHead>服务商 / 类型</TableHead>
                  <TableHead>当前 / 最新版本</TableHead>
                  <TableHead>基数 / 费用</TableHead>
                  <TableHead>生效期</TableHead>
                  <TableHead className="w-[230px]" />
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
                      onDetail={viewDetail}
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

      <ProviderFeeFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        entry={editing}
        onSubmit={(ops) => {
          const title = editing ? "发布平台费 / BYOK 费版本 " + editing.id + " 新版本" : "发布平台费 / BYOK 费版本";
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

      <Sheet open={detailOpen} onOpenChange={setDetailOpen}>
        <FormSheetContent side="right" size="wide">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">
              平台费详情 · {detail?.id ?? detailTarget?.id ?? ""} v{detail?.version ?? detailTarget?.version ?? "—"}
            </SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              详情形来自管理库当前版本（可按版本查看）；条件与效果以 JSON 展示，原样来自发布时的校验结果。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
            {detailLoading ? (
              <div className="flex items-center gap-2 text-[length:var(--text-section-title)] text-muted-foreground">
                <Loader2 animated={false} className="size-4 animate-spin" /> 读取平台费详情…
              </div>
            ) : detailError ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{detailError}</p>
            ) : detail ? (
              <>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-[length:var(--text-section-title)]">
                  <DetailField label="编号" value={detail.id} mono />
                  <DetailField label="版本 / 状态" value={"v" + detail.version + " · " + (PRICE_STATE_LABEL[detail.state] ?? detail.state)} />
                  <DetailField label="名称" value={detail.name} />
                  <DetailField label="费用类型" value={feeTypeLabel(detail.fee_type)} />
                  <DetailField label="服务商" value={providerLabel(detail.provider_id, detail.provider_name)} />
                  <DetailField label="费用基数" value={feeBasisLabel(detail.basis)} />
                  <DetailField label="币种" value={detail.currency} />
                  <DetailField label="收费去向" value={chargeToLabel(detail.charge_to)} />
                  <DetailField label="分组" value={detail.stack_group || "—"} mono />
                  <DetailField label="生效期" value={formatPeriod(detail.effective_from, detail.effective_to)} />
                  <DetailField label="变更说明" value={detail.note || "—"} />
                  <DetailField label="创建时间" value={detail.created_at || "—"} />
                  <DetailField label="变更编号" value={detail.change_id || "—"} mono />
                </dl>
                <div className="space-y-1.5">
                  <div className="text-[length:var(--text-table)] text-ink-2">条件 JSON（condition_json）</div>
                  <pre className="max-h-[220px] overflow-auto rounded-ctl border border-border/70 bg-white/70 p-3 font-mono text-[length:var(--text-mono)] leading-relaxed whitespace-pre-wrap">{prettyFeeJson(detail.condition_json)}</pre>
                </div>
                <div className="space-y-1.5">
                  <div className="text-[length:var(--text-table)] text-ink-2">效果 JSON（effect_json）</div>
                  <pre className="max-h-[260px] overflow-auto rounded-ctl border border-border/70 bg-white/70 p-3 font-mono text-[length:var(--text-mono)] leading-relaxed whitespace-pre-wrap">{prettyFeeJson(detail.effect_json)}</pre>
                </div>
              </>
            ) : null}
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <Button variant="outline" className="h-8.5" onClick={() => setDetailOpen(false)}>关闭</Button>
          </SheetFooter>
        </FormSheetContent>
      </Sheet>
    </>
  );
}

function DetailField({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="min-w-0">
      <dt className="text-[length:var(--text-caption)] text-faint">{label}</dt>
      <dd className={"mt-0.5 break-all text-[length:var(--text-section-title)] text-ink-2 " + (mono ? "font-mono" : "")}>{value}</dd>
    </div>
  );
}

function FragmentRow({
  id,
  versions,
  current,
  isOpen,
  canWrite,
  onToggle,
  onDetail,
  onPublish,
}: {
  id: string;
  versions: FeeRow[];
  current: FeeRow;
  isOpen: boolean;
  canWrite: boolean;
  onToggle: () => void;
  onDetail: (row: FeeRow) => void;
  onPublish: () => void;
}) {
  return (
    <>
      <TableRow key={id} className="border-border/60 hover:bg-white/60">
        <TableCell className="px-4.5 py-3">
          <div className="font-mono text-[length:var(--text-page-desc)]">{id}</div>
          <div className="text-[length:var(--text-table)] text-faint">{current.name}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-section-title)] text-ink-2">{providerLabel(current.provider_id, current.provider_name)}</div>
          <div className="text-[length:var(--text-table)] text-faint">{feeTypeLabel(current.fee_type)} · {chargeToLabel(current.charge_to)}</div>
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-[length:var(--text-section-title)]">v{current.version}</span>
            <StatePill state={current.state} />
          </div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{versions.length} 个版本</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] text-ink-2">{feeBasisLabel(current.basis)} · {current.currency}</div>
          <div className="mt-0.5 text-[length:var(--text-table)] text-faint">{feeEffectSummary(current.effect_json)}</div>
        </TableCell>
        <TableCell className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{formatPeriod(current.effective_from, current.effective_to)}</TableCell>
        <TableCell className="pr-4.5 text-right">
          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground" onClick={() => onDetail(current)}>
            详情
          </Button>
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
          <TableCell colSpan={6} className="px-4.5 py-3">
            <div className="overflow-x-auto rounded-ctl border border-border/70 bg-white/60">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-8">版本</TableHead>
                    <TableHead className="h-8">状态</TableHead>
                    <TableHead className="h-8">类型 / 基数</TableHead>
                    <TableHead className="h-8">费用 / 收费去向</TableHead>
                    <TableHead className="h-8">生效期</TableHead>
                    <TableHead className="h-8">变更说明 / 创建时间</TableHead>
                    <TableHead className="h-8 w-[80px]" />
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {versions.map((item) => (
                    <TableRow key={item.version} className="border-border/50">
                      <TableCell className="py-2 font-mono text-[length:var(--text-mono)]">v{item.version}</TableCell>
                      <TableCell><StatePill state={item.state} /></TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{feeTypeLabel(item.fee_type)} · {feeBasisLabel(item.basis)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">
                        {feeEffectSummary(item.effect_json)}
                        <div className="text-[length:var(--text-caption)] text-faint">{chargeToLabel(item.charge_to)}</div>
                      </TableCell>
                      <TableCell className="text-[length:var(--text-table)]">{formatPeriod(item.effective_from, item.effective_to)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">
                        {item.note || "—"}
                        <div className="text-[length:var(--text-caption)] text-faint">{item.created_at ? utcStamp(item.created_at) : ""}</div>
                      </TableCell>
                      <TableCell className="text-right">
                        <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground" onClick={() => onDetail(item)}>
                          查看详情
                        </Button>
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
