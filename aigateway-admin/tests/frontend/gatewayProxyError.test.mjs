import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { gatewayProxyError, gatewayReloadErrorText } from "../../src/lib/gatewayErrors.ts";

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const AUTH_FAILED_DETAIL = "网关管理令牌错误：网关拒绝了管理面配置的令牌";

test("网关代理错误分类：只有 401 是会话失效，网关管理令牌错误不触发登出", () => {
  assert.equal(gatewayProxyError(200, {}), null);
  assert.deepEqual(gatewayProxyError(401, {}), { kind: "unauthorized", detail: "会话已失效，请重新登录" });
  assert.deepEqual(gatewayProxyError(503, { error: "gateway_auth_failed" }), {
    kind: "gateway_auth_failed",
    detail: AUTH_FAILED_DETAIL,
  });
  assert.deepEqual(gatewayProxyError(503, { error: "admin_token_not_configured" }), {
    kind: "disabled",
    detail: "管理面未配置网关令牌",
  });
  assert.deepEqual(gatewayProxyError(404, { error: "admin_surface_disabled" }), {
    kind: "disabled",
    detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）",
  });
  assert.deepEqual(gatewayProxyError(404, { error: "registry_not_configured" }), {
    kind: "disabled",
    detail: "网关未配置登记库",
  });
  assert.deepEqual(gatewayProxyError(404, { error: "gateway_invalid_json" }, "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 或登记库未配置）"), {
    kind: "disabled",
    detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 或登记库未配置）",
  });
  assert.deepEqual(gatewayProxyError(404, {}), {
    kind: "disabled",
    detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）",
  });
  assert.deepEqual(gatewayProxyError(502, { error: "gateway_unreachable", detail: "ConnectError" }), {
    kind: "unreachable",
    detail: "网关不可达（ConnectError）",
  });
  assert.deepEqual(gatewayProxyError(502, { error: "gateway_invalid_json", status: 502 }), {
    kind: "unreachable",
    detail: "网关返回格式不对（HTTP 502）",
  });
  assert.deepEqual(gatewayProxyError(502, {}), { kind: "unreachable", detail: "网关不可达（connect failed）" });
  assert.deepEqual(gatewayProxyError(418, {}), { kind: "unreachable", detail: "HTTP 418" });
});

test("重载失败文案覆盖网关管理令牌错误、管理接口未开启与网关不可达", () => {
  assert.equal(gatewayReloadErrorText(503, { error: "gateway_auth_failed" }), AUTH_FAILED_DETAIL);
  assert.equal(gatewayReloadErrorText(404, { error: "admin_surface_disabled" }), "网关管理接口未开启");
  assert.equal(gatewayReloadErrorText(503, { error: "admin_token_not_configured" }), "管理面未配置网关令牌");
  assert.equal(gatewayReloadErrorText(404, { error: "registry_not_configured" }), "网关未配置登记库");
  assert.equal(gatewayReloadErrorText(502, { error: "gateway_unreachable", detail: "ConnectError" }), "网关不可达（ConnectError）");
  assert.equal(gatewayReloadErrorText(502, { detail: "gateway_unreachable: ReadTimeout" }), "网关不可达（ReadTimeout）");
  assert.equal(gatewayReloadErrorText(500, {}), "HTTP 500");
  assert.equal(gatewayReloadErrorText(400, { reason: "重载被拒绝" }), "重载被拒绝");
});

test("重载失败文案优先用中文 reason_text，旧版网关回退英文 reason", () => {
  const reason = "GATEWAY_REGISTRY_SQLITE_PATH has an endpoint d1 whose base_url must be https";
  const reasonText = "接入点 d1 的地址必须是 https（只有本机回环地址允许 http）";
  assert.equal(gatewayReloadErrorText(500, { reason, reason_text: reasonText }), reasonText);
  assert.equal(gatewayReloadErrorText(500, { error: "registry_reload_failed", reason_text: reasonText }), reasonText);
  assert.equal(gatewayReloadErrorText(500, { reason }), reason);
  assert.equal(gatewayReloadErrorText(500, { reason: "" , reason_text: reasonText }), reasonText);
});

test("旧前端收到清空确认 409 时显示中文原因，不静默清空", () => {
  const reasonText =
    "这次重载会把启用接入点从 2 个变成 0 个，所有模型请求会退到单上游兜底。需在请求里带 confirm_empty_endpoints=true 确认，网关仍在用旧快照。";
  const body = {
    error: "empty_endpoints_confirmation_required",
    reason: "endpoints_would_be_empty",
    reason_text: reasonText,
    kept_endpoint_count: 2,
    kept_content_hash: "abc",
    next_endpoint_count: 0,
  };
  assert.equal(gatewayReloadErrorText(409, body), reasonText);
  assert.equal(gatewayReloadErrorText(409, { ...body, reason_text: "" }), "endpoints_would_be_empty");
});

test("网关代理请求只在 unauthorized 分类时触发登出", () => {
  const gateway = readFileSync(join(sourceRoot, "lib/gateway.ts"), "utf8");
  assert.match(gateway, /gatewayProxyError/);
  assert.match(gateway, /function notifyUnauthorized\(error: GatewayProxyError \| null\): void \{[\s\S]*?if \(error\?\.kind === "unauthorized"\) window\.dispatchEvent\(new Event\("agw:unauthorized"\)\);/);
  assert.doesNotMatch(gateway, /res\.status === 401/);
  const panel = readFileSync(join(sourceRoot, "components/app/GatewayStatusPanel.tsx"), "utf8");
  assert.match(panel, /gateway_auth_failed: "令牌错误"/);
  assert.match(panel, /unauthorized: "会话失效"/);
});
