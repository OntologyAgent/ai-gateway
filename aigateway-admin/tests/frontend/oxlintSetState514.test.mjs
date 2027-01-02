import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { stripTypeScriptTypes } from "node:module";

// 议题 #514：oxlint 1.98 新命中 set-state-in-effect 4 处修正（前端状态重置与取数拆分）。
// 设计：docs/design/514-oxlint新命中set-state-in-effect修正.md；测试方案：docs/test/514-oxlint新命中set-state-in-effect修正.md。
//
// 契约（实现需对齐，测试方案与交付说明写清）：
// - ProviderProbeDialog.tsx：删除 useEffect 导入与调用；在 rows/running/stream 三个 useState 之后、switchMode 之前
//   用 state 记录上一次 {open, endpoints}（初始化不得等于首次 open=true 的 props，如 { open: false, endpoints: [] }），
//   当前 props 与记录不同时更新记录，且仅当 open 为真时 setRows(endpoints.map(... "wait")) 与 setRunning(false)；
//   端点按 id 内容/稳定键比较，不能只比数组引用（Providers 每次渲染可能传新 []/新数组引用），stream 不重置。
// - ProviderDetail.tsx / Upstreams.tsx：新增 const fetchData = useCallback(...) 只保留请求与 .then/.catch/.finally 内
//   异步 setState，不调用 setLoading(true)/setProbes({})/load()；load 保留同步 setLoading(true)、setProbes({}) 后调用
//   fetchData()；挂载 useEffect 只调 fetchData() 且依赖含 fetchData；事件刷新（onRefresh、确认框与草案 Sheet onApplied）
//   仍调 load()；初始 loading=true、probes={} 不变。
// - ProviderDetail.tsx 草案：const [loadedDrafts, setLoadedDrafts] = useState<{ key: string; list: PricingDraft[] }>(
//   { key: "", list: [] }); const draftsKey = canReadPricing && provider?.id && modelNames.length > 0 ? ... : ""（键需随
//   接入方 id 与 modelsKey 变化且对相同输入稳定）；const pricingDrafts = draftsKey && loadedDrafts.key === draftsKey ?
//   loadedDrafts.list : []；effect 依赖含 draftsKey，draftsKey 为空直接 return 不写状态，请求成功/失败都
//   setLoadedDrafts({ key: draftsKey, list })，卸载清理 cancelled；OfficialPricingDraftSheet onApplied 继续 load()，
//   仅 draftsKey 成立时按 draftsKey 写回，不保留 setPricingDrafts。
// - 不改 scripts/quality-gate.conf 的 LINT_REACT_SET_STATE_IN_EFFECT_MAX=94、.oxlintrc.json、quality_gate.py、
//   CI 脚本、package.json/package-lock.json（除 #513 升级 oxlint 版本）、不加 oxlint-disable/豁免。
//
// 测试方式：仓库无 jsdom，与 #545 相同，用 node:test + 源码抽取 + new Function 可控延迟 Mock 执行实现源码本身；
// 另做源码结构断言。不写磁盘、不建临时目录、不占端口、不依赖绝对日期或当前时间。

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const adminRoot = fileURLToPath(new URL("../../", import.meta.url));
const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

function readText(path, label) {
  assert.equal(existsSync(path), true, `缺少文件 ${label || path}`);
  return readFileSync(path, "utf8");
}

function sha256(text) {
  return createHash("sha256").update(text).digest("hex");
}

function strip(code) {
  try {
    return stripTypeScriptTypes(code, { mode: "strip" });
  } catch {
    return code;
  }
}

function skipQuoted(src, i) {
  const quote = src[i];
  i += 1;
  while (i < src.length) {
    const ch = src[i];
    if (ch === "\\") {
      i += 2;
      continue;
    }
    if (quote === "`" && ch === "$" && src[i + 1] === "{") {
      const end = findMatching(src, i + 1, "{", "}");
      if (end < 0) return src.length - 1;
      i = end + 1;
      continue;
    }
    if (ch === quote) return i;
    i += 1;
  }
  return src.length - 1;
}

function findMatching(src, openIdx, openChar, closeChar) {
  let depth = 0;
  for (let i = openIdx; i < src.length; i += 1) {
    const ch = src[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      i = skipQuoted(src, i);
      continue;
    }
    if (ch === "/" && src[i + 1] === "/") {
      const nl = src.indexOf("\n", i);
      if (nl < 0) break;
      i = nl;
      continue;
    }
    if (ch === "/" && src[i + 1] === "*") {
      const end = src.indexOf("*/", i + 2);
      if (end < 0) break;
      i = end + 1;
      continue;
    }
    if (ch === openChar) depth += 1;
    else if (ch === closeChar) {
      depth -= 1;
      if (depth === 0) return i;
    }
  }
  return -1;
}

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const flush = () => new Promise((resolve) => setImmediate(resolve));

function extractSetters(source) {
  const map = {};
  for (const m of source.matchAll(/const\s*\[\s*(\w+)\s*,\s*(set\w+)\s*\]\s*=\s*useState\b/g)) {
    map[m[2]] = m[1];
  }
  return map;
}

function stateInitializer(source, stateName) {
  for (const decl of source.matchAll(/const\s*\[\s*(\w+)\s*,\s*(set\w+)\s*\]\s*=\s*useState\b/g)) {
    if (decl[1] !== stateName) continue;
    const rest = source.slice(decl.index + decl[0].length);
    const openParen = rest.indexOf("(");
    if (openParen < 0) return null;
    const closeParen = findMatching(rest, openParen, "(", ")");
    if (closeParen < 0) return null;
    return rest.slice(openParen + 1, closeParen).trim();
  }
  return null;
}

function extractCallback(source, name) {
  const re = new RegExp(`const\\s+${name}\\s*=\\s*useCallback\\s*\\(`);
  const match = re.exec(source);
  assert.ok(match, `应保留 const ${name} = useCallback(...)`);
  const callOpen = source.indexOf("(", match.index + match[0].length - 1);
  const callClose = findMatching(source, callOpen, "(", ")");
  assert.ok(callClose > callOpen, `无法定位 ${name} 的 useCallback 结束括号`);
  const argsStart = callOpen + 1;
  const arrowIdx = source.indexOf("=>", argsStart);
  assert.ok(arrowIdx > argsStart && arrowIdx < callClose, `${name} 应为箭头函数回调`);
  let braceIdx = arrowIdx + 2;
  while (/\s/.test(source[braceIdx])) braceIdx += 1;
  assert.equal(source[braceIdx], "{", `${name} 应为块体箭头函数`);
  const bodyClose = findMatching(source, braceIdx, "{", "}");
  assert.ok(bodyClose > braceIdx, `无法定位 ${name} 函数体结束大括号`);
  const depMatch = /^\s*,\s*\[([^\]]*)\]/.exec(source.slice(bodyClose + 1, callClose + 1));
  return {
    declaration: source.slice(match.index, callClose + 1) + ";",
    arrow: source.slice(argsStart, bodyClose + 1).trim(),
    body: source.slice(braceIdx + 1, bodyClose),
    deps: depMatch ? depMatch[1] : "",
  };
}

function extractUseEffectBlocks(source) {
  const blocks = [];
  const re = /\buseEffect\s*\(/g;
  let match;
  while ((match = re.exec(source))) {
    const callOpen = source.indexOf("(", match.index + match[0].length - 1);
    const callClose = findMatching(source, callOpen, "(", ")");
    if (callClose < 0) continue;
    const argsStart = callOpen + 1;
    const arrowIdx = source.indexOf("=>", argsStart);
    let arrow = null;
    let callbackBody = null;
    let deps = "";
    if (arrowIdx > argsStart && arrowIdx < callClose) {
      let braceIdx = arrowIdx + 2;
      while (/\s/.test(source[braceIdx])) braceIdx += 1;
      if (source[braceIdx] === "{") {
        const bodyClose = findMatching(source, braceIdx, "{", "}");
        if (bodyClose > braceIdx) {
          arrow = source.slice(argsStart, bodyClose + 1).trim();
          callbackBody = source.slice(braceIdx + 1, bodyClose);
          const depMatch = /^\s*,\s*\[([^\]]*)\]/.exec(source.slice(bodyClose + 1, callClose));
          if (depMatch) deps = depMatch[1];
        }
      } else {
        let i = arrowIdx + 2;
        let depth = 0;
        while (i < callClose) {
          const ch = source[i];
          if (ch === '"' || ch === "'" || ch === "`") {
            i = skipQuoted(source, i) + 1;
            continue;
          }
          if (ch === "(" || ch === "[" || ch === "{") depth += 1;
          else if (ch === ")" || ch === "]" || ch === "}") {
            if (depth === 0) break;
            depth -= 1;
          } else if (depth === 0 && ch === ",") break;
          i += 1;
        }
        arrow = source.slice(argsStart, i).trim();
        callbackBody = source.slice(arrowIdx + 2, i).trim();
        const depMatch = /^\s*,\s*\[([^\]]*)\]/.exec(source.slice(i, callClose));
        if (depMatch) deps = depMatch[1];
      }
    }
    blocks.push({ index: match.index, raw: source.slice(match.index, callClose + 1), arrow, callbackBody, deps });
  }
  return blocks;
}

function extractJsxProp(source, tag, prop) {
  const tagIdx = source.indexOf(`<${tag}`);
  assert.ok(tagIdx >= 0, `缺少 <${tag}> 渲染标签`);
  const propIdx = source.indexOf(`${prop}={`, tagIdx);
  assert.ok(propIdx > tagIdx, `<${tag}> 缺少 ${prop}={...}`);
  const exprOpen = source.indexOf("{", propIdx);
  const exprClose = findMatching(source, exprOpen, "{", "}");
  assert.ok(exprClose > exprOpen, `无法定位 <${tag}> ${prop} 表达式`);
  return { expression: source.slice(exprOpen + 1, exprClose).trim(), start: propIdx, end: exprClose };
}

function parseArrow(expression, label) {
  const arrowIdx = expression.indexOf("=>");
  assert.ok(arrowIdx >= 0, `${label} 应为箭头函数`);
  let braceIdx = arrowIdx + 2;
  while (/\s/.test(expression[braceIdx])) braceIdx += 1;
  assert.equal(expression[braceIdx], "{", `${label} 应为块体箭头函数`);
  const close = findMatching(expression, braceIdx, "{", "}");
  assert.ok(close > braceIdx, `无法定位 ${label} 函数体`);
  return { arrow: expression.slice(0, close + 1).trim(), body: expression.slice(braceIdx + 1, close) };
}

const PROVIDER_DETAIL_SOURCE = readSource("pages/ProviderDetail.tsx");
const UPSTREAMS_SOURCE = readSource("pages/Upstreams.tsx");
const PROBE_DIALOG_SOURCE = readSource("components/app/ProviderProbeDialog.tsx");
const PROVIDERS_SOURCE = readSource("pages/Providers.tsx");
const APP_SOURCE = readSource("App.tsx");

// ── ProviderProbeDialog（命中 1） ─────────────────────────────────────────

function makeEndpoint(id, extra = {}) {
  return {
    id,
    provider_id: "p-1",
    model_name: "m-1",
    native_format: "openai_chat",
    upstream_model: "upstream-" + id,
    base_url: "https://upstream.invalid",
    model_kind: "chat",
    priority: 1,
    enabled: true,
    ...extra,
  };
}

function extractProbeResetSlice(source) {
  const startMarker = "const [rows, setRows] = useState";
  const endMarker = "const switchMode =";
  const start = source.indexOf(startMarker);
  assert.ok(
    start >= 0,
    "ProviderProbeDialog.tsx 需保留顶部 const [rows, setRows] = useState 声明（重置契约要求 rows/running/stream 与重置逻辑位于 switchMode 之前）"
  );
  const end = source.indexOf(endMarker, start);
  assert.ok(
    end > start,
    "ProviderProbeDialog.tsx 需保留 const switchMode = ... 且渲染期重置逻辑位于其之前（测试从该片段抽取执行）"
  );
  return source.slice(start, end);
}

function createProbeHarness(source = PROBE_DIALOG_SOURCE) {
  const code = strip(extractProbeResetSlice(source));
  const decls = [...code.matchAll(/const\s*\[\s*(\w+)\s*,\s*(\w+)\s*\]\s*=\s*useState\b/g)].map((m) => ({
    state: m[1],
    setter: m[2],
  }));
  const stateNames = decls.map((d) => d.state);
  for (const required of ["rows", "running", "stream"]) {
    assert.ok(
      stateNames.includes(required),
      `ProviderProbeDialog 顶部需保留 useState ${required}（当前状态：${stateNames.join(",") || "无"}）`
    );
  }
  const cells = [];
  // 同一 render 内多轮 pass 的 setter 调用需要被保留下来用于断言。
  const allCalls = [];
  function run({ open, endpoints }) {
    const before = allCalls.length;
    const result = renderWithCalls(open, endpoints);
    return { passes: result.passes, calls: allCalls.slice(before) };
  }
  function renderWithCalls(open, endpoints) {
    for (let pass = 0; pass < 50; pass += 1) {
      let index = 0;
      const passCalls = [];
      const useState = (initial) => {
        const i = index;
        index += 1;
        if (!(i in cells)) cells[i] = { value: initial };
        const cell = cells[i];
        const setter = (next) => {
          const prev = cell.value;
          cell.value = typeof next === "function" ? next(prev) : next;
          passCalls.push({ state: stateNames[i], setter: decls[i].setter, value: cell.value });
        };
        return [cell.value, setter];
      };
      const factory = new Function("open", "endpoints", "useState", code);
      factory(open, endpoints, useState);
      assert.equal(index, stateNames.length, "ProviderProbeDialog 渲染期不应条件调用 useState（hook 顺序必须稳定）");
      if (passCalls.length === 0) return { passes: pass + 1 };
      allCalls.push(...passCalls);
      if (pass === 49) {
        assert.fail("ProviderProbeDialog 渲染期重置未收敛：每次渲染都调用 setState，疑似按数组引用比较导致无限重渲染");
      }
    }
    assert.fail("unreachable");
  }
  function stateOf(name) {
    const idx = stateNames.indexOf(name);
    assert.ok(idx >= 0, `缺少状态 ${name}`);
    assert.ok(idx in cells, `状态 ${name} 尚未初始化，请先 render`);
    return cells[idx].value;
  }
  function seed(name, value) {
    const idx = stateNames.indexOf(name);
    assert.ok(idx >= 0, `缺少状态 ${name}`);
    if (!(idx in cells)) cells[idx] = { value };
    else cells[idx].value = value;
  }
  return { run, stateOf, seed, stateNames };
}

// ── ProviderDetail / Upstreams 取数拆分（命中 2、4） ───────────────────────

function makeProvider(id = "p-1") {
  return {
    id,
    name: "接入方 " + id,
    credential_ref: "ref-" + id,
    enabled: true,
    type: "openai",
    credential_mode: "stored",
  };
}

function createProviderDetailHarness(source = PROVIDER_DETAIL_SOURCE) {
  const fetchData = extractCallback(source, "fetchData");
  const load = extractCallback(source, "load");
  const setterMap = extractSetters(source);
  const state = {
    providers: [],
    endpoints: [],
    presetsState: { kind: "unavailable", detail: "读取中…" },
    refConfigured: new Map(),
    loading: true,
    error: null,
    probes: {},
  };
  const calls = [];
  const setters = {};
  for (const [setterName, stateKey] of Object.entries(setterMap)) {
    if (!(stateKey in state)) state[stateKey] = undefined;
    setters[setterName] = (updater) => {
      const prev = state[stateKey];
      const value = typeof updater === "function" ? updater(prev) : updater;
      state[stateKey] = value;
      calls.push({ setter: setterName, key: stateKey, value });
    };
  }
  const mockCalls = { providers: 0, endpoints: 0, presets: 0, gatewayConfig: 0 };
  const callsAtFetch = [];
  const deferredBuckets = { providers: [], endpoints: [], presets: [], gateway: [] };
  function defer(bucket) {
    const deferred = createDeferred();
    deferredBuckets[bucket].push(deferred);
    return deferred.promise;
  }
  const fetchProviders = () => {
    mockCalls.providers += 1;
    callsAtFetch.push(calls.length);
    return defer("providers");
  };
  const fetchEndpoints = () => {
    mockCalls.endpoints += 1;
    callsAtFetch.push(calls.length);
    return defer("endpoints");
  };
  const fetchPresets = () => {
    mockCalls.presets += 1;
    callsAtFetch.push(calls.length);
    return defer("presets");
  };
  const fetchGatewayConfig = () => {
    mockCalls.gatewayConfig += 1;
    return defer("gateway");
  };
  const baseScope = {
    ...setters,
    fetchProviders,
    fetchEndpoints,
    fetchPresets,
    fetchGatewayConfig,
    useCallback: (fn) => fn,
  };
  function renderFunctions() {
    const names = Object.keys(baseScope);
    const body = `${strip(fetchData.declaration)}\n${strip(load.declaration)}\nreturn { fetchData, load };`;
    return new Function(...names, body)(...names.map((name) => baseScope[name]));
  }
  function fetchDataFn() {
    return renderFunctions().fetchData();
  }
  function loadFn() {
    const result = renderFunctions().load();
    return result;
  }
  function resolve(bucket, value) {
    const list = deferredBuckets[bucket];
    assert.ok(list.length > 0, `没有待解析的 ${bucket} 请求`);
    const d = list.shift();
    d.resolve(value);
  }
  function reject(bucket, error) {
    const list = deferredBuckets[bucket];
    assert.ok(list.length > 0, `没有待拒绝的 ${bucket} 请求`);
    const d = list.shift();
    d.reject(error);
  }
  return {
    state,
    calls,
    mockCalls,
    callsAtFetch,
    fetchData: fetchDataFn,
    load: loadFn,
    resolve,
    reject,
    fetchDataDecl: fetchData,
    loadDecl: load,
  };
}

function createUpstreamsHarness(source = UPSTREAMS_SOURCE) {
  const fetchData = extractCallback(source, "fetchData");
  const load = extractCallback(source, "load");
  const setterMap = extractSetters(source);
  const state = {
    rows: [],
    providers: [],
    loading: true,
    error: null,
    probes: {},
  };
  const calls = [];
  const setters = {};
  for (const [setterName, stateKey] of Object.entries(setterMap)) {
    if (!(stateKey in state)) state[stateKey] = undefined;
    setters[setterName] = (updater) => {
      const prev = state[stateKey];
      const value = typeof updater === "function" ? updater(prev) : updater;
      state[stateKey] = value;
      calls.push({ setter: setterName, key: stateKey, value });
    };
  }
  const mockCalls = { endpoints: 0, providers: 0 };
  const callsAtFetch = [];
  const deferredBuckets = { endpoints: [], providers: [] };
  function defer(bucket) {
    const deferred = createDeferred();
    deferredBuckets[bucket].push(deferred);
    return deferred.promise;
  }
  const fetchEndpoints = () => {
    mockCalls.endpoints += 1;
    callsAtFetch.push(calls.length);
    return defer("endpoints");
  };
  const fetchProviders = () => {
    mockCalls.providers += 1;
    callsAtFetch.push(calls.length);
    return defer("providers");
  };
  const baseScope = {
    ...setters,
    fetchEndpoints,
    fetchProviders,
    useCallback: (fn) => fn,
  };
  function renderFunctions() {
    const names = Object.keys(baseScope);
    const body = `${strip(fetchData.declaration)}\n${strip(load.declaration)}\nreturn { fetchData, load };`;
    return new Function(...names, body)(...names.map((name) => baseScope[name]));
  }
  function fetchDataFn() {
    return renderFunctions().fetchData();
  }
  function loadFn() {
    return renderFunctions().load();
  }
  function resolve(bucket, value) {
    const list = deferredBuckets[bucket];
    assert.ok(list.length > 0, `没有待解析的 ${bucket} 请求`);
    list.shift().resolve(value);
  }
  function reject(bucket, error) {
    const list = deferredBuckets[bucket];
    assert.ok(list.length > 0, `没有待拒绝的 ${bucket} 请求`);
    list.shift().reject(error);
  }
  return {
    state,
    calls,
    mockCalls,
    callsAtFetch,
    fetchData: fetchDataFn,
    load: loadFn,
    resolve,
    reject,
    fetchDataDecl: fetchData,
    loadDecl: load,
  };
}

// ── ProviderDetail pricingDrafts（命中 3） ────────────────────────────────

function compileDraftsKey(source = PROVIDER_DETAIL_SOURCE) {
  const start = source.indexOf("const draftsKey =");
  assert.ok(
    start >= 0,
    "ProviderDetail.tsx 需声明 const draftsKey = ...（由 canReadPricing 与 provider?.id、modelNames 非空计算，条件不成立为空串）"
  );
  const semi = source.indexOf(";", start);
  assert.ok(semi > start, "无法定位 draftsKey 声明结束分号");
  const decl = strip(source.slice(start, semi + 1));
  return function computeDraftsKey(canReadPricing, provider, modelNames) {
    const modelsKey = modelNames.join("|");
    return new Function(
      "canReadPricing",
      "provider",
      "modelNames",
      "modelsKey",
      `${decl}\nreturn draftsKey;`
    )(canReadPricing, provider, modelNames, modelsKey);
  };
}

function compilePricingDerived(source = PROVIDER_DETAIL_SOURCE) {
  const start = source.indexOf("const pricingDrafts =");
  assert.ok(
    start >= 0,
    "ProviderDetail.tsx 需声明 const pricingDrafts = draftsKey && loadedDrafts.key === draftsKey ? loadedDrafts.list : []"
  );
  const semi = source.indexOf(";", start);
  assert.ok(semi > start, "无法定位 pricingDrafts 派生声明结束分号");
  const decl = strip(source.slice(start, semi + 1));
  return function computePricingDrafts(draftsKey, loadedDrafts) {
    return new Function("draftsKey", "loadedDrafts", `${decl}\nreturn pricingDrafts;`)(draftsKey, loadedDrafts);
  };
}

function extractPricingEffect(source = PROVIDER_DETAIL_SOURCE) {
  const effects = extractUseEffectBlocks(source).filter(
    (block) => block.callbackBody && block.callbackBody.includes("fetchDraftsForProvider")
  );
  assert.equal(effects.length, 1, `ProviderDetail.tsx 应恰有一个草案取数 useEffect（当前 ${effects.length} 个）`);
  return effects[0];
}

function createPricingEffectHarness(source = PROVIDER_DETAIL_SOURCE) {
  const keyFn = compileDraftsKey(source);
  const derivedFn = compilePricingDerived(source);
  const effect = extractPricingEffect(source);
  const loadedCell = { value: { key: "", list: [] } };
  const setCalls = [];
  const fetchCalls = [];
  const fetchDraftsForProvider = (providerId, modelNames) => {
    const deferred = createDeferred();
    fetchCalls.push({ providerId, modelNames, deferred });
    return deferred.promise;
  };
  const setLoadedDrafts = (updater) => {
    const prev = loadedCell.value;
    const value = typeof updater === "function" ? updater(prev) : updater;
    loadedCell.value = value;
    setCalls.push(value);
  };
  function start({ canReadPricing = true, provider = makeProvider("p-1"), modelNames = ["m-1", "m-2"] } = {}) {
    const draftsKey = keyFn(canReadPricing, provider, modelNames);
    const modelsKey = modelNames.join("|");
    const scope = {
      canReadPricing,
      provider,
      modelNames,
      modelsKey,
      draftsKey,
      loadedDrafts: loadedCell.value,
      setLoadedDrafts,
      fetchDraftsForProvider,
    };
    const names = Object.keys(scope);
    const callback = new Function(...names, `return (${strip(effect.arrow)});`)(...names.map((name) => scope[name]));
    const cleanup = callback();
    return { draftsKey, cleanup: typeof cleanup === "function" ? cleanup : () => {} };
  }
  function loaded() {
    return loadedCell.value;
  }
  function derived(draftsKey) {
    return derivedFn(draftsKey, loadedCell.value);
  }
  function key(canReadPricing, provider, modelNames) {
    return keyFn(canReadPricing, provider, modelNames);
  }
  return { start, loaded, derived, key, setCalls, fetchCalls, effect, derivedFn };
}

// ── 权限矩阵夹具（后端 MATRIX_ZH 真实口径，非只配放行角色） ────────────────

const MATRIX_SOURCE = readText(join(adminRoot, "server/auth/permissions.py"), "aigateway-admin/server/auth/permissions.py");

function parseBackendMatrix() {
  const start = MATRIX_SOURCE.indexOf("MATRIX_ZH");
  assert.ok(start >= 0, "server/auth/permissions.py 应声明 MATRIX_ZH");
  const end = MATRIX_SOURCE.indexOf("# 中文规则", start);
  assert.ok(end > start, "应能定位 MATRIX_ZH 结束位置");
  const rows = {};
  for (const line of MATRIX_SOURCE.slice(start, end).split("\n")) {
    const match = /^\s*"([a-z_.]+)":\s*\{([^}]*)\}/.exec(line);
    if (!match) continue;
    const cells = {};
    for (const cell of match[2].matchAll(/"([a-z_]+)":\s*"([^"]+)"/g)) cells[cell[1]] = cell[2];
    rows[match[1]] = cells;
  }
  return rows;
}

const BACKEND_MATRIX = parseBackendMatrix();

function realActionsFor(role, { bound = false } = {}) {
  const actions = [];
  for (const [action, cells] of Object.entries(BACKEND_MATRIX)) {
    const rule = cells[role];
    if (rule === "允许" || rule === "配置类" || rule === "价格与配额类") actions.push(action);
    else if ((rule === "仅绑定范围" || rule === "本组织相关") && bound) actions.push(action);
  }
  return actions;
}

function permsFor(role, { bound = false, ...extra } = {}) {
  return {
    role,
    actions: realActionsFor(role, { bound }),
    scope: role === "platform_admin" ? null : "org",
    accountId: "acct-self-514",
    adminOrgIds: [],
    managedTeamIds: [],
    ...extra,
  };
}

function matrixAllows(action, role) {
  return BACKEND_MATRIX[action]?.[role] === "允许";
}

// ── 测试 ──────────────────────────────────────────────────────────────────

test("AC-1 ProviderProbeDialog 结构：移除 useEffect，渲染期记录上次 {open,endpoints} 且无豁免注释", () => {
  const source = PROBE_DIALOG_SOURCE;
  assert.doesNotMatch(source, /\buseEffect\b/, "ProviderProbeDialog.tsx 不应再导入或调用 useEffect（命中 1 须靠渲染期重置消除）");
  const slice = extractProbeResetSlice(source);
  let hasRecordState = false;
  for (const decl of slice.matchAll(/const\s*\[\s*\w+\s*,\s*set\w+\s*\]\s*=\s*useState\b/g)) {
    const rest = slice.slice(decl.index + decl[0].length);
    const openParen = rest.indexOf("(");
    if (openParen < 0) continue;
    const closeParen = findMatching(rest, openParen, "(", ")");
    if (closeParen < 0) continue;
    const initializer = rest.slice(openParen + 1, closeParen).trim();
    if (/^\{[\s\S]*\bopen\b[\s\S]*\bendpoints\b[\s\S]*\}$/.test(initializer)) hasRecordState = true;
  }
  assert.ok(
    hasRecordState,
    "需用 state 记录上一次 { open, endpoints } 作为渲染期重置依据（放在 switchMode 之前的顶部片段，初始值不得等于首次 open=true 的 props）"
  );
  assert.doesNotMatch(source, /oxlint-disable|eslint-disable/, "ProviderProbeDialog.tsx 不得添加禁用/豁免注释");
  // 既有调用方与既有源码断言不因本次改动改变
  assert.match(source, /useState\(false\)/, "stream 默认非流式不变");
  assert.match(source, /probeEndpoint\(endpoint\.id, stream\)/, "按测法调用探测接口不变");
  assert.match(source, /for \(const endpoint of endpoints\)/, "逐条串行探测不变");
  assert.match(source, /probeVerdict\(row\.result\)/, "结论口径不变");
});

test("AC-1 ProviderProbeDialog 行为：首次打开重置等待态，关闭不重置，重开保留测法并重置", () => {
  const h = createProbeHarness();
  const e1 = makeEndpoint("e-1");
  const e2 = makeEndpoint("e-2");
  const first = h.run({ open: true, endpoints: [e1, e2] });
  assert.deepEqual(
    h.stateOf("rows").map((row) => [row.endpoint.id, row.state]),
    [
      ["e-1", "wait"],
      ["e-2", "wait"],
    ],
    "首次 open=true 即按线路重置等待态（状态记录初始值不得等于首次 props）"
  );
  assert.equal(h.stateOf("running"), false, "首次打开重置 running=false");
  assert.equal(h.stateOf("stream"), false, "默认非流式不变");
  assert.ok(first.calls.some((call) => call.state === "rows"), "首次打开调用 setRows 重置");

  h.seed("stream", true);
  h.seed("running", false);
  h.seed("rows", [
    { endpoint: e1, state: "done", result: { reachable: true } },
    { endpoint: e2, state: "wait" },
  ]);
  const closed = h.run({ open: false, endpoints: [e1, e2] });
  assert.equal(
    closed.calls.some((call) => ["rows", "running", "stream"].includes(call.state)),
    false,
    "open=false 不重置 rows/running/stream"
  );
  assert.equal(h.stateOf("stream"), true, "测法保持");
  assert.equal(h.stateOf("rows")[0].state, "done", "关闭保留已有结果");

  const closedChanged = h.run({ open: false, endpoints: [e1] });
  assert.equal(
    closedChanged.calls.some((call) => ["rows", "running", "stream"].includes(call.state)),
    false,
    "open=false 时线路集合变化也不重置"
  );
  assert.equal(h.stateOf("rows").length, 2, "关闭状态保留 rows");

  const reopened = h.run({ open: true, endpoints: [e1] });
  assert.equal(h.stateOf("stream"), true, "关闭再打开保留测法（stream 不重置）");
  assert.deepEqual(
    reopened.calls.map((call) => call.state).filter((state) => state === "stream"),
    [],
    "重开不写 setStream"
  );
  assert.deepEqual(
    h.stateOf("rows").map((row) => [row.endpoint.id, row.state]),
    [["e-1", "wait"]],
    "重开按当前线路重置等待态"
  );
  assert.equal(h.stateOf("running"), false, "重开重置 running=false");
});

test("AC-1 ProviderProbeDialog 行为：线路集合变化重置，新数组同内容不重置、不循环置状态", () => {
  const e1 = makeEndpoint("e-1");
  const e2 = makeEndpoint("e-2");
  const e3 = makeEndpoint("e-3");
  const h = createProbeHarness();
  h.run({ open: true, endpoints: [e1, e2] });
  h.seed("rows", [
    { endpoint: e1, state: "done" },
    { endpoint: e2, state: "done" },
  ]);
  h.seed("running", false);

  for (let i = 0; i < 5; i += 1) {
    const result = h.run({ open: true, endpoints: [{ ...e1 }, { ...e2 }] });
    assert.equal(result.passes, 1, `第 ${i + 1} 次同内容新数组渲染不应触发渲染期 setState`);
    assert.equal(result.calls.length, 0, "调用方每次渲染传新数组引用但内容不变时不得重置/循环置状态");
  }
  assert.equal(h.stateOf("rows")[0].state, "done", "同内容新数组不重置已有结果");

  const closedHarness = createProbeHarness();
  closedHarness.run({ open: false, endpoints: [] });
  for (let i = 0; i < 5; i += 1) {
    const result = closedHarness.run({ open: false, endpoints: [] });
    assert.equal(result.passes, 1, "Providers 每次渲染传新 [] 引用时 open=false 不触发 setState");
    assert.equal(result.calls.length, 0);
  }

  const changed = h.run({ open: true, endpoints: [{ ...e1 }, { ...e2 }, { ...e3 }] });
  assert.ok(changed.calls.some((call) => call.state === "rows"), "线路集合 id 变化触发重置");
  assert.deepEqual(
    h.stateOf("rows").map((row) => [row.endpoint.id, row.state]),
    [
      ["e-1", "wait"],
      ["e-2", "wait"],
      ["e-3", "wait"],
    ],
    "线路集合变化按新集合重置等待态"
  );
  assert.equal(h.stateOf("running"), false, "线路集合变化重置 running=false");
});

test("AC-2 ProviderProbeDialog 调用方不变：ProviderDetail/Providers 传参表达式保持原样", () => {
  const detailBlock = /<ProviderProbeDialog[\s\S]*?endpoints=\{own\}[\s\S]*?\/>/.exec(PROVIDER_DETAIL_SOURCE);
  assert.ok(detailBlock, "ProviderDetail.tsx 调用 ProviderProbeDialog 仍传 endpoints={own}");
  assert.match(detailBlock[0], /open=\{probeOpen\}/, "ProviderDetail.tsx 对话框 open 绑定不变");
  const providersBlock = /<ProviderProbeDialog[\s\S]*?endpoints=\{probeFor \? \(byProvider\.get\(probeFor\.id\) \?\? \[\]\) : \[\]\}[\s\S]*?\/>/.exec(
    PROVIDERS_SOURCE
  );
  assert.ok(
    providersBlock,
    "Providers.tsx 调用 ProviderProbeDialog 仍传 endpoints={probeFor ? (byProvider.get(probeFor.id) ?? []) : []}"
  );
  assert.match(providersBlock[0], /open=\{probeFor !== null\}/, "Providers.tsx 对话框 open 绑定不变");
});

test("AC-1 ProviderDetail 取数拆分结构：fetchData 仅异步 setState、load 同步重置、挂载 effect 只调 fetchData", () => {
  const source = PROVIDER_DETAIL_SOURCE;
  const fetchData = extractCallback(source, "fetchData");
  const load = extractCallback(source, "load");
  assert.match(fetchData.body, /Promise\.all\(\[fetchProviders\(\), fetchEndpoints\(\), fetchPresets\(\)\]\)/, "fetchData 发起与改前相同的三路取数");
  assert.match(fetchData.body, /fetchGatewayConfig\(\)/, "fetchData 保留网关配置读取");
  assert.match(fetchData.body, /\.catch\(/, "fetchData 保留错误处理");
  assert.match(fetchData.body, /\.finally\(/, "fetchData 保留收尾结束 loading");
  assert.doesNotMatch(fetchData.body, /setLoading\s*\(\s*true\s*\)/, "fetchData 不得同步 setLoading(true)（loading 重置留在 load）");
  assert.doesNotMatch(fetchData.body, /setProbes\s*\(/, "fetchData 不得同步 setProbes（probes 清空留在 load）");
  assert.doesNotMatch(fetchData.body, /\bload\s*\(/, "fetchData 不得调用 load");

  const loadingIdx = load.body.indexOf("setLoading(true)");
  const probesIdx = load.body.indexOf("setProbes({})");
  const fetchIdx = load.body.indexOf("fetchData()");
  assert.ok(loadingIdx >= 0, "load 保留同步 setLoading(true)");
  assert.ok(probesIdx >= 0, "load 保留同步 setProbes({})");
  assert.ok(fetchIdx >= 0, "load 在同步重置后调用 fetchData()");
  assert.ok(loadingIdx < probesIdx && probesIdx < fetchIdx, "load 顺序：setLoading(true) → setProbes({}) → fetchData()");
  assert.doesNotMatch(load.body, /Promise\.all\(|fetchProviders\(|fetchGatewayConfig\(/, "请求实现已移入 fetchData，load 只做同步重置与调用");

  const effects = extractUseEffectBlocks(source);
  const mountEffects = effects.filter((block) => block.callbackBody && /\bfetchData\s*\(/.test(block.callbackBody));
  assert.equal(mountEffects.length, 1, `挂载 effect 应恰有一个调用 fetchData()（当前 ${mountEffects.length} 个）`);
  assert.equal(mountEffects[0].callbackBody.trim(), "fetchData();", "挂载 useEffect 只调 fetchData()，不再调 load() 或在 effect 内同步 setState");
  assert.match(mountEffects[0].deps, /\bfetchData\b/, "挂载 effect 依赖含 fetchData");
  for (const block of effects) {
    assert.doesNotMatch(block.callbackBody || "", /setLoading\s*\(/, "任何 useEffect 内不得同步 setLoading");
    assert.doesNotMatch(block.callbackBody || "", /setProbes\s*\(/, "任何 useEffect 内不得同步 setProbes");
    assert.doesNotMatch(block.callbackBody || "", /\bload\s*\(/, "任何 useEffect 内不得调用 load()");
  }
  assert.match(
    source,
    /const\s*\[\s*loading\s*,\s*setLoading\s*\]\s*=\s*useState[^;]{0,80}?\(\s*true\s*\)/,
    "初始 loading=true 不变"
  );
  assert.match(
    source,
    /const\s*\[\s*probes\s*,\s*setProbes\s*\]\s*=\s*useState[^;]{0,100}?\(\s*\{\s*\}\s*\)/,
    "初始 probes={} 不变"
  );
});

test("AC-1 ProviderDetail fetchData 行为：直接调用不同步写状态，成功/失败/收尾与改前等价", async () => {
  const okPage = createProviderDetailHarness();
  okPage.fetchData();
  assert.equal(okPage.calls.length, 0, "直接调用 fetchData 不得同步 setState（挂载 effect 调用不触发同步状态写入）");
  assert.equal(okPage.mockCalls.providers, 1, "fetchData 发起 fetchProviders");
  assert.equal(okPage.mockCalls.endpoints, 1, "fetchData 发起 fetchEndpoints");
  assert.equal(okPage.mockCalls.presets, 1, "fetchData 发起 fetchPresets");
  assert.equal(okPage.mockCalls.gatewayConfig, 1, "fetchData 发起 fetchGatewayConfig");
  assert.ok(okPage.callsAtFetch.every((count) => count === 0), "fetchData 发起请求前不写任何状态");

  const provider = makeProvider("p-1");
  const endpoint = makeEndpoint("e-1", { provider_id: "p-1" });
  okPage.resolve("providers", [provider]);
  okPage.resolve("endpoints", { endpoints: [endpoint] });
  okPage.resolve("presets", { kind: "ok", presets: [] });
  okPage.resolve("gateway", { kind: "ok", info: { credential_refs: [{ name: "ref-a", configured: true }] } });
  await flush();
  await flush();
  assert.deepEqual(okPage.state.providers, [provider], "成功写 providers");
  assert.deepEqual(okPage.state.endpoints, [endpoint], "成功写 endpoints");
  assert.deepEqual(okPage.state.presetsState, { kind: "ok", presets: [] }, "成功写 presetsState");
  assert.equal(okPage.state.error, null, "成功清 error");
  assert.equal(okPage.state.loading, false, "finally 结束 loading");
  assert.equal(okPage.state.refConfigured.get("ref-a"), true, "网关配置 credential_refs 写 refConfigured");
  assert.ok(okPage.calls.some((call) => call.key === "error" && call.value === null), "成功分支 setError(null) 保留");
  assert.ok(okPage.calls.some((call) => call.key === "loading" && call.value === false), "异步 finally setLoading(false)");

  const failPage = createProviderDetailHarness();
  failPage.fetchData();
  assert.equal(failPage.calls.length, 0, "失败路径发起时同样不同步写状态");
  failPage.reject("providers", new Error("SENTINEL-514-PROVIDER-FETCH"));
  await flush();
  await flush();
  assert.equal(failPage.state.error, "SENTINEL-514-PROVIDER-FETCH", "失败写 error（信息与改前一致）");
  assert.equal(failPage.state.loading, false, "失败后 finally 结束 loading");
  assert.equal(failPage.calls.some((call) => ["providers", "endpoints", "presetsState"].includes(call.key)), false, "失败不写列表数据");
});

test("AC-1 ProviderDetail load 行为：事件刷新同步重置 loading/probes 后重新取数", async () => {
  const page = createProviderDetailHarness();
  page.state.loading = false;
  page.state.probes = { "e-old": { state: "loading" } };
  page.load();
  assert.equal(page.state.loading, true, "load 同步置 loading=true");
  assert.deepEqual(page.state.probes, {}, "load 同步清空旧探测 probes");
  assert.equal(page.calls[0].key, "loading", "第一处同步写入为 setLoading(true)");
  assert.equal(page.calls[0].value, true);
  assert.ok(page.calls.some((call) => call.key === "probes"), "同步写入 setProbes({})");
  assert.ok(page.callsAtFetch.length >= 3, "load 触发 fetchData 发起三路请求");
  assert.ok(page.callsAtFetch.every((count) => count >= 2), "同步重置发生在发起请求之前");
  assert.equal(page.mockCalls.gatewayConfig, 1, "load 同样触发网关配置读取");

  page.resolve("providers", [makeProvider("p-1")]);
  page.resolve("endpoints", { endpoints: [makeEndpoint("e-1")] });
  page.resolve("presets", { kind: "ok", presets: [] });
  page.resolve("gateway", { kind: "ok", info: { credential_refs: [] } });
  await flush();
  await flush();
  assert.equal(page.state.loading, false, "刷新完成后 loading=false");
});

test("AC-2 ProviderDetail 事件刷新调用方仍调 load：onRefresh、确认框与草案 Sheet onApplied", () => {
  const source = PROVIDER_DETAIL_SOURCE;
  const refresh = extractJsxProp(source, "ProviderModelManageDialog", "onRefresh").expression;
  assert.match(refresh, /\bload\(\)/, "ProviderModelManageDialog onRefresh 仍调 load()");
  assert.doesNotMatch(refresh, /fetchData/, "事件刷新不直接调 fetchData");
  const planApplied = parseArrow(extractJsxProp(source, "PlanApplyDialog", "onApplied").expression, "PlanApplyDialog onApplied");
  assert.match(planApplied.body, /\bload\(\)/, "PlanApplyDialog onApplied 仍调 load()");
  assert.match(planApplied.body, /setDraftQueryAfterApply\(lineDraftQuery\)/, "确认框应用后的草案查询接线保留");
  const sheetApplied = parseArrow(
    extractJsxProp(source, "OfficialPricingDraftSheet", "onApplied").expression,
    "OfficialPricingDraftSheet onApplied"
  );
  assert.match(sheetApplied.body, /\bload\(\)/, "OfficialPricingDraftSheet onApplied 仍调 load()");
});

test("AC-1 Upstreams 取数拆分结构：fetchData 仅异步 setState、load 同步重置、挂载 effect 只调 fetchData", () => {
  const source = UPSTREAMS_SOURCE;
  const fetchData = extractCallback(source, "fetchData");
  const load = extractCallback(source, "load");
  assert.match(fetchData.body, /Promise\.all\(\[fetchEndpoints\(\), fetchProviders\(\)\]\)/, "fetchData 发起与改前相同的两路取数");
  assert.match(fetchData.body, /\.catch\(/, "fetchData 保留错误处理");
  assert.match(fetchData.body, /\.finally\(/, "fetchData 保留收尾结束 loading");
  assert.doesNotMatch(fetchData.body, /setLoading\s*\(\s*true\s*\)/, "fetchData 不得同步 setLoading(true)（loading 重置留在 load）");
  assert.doesNotMatch(fetchData.body, /setProbes\s*\(/, "fetchData 不得同步 setProbes（probes 清空留在 load）");
  assert.doesNotMatch(fetchData.body, /\bload\s*\(/, "fetchData 不得调用 load");

  const loadingIdx = load.body.indexOf("setLoading(true)");
  const probesIdx = load.body.indexOf("setProbes({})");
  const fetchIdx = load.body.indexOf("fetchData()");
  assert.ok(loadingIdx >= 0, "load 保留同步 setLoading(true)");
  assert.ok(probesIdx >= 0, "load 保留同步 setProbes({})");
  assert.ok(fetchIdx >= 0, "load 在同步重置后调用 fetchData()");
  assert.ok(loadingIdx < probesIdx && probesIdx < fetchIdx, "load 顺序：setLoading(true) → setProbes({}) → fetchData()");
  assert.doesNotMatch(load.body, /Promise\.all\(|fetchEndpoints\(|fetchProviders\(/, "请求实现已移入 fetchData");

  const effects = extractUseEffectBlocks(source);
  const mountEffects = effects.filter((block) => block.callbackBody && /\bfetchData\s*\(/.test(block.callbackBody));
  assert.equal(mountEffects.length, 1, `挂载 effect 应恰有一个调用 fetchData()（当前 ${mountEffects.length} 个）`);
  assert.equal(mountEffects[0].callbackBody.trim(), "fetchData();", "挂载 useEffect 只调 fetchData()");
  assert.match(mountEffects[0].deps, /\bfetchData\b/, "挂载 effect 依赖含 fetchData");
  for (const block of effects) {
    assert.doesNotMatch(block.callbackBody || "", /setLoading\s*\(/, "任何 useEffect 内不得同步 setLoading");
    assert.doesNotMatch(block.callbackBody || "", /setProbes\s*\(/, "任何 useEffect 内不得同步 setProbes");
    assert.doesNotMatch(block.callbackBody || "", /\bload\s*\(/, "任何 useEffect 内不得调用 load()");
  }
  assert.match(
    source,
    /const\s*\[\s*loading\s*,\s*setLoading\s*\]\s*=\s*useState[^;]{0,80}?\(\s*true\s*\)/,
    "初始 loading=true 不变"
  );
  assert.match(
    source,
    /const\s*\[\s*probes\s*,\s*setProbes\s*\]\s*=\s*useState[^;]{0,100}?\(\s*\{\s*\}\s*\)/,
    "初始 probes={} 不变"
  );
});

test("AC-1 Upstreams fetchData/load 行为：同步重置、异步写入、错误与收尾与改前等价", async () => {
  const okPage = createUpstreamsHarness();
  okPage.fetchData();
  assert.equal(okPage.calls.length, 0, "直接调用 fetchData 不得同步 setState");
  assert.equal(okPage.mockCalls.endpoints, 1, "fetchData 发起 fetchEndpoints");
  assert.equal(okPage.mockCalls.providers, 1, "fetchData 发起 fetchProviders");
  assert.ok(okPage.callsAtFetch.every((count) => count === 0), "fetchData 请求发起前不写状态");

  const endpoint = makeEndpoint("e-1");
  const provider = makeProvider("p-1");
  okPage.resolve("endpoints", { endpoints: [endpoint] });
  okPage.resolve("providers", [provider]);
  await flush();
  await flush();
  assert.deepEqual(okPage.state.rows, [endpoint], "成功写 rows");
  assert.deepEqual(okPage.state.providers, [provider], "成功写 providers");
  assert.equal(okPage.state.error, null, "成功清 error");
  assert.equal(okPage.state.loading, false, "finally 结束 loading");
  assert.ok(okPage.calls.some((call) => call.key === "error" && call.value === null), "成功分支 setError(null) 保留");
  assert.ok(okPage.calls.some((call) => call.key === "loading" && call.value === false), "异步 finally setLoading(false)");

  const failPage = createUpstreamsHarness();
  failPage.fetchData();
  failPage.reject("endpoints", new Error("SENTINEL-514-UPSTREAMS-FETCH"));
  await flush();
  await flush();
  assert.equal(failPage.state.error, "SENTINEL-514-UPSTREAMS-FETCH", "失败写 error（信息与改前一致）");
  assert.equal(failPage.state.loading, false, "失败后 finally 结束 loading");
  assert.equal(failPage.calls.some((call) => ["rows", "providers"].includes(call.key)), false, "失败不写列表数据");

  const refreshPage = createUpstreamsHarness();
  refreshPage.state.loading = false;
  refreshPage.state.probes = { "e-old": { state: "done", result: { reachable: true } } };
  refreshPage.load();
  assert.equal(refreshPage.state.loading, true, "load 同步置 loading=true");
  assert.deepEqual(refreshPage.state.probes, {}, "load 同步清空旧探测 probes");
  assert.equal(refreshPage.calls[0].key, "loading", "第一处同步写入为 setLoading(true)");
  assert.equal(refreshPage.calls[0].value, true);
  assert.ok(refreshPage.calls.some((call) => call.key === "probes"), "同步写入 setProbes({})");
  assert.ok(refreshPage.callsAtFetch.every((count) => count >= 2), "同步重置发生在发起请求之前");
  refreshPage.resolve("endpoints", { endpoints: [] });
  refreshPage.resolve("providers", []);
  await flush();
  await flush();
  assert.equal(refreshPage.state.loading, false, "刷新完成后 loading=false");
});

test("AC-2 Upstreams 事件刷新调用方仍调 load：确认框 onApplied 与草案 Sheet", () => {
  const source = UPSTREAMS_SOURCE;
  const planApplied = parseArrow(extractJsxProp(source, "PlanApplyDialog", "onApplied").expression, "PlanApplyDialog onApplied");
  assert.match(planApplied.body, /\bload\(\)/, "PlanApplyDialog onApplied 仍调 load()");
  assert.match(planApplied.body, /setDraftQueryAfterApply\(lineDraftQuery\)/, "确认框应用后的草案查询接线保留");
  const sheetApplied = extractJsxProp(source, "OfficialPricingDraftSheet", "onApplied").expression;
  assert.equal(sheetApplied, "load", "OfficialPricingDraftSheet onApplied 仍为 load");
});

test("AC-1 pricingDrafts 结构：请求键状态 {key,list}、draftsKey 与渲染派生、无 setPricingDrafts 同步清空", () => {
  const source = PROVIDER_DETAIL_SOURCE;
  assert.doesNotMatch(source, /setPricingDrafts/, "ProviderDetail.tsx 不得再保留 setPricingDrafts 状态写入");
  const loadedDraftsInit = stateInitializer(source, "loadedDrafts");
  assert.ok(loadedDraftsInit, "需声明 const [loadedDrafts, setLoadedDrafts] = useState<{ key: string; list: PricingDraft[] }>(...)");
  assert.match(
    loadedDraftsInit,
    /^\{\s*key:\s*""\s*,\s*list:\s*\[\s*\]\s*\}$/,
    "草案结果状态需改为带请求键的 loadedDrafts { key, list }，初始 { key: \"\", list: [] }"
  );
  assert.match(source, /const\s+draftsKey\s*=/, "需声明 draftsKey");
  assert.match(source, /const\s+pricingDrafts\s*=/, "需声明渲染派生 pricingDrafts");
  assert.match(source, /\bloadedDrafts\.key\s*===\s*draftsKey\b/, "渲染派生按请求键匹配 loadedDrafts.key === draftsKey");
  assert.match(source, /\bloadedDrafts\.list\b/, "渲染派生取 loadedDrafts.list");

  const keyFn = compileDraftsKey(source);
  const p1 = { id: "p-1" };
  const p2 = { id: "p-2" };
  const stable = keyFn(true, p1, ["m-1", "m-2"]);
  assert.ok(typeof stable === "string" && stable.length > 0, "条件成立时 draftsKey 为非空请求键");
  assert.equal(keyFn(true, p1, ["m-1", "m-2"]), stable, "同条件 draftsKey 稳定（不随渲染变化）");
  assert.notEqual(keyFn(true, p2, ["m-1", "m-2"]), stable, "切换接入方 draftsKey 变化");
  assert.notEqual(keyFn(true, p1, ["m-1"]), stable, "线路模型集合变化 draftsKey 变化");
  assert.equal(keyFn(false, p1, ["m-1", "m-2"]), "", "canReadPricing=false 时 draftsKey 为空串");
  assert.equal(keyFn(true, null, ["m-1", "m-2"]), "", "无接入方时 draftsKey 为空串");
  assert.equal(keyFn(true, p1, []), "", "无线路模型时 draftsKey 为空串");

  const derive = compilePricingDerived(source);
  assert.deepEqual(derive(stable, { key: stable, list: [{ id: "d-1" }] }), [{ id: "d-1" }], "请求键匹配时派生草案列表");
  assert.deepEqual(derive("", { key: "", list: [{ id: "d-1" }] }), [], "draftsKey 为空时派生空列表（不依赖同步清空）");
  assert.deepEqual(derive(stable, { key: "other", list: [{ id: "d-1" }] }), [], "请求键不匹配时派生空列表，不显示旧键草案");
  assert.deepEqual(derive(stable, { key: "", list: [] }), [], "初始空结果派生空列表");

  const effect = extractPricingEffect(source);
  assert.match(effect.deps, /\bdraftsKey\b/, "草案取数 effect 依赖需包含 draftsKey");
  assert.equal(
    /\bprovider\b/.test(effect.deps) && /\bmodelNames\b/.test(effect.deps),
    false,
    "草案 effect 依赖不得同时列出 provider 与 modelNames：否则 react-hooks(exhaustive-deps) 从 4 降到 3，而其他规则计数与门禁上限不得变，quality_gate.py lint 会因「低于上限需改小 conf」失败（推荐依赖 [draftsKey]）"
  );
  assert.match(
    effect.callbackBody || "",
    /if\s*\([^)]*(?:!\s*draftsKey|draftsKey\s*===\s*""|draftsKey\.length\s*===\s*0)[^)]*\)\s*return\s*;/,
    "effect 在 draftsKey 为空时直接 return，不同步 setState 清空"
  );
  assert.match(effect.callbackBody || "", /setLoadedDrafts\(\s*\{\s*key:\s*draftsKey\s*,\s*list\s*\}\s*\)/, "effect 按 draftsKey 写回结果");
  assert.match(effect.callbackBody || "", /cancelled\s*=\s*true/, "卸载清理保留 cancelled 标志");
});

test("AC-1 pricingDrafts 行为：条件不成立不请求不写状态、切换请求键先空后新、旧响应不落地", async () => {
  const p1 = makeProvider("p-1");
  const p2 = makeProvider("p-2");
  const h = createPricingEffectHarness();

  const denied = h.start({ canReadPricing: false, provider: p1, modelNames: ["m-1"] });
  assert.equal(denied.draftsKey, "", "条件不成立 draftsKey 为空串");
  assert.equal(h.fetchCalls.length, 0, "draftsKey 为空时不请求草案");
  assert.equal(h.setCalls.length, 0, "draftsKey 为空时 effect 不写状态（不再同步清空）");
  denied.cleanup();

  const runA = h.start({ canReadPricing: true, provider: p1, modelNames: ["m-1", "m-2"] });
  assert.ok(runA.draftsKey.length > 0, "平台超管等可读角色 draftsKey 非空");
  assert.equal(h.fetchCalls.length, 1, "条件成立发起草案请求");
  assert.deepEqual([h.fetchCalls[0].providerId, h.fetchCalls[0].modelNames], ["p-1", ["m-1", "m-2"]], "按接入方与模型集合请求");
  assert.equal(h.setCalls.length, 0, "请求返回前不写状态");
  h.fetchCalls[0].deferred.resolve([{ id: "draft-a" }]);
  await flush();
  assert.deepEqual(h.loaded(), { key: runA.draftsKey, list: [{ id: "draft-a" }] }, "成功后按请求键写回列表");
  assert.deepEqual(h.derived(runA.draftsKey), [{ id: "draft-a" }], "当前请求键可派生新草案");

  runA.cleanup();
  const runB = h.start({ canReadPricing: true, provider: p2, modelNames: ["m-1", "m-2"] });
  assert.notEqual(runB.draftsKey, runA.draftsKey, "切换接入方请求键变化");
  assert.deepEqual(h.derived(runB.draftsKey), [], "切换接入方后新草案返回前派生空，不显示上一请求键旧草案");
  h.fetchCalls[1].deferred.resolve([{ id: "draft-b" }]);
  await flush();
  assert.deepEqual(h.derived(runB.draftsKey), [{ id: "draft-b" }], "新请求返回后按新键生效");

  // 线路模型集合变化同样先空后新
  runB.cleanup();
  const runModels = h.start({ canReadPricing: true, provider: p2, modelNames: ["m-1"] });
  assert.notEqual(runModels.draftsKey, runB.draftsKey, "线路模型集合变化请求键变化");
  assert.deepEqual(h.derived(runModels.draftsKey), [], "模型集合变化后新草案返回前派生空");
  runModels.cleanup();

  // 卸载/切换后旧响应不落地
  const stale = createPricingEffectHarness();
  const oldRun = stale.start({ canReadPricing: true, provider: p1, modelNames: ["m-1"] });
  oldRun.cleanup();
  const newRun = stale.start({ canReadPricing: true, provider: p2, modelNames: ["m-1"] });
  stale.fetchCalls[0].deferred.resolve([{ id: "draft-stale-old" }]);
  await flush();
  assert.equal(stale.setCalls.length, 0, "cleanup 后旧请求响应不写状态");
  assert.deepEqual(stale.derived(newRun.draftsKey), [], "旧键响应不覆盖新键派生");
  stale.fetchCalls[1].deferred.resolve([{ id: "draft-new" }]);
  await flush();
  assert.deepEqual(stale.derived(newRun.draftsKey), [{ id: "draft-new" }], "新请求响应正常落地");

  // 失败/403 回落空列表，不抛错
  const failing = createPricingEffectHarness();
  const failRun = failing.start({ canReadPricing: true, provider: p1, modelNames: ["m-1"] });
  failing.fetchCalls[0].deferred.reject(new Error("会话已失效（HTTP 403）"));
  await flush();
  assert.deepEqual(failing.loaded(), { key: failRun.draftsKey, list: [] }, "请求失败按当前请求键写空列表");
  assert.deepEqual(failing.derived(failRun.draftsKey), [], "失败后派生空，按钮隐藏而不是报错");
});

test("AC-1 pricingDrafts onApplied 行为：按当前 draftsKey 写回并刷新 load，失败不覆盖", async () => {
  const source = PROVIDER_DETAIL_SOURCE;
  const { expression } = extractJsxProp(source, "OfficialPricingDraftSheet", "onApplied");
  const { arrow, body } = parseArrow(expression, "OfficialPricingDraftSheet onApplied");
  assert.match(body, /\bload\(\)/, "onApplied 继续调用 load() 刷新页面数据");
  assert.doesNotMatch(body, /setPricingDrafts/, "onApplied 不得再写旧 setPricingDrafts");
  assert.match(body, /fetchDraftsForProvider\(provider\.id, modelNames\)/, "onApplied 仍按接入方与模型集合刷新草案");
  assert.match(body, /setLoadedDrafts\(\s*\{\s*key:\s*draftsKey\s*,\s*list\s*\}\s*\)/, "onApplied 按 draftsKey 写回草案结果");

  function runOnApplied({ draftsKey, provider, modelNames }) {
    const loadedCell = { value: { key: "", list: [] } };
    const loadCalls = [];
    const fetchCalls = [];
    const setCalls = [];
    const scope = {
      load: () => loadCalls.push(1),
      provider,
      modelNames,
      draftsKey,
      fetchDraftsForProvider: (providerId, names) => {
        const deferred = createDeferred();
        fetchCalls.push({ providerId, modelNames: names, deferred });
        return deferred.promise;
      },
      setLoadedDrafts: (updater) => {
        const value = typeof updater === "function" ? updater(loadedCell.value) : updater;
        loadedCell.value = value;
        setCalls.push(value);
      },
    };
    const names = Object.keys(scope);
    const fn = new Function(...names, `return (${strip(arrow)});`)(...names.map((name) => scope[name]));
    fn();
    return { loadedCell, loadCalls, fetchCalls, setCalls };
  }

  const provider = makeProvider("p-1");
  const modelNames = ["m-1"];
  const noKey = runOnApplied({ draftsKey: "", provider, modelNames });
  assert.equal(noKey.loadCalls.length, 1, "draftsKey 为空时 onApplied 仍刷新页面 load()");
  assert.equal(noKey.fetchCalls.length, 0, "draftsKey 为空（如无权限/无模型）时 onApplied 不刷新草案");
  assert.equal(noKey.setCalls.length, 0, "draftsKey 为空时 onApplied 不写状态");

  const keyed = runOnApplied({ draftsKey: "p-1|m-1", provider, modelNames });
  assert.equal(keyed.loadCalls.length, 1, "draftsKey 成立时 onApplied 调 load()");
  assert.equal(keyed.fetchCalls.length, 1, "draftsKey 成立时刷新草案一次");
  assert.deepEqual([keyed.fetchCalls[0].providerId, keyed.fetchCalls[0].modelNames], ["p-1", ["m-1"]]);
  keyed.fetchCalls[0].deferred.resolve([{ id: "draft-applied" }]);
  await flush();
  assert.deepEqual(keyed.setCalls, [{ key: "p-1|m-1", list: [{ id: "draft-applied" }] }], "onApplied 按 draftsKey 写回结果");

  const failed = runOnApplied({ draftsKey: "p-1|m-1", provider, modelNames });
  failed.fetchCalls[0].deferred.reject(new Error("SENTINEL-514-DRAFT-APPLY"));
  await flush();
  assert.equal(failed.setCalls.length, 0, "onApplied 刷新草案失败静默忽略，不写状态");

  // 按钮显隐与空态条件保持
  assert.match(source, /\{canReadPricing && pricingDrafts\.length > 0 \? \(/, "草案入口按钮仍按 canReadPricing && pricingDrafts.length > 0 显示");
  assert.match(source, /data-testid="provider-pricing-drafts"/, "草案入口按钮测试标记保留");
  assert.match(source, /setDraftSheetDrafts\(pricingDrafts\)/, "打开草案 Sheet 仍传入渲染派生 pricingDrafts");
});

test("AC-1 AC-2 权限矩阵逐角色：入口与能力判定不变，draftsKey 受 canReadPricing 门控，403 降级为空", async () => {
  const balanceModule = await import("../../src/lib/providerBalance.ts");
  const roleCases = [
    { label: "系统超管（platform_admin）", role: "platform_admin", bound: false, extra: {} },
    { label: "内部成员（internal_member）", role: "internal_member", bound: false, extra: {} },
    { label: "绑定组织管理员（org_admin）", role: "org_admin", bound: true, extra: { adminOrgIds: ["org-a"] } },
    { label: "团队管理员（org_member 绑定团队）", role: "org_member", bound: true, extra: { managedTeamIds: ["tm-a"] } },
    { label: "独立团队管理员（org_member 无绑定）", role: "org_member", bound: false, extra: { managedTeamIds: ["tm-standalone"] } },
    { label: "成本管理员（cost_admin）", role: "cost_admin", bound: false, extra: {} },
    { label: "内部只读（internal_readonly）", role: "internal_readonly", bound: false, extra: {} },
    { label: "运维（ops）", role: "ops", bound: false, extra: {} },
  ];
  const permissionSource = readSource("lib/permissions.ts");
  assert.match(permissionSource, /export function useCan\(\): \(action: string\) => boolean \{\s*const permissions = usePermissions\(\);\s*return \(action: string\) => permissions\.actions\.includes\(action\);/, "useCan 仍按 actions.includes 判定");
  assert.match(APP_SOURCE, /function RequireAction\(\{ action, children \}: \{ action: string; children: ReactNode \}\) \{\s*const can = useCan\(\);\s*return can\(action\) \? <>\{children\}<\/> : <Navigate to="\/security" replace \/>;/, "RequireAction 仍按 can(action) 放行、否则跳 /security");
  for (const route of ["providers", "providers/:id", "upstreams"]) {
    assert.match(
      APP_SOURCE,
      new RegExp(`<Route path="${route.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}" element=\\{<RequireAction action="config\\.read">`),
      `${route} 路由仍按 config.read 门控`
    );
  }
  assert.match(PROVIDER_DETAIL_SOURCE, /const canReadPricing = can\("config\.read"\);/, "canReadPricing 仍取 config.read");
  assert.match(PROVIDER_DETAIL_SOURCE, /const canWriteConfig = can\("config\.write"\);/, "canWriteConfig 仍取 config.write");
  assert.match(PROVIDER_DETAIL_SOURCE, /const canProbe = can\("probe\.run"\);/, "canProbe 仍取 probe.run");
  assert.match(PROVIDER_DETAIL_SOURCE, /const canReadBalance = canReadProviderBalance\(can\);/, "canReadBalance 仍走 canReadProviderBalance(can)");
  assert.match(PROVIDER_DETAIL_SOURCE, /\{canWriteConfig \? \(/, "管理模型入口仍按 canWriteConfig 显示");
  assert.match(PROVIDER_DETAIL_SOURCE, /\{canReadBalance \? \(/, "余额查询入口/面板仍按 canReadBalance 显示");
  assert.match(UPSTREAMS_SOURCE, /\{canProbe \? \(/, "模型与路由探测按钮仍按 canProbe 显示");
  assert.match(UPSTREAMS_SOURCE, /\{canWrite \? \(/, "模型与路由写入口仍按 canWrite 显示");
  // 能力探测/缺列判定不变：不把 403 或网关配置读取失败误判为缺列/缺能力
  assert.match(PROVIDER_DETAIL_SOURCE, /const endpointDisplayColumns = own\.length === 0 \|\| own\.some\(\(row\) => row\.input_modalities !== undefined\);/, "详情页展示列能力判定不变");
  assert.match(UPSTREAMS_SOURCE, /const endpointDisplayColumns = rows\.length === 0 \|\| rows\.some\(\(row\) => row\.input_modalities !== undefined\);/, "模型与路由展示列能力判定不变");
  assert.match(PROVIDER_DETAIL_SOURCE, /fetchGatewayConfig\(\)[\s\S]{0,400}?\.catch\(\(\) => undefined\)/, "网关配置读取失败静默降级，不影响页面可用性");
  assert.match(PROVIDER_DETAIL_SOURCE, /e instanceof Error \? e\.message : "测试失败"/, "探测失败展示可读错误信息（含 403 中文提示）");
  assert.match(UPSTREAMS_SOURCE, /e instanceof Error \? e\.message : "测试失败"/, "模型与路由探测失败展示可读错误信息");

  const keyFn = compileDraftsKey(PROVIDER_DETAIL_SOURCE);
  const harness = createPricingEffectHarness();
  for (const item of roleCases) {
    const permissions = permsFor(item.role, { bound: item.bound, ...item.extra });
    const can = (action) => permissions.actions.includes(action);
    for (const action of ["config.read", "config.write", "probe.run", "provider_balance.read"]) {
      const rule = BACKEND_MATRIX[action][item.role];
      assert.ok(rule === "允许" || rule === "禁止", `${item.label} 的 ${action} 规则应为允许/禁止（真实矩阵口径），当前：${rule}`);
      assert.equal(can(action), matrixAllows(action, item.role), `${item.label} 的 ${action} 能力与后端矩阵一致`);
    }
    const canReadPricing = can("config.read");
    assert.equal(canReadPricing, matrixAllows("config.read", item.role), `${item.label} 页面入口按 config.read 判定`);
    assert.equal(balanceModule.canReadProviderBalance(can), matrixAllows("provider_balance.read", item.role), `${item.label} 余额查询能力与后端矩阵一致`);
    assert.equal(keyFn(canReadPricing, { id: "p-1" }, ["m-1"]).length > 0, canReadPricing, `${item.label} draftsKey 受 canReadPricing 门控`);
    const beforeCalls = harness.setCalls.length;
    const beforeFetch = harness.fetchCalls.length;
    const run = harness.start({ canReadPricing, provider: makeProvider("p-1"), modelNames: ["m-1"] });
    assert.equal(harness.fetchCalls.length - beforeFetch, canReadPricing ? 1 : 0, `${item.label} 无 config.read 时不请求草案`);
    assert.equal(harness.setCalls.length - beforeCalls, 0, `${item.label} effect 初始不写草案状态`);
    if (canReadPricing) {
      assert.ok(run.draftsKey.length > 0, `${item.label} 可读时 draftsKey 非空`);
      // 403/失败降级：按当前键写空，派生空，不抛错
      harness.fetchCalls[harness.fetchCalls.length - 1].deferred.reject(new Error("会话已失效（HTTP 403）"));
      await flush();
      assert.deepEqual(harness.derived(run.draftsKey), [], `${item.label} 草案 403 时入口隐藏、不误报能力缺失`);
    } else {
      assert.equal(run.draftsKey, "", `${item.label} 不可读时 draftsKey 为空串`);
      assert.equal(harness.setCalls.length - beforeCalls, 0, `${item.label} 不可读时 effect 不写状态`);
    }
    run.cleanup();
  }
});

test("AC-1 lint 门禁配置不变：上限 94、.oxlintrc 规则、quality_gate.py 原样、无 oxlint-disable/豁免", () => {
  const confPath = join(repoRoot, "scripts/quality-gate.conf");
  const conf = readText(confPath, "scripts/quality-gate.conf");
  const values = {};
  for (const raw of conf.split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("#")) continue;
    const idx = line.indexOf("=");
    assert.ok(idx > 0, `quality-gate.conf 非法行：${line}`);
    const key = line.slice(0, idx).trim();
    assert.equal(Object.hasOwn(values, key), false, `quality-gate.conf 重复键：${key}`);
    values[key] = line.slice(idx + 1).trim();
  }
  // 本议题验收口径：上限必须保持不变（94 来源：设计文档背景与 scripts/quality-gate.conf 基线；
  // 后续若合入降低存量告警的 PR 并按门禁要求改小 conf，需在测试方案中同步更新本断言）。
  assert.equal(values.LINT_REACT_SET_STATE_IN_EFFECT_MAX, "94", "LINT_REACT_SET_STATE_IN_EFFECT_MAX 必须保持 94（不得调高放宽，也不得漏改小）");
  for (const key of [
    "LINT_REACT_ONLY_EXPORT_COMPONENTS_MAX",
    "LINT_REACT_HOOKS_EXHAUSTIVE_DEPS_MAX",
    "LINT_REACT_PURITY_MAX",
  ]) {
    assert.match(values[key] ?? "", /^\d+$/, `quality-gate.conf 需保留 ${key}`);
  }
  assert.doesNotMatch(conf, /set-state-in-effect/i, "quality-gate.conf 不得出现 set-state-in-effect 豁免项");

  const oxlintrcPath = join(adminRoot, ".oxlintrc.json");
  const oxlintrcText = readText(oxlintrcPath, "aigateway-admin/.oxlintrc.json");
  // .oxlintrc.json 在基线 808c6281 的 sha256：文件须原样不变（规则、插件、禁用面都不改）。
  assert.equal(
    sha256(oxlintrcText),
    "b4d344818a1e1bf43997e4744a9153c8eef770c98b58229cd86363dabb85ded4",
    ".oxlintrc.json 相对基线 808c6281 不得改动"
  );
  const oxlintrc = JSON.parse(oxlintrcText);
  assert.deepEqual(oxlintrc.plugins, ["react", "typescript", "oxc"], "oxlint 插件集合不变");
  assert.deepEqual(
    oxlintrc.rules,
    {
      "react/rules-of-hooks": "error",
      "react/only-export-components": ["warn", { allowConstantExport: true }],
    },
    "oxlint 规则配置不变"
  );
  assert.equal(Object.hasOwn(oxlintrc, "overrides"), false, "不得新增 overrides 豁免");
  assert.equal(Object.hasOwn(oxlintrc, "ignorePatterns"), false, "不得新增 ignorePatterns 豁免");
  assert.doesNotMatch(oxlintrcText, /oxlint-disable|eslint-disable|set-state-in-effect/, ".oxlintrc.json 不得包含禁用/豁免");

  const gatePath = join(repoRoot, "scripts/quality_gate.py");
  const gateText = readText(gatePath, "scripts/quality_gate.py");
  // quality_gate.py 在基线 808c6281 的 sha256：门禁脚本须原样不变。
  assert.equal(
    sha256(gateText),
    "3ca7427780640c8653e1979bfd0211644430bb3e3c3c15ff78b692af26735d4d",
    "scripts/quality_gate.py 相对基线 808c6281 不得改动"
  );
  assert.match(gateText, /if measured > baseline:/, "quality_gate.py 保留超上限即失败");
  assert.match(gateText, /比上限 \{baseline:g\} 低/, "quality_gate.py 保留低于上限需改小 conf 的规则");
  assert.match(gateText, /def lint_key\(code: str\) -> str:/, "quality_gate.py 保留规则名到基线键的映射");

  // 全仓前端源码与配置不得新增 oxlint-disable；既有 eslint-disable 只允许 react-hooks/exhaustive-deps 且不在三文件内。
  const disableHits = [];
  function walk(dir, rel) {
    for (const entry of readdirSync(dir, { withFileTypes: true })) {
      const child = join(dir, entry.name);
      const childRel = rel ? `${rel}/${entry.name}` : entry.name;
      if (entry.isDirectory()) walk(child, childRel);
      else if (/\.(?:ts|tsx|mjs|js|json)$/.test(entry.name)) {
        const text = readFileSync(child, "utf8");
        text.split("\n").forEach((line, index) => {
          if (/oxlint-disable|eslint-disable|set-state-in-effect/.test(line)) {
            disableHits.push({ file: childRel, line: index + 1, text: line.trim() });
          }
        });
      }
    }
  }
  walk(sourceRoot, "src");
  const oxlintDisable = disableHits.filter((hit) => /oxlint-disable/.test(hit.text));
  assert.deepEqual(oxlintDisable, [], "前端源码不得新增 oxlint-disable");
  const setStateMentions = disableHits.filter((hit) => /set-state-in-effect/.test(hit.text));
  assert.deepEqual(setStateMentions, [], "前端源码不得出现 set-state-in-effect 豁免/规则名");
  const eslintDisables = disableHits.filter((hit) => /eslint-disable/.test(hit.text));
  for (const hit of eslintDisables) {
    assert.match(hit.text, /eslint-disable(?:-next-line|-line)?\s+react-hooks\/exhaustive-deps$/, `只允许既有的 react-hooks/exhaustive-deps 豁免行：${hit.file}:${hit.line}`);
    for (const target of [
      "components/app/ProviderProbeDialog.tsx",
      "pages/ProviderDetail.tsx",
      "pages/Upstreams.tsx",
    ]) {
      assert.notEqual(hit.file, target, `${target} 不得有任何 eslint-disable/oxlint-disable`);
    }
  }
  for (const target of [
    "components/app/ProviderProbeDialog.tsx",
    "pages/ProviderDetail.tsx",
    "pages/Upstreams.tsx",
  ]) {
    const text = readSource(target);
    assert.doesNotMatch(text, /oxlint-disable|eslint-disable/, `${target} 不得添加禁用/豁免注释`);
    assert.doesNotMatch(text, /set-state-in-effect/, `${target} 不得出现 set-state-in-effect 豁免`);
  }
});

test("AC-1 CI 与依赖配置不变：lint:gate 脚本、CI 必需步骤、oxlint 版本范围与锁文件一致、无覆盖/补丁", () => {
  const packagePath = join(adminRoot, "package.json");
  const packageText = readText(packagePath, "aigateway-admin/package.json");
  const pkg = JSON.parse(packageText);
  assert.equal(pkg.scripts["lint:gate"], "oxlint -f json . | python3 ../scripts/quality_gate.py lint", "lint:gate 脚本命令不变");
  assert.equal(pkg.scripts.lint, "oxlint", "lint 脚本不变");
  assert.match(pkg.scripts["test:pure"], /^node --test scripts\/check-frontend-pure\.mjs$/, "前端纯函数测试入口不变");
  const range = pkg.devDependencies?.oxlint;
  assert.equal(typeof range, "string", "oxlint 仍为 devDependency");
  const rangeMatch = /^\^(1)\.(\d+)\.(\d+)$/.exec(range);
  assert.ok(rangeMatch, `oxlint 版本范围应保持 ^1.x.y（当前 ${range}）`);
  const minVersion = Number(rangeMatch[1]) * 10000 + Number(rangeMatch[2]) * 100 + Number(rangeMatch[3]);
  assert.ok(minVersion >= 19400, "oxlint 版本范围不得低于 1.94（不降级）");
  assert.doesNotMatch(packageText, /set-state-in-effect|oxlint-disable|eslint-disable/, "package.json 不得新增豁免/规则覆盖");
  assert.equal(pkg.overrides?.oxlint, undefined, "package.json 不得新增 oxlint overrides");
  assert.equal(pkg.resolutions?.oxlint, undefined, "package.json 不得新增 oxlint resolutions");

  const lockPath = join(adminRoot, "package-lock.json");
  const lockText = readText(lockPath, "aigateway-admin/package-lock.json");
  const lock = JSON.parse(lockText);
  assert.equal(lock.packages?.[""]?.devDependencies?.oxlint, range, "package-lock 根 devDependencies.oxlint 与 package.json 一致（未单边改版本）");
  const lockedOxlint = lock.packages?.["node_modules/oxlint"];
  assert.ok(lockedOxlint && typeof lockedOxlint.version === "string", "package-lock 保留 node_modules/oxlint 锁定");
  assert.match(lockedOxlint.version, /^1\.\d+\.\d+$/, "oxlint 锁版本仍为 1.x.y");
  assert.doesNotMatch(lockText, /set-state-in-effect|oxlint-disable/, "package-lock 不得包含豁免配置");

  const ciPath = join(repoRoot, ".github/workflows/ci.yml");
  const ci = readText(ciPath, ".github/workflows/ci.yml");
  assert.match(ci, /^\s{2}admin:\s*$/m, "CI 保留管理面 job");
  assert.match(ci, /^\s{2}gateway:\s*$/m, "CI 保留数据面 job");
  assert.match(ci, /^\s{2}deps:\s*$/m, "CI 保留依赖漏洞扫描 job");
  const lintStep = /- name: 前端 lint（存量告警只许减少）\n\s+run: npm run lint:gate/.exec(ci);
  assert.ok(lintStep, "CI 保留前端 lint 门禁步骤并执行 npm run lint:gate");
  assert.doesNotMatch(ci, /run: npm run lint:gate\s*\|\|\s*true/, "CI 不得吞掉 lint:gate 失败");
  assert.doesNotMatch(ci, /continue-on-error:\s*true/, "CI 不得对任何步骤设置 continue-on-error");
  assert.match(ci, /run: node --test scripts\/check-frontend-pure\.mjs/, "CI 保留前端纯函数单测");
  assert.match(ci, /run: npm run build/, "CI 保留前端构建");
  assert.match(ci, /python3 scripts\/quality_gate\.py compare/, "CI 保留门槛基线只升不降对比");
  assert.match(ci, /name: 安装管理面依赖\n\s+run: \|\n\s+uv sync --locked\n\s+npm ci/, "CI 仍用 npm ci + --locked 安装（不跳过锁文件）");
});
