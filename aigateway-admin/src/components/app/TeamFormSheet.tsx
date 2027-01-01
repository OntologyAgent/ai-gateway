import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchOrganizations, type Organization } from "@/lib/organizations";
import type { IdentityTeam } from "@/lib/identity";
import { allowIndependentTeam, scopedOrgOptions, usePermissions } from "@/lib/permissions";

const ID_RE = /^[a-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 64;
const selectClass = "h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50";

/** 团队表单：新建/编辑团队（可独立或挂一个组织）；停用/启用走行内操作。 */
export function TeamFormSheet({
  open,
  onOpenChange,
  team,
  onSubmit,
  fixedOrganizationId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  team: IdentityTeam | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  fixedOrganizationId?: string;
}) {
  const permissions = usePermissions();
  const [id, setId] = useState("");
  const [organizationId, setOrganizationId] = useState("");
  const [name, setName] = useState("");
  const [teamAlias, setTeamAlias] = useState("");
  const [description, setDescription] = useState("");
  const [modelsText, setModelsText] = useState("");
  const [orgs, setOrgs] = useState<Organization[]>([]);
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; name?: string; description?: string }>({});

  const initialValues = useMemo(
    () => ({
      id: team?.id ?? "",
      organizationId: team
        ? (team.organization_id ?? "")
        : (fixedOrganizationId ?? (permissions.role === "org_admin" ? (permissions.adminOrgIds?.[0] ?? "") : "")),
      name: team?.name ?? "",
      teamAlias: team?.team_alias ?? "",
      description: team?.description ?? "",
      modelsText: (team?.models ?? []).join(", "),
    }),
    [team, fixedOrganizationId, permissions.role, permissions.adminOrgIds],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setOrganizationId(initialValues.organizationId);
    setName(initialValues.name);
    setTeamAlias(initialValues.teamAlias);
    setDescription(initialValues.description);
    setModelsText(initialValues.modelsText);
    fetchOrganizations().then((p) => setOrgs(p.organizations)).catch(() => setOrgs([]));
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, organizationId, name, teamAlias, description, modelsText });
  const editing = team !== null;
  const canModels = !editing || team.models !== undefined;
  const independentAllowed = allowIndependentTeam(permissions);
  const scopedOrgs = scopedOrgOptions(permissions, orgs);

  const submit = () => {
    const next: { id?: string; name?: string; description?: string } = {};
    const trimmedId = id.trim();
    if (!ID_RE.test(trimmedId)) next.id = "团队编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    const trimmedName = name.trim();
    if (Array.from(trimmedName).length > MAX_NAME_CHARS) next.name = "展示名最长 " + MAX_NAME_CHARS + " 个字";
    const trimmedDesc = description.trim();
    if (Array.from(trimmedDesc).length > 512) next.description = "简介最长 512 字";
    setFieldErrors(next);
    if (Object.keys(next).length) return;
    const op: Record<string, unknown> = {
      op: "team.upsert",
      id: trimmedId,
      organization_id: organizationId || null,
      name: trimmedName || null,
      team_alias: teamAlias.trim() || null,
      description: trimmedDesc || null,
      enabled: editing ? team.enabled : true,
    };
    if (canModels && (modelsText.trim() || (editing && team.models !== undefined))) {
      op.models = modelsText.split(",").map((item) => item.trim()).filter(Boolean);
    }
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑团队" : "新建团队"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            团队是运营与授权单元：可独立存在，也可挂在一个组织下（受组织预算/模型/限流上限约束）。提交后先预览确认。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="team-form-id" label="团队编号" required error={fieldErrors.id} help={editing ? "编号建好后不可改；密钥与项目都靠它归属。" : "全局唯一，建好后不可改。"}>
            <Input id="team-form-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="team-1" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="team-form-org" label="所属组织（可选）" help="留空为独立团队；挂组织后团队受组织上限约束。">
            <select id="team-form-org" className={selectClass} value={organizationId} onChange={(e) => setOrganizationId(e.target.value)} disabled={Boolean(fixedOrganizationId)}>
              {independentAllowed ? <option value="">独立团队（不挂组织）</option> : null}
              {scopedOrgs.map((org) => (
                <option key={org.id} value={org.id}>{(org.name || org.id) + (org.enabled ? "" : "（已停用）")}</option>
              ))}
            </select>
          </FormField>
          <FormField id="team-form-name" label="展示名（可选）" error={fieldErrors.name} help={"最长 " + MAX_NAME_CHARS + " 个字。"}>
            <Input id="team-form-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="例如 平台研发组" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="team-form-alias" label="别名（可选）" help="英文别名，最长 64 字。">
            <Input id="team-form-alias" value={teamAlias} onChange={(e) => setTeamAlias(e.target.value)} placeholder="例如 platform" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="team-form-desc" label="简介（可选）" error={fieldErrors.description} help="最长 512 字。">
            <Input id="team-form-desc" value={description} onChange={(e) => setDescription(e.target.value)} className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          {canModels ? (
            <FormField id="team-form-models" label="可用模型（可选）" help="逗号分隔的模型组名单；留空表示团队不额外限制模型，成员与密钥仍受各自模型限制。">
              <Input id="team-form-models" value={modelsText} onChange={(e) => setModelsText(e.target.value)} placeholder="例如 deepseek-flash, deepseek-v4-pro" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
            </FormField>
          ) : null}
        </div>
        <SheetFooter className="flex-row justify-end gap-2 border-t border-border px-5 py-3.5">
          <FormSheetCancel />
          <Button className="h-8.5 bg-primary" onClick={submit}>预览变更</Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
