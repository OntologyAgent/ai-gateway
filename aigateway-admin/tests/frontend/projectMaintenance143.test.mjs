import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #143：维护项目与项目密钥约束（前端纯函数与源码接线断言）。
// 测试方案：docs/test/143-维护项目与项目密钥约束.md；设计：docs/design/143-维护项目与项目密钥约束.md。
// 动态导入新纯函数模块：实现未完成时按条失败，不拖垮其余前端测试。
let projectMaintenanceModule = {};
try {
  projectMaintenanceModule = await import("../../src/lib/projectMaintenance.ts");
} catch {
  projectMaintenanceModule = {};
}

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function exported(name) {
  const value = projectMaintenanceModule[name];
  assert.equal(typeof value, "function", `src/lib/projectMaintenance.ts 尚未导出纯函数 ${name}`);
  return value;
}

function assertCanWriteGated(source, marker, label, gateExpr = "canWrite", windowSize = 1200) {
  const index = source.indexOf(marker);
  assert.ok(index >= 0, `未找到 ${label}`);
  const before = source.slice(Math.max(0, index - windowSize), index);
  assert.match(before, new RegExp(`${gateExpr}\\s*(?:\\?|&&)`), `${label} 必须在 ${gateExpr} 条件内渲染`);
}

test("AC-1 项目目录筛选参数、模型限制列与所属组织列", () => {
  const projectFilterParams = exported("projectFilterParams");
  const projectModelsText = exported("projectModelsText");
  const projectModelList = exported("projectModelList");

  assert.deepEqual(projectFilterParams({ q: "  proj ", team: " tm-a " }), { q: "proj", team: "tm-a" });
  assert.deepEqual(projectFilterParams({ q: "   ", team: "" }), {});
  assert.deepEqual(projectFilterParams({}), {});

  assert.deepEqual(projectModelList(["m-alpha", "m-beta"]), ["m-alpha", "m-beta"]);
  assert.deepEqual(projectModelList(null), []);
  assert.deepEqual(projectModelList(undefined), []);
  assert.ok(Array.isArray(projectModelList("[\"m-alpha\"]")), "非数组输入不崩溃，统一按数组口径读取");
  assert.equal(projectModelsText(["m-alpha", "m-beta"]), "m-alpha、m-beta");
  assert.equal(projectModelsText([]), "不限");
  assert.equal(projectModelsText(null), "不限");

  const projects = readSource("pages/Projects.tsx");
  assert.match(projects, />\s*所属组织\s*<\/TableHead>/, "项目列表列标题应为「所属组织」");
  assert.doesNotMatch(projects, />\s*类型\s*<\/TableHead>/, "项目列表不再使用「类型」列标题");
  assert.match(projects, />\s*模型限制\s*<\/TableHead>/, "项目列表需有「模型限制」列");
  assert.match(projects, /projectModelsText\s*\(\s*project\.models\s*\)/, "模型限制列按数组口径展示，空显示不限");
  assert.match(projects, /project\.organization_id/, "目录展示所属组织");
  assert.match(projects, /fetchProjects\s*\(/, "目录筛选走既有 fetchProjects");

  const detail = readSource("pages/ProjectDetail.tsx");
  assert.match(detail, /projectModelsText\s*\(\s*project\.models\s*\)/, "详情模型名单统一按数组展示");
  assert.doesNotMatch(detail, /project\.models\s*\.split\s*\(/, "详情不得按字符串拆分 models");
  assert.match(detail, /模型限制/, "详情沿用模型限制标题口径");
});

test("AC-1 详情趋势与花费同卡展示、配额未配置空态与时间线区块保留", () => {
  const trend = readSource("components/app/EntityUsageTrend.tsx");
  assert.match(trend, /fetchUsageSpend\s*\(/, "趋势卡需用现有用量花费汇总接口");
  assert.match(trend, /windowDays\s*:\s*7/, "近 7 天花费窗口");
  assert.match(trend, /\[kind\]\s*:\s*id/, "按实体维度过滤花费");
  assert.match(trend, /filters/, "花费过滤条件按实体传入");
  assert.match(trend, /spent_micros/, "花费取 totals.spent_micros");
  assert.match(trend, /formatMicrosAmount\s*\(/, "金额按既有 formatMicrosAmount 展示");
  assert.ok(trend.includes("花费"), "同卡展示花费文案");

  const usageLib = readSource("lib/usage.ts");
  const spendStart = usageLib.indexOf("export async function fetchUsageSpend");
  assert.ok(spendStart >= 0, "lib/usage.ts 缺少 fetchUsageSpend");
  const spendBlock = usageLib.slice(spendStart, spendStart + 900);
  assert.match(spendBlock, /filters\?:/, "fetchUsageSpend 支持实体过滤参数");
  assert.match(spendBlock, /params\.filters/, "花费过滤条件写入查询串");

  // #480 三态文案（C-3/C-8）：可读且无策略「未配置预算」；配额/用量不可算分别显示原因，不误报未配置。
  const quota = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(quota, /未配置预算/, "配额卡保留未配置空态说明（「未配置预算」）");
  assert.match(quota, /配额暂时无法计算/, "配额卡配额不可算显示「配额暂时无法计算：原因」");
  assert.match(quota, /用量暂时无法计算/, "配额卡用量不可算显示「用量暂时无法计算：原因」");
  assert.doesNotMatch(quota, /未配置该实体的配额或预算/, "读不到策略不得显示为未配置");

  const detail = readSource("pages/ProjectDetail.tsx");
  for (const marker of ["<EntityUsageTrend", "<EntityQuotaCard", "<IdentityTimeline", "项目密钥", "活动时间线"]) {
    assert.ok(detail.includes(marker), `项目详情缺少区块：${marker}`);
  }
  assert.match(detail, /EntityUsageTrend\s+kind="project"\s+id=\{project\.id\}/, "所有实体详情共用同一趋势花费展示");
});

test("AC-1 历史无团队项目可见提示与补团队后启用", () => {
  const projectEnableBlocked = exported("projectEnableBlocked");
  const projectEnableHint = exported("projectEnableHint");

  const disabledNoTeam = { enabled: false, team_id: null };
  const disabledWithTeam = { enabled: false, team_id: "tm-a" };
  const enabledNoTeam = { enabled: true, team_id: null };
  const enabledWithTeam = { enabled: true, team_id: "tm-a" };
  assert.equal(projectEnableBlocked(disabledNoTeam), true);
  assert.equal(projectEnableHint(disabledNoTeam), "未归属团队：先编辑补选所属团队再启用");
  assert.equal(projectEnableBlocked(disabledWithTeam), false, "补团队后可正常启用");
  assert.equal(projectEnableHint(disabledWithTeam), "");
  assert.equal(projectEnableBlocked(enabledNoTeam), false);
  assert.equal(projectEnableHint(enabledNoTeam), "");
  assert.equal(projectEnableBlocked(enabledWithTeam), false);

  for (const file of ["pages/Projects.tsx", "pages/ProjectDetail.tsx"]) {
    const source = readSource(file);
    assert.match(source, /projectEnableHint\s*\(\s*project\s*\)/, `${file} 需渲染可见的补团队提示`);
    assert.match(source, /projectEnableBlocked\s*\(\s*project\s*\)/, `${file} 启用按钮禁用态沿用同一判定`);
  }
});

test("AC-2 项目表单团队必填、模型保留清空与预览拒绝提示", () => {
  const projectModelsInputText = exported("projectModelsInputText");
  const projectModelsFromText = exported("projectModelsFromText");

  assert.equal(projectModelsInputText(["m-alpha", "m-beta"]), "m-alpha, m-beta");
  assert.equal(projectModelsInputText(null), "");
  assert.deepEqual(projectModelsFromText(" m-alpha, , m-beta "), ["m-alpha", "m-beta"]);
  assert.deepEqual(projectModelsFromText(""), [], "清空模型名单传空数组");
  assert.deepEqual(projectModelsFromText("   "), []);

  const form = readSource("components/app/ProjectFormSheet.tsx");
  assert.match(form, /projectModelsInputText\s*\(\s*project\?\.models\s*\)/, "编辑回显按数组口径转文本");
  assert.ok(form.includes("项目必须选择一个所属团队"), "团队必填校验保留");
  assert.match(form, /(?:models\s*:|op\.models\s*=)\s*projectModelsFromText\s*\(\s*modelsText\s*\)/, "模型保留/清空统一解析为空数组或名单");
  assert.match(form, /canModels\s*&&/, "不支持 models 的旧库不写模型字段");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /setPlanError\s*\(\s*e\.message\s*\)/, "预览被拒时保留服务端原因");
  assert.match(dialog, /previewError=\{planError\}/, "预览错误传给共享确认卡");
  assert.match(dialog, /report\.errors\.map/, "计划报告错误（含删除引用保护列密钥编号）原样展示");
  const confirmDialog = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(confirmDialog, /previewError\s*\?/, "共享确认卡渲染预览错误");
});

test("AC-2 停用项目展示与启用写入口按 project.write 门控", () => {
  // #482 权限收紧后：列表顶部新建按 canCreateProject，行内与批量按 canManageProject(permissions, org, team) 逐行判定；
  // 不再整页只按 project.write（与 orgAdminScope482.test.mjs 断言一致）。
  const projects = readSource("pages/Projects.tsx");
  assert.doesNotMatch(projects, /const canWrite = can\("project\.write"\)/, "Projects 不再只按 project.write 决定写入口");
  assertCanWriteGated(projects, "新建项目", "新建项目按钮", "canCreateProject\\(permissions\\)", 400);
  const rowGate = "canManageProject\\(permissions,\\s*project\\.organization_id,\\s*project\\.team_id\\)";
  assertCanWriteGated(projects, "编辑", "编辑按钮", rowGate, 500);
  assertCanWriteGated(projects, 'project.enabled ? "停用" : "启用"', "停用/启用按钮", rowGate, 1600);
  assert.match(
    projects,
    /const canManageRow = \(project: IdentityProject\) =>\s*canManageProject\(permissions, project\.organization_id, project\.team_id\)/,
    "批量操作按行 canManageRow 判定"
  );
  assert.match(projects, /\.filter\(\(row\) => row\.enabled && canManageRow\(row\)\)/, "批量停用逐行判定可管理");
  assert.match(projects, /\.filter\(\(row\) => !row\.enabled && row\.team_id && canManageRow\(row\)\)/, "批量启用逐行判定可管理");
  assert.match(projects, /selectableRows = rows\.filter\(\(project\) => canManageRow\(project\)\)/, "仅可管理行可勾选");
  assert.match(projects, /selectableRows\.length > 0 \? \(\s*<input[\s\S]{0,160}aria-label="全选项目"/, "表头全选仅对可管理行渲染");
  assertCanWriteGated(projects, 'aria-label={"选择项目 " + project.id}', "行选择复选框", rowGate, 400);

  const detail = readSource("pages/ProjectDetail.tsx");
  assert.match(detail, /const canWrite = can\("project\.write"\)/);
  assert.match(detail, /const canKeyWrite = can\("key\.write"\)/);
  assertCanWriteGated(detail, "编辑项目", "编辑项目按钮");
  assertCanWriteGated(detail, "project.delete", "删除按钮");
  assertCanWriteGated(detail, "签发项目密钥", "签发项目密钥按钮");
  assert.match(detail, /canKeyWrite\s*&&\s*project\.team_id|projectIssueKeyAllowed\s*\(/, "签发入口需 key.write 且项目有团队");

  for (const file of ["pages/TeamDetail.tsx", "pages/OrganizationDetail.tsx"]) {
    const source = readSource(file);
    assert.doesNotMatch(source, /data\.projects\.filter\([^)]*enabled/, `${file} 不得在前端丢弃停用项目`);
    assert.match(source, /data\.projects\.map/, `${file} 内嵌项目按返回列表展示`);
  }
});

test("AC-2 受限角色密钥计数与团队/组织内嵌裁剪按返回数组展示", () => {
  const projects = readSource("pages/Projects.tsx");
  assert.match(projects, /project\.key_count/, "目录密钥数直接使用接口返回的可见计数");

  const detail = readSource("pages/ProjectDetail.tsx");
  assert.match(detail, /data\.keys\.length/, "详情密钥数按可见密钥数组计");
  assert.match(detail, /data\.keys\.map/, "详情只渲染接口返回的可见密钥");

  const team = readSource("pages/TeamDetail.tsx");
  assert.match(team, /data\.projects\.length/, "团队详情项目数按裁剪后数组计");
  assert.match(team, /data\.keys\.length/, "团队详情密钥数按裁剪后数组计");
  assert.doesNotMatch(team, /team\.project_count|team\.key_count/, "团队详情不得展示未裁剪的聚合计数");

  const org = readSource("pages/OrganizationDetail.tsx");
  assert.match(org, /data\.projects\.length/, "组织详情项目数按返回数组计");
  assert.match(org, /data\.keys\.length/, "组织详情密钥数按返回数组计");
  assert.match(org, /data\.keys\.map/, "组织详情只渲染接口返回的可见密钥");
});

test("AC-3 签发项目密钥最终可用模型四层交集与空交集提示", () => {
  const modelLayerText = exported("modelLayerText");
  const finalModelIntersection = exported("finalModelIntersection");

  assert.equal(modelLayerText(["m-alpha", "m-beta"]), "m-alpha、m-beta");
  assert.equal(modelLayerText([]), "不限");
  assert.equal(modelLayerText(null), "不限");
  assert.equal(modelLayerText(["*"]), "不限");
  assert.equal(modelLayerText(["m-alpha", "*"]), "不限");

  const narrow = finalModelIntersection({
    keyModels: ["m-alpha", "m-beta", "m-gamma"],
    projectModels: ["m-alpha", "m-beta"],
    teamModels: ["m-alpha"],
    orgModels: ["m-alpha", "m-beta"],
  });
  assert.equal(narrow.unlimited, false);
  assert.equal(narrow.empty, false);
  assert.deepEqual(narrow.models, ["m-alpha"]);
  assert.equal(narrow.text, "m-alpha");
  assert.deepEqual(narrow.layers, {
    key: "m-alpha、m-beta、m-gamma",
    project: "m-alpha、m-beta",
    team: "m-alpha",
    org: "m-alpha、m-beta",
  });

  const starIgnored = finalModelIntersection({
    keyModels: ["*"],
    projectModels: ["m-alpha", "*"],
    teamModels: ["m-beta"],
    orgModels: [],
  });
  assert.deepEqual(starIgnored.models, ["m-beta"], "含 * 的层视为不限，不参与交集");
  assert.equal(starIgnored.layers.key, "不限");
  assert.equal(starIgnored.layers.project, "不限");

  const unrestricted = finalModelIntersection({
    keyModels: [],
    projectModels: null,
    teamModels: ["*"],
    orgModels: undefined,
  });
  assert.equal(unrestricted.unlimited, true);
  assert.equal(unrestricted.models, null);
  assert.equal(unrestricted.text, "不限制");

  const empty = finalModelIntersection({
    keyModels: ["m-alpha"],
    projectModels: ["m-beta"],
    teamModels: null,
    orgModels: [],
  });
  assert.equal(empty.empty, true);
  assert.deepEqual(empty.models, []);
  assert.equal(empty.text, "各层上限没有交集，没有任何可用模型");

  const form = readSource("components/app/KeyFormSheet.tsx");
  assert.match(form, /finalModelIntersection\s*\(/, "签发表单实时计算四层最终可用模型");
  assert.match(form, /modelLayerText\s*\(/, "签发表单展示各层上限");
  assert.match(form, /modelLimits/, "签发表单接收项目详情传入的项目/团队/组织上限");
  assert.ok(form.includes("最终可用模型"), "表单展示最终可用模型");
  for (const label of ["密钥", "项目", "团队", "组织"]) {
    assert.ok(form.includes(label), `表单展示各层上限标签：${label}`);
  }
});

test("AC-3 项目详情签发预选固定归属、上限来源与确认卡服务端投影", () => {
  const projectIssueKeyAllowed = exported("projectIssueKeyAllowed");
  assert.equal(projectIssueKeyAllowed({ canProjectWrite: true, canKeyWrite: true, hasTeam: true }), true);
  assert.equal(projectIssueKeyAllowed({ canProjectWrite: false, canKeyWrite: true, hasTeam: true }), false);
  assert.equal(projectIssueKeyAllowed({ canProjectWrite: true, canKeyWrite: false, hasTeam: true }), false);
  assert.equal(projectIssueKeyAllowed({ canProjectWrite: true, canKeyWrite: true, hasTeam: false }), false);

  const detail = readSource("pages/ProjectDetail.tsx");
  assert.match(detail, /initialGrantType="service_account"/, "默认预选服务账号");
  assert.match(detail, /fixedTeamId=\{project\.team_id/, "团队固定为项目团队");
  assert.match(detail, /fixedProjectId=\{project\.id\}/, "项目固定为当前项目");
  const keyFormBlock = detail.slice(detail.indexOf("<KeyFormSheet"), detail.indexOf("<KeyFormSheet") + 1200);
  assert.match(keyFormBlock, /modelLimits=\{\{/, "项目详情把当前项目/团队/组织上限传给签发表单");
  assert.match(keyFormBlock, /project\.models/, "项目上限取当前项目 models");
  assert.match(detail, /fetchTeamDetail|fetchTeams/, "读取团队模型上限");
  assert.match(detail, /fetchOrganizationDetail|fetchOrganizations/, "读取组织模型上限");

  const keyForm = readSource("components/app/KeyFormSheet.tsx");
  assert.match(keyForm, /disabled=\{Boolean\(fixedTeamId\)\}/, "固定团队时团队选择框禁用");
  assert.match(keyForm, /disabled=\{!teamId \|\| Boolean\(fixedProjectId\)\}/, "固定项目时项目选择框禁用");

  const configForms = readFileSync(new URL("../../server/chat/forms/config_forms.py", import.meta.url), "utf8");
  const keyCreateStart = configForms.indexOf('"key_create": {');
  const keyCreateEnd = configForms.indexOf('"key_revoke": {', keyCreateStart);
  assert.ok(keyCreateStart >= 0 && keyCreateEnd > keyCreateStart, "config_forms.py 缺少 key_create 表单");
  const keyCreateBlock = configForms.slice(keyCreateStart, keyCreateEnd);
  assert.ok(!keyCreateBlock.includes('"allowed_models"'), "对话签发表单按 #99 不提供可用模型字段");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /const confirmInfo = segmentReady \? \(confirm \?\? fallbackConfirm\) : null/, "确认卡三项优先使用服务端投影");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /confirm\.model_groups/, "确认卡展示服务端给出的影响模型组交集");
  assert.ok(shared.includes("影响哪些模型组："), "确认卡保留影响模型组一行");
});

test("AC-4 无写权限入口隐藏、写入口门控与权限来源不变", () => {
  const projects = readSource("pages/Projects.tsx");
  assert.doesNotMatch(projects, /const canWrite = can\("project\.write"\)/, "Projects 按 canManageProject 逐行门控（#482）");
  assert.doesNotMatch(projects, /const canWrite = true|const canWrite = false/, "写入口不得硬编码权限");
  assert.match(projects, /canCreateProject\(permissions\)/, "顶部新建按 canCreateProject 门控");
  assert.match(projects, /canManageProject\(permissions,\s*project\.organization_id,\s*project\.team_id\)/, "行内操作按 canManageProject 逐行判定");

  const detail = readSource("pages/ProjectDetail.tsx");
  assert.match(detail, /const canWrite = can\("project\.write"\)/);
  assert.match(detail, /const canKeyWrite = can\("key\.write"\)/);
  assert.match(detail, /can\("quota\.write"\)/, "配额配置入口沿用 quota.write 门控");

  const team = readSource("pages/TeamDetail.tsx");
  assert.match(team, /const canWriteProject = can\("project\.write"\)/);
  assertCanWriteGated(team, "新建项目", "团队详情新建项目按钮", "canWriteProject");

  const org = readSource("pages/OrganizationDetail.tsx");
  assert.match(org, /const canWrite = can\("identity\.write"\)/);
  assert.doesNotMatch(org, /canWriteProject/, "组织详情不新增项目写入口");
});
