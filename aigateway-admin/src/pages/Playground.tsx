import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, RefreshCw, RotateCcw, Send, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { MarkdownText } from "@/components/app/MarkdownText";
import { PlaygroundTrace } from "@/components/app/PlaygroundTrace";
import { fetchSystemConfig } from "@/lib/changes";
import { formatMicrosAmount } from "@/lib/money";
import {
  executePlaygroundRequest,
  fetchPlaygroundModelCapabilities,
  fetchPlaygroundModels,
  fetchPlaygroundPreflight,
  hashPlaygroundKey,
  type PlaygroundModelCapability,
  type PlaygroundPreflight,
} from "@/lib/playground";
import { takePlaygroundHandoffKey } from "@/lib/playgroundHandoff";
import {
  PLAYGROUND_PROTOCOLS,
  buildClientSnippets,
  describeFetchError,
  describeHttpError,
  getPlaygroundProtocol,
  isTokenLimitStopReason,
  type PlaygroundHistoryMessage,
  type PlaygroundModel,
  type PlaygroundProtocolId,
  type PlaygroundReply,
  type StreamEvent,
} from "@/lib/playgroundProtocols";
import { cn } from "@/lib/utils";

const EFFORT_LABELS: Record<string, string> = {
  minimal: "极低（minimal）",
  low: "低（low）",
  medium: "中（medium）",
  high: "高（high）",
  xhigh: "很高（xhigh）",
  max: "最高（max）",
  ultra: "最高（ultra）",
};
const FALLBACK_EFFORTS = ["low", "high", "max"];

type LaneId = "a" | "b";
type LaneSpec = {
  id: LaneId;
  protocolId: PlaygroundProtocolId;
  model: string;
  thinking: string;
  protocolLabel: string;
};
type LaneResult = {
  reply: PlaygroundReply | null;
  requestId: string | null;
  error: string | null;
  sending: boolean;
};
type LaneRun = LaneResult & { model: string; protocolLabel: string };
type Turn = {
  id: number;
  prompt: string;
  compare: boolean;
  lanes: Partial<Record<LaneId, LaneRun>>;
};

type ThinkingOption = { value: string; label: string };
type ModelMeta = { registered: boolean; matched: boolean; levels: string[]; defaultLevel: string | null };

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function modelMetaFor(capabilities: PlaygroundModelCapability[], modelName: string): ModelMeta {
  const name = modelName.trim();
  const matches = name ? capabilities.filter((item) => item.model_name === name) : [];
  const registered = matches.some((item) => Array.isArray(item.effort_levels));
  const seen = new Set<string>();
  for (const item of matches) {
    for (const level of item.effort_levels ?? []) seen.add(level);
  }
  const levels = registered ? [...seen] : FALLBACK_EFFORTS;
  const defaultLevel = matches.map((item) => item.effort_default).find(Boolean) ?? null;
  return { registered, matched: matches.length > 0, levels, defaultLevel };
}

function thinkingOptionsFor(meta: ModelMeta): ThinkingOption[] {
  const options: ThinkingOption[] = [
    {
      value: "default",
      label: meta.defaultLevel ? "跟随模型（默认 " + meta.defaultLevel + "）" : "跟随模型默认",
    },
    { value: "off", label: "关闭思考" },
  ];
  const listed = new Set(options.map((option) => option.value));
  for (const level of meta.levels) {
    if (listed.has(level)) continue;
    listed.add(level);
    options.push({ value: level, label: EFFORT_LABELS[level] ?? level });
  }
  return options;
}

function effectiveThinkingFor(options: ThinkingOption[], current: string): string {
  return options.some((option) => option.value === current) ? current : "default";
}

/** 从已完成的轮次里取某条通道的上下文：只回放有正文的助手回复。 */
function historyForLane(turns: Turn[], laneId: LaneId): PlaygroundHistoryMessage[] {
  const history: PlaygroundHistoryMessage[] = [];
  for (const turn of turns) {
    const text = turn.lanes[laneId]?.reply?.text?.trim();
    if (!text) continue;
    history.push({ role: "user", content: turn.prompt });
    history.push({ role: "assistant", content: text });
  }
  return history;
}

function remainingText(limit: number | null, remaining: number | null | undefined): string {
  if (limit === null) return "不限";
  if (remaining === null || remaining === undefined) return "—";
  return remaining < 0 ? "超支 " + Math.abs(remaining) : "余 " + remaining;
}

function ReplyCard({
  laneLabel,
  reply,
  sending,
  error,
  testIdPrefix,
}: {
  laneLabel: string;
  reply: PlaygroundReply | null;
  sending: boolean;
  error: string | null;
  testIdPrefix: string | null;
}) {
  const [reasoningOpen, setReasoningOpen] = useState(true);
  const attr = (name: string) => (testIdPrefix ? `${testIdPrefix}-${name}` : undefined);
  const truncated = reply ? isTokenLimitStopReason(reply.stopReason) : false;
  const totalTokens =
    reply && (reply.inputTokens !== null || reply.outputTokens !== null)
      ? `输入 ${reply.inputTokens ?? "—"} / 输出 ${reply.outputTokens ?? "—"} 令牌`
      : null;

  return (
    <div
      className="w-full min-w-0 space-y-2.5 rounded-2xl rounded-bl-md border border-border/50 bg-background/60 px-3.5 py-3"
      data-testid={attr("reply")}
    >
      <div className="flex flex-wrap items-center gap-2 text-[length:var(--text-caption)] text-muted-foreground">
        <span className="font-semibold text-foreground">{laneLabel}</span>
        {sending ? <span>生成中…</span> : null}
        {reply?.stopReason && !truncated ? <span className="font-mono">{reply.stopReason}</span> : null}
      </div>

      {reply?.reasoning ? (
        <div className="rounded-lg border border-border/60 bg-foreground/[0.02]">
          <button
            type="button"
            className="flex w-full items-center gap-1.5 px-3 py-2 text-left text-[length:var(--text-caption)] text-muted-foreground"
            onClick={() => setReasoningOpen((open) => !open)}
            data-testid={attr("reasoning-toggle")}
          >
            {reasoningOpen ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />}
            思考过程 · {reply.reasoning.length} 字
          </button>
          {reasoningOpen ? (
            <pre
              className="max-h-[260px] overflow-auto whitespace-pre-wrap break-words border-t border-border/50 px-3 py-2 font-mono text-[length:var(--text-caption)] text-ink-2"
              data-testid={attr("reasoning")}
            >
              {reply.reasoning}
            </pre>
          ) : null}
        </div>
      ) : null}

      {reply && reply.text ? (
        <div data-testid={attr("reply-text")}>
          <MarkdownText text={reply.text} />
        </div>
      ) : reply && sending ? (
        <p className="text-[length:var(--text-table)] text-muted-foreground">
          {reply.reasoning ? "思考中，等待正文…" : "等待响应…"}
        </p>
      ) : reply ? (
        <p className="text-[length:var(--text-table)] text-muted-foreground" data-testid={attr("empty-reply")}>
          {reply.reasoning ? "模型只返回了思考过程，没有正文。" : "模型返回了空文本。"}
        </p>
      ) : sending ? (
        <p className="text-[length:var(--text-table)] text-muted-foreground">正在思考…</p>
      ) : null}

      {truncated ? (
        <p
          className="rounded-lg border border-warn/30 bg-warn/5 px-3 py-2 text-[length:var(--text-section-title)] text-warn"
          data-testid={attr("truncated")}
        >
          输出达到最大令牌上限（思考与正文共用额度）：调大左侧「最大输出令牌」或降低「思考深度」。
        </p>
      ) : null}

      {totalTokens ? (
        <div className="flex justify-end border-t border-border/50 pt-2">
          <span className="font-mono text-[length:var(--text-caption)] text-muted-foreground" data-testid={attr("tokens")}>
            {totalTokens}
          </span>
        </div>
      ) : null}

      {error ? (
        <p
          className="rounded-lg border border-[#c0392b]/30 bg-[#c0392b]/5 px-3 py-2 text-[length:var(--text-section-title)] text-[#c0392b]"
          data-testid={attr("error")}
        >
          {error}
        </p>
      ) : null}
    </div>
  );
}

/** Playground：浏览器直连网关 /v1/*，密钥只留在页面内存，不写存储、不进管理面。 */
export function Playground() {
  const [gatewayUrl, setGatewayUrl] = useState("");
  const [protocolId, setProtocolId] = useState<PlaygroundProtocolId>("anthropic_messages");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  const [thinking, setThinking] = useState("default");
  const [compareEnabled, setCompareEnabled] = useState(false);
  const [compareProtocolId, setCompareProtocolId] = useState<PlaygroundProtocolId>("openai_chat");
  const [compareModel, setCompareModel] = useState("");
  const [compareThinking, setCompareThinking] = useState("default");
  const [prompt, setPrompt] = useState("");
  const [maxTokens, setMaxTokens] = useState("8192");
  const [temperature, setTemperature] = useState("");
  const [stream, setStream] = useState(true);
  const [models, setModels] = useState<PlaygroundModel[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsError, setModelsError] = useState<string | null>(null);
  const [capabilities, setCapabilities] = useState<PlaygroundModelCapability[]>([]);
  const [sending, setSending] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [inspectorTab, setInspectorTab] = useState<"trace" | "snippets">("trace");
  const [preflightLanes, setPreflightLanes] = useState<Partial<Record<LaneId, PlaygroundPreflight>>>({});
  const [preflightLoading, setPreflightLoading] = useState(false);
  const [preflightError, setPreflightError] = useState<string | null>(null);
  const abortRef = useRef<AbortController[]>([]);
  const preflightSeq = useRef(0);
  const nextTurnId = useRef(1);

  useEffect(() => {
    const handoff = takePlaygroundHandoffKey();
    if (handoff) setApiKey(handoff);
  }, []);

  useEffect(() => {
    let alive = true;
    fetchSystemConfig()
      .then((cfg) => {
        if (alive) setGatewayUrl(cfg.gateway_public_url || cfg.gateway_base_url || "");
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    fetchPlaygroundModelCapabilities()
      .then((items) => {
        if (alive) setCapabilities(items);
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    return () => {
      for (const controller of abortRef.current) controller.abort();
    };
  }, []);

  const protocol = getPlaygroundProtocol(protocolId);
  const compareProtocol = getPlaygroundProtocol(compareProtocolId);

  const parsedMaxTokens = Number(maxTokens);
  const parsedTemperature = temperature.trim() === "" ? null : Number(temperature);

  const modelMeta = useMemo(() => modelMetaFor(capabilities, model), [capabilities, model]);
  const compareMeta = useMemo(() => modelMetaFor(capabilities, compareModel), [capabilities, compareModel]);
  const thinkingOptions = useMemo(() => thinkingOptionsFor(modelMeta), [modelMeta]);
  const compareThinkingOptions = useMemo(() => thinkingOptionsFor(compareMeta), [compareMeta]);
  const effectiveThinking = effectiveThinkingFor(thinkingOptions, thinking);
  const effectiveCompareThinking = effectiveThinkingFor(compareThinkingOptions, compareThinking);

  const refreshPreflight = useCallback(async () => {
    const seq = ++preflightSeq.current;
    const primaryModel = model.trim();
    if (!primaryModel) {
      setPreflightLanes({});
      setPreflightError(null);
      setPreflightLoading(false);
      return;
    }
    const specs: { id: LaneId; model: string; protocolId: PlaygroundProtocolId }[] = [
      { id: "a", model: primaryModel, protocolId },
    ];
    if (compareEnabled && compareModel.trim()) {
      specs.push({ id: "b", model: compareModel.trim(), protocolId: compareProtocolId });
    }
    setPreflightLoading(true);
    setPreflightError(null);
    try {
      const keyHash = await hashPlaygroundKey(apiKey.trim());
      if (seq !== preflightSeq.current) return;
      const results = await Promise.all(
        specs.map(async (spec) => {
          const data = await fetchPlaygroundPreflight({
            model: spec.model,
            entry_format: spec.protocolId,
            ...(keyHash ? { key_hash: keyHash } : {}),
          });
          return [spec.id, data] as const;
        }),
      );
      if (seq !== preflightSeq.current) return;
      setPreflightLanes(Object.fromEntries(results) as Partial<Record<LaneId, PlaygroundPreflight>>);
    } catch (err) {
      if (seq !== preflightSeq.current) return;
      setPreflightError(errorText(err));
    } finally {
      if (seq === preflightSeq.current) setPreflightLoading(false);
    }
  }, [apiKey, compareEnabled, compareModel, compareProtocolId, model, protocolId]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void refreshPreflight();
    }, 450);
    return () => window.clearTimeout(timer);
  }, [refreshPreflight]);

  const primaryHistory = useMemo(() => historyForLane(turns, "a"), [turns]);

  const snippets = useMemo(() => {
    const max = Number.isInteger(parsedMaxTokens) && parsedMaxTokens > 0 ? parsedMaxTokens : 8192;
    const temp = parsedTemperature !== null && Number.isFinite(parsedTemperature) ? parsedTemperature : null;
    return buildClientSnippets(protocolId, {
      gatewayUrl,
      model,
      prompt,
      history: primaryHistory,
      maxTokens: max,
      temperature: temp,
      thinking: effectiveThinking,
    });
  }, [effectiveThinking, gatewayUrl, model, parsedMaxTokens, parsedTemperature, primaryHistory, prompt, protocolId]);

  const loadModels = async () => {
    setModelsError(null);
    if (!gatewayUrl.trim()) {
      setModelsError("先填网关地址");
      return;
    }
    if (!apiKey.trim()) {
      setModelsError("先填虚拟密钥");
      return;
    }
    setModelsLoading(true);
    try {
      setModels(await fetchPlaygroundModels(gatewayUrl, apiKey, protocolId));
    } catch (err) {
      setModels([]);
      setModelsError(errorText(err));
    } finally {
      setModelsLoading(false);
    }
  };

  const cancel = () => {
    for (const controller of abortRef.current) controller.abort();
  };

  const updateLane = (turnId: number, laneId: LaneId, patch: Partial<LaneRun>) => {
    setTurns((prev) =>
      prev.map((turn) => {
        if (turn.id !== turnId) return turn;
        const current = turn.lanes[laneId] ?? {
          reply: null,
          requestId: null,
          error: null,
          sending: false,
          model: "",
          protocolLabel: "",
        };
        return { ...turn, lanes: { ...turn.lanes, [laneId]: { ...current, ...patch } } };
      }),
    );
  };

  const runLane = async (
    turnId: number,
    lane: LaneSpec,
    submitted: string,
    history: PlaygroundHistoryMessage[],
    controller: AbortController,
    maxTokensValue: number,
    temperatureValue: number | null,
  ) => {
    const laneProtocol = getPlaygroundProtocol(lane.protocolId);
    const input = {
      gatewayUrl,
      apiKey,
      model: lane.model,
      prompt: submitted,
      history,
      stream,
      maxTokens: maxTokensValue,
      temperature: temperatureValue,
      thinking: lane.thinking,
    };
    try {
      const { response, requestId: id } = await executePlaygroundRequest(lane.protocolId, input, controller.signal);
      updateLane(turnId, lane.id, { requestId: id });
      if (!response.ok) {
        const bodyText = await response.text().catch(() => "");
        updateLane(turnId, lane.id, { error: describeHttpError(response.status, bodyText) });
        return;
      }
      if (!stream) {
        const payload: unknown = await response.json().catch(() => null);
        updateLane(turnId, lane.id, { reply: laneProtocol.parseReply(payload) });
        return;
      }
      if (!response.body) {
        updateLane(turnId, lane.id, { error: "浏览器没有收到响应流" });
        return;
      }

      const parser = laneProtocol.createStreamParser();
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let text = "";
      let reasoning = "";
      let inputTokens: number | null = null;
      let outputTokens: number | null = null;
      let stopReason: string | null = null;
      let streamError: string | null = null;

      const applyEvents = (events: StreamEvent[]) => {
        for (const event of events) {
          if (event.type === "text") text += event.delta;
          else if (event.type === "reasoning") reasoning += event.delta;
          else if (event.type === "usage") {
            if (event.inputTokens !== undefined) inputTokens = event.inputTokens;
            if (event.outputTokens !== undefined) outputTokens = event.outputTokens;
          } else if (event.type === "stop") {
            stopReason = event.reason;
          } else if (event.type === "error") {
            streamError = event.message;
          }
        }
        updateLane(turnId, lane.id, {
          reply: { text, reasoning, inputTokens, outputTokens, stopReason },
        });
      };

      try {
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          applyEvents(parser.push(decoder.decode(value, { stream: true })));
          if (streamError) {
            await reader.cancel().catch(() => {});
            break;
          }
        }
        if (!streamError) {
          applyEvents(parser.push(decoder.decode()));
          applyEvents(parser.finish());
        }
      } finally {
        reader.releaseLock();
      }
      if (streamError) updateLane(turnId, lane.id, { error: "流式错误：" + streamError });
    } catch (err) {
      if (controller.signal.aborted) updateLane(turnId, lane.id, { error: "已取消" });
      else updateLane(turnId, lane.id, { error: describeFetchError(err, gatewayUrl) });
    } finally {
      updateLane(turnId, lane.id, { sending: false });
    }
  };

  const send = async () => {
    setFormError(null);
    if (!gatewayUrl.trim()) return setFormError("请填写网关地址");
    if (!apiKey.trim()) return setFormError("请填写虚拟密钥");
    if (!model.trim()) return setFormError("请填写模型名");
    if (!prompt.trim()) return setFormError("请填写提示词");
    if (!Number.isInteger(parsedMaxTokens) || parsedMaxTokens <= 0) {
      return setFormError("最大输出令牌数必须是正整数");
    }
    if (
      parsedTemperature !== null &&
      (!Number.isFinite(parsedTemperature) || parsedTemperature < 0 || parsedTemperature > 2)
    ) {
      return setFormError("温度要在 0 到 2 之间（留空则不传）");
    }
    if (compareEnabled && !compareModel.trim()) return setFormError("请填写对比模式下的第二个模型名");

    const submitted = prompt;
    const lanesToRun: LaneSpec[] = [
      {
        id: "a",
        protocolId,
        model: model.trim(),
        thinking: effectiveThinking,
        protocolLabel: protocol.label,
      },
    ];
    if (compareEnabled) {
      lanesToRun.push({
        id: "b",
        protocolId: compareProtocolId,
        model: compareModel.trim(),
        thinking: effectiveCompareThinking,
        protocolLabel: compareProtocol.label,
      });
    }
    const histories: Record<LaneId, PlaygroundHistoryMessage[]> = {
      a: historyForLane(turns, "a"),
      b: historyForLane(turns, "b"),
    };
    const turnId = nextTurnId.current++;
    const initialLanes: Partial<Record<LaneId, LaneRun>> = {};
    for (const lane of lanesToRun) {
      initialLanes[lane.id] = {
        reply: null,
        requestId: null,
        error: null,
        sending: true,
        model: lane.model,
        protocolLabel: lane.protocolLabel,
      };
    }
    setTurns((prev) => [...prev, { id: turnId, prompt: submitted, compare: lanesToRun.length > 1, lanes: initialLanes }]);
    setPrompt("");
    setSending(true);
    const controllers: AbortController[] = [];
    abortRef.current = controllers;

    try {
      await Promise.allSettled(
        lanesToRun.map((lane) => {
          const controller = new AbortController();
          controllers.push(controller);
          return runLane(
            turnId,
            lane,
            submitted,
            histories[lane.id],
            controller,
            parsedMaxTokens,
            parsedTemperature,
          );
        }),
      );
    } finally {
      abortRef.current = [];
      setSending(false);
    }
  };

  const clearConversation = () => {
    cancel();
    setTurns([]);
    setFormError(null);
  };

  const latestTurn = turns.length > 0 ? turns[turns.length - 1] : null;
  const latestTraceA = latestTurn?.lanes.a?.requestId ?? null;
  const latestTraceB = latestTurn?.lanes.b?.requestId ?? null;
  const preflightSpecs: { id: LaneId; model: string; protocolLabel: string }[] = [];
  if (model.trim()) preflightSpecs.push({ id: "a", model: model.trim(), protocolLabel: protocol.label });
  if (compareEnabled && compareModel.trim()) {
    preflightSpecs.push({ id: "b", model: compareModel.trim(), protocolLabel: compareProtocol.label });
  }

  return (
    <>
      <div className="mb-4">
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">Playground</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          用真实虚拟密钥从浏览器直连网关 /v1/*：真实鉴权、模型可见性、配额、路由与用量。密钥只留在页面内存，不落存储、不经管理面。
        </p>
      </div>

      <div className="grid items-start gap-4 xl:grid-cols-[280px_minmax(0,1fr)] 2xl:grid-cols-[300px_minmax(0,1fr)_330px]">
        {/* 左侧：连接、模型与参数 */}
        <aside className="xl:sticky xl:top-0 2xl:col-start-1 2xl:row-start-1">
          <section className="glass space-y-4 rounded-card p-4">
            <div className="space-y-3">
              <h2 className="text-[length:var(--text-section-title)] font-semibold">连接</h2>
              <div className="space-y-1.5">
                <Label htmlFor="playground-gateway-url">网关地址</Label>
                <Input
                  id="playground-gateway-url"
                  data-testid="playground-gateway-url"
                  value={gatewayUrl}
                  onChange={(e) => setGatewayUrl(e.target.value)}
                  placeholder="http://127.0.0.1:8080"
                  className="font-mono"
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="playground-key">虚拟密钥</Label>
                <Input
                  id="playground-key"
                  data-testid="playground-key"
                  type="password"
                  autoComplete="off"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder="sk-..."
                  className="font-mono"
                />
                <p className="text-[length:var(--text-caption)] text-faint">仅留在当前页面内存，刷新或关闭即丢失。</p>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="playground-protocol">协议</Label>
                <Select value={protocolId} onValueChange={(value) => setProtocolId(value as PlaygroundProtocolId)}>
                  <SelectTrigger
                    id="playground-protocol"
                    aria-label="协议"
                    className="w-full"
                    data-testid="playground-protocol"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {PLAYGROUND_PROTOCOLS.map((item) => (
                      <SelectItem key={item.id} value={item.id}>
                        {item.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                <p className="font-mono text-[length:var(--text-caption)] text-faint">{protocol.path}</p>
              </div>
            </div>

            <div className="space-y-3 border-t border-border/50 pt-3">
              <h2 className="text-[length:var(--text-section-title)] font-semibold">模型与思考</h2>
              <div className="space-y-1.5">
                <Label htmlFor="playground-model">模型</Label>
                <div className="flex gap-2">
                  <Input
                    id="playground-model"
                    data-testid="playground-model"
                    list="playground-model-options"
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    placeholder="从 /v1/models 拉取或直接输入"
                    className="font-mono"
                  />
                  <Button
                    variant="outline"
                    size="sm"
                    className="h-8 shrink-0"
                    onClick={() => void loadModels()}
                    disabled={modelsLoading}
                    data-testid="playground-load-models"
                    title="从网关 /v1/models 拉取当前密钥可见模型"
                  >
                    <RefreshCw className={cn("size-3.5", modelsLoading && "animate-spin")} />
                    拉取
                  </Button>
                </div>
                <datalist id="playground-model-options">
                  {models.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.label}
                    </option>
                  ))}
                </datalist>
                {modelsError ? (
                  <p className="text-[length:var(--text-caption)] text-[#c0392b]" data-testid="playground-models-error">
                    {modelsError}
                  </p>
                ) : models.length > 0 ? (
                  <p className="text-[length:var(--text-caption)] text-faint" data-testid="playground-models-count">
                    可见模型 {models.length} 个
                  </p>
                ) : null}
              </div>

              <label className="flex items-center gap-2 text-[length:var(--text-table)]">
                <input
                  type="checkbox"
                  data-testid="playground-compare-toggle"
                  checked={compareEnabled}
                  onChange={(e) => setCompareEnabled(e.target.checked)}
                />
                对比模式（同一提示词同时请求两个模型/协议）
              </label>

              {compareEnabled ? (
                <div className="space-y-2.5 rounded-lg border border-border/60 bg-foreground/[0.02] p-2.5">
                  <div className="space-y-1.5">
                    <Label htmlFor="playground-compare-protocol">对比协议</Label>
                    <Select
                      value={compareProtocolId}
                      onValueChange={(value) => setCompareProtocolId(value as PlaygroundProtocolId)}
                    >
                      <SelectTrigger
                        id="playground-compare-protocol"
                        aria-label="对比协议"
                        className="w-full"
                        data-testid="playground-compare-protocol"
                      >
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {PLAYGROUND_PROTOCOLS.map((item) => (
                          <SelectItem key={item.id} value={item.id}>
                            {item.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="playground-compare-model">对比模型</Label>
                    <Input
                      id="playground-compare-model"
                      data-testid="playground-compare-model"
                      list="playground-model-options"
                      value={compareModel}
                      onChange={(e) => setCompareModel(e.target.value)}
                      placeholder="第二个模型名"
                      className="font-mono"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="playground-compare-thinking">对比思考深度</Label>
                    <Select value={effectiveCompareThinking} onValueChange={setCompareThinking}>
                      <SelectTrigger
                        id="playground-compare-thinking"
                        aria-label="对比思考深度"
                        className="w-full"
                        data-testid="playground-compare-thinking"
                      >
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {compareThinkingOptions.map((option) => (
                          <SelectItem key={option.value} value={option.value}>
                            {option.label}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                </div>
              ) : null}

              <div className="space-y-1.5">
                <Label htmlFor="playground-thinking">思考深度</Label>
                <Select value={effectiveThinking} onValueChange={setThinking}>
                  <SelectTrigger id="playground-thinking" aria-label="思考深度" className="w-full" data-testid="playground-thinking">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {thinkingOptions.map((option) => (
                      <SelectItem key={option.value} value={option.value}>
                        {option.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {modelMeta.matched && modelMeta.registered ? (
                  <p className="text-[length:var(--text-caption)] text-faint" data-testid="playground-thinking-meta">
                    {modelMeta.levels.length > 0
                      ? "接入点登记档位：" +
                        modelMeta.levels.join(" / ") +
                        (modelMeta.defaultLevel ? "，默认 " + modelMeta.defaultLevel : "")
                      : "接入点登记该模型不提供思考档位"}
                  </p>
                ) : (
                  <p className="text-[length:var(--text-caption)] text-faint">
                    未读到接入点档位，使用通用档位 low / high / max。
                  </p>
                )}
              </div>

              <label className="flex items-center gap-2 text-[length:var(--text-table)]">
                <input
                  type="checkbox"
                  data-testid="playground-stream"
                  checked={stream}
                  onChange={(e) => setStream(e.target.checked)}
                />
                流式输出
              </label>
            </div>

            <div className="space-y-3 border-t border-border/50 pt-3">
              <h2 className="text-[length:var(--text-section-title)] font-semibold">生成参数</h2>
              <div className="grid grid-cols-2 gap-3">
                <div className="space-y-1.5">
                  <Label htmlFor="playground-max-tokens">最大输出令牌</Label>
                  <Input
                    id="playground-max-tokens"
                    data-testid="playground-max-tokens"
                    type="number"
                    min={1}
                    value={maxTokens}
                    onChange={(e) => setMaxTokens(e.target.value)}
                    className="font-mono"
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="playground-temperature">温度</Label>
                  <Input
                    id="playground-temperature"
                    data-testid="playground-temperature"
                    type="number"
                    step="0.1"
                    min={0}
                    max={2}
                    value={temperature}
                    onChange={(e) => setTemperature(e.target.value)}
                    placeholder="默认"
                    className="font-mono"
                  />
                </div>
              </div>
              <p className="text-[length:var(--text-caption)] text-faint">
                思考与正文共用输出令牌；思考模式下部分模型忽略温度。默认 8192，思考内容较长时请调大。
              </p>
            </div>

            <div className="space-y-2.5 border-t border-border/50 pt-3" data-testid="playground-preflight">
              <div className="flex items-center justify-between gap-2">
                <h2 className="text-[length:var(--text-section-title)] font-semibold">发送前预检</h2>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2"
                  onClick={() => void refreshPreflight()}
                  disabled={!model.trim() || preflightLoading}
                  data-testid="playground-preflight-refresh"
                >
                  <RefreshCw className={cn("mr-1 size-3", preflightLoading && "animate-spin")} />
                  刷新
                </Button>
              </div>
              {preflightSpecs.length === 0 ? (
                <p className="text-[length:var(--text-caption)] text-faint">填好模型后自动预检路由与配额。</p>
              ) : preflightError ? (
                <p className="text-[length:var(--text-caption)] text-[#c0392b]" data-testid="playground-preflight-error">
                  预检失败：{preflightError}
                </p>
              ) : preflightLoading && Object.keys(preflightLanes).length === 0 ? (
                <p className="text-[length:var(--text-caption)] text-faint">预检中…</p>
              ) : (
                <div className="space-y-2.5">
                  {preflightSpecs.map((spec) => {
                    const result = preflightLanes[spec.id];
                    const suffix = spec.id === "b" ? "-b" : "";
                    if (!result) {
                      return (
                        <p key={spec.id} className="text-[length:var(--text-caption)] text-faint">
                          {spec.model}：等待预检…
                        </p>
                      );
                    }
                    const route = result.route;
                    const selected =
                      route && typeof route.selected_endpoint_id === "string" ? route.selected_endpoint_id : null;
                    const reason = route && typeof route.reason === "string" ? route.reason : "";
                    const visible = route ? route.visible !== false : true;
                    const routeText = result.route_error
                      ? "路由预判失败：" + result.route_error
                      : !route
                        ? "无路由结果"
                        : selected
                          ? "命中接入点 " + selected + (reason ? " · " + reason : "")
                          : (visible ? "未命中接入点" : "模型不可见") + (reason ? " · " + reason : "");
                    return (
                      <div key={spec.id} className="space-y-1 text-[length:var(--text-caption)]">
                        {preflightSpecs.length > 1 ? (
                          <div className="font-medium text-foreground">
                            {spec.protocolLabel} · <span className="font-mono">{spec.model}</span>
                          </div>
                        ) : null}
                        <div className="text-ink-2" data-testid={`playground-preflight-route${suffix}`}>
                          {routeText}
                        </div>
                        <div className="text-faint" data-testid={`playground-preflight-key${suffix}`}>
                          {result.key.matched
                            ? "已匹配管理面密钥 " + (result.key.id ?? "")
                            : "未匹配到管理面密钥（静态 token 或非本管理面签发）"}
                        </div>
                        {result.quotas.length === 0 ? (
                          <div className="text-faint" data-testid={`playground-preflight-quota${suffix}`}>
                            未匹配到配额策略（不限额或未配置）
                          </div>
                        ) : (
                          result.quotas.map((quota) => {
                            const parts: string[] = [];
                            if (quota.max_requests !== null) {
                              parts.push("请求 " + remainingText(quota.max_requests, quota.remaining?.requests));
                            }
                            if (quota.max_tokens !== null) {
                              parts.push("令牌 " + remainingText(quota.max_tokens, quota.remaining?.tokens));
                            }
                            if (quota.max_amount_micros !== null) {
                              const rem = quota.remaining?.spent_micros;
                              if (rem === null || rem === undefined) parts.push("金额 —");
                              else if (rem < 0) parts.push("金额 超支 " + formatMicrosAmount(Math.abs(rem), "USD"));
                              else parts.push("金额 余 " + formatMicrosAmount(rem, "USD"));
                            }
                            return (
                              <div
                                key={quota.scope_kind + ":" + quota.scope_id}
                                className="text-ink-2"
                                data-testid={`playground-preflight-quota${suffix}`}
                              >
                                <span className="font-mono">
                                  {quota.scope_kind}/{quota.scope_id}
                                </span>{" "}
                                · {quota.period}：{parts.length > 0 ? parts.join("，") : "无上限"}
                              </div>
                            );
                          })
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </section>
        </aside>

        <div className="min-w-0 space-y-4 2xl:contents">
          {/* 中间：对话与输入框 */}
          <main className="min-w-0 2xl:col-start-2 2xl:row-start-1">
            <section className="glass flex min-h-[560px] flex-col rounded-card">
              <div className="flex flex-wrap items-center gap-2 border-b border-border/50 px-4 py-3">
                <h2 className="text-[length:var(--text-section-title)] font-semibold">对话</h2>
                <span className="rounded-[7px] bg-foreground/5 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-muted-foreground">
                  {protocol.label}
                </span>
                {model.trim() ? (
                  <span className="rounded-[7px] bg-primary/10 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-primary">
                    {model.trim()}
                  </span>
                ) : null}
                {compareEnabled ? (
                  <span
                    className="rounded-[7px] bg-primary/10 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-primary"
                    data-testid="playground-compare-badge"
                  >
                    vs {compareModel.trim() || "未填模型"}
                  </span>
                ) : null}
                {effectiveThinking !== "default" ? (
                  <span className="rounded-[7px] bg-warn/10 px-1.5 py-0.5 text-[length:var(--text-caption)] text-warn">
                    {effectiveThinking === "off"
                      ? "思考关闭"
                      : "思考 " + (EFFORT_LABELS[effectiveThinking] ?? effectiveThinking)}
                  </span>
                ) : null}
                {turns.length > 0 ? (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="ml-auto h-7 px-2"
                    onClick={clearConversation}
                    data-testid="playground-clear"
                  >
                    <RotateCcw className="mr-1 size-3" />
                    新对话
                  </Button>
                ) : null}
              </div>

              <div
                className="min-h-[300px] max-h-[calc(100dvh-330px)] flex-1 space-y-4 overflow-y-auto px-4 py-4"
                data-testid="playground-thread"
              >
                {turns.length === 0 && !formError && !sending ? (
                  <div className="grid min-h-[240px] place-items-center text-center">
                    <div className="max-w-[420px] space-y-1.5">
                      <p className="text-[length:var(--text-table)] font-medium">开始一次模型调用</p>
                      <p className="text-[length:var(--text-section-title)] text-muted-foreground">
                        在左侧填好虚拟密钥、协议与模型，在下方输入提示词。请求由浏览器直接发往网关，密钥不落存储；多轮对话会自动带上之前的上下文。
                      </p>
                    </div>
                  </div>
                ) : null}

                {turns.map((turn, turnIndex) => {
                  const isLatest = turnIndex === turns.length - 1;
                  const laneIds = (["a", "b"] as LaneId[]).filter((id) => turn.lanes[id]);
                  return (
                    <div key={turn.id} className="space-y-3" data-testid={isLatest ? "playground-turn-latest" : "playground-turn"}>
                      <div className="flex justify-end">
                        <div
                          className="max-w-[85%] whitespace-pre-wrap break-words rounded-2xl rounded-br-md bg-primary/10 px-3.5 py-2.5 text-[length:var(--text-table)] leading-relaxed"
                          data-testid={isLatest ? "playground-user-prompt" : undefined}
                        >
                          {turn.prompt}
                        </div>
                      </div>
                      <div className={turn.compare ? "grid min-w-0 gap-3 md:grid-cols-2" : "flex min-w-0 justify-start"}>
                        {laneIds.map((laneId) => {
                          const lane = turn.lanes[laneId] as LaneRun;
                          const prefix = isLatest ? (laneId === "a" ? "playground" : "playground-b") : null;
                          const label = turn.compare ? "助手 · " + lane.protocolLabel + " · " + lane.model : "助手";
                          return (
                            <ReplyCard
                              key={laneId}
                              laneLabel={label}
                              reply={lane.reply}
                              sending={lane.sending}
                              error={lane.error}
                              testIdPrefix={prefix}
                            />
                          );
                        })}
                      </div>
                    </div>
                  );
                })}

                {formError ? (
                  <p
                    className="rounded-lg border border-[#c0392b]/30 bg-[#c0392b]/5 px-3 py-2 text-[length:var(--text-section-title)] text-[#c0392b]"
                    data-testid="playground-error"
                  >
                    {formError}
                  </p>
                ) : null}
              </div>

              <div className="border-t border-border/50 p-3">
                <div className="rounded-xl border border-input bg-background/70 px-1 pt-1 focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/30">
                  <Textarea
                    id="playground-prompt"
                    data-testid="playground-prompt"
                    rows={2}
                    value={prompt}
                    onChange={(e) => setPrompt(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing) {
                        e.preventDefault();
                        if (!sending) void send();
                      }
                    }}
                    placeholder="输入提示词…（Ctrl/⌘ + Enter 发送）"
                    className="min-h-[64px] resize-none border-0 bg-transparent shadow-none focus-visible:ring-0"
                  />
                  <div className="flex items-center justify-between gap-2 px-2 pb-2">
                    <span className="text-[length:var(--text-caption)] text-faint">
                      {turns.length > 0 ? "已保留 " + turns.length + " 轮上下文 · " : ""}Ctrl/⌘ + Enter 发送
                    </span>
                    <div className="flex gap-2">
                      {sending ? (
                        <Button variant="outline" size="sm" onClick={cancel} data-testid="playground-cancel">
                          <Square className="size-3.5" /> 取消
                        </Button>
                      ) : null}
                      <Button size="sm" onClick={() => void send()} disabled={sending} data-testid="playground-send">
                        <Send className="size-3.5" />
                        {sending ? "发送中…" : "发送"}
                      </Button>
                    </div>
                  </div>
                </div>
              </div>
            </section>
          </main>

          {/* 右侧：追踪与调用片段 */}
          <aside className="min-w-0 2xl:col-start-3 2xl:row-start-1 2xl:sticky 2xl:top-0">
            <section className="glass rounded-card p-4">
              <div className="mb-3 flex w-fit gap-1 rounded-lg bg-foreground/5 p-1">
                <button
                  type="button"
                  className={cn(
                    "rounded-md px-2.5 py-1 text-[length:var(--text-table)]",
                    inspectorTab === "trace" ? "bg-background font-medium text-foreground shadow-sm" : "text-muted-foreground",
                  )}
                  onClick={() => setInspectorTab("trace")}
                  data-testid="playground-tab-trace"
                >
                  用量追踪
                </button>
                <button
                  type="button"
                  className={cn(
                    "rounded-md px-2.5 py-1 text-[length:var(--text-table)]",
                    inspectorTab === "snippets"
                      ? "bg-background font-medium text-foreground shadow-sm"
                      : "text-muted-foreground",
                  )}
                  onClick={() => setInspectorTab("snippets")}
                  data-testid="playground-tab-snippets"
                >
                  调用片段
                </button>
              </div>
              {inspectorTab === "trace" ? (
                <div className="space-y-4">
                  <PlaygroundTrace requestId={latestTraceA} />
                  {latestTraceB ? (
                    <div className="border-t border-border/50 pt-3">
                      <p className="mb-2 text-[length:var(--text-caption)] font-medium text-muted-foreground">
                        对比通道 · {latestTurn?.lanes.b?.model}
                      </p>
                      <PlaygroundTrace requestId={latestTraceB} testIdPrefix="playground-b" />
                    </div>
                  ) : null}
                </div>
              ) : (
                <div className="space-y-3">
                  <p className="text-[length:var(--text-caption)] text-faint">
                    密钥用环境变量 GATEWAY_KEY 占位，不嵌入页面里输入的真实值。
                  </p>
                  <div>
                    <div className="mb-1 text-[length:var(--text-caption)] font-medium text-muted-foreground">curl</div>
                    <pre
                      className="overflow-auto rounded-lg bg-foreground/5 p-3 font-mono text-[length:var(--text-caption)]"
                      data-testid="playground-snippet-curl"
                    >
                      {snippets.curl}
                    </pre>
                  </div>
                  <div>
                    <div className="mb-1 text-[length:var(--text-caption)] font-medium text-muted-foreground">环境变量</div>
                    <pre
                      className="overflow-auto rounded-lg bg-foreground/5 p-3 font-mono text-[length:var(--text-caption)]"
                      data-testid="playground-snippet-env"
                    >
                      {snippets.env}
                    </pre>
                  </div>
                </div>
              )}
            </section>
          </aside>
        </div>
      </div>
    </>
  );
}
