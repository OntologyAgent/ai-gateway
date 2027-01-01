import test from "node:test";
import assert from "node:assert/strict";
import { registerHooks } from "node:module";

// 议题 #281：身份链不成立必须失败关闭。
// 数据面端到端（四入口、断链、恢复、启动失败）由 Rust 集成测试覆盖；本文件守管理面对话线
// 不吞字段、不绕过共享校验：服务账号 + Agent（设计确认 A 拒绝）必须原样交共享预览/网关校验。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

test("AC-2 对话 key_create 把服务账号+Agent 原样交共享预览校验拒绝，不吞字段不绕过", async () => {
  for (const flag of ["true", "1"]) {
    const outcome = await buildChatFormOutcome(
      "plan_key_create",
      { team_id: "tm-1", organization_id: "org-1", agent_id: "agent-1", service_account: flag },
      {},
      deps
    );
    assert.equal(outcome.type, "pending", `service_account=${flag} 应原样生成待预览操作，由共享预览拒绝`);
    assert.equal(outcome.ops.length, 1, `service_account=${flag} 只生成一条 key.create`);
    assert.deepEqual(outcome.ops[0], {
      op: "key.create",
      team_id: "tm-1",
      organization_id: "org-1",
      agent_id: "agent-1",
      service_account: true,
    });
    assert.equal("secret" in outcome, false, "预览结果不携带明文");
  }
});
