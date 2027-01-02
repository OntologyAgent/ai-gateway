import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchOrganizations, orgKindText, type Organization } from "@/lib/organizations";
import {
  agentKeyOptionLabel,
  agentPickerMode,
  fetchAgents,
  fetchProjects,
  fetchTeams,
  fetchUsers,
  type IdentityAgent,
  type IdentityProject,
  type IdentityTeam,
  type IdentityUser,
} from "@/lib/identity";
import { keyCreateOp, splitAllowedModels } from "@/lib/keys";
import { fetchFormSpec, formErrorMap, validateForm, type FormSpec } from "@/lib/formValidation";
import {
  keyFormGrantTypes,
  keyFormOrgOptions,
  keyFormTeamOptions,
  keyFormTeamOrgOptions,
  keyFormUserOptions,
  resolveKeyFormGrantType,
  scopedOrgOptions,
  usePermissions,
} from "@/lib/permissions";
import {
  finalModelIntersection,
  modelLayerText,
  type ModelLayerLimits,
} from "@/lib/projectMaintenance";

const MAX_NOTE_CHARS = 256;

const EMPTY_FORM = {
  grantType: "personal",
  userId: "",
  teamId: "",
  organizationId: "",
  agentId: "",
  projectId: "",
  applicationId: "",
  toolId: "",
  note: "",
  keyAlias: "",
  allowedModels: "",
  expiresAt: "",
};

type GrantType = "personal" | "team_member" | "service_account" | "agent";
const GRANT_TYPES: GrantType[] = ["personal", "team_member", "service_account", "agent"];
const GRANT_LABEL: Record<GrantType, string> = {
  personal: "个人密钥",
  team_member: "团队成员密钥",
  service_account: "团队服务账号",
  agent: "Agent 密钥",
};

const selectClass = "h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]";

/** 签发表单：只产出变更文档（key.create），校验与落库都在网关二进制里做。
 *  身份库具备 keys v7 新模型表时按「个人 / 团队成员 / 团队服务账号 / Agent」选择归属；
 *  旧库退回「主体 → 组织」旧模型。到期时间在网关没认得到期列时不收（收了也不会生效）。 */
export function KeyFormSheet({
  open,
  onOpenChange,
  onSubmit,
  expirySupported,
  initialGrantType,
  fixedTeamId,
  fixedProjectId,
  modelLimits,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onSubmit: (ops: Record<string, unknown>[], form?: { kind: string; values: Record<string, unknown> }) => void;
  /** 网关启动时有没有看到密钥库的到期列。null = 还在问网关；false = 这一项不收。 */
  expirySupported: boolean | null;
  /** 从项目详情或服务账号入口进来时预选归属类型。 */
  initialGrantType?: GrantType;
  fixedTeamId?: string;
  fixedProjectId?: string;
  /** 项目详情入口传入当前项目/团队/组织的模型上限，用于展示最终可用模型交集。 */
  modelLimits?: ModelLayerLimits | null;
}) {
  const permissions = usePermissions();
  const [requestedGrantType, setGrantType] = useState<GrantType>("personal");
  const [userId, setUserId] = useState("");
  const [teamId, setTeamId] = useState("");
  const [organizationId, setOrganizationId] = useState("");
  const [agentId, setAgentId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [applicationId, setApplicationId] = useState("");
  const [toolId, setToolId] = useState("");
  const [note, setNote] = useState("");
  const [keyAlias, setKeyAlias] = useState("");
  const [allowedModels, setAllowedModels] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  const [orgs, setOrgs] = useState<Organization[]>([]);
  // 新模型：null = 还在探测；true = 身份库支持新归属；false = 旧库未迁移
  const [newModel, setNewModel] = useState<boolean | null>(null);
  const [users, setUsers] = useState<IdentityUser[]>([]);
  const [teams, setTeams] = useState<IdentityTeam[]>([]);
  const [projects, setProjects] = useState<IdentityProject[]>([]);
  const [agents, setAgents] = useState<IdentityAgent[]>([]);
  const [agentsFailed, setAgentsFailed] = useState(false);
  const [spec, setSpec] = useState<FormSpec | null>(null);
  const [fieldErrors, setFieldErrors] = useState<{
    user?: string;
    team?: string;
    organization?: string;
    agent?: string;
    project?: string;
    application?: string;
    tool?: string;
    note?: string;
    keyAlias?: string;
    allowedModels?: string;
    expires?: string;
  }>({});

  const resolvedInitialGrantType = resolveKeyFormGrantType(permissions, initialGrantType);
  const initialForm = useMemo(
    () => ({
      ...EMPTY_FORM,
      grantType: (resolvedInitialGrantType ?? "personal") as GrantType,
      teamId: fixedTeamId ?? "",
      projectId: fixedProjectId ?? "",
    }),
    [resolvedInitialGrantType, fixedTeamId, fixedProjectId],
  );

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchFormSpec("key_create")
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

  useEffect(() => {
    if (!open) return;
    setFieldErrors({});
    setGrantType(initialForm.grantType);
    setUserId("");
    setTeamId(initialForm.teamId);
    setOrganizationId("");
    setAgentId("");
    setProjectId(initialForm.projectId);
    setApplicationId("");
    setToolId("");
    setNote("");
    setKeyAlias("");
    setAllowedModels("");
    setExpiresAt("");
    setNewModel(null);
  }, [open, initialForm]);

  useEffect(() => {
    // 只有不受组织范围限制的账号能看到 Agent 清单；其余账号保持手填并经受预览校验
    if (!open || permissions.scope !== "tenant") return;
    let alive = true;
    fetchAgents()
      .then((payload) => {
        if (!alive) return;
        setAgents(payload.agents);
        setAgentsFailed(false);
      })
      .catch(() => {
        if (!alive) return;
        setAgents([]);
        setAgentsFailed(true);
      });
    return () => {
      alive = false;
    };
  }, [open, permissions.scope]);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    fetchOrganizations()
      .then((orgPayload) => {
        if (!alive) return;
        setOrgs(orgPayload.organizations);
      })
      .catch(() => {
        if (!alive) return;
        setOrgs([]);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    Promise.all([fetchUsers({ status: "active" }), fetchTeams(), fetchProjects()])
      .then(([userPayload, teamPayload, projectPayload]) => {
        if (!alive) return;
        setUsers(userPayload.users.filter((user) => user.enabled));
        setTeams(teamPayload.teams.filter((team) => team.enabled));
        setProjects(projectPayload.projects.filter((project) => project.enabled));
        setNewModel(true);
      })
      .catch(() => {
        if (!alive) return;
        setUsers([]);
        setTeams([]);
        setProjects([]);
        setNewModel(false);
      });
    return () => {
      alive = false;
    };
  }, [open]);

  const selectedUser = users.find((user) => user.id === userId) ?? null;
  const effectiveGrantTypes = GRANT_TYPES.filter((type) => keyFormGrantTypes(permissions).includes(type));
  // 当前归属类型始终收敛到允许集合内（请求值越界或权限收窄时取第一个允许类型）
  const grantType = (resolveKeyFormGrantType(permissions, requestedGrantType) ?? requestedGrantType) as GrantType;
  const keyFormTeams = keyFormTeamOptions(permissions, teams);
  const eligibleTeams =
    grantType === "team_member"
      ? teams.filter((team) => (selectedUser ? selectedUser.team_ids.includes(team.id) : false))
          .filter((team) => keyFormTeams.some((item) => item.id === team.id))
      : keyFormTeams;
  const teamProjects = projects.filter((project) => project.team_id === teamId);
  const selectedTeam = teams.find((team) => team.id === teamId) ?? null;
  const teamOrgId = selectedTeam?.organization_id ?? "";
  const effectiveOrgId = teamOrgId || organizationId;
  const scopedOrgs = scopedOrgOptions(permissions, orgs);
  const scopedEnabledOrgs = keyFormOrgOptions(permissions, orgs);
  const teamOrgOptions = keyFormTeamOrgOptions(permissions, orgs, teamOrgId);
  const userOptions = keyFormUserOptions(permissions, grantType, users, teams, orgs);
  const userOrgOptions = (selectedUser?.org_ids ?? []).map((orgId) => ({
    id: orgId,
    name: orgs.find((org) => org.id === orgId)?.name || orgId,
  })).filter((org) => scopedOrgs.some((item) => item.id === org.id));
  const specField = (name: string) => spec?.fields.find((field) => field.name === name);
  const labelOf = (name: string, fallback: string) => specField(name)?.label ?? fallback;
  const requiredOf = (name: string, fallback: boolean) => specField(name)?.required ?? fallback;
  const helpOf = (name: string, fallback: string) => specField(name)?.help ?? fallback;

  const keyModels = splitAllowedModels(allowedModels);
  const finalModels = finalModelIntersection({
    keyModels,
    projectModels: modelLimits?.project ?? null,
    teamModels: modelLimits?.team ?? null,
    orgModels: modelLimits?.org ?? null,
  });
  const layerTexts = {
    key: modelLayerText(keyModels),
    project: modelLayerText(modelLimits?.project ?? null),
    team: modelLayerText(modelLimits?.team ?? null),
    org: modelLayerText(modelLimits?.org ?? null),
  };

  const submit = async () => {
    // 允许集合为空或当前归属类型越界时不产出 op（失败关闭）
    if (effectiveGrantTypes.length === 0 || !effectiveGrantTypes.includes(grantType)) return;
    const next: typeof fieldErrors = {};
    const project = projectId.trim();
    const application = applicationId.trim();
    const tool = toolId.trim();
    const trimmedNote = note.trim();
    const trimmedAlias = keyAlias.trim();
    const allowedModelsList = splitAllowedModels(allowedModels);
    const values: Record<string, unknown> = {
      user_id: grantType === "personal" || grantType === "team_member" ? userId : "",
      team_id: grantType === "team_member" || grantType === "service_account" ? teamId : "",
      organization_id:
        grantType === "personal" || grantType === "agent"
          ? organizationId
          : grantType === "team_member" || grantType === "service_account"
            ? effectiveOrgId
            : "",
      agent_id: grantType === "agent" ? agentId.trim() : "",
      service_account: grantType === "service_account" ? "true" : "false",
      project_id: project,
      application_id: application,
      tool_id: tool,
      note: trimmedNote,
      allowed_models: allowedModelsList,
      expires_at: expirySupported === true ? expiresAt.trim() : "",
    };
    const checked = await validateForm("key_create", values);
    if (!checked.ok) {
      const mapped = formErrorMap(checked.errors);
      next.user = mapped.user_id;
      next.team = mapped.team_id;
      next.organization = mapped.organization_id;
      next.agent = mapped.agent_id;
      next.project = mapped.project_id;
      next.application = mapped.application_id;
      next.tool = mapped.tool_id;
      next.note = mapped.note;
      next.allowedModels = mapped.allowed_models;
      next.expires = mapped.expires_at;
    }
    // 跨库 / 归属关系规则仍由这里与执行层把关（字段形状与长度已交服务端统一校验）
    if (newModel === true) {
      if (grantType === "personal") {
        if (!selectedUser) next.user = next.user ?? "要选一个启用中的用户";
        else if (selectedUser.org_ids.length === 0) next.organization = next.organization ?? "该用户还没有加入任何组织，先到用户/组织成员里补上";
        else if (!organizationId || !selectedUser.org_ids.includes(organizationId)) {
          next.organization = next.organization ?? "要选一个用户所属的组织";
        }
      } else if (grantType === "team_member") {
        if (!selectedUser) next.user = next.user ?? "要选一个启用中的用户";
        if (!teamId) next.team = next.team ?? "要选一个团队";
        else if (selectedUser && !selectedUser.team_ids.includes(teamId)) {
          next.team = next.team ?? "只能选该用户已加入的启用团队";
        }
        if (teamId && !effectiveOrgId) next.organization = next.organization ?? "独立团队要先给密钥选一个所属组织";
      } else if (grantType === "service_account") {
        if (!teamId) next.team = next.team ?? "服务账号必须选一个团队";
        if (teamId && !effectiveOrgId) next.organization = next.organization ?? "独立团队要先给密钥选一个所属组织";
      } else if (grantType === "agent") {
        if (!agentId.trim()) next.agent = next.agent ?? "要填一个 Agent 编号";
        if (!organizationId) next.organization = next.organization ?? "要选一个组织";
      }
      if ((grantType === "team_member" || grantType === "service_account") && project) {
        if (project !== fixedProjectId && !teamProjects.some((item) => item.id === project)) {
          next.project = next.project ?? "项目必须属于已选团队";
        }
      }
    }
    if (trimmedAlias.length > 128) next.keyAlias = "密钥别名最长 128 字";
    let op: Record<string, unknown> | null = null;
    if (Object.keys(next).length === 0 && newModel === true) {
      op = keyCreateOp({
        user_id: grantType === "personal" || grantType === "team_member" ? userId : undefined,
        team_id: grantType === "team_member" || grantType === "service_account" ? teamId : undefined,
        organization_id:
          grantType === "personal" || grantType === "agent"
            ? organizationId
            : grantType === "team_member" || grantType === "service_account"
              ? effectiveOrgId || undefined
              : undefined,
        agent_id: grantType === "agent" ? agentId.trim() : undefined,
        service_account: grantType === "service_account",
        project_id: project || undefined,
        application_id: application || undefined,
        tool_id: tool || undefined,
        note: trimmedNote || undefined,
        key_alias: trimmedAlias || undefined,
        allowed_models: allowedModelsList,
      });
      if (expiresAt && expirySupported === true) op.expires_at = expiresAt.trim();
    }
    setFieldErrors(next);
    if (Object.keys(next).length > 0 || !op) return;
    onSubmit([op], { kind: "key_create", values });
  };

  // 允许集合为空：不打开、不渲染提交、不产出 op
  if (effectiveGrantTypes.length === 0) return null;

  return (
    <FormSheet
      open={open}
      onOpenChange={onOpenChange}
      dirty={isFormDirty(open, initialForm, {
        grantType,
        userId,
        teamId,
        organizationId,
        agentId,
        projectId,
        applicationId,
        toolId,
        note,
        keyAlias,
        allowedModels,
        expiresAt,
      })}
    >
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">签发密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            按身份模型选择归属：个人、团队成员、团队服务账号或 Agent；密钥受所属用户/团队/项目/组织约束。提交后先预览，确认才签发。
          </SheetDescription>
        </SheetHeader>

        <div className="flex-1 space-y-3.5 overflow-y-auto px-5 py-4">
          {newModel === true ? (
            <>
              <FormField id="key-grant-type" label="归属类型" required help="服务账号没有主人，只属于团队；个人密钥默认不绑团队。">
                <select
                  id="key-grant-type"
                  className={selectClass}
                  value={grantType}
                  onChange={(event) => {
                    setGrantType(event.target.value as GrantType);
                    setUserId("");
                    setTeamId(fixedTeamId ?? "");
                    setOrganizationId("");
                    setAgentId("");
                    setProjectId(fixedProjectId ?? "");
                  }}
                >
                  {effectiveGrantTypes.map((type) => (
                    <option key={type} value={type}>{GRANT_LABEL[type]}</option>
                  ))}
                </select>
              </FormField>

              {grantType === "personal" || grantType === "team_member" ? (
                <FormField id="key-user" label={labelOf("user_id", "用户")} required={requiredOf("user_id", false)} error={fieldErrors.user} help="只能选启用中的用户。">
                  <select
                    id="key-user"
                    className={selectClass}
                    value={userId}
                    onChange={(event) => {
                      const nextUser = users.find((item) => item.id === event.target.value) ?? null;
                      setUserId(event.target.value);
                      setTeamId(fixedTeamId ?? "");
                      setProjectId(fixedProjectId ?? "");
                      setOrganizationId(nextUser && nextUser.org_ids.length === 1 ? nextUser.org_ids[0] : "");
                    }}
                  >
                    <option value="">选一个启用中的用户</option>
                    {userOptions.map((user) => (
                      <option key={user.id} value={user.id}>
                        {(user.display_name || user.login_name || user.id) + " · " + user.id}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              {grantType === "personal" ? (
                <FormField id="key-organization" label={labelOf("organization_id", "所属组织")} required={requiredOf("organization_id", false)} error={fieldErrors.organization} help="个人密钥归属用户所在的启用组织。">
                  <select
                    id="key-organization"
                    className={selectClass}
                    value={organizationId}
                    onChange={(event) => setOrganizationId(event.target.value)}
                    disabled={!selectedUser || userOrgOptions.length === 0}
                  >
                    <option value="">{selectedUser && userOrgOptions.length === 0 ? "该用户还没有加入组织" : "选用户所属组织"}</option>
                    {userOrgOptions.map((org) => (
                      <option key={org.id} value={org.id}>{org.name}</option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              {grantType === "team_member" || grantType === "service_account" ? (
                <FormField id="key-team" label={labelOf("team_id", "团队")} required={requiredOf("team_id", false)} error={fieldErrors.team} help={grantType === "team_member" ? "只能选该用户已加入的启用团队。" : "服务账号必须属于一个启用中的团队。"}>
                  <select
                    id="key-team"
                    className={selectClass}
                    value={teamId}
                    onChange={(event) => {
                      const nextTeam = teams.find((team) => team.id === event.target.value) ?? null;
                      setTeamId(event.target.value);
                      setOrganizationId(nextTeam?.organization_id ?? "");
                      setProjectId(fixedProjectId ?? "");
                    }}
                    disabled={Boolean(fixedTeamId)}
                  >
                    <option value="">选一个启用中的团队</option>
                    {fixedTeamId && !eligibleTeams.some((team) => team.id === fixedTeamId) ? (
                      <option value={fixedTeamId}>{fixedTeamId}（当前项目团队）</option>
                    ) : null}
                    {eligibleTeams.map((team) => (
                      <option key={team.id} value={team.id}>
                        {(team.name || team.team_alias || team.id) + " · " + team.id}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              {(grantType === "team_member" || grantType === "service_account") && teamId ? (
                <FormField
                  id="key-organization"
                  label="所属组织"
                  required
                  error={fieldErrors.organization}
                  help={teamOrgId ? "团队已归属组织，密钥自动继承该组织。" : "团队没有归属组织（独立团队），要选一个启用中的组织给密钥归属。"}
                >
                  <select
                    id="key-organization"
                    className={selectClass}
                    value={effectiveOrgId}
                    onChange={(event) => setOrganizationId(event.target.value)}
                    disabled={Boolean(teamOrgId)}
                  >
                    <option value="">选一个启用中的组织</option>
                    {teamOrgOptions.map((org) => (
                      <option key={org.id} value={org.id}>
                        {org.readonly
                          ? (org.name || org.id) + "（团队所属组织）"
                          : (org.name || org.id) + "（" + orgKindText(org.kind) + "）"}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              {grantType === "service_account" ? (
                <FormField id="key-sa-note" label="服务账号说明" help="服务账号是 user_id 为空的团队密钥，不继承任何人的角色与预算，删除用户或移出成员都不会停用它。">
                  <Input value="服务账号（无持有人）" disabled className="h-9 rounded-ctl" />
                </FormField>
              ) : null}

              {grantType === "agent" ? (
                <>
                  {agentPickerMode(permissions.scope, agentsFailed) === "select" ? (
                    <FormField
                      id="key-agent"
                      label={labelOf("agent_id", "Agent 编号")}
                      required={requiredOf("agent_id", false)}
                      error={fieldErrors.agent}
                      help="从已登记的 Agent 中选择；停用或已隔离的 Agent 仍可选中，预览阶段会被拒绝并说明原因。"
                    >
                      <select
                        id="key-agent"
                        className={selectClass}
                        value={agentId}
                        onChange={(event) => setAgentId(event.target.value)}
                      >
                        <option value="">选一个已登记的 Agent</option>
                        {agents.map((agent) => (
                          <option key={agent.id} value={agent.id}>
                            {agentKeyOptionLabel(agent)}
                          </option>
                        ))}
                      </select>
                    </FormField>
                  ) : (
                    <FormField id="key-agent" label={labelOf("agent_id", "Agent 编号")} required={requiredOf("agent_id", false)} error={fieldErrors.agent} help="必须引用一个已登记的 Agent；Agent 停用或被隔离时密钥不可用。">
                      <Input
                        id="key-agent"
                        value={agentId}
                        onChange={(event) => setAgentId(event.target.value)}
                        placeholder="agent-1"
                        className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                      />
                    </FormField>
                  )}
                  <FormField id="key-organization" label={labelOf("organization_id", "所属组织")} required={requiredOf("organization_id", false)} error={fieldErrors.organization}>
                    <select
                      id="key-organization"
                      className={selectClass}
                      value={organizationId}
                      onChange={(event) => setOrganizationId(event.target.value)}
                    >
                      <option value="">选一个启用中的组织</option>
                      {scopedEnabledOrgs.map((org) => (
                        <option key={org.id} value={org.id}>
                          {(org.name || org.id) + "（" + orgKindText(org.kind) + "）"}
                        </option>
                      ))}
                    </select>
                  </FormField>
                </>
              ) : null}

              {grantType === "team_member" || grantType === "service_account" ? (
                <FormField id="key-project" label={labelOf("project_id", "所属项目（可选）")} error={fieldErrors.project} help={helpOf("project_id", "默认项目仅团队成员 / 团队服务账号可选，须属于已选团队；项目按 projects 表校验，不走归属字典。归属签发后不可原地修改，要换归属需轮换重签（重新签发一把带新归属的密钥）")}>
                  <select
                    id="key-project"
                    className={selectClass}
                    value={projectId}
                    onChange={(event) => setProjectId(event.target.value)}
                    disabled={!teamId || Boolean(fixedProjectId)}
                  >
                    <option value="">{teamId ? "不绑定项目" : "先选团队"}</option>
                    {fixedProjectId && !teamProjects.some((project) => project.id === fixedProjectId) ? (
                      <option value={fixedProjectId}>{fixedProjectId}（当前项目）</option>
                    ) : null}
                    {teamProjects.map((project) => (
                      <option key={project.id} value={project.id}>
                        {(project.name || project.project_alias || project.id) + " · " + project.id}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              <FormField
                id="key-application"
                label={labelOf("application_id", "默认应用（可选）")}
                error={fieldErrors.application}
                help={helpOf("application_id", "默认应用在身份库具备归属字典时校验存在、同租户且启用（缺字典的旧库不校验）。归属签发后不可原地修改，要换归属需轮换重签（重新签发一把带新归属的密钥）")}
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
                label={labelOf("tool_id", "默认工具（可选）")}
                error={fieldErrors.tool}
                help={helpOf("tool_id", "默认工具在身份库具备归属字典时校验存在、同租户且启用（缺字典的旧库不校验）。归属签发后不可原地修改，要换归属需轮换重签（重新签发一把带新归属的密钥）")}
              >
                <Input
                  id="key-tool"
                  value={toolId}
                  onChange={(e) => setToolId(e.target.value)}
                  placeholder="billing-bot"
                  className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                />
              </FormField>
            </>
          ) : newModel === null ? (
            <p className="py-2 text-[length:var(--text-section-title)] text-faint">正在读取身份模型数据…</p>
          ) : (
            <p className="rounded-ctl border border-warn/30 bg-warn/8 px-3 py-2 text-[length:var(--text-section-title)] text-warn">
              身份库还没有迁移到新的用户 / 团队 / 项目模型：先运行 admin migrate --keys，再回来签发密钥。
            </p>
          )}

          <FormField id="key-alias" label="密钥别名（可选）" error={fieldErrors.keyAlias} help="给人看的短标签，最长 128 字；不改变归属与权限。">
            <Input id="key-alias" value={keyAlias} onChange={(e) => setKeyAlias(e.target.value)} placeholder="例如 客服机器人生产" className="h-9 rounded-ctl text-[length:var(--text-control)]" />
          </FormField>

          <FormField
            id="key-expires"
            label={labelOf("expires_at", "到期时间（可选）")}
            error={fieldErrors.expires}
            help={
              expirySupported === false
                ? "网关启动时没有看到密钥库的到期列（virtual_keys.expires_at），签出去的到期时间不会生效，所以这一项先不收。给 virtual_keys 表补上这一列、重启网关后再来。"
                : expirySupported === null
                  ? "正在向网关确认认不认得到期列……"
                  : "留空就是永不过期。到了这一刻密钥自动认证失败，不用重载；创建后可在密钥详情或对话独立修改或清空到期。到期时刻按本地时区选择。"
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

          <FormField id="key-allowed-models" label="可用模型（可选）" error={fieldErrors.allowedModels} help="逗号分隔的模型组名单；留空 = 不限制。只允许调用名单里的模型组（M4.7 可见性），其它模型按不存在处理。">
            <Input
              id="key-allowed-models"
              value={allowedModels}
              onChange={(e) => setAllowedModels(e.target.value)}
              placeholder="deepseek-chat,deepseek-v4-pro"
              className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
            />
          </FormField>
          <div className="space-y-1 rounded-ctl border border-border bg-white/60 px-3 py-2 text-[length:var(--text-table)] leading-relaxed text-muted-foreground">
            <div>
              <span className="text-faint">最终可用模型：</span>
              <span className={finalModels.empty ? "text-warn" : "text-ink-2"}>{finalModels.text}</span>
            </div>
            <div className="text-[length:var(--text-caption)] text-faint">
              密钥：{layerTexts.key} · 项目：{layerTexts.project} · 团队：{layerTexts.team} · 组织：{layerTexts.org}
            </div>
          </div>

          <FormField id="key-note" label={labelOf("note", "备注（可选）")} error={fieldErrors.note}>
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
          <Button className="h-8.5 bg-primary" onClick={() => void submit()} disabled={expirySupported === null || newModel !== true}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
