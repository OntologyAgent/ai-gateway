import { Loader2, Plus } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { TableState } from "@/components/app/TableState";
import { scopeStatusLabel, sourceKindLabel, type TrackingProvider, type TrackingSource } from "@/lib/tracking";
import { utcStampOrDash } from "@/lib/time";

function ScopePill({ status }: { status: string }) {
  const tone =
    status === "default_on" || status === "explicit_on"
      ? "bg-primary/10 text-primary"
      : status === "provider_disabled" || status === "no_enabled_endpoints"
        ? "bg-foreground/6 text-faint"
        : "bg-warn/10 text-warn";
  return <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + tone}>{scopeStatusLabel(status)}</span>;
}

/** 上游跟踪页「接入方与数据源」标签面板：接入方跟踪范围表 + 选中接入方的数据源表。 */
export function TrackingProvidersPanel({
  providers,
  selectedProvider,
  loading,
  error,
  notReady,
  canWrite,
  retryingKey,
  onSelectProvider,
  onToggleProvider,
  onToggleSource,
  onRetrySource,
  onCreateSource,
  onEditSource,
}: {
  providers: TrackingProvider[];
  selectedProvider: TrackingProvider | null;
  loading: boolean;
  error: string | null;
  notReady: boolean;
  canWrite: boolean;
  retryingKey?: string | null;
  onSelectProvider: (providerId: string) => void;
  onToggleProvider: (provider: TrackingProvider) => void;
  onToggleSource: (source: TrackingSource) => void;
  onRetrySource: (source: TrackingSource) => void;
  onCreateSource: () => void;
  onEditSource: (source: TrackingSource) => void;
}) {
  return (
    <>
      <div className="glass mb-4 overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <span className="text-[length:var(--text-section-title)] font-medium">接入方与跟踪范围</span>
          <span className="text-[length:var(--text-table)] text-faint">停用接入方或无启用接入点不抓取；显式开关以人设置为准</span>
        </div>
        {loading && providers.length === 0 ? (
          <TableState kind="loading" title="读取跟踪范围…" />
        ) : error ? (
          <TableState
            kind="error"
            title={notReady ? "跟踪表还没有准备好" : "读取失败"}
            description={notReady ? "请确认管理库已升级到 v5（tracking_* 表）并配置了登记库。" : error}
            detail={error}
          />
        ) : providers.length === 0 ? (
          <TableState kind="empty" title="登记库里还没有接入方。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-10 px-4.5">接入方</TableHead>
                  <TableHead>跟踪状态</TableHead>
                  <TableHead className="text-right">启用接入点</TableHead>
                  <TableHead className="text-right">启用来源</TableHead>
                  <TableHead>显式开关</TableHead>
                  <TableHead className="w-[190px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {providers.map((provider) => {
                  const selected = selectedProvider?.provider_id === provider.provider_id;
                  return (
                    <TableRow
                      key={provider.provider_id}
                      className={"border-border/60 " + (selected ? "bg-primary/4" : "hover:bg-white/60")}
                    >
                      <TableCell className="px-4.5 py-2.5">
                        <div className="text-[length:var(--text-page-desc)] text-ink-2">{provider.name}</div>
                        <div className="font-mono text-[length:var(--text-caption)] text-faint">{provider.provider_id}</div>
                      </TableCell>
                      <TableCell><ScopePill status={provider.scope_status} /></TableCell>
                      <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{provider.enabled_endpoints}</TableCell>
                      <TableCell className="text-right font-mono text-[length:var(--text-mono)] tabular-nums">{provider.enabled_source_count}</TableCell>
                      <TableCell className="text-[length:var(--text-table)] text-faint">
                        {provider.explicit_enabled === null ? "默认（未设置）" : provider.explicit_enabled ? "显式开启" : "显式关闭"}
                      </TableCell>
                      <TableCell className="pr-4.5 text-right">
                        <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground" onClick={() => onSelectProvider(provider.provider_id)}>
                          查看来源
                        </Button>
                        {canWrite ? (
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary" onClick={() => onToggleProvider(provider)}>
                            {provider.explicit_enabled === false ? "显式开启" : "显式关闭"}
                          </Button>
                        ) : null}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </div>

      <div className="glass overflow-hidden rounded-card">
        <div className="flex items-center justify-between border-b border-border px-4.5 py-3">
          <div>
            <span className="text-[length:var(--text-section-title)] font-medium">
              数据源{selectedProvider ? " · " + selectedProvider.name : ""}
            </span>
            <span className="ml-2 text-[length:var(--text-table)] text-faint">
              {selectedProvider ? "模板来源与用户覆盖 / 自定义来源；模板同步不覆盖用户项" : "先选择接入方"}
            </span>
          </div>
          {canWrite && selectedProvider ? (
            <Button variant="outline" className="h-8" onClick={onCreateSource}>
              <Plus animated={false} className="mr-1.5 size-3.5" /> 新增自定义来源
            </Button>
          ) : null}
        </div>
        {!selectedProvider ? (
          <TableState kind="empty" compact title="没有选中的接入方。" />
        ) : selectedProvider.sources.length === 0 ? (
          <TableState kind="empty" compact title="该接入方还没有数据源；可等待模板同步或新增自定义来源。" />
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow className="border-border hover:bg-transparent">
                  <TableHead className="h-9 px-4.5">编号 / 名称</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>启停</TableHead>
                  <TableHead>最近检查 / 结果</TableHead>
                  <TableHead className="w-[200px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {selectedProvider.sources.map((source) => (
                  <TableRow key={source.source_id} className="border-border/60">
                    <TableCell className="px-4.5 py-2.5 align-top">
                      <div className="font-mono text-[length:var(--text-mono)]">{source.source_id}</div>
                      <div className="text-[length:var(--text-table)] text-ink-2">{source.label || "—"}</div>
                      <div className="mt-0.5 max-w-[360px] truncate font-mono text-[length:var(--text-caption)] text-faint" title={source.url}>{source.url}</div>
                      {source.extract_hint ? <div className="mt-0.5 text-[length:var(--text-caption)] text-faint">{source.extract_hint}</div> : null}
                    </TableCell>
                    <TableCell className="align-top text-[length:var(--text-table)] text-ink-2">{sourceKindLabel(source.kind)}</TableCell>
                    <TableCell className="align-top text-[length:var(--text-table)] text-faint">
                      {source.origin === "custom" ? "自定义" : source.template_overridden ? "模板（用户已覆盖）" : "模板"}
                    </TableCell>
                    <TableCell className="align-top">
                      <span className={"rounded-tag px-1.5 py-0.5 text-[length:var(--text-caption)] font-medium " + (source.enabled ? "bg-primary/10 text-primary" : "bg-foreground/6 text-faint")}>
                        {source.enabled ? "启用" : "停用"}
                      </span>
                    </TableCell>
                    <TableCell className="align-top text-[length:var(--text-caption)] leading-relaxed text-faint">
                      <div>{utcStampOrDash(source.last_checked_at)}{source.last_http_status ? " · HTTP " + source.last_http_status : ""}</div>
                      {source.last_error ? <div className="text-warn">{source.last_error}</div> : null}
                    </TableCell>
                    <TableCell className="pr-4.5 text-right align-top">
                      {canWrite ? (
                        <>
                          {source.enabled ? (
                            <Button
                              variant="ghost"
                              className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                              disabled={retryingKey === selectedProvider.provider_id + "/" + source.source_id}
                              onClick={() => onRetrySource(source)}
                            >
                              {retryingKey === selectedProvider.provider_id + "/" + source.source_id ? (
                                <Loader2 animated={false} className="mr-1 size-3 animate-spin" />
                              ) : null}
                              重试
                            </Button>
                          ) : null}
                          <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground" onClick={() => onToggleSource(source)}>
                            {source.enabled ? "停用" : "启用"}
                          </Button>
                          <Button
                            variant="ghost"
                            className="h-7 px-2 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
                            onClick={() => onEditSource(source)}
                          >
                            编辑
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
    </>
  );
}
