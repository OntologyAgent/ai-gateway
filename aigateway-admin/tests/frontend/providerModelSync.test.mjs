import test from "node:test";
import assert from "node:assert/strict";
import {
  buildModelSyncOps,
  buildModelSyncTitle,
  defaultModelSyncSelection,
  modelSyncConflictText,
  modelSyncErrorText,
} from "../../src/lib/providerModelSync.ts";

function result() {
  return {
    ok: true,
    provider_id: "deepseek",
    preset_id: "deepseek",
    preset_name: "DeepSeek",
    protocols: ["anthropic_messages", "openai_chat"],
    remote_count: 3,
    existing_count: 1,
    new_count: 2,
    local_only_count: 0,
    remote_models: [],
    existing_models: [],
    new_models: [
      {
        id: "deepseek-flash",
        name: "",
        client: "deepseek-flash",
        upstream: "deepseek-flash",
        selectable: true,
        lines: [
          {
            endpoint_id: "deepseek-deepseek-flash-anthropic",
            native_format: "anthropic_messages",
            base_url: "https://api.deepseek.com/anthropic",
            conflict: false,
            conflict_reason: null,
            op: { op: "endpoint.upsert", id: "deepseek-deepseek-flash-anthropic", priority: 100 },
          },
          {
            endpoint_id: "deepseek-deepseek-flash-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: false,
            conflict_reason: null,
            op: { op: "endpoint.upsert", id: "deepseek-deepseek-flash-chat", priority: 99 },
          },
        ],
      },
      {
        id: "deepseek-blocked",
        name: "",
        client: "deepseek-blocked",
        upstream: "deepseek-blocked",
        selectable: false,
        lines: [
          {
            endpoint_id: "deepseek-deepseek-blocked-chat",
            native_format: "openai_chat",
            base_url: "https://api.deepseek.com",
            conflict: true,
            conflict_reason: "endpoint_id_exists",
          },
        ],
      },
    ],
    local_only_models: [],
    sampled_at: "2026-12-22T00:00:00Z",
  };
}

test("默认勾选只包含可新增的模型，应用时只展开勾选模型的线路", () => {
  const data = result();
  const selected = defaultModelSyncSelection(data);
  assert.deepEqual([...selected], ["deepseek-flash"]);
  const ops = buildModelSyncOps(data, selected);
  assert.equal(ops.length, 2);
  assert.deepEqual(ops.map((op) => op.id), ["deepseek-deepseek-flash-anthropic", "deepseek-deepseek-flash-chat"]);
  assert.equal(buildModelSyncOps(data, new Set(["deepseek-blocked"])).length, 0);
  assert.equal(buildModelSyncTitle("DeepSeek", ops), "同步 DeepSeek 的模型清单（2 条线路）");
  assert.equal(buildModelSyncTitle("DeepSeek", []), "同步 DeepSeek 的模型清单");
});

test("错误文案与冲突提示覆盖稳定错误码", () => {
  assert.equal(modelSyncErrorText({ error: "models_http_error", status: 401 }), "模型列表接口返回 HTTP 401");
  assert.equal(modelSyncErrorText({ error: "credential_unavailable" }), "密钥不可用：确认密钥已入库，且网关总钥匙配置正确");
  assert.equal(modelSyncErrorText({ error: "custom_error", detail: "细节" }), "细节");
  assert.equal(modelSyncErrorText({ error: "unknown" }, 502), "unknown");
  assert.equal(modelSyncErrorText(null, 503), "检测失败（HTTP 503）");
  assert.equal(modelSyncConflictText("endpoint_id_exists"), "生成的线路编号已存在");
  assert.equal(modelSyncConflictText("base_url_missing"), "模板缺这个协议的默认地址");
  assert.equal(modelSyncConflictText(null), "有冲突");
});
