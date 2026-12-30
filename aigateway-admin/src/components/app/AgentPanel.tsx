import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowUp, Loader2, Square } from "pulsoicon-react";
import { Badge } from "@/components/ui/badge";
import { A2uiSurface, applyA2ui, emptySurface, type A2uiState } from "@/components/app/a2ui/A2uiSurface";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { ReloadConfirmDialog } from "@/components/app/ReloadConfirmDialog";
import { AccountActionDialog } from "@/components/app/AccountActionDialog";
import { BackupConfirmDialog } from "@/components/app/BackupConfirmDialog";
import { ChatLifecycleDialog } from "@/components/app/ChatLifecycleDialog";
import { ProviderModelSyncDialog } from "@/components/app/ProviderModelSyncDialog";
import { UsageRebuildConfirmDialog } from "@/components/app/UsageRebuildConfirmDialog";
import { TrackingDecisionDialog, type TrackingDecision } from "@/components/app/TrackingDecisionDialog";
import { MarkdownText } from "@/components/app/MarkdownText";
import {
  chatEventErrorText,
  chatStreamEndNotice,
  fetchChatInfo,
  fetchConversation,
  postChat,
  type ChatInfo,
} from "@/lib/chat";
import { buildChatFormOutcome, type AccountAction, type ChatApiAction } from "@/lib/chatFormOps";
import { retryTrackingSource, triggerTrackingRun } from "@/lib/tracking";
import { formatTrackingRunNotice } from "@/lib/trackingChat";
import {
  ackAlert,
  createAlertSilence,
  endAlertSilence,
  evaluateAlerts,
  saveAlertChannel,
  saveAlertRule,
} from "@/lib/v12";
import { runCostAllocation } from "@/lib/subscriptions";
import { formErrorMap, validateForm } from "@/lib/formValidation";

type Turn = {
  role: "user" | "assistant";
  text: string;
  surface: A2uiState;
  tools: string[];
  diagnostics: string[];
  error: string | null;
};

type Pending = {
  title: string;
  ops: Record<string, unknown>[];
  proposalId?: string;
  form?: { kind: string; values: Record<string, string> };
};

const STORAGE_KEY = "agw.chat.conversation";

/** 右侧对话面板（M12.1）：真通道、真渲染。写操作只出计划，落库仍要人点确认。 */
export function AgentPanelContent({ insetForClose = false }: { insetForClose?: boolean }) {
  const [info, setInfo] = useState<ChatInfo | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [streaming, setStreaming] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [reloadOpen, setReloadOpen] = useState(false);
  const [accountAction, setAccountAction] = useState<AccountAction | null>(null);
  const [backupOpen, setBackupOpen] = useState(false);
  const [usageRebuildOpen, setUsageRebuildOpen] = useState(false);
  const [trackingDecision, setTrackingDecision] = useState<TrackingDecision | null>(null);
  const [lifecycleOpen, setLifecycleOpen] = useState(false);
  const [modelSync, setModelSync] = useState<{ providerId: string; providerName: string } | null>(null);
  const [invite, setInvite] = useState<{ loginName: string; url: string } | null>(null);
  const [secret, setSecret] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [truncatedNotice, setTruncatedNotice] = useState(false);
  const [resetNotice, setResetNotice] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({});
  const conversationRef = useRef<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    fetchChatInfo()
      .then(setInfo)
      .catch(() => setInfo(null));
    const stored = window.localStorage.getItem(STORAGE_KEY);
    if (stored) {
      conversationRef.current = stored;
      // 刷新后只取回文字历史；A2UI 的表格与表单是「当时那一轮」的东西，不重放。
      fetchConversation(stored).then((state) => {
        setTruncatedNotice(state.truncated);
        setResetNotice(state.reset);
        const messages = state.messages;
        if (messages.length === 0) return;
        setTurns(messages.map((message) => ({ role: message.role, text: message.content, surface: emptySurface, tools: [], diagnostics: [], error: null })));
      });
    }
  }, []);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, [turns, streaming]);

  const patchLast = useCallback((patch: (turn: Turn) => Turn) => {
    setTurns((current) => {
      if (current.length === 0) return current;
      const next = current.slice();
      next[next.length - 1] = patch(next[next.length - 1]);
      return next;
    });
  }, []);

  const send = async () => {
    const message = input.trim();
    if (!message || streaming || !info) return;
    setInput("");
    setNotice(null);
    setTurns((current) => [
      ...current,
      { role: "user", text: message, surface: emptySurface, tools: [], diagnostics: [], error: null },
      { role: "assistant", text: "", surface: emptySurface, tools: [], diagnostics: [], error: null },
    ]);
    setStreaming(true);
    const controller = new AbortController();
    abortRef.current = controller;
    let receivedDone = false;
    let hasError = false;
    try {
      await postChat(
        message,
        conversationRef.current,
        (event) => {
          // 停止（或已切到别的流）后不再消费该流的后续事件，保留已显示的文本。
          if (abortRef.current !== controller) return;
          // 每轮首帧就带会话编号：事件分发前统一保存，停止之后刷新仍能取回该会话。
          const id = String(event.data.conversation_id ?? "");
          if (id) {
            conversationRef.current = id;
            window.localStorage.setItem(STORAGE_KEY, id);
          }
          if (event.event === "text.delta") {
            const text = String(event.data.text ?? "");
            if (text) patchLast((turn) => ({ ...turn, text: turn.text + text }));
          } else if (event.event === "a2ui") {
            patchLast((turn) => ({ ...turn, surface: applyA2ui(turn.surface, event.data) }));
          } else if (event.event === "tool.call") {
            patchLast((turn) => ({ ...turn, tools: [...turn.tools, String(event.data.name ?? "")] }));
          } else if (event.event === "error") {
            hasError = true;
            patchLast((turn) => ({ ...turn, error: chatEventErrorText(event.data) }));
          } else if (event.event === "done") {
            receivedDone = true;
            if (event.data.reset === true) {
              setResetNotice(true);
              setTruncatedNotice(false);
            }
            if (event.data.truncated === true) setTruncatedNotice(true);
            const diagnostics = Array.isArray(event.data.diagnostics)
              ? event.data.diagnostics.map((item) => String(item))
              : [];
            patchLast((turn) => ({ ...turn, diagnostics }));
          }
        },
        controller.signal
      );
      // 流正常结束但没收到 done（非主动停止、无错误）时也要结束等待并给出提示
      const endNotice = chatStreamEndNotice({ receivedDone, stopped: controller.signal.aborted, hasError });
      if (endNotice) patchLast((turn) => ({ ...turn, error: endNotice }));
    } catch (error) {
      const aborted = error instanceof DOMException && error.name === "AbortError";
      patchLast((turn) => ({ ...turn, error: aborted ? "已停止" : error instanceof Error ? error.message : "对话失败" }));
    } finally {
      setStreaming(false);
      abortRef.current = null;
    }
  };

  const stop = () => {
    const controller = abortRef.current;
    if (!controller) return;
    abortRef.current = null;
    controller.abort();
  };

  const handleApiAction = async (action: ChatApiAction) => {
    if (action.kind === "subscription_lifecycle_run") {
      setLifecycleOpen(true);
      return;
    }
    setNotice(null);
    try {
      if (action.kind === "alert_channel_upsert") {
        await saveAlertChannel(action.body);
        setNotice("通知渠道已保存：" + action.id);
      } else if (action.kind === "alert_rule_upsert") {
        await saveAlertRule(action.body);
        setNotice("告警规则已保存：" + action.id);
      } else if (action.kind === "alert_silence_add") {
        const start = new Date();
        const end = new Date(start.getTime() + action.hours * 3_600_000);
        await createAlertSilence({
          reason: action.reason,
          starts_at: start.toISOString(),
          ends_at: end.toISOString(),
          kinds: action.kinds,
        });
        setNotice("静默窗口已创建，持续 " + action.hours + " 小时");
      } else if (action.kind === "alert_silence_end") {
        await endAlertSilence(action.id);
        setNotice("已结束静默窗口：" + action.id);
      } else if (action.kind === "alert_event_ack") {
        await ackAlert(action.id);
        setNotice("已确认告警事件：" + action.id);
      } else if (action.kind === "alert_evaluate") {
        const result = await evaluateAlerts();
        setNotice("评估完成，新建 " + result.created.length + " 条告警事件");
      } else if (action.kind === "cost_allocation_run") {
        const result = await runCostAllocation(action.period);
        setNotice("分摊草稿已重算：" + action.period + " · 状态 " + result.status + " · 行 " + (result.lines?.length ?? 0));
      }
    } catch (error) {
      setNotice("操作失败：" + (error instanceof Error ? error.message : "未知错误"));
    }
  };

  /** 表单提交：校验、拼 ops 与结果路由在 chatFormOps（纯函数，可注入依赖）；这里只执行副作用，不写库。 */
  const onAction = async (name: string, values: Record<string, string>, defaults: Record<string, string>) => {
    const actionKind = name.startsWith("plan_") ? name.slice(5) : "";
    setFieldErrors({});
    if (actionKind) {
      let validation;
      try {
        validation = await validateForm(actionKind, values);
      } catch (error) {
        setNotice("表单校验失败：" + (error instanceof Error ? error.message : "未知错误"));
        return;
      }
      if (!validation.ok) {
        const errors = formErrorMap(validation.errors);
        setFieldErrors(errors);
        setNotice(validation.detail || "表单校验未通过，请检查字段");
        return;
      }
    }
    const outcome = await buildChatFormOutcome(name, values, defaults);
    if (outcome.type === "notice") {
      setNotice(outcome.text);
    } else if (outcome.type === "pending") {
      setPending({
        title: outcome.title,
        ops: outcome.ops,
        proposalId: outcome.proposalId,
        form: actionKind ? { kind: actionKind, values } : undefined,
      });
    } else if (outcome.type === "reload") {
      setReloadOpen(true);
    } else if (outcome.type === "backup") {
      setBackupOpen(true);
    } else if (outcome.type === "usageRebuild") {
      setUsageRebuildOpen(true);
    } else if (outcome.type === "trackingDecision") {
      setTrackingDecision(outcome.decision);
    } else if (outcome.type === "accountAction") {
      setAccountAction(outcome.action);
    } else if (outcome.type === "trackingRun") {
      setNotice(null);
      try {
        const result = outcome.providerId && outcome.sourceId
          ? await retryTrackingSource(outcome.providerId, outcome.sourceId)
          : await triggerTrackingRun(outcome.providerId ? { provider_id: outcome.providerId } : undefined);
        setNotice(formatTrackingRunNotice(result, { providerId: outcome.providerId, sourceId: outcome.sourceId }));
      } catch (error) {
        setNotice(error instanceof Error ? "跟踪运行失败：" + error.message : "跟踪运行失败");
      }
    } else if (outcome.type === "apiAction") {
      await handleApiAction(outcome.action);
    } else if (outcome.type === "modelSync") {
      setModelSync({ providerId: outcome.providerId, providerName: outcome.providerName });
    }
  };

  const configured = info?.configured === true;

  return (
    <div className="flex h-full w-full flex-col bg-white/50 backdrop-blur-[22px]">
      <div className={`flex h-15 shrink-0 items-center gap-2.5 border-b border-border px-4.5 ${insetForClose ? "pr-12" : ""}`}>
        <div className="size-4.5 rounded-md bg-gradient-to-br from-primary to-primary/80" />
        <b className="text-[length:var(--text-page-desc)]">Agent</b>
        {info ? (
          <Badge variant="outline" className="ml-auto h-6.5 rounded-full border-border bg-white/70 px-2.5 text-[length:var(--text-table)] font-normal text-ink-2">
            {info.model}
          </Badge>
        ) : null}
        {info && !configured ? (
          <Badge variant="outline" className="h-6.5 rounded-full border-warn/40 bg-warn/10 px-2.5 text-[length:var(--text-table)] font-normal text-warn">
            未配置
          </Badge>
        ) : null}
      </div>

      {info && !configured ? (
        <div className="border-b border-warn/30 bg-warn/8 px-4.5 py-2 text-[length:var(--text-table)] leading-relaxed text-warn">
          对话通道未配置：在管理面进程的环境变量里设 <code className="font-mono">CHAT_LLM_API_KEY</code>（或{" "}
          <code className="font-mono">DEEPSEEK_API_KEY</code>），重启后可用。
        </div>
      ) : null}

      {truncatedNotice || resetNotice ? (
        <div
          role="status"
          className="space-y-1 border-b border-border bg-white/60 px-4.5 py-2 text-[length:var(--text-table)] leading-relaxed text-muted-foreground"
        >
          {truncatedNotice ? (
            <p>
              {info?.history_limit
                ? `已省略更早内容，仅保留最近 ${info.history_limit} 条消息作为上下文`
                : "已省略更早内容，仅保留最近几轮上下文"}
            </p>
          ) : null}
          {resetNotice ? <p>上下文已重置，已开始新会话，之前的内容不再发送给模型</p> : null}
        </div>
      ) : null}

      <div className="flex-1 space-y-3.5 overflow-auto p-4.5">
        {turns.length === 0 ? (
          <div className="space-y-2 text-[length:var(--text-page-desc)] leading-relaxed text-muted-foreground">
            <p>可以问运行数据，也可以让我出一张表单来新增接入点或签发密钥。</p>
            <ul className="space-y-1 text-[length:var(--text-table)] text-faint">
              <li>「今天各组织调了多少」→ 图表 + 明细表</li>
              <li>「哪些密钥在用」→ 密钥表格</li>
              <li>「给 deepseek 加个备用接入点」→ 预填表单，提交后走预览确认</li>
            </ul>
          </div>
        ) : null}

        {turns.map((turn, index) =>
          turn.role === "user" ? (
            <div key={index} className="ml-auto max-w-[88%] rounded-2xl border border-border bg-white/90 px-3.5 py-2.5 text-[length:var(--text-body)] text-ink-2">
              {turn.text}
            </div>
          ) : (
            <div key={index} className="space-y-2.5 text-[length:var(--text-body)] text-ink-2">
              {turn.tools.length > 0 ? (
                <div className="text-[length:var(--text-table)] text-faint">查了：{turn.tools.join("、")}</div>
              ) : null}
              {turn.text ? <MarkdownText text={turn.text} /> : null}
              {turn.surface.surfaceId ? <A2uiSurface state={turn.surface} onAction={onAction} errors={fieldErrors} /> : null}
              {turn.error ? (
                <div className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{turn.error}</div>
              ) : null}
              {turn.diagnostics.length > 0 ? (
                <details className="rounded-ctl border border-border/60 bg-white/60 px-2.5 py-1.5 text-[length:var(--text-caption)] text-faint">
                  <summary className="cursor-pointer select-none">本轮诊断（{turn.diagnostics.length} 条）</summary>
                  <ul className="mt-1 max-h-48 space-y-1 overflow-y-auto">
                    {turn.diagnostics.map((item, diagIndex) => (
                      <li
                        key={diagIndex}
                        className="font-mono text-[length:var(--text-caption)] whitespace-pre-wrap [overflow-wrap:anywhere] text-ink-2"
                      >
                        {item}
                      </li>
                    ))}
                  </ul>
                </details>
              ) : null}
              {streaming && index === turns.length - 1 && !turn.text && !turn.error ? (
                <div className="flex items-center gap-2 text-[length:var(--text-table)] text-faint">
                  <Loader2 animated={false} className="size-3.5 animate-spin" /> 正在想…
                </div>
              ) : null}
            </div>
          )
        )}
        <div ref={bottomRef} />
      </div>

      {notice ? <div className="border-t border-border px-4.5 py-1.5 text-[length:var(--text-caption)] text-faint">{notice}</div> : null}

      {invite ? (
        <div className="border-t border-primary/25 bg-primary/5 px-4.5 py-3">
          <div className="flex items-center justify-between gap-2">
            <b className="text-[length:var(--text-table)] text-primary">一次性邀请链接，只显示这一次</b>
            <button
              type="button"
              className="text-[length:var(--text-caption)] text-faint underline underline-offset-2"
              onClick={() => setInvite(null)}
            >
              我已保存
            </button>
          </div>
          <p className="mt-1 text-[length:var(--text-caption)] text-faint">
            {invite.loginName} 的邀请链接只在此处显示，7 天内有效且只能使用一次；关闭后不再出现，也不进对话记录与日志。
          </p>
          <code className="mt-1.5 block break-all rounded-ctl border border-border bg-white px-2 py-1.5 font-mono text-[length:var(--text-mono)]">
            {invite.url}
          </code>
          <button
            type="button"
            className="mt-1.5 text-[length:var(--text-caption)] text-primary underline underline-offset-2"
            onClick={() => void navigator.clipboard?.writeText(invite.url).catch(() => undefined)}
          >
            复制链接
          </button>
        </div>
      ) : null}

      {secret ? (
        <div className="border-t border-warn/30 bg-warn/6 px-4.5 py-3">
          <div className="flex items-center justify-between">
            <b className="text-[length:var(--text-table)] text-warn">密钥明文，只显示这一次</b>
            <button
              type="button"
              className="text-[length:var(--text-caption)] text-faint underline underline-offset-2"
              onClick={() => setSecret(null)}
            >
              我已保存
            </button>
          </div>
          <code className="mt-1.5 block break-all rounded-ctl border border-border bg-white px-2 py-1.5 font-mono text-[length:var(--text-mono)]">
            {secret}
          </code>
          <p className="mt-1 text-[length:var(--text-caption)] text-faint">关掉或刷新就再也拿不回来；库里只存哈希。</p>
        </div>
      ) : null}

      <div className="border-t border-border px-4.5 py-3.5">
        <div className="flex items-center gap-2.5 rounded-full border border-border bg-white/80 py-2.5 pr-2 pl-3.5 text-[length:var(--text-section-title)]">
          <input
            className="flex-1 bg-transparent outline-none placeholder:text-faint"
            placeholder="描述要改什么，或问「哪个上游在报错」…"
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                void send();
              }
            }}
            disabled={info === null}
          />
          {streaming ? (
            <button type="button" aria-label="停止" onClick={stop} className="grid size-6.5 place-items-center rounded-full bg-foreground/80 text-white">
              <Square className="size-3" />
            </button>
          ) : (
            <button
              type="button"
              aria-label="发送"
              onClick={() => void send()}
              disabled={info === null || !input.trim()}
              className="grid size-6.5 place-items-center rounded-full bg-primary text-white disabled:opacity-40"
            >
              <ArrowUp className="size-3" />
            </button>
          )}
        </div>
        <div className="mt-2 text-center text-[length:var(--text-caption)] text-faint">写操作先出计划，确认后落库</div>
      </div>

      <PlanApplyDialog
        open={pending !== null}
        onOpenChange={(open) => {
          if (!open) setPending(null);
        }}
        title={pending?.title ?? ""}
        ops={pending?.ops ?? null}
        proposalId={pending?.proposalId}
        form={pending?.form ?? null}
        onApplied={() => setPending(null)}
        onSecret={(value) => setSecret(value)}
      />
      <ReloadConfirmDialog open={reloadOpen} onOpenChange={setReloadOpen} />
      <AccountActionDialog
        open={accountAction !== null}
        action={accountAction}
        onOpenChange={(open) => {
          if (!open) setAccountAction(null);
        }}
        onInvite={(loginName, url) => setInvite({ loginName, url })}
      />
      <BackupConfirmDialog open={backupOpen} onOpenChange={setBackupOpen} />
      {usageRebuildOpen ? (
        <UsageRebuildConfirmDialog open={usageRebuildOpen} onOpenChange={setUsageRebuildOpen} />
      ) : null}
      <TrackingDecisionDialog
        open={trackingDecision !== null}
        onOpenChange={(open) => {
          if (!open) setTrackingDecision(null);
        }}
        decision={trackingDecision}
        onDone={() => setNotice("已处理跟踪提案")}
      />
      <ChatLifecycleDialog open={lifecycleOpen} onOpenChange={setLifecycleOpen} onDone={setNotice} />
      {modelSync ? (
        <ProviderModelSyncDialog
          open
          onOpenChange={(open) => {
            if (!open) setModelSync(null);
          }}
          providerId={modelSync.providerId}
          providerName={modelSync.providerName}
          onPropose={(title, ops) => {
            setModelSync(null);
            setPending({ title, ops });
          }}
        />
      ) : null}
    </div>
  );
}
