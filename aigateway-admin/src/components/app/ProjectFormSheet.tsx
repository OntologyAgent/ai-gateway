import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchTeams, type IdentityProject, type IdentityTeam } from "@/lib/identity";
import { projectModelsFromText, projectModelsInputText } from "@/lib/projectMaintenance";

const ID_RE = /^[a-z0-9_-]{1,64}$/;
const MAX_NAME_CHARS = 64;
const selectClass = "h-9 w-full rounded-ctl border border-input bg-transparent px-2.5 text-[length:var(--text-control)] outline-none focus-visible:ring-3 focus-visible:ring-ring/50 disabled:opacity-50";

/** 项目表单：新建/编辑项目（必须属于一个团队）；停用/启用走行内操作。 */
export function ProjectFormSheet({
  open,
  onOpenChange,
  project,
  onSubmit,
  fixedTeamId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  project: IdentityProject | null;
  onSubmit: (ops: Record<string, unknown>[]) => void;
  fixedTeamId?: string;
}) {
  const [id, setId] = useState("");
  const [teamId, setTeamId] = useState("");
  const [projectAlias, setProjectAlias] = useState("");
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [modelsText, setModelsText] = useState("");
  const [teams, setTeams] = useState<IdentityTeam[]>([]);
  const [fieldErrors, setFieldErrors] = useState<{ id?: string; team?: string; name?: string; description?: string }>({});

  const initialValues = useMemo(
    () => ({
      id: project?.id ?? "",
      teamId: project ? (project.team_id ?? "") : (fixedTeamId ?? ""),
      projectAlias: project?.project_alias ?? "",
      name: project?.name ?? "",
      description: project?.description ?? "",
      modelsText: projectModelsInputText(project?.models),
    }),
    [project, fixedTeamId],
  );
  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setId(initialValues.id);
    setTeamId(initialValues.teamId);
    setProjectAlias(initialValues.projectAlias);
    setName(initialValues.name);
    setDescription(initialValues.description);
    setModelsText(initialValues.modelsText);
    fetchTeams().then((p) => setTeams(p.teams)).catch(() => setTeams([]));
  }, [open, initialValues]);

  const dirty = isFormDirty(open, initialValues, { id, teamId, projectAlias, name, description, modelsText });
  const editing = project !== null;
  const canModels = !editing || project.models !== undefined;

  const submit = () => {
    const next: { id?: string; team?: string; name?: string; description?: string } = {};
    const trimmedId = id.trim();
    if (!ID_RE.test(trimmedId)) next.id = "项目编号只能用小写字母、数字、- 和 _，最长 64 个字符";
    if (!ID_RE.test(teamId.trim())) next.team = "项目必须选择一个所属团队";
    const trimmedName = name.trim();
    if (Array.from(trimmedName).length > MAX_NAME_CHARS) next.name = "展示名最长 " + MAX_NAME_CHARS + " 个字";
    const trimmedDesc = description.trim();
    if (Array.from(trimmedDesc).length > 512) next.description = "简介最长 512 字";
    setFieldErrors(next);
    if (Object.keys(next).length) return;
    const op: Record<string, unknown> = {
      op: "project.upsert",
      id: trimmedId,
      team_id: teamId.trim(),
      project_alias: projectAlias.trim() || null,
      name: trimmedName || null,
      description: trimmedDesc || null,
      enabled: editing ? project.enabled : true,
    };
    if (canModels && (modelsText.trim() || (editing && project.models !== undefined))) {
      op.models = projectModelsFromText(modelsText);
    }
    onSubmit([op]);
  };

  return (
    <FormSheet open={open} onOpenChange={onOpenChange} dirty={dirty}>
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">{editing ? "编辑项目" : "新建项目"}</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            项目属于且只属于一个团队（组织 → 团队 → 项目 → 密钥）；密钥可挂在与它同团队的项目下。提交后先预览确认。
          </SheetDescription>
        </SheetHeader>
        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          <FormField id="project-form-id" label="项目编号" required error={fieldErrors.id} help={editing ? "编号建好后不可改；密钥与用量都靠它归属。" : "全局唯一，建好后不可改。"}>
            <Input id="project-form-id" value={id} onChange={(e) => setId(e.target.value)} disabled={editing} placeholder="proj-1" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="project-form-team" label="所属团队" required error={fieldErrors.team} help="项目必须挂在团队下；团队不存在或停用会被拒。">
            <select id="project-form-team" className={selectClass} value={teamId} onChange={(e) => setTeamId(e.target.value)} disabled={Boolean(fixedTeamId)}>
              <option value="">选一个团队</option>
              {teams.map((team) => (
                <option key={team.id} value={team.id}>{(team.name || team.team_alias || team.id) + (team.enabled ? "" : "（已停用）")}</option>
              ))}
            </select>
          </FormField>
          <FormField id="project-form-name" label="展示名（可选）" error={fieldErrors.name} help={"最长 " + MAX_NAME_CHARS + " 个字。"}>
            <Input id="project-form-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="例如 支付网关" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="project-form-alias" label="别名（可选）" help="英文别名，最长 64 字。">
            <Input id="project-form-alias" value={projectAlias} onChange={(e) => setProjectAlias(e.target.value)} placeholder="例如 payment-gateway" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          <FormField id="project-form-desc" label="简介（可选）" error={fieldErrors.description} help="最长 512 字。">
            <Input id="project-form-desc" value={description} onChange={(e) => setDescription(e.target.value)} className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>
          {canModels ? (
            <FormField id="project-form-models" label="可用模型（可选）" help="逗号分隔的模型组名单；留空表示项目不额外限制模型。">
              <Input id="project-form-models" value={modelsText} onChange={(e) => setModelsText(e.target.value)} placeholder="例如 deepseek-flash, deepseek-v4-pro" className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]" />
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
