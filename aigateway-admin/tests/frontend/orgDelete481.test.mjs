import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { registerHooks } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #481：组织删除引用保护与审计快照（前端双线预览、404 文案与变更记录展示）。
// 设计：docs/design/481-组织删除引用保护与审计快照.md。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function collectTsx(dir) {
  const files = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    const info = statSync(full);
    if (info.isDirectory()) {
      files.push(...collectTsx(full));
    } else if (entry.endsWith(".tsx")) {
      files.push({ path: relative(sourceRoot, full), source: readFileSync(full, "utf8") });
    }
  }
  return files;
}

function allTsxSource() {
  return collectTsx(sourceRoot)
    .map((item) => item.source)
    .join("\n");
}

test("AC-1 页面与对话删除预览展示团队/密钥阻断清单与成员影响面，有阻断或启用中不可确认", async () => {
  // 对话表单映射不变：只提交 { op: "org.delete", id }
  const outcome = await buildChatFormOutcome("plan_org_delete", { id: "org-a" });
  assert.deepEqual(outcome, {
    type: "pending",
    title: "对话表单：删除组织 org-a",
    ops: [{ op: "org.delete", id: "org-a" }],
  });

  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /op: "org\.delete"/, "组织详情删除入口提交 org.delete");
  assert.match(detail, /deleting: true/, "删除成功后按 deleting 标记返回组织目录");
  assert.match(detail, /<PlanApplyDialog/, "页面删除经共享预览确认卡");
  assert.match(readSource("components/app/AgentPanel.tsx"), /<PlanApplyDialog/, "对话线复用同一预览确认卡");

  // 共享确认卡的预览数据来自 report.changes，rejected 与可确认都要展示 org_delete 清单。
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /<ChangeDiff changes=\{report\.changes\}/, "确认卡无条件把 report.changes 交给差异/预览展示");
  assert.match(dialog, /extraDisabled=\{[^}]*!report\?\.ok[^}]*!token/, "报告未通过或缺令牌时禁用确认");
  assert.match(dialog, /!impact\?\.available/, "影响面不可用时禁用确认");
  assert.match(dialog, /confirm=\{confirmInfo\}/, "三项投影与可确认状态来自服务端 confirm");

  // 页面与对话共用的渲染层必须消费新契约字段（blocking.teams/keys、member_impact）。
  // 按“引用该字段的文件”收窄检查，允许实现把展示拆到新的组件文件。
  const tsxFiles = collectTsx(sourceRoot);
  const orgDeleteFiles = tsxFiles.filter((item) => item.source.includes("org_delete"));
  const memberFiles = tsxFiles.filter((item) => item.source.includes("member_impact"));
  assert.ok(orgDeleteFiles.length > 0, "前端预览/审计渲染缺少合同字段 org_delete");
  assert.ok(memberFiles.length > 0, "前端预览/审计渲染缺少合同字段 member_impact");
  const orgDeleteSource = orgDeleteFiles.map((item) => item.source).join("\n");
  const memberSource = memberFiles.map((item) => item.source).join("\n");
  for (const token of ["blocking", "project_count", "key_prefix"]) {
    assert.ok(orgDeleteSource.includes(token), `org_delete 渲染缺少合同字段 ${token}`);
  }
  for (const token of ["teams", "keys"]) {
    assert.ok(orgDeleteSource.includes(token), `blocking 渲染缺少类别字段 ${token}`);
  }
  assert.match(
    orgDeleteSource,
    /项目[^\n]{0,40}清理|清理[^\n]{0,40}项目|先[^\n]{0,20}清理/,
    "团队条目带项目数量时要提示先按既有规则清理"
  );
  for (const token of ["user_id", "login_name", "display_name", "user_role"]) {
    assert.ok(memberSource.includes(token), `成员关系影响面缺少可识别成员字段 ${token}`);
  }
});

test("AC-2 组织详情 404 显示未找到该组织，删除成功后返回组织目录", () => {
  const lib = readSource("lib/organizations.ts");
  const detail = readSource("pages/OrganizationDetail.tsx");
  const combined = lib + "\n" + detail;
  assert.ok(combined.includes("未找到该组织"), "组织详情 404 提示文案应为「未找到该组织」");
  assert.match(combined, /organization_not_found|\b404\b/, "按 404 / organization_not_found 识别不存在的组织");
  assert.match(detail, /navigate\("\/organizations"\)/, "删除成功后返回组织目录");
  assert.match(detail, /pending\?\.deleting/, "仅删除成功时返回组织目录");
});

test("AC-3 删除入口仅平台超管可见，页面与对话共用同一确认卡且取消不落库", () => {
  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /const canWrite = can\("identity\.write"\)/, "删除入口按 identity.write 判定");
  const headerStart = detail.indexOf("const canWrite");
  const headerEnd = detail.indexOf("<MetricCard", headerStart);
  assert.ok(headerStart >= 0 && headerEnd > headerStart, "未找到组织详情页头部写操作区块");
  const headerActions = detail.slice(headerStart, headerEnd);
  assert.match(
    headerActions,
    /canWrite \?[\s\S]*编辑组织[\s\S]*停用[\s\S]*删除[\s\S]*\) : null/,
    "删除按钮只在 canWrite 条件内渲染"
  );
  assert.doesNotMatch(detail, /canWrite \|\||canWrite = true/, "不得绕过权限判断显示删除入口");

  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(shared, /!confirm\.confirmable/, "确认卡按服务端 confirmable 禁用确认");
  assert.match(shared, /confirm\.missing\.map\(\(reason\) => \(/, "确认卡逐条展示服务端拒绝/缺项原因");
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡不执行");
  assert.match(shared, /const submit = async \(\) => \{[\s\S]*?if \(running \|\| !confirm\?\.confirmable\) return;/, "confirmable=false 时提交直接返回");

  // 两线共用同一确认卡与同一 org.delete 操作
  for (const page of ["pages/OrganizationDetail.tsx", "components/app/AgentPanel.tsx"]) {
    const source = readSource(page);
    assert.match(source, /<PlanApplyDialog/, `${page} 使用共享预览确认卡`);
  }
  const chatOps = readSource("lib/chatFormOps.ts");
  assert.match(chatOps, /org_delete: identityIdOnly\("org\.delete"\)/, "对话删除组织仍产出 org.delete");
});

test("AC-4 变更记录展示删除快照（含所属租户）、成员影响面与被拒原因，旧审计行仍按旧格式渲染", () => {
  const changes = readSource("pages/Changes.tsx");
  const diff = readSource("components/app/ChangeDiff.tsx");
  const combined = allTsxSource();
  for (const token of ["snapshot", "member_impact", "org_delete"]) {
    assert.ok(combined.includes(token), `变更记录/展开区缺少新审计字段 ${token}`);
  }
  assert.ok(combined.includes("所属租户"), "快照展示必须标明所属租户");
  assert.ok(combined.includes("tenant_id"), "快照展示要输出 tenant_id");
  assert.match(changes + "\n" + diff, /diffPairs|change\.diff/, "旧审计行按旧 diff 格式渲染的路径保留");
  assert.match(diff, /change\.diff/, "旧审计行仍读取字段级 diff");

  // 被拒记录展示可读原因：要么按 result === "rejected" 展示 detail，要么去掉仅限 permission 的限制。
  const rejectedDetailShown =
    /row\.result === "rejected"[\s\S]{0,400}row\.detail|row\.detail[\s\S]{0,400}row\.result === "rejected"/.test(changes) ||
    (!/row\.category === "permission" && row\.detail/.test(changes) && /row\.detail/.test(changes));
  assert.ok(rejectedDetailShown, "被拒记录（含非 permission 分类）要展示可读的 detail 原因");
});

test("AC-4 可见行归属标识口径：组织删除预览与快照只渲染服务端白名单字段，不读取范围外归属/来源字段", () => {
  // COO 2027-01-02 新规 / #143 D-3：受限角色可见行不展示可见范围外团队/项目/归属标识；
  // 页面组织删除预览、删除快照与成员影响面只消费服务端返回的白名单字段与计数，不自行拼字段。
  function functionBody(source, name) {
    const match = new RegExp(`(?:^|\\n)(?:export\\s+)?function\\s+${name}\\s*\\(`).exec(source);
    assert.ok(match, `缺少函数 ${name}`);
    const start = match.index + (match[0].startsWith("\n") ? 1 : 0);
    const rest = source.slice(start);
    const next = rest.slice(1).search(/\n(?:export\s+)?function\s+/);
    return next >= 0 ? rest.slice(0, next + 1) : rest;
  }
  const forbiddenAttributionFields = [
    "team_id",
    "project_id",
    "owner_project_id",
    "default_project_id",
    "subject_id",
    "agent_id",
    "organization_id",
  ];

  const diff = readSource("components/app/ChangeDiff.tsx");
  const preview = functionBody(diff, "OrgDeletePreview");
  const memberList = functionBody(diff, "MemberImpactList");
  for (const token of ["blocking", "teams.length", "keys.length", "project_count", "key_prefix", "MemberImpactList"]) {
    assert.ok(preview.includes(token), `组织删除预览只消费服务端白名单字段/计数，缺少 ${token}`);
  }
  for (const token of ["user_id", "login_name", "display_name", "user_role", "impact.count"]) {
    assert.ok(memberList.includes(token), `成员影响面只展示服务端白名单成员字段与计数，缺少 ${token}`);
  }
  for (const field of forbiddenAttributionFields) {
    assert.ok(!preview.includes(field), `组织删除预览不得读取归属/来源字段 ${field}`);
    assert.ok(!memberList.includes(field), `成员影响面不得读取归属/来源字段 ${field}`);
  }

  const changes = readSource("pages/Changes.tsx");
  const snapshotPanel = functionBody(changes, "OrgDeleteSnapshotPanel");
  for (const token of [
    "snapshot.tenant_id",
    "snapshot.kind",
    "snapshot.enabled",
    "snapshot.name",
    "snapshot.cost_center",
    "snapshot.contact_name",
    "snapshot.contact_email",
    "snapshot.models",
    "snapshot.id",
    "member_impact",
    "impact.count",
    "user_id",
    "login_name",
    "display_name",
    "user_role",
  ]) {
    assert.ok(snapshotPanel.includes(token), `删除快照/成员影响面只展示服务端白名单字段，缺少 ${token}`);
  }
  for (const field of forbiddenAttributionFields) {
    assert.ok(!snapshotPanel.includes(field), `删除快照/成员影响面不得读取归属/来源字段 ${field}`);
  }
  // 页面与对话同源：页面经 /api/changes 读取，对话 list_changes 由服务端按同一规则裁剪与透传。
  assert.match(changes, /fetchChanges\(/, "变更记录页面数据来自 /api/changes");
  assert.match(readSource("lib/changes.ts"), /\/api\/changes\?limit=/, "变更记录请求指向 /api/changes");
});
