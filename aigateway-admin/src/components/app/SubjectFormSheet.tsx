import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchOrganizations, orgKindText, type Organization } from "@/lib/organizations";
import { subjectKindLabel, type Subject } from "@/lib/subjects";
import { FormField } from "@/components/app/FormField";

/** 主体编号的形状，和网关一致。 */
const SUBJECT_ID_RE = /^[a-z0-9_-]{1,64}$/;
/** 展示名最长多少个字（按字符数算，不是字节）。 */
const MAX_NAME_CHARS = 64;

/** 主体表单：只产出变更文档（ops），校验与落库都在网关二进制里做。
 *  编号、类型、所属组织建好后不可改，编辑时只读；能改的只有展示名（启停走列表上的按钮，那条路先给人看影响面）。 */
export function SubjectFormSheet({
  open,
  onOpenChange,
  subject,
  onSubmit,
  hasNameColumn = true,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  subject: Subject | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  /** 身份库有没有展示名列。老库可以缺，缺了就不收（收了网关也存不进去）。 */
  hasNameColumn?: boolean;
}) {
  const [id, setId] = useState("");
  const [kind, setKind] = useState("person");
  const [orgId, setOrgId] = useState("");
  const [name, setName] = useState("");
  // 所属组织的下拉选项：null = 还在读。编辑时这一项只读，用不着拉列表
  const [orgs, setOrgs] = useState<Organization[] | null>(null);
  const [orgsError, setOrgsError] = useState<string | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; org?: string; name?: string }>({});

  const initialValues = useMemo(
    () => ({
      id: subject?.id ?? "",
      kind: subject?.kind ?? "person",
      orgId: subject?.org_id ?? "",
      name: subject?.name ?? "",
    }),
    [subject],
  );

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setKind(initialValues.kind);
    setOrgId(initialValues.orgId);
    setName(initialValues.name);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, kind, orgId, name });

  useEffect(() => {
    if (!open || subject) return;
    let alive = true;
    setOrgs(null);
    setOrgsError(null);
    fetchOrganizations()
      // 新建时只能挂在启用中的组织下，停用的不列出来
      .then((payload) => alive && setOrgs(payload.organizations.filter((org) => org.enabled)))
      .catch((e: Error) => alive && setOrgsError(e.message));
    return () => {
      alive = false;
    };
  }, [open, subject]);

  const editing = subject !== null;
  // 编辑时看这一行带没带 name 键（接口缺列时不带），新建时看主体页从列表里得出的结论。
  // 没有这一列：表单不收展示名，提交也不带（带了网关会拦下）
  const canName = editing ? subject.name !== undefined : hasNameColumn;
  const orgText = subject?.org_name ? subject.org_name + "（" + subject.org_id + "）" : (subject?.org_id ?? "");

  const pickOrg = (value: string) => {
    setOrgId(value);
  };

  const submit = () => {
    const next: { id?: string; org?: string; name?: string } = {};
    const subjectId = id.trim();
    if (!SUBJECT_ID_RE.test(subjectId)) next.id = "主体编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    if (!orgId) next.org = "要选一个所属组织";
    const trimmedName = name.trim();
    if (trimmedName && Array.from(trimmedName).length > MAX_NAME_CHARS) {
      next.name = "展示名最长 " + MAX_NAME_CHARS + " 个字，现在 " + Array.from(trimmedName).length + " 个";
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    const op: Record<string, unknown> = {
      op: "subject.upsert",
      id: subjectId,
      kind,
      org_id: orgId,
      enabled: subject ? subject.enabled : true,
    };
    if (canName && trimmedName) op.name = trimmedName;
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑主体" : "新建主体"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            主体是密钥的归属单位：密钥挂在主体上，主体挂在组织下。提交后先预览差异，确认才落库；改完即生效，不需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="subject-id"
            label="主体编号"
            required
            error={fieldErrors.id}
            help={editing ? "编号建好后不可改：密钥和用量事件都靠它回溯。" : "库里唯一；密钥靠它归属，建好后不可改。"}
          >
            <Input
              id="subject-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="svc-pay"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="subject-kind"
            label="类型"
            help={editing ? "类型建好后不可改：改它等于换了一个主体，要换只能新建。" : "人是真人用户，Agent 是程序或服务。建好后不可改。"}
          >
            <Select value={kind} onValueChange={setKind} disabled={editing}>
              <SelectTrigger id="subject-kind" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {Object.entries(subjectKindLabel).map(([value, label]) => (
                  <SelectItem key={value} value={value} className="text-[length:var(--text-control)]">
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          <FormField
            id="subject-org"
            label="所属组织"
            required
            error={fieldErrors.org}
            help={editing ? "所属组织建好后不可改。" : "只能选启用中的组织。"}
          >
            {editing ? (
              <Input id="subject-org" value={orgText} disabled className="h-9 rounded-ctl text-[length:var(--text-control)]" />
            ) : orgsError ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">组织列表读不了：{orgsError}</p>
            ) : orgs === null ? (
              <p className="py-2 text-[length:var(--text-section-title)] text-faint">正在读取组织…</p>
            ) : orgs.length === 0 ? (
              <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
                没有启用中的组织。先到组织管理里新建一个，或把已有的启用起来。
              </p>
            ) : (
              <Select value={orgId} onValueChange={pickOrg}>
                <SelectTrigger
                  id="subject-org"
                  aria-invalid={fieldErrors.org ? true : undefined}
                  aria-describedby={fieldErrors.org ? "subject-org-error" : "subject-org-help"}
                  aria-required
                  className="h-9 w-full rounded-ctl text-[length:var(--text-control)]"
                >
                  <SelectValue placeholder="选一个启用中的组织" />
                </SelectTrigger>
                <SelectContent>
                  {orgs.map((org) => (
                    <SelectItem key={org.id} value={org.id} className="text-[length:var(--text-control)]">
                      {org.name || org.id}
                      <span className="ml-1.5 text-[length:var(--text-table)] text-faint">
                        {org.name ? org.id + " · " : ""}
                        {orgKindText(org.kind)}
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
          </FormField>

          {canName ? (
            <FormField id="subject-name" label="展示名" error={fieldErrors.name} help="留空就是不设；编辑时清掉，保存后展示名也被清掉。">
              <Input
                id="subject-name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={"可选，给人看的，最长 " + MAX_NAME_CHARS + " 个字"}
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
          ) : (
            <p className="text-[length:var(--text-caption)] text-muted-foreground">身份库还没有展示名这一列（subjects.name），补上后才能设置。</p>
          )}
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
