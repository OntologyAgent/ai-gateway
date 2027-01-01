import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { registerHooks, stripTypeScriptTypes } from "node:module";
import { fileURLToPath } from "node:url";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #145：密钥预算限额配置与生效（密钥作用域增量与密钥侧验收）。
// 共享配额契约（美元表单、旧字段拒绝、/governance 美元化、org 实时）以 #140 主文档验证，本文件保留 key 相关验证。
const { buildChatFormOutcome } = await import("../../src/lib/chatFormOps.ts");
const {
  buildQuotaUpsertOp,
  emptyQuotaDraft,
  quotaAmountInput,
  quotaPolicyToDraft,
} = await import("../../src/lib/quotaForm.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const readSource = (relativePath) => {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};
const readServerFile = (relativePath) => {
  const full = join(sourceRoot, "..", "server", relativePath);
  assert.equal(existsSync(full), true, `缺少服务端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
};

// changeFormat.ts 依赖 TSX 组件与 import.meta.env；纯函数测试剥掉 import 后用桩加载。
const changeFormatSource = readSource("components/app/changeFormat.ts")
  .replace(/^import .*from "@\/lib\/endpoints";$/m, "const modalityLabel = {}; const protocolLabel = {};")
  .replace(/^import .*from "@\/components\/app\/ProviderLogo";$/m, "const logoGlyphLabel = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/keys";$/m, "const orgKindLabel = {}; const subjectKindLabel = {};")
  .replace(/^import .*from "@\/lib\/dictionary";$/m, "const dictionaryKindText = (value) => String(value);")
  .replace(/^import .*from "@\/lib\/time";$/m, "const utcStamp = (value) => String(value);");
const changeFormatModule = await import(
  "data:text/javascript;base64," +
    Buffer.from(stripTypeScriptTypes(changeFormatSource, { mode: "strip" })).toString("base64")
);
const { fieldLabel, formatValue } = changeFormatModule;

const deps = {
  fetchSubscriptionTemplates: async () => ({ templates: [] }),
  fetchBillingPlans: async () => ({ plans: [] }),
};

const KEY_POLICY = {
  scope_kind: "key",
  scope_id: "k-full",
  period: "month",
  max_amount_micros: 5_000_000,
  max_tokens: 100_000,
  max_requests: 100,
  rpm: 10,
  tpm: 100,
  concurrency: 2,
  limit_mode: "hard",
  overage_action: "reject",
  reason: "原始密钥预算-145",
  usage: { requests: 0, tokens: 0, spent_micros: 0, unpriced_tokens: 0 },
  used_percent: null,
};

const PREFILL_VALUES = {
  scope_kind: "key",
  scope_id: "k-full",
  period: "month",
  max_requests: "100",
  max_tokens: "100000",
  max_amount: "5",
  rpm: "10",
  tpm: "100",
  concurrency: "2",
  limit_mode: "hard",
  overage_action: "reject",
  reason: "原始密钥预算-145",
};

test("AC-1 密钥配额美元金额：6 位小数、0.00 零值口径与非法拒绝", () => {
  // 微单位 → 美元文本边界
  assert.equal(quotaAmountInput(null), "");
  assert.equal(quotaAmountInput(0), "0");
  assert.equal(quotaAmountInput(-1), "-1");
  assert.equal(quotaAmountInput(1), "0.000001");
  assert.equal(quotaAmountInput(100_000), "0.1");
  assert.equal(quotaAmountInput(12_500_000), "12.5");
  assert.equal(quotaAmountInput(1_234_567_891), "1234.567891", "最多 6 位小数并去尾零");

  const draft = { ...emptyQuotaDraft(), period: "month", limitMode: "hard", overageAction: "reject" };
  for (const [text, micros] of [
    ["", undefined],
    ["   ", undefined],
    ["-1", -1],
    ["0", 0],
    ["0.00", 0],
    ["0.000000", 0],
    ["0.000001", 1],
    ["12.5", 12_500_000],
    [" 1234567.123456 ", 1_234_567_123_456],
    ["9007199254.740991", 9_007_199_254_740_991],
  ]) {
    const result = buildQuotaUpsertOp("key", "k-full", { ...draft, maxAmount: text });
    assert.equal(result.ok, true, `${JSON.stringify(text)}: ${JSON.stringify(result)}`);
    if (micros === undefined) {
      assert.equal("max_amount_micros" in result.op, false, "留空继承不出现在 op");
    } else {
      assert.equal(result.op.max_amount_micros, micros, `${text} 精确换算为整数微美元`);
    }
  }

  for (const bad of ["1.0000001", "-2", "-0.5", "abc", "1e3", "1,000", ".5", "12.", "+1", "9007199254.740992"]) {
    const result = buildQuotaUpsertOp("key", "k-full", { ...draft, maxAmount: bad });
    assert.equal(result.ok, false, `${bad} 应被拒绝`);
    assert.ok(result.errors.maxAmount && result.errors.maxAmount.length > 0, bad);
    assert.match(result.errors.maxAmount, /金额/, `${bad}: 可读原因要点名金额`);
  }
  const tooPrecise = buildQuotaUpsertOp("key", "k-full", { ...draft, maxAmount: "1.0000001" });
  assert.match(tooPrecise.errors.maxAmount, /6 位小数|美元/);

  assert.equal(buildQuotaUpsertOp("key", "k-full", { ...draft, maxRequests: "-2" }).ok, false);
  assert.equal(buildQuotaUpsertOp("key", "k-full", { ...draft, maxRequests: "1.5" }).ok, false);
  assert.equal(buildQuotaUpsertOp("key", "k-full", { ...draft, rpm: "abc" }).ok, false);
  assert.equal(buildQuotaUpsertOp("key", "k-full", { ...draft, concurrency: "-2" }).ok, false);
  assert.equal(buildQuotaUpsertOp("key", "k-full", { ...draft, reason: "r".repeat(257) }).ok, false);
});

test("AC-2 密钥配额预填现有策略全部字段、清空字段回继承与移除用 quota_remove", async () => {
  const draft = quotaPolicyToDraft(KEY_POLICY, "key", "k-full");
  assert.deepEqual(
    draft,
    {
      period: "month",
      maxRequests: "100",
      maxTokens: "100000",
      maxAmount: "5",
      rpm: "10",
      tpm: "100",
      concurrency: "2",
      limitMode: "hard",
      overageAction: "reject",
      reason: "原始密钥预算-145",
    },
    "预填与页面 quotaPolicyToDraft 同口径，金额按美元文本回填",
  );
  for (const [micros, expected] of [[1, "0.000001"], [-1, "-1"], [0, "0"], [null, ""]]) {
    const next = quotaPolicyToDraft({ ...KEY_POLICY, max_amount_micros: micros }, "key", "k-full");
    assert.equal(next.maxAmount, expected, String(micros));
  }
  assert.equal(quotaPolicyToDraft(null, "key", "k-new").maxAmount, "", "无现有策略金额留空");

  // 修改只改填入字段；清空字段回继承（op 不带该字段）
  const cleared = buildQuotaUpsertOp("key", "k-full", { ...draft, maxTokens: "", maxAmount: "", rpm: "", reason: "只改请求上限" });
  assert.equal(cleared.ok, true, JSON.stringify(cleared));
  assert.deepEqual(
    cleared.op,
    {
      op: "quota.upsert",
      scope_kind: "key",
      scope_id: "k-full",
      period: "month",
      max_requests: 100,
      tpm: 100,
      concurrency: 2,
      limit_mode: "hard",
      overage_action: "reject",
      reason: "只改请求上限",
    },
    "未填/清空的字段不出现在 op，改配额不会清空其他限额",
  );

  // 移除是独立的 quota.remove op，复用键范围
  const removed = await buildChatFormOutcome(
    "plan_quota_remove",
    { scope_kind: "key", scope_id: "k-full" },
    {},
    deps,
  );
  assert.equal(removed.type, "pending", JSON.stringify(removed));
  assert.deepEqual(removed.ops[0], { op: "quota.remove", scope_kind: "key", scope_id: "k-full" });
});

test("AC-2 密钥对话配额只认 max_amount 美元：整数换算、旧字段显式拒绝与空值放行", async () => {
  const pageDraft = {
    ...emptyQuotaDraft(),
    period: "month",
    maxRequests: "100",
    maxTokens: "100000",
    maxAmount: "5",
    rpm: "10",
    tpm: "100",
    concurrency: "2",
    limitMode: "hard",
    overageAction: "reject",
    reason: "原始密钥预算-145",
  };
  const pageOp = buildQuotaUpsertOp("key", "k-full", pageDraft);
  assert.equal(pageOp.ok, true, JSON.stringify(pageOp));
  const chat = await buildChatFormOutcome("plan_quota_upsert", PREFILL_VALUES, {}, deps);
  assert.equal(chat.type, "pending", JSON.stringify(chat));
  assert.deepEqual(chat.ops[0], pageOp.op, "对话与页面密钥配额产出同一 quota.upsert 操作");
  assert.equal(chat.ops[0].max_amount_micros, 5_000_000, "op 仍提交整数 max_amount_micros");
  assert.equal("max_amount" in chat.ops[0], false, "op 不带美元文本字段");
  assert.equal(chat.ops[0].scope_kind, "key");

  for (const [text, micros] of [
    ["0.000001", 1],
    ["0.1", 100_000],
    ["1.234567", 1_234_567],
    ["12.5", 12_500_000],
    ["0", 0],
    ["0.00", 0],
    ["0.000000", 0],
    ["-1", -1],
    ["9007199254.740991", 9_007_199_254_740_991],
  ]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", max_amount: text },
      {},
      deps,
    );
    assert.equal(result.type, "pending", `${text}: ${JSON.stringify(result)}`);
    assert.equal(result.ops[0].max_amount_micros, micros, text);
  }
  for (const blank of ["", null, undefined]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", max_amount: blank },
      {},
      deps,
    );
    assert.equal(result.type, "pending", `blank ${String(blank)}: ${JSON.stringify(result)}`);
    assert.equal("max_amount_micros" in result.ops[0], false, "金额留空不出现在 op");
  }

  for (const bad of ["1.0000001", "-2", "-0.5", "abc", "1e3", "1,000", ".5", "12.", "+1", "9007199254.740992"]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", max_amount: bad },
      {},
      deps,
    );
    assert.equal(result.type, "notice", `${bad}: ${JSON.stringify(result)}`);
    assert.ok(result.text.length > 0, bad);
    assert.match(result.text, /金额/, bad);
  }

  // 非空旧字段 max_amount_micros：单独 / 为 0 / 与 max_amount 同时出现，一律显式拒绝且原因可读
  for (const legacy of [
    { max_amount_micros: "5000000" },
    { max_amount_micros: "0" },
    { max_amount_micros: 0 },
    { max_amount_micros: "5000000", max_amount: "5" },
    { max_amount_micros: 0, max_amount: "0" },
  ]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", ...legacy },
      {},
      deps,
    );
    assert.equal(result.type, "notice", `非空旧字段必须拒绝：${JSON.stringify(legacy)} -> ${JSON.stringify(result)}`);
    assert.match(result.text, /max_amount_micros/);
    assert.match(result.text, /max_amount/);
  }
  // 旧字段空串/null 视为未带：放行且不参与金额换算
  for (const legacy of [{ max_amount_micros: "" }, { max_amount_micros: null }]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", max_amount: "5", ...legacy },
      {},
      deps,
    );
    assert.equal(result.type, "pending", JSON.stringify(result));
    assert.equal(result.ops[0].max_amount_micros, 5_000_000);
  }
  for (const legacy of [{ max_amount_micros: "" }, { max_amount_micros: null }]) {
    const result = await buildChatFormOutcome(
      "plan_quota_upsert",
      { scope_kind: "key", scope_id: "k-full", period: "month", ...legacy },
      {},
      deps,
    );
    assert.equal(result.type, "pending", JSON.stringify(result));
    assert.equal("max_amount_micros" in result.ops[0], false);
  }

  // 修改不改其他限额；清空字段回继承
  const modified = await buildChatFormOutcome(
    "plan_quota_upsert",
    { ...PREFILL_VALUES, max_requests: "120", max_tokens: "" },
    {},
    deps,
  );
  assert.equal(modified.type, "pending", JSON.stringify(modified));
  assert.equal(modified.ops[0].max_requests, 120);
  assert.equal(modified.ops[0].max_amount_micros, 5_000_000, "未改金额保持原值");
  assert.equal(modified.ops[0].concurrency, 2, "未改并发保持原值");
  assert.equal(modified.ops[0].reason, "原始密钥预算-145");
  assert.equal("max_tokens" in modified.ops[0], false, "清空令牌上限回继承（不出现在 op）");

  const removed = await buildChatFormOutcome(
    "plan_quota_remove",
    { scope_kind: "key", scope_id: "k-full" },
    {},
    deps,
  );
  assert.equal(removed.type, "pending", JSON.stringify(removed));
  assert.deepEqual(removed.ops[0], { op: "quota.remove", scope_kind: "key", scope_id: "k-full" });
});

test("AC-2 A2UI 配额表金额美元并追加已用与百分比列（后端渲染源码接线）", () => {
  const a2ui = readServerFile("chat/a2ui.py");
  const start = a2ui.indexOf('if name == "list_quotas":');
  assert.ok(start >= 0, "a2ui.py 应有 list_quotas 渲染分支");
  const end = a2ui.indexOf('if name == "list_alerts":', start);
  const block = a2ui.slice(start, end > start ? end : start + 2500);
  for (const marker of ["配额策略", "金额上限", "已用", "百分比", "模式"]) {
    assert.ok(block.includes(marker), `A2UI 配额表应包含 ${marker}`);
  }
  assert.doesNotMatch(block, /_limit\(item\.get\("max_amount_micros"\)\)/, "金额上限不得再按微单位原样展示");
  assert.match(block, /1_000_000|\$|美元|format|usd|USD/, "A2UI 金额上限应换算为美元展示");
  assert.match(block, /used_percent/, "百分比列只取既有 used_percent 字段");
  assert.match(block, /usage|_used|used_/, "已用列只取既有 usage 字段");

  const surface = readSource("components/app/a2ui/A2uiSurface.tsx");
  assert.match(surface, /columns\.map\(/, "前端 A2UI 表格按列渲染，不写死配额列数");
});

test("AC-1 密钥列表配额摘要一次读取 /api/quotas、美元展示与读取失败不阻塞", () => {
  const keys = readSource("pages/Keys.tsx");
  assert.match(keys, /import \{[^}]*fetchQuotas[^}]*\} from "@\/lib\/v12"/, "列表复用 /api/quotas 读取");
  const initialFetch =
    /useEffect\(\(\)\s*=>\s*\{[\s\S]{0,900}?fetchQuotas\s*\(/.test(keys) ||
    /useCallback\(\(\)\s*=>\s*\{[\s\S]{0,1200}?fetchQuotas\s*\(/.test(keys) ||
    /useEffect\(\(\)\s*=>\s*\{[\s\S]{0,900}?loadQuotas/.test(keys);
  assert.ok(initialFetch, "列表加载时应读取一次 /api/quotas 摘要，而不是只在点击配额时逐行请求");

  const mapStart = keys.indexOf("rows.map(");
  const mapEnd = keys.indexOf("</TableBody>", mapStart);
  assert.ok(mapStart >= 0 && mapEnd > mapStart, "应能定位密钥行渲染区域");
  assert.equal(
    /fetchQuotas\s*\(/.test(keys.slice(mapStart, mapEnd)),
    false,
    "列表不在逐行渲染中请求 /api/quotas（一次读取按密钥建索引）",
  );

  assert.match(keys, /未配置配额/, "未配置配额的密钥行显示「未配置配额」");
  assert.match(keys, /formatMicrosAmount/, "列表摘要金额复用统一美元格式化函数");
  assert.match(keys, /from "@\/lib\/money"/, "金额格式化来自 lib/money");
  assert.match(keys, /formatMicrosAmount\([^)\n]*(max_amount_micros|spent_micros)[^)\n]*"USD"[^)\n]*\)|formatMicrosAmount\([^)\n]*(max_amount_micros|spent_micros)[^)\n]*USD[^)\n]*\)/, "限额与已用金额按美元展示");
  assert.doesNotMatch(keys, /quotaLimitText\(\s*[^)]*max_amount_micros\s*\)/, "金额上限不得直接展示微单位原值");
  assert.match(keys, /scope_kind\s*===\s*["']key["']|scope_kind\s*==\s*["']key["']/, "摘要按 key 作用域索引策略");

  assert.match(keys, /配额读不了/, "读取失败沿用列表上方提示");
  assert.match(keys, /fetchQuotas[\s\S]{0,600}?setQuotaError/, "读取失败写入 quotaError");
  assert.doesNotMatch(keys, /setQuotaError[\s\S]{0,120}setError\(/, "配额读取失败不得阻塞密钥列表错误态");
  assert.doesNotMatch(keys, /quotaError\s*\?\s*\(\s*<TableState/, "配额读取失败不以整页错误替代密钥列表");
});

test("AC-1 AC-4 密钥配额写入不误清空其他密钥字段（页面与对话只产出 quota 操作）", async () => {
  const opResult = buildQuotaUpsertOp("key", "k-full", {
    ...emptyQuotaDraft(),
    maxRequests: "100",
    maxAmount: "5",
    reason: "只改配额",
  });
  assert.equal(opResult.ok, true, JSON.stringify(opResult));
  assert.deepEqual(
    Object.keys(opResult.op).sort(),
    ["limit_mode", "max_amount_micros", "op", "overage_action", "period", "max_requests", "reason", "scope_id", "scope_kind"].sort(),
    "页面配额只产出 quota.upsert 字段，不带密钥归属/别名/备注/到期/可用模型/默认归属",
  );
  for (const keyField of ["key_alias", "note", "expires_at", "allowed_models", "default_project_id", "default_application_id", "default_tool_id", "user_id", "team_id", "organization_id"]) {
    assert.equal(keyField in opResult.op, false, `不得在配额 op 中携带 ${keyField}`);
    assert.equal(opResult.op.op.startsWith("key."), false, "不得生成 key.* 操作");
  }
  const chat = await buildChatFormOutcome(
    "plan_quota_upsert",
    { scope_kind: "key", scope_id: "k-full", period: "month", max_amount: "5", max_requests: "100", reason: "只改配额" },
    {},
    deps,
  );
  assert.equal(chat.type, "pending", JSON.stringify(chat));
  assert.equal(chat.ops.length, 1);
  assert.equal(chat.ops[0].op, "quota.upsert");
  for (const keyField of ["key_alias", "note", "expires_at", "allowed_models", "default_project_id", "default_application_id", "default_tool_id"]) {
    assert.equal(keyField in chat.ops[0], false, `对话配额 op 不应携带 ${keyField}`);
  }

  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  assert.match(sheet, /buildQuotaUpsertOp\(currentScope\.kind, currentScope\.id, draft\)/, "页面配额表单只产出 quota.upsert 操作");
  assert.doesNotMatch(sheet, /op:\s*["']key\./, "配额表单不得生成 key.* 操作");
  const card = readSource("components/app/EntityQuotaCard.tsx");
  assert.match(card, /op:\s*"quota\.remove",\s*scope_kind:\s*policy\.scope_kind,\s*scope_id:\s*policy\.scope_id/, "移除只产出 quota.remove 操作");
  assert.doesNotMatch(card, /op:\s*["']key\./, "配额卡不得生成 key.* 操作");

  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(detail, /EntityQuotaCard/, "详情配额卡独立渲染");
  assert.match(detail, /canWrite=\{canQuota\}/, "详情配额卡写权限只按 quota.write");
  assert.match(detail, /KeyEditSheet/, "密钥编辑走独立表单，不与配额写入混在一起");
  assert.match(detail, /const canWrite = can\("key\.write"\)/);
  assert.match(detail, /const canQuota = can\("quota\.write"\)/);
});

test("AC-4 密钥列表与详情入口按 quota.write 与 key.write 分权且批量栏随 key.write 隐藏", () => {
  const keys = readSource("pages/Keys.tsx");
  assert.match(keys, /const canWrite = can\("key\.write"\)/);
  assert.match(keys, /const canQuotaWrite = can\("quota\.write"\)/);
  assert.doesNotMatch(keys, /!\s*canWrite\s*\?\s*null/, "操作列不得整格只按 key.write 门控（成本管理员看不到配额入口）");
  assert.match(keys, /canWrite\s*\|\|\s*canQuotaWrite|canQuotaWrite\s*\|\|\s*canWrite/, "操作列有 key.write 或 quota.write 之一即渲染");

  const cellStart = keys.indexOf('<TableCell className="sticky right-0');
  const cellEnd = keys.indexOf("</TableCell>", cellStart);
  assert.ok(cellStart >= 0 && cellEnd > cellStart, "应能定位操作列");
  const actionCell = keys.slice(cellStart, cellEnd);
  assert.match(actionCell, /canQuotaWrite\s*(\?|&&)[\s\S]{0,120}?<Button[\s\S]{0,500}?配额\s*<\/Button>/, "配额入口只按 quota.write 显示");
  for (const label of ["模型", "轮换", "吊销", "确认吊销"]) {
    const match = new RegExp(`>\\s*${label}\\s*</Button>`).exec(actionCell);
    assert.ok(match, `操作列应有 ${label} 按钮`);
    const before = actionCell.slice(0, match.index);
    assert.match(before.slice(-1500), /(?<![!])canWrite\s*[?&]{1,2}/, `${label} 入口只按 key.write 显示`);
  }

  const allHead = keys.indexOf('aria-label="全选密钥"');
  assert.ok(allHead >= 0, "应有全选复选框");
  assert.match(keys.slice(Math.max(0, allHead - 600), allHead), /canWrite/, "无 key.write 时隐藏批量选择框");
  const rowCheck = keys.indexOf('aria-label={"选择密钥 "');
  assert.ok(rowCheck >= 0, "应有行选择复选框");
  assert.match(keys.slice(Math.max(0, rowCheck - 600), rowCheck), /canWrite/, "无 key.write 时隐藏行选择框");
  const batch = keys.indexOf("<BatchActionBar");
  assert.ok(batch >= 0, "应有批量操作栏");
  assert.match(keys.slice(Math.max(0, batch - 1500), batch), /canWrite/, "无 key.write 时隐藏批量吊销栏");
  assert.match(keys, /批量吊销/, "保留有 key.write 时的批量吊销入口");

  const detail = readSource("pages/KeyDetail.tsx");
  assert.match(detail, /\{canWrite \? \(/, "详情密钥编辑类写入口按 key.write 门控");
  assert.match(detail, /canWrite=\{canQuota\}/, "详情配额卡写入口按 quota.write 门控");
});

test("AC-1 AC-4 /governance 与变更记录按美元展示并拦截非法金额、配额表单说明区分实时作用域", () => {
  assert.equal(fieldLabel("max_amount_micros", "quota.upsert"), "金额上限（美元）");
  assert.equal(formatValue("max_amount_micros", 5_000_000, "quota.upsert"), "$5");
  assert.equal(formatValue("max_amount_micros", 1, "quota.upsert"), "$0.000001");
  assert.equal(formatValue("max_amount_micros", 1_250_000, "quota.upsert"), "$1.25");

  const sheet = readSource("components/app/QuotaFormSheet.tsx");
  const sheetText = sheet.replace(/\s+/g, "");
  assert.match(sheetText, /组织.{0,12}密钥|密钥.{0,12}组织/, "配额表单说明点名组织与密钥作用域");
  assert.match(sheetText, /不需要重载|免重载|立即生效/, "组织/密钥配额确认后立即生效、不需要重载");
  assert.match(sheetText, /自动重载|仍需重载/, "其他作用域确认后由系统自动重载");
  assert.doesNotMatch(sheetText, /生效需要网关重载（确认后会自动重载）/, "不得保留旧的统一重载说明");
  assert.match(sheetText, /金额上限（美元）/, "金额输入按美元");

  const gov = readSource("pages/Governance.tsx");
  assert.match(gov, /金额上限（美元）/, "通用配额页金额输入改美元");
  assert.doesNotMatch(gov, /金额上限（1e-6）/, "通用配额页不得保留微单位标签");
  assert.match(gov, /from "@\/lib\/quotaForm"/, "通用配额页复用配额纯函数");
  assert.match(gov, /buildQuotaUpsertOp/, "通用配额页提交前走同一美元校验与换算");
  assert.match(gov, /quotaPolicyToDraft/, "通用配额页编辑预填与页面表单同一映射");
  assert.match(gov, /formatMicrosAmount\([\s\S]{0,80}max_amount_micros[\s\S]{0,40}"USD"/, "表格金额上限按美元展示");
  assert.match(gov, /formatMicrosAmount\([\s\S]{0,80}spent_micros[\s\S]{0,40}"USD"/, "表格已用金额按美元展示");
  assert.doesNotMatch(gov, /formatNumber\(row\.max_amount_micros\)/, "不得直接显示微单位金额上限");
  assert.doesNotMatch(gov, /for \(const field of \["max_amount_micros"/, "提交循环不得再把 max_amount_micros 当普通整数截断");

  const dialog = readSource("components/app/PlanApplyDialog.tsx");
  assert.match(dialog, /report\.reload_required/, "确认卡重载行取计划返回的 reload_required");
  assert.match(dialog, /"不需要重载"/, "reload_required=false 时确认卡显示不需要重载");
});
