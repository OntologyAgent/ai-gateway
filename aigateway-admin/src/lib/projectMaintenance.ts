/** 议题 #143：项目列表/表单与签发项目密钥的共享纯函数（页面、表单与测试共用同一口径）。 */

export type ProjectFilterInput = { q?: string; team?: string };
export type ProjectFilterParams = { q?: string; team?: string };

export type ProjectEnableState = { enabled: boolean; team_id?: string | null };

export type ModelLayerLimits = {
  project?: string[] | null;
  team?: string[] | null;
  org?: string[] | null;
};

export type FinalModelIntersection = {
  unlimited: boolean;
  empty: boolean;
  models: string[] | null;
  text: string;
  layers: { key: string; project: string; team: string; org: string };
};

/** 项目目录筛选参数：去掉首尾空白，空值不传。 */
export function projectFilterParams(filter: ProjectFilterInput): ProjectFilterParams {
  const out: ProjectFilterParams = {};
  const q = filter.q?.trim();
  const team = filter.team?.trim();
  if (q) out.q = q;
  if (team) out.team = team;
  return out;
}

/** 项目模型名单统一按数组口径读取：后端已归一为数组，字符串也容错解析，不崩溃。 */
export function projectModelList(models: unknown): string[] {
  if (Array.isArray(models)) {
    return models.map((item) => String(item)).filter((item) => item.length > 0);
  }
  if (typeof models === "string") {
    const text = models.trim();
    if (!text) return [];
    try {
      const parsed = JSON.parse(text);
      if (Array.isArray(parsed)) return parsed.map((item) => String(item));
    } catch {
      // 非 JSON 文本按逗号名单兜底
    }
    return projectModelsFromText(text);
  }
  return [];
}

/** 项目列表「模型限制」与详情模型名单的展示文本，空名单显示「不限」。 */
export function projectModelsText(models: unknown): string {
  const list = projectModelList(models);
  return list.length > 0 ? list.join("、") : "不限";
}

/** 编辑表单回显：数组名单转逗号分隔文本。 */
export function projectModelsInputText(models: unknown): string {
  return projectModelList(models).join(", ");
}

/** 表单提交解析：逗号分隔文本转数组；留空得到空数组（清空模型上限）。 */
export function projectModelsFromText(text: string): string[] {
  return text
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 历史未归属团队的项目不能直接启用：补选团队后才走正常启用流程。 */
export function projectEnableBlocked(project: ProjectEnableState): boolean {
  return !project.enabled && !project.team_id;
}

/** 页面可见的补团队提示；可启用时返回空字符串。 */
export function projectEnableHint(project: ProjectEnableState): string {
  return projectEnableBlocked(project) ? "未归属团队：先编辑补选所属团队再启用" : "";
}

/** 项目详情签发项目密钥入口：需项目写权限、密钥写权限且项目有团队。 */
export function projectIssueKeyAllowed(input: {
  canProjectWrite: boolean;
  canKeyWrite: boolean;
  hasTeam: boolean;
}): boolean {
  return input.canProjectWrite && input.canKeyWrite && input.hasTeam;
}

/** 单层模型上限展示文本：空名单或含 `*` 视为不限。 */
export function modelLayerText(models: unknown): string {
  const list = projectModelList(models);
  if (list.length === 0 || list.includes("*")) return "不限";
  return list.join("、");
}

/** 密钥、项目、团队、组织四层最终可用模型交集；空/含 `*` 的层不参与交集。 */
export function finalModelIntersection(input: {
  keyModels?: unknown;
  projectModels?: unknown;
  teamModels?: unknown;
  orgModels?: unknown;
}): FinalModelIntersection {
  const layers = {
    key: modelLayerText(input.keyModels),
    project: modelLayerText(input.projectModels),
    team: modelLayerText(input.teamModels),
    org: modelLayerText(input.orgModels),
  };
  const constrained: string[][] = [];
  for (const value of [input.keyModels, input.projectModels, input.teamModels, input.orgModels]) {
    const list = projectModelList(value);
    if (list.length === 0 || list.includes("*")) continue;
    constrained.push(list);
  }
  if (constrained.length === 0) {
    return { unlimited: true, empty: false, models: null, text: "不限制", layers };
  }
  const models = constrained[0].filter((model) => constrained.every((list) => list.includes(model)));
  if (models.length === 0) {
    return {
      unlimited: false,
      empty: true,
      models: [],
      text: "各层上限没有交集，没有任何可用模型",
      layers,
    };
  }
  return { unlimited: false, empty: false, models, text: models.join("、"), layers };
}
