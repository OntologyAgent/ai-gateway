import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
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

const { pendingReason } = await import("../../src/lib/pendingNotice.ts");
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const readSource = (relativePath) =>
  readFileSync(fileURLToPath(new URL("../../src/" + relativePath, import.meta.url)), "utf8");

test("AC-1 待重载原因识别 mcp 类别并保留既有类别", () => {
  const reason = pendingReason(["mcp"]);
  assert.match(reason, /MCP 桥接治理/, `待重载原因应显示 MCP 桥接治理类别: ${reason}`);
  const combined = pendingReason(["mcp", "routing"]);
  assert.match(combined, /MCP 桥接治理/);
  assert.match(combined, /选路策略/);
  assert.equal(pendingReason([]), "库里的配置有改动，网关还在用启动或上次重载时读进来的快照");
});

test("AC-1 对话表单 mcp_policy_update 生成 setting.upsert mcp.policy", async () => {
  const outcome = await buildChatFormOutcome("plan_mcp_policy_update", {
    allowed_origins: "mcp.example.test\n127.0.0.1:8443",
    max_tool_rounds: "4",
    request_timeout_ms: "8000",
    max_retries: "2",
    failure_threshold: "3",
    open_cooldown_ms: "1500",
    half_open_successes: "2",
    half_open_permits: "1",
  });
  assert.equal(outcome.type, "pending", JSON.stringify(outcome));
  assert.equal(outcome.ops.length, 1);
  assert.equal(outcome.ops[0].op, "setting.upsert");
  assert.equal(outcome.ops[0].key, "mcp.policy");
  const value = JSON.parse(outcome.ops[0].value);
  assert.deepEqual(value.allowed_origins, ["mcp.example.test", "127.0.0.1:8443"]);
  assert.equal(value.max_tool_rounds, 4);
  assert.equal(value.request_timeout_ms, 8000);
  assert.equal(value.max_retries, 2);
  assert.equal(value.failure_threshold, 3);
  assert.equal(value.open_cooldown_ms, 1500);
  assert.equal(value.half_open_successes, 2);
  assert.equal(value.half_open_permits, 1);
  assert.deepEqual(value, {
    allowed_origins: ["mcp.example.test", "127.0.0.1:8443"],
    max_tool_rounds: 4,
    request_timeout_ms: 8000,
    max_retries: 2,
    failure_threshold: 3,
    open_cooldown_ms: 1500,
    half_open_successes: 2,
    half_open_permits: 1,
  });
});

test("AC-2 对话表单 mcp_credential_set 与 mcp_credential_remove 生成对应 ops", async () => {
  const probe = "SENTINEL-CHAT-FORM-SECRET-352";
  const setOutcome = await buildChatFormOutcome("plan_mcp_credential_set", {
    origin: " mcp.example.test ",
    secret: ` ${probe} `,
  });
  assert.equal(setOutcome.type, "pending", JSON.stringify(setOutcome));
  assert.equal(setOutcome.ops.length, 1);
  assert.deepEqual(setOutcome.ops[0], {
    op: "mcp_credential.set",
    origin: "mcp.example.test",
    secret: probe,
  });
  const removeOutcome = await buildChatFormOutcome("plan_mcp_credential_remove", {
    origin: " mcp.example.test ",
  });
  assert.equal(removeOutcome.type, "pending", JSON.stringify(removeOutcome));
  assert.deepEqual(removeOutcome.ops, [{ op: "mcp_credential.remove", origin: "mcp.example.test" }]);
  const emptyOrigin = await buildChatFormOutcome("plan_mcp_credential_set", { origin: "", secret: probe });
  assert.equal(emptyOrigin.type, "notice", JSON.stringify(emptyOrigin));
  const emptySecret = await buildChatFormOutcome("plan_mcp_credential_set", {
    origin: "mcp.example.test",
    secret: " ",
  });
  assert.equal(emptySecret.type, "notice", JSON.stringify(emptySecret));
});

test("AC-1/AC-2/AC-5 页面与类型接线", () => {
  const governance = readSource("pages/Governance.tsx");
  assert.match(governance, /MCP 桥接治理/, "治理页应有 MCP 桥接治理区域");
  assert.match(governance, /mcp-policy|mcpPolicy|mcp_policy/, "治理页应读取/保存 MCP 策略");
  assert.match(governance, /mcp_credential/, "治理页应管理 MCP 凭证");
  assert.match(governance, /PlanApplyDialog/, "治理页凭证写操作走统一确认框");

  const usage = readSource("lib/usage.ts");
  assert.match(usage, /mcp_tool_calls/, "用量事件类型应包含 MCP 工具调用次数");
  assert.match(usage, /mcp_rounds/, "用量事件类型应包含 MCP 轮数");
  assert.match(usage, /mcp_calls/, "用量事件按请求明细类型应包含 mcp_calls");

  const gateway = readSource("lib/gateway.ts");
  assert.match(gateway, /mcp_circuits|mcp_circuits\?/, "熔断快照类型应包含 mcp_circuits");

  const format = readSource("components/app/changeFormat.ts");
  assert.match(format, /mcp_credential\.set/, "变更确认框应有 MCP 凭证设置标签");
  assert.match(format, /mcp_credential\.remove/, "变更确认框应有 MCP 凭证删除标签");
});
