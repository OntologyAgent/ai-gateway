import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { registerHooks, stripTypeScriptTypes } from "node:module";

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith("@/")) {
      return nextResolve(new URL("../../src/" + specifier.slice(2) + ".ts", import.meta.url).href, context);
    }
    return nextResolve(specifier, context);
  },
});

// 议题 #545：密钥列表筛选连续切换时忽略过期响应（只在 pages/Keys.tsx 页内用递增请求序号）。
// 设计：docs/design/545-密钥列表筛选过期响应忽略.md；测试方案：docs/test/545-密钥列表筛选过期响应忽略.md。
// 契约（实现需对齐，测试方案与交付说明写清）：
// - Keys.tsx 组件内声明 const <seqRef> = useRef(0)（或 useRef<number>(0)）作请求序号，仅用于本页列表加载；
// - load 发起时同步执行：const seq = ++<seqRef>.current（等价捕获递增后的序号）、清空选择、setLoading(true)、
//   setError(null)、loadQuotas()、fetchKeys(filter)；
// - 成功（.then）、失败（.catch）、收尾（.finally）三处分支都要先比对 seq 与 <seqRef>.current，
//   旧请求不写任何状态（含 loading）；
// - useEffect 清理里推进序号（return () => { <seqRef>.current += 1; } 或等价），卸载后旧响应不落地；
// - loadQuotas 不纳入序号校验；不新增防抖/取消信号，不改共享 fetchKeys/keyErrorFromResponse/identityErrorText/TableState/文案。
// 测试方式：无 jsdom/组件渲染环境，从 Keys.tsx 源码抽取 load/loadQuotas/cleanup 在 Node 中实际执行（mock fetchKeys/fetchQuotas
// 用可控 deferred），结合源码结构断言；真实浏览器可控延迟步骤见测试方案人工验收部分。
const keys = await import("../../src/lib/keys.ts");
const batch = await import("../../src/lib/batch.ts");
const identity = await import("../../src/lib/identity.ts");

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));

function readSource(relativePath) {
  const full = join(sourceRoot, relativePath);
  assert.equal(existsSync(full), true, `缺少前端源文件 ${relativePath}`);
  return readFileSync(full, "utf8");
}

const KEYS_SOURCE = readSource("pages/Keys.tsx");

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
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

function locateCallback(source, name) {
  const re = new RegExp(`const\\s+${name}\\s*=\\s*useCallback\\s*\\(`);
  const match = re.exec(source);
  assert.ok(match, `Keys.tsx 需保留 const ${name} = useCallback(...)`);
  const openParen = source.indexOf("(", match.index + match[0].length - 1);
  const closeParen = findMatching(source, openParen, "(", ")");
  assert.ok(closeParen > openParen, `无法定位 ${name} 的 useCallback 结束括号`);
  return {
    declaration: source.slice(match.index, closeParen + 1) + ";",
    body: source.slice(openParen + 1, closeParen),
    index: match.index,
  };
}

function extractNumericRefs(source) {
  return [...source.matchAll(/const\s+(\w+)\s*=\s*useRef(?:<[^;=]*>)?\s*\(\s*0\s*\)/g)].map((m) => m[1]);
}

function incrementPattern(refName) {
  const r = escapeRegExp(refName);
  return `(?:${r}\\.current\\s*\\+\\+|\\+\\+\\s*${r}\\.current|${r}\\.current\\s*\\+=\\s*1|${r}\\.current\\s*=\\s*${r}\\.current\\s*\\+\\s*1)`;
}

function findSequenceRef(source) {
  const load = locateCallback(source, "load");
  const refs = extractNumericRefs(source);
  const candidates = refs.filter((name) => new RegExp(incrementPattern(name)).test(load.body));
  assert.equal(
    candidates.length,
    1,
    `Keys.tsx 需声明 const <seqRef> = useRef(0)（或 useRef<number>(0)）作请求序号并在 load 中递增；当前候选：${candidates.join(",") || "无"}`,
  );
  return { refName: candidates[0], refs, load };
}

function extractSetters(source) {
  const map = {};
  for (const m of source.matchAll(/const\s*\[\s*(\w+)\s*,\s*(set\w+)\s*\]\s*=\s*useState/g)) {
    map[m[2]] = m[1];
  }
  return map;
}

function extractUseEffectBlocks(source) {
  const blocks = [];
  const re = /\buseEffect\s*\(/g;
  let match;
  while ((match = re.exec(source))) {
    const openParen = source.indexOf("(", match.index + "useEffect".length);
    const closeParen = findMatching(source, openParen, "(", ")");
    if (closeParen > openParen) blocks.push(source.slice(openParen + 1, closeParen));
  }
  return blocks;
}

function sliceArrow(text, arrowStart) {
  const m = /^\(\s*\)\s*=>\s*/.exec(text.slice(arrowStart));
  if (!m) return null;
  const bodyStart = arrowStart + m[0].length;
  if (text[bodyStart] === "{") {
    const close = findMatching(text, bodyStart, "{", "}");
    if (close < 0) return null;
    return text.slice(arrowStart, close + 1);
  }
  let depth = 0;
  let i = bodyStart;
  for (; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "(" || ch === "[" || ch === "{") depth += 1;
    else if (ch === ")" || ch === "]" || ch === "}") {
      if (depth === 0) break;
      depth -= 1;
    } else if (depth === 0 && (ch === ";" || ch === ",")) break;
  }
  return text.slice(arrowStart, i).trim();
}

// 从 useEffect 里找推进序号的卸载清理箭头函数（return () => {...} 或 useEffect(() => () => {...})）。
function extractCleanupArrows(source, refName) {
  const inc = new RegExp(incrementPattern(refName));
  const candidates = [];
  for (const block of extractUseEffectBlocks(source)) {
    const returnRe = /return\s*(\(\s*\)\s*=>\s*)/g;
    let m;
    while ((m = returnRe.exec(block))) {
      const arrowStart = m.index + m[0].length - m[1].length;
      const arrow = sliceArrow(block, arrowStart);
      if (arrow && inc.test(arrow)) candidates.push(arrow);
    }
    const direct = /^\s*(?:async\s+)?\(\s*\)\s*=>\s*(?:return\s+)?(\(\s*\)\s*=>\s*)/.exec(block);
    if (direct) {
      const arrowStart = direct[0].length - direct[1].length;
      const arrow = sliceArrow(block, arrowStart);
      if (arrow && inc.test(arrow)) candidates.push(arrow);
    }
  }
  return candidates;
}

function stripTs(code) {
  try {
    return stripTypeScriptTypes(code, { mode: "strip" });
  } catch {
    return code;
  }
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

function makeKey(id, status = "active", extra = {}) {
  return { id, status, enabled: status === "active", ...extra };
}

function derivedCounts(rows) {
  return {
    total: rows.length,
    active: rows.filter((row) => row.status === "active").length,
    revoked: rows.filter((row) => row.status === "revoked").length,
  };
}

// 把 Keys.tsx 里的 load/loadQuotas 声明原样取出来，在可控延迟 mock 下实际执行；
// 每次 load(filter) 对应一次 React 重渲染（重新求值 useCallback，共享同一组 refs 与状态）。
function createKeysPageHarness(source = KEYS_SOURCE) {
  const loadQuotasDecl = locateCallback(source, "loadQuotas").declaration;
  const loadDecl = locateCallback(source, "load").declaration;
  const refNames = extractNumericRefs(source);
  const refs = Object.fromEntries(refNames.map((name) => [name, { current: 0 }]));
  const setterMap = extractSetters(source);
  const state = {
    rows: [],
    usage: null,
    loading: true,
    error: null,
    selected: new Set(),
    quotaPolicies: [],
    quotaError: null,
    expirySupported: null,
  };
  const calls = [];
  const setters = {};
  for (const [setterName, stateKey] of Object.entries(setterMap)) {
    if (!(stateKey in state)) state[stateKey] = undefined;
    setters[setterName] = (updater) => {
      const prev = state[stateKey];
      const value = typeof updater === "function" ? updater(prev) : updater;
      state[stateKey] = value;
      calls.push({ setter: setterName, value });
    };
  }
  const fetchKeysCalls = [];
  const fetchQuotasCalls = [];
  const fetchKeysImpl = (filter) => {
    const deferred = createDeferred();
    fetchKeysCalls.push({ filter, deferred });
    return deferred.promise;
  };
  const fetchQuotasImpl = () => {
    const deferred = createDeferred();
    fetchQuotasCalls.push({ deferred });
    return deferred.promise;
  };
  const baseScope = () => ({
    ...refs,
    ...setters,
    fetchKeys: fetchKeysImpl,
    fetchQuotas: fetchQuotasImpl,
    useCallback: (fn) => fn,
  });
  function render(filter) {
    const scope = { ...baseScope(), filter };
    const names = Object.keys(scope);
    const body = `${stripTs(loadQuotasDecl)}\n${stripTs(loadDecl)}\nreturn { load, loadQuotas };`;
    const factory = new Function(...names, body);
    return factory(...names.map((name) => scope[name]));
  }
  function load(filter = {}) {
    const { load: loadFn } = render(filter);
    return loadFn();
  }
  function unmount() {
    const scope = { ...baseScope(), filter: {} };
    const names = Object.keys(scope);
    let ran = 0;
    for (const refName of refNames) {
      for (const arrow of extractCleanupArrows(source, refName)) {
        const cleanup = new Function(...names, `return (${stripTs(arrow)});`)(...names.map((name) => scope[name]));
        cleanup();
        ran += 1;
      }
    }
    assert.ok(
      ran > 0,
      `Keys.tsx 需在 useEffect 清理里推进请求序号（如 return () => { <seqRef>.current += 1; }），当前未找到（候选 ref：${refNames.join(",") || "无"}）`,
    );
  }
  function seed(patch) {
    for (const [key, value] of Object.entries(patch)) {
      if (!(key in state)) throw new Error(`harness 状态缺少 ${key}`);
      state[key] = value;
    }
  }
  return { state, calls, refs, fetchKeysCalls, fetchQuotasCalls, load, unmount, seed };
}

test("AC-1 发起新条件：立即清空选择、置加载、清旧错误并保留旧行，不防抖即发请求", () => {
  const page = createKeysPageHarness();
  const oldRows = [makeKey("k-old-1", "active")];
  const oldUsage = { available: true, timezone_label: "UTC", window_days: 7 };
  page.seed({
    rows: oldRows,
    usage: oldUsage,
    loading: false,
    selected: new Set(["k-old-1"]),
    error: { code: "keys_unreadable", message: "SENTINEL-545-OLD-ERROR" },
  });
  page.load({ status: "revoked" });

  assert.equal(page.state.selected.size, 0, "新条件发起清空选择（保留既有行为）");
  assert.equal(page.state.loading, true, "新条件发起置 loading");
  assert.equal(page.state.error, null, "新条件发起立即清除上一条件的错误，不等新响应");
  assert.deepEqual(page.state.rows, oldRows, "发起时不清空旧行");
  assert.equal(page.fetchKeysCalls.length, 1, "发起即请求，不防抖");
  assert.deepEqual(page.fetchKeysCalls[0].filter, { status: "revoked" }, "筛选参数原样传给 fetchKeys");
  assert.ok(page.calls.some((call) => call.setter === "setSelected"), "发起时调用 setSelected 清空选择");
  assert.ok(page.calls.some((call) => call.setter === "setLoading" && call.value === true), "发起时 setLoading(true)");
  assert.ok(page.calls.some((call) => call.setter === "setError" && call.value === null), "发起时 setError(null) 清旧错误");
  assert.equal(page.calls.some((call) => call.setter === "setRows"), false, "发起时不得 setRows([]) 清空旧行");
  assert.equal(/setTimeout\s*\(|setInterval\s*\(|\bdebounce\s*\(/i.test(KEYS_SOURCE), false, "Keys.tsx 不新增防抖/定时器");
});

test("AC-1 等待期保留旧行与计数「—」：loading 占位且旧错误不再显示", () => {
  const page = createKeysPageHarness();
  const oldRows = [makeKey("k-old-1", "active"), makeKey("k-old-2", "revoked")];
  page.seed({
    rows: oldRows,
    loading: false,
    selected: new Set(["k-old-1"]),
    error: { code: "keys_unreadable", message: "SENTINEL-545-OLD-ERROR" },
  });
  page.load({ org: "org-a" });
  assert.deepEqual(page.state.rows, oldRows, "等待期保留上一份行");
  assert.equal(page.state.loading, true, "等待期保持 loading，计数显示占位");
  assert.equal(page.state.error, null, "等待期不显示上一条件遗留错误");
  assert.equal(page.fetchKeysCalls.length, 1, "新请求立即发出");
  page.load({ org: "org-b" });
  assert.equal(page.fetchKeysCalls.length, 2, "连续快速切换仍立即各发一次请求");
  assert.deepEqual(page.state.rows, oldRows, "连续切换等待期间仍保留上一份行");
  assert.equal(page.state.loading, true, "两次请求都未返回时 loading 保持为真");

  assert.match(KEYS_SOURCE, /共 \{loading \? "—" : rows\.length\} 个/, "顶部计数共 N 个在 loading 时显示「—」");
  assert.match(KEYS_SOURCE, /启用中 \{loading \? "—" : active\}/, "启用中计数在 loading 时显示「—」");
  assert.match(KEYS_SOURCE, /已吊销 \{loading \? "—" : revoked\}/, "已吊销计数在 loading 时显示「—」");
  assert.match(KEYS_SOURCE, /const active = rows\.filter\(\(row\) => row\.status === "active"\)\.length;/, "启用中由最新 rows 派生");
  assert.match(KEYS_SOURCE, /const revoked = rows\.filter\(\(row\) => row\.status === "revoked"\)\.length;/, "已吊销由最新 rows 派生");
  const loadingBranch = KEYS_SOURCE.indexOf('{loading && rows.length === 0 ? (');
  const errorBranch = KEYS_SOURCE.indexOf(') : error ? (');
  const emptyBranch = KEYS_SOURCE.indexOf(') : rows.length === 0 ? (');
  assert.ok(loadingBranch >= 0, "保留 loading 分支");
  assert.ok(errorBranch > loadingBranch, "整表错误分支在 loading 分支之后");
  assert.ok(emptyBranch > errorBranch, "整表错误分支在空态之前渲染（覆盖旧行）");
  assert.match(KEYS_SOURCE, /kind="loading" title="读取密钥库…"/, "无旧行时显示读取骨架");
});

test("AC-1 快速连续切换：旧成功后到不覆盖最新行、计数与近况", async () => {
  const page = createKeysPageHarness();
  const rowsOld = [makeKey("k-wide-1", "active"), makeKey("k-wide-2", "active")];
  const rowsNew = [makeKey("k-narrow-1", "revoked")];
  const usageNew = { available: true, timezone_label: "Asia/Shanghai", window_days: 7 };
  const usageOld = { available: false, timezone_label: "UTC", window_days: 7, reason: "usage_db_unavailable" };
  page.load({});
  page.load({ type: "personal" });
  assert.equal(page.fetchKeysCalls.length, 2, "连续切换立即各发一次请求，不防抖");
  assert.deepEqual(page.fetchKeysCalls.map((call) => call.filter), [{}, { type: "personal" }], "两次请求各自带当时筛选条件");
  const [oldReq, newReq] = page.fetchKeysCalls;

  newReq.deferred.resolve({ keys: rowsNew, usage: usageNew });
  await flush();
  assert.deepEqual(page.state.rows, rowsNew);
  assert.deepEqual(page.state.usage, usageNew);
  assert.equal(page.state.error, null);
  assert.equal(page.state.loading, false);
  assert.deepEqual(derivedCounts(page.state.rows), { total: 1, active: 0, revoked: 1 }, "计数与最新行一致");

  const mark = page.calls.length;
  oldReq.deferred.resolve({ keys: rowsOld, usage: usageOld });
  await flush();
  assert.equal(page.calls.length, mark, "过期旧成功响应不写任何状态");
  assert.deepEqual(page.state.rows, rowsNew, "旧成功不覆盖最新行");
  assert.deepEqual(page.state.usage, usageNew, "旧成功不覆盖最新近况信息");
  assert.equal(page.state.loading, false);
  assert.deepEqual(derivedCounts(page.state.rows), { total: 1, active: 0, revoked: 1 }, "计数只对应最新条件结果");
});

test("AC-1 不同归属/状态条件：旧成功后到只认最后一次筛选", async () => {
  const combos = [
    { name: "宽→窄", first: {}, second: { type: "personal" } },
    { name: "归属→状态", first: { org: "org-a" }, second: { status: "revoked" } },
    { name: "团队→用户", first: { team: "tm-a" }, second: { user: "u-b" } },
    { name: "服务账号→项目+Agent", first: { service_account: true }, second: { project: "p-a", agent: "ag-a" } },
  ];
  for (const combo of combos) {
    const page = createKeysPageHarness();
    page.load(combo.first);
    page.load(combo.second);
    assert.equal(page.fetchKeysCalls.length, 2, `${combo.name}: 立即各发一次请求`);
    const [firstReq, secondReq] = page.fetchKeysCalls;
    const secondRows = [makeKey(`k-second-${combo.name}`, "active")];
    const secondUsage = { available: true, timezone_label: "UTC", window_days: 7 };
    secondReq.deferred.resolve({ keys: secondRows, usage: secondUsage });
    await flush();
    const mark = page.calls.length;
    firstReq.deferred.resolve({ keys: [makeKey(`k-first-${combo.name}`, "revoked")], usage: { available: false, window_days: 7 } });
    await flush();
    assert.equal(page.calls.length, mark, `${combo.name}: 过期响应不写状态`);
    assert.deepEqual(page.state.rows, secondRows, `${combo.name}: 只展示最后一次筛选结果`);
    assert.deepEqual(page.state.usage, secondUsage, `${combo.name}: 近况信息只来自最后一次筛选`);
    assert.equal(page.state.error, null, `${combo.name}: 旧成功不引入错误`);
    assert.equal(page.state.loading, false, `${combo.name}: 最新请求已收尾`);
  }
});

test("AC-1 旧失败晚到不覆盖最新成功，最新失败整表错误覆盖旧行且 usage 保持", async () => {
  // 旧失败晚到：不得覆盖最新成功
  const page = createKeysPageHarness();
  page.load({ team: "tm-a" });
  page.load({ status: "active" });
  const [oldReq, newReq] = page.fetchKeysCalls;
  const rowsNew = [makeKey("k-new", "active")];
  const usageNew = { available: true, timezone_label: "UTC", window_days: 7 };
  newReq.deferred.resolve({ keys: rowsNew, usage: usageNew });
  await flush();
  const mark = page.calls.length;
  oldReq.deferred.reject(Object.assign(new Error("SENTINEL-545-OLD-FAIL"), { code: "keys_unreadable" }));
  await flush();
  assert.equal(page.calls.length, mark, "旧失败不得写 error/loading 等任何状态");
  assert.equal(page.state.error, null, "旧失败不覆盖最新成功");
  assert.deepEqual(page.state.rows, rowsNew);
  assert.equal(page.state.loading, false);

  // 最新失败：整表错误覆盖旧行（分支顺序），usage 保持既有
  const page2 = createKeysPageHarness();
  const oldRows = [makeKey("k-still", "active")];
  const oldUsage = { available: true, timezone_label: "UTC", window_days: 7 };
  page2.load({ type: "team" });
  page2.fetchKeysCalls[0].deferred.resolve({ keys: oldRows, usage: oldUsage });
  await flush();
  page2.load({ type: "personal" });
  const mark2 = page2.calls.length;
  page2.fetchKeysCalls[1].deferred.reject(Object.assign(new Error("SENTINEL-545-LATEST-FAIL"), { code: "keys_unreadable" }));
  await flush();
  assert.deepEqual(page2.state.error, { code: "keys_unreadable", message: "SENTINEL-545-LATEST-FAIL" }, "最新失败写 error");
  assert.equal(page2.state.loading, false, "最新失败收尾 loading=false");
  assert.deepEqual(page2.state.rows, oldRows, "最新失败不覆盖/清空旧行（由整表错误分支覆盖渲染）");
  assert.deepEqual(page2.state.usage, oldUsage, "最新失败保持既有 usage");
  assert.equal(
    page2.calls.slice(mark2).some((call) => call.setter === "setRows" || call.setter === "setUsage"),
    false,
    "最新失败不写 rows/usage",
  );

  const errorBranch = KEYS_SOURCE.indexOf(') : error ? (');
  const emptyBranch = KEYS_SOURCE.indexOf(') : rows.length === 0 ? (');
  assert.ok(errorBranch > 0 && emptyBranch > errorBranch, "整表错误态在空态之前渲染并覆盖旧行");
  assert.match(KEYS_SOURCE, /title=\{storeError \? storeError\[0\] : error\.code === "invalid_parameters" \? "筛选参数不合法" : "读取失败"\}/, "错误标题文案沿用");
  assert.match(KEYS_SOURCE, /description=\{storeError \? storeError\[1\] : error\.message\}/, "错误描述沿用");
  assert.match(KEYS_SOURCE, /detail=\{error\.code === "invalid_parameters" \? undefined : error\.code\}/, "错误详情沿用");
  assert.match(KEYS_SOURCE, /const storeError = error \? \(STORE_ERRORS\[error\.code\] \?\? identityErrorText\(error\.code\)\) : null;/, "错误文案映射沿用 STORE_ERRORS 与 identityErrorText");
  assert.match(KEYS_SOURCE, /const usageWhy = usage && !usage\.available \? \(usageUnavailableWhy\[usage\.reason \?\? ""\] \?\? "用量库不可用"\) : null;/, "usage 说明仍由 usage 派生");
});

test("AC-1 旧 finally 不提前结束最新请求加载态（旧成功/旧失败先落地均保持 loading）", async () => {
  for (const mode of ["resolve", "reject"]) {
    const page = createKeysPageHarness();
    page.load({ org: "org-a" });
    page.load({ org: "org-b" });
    const [oldReq, newReq] = page.fetchKeysCalls;
    if (mode === "resolve") {
      oldReq.deferred.resolve({ keys: [makeKey("k-old", "active")], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
    } else {
      oldReq.deferred.reject(Object.assign(new Error(`SENTINEL-545-OLD-${mode}`), { code: "keys_unreadable" }));
    }
    await flush();
    assert.equal(page.state.loading, true, `${mode}: 旧请求落地不得提前结束新请求加载态`);
    assert.equal(page.state.rows.length, 0, `${mode}: 旧结果不落地`);
    assert.equal(page.state.error, null, `${mode}: 旧失败不写 error`);

    newReq.deferred.resolve({ keys: [makeKey("k-new", "active")], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
    await flush();
    assert.equal(page.state.loading, false, `${mode}: 最新请求成功后 loading 结束`);
    assert.deepEqual(page.state.rows.map((row) => row.id), ["k-new"], `${mode}: 最终只显示最新请求结果`);
  }
});

test("AC-1 旧空结果晚到不覆盖最新非空结果，最新空结果不被旧结果覆盖", async () => {
  const page = createKeysPageHarness();
  page.load({});
  page.load({ status: "revoked" });
  const [oldReq, newReq] = page.fetchKeysCalls;
  newReq.deferred.resolve({ keys: [], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  assert.deepEqual(page.state.rows, [], "最新空结果显示空态");
  assert.equal(page.state.error, null);
  assert.equal(page.state.loading, false);
  const mark = page.calls.length;
  oldReq.deferred.resolve({ keys: [makeKey("k-old", "active")], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  assert.equal(page.calls.length, mark, "旧非空结果不覆盖最新空结果");
  assert.deepEqual(page.state.rows, [], "旧空结果后到不把空态顶掉/顶回非空");

  const page2 = createKeysPageHarness();
  page2.load({});
  page2.load({ status: "active" });
  const [oldReq2, newReq2] = page2.fetchKeysCalls;
  newReq2.deferred.resolve({ keys: [makeKey("k-new", "active")], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  const mark2 = page2.calls.length;
  oldReq2.deferred.resolve({ keys: [], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  assert.equal(page2.calls.length, mark2, "旧空结果不覆盖最新非空结果");
  assert.deepEqual(page2.state.rows.map((row) => row.id), ["k-new"]);
  assert.equal(page2.state.loading, false);

  assert.match(KEYS_SOURCE, /没有匹配筛选条件的密钥。/, "筛选无结果空态文案保持");
  assert.match(KEYS_SOURCE, /密钥库里还没有密钥。点右上角「签发 Key」签第一把。/, "无筛选空态文案保持");
});

test("AC-1 连续多次切换乱序返回：只落最后一次结果与收尾", async () => {
  const page = createKeysPageHarness();
  const filters = [{}, { type: "personal" }, { status: "revoked" }, { org: "org-a", team: "tm-a" }];
  for (const filter of filters) page.load(filter);
  assert.equal(page.fetchKeysCalls.length, 4, "每次切换立即发请求，不防抖");
  const calls = page.fetchKeysCalls;
  const finalRows = [makeKey("k-final", "active")];
  const finalUsage = { available: true, timezone_label: "Asia/Shanghai", window_days: 7 };
  calls[1].deferred.resolve({ keys: [makeKey("k-2", "revoked")], usage: { available: false, window_days: 7 } });
  await flush();
  assert.equal(page.state.loading, true, "只到第 2 次请求不得结束最新请求的 loading");
  calls[3].deferred.resolve({ keys: finalRows, usage: finalUsage });
  await flush();
  assert.deepEqual(page.state.rows, finalRows);
  assert.deepEqual(page.state.usage, finalUsage);
  assert.equal(page.state.loading, false);
  assert.equal(page.state.error, null);
  const mark = page.calls.length;
  calls[0].deferred.resolve({ keys: [makeKey("k-1", "active")], usage: { available: false, window_days: 7 } });
  calls[2].deferred.reject(Object.assign(new Error("SENTINEL-545-3"), { code: "keys_unreadable" }));
  await flush();
  assert.equal(page.calls.length, mark, "乱序到场的旧成功/旧失败均不落地");
  assert.deepEqual(page.state.rows, finalRows);
  assert.equal(page.state.error, null);
  assert.equal(page.state.loading, false);
});

test("AC-1 卸载后旧响应不落地：cleanup 推进序号，成功/失败均不写状态", async () => {
  for (const mode of ["resolve", "reject"]) {
    const page = createKeysPageHarness();
    page.load({ type: "personal" });
    const beforeUnmount = page.calls.length;
    page.unmount();
    const req = page.fetchKeysCalls[0];
    if (mode === "resolve") {
      req.deferred.resolve({ keys: [makeKey("k-stale", "active")], usage: { available: true, timezone_label: "UTC", window_days: 7 } });
    } else {
      req.deferred.reject(Object.assign(new Error("SENTINEL-545-UNMOUNT"), { code: "keys_unreadable" }));
    }
    await flush();
    assert.equal(page.calls.length, beforeUnmount, `${mode}: 卸载后旧响应不写任何状态`);
    assert.equal(page.state.rows.length, 0, `${mode}: 卸载后旧行不落地`);
    assert.equal(page.state.error, null, `${mode}: 卸载后旧错误不落地`);
    assert.equal(page.state.loading, true, `${mode}: 卸载后旧 finally 不得改 loading`);
  }
});

test("AC-1 重新加载（onApplied={load}）推进序号：重载后旧响应不落地", async () => {
  assert.match(KEYS_SOURCE, /onApplied=\{load\}/, "PlanApplyDialog 应用变更后仍调用 load 重新加载");
  const page = createKeysPageHarness();
  page.load({ status: "active" });
  page.load({ status: "active" });
  const [firstReq, reloadReq] = page.fetchKeysCalls;
  const reloadRows = [makeKey("k-reloaded", "active")];
  reloadReq.deferred.resolve({ keys: reloadRows, usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  const mark = page.calls.length;
  firstReq.deferred.resolve({ keys: [makeKey("k-before-reload", "revoked")], usage: { available: false, window_days: 7 } });
  await flush();
  assert.equal(page.calls.length, mark, "重载前的在途响应不落地");
  assert.deepEqual(page.state.rows, reloadRows, "重载后的结果保留");
  assert.equal(page.state.loading, false);
});

test("AC-1 选择、全选与批量栏由最新 rows 派生：新条件清选择，旧响应不复活旧行选择", async () => {
  const page = createKeysPageHarness();
  const rowsA = [makeKey("k-a1", "active"), makeKey("k-a2", "active")];
  const rowsB = [makeKey("k-b1", "active"), makeKey("k-b2", "revoked")];
  page.seed({ rows: rowsA, selected: new Set(["k-a1", "k-a2"]), loading: false });
  page.load({});
  const oldReq = page.fetchKeysCalls[0];
  assert.equal(page.state.selected.size, 0, "新条件发起清空选择");
  page.load({ status: "revoked" });
  const newReq = page.fetchKeysCalls[1];
  newReq.deferred.resolve({ keys: rowsB, usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  const mark = page.calls.length;
  oldReq.deferred.resolve({ keys: rowsA, usage: { available: true, timezone_label: "UTC", window_days: 7 } });
  await flush();
  assert.equal(page.calls.length, mark, "旧响应不得改写 rows/selected");
  assert.deepEqual(page.state.rows, rowsB, "表格行与全选只来自最新 rows");
  assert.equal(page.state.selected.size, 0, "旧响应不复活旧行选择");

  const summary = batch.summarizeBatchRevoke(page.state.rows, page.state.selected);
  assert.equal(summary.selected, 0);
  page.seed({ selected: new Set(["k-b2"]) });
  const summaryAfter = batch.summarizeBatchRevoke(page.state.rows, page.state.selected);
  assert.equal(summaryAfter.selected, 1, "批量栏统计由最新 rows 与选择派生");
  assert.equal(summaryAfter.revocable.length, 0, "最新行 k-b2 已吊销，不可吊销");

  assert.match(KEYS_SOURCE, /summarizeBatchRevoke\(rows, selected, \(row\) =>\s*can\("key\.write"\) && canManageKey\(permissions, row\.organization_id \|\| row\.org_id, row\.team_id\)/, "批量栏由 rows/selected 派生");
  assert.match(KEYS_SOURCE, /aria-label="全选密钥"/);
  assert.match(KEYS_SOURCE, /rows\.map\(\(row\) => row\.id\)/, "全选只取最新 rows");
  assert.match(KEYS_SOURCE, /checked=\{rows\.length > 0 && rows\.every\(\(row\) => selected\.has\(row\.id\)\)\}/, "全选状态由最新 rows 与 selected 派生");
  assert.match(KEYS_SOURCE, /rows\.map\(\(k\) => \{/, "表格行由 rows 渲染");
  assert.match(KEYS_SOURCE, /onClear=\{\(\) => setSelected\(new Set\(\)\)\}/, "清空选择保持既有行为");
});

test("AC-2 正常间隔行为不变：筛选参数原样透传、单次成功写入 rows/usage/error/loading", async () => {
  const fullFilter = {
    type: "personal",
    user: "u-1",
    team: "tm-1",
    org: "org-1",
    project: "p-1",
    agent: "ag-1",
    service_account: true,
    status: "revoked",
  };
  const page = createKeysPageHarness();
  page.seed({ loading: true });
  page.calls.length = 0;
  page.load(fullFilter);
  assert.equal(page.fetchKeysCalls.length, 1, "正常间隔单次筛选只发一次请求，发起即请求");
  assert.deepEqual(page.fetchKeysCalls[0].filter, fullFilter, "八个筛选字段原样透传");
  const rows = [makeKey("k-1", "revoked"), makeKey("k-2", "active")];
  const usage = { available: true, timezone_label: "Asia/Shanghai", window_days: 7 };
  page.fetchKeysCalls[0].deferred.resolve({ keys: rows, usage });
  await flush();
  assert.deepEqual(page.state.rows, rows);
  assert.deepEqual(page.state.usage, usage);
  assert.equal(page.state.error, null);
  assert.equal(page.state.loading, false);
  assert.deepEqual(derivedCounts(page.state.rows), { total: 2, active: 1, revoked: 1 });

  const page2 = createKeysPageHarness();
  page2.load({});
  page2.fetchKeysCalls[0].deferred.resolve({ keys: [] });
  await flush();
  assert.deepEqual(page2.state.rows, []);
  assert.equal(page2.state.usage, null, "payload.usage 缺省按 null 写入");
  assert.equal(page2.state.error, null);
  assert.equal(page2.state.loading, false);

  const filterBlock = /const filter = useMemo<KeyFilter>\([\s\S]*?\n  \);/.exec(KEYS_SOURCE);
  assert.ok(filterBlock, "Keys.tsx 保留 filter useMemo");
  for (const key of ["type", "user", "team", "org", "project", "agent", "service_account", "status"]) {
    assert.match(filterBlock[0], new RegExp(`\\b${key}\\s*:`), `filter 保留 ${key} 字段`);
  }
  assert.match(KEYS_SOURCE, /fetchKeys\(filter\)/, "Keys.tsx 仍只调用 fetchKeys(filter)");
  assert.doesNotMatch(KEYS_SOURCE, /fetchKeys\(\s*filter\s*,/, "fetchKeys 不传第二参数（signal/options）");
  assert.doesNotMatch(KEYS_SOURCE, /new\s+AbortController\s*\(/, "不新增取消控制器");
  assert.equal(/setTimeout\s*\(|setInterval\s*\(|\bdebounce\s*\(/i.test(KEYS_SOURCE), false, "不加防抖/定时器");
});

test("AC-2 共享面不变：fetchKeys 签名无取消参数、错误助手/TableState/文案与其它调用页不受影响", async () => {
  const keysTs = readSource("lib/keys.ts");
  assert.match(keysTs, /export async function fetchKeys\(filter: KeyFilter = \{\}\): Promise<KeysPayload> \{/, "fetchKeys 签名保持单参 filter");
  assert.doesNotMatch(keysTs, /new\s+AbortController\s*\(/, "共享 keys 模块不新增取消控制器");
  assert.match(keysTs, /function keyErrorFromResponse\(status: number, body: \{ error\?: string; detail\?: string \}\): KeyApiError \{/, "共享错误助手签名不变");
  for (const [code, text] of [
    ["invalid_parameters", "筛选参数不合法"],
    ["keys_unreadable", "身份库读不了"],
    ["identity_model_not_ready", "身份库缺少新身份模型表"],
  ]) {
    assert.match(keysTs, new RegExp(`\\b${code}\\s*:\\s*"${text}"`), `共享错误文案 ${code} 保持`);
  }
  assert.equal(keys.keysQueryString({ status: "blocked" }), "?status=blocked");
  const query = new URLSearchParams(
    keys.keysQueryString({
      type: "team",
      user: "u-1",
      team: "tm-1",
      org: "org-1",
      project: "p-1",
      agent: "ag-1",
      service_account: false,
      status: "revoked",
    }),
  );
  for (const [key, value] of [
    ["type", "team"],
    ["user", "u-1"],
    ["team", "tm-1"],
    ["org", "org-1"],
    ["project", "p-1"],
    ["agent", "ag-1"],
    ["service_account", "false"],
    ["status", "revoked"],
  ]) {
    assert.equal(query.get(key), value, `keysQueryString 透传 ${key}`);
  }

  assert.equal(identity.identityErrorText("identity_model_not_ready")[0], "身份模型尚未迁移", "共享身份错误文案保持");
  assert.equal(identity.identityErrorText("keys_unreadable")[0], "身份库读不了");

  const originalFetch = globalThis.fetch;
  const seen = [];
  try {
    globalThis.fetch = async (url, init) => {
      seen.push({ url: String(url), init });
      return { status: 200, ok: true, json: async () => ({ keys: [], usage: null }) };
    };
    const payload = await keys.fetchKeys({ status: "revoked", org: "org-a" });
    assert.deepEqual(payload, { keys: [], usage: null });
    assert.equal(seen.length, 1);
    const parsed = new URL(seen[0].url, "http://127.0.0.1");
    assert.equal(parsed.pathname, "/api/keys", "fetchKeys 仍请求 /api/keys");
    assert.equal(parsed.searchParams.get("status"), "revoked");
    assert.equal(parsed.searchParams.get("org"), "org-a");
    assert.deepEqual(seen[0].init.headers, { Accept: "application/json" }, "fetchKeys 只带 Accept 头");
    assert.equal("signal" in seen[0].init, false, "fetchKeys 不传 signal");
    globalThis.fetch = async () => ({
      status: 400,
      ok: false,
      json: async () => ({ error: "keys_unreadable", detail: "SENTINEL-545-DETAIL" }),
    });
    await assert.rejects(
      () => keys.fetchKeys({}),
      (error) => {
        assert.equal(error.code, "keys_unreadable");
        assert.equal(error.message, "SENTINEL-545-DETAIL");
        return true;
      },
      "fetchKeys 错误仍抛带 code/message 的 KeyApiError",
    );
  } finally {
    globalThis.fetch = originalFetch;
  }

  assert.match(KEYS_SOURCE, /const storeError = error \? \(STORE_ERRORS\[error\.code\] \?\? identityErrorText\(error\.code\)\) : null;/, "Keys 错误文案仍走 STORE_ERRORS 与 identityErrorText");
  assert.match(KEYS_SOURCE, /keys_store_not_configured: \[/, "STORE_ERRORS 保留 keys_store_not_configured");
  assert.match(KEYS_SOURCE, /"把 GATEWAY_KEYS_SQLITE_PATH 指向网关用的身份库，刷新后就能在这里签发和吊销密钥。"/, "STORE_ERRORS 文案不变");
  assert.match(KEYS_SOURCE, /keys_unreadable: \["身份库读不了", "检查文件在不在、管理面有没有读权限。"\]/, "STORE_ERRORS keys_unreadable 文案不变");
  assert.match(KEYS_SOURCE, /import \{ TableState \} from "@\/components\/app\/TableState";/, "Keys 仍使用共享 TableState");
  const tableState = readSource("components/app/TableState.tsx");
  assert.match(tableState, /export function TableState\(/, "Shared TableState 组件入口不变");
  for (const kind of ["loading", "empty", "forbidden"]) {
    assert.ok(tableState.includes(`kind === "${kind}"`), `TableState 保留 ${kind} 分支`);
  }
  assert.match(tableState, /title \?\? "读取失败"/, "TableState 保留默认 error 分支与读取失败文案");
  assert.equal(/requestId|AbortSignal|useRef/.test(tableState), false, "共享 TableState 不承载请求序号/取消逻辑");

  const agentDetail = readSource("pages/AgentDetail.tsx");
  const governance = readSource("pages/Governance.tsx");
  const overview = readSource("pages/Overview.tsx");
  assert.match(agentDetail, /fetchKeys\(\{ agent: id \}\)/, "AgentDetail fetchKeys 调用不变");
  assert.match(governance, /fetchKeys\(\)/, "Governance fetchKeys 调用不变");
  assert.match(overview, /fetchKeys\(\)/, "Overview fetchKeys 调用不变");
  for (const [name, src] of [
    ["AgentDetail.tsx", agentDetail],
    ["Governance.tsx", governance],
    ["Overview.tsx", overview],
  ]) {
    assert.equal(/requestId|AbortSignal/.test(src), false, `${name} 不纳入本页序号保护`);
  }
});

test("AC-2 loadQuotas 不纳入序号校验：配额摘要独立落地且失败不阻塞列表错误态", async () => {
  const { body: loadQuotasBody } = locateCallback(KEYS_SOURCE, "loadQuotas");
  assert.match(loadQuotasBody, /fetchQuotas\(\)/, "loadQuotas 仍调用共享 fetchQuotas");
  assert.match(loadQuotasBody, /setQuotaError\(null\)/, "loadQuotas 每次先清配额错误");
  assert.match(loadQuotasBody, /setQuotaPolicies\(payload\.policies\)/, "loadQuotas 成功写入配额策略");
  assert.match(loadQuotasBody, /\.catch\(\(e:\s*Error\)\s*=>\s*setQuotaError\(e\.message\)\)/, "loadQuotas 失败写配额错误");
  assert.equal(/requestId|\.current\b|\bseq\b/.test(loadQuotasBody), false, "loadQuotas 不引用请求序号、不做序号校验");

  const page = createKeysPageHarness();
  page.load({ status: "active" });
  page.load({ status: "revoked" });
  assert.equal(page.fetchQuotasCalls.length, 2, "每次 load 仍读取配额摘要");
  const [quotaOld, quotaNew] = page.fetchQuotasCalls;
  const stalePolicies = [{ scope_kind: "key", scope_id: "k-old", period: "month", limit_mode: "hard", usage_status: "ok", usage: null }];
  quotaOld.deferred.resolve({ policies: stalePolicies });
  await flush();
  assert.deepEqual(page.state.quotaPolicies, stalePolicies, "配额摘要不按序号忽略，旧配额响应仍照常落地（C-3 不纳入）");
  assert.equal(page.state.quotaError, null);
  quotaNew.deferred.reject(new Error("SENTINEL-545-QUOTA"));
  await flush();
  assert.equal(page.state.quotaError, "SENTINEL-545-QUOTA", "配额读取失败仍写入 quotaError");
  assert.equal(page.calls.some((call) => call.setter === "setError" && call.value !== null), false, "配额失败不写列表错误态");
  assert.equal(page.state.loading, true, "列表请求在途时配额失败不改变列表 loading");
});

test("AC-1 AC-2 既有回归守卫：#250 状态筛选、#251 批量栏与组织回退、#101 写入口与到期轮换保留", () => {
  assert.equal(keys.keysQueryString({ status: "" }), "", "空状态等于清空，不带参数");
  assert.equal(keys.keysQueryString({ status: "blocked" }), "?status=blocked");
  assert.match(KEYS_SOURCE, /aria-label="密钥状态"/, "#250 状态下拉保留");
  assert.match(KEYS_SOURCE, /全部状态/, "#250 全部状态清空项保留");
  assert.match(KEYS_SOURCE, /keyStatusLabel/, "#250 状态选项复用同一映射");
  const filterBlock = /const filter = useMemo<KeyFilter>\([\s\S]*?\n  \);/.exec(KEYS_SOURCE);
  assert.ok(filterBlock, "filter useMemo 保留");
  assert.match(filterBlock[0], /\bstatus\s*:/, "#250 状态筛选仍进入 /api/keys 的 filter");
  assert.match(KEYS_SOURCE, /keyStatusTone\[k\.status\]/, "行内状态徽标复用共用色调");
  assert.match(KEYS_SOURCE, /keyStatusText\(k\.status\)/, "行内状态文案复用共用文案");

  const fallbackCalls =
    KEYS_SOURCE.match(/canManageKey\(permissions,\s*\(?\s*(?:row|k)\.organization_id\s*\|\|\s*(?:row|k)\.org_id\s*\)?,\s*(?:row|k)\.team_id\)/g) ?? [];
  assert.ok(fallbackCalls.length >= 2, `批量 allowed 回调与行写入口均保留 organization_id || org_id 回退（#251 D-1，当前 ${fallbackCalls.length} 处）`);
  assert.match(KEYS_SOURCE, /summarizeBatchRevoke\(rows, selected, \(row\) =>\s*can\("key\.write"\) && canManageKey\(permissions, row\.organization_id \|\| row\.org_id, row\.team_id\)/, "#251 批量栏由 rows/selected 与组织回退派生");
  assert.match(KEYS_SOURCE, /batchRevokeTexts\(batchSummary\)/, "#251 批量文案生成保留");
  assert.match(KEYS_SOURCE, /<BatchActionBar/, "#251 批量操作栏保留");

  assert.match(KEYS_SOURCE, /const canWrite = can\("key\.write"\) && canIssueKeys\(permissions\)/, "顶部签发写入口门控保留");
  assert.match(KEYS_SOURCE, /const canWrite = can\("key\.write"\) && canManageKey\(permissions, k\.organization_id \|\| k\.org_id, k\.team_id\);/, "行写入口按归属与组织回退门控保留");
  assert.match(KEYS_SOURCE, /canWrite && expirySupported === true && k\.status === "active"/, "到期轮换入口门控保留（#101/#210）");
  assert.match(KEYS_SOURCE, /onClick=\{\(\) => setRotateFor\(k\)\}/, "轮换入口仍打开轮换面板");
  assert.match(KEYS_SOURCE, /aria-label="全选密钥"/, "全选选择框保留");
  assert.match(KEYS_SOURCE, /aria-label=\{"选择密钥 " \+ k\.id\}/, "行选择框保留");
  assert.match(KEYS_SOURCE, /expirySupported=\{expirySupported\}/, "到期能力探测结果仍传给签发表单");
  // #101 D-1 合入 main 后到期能力探测状态由 schemaState/setSchemaState + resolveExpirySupported(schemaState, rows) 承载
  assert.match(
    KEYS_SOURCE,
    /const \[schemaState, setSchemaState\] = useState<GatewaySchemaState \| null>\(null\);/,
    "到期能力探测状态保留为 schemaState/setSchemaState（#101 D-1）",
  );
  assert.match(
    KEYS_SOURCE,
    /fetchGatewaySchema\(\)[\s\S]{0,600}?\.then\(\(state\) => setSchemaState\(state\)\)/,
    "网关 schema 探测结果写入 schemaState",
  );
  assert.match(
    KEYS_SOURCE,
    /\.catch\(\(\) => setSchemaState\(\{ kind: "unreachable", detail: "network" \}\)\)/,
    "探测失败仍落到 schemaState，供 resolveExpirySupported 回退推断",
  );
  assert.match(
    KEYS_SOURCE,
    /const expirySupported: boolean \| null = resolveExpirySupported\(schemaState, rows\) \?\? true;/,
    "到期能力由 schemaState 与最新 rows 经 resolveExpirySupported 推断（#101 D-1）",
  );
  assert.equal(/\bsetExpirySupported\b/.test(KEYS_SOURCE), false, "不再保留旧 setExpirySupported 命名（#101 D-1 已改用 schemaState）");
  const loadBody = locateCallback(KEYS_SOURCE, "load").body;
  assert.equal(/schemaState|setSchemaState/.test(loadBody), false, "列表请求序号逻辑不清空/覆盖到期能力探测状态");
});

test("AC-1 序号契约结构：useRef 序号递增、then/catch/finally 三处 guard、卸载 cleanup 推进且仅页内使用", () => {
  assert.match(KEYS_SOURCE, /import \{[^}]*\buseRef\b[^}]*\} from "react";/, "Keys.tsx 从 react 引入 useRef");
  const { refName, load } = findSequenceRef(KEYS_SOURCE);
  const loadCode = load.body;
  const r = escapeRegExp(refName);
  const incMatch = new RegExp(incrementPattern(refName)).exec(loadCode);
  assert.ok(incMatch, `load 中需递增序号 ${refName}.current`);
  const fetchIdx = loadCode.indexOf("fetchKeys(");
  assert.ok(fetchIdx > incMatch.index, "load 发起时先递增并捕获序号，再调用 fetchKeys");
  assert.match(loadCode, /setSelected\(new Set\(\)\)/, "load 发起清空选择");
  assert.match(loadCode, /setLoading\(true\)/, "load 发起置 loading");
  assert.match(loadCode, /setError\(null\)/, "load 发起清旧错误");
  assert.match(loadCode, /loadQuotas\(\)/, "load 发起仍读取配额摘要");

  let seqVar = null;
  const directCapture = new RegExp(`(?:const|let)\\s+(\\w+)\\s*=\\s*${incrementPattern(refName)}`).exec(loadCode);
  if (directCapture) {
    seqVar = directCapture[1];
  } else {
    const afterInc = loadCode.slice(incMatch.index + incMatch[0].length);
    const readCapture = new RegExp(`(?:const|let)\\s+(\\w+)\\s*=\\s*${r}\\.current\\b`).exec(afterInc);
    assert.ok(readCapture, "load 需捕获本次请求序号（如 const seq = ++requestId.current）");
    seqVar = readCapture[1];
  }
  const compareRe = new RegExp(
    `(?:\\b${escapeRegExp(seqVar)}\\b\\s*(?:===|!==)\\s*${r}\\.current\\b|${r}\\.current\\b\\s*(?:===|!==)\\s*\\b${escapeRegExp(seqVar)}\\b)`,
  );
  for (const method of ["then", "catch", "finally"]) {
    const m = new RegExp(`\\.${method}\\s*\\(`).exec(loadCode);
    assert.ok(m, `load 需保留 .${method}(...) 分支`);
    const openParen = m.index + m[0].length - 1;
    const closeParen = findMatching(loadCode, openParen, "(", ")");
    assert.ok(closeParen > openParen, `无法定位 .${method} 回调`);
    assert.match(loadCode.slice(openParen + 1, closeParen), compareRe, `.${method} 分支需先比对序号再落地，旧响应不写状态`);
  }

  const cleanups = extractCleanupArrows(KEYS_SOURCE, refName);
  assert.ok(cleanups.length >= 1, `Keys.tsx 需在 useEffect 清理中推进 ${refName}.current（如 return () => { ${refName}.current += 1; }）`);
  const { body: quotaBody } = locateCallback(KEYS_SOURCE, "loadQuotas");
  assert.equal(new RegExp(`\\b${r}\\b`).test(quotaBody), false, "loadQuotas 不纳入序号校验");

  const page = createKeysPageHarness();
  page.load({ type: "personal" });
  assert.equal(page.refs[refName].current, 1, "第一次 load 序号递增到 1");
  page.load({ status: "revoked" });
  assert.equal(page.refs[refName].current, 2, "第二次 load 序号递增到 2");
  page.unmount();
  assert.equal(page.refs[refName].current, 3, "卸载 cleanup 再推进一次序号");
  assert.doesNotMatch(KEYS_SOURCE, /new\s+AbortController\s*\(/, "不引入取消控制器（选忽略不选取消）");
  assert.equal(/setTimeout\s*\(|setInterval\s*\(|\bdebounce\s*\(/i.test(KEYS_SOURCE), false, "不引入防抖/定时器");
});
