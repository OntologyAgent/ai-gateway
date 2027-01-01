import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #98：密钥默认归属（项目 / 应用 / 工具）的页面展示、两线帮助文案与旧库失败关闭。
// 前端组件不在此进程渲染：源码接线断言 + 服务端表单规格同源断言；页面行为由 verify-app 人工验收步骤覆盖。
const adminRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const sourceRoot = join(adminRoot, "src");
const readSource = (...parts) => {
  const full = join(adminRoot, ...parts);
  assert.equal(existsSync(full), true, `缺少文件 ${parts.join("/")}`);
  return readFileSync(full, "utf8");
};
const readSrc = (...parts) => readSource("src", ...parts);

function pythonFormBlock(source, kind, nextKind) {
  const start = source.indexOf(`"${kind}": {`);
  const end = source.indexOf(`"${nextKind}": {`, start + 1);
  assert.ok(start >= 0 && end > start, `config_forms.py 缺少 ${kind} 表单定义`);
  return source.slice(start, end);
}

function fieldSpecSlab(block, name) {
  const starts = [...block.matchAll(/_field\(\s*"([a-z_]+)"/g)];
  const index = starts.findIndex((match) => match[1] === name);
  assert.ok(index >= 0, `缺少字段定义 ${name}`);
  const start = starts[index].index;
  const end = index + 1 < starts.length ? starts[index + 1].index : block.length;
  return block.slice(start, end);
}

function formFieldChunk(source, id) {
  const idPos = source.indexOf(`id="${id}"`);
  assert.ok(idPos >= 0, `缺少字段 id="${id}"`);
  const start = source.lastIndexOf("<FormField", idPos);
  const end = source.indexOf("</FormField>", idPos);
  assert.ok(start >= 0 && end > start, `无法截取 FormField ${id}`);
  return source.slice(start, end);
}

function walkFiles(dir, out = []) {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) walkFiles(full, out);
    else if (/\.(tsx?|mjs|js|py|md)$/.test(entry.name)) out.push(full);
  }
  return out;
}

const keyForm = readSrc("components", "app", "KeyFormSheet.tsx");
const keyRotate = readSrc("components", "app", "KeyRotateSheet.tsx");
const keyDetail = readSrc("pages", "KeyDetail.tsx");
const configForms = readSource("server", "chat", "forms", "config_forms.py");
const keyCreateBlock = pythonFormBlock(configForms, "key_create", "key_revoke");
const keyRotateBlock = pythonFormBlock(configForms, "key_rotate", "reload");

test("AC-1 密钥详情页三项默认归属并列展示", () => {
  const dlStart = keyDetail.indexOf("基本信息");
  const dlEnd = keyDetail.indexOf("</dl>", dlStart);
  assert.ok(dlStart >= 0 && dlEnd > dlStart, "密钥详情页应有基本信息区块");
  const basicInfo = keyDetail.slice(dlStart, dlEnd);
  assert.ok(!basicInfo.includes("默认应用 / 工具"), "旧合并栏「默认应用 / 工具」应拆成三项并列");
  for (const [label, field] of [
    ["默认项目", "default_project_id"],
    ["默认应用", "default_application_id"],
    ["默认工具", "default_tool_id"],
  ]) {
    assert.ok(basicInfo.includes(label), `基本信息应并列展示「${label}」`);
    assert.ok(basicInfo.includes(field), `基本信息应读取 key.${field}`);
  }
});

test("AC-1 key_create 帮助文案单一来源并写明不可原地修改、轮换重签与校验口径", () => {
  for (const name of ["project_id", "application_id", "tool_id"]) {
    const slab = fieldSpecSlab(keyCreateBlock, name);
    const match = slab.match(/help_text="([^"]+)"/);
    assert.ok(match, `${name} 应补 help_text（经既有 help 属性下发对话与页面）`);
    const help = match[1];
    assert.ok(help.includes("不可原地修改"), `${name} 帮助文案应写明不可原地修改：${help}`);
    assert.ok(
      help.includes("轮换重签") || help.includes("重新签发"),
      `${name} 帮助文案应写明更换归属需轮换重签：${help}`,
    );
    assert.ok(!help.includes("稍后可调整"), `${name} 不得承诺稍后可调整：${help}`);
  }
  const projectHelp = fieldSpecSlab(keyCreateBlock, "project_id").match(/help_text="([^"]+)"/)[1];
  for (const phrase of ["团队成员", "团队服务账号", "projects", "不走归属字典"]) {
    assert.ok(projectHelp.includes(phrase), `项目帮助文案应写明「${phrase}」：${projectHelp}`);
  }
  for (const name of ["application_id", "tool_id"]) {
    const help = fieldSpecSlab(keyCreateBlock, name).match(/help_text="([^"]+)"/)[1];
    for (const phrase of ["存在", "同租户", "启用"]) {
      assert.ok(help.includes(phrase), `${name} 帮助文案应写明「${phrase}」：${help}`);
    }
    const propMatch = keyCreateBlock.match(
      new RegExp(`"${name}":\\s*\\{[^}]*"description":\\s*"([^"]*)"`),
    );
    assert.ok(propMatch, `${name} 属性描述应存在`);
    for (const phrase of ["同租户", "启用"]) {
      assert.ok(propMatch[1].includes(phrase), `${name} 属性描述应写明「${phrase}」：${propMatch[1]}`);
    }
  }

  // 页面复用同一份规格帮助文本，不在页面另写第二份默认归属帮助文案。
  assert.ok(!keyForm.includes("归属字典表齐全时"), "页面旧口径「归属字典表齐全时」应清除");
  assert.ok(!keyForm.includes("字典表齐全时同样校验"), "页面旧口径「字典表齐全时同样校验」应清除");
  assert.ok(!keyForm.includes("稍后可调整"), "页面不得承诺稍后可调整");
  assert.match(keyForm, /\.help\b/, "页面帮助应取自表单规格的 help 属性");
  for (const [id, field] of [
    ["key-project", "project_id"],
    ["key-application", "application_id"],
    ["key-tool", "tool_id"],
  ]) {
    const chunk = formFieldChunk(keyForm, id);
    assert.match(
      chunk,
      new RegExp(`help=\\{[^}]*(?:[Hh]elp\\w*|specField)\\(\\s*["']${field}["']`),
      `${id} 帮助应复用表单规格中 ${field} 的 help 文本`,
    );
  }
});

test("AC-1 轮换文案写明页面只继承、对话可改，两线都不支持原地修改", () => {
  const rotateComment = keyRotate.slice(0, keyRotate.indexOf("export function KeyRotateSheet"));
  assert.ok(rotateComment.includes("继承"), "轮换注释应说明继承默认归属");
  assert.ok(rotateComment.includes("应用") && rotateComment.includes("工具"), "轮换注释应补齐继承默认应用与工具");
  assert.ok(keyRotate.includes("继承旧密钥默认归属"), "轮换弹窗说明应写明新密钥继承旧密钥默认归属");
  assert.ok(keyRotate.includes("重新签发"), "轮换弹窗说明应写明要更换默认归属请重新签发");
  for (const name of ["project_id", "application_id", "tool_id"]) {
    const slab = fieldSpecSlab(keyRotateBlock, name);
    const match = slab.match(/help_text="([^"]+)"/);
    assert.ok(match, `key_rotate ${name} 应补 help_text`);
    const help = match[1];
    assert.ok(help.includes("预填自旧密钥"), `key_rotate ${name} 应写明预填自旧密钥：${help}`);
    assert.ok(help.includes("可改") && help.includes("默认归属"), `key_rotate ${name} 应写明可改新密钥默认归属：${help}`);
  }
});

test("AC-4 页面旧身份模型库隐藏默认归属输入且失败关闭", () => {
  assert.ok(
    keyForm.includes("身份库还没有迁移到新的用户 / 团队 / 项目模型"),
    "旧库应保留迁移提示",
  );
  assert.match(keyForm, /disabled=\{[^}]*newModel !== true/, "旧库提交按钮保持禁用");
  assert.match(keyForm, /Object\.keys\(next\)\.length === 0 && newModel === true/, "旧库不产出 key.create 操作");

  const branchStart = keyForm.indexOf("newModel === true ?");
  const branchEnd = keyForm.indexOf(") : newModel === null ?", branchStart);
  assert.ok(branchStart >= 0 && branchEnd > branchStart, "签发表单应有 newModel === true 分支");
  const guardedByNewModel = (index) => {
    if (index >= branchStart && index < branchEnd) return true;
    // 也允许在分支外单独以 newModel === true 条件包住字段（旧库不渲染）。
    return keyForm.slice(Math.max(0, index - 260), index).includes("newModel === true");
  };
  for (const id of ["key-project", "key-application", "key-tool"]) {
    const positions = [];
    let cursor = keyForm.indexOf(`id="${id}"`);
    while (cursor >= 0) {
      positions.push(cursor);
      cursor = keyForm.indexOf(`id="${id}"`, cursor + 1);
    }
    assert.ok(positions.length > 0, `新身份模型分支应渲染 ${id}`);
    assert.ok(
      positions.every(guardedByNewModel),
      `旧库分支不得渲染默认归属输入 ${id}（只能在 newModel === true 时渲染）`,
    );
  }
});

test("AC-4 旧口径文案已从页面、对话表单与说明文档清除", () => {
  const forbidden = [
    "稍后可调整",
    "归属字典表齐全时",
    "字典表齐全时同样校验",
    "项目按字典校验",
    "默认项目/应用/工具均按字典校验",
  ];
  const files = [
    ...walkFiles(sourceRoot),
    ...walkFiles(join(adminRoot, "server", "chat")),
    join(adminRoot, "..", "README.md"),
  ].filter((file) => existsSync(file));
  for (const file of files) {
    const text = readFileSync(file, "utf8");
    for (const phrase of forbidden) {
      assert.ok(!text.includes(phrase), `${file} 仍含过时口径「${phrase}」`);
    }
  }
});


test("AC-4 旧身份模型库 /keys 页错误态展示可读迁移提示、禁用签发且不渲染默认归属输入", () => {
  const keysPage = readSrc("pages", "Keys.tsx");
  const identityLib = readSrc("lib", "identity.ts");
  // 共享映射：旧身份模型库错误码有可读标题与处理说明（含 admin migrate --keys）
  assert.match(
    identityLib,
    /identity_model_not_ready:\s*\[\s*"身份模型尚未迁移",\s*"身份库缺少新身份模型表或列，先运行 admin migrate --keys <path> 补齐。"/,
    "identityErrorText 应为 identity_model_not_ready 提供可读迁移提示",
  );
  assert.match(keysPage, /import\s*\{[^}]*identityErrorText[^}]*\}\s*from\s*"@\/lib\/identity"/);
  assert.match(
    keysPage,
    /STORE_ERRORS\[error\.code\]\s*\?\?\s*identityErrorText\(error\.code\)/,
    "/keys 错误态须先查 STORE_ERRORS 再复用 identityErrorText，不直接显示原始错误码",
  );
  assert.match(keysPage, /title=\{storeError \? storeError\[0\]/);
  assert.match(keysPage, /description=\{storeError \? storeError\[1\]/);
  assert.equal(/title=\{error\}/.test(keysPage), false, "错误态标题不得直接使用原始错误码");
  // 错误态下签发入口保持禁用（无提交路径）
  assert.match(
    keysPage,
    /disabled=\{loading \|\| error !== null\}[\s\S]{0,80}签发服务账号/,
    "错误态下签发服务账号按钮保持 disabled",
  );
  assert.match(
    keysPage,
    /disabled=\{loading \|\| error !== null\}[\s\S]{0,200}签发 Key/,
    "错误态下签发 Key 按钮保持 disabled",
  );
  // 页面不渲染默认归属输入（由 KeyFormSheet 新模型分支控制；错误态不打开表单）
  for (const id of ["key-project", "key-application", "key-tool"]) {
    assert.equal(keysPage.includes(`id="${id}"`), false, `/keys 页不应直接渲染默认归属输入 ${id}`);
  }
});
