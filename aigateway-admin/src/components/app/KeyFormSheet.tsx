import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";

const EMPTY_FORM = { subjectId: "", projectId: "", applicationId: "", toolId: "", note: "", allowedModels: "", expiresAt: "" };
import { fetchOrganizations, orgKindText, type Organization } from "@/lib/organizations";
import { fetchSubjects, subjectKindText, type Subject } from "@/lib/subjects";
import { keyCreateOp } from "@/lib/keys";
import { FormField } from "@/components/app/FormField";

/** 项目编号的形状，和网关一致：1 到 64 字节，只含字母、数字和 - _ . / : */
const PROJECT_ID_RE = /^[A-Za-z0-9._/:-]{1,64}$/;
/** 备注最长多少个字（按字符数算，不是字节）。 */
const MAX_NOTE_CHARS = 256;

/** 签发表单：只产出变更文档（key.create），校验与落库都在网关二进制里做。
 *  组织跟着主体带出来，不用也不能单独选；到期时间在网关没认得到期列时不收（收了也不会生效）。 */
export function KeyFormSheet({
  open,
  onOpenChange,
  onSubmit,
  expirySupported,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  /** 网关启动时有没有看到密钥库的到期列。null = 还在问网关；false = 这一项不收。 */
  expirySupported: boolean | null;
}) {
  const [subjectId, setSubjectId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [applicationId, setApplicationId] = useState("");
  const [toolId, setToolId] = useState("");
  const [note, setNote] = useState("");
  const [allowedModels, setAllowedModels] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  // 可选的主体：null = 还在读
  const [subjects, setSubjects] = useState<Subject[] | null>(null);
  const [orgs, setOrgs] = useState<Organization[]>([]);
  const [listError, setListError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{
    subject?: string;
    project?: string;
    application?: string;
    tool?: string;
    note?: string;
    allowedModels?: string;
    expires?: string;
  }>({});

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setSubjectId("");
    setProjectId("");
    setApplicationId("");
    setToolId("");
    setNote("");
    setAllowedModels("");
    setExpiresAt("");
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    setSubjects(null);
    setListError(null);
    // 签发时主体必须启用、它的组织也必须启用——两条都是网关的校验，这里先把不合格的主体从下拉里去掉
    Promise.all([fetchSubjects(), fetchOrganizations().catch(() => ({ organizations: [] as Organization[] }))])
      .then(([subjectPayload, orgPayload]) => {
        if (!alive) return;
        setOrgs(orgPayload.organizations);
        setSubjects(subjectPayload.subjects);
      })
      .catch((e: Error) => alive && setListError(e.message));
    return () => {
      alive = false;
    };
  }, [open]);

  const orgEnabled = (id: string | null) => (id ? orgs.find((org) => org.id === id)?.enabled === true : false);
  // 能签的主体：启用中，并且所属组织在库里、是启用中的
  const eligible = (subjects ?? []).filter((subject) => subject.enabled && orgEnabled(subject.org_id));
  const picked = (subjects ?? []).find((subject) => subject.id === subjectId) ?? null;
  const pickedOrg = picked ? (orgs.find((org) => org.id === picked.org_id) ?? null) : null;

  const submit = () => {
    const next: {
      subject?: string;
      project?: string;
      application?: string;
      tool?: string;
      note?: string;
      expires?: string;
    } = {};
    if (!picked) next.subject = "要选一个主体";
    const project = projectId.trim();
    if (project && !PROJECT_ID_RE.test(project)) {
      next.project = "项目编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    const application = applicationId.trim();
    if (application && !PROJECT_ID_RE.test(application)) {
      next.application = "应用编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    const tool = toolId.trim();
    if (tool && !PROJECT_ID_RE.test(tool)) {
      next.tool = "工具编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    const trimmedNote = note.trim();
    if (Array.from(trimmedNote).length > MAX_NOTE_CHARS) {
      next.note = "备注最长 " + MAX_NOTE_CHARS + " 个字，现在 " + Array.from(trimmedNote).length + " 个";
    }
    const op = picked
      ? keyCreateOp({
          subject_id: picked.id,
          project_id: project || undefined,
          application_id: application || undefined,
          tool_id: tool || undefined,
          note: trimmedNote || undefined,
          allowed_models: allowedModels.split(",").map((s) => s.trim()).filter(Boolean),
        })
      : null;
    if (op && expiresAt && expirySupported === true) {
      if (!Number.isFinite(Date.parse(expiresAt))) next.expires = "到期时间读不出来，换一个时间";
      else if (Date.parse(expiresAt) <= Date.now()) {
        next.expires = "到期时间已经过去：要选一个将来的时间，或者留空表示永不过期";
      } else op.expires_at = expiresAt;
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0 || !op) return;
    onSubmit([op]);
  };

  return (
    <FormSheet
      open={open}
      onOpenChange={onOpenChange}
      dirty={isFormDirty(open, EMPTY_FORM, { subjectId, projectId, applicationId, toolId, note, allowedModels, expiresAt })}
    >
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">签发密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            密钥挂在主体上，组织跟着主体走。提交后先预览，确认才签发；明文只在签发成功时显示一次，立刻可用，不需要重载。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="key-subject"
            label="主体"
            required
            error={fieldErrors.subject}
            help="只能选启用中的主体，而且它所属的组织也要启用中。"
          >
            {listError ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">主体列表读不了：{listError}</p>
            ) : subjects === null ? (
              <p className="py-2 text-[length:var(--text-section-title)] text-faint">正在读取主体…</p>
            ) : eligible.length === 0 ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
                没有能签发的主体：主体要启用中，它所属的组织也要启用中。先到主体管理里看一下。
              </p>
            ) : (
              <Select value={subjectId} onValueChange={setSubjectId}>
                <SelectTrigger
                  id="key-subject"
                  aria-invalid={fieldErrors.subject ? true : undefined}
                  aria-describedby={fieldErrors.subject ? "key-subject-error" : "key-subject-help"}
                  aria-required
                  className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"
                >
                  <SelectValue placeholder="选一个主体" />
                </SelectTrigger>
                <SelectContent>
                  {eligible.map((subject) => (
                    <SelectItem key={subject.id} value={subject.id} className="text-[length:var(--text-control)]">
                      {subject.name || subject.id}
                      <span className="ml-1.5 text-[length:var(--text-table)] text-faint">
                        {subject.name ? subject.id + " · " : ""}
                        {subjectKindText(subject.kind)}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
          </FormField>

          <FormField id="key-org" label="所属组织" help="组织由主体决定，不单独选。">
            <Input
              id="key-org"
              value={pickedOrg ? (pickedOrg.name || pickedOrg.id) + "（" + orgKindText(pickedOrg.kind) + "）" : ""}
              disabled
              placeholder="选了主体以后带出来"
              className="h-9 rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="key-expires"
            label="到期时间（可选）"
            error={fieldErrors.expires}
            help={
              expirySupported === false
                ? "网关启动时没有看到密钥库的到期列（virtual_keys.expires_at），签出去的到期时间不会生效，所以这一项先不收。给 virtual_keys 表补上这一列、重启网关后再来。"
                : expirySupported === null
                  ? "正在向网关确认认不认得到期列……"
                  : "留空就是永不过期。到了这一刻密钥自动认证失败，不用重载；创建后不能改，要延期只能重新签发。到期时刻按本地时区选择。"
            }
          >
            <DateTimePicker
              id="key-expires"
              value={expiresAt}
              onChange={setExpiresAt}
              disabled={expirySupported !== true}
              clearable
              placeholder="留空 = 永不过期"
            />
          </FormField>

          <FormField
            id="key-project"
            label="默认项目（可选）"
            error={fieldErrors.project}
            help="请求不带项目归属时，用量记到它名下。归属字典表齐全时，网关会校验项目存在、同租户且启用。"
          >
            <Input
              id="key-project"
              value={projectId}
              onChange={(e) => setProjectId(e.target.value)}
              placeholder="payment-gateway"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="key-application"
            label="默认应用（可选）"
            error={fieldErrors.application}
            help="请求不带应用归属时，用量记到它名下；字典表齐全时同样校验存在、同租户且启用。"
          >
            <Input
              id="key-application"
              value={applicationId}
              onChange={(e) => setApplicationId(e.target.value)}
              placeholder="payment-ui"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="key-tool"
            label="默认工具（可选）"
            error={fieldErrors.tool}
            help="请求不带工具归属时，用量记到它名下；字典表齐全时同样校验存在、同租户且启用。"
          >
            <Input
              id="key-tool"
              value={toolId}
              onChange={(e) => setToolId(e.target.value)}
              placeholder="billing-bot"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="key-allowed-models" label="可用模型（可选）" error={fieldErrors.allowedModels} help="逗号分隔的模型组名单；留空 = 不限制。只允许调用名单里的模型组（M4.7 可见性），其它模型按不存在处理。">
            <Input
              id="key-allowed-models"
              value={allowedModels}
              onChange={(e) => setAllowedModels(e.target.value)}
              placeholder="deepseek-chat,deepseek-v4-pro"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField id="key-note" label="备注（可选）" error={fieldErrors.note}>
            <Textarea
              id="key-note"
              value={note}
              onChange={(e) => setNote(e.target.value)}
              placeholder={"给谁用的、干什么用，最长 " + MAX_NOTE_CHARS + " 个字"}
              className="min-h-[64px] rounded-ctl text-[length:var(--text-control)]"
            />
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit} disabled={expirySupported === null}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
