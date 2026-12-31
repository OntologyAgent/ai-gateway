import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, Download, RefreshCw, RotateCcw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { TableState } from "@/components/app/TableState";
import { TablePagination } from "@/components/app/TablePagination";
import { listAccounts, type AccountRow } from "@/lib/accounts";
import { usePermissions } from "@/lib/permissions";
import { utcStampOrDash } from "@/lib/time";
import { cn } from "@/lib/utils";
import {
  ChatLogsRequestError,
  downloadChatLogsExport,
  fetchAllConversationTurns,
  fetchChatLogConversations,
  isAbortError,
  type ChatLogConversation,
  type ChatLogFilters,
  type ChatLogStatus,
  type ChatLogTurn,
} from "@/lib/chatLogs";

const ALL = "all";
const PAGE_SIZES = [10, 20, 50];
const selectClass = "h-8 rounded-ctl text-[length:var(--text-section-title)]";

const STATUS_OPTIONS: { value: "" | ChatLogStatus; label: string }[] = [
  { value: "", label: "全部" },
  { value: "ok", label: "正常" },
  { value: "error", label: "错误" },
  { value: "cancelled", label: "已取消" },
];

function statusText(status: string): string {
  return STATUS_OPTIONS.find((option) => option.value === status)?.label ?? status;
}

function StatusLabel({ status }: { status: string }) {
  const tone =
    status === "ok"
      ? "text-ok"
      : status === "error"
        ? "text-destructive"
        : status === "cancelled"
          ? "text-warn"
          : "text-muted-foreground";
  const dot =
    status === "ok"
      ? "bg-ok"
      : status === "error"
        ? "bg-destructive"
        : status === "cancelled"
          ? "bg-warn"
          : "bg-foreground/40";
  return (
    <span className={cn("inline-flex items-center gap-1.5 whitespace-nowrap text-[length:var(--text-table)]", tone)}>
      <span aria-hidden="true" className={cn("size-1.5 shrink-0 rounded-full", dot)} />
      {statusText(status)}
    </span>
  );
}

function Filter({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
      <span className="shrink-0">{label}</span>
      {children}
    </div>
  );
}

function DetailBlock({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <div className="mb-1 text-[length:var(--text-caption)] text-faint">{label}</div>
      {children}
    </div>
  );
}

function pretty(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function toolCallName(call: Record<string, unknown>, index: number): string {
  return typeof call.name === "string" && call.name ? call.name : "调用 " + (index + 1);
}

function toolCallTruncated(call: Record<string, unknown>): boolean {
  if (call.name === "__truncated__" || call.truncated === true) return true;
  const result = call.result;
  return Boolean(result && typeof result === "object" && (result as Record<string, unknown>).truncated === true);
}

function TurnCard({ turn, open, onToggle }: { turn: ChatLogTurn; open: boolean; onToggle: () => void }) {
  return (
    <div className="rounded-tag border border-border/70 bg-white/70">
      <button
        type="button"
        aria-expanded={open}
        onClick={onToggle}
        className="flex w-full flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-left transition hover:bg-white/90 focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
      >
        {open ? (
          <ChevronDown className="size-3.5 shrink-0 text-faint" />
        ) : (
          <ChevronRight className="size-3.5 shrink-0 text-faint" />
        )}
        <span className="font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">{utcStampOrDash(turn.ts)}</span>
        <StatusLabel status={turn.status} />
        <span className="font-mono text-[length:var(--text-caption)] text-faint">{turn.model || "—"}</span>
        <span className="min-w-0 flex-1 truncate text-[length:var(--text-table)] text-muted-foreground">
          {turn.user_message || "—"}
        </span>
      </button>
      {open ? (
        <div className="space-y-3 border-t border-border/60 px-3 py-3">
          <DetailBlock label="用户消息">
            <pre className="rounded-mark bg-foreground/5 p-2.5 font-mono text-[length:var(--text-mono)] leading-5 whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2">
              {turn.user_message || "—"}
            </pre>
          </DetailBlock>
          <DetailBlock label="模型回答">
            <pre className="rounded-mark bg-foreground/5 p-2.5 font-mono text-[length:var(--text-mono)] leading-5 whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2">
              {turn.answer || "—"}
            </pre>
          </DetailBlock>
          <div className="flex flex-wrap items-center gap-x-6 gap-y-1 text-[length:var(--text-table)]">
            <span>
              <span className="text-faint">模型</span>{" "}
              <span className="font-mono text-ink-2">{turn.model || "—"}</span>
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="text-faint">状态</span>
              <StatusLabel status={turn.status} />
            </span>
            {turn.error ? (
              <span className="text-destructive">
                错误：
                <span className="font-mono [overflow-wrap:anywhere]">{turn.error}</span>
              </span>
            ) : (
              <span className="text-faint">错误：—</span>
            )}
          </div>
          <DetailBlock label="工具调用">
            {turn.tool_calls.length === 0 ? (
              <span className="text-[length:var(--text-table)] text-faint">—</span>
            ) : (
              <div className="grid gap-2">
                {turn.tool_calls.map((call, index) => {
                  const truncated = toolCallTruncated(call);
                  return (
                    <div key={index} className="rounded-tag border border-border/70 bg-white/60 p-2.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono text-[length:var(--text-mono)] text-ink-2">
                          {toolCallName(call, index)}
                        </span>
                        {typeof call.ok === "boolean" ? (
                          <span
                            className={cn(
                              "text-[length:var(--text-caption)]",
                              call.ok ? "text-ok" : "text-destructive",
                            )}
                          >
                            {call.ok ? "成功" : "失败"}
                          </span>
                        ) : null}
                        {truncated ? (
                          <span className="rounded-chip border border-warn/30 bg-warn/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-warn">
                            已截断
                          </span>
                        ) : null}
                      </div>
                      {call.args !== undefined ? (
                        <div className="mt-1.5">
                          <div className="text-[length:var(--text-caption)] text-faint">入参</div>
                          <pre className="mt-0.5 max-h-[220px] overflow-y-auto rounded-mark bg-foreground/5 p-2 font-mono text-[length:var(--text-caption)] whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2">
                            {pretty(call.args)}
                          </pre>
                        </div>
                      ) : null}
                      {call.result !== undefined ? (
                        <div className="mt-1.5">
                          <div className="text-[length:var(--text-caption)] text-faint">
                            结果{truncated ? "（已截断）" : ""}
                          </div>
                          <pre className="mt-0.5 max-h-[220px] overflow-y-auto rounded-mark bg-foreground/5 p-2 font-mono text-[length:var(--text-caption)] whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2">
                            {pretty(call.result)}
                          </pre>
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            )}
          </DetailBlock>
          <DetailBlock label="诊断">
            {turn.diagnostics.length === 0 ? (
              <span className="text-[length:var(--text-table)] text-faint">—</span>
            ) : (
              <ul className="space-y-1">
                {turn.diagnostics.map((item, index) => (
                  <li
                    key={index}
                    className="rounded-mark bg-foreground/5 px-2 py-1 font-mono text-[length:var(--text-caption)] whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2"
                  >
                    {item}
                    {item.includes("已截断") ? <span className="ml-1.5 text-warn">已截断</span> : null}
                  </li>
                ))}
              </ul>
            )}
          </DetailBlock>
        </div>
      ) : null}
    </div>
  );
}

type SessionTurns = { loading: boolean; error: string | null; turns: ChatLogTurn[] };

/** #118 管理面对话日志：按会话查看、筛选、脱敏展开与 JSON 导出（只读）。 */
export function ChatLogs() {
  const permissions = usePermissions();
  const isPlatformAdmin = permissions.role === "platform_admin";

  const [conversationId, setConversationId] = useState("");
  const [accountId, setAccountId] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [status, setStatus] = useState<"" | ChatLogStatus>("");
  const [pageSize, setPageSize] = useState(20);
  const [offset, setOffset] = useState(0);
  const [refreshTick, setRefreshTick] = useState(0);

  const [accounts, setAccounts] = useState<AccountRow[]>([]);
  const [conversations, setConversations] = useState<ChatLogConversation[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [forbidden, setForbidden] = useState(false);

  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [expandedTurns, setExpandedTurns] = useState<Set<string>>(new Set());
  const [turnsByConversation, setTurnsByConversation] = useState<Record<string, SessionTurns>>({});

  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string | null>(null);

  const sessionControllers = useRef<Map<string, AbortController>>(new Map());
  const exportController = useRef<AbortController | null>(null);

  const filters = useMemo<ChatLogFilters>(
    () => ({
      conversationId: conversationId.trim(),
      accountId: isPlatformAdmin ? accountId : "",
      from,
      to,
      status,
    }),
    [conversationId, accountId, from, to, status, isPlatformAdmin],
  );

  const abortSessionLoads = useCallback(() => {
    for (const controller of sessionControllers.current.values()) controller.abort();
    sessionControllers.current.clear();
  }, []);

  const clearExpansions = useCallback(() => {
    abortSessionLoads();
    setExpanded(new Set());
    setExpandedTurns(new Set());
    setTurnsByConversation({});
  }, [abortSessionLoads]);

  // 筛选或刷新变化时先收起展开行并进入加载态；状态更新与 effect 拉取同批发生。
  const reload = () => {
    clearExpansions();
    setOffset(0);
    setLoading(true);
    setRefreshTick((value) => value + 1);
  };

  useEffect(() => {
    if (!isPlatformAdmin) return;
    let alive = true;
    listAccounts()
      .then((rows) => {
        if (alive) setAccounts(rows);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [isPlatformAdmin]);

  useEffect(() => {
    return () => {
      exportController.current?.abort();
      abortSessionLoads();
    };
  }, [abortSessionLoads]);

  useEffect(() => {
    const controller = new AbortController();
    let alive = true;
    fetchChatLogConversations(filters, { limit: pageSize, offset }, controller.signal)
      .then((data) => {
        if (!alive) return;
        setConversations(data.conversations);
        setTotal(data.total);
        setError(null);
        setForbidden(false);
      })
      .catch((e: unknown) => {
        if (!alive || isAbortError(e)) return;
        if (e instanceof ChatLogsRequestError && e.status === 403) {
          setForbidden(true);
          setConversations([]);
          setTotal(0);
          setError(null);
        } else {
          setError(e instanceof Error ? e.message : "读取对话日志失败");
        }
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
      controller.abort();
    };
  }, [filters, pageSize, offset, refreshTick]);

  const loadSessionTurns = async (targetConversationId: string) => {
    const controller = new AbortController();
    sessionControllers.current.set(targetConversationId, controller);
    setTurnsByConversation((prev) => ({
      ...prev,
      [targetConversationId]: { loading: true, error: null, turns: [] },
    }));
    try {
      const turns = await fetchAllConversationTurns(filters, targetConversationId, controller.signal);
      if (controller.signal.aborted) return;
      setTurnsByConversation((prev) => ({
        ...prev,
        [targetConversationId]: { loading: false, error: null, turns },
      }));
    } catch (e: unknown) {
      if (controller.signal.aborted || isAbortError(e)) return;
      const message = e instanceof Error ? e.message : "读取会话轮次失败";
      setTurnsByConversation((prev) => ({
        ...prev,
        [targetConversationId]: { loading: false, error: message, turns: [] },
      }));
    }
  };

  const toggleSession = (targetConversationId: string) => {
    if (expanded.has(targetConversationId)) {
      sessionControllers.current.get(targetConversationId)?.abort();
      sessionControllers.current.delete(targetConversationId);
      setExpanded((prev) => {
        const next = new Set(prev);
        next.delete(targetConversationId);
        return next;
      });
      return;
    }
    setExpanded((prev) => new Set(prev).add(targetConversationId));
    void loadSessionTurns(targetConversationId);
  };

  const toggleTurn = (key: string) => {
    setExpandedTurns((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const handleExport = async () => {
    exportController.current?.abort();
    const controller = new AbortController();
    exportController.current = controller;
    setExporting(true);
    setExportError(null);
    try {
      await downloadChatLogsExport(filters, controller.signal);
    } catch (e: unknown) {
      if (controller.signal.aborted || isAbortError(e)) return;
      // 403 无权限、422 超上限：显示后端提示并保留当前筛选
      setExportError(e instanceof Error ? e.message : "导出失败");
    } finally {
      if (exportController.current === controller) {
        exportController.current = null;
        setExporting(false);
      }
    }
  };

  const resetFilters = () => {
    reload();
    setConversationId("");
    setAccountId("");
    setFrom("");
    setTo("");
    setStatus("");
    setPageSize(20);
  };

  const accountLabel = (id: string | null): string => {
    if (!isPlatformAdmin) return "本人";
    if (!id) return "—";
    const found = accounts.find((item) => item.id === id);
    if (!found) return id;
    return found.display_name ? `${found.login_name} / ${found.display_name}` : found.login_name;
  };

  return (
    <>
      <div className="mb-5.5 flex flex-wrap items-start gap-4">
        <div className="min-w-0">
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">对话日志</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            平台管理员可查看与导出全部账号的对话记录，其他账号仅本人；日志已脱敏，不含密钥、密码与令牌明文。导出为当前筛选命中的全部轮次（最多 10000 条），不受当前分页限制。
          </p>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Button variant="outline" className="h-8.5" onClick={resetFilters}>
            <RotateCcw className="mr-1.5 size-3.5" /> 重置筛选
          </Button>
          <Button
            variant="outline"
            className="h-8.5"
            onClick={reload}
            disabled={loading}
          >
            <RefreshCw className={cn("mr-1.5 size-3.5", loading && "animate-spin")} /> 刷新
          </Button>
          <Button className="h-8.5 min-w-[78px]" onClick={() => void handleExport()} disabled={exporting}>
            <Download className="mr-1.5 size-3.5" /> {exporting ? "导出中…" : "导出"}
          </Button>
        </div>
      </div>

      <div className="glass mb-4 flex flex-wrap items-center gap-x-4 gap-y-2.5 rounded-card px-4.5 py-3">
        <Filter label="会话编号">
          <Input
            aria-label="会话编号"
            value={conversationId}
            onChange={(event) => {
              reload();
              setConversationId(event.target.value);
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter") reload();
            }}
            placeholder="精确匹配"
            className="h-8 w-[180px] rounded-ctl font-mono text-[length:var(--text-control)]"
          />
        </Filter>
        {isPlatformAdmin ? (
          <Filter label="账号">
            <Select
              value={accountId || ALL}
              onValueChange={(value) => {
                reload();
                setAccountId(value === ALL ? "" : value);
              }}
            >
              <SelectTrigger aria-label="账号" className={selectClass}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL}>全部</SelectItem>
                {(isPlatformAdmin ? accounts : []).map((account) => (
                  <SelectItem key={account.id} value={account.id}>
                    {account.login_name}
                    {account.display_name ? " / " + account.display_name : ""}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Filter>
        ) : null}
        <Filter label="时间范围">
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="w-[176px] shrink-0">
              <DateTimePicker
                value={from}
                onChange={(next) => {
                  reload();
                  setFrom(next);
                }}
                placeholder="开始时间"
                clearable
              />
            </div>
            <span className="text-faint">至</span>
            <div className="w-[176px] shrink-0">
              <DateTimePicker
                value={to}
                onChange={(next) => {
                  reload();
                  setTo(next);
                }}
                placeholder="结束时间"
                clearable
              />
            </div>
          </div>
        </Filter>
        <Filter label="状态">
          <Select
            value={status || ALL}
            onValueChange={(value) => {
              reload();
              setStatus(value === ALL ? "" : (value as ChatLogStatus));
            }}
          >
            <SelectTrigger aria-label="状态" className={selectClass}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {STATUS_OPTIONS.map((option) => (
                <SelectItem key={option.value || ALL} value={option.value || ALL}>
                  {option.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Filter>
      </div>

      {exportError ? (
        <div
          role="alert"
          className="mb-3 flex items-start gap-2 rounded-ctl border border-destructive/30 bg-destructive/5 px-3 py-2 text-[length:var(--text-table)] text-destructive"
        >
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          <span>导出失败：{exportError}</span>
        </div>
      ) : null}

      <div className="glass overflow-hidden rounded-card">
        {forbidden ? (
          <TableState
            kind="forbidden"
            title="无权限查看对话日志"
            description="当前账号没有对话权限（chat.use），请联系平台管理员。"
          />
        ) : loading && conversations.length === 0 ? (
          <TableState kind="loading" title="读取中…" />
        ) : error ? (
          <TableState
            kind="error"
            title={`读取失败：${error}`}
            onRetry={reload}
          />
        ) : conversations.length === 0 ? (
          <TableState
            kind="empty"
            title="没有符合条件的对话日志"
            description="调整筛选条件或重置筛选后再试。"
          />
        ) : (
          <Table>
            <TableHeader>
              <TableRow className="border-border hover:bg-transparent">
                <TableHead className="h-10 w-[44px] px-4.5">展开</TableHead>
                <TableHead className="w-[200px]">会话编号</TableHead>
                <TableHead className="w-[140px]">账号</TableHead>
                <TableHead className="w-[72px]">轮次数</TableHead>
                <TableHead className="w-[210px]">时间范围</TableHead>
                <TableHead className="w-[140px]">模型</TableHead>
                <TableHead className="pr-4.5">状态摘要</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {conversations.map((conversation) => {
                const open = expanded.has(conversation.conversation_id);
                const session = turnsByConversation[conversation.conversation_id];
                return (
                  <Fragment key={conversation.conversation_id}>
                    <TableRow className="h-11 border-border/60 hover:bg-white/60">
                      <TableCell className="px-4.5 py-2.5">
                        <button
                          type="button"
                          aria-label={
                            open
                              ? "收起会话 " + conversation.conversation_id
                              : "展开会话 " + conversation.conversation_id
                          }
                          aria-expanded={open}
                          onClick={() => toggleSession(conversation.conversation_id)}
                          className="inline-flex size-7 items-center justify-center rounded-tag text-muted-foreground transition hover:bg-primary/8 hover:text-primary focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:outline-none"
                        >
                          {open ? <ChevronDown className="size-4" /> : <ChevronRight className="size-4" />}
                        </button>
                      </TableCell>
                      <TableCell
                        className="max-w-[200px] truncate font-mono text-[length:var(--text-mono)] text-ink-2"
                        title={conversation.conversation_id}
                      >
                        {conversation.conversation_id}
                      </TableCell>
                      <TableCell
                        className="max-w-[140px] truncate text-[length:var(--text-table)] text-ink-2"
                        title={accountLabel(conversation.account_id)}
                      >
                        {accountLabel(conversation.account_id)}
                      </TableCell>
                      <TableCell className="font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">
                        {conversation.turn_count}
                      </TableCell>
                      <TableCell className="font-mono text-[length:var(--text-mono)] tabular-nums text-ink-2">
                        <div>{utcStampOrDash(conversation.first_ts)}</div>
                        <div className="text-faint">{utcStampOrDash(conversation.last_ts)}</div>
                      </TableCell>
                      <TableCell
                        className="max-w-[140px] truncate font-mono text-[length:var(--text-mono)] text-ink-2"
                        title={conversation.models.join("、")}
                      >
                        {conversation.models.length > 0 ? conversation.models.join("、") : "—"}
                      </TableCell>
                      <TableCell className="pr-4.5 whitespace-normal">
                        <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
                          {conversation.statuses.length > 0 ? (
                            conversation.statuses.map((item) => <StatusLabel key={item} status={item} />)
                          ) : (
                            <span className="text-faint">—</span>
                          )}
                        </div>
                      </TableCell>
                    </TableRow>
                    {open ? (
                      <TableRow className="border-border/60 bg-white/40 hover:bg-white/40">
                        <TableCell colSpan={7} className="px-4.5 py-3 whitespace-normal">
                          {session?.loading ? (
                            <TableState kind="loading" title="读取会话轮次…" compact />
                          ) : session?.error ? (
                            <TableState
                              kind="error"
                              title={`读取轮次失败：${session.error}`}
                              onRetry={() => void loadSessionTurns(conversation.conversation_id)}
                              compact
                            />
                          ) : !session || session.turns.length === 0 ? (
                            <TableState kind="empty" title="这个条件下该会话没有命中轮次。" compact />
                          ) : (
                            <div className="space-y-2">
                              {session.turns.map((turn) => {
                                const key = conversation.conversation_id + ":" + turn.id;
                                return (
                                  <TurnCard
                                    key={key}
                                    turn={turn}
                                    open={expandedTurns.has(key)}
                                    onToggle={() => toggleTurn(key)}
                                  />
                                );
                              })}
                            </div>
                          )}
                        </TableCell>
                      </TableRow>
                    ) : null}
                  </Fragment>
                );
              })}
            </TableBody>
          </Table>
        )}
      </div>

      <TablePagination
        total={total}
        offset={offset}
        limit={pageSize}
        disabled={loading}
        onChange={(next) => {
          setLoading(true);
          setOffset(next);
        }}
      >
        <span>每页</span>
        <Select
          value={String(pageSize)}
          onValueChange={(value) => {
            setLoading(true);
            setPageSize(Number(value));
            setOffset(0);
          }}
        >
          <SelectTrigger aria-label="每页条数" className="h-7 rounded-ctl text-[length:var(--text-control)]">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {PAGE_SIZES.map((size) => (
              <SelectItem key={size} value={String(size)}>
                {size}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </TablePagination>
    </>
  );
}
