import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  KNOWN_COMPONENTS,
  MAX_COLUMN_DEPTH,
  applyA2ui,
  buildA2uiTree,
  emptySurface,
} from "../../src/lib/a2ui.ts";

test("服务端组件目录与前端 KNOWN_COMPONENTS 一致", () => {
  const source = readFileSync(new URL("../../server/chat/a2ui.py", import.meta.url), "utf8");
  const match = source.match(/^COMPONENTS\s*=\s*\(([^)]*)\)/m);
  assert.ok(match, "server/chat/a2ui.py 缺少 COMPONENTS 定义");
  const serverComponents = [...match[1].matchAll(/"([^"]+)"/g)].map((item) => item[1]);
  assert.deepEqual([...KNOWN_COMPONENTS], serverComponents);
  assert.ok(KNOWN_COMPONENTS.includes("TextField"));
  assert.ok(KNOWN_COMPONENTS.includes("Column"));
});

test("applyA2ui：createSurface / updateComponents / updateDataModel / 未知消息", () => {
  let state = applyA2ui(emptySurface, {
    createSurface: {
      surfaceId: "s1",
      components: [
        { id: "root", component: "Column", children: ["a", "b"] },
        { id: "a", component: "Text", text: "你好" },
        { id: "b", component: "Table", columns: ["x"], rows: [["1"]] },
      ],
    },
  });
  assert.equal(state.surfaceId, "s1");
  assert.deepEqual(Object.keys(state.components).sort(), ["a", "b", "root"]);

  state = applyA2ui(state, {
    updateComponents: { components: [{ id: "c", component: "TextField", label: "过滤", value: "x" }] },
  });
  assert.equal(state.components.c.component, "TextField");

  state = applyA2ui(state, { updateDataModel: { value: { q: "abc" } } });
  assert.equal(state.data.q, "abc");

  const before = state;
  assert.equal(applyA2ui(state, { deleteSurface: { surfaceId: "s1" } }), before);
});

test("buildA2uiTree：展开嵌套 Column 并跳过未知组件与环", () => {
  const state = applyA2ui(emptySurface, {
    createSurface: {
      surfaceId: "s1",
      components: [
        { id: "root", component: "Column", children: ["title", "inner", "missing", "evil"] },
        { id: "title", component: "Text", text: "摘要" },
        { id: "inner", component: "Column", children: ["field", "root"] },
        { id: "field", component: "TextField", label: "名称", value: "v" },
        { id: "evil", component: "Script", src: "x" },
      ],
    },
  });
  const tree = buildA2uiTree(state);
  assert.equal(tree.id, "root");
  assert.deepEqual(tree.children.map((node) => node.id), ["title", "inner"]);
  const inner = tree.children[1];
  assert.equal(inner.item.component, "Column");
  // 环 root 被跳过（不会无限递归），TextField 保留
  assert.deepEqual(inner.children.map((node) => node.id), ["field"]);
  assert.equal(inner.children[0].item.component, "TextField");
});

test("buildA2uiTree：超过最大深度时截断", () => {
  const components = { root: { id: "root", component: "Column", children: ["c1"] } };
  for (let i = 1; i <= MAX_COLUMN_DEPTH + 4; i += 1) {
    components["c" + i] = { id: "c" + i, component: "Column", children: ["c" + (i + 1)] };
  }
  let node = buildA2uiTree({ surfaceId: "s", components, data: {} });
  let depth = 0;
  while (node && node.children.length > 0) {
    node = node.children[0];
    depth += 1;
  }
  assert.equal(depth, MAX_COLUMN_DEPTH);
  assert.equal(node.children.length, 0);
});
