import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { Loader2, RefreshCw } from "pulsoicon-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { TableState } from "@/components/app/TableState";
import {
  ApiError,
  getMailSettings,
  getMailTemplates,
  getOnboardingDeliveries,
  getOnboardingPolicy,
  previewMailTemplate,
  reauthOnboarding,
  resetMailTemplate,
  retryOnboardingDelivery,
  testMail,
  testMailTemplate,
  updateMailSettings,
  updateMailTemplate,
  updateOnboardingPolicy,
  type DeliveryRef,
  type MailDelivery,
  type MailSettings,
  type MailTemplate,
  type MailTemplateDraft,
  type MailTemplatePreview,
  type MailTemplatesPayload,
  type OnboardingPolicy,
} from "@/lib/auth";
import { fetchTeams, fetchProjects, type IdentityProject, type IdentityTeam } from "@/lib/identity";
import {
  DEFAULT_ALLOWED_TEMPLATE_VARIABLES,
  DOMAIN_POLICY_HINT,
  POLICY_IMPACT_WARNING,
  TEMPLATE_LIMITS,
  TEMPLATE_PREVIEW_HINT,
  buildMailSettingsPayload,
  deliveryStatusText,
  deliveryStatusTone,
  formatPublicDomainWarnings,
  mailSecurityText,
  mailSettingsDraft,
  parseDomainList,
  parseModelsInput,
  templateKeyText,
  validateTemplateDraft,
  type MailSettingsDraft,
  type StatusTone,
} from "@/lib/onboarding";
import { fetchOrganizations, type Organization } from "@/lib/organizations";
import { useCan } from "@/lib/permissions";
import { fetchModelGroups, type ModelGroupRow } from "@/lib/v12";
import { cn } from "@/lib/utils";

type OnboardingTab = "mail" | "templates" | "policy" | "deliveries";

const TEMPLATE_KEYS = ["account_invite", "organization_invite", "team_invite"];

const MAIL_TYPE_TEXT: Record<string, string> = {
  account_invite: "账号邀请",
  organization_invite: "组织邀请",
  team_invite: "团队邀请",
  registration_verify: "注册验证",
  password_reset: "密码重置",
  alert: "告警通知",
  test: "测试邮件",
};

const POLICY_FIELD_LABELS: Record<string, string> = {
  policy: "策略",
  self_registration_enabled: "启用自助注册",
  allowed_email_domains: "邮箱域名白名单",
  default_account_kind: "默认账号类型",
  default_role: "默认全局角色",
  default_org_role: "默认组织角色",
  default_team_role: "默认团队角色",
  default_organization_id: "默认组织",
  default_team_id: "默认团队",
  default_project_id: "默认项目",
  default_models: "默认模型列表",
};

const MAIL_FIELD_KEYS = new Set([
  "enabled",
  "host",
  "port",
  "security",
  "username",
  "password",
  "from_address",
  "from_name",
  "reply_to",
  "public_base_url",
  "site_name",
  "support_email",
]);

type ReauthRequest = {
  title: string;
  description: string;
  action: string;
  target: string;
  confirmLabel: string;
  onAuthorized: (token: string) => Promise<void>;
};

type PolicyDraft = {
  self_registration_enabled: boolean;
  allowed_email_domains_text: string;
  default_role: string;
  default_organization_id: string;
  default_org_role: string;
  default_team_id: string;
  default_team_role: string;
  default_project_id: string;
  default_models_text: string;
};

function policyToDraft(policy: OnboardingPolicy): PolicyDraft {
  return {
    self_registration_enabled: Boolean(policy.self_registration_enabled),
    allowed_email_domains_text: (policy.allowed_email_domains ?? []).join("\n"),
    default_role: "internal_member",
    default_organization_id: policy.default_organization_id ?? "",
    default_org_role: policy.default_org_role || "org_member",
    default_team_id: policy.default_team_id ?? "",
    default_team_role: policy.default_team_role || "user",
    default_project_id: policy.default_project_id ?? "",
    default_models_text: (policy.default_models ?? []).join("\n"),
  };
}

function FieldError({ message }: { message?: string | null }) {
  if (!message) return null;
  return <p className="mt-1 text-[length:var(--text-caption)] text-destructive">{message}</p>;
}

function TonePill({ tone, children }: { tone: StatusTone; children: ReactNode }) {
  const text = tone === "ok" ? "text-ok" : tone === "warn" ? "text-destructive" : tone === "pending" ? "text-warn" : "text-faint";
  const dot = tone === "ok" ? "bg-ok" : tone === "warn" ? "bg-destructive" : tone === "pending" ? "bg-warn" : "bg-off";
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-[length:var(--text-table)] whitespace-nowrap", text)}>
      <span className={cn("size-1.5 shrink-0 rounded-full", dot)} />
      {children}
    </span>
  );
}

function formatTime(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleString("zh-CN", { hour12: false });
}

function mailTypeText(type: string | null | undefined): string {
  return MAIL_TYPE_TEXT[type ?? ""] ?? (type || "未知类型");
}

function ReauthDialog({ request, onClose }: { request: ReauthRequest | null; onClose: () => void }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function confirm(event: React.FormEvent) {
    event.preventDefault();
    if (!request || busy || !password) return;
    setBusy(true);
    setError(null);
    const result = await reauthOnboarding(password, request.action, request.target);
    if (!result.ok) {
      setBusy(false);
      setError(result.error);
      return;
    }
    try {
      await request.onAuthorized(result.token);
      setPassword("");
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败");
    } finally {
      setBusy(false);
      setPassword("");
    }
  }

  return (
    <Dialog
      open={request !== null}
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent className="glass max-w-[440px] rounded-card border-border sm:max-w-[440px]">
        <form onSubmit={confirm} className="space-y-4">
          <DialogHeader>
            <DialogTitle className="text-[length:var(--text-dialog-title)]">{request?.title ?? "二次验证"}</DialogTitle>
            <DialogDescription className="text-[length:var(--text-section-title)] text-muted-foreground">
              {request?.description ?? "敏感操作需要输入当前账号密码再次验证。"}
            </DialogDescription>
          </DialogHeader>
          <div>
            <Label htmlFor="onboarding-reauth-password" className="mb-1.5 block text-[length:var(--text-table)] text-muted-foreground">
              当前密码
            </Label>
            <Input
              id="onboarding-reauth-password"
              type="password"
              autoComplete="current-password"
              autoFocus
              value={password}
              onChange={(event) => {
                setPassword(event.target.value);
                if (error) setError(null);
              }}
              placeholder="输入当前账号密码"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
            <p className="mt-1.5 text-[length:var(--text-caption)] text-faint">
              验证凭证一次性使用，只对本次操作有效；页面不保存密码与凭证。
            </p>
          </div>
          {error ? (
            <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
              {error}
            </div>
          ) : null}
          <DialogFooter className="gap-2">
            <Button type="button" variant="outline" className="h-8.5" onClick={onClose} disabled={busy}>
              取消
            </Button>
            <Button type="submit" className="h-8.5 bg-primary" disabled={busy || !password}>
              {busy ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
              {busy ? "验证中…" : request?.confirmLabel ?? "确认"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** 账号入驻设置：按 onboarding.read 只读查看，写控件按 onboarding.write 控制。 */
export function Onboarding() {
  const can = useCan();
  if (!can("onboarding.read")) {
    return (
      <div className="glass rounded-card">
        <TableState kind="forbidden" title="无权限访问账号入驻设置" description="该页面仅对具备 onboarding.read 权限的账号开放。" />
      </div>
    );
  }
  return <OnboardingContent />;
}

function OnboardingContent() {
  const can = useCan();
  const canWrite = can("onboarding.write");
  const [tab, setTab] = useState<OnboardingTab>("mail");
  const [reauth, setReauth] = useState<ReauthRequest | null>(null);

  // ── 邮件服务 ─────────────────────────────────────────────
  const [mail, setMail] = useState<MailSettings | null>(null);
  const [mailDraft, setMailDraft] = useState<MailSettingsDraft | null>(null);
  const [mailPassword, setMailPassword] = useState("");
  const [mailClearPassword, setMailClearPassword] = useState(false);
  const [mailLoading, setMailLoading] = useState(true);
  const [mailError, setMailError] = useState<string | null>(null);
  const [mailFieldErrors, setMailFieldErrors] = useState<Record<string, string>>({});
  const [mailNotice, setMailNotice] = useState<string | null>(null);
  const [mailSaving, setMailSaving] = useState(false);
  const [testTo, setTestTo] = useState("");
  const [testDelivery, setTestDelivery] = useState<DeliveryRef | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  // ── 模板 ─────────────────────────────────────────────────
  const [templatesPayload, setTemplatesPayload] = useState<MailTemplatesPayload | null>(null);
  const [templateKey, setTemplateKey] = useState("account_invite");
  const [templateDraft, setTemplateDraft] = useState<MailTemplateDraft | null>(null);
  const [templateLoading, setTemplateLoading] = useState(true);
  const [templateError, setTemplateError] = useState<string | null>(null);
  const [templateFieldErrors, setTemplateFieldErrors] = useState<Record<string, string>>({});
  const [templateNotice, setTemplateNotice] = useState<string | null>(null);
  const [templateBusy, setTemplateBusy] = useState<string | null>(null);
  const [templatePreview, setTemplatePreview] = useState<MailTemplatePreview | null>(null);
  const [templatePreviewError, setTemplatePreviewError] = useState<string | null>(null);
  const [templateTestTo, setTemplateTestTo] = useState("");
  const [templateTestDelivery, setTemplateTestDelivery] = useState<DeliveryRef | null>(null);

  // ── 策略与选项 ───────────────────────────────────────────
  const [policy, setPolicy] = useState<OnboardingPolicy | null>(null);
  const [policyDraft, setPolicyDraft] = useState<PolicyDraft | null>(null);
  const [policyLoading, setPolicyLoading] = useState(true);
  const [policyError, setPolicyError] = useState<string | null>(null);
  const [policyFieldErrors, setPolicyFieldErrors] = useState<Record<string, string>>({});
  const [policyNotice, setPolicyNotice] = useState<string | null>(null);
  const [policySaving, setPolicySaving] = useState(false);
  const [policyConfirmed, setPolicyConfirmed] = useState(false);
  const [domainInputErrors, setDomainInputErrors] = useState<string[]>([]);
  const [orgOptions, setOrgOptions] = useState<Organization[]>([]);
  const [teamOptions, setTeamOptions] = useState<IdentityTeam[]>([]);
  const [projectOptions, setProjectOptions] = useState<IdentityProject[]>([]);
  const [modelOptions, setModelOptions] = useState<ModelGroupRow[]>([]);
  const [optionsError, setOptionsError] = useState<string | null>(null);

  // ── 投递记录 ─────────────────────────────────────────────
  const [deliveries, setDeliveries] = useState<MailDelivery[]>([]);
  const [deliveriesLoading, setDeliveriesLoading] = useState(true);
  const [deliveriesError, setDeliveriesError] = useState<string | null>(null);
  const [deliveryBusy, setDeliveryBusy] = useState<string | null>(null);
  const [deliveryNotice, setDeliveryNotice] = useState<string | null>(null);

  const fetchMail = useCallback(() => {
    getMailSettings()
      .then((settings) => {
        setMail(settings);
        setMailDraft(mailSettingsDraft(settings));
        setMailPassword("");
        setMailClearPassword(false);
        setMailFieldErrors({});
      })
      .catch((e: unknown) => setMailError(e instanceof Error ? e.message : "读取邮件配置失败"))
      .finally(() => setMailLoading(false));
  }, []);

  const loadMail = useCallback(() => {
    setMailLoading(true);
    setMailError(null);
    fetchMail();
  }, [fetchMail]);

  useEffect(() => {
    fetchMail();
  }, [fetchMail]);

  const fetchTemplates = useCallback(() => {
    getMailTemplates()
      .then((payload) => {
        setTemplatesPayload(payload);
        const first = payload.templates.find((item) => item.template_key === "account_invite") ?? payload.templates[0];
        if (first) {
          setTemplateKey(first.template_key);
          setTemplateDraft({ subject: first.subject, html_body: first.html_body, text_body: first.text_body });
        }
      })
      .catch((e: unknown) => setTemplateError(e instanceof Error ? e.message : "读取邮件模板失败"))
      .finally(() => setTemplateLoading(false));
  }, []);

  const loadTemplates = useCallback(() => {
    setTemplateLoading(true);
    setTemplateError(null);
    fetchTemplates();
  }, [fetchTemplates]);

  useEffect(() => {
    fetchTemplates();
  }, [fetchTemplates]);

  const fetchPolicy = useCallback(() => {
    getOnboardingPolicy()
      .then((next) => {
        setPolicy(next);
        setPolicyDraft(policyToDraft(next));
        setPolicyConfirmed(false);
        setPolicyFieldErrors({});
      })
      .catch((e: unknown) => setPolicyError(e instanceof Error ? e.message : "读取入驻策略失败"))
      .finally(() => setPolicyLoading(false));
  }, []);

  const loadPolicy = useCallback(() => {
    setPolicyLoading(true);
    setPolicyError(null);
    setDomainInputErrors([]);
    fetchPolicy();
  }, [fetchPolicy]);

  useEffect(() => {
    fetchPolicy();
  }, [fetchPolicy]);

  useEffect(() => {
    let alive = true;
    const failures: string[] = [];
    Promise.allSettled([fetchOrganizations(), fetchTeams(), fetchProjects(), fetchModelGroups()]).then((results) => {
      if (!alive) return;
      const [orgRes, teamRes, projectRes, modelRes] = results;
      if (orgRes.status === "fulfilled") setOrgOptions(orgRes.value.organizations);
      else failures.push("组织");
      if (teamRes.status === "fulfilled") setTeamOptions(teamRes.value.teams);
      else failures.push("团队");
      if (projectRes.status === "fulfilled") setProjectOptions(projectRes.value.projects);
      else failures.push("项目");
      if (modelRes.status === "fulfilled") setModelOptions(modelRes.value.model_groups);
      else failures.push("模型组");
      setOptionsError(
        failures.length > 0
          ? "部分选项加载失败（" + failures.join("、") + "），可直接输入编号，由服务端校验。"
          : null,
      );
    });
    return () => {
      alive = false;
    };
  }, []);

  const fetchDeliveries = useCallback(() => {
    return getOnboardingDeliveries({ limit: 100 })
      .then((payload) => {
        setDeliveries(payload.deliveries);
        setTestDelivery((prev) => {
          if (!prev) return prev;
          const found = payload.deliveries.find((item) => item.id === prev.id);
          return found ? { id: found.id, status: found.status } : prev;
        });
        setTemplateTestDelivery((prev) => {
          if (!prev) return prev;
          const found = payload.deliveries.find((item) => item.id === prev.id);
          return found ? { id: found.id, status: found.status } : prev;
        });
      })
      .catch((e: unknown) => setDeliveriesError(e instanceof Error ? e.message : "读取投递记录失败"))
      .finally(() => setDeliveriesLoading(false));
  }, []);

  const refreshDeliveries = useCallback(() => {
    setDeliveriesLoading(true);
    setDeliveriesError(null);
    return fetchDeliveries();
  }, [fetchDeliveries]);

  useEffect(() => {
    void fetchDeliveries();
  }, [fetchDeliveries]);

  const teamsForOrg = useMemo(() => {
    const orgId = policyDraft?.default_organization_id.trim() ?? "";
    if (!orgId) return teamOptions;
    return teamOptions.filter((team) => team.organization_id === orgId);
  }, [teamOptions, policyDraft?.default_organization_id]);

  const projectsForTeam = useMemo(() => {
    const teamId = policyDraft?.default_team_id.trim() ?? "";
    if (!teamId) return projectOptions;
    return projectOptions.filter((project) => project.team_id === teamId);
  }, [projectOptions, policyDraft?.default_team_id]);

  const allowedVariables = templatesPayload?.allowed_variables ?? DEFAULT_ALLOWED_TEMPLATE_VARIABLES;
  const templateLimits = templatesPayload?.limits ?? TEMPLATE_LIMITS;
  const currentTemplate = templatesPayload?.templates.find((item) => item.template_key === templateKey) ?? null;
  const validationEntries = Object.entries(policy?.validation?.fields ?? {});
  const publicWarnings = formatPublicDomainWarnings(policy?.public_domain_warnings);
  const unknownMailErrors = Object.entries(mailFieldErrors).filter(([field]) => !MAIL_FIELD_KEYS.has(field));

  function updateMailDraft(patch: Partial<MailSettingsDraft>) {
    setMailDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setMailNotice(null);
  }

  function clearMailFieldError(field: string) {
    setMailFieldErrors((prev) => {
      if (!(field in prev)) return prev;
      const next = { ...prev };
      delete next[field];
      return next;
    });
  }

  function handleMailError(e: unknown, fallback: string) {
    if (e instanceof ApiError) {
      if (e.fields) setMailFieldErrors(e.fields);
      setMailError(e.message);
      return;
    }
    setMailError(e instanceof Error ? e.message : fallback);
  }

  function saveMail() {
    if (!canWrite) return;
    if (!mailDraft || !mail) return;
    const payload = buildMailSettingsPayload(mailDraft, { password: mailPassword, clearPassword: mailClearPassword });
    setReauth({
      title: "保存邮件配置",
      description: "保存系统邮件配置需要输入当前账号密码再次验证。",
      action: "mail.settings",
      target: "1",
      confirmLabel: "验证并保存",
      onAuthorized: async (token) => {
        setMailSaving(true);
        setMailError(null);
        setMailNotice(null);
        setMailFieldErrors({});
        try {
          const updated = await updateMailSettings(payload, token);
          setMail(updated);
          setMailDraft(mailSettingsDraft(updated));
          setMailPassword("");
          setMailClearPassword(false);
          setMailNotice("邮件配置已保存。");
        } catch (e) {
          handleMailError(e, "保存邮件配置失败");
        } finally {
          setMailSaving(false);
        }
      },
    });
  }

  function sendMailTest() {
    if (!canWrite) return;
    const to = testTo.trim();
    if (!to) {
      setTestError("请输入测试收件邮箱");
      return;
    }
    setTestError(null);
    setReauth({
      title: "发送测试邮件",
      description: "发送测试邮件需要输入当前账号密码再次验证。",
      action: "mail.test",
      target: "1",
      confirmLabel: "验证并发送",
      onAuthorized: async (token) => {
        setTestError(null);
        try {
          const result = await testMail(to, token);
          setTestDelivery(result.delivery);
          void refreshDeliveries();
        } catch (e) {
          setTestError(e instanceof Error ? e.message : "发送测试邮件失败");
        }
      },
    });
  }

  function selectTemplate(key: string) {
    setTemplateKey(key);
    const item = templatesPayload?.templates.find((entry) => entry.template_key === key);
    setTemplateDraft(
      item
        ? { subject: item.subject, html_body: item.html_body, text_body: item.text_body }
        : { subject: "", html_body: "", text_body: "" },
    );
    setTemplateFieldErrors({});
    setTemplateError(null);
    setTemplateNotice(null);
    setTemplatePreview(null);
    setTemplatePreviewError(null);
    setTemplateTestDelivery(null);
  }

  function updateTemplateDraft(patch: Partial<MailTemplateDraft>) {
    setTemplateDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setTemplateNotice(null);
  }

  function applySavedTemplate(saved: MailTemplate) {
    setTemplatesPayload((prev) => {
      if (!prev) return prev;
      const exists = prev.templates.some((item) => item.template_key === saved.template_key);
      const templates = exists
        ? prev.templates.map((item) => (item.template_key === saved.template_key ? { ...item, ...saved } : item))
        : [...prev.templates, saved];
      return { ...prev, templates };
    });
    setTemplateDraft({ subject: saved.subject, html_body: saved.html_body, text_body: saved.text_body });
    setTemplateFieldErrors({});
    setTemplatePreview(null);
    setTemplatePreviewError(null);
  }

  function handleTemplateError(e: unknown) {
    if (e instanceof ApiError) {
      const fields = e.fields ?? (e.field ? { [e.field]: e.message } : {});
      if (Object.keys(fields).length > 0) setTemplateFieldErrors(fields);
      setTemplateError(e.message);
      return;
    }
    setTemplateError(e instanceof Error ? e.message : "模板操作失败");
  }

  function validateCurrentTemplate(): boolean {
    if (!templateDraft) return false;
    const errors = validateTemplateDraft(templateDraft, allowedVariables, templateLimits);
    setTemplateFieldErrors(errors);
    return Object.keys(errors).length === 0;
  }

  async function runPreview() {
    if (!canWrite) return;
    if (!templateDraft || !validateCurrentTemplate()) return;
    setTemplateBusy("preview");
    setTemplatePreview(null);
    setTemplatePreviewError(null);
    setTemplateNotice(null);
    setTemplateError(null);
    try {
      const result = await previewMailTemplate(templateKey, templateDraft);
      setTemplatePreview(result);
    } catch (e) {
      setTemplatePreviewError(e instanceof Error ? e.message : "预览邮件模板失败");
    } finally {
      setTemplateBusy(null);
    }
  }

  function saveTemplate() {
    if (!canWrite) return;
    if (!templateDraft || !validateCurrentTemplate()) return;
    const key = templateKey;
    const draft = templateDraft;
    setReauth({
      title: "保存模板：" + templateKeyText(key),
      description: "保存邮件模板会生成新版本，需要输入当前账号密码再次验证。",
      action: "mail.template",
      target: key,
      confirmLabel: "验证并保存",
      onAuthorized: async (token) => {
        setTemplateBusy("save");
        setTemplateError(null);
        setTemplateNotice(null);
        setTemplateFieldErrors({});
        try {
          const saved = await updateMailTemplate(key, draft, token);
          applySavedTemplate(saved);
          setTemplateNotice("模板已保存，当前版本 " + saved.version + "。");
        } catch (e) {
          handleTemplateError(e);
        } finally {
          setTemplateBusy(null);
        }
      },
    });
  }

  function resetTemplate() {
    if (!canWrite) return;
    const key = templateKey;
    setReauth({
      title: "恢复默认模板：" + templateKeyText(key),
      description: "恢复内置默认模板会生成新版本，需要输入当前账号密码再次验证。",
      action: "mail.template",
      target: key,
      confirmLabel: "验证并恢复",
      onAuthorized: async (token) => {
        setTemplateBusy("reset");
        setTemplateError(null);
        setTemplateNotice(null);
        setTemplateFieldErrors({});
        try {
          const saved = await resetMailTemplate(key, token);
          applySavedTemplate(saved);
          setTemplateNotice("已恢复内置默认模板，当前版本 " + saved.version + "。");
        } catch (e) {
          handleTemplateError(e);
        } finally {
          setTemplateBusy(null);
        }
      },
    });
  }

  function sendTemplateTest() {
    if (!canWrite) return;
    const to = templateTestTo.trim();
    if (!to) {
      setTemplateError("请输入测试收件邮箱");
      return;
    }
    const key = templateKey;
    setReauth({
      title: "发送模板测试邮件：" + templateKeyText(key),
      description: "测试发送使用当前已保存版本，需要输入当前账号密码再次验证。",
      action: "mail.template",
      target: key,
      confirmLabel: "验证并发送",
      onAuthorized: async (token) => {
        setTemplateBusy("test");
        setTemplateError(null);
        try {
          const result = await testMailTemplate(key, to, token);
          setTemplateTestDelivery(result.delivery);
          void refreshDeliveries();
        } catch (e) {
          handleTemplateError(e);
        } finally {
          setTemplateBusy(null);
        }
      },
    });
  }

  function setPolicyField<K extends keyof PolicyDraft>(key: K, value: PolicyDraft[K]) {
    setPolicyDraft((prev) => (prev ? { ...prev, [key]: value } : prev));
    setPolicyNotice(null);
    setPolicyFieldErrors((prev) => {
      const errorKey = key === "allowed_email_domains_text"
        ? "allowed_email_domains"
        : key === "default_models_text"
          ? "default_models"
          : key;
      if (!(errorKey in prev)) return prev;
      const next = { ...prev };
      delete next[errorKey];
      return next;
    });
  }

  function appendModelOption(modelId: string) {
    if (!policyDraft) return;
    const models = parseModelsInput(policyDraft.default_models_text);
    if (!models.includes(modelId)) {
      setPolicyField("default_models_text", [...models, modelId].join("\n"));
    }
  }

  function handlePolicyError(e: unknown, fallback: string) {
    if (e instanceof ApiError) {
      if (e.fields) setPolicyFieldErrors(e.fields);
      setPolicyError(e.message);
      return;
    }
    setPolicyError(e instanceof Error ? e.message : fallback);
  }

  function savePolicy() {
    if (!canWrite) return;
    if (!policyDraft) return;
    const parsedDomains = parseDomainList(policyDraft.allowed_email_domains_text);
    setDomainInputErrors(parsedDomains.errors);
    if (parsedDomains.errors.length > 0) {
      setPolicyError("邮箱域名白名单有无效项，请先修正。");
      return;
    }
    if (!policyConfirmed) {
      setPolicyError("请先勾选确认默认模型的影响范围。");
      return;
    }
    const payload = {
      self_registration_enabled: policyDraft.self_registration_enabled,
      allowed_email_domains: parsedDomains.domains,
      default_account_kind: "internal",
      default_role: "internal_member",
      default_organization_id: policyDraft.default_organization_id.trim(),
      default_org_role: policyDraft.default_org_role,
      default_team_id: policyDraft.default_team_id.trim(),
      default_team_role: policyDraft.default_team_role,
      default_project_id: policyDraft.default_project_id.trim() || null,
      default_models: parseModelsInput(policyDraft.default_models_text),
    };
    setReauth({
      title: "保存入驻策略",
      description: "保存自助注册与默认开通策略需要输入当前账号密码再次验证。",
      action: "onboarding.policy",
      target: "1",
      confirmLabel: "验证并保存",
      onAuthorized: async (token) => {
        setPolicySaving(true);
        setPolicyError(null);
        setPolicyNotice(null);
        setPolicyFieldErrors({});
        try {
          const saved = await updateOnboardingPolicy(payload, token);
          setPolicy(saved);
          setPolicyDraft(policyToDraft(saved));
          setPolicyConfirmed(false);
          setPolicyNotice(saved.self_registration_enabled ? "入驻策略已保存，自助注册已开启。" : "入驻策略已保存。");
        } catch (e) {
          handlePolicyError(e, "保存入驻策略失败");
          try {
            const current = await getOnboardingPolicy();
            setPolicy(current);
            setPolicyDraft((prev) => (prev ? { ...prev, self_registration_enabled: current.self_registration_enabled } : policyToDraft(current)));
          } catch {
            setPolicyDraft((prev) => (prev ? { ...prev, self_registration_enabled: false } : prev));
          }
        } finally {
          setPolicySaving(false);
        }
      },
    });
  }

  function retryDelivery(delivery: MailDelivery) {
    if (!canWrite) return;
    setReauth({
      title: "重试投递：" + delivery.id,
      description: "将失败的投递重新入队需要输入当前账号密码再次验证。",
      action: "mail.delivery",
      target: delivery.id,
      confirmLabel: "验证并重试",
      onAuthorized: async (token) => {
        setDeliveryBusy(delivery.id);
        setDeliveriesError(null);
        setDeliveryNotice(null);
        try {
          const result = await retryOnboardingDelivery(delivery.id, token);
          setDeliveryNotice("投递已重新入队：" + result.delivery.id + " · " + deliveryStatusText(result.delivery.status));
          await refreshDeliveries();
        } catch (e) {
          setDeliveriesError(e instanceof Error ? e.message : "重试投递失败");
        } finally {
          setDeliveryBusy(null);
        }
      },
    });
  }

  return (
    <>
      <div className="mb-5 flex flex-wrap items-start justify-between gap-4">
        <div>
          <h1 className="mb-1.5 text-[length:var(--text-page-title)] leading-tight font-semibold tracking-tight">账号入驻</h1>
          <p className="text-[length:var(--text-page-desc)] text-muted-foreground">
            配置系统邮件、邀请模板、自助注册与默认开通策略。敏感配置保存与测试发送都需要二次认证，页面不回显密码与授权码。
          </p>
        </div>
        <Button
          variant="outline"
          className="h-8.5"
          onClick={() => {
            loadMail();
            loadTemplates();
            loadPolicy();
            void refreshDeliveries();
          }}
        >
          <RefreshCw className="mr-1.5 size-3.5" /> 刷新全部
        </Button>
      </div>

      <Tabs value={tab} onValueChange={(value) => setTab(value as OnboardingTab)} className="gap-0">
        <TabsList aria-label="账号入驻设置" className="mb-4 flex-wrap">
          <TabsTrigger value="mail">邮件服务</TabsTrigger>
          <TabsTrigger value="templates">邀请模板</TabsTrigger>
          <TabsTrigger value="policy">自助注册与默认开通</TabsTrigger>
          <TabsTrigger value="deliveries">投递记录</TabsTrigger>
        </TabsList>

        <TabsContent value="mail">
          {mailLoading && !mail ? (
            <div className="glass rounded-card"><TableState kind="loading" title="读取系统邮件配置…" /></div>
          ) : mailError && !mail ? (
            <div className="glass rounded-card">
              <TableState kind="error" title="读取系统邮件配置失败" description={mailError} detail={mailError} onRetry={loadMail} />
            </div>
          ) : mail && mailDraft ? (
            <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_360px]">
              <section className="glass rounded-card p-5">
                <div className="mb-3 flex flex-wrap items-center gap-3">
                  <h2 className="text-[length:var(--text-page-desc)] font-medium">邮件服务配置</h2>
                  {mail.password_configured ? (
                    <span className="rounded-chip border border-ok/40 px-1.5 text-[length:var(--text-caption)] text-ok">授权码已配置</span>
                  ) : (
                    <span className="rounded-chip border border-border/70 px-1.5 text-[length:var(--text-caption)] text-faint">授权码未配置</span>
                  )}
                  {mail.secret_key_available ? (
                    <span className="rounded-chip border border-ok/40 px-1.5 text-[length:var(--text-caption)] text-ok">密钥可用</span>
                  ) : (
                    <span className="rounded-chip border border-warn/40 px-1.5 text-[length:var(--text-caption)] text-warn">密钥未配置</span>
                  )}
                  {mail.updated_at ? (
                    <span className="ml-auto text-[length:var(--text-caption)] text-faint">最近更新：{formatTime(mail.updated_at)}</span>
                  ) : null}
                </div>
                {!mail.secret_key_available ? (
                  <div className="mb-4 rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                    系统邮件密钥（ADMIN_MAIL_SECRET_KEY）未配置：无法启用系统邮件、保存授权码或发送邮件。
                  </div>
                ) : null}
                {mailNotice ? (
                  <div className="mb-3 rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-table)] text-ok">{mailNotice}</div>
                ) : null}
                {mailError ? (
                  <div role="alert" className="mb-3 rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{mailError}</div>
                ) : null}
                {unknownMailErrors.map(([field, message]) => (
                  <div key={field} className="mb-2 text-[length:var(--text-table)] text-destructive">{field}：{message}</div>
                ))}
                <form
                  className="space-y-3"
                  onSubmit={(event) => {
                    event.preventDefault();
                    saveMail();
                  }}
                >
                  <label className="flex items-start gap-2 text-[length:var(--text-table)] text-ink-2">
                    <input
                      id="mail-enabled"
                      type="checkbox"
                      className="mt-0.5 size-3.5 accent-[var(--color-primary)]"
                      checked={mailDraft.enabled}
                      onChange={(event) => {
                        updateMailDraft({ enabled: event.target.checked });
                        clearMailFieldError("enabled");
                      }}
                    />
                    <span>
                      <b className="block">启用系统邮件</b>
                      <span className="block text-[length:var(--text-caption)] text-faint">启用后才发送邀请、注册验证与测试邮件。</span>
                    </span>
                  </label>
                  <FieldError message={mailFieldErrors.enabled} />

                  <div className="grid gap-3 md:grid-cols-2">
                    <div>
                      <Label htmlFor="mail-host" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">SMTP 主机</Label>
                      <Input
                        id="mail-host"
                        value={mailDraft.host}
                        onChange={(event) => {
                          updateMailDraft({ host: event.target.value });
                          clearMailFieldError("host");
                        }}
                        placeholder="smtp.example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.host} />
                    </div>
                    <div>
                      <Label htmlFor="mail-port" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">端口</Label>
                      <Input
                        id="mail-port"
                        type="number"
                        min={1}
                        max={65535}
                        value={mailDraft.port}
                        onChange={(event) => {
                          updateMailDraft({ port: event.target.value });
                          clearMailFieldError("port");
                        }}
                        placeholder="587"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.port} />
                    </div>
                    <div>
                      <Label htmlFor="mail-security" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">加密方式</Label>
                      <select
                        id="mail-security"
                        value={mailDraft.security}
                        onChange={(event) => {
                          updateMailDraft({ security: event.target.value });
                          clearMailFieldError("security");
                        }}
                        className="h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
                      >
                        <option value="starttls">{mailSecurityText("starttls")}</option>
                        <option value="ssl">{mailSecurityText("ssl")}</option>
                        <option value="none">{mailSecurityText("none")}</option>
                      </select>
                      <FieldError message={mailFieldErrors.security} />
                    </div>
                    <div>
                      <Label htmlFor="mail-username" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">SMTP 账号</Label>
                      <Input
                        id="mail-username"
                        autoComplete="off"
                        value={mailDraft.username}
                        onChange={(event) => {
                          updateMailDraft({ username: event.target.value });
                          clearMailFieldError("username");
                        }}
                        placeholder="mailer@example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.username} />
                    </div>
                    <div className="md:col-span-2">
                      <Label htmlFor="mail-password" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">SMTP 授权码</Label>
                      <Input
                        id="mail-password"
                        type="password"
                        autoComplete="new-password"
                        value={mailPassword}
                        disabled={mailClearPassword}
                        onChange={(event) => {
                          setMailPassword(event.target.value);
                          clearMailFieldError("password");
                        }}
                        placeholder={mail.password_configured ? "已配置，留空保持不变" : "未配置"}
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.password} />
                      <div className="mt-1.5 flex flex-wrap items-center gap-3 text-[length:var(--text-caption)] text-faint">
                        <span>{mail.password_configured ? "授权码已配置，页面不会回显。" : "尚未配置授权码。"}</span>
                        <label className="inline-flex items-center gap-1.5">
                          <input
                            id="mail-clear-password"
                            type="checkbox"
                            className="size-3.5 accent-[var(--color-primary)]"
                            checked={mailClearPassword}
                            disabled={!mail.password_configured || mailSaving}
                            onChange={(event) => {
                              setMailClearPassword(event.target.checked);
                              if (event.target.checked) setMailPassword("");
                            }}
                          />
                          清除已保存授权码
                        </label>
                      </div>
                    </div>
                    <div>
                      <Label htmlFor="mail-from-address" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">发件地址</Label>
                      <Input
                        id="mail-from-address"
                        value={mailDraft.from_address}
                        onChange={(event) => {
                          updateMailDraft({ from_address: event.target.value });
                          clearMailFieldError("from_address");
                        }}
                        placeholder="noreply@example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.from_address} />
                    </div>
                    <div>
                      <Label htmlFor="mail-from-name" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">发件人名称</Label>
                      <Input
                        id="mail-from-name"
                        value={mailDraft.from_name}
                        onChange={(event) => {
                          updateMailDraft({ from_name: event.target.value });
                          clearMailFieldError("from_name");
                        }}
                        placeholder="AI Gateway"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.from_name} />
                    </div>
                    <div>
                      <Label htmlFor="mail-reply-to" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">回复地址</Label>
                      <Input
                        id="mail-reply-to"
                        value={mailDraft.reply_to}
                        onChange={(event) => {
                          updateMailDraft({ reply_to: event.target.value });
                          clearMailFieldError("reply_to");
                        }}
                        placeholder="support@example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.reply_to} />
                    </div>
                    <div>
                      <Label htmlFor="mail-support-email" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">支持邮箱</Label>
                      <Input
                        id="mail-support-email"
                        value={mailDraft.support_email}
                        onChange={(event) => {
                          updateMailDraft({ support_email: event.target.value });
                          clearMailFieldError("support_email");
                        }}
                        placeholder="support@example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.support_email} />
                    </div>
                    <div>
                      <Label htmlFor="mail-site-name" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">站点名称</Label>
                      <Input
                        id="mail-site-name"
                        value={mailDraft.site_name}
                        onChange={(event) => {
                          updateMailDraft({ site_name: event.target.value });
                          clearMailFieldError("site_name");
                        }}
                        placeholder="AI Gateway"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.site_name} />
                    </div>
                    <div className="md:col-span-2">
                      <Label htmlFor="mail-public-base-url" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">访问地址（public_base_url）</Label>
                      <Input
                        id="mail-public-base-url"
                        value={mailDraft.public_base_url}
                        onChange={(event) => {
                          updateMailDraft({ public_base_url: event.target.value });
                          clearMailFieldError("public_base_url");
                        }}
                        placeholder="https://admin.example.com"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <FieldError message={mailFieldErrors.public_base_url} />
                      <p className="mt-1 text-[length:var(--text-caption)] text-faint">必须是 http/https 绝对地址，不能带查询串或片段；邀请链接由服务端基于此地址生成。</p>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    {canWrite ? (
                      <Button type="submit" className="h-8.5 bg-primary" disabled={mailSaving}>
                        {mailSaving ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                        {mailSaving ? "保存中…" : "保存邮件配置"}
                      </Button>
                    ) : null}
                  </div>
                </form>
              </section>

              <div className="space-y-4">
                <section className="glass rounded-card p-5">
                  <h2 className="mb-1 text-[length:var(--text-page-desc)] font-medium">测试发送</h2>
                  <p className="mb-3 text-[length:var(--text-caption)] text-faint">测试发送通过当前已保存配置入队一封测试邮件。</p>
                  <Label htmlFor="mail-test-to" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">测试收件邮箱</Label>
                  <Input
                    id="mail-test-to"
                    type="text"
                    inputMode="email"
                    value={testTo}
                    onChange={(event) => {
                      setTestTo(event.target.value);
                      if (testError) setTestError(null);
                    }}
                    placeholder="you@example.com"
                    className="h-9 rounded-ctl text-[length:var(--text-control)]"
                  />
                  {testError ? <div role="alert" className="mt-1.5 text-[length:var(--text-table)] text-destructive">{testError}</div> : null}
                  <div className="mt-3 flex flex-wrap items-center gap-2">
                    {canWrite ? (
                      <Button type="button" className="h-8.5 bg-primary" onClick={sendMailTest} disabled={!testTo.trim()}>
                        发送测试邮件
                      </Button>
                    ) : null}
                    <Button type="button" variant="outline" className="h-8.5" onClick={() => void refreshDeliveries()}>
                      <RefreshCw className="mr-1.5 size-3.5" /> 刷新投递
                    </Button>
                  </div>
                  {testDelivery ? (
                    <div className="mt-3 rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)]">
                      测试投递：<span className="font-mono break-all">{testDelivery.id}</span>
                      <span className="mx-1.5 text-faint">·</span>
                      <TonePill tone={deliveryStatusTone(testDelivery.status)}>{deliveryStatusText(testDelivery.status)}</TonePill>
                    </div>
                  ) : null}
                </section>
                <section className="glass rounded-card p-5 text-[length:var(--text-table)] text-muted-foreground">
                  <h2 className="mb-2 text-[length:var(--text-page-desc)] font-medium text-foreground">安全说明</h2>
                  <p>密码与授权码不会出现在响应、日志或页面状态回显中；保存、恢复默认与测试发送均需输入当前密码换取一次性二次验证凭证。</p>
                </section>
              </div>
            </div>
          ) : null}
        </TabsContent>

        <TabsContent value="templates">
          {templateLoading && !templatesPayload ? (
            <div className="glass rounded-card"><TableState kind="loading" title="读取邮件模板…" /></div>
          ) : templateError && !templatesPayload ? (
            <div className="glass rounded-card">
              <TableState kind="error" title="读取邮件模板失败" description={templateError} detail={templateError} onRetry={loadTemplates} />
            </div>
          ) : templatesPayload ? (
            <div className="space-y-4">
              <section className="glass rounded-card p-4">
                <Tabs value={templateKey} onValueChange={selectTemplate}>
                  <TabsList aria-label="邀请模板" className="flex-wrap">
                    {TEMPLATE_KEYS.map((key) => (
                      <TabsTrigger key={key} value={key}>{templateKeyText(key)}</TabsTrigger>
                    ))}
                  </TabsList>
                </Tabs>
                <div className="mt-3 flex flex-wrap items-center gap-3 text-[length:var(--text-table)] text-muted-foreground">
                  <span>当前版本：<b className="text-ink-2">v{currentTemplate?.version ?? "—"}</b></span>
                  <span>最近更新：{currentTemplate?.updated_at ? formatTime(currentTemplate.updated_at) : "—"}</span>
                  {currentTemplate?.updated_by ? <span>更新人：{currentTemplate.updated_by}</span> : null}
                </div>
                <div className="mt-3">
                  <div className="text-[length:var(--text-table)] text-muted-foreground">变量白名单：</div>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {allowedVariables.map((variable) => (
                      <code key={variable} className="rounded border border-border/70 px-1.5 py-0.5 font-mono text-[length:var(--text-caption)] text-ink-2">
                        {"{{" + variable + "}}"}
                      </code>
                    ))}
                  </div>
                  <p className="mt-2 text-[length:var(--text-caption)] text-faint">
                    主题最长 {templateLimits.subject} 字符且不能含换行或邀请链接变量；HTML 与纯文本正文最长 {templateLimits.html_body} 字符且必须包含 {"{{invitation_link}}"}。最终 HTML 安全校验以服务端为准。
                  </p>
                  <p className="mt-1 text-[length:var(--text-caption)] text-faint">{TEMPLATE_PREVIEW_HINT}</p>
                </div>
              </section>

              {templateNotice ? (
                <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-table)] text-ok">{templateNotice}</div>
              ) : null}
              {templateError ? (
                <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{templateError}</div>
              ) : null}

              <section className="glass rounded-card p-5">
                <form
                  className="space-y-4"
                  onSubmit={(event) => {
                    event.preventDefault();
                    saveTemplate();
                  }}
                >
                  <div>
                    <Label htmlFor="template-subject" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">邮件主题</Label>
                    <Input
                      id="template-subject"
                      value={templateDraft?.subject ?? ""}
                      onChange={(event) => {
                        updateTemplateDraft({ subject: event.target.value });
                        setTemplateFieldErrors((prev) => {
                          if (!("subject" in prev)) return prev;
                          const next = { ...prev };
                          delete next.subject;
                          return next;
                        });
                      }}
                      placeholder="[{{site_name}}] 邀请你加入"
                      className="h-9 rounded-ctl text-[length:var(--text-control)]"
                    />
                    <FieldError message={templateFieldErrors.subject} />
                  </div>
                  <div>
                    <Label htmlFor="template-html-body" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">HTML 正文</Label>
                    <Textarea
                      id="template-html-body"
                      value={templateDraft?.html_body ?? ""}
                      onChange={(event) => {
                        updateTemplateDraft({ html_body: event.target.value });
                        setTemplateFieldErrors((prev) => {
                          if (!("html_body" in prev)) return prev;
                          const next = { ...prev };
                          delete next.html_body;
                          return next;
                        });
                      }}
                      className="min-h-[180px] rounded-ctl font-mono text-[length:var(--text-mono)]"
                      spellCheck={false}
                    />
                    <FieldError message={templateFieldErrors.html_body} />
                  </div>
                  <div>
                    <Label htmlFor="template-text-body" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">纯文本正文</Label>
                    <Textarea
                      id="template-text-body"
                      value={templateDraft?.text_body ?? ""}
                      onChange={(event) => {
                        updateTemplateDraft({ text_body: event.target.value });
                        setTemplateFieldErrors((prev) => {
                          if (!("text_body" in prev)) return prev;
                          const next = { ...prev };
                          delete next.text_body;
                          return next;
                        });
                      }}
                      className="min-h-[140px] rounded-ctl font-mono text-[length:var(--text-mono)]"
                      spellCheck={false}
                    />
                    <FieldError message={templateFieldErrors.text_body} />
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {canWrite ? (
                      <Button type="button" variant="outline" className="h-8.5" onClick={() => void runPreview()} disabled={templateBusy !== null}>
                        {templateBusy === "preview" ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                        {templateBusy === "preview" ? "预览中…" : "预览模板"}
                      </Button>
                    ) : null}
                    {canWrite ? (
                      <Button type="submit" className="h-8.5 bg-primary" disabled={templateBusy !== null}>
                        {templateBusy === "save" ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                        {templateBusy === "save" ? "保存中…" : "保存模板"}
                      </Button>
                    ) : null}
                    {canWrite ? (
                      <Button type="button" variant="outline" className="h-8.5" onClick={resetTemplate} disabled={templateBusy !== null}>
                        {templateBusy === "reset" ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                        {templateBusy === "reset" ? "恢复中…" : "恢复默认"}
                      </Button>
                    ) : null}
                  </div>

                  <div className="border-t border-border/60 pt-3">
                    <Label htmlFor="template-test-to" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">测试收件邮箱</Label>
                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        id="template-test-to"
                        type="text"
                        inputMode="email"
                        value={templateTestTo}
                        onChange={(event) => setTemplateTestTo(event.target.value)}
                        placeholder="you@example.com"
                        className="h-9 max-w-[320px] rounded-ctl text-[length:var(--text-control)]"
                      />
                      {canWrite ? (
                        <Button type="button" variant="outline" className="h-8.5" onClick={sendTemplateTest} disabled={!templateTestTo.trim() || templateBusy !== null}>
                          {templateBusy === "test" ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                          {templateBusy === "test" ? "发送中…" : "测试发送"}
                        </Button>
                      ) : null}
                    </div>
                    <p className="mt-1 text-[length:var(--text-caption)] text-faint">测试发送使用当前已保存版本，不会发送未保存的草稿。</p>
                    {templateTestDelivery ? (
                      <div className="mt-2 rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)]">
                        测试投递：<span className="font-mono break-all">{templateTestDelivery.id}</span>
                        <span className="mx-1.5 text-faint">·</span>
                        <TonePill tone={deliveryStatusTone(templateTestDelivery.status)}>{deliveryStatusText(templateTestDelivery.status)}</TonePill>
                      </div>
                    ) : null}
                  </div>
                </form>
              </section>

              {templatePreviewError ? (
                <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{templatePreviewError}</div>
              ) : null}
              {templatePreview ? (
                <section className="glass rounded-card p-4" data-testid="template-preview">
                  <h2 className="text-[length:var(--text-page-desc)] font-medium">服务端渲染预览</h2>
                  <p className="mt-0.5 text-[length:var(--text-caption)] text-faint">{TEMPLATE_PREVIEW_HINT}预览正文仅保存在当前页面内存，不写入本地存储。</p>
                  <div className="mt-3 text-[length:var(--text-table)]">
                    <span className="text-faint">主题：</span>
                    <b className="break-words text-ink-2">{templatePreview.subject}</b>
                  </div>
                  <div className="mt-3 text-[length:var(--text-table)] text-faint">HTML 预览（源码）</div>
                  <pre className="mt-1 max-h-[240px] overflow-auto rounded-ctl border border-border bg-white/70 p-2 font-mono text-[length:var(--text-mono)] whitespace-pre-wrap break-words text-ink-2">
                    {templatePreview.html}
                  </pre>
                  <div className="mt-3 text-[length:var(--text-table)] text-faint">纯文本预览</div>
                  <pre className="mt-1 max-h-[240px] overflow-auto rounded-ctl border border-border bg-white/70 p-2 font-mono text-[length:var(--text-mono)] whitespace-pre-wrap break-words text-ink-2">
                    {templatePreview.text}
                  </pre>
                </section>
              ) : null}
            </div>
          ) : null}
        </TabsContent>

        <TabsContent value="policy">
          {policyLoading && !policy ? (
            <div className="glass rounded-card"><TableState kind="loading" title="读取入驻策略…" /></div>
          ) : policyError && !policy ? (
            <div className="glass rounded-card">
              <TableState kind="error" title="读取入驻策略失败" description={policyError} detail={policyError} onRetry={loadPolicy} />
            </div>
          ) : policy && policyDraft ? (
            <div className="space-y-4">
              {policyNotice ? (
                <div className="rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-table)] text-ok">{policyNotice}</div>
              ) : null}
              {policyError ? (
                <div role="alert" className="rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{policyError}</div>
              ) : null}
              {policySaving ? (
                <div className="flex items-center gap-2 text-[length:var(--text-table)] text-muted-foreground">
                  <Loader2 animated={false} className="size-3.5 animate-spin" /> 正在保存入驻策略…
                </div>
              ) : null}
              {validationEntries.length > 0 ? (
                <section className="rounded-card border border-warn/30 bg-warn/8 px-4 py-3">
                  <div className="text-[length:var(--text-table)] font-medium text-warn">当前配置尚不能开启自助注册：</div>
                  <ul className="mt-1 list-disc space-y-1 pl-5 text-[length:var(--text-table)] text-warn">
                    {validationEntries.map(([field, message]) => (
                      <li key={field}>{POLICY_FIELD_LABELS[field] ?? field}：{message}</li>
                    ))}
                  </ul>
                </section>
              ) : null}
              {publicWarnings.length > 0 ? (
                <section className="rounded-card border border-warn/30 bg-warn/8 px-4 py-3 text-[length:var(--text-table)] text-warn">
                  <div className="font-medium">公共邮箱域名提示</div>
                  <ul className="mt-1 list-disc space-y-1 pl-5">
                    {publicWarnings.map((warning) => <li key={warning}>{warning}</li>)}
                  </ul>
                </section>
              ) : null}
              {optionsError ? (
                <div className="rounded-ctl border border-border bg-white/70 px-3 py-2 text-[length:var(--text-table)] text-muted-foreground">{optionsError}</div>
              ) : null}

              <form
                className="space-y-4"
                onSubmit={(event) => {
                  event.preventDefault();
                  savePolicy();
                }}
              >
                <section className="glass rounded-card p-5">
                  <h2 className="mb-3 text-[length:var(--text-page-desc)] font-medium">自助注册</h2>
                  <div className="space-y-4">
                    <label className="flex items-start gap-2 text-[length:var(--text-table)] text-ink-2">
                      <input
                        id="policy-self-registration-enabled"
                        type="checkbox"
                        className="mt-0.5 size-3.5 accent-[var(--color-primary)]"
                        checked={policyDraft.self_registration_enabled}
                        onChange={(event) => setPolicyField("self_registration_enabled", event.target.checked)}
                      />
                      <span>
                        <b className="block">启用自助注册</b>
                        <span className="block text-[length:var(--text-caption)] text-faint">开启后登录页显示“申请注册”入口；关闭时直接访问注册页会提示未开放。</span>
                      </span>
                    </label>
                    <FieldError message={policyFieldErrors.self_registration_enabled} />

                    <div>
                      <Label htmlFor="policy-allowed-domains" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">邮箱域名白名单</Label>
                      <Textarea
                        id="policy-allowed-domains"
                        value={policyDraft.allowed_email_domains_text}
                        onChange={(event) => {
                          setPolicyField("allowed_email_domains_text", event.target.value);
                          if (domainInputErrors.length > 0) setDomainInputErrors([]);
                        }}
                        className="min-h-[110px] rounded-ctl font-mono text-[length:var(--text-mono)]"
                        placeholder={"example.com\npartner.example.com"}
                        spellCheck={false}
                      />
                      <p className="mt-1 text-[length:var(--text-caption)] text-faint">{DOMAIN_POLICY_HINT} 每行或逗号分隔一个域名。</p>
                      <FieldError message={policyFieldErrors.allowed_email_domains} />
                      {domainInputErrors.length > 0 ? (
                        <ul className="mt-1 list-disc pl-5 text-[length:var(--text-caption)] text-destructive">
                          {domainInputErrors.map((message) => <li key={message}>{message}</li>)}
                        </ul>
                      ) : null}
                    </div>
                  </div>
                </section>

                <section className="glass rounded-card p-5">
                  <h2 className="mb-3 text-[length:var(--text-page-desc)] font-medium">默认开通策略</h2>
                  <div className="grid gap-3 md:grid-cols-2">
                    <div>
                      <Label htmlFor="policy-default-role" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认全局角色（固定）</Label>
                      <Input id="policy-default-role" readOnly value={policyDraft.default_role} className="h-9 rounded-ctl bg-muted/40 font-mono text-[length:var(--text-control)]" />
                      <p className="mt-1 text-[length:var(--text-caption)] text-faint">自助注册创建的账号固定为内部成员（internal_member）。</p>
                      <FieldError message={policyFieldErrors.default_role} />
                    </div>
                    <div>
                      <Label htmlFor="policy-default-org-role" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认组织角色</Label>
                      <select
                        id="policy-default-org-role"
                        value={policyDraft.default_org_role}
                        onChange={(event) => setPolicyField("default_org_role", event.target.value)}
                        className="h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
                      >
                        <option value="org_member">组织成员</option>
                        <option value="org_admin">组织管理员</option>
                      </select>
                      <FieldError message={policyFieldErrors.default_org_role} />
                    </div>
                    <div>
                      <Label htmlFor="policy-default-team-role" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认团队角色</Label>
                      <select
                        id="policy-default-team-role"
                        value={policyDraft.default_team_role}
                        onChange={(event) => setPolicyField("default_team_role", event.target.value)}
                        className="h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
                      >
                        <option value="user">团队成员</option>
                        <option value="admin">团队管理员</option>
                      </select>
                      <FieldError message={policyFieldErrors.default_team_role} />
                    </div>
                    <div>
                      <Label htmlFor="policy-default-org" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认组织</Label>
                      <Input
                        id="policy-default-org"
                        list="onboarding-org-list"
                        value={policyDraft.default_organization_id}
                        onChange={(event) => setPolicyField("default_organization_id", event.target.value)}
                        placeholder="组织编号"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <datalist id="onboarding-org-list">
                        {orgOptions.map((org) => (
                          <option key={org.id} value={org.id}>{org.name || org.id}</option>
                        ))}
                      </datalist>
                      <FieldError message={policyFieldErrors.default_organization_id} />
                    </div>
                    <div>
                      <Label htmlFor="policy-default-team" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认团队</Label>
                      <Input
                        id="policy-default-team"
                        list="onboarding-team-list"
                        value={policyDraft.default_team_id}
                        onChange={(event) => setPolicyField("default_team_id", event.target.value)}
                        placeholder="团队编号"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <datalist id="onboarding-team-list">
                        {teamsForOrg.map((team) => (
                          <option key={team.id} value={team.id}>{team.name || team.id}</option>
                        ))}
                      </datalist>
                      <FieldError message={policyFieldErrors.default_team_id} />
                    </div>
                    <div>
                      <Label htmlFor="policy-default-project" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认项目（可选）</Label>
                      <Input
                        id="policy-default-project"
                        list="onboarding-project-list"
                        value={policyDraft.default_project_id}
                        onChange={(event) => setPolicyField("default_project_id", event.target.value)}
                        placeholder="留空表示不设默认项目"
                        className="h-9 rounded-ctl text-[length:var(--text-control)]"
                      />
                      <datalist id="onboarding-project-list">
                        {projectsForTeam.map((project) => (
                          <option key={project.id} value={project.id}>{project.name || project.id}</option>
                        ))}
                      </datalist>
                      <FieldError message={policyFieldErrors.default_project_id} />
                    </div>
                    <div className="md:col-span-2">
                      <Label htmlFor="policy-default-models" className="mb-1.5 text-[length:var(--text-table)] text-muted-foreground">默认模型列表</Label>
                      <Textarea
                        id="policy-default-models"
                        value={policyDraft.default_models_text}
                        onChange={(event) => setPolicyField("default_models_text", event.target.value)}
                        className="min-h-[100px] rounded-ctl font-mono text-[length:var(--text-mono)]"
                        placeholder={"每行一个模型组编号"}
                        spellCheck={false}
                      />
                      <p className="mt-1 text-[length:var(--text-caption)] text-faint">每行或逗号分隔一个模型组编号；可从下方已读取的模型组点击追加。</p>
                      <FieldError message={policyFieldErrors.default_models} />
                      {modelOptions.length > 0 ? (
                        <div className="mt-2 flex max-h-[120px] flex-wrap gap-1.5 overflow-y-auto">
                          {modelOptions.map((model) => (
                            <Button
                              key={model.id}
                              type="button"
                              variant="outline"
                              size="xs"
                              className="font-mono text-[length:var(--text-caption)]"
                              onClick={() => appendModelOption(model.id)}
                              title={model.display_name ? model.id + " · " + model.display_name : model.id}
                            >
                              {model.id}
                            </Button>
                          ))}
                        </div>
                      ) : (
                        <p className="mt-1 text-[length:var(--text-caption)] text-faint">未读取到模型组选项，可直接输入编号，服务端会校验是否存在。</p>
                      )}
                    </div>
                  </div>
                </section>

                <section className="glass rounded-card p-5">
                  <h2 className="mb-2 text-[length:var(--text-page-desc)] font-medium">风险提示与确认</h2>
                  <div className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">
                    {POLICY_IMPACT_WARNING}
                  </div>
                  <label className="mt-3 flex items-start gap-2 text-[length:var(--text-table)] text-ink-2">
                    <input
                      id="policy-confirm-impact"
                      type="checkbox"
                      className="mt-0.5 size-3.5 accent-[var(--color-primary)]"
                      checked={policyConfirmed}
                      onChange={(event) => setPolicyConfirmed(event.target.checked)}
                    />
                    <span>我已了解并确认继续保存：默认模型将写入默认团队/项目并影响其现有成员。</span>
                  </label>
                  <div className="mt-4 flex items-center gap-2">
                    {canWrite ? (
                      <Button type="submit" className="h-8.5 bg-primary" disabled={policySaving}>
                        {policySaving ? <Loader2 animated={false} className="size-3.5 animate-spin" /> : null}
                        {policySaving ? "保存中…" : "保存策略"}
                      </Button>
                    ) : null}
                  </div>
                </section>
              </form>
            </div>
          ) : null}
        </TabsContent>

        <TabsContent value="deliveries">
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <Button type="button" variant="outline" className="h-8.5" onClick={() => void refreshDeliveries()}>
              <RefreshCw className="mr-1.5 size-3.5" /> 刷新投递记录
            </Button>
            <span className="text-[length:var(--text-table)] text-muted-foreground">共 {deliveries.length} 条记录</span>
          </div>
          {deliveryNotice ? (
            <div className="mb-3 rounded-ctl border border-ok/30 bg-ok/8 px-3 py-2 text-[length:var(--text-table)] text-ok">{deliveryNotice}</div>
          ) : null}
          {deliveriesError ? (
            <div role="alert" className="mb-3 rounded-ctl border border-warn/35 bg-warn/8 px-3 py-2 text-[length:var(--text-table)] text-warn">{deliveriesError}</div>
          ) : null}
          <div className="glass overflow-hidden rounded-card">
            {deliveriesLoading && deliveries.length === 0 ? (
              <TableState kind="loading" title="读取投递记录…" />
            ) : deliveriesError && deliveries.length === 0 ? (
              <TableState kind="error" title="读取投递记录失败" description={deliveriesError} detail={deliveriesError} onRetry={() => void refreshDeliveries()} />
            ) : deliveries.length === 0 ? (
              <TableState kind="empty" title="暂无邮件投递记录。" description="启用系统邮件并发送邀请、注册验证或测试邮件后，这里会出现脱敏投递记录。" />
            ) : (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow className="border-border hover:bg-transparent">
                      <TableHead className="px-4.5">创建时间</TableHead>
                      <TableHead>类型</TableHead>
                      <TableHead>收件人</TableHead>
                      <TableHead>模板 / 版本</TableHead>
                      <TableHead>关联</TableHead>
                      <TableHead>状态</TableHead>
                      <TableHead>尝试 / 最近错误</TableHead>
                      <TableHead className="text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {deliveries.map((delivery) => (
                      <TableRow key={delivery.id} className="border-border/60 hover:bg-white/60">
                        <TableCell className="px-4.5 py-3 text-[length:var(--text-table)] text-muted-foreground whitespace-nowrap">{formatTime(delivery.created_at)}</TableCell>
                        <TableCell className="text-[length:var(--text-table)] text-ink-2">{mailTypeText(delivery.mail_type)}</TableCell>
                        <TableCell className="text-[length:var(--text-table)] break-all">{delivery.recipient_email}</TableCell>
                        <TableCell className="text-[length:var(--text-table)] text-muted-foreground">
                          {delivery.template_key ? templateKeyText(delivery.template_key) + (delivery.template_version ? " v" + delivery.template_version : "") : "—"}
                        </TableCell>
                        <TableCell className="font-mono text-[length:var(--text-mono)] break-all text-muted-foreground">
                          {delivery.related_kind ? delivery.related_kind + (delivery.related_id ? " / " + delivery.related_id : "") : "—"}
                        </TableCell>
                        <TableCell>
                          <TonePill tone={deliveryStatusTone(delivery.status)}>{deliveryStatusText(delivery.status)}</TonePill>
                        </TableCell>
                        <TableCell className="text-[length:var(--text-table)] text-muted-foreground">
                          <span>第 {delivery.attempts} 次</span>
                          {delivery.last_error ? <span className="ml-1.5 font-mono text-[length:var(--text-caption)] text-destructive break-all">{delivery.last_error}</span> : null}
                        </TableCell>
                        <TableCell className="pr-4.5 text-right">
                          {delivery.status === "failed" && canWrite ? (
                            <Button
                              type="button"
                              variant="ghost"
                              className="h-7 px-2 text-[length:var(--text-section-title)] text-muted-foreground hover:text-primary"
                              onClick={() => retryDelivery(delivery)}
                              disabled={deliveryBusy === delivery.id}
                            >
                              {deliveryBusy === delivery.id ? "重试中…" : "重试投递"}
                            </Button>
                          ) : (
                            <span className="text-[length:var(--text-table)] text-faint">—</span>
                          )}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            )}
          </div>
          <p className="mt-2 text-[length:var(--text-caption)] text-faint">
            投递记录只保存类型、模板版本、收件人与状态，不保存邮件正文、密码或邀请令牌。
          </p>
        </TabsContent>
      </Tabs>

      <ReauthDialog
        key={reauth ? reauth.action + ":" + reauth.target + ":" + reauth.title : "closed"}
        request={reauth}
        onClose={() => setReauth(null)}
      />
    </>
  );
}
