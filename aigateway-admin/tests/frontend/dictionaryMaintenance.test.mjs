import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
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

// 议题 #90：应用 / 工具归属字典维护。页面与对话两线文案与操作形状守卫。
const ADMIN_ROOT = fileURLToPath(new URL("../..", import.meta.url));
const SRC_ROOT = join(ADMIN_ROOT, "src");

function readSrc(path) {
  const full = join(SRC_ROOT, path);
  assert.equal(existsSync(full), true, `缺少前端源文件 src/${path}`);
  return readFileSync(full, "utf8");
}

test("AC-2 对话归属字典表单缺省类型为 application 且标题与 ops 一致", async () => {
  const upsert = await buildChatFormOutcome("plan_dictionary_upsert", { id: "payment-ui", name: "支付页" });
  assert.equal(upsert.type, "pending");
  assert.deepEqual(upsert.ops, [
    { op: "dictionary.upsert", kind: "application", id: "payment-ui", name: "支付页", enabled: true },
  ]);
  assert.equal(upsert.title, "对话表单：新建 / 修改归属字典 application/payment-ui");
  assert.ok(!upsert.title.includes("project"), "缺省类型不得再写 project");

  const tool = await buildChatFormOutcome("plan_dictionary_upsert", {
    kind: "tool",
    id: "codex-cli",
    name: "命令行工具",
    enabled: "false",
  });
  assert.equal(tool.type, "pending");
  assert.deepEqual(tool.ops, [
    { op: "dictionary.upsert", kind: "tool", id: "codex-cli", name: "命令行工具", enabled: false },
  ]);
  assert.equal(tool.title, "对话表单：新建 / 修改归属字典 tool/codex-cli");

  const disable = await buildChatFormOutcome("plan_dictionary_disable", { id: "payment-ui" });
  assert.deepEqual(disable, {
    type: "pending",
    title: "对话表单：停用归属字典 application/payment-ui",
    ops: [{ op: "dictionary.disable", kind: "application", id: "payment-ui" }],
  });
  assert.ok(!disable.title.includes("project"), "停用缺省类型不得再写 project");

  const disableTool = await buildChatFormOutcome("plan_dictionary_disable", { kind: "tool", id: "codex-cli" });
  assert.equal(disableTool.type, "pending");
  assert.deepEqual(disableTool.ops, [{ op: "dictionary.disable", kind: "tool", id: "codex-cli" }]);
  assert.equal(disableTool.title, "对话表单：停用归属字典 tool/codex-cli");

  assert.deepEqual(await buildChatFormOutcome("plan_dictionary_upsert", {}), {
    type: "notice",
    text: "要给归属字典条目编号",
  });
});

test("AC-2 页面与对话归属字典写操作共用同一变更文档形状", async () => {
  const sheet = readSrc("components/app/DictionaryFormSheet.tsx");
  assert.ok(
    sheet.includes('const op: Record<string, unknown> = { op: "dictionary.upsert", kind, id: entryId, enabled: enabled === "1" };'),
    "页面新建 / 编辑应产出 dictionary.upsert 与 kind/id/enabled"
  );
  const page = readSrc("pages/Dictionary.tsx");
  assert.ok(page.includes('op: "dictionary.upsert"'));
  assert.ok(page.includes('op: "dictionary.disable"'));
  const chatUpsert = await buildChatFormOutcome("plan_dictionary_upsert", { kind: "application", id: "payment-ui" });
  assert.equal(chatUpsert.type, "pending");
  const op = chatUpsert.ops[0];
  assert.deepEqual(Object.keys(op).sort(), ["enabled", "id", "kind", "op"]);
  assert.equal(op.op, "dictionary.upsert");
});

test("AC-1 归属字典页写入口按 identity.write 显示且只呈现应用与工具", () => {
  const page = readSrc("pages/Dictionary.tsx");
  assert.match(page, /const canWrite = can\("identity\.write"\);/);
  assert.ok(page.includes("{canWrite ? ("), "新建 / 编辑 / 停用入口必须按 identity.write 显示");
  assert.ok(page.includes("不物理删除"), "页面应写明不物理删除");
  const withoutNegated = page.replaceAll("不物理删除", "");
  assert.ok(!withoutNegated.includes("删除"), "归属字典页不得有删除入口");
  assert.ok(!page.includes("project"), "页面不得再把 project 列为字典类型");

  const lib = readSrc("lib/dictionary.ts");
  assert.match(lib, /export const DICTIONARY_KINDS: DictionaryKind\[\] = \["application", "tool"\];/);
  assert.match(lib, /application:\s*"应用"/);
  assert.match(lib, /tool:\s*"工具"/);
  assert.ok(!lib.includes("project"), "前端类型标签映射不得包含 project");
  assert.ok(!lib.includes("项目"), "前端类型标签不得出现项目");

  const sheet = readSrc("components/app/DictionaryFormSheet.tsx");
  assert.ok(sheet.includes("const ENTRY_ID_RE = /^[A-Za-z0-9._/:-]{1,64}$/;"));
  assert.ok(sheet.includes("const MAX_NAME_CHARS = 64;"));
  assert.ok(sheet.includes("名称最长 "), "超长名称必须有前端字段错误提示");
  assert.ok(!sheet.replaceAll("不物理删除", "").includes("删除"), "表单不得提供删除操作");
});

test("AC-3 变更说明停用提示只呈现应用与工具，不再写默认项目", () => {
  const diff = readSrc("components/app/ChangeDiff.tsx");
  assert.ok(!diff.includes("默认项目"), "归属字典停用说明不得再写默认项目");
  assert.match(diff, /停用条目只影响后续新签发密钥的默认应用\s*[/／]\s*工具引用校验/);
  assert.ok(diff.includes("归属字典条目"), "归属字典变更说明区块不应丢失");
});
