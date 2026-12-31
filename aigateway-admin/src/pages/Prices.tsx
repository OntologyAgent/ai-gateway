import { useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useCan } from "@/lib/permissions";
import { utcStamp } from "@/lib/time";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { PriceFormSheet } from "@/components/app/PriceFormSheet";
import { ModelAliasFormSheet } from "@/components/app/ModelAliasFormSheet";
import { EndpointBindingFormSheet } from "@/components/app/EndpointBindingFormSheet";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { fetchEndpoints, type Endpoint } from "@/lib/endpoints";
import {
  fetchEndpointPriceBindings,
  fetchModelAliases,
  fetchPrices,
  formatPeriod,
  formatPrice,
  nativeFormatLabel,
  PRICE_STATE_LABEL,
  providerLabel,
  type EndpointBindingRow,
  type ModelAliasRow,
  type PriceRow,
} from "@/lib/prices";

type Pending = { title: string; ops: Record<string, unknown>[]; form?: { kind: string; values: Record<string, unknown> } };
type TabKey = "prices" | "aliases" | "bindings";

const STORE_ERRORS: Record<string, [string, string]> = {
  registry_not_configured: [
    "管理面没有接登记库",
    "把 GATEWAY_REGISTRY_SQLITE_PATH 指向网关用的登记库，刷新后就能在这里维护价格表。",
  ],
  registry_unreadable: ["登记库读不了", "检查文件在不在、管理面有没有读权限。"],
};

const NOT_READY: [string, string] = [
  "管理库还没有价格表",
  "先运行 python -m server.pricing_migration --registry <登记库路径> --admin-db <管理库路径> 迁入旧价格，再运行 admin migrate --registry 升到 v8；迁入前不能发布新价格。",
];

const TAB_META: Record<TabKey, { title: string; desc: string; action: string }> = {
  prices: {
    title: "价格表",
    desc: "按模型、服务商、协议面、生效期维护 API 按量 token 价格：改价即发布新版本，旧版本保留且不可删除，生效期不允许重叠。改价不需要重载网关。",
    action: "发布价格版本",
  },
  aliases: {
    title: "模型别名",
    desc: "维护请求名 / 上游回显名到实际模型与计价模型的三段映射：判价先查启用的别名，再按计价模型匹配价格条目；停用不删除映射。保存不需要重载网关。",
    action: "新建模型别名",
  },
  bindings: {
    title: "接入点绑价",
    desc: "把登记库接入点直接绑定到一条价格条目：判价优先用接入点绑定的条目在事件时间选生效版本，绑定价未生效时回退按模型 / 服务商 / 协议面匹配。",
    action: "绑定接入点价格",
  },
};

function StatePill({ state }: { state: string }) {
  const tone =
    state === "active"
      ? "bg-primary/10 text-primary"
      : state === "scheduled"
        ? "bg-warn/10 text-warn"
        : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{PRICE_STATE_LABEL[state] ?? state}</span>;
}

function EnabledPill({ enabled }: { enabled: boolean }) {
  const tone = enabled ? "bg-primary/10 text-primary" : "bg-foreground/6 text-faint";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{enabled ? "启用" : "停用"}</span>;
}

/** 价格表（M5.4）+ 模型别名（M3.4）+ 接入点绑价（M2.7）：写入都走变更文档的预览确认链路。 */
export function Prices() {
  const can = useCan();
  const canWritePrices = can("price.write");
  const canWriteAliases = can("model_catalog.write");
  const [tab, setTab] = useState<TabKey>("prices");

  const [rows, setRows] = useState<PriceRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());

  const [aliases, setAliases] = useState<ModelAliasRow[]>([]);
  const [aliasLoading, setAliasLoading] = useState(true);
  const [aliasError, setAliasError] = useState<string | null>(null);
  const [aliasLoaded, setAliasLoaded] = useState(false);

  const [bindings, setBindings] = useState<EndpointBindingRow[]>([]);
  const [bindingLoading, setBindingLoading] = useState(true);
  const [bindingError, setBindingError] = useState<string | null>(null);
  const [registryAvailable, setRegistryAvailable] = useState(true);
  const [endpoints, setEndpoints] = useState<Endpoint[]>([]);

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<PriceRow | null>(null);
  const [aliasFormOpen, setAliasFormOpen] = useState(false);
  const [editingAlias, setEditingAlias] = useState<ModelAliasRow | null>(null);
  const [bindingFormOpen, setBindingFormOpen] = useState(false);
  const [editingBinding, setEditingBinding] = useState<EndpointBindingRow | null>(null);
  const [pending, setPending] = useState<Pending | null>(null);

  const loadPrices = useCallback(() => {
    setLoading(true);
    fetchPrices()
      .then((payload) => {
        setRows(payload.prices);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);

  const loadAliases = useCallback(() => {
    setAliasLoading(true);
    fetchModelAliases()
      .then((payload) => {
        setAliases(payload.aliases);
        setAliasError(null);
        setAliasLoaded(true);
      })
      .catch((e: Error) => setAliasError(e.message))
      .finally(() => setAliasLoading(false));
  }, []);

  const loadBindings = useCallback(() => {
    setBindingLoading(true);
    fetchEndpointPriceBindings()
      .then((payload) => {
        setBindings(payload.bindings);
        setRegistryAvailable(payload.registry_available);
        setBindingError(null);
      })
      .catch((e: Error) => setBindingError(e.message))
      .finally(() => setBindingLoading(false));
  }, []);

  const loadEndpoints = useCallback(() => {
    fetchEndpoints()
      .then((payload) => setEndpoints(payload.endpoints ?? []))
      .catch(() => setEndpoints([]));
  }, []);

  const loadAll = useCallback(() => {
    loadPrices();
    loadAliases();
    loadBindings();
    loadEndpoints();
  }, [loadPrices, loadAliases, loadBindings, loadEndpoints]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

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

  const priceOptions = useMemo(
    () =>
      groups.map(({ id, current }) => ({
        id,
        label: id + " · " + current.model + " · " + providerLabel(current.provider_id, current.provider_name) + " · " + current.currency,
      })),
    [groups]
  );

  const toggle = (id: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const notReady = error === "prices_not_ready" || Boolean(error && (error.includes("价格表") || error.includes("model_prices")));
  const meta = TAB_META[tab];
  const activeCanWrite = tab === "aliases" ? canWriteAliases : canWritePrices;
  const activeLoading = tab === "prices" ? loading : tab === "aliases" ? aliasLoading : bindingLoading;
  const activeError = tab === "prices" ? error : tab === "aliases" ? aliasError : bindingError;
  const showAction = activeCanWrite && activeError === null;

  return (
    <>
      <div className="mb-5.5 flex items-start gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">价格表</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">{meta.desc}</p>
        </div>
        {showAction ? (
          <div className="ml-auto flex gap-2">
            <Button
              className="h-8.5 bg-primary"
              data-testid="pricing-new-button"
              onClick={() => {
                if (tab === "prices") {
                  setEditing(null);
                  setFormOpen(true);
                } else if (tab === "aliases") {
                  setEditingAlias(null);
                  setAliasFormOpen(true);
                } else {
                  setEditingBinding(null);
                  setBindingFormOpen(true);
                }
              }}
              disabled={activeLoading}
            >
              <Plus animated={false} className="mr-1.5 size-3.5" /> {meta.action}
            </Button>
          </div>
        ) : null}
      </div>

      <Tabs value={tab} onValueChange={(value) => setTab(value as TabKey)} className="gap-0">
        <div className="mb-4 flex flex-wrap items-center gap-2">
          <TabsList aria-label="价格、模型别名与接入点绑价">
            <TabsTrigger value="prices" data-testid="prices-tab-prices">
              价格条目
              <span className="font-mono text-[length:var(--text-caption)] tabular-nums">{loading ? "—" : groups.length}</span>
            </TabsTrigger>
            <TabsTrigger value="aliases" data-testid="prices-tab-aliases">
              模型别名
              <span className="font-mono text-[length:var(--text-caption)] tabular-nums">{aliasLoading ? "—" : aliases.length}</span>
            </TabsTrigger>
            <TabsTrigger value="bindings" data-testid="prices-tab-bindings">
              接入点绑价
              <span className="font-mono text-[length:var(--text-caption)] tabular-nums">{bindingLoading ? "—" : bindings.length}</span>
            </TabsTrigger>
          </TabsList>
          <span className="ml-auto text-[length:var(--text-table)] text-muted-foreground">
            判价顺序：接入点绑价 → 服务商 + 模型 + 协议面 → 服务商 + 模型 → 模型兜底 → 未计价；先查启用的模型别名。
          </span>
        </div>

        <TabsContent value="prices">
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
                          canWrite={canWritePrices}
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
        </TabsContent>

        <TabsContent value="aliases">
          <div className="glass overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">模型别名</span>
              <span className="text-[length:var(--text-table)] text-faint">共 {aliasLoading ? "—" : aliases.length} 条 · 未命中或停用时按原始模型名判价</span>
            </div>
            {aliasLoading && aliases.length === 0 ? (
              <TableState kind="loading" title="读取管理库…" />
            ) : aliasError ? (
              <TableState kind="error" title="读取模型别名失败" description={aliasError} detail={aliasError} />
            ) : aliases.length === 0 ? (
              <TableState
                kind="empty"
                title="还没有模型别名。"
                description={aliasLoaded ? "把旧模型名或上游回显名映射到实际模型，判价时自动换算到计价模型。" : undefined}
              />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="h-10 px-4.5">别名（请求名 / 回显名）</TableHead>
                      <TableHead>实际模型</TableHead>
                      <TableHead>计价模型</TableHead>
                      <TableHead className="w-[84px]">状态</TableHead>
                      <TableHead>备注 / 更新时间</TableHead>
                      <TableHead className="w-[150px]" />
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {aliases.map((item) => (
                      <TableRow key={item.alias} className="border-border/60 hover:bg-white/60">
                        <TableCell className="px-4.5 py-3 font-mono text-[length:var(--text-mono)]">{item.alias}</TableCell>
                        <TableCell className="font-mono text-[length:var(--text-mono)] text-ink-2">{item.actual_model}</TableCell>
                        <TableCell className="font-mono text-[length:var(--text-mono)]">
                          {item.price_model ? item.price_model : <span className="text-faint">同实际模型</span>}
                        </TableCell>
                        <TableCell><EnabledPill enabled={item.enabled} /></TableCell>
                        <TableCell className="text-[length:var(--text-table)] text-ink-2">
                          {item.note || "—"}
                          <div className="text-[length:var(--text-caption)] text-faint">{item.updated_at ? utcStamp(item.updated_at) : ""}</div>
                        </TableCell>
                        <TableCell className="pr-4.5 text-right">
                          {canWriteAliases ? (
                            <>
                              <Button
                                variant="ghost"
                                className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                                data-testid={"alias-edit-" + item.alias}
                                onClick={() => {
                                  setEditingAlias(item);
                                  setAliasFormOpen(true);
                                }}
                              >
                                编辑
                              </Button>
                              <Button
                                variant="ghost"
                                className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                                data-testid={"alias-toggle-" + item.alias}
                                onClick={() =>
                                  setPending({
                                    title: (item.enabled ? "停用" : "启用") + "模型别名 " + item.alias,
                                    ops: [
                                      {
                                        op: "model_alias.upsert",
                                        alias: item.alias,
                                        actual_model: item.actual_model,
                                        price_model: item.price_model || "",
                                        enabled: !item.enabled,
                                        note: item.note || "",
                                      },
                                    ],
                                  })
                                }
                              >
                                {item.enabled ? "停用" : "启用"}
                              </Button>
                            </>
                          ) : null}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>
        </TabsContent>

        <TabsContent value="bindings">
          <div className="glass overflow-hidden rounded-card">
            <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
              <span className="text-[length:var(--text-section-title)] font-medium">接入点绑价</span>
              <span className="text-[length:var(--text-table)] text-faint">
                共 {bindingLoading ? "—" : bindings.length} 条{registryAvailable ? "" : " · 登记库未配置或不可读，接入点信息未补全"}
              </span>
            </div>
            {bindingLoading && bindings.length === 0 ? (
              <TableState kind="loading" title="读取管理库…" />
            ) : bindingError ? (
              <TableState kind="error" title="读取接入点绑价失败" description={bindingError} detail={bindingError} />
            ) : bindings.length === 0 ? (
              <TableState
                kind="empty"
                title="还没有接入点绑价。"
                description="把需要固定计价的接入点绑定到价格条目；未绑定的接入点继续按模型与服务商匹配价格。"
              />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="h-10 px-4.5">接入点</TableHead>
                      <TableHead>绑定价格条目</TableHead>
                      <TableHead>备注 / 更新时间</TableHead>
                      <TableHead className="w-[170px]" />
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {bindings.map((item) => (
                      <TableRow key={item.endpoint_id} className="border-border/60 hover:bg-white/60">
                        <TableCell className="px-4.5 py-3">
                          <div className="font-mono text-[length:var(--text-page-desc)]">{item.endpoint_id}</div>
                          {item.endpoint ? (
                            <div className="text-[length:var(--text-table)] text-faint">
                              {providerLabel(item.endpoint.provider_id, item.endpoint.provider_name)} · {item.endpoint.model_name} · {nativeFormatLabel(item.endpoint.native_format)}
                              {item.endpoint.enabled ? "" : "（停用）"}
                            </div>
                          ) : item.stale ? (
                            <div className="text-[length:var(--text-table)] text-warn">登记库中已不存在该接入点</div>
                          ) : (
                            <div className="text-[length:var(--text-table)] text-faint">登记库未补全</div>
                          )}
                        </TableCell>
                        <TableCell>
                          <div className="font-mono text-[length:var(--text-page-desc)]">{item.price_id}</div>
                          {item.price ? (
                            <div className="text-[length:var(--text-table)] text-faint">
                              {item.price.model} · {providerLabel(item.price.provider_id)} · {nativeFormatLabel(item.price.native_format)} · {item.price.currency} · 最新 v{item.price.latest_version}
                            </div>
                          ) : (
                            <div className="text-[length:var(--text-table)] text-warn">价格条目未找到</div>
                          )}
                        </TableCell>
                        <TableCell className="text-[length:var(--text-table)] text-ink-2">
                          {item.note || "—"}
                          <div className="text-[length:var(--text-caption)] text-faint">{item.updated_at ? utcStamp(item.updated_at) : ""}</div>
                        </TableCell>
                        <TableCell className="pr-4.5 text-right">
                          {canWritePrices ? (
                            <>
                              <Button
                                variant="ghost"
                                className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                                data-testid={"binding-edit-" + item.endpoint_id}
                                onClick={() => {
                                  setEditingBinding(item);
                                  setBindingFormOpen(true);
                                }}
                              >
                                修改
                              </Button>
                              <Button
                                variant="ghost"
                                className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-destructive"
                                data-testid={"binding-remove-" + item.endpoint_id}
                                onClick={() =>
                                  setPending({
                                    title: "解除接入点价格绑定 · " + item.endpoint_id,
                                    ops: [{ op: "endpoint_price_binding.remove", endpoint_id: item.endpoint_id }],
                                  })
                                }
                              >
                                解除绑定
                              </Button>
                            </>
                          ) : null}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>
        </TabsContent>
      </Tabs>

      <PriceFormSheet
        open={formOpen}
        onOpenChange={setFormOpen}
        entry={editing}
        onSubmit={(ops, form) => {
          const title = editing ? "发布价格版本 " + editing.id + " 新版本" : "发布价格版本";
          setFormOpen(false);
          setPending({ title, ops, form });
        }}
      />

      <ModelAliasFormSheet
        open={aliasFormOpen}
        onOpenChange={setAliasFormOpen}
        entry={editingAlias}
        onSubmit={(ops) => {
          const title = editingAlias ? "修改模型别名 " + editingAlias.alias : "新建模型别名 " + String(ops[0]?.alias ?? "");
          setAliasFormOpen(false);
          setPending({ title, ops });
        }}
      />

      <EndpointBindingFormSheet
        open={bindingFormOpen}
        onOpenChange={setBindingFormOpen}
        entry={editingBinding}
        endpoints={endpoints}
        priceOptions={priceOptions}
        onSubmit={(ops) => {
          const title = editingBinding
            ? "修改接入点绑价 " + editingBinding.endpoint_id
            : "绑定接入点价格 " + String(ops[0]?.endpoint_id ?? "");
          setBindingFormOpen(false);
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
        form={pending?.form ?? null}
        onApplied={loadAll}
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
        <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{formatPrice(current.input_price_micros, current.currency)}</TableCell>
        <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{formatPrice(current.output_price_micros, current.currency)}</TableCell>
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
