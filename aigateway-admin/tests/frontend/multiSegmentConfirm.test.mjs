import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #431：两段/多段向导确认卡状态回归（共享确认卡按段重置、多段关闭不静默丢段）。
// 实现未完成时按条失败；源码接线断言不依赖 React DOM 渲染。
const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function readRepo(relativePath) {
  const full = join(repoRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

// ─── 轻量源码定位助手（字符串/模板字面量/括号） ─────────────────────────────

function skipString(source, index) {
  const quote = source[index];
  let i = index + 1;
  while (i < source.length) {
    if (source[i] === "\\") {
      i += 2;
      continue;
    }
    if (source[i] === quote) return i + 1;
    i += 1;
  }
  return source.length;
}

function skipTemplate(source, index) {
  let i = index + 1;
  while (i < source.length) {
    if (source[i] === "\\") {
      i += 2;
      continue;
    }
    if (source[i] === "`") return i + 1;
    if (source[i] === "$" && source[i + 1] === "{") {
      const end = findMatching(source, i + 1, "{", "}");
      i = end < 0 ? source.length : end + 1;
      continue;
    }
    i += 1;
  }
  return source.length;
}

function findMatching(source, start, openChar, closeChar) {
  let depth = 0;
  let i = start;
  while (i < source.length) {
    const ch = source[i];
    if (ch === '"' || ch === "'") {
      i = skipString(source, i);
      continue;
    }
    if (ch === "`") {
      i = skipTemplate(source, i);
      continue;
    }
    if (ch === "/" && source[i + 1] === "/") {
      const nl = source.indexOf("\n", i);
      i = nl < 0 ? source.length : nl + 1;
      continue;
    }
    if (ch === "/" && source[i + 1] === "*") {
      const end = source.indexOf("*/", i + 2);
      i = end < 0 ? source.length : end + 2;
      continue;
    }
    if (ch === openChar) depth += 1;
    else if (ch === closeChar) {
      depth -= 1;
      if (depth === 0) return i;
    }
    i += 1;
  }
  return -1;
}

function findTagEnd(source, start) {
  let i = start + 1;
  let brace = 0;
  while (i < source.length) {
    const ch = source[i];
    if (ch === '"' || ch === "'") {
      i = skipString(source, i);
      continue;
    }
    if (ch === "`") {
      i = skipTemplate(source, i);
      continue;
    }
    if (ch === "{") brace += 1;
    else if (ch === "}") brace -= 1;
    else if (ch === ">" && brace === 0) return i;
    i += 1;
  }
  return -1;
}

function findJsxTag(source, name, label = name) {
  const marker = "<" + name;
  let from = 0;
  let start = -1;
  while (from < source.length) {
    const idx = source.indexOf(marker, from);
    if (idx < 0) break;
    const next = source[idx + marker.length] ?? "";
    if (!/[A-Za-z0-9_$]/.test(next)) {
      start = idx;
      break;
    }
    from = idx + 1;
  }
  assert.ok(start >= 0, `未找到 <${name} 标签（${label}）`);
  const end = findTagEnd(source, start);
  assert.ok(end > start, `<${name} 标签未闭合（${label}）`);
  return source.slice(start, end + 1);
}

function propExpr(tag, name) {
  const re = new RegExp("\\b" + name + "\\s*=\\s*\\{");
  const match = re.exec(tag);
  if (!match) return null;
  const open = tag.indexOf("{", match.index + name.length);
  const close = findMatching(tag, open, "{", "}");
  if (close < 0) return null;
  return tag.slice(open + 1, close).trim();
}

function definitionOf(source, identifier) {
  const re = new RegExp(`(?:const|let|var)\\s+${identifier}\\s*=|function\\s+${identifier}\\b`);
  const match = re.exec(source);
  if (!match) return "";
  const start = match.index;
  const brace = source.indexOf("{", start);
  const semi = source.indexOf(";", start);
  if (brace >= 0 && (semi < 0 || brace < semi)) {
    const close = findMatching(source, brace, "{", "}");
    return close < 0 ? source.slice(start) : source.slice(start, close + 1);
  }
  return source.slice(start, semi < 0 ? Math.min(source.length, start + 800) : semi + 1);
}

function followHandler(source, expression) {
  const text = (expression ?? "").trim();
  if (/^[A-Za-z_$][A-Za-z0-9_$]*$/.test(text)) {
    return definitionOf(source, text) || text;
  }
  return text;
}

function expandDefinitions(source, text, depth = 2, seen = new Set()) {
  if (depth <= 0 || !text) return text;
  let out = text;
  const identifiers = new Set();
  for (const match of text.matchAll(/\b([a-zA-Z_$][A-Za-z0-9_$]*)\s*\(/g)) identifiers.add(match[1]);
  for (const match of text.matchAll(/\bif\s*\(([^)]*)\)/g)) {
    for (const id of match[1].matchAll(/\b([a-zA-Z_$][a-zA-Z0-9_$]*)\b/g)) identifiers.add(id[1]);
  }
  for (const id of identifiers) {
    if (seen.has(id)) continue;
    if (["if", "for", "while", "switch", "return", "function", "typeof", "Boolean", "Number", "String", "Array", "Object"].includes(id)) continue;
    seen.add(id);
    const def = definitionOf(source, id);
    if (!def) continue;
    out += "\n" + expandDefinitions(source, def, depth - 1, seen);
  }
  return out;
}

function compactEval(source) {
  return source.replace(/\s+/g, "");
}

const NON_PROGRESS_SETTERS = new Set([
  "setQueue",
  "setPending",
  "setWizardDrafts",
  "setDraftQueue",
  "setDraftSheetDrafts",
  "setDraftSheetOpen",
  "setCreateOpen",
  "setLoading",
  "setError",
  "setCreateError",
  "setKeyError",
  "setKeyCheck",
  "setKeyChecking",
  "setRemoteState",
  "setSummary",
  "setRun",
]);

function progressStateNames(pageSource, onAppliedExpression) {
  const names = new Set();
  const expanded = expandDefinitions(pageSource, onAppliedExpression, 2, new Set(["load"]));
  for (const text of [onAppliedExpression, expanded]) {
    for (const match of text.matchAll(/\b(set[A-Z][A-Za-z0-9_]*)\s*\(/g)) {
      if (NON_PROGRESS_SETTERS.has(match[1])) continue;
      names.add(match[1].slice(3, 4).toLowerCase() + match[1].slice(4));
    }
  }
  for (const match of pageSource.matchAll(/const\s*\[\s*([A-Za-z0-9_]+)\s*,\s*(set[A-Z][A-Za-z0-9_]*)\s*\]\s*=\s*useState/g)) {
    if (/applied|complet|persist|done|finished|settled|progress|segment|currentApplied|allApplied/i.test(match[1])) names.add(match[1]);
  }
  for (const match of pageSource.matchAll(/\b(?:const|let)\s+([A-Za-z0-9_]*(?:applied|complet|persist|finished|settled|progress|currentSegment)[A-Za-z0-9_]*)\b/gi)) {
    names.add(match[1]);
  }
  for (const name of [...names]) {
    if (/^set[A-Z]/.test(name) || ["load", "persist", "done"].includes(name)) names.delete(name);
  }
  if (names.size === 0) {
    // 允许以队列对象内嵌字段表达进度（如 applied/currentIndex/totalSegments）。
    for (const match of pageSource.matchAll(/\b(applied|appliedCount|appliedSegments|completed|completedCount|completedSegments|persisted|finished|finishedCount|currentIndex|segmentIndex|currentStep|stepIndex|currentApplied|allApplied|allDone|totalSegments|totalSteps)\b/g)) {
      names.add(match[1]);
    }
  }
  return names;
}

function segmentProgressSnippet(source) {
  const flat = compactEval(source);
  const matches = [];
  for (const match of flat.matchAll(/第(?:"\+|\$\{|\{)[\s\S]{0,100}?\/[\s\S]{0,100}?段/g)) {
    if (/[A-Za-z_]/.test(match[0])) matches.push(match[0]);
  }
  return matches[0] ?? null;
}

function buttonHandler(source, label) {
  const positions = [];
  let from = 0;
  while (from < source.length) {
    const idx = source.indexOf(label, from);
    if (idx < 0) break;
    positions.push(idx);
    from = idx + label.length;
  }
  assert.ok(positions.length > 0, `源码中找不到按钮「${label}」`);
  for (const idx of positions) {
    for (const tagName of ["Button", "button"]) {
      const at = source.lastIndexOf("<" + tagName, idx);
      if (at < 0 || idx - at > 900) continue;
      const end = findTagEnd(source, at);
      if (end < 0 || end > idx) continue;
      const between = source.slice(end + 1, idx);
      if (between.includes("<")) continue;
      const tag = source.slice(at, end + 1);
      const onClick = propExpr(tag, "onClick");
      if (onClick) return followHandler(source, onClick);
    }
  }
  assert.fail(`找不到「${label}」按钮的 onClick`);
}

function jsxKeyExpressions(source) {
  const results = [];
  for (const match of source.matchAll(/\bkey\s*=\s*\{/g)) {
    const open = source.indexOf("{", match.index);
    const close = findMatching(source, open, "{", "}");
    if (close < 0) continue;
    results.push({ expr: source.slice(open + 1, close), index: match.index });
  }
  return results;
}

function segmentKeyExpression(planDialog, actionTag) {
  const candidates = [
    ...jsxKeyExpressions(actionTag),
    ...jsxKeyExpressions(planDialog),
  ];
  for (const candidate of candidates) {
    if (/(?:segment|session|confirm|plan)Key|opsKey/.test(candidate.expr)) return candidate.expr;
  }
  return null;
}

function segmentIdentityText(planDialog, expression) {
  let text = expression ?? "";
  for (const match of (expression ?? "").matchAll(/\b([A-Za-z_$][A-Za-z0-9_$]*)\b/g)) {
    const def = definitionOf(planDialog, match[1]);
    if (def) text += "\n" + def;
  }
  return text;
}

function hasKeyedRemount(planDialog, actionTag, expression) {
  if (expression && jsxKeyExpressions(actionTag).some((item) => item.expr === expression)) return true;
  if (!expression) return false;
  return jsxKeyExpressions(planDialog).some(
    (item) => item.expr === expression && !actionTag.includes(`key={${expression}}`)
  ) || /<([A-Z][A-Za-z0-9_]*)\s+[^>]*\bkey=\{[\s\S]{0,160}?(?:segmentKey|sessionKey|confirmKey|opsKey)[\s\S]{0,80}?\}/.test(planDialog);
}

// ─── AC-1 两段向导第一段成功后，第二段显示自身待确认状态与可用确认入口 ──────

test("AC-1 共享确认卡按段会话键重挂载或重置，切段不残留已落库/完成与旧密码", () => {
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const actionTag = findJsxTag(planDialog, "ActionConfirmDialog", "PlanApplyDialog");

  const keyExpr = segmentKeyExpression(planDialog, actionTag);
  const resetPropMatch = /\b(sessionKey|segmentKey|resetKey|confirmKey)\s*=\s*\{/.exec(actionTag);
  const resetProp = resetPropMatch?.[1] ?? null;
  assert.ok(
    keyExpr || resetProp,
    "PlanApplyDialog 须以当前段身份作为会话键重挂载 ActionConfirmDialog（key={...}）或传入会话重置属性，切段不能沿用旧结果态"
  );

  const identityText = segmentIdentityText(planDialog, keyExpr ?? propExpr(actionTag, resetProp));
  for (const field of ["opsKey", "title", "proposalId", "form"]) {
    assert.ok(identityText.includes(field), `段会话键须包含 ${field}，避免同标题/同操作内容的不同段串状态`);
  }

  if (keyExpr && hasKeyedRemount(planDialog, actionTag, keyExpr)) {
    // React 以新 key 重挂载共享确认卡，结果/错误/内部密码/执行与重试状态天然复位。
  } else {
    assert.ok(resetProp, "切段须重挂载共享确认卡或传会话重置属性");
    assert.match(shared, new RegExp(`\\b${resetProp}\\b`), `ActionConfirmDialog 须声明并消费会话属性 ${resetProp}`);
    const effects = [];
    for (const match of shared.matchAll(/useEffect\(/g)) {
      const open = shared.indexOf("(", match.index);
      const close = findMatching(shared, open, "(", ")");
      if (close > 0) effects.push(shared.slice(open + 1, close));
    }
    const resetsOnSegment = effects.some((effect) => {
      const depsIndex = effect.lastIndexOf("[");
      const body = depsIndex > 0 ? effect.slice(0, depsIndex) : effect;
      const deps = depsIndex > 0 ? effect.slice(depsIndex) : "";
      if (!new RegExp(`\\b${resetProp}\\b`).test(deps)) return false;
      if (!/setResult\(null\)/.test(body)) return false;
      if (!/setError\(null\)/.test(body)) return false;
      if (!/setInnerPassword\(""\)/.test(body)) return false;
      if (!/setRunning\(false\)/.test(body)) return false;
      if (!/setRetrying\(false\)/.test(body)) return false;
      const beforeReset = body.slice(0, body.indexOf("setResult(null)"));
      if (!/if\s*\(/.test(beforeReset)) return true;
      return new RegExp(`\\b${resetProp}\\b`).test(beforeReset);
    });
    assert.ok(resetsOnSegment, `切段时 ActionConfirmDialog 须重置 result/error/innerPassword/running/retrying（${resetProp} 变化即复位）`);
  }

  // 第二段回到自身待确认态后仍展示自身三项与可用的「确认并应用」。
  assert.ok(planDialog.includes('confirmLabel="确认并应用"'), "待确认态确认按钮文案保持「确认并应用」");
  assert.match(actionTag, /confirm=\{/, "确认卡三项继续由当前段计划响应投影");
  assert.match(actionTag, /reauth=\{/, "确认卡二次验证区继续由当前段计划响应决定");

  // 历史守卫：关闭时仍清空内部密码与结果态，取消只关闭，不执行。
  assert.match(shared, /setInnerPassword\(""\)/, "关闭确认卡时须清空内部密码状态");
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡，不执行写操作");
});

test("AC-1 新段 plan 未返回前显示加载态并禁用确认，旧段异步回执不串段", () => {
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const actionTag = findJsxTag(planDialog, "ActionConfirmDialog", "PlanApplyDialog");

  const keyExpr = segmentKeyExpression(planDialog, actionTag);
  const resetPropMatch = /\b(sessionKey|segmentKey|resetKey|confirmKey)\s*=\s*\{/.exec(actionTag);
  const resetProp = resetPropMatch?.[1] ?? null;
  assert.ok(keyExpr || resetProp, "切段须用当前段会话键隔离确认卡/计划状态");

  // 加载态：新段 plan 返回前 loading 必须为真。
  const loadingExpr = propExpr(actionTag, "loading") ?? "";
  const loadingExpanded = expandDefinitions(planDialog, loadingExpr, 2);
  const loadingInit = /const\s*\[\s*loading\s*,\s*setLoading\s*\]\s*=\s*useState(?:<[^>]*>)?\(([\s\S]*?)\);/.exec(planDialog)?.[1] ?? "";
  const loadingStartsReady = /\btrue\b|Boolean\(\s*open|open\s*&&|open\s*\?/.test(loadingInit);
  const loadingDerivedFromSegment =
    /[A-Za-z]/.test(loadingExpr) &&
    loadingExpr !== "loading" &&
    /(?:!|ready|Ready|stale|Key|current|segment|plan)/.test(loadingExpanded);
  assert.ok(
    loadingStartsReady || loadingDerivedFromSegment,
    `新段 plan 未返回前须显示加载态（loading 初值为真，或 loading 属性按当前段就绪判断：${loadingExpr || "缺失"}）`
  );

  // 段隔离：重挂载整段会话，或计划状态按当前段键就绪判断；旧段 confirm/token/reauth 不能出现。
  const keyedWrapperTag = /<([A-Z][A-Za-z0-9_]*)\s+[^>]*\bkey=\{[\s\S]{0,160}?(?:segmentKey|sessionKey|confirmKey|opsKey)[\s\S]{0,80}?\}/.exec(planDialog)?.[1] ?? "";
  const keyedSessionWrapper = Boolean(keyedWrapperTag)
    && keyedWrapperTag !== "ActionConfirmDialog"
    && !["Fragment", "React.Fragment"].includes(keyedWrapperTag)
    && new RegExp(`function\\s+${keyedWrapperTag}\\b`).test(planDialog);
  const readinessPattern = /(?:segmentReady|planReady|currentPlanReady|isCurrentPlan|stalePlan|planMatches|currentSegmentReady|segmentLoaded|loadedSegmentKey|plannedKey|reportKey|planKey)\b/;
  const hasReadiness = readinessPattern.test(planDialog) && /(?:===|!==)/.test(planDialog);
  const confirmExpr = propExpr(actionTag, "confirm") ?? "";
  const confirmInfoDecl = /const\s+confirmInfo\s*=([\s\S]{0,240}?);/.exec(planDialog)?.[0] ?? "";
  const confirmGated = /(?:ready|Ready|stale|Key|current|loading)/.test(expandDefinitions(planDialog, confirmExpr, 2) + confirmInfoDecl);
  assert.ok(
    keyedSessionWrapper || (hasReadiness && confirmGated),
    "切段首帧与加载中须隐藏旧段三项与令牌（按当前段键就绪判断，或整段会话重挂载）"
  );

  // 确认按钮在有旧报告/旧令牌残留时也必须禁用。
  const extraExpr = propExpr(actionTag, "extraDisabled") ?? "";
  if (!keyedSessionWrapper) {
    assert.ok(
      /(?:ready|Ready|stale|Key|current|loading|segment)/.test(expandDefinitions(planDialog, extraExpr, 2)),
      "新段未就绪时 extraDisabled 须禁用「确认并应用」",
    );
  }
  assert.match(extraExpr, /!token/, "缺少当前段 change_token 时确认按钮必须禁用");

  // 旧段异步回执不串段：plan 请求仍检查 alive，且状态归属当前段。
  assert.match(planDialog, /let alive = true;/, "plan 预览须保留 alive 清理标记");
  assert.match(planDialog, /\.then\(\(res\) => \{\s*if \(!alive\) return;/, "旧段 plan 回执须在 alive=false 时丢弃");
  assert.ok(
    keyedSessionWrapper || hasReadiness,
    "旧段 plan/apply 异步回执不得写入新段（须按当前段键归属或重挂载会话）"
  );
});

test("AC-1 多段入口显示第 K/N 段进度并保留既有第 2 段标题与第一段落库结果", () => {
  for (const [pageName, expectedStepText] of [
    ["pages/Providers.tsx", "给新建的接入方配密钥与线路（第 2 段）"],
    ["pages/Subscriptions.tsx", "新建接入方"],
  ]) {
    const page = readSource(pageName);
    assert.ok(page.includes(expectedStepText), `${pageName} 保留既有分段标题文案「${expectedStepText}」`);
    const snippet = segmentProgressSnippet(page);
    assert.ok(snippet, `${pageName} 多段确认框须显示「第 K/N 段」进度（标题或说明）`);
    assert.match(snippet, /[A-Za-z_]/, `${pageName} 段进度须按当前/总段数动态生成，不能写死数字`);
    const tag = findJsxTag(page, "PlanApplyDialog", pageName);
    const titleOrDescription = (propExpr(tag, "title") ?? "") + "\n" + (propExpr(tag, "description") ?? "");
    let titleDefs = titleOrDescription;
    for (const id of titleOrDescription.matchAll(/\b([A-Za-z_$][A-Za-z0-9_$]*)\b/g)) {
      const def = definitionOf(page, id[1]);
      if (def) titleDefs += "\n" + def;
    }
    assert.ok(
      segmentProgressSnippet(titleDefs) || /第(?:"\+|\$\{|\{)[\s\S]{0,120}?\/[\s\S]{0,120}?段/.test(compactEval(titleDefs)),
      `${pageName} 确认框标题/说明须带第 K/N 段进度`
    );
  }

  const providers = readSource("pages/Providers.tsx");
  const providerDialog = findJsxTag(providers, "PlanApplyDialog", "Providers");
  const providerOnApplied = propExpr(providerDialog, "onApplied") ?? "";
  assert.match(providerOnApplied, /setQueue\(\(prev\)\s*=>\s*prev\.slice\(1\)\)/, "Providers 第一段确认成功后推进下一段");
  assert.ok(providerOnApplied.includes("load()"), "Providers 最后一段落库后刷新页面数据");
  assert.doesNotMatch(providerOnApplied, /provider\.remove|rollback|revert/i, "第一段落库结果保留，不撤销");

  const subscriptions = readSource("pages/Subscriptions.tsx");
  const subDialog = findJsxTag(subscriptions, "PlanApplyDialog", "Subscriptions");
  const subOnApplied = propExpr(subDialog, "onApplied") ?? "";
  assert.match(subOnApplied, /setQueue\(\(prev\)\s*=>\s*prev\.slice\(1\)\)/, "Subscriptions 多段确认成功后推进下一段");
  assert.ok(subOnApplied.includes("load()"), "Subscriptions 最后一段落库后刷新页面数据");

  // 模型管理超过 50 条的分段入口：标题与 ops 随 run.index 变化，切段由 PlanApplyDialog 段键重置。
  const modelDialog = readSource("components/app/ProviderModelManageDialog.tsx");
  assert.match(modelDialog, /chunkChangeOps\(/, "超过 50 条操作继续按段拆分");
  assert.match(modelDialog, /setRun\(\{\s*chunks:\s*run\.chunks,\s*index:\s*nextIndex\s*\}\)/, "确认后 run.index 推进到下一段且确认框保持打开");
  assert.match(modelDialog, /activeChunk\s*=\s*run\s*\?\s*run\.chunks\[run\.index\]\s*:\s*null/, "每段把 activeChunk 作为 ops 传入");
  assert.match(modelDialog, /第\s*"\s*\+\s*\(run\.index \+ 1\)\s*\+\s*"\/"\s*\+\s*run\.chunks\.length\s*\+\s*"\s*段/, "模型管理分段标题显示第 K/N 段");
  assert.match(modelDialog, /title=\{planTitle\}/, "模型管理把随段变化的 planTitle 交给 PlanApplyDialog");
  assert.match(modelDialog, /ops=\{activeChunk\}/, "模型管理把当前段 ops 交给 PlanApplyDialog");
  assert.ok(modelDialog.includes("已完成：") && modelDialog.includes("失败/未应用："), "取消/结束模型管理分段时保留已完成与未应用汇总");
});

test("AC-1 定价草案相关流程：配置分段全部落库并关闭后才打开草案确认面板", () => {
  const providers = readSource("pages/Providers.tsx");
  assert.match(providers, /wizardDrafts/, "向导提交后暂存所选官方计价草案");
  assert.match(providers, /setDraftQueue\(wizardDrafts\)/, "配置全部分段落库后才把草案放入待确认队列");
  assert.match(providers, /OfficialPricingDraftSheet/, "配置确认框关闭后打开官方计价草案面板");
  const tag = findJsxTag(providers, "PlanApplyDialog", "Providers");
  const closeHandler = expandDefinitions(providers, followHandler(providers, propExpr(tag, "onOpenChange") ?? ""), 2);
  assert.ok(
    closeHandler.includes("setDraftSheetOpen(true)") && closeHandler.includes("draftQueue"),
    "官方计价草案面板只在配置确认框关闭路径打开，避免盖住「完成」按钮"
  );
  const onApplied = expandDefinitions(providers, propExpr(tag, "onApplied") ?? "", 2, new Set(["load"]));
  assert.ok(!onApplied.includes("setDraftSheetOpen"), "配置仍在多段确认期间不得提前打开草案面板");
  assert.match(providers, /<OfficialPricingDraftSheet[\s\S]*?onApplied=\{load\}/, "草案面板沿用单段确认与落库后刷新");
  const sheet = readSource("components/app/OfficialPricingDraftSheet.tsx");
  assert.match(sheet, /<PlanApplyDialog[\s\S]*?title=\{pending\.title\}/, "草案发布仍是单段 PlanApplyDialog 确认");
});

// ─── AC-2 第二段可正常确认、取消、重试重载，不误丢弃未完成的第二段 ──────────

test("AC-2 多段关闭/取消不静默丢段：显示未完成提示，可继续确认或结束流程", () => {
  for (const pageName of ["pages/Providers.tsx", "pages/Subscriptions.tsx"]) {
    const page = readSource(pageName);
    const tag = findJsxTag(page, "PlanApplyDialog", pageName);
    const onApplied = propExpr(tag, "onApplied") ?? "";
    const progress = progressStateNames(page, onApplied);
    assert.ok(
      progress.size > 0,
      `${pageName} 须为多段队列补充已落库段/当前段进度状态，供进度显示与关闭判断`
    );

    const closeExpr = propExpr(tag, "onOpenChange") ?? "";
    assert.ok(closeExpr, `${pageName} PlanApplyDialog 缺少 onOpenChange`);
    const closeHandler = expandDefinitions(page, followHandler(page, closeExpr), 2);
    assert.ok(
      [...progress].some((name) => new RegExp(`\\b${name}\\b`).test(closeHandler)),
      `${pageName} 关闭/取消判断须依据已落库段/当前段进度（${[...progress].join("、")}），不能直接清空队列`
    );
    assert.match(closeHandler, /\bif\s*\(|\?/, `${pageName} 关闭路径须先判断是否已有前段落库且当前段未确认`);
    const progressInCondition = [...progress].some((name) =>
      new RegExp(`(?:!\\s*${name}\\b|\\b${name}\\b\\s*(?:>|>=|<|<=|===|!==)|(?:===|!==|>|<)\\s*${name}\\b)`).test(closeHandler)
    );
    assert.ok(progressInCondition, `${pageName} 关闭条件须比较/取反段进度，区分单段、首段未落库与全部完成`);
    const allDoneAware =
      [...progress].some((name) => new RegExp(`!\\s*${name}\\b|\\b${name}\\b\\s*(?:===|>=)`).test(closeHandler)) ||
      /!\s*(?:currentApplied|segmentApplied|lastApplied|allApplied)/.test(closeHandler);
    assert.ok(allDoneAware, `${pageName} 全部段确认完成后点「完成」须直接关闭，不再弹未完成提示`);

    // 显式未完成提示文案与两个动作。
    const flat = compactEval(page);
    assert.ok(flat.includes("继续确认"), `${pageName} 未完成提示须提供「继续确认」`);
    assert.ok(flat.includes("结束流程"), `${pageName} 未完成提示须提供「结束流程」`);
    assert.match(flat, /已完成[\s\S]{0,160}?段、第[\s\S]{0,160}?段及后续未确认/, `${pageName} 未完成提示须写明已完成段数、当前段及后续未确认`);
    assert.ok(flat.includes("结束流程后已落库段保留，未确认段不执行"), `${pageName} 未完成提示须说明结束流程后已落库段保留、未确认段不执行`);

    // 「继续确认」留在当前段，不清队列；「结束流程」清空未确认段并刷新，不执行未确认段。
    const continueHandler = expandDefinitions(page, buttonHandler(page, "继续确认"), 2);
    assert.ok(
      !/setQueue\(\s*\[\s*\]\s*\)|setPending\(\s*null\s*\)|setQueue\(\s*\([^)]*\)\s*=>\s*\[\s*\]\s*\)/.test(continueHandler),
      `${pageName} 「继续确认」不得清空队列`
    );
    const endHandler = expandDefinitions(page, buttonHandler(page, "结束流程"), 2);
    assert.match(
      endHandler,
      /setQueue\(\s*\[\s*\]\s*\)|setPending\(\s*null\s*\)|setQueue\(\s*\([^)]*\)\s*=>\s*\[\s*\]\s*\)/,
      `${pageName} 「结束流程」须关闭并清空未确认段队列`
    );
    assert.doesNotMatch(endHandler, /planChange|applyChange/, `${pageName} 「结束流程」不得执行未确认段写操作`);
    assert.match(endHandler, /load\s*\(|refresh/i, `${pageName} 「结束流程」须刷新页面数据，已落库段保留`);
  }
});

test("AC-2 第二段敏感操作重新输入当前密码、取消不执行、重载失败可重试按当前段隔离", () => {
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const actionTag = findJsxTag(planDialog, "ActionConfirmDialog", "PlanApplyDialog");

  // 新段重新进入复核态：敏感操作不复用上一段密码、旧令牌与旧重载结果。
  const keyExpr = segmentKeyExpression(planDialog, actionTag);
  const resetPropMatch = /\b(sessionKey|segmentKey|resetKey|confirmKey)\s*=\s*\{/.exec(actionTag);
  assert.ok(keyExpr || resetPropMatch, "第二段确认卡须按当前段会话隔离，敏感操作重新输入当前密码且不复用旧令牌/旧结果");

  assert.match(planDialog, /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/, "是否需要二次验证只由当前段计划响应决定");
  assert.match(planDialog, /setReauthRequired\(Boolean\(res\.reauth\?\.required\)\)/, "切段后按新段计划重新设定二次验证要求");
  assert.match(shared, /id="action-confirm-password"/, "敏感操作确认卡展示当前密码输入");
  assert.match(shared, /type="password"/, "二次验证密码框掩码显示");
  assert.match(shared, /autoComplete="current-password"/, "二次验证使用当前密码自动填充语义");
  assert.match(shared, /\(reauth && !effectivePassword\)/, "未输入当前密码时禁用确认并应用");
  assert.match(planDialog, /if \(needReauth\) \{[\s\S]*?if \(!password\)[\s\S]*?reauthForChange\(usableToken, password\)/, "敏感操作确认前先核对当前密码并换取一次性凭证");
  assert.match(planDialog, /await applyChange\([\s\S]*?proof\s*\)/, "应用请求携带二次验证凭证");
  assert.match(planDialog, /catch \(e\) \{[\s\S]{0,80}?return \{ ok: false, failure: e instanceof Error \? e\.message : "二次验证失败" \}/, "错误密码/二次验证失败留在确认卡内可重试");

  // 取消只关闭不执行；失败留在当前段重试；重载失败可重试重载。
  assert.match(shared, /onClick=\{\(\) => onOpenChange\(false\)\}/, "取消只关闭确认卡不执行");
  assert.match(shared, /const submit = async \(\) => \{[\s\S]*?await onConfirm\(/, "落库只在用户确认提交时执行");
  assert.match(shared, /result && !result\.ok/, "确认/二次验证失败时留在确认卡内显示并可重试");
  assert.ok(shared.includes("已落库、未重载："), "落库成功与重载失败分开展示");
  assert.ok(shared.includes("重试重载"), "重载失败提供重试重载入口");
  assert.match(planDialog, /previewConfirm\("reload", "gateway", \{\}\)/, "重试重载先取 reload 确认令牌");
  assert.match(planDialog, /reloadGatewayState\(\{ confirmToken: preview\.confirm_token \}\)/, "重试重载带确认令牌调用受控重载");
  assert.match(planDialog, /onRetryReload=\{retryAfterFailure\}/, "共享确认卡重试入口接 PlanApplyDialog 重试逻辑");
  assert.match(shared, /if \(!next && running\) return;/, "运行中禁止关闭确认卡");
});

test("AC-2 单段与首段未落库取消零变化、全部段完成后完成直接关闭", () => {
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  assert.match(
    shared,
    /<Button\s+variant="outline"[\s\S]{0,200}?onClick=\{\(\) => onOpenChange\(false\)\}[\s\S]{0,80}?>\s*取消\s*<\/Button>/,
    "共享确认卡「取消」只关闭不执行"
  );
  assert.match(shared, /disabled=\{running\}/, "运行中取消禁用");
  assert.match(
    shared,
    /<Button className="h-8\.5 bg-primary" onClick=\{\(\) => onOpenChange\(false\)\}>\s*完成\s*<\/Button>/,
    "结果卡「完成」只关闭确认卡"
  );

  for (const pageName of ["pages/Providers.tsx", "pages/Subscriptions.tsx"]) {
    const page = readSource(pageName);
    const tag = findJsxTag(page, "PlanApplyDialog", pageName);
    const progress = progressStateNames(page, propExpr(tag, "onApplied") ?? "");
    const closeHandler = expandDefinitions(page, followHandler(page, propExpr(tag, "onOpenChange") ?? ""), 2);
    assert.match(
      closeHandler,
      /setQueue\(\s*\[\s*\]\s*\)|setPending\(\s*null\s*\)|setQueue\(\s*\([^)]*\)\s*=>\s*\[\s*\]\s*\)/,
      `${pageName} 直接关闭/结束流程时清空队列`
    );
    assert.doesNotMatch(closeHandler, /planChange|applyChange/, `${pageName} 取消/关闭路径不得执行任何写操作`);
    if (progress.size > 0) {
      assert.ok(
        [...progress].some((name) => new RegExp(`\\b${name}\\b`).test(closeHandler)),
        `${pageName} 关闭条件须依据段进度，单段/首段未落库取消保持直接关闭、全部完成后完成直接关闭`
      );
    }
  }
});

// ─── AC-2 补：多段中间段重载失败结果卡/重试入口（#431 集成打回回归） ───────────

test("AC-2 中间段重载失败：PlanApplyDialog 不得在重载结果确认前调用 onApplied 推进队列（Subscriptions/Providers 非末段）", () => {
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const subscriptions = readSource("pages/Subscriptions.tsx");
  const providers = readSource("pages/Providers.tsx");
  const runApply = definitionOf(planDialog, "runApply");
  assert.ok(runApply.includes("applyChange("), "定位到 PlanApplyDialog.runApply 受控执行体");

  // 集成缺陷：apply 成功但 reload 失败时，runApply 在检查重载结果前调用 onApplied 会推进多段队列并卸载结果卡。
  const firstOnApplied = runApply.indexOf("onApplied(");
  const reloadIdx = Math.max(
    runApply.indexOf("result.reload"),
    runApply.indexOf("reloadFailedOf(result)"),
    runApply.indexOf("reloadFailed")
  );
  assert.equal(
    /if\s*\(\s*stillCurrent\s*\)\s*onApplied\(\)\s*;/.test(runApply),
    false,
    "runApply 不得在 exit_code/重载结果检查之前无条件调用 onApplied()（中间段重载失败会丢失结果卡与重试入口）"
  );
  if (firstOnApplied >= 0) {
    assert.ok(
      reloadIdx >= 0 && firstOnApplied > reloadIdx,
      "runApply 中任何 onApplied() 必须出现在重载结果判定之后（重载失败不得提前推进队列）"
    );
  } else {
    assert.ok(
      /onComplete|onDone|finish|advance|完成/.test(planDialog),
      "若推进延迟到完成动作，PlanApplyDialog 必须提供显式完成/推进路径"
    );
  }
  // 重载失败结果卡与重试入口由共享确认卡保留，结果态在中间段不得被按段 key 重挂载提前卸载。
  assert.ok(shared.includes("已落库、未重载："), "共享确认卡保留已落库、未重载结果卡");
  assert.ok(shared.includes("重试重载"), "共享确认卡保留重试重载入口");
  assert.match(planDialog, /onRetryReload=\{retryAfterFailure\}/, "PlanApplyDialog 保留重试重载回调");
  assert.match(planDialog, /key=\{segmentKey\}/, "共享确认卡按段 key 重挂载（仅在推进到新段时重挂载）");
  // 两处多段入口：队列推进在 onApplied 内；配合上面的延迟推进，非末段重载失败将保留当前段结果卡。
  assert.match(subscriptions, /onApplied=\{\(\) => \{[\s\S]*?setQueue\(\(prev\) => prev\.slice\(1\)\)/, "Subscriptions 多段队列由 onApplied 推进");
  assert.match(providers, /onApplied=\{\(\) => \{[\s\S]*?setQueue\(\(prev\) => prev\.slice\(1\)\)/, "Providers 多段队列由 onApplied 推进");
});

test("AC-2 中间段重试重载成功后推进队列，末段重试与结果卡不回归", () => {
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const retry = definitionOf(planDialog, "retryAfterFailure");
  assert.ok(retry.includes("onRetryReload") || retry.includes("reloadGatewayState") || retry.includes("rebuildUsageDaily"), "定位到 retryAfterFailure 重试体");
  // 重试成功后（reload.ok=true）应推进后续段：当前段仍是同一段时调用 onApplied（或等价完成推进）。
  const retryHasSuccessAdvance = /(?:reload\.ok\s*===?\s*true|ok:\s*true)[\s\S]{0,500}?onApplied\(|onApplied\(\).*?(?:reload\.ok\s*===?\s*true|ok:\s*true)/s.test(retry);
  const explicitCompletion = definitionOf(planDialog, "onComplete") || definitionOf(planDialog, "onDone") || definitionOf(planDialog, "finishFlow") || definitionOf(planDialog, "handleDone") || definitionOf(planDialog, "advanceQueue") || definitionOf(planDialog, "finishQueue") || definitionOf(planDialog, "advanceAfterReload");
  const completionAdvance = /onApplied\(/.test(planDialog) && /onComplete|onDone|finishFlow|handleDone|advanceQueue|finishQueue|advanceAfterReload|onFinished/.test(planDialog);
  assert.ok(
    retryHasSuccessAdvance || completionAdvance || explicitCompletion.includes("onApplied("),
    "中间段重试重载成功后必须能推进后续段（retry 成功后调用 onApplied，或显式完成/推进处理器调用 onApplied）"
  );
  // 重试失败仍保留失败态与重试入口（共享确认卡仅在 reloadFailed/告警时显示重试，成功时收起）。
  assert.match(shared, /reloadFailedOf\(result\)/, "重载失败由共享函数判定");
  assert.match(shared, /reloadFailed \|\| Boolean\(result\?\.warning\)/, "仅失败/告警显示重试重载入口");
  assert.match(shared, /result\.reload\?\.endpoint_count/, "重试成功展示加载接入点数");
});

// ─── AC-3 既有确认卡路径与安全门禁不回归 ────────────────────────────────────

test("AC-3 单段页面与 ChatUI 确认卡守卫：三项/缺项禁用/取消零变化/二次验证/重载重试不回归", () => {
  const shared = readSource("components/app/ActionConfirmDialog.tsx");
  const planDialog = readSource("components/app/PlanApplyDialog.tsx");
  const governance = readSource("pages/Governance.tsx");
  const draftSheet = readSource("components/app/OfficialPricingDraftSheet.tsx");
  const agent = readSource("components/app/AgentPanel.tsx");
  const hook = readSource("hooks/use-write-confirm.ts");
  const changes = readSource("lib/changes.ts");
  const confirm = readSource("lib/confirm.ts");

  // 共享确认卡三项信息与门禁。
  for (const label of ["改了什么：", "影响哪些模型组：", "是否需要重载：", "三项必须都有，缺一项不给确认按钮。"]) {
    assert.ok(shared.includes(label), `共享确认卡缺少提示文案：${label}`);
  }
  assert.match(shared, /confirm\?\.confirmable/, "确认卡按服务端 confirmable 判定能否确认");
  assert.match(shared, /confirm\.missing\.length > 0/, "缺项时展示缺项原因");
  const blockedDecl = /const blocked\s*=\s*([\s\S]*?);/.exec(shared)?.[1] ?? "";
  for (const term of ["running", "loading", "!confirm", "!confirm.confirmable", "(reauth && !effectivePassword)", "Boolean(extraDisabled)"]) {
    assert.ok(blockedDecl.includes(term), `确认按钮禁用条件包含运行/加载/缺项/二次验证/额外禁用（缺少 ${term}）`);
  }
  assert.match(shared, /if \(running \|\| !confirm\?\.confirmable\) return;/, "提交前再次拦截不可确认");
  assert.match(shared, /if \(reauth && !effectivePassword\) return;/, "敏感操作空密码不得提交");
  assert.match(shared, /reloadFailedOf\(result\)/, "重载失败结果由共享函数判定");
  assert.match(shared, /reloadFailed \|\| Boolean\(result\?\.warning\)/, "仅重载失败/告警显示重试入口");

  // PlanApplyDialog 缺项禁用、确认受控执行、取消零变化、重载失败重试。
  assert.match(planDialog, /confirmCardReady\s*\(\s*whatLine\s*,\s*modelLine\s*,\s*reloadLine\s*\)/, "确认卡三项齐备判定保留");
  for (const token of ["!report?.ok", "!impact?.available", "!threeReady", "reason.trim().length === 0", "!token"]) {
    assert.ok(planDialog.includes(token), `确认按钮禁用条件保留 ${token}`);
  }
  assert.match(planDialog, /onConfirm=\{runApply\}/, "确认回调走 runApply");
  assert.match(planDialog, /const runApply = async \(password: string\)/, "确认入口签名保持");
  assert.equal((planDialog.match(/applyChange\(/g) ?? []).length, 1, "整个确认框只有确认操作会调用 applyChange");
  assert.match(planDialog, /reauth=\{Boolean\(report\?\.ok && reauthRequired\)\}/, "二次验证标记交给共享确认卡");
  assert.match(planDialog, /onRetryReload=\{retryAfterFailure\}/, "重试重载入口保留");
  assert.match(planDialog, /if \(handedOver\) onOpenChange\(false\)/, "签发密钥明文交接后按现状关闭确认框");

  // 单段页面：保持单次打开/关闭与 #235 语义，不引入多段未完成提示。
  assert.match(governance, /<PlanApplyDialog open=\{pending !== null\} onOpenChange=\{\(open\) => \{ if \(!open\) setPending\(null\); \}\}/, "治理页单段确认框关闭只清空当前待确认计划");
  assert.match(draftSheet, /<PlanApplyDialog[\s\S]*?onOpenChange=\{\(open\) => \{\s*if \(!open\) setPending\(null\);/, "官方计价草案单段确认框关闭只清空当前待确认计划");
  for (const [name, source] of [
    ["Governance.tsx", governance],
    ["OfficialPricingDraftSheet.tsx", draftSheet],
  ]) {
    for (const forbidden of ["继续确认", "结束流程", "已落库段保留"]) {
      assert.ok(!source.includes(forbidden), `${name} 是单段页面，不应出现多段未完成提示「${forbidden}」`);
    }
  }

  // ChatUI：直接挂载共享确认卡与计划卡，关闭/取消不执行，二次验证与预演先于执行。
  assert.match(agent, /<ActionConfirmDialog \{\.\.\.writer\.dialogProps\}/, "对话线直接挂载共享确认卡");
  assert.match(agent, /<PlanApplyDialog/, "对话线使用同一计划确认框");
  assert.match(agent, /onOpenChange=\{\(open\) => \{[\s\S]{0,160}?if \(!open\) setPending\(null\)/, "对话线只在确认框关闭时清空 pending");
  assert.doesNotMatch(agent, /onApplied=\{\(\)\s*=>\s*setPending\(null\)\}/, "对话线确认后保留结果卡");
  for (const forbidden of ["继续确认", "结束流程", "已落库段保留"]) {
    assert.ok(!agent.includes(forbidden), `对话线单段 pending 不应出现多段未完成提示「${forbidden}」`);
  }
  for (const oldDialog of ["AccountActionDialog", "BackupConfirmDialog", "ReloadConfirmDialog", "ChatLifecycleDialog", "TrackingDecisionDialog"]) {
    assert.ok(!agent.includes(oldDialog), `AgentPanel 不应再使用旧独立确认框 ${oldDialog}`);
  }
  assert.match(hook, /previewConfirm\(next\.kind, next\.target, next\.params \?\? \{\}\)/, "useWriteConfirm 打开先走统一预览");
  assert.match(hook, /if \(!spec \|\| !preview\.confirm\?\.confirmable \|\| !preview\.token\)/, "useWriteConfirm 缺确认信息或令牌不执行");
  assert.match(hook, /if \(spec\.reauth && !pwd\)/, "useWriteConfirm 敏感操作空密码不执行");
  assert.match(hook, /const result = await spec\.execute\(\{ token: preview\.token, password: pwd \}\)/, "useWriteConfirm 仅确认回调执行写操作");
  const closeFn = definitionOf(hook, "close");
  assert.ok(closeFn.includes("setSpec(null)"), "useWriteConfirm 关闭只清空待确认规格");
  assert.doesNotMatch(closeFn, /execute\(/, "useWriteConfirm 关闭/取消不执行写操作");
  assert.match(hook, /setPassword\(""\)/, "useWriteConfirm 关闭或重新打开时清空密码");

  // 两线共用同一确认层、同一受控路径与令牌。
  assert.match(changes, /\/api\/change\/plan/, "计划接口统一为 /api/change/plan");
  assert.match(changes, /\/api\/change\/apply/, "应用接口统一为 /api/change/apply");
  assert.match(changes, /X-Reauth-Token/, "二次验证凭证经 X-Reauth-Token 传递");
  assert.match(changes, /\/api\/auth\/reauth/, "二次验证走 /api/auth/reauth");
  assert.match(confirm, /\/api\/confirm\/preview/, "共享预览走 /api/confirm/preview");
  assert.match(confirm, /X-Confirm-Token/, "确认令牌经 X-Confirm-Token 传递");
  assert.doesNotMatch(agent, /applyChange\(/, "对话面板不直接应用变更");
  assert.doesNotMatch(governance, /applyChange\(/, "治理页不直接应用变更");
  assert.doesNotMatch(draftSheet, /applyChange\(/, "官方计价草案页不直接应用变更");
});

test("AC-3 既有前端测试与两支验收脚本关键断言未删减/放宽（选择器适配不属本议题）", () => {
  const confirmCardTest = readRepo("aigateway-admin/tests/frontend/confirmCard.test.mjs");
  for (const marker of ["!threeReady", "三项不齐时确认按钮必须禁用", "已落库、未重载：", "重试重载", "onOpenChange\\(false\\)"]) {
    assert.ok(confirmCardTest.includes(marker), `confirmCard.test.mjs 关键断言不得删减/放宽：${marker}`);
  }
  const credentialTest = readRepo("aigateway-admin/tests/frontend/providerCredentialForm.test.mjs");
  for (const marker of ["reauthForChange\\(usableToken, password\\)", "reauth && !effectivePassword"]) {
    assert.ok(credentialTest.includes(marker), `providerCredentialForm.test.mjs 关键断言不得删减/放宽：${marker}`);
  }
  const governanceTest = readRepo("aigateway-admin/tests/frontend/governanceReauth.test.mjs");
  for (const marker of ["空密码禁用确认按钮", "验证或执行失败时留在确认卡内显示并可重试"]) {
    assert.ok(governanceTest.includes(marker), `governanceReauth.test.mjs 关键断言不得删减/放宽：${marker}`);
  }
  const unifiedTest = readRepo("aigateway-admin/tests/frontend/unifiedWriteConfirm.test.mjs");
  assert.ok(unifiedTest.includes("共享确认卡组件展示三项信息、缺项禁用、二次验证与取消不执行"), "unifiedWriteConfirm.test.mjs 关键断言不得删减");

  for (const scriptName of ["check-providers.mjs", "check-pricing-drafts.mjs"]) {
    const script = readRepo("aigateway-admin/scripts/" + scriptName);
    for (const marker of ["第 2 段", "确认并应用", "已落库"]) {
      assert.ok(script.includes(marker), `${scriptName} 两段向导关键观察点不得删减：${marker}`);
    }
  }
});
