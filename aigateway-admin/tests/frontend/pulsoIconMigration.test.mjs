import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join, relative } from "node:path";
import { fileURLToPath } from "node:url";

// 议题 #326：管理面图标全量替换为带动效的 PulsoIcon（源码/依赖/许可/例外静态契约）。
// 运行时悬停/聚焦动效、减少动态、布局与点击行为由 scripts/check-pulsoicon.mjs 与人工验收步骤核对。
const ADMIN = fileURLToPath(new URL("../../", import.meta.url));
const read = (rel) => readFileSync(join(ADMIN, rel), "utf8");

function walk(dir) {
  const out = [];
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) out.push(...walk(full));
    else out.push(full);
  }
  return out;
}

const sourceFiles = walk(join(ADMIN, "src")).filter((f) => /\.(ts|tsx|css)$/.test(f));
const sourceText = new Map(sourceFiles.map((f) => [relative(ADMIN, f), readFileSync(f, "utf8")]));
const packageJson = JSON.parse(read("package.json"));
const dependencies = { ...packageJson.dependencies };

const LUCIDE_IMPORT_RE = /(?:from\s+|require\(\s*|import\(\s*)["']lucide-react["']/;
const PULSO_IMPORT_RE = /import\s*\{([\s\S]*?)\}\s*from\s*["']pulsoicon-react["']/g;

function pulsoIconNames(text) {
  const names = new Set();
  for (const match of text.matchAll(PULSO_IMPORT_RE)) {
    for (const raw of match[1].split(",")) {
      const name = raw.replace(/\/\/.*$/gm, "").replace(/type\s+/g, "").trim();
      if (/^[A-Z][A-Za-z0-9]*$/.test(name) && !["IconProps", "PulsoIcon"].includes(name)) names.add(name);
    }
  }
  return names;
}

/** 扫描 JSX 开标签（支持属性里的 `{...}` 包含 `>` 或引号），返回 [{ name, attrs, index }]。 */
function jsxTags(text, names) {
  if (names.size === 0) return [];
  const tags = [];
  const re = new RegExp(`<(${[...names].join("|")})(?=[\\s/>])`, "g");
  let match;
  while ((match = re.exec(text))) {
    const name = match[1];
    let i = match.index + match[0].length;
    let depth = 0;
    let quote = "";
    for (; i < text.length; i++) {
      const ch = text[i];
      if (quote) {
        if (ch === quote && text[i - 1] !== "\\") quote = "";
        continue;
      }
      if (ch === '"' || ch === "'" || ch === "`") {
        quote = ch;
        continue;
      }
      if (ch === "{") depth += 1;
      else if (ch === "}") depth = Math.max(0, depth - 1);
      else if (ch === ">" && depth === 0) break;
    }
    tags.push({ name, attrs: text.slice(match.index + match[0].length, i), index: match.index });
  }
  return tags;
}

function allPulsoTags() {
  const tags = [];
  for (const [file, text] of sourceText) {
    const names = pulsoIconNames(text);
    for (const tag of jsxTags(text, names)) tags.push({ file, ...tag });
  }
  return tags;
}

const hasDisableProp = (attrs) =>
  /(?:^|\s)(?:autoAnimated|animated)\s*=\s*(?:\{\s*false\s*\}|["']false["'])/.test(attrs);

test("AC-1 全量替换不混用：依赖切到 pulsoicon-react@7.0.0 与 motion，源码无 lucide-react 引入或 LucideIcon 类型", () => {
  assert.match(
    String(dependencies["pulsoicon-react"] ?? ""),
    /^(?:\^|~)?7\.0\.0$/,
    "package.json dependencies 应声明 pulsoicon-react@7.0.0",
  );
  assert.match(
    String(dependencies.motion ?? ""),
    /^(?:\^|~)?12\.43(?:\.\d+)?$/,
    "package.json dependencies 应声明 motion@^12.43.0",
  );
  assert.equal("lucide-react" in dependencies, false, "dependencies 不应再保留 lucide-react");
  assert.equal("lucide-react" in (packageJson.devDependencies ?? {}), false, "devDependencies 不应再保留 lucide-react");

  const offenders = [];
  for (const [file, text] of sourceText) {
    if (LUCIDE_IMPORT_RE.test(text)) offenders.push(`${file}: lucide-react 引入`);
    if (/\bLucideIcon\b/.test(text)) offenders.push(`${file}: LucideIcon 引用`);
    if (/\.lucide(?=[\s.,:{[])/.test(text)) offenders.push(`${file}: .lucide 选择器依赖`);
  }
  assert.deepEqual(offenders, [], "发现旧图标库残留/混用：\n" + offenders.join("\n"));

  const pulsoFiles = [...sourceText].filter(([, text]) => PULSO_IMPORT_RE.test(text)).map(([file]) => file);
  PULSO_IMPORT_RE.lastIndex = 0;
  for (const key of ["src/components/app/AppSidebar.tsx", "src/components/app/ProviderLogo.tsx", "src/pages/Upstreams.tsx"]) {
    assert.ok(pulsoFiles.includes(key), `${key} 应改用 pulsoicon-react 引入图标`);
  }
  assert.ok(pulsoFiles.length > 0, "至少应有文件从 pulsoicon-react 引入图标");
});

test("AC-2/AC-5 动效默认保留：除 Loader 与 Plus 例外外，图标 JSX 不得关闭自带动效，依赖含 motion 运行时", () => {
  assert.ok(dependencies.motion, "应声明 motion 动效运行时依赖");
  const tags = allPulsoTags();
  assert.ok(tags.length > 0, "应存在 pulsoicon-react 图标 JSX");
  const disabledBeyondExceptions = tags
    .filter((tag) => !/^(Loader2|LoaderCircle|Plus)$/.test(tag.name) && hasDisableProp(tag.attrs))
    .map((tag) => `${tag.file}: <${tag.name}> 不应关闭自带动效`);
  assert.deepEqual(disabledBeyondExceptions, [], disabledBeyondExceptions.join("\n"));
});

test("AC-6 加载类图标关闭自带动效：所有 Loader2/LoaderCircle JSX 必须传 animated={false} 或 autoAnimated={false}", () => {
  const loaderTags = allPulsoTags().filter((tag) => /^(Loader2|LoaderCircle)$/.test(tag.name));
  assert.ok(loaderTags.length > 0, "应存在从 pulsoicon-react 引入的加载类图标（Loader2/LoaderCircle）");
  const missing = loaderTags.filter((tag) => !hasDisableProp(tag.attrs)).map((tag) => `${tag.file}: <${tag.name}>`);
  assert.deepEqual(missing, [], "加载类图标须关闭自带动效：\n" + missing.join("\n"));
});

test("AC-7 「新增/新建」加号关闭自带动效：Plus JSX 必须传 animated={false} 或 autoAnimated={false}", () => {
  const plusTags = allPulsoTags().filter((tag) => tag.name === "Plus");
  assert.ok(plusTags.length > 0, "应存在从 pulsoicon-react 引入的 Plus 图标");
  const missing = plusTags.filter((tag) => !hasDisableProp(tag.attrs)).map((tag) => `${tag.file}`);
  assert.deepEqual(missing, [], "Plus 加号须关闭旋转自带动效：\n" + missing.join("\n"));
});

test("AC-3/AC-4 布局与点击 guard：图标沿用 className/strokeWidth，不新增内联尺寸/定位样式或事件拦截", () => {
  const tags = allPulsoTags();
  assert.ok(tags.length > 0, "应存在 pulsoicon-react 图标 JSX");
  const offenders = [];
  for (const tag of tags) {
    if (/(?:^|\s)(?:style|width|height|size)\s*=/.test(tag.attrs)) {
      offenders.push(`${tag.file}: <${tag.name}> 新增了尺寸/内联样式属性`);
    }
    if (/(?:^|\s)(?:onClick|onKeyDown|onKeyUp|onPointerDown|tabIndex)\s*=/.test(tag.attrs)) {
      offenders.push(`${tag.file}: <${tag.name}> 给图标加了交互/焦点拦截属性`);
    }
  }
  assert.deepEqual(offenders, [], "图标替换不得改变布局尺寸或拦截点击/键盘：\n" + offenders.join("\n"));
});

function findNotices() {
  for (const rel of ["THIRD_PARTY_NOTICES.md", "public/THIRD_PARTY_NOTICES.md", "../THIRD_PARTY_NOTICES.md"]) {
    if (existsSync(join(ADMIN, rel))) return rel;
  }
  return null;
}

test("AC-8 第三方许可声明完整入仓：含 PulsoIcon 与 motion 系依赖及完整 MIT 文本", () => {
  const rel = findNotices();
  assert.ok(rel, "仓库应新增 THIRD_PARTY_NOTICES.md（或 public/ 下同名文件）");
  const text = read(rel);
  assert.ok(text.length > 1000, "许可声明内容过短，疑似截断");
  for (const token of ["pulsoicon", "motion", "framer-motion", "motion-dom", "motion-utils", "MIT"]) {
    assert.ok(new RegExp(token, "i").test(text), `许可声明应包含 ${token}`);
  }
  assert.match(text, /Permission is hereby granted, free of charge/i, "应保留完整 MIT 许可正文");
  assert.match(text, /THE SOFTWARE IS PROVIDED "AS IS"/i, "应保留 MIT 免责声明正文");
});

test("AC-8 许可声明随构建产物或镜像分发：Dockerfile/Vite/静态目录至少一处打包，dist 存在时须随附副本", () => {
  const rel = findNotices();
  assert.ok(rel, "仓库应新增 THIRD_PARTY_NOTICES.md");
  const dockerfile = read("Dockerfile");
  const viteConfig = read("vite.config.ts");
  const distributed =
    rel.startsWith("public/") ||
    dockerfile.includes("THIRD_PARTY_NOTICES") ||
    viteConfig.includes("THIRD_PARTY_NOTICES");
  assert.ok(distributed, "许可声明须经 Dockerfile 或 Vite 配置随管理面产物/镜像分发");
  if (existsSync(join(ADMIN, "dist"))) {
    assert.ok(
      existsSync(join(ADMIN, "dist", "THIRD_PARTY_NOTICES.md")),
      "构建产物 dist/ 应随附 THIRD_PARTY_NOTICES.md",
    );
  }
});
