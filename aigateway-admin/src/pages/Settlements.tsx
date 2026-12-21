import { useCallback, useEffect, useMemo, useState } from "react";
import { Download, FileText, Loader2, Receipt, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormField } from "@/components/app/FormField";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { ExportReauthDialog } from "@/components/app/ExportReauthDialog";
import { useCan } from "@/lib/permissions";
import { utcStampOrDash } from "@/lib/time";
import { formatMicros } from "@/lib/subscriptions";
import { isFormDirty } from "@/lib/unsavedChanges";
import {
  EXPORT_FORMAT_LABELS,
  EXPORT_KIND_LABELS,
  EXPORT_KIND_OPTIONS,
  buildSettlementOp,
  exportDoneText,
  exportRequestError,
  settlementGenerateError,
  shortDigest,
  statementDownloadRequest,
  statementTotalRows,
} from "@/lib/settlementExport";
import {
  fetchCostPeriods,
} from "@/lib/subscriptions";
import {
  fetchExportRuns,
  fetchStatement,
  fetchStatements,
  type ExportDownload,
  type ExportRequest,
  type ExportRun,
  type StatementDetail,
  type StatementSummary,
} from "@/lib/settlements";

function localPeriod(): string {
  const now = new Date();
  return now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0");
}

type Pending = { title: string; ops: Record<string, unknown>[] };
type PendingDownload = { title: string; description: string; request: ExportRequest };

export function Settlements() {
  const can = useCan();
  const canWrite = can("price.write");
  const canExport = can("export.run");
  const [tab, setTab] = useState("statements");
  const [period, setPeriod] = useState("");
  const [periodInput, setPeriodInput] = useState(localPeriod());
  const [orgFilter, setOrgFilter] = useState("");
  const [statements, setStatements] = useState<StatementSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<StatementDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [pendingDownload, setPendingDownload] = useState<PendingDownload | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [genOpen, setGenOpen] = useState(false);
  const [genOrg, setGenOrg] = useState("");
  const [genNote, setGenNote] = useState("");
  const [genError, setGenError] = useState<string | null>(null);
  const [genInitial, setGenInitial] = useState({ org: "", note: "" });

  const [exportKind, setExportKind] = useState<"usage_events" | "cost_lines">("usage_events");
  const [exportFormat, setExportFormat] = useState<"csv" | "parquet">("csv");
  const [exportPeriod, setExportPeriod] = useState(localPeriod());
  const [exportOrg, setExportOrg] = useState("");
  const [exportReason, setExportReason] = useState("");
  const [exportError, setExportError] = useState<string | null>(null);
  const [runs, setRuns] = useState<ExportRun[]>([]);
  const [runsLoading, setRunsLoading] = useState(false);
  const [runsError, setRunsError] = useState<string | null>(null);

  useEffect(() => {
    fetchCostPeriods()
      .then((body) => {
        const current = body.current_period || localPeriod();
        setPeriod((prev) => prev || current);
        setPeriodInput((prev) => (prev === localPeriod() ? current : prev));
        setExportPeriod((prev) => (prev === localPeriod() ? current : prev));
      })
      .catch(() => {
        setPeriod((prev) => prev || localPeriod());
      });
  }, []);

  const loadStatements = useCallback(() => {
    if (!period) return;
    setLoading(true);
    fetchStatements({ period, org_id: orgFilter.trim() || undefined, limit: 100 })
      .then((body) => {
        setStatements(body.statements ?? []);
        setError(null);
        setSelectedId((prev) => {
          if (prev && body.statements.some((row) => row.id === prev)) return prev;
          return body.statements[0]?.id ?? null;
        });
      })
      .catch((e: Error) => {
        setError(e.message);
        setStatements([]);
      })
      .finally(() => setLoading(false));
  }, [period, orgFilter]);

  useEffect(() => {
    loadStatements();
  }, [loadStatements]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    let alive = true;
    setDetailLoading(true);
    fetchStatement(selectedId)
      .then((body) => {
        if (alive) setDetail(body);
      })
      .catch((e: Error) => {
        if (alive) setError(e.message);
      })
      .finally(() => {
        if (alive) setDetailLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [selectedId]);

  const loadRuns = useCallback(() => {
    if (!canExport) return;
    setRunsLoading(true);
    fetchExportRuns(30)
      .then((body) => {
        setRuns(body.runs ?? []);
        setRunsError(null);
      })
      .catch((e: Error) => setRunsError(e.message))
      .finally(() => setRunsLoading(false));
  }, [canExport]);

  useEffect(() => {
    if (tab === "exports") loadRuns();
  }, [tab, loadRuns]);

  const applyPeriod = () => {
    const next = periodInput.trim();
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(next)) {
      setError("账期格式应为 YYYY-MM");
      return;
    }
    if (next === period) loadStatements();
    else setPeriod(next);
  };

  const openGenerate = () => {
    setGenOrg(orgFilter.trim() || detail?.org_id || "");
    setGenNote("");
    setGenError(null);
    setGenInitial({ org: orgFilter.trim() || detail?.org_id || "", note: "" });
    setGenOpen(true);
  };

  const submitGenerate = () => {
    const problem = settlementGenerateError(period, genOrg, genNote);
    if (problem) {
      setGenError(problem);
      return;
    }
    setGenOpen(false);
    setPending({
      title: "生成组织结算单 " + period + " / " + genOrg.trim(),
      ops: [buildSettlementOp(period, genOrg, genNote)],
    });
  };

  const openStatementDownload = (format: "csv" | "pdf") => {
    if (!detail) return;
    setPendingDownload({
      title: "下载结算单 " + detail.org_id + " v" + detail.version + "（" + format.toUpperCase() + "）",
      description: "结算单包含组织用量成本、未计价占比说明、订阅分摊与调整项；下载前需再次验证当前账号密码。",
      request: statementDownloadRequest(detail.id, format),
    });
  };

  const submitExport = () => {
    const request: ExportRequest = {
      kind: exportKind,
      format: exportFormat,
      period: exportPeriod.trim(),
      ...(exportOrg.trim() ? { org_id: exportOrg.trim() } : {}),
      ...(exportReason.trim() ? { reason: exportReason.trim() } : {}),
    };
    const problem = exportRequestError(request);
    if (problem) {
      setExportError(problem);
      return;
    }
    setExportError(null);
    setPendingDownload({
      title: "导出" + (EXPORT_KIND_LABELS[exportKind] ?? exportKind) + "（" + (EXPORT_FORMAT_LABELS[exportFormat] ?? exportFormat) + "）",
      description:
        exportKind === "usage_events"
          ? "导出一个自然月内的用量事件明细（受账号数据范围限制，单次最多 10000 行，超出截断）。"
          : "导出该账期最新成本重算快照的聚合行（不扫描事件，单次最多 10000 行）。",
      request,
    });
  };

  const onExportDone = (download: ExportDownload) => {
    setNotice(exportDoneText(download));
    if (tab === "exports") loadRuns();
  };

  const genDirty = isFormDirty(genOpen, genInitial, { org: genOrg, note: genNote });
  const detailTotals = useMemo(() => statementTotalRows(detail?.snapshot?.totals), [detail]);
  const snapshot = detail?.snapshot;

  return (
    <>
      <div className="mb-5.5 flex flex-wrap items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">结算与导出</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            对已锁定账期按组织生成不可变结算单（按模型量价明细、未计价占比说明、订阅分摊与调整项、按币种合计）；导出用量事件与成本聚合行为 CSV / Parquet，每次导出留痕并需二次验证。
          </p>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Tabs value={tab} onValueChange={setTab} className="contents">
            <TabsList aria-label="结算与导出">
              <TabsTrigger value="statements" data-testid="settlements-tab-statements">结算单</TabsTrigger>
              <TabsTrigger value="exports" data-testid="settlements-tab-exports">导出</TabsTrigger>
            </TabsList>
          </Tabs>
        </div>
      </div>

      {notice ? (
        <div className="mb-4 flex items-center justify-between gap-2 rounded-ctl border border-ok/30 bg-ok/8 px-4 py-2.5 text-[length:var(--text-section-title)] text-ok">
          <span>{notice}</span>
          <Button variant="outline" className="h-7.5" onClick={() => setNotice(null)}>知道了</Button>
        </div>
      ) : null}

      {tab === "statements" ? (
        <>
          <div className="mb-4 flex flex-wrap items-center gap-2">
            <Input
              aria-label="结算账期"
              value={periodInput}
              onChange={(e) => setPeriodInput(e.target.value)}
              placeholder="YYYY-MM"
              className="h-8.5 w-[100px] rounded-ctl font-mono text-[length:var(--text-control)]"
            />
            <Button variant="outline" className="h-8.5" onClick={applyPeriod}>切换账期</Button>
            <Input
              aria-label="按组织过滤"
              value={orgFilter}
              onChange={(e) => setOrgFilter(e.target.value)}
              placeholder="组织编号（可选）"
              className="h-8.5 w-[170px] rounded-ctl font-mono text-[length:var(--text-control)]"
            />
            <Button variant="outline" className="h-8.5" onClick={loadStatements}>
              <RefreshCw className="mr-1.5 size-3.5" /> 刷新
            </Button>
            {canWrite ? (
              <Button className="h-8.5 bg-primary" data-testid="settlement-generate-button" onClick={openGenerate} disabled={!period}>
                <Receipt className="mr-1.5 size-3.5" /> 生成结算单
              </Button>
            ) : null}
            <span className="ml-auto text-[length:var(--text-table)] text-faint">账期需已锁定且已重算成本；同名同组织每次生成递增版本</span>
          </div>

          {error ? <div className="mb-4 rounded-ctl border border-warn/30 bg-warn/8 px-4 py-2.5 text-[length:var(--text-section-title)] text-warn">{error}</div> : null}

          <div className="glass mb-4 overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">结算单列表（{period || "—"}）</span>
              <span className="text-[length:var(--text-table)] text-faint">不可变快照；按版本倒序</span>
            </div>
            {loading ? (
              <TableState kind="loading" compact title="正在读取结算单…" />
            ) : statements.length === 0 ? (
              <TableState kind="empty" compact title="该账期还没有结算单。" description={canWrite ? "锁定账期并重算成本后可点击「生成结算单」。" : "请联系成本管理员生成结算单。"} />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="h-10 px-4.5">组织</TableHead>
                      <TableHead>账期</TableHead>
                      <TableHead>版本</TableHead>
                      <TableHead>生成时间</TableHead>
                      <TableHead>操作人</TableHead>
                      <TableHead className="text-right">按币种合计</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {statements.map((row) => {
                      const totals = statementTotalRows(row.totals);
                      return (
                        <TableRow key={row.id} className={row.id === selectedId ? "bg-primary/5" : undefined}>
                          <TableCell className="align-top font-mono text-[length:var(--text-table)]">{row.org_id}</TableCell>
                          <TableCell className="align-top font-mono text-[length:var(--text-table)]">{row.period}</TableCell>
                          <TableCell className="align-top font-mono text-[length:var(--text-table)]">v{row.version}</TableCell>
                          <TableCell className="align-top text-[length:var(--text-table)] text-faint">{utcStampOrDash(row.created_at)}</TableCell>
                          <TableCell className="align-top text-[length:var(--text-table)]">{row.actor || "—"}</TableCell>
                          <TableCell className="align-top text-right tabular-nums">
                            {totals.length === 0
                              ? "—"
                              : totals.map((item) => (
                                  <div key={item.currency}>{item.currency} {formatMicros(item.total_micros, item.currency)}</div>
                                ))}
                          </TableCell>
                          <TableCell className="align-top text-right">
                            <Button
                              variant="outline"
                              className="h-7.5"
                              data-testid={"statement-view-" + row.org_id}
                              onClick={() => setSelectedId(row.id)}
                            >
                              查看
                            </Button>
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>

          {detailLoading && !detail ? (
            <TableState kind="loading" title="正在读取结算单详情…" className="glass rounded-card" />
          ) : !detail || !snapshot ? (
            <div className="glass rounded-card">
              <TableState kind="empty" compact title="选择一条结算单查看明细。" />
            </div>
          ) : (
            <div className="space-y-4">
              <div className="glass rounded-card px-4.5 py-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[length:var(--text-section-title)] font-semibold">结算单 {detail.org_id}</span>
                      <span className="rounded-[7px] bg-primary/10 px-2 py-0.5 font-mono text-[length:var(--text-table)] text-primary">v{detail.version}</span>
                      <span className="font-mono text-[length:var(--text-caption)] text-faint">{detail.id}</span>
                    </div>
                    <div className="mt-1 text-[length:var(--text-table)] text-muted-foreground">
                      账期 {detail.period} · {detail.period_start} → {detail.period_end} · 生成 {utcStampOrDash(detail.created_at)} · {detail.actor || "—"}
                    </div>
                    <div className="mt-1 text-[length:var(--text-caption)] text-faint">
                      来源：重算 v{detail.source_recompute_version}（{detail.source_recompute_run_id}）；分摊快照 #{detail.source_allocation_run_id}；快照 SHA-256 {shortDigest(detail.sha256, 20)}
                    </div>
                  </div>
                  {canExport ? (
                    <div className="flex flex-wrap items-center gap-2">
                      <Button variant="outline" className="h-8.5" data-testid="statement-download-csv" onClick={() => openStatementDownload("csv")}>
                        <Download className="mr-1.5 size-3.5" /> CSV
                      </Button>
                      <Button variant="outline" className="h-8.5" data-testid="statement-download-pdf" onClick={() => openStatementDownload("pdf")}>
                        <FileText className="mr-1.5 size-3.5" /> PDF
                      </Button>
                    </div>
                  ) : null}
                </div>
                <div className="mt-3 rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                  {snapshot.api.unpriced_note}
                </div>
                <div className="mt-3 grid gap-3 md:grid-cols-2 xl:grid-cols-4">
                  {detailTotals.map((row) => (
                    <div key={row.currency} className="rounded-ctl border border-border bg-white/60 px-3.5 py-3">
                      <div className="text-[length:var(--text-table)] text-faint">合计（{row.currency}）</div>
                      <div className="mt-1 text-[length:var(--text-section-title)] font-semibold tabular-nums" data-testid={"statement-total-" + row.currency}>
                        {formatMicros(row.total_micros, row.currency)}
                      </div>
                      <div className="mt-1 text-[length:var(--text-caption)] text-muted-foreground">
                        API {formatMicros(row.api_amount_micros, row.currency)} · 订阅 {formatMicros(row.subscription_amount_micros, row.currency)} · 调整 {formatMicros(row.adjustment_amount_micros, row.currency)}
                      </div>
                    </div>
                  ))}
                </div>
              </div>

              <div className="glass overflow-hidden rounded-card">
                <div className="border-b border-border px-4.5 py-3 text-[length:var(--text-section-title)] font-medium">API 用量量价明细（按模型 / 接入点）</div>
                {snapshot.api.lines.length === 0 ? (
                  <TableState kind="empty" compact title="该组织本账期没有 API 用量行。" />
                ) : (
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow className="border-border hover:bg-transparent">
                          <TableHead className="h-10 px-4.5">模型 / 接入点</TableHead>
                          <TableHead>项目</TableHead>
                          <TableHead>币种</TableHead>
                          <TableHead className="text-right">调用 / 未计价</TableHead>
                          <TableHead className="text-right">输入 / 输出 / 缓存</TableHead>
                          <TableHead className="text-right">金额</TableHead>
                          <TableHead className="text-right">参考单价 / 百万 token</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {snapshot.api.lines.map((line, index) => (
                          <TableRow key={index} className={line.priced ? undefined : "bg-warn/6"}>
                            <TableCell className="align-top text-[length:var(--text-table)]">
                              <div className="font-mono">{line.model || "—"}{line.endpoint_id ? " · " + line.endpoint_id : ""}</div>
                              <div className="text-[length:var(--text-caption)] text-faint">{line.provider_id || "—"}</div>
                            </TableCell>
                            <TableCell className="align-top font-mono text-[length:var(--text-table)]">{line.project_id || "—"}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{line.currency || "—"}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{line.calls} / {line.unpriced_calls ?? 0}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {line.tokens_in.toLocaleString()} / {line.tokens_out.toLocaleString()} / {(line.cached_tokens ?? 0).toLocaleString()}
                            </TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {line.priced ? formatMicros(line.cost_micros, line.currency || "USD") : "—"}
                            </TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {line.implied_unit_price_micros === null || line.implied_unit_price_micros === undefined
                                ? "—"
                                : formatMicros(line.implied_unit_price_micros, line.currency || "USD") + "（参考）"}
                            </TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </div>

              <div className="glass overflow-hidden rounded-card">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border px-4.5 py-3">
                  <span className="text-[length:var(--text-section-title)] font-medium">订阅固定费分摊</span>
                  <span className="text-[length:var(--text-table)] text-faint">
                    未评级 {snapshot.subscription.unrated.events} / {snapshot.subscription.unrated.total_events} 次
                    {snapshot.subscription.unrated.ratio !== null && snapshot.subscription.unrated.ratio !== undefined
                      ? "（" + (snapshot.subscription.unrated.ratio * 100).toFixed(1) + "%）"
                      : ""}
                    {snapshot.subscription.no_bills ? " · 未录费" : ""}
                  </span>
                </div>
                {snapshot.subscription.lines.length === 0 && snapshot.subscription.bills.length === 0 && snapshot.subscription.unallocated_lines.length === 0 ? (
                  <TableState kind="empty" compact title="本账期该组织没有订阅固定费账单与分摊行。" />
                ) : (
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow className="border-border hover:bg-transparent">
                          <TableHead className="h-10 px-4.5">类型</TableHead>
                          <TableHead>订阅 / 账单</TableHead>
                          <TableHead>模型 / 项目</TableHead>
                          <TableHead>币种</TableHead>
                          <TableHead className="text-right">金额</TableHead>
                          <TableHead className="text-right">令牌 / 事件</TableHead>
                          <TableHead className="text-right">参考单价</TableHead>
                          <TableHead>说明</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {snapshot.subscription.lines.map((line, index) => (
                          <TableRow key={"sub-" + index}>
                            <TableCell className="align-top text-[length:var(--text-table)]">已分摊 · {line.weight_basis || "credits"}</TableCell>
                            <TableCell className="align-top font-mono text-[length:var(--text-table)]">{line.holding_id}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{line.model || "—"} / {line.project_id || "—"}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{line.currency}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{formatMicros(line.amount_micros, line.currency)}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{(line.tokens_total ?? 0).toLocaleString()} / {line.event_count ?? 0}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {line.reference_unit_price_micros === null || line.reference_unit_price_micros === undefined
                                ? "—"
                                : formatMicros(line.reference_unit_price_micros, line.currency) + "（参考）"}
                            </TableCell>
                            <TableCell className="align-top text-[length:var(--text-caption)] text-faint">权重 {line.weight_value ?? 0}</TableCell>
                          </TableRow>
                        ))}
                        {snapshot.subscription.unallocated_lines.map((line, index) => (
                          <TableRow key={"unalloc-" + index} className="bg-warn/6">
                            <TableCell className="align-top text-[length:var(--text-table)]">未分摊</TableCell>
                            <TableCell className="align-top font-mono text-[length:var(--text-table)]">{line.holding_id}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{line.model || "—"} / {line.project_id || "—"}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{line.currency}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{formatMicros(line.amount_micros, line.currency)}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{(line.tokens_total ?? 0).toLocaleString()} / {line.event_count ?? 0}</TableCell>
                            <TableCell className="align-top text-right">—</TableCell>
                            <TableCell className="align-top text-[length:var(--text-caption)] text-warn">{line.unallocated_reason || "无可用权重"}</TableCell>
                          </TableRow>
                        ))}
                        {snapshot.subscription.bills.map((bill) => (
                          <TableRow key={"bill-" + bill.id}>
                            <TableCell className="align-top text-[length:var(--text-table)]">账单 · {bill.source === "manual" ? "手工" : "自动摊销"}</TableCell>
                            <TableCell className="align-top font-mono text-[length:var(--text-caption)]">{bill.id} / {bill.holding_id}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{bill.provider_id || "—"}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{bill.currency}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">{formatMicros(bill.amount_micros, bill.currency)}</TableCell>
                            <TableCell className="align-top text-right">—</TableCell>
                            <TableCell className="align-top text-right">—</TableCell>
                            <TableCell className="align-top text-[length:var(--text-caption)] text-faint">{bill.invoice_ref || bill.note || "—"}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </div>

              <div className="glass overflow-hidden rounded-card">
                <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
                  <span className="text-[length:var(--text-section-title)] font-medium">调整项</span>
                  <span className="text-[length:var(--text-table)] text-faint">
                    {snapshot.unmatched_adjustments > 0 ? "另有 " + snapshot.unmatched_adjustments + " 条按密钥归属的调整无法归到本组织" : "按组织 / 项目 / 模型范围匹配"}
                  </span>
                </div>
                {snapshot.adjustments.length === 0 ? (
                  <TableState kind="empty" compact title="本账期没有匹配该组织的调整项。" />
                ) : (
                  <div className="overflow-x-auto">
                    <Table>
                      <TableHeader>
                        <TableRow className="border-border hover:bg-transparent">
                          <TableHead className="h-10 px-4.5">调整单</TableHead>
                          <TableHead>目标范围</TableHead>
                          <TableHead className="text-right">金额</TableHead>
                          <TableHead>理由</TableHead>
                          <TableHead>时间</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {snapshot.adjustments.map((adj) => (
                          <TableRow key={adj.id}>
                            <TableCell className="align-top font-mono text-[length:var(--text-table)]">{adj.id}</TableCell>
                            <TableCell className="align-top font-mono text-[length:var(--text-caption)]">{JSON.stringify(adj.target ?? {})}</TableCell>
                            <TableCell className="align-top text-right tabular-nums">
                              {(adj.amount_micros > 0 ? "+" : "") + formatMicros(adj.amount_micros, adj.currency)}
                            </TableCell>
                            <TableCell className="align-top text-[length:var(--text-table)]">{adj.reason}</TableCell>
                            <TableCell className="align-top text-[length:var(--text-caption)] text-faint">{adj.created_at || "—"}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </div>
                )}
              </div>
            </div>
          )}
        </>
      ) : (
        <>
          <div className="glass mb-4 rounded-card px-4.5 py-4">
            <div className="mb-3 text-[length:var(--text-section-title)] font-medium">导出用量与成本</div>
            {!canExport ? (
              <TableState kind="forbidden" compact title="当前账号没有导出权限（export.run）。" />
            ) : (
              <>
                <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-5">
                  <FormField id="export-kind" label="导出类型">
                    <select
                      id="export-kind"
                      value={exportKind}
                      onChange={(e) => setExportKind(e.target.value as "usage_events" | "cost_lines")}
                      className="h-9 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
                    >
                      {EXPORT_KIND_OPTIONS.map((item) => (
                        <option key={item.value} value={item.value}>{item.label}</option>
                      ))}
                    </select>
                  </FormField>
                  <FormField id="export-format" label="格式">
                    <select
                      id="export-format"
                      value={exportFormat}
                      onChange={(e) => setExportFormat(e.target.value as "csv" | "parquet")}
                      className="h-9 w-full rounded-ctl border border-border bg-white px-2 text-[length:var(--text-control)]"
                    >
                      <option value="csv">CSV</option>
                      <option value="parquet">Parquet</option>
                    </select>
                  </FormField>
                  <FormField id="export-period" label="账期（YYYY-MM）" required>
                    <Input
                      id="export-period"
                      value={exportPeriod}
                      onChange={(e) => setExportPeriod(e.target.value)}
                      placeholder="2026-11"
                      className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                    />
                  </FormField>
                  <FormField id="export-org" label="组织编号（可选）">
                    <Input
                      id="export-org"
                      value={exportOrg}
                      onChange={(e) => setExportOrg(e.target.value)}
                      placeholder="留空导出当前范围"
                      className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                    />
                  </FormField>
                  <FormField id="export-reason" label="导出原因（可选）">
                    <Input
                      id="export-reason"
                      value={exportReason}
                      onChange={(e) => setExportReason(e.target.value)}
                      placeholder="如 财务对账"
                      className="h-9 rounded-ctl text-[length:var(--text-control)]"
                    />
                  </FormField>
                </div>
                {exportError ? (
                  <p role="alert" className="mt-2 text-[length:var(--text-caption)] text-destructive">{exportError}</p>
                ) : null}
                <div className="mt-3 flex items-center gap-2">
                  <Button className="h-8.5 bg-primary" data-testid="export-submit-button" onClick={submitExport}>
                    <Download className="mr-1.5 size-3.5" /> 导出（需二次验证）
                  </Button>
                  <span className="text-[length:var(--text-table)] text-faint">单次最多 10000 行，超出截断并留痕；成本聚合行读取最新重算快照。</span>
                </div>
              </>
            )}
          </div>

          <div className="glass overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">导出留痕</span>
              <Button variant="outline" className="h-7.5" onClick={loadRuns} disabled={!canExport || runsLoading}>
                {runsLoading ? <Loader2 className="mr-1.5 size-3.5 animate-spin" /> : <RefreshCw className="mr-1.5 size-3.5" />} 刷新
              </Button>
            </div>
            {runsError ? (
              <TableState kind="error" compact title="读取导出记录失败" description={runsError} detail={runsError} onRetry={loadRuns} />
            ) : runsLoading && runs.length === 0 ? (
              <TableState kind="loading" compact title="正在读取导出记录…" />
            ) : runs.length === 0 ? (
              <TableState kind="empty" compact title="还没有导出记录。" />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="h-10 px-4.5">导出编号</TableHead>
                      <TableHead>类型 / 格式</TableHead>
                      <TableHead>范围</TableHead>
                      <TableHead className="text-right">行数</TableHead>
                      <TableHead>SHA-256 / 签名</TableHead>
                      <TableHead>操作人 / 时间</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {runs.map((run) => (
                      <TableRow key={run.id}>
                        <TableCell className="align-top font-mono text-[length:var(--text-caption)]">{run.id}</TableCell>
                        <TableCell className="align-top text-[length:var(--text-table)]">
                          {EXPORT_KIND_LABELS[run.kind] ?? run.kind} · {EXPORT_FORMAT_LABELS[run.format] ?? run.format}
                        </TableCell>
                        <TableCell className="align-top font-mono text-[length:var(--text-caption)]">
                          {run.statement_id || run.period || "—"}{run.org_id ? " / " + run.org_id : ""}
                        </TableCell>
                        <TableCell className="align-top text-right tabular-nums">
                          {run.rows}{run.truncated ? "（截断）" : ""}
                        </TableCell>
                        <TableCell className="align-top font-mono text-[length:var(--text-caption)] text-faint">
                          <div>{shortDigest(run.sha256)}</div>
                          <div>{shortDigest(run.signature)}</div>
                        </TableCell>
                        <TableCell className="align-top text-[length:var(--text-caption)] text-faint">
                          <div>{run.actor || "—"}</div>
                          <div>{utcStampOrDash(run.created_at)}</div>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>
        </>
      )}

      <FormSheet open={genOpen} onOpenChange={setGenOpen} dirty={genDirty}>
        <FormSheetContent side="right" size="single">
          <SheetHeader className="border-b border-border px-5 py-4">
            <SheetTitle className="text-[length:var(--text-sheet-title)]">生成组织结算单</SheetTitle>
            <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
              针对账期 {period} 生成指定组织的不可变结算单版本；账期需已锁定且存在成本重算快照。敏感操作需二次验证。
            </SheetDescription>
          </SheetHeader>
          <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
            <FormField id="settlement-org-id" label="组织编号" required error={genError ?? undefined}>
              <Input
                id="settlement-org-id"
                value={genOrg}
                onChange={(e) => setGenOrg(e.target.value)}
                placeholder="org-1"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
            <FormField id="settlement-note" label="备注（可选）">
              <Input
                id="settlement-note"
                value={genNote}
                onChange={(e) => setGenNote(e.target.value)}
                placeholder="客户对账"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
          </div>
          <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
            <FormSheetCancel />
            <Button className="h-8.5 bg-primary" onClick={submitGenerate}>预览变更</Button>
          </SheetFooter>
        </FormSheetContent>
      </FormSheet>

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => { if (!open) setPending(null); }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        onApplied={() => {
          loadStatements();
        }}
      />

      <ExportReauthDialog
        open={pendingDownload !== null}
        onOpenChange={(open) => { if (!open) setPendingDownload(null); }}
        request={pendingDownload?.request ?? null}
        title={pendingDownload?.title ?? ""}
        description={pendingDownload?.description ?? ""}
        onDone={onExportDone}
      />
    </>
  );
}
