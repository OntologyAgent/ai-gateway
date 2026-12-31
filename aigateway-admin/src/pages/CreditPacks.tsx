import { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown, ChevronRight, Loader2, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { useCan } from "@/lib/permissions";
import { canReadProviderBalance } from "@/lib/providerBalance";
import { utcStamp } from "@/lib/time";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { Sheet, SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { CreditPackFormSheet } from "@/components/app/CreditPackFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { PRICE_STATE_LABEL, formatPeriod, providerLabel } from "@/lib/prices";
import {
  fetchCreditLedger,
  fetchCreditPack,
  fetchCreditPacks,
  ledgerEntryLabel,
  packCreditsSummary,
  packKindLabel,
  packLimitsSummary,
  packValiditySummary,
  prettyPackJson,
  type BalanceRow,
  type LedgerEntry,
  type PackRow,
} from "@/lib/creditPacks";

type Pending = { title: string; ops: Record<string, unknown>[] };

const NOT_READY: [string, string] = [
  "管理库还没有积分包表",
  "请确认管理库已升级到 v5（provider_credit_packs 表）后再刷新；未升级前不能维护积分包目录。",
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

/** 积分包与积分账本（V1.2 WP3）：目录分组与版本历史走 credit_pack.publish；账本只追加、余额由流水重算。 */
export function CreditPacks() {
  const can = useCan();
  const canWrite = can("price.write");
  const canReadBalance = canReadProviderBalance(can);
  const [rows, setRows] = useState<PackRow[]>([]);
  const [entries, setEntries] = useState<LedgerEntry[]>([]);
  const [balances, setBalances] = useState<BalanceRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [ledgerError, setLedgerError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<PackRow | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailTarget, setDetailTarget] = useState<PackRow | null>(null);
  const [detail, setDetail] = useState<PackRow | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchCreditPacks()
      .then((payload) => {
        setRows(payload.packs);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
    fetchCreditLedger()
      .then((payload) => {
        setEntries(payload.entries);
        setBalances(payload.balances);
        setLedgerError(null);
      })
      .catch((e: Error) => setLedgerError(e.message));
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    const map = new Map<string, PackRow[]>();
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

  const viewDetail = async (row: PackRow) => {
    setDetailTarget(row);
    setDetailOpen(true);
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    try {
      const payload = await fetchCreditPack(row.id, row.version);
      setDetail(payload.pack);
    } catch (e) {
      setDetailError(e instanceof Error ? e.message : "积分包详情读取失败");
    } finally {
      setDetailLoading(false);
    }
  };

  const notReady = error === "credit_packs_not_ready" || Boolean(error && (error.includes("积分包") || error.includes("credit_packs")));

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">积分包与账本</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            按服务商、类型、币种与生效期维护固定积分包 / 充值余额 / 额外用量目录：面额或按接口价折算、有效期、购买限制、资格、超包豁免与退款规则；改配置即发布新版本，旧版本保留且不可删除。积分账本只追加，余额由流水按事件时点重算，修改不需要重载网关。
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
              <Plus animated={false} className="mr-1.5 size-3.5" /> 发布积分包版本
            </Button>
          </div>
        ) : null}
      </div>

      <div className="glass mb-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">积分包目录</span>
          <span className="text-[length:var(--text-table)] text-faint">共 {loading ? "—" : groups.length} 个条目 · 按编号分组展示版本历史与生效状态</span>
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
          <TableState kind="empty" title="管理库里还没有积分包条目。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">编号 / 名称</TableHead>
                  <TableHead>服务商 / 类型</TableHead>
                  <TableHead>当前 / 最新版本</TableHead>
                  <TableHead>面额 / 有效期</TableHead>
                  <TableHead>限制 / 退款</TableHead>
                  <TableHead>生效期</TableHead>
                  <TableHead className="w-[230px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {groups.map(({ id, versions, current }) => (
                  <FragmentRow
                    key={id}
                    id={id}
                    versions={versions}
                    current={current}
                    isOpen={expanded.has(id)}
                    canWrite={canWrite}
                    onToggle={() => toggle(id)}
                    onDetail={viewDetail}
                    onPublish={() => {
                      setEditing(versions[0]);
                      setFormOpen(true);
                    }}
                  />
                ))}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <div className="mb-4 grid gap-4 lg:grid-cols-2">
        <div className="glass overflow-hidden rounded-card">
          <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-border px-4.5 py-3">
            <div className="min-w-0">
              <span className="text-[length:var(--text-section-title)] font-medium">平台积分余额快照</span>
              <span className="ml-2 text-[length:var(--text-table)] text-faint">本地积分账本口径，不是上游账户余额</span>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
              <span className="text-[length:var(--text-caption)] text-faint">由账本流水重算 · 已过期额度不计入可用</span>
              {canReadBalance ? (
                <Link
                  to="/providers"
                  data-testid="credit-packs-upstream-balance-link"
                  className="text-[length:var(--text-table)] text-primary hover:underline"
                >
                  查看上游余额 →
                </Link>
              ) : null}
            </div>
          </div>
          {ledgerError ? (
            <TableState kind="error" title={`账本读取失败：${ledgerError}`} compact />
          ) : balances.length === 0 ? (
            <TableState kind="empty" title="还没有积分账本流水。" compact />
          ) : (
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-9 px-4.5">服务商</TableHead>
                  <TableHead>钱包</TableHead>
                  <TableHead>可用积分</TableHead>
                  <TableHead>已过期积分</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {balances.map((item) => (
                  <TableRow key={item.provider_id + "|" + item.wallet_id} className="border-border/60">
                    <TableCell className="px-4.5 py-2.5 font-mono text-[length:var(--text-mono)]">{item.provider_id || "通用"}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-mono)]">{item.wallet_id || "默认"}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-mono)]">{item.available_credits}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-mono)] text-faint">{item.expired_credits}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>

        <div className="glass overflow-hidden rounded-card">
          <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
            <span className="text-[length:var(--text-section-title)] font-medium">账本流水（最近 {entries.length} 条）</span>
            <span className="text-[length:var(--text-table)] text-faint">只追加 · 不提供修改与删除</span>
          </div>
          {ledgerError ? (
            <TableState kind="error" title={`账本读取失败：${ledgerError}`} compact />
          ) : entries.length === 0 ? (
            <TableState kind="empty" title="还没有积分账本流水。" compact />
          ) : (
            <div className="max-h-[420px] overflow-auto">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-9 px-4.5">编号 / 时间</TableHead>
                    <TableHead>服务商 / 钱包</TableHead>
                    <TableHead>类型 / 积分</TableHead>
                    <TableHead>来源 / 到期 / 备注</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {entries.map((entry) => (
                    <TableRow key={entry.id} className="border-border/60">
                      <TableCell className="px-4.5 py-2.5">
                        <div className="font-mono text-[length:var(--text-mono)]">#{entry.id}</div>
                        <div className="text-[length:var(--text-caption)] text-faint">{entry.created_at ? utcStamp(entry.created_at) : "—"}</div>
                      </TableCell>
                      <TableCell>
                        <div className="font-mono text-[length:var(--text-mono)]">{entry.provider_id || "通用"}</div>
                        <div className="text-[length:var(--text-caption)] text-faint">{entry.wallet_id || "默认"}</div>
                      </TableCell>
                      <TableCell>
                        <div className="text-[length:var(--text-table)] text-ink-2">{ledgerEntryLabel(entry.entry_type)}</div>
                        <div className={"font-mono text-[length:var(--text-mono)] " + (entry.credits < 0 ? "text-warn" : "text-primary")}>{entry.credits > 0 ? "+" : ""}{entry.credits}</div>
                      </TableCell>
                      <TableCell className="text-[length:var(--text-caption)] leading-relaxed text-faint">
                        <div>{entry.source_kind}{entry.source_id ? " · " + entry.source_id + (entry.source_version ? " v" + entry.source_version : "") : ""}</div>
                        <div>{entry.expires_at ? "到期 " + utcStamp(entry.expires_at) : "不到期"}{entry.priority ? " · 优先级 " + entry.priority : ""}{entry.cost_basis ? " · " + entry.cost_basis : ""}</div>
                        {entry.note ? <div>{entry.note}</div> : null}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </div>
      </div>

      <CreditPackFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        entry={editing}
        onSubmit={(ops) => {
          const title = editing ? "发布积分包版本 " + editing.id + " 新版本" : "发布积分包版本";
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
              积分包详情 · {detail?.id ?? detailTarget?.id ?? ""} v{detail?.version ?? detailTarget?.version ?? "—"}
            </SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              详情形来自管理库当前版本（可按版本查看）；配置以 JSON 展示，原样来自发布时的校验结果。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3 overflow-y-auto px-5 py-4">
            {detailLoading ? (
              <div className="flex items-center gap-2 text-[length:var(--text-section-title)] text-muted-foreground">
                <Loader2 animated={false} className="size-4 animate-spin" /> 读取积分包详情…
              </div>
            ) : detailError ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">{detailError}</p>
            ) : detail ? (
              <>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 text-[length:var(--text-section-title)]">
                  <DetailField label="编号" value={detail.id} mono />
                  <DetailField label="版本 / 状态" value={"v" + detail.version + " · " + (PRICE_STATE_LABEL[detail.state] ?? detail.state)} />
                  <DetailField label="名称" value={detail.name} />
                  <DetailField label="类型" value={packKindLabel(detail.kind)} />
                  <DetailField label="服务商" value={providerLabel(detail.provider_id, detail.provider_name)} />
                  <DetailField label="币种" value={detail.currency} />
                  <DetailField label="面额 / 折算" value={packCreditsSummary(detail)} />
                  <DetailField label="有效期" value={packValiditySummary(detail)} />
                  <DetailField label="购买限制" value={packLimitsSummary(detail)} />
                  <DetailField label="生效期" value={formatPeriod(detail.effective_from, detail.effective_to)} />
                  <DetailField label="变更说明" value={detail.note || "—"} />
                  <DetailField label="创建时间" value={detail.created_at || "—"} />
                  <DetailField label="变更编号" value={detail.change_id || "—"} mono />
                </dl>
                {(
                  [
                    ["价格配置（price_json）", detail.price_json],
                    ["面额配置（credits_json）", detail.credits_json],
                    ["有效期（validity_json）", detail.validity_json],
                    ["购买限制（limits_json）", detail.limits_json],
                    ["资格（eligibility_json）", detail.eligibility_json],
                    ["应用（application_json）", detail.application_json],
                    ["退款（refund_json）", detail.refund_json],
                  ] as [string, Record<string, unknown>][]
                ).map(([label, value]) => (
                  <div key={label} className="space-y-1.5">
                    <div className="text-[length:var(--text-table)] text-ink-2">{label}</div>
                    <pre className="max-h-[160px] overflow-auto rounded-ctl border border-border/70 bg-white/70 p-3 font-mono text-[length:var(--text-mono)] leading-relaxed whitespace-pre-wrap">{prettyPackJson(value)}</pre>
                  </div>
                ))}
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
  versions: PackRow[];
  current: PackRow;
  isOpen: boolean;
  canWrite: boolean;
  onToggle: () => void;
  onDetail: (row: PackRow) => void;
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
          <div className="text-[length:var(--text-table)] text-faint">{packKindLabel(current.kind)} · {current.currency}</div>
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-1.5">
            <span className="font-mono text-[length:var(--text-section-title)]">v{current.version}</span>
            <StatePill state={current.state} />
          </div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{versions.length} 个版本</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] text-ink-2">{packCreditsSummary(current)}</div>
          <div className="mt-0.5 text-[length:var(--text-table)] text-faint">{packValiditySummary(current)}</div>
        </TableCell>
        <TableCell>
          <div className="text-[length:var(--text-table)] leading-relaxed text-ink-2">{packLimitsSummary(current)}</div>
          <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{(current.refund_json ?? {}).refundable === true ? "可退款" : "不可退款"}</div>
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
          <TableCell colSpan={7} className="px-4.5 py-3">
            <div className="overflow-x-auto rounded-ctl border border-border/70 bg-white/60">
              <Table>
                <TableHeader>
                  <TableRow className="border-border hover:bg-transparent">
                    <TableHead className="h-8">版本</TableHead>
                    <TableHead className="h-8">状态</TableHead>
                    <TableHead className="h-8">面额 / 有效期</TableHead>
                    <TableHead className="h-8">限制 / 退款</TableHead>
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
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{packCreditsSummary(item)} · {packValiditySummary(item)}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-ink-2">{packLimitsSummary(item)} · {(item.refund_json ?? {}).refundable === true ? "可退款" : "不可退款"}</TableCell>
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
