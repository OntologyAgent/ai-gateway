import { useEffect, useState, type ReactNode } from "react";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { PlanApplyDialog } from "@/components/app/PlanApplyDialog";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { UsageRebuildConfirmDialog } from "@/components/app/UsageRebuildConfirmDialog";
import { fetchSystemConfig, type SystemConfig } from "@/lib/changes";
import { fetchUsageHealth, fetchUsageTimezone, type UsageHealthInfo, type UsageTimezoneInfo } from "@/lib/usage";
import { createSystemBackup, fetchSystemBackups, type SystemBackups } from "@/lib/backups";
import { useCan } from "@/lib/permissions";
import {
  fetchGatewayConfig,
  fetchGatewaySchema,
  fetchGatewayVersion,
  type EnvItem,
  type GatewayConfigState,
  type GatewaySchemaState,
  type GatewayVersionState,
  type StoreSchema,
} from "@/lib/gateway";
import { commitNote, startVersionPolling } from "@/lib/gatewayVersion";
import { cn } from "@/lib/utils";

function Row({
  label,
  value,
  warn,
  hint,
}: {
  label: string;
  value: ReactNode;
  warn?: boolean;
  hint?: string;
}) {
  return (
    <div className="border-b border-border/50 py-2.5 last:border-0">
      <div className="flex items-baseline gap-3">
        <span className="w-[120px] shrink-0 text-[length:var(--text-table)] text-muted-foreground">{label}</span>
        <span className={cn("min-w-0 break-all font-mono text-[length:var(--text-mono)]", warn ? "text-warn" : "text-ink-2")}>{value}</span>
      </div>
      {hint ? <p className={cn("mt-0.5 pl-[132px] text-[length:var(--text-caption)]", warn ? "text-warn" : "text-faint")}>{hint}</p> : null}
    </div>
  );
}

function startedLabel(iso: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString("zh-CN", { hour12: false });
}

/** 秒数写成「1 天 2 小时」「3 分 4 秒」这种口语形态，只保留两级。 */
function uptimeLabel(seconds: number): string {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  if (days > 0) return days + " 天 " + hours + " 小时";
  if (hours > 0) return hours + " 小时 " + minutes + " 分";
  if (minutes > 0) return minutes + " 分 " + (seconds % 60) + " 秒";
  return (seconds % 60) + " 秒";
}

function StoreRow({ label, store, writable }: { label: string; store: StoreSchema; writable: boolean }) {
  if (!store.configured) return <Row label={label} value="未配置" />;
  if (store.error || store.compatible === null) {
    return <Row label={label} value="打不开" warn hint={store.error ?? "无法判断结构"} />;
  }
  if (!store.compatible) {
    return (
      <Row
        label={label}
        value="结构不齐"
        warn
        hint={"缺：" + store.missing.join("、") + (writable ? " · 已禁止写入" : "")}
      />
    );
  }
  const migration = store.migration_version != null ? "v" + store.migration_version : "无记录";
  // user_version 只在老库显式声明时才展示；迁移引擎只写 schema_migrations，恒为 0 时不再显示「未声明」干扰版本判断
  const declared = store.user_version && store.user_version > 0 ? " · 声明版本 " + store.user_version : "";
  return (
    <Row
      label={label}
      value={writable ? "结构齐全，可写入" : "结构齐全"}
      hint={
        "指纹 " +
        (store.fingerprint ?? "—") +
        " · 迁移版本 " +
        migration +
        declared +
        " · 最近迁移：" +
        (store.last_migration_at ? startedLabel(store.last_migration_at) : "无迁移记录")
      }
    />
  );
}

function DatabaseCard({ state, onRefresh }: { state: GatewaySchemaState | null; onRefresh: () => void }) {
  return (
    <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">数据库</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {!state ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : state.kind === "ok" ? (
        <>
          <StoreRow label="登记库" store={state.info.registry} writable />
          <StoreRow label="密钥库" store={state.info.keys} writable={false} />
          {state.info.keys.gateway_sees ? (
            <Row
              label="网关启动时看到的可选列"
              value={Object.entries(state.info.keys.gateway_sees)
                .map(([column, present]) => column + (present ? " 在" : " 不在"))
                .join(" · ")}
              hint="网关只在启动时探一次：库里补了列要重启网关才认（到期列不在时，带到期时间的签发会被拦住）"
            />
          ) : null}
          <p className="border-t border-border/50 py-2.5 text-[length:var(--text-caption)] text-faint">
            「齐全」只看本二进制要读写的表和列在不在。「最近迁移」取自库里的 schema_migrations 表，没有就是没跑过迁移。
            迁移只在命令行跑：<code className="font-mono">admin migrate --registry … --keys … --usage …</code>，管理面不提供按钮；
            改库之前会先备份，失败按备份还原。
          </p>
        </>
      ) : (
        <Row label="状态" value={state.detail} warn />
      )}
    </section>
  );
}

function EnvRow({ item }: { item: EnvItem }) {
  const warn = item.required && !item.configured;
  return (
    <div
      className="grid grid-cols-[280px_1fr_auto] items-baseline gap-3 border-b border-border/50 py-1.5 last:border-0"
      title={item.secret ? item.description + "（密钥，值不显示）" : item.description}
    >
      <span className="flex min-w-0 items-baseline gap-1.5">
        <code className="truncate font-mono text-[length:var(--text-mono)] text-ink-2">{item.name}</code>
        {item.required ? (
          <span className="shrink-0 rounded-chip border border-border/70 px-1 text-[length:var(--text-caption)] leading-4 text-faint">必需</span>
        ) : null}
      </span>
      <span className="truncate text-[length:var(--text-table)] text-faint">{item.description}</span>
      <span className={cn("text-[length:var(--text-table)] whitespace-nowrap", warn ? "text-warn" : item.configured ? "text-ok" : "text-faint")}>
        {item.configured ? "已配置" : "未配置"}
      </span>
    </div>
  );
}

function EnvCard({ state, onRefresh }: { state: GatewayConfigState | null; onRefresh: () => void }) {
  return (
    <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">运行配置项</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {!state ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : state.kind === "ok" ? (
        <>
          <p className="mb-1 text-[length:var(--text-caption)] text-faint">网关读取的环境变量。只显示是否已配置，永不显示值。</p>
          <div className="max-h-[320px] overflow-y-auto">
            {state.info.items.map((item) => (
              <EnvRow key={item.name} item={item} />
            ))}
          </div>
          {state.info.credential_refs.length > 0 ? (
            <p className="border-t border-border/50 pt-2.5 text-[length:var(--text-table)] text-faint">
              登记引用的凭证变量：
              {state.info.credential_refs.map((ref) => (
                <span key={ref.name} className="ml-1.5">
                  <code className="font-mono text-[length:var(--text-mono)] text-ink-2">{ref.name}</code>
                  （{ref.configured ? "已配置" : "未配置"}）
                </span>
              ))}
            </p>
          ) : null}
        </>
      ) : (
        <Row label="状态" value={state.detail} warn />
      )}
    </section>
  );
}

const TZ_PRESETS: { value: string; label: string }[] = [
  { value: "UTC", label: "UTC（协调世界时）" },
  { value: "+08:00", label: "北京时间 UTC+08:00" },
  { value: "+09:00", label: "东京 UTC+09:00" },
  { value: "-05:00", label: "纽约 UTC-05:00" },
];

function UsageTimezoneCard({
  info,
  error,
  onRefresh,
}: {
  info: UsageTimezoneInfo | null;
  error: string | null;
  onRefresh: () => void;
}) {
  const can = useCan();
  const canWrite = can("config.write");
  const [draft, setDraft] = useState("");
  const [customMode, setCustomMode] = useState(false);
  const [open, setOpen] = useState(false);
  const [rebuildOpen, setRebuildOpen] = useState(false);
  const [localRebuilding, setLocalRebuilding] = useState(false);

  useEffect(() => {
    if (!info) return;
    const value = info.value ?? "UTC";
    setDraft(value);
    setCustomMode(!TZ_PRESETS.some((item) => item.value === value));
  }, [info?.value]);

  const preset = customMode ? "custom" : draft;
  const dirty = !!info && draft.trim() !== (info.value ?? "UTC");
  const ops = dirty ? [{ op: "setting.upsert", key: "usage.day_offset", value: draft.trim() }] : null;
  const rebuilding = !!info?.rebuilding || localRebuilding;

  return (
    <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">统计时区</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {error ? (
        <Row label="状态" value={error} warn />
      ) : !info ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : (
        <>
          <Row
            label="当前配置"
            value={info.label + (info.config_valid ? "" : "（配置值不合法，按 UTC 处理）")}
            warn={!info.config_valid}
            hint="决定用量日汇总表按哪个自然日切日；修改后需要重载网关并重算日汇总。"
          />
          {info.usage_db_configured ? (
            <Row
              label="日汇总实况"
              value={info.stored_label}
              warn={info.rebuild_required}
              hint={
                rebuilding
                  ? "日汇总正在重建，期间用量汇总查询不可用，请稍候。"
                  : info.rebuild_required
                    ? "配置与已生成的日汇总不一致：统计时区已变更，日汇总正在重建或需重试，请在系统信息页或对话里重试重建。"
                    : "已按当前统计时区生成。"
              }
            />
          ) : null}
          {rebuilding ? (
            <div className="mb-2 flex items-center gap-2 rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-ink-2">
              <Loader2 animated={false} className="size-3.5 animate-spin" /> 日汇总正在重建中，期间用量汇总查询不可用…
            </div>
          ) : null}
          <div className="flex flex-wrap items-center gap-2 py-2.5">
            <Select
              value={preset}
              onValueChange={(v) => {
                if (v === "custom") {
                  setCustomMode(true);
                } else {
                  setCustomMode(false);
                  setDraft(v);
                }
              }}
              disabled={!canWrite || rebuilding}
            >
              <SelectTrigger aria-label="常用时区" className="h-8 w-[220px] rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {TZ_PRESETS.map((item) => (
                  <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                ))}
                <SelectItem value="custom">自定义偏移</SelectItem>
              </SelectContent>
            </Select>
            {preset === "custom" ? (
              <Input
                aria-label="统计时区偏移"
                value={draft}
                placeholder="+08:00"
                onChange={(e) => setDraft(e.target.value)}
                disabled={!canWrite || rebuilding}
                className="h-8 w-[120px] rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            ) : null}
            <Button className="h-8" disabled={!canWrite || !dirty || rebuilding} onClick={() => setOpen(true)}>
              保存统计时区
            </Button>
            {info.rebuild_required || rebuilding ? (
              <Button variant="outline" className="h-8" disabled={!canWrite || rebuilding} onClick={() => setRebuildOpen(true)}>
                重试重建日汇总
              </Button>
            ) : null}
            <span className="text-[length:var(--text-caption)] text-faint">UTC 或 ±HH:MM（范围 -12:00～+14:00）；修改后会自动重载并重建日汇总。</span>
          </div>
          {open && ops ? (
            <PlanApplyDialog
              open={open}
              onOpenChange={setOpen}
              title="修改统计时区"
              ops={ops}
              onApplied={onRefresh}
            />
          ) : null}
          {rebuildOpen ? (
            <UsageRebuildConfirmDialog
              open={rebuildOpen}
              onOpenChange={setRebuildOpen}
              info={info}
              onBusyChange={setLocalRebuilding}
              onDone={onRefresh}
            />
          ) : null}
        </>
      )}
    </section>
  );
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / (1024 * 1024)).toFixed(1) + " MB";
}

function HealthCardShell({
  title,
  onRefresh,
  children,
}: {
  title: string;
  onRefresh: () => void;
  children: ReactNode;
}) {
  return (
    <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">{title}</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {children}
    </section>
  );
}

function UsageChannelHealthCard({
  info,
  error,
  onRefresh,
}: {
  info: UsageHealthInfo | null;
  error: string | null;
  onRefresh: () => void;
}) {
  const gateway = info?.gateway;
  return (
    <HealthCardShell title="事件通道健康" onRefresh={onRefresh}>
      {error ? (
        <Row label="状态" value={error} warn />
      ) : !info || !gateway ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : !gateway.ok ? (
        <Row
          label="状态"
          value={gateway.detail}
          warn
          hint={
            gateway.kind === "disabled"
              ? "管理面没有配置网关管理令牌，读不到网关侧计数。"
              : "网关不可达时只能看到下方「容量与性能」里的本地用量库信息。"
          }
        />
      ) : (
        <>
          <Row label="队列容量" value={String(gateway.queue.capacity)} hint="由 GATEWAY_USAGE_QUEUE_CAPACITY 决定；进程内瞬时值，重启清零。" />
          <Row label="当前排队" value={String(gateway.queue.queued)} />
          <Row
            label="已丢弃"
            value={String(gateway.queue.dropped)}
            warn={gateway.queue.dropped > 0}
            hint={
              gateway.queue.dropped > 0
                ? "队列满或通道已关闭导致事件丢失，直接等于账目缺口；调大队列容量或排查写入阻塞。"
                : undefined
            }
          />
          <Row
            label="通道关闭丢弃"
            value={String(gateway.queue.dropped_closed)}
            warn={gateway.queue.dropped_closed > 0}
            hint={gateway.queue.dropped_closed > 0 ? "消费者已退出（库打不开、任务异常等）；先看网关日志与用量库。" : undefined}
          />
          <Row
            label="缺失模型计数"
            value={String(gateway.queue.missing_model)}
            warn={gateway.queue.missing_model > 0}
            hint={gateway.queue.missing_model > 0 ? "请求收尾时没有模型名，无法构造用量事实。" : undefined}
          />
          <Row
            label="归属丢弃"
            value={String(gateway.queue.attribution_discards)}
            warn={gateway.queue.attribution_discards > 0}
            hint={gateway.queue.attribution_discards > 0 ? "非法非空归属值被丢弃后回退，不影响转发。" : undefined}
          />
        </>
      )}
    </HealthCardShell>
  );
}

function CapacityHealthCard({
  info,
  error,
  onRefresh,
}: {
  info: UsageHealthInfo | null;
  error: string | null;
  onRefresh: () => void;
}) {
  const gateway = info?.gateway;
  const usageDb = info?.usage_db;
  const write = gateway && gateway.ok ? gateway.write : null;
  const sink = gateway && gateway.ok ? gateway.sink : null;
  const sinkLabel = sink === "log" ? "日志模式（不写库）" : sink === "both" ? "日志 + SQLite" : sink === "sqlite" ? "SQLite" : "—";
  return (
    <HealthCardShell title="容量与性能" onRefresh={onRefresh}>
      {error ? (
        <Row label="状态" value={error} warn />
      ) : !info || !usageDb || !gateway ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : (
        <>
          <Row
            label="用量库大小"
            value={usageDb.configured ? formatBytes(usageDb.size_bytes ?? 0) : "未配置"}
            hint={usageDb.configured ? "只读探测本地用量库文件。" : "未配置用量库（GATEWAY_USAGE_SINK 为 log）。"}
          />
          <Row
            label="最近重建"
            value={usageDb.last_rebuilt_at ? startedLabel(usageDb.last_rebuilt_at) : "无记录"}
            hint="日汇总最近一次重建时间。"
          />
          <Row label="统计时区（已生成）" value={usageDb.stored_label} />
          <Row
            label="写库模式"
            value={gateway.ok ? sinkLabel : "—"}
            warn={!gateway.ok}
            hint={!gateway.ok ? gateway.detail : undefined}
          />
          <Row label="写入次数" value={write ? String(write.count) : "—"} />
          <Row
            label="写入失败"
            value={write ? String(write.failed) : "—"}
            warn={!!write && write.failed > 0}
            hint={write && write.failed > 0 ? "写库失败只告警、不影响转发，但会带来账目缺口。" : undefined}
          />
          <Row label="最近写库耗时" value={write ? `${write.last_ms} ms` : "—"} />
          <Row label="最大写库耗时" value={write ? `${write.max_ms} ms` : "—"} />
        </>
      )}
    </HealthCardShell>
  );
}

function BackupCard({
  state,
  error,
  onRefresh,
}: {
  state: SystemBackups | null;
  error: string | null;
  onRefresh: () => void;
}) {
  const can = useCan();
  const canWrite = can("ops.run");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const writer = useWriteConfirm();

  const create = () => {
    setNotice(null);
    writer.open({
      kind: "backup",
      target: "backups",
      params: {},
      title: "确认立即备份",
      description:
        "把登记库、身份库、用量库与管理库用 SQLite 一致快照写入所有备份目录，并生成带清单与 SHA-256 的备份包；不返回明文。恢复只在停机窗口用命令行 admin restore，本页不提供恢复。",
      confirmLabel: "确认备份",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        setBusy(true);
        try {
          const result = await createSystemBackup(token);
          return {
            ok: true,
            message: result.report.bundle ? "已生成备份目录 " + result.report.bundle : "备份完成",
          };
        } catch (e) {
          return { ok: false, failure: e instanceof Error ? e.message : "备份失败" };
        } finally {
          setBusy(false);
        }
      },
      onDone: (res) => {
        setNotice(res.message ?? "备份完成");
        onRefresh();
      },
    });
  };

  return (
    <>
      <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">数据库备份</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {error ? (
        <Row label="状态" value={error} warn />
      ) : !state ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : (
        <>
          {state.dirs.map((dir) => (
            <Row
              key={dir.path}
              label="备份目录"
              value={dir.path}
              warn={!dir.exists || !dir.readable}
              hint={
                !dir.exists
                  ? "目录还不存在：第一次备份时会创建"
                  : !dir.readable
                    ? "目录读不了：" + (dir.error ?? "权限不足")
                    : undefined
              }
            />
          ))}
          <Row
            label="最近备份"
            value={state.bundles.length === 0 ? "还没有备份" : state.bundles.length + " 份"}
            hint="备份包含登记库、身份库、用量库与管理库；恢复需在停机窗口用 admin restore 命令行执行，恢复前会自动备份当前文件。"
          />
          {state.bundles.slice(0, 5).map((bundle) => (
            <div key={bundle.name} className="border-b border-border/50 py-2.5 last:border-0">
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span className="font-mono text-[length:var(--text-mono)] text-ink-2">{bundle.name}</span>
                <span className={cn("text-[length:var(--text-table)]", bundle.valid ? "text-ok" : "text-warn")}>
                  {bundle.valid ? "校验通过（清单 / 大小）" : "异常：" + (bundle.error ?? "清单不完整")}
                </span>
                <span className="text-[length:var(--text-table)] text-faint">
                  {startedLabel(bundle.created_at)} · {formatBytes(bundle.total_bytes)} · {bundle.locations.length} 个位置
                </span>
              </div>
              <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[length:var(--text-caption)] text-faint">
                {bundle.stores.map((store) => (
                  <span key={store.name}>
                    {store.name} {formatBytes(store.bytes)}
                  </span>
                ))}
              </div>
            </div>
          ))}
          <div className="flex flex-wrap items-center gap-2 py-2.5">
            <Button className="h-8" disabled={!canWrite || busy} onClick={create}>
              {busy ? "备份中…" : "立即备份"}
            </Button>
            <span className="text-[length:var(--text-caption)] text-faint">
              {canWrite ? "立即生成一份快照，写入上面所有备份目录；备份完成前请稍候。" : "需要 ops.run 权限（平台超管）。"}
            </span>
          </div>
          {notice ? <p className="text-[length:var(--text-table)] text-ok">{notice}</p> : null}
        </>
      )}
      </section>
      <ActionConfirmDialog {...writer.dialogProps} />
    </>
  );
}

function GatewayCard({ state, onRefresh }: { state: GatewayVersionState | null; onRefresh: () => void }) {
  const commit = commitNote(state?.kind === "ok" ? state.info.build_commit : "");

  return (
    <section className="glass rounded-card px-5 py-4">
      <div className="mb-1 flex items-center">
        <h2 className="text-[length:var(--text-page-desc)] font-medium">网关</h2>
        <Button
          variant="ghost"
          className="ml-auto h-6 px-1.5 text-[length:var(--text-table)] text-muted-foreground hover:text-primary"
          onClick={onRefresh}
        >
          <RefreshCw className="mr-1 size-3" /> 刷新
        </Button>
      </div>
      {!state ? (
        <div className="flex items-center gap-2 py-6 text-[length:var(--text-section-title)] text-muted-foreground">
          <Loader2 animated={false} className="size-3.5 animate-spin" /> 读取中…
        </div>
      ) : state.kind === "ok" ? (
        <>
          <Row label="版本" value={state.info.version} />
          <Row label="构建提交" value={state.info.build_commit} warn={commit.warn} hint={commit.hint} />
          <Row label="启动时间" value={startedLabel(state.info.started_at)} hint={state.info.started_at ? "UTC " + state.info.started_at : undefined} />
          <Row
            label="已运行"
            value={state.info.uptime_seconds === null ? "—" : uptimeLabel(state.info.uptime_seconds)}
            hint="每 30 秒自动刷新一次"
          />
        </>
      ) : (
        <Row label="状态" value={state.detail} warn />
      )}
    </section>
  );
}

export function System() {
  const [config, setConfig] = useState<SystemConfig | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [version, setVersion] = useState<GatewayVersionState | null>(null);
  const [databases, setDatabases] = useState<GatewaySchemaState | null>(null);
  const [runtimeConfig, setRuntimeConfig] = useState<GatewayConfigState | null>(null);
  const [usageTimezone, setUsageTimezone] = useState<UsageTimezoneInfo | null>(null);
  const [usageTimezoneError, setUsageTimezoneError] = useState<string | null>(null);
  const [usageHealth, setUsageHealth] = useState<UsageHealthInfo | null>(null);
  const [usageHealthError, setUsageHealthError] = useState<string | null>(null);
  const [backups, setBackups] = useState<SystemBackups | null>(null);
  const [backupsError, setBackupsError] = useState<string | null>(null);

  const loadBackups = () => {
    fetchSystemBackups()
      .then((payload) => {
        setBackups(payload);
        setBackupsError(null);
      })
      .catch((e: Error) => setBackupsError(e.message));
  };

  const loadUsageHealth = () => {
    fetchUsageHealth()
      .then((info) => {
        setUsageHealth(info);
        setUsageHealthError(null);
      })
      .catch((e: Error) => setUsageHealthError(e.message));
  };

  const loadUsageTimezone = () => {
    fetchUsageTimezone()
      .then((info) => {
        setUsageTimezone(info);
        setUsageTimezoneError(null);
      })
      .catch((e: Error) => setUsageTimezoneError(e.message));
  };

  useEffect(() => {
    loadUsageTimezone();
    loadUsageHealth();
    loadBackups();
  }, []);

  useEffect(() => {
    let alive = true;
    void fetchGatewayConfig().then((s) => alive && setRuntimeConfig(s));
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    let alive = true;
    void fetchGatewaySchema().then((s) => alive && setDatabases(s));
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    fetchSystemConfig()
      .then(setConfig)
      .catch((e: Error) => setError(e.message));
  }, []);

  useEffect(() => {
    let alive = true;
    const load = () => void fetchGatewayVersion().then((s) => alive && setVersion(s));
    load();
    const stop = startVersionPolling(load);
    return () => {
      alive = false;
      stop();
    };
  }, []);

  return (
    <>
      <div className="mb-5.5">
        <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">系统信息</h1>
        <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
          网关跑的是哪一版、起来多久了，两个库的结构齐不齐，读了哪些配置，以及管理面自己的配置。
          网关令牌与环境配置项只显示「已配置/未配置」，不会显示具体值；管理面卡片展示网关地址与各库文件路径。
        </p>
      </div>

      <div className="space-y-4">
        <GatewayCard state={version} onRefresh={() => void fetchGatewayVersion().then(setVersion)} />

        <DatabaseCard state={databases} onRefresh={() => void fetchGatewaySchema().then(setDatabases)} />

        <UsageTimezoneCard info={usageTimezone} error={usageTimezoneError} onRefresh={loadUsageTimezone} />

        <UsageChannelHealthCard info={usageHealth} error={usageHealthError} onRefresh={loadUsageHealth} />

        <CapacityHealthCard info={usageHealth} error={usageHealthError} onRefresh={loadUsageHealth} />

        <BackupCard state={backups} error={backupsError} onRefresh={loadBackups} />

        <EnvCard state={runtimeConfig} onRefresh={() => void fetchGatewayConfig().then(setRuntimeConfig)} />

        <section className="glass rounded-card px-5 py-4">
          <h2 className="mb-1 text-[length:var(--text-page-desc)] font-medium">管理面</h2>
          {error ? (
            <p className="py-6 text-center text-[length:var(--text-page-desc)] text-warn">读取失败：{error}</p>
          ) : !config ? (
            <div className="flex items-center justify-center gap-2 py-6 text-[length:var(--text-page-desc)] text-muted-foreground">
              <Loader2 animated={false} className="size-4 animate-spin" /> 读取中…
            </div>
          ) : (
            <>
              <Row label="网关地址" value={config.gateway_base_url} />
              <Row label="网关管理令牌" value={config.gateway_admin_token_configured ? "已配置" : "未配置"} warn={!config.gateway_admin_token_configured} />
              <Row label="管理库" value={config.admin_db.configured ? config.admin_db.path ?? "已配置" : "未配置（账号登录不可用）"} warn={!config.admin_db.configured} />
              <Row label="写入二进制" value={config.apply_binary.configured ? config.apply_binary.path ?? "已配置" : "未配置（admin apply 不可用）"} warn={!config.apply_binary.configured} />
              <Row label="登记库" value={config.registry_db.configured ? config.registry_db.path ?? "已配置" : "未配置"} warn={!config.registry_db.configured} />
              <Row label="密钥库" value={config.keys_db.configured ? config.keys_db.path ?? "已配置" : "未配置"} warn={!config.keys_db.configured} />
              <Row label="用量库" value={config.usage_db.configured ? config.usage_db.path ?? "已配置" : "未配置"} warn={!config.usage_db.configured} />
              <Row label="会话有效期" value={`空闲 ${Math.round(config.session_idle_ttl_seconds / 60)} 分钟 / 最长 ${Math.round(config.session_max_ttl_seconds / 60)} 分钟，单账号最多 ${config.max_sessions_per_account} 个会话`} />
              <Row label="变更计划有效期" value={Math.round(config.plan_ttl_seconds / 60) + " 分钟"} />
              <Row label="Cookie Secure" value={config.cookie_secure ? "开" : "关（内网 http）"} />
            </>
          )}
        </section>
      </div>

      <p className="mt-3 text-[length:var(--text-table)] text-faint">
        配置变更审计记录操作者账号与来源 IP；登录、会话、账号与改密审计在「用户详情 → 登录账号」与安全设置里查看。
      </p>
    </>
  );
}
