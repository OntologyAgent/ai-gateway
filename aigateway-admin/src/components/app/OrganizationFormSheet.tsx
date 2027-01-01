import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { isFormDirty } from "@/lib/unsavedChanges";
import { orgCostCenterForOp, orgKindLabel, type Organization } from "@/lib/organizations";
import { FormField } from "@/components/app/FormField";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";

/** 组织表单：只产出变更文档（ops），校验与落库都在网关二进制里做。 */
export function OrganizationFormSheet({
  open,
  onOpenChange,
  organization,
  onSubmit,
  hasNameColumn = true,
  hasCostCenterColumn = true,
  hasContactColumn = true,
  hasModelsColumn = true,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  organization: Organization | null;
  onSubmit: (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => void;
  /** 身份库有没有展示名列。老库可以缺，缺了就不收（收了网关也存不进去）。 */
  hasNameColumn?: boolean;
  /** 身份库有没有成本中心列（M1.5）。老库可以缺，缺了就不收。 */
  hasCostCenterColumn?: boolean;
  /** 身份库有没有组织联系人两列（M1.6）。老库可以缺，缺了就不收。 */
  hasContactColumn?: boolean;
  /** 身份库有没有 models 列（组织模型上限）。老库可以缺，缺了就不收。 */
  hasModelsColumn?: boolean;
}) {
  const [id, setId] = useState("");
  const [kind, setKind] = useState("internal");
  const [name, setName] = useState("");
  const [costCenter, setCostCenter] = useState("");
  const [contactName, setContactName] = useState("");
  const [contactEmail, setContactEmail] = useState("");
  const [modelsText, setModelsText] = useState("");
  const [enabled, setEnabled] = useState("1");
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; name?: string; costCenter?: string; contactEmail?: string; models?: string }>({});
  const [spec, setSpec] = useState<FormSpec | null>(null);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchFormSpec("org_upsert")
      .then((result) => {
        if (alive) setSpec(result);
      })
      .catch(() => {
        if (alive) setSpec(null);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  const specField = (name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (name: string, fallback: string) => specField(name)?.label ?? fallback;
  const requiredOf = (name: string, fallback: boolean) => specField(name)?.required ?? fallback;

  const initialValues = useMemo(
    () => ({
      id: organization?.id ?? "",
      kind: organization?.kind ?? "internal",
      name: organization?.name ?? "",
      costCenter: organization?.cost_center ?? "",
      contactName: organization?.contact_name ?? "",
      contactEmail: organization?.contact_email ?? "",
      modelsText: (organization?.models ?? []).join(", "),
      enabled: organization ? (organization.enabled ? "1" : "0") : "1",
    }),
    [organization],
  );

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setKind(initialValues.kind);
    setName(initialValues.name);
    setCostCenter(initialValues.costCenter);
    setContactName(initialValues.contactName);
    setContactEmail(initialValues.contactEmail);
    setModelsText(initialValues.modelsText);
    setEnabled(initialValues.enabled);
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, kind, name, costCenter, contactName, contactEmail, modelsText, enabled });

  const editing = organization !== null;
  // 编辑时看这一行带没带 name / cost_center 键（接口缺列时不带），新建时看列表页从行里得出的结论。
  // 没有这一列：表单不收对应字段，提交也不带（带了网关会拦下）
  const canName = editing ? organization.name !== undefined : hasNameColumn;
  const canCostCenter = editing ? organization.cost_center !== undefined : hasCostCenterColumn;
  const canContact = editing ? organization.contact_name !== undefined || organization.contact_email !== undefined : hasContactColumn;
  const canModels = editing ? organization.models !== undefined : hasModelsColumn;

  const submit = async () => {
    const orgId = id.trim();
    const trimmedName = name.trim();
    const trimmedCostCenter = costCenter.trim();
    const trimmedModels = modelsText.trim();
    const values: Record<string, unknown> = {
      id: orgId,
      kind,
      enabled: enabled === "1" ? "true" : "false",
      name: trimmedName,
      cost_center: trimmedCostCenter,
      models: canModels ? trimmedModels : "",
    };
    const checked = await validateForm("org_upsert", values);
    const next: { id?: string; name?: string; costCenter?: string; contactEmail?: string; models?: string } = {};
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      next.id = mapped.id;
      next.name = mapped.name;
      next.costCenter = mapped.cost_center;
      next.models = mapped.models;
    }
    const trimmedContactName = contactName.trim();
    const trimmedContactEmail = contactEmail.trim();
    if (trimmedContactEmail && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(trimmedContactEmail)) {
      next.contactEmail = "联系人邮箱格式不合法";
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0) return;
    const op: Record<string, unknown> = { op: "org.upsert", id: orgId, kind, enabled: enabled === "1" };
    if (canName && trimmedName) op.name = trimmedName;
    if (canCostCenter) {
      // 空串省略＝清空；仅空白原样带入，由网关预览拒绝，不当作清空
      const center = orgCostCenterForOp(costCenter);
      if (center !== undefined) op.cost_center = center;
    }
    if (canContact && trimmedContactName) op.contact_name = trimmedContactName;
    if (canContact && trimmedContactEmail) op.contact_email = trimmedContactEmail;
    if (canModels && (modelsText.trim() || (editing && organization.models !== undefined))) {
      op.models = modelsText.split(",").map((item) => item.trim()).filter(Boolean);
    }
    onSubmit([op], { kind: "org_upsert", values });
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑组织" : "新建组织"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            组织是归属的根：主体挂在组织下，密钥经主体归到组织。提交后先预览差异，确认才落库；改完即生效，不需要重载网关。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField
            id="org-id"
            label={labelOf("id", "组织编号")}
            required={requiredOf("id", true)}
            error={fieldErrors.id}
            help={editing ? "编号建好后不可改：主体和用量事件都靠它回溯。" : "库里唯一；用量事件按它归属，建好后不可改。"}
          >
            <Input
              id="org-id"
              value={id}
              onChange={(e) => setId(e.target.value)}
              disabled={editing}
              placeholder="acme"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>

          <FormField
            id="org-kind"
            label="类型"
            help={editing ? "类型建好后不可改：改它等于换主体的性质，要换只能新建一个组织。" : "内部是自家团队，外部是客户或合作方。建好后不可改。"}
          >
            <Select value={kind} onValueChange={setKind} disabled={editing}>
              <SelectTrigger id="org-kind" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {Object.entries(orgKindLabel).map(([value, label]) => (
                  <SelectItem key={value} value={value} className="text-[length:var(--text-control)]">
                    {label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>

          {canName ? (
            <FormField id="org-name" label={labelOf("name", "展示名")} error={fieldErrors.name} help="留空就是不设；编辑时清掉，保存后展示名也被清掉。">
              <Input
                id="org-name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="可选，给人看的，最长 64 个字"
                className="h-9 rounded-ctl text-[length:var(--text-control)]"
              />
            </FormField>
          ) : (
            <p className="text-[length:var(--text-caption)] text-muted-foreground">身份库还没有展示名这一列（organizations.name），补上后才能设置。</p>
          )}

          {canCostCenter ? (
            <FormField id="org-cost-center" label={labelOf("cost_center", "成本中心（可选）")} error={fieldErrors.costCenter} help="财务打标；留空保存即清空。">
              <Input
                id="org-cost-center"
                value={costCenter}
                onChange={(e) => setCostCenter(e.target.value)}
                placeholder="财务成本中心编码，如 CC-1001，最长 64 个字"
                className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
              />
            </FormField>
          ) : (
            <p className="text-[length:var(--text-caption)] text-muted-foreground">身份库还没有成本中心这一列（organizations.cost_center），请运行 admin migrate --keys &lt;路径&gt; 完成升级/迁移后才能设置。</p>
          )}

          {canContact ? (
            <>
              <FormField id="org-contact-name" label="联系人（可选）" help="组织对接人姓名，用于配额告警。">
                <Input id="org-contact-name" value={contactName} onChange={(e) => setContactName(e.target.value)} placeholder="例如 张三" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
              </FormField>
              <FormField id="org-contact-email" label="联系人邮箱（可选）" error={fieldErrors.contactEmail} help="配额告警会发到这个邮箱；留空保存即清空。">
                <Input id="org-contact-email" value={contactEmail} onChange={(e) => setContactEmail(e.target.value)} placeholder="owner@example.com" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
              </FormField>
            </>
          ) : null}

          {canModels ? (
            <FormField id="org-models" label="可用模型上限（可选）" error={fieldErrors.models} help="逗号分隔的模型组名单；留空表示组织不额外限制模型，团队、项目与密钥仍受各自模型限制。">
              <Input id="org-models" value={modelsText} onChange={(e) => setModelsText(e.target.value)} placeholder="例如 deepseek-flash, deepseek-v4-pro" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
            </FormField>
          ) : null}

          <FormField id="org-status" label="状态" help="停用后它名下的密钥立即认证失败，不需要重载网关。">
            <Select value={enabled} onValueChange={setEnabled}>
              <SelectTrigger id="org-status" className="h-9 w-full rounded-ctl text-[length:var(--text-control)]">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="1" className="text-[length:var(--text-control)]">启用</SelectItem>
                <SelectItem value="0" className="text-[length:var(--text-control)]">停用</SelectItem>
              </SelectContent>
            </Select>
          </FormField>
        </div>

        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={() => void submit()}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
