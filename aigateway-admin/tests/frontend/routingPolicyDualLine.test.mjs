import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, statSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks } from "node:module";

// 议题 #78：路由策略集中配置与双线读写。前端改动以纯函数（ops 生成、握手）与源码接线断言验证，
// React 渲染与页面截图由人工验收步骤覆盖；服务端字段校验/计划/应用由后端测试覆盖。
registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const { pendingReason } = await import("../../src/lib/pendingNotice.ts");

const SRC_ROOT = fileURLToPath(new URL("../../src/", import.meta.url));

function readSource(relativePath) {
  const full = join(SRC_ROOT, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 src/${relativePath}`);
  return readFileSync(full, "utf8");
}

function resolveImport(specifier, fromFile) {
  let base;
  if (specifier.startsWith("@/")) base = join(SRC_ROOT, specifier.slice(2));
  else if (specifier.startsWith(".")) base = resolve(dirname(fromFile), specifier);
  else return null;
  const candidates = [base, base + ".ts", base + ".tsx", join(base, "index.ts"), join(base, "index.tsx")];
  return candidates.find((candidate) => existsSync(candidate) && statSync(candidate).isFile()) ?? null;
}

function importSpecifiers(text) {
  const found = new Set();
  for (const pattern of [
    /(?:from|import)\s+["']([^"']+)["']/g,
    /import\s*\(\s*["']([^"']+)["']\s*\)/g,
  ]) {
    for (const match of text.matchAll(pattern)) found.add(match[1]);
  }
  return [...found];
}

function reachableFiles(entryRelativePath) {
  const entry = join(SRC_ROOT, entryRelativePath);
  assert.equal(existsSync(entry), true, `缺少前端源文件 ${entryRelativePath}`);
  const seen = new Map();
  const visit = (file) => {
    if (seen.has(file)) return;
    const text = readFileSync(file, "utf8");
    seen.set(file, text);
    for (const specifier of importSpecifiers(text)) {
      const target = resolveImport(specifier, file);
      if (target) visit(target);
    }
  };
  visit(entry);
  return seen;
}

function reaches(files, pattern) {
  const re = pattern instanceof RegExp ? new RegExp(pattern.source, pattern.flags.replace("g", "")) : null;
  for (const text of files.values()) {
    if (re ? re.test(text) : text.includes(pattern)) return true;
  }
  return false;
}

function blockStarting(source, marker, label) {
  const start = source.indexOf(marker);
  assert.ok(start >= 0, `找不到片段起点：${label ?? marker}`);
  const open = source.indexOf("{", start);
  assert.ok(open > start, `片段缺少花括号：${label ?? marker}`);
  let depth = 1;
  let cursor = open + 1;
  while (cursor < source.length && depth > 0) {
    const ch = source[cursor];
    if (ch === "{") depth += 1;
    else if (ch === "}") depth -= 1;
    cursor += 1;
  }
  assert.equal(depth, 0, `片段花括号不配对：${label ?? marker}`);
  return source.slice(start, cursor);
}

const ROUTING_VALUES = {
  failover_enabled: "false",
  allow_cross_provider: "false",
  candidate_order: "e2,e1",
  connect_timeout_ms: "1234",
  headers_timeout_ms: "2345",
  max_retries: "3",
  failure_threshold: "7",
  open_cooldown_ms: "888",
  half_open_successes: "4",
  half_open_permits: "2",
};

function parseSettingOps(outcome) {
  assert.equal(outcome.type, "pending", JSON.stringify(outcome));
  const keys = outcome.ops.map((op) => op.key ?? op.op);
  assert.deepEqual(keys, ["routing.policy", "upstream.timing", "circuit.policy"], "应只生成三条 setting.upsert");
  for (const op of outcome.ops) {
    assert.equal(op.op, "setting.upsert");
    assert.equal(typeof op.value, "string", "设置值是 JSON 文本");
  }
  return {
    routing: JSON.parse(outcome.ops[0].value),
    timing: JSON.parse(outcome.ops[1].value),
    circuit: JSON.parse(outcome.ops[2].value),
  };
}

// ─── AC-1 / AC-3：共用 ops 生成与对话表单处理 ──────────────────────────────

test("AC-1/AC-3 对话 routing_policy_update 产出三条 setting.upsert 且无静默默认回退", async () => {
  const outcome = await buildChatFormOutcome("plan_routing_policy_update", ROUTING_VALUES);
  assert.match(String(outcome.title ?? ""), /路由/, "确认卡标题应说明是路由策略");
  const parsed = parseSettingOps(outcome);
  assert.deepEqual(parsed.routing, {
    failover_enabled: false,
    allow_cross_provider: false,
    candidate_order: ["e2", "e1"],
  });
  assert.deepEqual(parsed.timing, { connect_timeout_ms: 1234, headers_timeout_ms: 2345, max_retries: 3 });
  assert.deepEqual(parsed.circuit, {
    failure_threshold: 7,
    open_cooldown_ms: 888,
    half_open_successes: 4,
    half_open_permits: 2,
  });

  // 候选顺序去空白、允许为空
  const trimmed = parseSettingOps(
    await buildChatFormOutcome("plan_routing_policy_update", { ...ROUTING_VALUES, candidate_order: " e1 , e2 " }),
  );
  assert.deepEqual(trimmed.routing.candidate_order, ["e1", "e2"]);
  const emptyOrder = parseSettingOps(
    await buildChatFormOutcome("plan_routing_policy_update", { ...ROUTING_VALUES, candidate_order: "" }),
  );
  assert.deepEqual(emptyOrder.routing.candidate_order, []);

  // 非法枚举、非数字、缺失数值不得静默回退成默认值
  for (const overrides of [
    { failover_enabled: "yes" },
    { failover_enabled: "1" },
    { allow_cross_provider: "1" },
    { connect_timeout_ms: "abc" },
    { connect_timeout_ms: "" },
    { headers_timeout_ms: "1.5" },
    { max_retries: "-1" },
    { open_cooldown_ms: "" },
  ]) {
    const bad = await buildChatFormOutcome("plan_routing_policy_update", { ...ROUTING_VALUES, ...overrides });
    assert.equal(bad.type, "notice", JSON.stringify({ overrides, bad }));
    assert.ok(String(bad.text ?? "").length > 0, "非法输入应给出中文提示");
  }
  const { headers_timeout_ms: _omit, ...missingField } = ROUTING_VALUES;
  const missing = await buildChatFormOutcome("plan_routing_policy_update", missingField);
  assert.equal(missing.type, "notice", "缺少数值字段不得静默回退默认值");
});

test("AC-1 页面路由表单提交前调服务端校验、去静默默认回退并携带 form 进统一确认卡", () => {
  const governance = readSource("pages/Governance.tsx");
  const reachable = reachableFiles("pages/Governance.tsx");
  assert.equal(reaches(reachable, "/api/forms/validate"), true, "治理页应经共享客户端调用 POST /api/forms/validate");
  assert.equal(reaches(reachable, /\/api\/forms\/(?!validate)/), true, "治理页应从 GET /api/forms/{kind} 取字段规格");
  assert.match(
    governance,
    /fetchFormSpec\s*\(\s*["']routing_policy_update["']/,
    "治理页应按 routing_policy_update 读取字段标签、枚举与帮助",
  );
  assert.match(
    governance,
    /validateForm\s*\(\s*["']routing_policy_update["']/,
    "治理页提交前应按 routing_policy_update 调服务端校验",
  );
  assert.match(governance, /formErrorMap\s*\(/, "服务端 422 字段错误应映射到对应字段");

  const submit = blockStarting(governance, "const submitRouting", "submitRouting");
  assert.match(submit, /routing_policy_update/, "提交应按 routing_policy_update 校验");
  assert.ok(!submit.includes("numOrUndefined"), "路由提交不得再用 numOrUndefined 静默回退");
  assert.ok(!/\?\?\s*\d/.test(submit), "路由提交不得用 ?? 数字默认值静默回退");
  assert.ok(!submit.includes("JSON.stringify"), "路由策略 ops 应由页面与对话共用的生成函数产出，不在页面各拼 JSON");
  assert.match(submit, /form\s*:/, "待确认计划应携带 form:{kind, values}");
  assert.match(submit, /setPending\s*\(/, "校验通过后进入既有待确认流程");

  const dialogStart = governance.indexOf("<Dialog open={routingOpen}");
  assert.ok(dialogStart >= 0, "治理页应有路由策略编辑对话框");
  const dialogEnd = governance.indexOf("</Dialog>", dialogStart);
  assert.ok(dialogEnd > dialogStart, "路由策略对话框应闭合");
  const dialog = governance.slice(dialogStart, dialogEnd + "</Dialog>".length);
  assert.match(
    dialog,
    /routingErrors|routingFieldErrors|role="alert"|aria-invalid|error=/,
    "字段级错误应显示在路由策略对话框对应字段下，且校验失败不关闭对话框",
  );
  assert.match(governance, /type Pending\s*=\s*\{[\s\S]*?\bform\b/, "页面待确认结构应支持携带 form");
  const applyDialogStart = governance.indexOf("<PlanApplyDialog");
  assert.ok(applyDialogStart >= 0, "治理页应走统一确认框");
  const applyDialog = governance.slice(applyDialogStart, governance.indexOf("/>", applyDialogStart) + 2);
  assert.match(applyDialog, /\bform=\{pending\?\.form/, "页面确认框应收到 form 声明");
  for (const marker of ["/src/lib/chat.ts", "/src/components/app/AgentPanel.tsx"]) {
    assert.equal(
      [...reachable.keys()].some((file) => file.endsWith(marker)),
      false,
      `治理页不应依赖对话通道：${marker}`,
    );
  }
});

test("AC-1 页面与对话共用同一路由策略 ops 生成函数", () => {
  const govFiles = reachableFiles("pages/Governance.tsx");
  const chatFiles = reachableFiles("lib/chatFormOps.ts");
  const shared = [...govFiles.keys()].filter((file) => chatFiles.has(file));
  const builders = shared.filter((file) => {
    const text = govFiles.get(file) ?? "";
    return text.includes("routing.policy") && text.includes("upstream.timing") && text.includes("circuit.policy");
  });
  assert.ok(builders.length > 0, "页面与对话应共用同一路由策略 ops 生成模块（含三条 setting 键）");
  const builder = govFiles.get(builders[0]);
  assert.match(builder, /setting\.upsert/, "共用生成函数应产出 setting.upsert 三条操作");
});

// ─── AC-2：待重载类别与历史守卫 ─────────────────────────────────────────────

test("AC-2 待重载原因识别 routing / timing / circuit 三个类别且保留通用句", () => {
  const reason = pendingReason(["routing", "timing", "circuit"]);
  for (const label of ["选路策略", "超时重试", "熔断阈值"]) {
    assert.match(reason, new RegExp(label), `待重载原因应显示类别「${label}」: ${reason}`);
  }
  assert.equal(pendingReason([]), "库里的配置有改动，网关还在用启动或上次重载时读进来的快照");
});
