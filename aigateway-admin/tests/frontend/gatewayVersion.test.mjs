import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { VERSION_REFRESH_MS, commitNote, gatewayVersionError, startVersionPolling } from "../../src/lib/gatewayVersion.ts";

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

test("构建提交提示覆盖 unknown、dirty 与正常提交", () => {
  assert.deepEqual(commitNote("unknown").warn, true);
  assert.match(commitNote("unknown").hint ?? "", /GATEWAY_BUILD_COMMIT/);
  assert.equal(commitNote("abc123-dirty").warn, true);
  assert.match(commitNote("abc123-dirty").hint ?? "", /未提交/);
  assert.deepEqual(commitNote("abc123"), { warn: false });
});

test("网关版本错误映射覆盖 401、404、503、502 与其它状态", () => {
  assert.equal(gatewayVersionError(200, {}), null);
  assert.deepEqual(gatewayVersionError(401, {}), { kind: "unauthorized", detail: "会话已失效，请重新登录" });
  assert.deepEqual(gatewayVersionError(404, {}), {
    kind: "disabled",
    detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）",
  });
  assert.deepEqual(gatewayVersionError(503, { error: "admin_token_not_configured" }), { kind: "disabled", detail: "管理面未配置网关令牌" });
  assert.deepEqual(gatewayVersionError(502, { detail: "ConnectError" }), {
    kind: "unreachable",
    detail: "网关不可达（ConnectError）",
  });
  assert.deepEqual(gatewayVersionError(502, {}), { kind: "unreachable", detail: "网关不可达（connect failed）" });
  assert.deepEqual(gatewayVersionError(418, {}), { kind: "unreachable", detail: "HTTP 418" });
});

test("版本轮询按 30 秒调度并返回清理函数", () => {
  const calls = [];
  const stop = startVersionPolling(
    () => {},
    (fn, ms) => {
      calls.push({ fn, ms });
      return 7;
    },
    (id) => calls.push({ cancel: id }),
  );
  assert.equal(VERSION_REFRESH_MS, 30_000);
  assert.equal(calls[0].ms, 30_000);
  assert.equal(typeof calls[0].fn, "function");
  stop();
  assert.deepEqual(calls[1], { cancel: 7 });
});

test("系统信息页接入共享版本轮询，路由要求 system.read", () => {
  const system = readFileSync(join(sourceRoot, "pages/System.tsx"), "utf8");
  assert.match(system, /startVersionPolling\(load\)/);
  const app = readFileSync(join(sourceRoot, "App.tsx"), "utf8");
  assert.match(app, /path="system" element=\{<RequireAction action="system\.read"><System \/><\/RequireAction>\}/);
});
