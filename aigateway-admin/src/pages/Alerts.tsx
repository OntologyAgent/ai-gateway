import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ActionConfirmDialog } from "@/components/app/ActionConfirmDialog";
import { TableState } from "@/components/app/TableState";
import { useWriteConfirm } from "@/hooks/use-write-confirm";
import type { ConfirmActionResult } from "@/lib/confirm";
import { useCan } from "@/lib/permissions";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";
import {
  CHANNEL_KIND_LABEL,
  RULE_KIND_LABEL,
  ackAlert,
  createAlertSilence,
  endAlertSilence,
  evaluateAlerts,
  fetchAlerts,
  saveAlertChannel,
  saveAlertRule,
  type AlertChannel,
  type AlertRule,
  type AlertsPayload,
} from "@/lib/v12";

type Tab = "rules" | "channels" | "silences" | "events";
type ChannelForm = { id: string; kind: string; name: string; enabled: string; url_ref: string; host: string; port: string; username: string; password_ref: string; from: string; to: string; tls: string };
type RuleForm = { id: string; kind: string; name: string; enabled: string; config: string; channel_ids: string; recipients: string; subscriber_roles: string };

const EMPTY_CHANNEL: ChannelForm = { id: "", kind: "webhook", name: "", enabled: "1", url_ref: "", host: "", port: "465", username: "", password_ref: "", from: "", to: "", tls: "ssl" };
const EMPTY_RULE: RuleForm = { id: "", kind: "quota_threshold", name: "", enabled: "1", config: "{}", channel_ids: "", recipients: "", subscriber_roles: "" };

export function Alerts() {
  const can = useCan();
  const canWrite = can("alert.write");
  const [data, setData] = useState<AlertsPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [tab, setTab] = useState<Tab>("events");
  const [channelOpen, setChannelOpen] = useState(false);
  const [channelForm, setChannelForm] = useState<ChannelForm>(EMPTY_CHANNEL);
  const [ruleOpen, setRuleOpen] = useState(false);
  const [ruleForm, setRuleForm] = useState<RuleForm>(EMPTY_RULE);
  const [silenceOpen, setSilenceOpen] = useState(false);
  const [silenceReason, setSilenceReason] = useState("");
  const [silenceKinds, setSilenceKinds] = useState("");
  const [silenceHours, setSilenceHours] = useState("1");
  const writer = useWriteConfirm();
  const [channelErrors, setChannelErrors] = useState<Record<string, string>>({});
  const [ruleErrors, setRuleErrors] = useState<Record<string, string>>({});
  const [silenceErrors, setSilenceErrors] = useState<Record<string, string>>({});
  const [channelSpec, setChannelSpec] = useState<FormSpec | null>(null);
  const [ruleSpec, setRuleSpec] = useState<FormSpec | null>(null);
  const [silenceSpec, setSilenceSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    if (!channelOpen) return;
    let alive = true;
    fetchFormSpec("alert_channel_upsert").then((spec) => { if (alive) setChannelSpec(spec); }).catch(() => { if (alive) setChannelSpec(null); });
    return () => { alive = false; };
  }, [channelOpen]);
  useEffect(() => {
    if (!ruleOpen) return;
    let alive = true;
    fetchFormSpec("alert_rule_upsert").then((spec) => { if (alive) setRuleSpec(spec); }).catch(() => { if (alive) setRuleSpec(null); });
    return () => { alive = false; };
  }, [ruleOpen]);
  useEffect(() => {
    if (!silenceOpen) return;
    let alive = true;
    fetchFormSpec("alert_silence_add").then((spec) => { if (alive) setSilenceSpec(spec); }).catch(() => { if (alive) setSilenceSpec(null); });
    return () => { alive = false; };
  }, [silenceOpen]);
  const specField = (spec: FormSpec | null, name: string) => spec?.fields.find((field) => field.name === name);
  const channelKindOptions = (channelSpec ? specField(channelSpec, "kind")?.options : undefined) ?? Object.entries(CHANNEL_KIND_LABEL).map(([value, label]) => ({ value, label }));
  const ruleKindOptions = (ruleSpec ? specField(ruleSpec, "kind")?.options : undefined) ?? Object.entries(RULE_KIND_LABEL).map(([value, label]) => ({ value, label }));
  const tlsOptions = (channelSpec ? specField(channelSpec, "tls")?.options : undefined) ?? [
    { value: "ssl", label: "SSL" },
    { value: "starttls", label: "STARTTLS" },
    { value: "none", label: "不加密" },
  ];
  const labelOf = (spec: FormSpec | null, name: string, fallback: string) => specField(spec, name)?.label ?? fallback;
  const errorRows = (errors: Record<string, string>, spec: FormSpec | null) =>
    Object.entries(errors).filter(([, message]) => Boolean(message)).map(([field, message]) => (
      <p key={field} role="alert" className="text-[length:var(--text-caption)] text-destructive">
        {(specField(spec, field)?.label ?? labelOf(spec, field, field)) + "：" + message}
      </p>
    ));

  const load = useCallback(() => {
    fetchAlerts().then((payload) => { setData(payload); setError(null); }).catch((e: Error) => setError(e.message));
  }, []);
  useEffect(() => { load(); }, [load]);

  const openChannel = (row?: AlertChannel) => {
    setChannelErrors({});
    if (!row) { setChannelForm(EMPTY_CHANNEL); setChannelOpen(true); return; }
    const cfg = row.config as Record<string, unknown>;
    setChannelForm({
      id: row.id, kind: row.kind, name: row.name, enabled: row.enabled ? "1" : "0",
      url_ref: String(cfg.url_ref ?? ""), host: String(cfg.host ?? ""), port: String(cfg.port ?? "465"),
      username: String(cfg.username ?? ""), password_ref: String(cfg.password_ref ?? ""),
      from: String(cfg.from ?? ""), to: Array.isArray(cfg.to) ? (cfg.to as string[]).join(",") : "", tls: String(cfg.tls ?? "ssl"),
    });
    setChannelOpen(true);
  };

  const submitChannel = async () => {
    const values: Record<string, unknown> = {
      id: channelForm.id.trim(),
      kind: channelForm.kind,
      name: channelForm.name.trim(),
      enabled: channelForm.enabled === "1" ? "true" : "false",
      url_ref: channelForm.url_ref.trim(),
      host: channelForm.host.trim(),
      port: channelForm.port.trim(),
      username: channelForm.username.trim(),
      password_ref: channelForm.password_ref.trim(),
      from: channelForm.from.trim(),
      to: channelForm.to,
      tls: channelForm.tls,
    };
    const checked = await validateForm("alert_channel_upsert", values);
    if (!checked.ok) {
      setChannelErrors(formErrorMap(checked.errors));
      return;
    }
    setChannelErrors({});
    const config: Record<string, unknown> = channelForm.kind === "email"
      ? {
          host: channelForm.host.trim(), port: Number(channelForm.port) || 465,
          username: channelForm.username.trim() || undefined, password_ref: channelForm.password_ref.trim(),
          from: channelForm.from.trim(), to: channelForm.to.split(",").map((s) => s.trim()).filter(Boolean), tls: channelForm.tls,
        }
      : { url_ref: channelForm.url_ref.trim() };
    if (config.username === undefined) delete config.username;
    const body = { id: channelForm.id.trim(), kind: channelForm.kind, name: channelForm.name.trim(), enabled: channelForm.enabled === "1", config };
    writer.open({
      kind: "alert_channel_upsert",
      target: body.id,
      params: body,
      title: "确认保存通知渠道",
      confirmLabel: "确认保存",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        await saveAlertChannel(body, token);
        return { ok: true, message: "通知渠道已保存：" + body.id };
      },
      onDone: () => {
        setChannelOpen(false);
        setMessage("通知渠道已保存");
        load();
      },
    });
  };

  const openRule = (row?: AlertRule) => {
    setRuleErrors({});
    if (!row) { setRuleForm(EMPTY_RULE); setRuleOpen(true); return; }
    setRuleForm({
      id: row.id, kind: row.kind, name: row.name, enabled: row.enabled ? "1" : "0",
      config: JSON.stringify(row.config, null, 2), channel_ids: row.channel_ids.join(","),
      recipients: row.recipients.join(","), subscriber_roles: row.subscriber_roles.join(","),
    });
    setRuleOpen(true);
  };

  const submitRule = async () => {
    const values: Record<string, unknown> = {
      id: ruleForm.id.trim(),
      kind: ruleForm.kind,
      name: ruleForm.name.trim(),
      enabled: ruleForm.enabled === "1" ? "true" : "false",
      channel_ids: ruleForm.channel_ids,
      recipients: ruleForm.recipients,
      subscriber_roles: ruleForm.subscriber_roles,
      config_json: ruleForm.config,
    };
    const checked = await validateForm("alert_rule_upsert", values);
    if (!checked.ok) {
      setRuleErrors(formErrorMap(checked.errors));
      return;
    }
    setRuleErrors({});
    let config: unknown;
    try { config = JSON.parse(ruleForm.config || "{}"); } catch { setError("规则配置必须是合法 JSON"); return; }
    const body = {
      id: ruleForm.id.trim(), kind: ruleForm.kind, name: ruleForm.name.trim(), enabled: ruleForm.enabled === "1",
      config, channel_ids: ruleForm.channel_ids.split(",").map((s) => s.trim()).filter(Boolean),
      recipients: ruleForm.recipients.split(",").map((s) => s.trim()).filter(Boolean),
      subscriber_roles: ruleForm.subscriber_roles.split(",").map((s) => s.trim()).filter(Boolean),
    };
    writer.open({
      kind: "alert_rule_upsert",
      target: body.id,
      params: body,
      title: "确认保存告警规则",
      confirmLabel: "确认保存",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        await saveAlertRule(body, token);
        return { ok: true, message: "告警规则已保存：" + body.id };
      },
      onDone: () => {
        setRuleOpen(false);
        setMessage("告警规则已保存");
        load();
      },
    });
  };

  const submitSilence = async () => {
    const values = { reason: silenceReason.trim(), hours: silenceHours.trim() || "1", kinds: silenceKinds };
    const checked = await validateForm("alert_silence_add", values);
    if (!checked.ok) {
      setSilenceErrors(formErrorMap(checked.errors));
      return;
    }
    setSilenceErrors({});
    const hours = Math.max(0.1, Number(silenceHours) || 1);
    const endsAt = new Date(Date.now() + hours * 3600_000).toISOString();
    const startsAt = new Date().toISOString();
    const kinds = silenceKinds.split(",").map((s) => s.trim()).filter(Boolean);
    const body = { reason: silenceReason.trim(), starts_at: startsAt, ends_at: endsAt, kinds, hours };
    writer.open({
      kind: "alert_silence_add",
      target: "silence",
      params: body,
      title: "确认创建告警静默窗口",
      confirmLabel: "确认创建",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        await createAlertSilence(body, token);
        return { ok: true, message: "静默窗口已创建" };
      },
      onDone: () => {
        setSilenceOpen(false);
        setSilenceReason("");
        setSilenceKinds("");
        setSilenceHours("1");
        setMessage("静默窗口已创建");
        load();
      },
    });
  };

  const runEvaluate = async () => {
    const checked = await validateForm("alert_evaluate", {});
    if (!checked.ok) { setError(checked.detail || "表单校验未通过"); return; }
    writer.open({
      kind: "alert_evaluate",
      target: "alerts",
      params: {},
      title: "确认立即评估告警规则",
      confirmLabel: "确认评估",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        const res = await evaluateAlerts(token);
        return { ok: true, message: "评估完成，新建 " + res.created.length + " 条告警事件" };
      },
      onDone: (res) => {
        setMessage(res.message ?? "评估完成");
        load();
      },
    });
  };

  const confirmAck = (id: number) => {
    writer.open({
      kind: "alert_event_ack",
      target: String(id),
      params: {},
      title: "确认告警事件",
      confirmLabel: "确认",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        await ackAlert(id, token);
        return { ok: true, message: "已确认告警事件：" + id };
      },
      onDone: (res) => {
        setMessage(res.message ?? "已确认");
        load();
      },
    });
  };

  const confirmEndSilence = (id: string) => {
    writer.open({
      kind: "alert_silence_end",
      target: id,
      params: {},
      title: "确认立即结束静默窗口",
      confirmLabel: "确认结束",
      execute: async ({ token }): Promise<ConfirmActionResult> => {
        await endAlertSilence(id, token);
        return { ok: true, message: "已结束静默窗口：" + id };
      },
      onDone: (res) => {
        setMessage(res.message ?? "已结束");
        load();
      },
    });
  };

  return (
    <>
      <div className="mb-5 flex items-start justify-between gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">告警与通知</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">配额阈值、成本异常、上游故障与凭证到期告警；通知渠道凭据只走环境变量，支持静默与投递记录。</p>
        </div>
        <div className="flex gap-2">
          {canWrite ? <Button variant="outline" className="h-8.5" onClick={() => void runEvaluate()}>立即评估</Button> : null}
          {canWrite ? <Button className="h-8.5 bg-primary" onClick={() => { setTab("events"); openRule(); }}>新建规则</Button> : null}
        </div>
      </div>
      {error ? <p className="mb-2 text-[length:var(--text-table)] text-destructive">{error}</p> : null}
      {message ? <p className="mb-2 text-[length:var(--text-table)] text-muted-foreground">{message}</p> : null}
      <Tabs value={tab} onValueChange={(value) => setTab(value as Tab)} className="gap-0">
        <TabsList aria-label="告警与通知" className="mb-4">
          <TabsTrigger value="events">告警事件与投递</TabsTrigger>
          <TabsTrigger value="rules">告警规则</TabsTrigger>
          <TabsTrigger value="channels">通知渠道</TabsTrigger>
          <TabsTrigger value="silences">静默窗口</TabsTrigger>
        </TabsList>

        <TabsContent value="events">
        <div className="space-y-4">
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader><TableRow><TableHead className="px-4.5">时间</TableHead><TableHead>类型</TableHead><TableHead>级别</TableHead><TableHead>标题</TableHead><TableHead>{"详情"}</TableHead><TableHead>状态</TableHead><TableHead className="text-right">操作</TableHead></TableRow></TableHeader>
              <TableBody>
                {(data?.events ?? []).map((ev) => (
                  <TableRow key={ev.id}>
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{ev.ts}</TableCell>
                    <TableCell>{RULE_KIND_LABEL[ev.kind] ?? ev.kind}</TableCell>
                    <TableCell>{ev.severity === "critical" ? "严重" : ev.severity === "warning" ? "警告" : "提示"}</TableCell>
                    <TableCell className="text-[length:var(--text-table)]">{ev.title}</TableCell>
                    <TableCell className="max-w-[280px] truncate text-[length:var(--text-table)]" title={ev.detail_summary}>{ev.detail_summary || "—"}</TableCell>
                    <TableCell>{ev.status === "open" ? "未确认" : "已确认"}</TableCell>
                    <TableCell className="pr-4.5 text-right">
                      {canWrite && ev.status === "open" ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => confirmAck(ev.id)}>确认</Button> : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!data ? <TableState kind="loading" /> : data.events.length === 0 ? <TableState kind="empty" title="暂无告警事件" /> : null}
          </div>
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader><TableRow><TableHead className="px-4.5">投递时间</TableHead><TableHead>事件</TableHead><TableHead>渠道</TableHead><TableHead>目标</TableHead><TableHead>结果</TableHead><TableHead>尝试</TableHead></TableRow></TableHeader>
              <TableBody>
                {(data?.deliveries ?? []).slice(0, 30).map((d) => (
                  <TableRow key={d.id}>
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{d.ts}</TableCell>
                    <TableCell>{d.event_id}</TableCell>
                    <TableCell>{d.channel_id}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{d.target}</TableCell>
                    <TableCell>{d.ok ? "成功" : "失败：" + (d.error ?? "未知")}</TableCell>
                    <TableCell>{d.attempts}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
        </TabsContent>

        <TabsContent value="rules">
        <div className="rounded-card border border-border bg-white/70">
          <Table>
            <TableHeader><TableRow><TableHead className="px-4.5">编号</TableHead><TableHead>类型</TableHead><TableHead>名称</TableHead><TableHead>启用</TableHead><TableHead>阈值/条件</TableHead><TableHead>通知渠道</TableHead><TableHead>收件人</TableHead><TableHead>订阅角色</TableHead><TableHead className="text-right">操作</TableHead></TableRow></TableHeader>
            <TableBody>
              {(data?.rules ?? []).map((rule) => (
                <TableRow key={rule.id}>
                  <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{rule.id}</TableCell>
                  <TableCell>{RULE_KIND_LABEL[rule.kind] ?? rule.kind}</TableCell>
                  <TableCell>{rule.name}</TableCell>
                  <TableCell>{rule.enabled ? "启用" : "停用"}</TableCell>
                  <TableCell className="max-w-[240px] text-[length:var(--text-table)]" title={rule.config_summary}>{rule.config_summary || "—"}</TableCell>
                  <TableCell className="font-mono text-[length:var(--text-table)]">{rule.channel_ids.join("、") || "全部启用渠道"}</TableCell>
                  <TableCell className="text-[length:var(--text-table)]">{rule.recipients.join("、") || "—"}</TableCell>
                  <TableCell className="text-[length:var(--text-table)]">{rule.subscriber_roles.join("、") || "—"}</TableCell>
                  <TableCell className="pr-4.5 text-right">{canWrite ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => openRule(rule)}>编辑</Button> : null}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          {!data ? <TableState kind="loading" /> : data.rules.length === 0 ? <TableState kind="empty" title="暂无告警规则" /> : null}
        </div>
        </TabsContent>

        <TabsContent value="channels">
        <div className="space-y-3">
          {canWrite ? <div className="flex justify-end"><Button className="h-8 bg-primary" onClick={() => openChannel()}>新建通知渠道</Button></div> : null}
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader><TableRow><TableHead className="px-4.5">编号</TableHead><TableHead>类型</TableHead><TableHead>名称</TableHead><TableHead>配置</TableHead><TableHead>启用</TableHead><TableHead className="text-right">操作</TableHead></TableRow></TableHeader>
              <TableBody>
                {(data?.channels ?? []).map((ch) => (
                  <TableRow key={ch.id}>
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{ch.id}</TableCell>
                    <TableCell>{CHANNEL_KIND_LABEL[ch.kind] ?? ch.kind}</TableCell>
                    <TableCell>{ch.name}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{JSON.stringify(ch.config)}</TableCell>
                    <TableCell>{ch.enabled ? "启用" : "停用"}</TableCell>
                    <TableCell className="pr-4.5 text-right">{canWrite ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => openChannel(ch)}>编辑</Button> : null}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!data ? <TableState kind="loading" /> : data.channels.length === 0 ? <TableState kind="empty" title="还没有通知渠道" /> : null}
          </div>
        </div>
        </TabsContent>

        <TabsContent value="silences">
        <div className="space-y-3">
          {canWrite ? <div className="flex justify-end"><Button className="h-8 bg-primary" onClick={() => setSilenceOpen(true)}>新建静默窗口</Button></div> : null}
          <div className="rounded-card border border-border bg-white/70">
            <Table>
              <TableHeader><TableRow><TableHead className="px-4.5">编号</TableHead><TableHead>理由</TableHead><TableHead>开始</TableHead><TableHead>结束</TableHead><TableHead>类型</TableHead><TableHead className="text-right">操作</TableHead></TableRow></TableHeader>
              <TableBody>
                {(data?.silences ?? []).map((s) => (
                  <TableRow key={s.id}>
                    <TableCell className="px-4.5 py-2 font-mono text-[length:var(--text-table)]">{s.id}</TableCell>
                    <TableCell>{s.reason}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{s.starts_at}</TableCell>
                    <TableCell className="font-mono text-[length:var(--text-table)]">{s.ends_at}</TableCell>
                    <TableCell>{s.kinds.map((k) => RULE_KIND_LABEL[k] ?? k).join("、") || "全部类型"}</TableCell>
                    <TableCell className="pr-4.5 text-right">{canWrite ? <Button variant="ghost" className="h-7 px-2 text-[length:var(--text-section-title)]" onClick={() => confirmEndSilence(s.id)}>立即结束</Button> : null}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!data ? <TableState kind="loading" /> : data.silences.length === 0 ? <TableState kind="empty" title="没有静默窗口" /> : null}
          </div>
        </div>
        </TabsContent>
      </Tabs>

      <Dialog open={channelOpen} onOpenChange={setChannelOpen}>
        <DialogContent className="max-h-[85vh] max-w-xl overflow-y-auto">
          <DialogHeader><DialogTitle>通知渠道</DialogTitle><DialogDescription>凭据只走环境变量：这里填的是环境变量名（URL / SMTP 口令），不保存明文。</DialogDescription></DialogHeader>
          {errorRows(channelErrors, channelSpec)}
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "id", "渠道编号")}<input id="channel-id" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={channelForm.id} onChange={(e) => setChannelForm({ ...channelForm, id: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "name", "渠道名称")}<input id="channel-name" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.name} onChange={(e) => setChannelForm({ ...channelForm, name: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "kind", "渠道类型")}<Select value={channelForm.kind} onValueChange={(v) => setChannelForm({ ...channelForm, kind: v })}><SelectTrigger id="channel-kind"><SelectValue /></SelectTrigger><SelectContent>{channelKindOptions.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "enabled", "启用")}<Select value={channelForm.enabled} onValueChange={(v) => setChannelForm({ ...channelForm, enabled: v })}><SelectTrigger id="channel-enabled"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="1">启用</SelectItem><SelectItem value="0">停用</SelectItem></SelectContent></Select></label>
            {channelForm.kind === "email" ? (
              <>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "host", "SMTP 主机（邮件渠道）")}<input id="channel-host" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.host} onChange={(e) => setChannelForm({ ...channelForm, host: e.target.value })} /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "port", "SMTP 端口（邮件渠道）")}<input id="channel-port" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.port} onChange={(e) => setChannelForm({ ...channelForm, port: e.target.value })} /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "username", "SMTP 用户名（可选）")}<input id="channel-username" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.username} onChange={(e) => setChannelForm({ ...channelForm, username: e.target.value })} /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "password_ref", "SMTP 口令环境变量名（邮件渠道）")}<input id="channel-password-ref" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={channelForm.password_ref} onChange={(e) => setChannelForm({ ...channelForm, password_ref: e.target.value })} placeholder="AGW_NOTIFY_SMTP_PASSWORD" /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "from", "发件人邮箱（邮件渠道）")}<input id="channel-from" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.from} onChange={(e) => setChannelForm({ ...channelForm, from: e.target.value })} /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "to", "收件人邮箱（邮件渠道，逗号分隔）")}<input id="channel-to" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={channelForm.to} onChange={(e) => setChannelForm({ ...channelForm, to: e.target.value })} /></label>
                <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(channelSpec, "tls", "传输加密（邮件渠道）")}<Select value={channelForm.tls} onValueChange={(v) => setChannelForm({ ...channelForm, tls: v })}><SelectTrigger id="channel-tls"><SelectValue /></SelectTrigger><SelectContent>{tlsOptions.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select></label>
              </>
            ) : (
              <label className="space-y-1 text-[length:var(--text-table)] sm:col-span-2">{labelOf(channelSpec, "url_ref", "回调地址环境变量名（非邮件渠道）")}<input id="channel-url-ref" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={channelForm.url_ref} onChange={(e) => setChannelForm({ ...channelForm, url_ref: e.target.value })} placeholder="AGW_NOTIFY_WEBHOOK_URL" /></label>
            )}
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setChannelOpen(false)}>取消</Button><Button className="bg-primary" onClick={() => void submitChannel()} disabled={!channelForm.id.trim() || !channelForm.name.trim()}>保存渠道</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={ruleOpen} onOpenChange={setRuleOpen}>
        <DialogContent className="max-h-[85vh] max-w-2xl overflow-y-auto">
          <DialogHeader><DialogTitle>告警规则</DialogTitle><DialogDescription>配置各类告警阈值、通知渠道、收件人与订阅角色。</DialogDescription></DialogHeader>
          {errorRows(ruleErrors, ruleSpec)}
          <div className="grid gap-3 sm:grid-cols-2">
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "id", "规则编号")}<input id="rule-id" className="h-9 w-full rounded-ctl border border-border px-2 font-mono text-[length:var(--text-control)]" value={ruleForm.id} onChange={(e) => setRuleForm({ ...ruleForm, id: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "name", "规则名称")}<input id="rule-name" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={ruleForm.name} onChange={(e) => setRuleForm({ ...ruleForm, name: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "kind", "规则类型")}<Select value={ruleForm.kind} onValueChange={(v) => setRuleForm({ ...ruleForm, kind: v })}><SelectTrigger id="rule-kind"><SelectValue /></SelectTrigger><SelectContent>{ruleKindOptions.map((option) => <SelectItem key={option.value} value={option.value}>{option.label}</SelectItem>)}</SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "enabled", "启用")}<Select value={ruleForm.enabled} onValueChange={(v) => setRuleForm({ ...ruleForm, enabled: v })}><SelectTrigger id="rule-enabled"><SelectValue /></SelectTrigger><SelectContent><SelectItem value="1">启用</SelectItem><SelectItem value="0">停用</SelectItem></SelectContent></Select></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "channel_ids", "通知渠道编号（逗号分隔，留空 = 全部启用渠道）")}<Input id="rule-channels" value={ruleForm.channel_ids} onChange={(e) => setRuleForm({ ...ruleForm, channel_ids: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "recipients", "额外收件人邮箱（逗号分隔）")}<Input id="rule-recipients" value={ruleForm.recipients} onChange={(e) => setRuleForm({ ...ruleForm, recipients: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)]">{labelOf(ruleSpec, "subscriber_roles", "订阅角色（逗号分隔：platform_admin,ops,cost_admin,internal_readonly）")}<Input id="rule-roles" value={ruleForm.subscriber_roles} onChange={(e) => setRuleForm({ ...ruleForm, subscriber_roles: e.target.value })} /></label>
            <label className="space-y-1 text-[length:var(--text-table)] sm:col-span-2">{labelOf(ruleSpec, "config_json", "规则配置 JSON（对象）")}<Textarea id="rule-config" className="min-h-[120px] font-mono" value={ruleForm.config} onChange={(e) => setRuleForm({ ...ruleForm, config: e.target.value })} /></label>
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setRuleOpen(false)}>取消</Button><Button className="bg-primary" onClick={() => void submitRule()} disabled={!ruleForm.id.trim() || !ruleForm.name.trim()}>保存规则</Button></DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={silenceOpen} onOpenChange={setSilenceOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader><DialogTitle>新建静默窗口</DialogTitle><DialogDescription>窗口内命中类型的告警仍记录事件，但不发送通知。</DialogDescription></DialogHeader>
          {errorRows(silenceErrors, silenceSpec)}
          <div className="space-y-3">
            <label className="block space-y-1 text-[length:var(--text-table)]">{labelOf(silenceSpec, "reason", "静默理由")}<Input id="silence-reason" value={silenceReason} onChange={(e) => setSilenceReason(e.target.value)} /></label>
            <label className="block space-y-1 text-[length:var(--text-table)]">{labelOf(silenceSpec, "hours", "持续小时数")}<input id="silence-hours" className="h-9 w-full rounded-ctl border border-border px-2 text-[length:var(--text-control)]" value={silenceHours} onChange={(e) => setSilenceHours(e.target.value)} /></label>
            <label className="block space-y-1 text-[length:var(--text-table)]">{labelOf(silenceSpec, "kinds", "静默类型（逗号分隔，留空 = 全部）")}<Input id="silence-kinds" value={silenceKinds} onChange={(e) => setSilenceKinds(e.target.value)} placeholder="quota_threshold,cost_anomaly" /></label>
          </div>
          <DialogFooter><Button variant="outline" onClick={() => setSilenceOpen(false)}>取消</Button><Button className="bg-primary" onClick={() => void submitSilence()}>创建静默</Button></DialogFooter>
        </DialogContent>
      </Dialog>
      <ActionConfirmDialog {...writer.dialogProps} />
    </>
  );
}
