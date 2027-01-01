// 议题 #200：停用组织前看到影响面、停用后立即失败关闭。
// 本文件覆盖前端纯函数与组件接线：组织影响面展示口径（调用数取不到提示算不出来而非 0）、
// 两线共用同一确认卡与 org.disable 操作、无权限页面无停用入口、身份数据不可读时的可读中文原因。
import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

/** 组织影响面分支（ChangeDiff 里按 impact.subjects 判定的那一段）。 */
function orgImpactBranch() {
  const source = readSource("components/app/ChangeDiff.tsx");
  const start = source.indexOf("impact.subjects !== undefined");
  assert.ok(start > 0, "ChangeDiff 缺少组织影响面分支（按 impact.subjects 判定）");
  const end = source.indexOf("const tallyOf", start);
  assert.ok(end > start, "ChangeDiff 组织影响面分支边界异常");
  return source.slice(start, end);
}

test("AC-1/AC-3 组织影响面：近 N 天调用数取不到时明确提示算不出来，不显示误导性的 0", () => {
  const branch = orgImpactBranch();
  assert.match(branch, /impact\.calls === null/, "组织影响面必须单独处理调用数取不到（calls=null）");
  const nullBranch = branch.match(/impact\.calls === null \?([\s\S]*?)\) : \(/);
  assert.ok(nullBranch, "调用数为 null 时应有独立展示分支");
  const text = nullBranch[1];
  assert.match(
    text,
    /近 \{impact\.window_days\} 天的?调用数算不出来（没接用量库或读不了）/,
    "调用数取不到必须显示「近 N 天调用数算不出来（没接用量库或读不了）」"
  );
  assert.ok(!text.includes("用量未接入，未计入"), "不得继续显示旧的「用量未接入，未计入」文案");
  assert.ok(!text.includes("impact.calls"), "调用数算不出来时不得显示 calls 数值（不显示误导性的 0）");
  assert.ok(!/(?<!\d)0(?!\d)/.test(text), "调用数算不出来时不得显示 0");

  // 有调用数时仍按原口径显示数值；主体/密钥/启用中密钥与立即失败提示不能丢
  assert.match(branch, /近 \{impact\.window_days\} 天调用[\s\S]{0,120}impact\.calls/);
  assert.ok(branch.includes("impact.subjects"), "必须显示受影响主体数");
  assert.ok(branch.includes("impact.keys"), "必须显示密钥数");
  assert.ok(branch.includes("impact.enabled_keys"), "必须显示其中启用中密钥数");
  assert.ok(
    branch.includes("停用后这些密钥立即认证失败，不需要重载。"),
    "停用组织确认卡必须提示立即认证失败、不需要重载"
  );
});

test("AC-1 页面与对话两线停用组织共用同一变更操作与预览确认链路", async () => {
  const organizations = readSource("pages/Organizations.tsx");
  const detail = readSource("pages/OrganizationDetail.tsx");
  for (const [name, source] of [
    ["Organizations.tsx", organizations],
    ["OrganizationDetail.tsx", detail],
  ]) {
    assert.match(source, /op: "org\.disable"/, `${name} 停用组织走 org.disable`);
    assert.match(source, /op: "org\.upsert"/, `${name} 恢复启用走 org.upsert`);
    assert.match(source, /<PlanApplyDialog/, `${name} 使用共享预览确认卡`);
  }
  // 恢复启用把类型、展示字段与 enabled=true 一并带回，避免整行替换清空展示列
  for (const source of [organizations, detail]) {
    assert.match(source, /enabled: true/);
    assert.match(source, /kind: (org|organization)\.kind/);
  }
  // 对话线停用组织表单产出同一个 org.disable，并复用共享确认卡
  const outcome = await buildChatFormOutcome("plan_org_disable", { id: "org-a" });
  assert.equal(outcome.type, "pending");
  assert.deepEqual(outcome.ops, [{ op: "org.disable", id: "org-a" }]);
  assert.match(readSource("components/app/AgentPanel.tsx"), /<PlanApplyDialog/, "对话线复用共享预览确认卡");
  // agent 面板打开对话确认卡时带 pending.ops，确认卡里展示同一影响面与提示
  assert.match(readSource("components/app/PlanApplyDialog.tsx"), /<ChangeImpact changes=\{report\.changes\} impact=\{impact\}/);
  // 确认卡展示三种影响面信息：改了什么 / 影响哪些模型组 / 是否需要重载；缺项禁用确认，取消只关闭
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  for (const text of ["改了什么：", "影响哪些模型组：", "是否需要重载：", "三项必须都有，缺一项不给确认按钮。"]) {
    assert.ok(shared.includes(text), `共享确认卡缺少提示文案：${text}`);
  }
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡不提交");
  assert.match(shared, /confirm\.missing\.map\(\(reason\) => \(/, "共享确认卡逐条展示服务端缺项/拒绝原因");
});

test("AC-3 身份数据不可读时页面显示可读中文原因，不暴露内部标识，不提供可确认操作", () => {
  const diff = readSource("components/app/ChangeDiff.tsx");
  // 身份库未接/读不了都要有中文原因映射，并明确「影响面算不出来」「不能确认」
  assert.match(diff, /keys_store_not_configured:\s*"[^"]*身份库/);
  assert.match(diff, /keys_store_unreadable:\s*"[^"]*身份库/);
  assert.match(diff, /影响面算不出来（\{why\}）[\s\S]{0,80}不能确认/, "影响面不可用时必须说明算不出来且不能确认");
  // 确认卡在报告未通过 / 影响面不可用 / 无令牌时禁用确认
  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /!report\?\.ok/, "报告未通过时禁用确认");
  assert.match(dialog, /!impact\?\.available/, "影响面不可用时禁用确认");
  assert.match(dialog, /!token/, "未签发确认令牌时禁用确认");
  assert.match(dialog, /previewError=\{planError\}/, "计划被拒时显示服务端返回的可读原因");
  // changes.ts 原样透出服务端 detail（服务端负责把身份数据不可读映射为可读中文原因）
  const changes = readSource("lib/changes.ts");
  assert.match(changes, /typeof detail === "string" && detail\) return detail;/, "被拒原因取服务端 detail");
});

test("AC-4 无组织管理权限时页面不显示停用/启用入口", () => {
  const organizations = readSource("pages/Organizations.tsx");
  assert.match(organizations, /const canWrite = can\("identity\.write"\)/);
  assert.match(
    organizations,
    /\{canWrite \? \([\s\S]*?\{org\.enabled \? "停用" : "启用"\}[\s\S]*?\) : null\}/,
    "组织列表的编辑/停用入口必须只在 identity.write 权限下渲染"
  );
  const detail = readSource("pages/OrganizationDetail.tsx");
  assert.match(detail, /const canWrite = can\("identity\.write"\)/);
  assert.match(
    detail,
    /\{canWrite \? \([\s\S]*?\{organization\.enabled \? "停用" : "启用"\}[\s\S]*?\) : null\}/,
    "组织详情的停用/启用/删除入口必须只在 identity.write 权限下渲染"
  );
});
