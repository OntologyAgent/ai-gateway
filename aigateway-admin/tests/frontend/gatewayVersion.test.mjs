import test from "node:test";
import assert from "node:assert/strict";

import { commitNote, gatewayVersionError } from "../../src/lib/gatewayVersion.ts";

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
  assert.deepEqual(gatewayVersionError(503, {}), { kind: "disabled", detail: "管理面未配置网关令牌" });
  assert.deepEqual(gatewayVersionError(502, { detail: "ConnectError" }), {
    kind: "unreachable",
    detail: "网关不可达（ConnectError）",
  });
  assert.deepEqual(gatewayVersionError(502, {}), { kind: "unreachable", detail: "网关不可达（connect failed）" });
  assert.deepEqual(gatewayVersionError(418, {}), { kind: "unreachable", detail: "HTTP 418" });
});
