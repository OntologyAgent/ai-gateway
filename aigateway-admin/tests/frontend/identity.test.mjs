import test from "node:test";
import assert from "node:assert/strict";

import {
  keyCreateOp,
  keyStatusHint,
  keyStatusText,
  keyStatusTone,
  keyTypeOf,
  keyTypeText,
  keysQueryString,
} from "../../src/lib/keys.ts";
import {
  identityKindText,
  identityQueryString,
  membershipRoleText,
  sortTimeline,
  timelineEventText,
  quotasForScopes,
  quotaLimitText,
  timelineSourceText,
  usageTrendSeries,
  userDisplayName,
  userStatusText,
} from "../../src/lib/identity.ts";

test("keys：新模型状态文案与颜色分档", () => {
  assert.equal(keyStatusText("user_disabled"), "用户已停用");
  assert.equal(keyStatusText("team_member_disabled"), "团队成员关系已停用");
  assert.equal(keyStatusText("organization_team_mismatch"), "组织与团队不一致");
  assert.equal(keyStatusTone.active, "ok");
  assert.equal(keyStatusTone.user_disabled, "off");
  assert.equal(keyStatusTone.user_missing, "pending");
  assert.equal(keyStatusTone.team_disabled, "off");
  assert.equal(keyStatusTone.project_team_mismatch, "pending");
  assert.equal(keyStatusHint("active"), "密钥启用中");
  assert.equal(keyStatusHint("revoked"), "密钥已吊销");
  assert.match(keyStatusHint("blocked"), /临时封禁/);
  assert.match(keyStatusHint("expired"), /到期/);
  assert.match(keyStatusHint("expiry_invalid"), /失败关闭/);
  assert.equal(keyStatusHint("user_disabled"), "当前不可用：用户已停用");
});

test("keys：归属类型判定与查询串组装", () => {
  assert.equal(keyTypeOf({ is_service_account: true, team_id: "tm1", user_id: "u1" }), "service_account");
  assert.equal(keyTypeOf({ agent_id: "a1", user_id: "u1" }), "agent");
  assert.equal(keyTypeOf({ team_id: "tm1" }), "team");
  assert.equal(keyTypeOf({ user_id: "u1" }), "personal");
  assert.equal(keyTypeOf({ user_id: "u1", team_id: "tm1" }), "team_member");
  assert.equal(keyTypeText("personal"), "个人");
  assert.equal(keyTypeText("team_member"), "团队成员");
  assert.equal(keyTypeText("service_account"), "服务账号");
  assert.deepEqual(keyCreateOp({ user_id: "u1", organization_id: "o1", project_id: "p1" }), {
    op: "key.create",
    user_id: "u1",
    organization_id: "o1",
    project_id: "p1",
  });
  assert.deepEqual(
    keyCreateOp({
      user_id: "u1",
      team_id: "tm1",
      organization_id: "o1",
      project_id: "p1",
      service_account: true,
    }),
    {
      op: "key.create",
      user_id: "u1",
      team_id: "tm1",
      organization_id: "o1",
      service_account: true,
      project_id: "p1",
    },
  );
  // #91：默认应用 / 工具作为 key.create 的顶层字段随签发带入，留空不带键
  assert.deepEqual(
    keyCreateOp({
      user_id: "u1",
      organization_id: "o1",
      application_id: "payment-ui",
      tool_id: "billing-bot",
    }),
    {
      op: "key.create",
      user_id: "u1",
      organization_id: "o1",
      application_id: "payment-ui",
      tool_id: "billing-bot",
    },
  );
  assert.deepEqual(
    keyCreateOp({ user_id: "u1", organization_id: "o1", application_id: "payment-ui" }),
    { op: "key.create", user_id: "u1", organization_id: "o1", application_id: "payment-ui" },
  );
  assert.deepEqual(
    keyCreateOp({ user_id: "u1", organization_id: "o1", tool_id: "billing-bot" }),
    { op: "key.create", user_id: "u1", organization_id: "o1", tool_id: "billing-bot" },
  );
  assert.deepEqual(
    keyCreateOp({ user_id: "u1", organization_id: "o1", application_id: "", tool_id: "" }),
    { op: "key.create", user_id: "u1", organization_id: "o1" },
  );
  assert.equal(keysQueryString({}), "");
  assert.equal(
    keysQueryString({ user: "u1", team: "tm1", org: "", type: "personal", service_account: true }),
    "?user=u1&team=tm1&type=personal&service_account=true",
  );
  assert.equal(keysQueryString({ service_account: false, agent: "a1" }), "?agent=a1&service_account=false");
});

test("identity：查询串跳过空值并编码", () => {
  assert.equal(identityQueryString({ org: "o1", team: "", q: "hello world", status: undefined }), "?org=o1&q=hello+world");
  assert.equal(identityQueryString({}), "");
});

test("identity：标签文案与展示名回退", () => {
  assert.equal(identityKindText("internal"), "内部");
  assert.equal(identityKindText("external"), "外部");
  assert.equal(userStatusText("invited"), "待激活");
  assert.equal(userStatusText("active"), "启用中");
  assert.equal(userStatusText("disabled"), "已停用");
  assert.equal(membershipRoleText("org_admin"), "组织管理员");
  assert.equal(membershipRoleText("admin"), "团队管理员");
  assert.equal(membershipRoleText("user"), "团队成员");
  assert.equal(timelineSourceText("change"), "变更");
  assert.equal(timelineSourceText("auth"), "认证");
  assert.equal(timelineSourceText("usage"), "用量");
  assert.equal(userDisplayName({ id: "u1", display_name: "张三", login_name: "zs" }), "张三");
  assert.equal(userDisplayName({ id: "u1", display_name: null, login_name: "zs" }), "zs");
  assert.equal(userDisplayName({ id: "u1", display_name: "", login_name: null }), "u1");
});

test("identity：时间线倒序、空时间靠后、摘要文案", () => {
  const sorted = sortTimeline([
    { source: "change", ts: "2026-12-19T10:00:00Z" },
    { source: "usage", ts: null },
    { source: "auth", ts: "2026-12-20T10:00:00Z" },
    { source: "change", ts: "" },
  ]);
  assert.deepEqual(sorted.map((item) => item.source), ["auth", "change", "usage", "change"]);
  assert.equal(
    timelineEventText({ source: "change", ops: ["team.upsert", "team.member.upsert"], reason: "初始化" }),
    "team.upsert、team.member.upsert：初始化",
  );
  assert.equal(timelineEventText({ source: "change" }), "变更");
  assert.equal(timelineEventText({ source: "auth", event: "login_success", result: "success" }), "login_success（success）");
  assert.equal(timelineEventText({ source: "usage", model: "m-alpha", status_code: 200 }), "m-alpha · 200");
  assert.equal(timelineEventText({ source: "other" }), "other");
});


test("identity：用量趋势按日期升序并相对最大值归一", () => {
  const series = usageTrendSeries([
    { group: { day: "2026-12-17" }, calls: 2 },
    { group: { day: "2026-12-15" }, calls: 5 },
    { group: { day: "" }, calls: 9 },
    { group: { day: "2026-12-16" }, calls: 0 },
  ]);
  assert.deepEqual(series, [
    { day: "2026-12-15", calls: 5, percent: 100 },
    { day: "2026-12-16", calls: 0, percent: 0 },
    { day: "2026-12-17", calls: 2, percent: 40 },
  ]);
  assert.deepEqual(usageTrendSeries([{ group: { day: "2026-12-15" }, calls: 0 }]), [
    { day: "2026-12-15", calls: 0, percent: 0 },
  ]);
  assert.deepEqual(usageTrendSeries([]), []);
});


test("identity：按作用域筛选配额并展示上限值", () => {
  const policies = [
    { scope_kind: "org", scope_id: "o1", max_requests: 100 },
    { scope_kind: "team", scope_id: "tm1", max_requests: 50 },
    { scope_kind: "team_member", scope_id: "tm1:u1", max_requests: 10 },
    { scope_kind: "user", scope_id: "u1", max_requests: 20 },
  ];
  const picked = quotasForScopes(policies, [
    { kind: "user", id: "u1" },
    { kind: "team_member", id: "tm1:u1" },
    { kind: "team", id: "tm-other" },
  ]);
  assert.deepEqual(
    picked.map((item) => item.scope_kind + ":" + item.scope_id),
    ["team_member:tm1:u1", "user:u1"],
  );
  assert.equal(quotaLimitText(null), "继承");
  assert.equal(quotaLimitText(-1), "不限");
  assert.equal(quotaLimitText(0), "禁止");
  assert.equal(quotaLimitText(42), "42");
});
