// 议题 #492：前端纯函数测试注册表改自动发现。
// 测试方案：docs/test/492-前端纯函数测试自动发现.md；设计：docs/design/492-前端纯函数测试自动发现.md。
// 测试固定的契约（命名由测试工程师确定，开发不得改断言）：
// - 发现模块 aigateway-admin/scripts/frontend-pure-discovery.mjs 导出 discoverFrontendPureTests(testsDir?)；
//   不传参时固定读 aigateway-admin/tests/frontend；返回文件 basename 数组；
// - 规则：平铺不递归；只取 Dirent.isFile() 的普通文件；文件名以 .test.mjs 结尾；
//   按默认 sort() 排序（不依赖 locale）；无排除名单；空目录返回 []；读目录异常直接抛错；
// - 入口 aigateway-admin/scripts/check-frontend-pure.mjs 调用发现函数，逐个 pathToFileURL + await import()，
//   自带 test() 仍在自动发现测试之后注册；发现 0 个文件打印错误并非零退出；导入失败不吞错；
// - 调用方（ci.yml / pre-push / package.json / run-checks.sh / README.md）命令与入口路径不变。
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  statSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const TEST_DIR = path.dirname(fileURLToPath(import.meta.url));
const ADMIN_ROOT = path.resolve(TEST_DIR, "../..");
const REPO_ROOT = path.resolve(ADMIN_ROOT, "..");
const SCRIPTS_DIR = path.join(ADMIN_ROOT, "scripts");
const TESTS_DIR = path.join(ADMIN_ROOT, "tests/frontend");
const ENTRY = path.join(SCRIPTS_DIR, "check-frontend-pure.mjs");
const DISCOVERY = path.join(SCRIPTS_DIR, "frontend-pure-discovery.mjs");
const BASELINE_FIXTURE = path.join(ADMIN_ROOT, "tests/fixtures/frontend-pure-discovery-492-baseline.json");
const BASELINE_COMMIT = "d339bb6fb09f226025445aff30b3f74fb9da6931";
const NEW_TEST_FILE = "frontendPureDiscovery492.test.mjs";

// pre-push 钩子会导出 GIT_DIR 等变量（Orca 链接工作树）；读仓库 git 信息时不能被外部 git 环境劫持。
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

function git(args) {
  return spawnSync("git", args, { cwd: REPO_ROOT, encoding: "utf8", env: cleanGitEnv() });
}

async function withTempDirAsync(fn) {
  const dir = mkdtempSync(path.join(tmpdir(), "agw-frontend-pure-492-"));
  try {
    return await fn(dir);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

async function loadDiscovery() {
  assert.equal(
    existsSync(DISCOVERY),
    true,
    "缺少发现模块 aigateway-admin/scripts/frontend-pure-discovery.mjs",
  );
  const mod = await import(pathToFileURL(DISCOVERY).href);
  assert.equal(
    typeof mod.discoverFrontendPureTests,
    "function",
    "发现模块需导出 discoverFrontendPureTests(testsDir?)",
  );
  return mod;
}

async function discoverWith(testsDir) {
  const { discoverFrontendPureTests } = await loadDiscovery();
  return discoverFrontendPureTests(testsDir);
}

function listOnDiskTestFiles(dir) {
  return readdirSync(dir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(".test.mjs"))
    .map((entry) => entry.name)
    .sort();
}

function readBaseline() {
  const data = JSON.parse(readFileSync(BASELINE_FIXTURE, "utf8"));
  assert.equal(Array.isArray(data.files), true, "基线快照需含 files 数组");
  return data.files;
}

function parseBaselineRegistrySource(source) {
  return [
    ...source.matchAll(/import\s+["'][^"']*tests\/frontend\/([^"']+\.test\.mjs)["']/g),
  ].map((match) => match[1]);
}

function snapshotTree(dir) {
  return readdirSync(dir, { withFileTypes: true })
    .map((entry) => {
      const full = path.join(dir, entry.name);
      const info = statSync(full);
      return {
        name: entry.name,
        kind: entry.isFile() ? "file" : entry.isDirectory() ? "dir" : "other",
        size: info.size,
        mtimeMs: info.mtimeMs,
      };
    })
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
}

function builtinTestNames() {
  const source = readFileSync(ENTRY, "utf8");
  return [...source.matchAll(/^\s*test\(\s*["']([^"']+)["']/gm)].map((match) => match[1]);
}

function createEntrySandbox() {
  assert.equal(
    existsSync(DISCOVERY),
    true,
    "缺少发现模块 aigateway-admin/scripts/frontend-pure-discovery.mjs",
  );
  const root = mkdtempSync(path.join(tmpdir(), "agw-frontend-pure-entry-492-"));
  try {
    mkdirSync(path.join(root, "scripts"));
    mkdirSync(path.join(root, "src/lib"), { recursive: true });
    mkdirSync(path.join(root, "tests/frontend"), { recursive: true });
    writeFileSync(
      path.join(root, "package.json"),
      `${JSON.stringify({ name: "frontend-pure-sandbox-492", private: true, type: "module" })}\n`,
    );
    copyFileSync(ENTRY, path.join(root, "scripts/check-frontend-pure.mjs"));
    copyFileSync(DISCOVERY, path.join(root, "scripts/frontend-pure-discovery.mjs"));
    copyFileSync(
      path.join(ADMIN_ROOT, "src/lib/formValidation.ts"),
      path.join(root, "src/lib/formValidation.ts"),
    );
    copyFileSync(path.join(ADMIN_ROOT, "src/lib/time.ts"), path.join(root, "src/lib/time.ts"));
    return root;
  } catch (error) {
    rmSync(root, { recursive: true, force: true });
    throw error;
  }
}

function runEntry(root, mode) {
  const args =
    mode === "test"
      ? ["--test", "scripts/check-frontend-pure.mjs"]
      : ["scripts/check-frontend-pure.mjs"];
  const env = { ...process.env };
  // 从 node --test 子进程里再起 node --test 时不能继承父 runner 上下文变量。
  delete env.NODE_TEST_CONTEXT;
  const result = spawnSync(process.execPath, args, { cwd: root, encoding: "utf8", env });
  return {
    status: result.status,
    signal: result.signal,
    stdout: result.stdout || "",
    stderr: result.stderr || "",
    combined: `${result.stdout || ""}\n${result.stderr || ""}`,
  };
}

const ANSI_PATTERN = new RegExp(`${String.fromCharCode(27)}\\[[0-9;]*m`, "g");

function stripAnsi(text) {
  return text.replace(ANSI_PATTERN, "");
}

function parseRunnerSummary(output) {
  const cleaned = stripAnsi(output);
  const pick = (label) => {
    const match = cleaned.match(new RegExp(`(?:ℹ|#)\\s*${label}\\s+(\\d+)`));
    return match ? Number(match[1]) : null;
  };
  return {
    cleaned,
    tests: pick("tests"),
    pass: pick("pass"),
    fail: pick("fail"),
    skipped: pick("skipped"),
  };
}

function writeDiscoveredTest(root, fileName, testTitle) {
  const full = path.join(root, "tests/frontend", fileName);
  writeFileSync(
    full,
    [
      'import test from "node:test";',
      'import assert from "node:assert/strict";',
      `test(${JSON.stringify(testTitle)}, () => { assert.equal(1, 1); });`,
      "",
    ].join("\n"),
  );
}

function writeThrowingJunk(root, relativePath, marker) {
  const full = path.join(root, "tests/frontend", relativePath);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, `throw new Error(${JSON.stringify(marker)});\n`);
}

function writeJunkFile(root, relativePath) {
  const full = path.join(root, "tests/frontend", relativePath);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, "export const junk = true;\n");
}

function assertDiscoveredBeforeBuiltins(summary, discoveredNames, builtinNames, label) {
  for (const name of discoveredNames) {
    assert.equal(summary.cleaned.includes(name), true, `${label} 自动发现测试未执行：${name}`);
  }
  for (const name of builtinNames) {
    assert.equal(summary.cleaned.includes(name), true, `${label} 自带用例未执行：${name}`);
  }
  const discoveredLast = Math.max(
    ...discoveredNames.map((name) => summary.cleaned.lastIndexOf(name)),
  );
  const builtinFirst = Math.min(
    ...builtinNames.map((name) => summary.cleaned.indexOf(name)),
  );
  assert.ok(discoveredLast >= 0, `${label} 找不到自动发现测试输出`);
  assert.ok(builtinFirst >= 0, `${label} 找不到自带用例输出`);
  assert.ok(
    discoveredLast < builtinFirst,
    `${label} 自带用例应排在自动发现测试之后（发现末位 ${discoveredLast}，自带首位 ${builtinFirst}）`,
  );
}

// ---- 发现模块行为（直接调用 discoverFrontendPureTests）----

test("AC-1：发现模块按固定目录平铺读取，只返回普通 .test.mjs 文件名的排序清单", async () => {
  await withTempDirAsync(async (dir) => {
    writeFileSync(path.join(dir, "zeta.test.mjs"), "export default 1;\n");
    writeFileSync(path.join(dir, "Beta.test.mjs"), "export default 1;\n");
    writeFileSync(path.join(dir, "alpha.test.mjs"), "export default 1;\n");
    writeFileSync(path.join(dir, "10.test.mjs"), "export default 1;\n");
    const found = await discoverWith(dir);
    assert.equal(Array.isArray(found), true, "发现结果应为数组");
    assert.deepEqual(found, ["10.test.mjs", "Beta.test.mjs", "alpha.test.mjs", "zeta.test.mjs"]);
    for (const name of found) {
      assert.equal(path.basename(name), name, `应返回文件名而非路径：${name}`);
      assert.equal(name.endsWith(".test.mjs"), true);
    }
  });
});

test("AC-1：发现模块排除 .helper.mjs/.test.js/.test.mjsx/无后缀/目录名 .test.mjs/子目录/符号链接", async () => {
  await withTempDirAsync(async (dir) => {
    const frontend = path.join(dir, "frontend");
    const outside = path.join(dir, "outside");
    mkdirSync(frontend);
    mkdirSync(outside);
    writeFileSync(path.join(outside, "target.test.mjs"), "throw new Error('不应被符号链接纳入');\n");
    writeFileSync(path.join(frontend, "real.test.mjs"), "export default 1;\n");
    writeFileSync(path.join(frontend, "helper.helper.mjs"), "export default 1;\n");
    writeFileSync(path.join(frontend, "legacy.test.js"), "export default 1;\n");
    writeFileSync(path.join(frontend, "jsx.test.mjsx"), "export default 1;\n");
    writeFileSync(path.join(frontend, "README"), "说明文件\n");
    writeFileSync(path.join(frontend, "name.test.mjs.bak"), "export default 1;\n");
    mkdirSync(path.join(frontend, "dir.test.mjs"));
    writeFileSync(path.join(frontend, "dir.test.mjs/inside.test.mjs"), "export default 1;\n");
    mkdirSync(path.join(frontend, "sub"));
    writeFileSync(path.join(frontend, "sub/nested.test.mjs"), "export default 1;\n");
    symlinkSync(path.join(outside, "target.test.mjs"), path.join(frontend, "linked.test.mjs"));
    const found = await discoverWith(frontend);
    assert.deepEqual(found, ["real.test.mjs"]);
  });
});

test("AC-1：发现结果按默认 sort() 排序（不依赖 locale）且重复调用一致", async () => {
  await withTempDirAsync(async (dir) => {
    // 默认 sort() 按 UTF-16 码元：'B'(66) < 'a'(97)；localeCompare 在常见 locale 下会得到相反顺序。
    const names = ["zeta.test.mjs", "a.test.mjs", "B.test.mjs", "10.test.mjs", "_u.test.mjs"];
    for (const name of names) writeFileSync(path.join(dir, name), "export default 1;\n");
    const expected = [...names].sort();
    const first = await discoverWith(dir);
    const second = await discoverWith(dir);
    assert.deepEqual(first, expected);
    assert.deepEqual(second, expected);
    assert.equal(first.some((name, index) => index > 0 && first[index - 1] > name), false);
  });
});

test("AC-1：发现模块无排除名单（skip/wip/disabled/only 等命名照常纳入）", async () => {
  await withTempDirAsync(async (dir) => {
    const names = [
      "skip.test.mjs",
      "skip-me.test.mjs",
      "wip.test.mjs",
      "disabled.test.mjs",
      "excluded.test.mjs",
      "only.test.mjs",
      "foo.skip.test.mjs",
    ];
    for (const name of names) writeFileSync(path.join(dir, name), "export default 1;\n");
    const found = await discoverWith(dir);
    assert.deepEqual(found, [...names].sort());
  });
});

test("AC-1：发现模块空目录返回空数组，目录不存在/非目录/不可读抛错不吞错", async () => {
  await withTempDirAsync(async (dir) => {
    const empty = path.join(dir, "empty");
    mkdirSync(empty);
    assert.deepEqual(await discoverWith(empty), []);

    assert.throws(
      () => {
        // 用同步方法确认发现函数在读取阶段抛错而不是返回空数组
        return readdirSync(path.join(dir, "missing"));
      },
      (error) => error && error.code === "ENOENT",
      "夹具自检：缺失目录应产生 ENOENT",
    );
    await assert.rejects(
      async () => discoverWith(path.join(dir, "missing")),
      "目录不存在应抛错",
    );

    const notDir = path.join(dir, "not-a-dir.mjs");
    writeFileSync(notDir, "export default 1;\n");
    await assert.rejects(async () => discoverWith(notDir), "传入非目录应抛错");

    const locked = path.join(dir, "locked");
    mkdirSync(locked);
    writeFileSync(path.join(locked, "inside.test.mjs"), "export default 1;\n");
    chmodSync(locked, 0o000);
    try {
      await assert.rejects(async () => discoverWith(locked), "目录不可读应抛错");
    } finally {
      chmodSync(locked, 0o755);
    }
  });
});

test("AC-1：发现模块只读无副作用（不增删文件、不改 mtime、不改工作目录）", async () => {
  await withTempDirAsync(async (dir) => {
    writeFileSync(path.join(dir, "one.test.mjs"), "export default 1;\n");
    writeFileSync(path.join(dir, "two.helper.mjs"), "export default 2;\n");
    const before = snapshotTree(dir);
    const cwdBefore = process.cwd();
    const found = await discoverWith(dir);
    assert.deepEqual(found, ["one.test.mjs"]);
    assert.deepEqual(snapshotTree(dir), before);
    assert.equal(process.cwd(), cwdBefore);
  });
});

test("AC-1：发现模块默认参数固定指向仓库 aigateway-admin/tests/frontend", async () => {
  const { discoverFrontendPureTests } = await loadDiscovery();
  const found = discoverFrontendPureTests();
  assert.deepEqual(found, listOnDiskTestFiles(TESTS_DIR));
  assert.equal(found.includes("timeAssumptions.test.mjs"), true);
  assert.equal(found.includes(NEW_TEST_FILE), true);
});

test("AC-1：真实仓库发现集合与磁盘普通 .test.mjs 及 git ls-tree HEAD 逐项一致", async () => {
  const found = await discoverWith(TESTS_DIR);
  const onDisk = listOnDiskTestFiles(TESTS_DIR);
  assert.deepEqual(found, onDisk, "发现集合应与 tests/frontend 下普通 .test.mjs 全集逐项相等");
  assert.equal(new Set(found).size, found.length, "发现结果不应有重复项");
  for (const name of found) {
    assert.equal(path.basename(name), name);
    assert.equal(name.endsWith(".test.mjs"), true);
  }

  const trackedResult = git([
    "ls-tree",
    "-r",
    "--name-only",
    "HEAD",
    "--",
    "aigateway-admin/tests/frontend/",
  ]);
  const untrackedResult = git([
    "ls-files",
    "--others",
    "--exclude-standard",
    "--",
    "aigateway-admin/tests/frontend/",
  ]);
  if (trackedResult.status === 0 && untrackedResult.status === 0) {
    const toBaseNames = (stdout) =>
      stdout
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line.endsWith(".test.mjs"))
        .map((line) => line.split("/").pop());
    const tracked = toBaseNames(trackedResult.stdout);
    const untracked = toBaseNames(untrackedResult.stdout);
    const expected = [...new Set([...tracked, ...untracked])].sort();
    assert.deepEqual(
      found,
      expected,
      "发现集合应等于 git HEAD 跟踪的 tests/frontend/.test.mjs 加上未跟踪的新增 .test.mjs",
    );
    for (const name of tracked) {
      assert.equal(found.includes(name), true, `git HEAD 跟踪的测试未被发现：${name}`);
    }
  }
});

// ---- AC-2 等价与不回归 ----

test("AC-2：基线注册表列出的既有测试文件全部仍在 tests/frontend（未删减、未改名）", () => {
  const baseline = readBaseline();
  assert.ok(baseline.length > 0, "基线快照不应为空");
  assert.equal(new Set(baseline).size, baseline.length, "基线快照不应有重复项");
  for (const name of baseline) {
    assert.equal(name.endsWith(".test.mjs"), true, `基线文件名应满足约定：${name}`);
    const full = path.join(TESTS_DIR, name);
    assert.equal(existsSync(full), true, `既有测试文件缺失：${name}`);
    assert.equal(statSync(full).isFile(), true, `既有测试路径不是普通文件：${name}`);
  }
});

test("AC-2：基线快照与基线提交的静态注册解析结果一致（浅克隆以快照为准）", () => {
  const baseline = readBaseline();
  assert.equal(baseline.every((name) => name.endsWith(".test.mjs")), true);
  const exists = git(["cat-file", "-e", `${BASELINE_COMMIT}^{commit}`]);
  if (exists.status !== 0) return; // 浅克隆无历史时以快照为准；不记跳过
  const shown = git([
    "show",
    `${BASELINE_COMMIT}:aigateway-admin/scripts/check-frontend-pure.mjs`,
  ]);
  assert.equal(shown.status, 0, `读取基线入口失败：${shown.stderr}`);
  const parsed = parseBaselineRegistrySource(shown.stdout);
  assert.deepEqual(
    [...parsed].sort(),
    [...baseline].sort(),
    "基线快照应与基线提交的静态 import 列表逐项相等",
  );
});

test("AC-2：改动前静态注册集合全部被当前自动发现集合覆盖，新增仅限新测试文件", async () => {
  const baseline = readBaseline();
  const found = await discoverWith(TESTS_DIR);
  const foundSet = new Set(found);
  const missing = baseline.filter((name) => !foundSet.has(name));
  assert.deepEqual(missing, [], "有既有测试未被自动发现");
  const baselineSet = new Set(baseline);
  const added = found.filter((name) => !baselineSet.has(name));
  for (const name of added) {
    assert.equal(name.endsWith(".test.mjs"), true, `新增发现项不是 .test.mjs：${name}`);
    const full = path.join(TESTS_DIR, name);
    assert.equal(existsSync(full), true, `发现结果含磁盘上不存在的文件：${name}`);
    assert.equal(statSync(full).isFile(), true);
  }
  assert.equal(found.includes(NEW_TEST_FILE), true, "本次新增行为测试应出现在发现集合中");
});

// ---- 入口行为（临时副本，不复用真实 tests/frontend 内容）----

test("AC-1：临时副本入口两种跑法自动发现新增测试文件并计入用例增量，移除后恢复到基线", () => {
  const builtins = builtinTestNames();
  assert.ok(builtins.length > 0, "入口应保留自带用例");
  for (const mode of ["test", "script"]) {
    const root = createEntrySandbox();
    try {
      // 哨兵用例代表「改动前已有的测试文件」，不随临时文件增删变化。
      writeDiscoveredTest(root, "sentinel.test.mjs", "自动发现-492-sentinel");
      writeDiscoveredTest(root, "beta.test.mjs", "自动发现-492-beta");
      const baselineRun = runEntry(root, mode);
      assert.equal(baselineRun.status, 0, `[${mode}] 基线入口应通过\n${baselineRun.combined}`);
      const s0 = parseRunnerSummary(baselineRun.combined);
      assert.equal(s0.tests, builtins.length + 2, `[${mode}] 基线用例数应为自带 + 既有测试`);
      assert.equal(s0.pass, s0.tests);
      assert.equal(s0.skipped, 0);

      // 只新增一个临时测试文件，不改任何共享注册文件。
      writeDiscoveredTest(root, "alpha.test.mjs", "自动发现-492-alpha");
      const first = runEntry(root, mode);
      assert.equal(first.status, 0, `[${mode}] 入口应通过\n${first.combined}`);
      const s1 = parseRunnerSummary(first.combined);
      assert.ok(s1.tests !== null && s1.pass !== null && s1.fail !== null, `[${mode}] 应解析出统计\n${first.combined}`);
      assert.equal(s1.fail, 0, `[${mode}] 不应有失败`);
      assert.equal(s1.skipped, 0, `[${mode}] 不应有跳过`);
      assert.equal(s1.tests, s0.tests + 1, `[${mode}] 用例数应动态增加 1`);
      assert.equal(s1.pass, s1.tests, `[${mode}] 通过数应等于用例数`);
      assert.equal(s1.cleaned.includes("自动发现-492-alpha"), true, `[${mode}] alpha 未执行`);
      assert.equal(s1.cleaned.includes("自动发现-492-beta"), true, `[${mode}] 既有测试未执行`);
      assert.equal(s1.cleaned.includes("自动发现-492-sentinel"), true, `[${mode}] 哨兵未执行`);
      for (const name of builtins) {
        assert.equal(s1.cleaned.includes(name), true, `[${mode}] 自带用例未执行：${name}`);
      }
      assertDiscoveredBeforeBuiltins(
        s1,
        ["自动发现-492-alpha", "自动发现-492-beta", "自动发现-492-sentinel"],
        builtins,
        `[${mode}]`,
      );

      rmSync(path.join(root, "tests/frontend/alpha.test.mjs"));
      const restored = runEntry(root, mode);
      assert.equal(restored.status, 0, `[${mode}] 移除临时测试后应通过\n${restored.combined}`);
      const s2 = parseRunnerSummary(restored.combined);
      assert.equal(s2.tests, s0.tests, `[${mode}] 移除临时测试后用例数应恢复到基线`);
      assert.equal(s2.pass, s0.pass);
      assert.equal(s2.fail, 0);
      assert.equal(s2.skipped, 0);
      assert.equal(s2.cleaned.includes("自动发现-492-alpha"), false, `[${mode}] 已移除测试不应出现`);
      assert.equal(s2.cleaned.includes("自动发现-492-beta"), true);
      assert.equal(s2.cleaned.includes("自动发现-492-sentinel"), true);
      for (const name of builtins) {
        assert.equal(s2.cleaned.includes(name), true, `[${mode}] 自带用例未执行：${name}`);
      }
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  }
});

test("AC-1：临时副本入口不执行非 .test.mjs、子目录与符号链接文件", () => {
  const builtins = builtinTestNames();
  for (const mode of ["test", "script"]) {
    const root = createEntrySandbox();
    try {
      writeDiscoveredTest(root, "alpha.test.mjs", "自动发现-492-alpha");
      writeDiscoveredTest(root, "skip-me.test.mjs", "自动发现-492-skip-me");
      writeDiscoveredTest(root, "wip.test.mjs", "自动发现-492-wip");
      const junkMarkers = [
        ["helper.helper.mjs", "不应执行-492-helper"],
        ["legacy.test.js", "不应执行-492-test-js"],
        ["jsx.test.mjsx", "不应执行-492-test-mjsx"],
        ["noext", "不应执行-492-noext"],
        ["sub/nested.test.mjs", "不应执行-492-subdir"],
        ["folder.test.mjs/inner.test.mjs", "不应执行-492-dir-name"],
      ];
      for (const [rel, marker] of junkMarkers) writeThrowingJunk(root, rel, marker);
      writeJunkFile(root, "README.copy");
      const outside = path.join(root, "outside");
      mkdirSync(outside);
      writeFileSync(
        path.join(outside, "target.test.mjs"),
        'throw new Error("不应执行-492-symlink");\n',
      );
      symlinkSync(path.join(outside, "target.test.mjs"), path.join(root, "tests/frontend/linked.test.mjs"));

      const run = runEntry(root, mode);
      assert.equal(run.status, 0, `[${mode}] 入口应通过且不碰非测试文件\n${run.combined}`);
      const summary = parseRunnerSummary(run.combined);
      assert.equal(summary.fail, 0);
      assert.equal(summary.skipped, 0);
      assert.equal(summary.tests, builtins.length + 3, `[${mode}] 只应计入 3 个 .test.mjs`);
      assert.equal(summary.pass, summary.tests);
      for (const marker of [
        "自动发现-492-alpha",
        "自动发现-492-skip-me",
        "自动发现-492-wip",
        "不应执行-492-helper",
        "不应执行-492-test-js",
        "不应执行-492-test-mjsx",
        "不应执行-492-noext",
        "不应执行-492-subdir",
        "不应执行-492-dir-name",
        "不应执行-492-symlink",
      ]) {
        const shouldAppear = marker.startsWith("自动发现-492-");
        assert.equal(
          summary.cleaned.includes(marker),
          shouldAppear,
          `[${mode}] ${shouldAppear ? "应执行" : "不应执行"}：${marker}`,
        );
      }
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  }
});

test("AC-3：入口发现 0 个测试文件时两种跑法打印错误并非零退出", () => {
  const errorClue = /tests\/frontend|未发现|没有|找不到|0\s*个|无测试|no .*test|empty|zero/i;
  for (const mode of ["test", "script"]) {
    const root = createEntrySandbox();
    try {
      const empty = runEntry(root, mode);
      assert.notEqual(empty.status, 0, `[${mode}] 空目录应非零退出\n${empty.combined}`);
      assert.equal(
        /ERR_MODULE_NOT_FOUND/.test(empty.combined),
        false,
        `[${mode}] 不应是模块缺失崩溃\n${empty.combined}`,
      );
      assert.match(empty.combined, errorClue, `[${mode}] 应打印零测试错误\n${empty.combined}`);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  }
  const root = createEntrySandbox();
  try {
    writeJunkFile(root, "only.helper.mjs");
    writeThrowingJunk(root, "only.test.js", "不应执行-492-only-js");
    const noTests = runEntry(root, "test");
    assert.notEqual(noTests.status, 0, `没有 .test.mjs 应非零退出\n${noTests.combined}`);
    assert.equal(
      /ERR_MODULE_NOT_FOUND/.test(noTests.combined),
      false,
      `不应是模块缺失崩溃\n${noTests.combined}`,
    );
    assert.match(noTests.combined, errorClue, `应打印零测试错误\n${noTests.combined}`);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("AC-3：入口测试目录缺失时非零退出并暴露读目录错误", () => {
  const root = createEntrySandbox();
  try {
    rmSync(path.join(root, "tests/frontend"), { recursive: true, force: true });
    const run = runEntry(root, "test");
    assert.notEqual(run.status, 0, `目录缺失应非零退出\n${run.combined}`);
    assert.equal(
      /ERR_MODULE_NOT_FOUND/.test(run.combined),
      false,
      `不应是模块缺失崩溃\n${run.combined}`,
    );
    assert.match(run.combined, /ENOENT|tests\/frontend|不存在|no such file/i, `应暴露读目录错误\n${run.combined}`);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("AC-3：单个测试导入抛错时入口非零退出并暴露原始错误，不吞错", () => {
  const root = createEntrySandbox();
  try {
    writeFileSync(
      path.join(root, "tests/frontend/broken.test.mjs"),
      'throw new Error("492-broken-import-marker");\n',
    );
    const run = runEntry(root, "test");
    assert.notEqual(run.status, 0, `导入抛错应非零退出\n${run.combined}`);
    assert.equal(
      run.combined.includes("492-broken-import-marker"),
      true,
      `应暴露原始错误而非吞错\n${run.combined}`,
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("AC-3：单个测试语法错误时入口非零退出并暴露 SyntaxError", () => {
  const root = createEntrySandbox();
  try {
    writeFileSync(path.join(root, "tests/frontend/syntax.test.mjs"), "const broken = ;\n");
    const run = runEntry(root, "test");
    assert.notEqual(run.status, 0, `语法错误应非零退出\n${run.combined}`);
    assert.match(run.combined, /SyntaxError/, `应暴露 SyntaxError\n${run.combined}`);
    assert.match(run.combined, /syntax\.test\.mjs/, `应指出出错文件\n${run.combined}`);
    assert.equal(
      /ERR_MODULE_NOT_FOUND/.test(run.combined),
      false,
      `不应是模块缺失崩溃\n${run.combined}`,
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

// ---- AC-3 范围与调用方守卫 ----

test("AC-3：调用方入口命令与路径不变（ci.yml/pre-push/package.json/run-checks/README）", () => {
  const ci = readFileSync(path.join(REPO_ROOT, ".github/workflows/ci.yml"), "utf8");
  assert.match(ci, /working-directory:\s*aigateway-admin/);
  assert.match(ci, /node --test scripts\/check-frontend-pure\.mjs/);

  const prePush = readFileSync(path.join(REPO_ROOT, ".githooks/pre-push"), "utf8");
  assert.match(prePush, /node --test scripts\/check-frontend-pure\.mjs/);
  assert.match(prePush, /aigateway-admin\/scripts\/check-frontend-pure\.mjs/);

  const pkg = JSON.parse(readFileSync(path.join(ADMIN_ROOT, "package.json"), "utf8"));
  assert.equal(pkg.scripts["test:pure"], "node --test scripts/check-frontend-pure.mjs");

  const runChecks = readFileSync(path.join(SCRIPTS_DIR, "run-checks.sh"), "utf8");
  assert.match(runChecks, /\bcheck-frontend-pure\b/);
  assert.match(runChecks, /node "\$name"|node "scripts\/\$name\.mjs"/);

  const readme = readFileSync(path.join(ADMIN_ROOT, "README.md"), "utf8");
  assert.match(readme, /check-frontend-pure\.mjs/);

  assert.equal(existsSync(ENTRY), true, "入口路径 scripts/check-frontend-pure.mjs 不得改名");
});

test("AC-3：脚本语法检查自动收集并覆盖新发现模块", async () => {
  const syntaxModule = await import(pathToFileURL(path.join(SCRIPTS_DIR, "check-script-syntax.mjs")).href);
  const collected = syntaxModule.collectMjsFiles(SCRIPTS_DIR);
  assert.equal(
    collected.includes(DISCOVERY),
    true,
    "check-script-syntax 应自动收集 scripts/frontend-pure-discovery.mjs",
  );
  assert.equal(collected.includes(ENTRY), true);
  assert.equal(typeof syntaxModule.checkFiles, "function");
});
