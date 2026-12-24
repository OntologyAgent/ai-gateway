import test from "node:test";
import assert from "node:assert/strict";
import { registerHooks } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

test("buildChatFormOutcome：reload / backup 直接路由与未知动作", async () => {
  assert.deepEqual(await buildChatFormOutcome("plan_reload", {}), { type: "reload" });
  assert.deepEqual(await buildChatFormOutcome("plan_backup", {}), { type: "backup" });
  assert.deepEqual(await buildChatFormOutcome("plan_not_exists", {}), {
    type: "notice",
    text: "这个动作我还不会处理：plan_not_exists",
  });
});

test("buildChatFormOutcome：tracking_run 过滤条件与格式校验", async () => {
  assert.deepEqual(await buildChatFormOutcome("plan_tracking_run", { provider_id: " deepseek ", source_id: " pricing " }), {
    type: "trackingRun",
    providerId: "deepseek",
    sourceId: "pricing",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_tracking_run", {}), { type: "trackingRun" });
  const bad = await buildChatFormOutcome("plan_tracking_run", { provider_id: "Bad ID" });
  assert.equal(bad.type, "notice");
  assert.ok(bad.text.length > 0);
});

test("buildChatFormOutcome：key_set_expiry 产出 key.set_expiry 计划", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_key_set_expiry", { id: " key-1 ", expires_at: " 2099-01-01T00:00:00Z " }),
    {
      type: "pending",
      title: "对话表单：修改密钥到期时间 key-1",
      ops: [{ op: "key.set_expiry", id: "key-1", expires_at: "2099-01-01T00:00:00Z" }],
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1", expires_at: "   " }),
    {
      type: "pending",
      title: "对话表单：修改密钥到期时间 key-1",
      ops: [{ op: "key.set_expiry", id: "key-1", expires_at: null }],
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1" }, {}, {
      fetchSubscriptionTemplates: async () => ({ templates: [] }),
      fetchBillingPlans: async () => ({ plans: [] }),
    }),
    {
      type: "pending",
      title: "对话表单：修改密钥到期时间 key-1",
      ops: [{ op: "key.set_expiry", id: "key-1", expires_at: null }],
    }
  );
  const withProposal = await buildChatFormOutcome(
    "plan_key_set_expiry",
    { id: "key-1", expires_at: "2099-01-01T00:00:00+08:00" },
    { proposal_id: "p-9" }
  );
  assert.equal(withProposal.proposalId, "p-9");
  assert.deepEqual(await buildChatFormOutcome("plan_key_set_expiry", { expires_at: "2099-01-01T00:00:00Z" }), {
    type: "notice",
    text: "要给密钥编号",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1", expires_at: "2030-01-01" }), {
    type: "notice",
    text: "到期时间要填带时区的秒级 RFC 3339，例如 2030-01-01T00:00:00Z；留空表示永不过期",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_key_set_expiry", { id: "key-1", expires_at: "2000-01-01T00:00:00Z" }), {
    type: "notice",
    text: "到期时间必须晚于当前时刻；留空表示永不过期",
  });
});

test("buildChatFormOutcome：alert_channel_upsert 各类渠道与校验", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_channel_upsert", {
      id: "ops-webhook",
      name: "运维群",
      kind: "webhook",
      url_ref: "ALERT_WEBHOOK_URL",
      enabled: "false",
    }),
    {
      type: "apiAction",
      action: {
        kind: "alert_channel_upsert",
        id: "ops-webhook",
        body: {
          id: "ops-webhook",
          kind: "webhook",
          name: "运维群",
          enabled: false,
          config: { url_ref: "ALERT_WEBHOOK_URL" },
        },
      },
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_channel_upsert", {
      id: "feishu-main",
      name: "飞书",
      kind: "feishu",
      url_ref: "FEISHU_HOOK",
    }),
    {
      type: "apiAction",
      action: {
        kind: "alert_channel_upsert",
        id: "feishu-main",
        body: {
          id: "feishu-main",
          kind: "feishu",
          name: "飞书",
          enabled: true,
          config: { url_ref: "FEISHU_HOOK" },
        },
      },
    }
  );
  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_channel_upsert", {
      id: "mail-ops",
      name: "邮件",
      kind: "email",
      host: "smtp.example.com",
      password_ref: "SMTP_PASS",
      from: "ops@example.com",
      to: "a@example.com，b@example.com",
      username: "mailer",
      tls: "starttls",
    }),
    {
      type: "apiAction",
      action: {
        kind: "alert_channel_upsert",
        id: "mail-ops",
        body: {
          id: "mail-ops",
          kind: "email",
          name: "邮件",
          enabled: true,
          config: {
            host: "smtp.example.com",
            port: 465,
            password_ref: "SMTP_PASS",
            from: "ops@example.com",
            to: ["a@example.com", "b@example.com"],
            tls: "starttls",
            username: "mailer",
          },
        },
      },
    }
  );

  const cases = [
    [{ name: "n", kind: "webhook", url_ref: "HOOK_URL" }, "要给渠道编号"],
    [{ id: "Bad Id", name: "n", kind: "webhook", url_ref: "HOOK_URL" }, "渠道编号只能用小写字母、数字、- 与 _（1–64 位）"],
    [{ id: "c1", kind: "webhook", url_ref: "HOOK_URL" }, "要给渠道名称"],
    [{ id: "c1", name: "n", kind: "sms", url_ref: "HOOK_URL" }, "渠道类型只能是 webhook / feishu / wecom / email"],
    [{ id: "c1", name: "n", kind: "webhook", url_ref: "hook-url" }, "回调地址环境变量名要填环境变量名（大写字母开头）"],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp.example.com", password_ref: "SMTP_PASS", from: "a@example.com", port: "70000" },
      "SMTP 端口要是 1–65535 的整数",
    ],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp example.com", password_ref: "SMTP_PASS", from: "a@example.com" },
      "SMTP 主机必填且不能含空白",
    ],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp.example.com", password_ref: "bad ref", from: "a@example.com" },
      "SMTP 口令环境变量名要填环境变量名（大写字母开头）",
    ],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp.example.com", password_ref: "SMTP_PASS", from: "a@example.com", to: "not-mail" },
      "收件人邮箱格式不正确",
    ],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp.example.com", password_ref: "SMTP_PASS", from: "not-mail" },
      "发件人邮箱格式不正确",
    ],
    [
      { id: "c1", name: "n", kind: "email", host: "smtp.example.com", password_ref: "SMTP_PASS", from: "a@example.com", tls: "plain" },
      "传输加密只能是 ssl / starttls / none",
    ],
  ];
  for (const [values, text] of cases) {
    assert.deepEqual(await buildChatFormOutcome("plan_alert_channel_upsert", values), { type: "notice", text });
  }
});

test("buildChatFormOutcome：alert_rule_upsert 解析配置与列表校验", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_rule_upsert", {
      id: "quota-80",
      name: "配额 80%",
      kind: "quota_threshold",
      config_json: ' {"threshold":80} ',
      channel_ids: "mail-ops, ops-webhook",
      recipients: "a@example.com,b@example.com",
      subscriber_roles: "platform_admin,ops",
      enabled: "false",
    }),
    {
      type: "apiAction",
      action: {
        kind: "alert_rule_upsert",
        id: "quota-80",
        body: {
          id: "quota-80",
          kind: "quota_threshold",
          name: "配额 80%",
          enabled: false,
          config: { threshold: 80 },
          channel_ids: ["mail-ops", "ops-webhook"],
          recipients: ["a@example.com", "b@example.com"],
          subscriber_roles: ["platform_admin", "ops"],
        },
      },
    }
  );
  const defaults = await buildChatFormOutcome("plan_alert_rule_upsert", { id: "r1", name: "默认" });
  assert.equal(defaults.type, "apiAction");
  assert.equal(defaults.action.body.enabled, true);
  assert.equal(defaults.action.body.kind, "quota_threshold");
  assert.deepEqual(defaults.action.body.config, {});
  assert.deepEqual(defaults.action.body.channel_ids, []);
  assert.deepEqual(defaults.action.body.recipients, []);
  assert.deepEqual(defaults.action.body.subscriber_roles, []);

  const cases = [
    [{ name: "n" }, "要给规则编号"],
    [{ id: "Bad Id", name: "n" }, "规则编号只能用小写字母、数字、- 与 _（1–64 位）"],
    [{ id: "r1" }, "要给规则名称"],
    [{ id: "r1", name: "n", config_json: "{" }, "规则配置 JSON 不是合法 JSON，请检查括号、引号与逗号"],
    [{ id: "r1", name: "n", config_json: "[1]" }, "规则配置 JSON 必须是 JSON 对象（以 { 开头）"],
    [{ id: "r1", name: "n", recipients: "bad" }, "收件人邮箱格式不正确"],
    [{ id: "r1", name: "n", subscriber_roles: "internal_member" }, "订阅角色只能是 platform_admin / ops / cost_admin / internal_readonly"],
  ];
  for (const [values, text] of cases) {
    assert.deepEqual(await buildChatFormOutcome("plan_alert_rule_upsert", values), { type: "notice", text });
  }
});

test("buildChatFormOutcome：告警静默 / 确认 / 立即评估", async () => {
  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_silence_add", {
      reason: " 例行维护 ",
      hours: "",
      kinds: "quota_threshold, cost_anomaly",
    }),
    {
      type: "apiAction",
      action: {
        kind: "alert_silence_add",
        reason: "例行维护",
        hours: 1,
        kinds: ["quota_threshold", "cost_anomaly"],
      },
    }
  );
  const maxHours = await buildChatFormOutcome("plan_alert_silence_add", { reason: "r", hours: "8760" });
  assert.equal(maxHours.type, "apiAction");
  assert.equal(maxHours.action.hours, 8760);
  for (const [hours, text] of [
    ["0", "持续小时数要在 0 到 8760 之间"],
    ["8761", "持续小时数要在 0 到 8760 之间"],
    ["abc", "持续小时数要在 0 到 8760 之间"],
  ]) {
    assert.deepEqual(await buildChatFormOutcome("plan_alert_silence_add", { reason: "r", hours }), { type: "notice", text });
  }
  assert.deepEqual(await buildChatFormOutcome("plan_alert_silence_add", {}), { type: "notice", text: "要填静默理由" });

  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_silence_end", { silence_id: " silence-1 " }),
    { type: "apiAction", action: { kind: "alert_silence_end", id: "silence-1" } }
  );
  assert.deepEqual(await buildChatFormOutcome("plan_alert_silence_end", {}), {
    type: "notice",
    text: "要给静默窗口编号",
  });

  assert.deepEqual(
    await buildChatFormOutcome("plan_alert_event_ack", { event_id: " 12 " }),
    { type: "apiAction", action: { kind: "alert_event_ack", id: 12 } }
  );
  for (const raw of ["", "0", "01", "1.5", "abc", "1234567890123"]) {
    assert.deepEqual(await buildChatFormOutcome("plan_alert_event_ack", { event_id: raw }), {
      type: "notice",
      text: "告警事件编号必须是正整数",
    });
  }
  assert.deepEqual(await buildChatFormOutcome("plan_alert_evaluate", {}), {
    type: "apiAction",
    action: { kind: "alert_evaluate" },
  });
});

test("buildChatFormOutcome：成本分摊 / 订阅生命周期 / 模型同步", async () => {
  assert.deepEqual(await buildChatFormOutcome("plan_cost_allocation_run", { period: " 2026-12 " }), {
    type: "apiAction",
    action: { kind: "cost_allocation_run", period: "2026-12" },
  });
  for (const period of ["", "2026-13", "2026-00", "2026-1", "2026/12"]) {
    assert.deepEqual(await buildChatFormOutcome("plan_cost_allocation_run", { period }), {
      type: "notice",
      text: "账期格式应为 YYYY-MM",
    });
  }
  assert.deepEqual(await buildChatFormOutcome("plan_subscription_lifecycle_run", {}), {
    type: "apiAction",
    action: { kind: "subscription_lifecycle_run" },
  });
  assert.deepEqual(
    await buildChatFormOutcome("plan_model_sync", { provider_id: " deepseek ", provider_name: " DeepSeek " }),
    { type: "modelSync", providerId: "deepseek", providerName: "DeepSeek" }
  );
  assert.deepEqual(await buildChatFormOutcome("plan_model_sync", { provider_id: "deepseek" }), {
    type: "modelSync",
    providerId: "deepseek",
    providerName: "deepseek",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_model_sync", {}), {
    type: "notice",
    text: "要给接入方编号",
  });
  assert.deepEqual(await buildChatFormOutcome("plan_model_sync", { provider_id: "Bad ID" }), {
    type: "notice",
    text: "接入方编号只能用小写字母、数字、- 与 _",
  });
});
