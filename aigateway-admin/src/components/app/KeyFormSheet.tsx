import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { DateTimePicker } from "@/components/ui/date-time-picker";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SheetDescription, SheetFooter, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FormSheetContent } from "@/components/app/FormSheetContent";
import { FormSheet, FormSheetCancel } from "@/components/app/FormSheet";
import { FormField } from "@/components/app/FormField";
import { isFormDirty } from "@/lib/unsavedChanges";
import { fetchOrganizations, orgKindText, type Organization } from "@/lib/organizations";
import { fetchSubjects, subjectKindText, type Subject } from "@/lib/subjects";
import {
  fetchProjects,
  fetchTeams,
  fetchUsers,
  type IdentityProject,
  type IdentityTeam,
  type IdentityUser,
} from "@/lib/identity";
import { keyCreateOp } from "@/lib/keys";

const EMPTY_FORM = {
  grantType: "personal",
  subjectId: "",
  userId: "",
  teamId: "",
  organizationId: "",
  agentId: "",
  projectId: "",
  applicationId: "",
  toolId: "",
  note: "",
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

/** 项目编号的形状，和网关一致：1 到 64 字节，只含字母、数字和 - _ . / : */
const PROJECT_ID_RE = /^[A-Za-z0-9._/:-]{1,64}$/;
/** 备注最长多少个字（按字符数算，不是字节）。 */
const MAX_NOTE_CHARS = 256;

const selectClass = "h-9 w-full rounded-ctl border border-border bg-transparent px-2 text-[length:var(--text-control)]";

/** 签发表单：只产出变更文档（key.create），校验与落库都在网关二进制里做。
 *  身份库具备 keys v7 新模型表时按「个人 / 团队成员 / 团队服务账号 / Agent」选择归属；
 *  旧库退回「主体 → 组织」旧模型。到期时间在网关没认得到期列时不收（收了也不会生效）。 */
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
  const [grantType, setGrantType] = useState<GrantType>("personal");
  const [subjectId, setSubjectId] = useState("");
  const [userId, setUserId] = useState("");
  const [teamId, setTeamId] = useState("");
  const [organizationId, setOrganizationId] = useState("");
  const [agentId, setAgentId] = useState("");
  const [projectId, setProjectId] = useState("");
  const [applicationId, setApplicationId] = useState("");
  const [toolId, setToolId] = useState("");
  const [note, setNote] = useState("");
  const [allowedModels, setAllowedModels] = useState("");
  const [expiresAt, setExpiresAt] = useState("");
  // 可选的主体：null = 还在读（旧模型用）
  const [subjects, setSubjects] = useState<Subject[] | null>(null);
  const [orgs, setOrgs] = useState<Organization[]>([]);
  const [listError, setListError] = useState<string | null>(null);
  // 新模型：null = 还在探测；true = 身份库支持新归属；false = 走旧主体表单
  const [newModel, setNewModel] = useState<boolean | null>(null);
  const [users, setUsers] = useState<IdentityUser[]>([]);
  const [teams, setTeams] = useState<IdentityTeam[]>([]);
  const [projects, setProjects] = useState<IdentityProject[]>([]);
  const [fieldErrors, setFieldErrors] = useState<{
    user?: string;
    team?: string;
    organization?: string;
    agent?: string;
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
    setGrantType("personal");
    setSubjectId("");
    setUserId("");
    setTeamId("");
    setOrganizationId("");
    setAgentId("");
    setProjectId("");
    setApplicationId("");
    setToolId("");
    setNote("");
    setAllowedModels("");
    setExpiresAt("");
    setNewModel(null);
  }, [open]);

  useEffect(() => {
    if (!open) return;
    let alive = true;
    setSubjects(null);
    setListError(null);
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

  const orgEnabled = (id: string | null) => (id ? orgs.find((org) => org.id === id)?.enabled === true : false);
  const eligible = (subjects ?? []).filter((subject) => subject.enabled && orgEnabled(subject.org_id));
  const picked = (subjects ?? []).find((subject) => subject.id === subjectId) ?? null;
  const pickedOrg = picked ? (orgs.find((org) => org.id === picked.org_id) ?? null) : null;

  const selectedUser = users.find((user) => user.id === userId) ?? null;
  const eligibleTeams =
    grantType === "team_member"
      ? teams.filter((team) => (selectedUser ? selectedUser.team_ids.includes(team.id) : false))
      : teams;
  const teamProjects = projects.filter((project) => project.team_id === teamId);
  const enabledOrgs = orgs.filter((org) => org.enabled);
  const userOrgOptions = (selectedUser?.org_ids ?? []).map((orgId) => ({
    id: orgId,
    name: orgs.find((org) => org.id === orgId)?.name || orgId,
  }));

  const submit = () => {
    const next: typeof fieldErrors = {};
    const project = projectId.trim();
    const application = applicationId.trim();
    const tool = toolId.trim();
    const trimmedNote = note.trim();
    if (project && !PROJECT_ID_RE.test(project)) {
      next.project = "项目编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    if (application && !PROJECT_ID_RE.test(application)) {
      next.application = "应用编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    if (tool && !PROJECT_ID_RE.test(tool)) {
      next.tool = "工具编号只能是 1 到 64 个字节的字母、数字和 - _ . / :";
    }
    if (Array.from(trimmedNote).length > MAX_NOTE_CHARS) {
      next.note = "备注最长 " + MAX_NOTE_CHARS + " 个字，现在 " + Array.from(trimmedNote).length + " 个";
    }
    let op: Record<string, unknown> | null = null;
    if (newModel === true) {
      if (grantType === "personal") {
        if (!selectedUser) next.user = "要选一个启用中的用户";
        else if (selectedUser.org_ids.length === 0) next.organization = "该用户还没有加入任何组织，先到用户/组织成员里补上";
        else if (!organizationId || !selectedUser.org_ids.includes(organizationId)) {
          next.organization = "要选一个用户所属的组织";
        }
      } else if (grantType === "team_member") {
        if (!selectedUser) next.user = "要选一个启用中的用户";
        if (!teamId) next.team = "要选一个团队";
        else if (selectedUser && !selectedUser.team_ids.includes(teamId)) {
          next.team = "只能选该用户已加入的启用团队";
        }
      } else if (grantType === "service_account") {
        if (!teamId) next.team = "服务账号必须选一个团队";
      } else if (grantType === "agent") {
        if (!agentId.trim()) next.agent = "要填一个 Agent 编号";
        if (!organizationId) next.organization = "要选一个组织";
      }
      if ((grantType === "team_member" || grantType === "service_account") && project) {
        if (!teamProjects.some((item) => item.id === project)) next.project = "项目必须属于已选团队";
      }
      if (Object.keys(next).length === 0) {
        op = keyCreateOp({
          user_id: grantType === "personal" || grantType === "team_member" ? userId : undefined,
          team_id: grantType === "team_member" || grantType === "service_account" ? teamId : undefined,
          organization_id: grantType === "personal" || grantType === "agent" ? organizationId : undefined,
          agent_id: grantType === "agent" ? agentId.trim() : undefined,
          service_account: grantType === "service_account",
          project_id: project || undefined,
          application_id: application || undefined,
          tool_id: tool || undefined,
          note: trimmedNote || undefined,
          allowed_models: allowedModels.split(",").map((s) => s.trim()).filter(Boolean),
        });
      }
    } else if (newModel === false) {
      if (!picked) next.subject = "要选一个主体";
      if (Object.keys(next).length === 0 && picked) {
        op = keyCreateOp({
          subject_id: picked.id,
          project_id: project || undefined,
          application_id: application || undefined,
          tool_id: tool || undefined,
          note: trimmedNote || undefined,
          allowed_models: allowedModels.split(",").map((s) => s.trim()).filter(Boolean),
        });
      }
    }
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
      dirty={isFormDirty(open, EMPTY_FORM, {
        grantType,
        subjectId,
        userId,
        teamId,
        organizationId,
        agentId,
        projectId,
        applicationId,
        toolId,
        note,
        allowedModels,
        expiresAt,
      })}
    >
      <FormSheetContent side="right" size="single">
        <SheetHeader className="border-b border-border px-5 py-4">
          <SheetTitle className="text-[length:var(--text-sheet-title)]">签发密钥</SheetTitle>
          <SheetDescription className="text-[length:var(--text-table)] text-muted-foreground">
            {newModel
              ? "按身份模型选择归属：个人、团队成员、团队服务账号或 Agent；密钥受所属用户/团队/项目/组织约束。提交后先预览，确认才签发。"
              : "密钥挂在主体上，组织跟着主体走。提交后先预览，确认才签发；明文只在签发成功时显示一次，立刻可用，不需要重载。"}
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
                    setTeamId("");
                    setOrganizationId("");
                    setAgentId("");
                    setProjectId("");
                  }}
                >
                  {GRANT_TYPES.map((type) => (
                    <option key={type} value={type}>{GRANT_LABEL[type]}</option>
                  ))}
                </select>
              </FormField>

              {grantType === "personal" || grantType === "team_member" ? (
                <FormField id="key-user" label="用户" required error={fieldErrors.user} help="只能选启用中的用户。">
                  <select
                    id="key-user"
                    className={selectClass}
                    value={userId}
                    onChange={(event) => {
                      const nextUser = users.find((item) => item.id === event.target.value) ?? null;
                      setUserId(event.target.value);
                      setTeamId("");
                      setProjectId("");
                      setOrganizationId(nextUser && nextUser.org_ids.length === 1 ? nextUser.org_ids[0] : "");
                    }}
                  >
                    <option value="">选一个启用中的用户</option>
                    {users.map((user) => (
                      <option key={user.id} value={user.id}>
                        {(user.display_name || user.login_name || user.id) + " · " + user.id}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}

              {grantType === "personal" ? (
                <FormField id="key-organization" label="所属组织" required error={fieldErrors.organization} help="个人密钥归属用户所在的启用组织。">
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
                <FormField id="key-team" label="团队" required error={fieldErrors.team} help={grantType === "team_member" ? "只能选该用户已加入的启用团队。" : "服务账号必须属于一个启用中的团队。"}>
                  <select
                    id="key-team"
                    className={selectClass}
                    value={teamId}
                    onChange={(event) => {
                      setTeamId(event.target.value);
                      setProjectId("");
                    }}
                  >
                    <option value="">选一个启用中的团队</option>
                    {eligibleTeams.map((team) => (
                      <option key={team.id} value={team.id}>
                        {(team.name || team.team_alias || team.id) + " · " + team.id}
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
                  <FormField id="key-agent" label="Agent 编号" required error={fieldErrors.agent} help="必须引用一个已登记的 Agent；Agent 停用或被隔离时密钥不可用。">
                    <Input
                      id="key-agent"
                      value={agentId}
                      onChange={(event) => setAgentId(event.target.value)}
                      placeholder="agent-1"
                      className="h-9 rounded-ctl font-mono text-[length:var(--text-control)]"
                    />
                  </FormField>
                  <FormField id="key-organization" label="所属组织" required error={fieldErrors.organization}>
                    <select
                      id="key-organization"
                      className={selectClass}
                      value={organizationId}
                      onChange={(event) => setOrganizationId(event.target.value)}
                    >
                      <option value="">选一个启用中的组织</option>
                      {enabledOrgs.map((org) => (
                        <option key={org.id} value={org.id}>
                          {(org.name || org.id) + "（" + orgKindText(org.kind) + "）"}
                        </option>
                      ))}
                    </select>
                  </FormField>
                </>
              ) : null}

              {grantType === "team_member" || grantType === "service_account" ? (
                <FormField id="key-project" label="所属项目（可选）" error={fieldErrors.project} help="项目必须属于已选团队；可以留空，之后再调整。">
                  <select
                    id="key-project"
                    className={selectClass}
                    value={projectId}
                    onChange={(event) => setProjectId(event.target.value)}
                    disabled={!teamId}
                  >
                    <option value="">{teamId ? "不绑定项目" : "先选团队"}</option>
                    {teamProjects.map((project) => (
                      <option key={project.id} value={project.id}>
                        {(project.name || project.project_alias || project.id) + " · " + project.id}
                      </option>
                    ))}
                  </select>
                </FormField>
              ) : null}
            </>
          ) : newModel === null ? (
            <p className="py-2 text-[length:var(--text-section-title)] text-faint">正在读取身份模型数据…</p>
          ) : (
            <>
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
            </>
          )}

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

          {newModel !== true ? (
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
          ) : null}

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
          <Button className="h-8.5 bg-primary" onClick={submit} disabled={expirySupported === null || newModel === null}>
            预览变更
          </Button>
        </SheetFooter>
      </FormSheetContent>
    </FormSheet>
  );
}
