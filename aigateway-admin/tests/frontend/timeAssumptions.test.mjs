// 议题 #469：测试时间假设静态检查与评审清单。
// 测试方案：docs/test/469-测试时间假设静态检查与评审清单.md
// 契约由测试按设计定义：检查器 aigateway-admin/scripts/check-time-assumptions.mjs、
// 清单 aigateway-admin/scripts/time-assumption-baseline.json、退出码 0/1/2、
// 标准输出违规行 `相对路径:行: [规则编号] 原因` 与豁免单列行、模块导出 fingerprint(rule, line, occurrence)。
// 所有夹具源文件放在 tests/fixtures/time-assumptions/（不在扫描范围），运行期复制到临时 git 仓库。
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(TEST_DIR, "../../..");
const FIXTURE_DIR = path.resolve(TEST_DIR, "../fixtures/time-assumptions");
const CHECKER_REL = "aigateway-admin/scripts/check-time-assumptions.mjs";
const CHECKER = path.join(REPO_ROOT, CHECKER_REL);
const MANIFEST_REL = "aigateway-admin/scripts/time-assumption-baseline.json";
const MANIFEST = path.join(REPO_ROOT, MANIFEST_REL);
const PRELOAD = path.join(FIXTURE_DIR, "fake-clock-preload.mjs");

const SCAN_ROOTS = [
  "aigateway-admin/tests/backend",
  "aigateway-admin/tests/frontend",
  "aigateway-admin/scripts",
  "gateway/tests",
  "gateway/src",
];
const WAIVER_CATEGORIES = ["fixed_input_parse", "fixed_input_format", "fixed_input_display"];

const FIX = {
  backendViolations: {
    fixture: "backend_violations.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_violations_fixture.py",
    hits: [
      { rule: "R1", token: "r1-hit" },
      { rule: "R2", token: "r2-hit" },
      { rule: "R3", token: "r3-expiry-hit" },
      { rule: "R3", token: "r3-effective-hit" },
      { rule: "R4", token: "r4-hit" },
    ],
  },
  frontendViolations: {
    fixture: "frontend_violations.mjs",
    dest: "aigateway-admin/tests/frontend/timeAssumptionsViolationsFixture.mjs",
    hits: [
      { rule: "R1", token: "r1-hit" },
      { rule: "R2", token: "r2-hit" },
      { rule: "R3", token: "r3-hit" },
      { rule: "R4", token: "r4-hit" },
    ],
  },
  scriptViolations: {
    fixture: "script_violations.mjs",
    dest: "aigateway-admin/scripts/check-fixture-violations.mjs",
    hits: [
      { rule: "R1", token: "r1-hit" },
      { rule: "R2", token: "r2-hit" },
      { rule: "R3", token: "r3-hit" },
      { rule: "R4", token: "r4-hit" },
    ],
  },
  gatewayViolations: {
    fixture: "gateway_violations.rs",
    dest: "gateway/tests/time_assumptions_violations_fixture.rs",
    hits: [
      { rule: "R1", token: "r1-hit" },
      { rule: "R2", token: "r2-hit" },
      { rule: "R3", token: "r3-hit" },
      { rule: "R4", token: "r4-hit" },
    ],
  },
  gatewaySrcTest: {
    fixture: "gateway_src_test_module.rs",
    dest: "gateway/src/time_assumptions_test_module_fixture.rs",
    hits: [{ rule: "R4", token: "r4-src-test-hit" }],
  },
  gatewaySrcNonTest: {
    fixture: "gateway_src_non_test.rs",
    dest: "gateway/src/time_assumptions_non_test_module_fixture.rs",
    hits: [],
  },
  backendOkPure: {
    fixture: "backend_ok_pure.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_ok_pure.py",
    hits: [],
  },
  frontendOkPure: {
    fixture: "frontend_ok_pure.mjs",
    dest: "aigateway-admin/tests/frontend/timeAssumptionsOkPure.mjs",
    hits: [],
  },
  scriptOkPure: {
    fixture: "script_ok_pure.mjs",
    dest: "aigateway-admin/scripts/check-fixture-pure.mjs",
    hits: [],
  },
  gatewayOkPure: {
    fixture: "gateway_ok_pure.rs",
    dest: "gateway/tests/time_assumptions_ok_pure.rs",
    hits: [],
  },
  backendOkEffective: {
    fixture: "backend_ok_effective.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_ok_effective.py",
    hits: [],
  },
  backendOkWindow: {
    fixture: "backend_ok_window.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_ok_window.py",
    hits: [],
  },
  singleR4: {
    fixture: "single_r4_near.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_single_r4.py",
    hits: [{ rule: "R4", token: "r4-hit" }],
  },
  singleR2: {
    fixture: "single_r2_fixed.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_single_r2.py",
    hits: [{ rule: "R2", token: "r2-hit" }],
  },
  singleR1: {
    fixture: "single_r1_today.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_single_r1.py",
    hits: [{ rule: "R1", token: "r1-hit" }],
  },
  singleR3Waivable: {
    fixture: "single_r3_waivable.py",
    dest: "aigateway-admin/tests/backend/time_assumptions_single_r3.py",
    hits: [{ rule: "R3", token: "r3-hit" }],
  },
  sentinel: {
    fixture: "script_sentinel.mjs",
    dest: "aigateway-admin/scripts/check-fixture-sentinel.mjs",
    hits: [{ rule: "R1", token: "r1-hit" }],
  },
};

const FIRST_BATCH_R1_R4_PATHS = [
  "aigateway-admin/tests/backend/portal_fixture.py",
  "aigateway-admin/tests/backend/test_api_read.py",
  "aigateway-admin/tests/backend/test_usage_impact.py",
  "aigateway-admin/tests/backend/test_chat_api.py",
  "aigateway-admin/tests/backend/test_change_plan_impact_acceptance.py",
  "aigateway-admin/scripts/check-provider-balance.mjs",
  "aigateway-admin/tests/backend/test_chat_balance_auto_refresh.py",
  "aigateway-admin/tests/backend/test_balance_cost_admin_parity.py",
];

function fixtureText(name) {
  return readFileSync(path.join(FIXTURE_DIR, name), "utf8");
}

function fixtureContent(key) {
  return fixtureText(FIX[key].fixture);
}

function fixtureFiles(keys) {
  const files = {};
  for (const key of keys) files[FIX[key].dest] = fixtureContent(key);
  return files;
}

function findLine(text, token) {
  const lines = text.split("\n");
  const index = lines.findIndex((line) => line.includes(token));
  assert.notEqual(index, -1, `夹具缺少标记行 ${token}`);
  return { line: index + 1, text: lines[index] };
}

function expectedHits(key) {
  const fix = FIX[key];
  const text = fixtureContent(key);
  return fix.hits.map((hit) => ({
    path: fix.dest,
    rule: hit.rule,
    line: findLine(text, hit.token).line,
  }));
}

function writeRepoFile(root, rel, content, { executable = false } = {}) {
  const full = path.join(root, rel);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, content);
  if (executable) chmodSync(full, 0o755);
}

// pre-push 钩子会导出 GIT_DIR 等变量（Orca 链接工作树）；临时仓库与检查器必须用自身 .git，不能被外部 git 环境劫持。
const GIT_ENV_KEYS = [
  "GIT_DIR",
  "GIT_WORK_TREE",
  "GIT_INDEX_FILE",
  "GIT_COMMON_DIR",
  "GIT_OBJECT_DIRECTORY",
  "GIT_ALTERNATE_OBJECT_DIRECTORIES",
  "GIT_PREFIX",
  "GIT_NAMESPACE",
];

function cleanGitEnv() {
  const env = { ...process.env };
  for (const key of GIT_ENV_KEYS) delete env[key];
  return env;
}

function git(root, args) {
  const result = spawnSync("git", args, { cwd: root, encoding: "utf8", env: cleanGitEnv() });
  assert.equal(result.status, 0, `git ${args.join(" ")} 失败：${result.stderr}`);
  return result.stdout.trim();
}

function writeManifest(root, manifest, raw) {
  const full = path.join(root, MANIFEST_REL);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, raw !== undefined ? raw : `${JSON.stringify(manifest, null, 2)}\n`);
}

// 临时 git 仓库：base 提交在 main 分支并建 origin/main 引用；current 为工作树未提交改动。
function createRepo(
  t,
  {
    base = {},
    current = {},
    baseManifest,
    currentManifest,
    baseManifestRaw,
    currentManifestRaw,
    omitRoots = [],
    branch = "main",
    withOriginMain = true,
  } = {},
) {
  const root = mkdtempSync(path.join(tmpdir(), "agw-time-assumptions-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  for (const rel of SCAN_ROOTS) {
    if (!omitRoots.includes(rel)) mkdirSync(path.join(root, rel), { recursive: true });
  }
  const writeAll = (map) => {
    for (const [rel, content] of Object.entries(map)) {
      writeRepoFile(root, rel, content, { executable: rel.endsWith("check-fixture-sentinel.mjs") });
    }
  };
  writeAll(base);
  if (baseManifest !== undefined) writeManifest(root, baseManifest);
  if (baseManifestRaw !== undefined) writeManifest(root, undefined, baseManifestRaw);
  git(root, ["init", "-b", branch, "--quiet"]);
  git(root, ["config", "user.email", "fixture@example.invalid"]);
  git(root, ["config", "user.name", "fixture"]);
  git(root, ["config", "commit.gpgsign", "false"]);
  git(root, ["add", "-A"]);
  git(root, ["commit", "--allow-empty", "-m", "base", "--quiet"]);
  const baseSha = git(root, ["rev-parse", "HEAD"]);
  if (withOriginMain) git(root, ["update-ref", "refs/remotes/origin/main", baseSha]);
  writeAll(current);
  if (currentManifest === null) {
    rmSync(path.join(root, MANIFEST_REL), { force: true });
  } else if (currentManifest !== undefined) {
    writeManifest(root, currentManifest);
  }
  if (currentManifestRaw !== undefined) writeManifest(root, undefined, currentManifestRaw);
  for (const rel of omitRoots) rmSync(path.join(root, rel), { recursive: true, force: true });
  return { root, baseSha };
}

function runChecker(root, { env = {}, fakeNowMs, timezone } = {}) {
  assert.equal(existsSync(CHECKER), true, `缺少检查器 ${CHECKER_REL}（按设计新增）`);
  const nodeArgs = [];
  if (fakeNowMs !== undefined) nodeArgs.push("--import", pathToFileURL(PRELOAD).href);
  nodeArgs.push(CHECKER);
  const mergedEnv = { ...cleanGitEnv(), GITHUB_BASE_REF: "main" };
  for (const [key, value] of Object.entries(env)) {
    if (value === undefined) delete mergedEnv[key];
    else mergedEnv[key] = value;
  }
  delete mergedEnv.FAKE_NOW_MS;
  if (fakeNowMs !== undefined) mergedEnv.FAKE_NOW_MS = String(fakeNowMs);
  if (timezone !== undefined) mergedEnv.TZ = timezone;
  const result = spawnSync(process.execPath, nodeArgs, { cwd: root, env: mergedEnv, encoding: "utf8" });
  return {
    status: result.status,
    signal: result.signal,
    stdout: result.stdout ?? "",
    stderr: result.stderr ?? "",
    output: `${result.stdout ?? ""}${result.stderr ?? ""}`,
  };
}

async function loadChecker() {
  assert.equal(existsSync(CHECKER), true, `缺少检查器 ${CHECKER_REL}（按设计新增）`);
  const mod = await import(pathToFileURL(CHECKER).href);
  assert.equal(typeof mod.fingerprint, "function", "检查器需导出 fingerprint(rule, line, occurrence)");
  return mod;
}

const VIOLATION_RE = /^([^\s:]+):(\d+): \[(R[1-4])\] (.+)$/;
const WAIVER_RE = /^waiver: ([^\s:]+):(\d+): \[(R3)\] (.+)$/;

function parseStdout(stdout) {
  const parsed = { violations: [], waivers: [], waiverAdded: [], waiverRemoved: [], other: [] };
  for (const raw of stdout.split("\n")) {
    if (raw.trim() === "") continue;
    if (raw.startsWith("waiver-added: ")) {
      parsed.waiverAdded.push(raw);
      continue;
    }
    if (raw.startsWith("waiver-removed: ")) {
      parsed.waiverRemoved.push(raw);
      continue;
    }
    const waiver = WAIVER_RE.exec(raw);
    if (waiver) {
      parsed.waivers.push({ path: waiver[1], line: Number(waiver[2]), rule: waiver[3], reason: waiver[4], raw });
      continue;
    }
    const violation = VIOLATION_RE.exec(raw);
    if (violation) {
      parsed.violations.push({
        path: violation[1],
        line: Number(violation[2]),
        rule: violation[3],
        reason: violation[4],
        raw,
      });
      continue;
    }
    parsed.other.push(raw);
  }
  return parsed;
}

function assertOnlyStructuredLines(run) {
  const parsed = parseStdout(run.stdout);
  assert.deepEqual(
    parsed.other,
    [],
    `标准输出只能含违规行与豁免单列行（waiver/waiver-added/waiver-removed），出现：\n${parsed.other.join("\n")}`,
  );
  return parsed;
}

function compareViolation(a, b) {
  if (a.path !== b.path) return a.path < b.path ? -1 : 1;
  if (a.line !== b.line) return a.line - b.line;
  return a.rule < b.rule ? -1 : a.rule > b.rule ? 1 : 0;
}

async function baselineEntryFor(checker, key, overrides = {}) {
  const fix = FIX[key];
  const hit = fix.hits[0];
  const { text } = findLine(fixtureContent(key), hit.token);
  const fingerprint = checker.fingerprint(hit.rule, text, 1);
  assert.equal(typeof fingerprint, "string");
  assert.ok(fingerprint.length > 0, "fingerprint 不能为空");
  return {
    path: fix.dest,
    rule: hit.rule,
    fingerprint,
    reason: "存量时间假设待修（非首批）",
    owner: "管理面后端测试（测试工程师）",
    ...overrides,
  };
}

async function waiverEntryFor(checker, key = "singleR3Waivable", overrides = {}) {
  const fix = FIX[key];
  const hit = fix.hits[0];
  const { text } = findLine(fixtureContent(key), hit.token);
  const fingerprint = checker.fingerprint(hit.rule, text, 1);
  return {
    path: fix.dest,
    rule: hit.rule,
    fingerprint,
    reason: "固定输入纯解析/格式化/展示断言",
    owner: "管理面后端测试（测试工程师）",
    category: "fixed_input_parse",
    ...overrides,
  };
}

function assertIllegalEntryOutput(run, needle, label) {
  assert.equal(run.status, 1, `${label}：应退出码 1，实际 ${run.status}；stderr=${run.stderr}`);
  assert.ok(run.output.includes(needle), `${label}：错误输出应包含 ${needle}：${run.output}`);
}

test("AC-1：R1–R4 违规样例覆盖后端/前端/回归脚本/网关测试并稳定排序", (t) => {
  const keys = ["backendViolations", "frontendViolations", "scriptViolations", "gatewayViolations", "gatewaySrcTest"];
  const current = fixtureFiles(keys);
  current[FIX.gatewaySrcNonTest.dest] = fixtureContent("gatewaySrcNonTest");
  const { root } = createRepo(t, { current });
  const run = runChecker(root);
  assert.equal(run.status, 1, `应发现违规退出码 1，实际 ${run.status}；stderr=${run.stderr}`);
  const parsed = assertOnlyStructuredLines(run);
  const expected = keys.flatMap((key) => expectedHits(key));
  for (const hit of expected) {
    const found = parsed.violations.some(
      (item) => item.path === hit.path && item.line === hit.line && item.rule === hit.rule && item.reason.trim().length > 0,
    );
    assert.equal(found, true, `缺少命中 ${hit.path}:${hit.line} [${hit.rule}]；实际输出：\n${run.stdout}`);
  }
  const unexpected = parsed.violations.filter(
    (item) => !expected.some((hit) => hit.path === item.path && hit.line === item.line && hit.rule === item.rule),
  );
  assert.deepEqual(
    unexpected.map((item) => item.raw),
    [],
    `出现未预期命中：\n${unexpected.map((item) => item.raw).join("\n")}`,
  );
  assert.equal(
    parsed.violations.some((item) => item.path === FIX.gatewaySrcNonTest.dest),
    false,
    "gateway/src 非测试模块不应被扫描",
  );
  const sorted = [...parsed.violations].sort(compareViolation).map((item) => item.raw);
  assert.deepEqual(
    parsed.violations.map((item) => item.raw),
    sorted,
    "违规输出需按路径、行号、规则排序",
  );
  const again = runChecker(root);
  assert.equal(again.status, run.status, "重复运行退出码应一致");
  assert.equal(again.stdout, run.stdout, "重复运行输出应一致");
});

test("AC-1：纯解析/格式化固定输入样例不命中 R1/R2/R4", (t) => {
  const current = fixtureFiles([
    "backendOkPure",
    "frontendOkPure",
    "scriptOkPure",
    "gatewayOkPure",
    "backendOkEffective",
    "backendOkWindow",
  ]);
  const { root } = createRepo(t, { current });
  const run = runChecker(root);
  assert.equal(run.status, 0, `合法纯解析样例应通过，实际 ${run.status}；stderr=${run.stderr}\nstdout=${run.stdout}`);
  const parsed = assertOnlyStructuredLines(run);
  assert.deepEqual(parsed.violations, [], "纯解析/格式化固定输入样例不应被报告");
});

test("AC-1：检查器不执行被扫文件、不读真实时钟且跨日期时区输出一致", (t) => {
  const current = fixtureFiles(["backendViolations", "frontendViolations", "sentinel"]);
  const { root } = createRepo(t, { current });
  const baseRun = runChecker(root);
  assert.equal(baseRun.status, 1, "含违规仓库应退出码 1");
  const parsed = assertOnlyStructuredLines(baseRun);
  assert.equal(
    parsed.violations.some((item) => item.path === FIX.sentinel.dest && item.rule === "R1"),
    true,
    `可执行哨兵夹具应被扫描命中但不执行：\n${baseRun.stdout}`,
  );
  assert.equal(
    existsSync(path.join(root, "aigateway-admin/scripts/sentinel-executed.txt")),
    false,
    "检查器不得执行被扫文件（哨兵文件被创建）",
  );
  const instants = [
    Date.UTC(2026, 11, 31, 23, 59, 59),
    Date.UTC(2027, 0, 1, 0, 0, 1),
    Date.UTC(2027, 0, 31, 23, 59, 59),
    Date.UTC(2027, 1, 1, 0, 0, 1),
  ];
  const zones = ["UTC", "Asia/Shanghai", "America/Los_Angeles"];
  let reference = null;
  for (const ms of instants) {
    for (const tz of zones) {
      const run = runChecker(root, { fakeNowMs: ms, timezone: tz });
      assert.equal(run.status, baseRun.status, `模拟时钟/时区下退出码应一致：${ms}/${tz} ${run.stderr}`);
      assert.equal(run.stdout, baseRun.stdout, `模拟时钟/时区下输出应一致：${ms}/${tz}`);
      if (reference === null) reference = run.stdout;
      else assert.equal(run.stdout, reference);
    }
  }
  const repeat = runChecker(root, { fakeNowMs: instants[0], timezone: zones[0] });
  assert.equal(repeat.status, baseRun.status);
  assert.equal(repeat.stdout, baseRun.stdout, "重复运行输出应一致");
});

test("AC-1：退出码 0/1/2 可区分（通过/违规/检查自身错误）", (t) => {
  const clean = createRepo(t, { current: fixtureFiles(["backendOkPure"]) });
  const cleanRun = runChecker(clean.root);
  assert.equal(cleanRun.status, 0, `干净仓库应退出码 0：${cleanRun.stderr}\n${cleanRun.stdout}`);

  const dirty = createRepo(t, { current: fixtureFiles(["singleR4"]) });
  const dirtyRun = runChecker(dirty.root);
  assert.equal(dirtyRun.status, 1, `违规仓库应退出码 1：${dirtyRun.stderr}\n${dirtyRun.stdout}`);

  const missingRoot = createRepo(t, {
    current: fixtureFiles(["backendOkPure"]),
    omitRoots: ["gateway/src"],
  });
  const missingRun = runChecker(missingRoot.root);
  assert.equal(missingRun.status, 2, `扫描根缺失应退出码 2，实际 ${missingRun.status}`);
  assert.ok(missingRun.stderr.trim().length > 0, "检查自身错误需在标准错误说明原因");

  const badManifest = createRepo(t, {
    current: fixtureFiles(["backendOkPure"]),
    currentManifestRaw: "{ not-json",
  });
  const badManifestRun = runChecker(badManifest.root);
  assert.equal(badManifestRun.status, 2, `清单格式错误应退出码 2，实际 ${badManifestRun.status}`);
  assert.ok(badManifestRun.stderr.trim().length > 0, "清单格式错误需在标准错误说明原因");
});

test("AC-1：仓库扫描全部命中被基线/豁免解释且退出码为 0", () => {
  assert.equal(existsSync(MANIFEST), true, `缺少基线清单 ${MANIFEST_REL}`);
  const manifest = JSON.parse(readFileSync(MANIFEST, "utf8"));
  assert.ok(Array.isArray(manifest.baseline), "清单需含 baseline 数组");
  assert.ok(Array.isArray(manifest.waivers), "清单需含 waivers 数组");
  const run = runChecker(REPO_ROOT, { env: { GITHUB_BASE_REF: "HEAD" } });
  assert.equal(
    run.status,
    0,
    `仓库扫描应通过（退出码 0），实际 ${run.status}\nstderr=${run.stderr}\nstdout=${run.stdout}`,
  );
  const parsed = assertOnlyStructuredLines(run);
  assert.deepEqual(parsed.violations, [], "仓库扫描通过时不应输出违规行");
});

test("AC-2：基线条目按指纹解释命中且必须写理由与责任边界", async (t) => {
  const checker = await loadChecker();
  const entry = await baselineEntryFor(checker, "singleR4");
  const current = fixtureFiles(["singleR4"]);

  const okRepo = createRepo(t, { current, currentManifest: { baseline: [entry], waivers: [] } });
  const okRun = runChecker(okRepo.root);
  assert.equal(okRun.status, 0, `首次引入完整基线条目应通过：${okRun.stderr}\n${okRun.stdout}`);
  assert.deepEqual(assertOnlyStructuredLines(okRun).violations, []);

  for (const field of ["reason", "owner"]) {
    const broken = { ...entry };
    delete broken[field];
    const repo = createRepo(t, { current, currentManifest: { baseline: [broken], waivers: [] } });
    const run = runChecker(repo.root);
    assertIllegalEntryOutput(run, FIX.singleR4.dest, `基线条目缺少 ${field}`);
  }
});

test("AC-2：行号漂移不破坏指纹匹配，命中内容变化按基线和新增规则失败", async (t) => {
  const checker = await loadChecker();
  const fix = FIX.singleR4;
  const baseText = fixtureContent("singleR4");
  const entry = await baselineEntryFor(checker, "singleR4");

  const driftedText = `# 行号漂移一\n# 行号漂移二\n${baseText}`;
  const drifted = createRepo(t, {
    base: { [fix.dest]: baseText },
    baseManifest: { baseline: [entry], waivers: [] },
    current: { [fix.dest]: driftedText },
    currentManifest: { baseline: [entry], waivers: [] },
  });
  const driftedRun = runChecker(drifted.root);
  assert.equal(driftedRun.status, 0, `行号漂移仍应匹配基线：${driftedRun.stderr}\n${driftedRun.stdout}`);

  const changedText = baseText.replace("seconds=5", "seconds=10");
  assert.notEqual(changedText, baseText);
  const staleRepo = createRepo(t, {
    base: { [fix.dest]: baseText },
    baseManifest: { baseline: [entry], waivers: [] },
    current: { [fix.dest]: changedText },
    currentManifest: { baseline: [entry], waivers: [] },
  });
  const staleRun = runChecker(staleRepo.root);
  assert.equal(staleRun.status, 1, "命中内容变化但基线未更新应退出码 1");
  assert.ok(staleRun.output.includes(fix.dest), `应指明失配路径 ${fix.dest}：${staleRun.output}`);

  const changedLine = findLine(changedText, "r4-hit").text;
  const changedEntry = { ...entry, fingerprint: checker.fingerprint("R4", changedLine, 1) };
  assert.notEqual(changedEntry.fingerprint, entry.fingerprint, "命中内容变化后指纹应变化");
  const changedRepo = createRepo(t, {
    base: { [fix.dest]: baseText },
    baseManifest: { baseline: [entry], waivers: [] },
    current: { [fix.dest]: changedText },
    currentManifest: { baseline: [changedEntry], waivers: [] },
  });
  const changedRun = runChecker(changedRepo.root);
  assert.equal(changedRun.status, 1, "基线条目内容变化应退出码 1（基线只许减少）");
  assert.ok(changedRun.output.includes(fix.dest), `应指明变化的基线路径 ${fix.dest}：${changedRun.output}`);
});

test("AC-2：新增违规被拦，新增或修改基线条目同样失败", async (t) => {
  const checker = await loadChecker();
  const entryR4 = await baselineEntryFor(checker, "singleR4");
  const entryR2 = await baselineEntryFor(checker, "singleR2");
  const base = fixtureFiles(["singleR4"]);
  const baseManifest = { baseline: [entryR4], waivers: [] };

  const newViolation = createRepo(t, {
    base,
    baseManifest,
    current: fixtureFiles(["singleR4", "singleR2"]),
    currentManifest: baseManifest,
  });
  const violationRun = runChecker(newViolation.root);
  assert.equal(violationRun.status, 1, `新增违规应退出码 1：${violationRun.stderr}\n${violationRun.stdout}`);
  const parsed = assertOnlyStructuredLines(violationRun);
  assert.equal(
    parsed.violations.some((item) => item.path === FIX.singleR2.dest && item.rule === "R2"),
    true,
    `应指明新增违规位置 ${FIX.singleR2.dest} R2：${violationRun.stdout}`,
  );

  const addedEntry = createRepo(t, {
    base,
    baseManifest,
    current: fixtureFiles(["singleR4", "singleR2"]),
    currentManifest: { baseline: [entryR4, entryR2], waivers: [] },
  });
  const addedRun = runChecker(addedEntry.root);
  assertIllegalEntryOutput(addedRun, FIX.singleR2.dest, "新增基线条目");

  const changedReason = createRepo(t, {
    base,
    baseManifest,
    current: fixtureFiles(["singleR4"]),
    currentManifest: { baseline: [{ ...entryR4, reason: "修改过的理由" }], waivers: [] },
  });
  const changedRun = runChecker(changedReason.root);
  assertIllegalEntryOutput(changedRun, FIX.singleR4.dest, "修改基线条目内容");
});

test("AC-2：修复后删除基线条目通过且基线下降，不删陈旧条目失败", async (t) => {
  const checker = await loadChecker();
  const fix = FIX.singleR4;
  const entry = await baselineEntryFor(checker, "singleR4");
  const base = { [fix.dest]: fixtureContent("singleR4") };
  const baseManifest = { baseline: [entry], waivers: [] };
  const fixedFiles = { [fix.dest]: fixtureContent("backendOkPure") };

  const fixedRepo = createRepo(t, {
    base,
    baseManifest,
    current: fixedFiles,
    currentManifest: { baseline: [], waivers: [] },
  });
  const fixedRun = runChecker(fixedRepo.root);
  assert.equal(fixedRun.status, 0, `修复并删除条目应通过（基线下降）：${fixedRun.stderr}\n${fixedRun.stdout}`);
  assert.deepEqual(assertOnlyStructuredLines(fixedRun).violations, []);

  const staleRepo = createRepo(t, {
    base,
    baseManifest,
    current: fixedFiles,
    currentManifest: baseManifest,
  });
  const staleRun = runChecker(staleRepo.root);
  assert.equal(staleRun.status, 1, `修复后不删条目应判陈旧失败：${staleRun.stderr}\n${staleRun.stdout}`);
  assert.ok(staleRun.output.includes(fix.dest), `陈旧条目输出应包含路径 ${fix.dest}：${staleRun.output}`);
});

test("AC-2：豁免仅 R3 逐条新增、字段齐全且单列输出", async (t) => {
  const checker = await loadChecker();
  const fix = FIX.singleR3Waivable;
  const base = { [fix.dest]: fixtureContent("singleR3Waivable") };
  const baseManifest = { baseline: [], waivers: [] };

  for (const category of WAIVER_CATEGORIES) {
    const waiver = await waiverEntryFor(checker, "singleR3Waivable", { category });
    const repo = createRepo(t, {
      base,
      baseManifest,
      current: base,
      currentManifest: { baseline: [], waivers: [waiver] },
    });
    const run = runChecker(repo.root);
    assert.equal(run.status, 0, `R3 豁免（${category}）应通过：${run.stderr}\n${run.stdout}`);
    const parsed = assertOnlyStructuredLines(run);
    assert.deepEqual(parsed.violations, [], "豁免命中不得出现在违规行");
    assert.equal(parsed.waivers.length, 1, `豁免需单列输出一行：${run.stdout}`);
    assert.equal(parsed.waivers[0].path, fix.dest);
    assert.equal(parsed.waivers[0].rule, "R3");
    assert.equal(parsed.waivers[0].line, expectedHits("singleR3Waivable")[0].line);
    assert.equal(
      parsed.waiverAdded.some((line) => line.includes(fix.dest) && line.includes("[R3]") && line.includes(waiver.fingerprint)),
      true,
      `新增豁免需单列输出（含路径、规则与指纹）：${run.stdout}`,
    );
  }

  const waiver = await waiverEntryFor(checker, "singleR3Waivable");
  for (const field of ["reason", "owner", "category"]) {
    const broken = { ...waiver };
    delete broken[field];
    const repo = createRepo(t, { base, baseManifest, current: base, currentManifest: { baseline: [], waivers: [broken] } });
    const run = runChecker(repo.root);
    assertIllegalEntryOutput(run, fix.dest, `豁免缺少 ${field}`);
  }
  const badCategory = await waiverEntryFor(checker, "singleR3Waivable", { category: "all_tests" });
  const badCategoryRepo = createRepo(t, {
    base,
    baseManifest,
    current: base,
    currentManifest: { baseline: [], waivers: [badCategory] },
  });
  const badCategoryRun = runChecker(badCategoryRepo.root);
  assertIllegalEntryOutput(badCategoryRun, fix.dest, "豁免分类不在固定枚举内");
});

test("AC-2：R1/R2/R4 不可豁免，目录/通配/规则级/整类豁免判违规", async (t) => {
  const checker = await loadChecker();

  for (const [key, rule] of [
    ["singleR1", "R1"],
    ["singleR2", "R2"],
    ["singleR4", "R4"],
  ]) {
    const fix = FIX[key];
    const waiver = await waiverEntryFor(checker, key, { rule });
    const repo = createRepo(t, {
      current: fixtureFiles([key]),
      currentManifest: { baseline: [], waivers: [waiver] },
    });
    const run = runChecker(repo.root);
    assertIllegalEntryOutput(run, fix.dest, `${rule} 不可豁免`);
  }

  const entry = await baselineEntryFor(checker, "singleR4");
  const current = fixtureFiles(["singleR4"]);
  const illegalBaselines = [
    ["通配路径 *", { ...entry, path: "*" }],
    ["通配路径 *.py", { ...entry, path: "aigateway-admin/tests/backend/*.py" }],
    ["目录路径带斜杠", { ...entry, path: "aigateway-admin/tests/backend/" }],
    ["目录路径", { ...entry, path: "aigateway-admin/tests/backend" }],
    ["规则级通配", { ...entry, rule: "*" }],
    ["整类缺指纹", { ...entry, fingerprint: "" }],
  ];
  for (const [label, illegal] of illegalBaselines) {
    const repo = createRepo(t, {
      current,
      currentManifest: { baseline: [illegal], waivers: [] },
    });
    const run = runChecker(repo.root);
    assertIllegalEntryOutput(run, illegal.path || illegal.rule, label);
  }

  const waiver = await waiverEntryFor(checker, "singleR3Waivable");
  const r3Current = fixtureFiles(["singleR3Waivable"]);
  const illegalWaivers = [
    ["豁免整类分类通配", { ...waiver, category: "*" }],
    ["豁免目录路径", { ...waiver, path: "aigateway-admin/tests/backend" }],
  ];
  for (const [label, illegal] of illegalWaivers) {
    const repo = createRepo(t, {
      current: r3Current,
      currentManifest: { baseline: [], waivers: [illegal] },
    });
    const run = runChecker(repo.root);
    assertIllegalEntryOutput(run, illegal.path || illegal.category, label);
  }
});

test("AC-2：首次引入空基线允许建清单，删除或清空清单条目防绕过失败", async (t) => {
  const checker = await loadChecker();
  const entryR4 = await baselineEntryFor(checker, "singleR4");
  const waiverR3 = await waiverEntryFor(checker, "singleR3Waivable");

  const firstIntro = createRepo(t, {
    current: fixtureFiles(["singleR4", "singleR3Waivable"]),
    currentManifest: { baseline: [entryR4], waivers: [waiverR3] },
  });
  const firstIntroRun = runChecker(firstIntro.root);
  assert.equal(
    firstIntroRun.status,
    0,
    `基准分支无清单按首次引入空基线，允许建立基线/豁免：${firstIntroRun.stderr}\n${firstIntroRun.stdout}`,
  );

  const baseR4 = fixtureFiles(["singleR4"]);
  const baseManifest = { baseline: [entryR4], waivers: [] };

  const deletedRepo = createRepo(t, {
    base: baseR4,
    baseManifest,
    current: baseR4,
    currentManifest: null,
  });
  const deletedRun = runChecker(deletedRepo.root);
  assert.equal(deletedRun.status, 1, `基准已有清单时删除清单应失败：${deletedRun.stderr}\n${deletedRun.stdout}`);

  const clearedRepo = createRepo(t, {
    base: baseR4,
    baseManifest,
    current: baseR4,
    currentManifest: { baseline: [], waivers: [] },
  });
  const clearedRun = runChecker(clearedRepo.root);
  assert.equal(clearedRun.status, 1, `清空基线条目但违规仍在应失败：${clearedRun.stderr}\n${clearedRun.stdout}`);
  assert.ok(clearedRun.output.includes(FIX.singleR4.dest), `应指明未解释命中 ${FIX.singleR4.dest}：${clearedRun.output}`);

  const fixedDeletedRepo = createRepo(t, {
    base: baseR4,
    baseManifest,
    current: { [FIX.singleR4.dest]: fixtureContent("backendOkPure") },
    currentManifest: null,
  });
  const fixedDeletedRun = runChecker(fixedDeletedRepo.root);
  assert.equal(
    fixedDeletedRun.status,
    1,
    `基准已有清单时即使修复也不能删除清单文件（防绕过）：${fixedDeletedRun.stderr}\n${fixedDeletedRun.stdout}`,
  );
});

test("AC-2：取不到基准 git 版本判检查自身错误（退出码 2）", (t) => {
  const current = fixtureFiles(["singleR4"]);

  const ciMissing = createRepo(t, {
    current,
    branch: "work",
    withOriginMain: false,
  });
  const ciRun = runChecker(ciMissing.root, { env: { GITHUB_BASE_REF: "no-such-base-branch" } });
  assert.equal(ciRun.status, 2, `GITHUB_BASE_REF 取不到基准版本应退出码 2，实际 ${ciRun.status}`);
  assert.ok(ciRun.stderr.trim().length > 0, "需在标准错误说明基准版本取不到");

  const localMissing = createRepo(t, {
    current,
    branch: "work",
    withOriginMain: false,
  });
  git(localMissing.root, ["branch", "main", localMissing.baseSha]);
  const localRun = runChecker(localMissing.root, { env: { GITHUB_BASE_REF: undefined } });
  assert.equal(
    localRun.status,
    2,
    `本地默认取 origin/main；缺失时应退出码 2，不得回退到本地 main 放行，实际 ${localRun.status}`,
  );
  assert.ok(localRun.stderr.trim().length > 0, "需在标准错误说明 origin/main 取不到");
});

test("AC-2：基线比对结果在模拟日期与时区下不变", async (t) => {
  const checker = await loadChecker();
  const entry = await baselineEntryFor(checker, "singleR4");
  const fix = FIX.singleR4;
  const base = { [fix.dest]: fixtureContent("singleR4") };
  const manifest = { baseline: [entry], waivers: [] };
  const { root } = createRepo(t, { base, baseManifest: manifest, current: base, currentManifest: manifest });
  const instants = [
    Date.UTC(2026, 11, 31, 23, 59, 59),
    Date.UTC(2027, 0, 1, 0, 0, 1),
    Date.UTC(2027, 0, 31, 23, 59, 59),
  ];
  const zones = ["UTC", "Asia/Shanghai", "Pacific/Kiritimati"];
  let reference = null;
  for (const ms of instants) {
    for (const tz of zones) {
      const run = runChecker(root, { fakeNowMs: ms, timezone: tz });
      assert.equal(run.status, 0, `基线场景应通过：${ms}/${tz} ${run.stderr}\n${run.stdout}`);
      if (reference === null) reference = run.stdout;
      else assert.equal(run.stdout, reference, `模拟日期/时区下输出应一致：${ms}/${tz}`);
    }
  }
});

function extractSection(markdown, keyword) {
  const lines = markdown.split("\n");
  const start = lines.findIndex((line) => /^#{1,6}\s/.test(line) && line.includes(keyword));
  assert.notEqual(start, -1, `未找到含「${keyword}」的小节标题`);
  const level = /^#+/.exec(lines[start])[0].length;
  let end = lines.length;
  for (let i = start + 1; i < lines.length; i += 1) {
    const match = /^(#{1,6})\s/.exec(lines[i]);
    if (match && match[1].length <= level) {
      end = i;
      break;
    }
  }
  return lines.slice(start, end).join("\n");
}

test("AC-3：clean-code.md 与 README 索引包含时间假设检查项与判断要点", () => {
  const cleanCode = readFileSync(path.join(REPO_ROOT, "docs/conventions/clean-code.md"), "utf8");
  const section = extractSection(cleanCode, "时间假设");
  for (const keyword of [
    "显式注入",
    "相对当前时间",
    "容差",
    "固定输入",
    "纯解析",
    "豁免",
    "跨秒",
    "周期",
    "阈值",
    "零点",
    "模块加载",
    "符合",
    "不符合",
    "处理",
    "评审",
  ]) {
    assert.ok(section.includes(keyword), `clean-code.md 时间假设检查小节缺少判断要点「${keyword}」`);
  }
  assert.match(section, /不得对当前日期|不对当前日期/, "口径需与本机 test-plan「不对当前日期/时间做绝对假设」一致");
  assert.match(section, /绝对假设/);
  assert.match(section, /PR|测试方案/, "需写明在 PR 对齐评审或测试方案评审结论留「符合/不符合+处理」");

  const readme = readFileSync(path.join(REPO_ROOT, "docs/conventions/README.md"), "utf8");
  assert.match(readme, /时间假设/, "docs/conventions/README.md 需索引时间假设检查项");
  assert.match(readme, /clean-code\.md/, "README 需指向 clean-code.md");
});

function countAssertions(text) {
  const matches = text.match(/\bself\.assert[A-Z]\w*\s*\(|^\s*assert\s/gm);
  return matches ? matches.length : 0;
}

test("AC-4：首批高风险 R1/R2/R4 样例不入基线，既有测试未删减跳过，#468 不重做", () => {
  assert.equal(existsSync(MANIFEST), true, `缺少基线清单 ${MANIFEST_REL}`);
  const manifest = JSON.parse(readFileSync(MANIFEST, "utf8"));
  const forbidden = new Set(FIRST_BATCH_R1_R4_PATHS);
  const badEntries = [...(manifest.baseline || []), ...(manifest.waivers || [])].filter(
    (entry) => ["R1", "R2", "R4"].includes(entry.rule) && forbidden.has(entry.path),
  );
  assert.deepEqual(
    badEntries,
    [],
    `首批高风险 R1/R2/R4 样例必须改造而非进基线/豁免：${JSON.stringify(badEntries)}`,
  );

  const snapshot = JSON.parse(readFileSync(path.join(FIXTURE_DIR, "first_batch_test_functions.json"), "utf8"));
  for (const [rel, spec] of Object.entries(snapshot)) {
    const full = path.join(REPO_ROOT, rel);
    assert.equal(existsSync(full), true, `首批高风险测试文件不得删除：${rel}`);
    const text = readFileSync(full, "utf8");
    for (const name of spec.testNames || []) {
      const re = new RegExp(`^\\s*(?:async\\s+)?def ${name}\\s*\\(`, "m");
      assert.match(text, re, `${rel} 缺少既有测试 ${name}（不得删减或改名逃避）`);
    }
    for (const symbol of spec.symbols || []) {
      const re = new RegExp(`^(?:class|def) ${symbol}\\b`, "m");
      assert.match(text, re, `${rel} 缺少既有夹具符号 ${symbol}`);
    }
    if (typeof spec.assertions === "number") {
      const current = countAssertions(text);
      assert.ok(current >= spec.assertions, `${rel} 断言数量减少：现 ${current} < 基线 ${spec.assertions}`);
    }
    assert.doesNotMatch(text, /@unittest\.skip|skipTest\(|pytest\.mark\.skip/, `${rel} 不得新增跳过`);
  }

  const fixed468 = JSON.parse(readFileSync(path.join(FIXTURE_DIR, "issue_468_fixed_files.json"), "utf8"));
  for (const [rel, expectedSha] of Object.entries(fixed468)) {
    const actualSha = createHash("sha256").update(readFileSync(path.join(REPO_ROOT, rel))).digest("hex");
    assert.equal(actualSha, expectedSha, `#468 已修 6 例仅作基线不重做：${rel} 不应被改写`);
  }
});

test("AC-4：仓库扫描在模拟时钟跨日跨月跨年跨秒与多时区下稳定通过", () => {
  assert.equal(existsSync(MANIFEST), true, `缺少基线清单 ${MANIFEST_REL}`);
  const instants = [
    Date.UTC(2026, 11, 31, 23, 59, 59),
    Date.UTC(2027, 0, 1, 0, 0, 1),
    Date.UTC(2027, 0, 31, 23, 59, 59),
    Date.UTC(2027, 1, 1, 0, 0, 1),
  ];
  const zones = ["UTC", "Asia/Shanghai", "America/Los_Angeles"];
  let reference = null;
  for (const ms of instants) {
    for (const tz of zones) {
      const run = runChecker(REPO_ROOT, { env: { GITHUB_BASE_REF: "HEAD" }, fakeNowMs: ms, timezone: tz });
      assert.equal(run.status, 0, `模拟时钟/时区下仓库扫描应通过：${ms}/${tz}\n${run.stderr}\n${run.stdout}`);
      if (reference === null) reference = run.stdout;
      else assert.equal(run.stdout, reference, `不同模拟日期/时区下仓库扫描输出需一致：${ms}/${tz}`);
    }
  }
  const first = runChecker(REPO_ROOT, { env: { GITHUB_BASE_REF: "HEAD" }, fakeNowMs: instants[0], timezone: zones[0] });
  const second = runChecker(REPO_ROOT, { env: { GITHUB_BASE_REF: "HEAD" }, fakeNowMs: instants[0], timezone: zones[0] });
  assert.equal(first.status, 0);
  assert.equal(first.stdout, second.stdout, "重复运行输出应一致");
});

test("CI 入口：管理面 job 运行 check-frontend-pure.mjs 且自动发现包含时间假设自测", async () => {
  const ci = readFileSync(path.join(REPO_ROOT, ".github/workflows/ci.yml"), "utf8");
  assert.match(ci, /working-directory: aigateway-admin/);
  assert.match(ci, /node --test scripts\/check-frontend-pure\.mjs/);
  const entryPath = path.join(REPO_ROOT, "aigateway-admin/scripts/check-frontend-pure.mjs");
  const entry = readFileSync(entryPath, "utf8");
  // #492 D-5 方案 A：入口改为自动发现，断言等价替换为「入口使用发现模块、不再静态登记测试文件，
  // 且发现结果确实包含 timeAssumptions.test.mjs」，强度不降。
  const discoveryPath = path.join(
    REPO_ROOT,
    "aigateway-admin/scripts/frontend-pure-discovery.mjs",
  );
  assert.equal(
    existsSync(discoveryPath),
    true,
    "check-frontend-pure.mjs 需改用独立无副作用发现模块 scripts/frontend-pure-discovery.mjs",
  );
  const { discoverFrontendPureTests } = await import(pathToFileURL(discoveryPath).href);
  assert.equal(typeof discoverFrontendPureTests, "function", "发现模块需导出 discoverFrontendPureTests");
  const discovered = discoverFrontendPureTests();
  assert.equal(
    discovered.includes("timeAssumptions.test.mjs"),
    true,
    "自动发现结果需包含 timeAssumptions.test.mjs 自测",
  );
  assert.match(
    entry,
    /frontend-pure-discovery\.mjs/,
    "check-frontend-pure.mjs 需引入发现模块做自动发现",
  );
  assert.doesNotMatch(
    entry,
    /import\s+["'][^"']*tests\/frontend\/[^"']*\.test\.mjs["']/,
    "check-frontend-pure.mjs 不应再逐文件静态登记 tests/frontend 测试",
  );
});
