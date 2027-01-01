import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #136：用户目录/详情错误文案映射、失败关闭与无写权限隐藏写入口。
// 测试方案：docs/test/136-内部用户目录与详情.md
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const identity = await import("../../src/lib/identity.ts");

function assertCanWriteGated(source, marker, label) {
  const index = source.indexOf(marker);
  assert.ok(index >= 0, `未找到 ${label}`);
  const derived = /const\s+(\w+)\s*=\s*canWrite\b/.exec(source);
  const gate = derived ? `(?:canWrite|${derived[1]})` : "canWrite";
  const before = source.slice(Math.max(0, index - 500), index);
  assert.match(
    before,
    new RegExp(`${gate}\\s*(?:\\?|&&)`),
    `${label} 必须在 canWrite 条件内渲染`,
  );
}

test("AC-2/AC-4 身份接口错误码映射为可读中文", () => {
  assert.equal(
    typeof identity.identityErrorText,
    "function",
    "lib/identity.ts 需导出共享错误文案映射 identityErrorText(code)",
  );

  const mapped = (code) => {
    const value = identity.identityErrorText(code);
    assert.ok(Array.isArray(value) && value.length === 2, `${code} 映射应为 [标题, 怎么办]`);
    const [title, description] = value;
    assert.equal(typeof title, "string", `${code} 标题应为字符串`);
    assert.equal(typeof description, "string", `${code} 描述应为字符串`);
    assert.ok(title.length > 0 && description.length > 0, `${code} 文案不能为空`);
    assert.notEqual(title, code, `${code} 不能原样展示错误码`);
    assert.notEqual(description, code, `${code} 不能原样展示错误码`);
    return title + " " + description;
  };

  const notConfigured = mapped("keys_store_not_configured");
  assert.match(notConfigured, /GATEWAY_KEYS_SQLITE_PATH/, "未配置需提示配置身份库路径");
  assert.ok(notConfigured.includes("配置") || notConfigured.includes("身份库"), notConfigured);

  const unreadable = mapped("keys_unreadable");
  assert.ok(unreadable.includes("读"), unreadable);
  assert.ok(unreadable.includes("文件") || unreadable.includes("权限"), unreadable);

  const notReady = mapped("identity_model_not_ready");
  assert.ok(notReady.includes("admin migrate --keys"), notReady);
  assert.ok(notReady.includes("表") || notReady.includes("列"), notReady);

  const notFound = mapped("user_not_found");
  assert.ok(notFound.includes("未找到"), notFound);
  assert.ok(
    notFound.includes("无权") || notFound.includes("权限") || notFound.includes("不可见"),
    notFound,
  );

  assert.equal(identity.identityErrorText("some_unknown_code"), null);
  assert.equal(identity.identityErrorText(""), null);
  assert.equal(identity.identityErrorText(undefined), null);
});

test("AC-2/AC-4 getJson 错误携带 code 与 detail 并保留 message 语义", async () => {
  const originalFetch = globalThis.fetch;
  const stubFetch = (status, body) => {
    globalThis.fetch = async () =>
      new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      });
  };
  try {
    stubFetch(503, { error: "keys_store_not_configured" });
    await assert.rejects(
      identity.fetchUsers({}),
      (error) => {
        assert.equal(error.code, "keys_store_not_configured");
        assert.equal(typeof error.message, "string");
        assert.ok(error.message.length > 0);
        return true;
      },
    );

    const detailText = "身份库还没有新身份模型表/列（缺：users），先运行 admin migrate --keys <path> 补齐";
    stubFetch(503, { error: "identity_model_not_ready", detail: detailText });
    await assert.rejects(
      identity.fetchUserDetail("u-a1"),
      (error) => {
        assert.equal(error.code, "identity_model_not_ready");
        assert.equal(error.detail, detailText);
        assert.equal(error.message, detailText, "message 保留 detail 优先的既有语义");
        return true;
      },
    );

    stubFetch(404, { error: "user_not_found" });
    await assert.rejects(
      identity.fetchUserDetail("ghost"),
      (error) => {
        assert.equal(error.code, "user_not_found");
        assert.equal(typeof error.message, "string");
        assert.ok(error.message.length > 0);
        return true;
      },
    );

    stubFetch(500, { detail: "身份库读不了" });
    await assert.rejects(
      identity.fetchUsers({}),
      (error) => {
        assert.equal(error.message, "身份库读不了");
        assert.equal(error.code, undefined);
        return true;
      },
    );
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("AC-2/AC-4 用户目录与详情错误态使用共享映射且不渲染空数据", () => {
  const users = readSource("pages/Users.tsx");
  assert.ok(/identityErrorText/.test(users), "Users.tsx 需调用共享错误文案映射");
  assert.ok(/identityErrorText\([^)]*code/i.test(users), "Users.tsx 需按错误 code 映射文案");
  const usersError = users.indexOf('kind="error"');
  const usersEmpty = users.indexOf('kind="empty"');
  assert.ok(usersError >= 0, "Users.tsx 错误态需走 TableState error");
  assert.ok(usersError < usersEmpty, "错误态必须先于空态，不渲染空列表");
  const usersErrorSnippet = users.slice(usersError, usersError + 700);
  assert.match(usersErrorSnippet, /title=\{/, "错误态标题需由映射给出");
  assert.match(usersErrorSnippet, /description=\{/, "错误态描述需由映射给出");

  const detail = readSource("pages/UserDetail.tsx");
  assert.ok(/identityErrorText/.test(detail), "UserDetail.tsx 需调用共享错误文案映射");
  assert.ok(/identityErrorText\([^)]*code/i.test(detail), "UserDetail.tsx 需按错误 code 映射文案");
  assert.ok(
    /if\s*\(\s*error\s*\|\|\s*!data\s*\)\s*return\s*\(\s*<TableState\s+kind="error"/.test(detail),
    "详情页出错时必须直接返回 TableState 错误态，不渲染空详情",
  );
  const detailErrorSnippet = detail.slice(detail.indexOf('kind="error"'), detail.indexOf('kind="error"') + 800);
  assert.match(detailErrorSnippet, /title=\{/, "详情错误态标题需由映射给出");
  assert.match(detailErrorSnippet, /description=\{/, "详情错误态描述需由映射给出");
});

test("AC-3 无 user.write 时用户列表隐藏勾选列与批量操作条", () => {
  const users = readSource("pages/Users.tsx");
  assert.ok(/const canWrite = can\("user\.write"\)/.test(users), "写权限来自 user.write");
  assertCanWriteGated(users, "<BatchActionBar", "批量操作条");
  assertCanWriteGated(users, 'aria-label="全选用户"', "表头全选复选框");
  assertCanWriteGated(users, 'aria-label={"选择用户 " + user.id}', "行选择复选框");
  const checkboxCount = users.split('type="checkbox"').length - 1;
  assert.ok(checkboxCount >= 2, "仍保留表头与行内选择复选框");
});

test("AC-3 用户详情写按钮按 user.write 门控且错误态不渲染详情", () => {
  const detail = readSource("pages/UserDetail.tsx");
  assert.ok(/const canWriteUser = can\("user\.write"\)/.test(detail), "写权限来自 user.write");
  const gateStart = detail.indexOf("canWriteUser ?");
  assert.ok(gateStart >= 0, "详情写按钮需按 canWriteUser 门控");
  const gateEnd = detail.indexOf(") : null}", gateStart);
  assert.ok(gateEnd > gateStart, "详情写按钮门控块需完整闭合");
  const gatedBlock = detail.slice(gateStart, gateEnd);
  for (const label of ["编辑用户", "停用", "删除"]) {
    assert.ok(gatedBlock.includes(label), `写按钮「${label}」必须在 canWriteUser 门控块内`);
  }
  const errorReturn = detail.indexOf('kind="error"');
  const firstDataUse = detail.indexOf("data.organizations");
  assert.ok(errorReturn >= 0 && firstDataUse > errorReturn, "错误态先于详情区块渲染");
});
