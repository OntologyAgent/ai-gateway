import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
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

// 议题 #250：按归属与状态筛选密钥列表并看清新身份模型状态（前端纯函数与源码接线）。
// 测试方案：docs/test/250-密钥筛选与状态判定对齐.md；设计：docs/design/250-密钥筛选与状态判定对齐.md。
// 契约：
// - 状态全集 25 个（active 置首，其余按设计判定顺序）；文案与后端 STATUS_TEXT 一致；删除旧死状态；
// - 徽标底色：blocked=danger，revoked=off，到期无效/缺失/不一致=pending，停用类=off，active=ok；
// - StatusBadge 新增 danger 色（text-destructive / bg-destructive）；
// - 密钥列表新增状态下拉单选（全部状态=清空），keysQueryString 透传 status，空值不带；
// - 组织/团队/项目/用户/Agent 详情内嵌密钥徽标共用 keyStatusTone 与 keyStatusText；
// - keyTypeOf 空串归属引用按「已填」分类；新增状态 hint 有专用说明。
const keys = await import("../../src/lib/keys.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

// 设计定稿「状态全集与判定顺序」25 个（来源：docs/design/250-密钥筛选与状态判定对齐.md 第二节表）；
// 若有定稿修订，同时更新此常量与测试方案的同名表。
const DESIGN_STATUS_ORDER = [
  "revoked",
  "blocked",
  "expiry_invalid",
  "expired",
  "service_account_invalid",
  "key_owner_missing",
  "team_missing",
  "project_missing",
  "project_team_mismatch",
  "agent_missing",
  "organization_team_mismatch",
  "org_missing",
  "organization_kind_invalid",
  "tenant_mismatch",
  "user_missing",
  "user_disabled",
  "org_member_missing",
  "org_member_disabled",
  "team_member_missing",
  "team_member_disabled",
  "team_disabled",
  "project_disabled",
  "agent_disabled",
  "org_disabled",
  "active",
];
const EXPECTED_STATUSES = ["active", ...DESIGN_STATUS_ORDER.slice(0, -1)];

const EXPECTED_LABELS = {
  active: "启用中",
  revoked: "已吊销",
  blocked: "已封禁",
  expiry_invalid: "到期时间无效",
  expired: "已过期",
  service_account_invalid: "服务账号归属异常",
  key_owner_missing: "缺少归属",
  team_missing: "团队缺失",
  project_missing: "项目缺失",
  project_team_mismatch: "项目与团队不一致",
  agent_missing: "Agent 缺失",
  organization_team_mismatch: "组织与团队不一致",
  org_missing: "组织缺失",
  organization_kind_invalid: "组织类型不受支持",
  tenant_mismatch: "租户不一致",
  user_missing: "用户缺失",
  user_disabled: "用户已停用",
  org_member_missing: "非组织成员",
  org_member_disabled: "组织成员关系已停用",
  team_member_missing: "非团队成员",
  team_member_disabled: "团队成员关系已停用",
  team_disabled: "团队已停用",
  project_disabled: "项目已停用",
  agent_disabled: "Agent 已停用或已隔离",
  org_disabled: "组织已停用",
};

const EXPECTED_TONES = {
  active: "ok",
  blocked: "danger",
  revoked: "off",
  expired: "off",
  expiry_invalid: "pending",
  service_account_invalid: "pending",
  key_owner_missing: "pending",
  team_missing: "pending",
  project_missing: "pending",
  project_team_mismatch: "pending",
  agent_missing: "pending",
  organization_team_mismatch: "pending",
  org_missing: "pending",
  organization_kind_invalid: "pending",
  tenant_mismatch: "pending",
  user_missing: "pending",
  org_member_missing: "pending",
  team_member_missing: "pending",
  user_disabled: "off",
  org_member_disabled: "off",
  team_member_disabled: "off",
  team_disabled: "off",
  project_disabled: "off",
  agent_disabled: "off",
  org_disabled: "off",
};

test("AC-2 状态全集与文案：25 个新状态齐全、旧死状态删除、页面与后端同映射", () => {
  assert.deepEqual(Object.keys(keys.keyStatusLabel).sort(), [...EXPECTED_STATUSES].sort());
  for (const status of EXPECTED_STATUSES) {
    assert.equal(keys.keyStatusLabel[status], EXPECTED_LABELS[status], status);
    assert.equal(keys.keyStatusText(status), EXPECTED_LABELS[status], status);
  }
  for (const removed of ["subject_disabled", "subject_missing"]) {
    assert.equal(removed in keys.keyStatusLabel, false, `旧状态 ${removed} 必须删除`);
    assert.equal(keys.keyStatusText(removed), removed, "未知状态原样回显，不再翻译旧状态");
  }
  const keysTs = readSource("lib/keys.ts");
  assert.ok(keysTs.includes('"tenant_mismatch"'), "KeyStatus 类型新增 tenant_mismatch");
  assert.ok(keysTs.includes('"organization_kind_invalid"'), "KeyStatus 类型新增 organization_kind_invalid");
  assert.equal(keysTs.includes("subject_disabled"), false, "keys.ts 不再保留旧状态 subject_disabled");
  assert.equal(keysTs.includes("subject_missing"), false, "keys.ts 不再保留旧状态 subject_missing");

  // 页面文案与对话 STATUS_TEXT（后端）同一映射
  const toolsPy = readFileSync(
    new URL("../../server/chat/tools.py", import.meta.url),
    "utf8"
  );
  for (const status of EXPECTED_STATUSES) {
    assert.ok(
      toolsPy.includes(`"${status}": "${EXPECTED_LABELS[status]}"`),
      `后端 STATUS_TEXT 缺 ${status}=${EXPECTED_LABELS[status]}`
    );
  }
  assert.equal(toolsPy.includes("subject_disabled"), false);
  assert.equal(toolsPy.includes("subject_missing"), false);
});

test("AC-3 状态色调与徽标：blocked 用 danger、revoked 保持 off、缺失/不一致 pending、停用类 off", () => {
  for (const status of EXPECTED_STATUSES) {
    assert.equal(keys.keyStatusTone[status], EXPECTED_TONES[status], `${status} 色调`);
  }
  assert.equal(keys.keyStatusTone.blocked, "danger", "已封禁用 danger，与已吊销可区分");
  assert.equal(keys.keyStatusTone.revoked, "off", "已吊销保持 off");
  assert.equal(keys.keyStatusTone.expiry_invalid, "pending");
  for (const status of ["tenant_mismatch", "organization_kind_invalid", "org_missing", "team_missing", "project_team_mismatch"]) {
    assert.equal(keys.keyStatusTone[status], "pending", `${status} 缺失/不一致类保持 pending`);
  }
  for (const status of ["user_disabled", "team_disabled", "project_disabled", "agent_disabled", "org_disabled", "org_member_disabled", "team_member_disabled"]) {
    assert.equal(keys.keyStatusTone[status], "off", `${status} 停用类保持 off`);
  }
  assert.equal(keys.keyStatusTone.active, "ok");

  const badge = readSource("components/app/StatusBadge.tsx");
  assert.match(badge, /export type Tone\s*=\s*[^;]*"danger"/, "StatusBadge Tone 新增 danger");
  assert.match(badge, /danger:\s*\{[^}]*text-destructive/, "danger 使用 text-destructive");
  assert.match(badge, /danger:\s*\{[^}]*bg-destructive/, "danger 使用 bg-destructive");
  assert.match(badge, /ok:\s*\{/, "既有 ok 色调保留");
  assert.match(badge, /pending:\s*\{/, "既有 pending 色调保留");
  assert.match(badge, /off:\s*\{/, "既有 off 色调保留");
});

test("AC-2/AC-3 状态说明：新增状态 keyStatusHint 有专用说明，已有说明不变", () => {
  assert.equal(keys.keyStatusHint("active"), "密钥启用中");
  assert.equal(keys.keyStatusHint("revoked"), "密钥已吊销");
  assert.match(keys.keyStatusHint("blocked"), /临时封禁/);
  assert.match(keys.keyStatusHint("expired"), /到期/);
  assert.match(keys.keyStatusHint("expiry_invalid"), /失败关闭/);
  assert.equal(keys.keyStatusHint("user_disabled"), "当前不可用：用户已停用");

  for (const [status, needle] of [
    ["tenant_mismatch", "租户"],
    ["organization_kind_invalid", "组织"],
  ]) {
    const hint = keys.keyStatusHint(status);
    assert.ok(hint.includes(needle), `${status} 专用说明应提到「${needle}」：${hint}`);
    assert.notEqual(hint, "当前不可用：" + keys.keyStatusText(status), `${status} 应有专用说明而非通用兜底`);
  }
  const orgKindHint = keys.keyStatusHint("organization_kind_invalid");
  assert.ok(
    orgKindHint.includes("internal") || orgKindHint.includes("external") || orgKindHint.includes("类型"),
    `组织类型不受支持说明需点明支持的类型：${orgKindHint}`
  );
});

test("AC-1/AC-3 归属类型与空串引用：空串按已填分类，与网关 optional_text 一致", () => {
  assert.equal(keys.keyTypeOf({ user_id: "u1" }), "personal");
  assert.equal(keys.keyTypeOf({ team_id: "tm1" }), "team");
  assert.equal(keys.keyTypeOf({ user_id: "u1", team_id: "tm1" }), "team_member");
  assert.equal(keys.keyTypeOf({ is_service_account: true, team_id: "tm1" }), "service_account");
  assert.equal(keys.keyTypeOf({ agent_id: "a1" }), "agent");
  assert.equal(keys.keyTypeOf({ user_id: "u1", agent_id: "a1" }), "agent");
  // 空串是非 NULL 已填：按已填参与分类，不能当作未填
  assert.equal(keys.keyTypeOf({ user_id: "" }), "personal", "user_id 空串按已填个人");
  assert.equal(keys.keyTypeOf({ team_id: "" }), "team", "team_id 空串按已填纯团队");
  assert.equal(keys.keyTypeOf({ agent_id: "" }), "agent", "agent_id 空串按已填 Agent");
  assert.equal(keys.keyTypeOf({ user_id: "", team_id: "tm1" }), "team_member", "user_id 空串+团队按团队成员");
  assert.equal(keys.keyTypeOf({ team_id: "tm1", user_id: "" }), "team_member");
  assert.equal(keys.keyTypeOf({ is_service_account: true, team_id: "", user_id: "" }), "service_account");
  assert.equal(keys.keyTypeOf({}), "unknown");
});

test("AC-1 密钥列表状态筛选：查询串透传 status（单选、空值不带），页面下拉含全部状态", () => {
  assert.equal(keys.keysQueryString({}), "");
  assert.equal(keys.keysQueryString({ status: "" }), "", "空状态等于清空，不带参数");
  assert.equal(keys.keysQueryString({ status: undefined }), "");
  assert.equal(keys.keysQueryString({ status: "blocked" }), "?status=blocked");
  const combined = new URLSearchParams(
    keys.keysQueryString({ status: "active", type: "personal", service_account: true, org: "org-a" })
  );
  assert.equal(combined.get("status"), "active");
  assert.equal(combined.get("type"), "personal");
  assert.equal(combined.get("service_account"), "true");
  assert.equal(combined.get("org"), "org-a");
  assert.equal(combined.get("status")?.includes(","), false, "status 单选，不接受逗号组合");

  const page = readSource("pages/Keys.tsx");
  assert.match(page, /全部状态/, "状态下拉必须有「全部状态」清空项");
  assert.match(page, /aria-label="[^"]*状态[^"]*"/, "状态下拉需有可访问标签");
  const filterBlock = /const filter = useMemo<KeyFilter>\([\s\S]*?\n  \);/.exec(page);
  assert.ok(filterBlock, "Keys.tsx 需保留 filter useMemo");
  assert.match(filterBlock[0], /\bstatus\s*:/, "状态筛选必须进入 /api/keys 的 filter");
  assert.match(page, /keyStatusLabel/, "页面状态选项文案复用 keyStatusLabel 同一映射");
  assert.match(page, /keyStatusTone\[k\.status\]/, "列表行内状态徽标使用共用 keyStatusTone");
  assert.match(page, /keyStatusText\(k\.status\)/, "列表行内状态文案使用共用 keyStatusText");
});

test("AC-3 各详情内嵌密钥状态徽标共用 keyStatusTone/keyStatusText", () => {
  for (const page of [
    "pages/OrganizationDetail.tsx",
    "pages/TeamDetail.tsx",
    "pages/ProjectDetail.tsx",
    "pages/UserDetail.tsx",
  ]) {
    const source = readSource(page);
    assert.match(source, /keyStatusTone\[key\.status\]/, `${page} 内嵌密钥徽标需用 keyStatusTone[key.status]`);
    assert.match(source, /keyStatusText\(key\.status\)/, `${page} 内嵌密钥文案需用 keyStatusText(key.status)`);
    assert.equal(
      /StatusBadge tone=\{key\.enabled \? "ok" : "off"\}\s*\/>/.test(source),
      false,
      `${page} 不得继续按 enabled 布尔值渲染启停徽标`
    );
  }
  const agentDetail = readSource("pages/AgentDetail.tsx");
  assert.match(agentDetail, /keyStatusTone\[key\.status\]/, "Agent 详情内嵌密钥徽标共用 keyStatusTone[key.status]");
  assert.match(agentDetail, /keyStatusText\(key\.status\)/, "Agent 详情内嵌密钥文案共用 keyStatusText(key.status)");
  assert.equal(
    /StatusBadge tone=\{key\.enabled \? "ok" : "off"\}\s*\/>/.test(agentDetail),
    false,
    "Agent 详情不得继续按 enabled 布尔值渲染启停徽标"
  );
});
