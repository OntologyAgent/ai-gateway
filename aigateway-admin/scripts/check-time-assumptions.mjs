// #469 测试时间假设静态检查（AC-1、AC-2）。
// 纯文本扫描测试与回归脚本，不执行被扫文件、不联网、不读当前时钟；
// 规则 R1–R4 与基线/豁免清单格式见 docs/design/469-测试时间假设静态检查与评审清单.md。
// 用法：在仓库根运行 node aigateway-admin/scripts/check-time-assumptions.mjs
// 退出码：0 通过；1 违规（新违规、陈旧条目、基线与豁免扩大或非法）；2 检查自身错误。
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, realpathSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const MANIFEST_REL = "aigateway-admin/scripts/time-assumption-baseline.json";
export const SCAN_ROOTS = [
  "aigateway-admin/tests/backend",
  "aigateway-admin/tests/frontend",
  "aigateway-admin/scripts",
  "gateway/tests",
  "gateway/src",
];

const WAIVER_CATEGORIES = new Set(["fixed_input_parse", "fixed_input_format", "fixed_input_display"]);

const REASONS = {
  R1: "模块加载时取当前日期作为共享基准",
  R2: "真实时钟与固定日历日期断言混用",
  R3: "固定日历日期写死为到期/生效/周期边界",
  R4: "贴近秒/周期阈值的真实时钟偏移余量不足",
};

// 常用周期阈值（秒）：5 分钟、1 小时、5 小时、1 天。
const CYCLE_THRESHOLDS = [300, 3600, 18000, 86400];

const CLOCK_RE = {
  py: /\b(?:datetime\.(?:now|utcnow)|date\.today|time\.(?:time|monotonic))\s*\(/,
  mjs: /(?:\bDate\.now\s*\(|\bnew\s+Date\s*\(\s*\)|\bnowAnchor\s*\()/,
  rs: /\b(?:(?:Utc|Local|SystemTime|Instant)::now\s*\()/,
};

const DATE_LITERAL_RE = /\b(?:19|20)\d{2}-\d{2}-\d{2}(?!\d)/;
const ASSERTION_RE =
  /\b(?:assert|assertEqual|assertNotEqual|assertTrue|assertFalse|assertIn|assertNotIn|assertIs|assertIsNot|assertIsNone|assertIsNotNone|assertAlmostEqual|assertRaises|assertRegex|assertCountEqual|assertGreater|assertGreaterEqual|assertLess|assertLessEqual|assert_eq|assert_ne|expect)\b|\.to(?:Be|Equal|StrictEqual)\s*\(/;
const NOW_WORD_RE = /\b(?:today|now|current|current_period|currentPeriod|this_period|thisPeriod)\b|今日|本期|当前/;

const EXPIRY_FIELD_RE = new RegExp(
  "(?<![A-Za-z0-9_])expir(?:es|ed|y)(?![A-Za-z0-9_])" +
    "|(?<![A-Za-z0-9])(?:[A-Za-z]+[_-])?expir(?:es|ed|y)[_-]?(?:at|time|date|until|end)(?![A-Za-z0-9])" +
    "|(?<![A-Za-z0-9])reset[_-]?(?:at|time)(?![A-Za-z0-9])" +
    "|(?<![A-Za-z0-9])resets[_-]?(?:at|time)(?![A-Za-z0-9])" +
    "|(?<![A-Za-z0-9])next[_-]?reset\\w*" +
    "|(?<![A-Za-z0-9])valid[_-]?(?:until|to)(?![A-Za-z0-9])" +
    "|(?<![A-Za-z0-9])invalid[_-]?at(?![A-Za-z0-9])",
  "i",
);
const EFFECTIVE_FIELD_RE =
  /(?<![A-Za-z0-9])(?:effective\w*|valid[_-]?from\w*|starts?[_-]?(?:at|from)|ends?[_-]?(?:at|to)|window[_-]?(?:start|end|from|to)|period[_-]?(?:start|end)|from[_-]?day|to[_-]?day|usage[_-]?date)/i;

const NUM_UNIT_VARS = {
  SECOND_MS: 1000,
  SECONDS_MS: 1000,
  MINUTE_MS: 60 * 1000,
  MINUTES_MS: 60 * 1000,
  HOUR_MS: 60 * 60 * 1000,
  HOURS_MS: 60 * 60 * 1000,
  DAY_MS: 24 * 60 * 60 * 1000,
};

/** 归一化命中行后按规则与同文件同规则序号算指纹；行号与缩进不影响，内容变化即变。 */
export function fingerprint(rule, lineText, occurrence = 1) {
  const normalized = String(lineText).trim().replace(/\s+/g, " ");
  return createHash("sha256").update(`${rule}\n${normalized}\n${occurrence}`).digest("hex");
}

function languageOf(rel) {
  if (rel.endsWith(".py")) return "py";
  if (rel.endsWith(".mjs")) return "mjs";
  if (rel.endsWith(".rs")) return "rs";
  return null;
}

// 去掉注释但保留字符串（用于字段名与日期字面量），并产出屏蔽字符串内容的代码视图（用于时钟与关键字）。
function analyzeLine(raw, lang, state) {
  let stripped = "";
  let masked = "";
  let i = 0;
  const blank = (n) => " ".repeat(Math.max(0, n));
  while (i < raw.length) {
    if (lang === "py" && state.triple) {
      const close = raw.indexOf(state.triple, i);
      if (close === -1) {
        stripped += raw.slice(i);
        masked += blank(raw.length - i);
        return { stripped, masked };
      }
      const end = close + 3;
      stripped += raw.slice(i, end);
      masked += blank(end - i);
      state.triple = null;
      i = end;
      continue;
    }
    if (state.block) {
      const close = raw.indexOf("*/", i);
      if (close === -1) {
        masked += blank(raw.length - i);
        return { stripped, masked };
      }
      i = close + 2;
      state.block = false;
      continue;
    }
    const ch = raw[i];
    if (lang === "py" && ch === "#") break;
    if (lang !== "py" && ch === "/" && raw[i + 1] === "/") break;
    if (lang !== "py" && ch === "/" && raw[i + 1] === "*") {
      state.block = true;
      i += 2;
      continue;
    }
    if (lang === "py" && (raw.startsWith('"""', i) || raw.startsWith("'''", i))) {
      const quote = raw.slice(i, i + 3);
      const close = raw.indexOf(quote, i + 3);
      const end = close === -1 ? raw.length : close + 3;
      stripped += raw.slice(i, end);
      masked += quote + blank(end - i - 6) + (close === -1 ? "" : quote);
      if (close === -1) state.triple = quote;
      i = end;
      continue;
    }
    if (ch === '"' || ch === "'" || (lang === "mjs" && ch === "`")) {
      const quote = ch;
      let j = i + 1;
      while (j < raw.length) {
        if (raw[j] === "\\") {
          j += 2;
          continue;
        }
        if (raw[j] === quote) {
          j += 1;
          break;
        }
        j += 1;
      }
      const seg = raw.slice(i, j);
      stripped += seg;
      masked += quote + blank(seg.length - 2) + (seg.length > 1 ? quote : "");
      i = j;
      continue;
    }
    stripped += ch;
    masked += ch;
    i += 1;
  }
  return { stripped, masked };
}

function isAssertionLine(masked) {
  return ASSERTION_RE.test(masked);
}

// 数值表达式求值：支持整数/小数/科学计数法（60e3）、下划线分隔、+ - * / 括号与已知常量名。
function evalNumeric(expr, vars) {
  const src = String(expr).replace(/_/g, " ").trim();
  if (!src) return null;
  let pos = 0;
  const skip = () => {
    while (pos < src.length && /\s/.test(src[pos])) pos += 1;
  };
  const parseExpr = () => {
    let left = parseTerm();
    if (left === null) return null;
    for (;;) {
      skip();
      const op = src[pos];
      if (op !== "+" && op !== "-") return left;
      pos += 1;
      const right = parseTerm();
      if (right === null) return null;
      left = op === "+" ? left + right : left - right;
    }
  };
  const parseTerm = () => {
    let left = parseFactor();
    if (left === null) return null;
    for (;;) {
      skip();
      const op = src[pos];
      if (op !== "*" && op !== "/") return left;
      pos += 1;
      const right = parseFactor();
      if (right === null) return null;
      left = op === "*" ? left * right : left / right;
    }
  };
  const parseFactor = () => {
    skip();
    if (src[pos] === "+") {
      pos += 1;
      return parseFactor();
    }
    if (src[pos] === "-") {
      pos += 1;
      const value = parseFactor();
      return value === null ? null : -value;
    }
    if (src[pos] === "(") {
      pos += 1;
      const value = parseExpr();
      skip();
      if (src[pos] !== ")") return null;
      pos += 1;
      return value;
    }
    const numMatch = /^(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?/.exec(src.slice(pos));
    if (numMatch) {
      pos += numMatch[0].length;
      return Number(numMatch[0]);
    }
    const idMatch = /^[A-Za-z_$][\w$]*/.exec(src.slice(pos));
    if (idMatch) {
      pos += idMatch[0].length;
      const value = vars[idMatch[0]];
      return typeof value === "number" && Number.isFinite(value) ? value : null;
    }
    return null;
  };
  const value = parseExpr();
  skip();
  if (value === null || pos !== src.length || !Number.isFinite(value)) return null;
  return value;
}

function isNearThresholdSeconds(seconds) {
  const abs = Math.abs(seconds);
  if (abs <= 30) return true;
  return CYCLE_THRESHOLDS.some((threshold) => Math.abs(abs - threshold) < 30);
}

function collectJsConstVars(lines) {
  const vars = { ...NUM_UNIT_VARS };
  for (const line of lines) {
    const match = /^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*([0-9eE_+\-*/().\s]+);/.exec(
      line.masked,
    );
    if (!match) continue;
    const value = evalNumeric(match[2], vars);
    if (value !== null) vars[match[1]] = value;
  }
  return vars;
}

// 从 start 位置开始读一段算术表达式（数字、已知常量、+ - * / 括号），遇到其他符号停止。
function readArithmetic(text, start) {
  let i = start;
  let depth = 0;
  const allowed = /[0-9A-Za-z_$.+\-*/() \t]/;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "(") {
      depth += 1;
      i += 1;
      continue;
    }
    if (ch === ")") {
      if (depth === 0) break;
      depth -= 1;
      i += 1;
      continue;
    }
    if (!allowed.test(ch)) break;
    i += 1;
  }
  return { expr: text.slice(start, i), end: i };
}

function pyTimedeltaSeconds(masked) {
  const results = [];
  const re = /timedelta\s*\(([^()]*)\)/g;
  let match;
  while ((match = re.exec(masked)) !== null) {
    const args = match[1];
    let total = 0;
    let ok = true;
    const parts = args.split(",").map((part) => part.trim()).filter(Boolean);
    for (const part of parts) {
      const kw = /^([A-Za-z_]\w*)\s*=\s*(.+)$/.exec(part);
      if (kw) {
        const unit = kw[1];
        const value = evalNumeric(kw[2], {});
        if (value === null) {
          ok = false;
          break;
        }
        const factor = {
          days: 86400,
          hours: 3600,
          minutes: 60,
          seconds: 1,
          milliseconds: 0.001,
          microseconds: 0.000001,
        }[unit];
        if (factor === undefined) {
          ok = false;
          break;
        }
        total += value * factor;
      } else {
        const value = evalNumeric(part, {});
        if (value === null) {
          ok = false;
          break;
        }
        total += value;
      }
    }
    if (ok) results.push(total);
  }
  return results;
}

function pyPlainSecondsOffsets(masked) {
  const offsets = [];
  const re = /time\.(?:time|monotonic)\s*\(\s*\)\s*([+-])\s*(\d+(?:\.\d+)?)/g;
  let match;
  while ((match = re.exec(masked)) !== null) {
    const value = Number(match[2]);
    offsets.push(match[1] === "-" ? -value : value);
  }
  return offsets;
}

function jsOffsetSecondsAfterClock(line, vars) {
  const offsets = [];
  const re = /(?:\bDate\.now\s*\(\s*\)|\bnew\s+Date\s*\(\s*\)|\bnowAnchor\s*\(\s*\))/g;
  let match;
  while ((match = re.exec(line)) !== null) {
    let i = match.index + match[0].length;
    for (;;) {
      while (i < line.length && /\s/.test(line[i])) i += 1;
      const sign = line[i];
      if (sign !== "+" && sign !== "-") break;
      const next = line[i + 1];
      if (next === sign) break;
      const { expr, end } = readArithmetic(line, i + 1);
      const trimmed = expr.trim();
      if (!trimmed) break;
      const ms = evalNumeric(trimmed, vars);
      if (ms !== null) offsets.push((sign === "-" ? -ms : ms) / 1000);
      i = end;
    }
  }
  return offsets;
}

function rsDurationSeconds(masked) {
  const results = [];
  const re =
    /\b(?:Duration|TimeDelta)::(?:(seconds|milliseconds|minutes|hours|days|from_secs|from_millis|from_secs_f64))\s*\(\s*(-?[0-9_]+(?:\.[0-9]+)?)\s*\)/g;
  let match;
  while ((match = re.exec(masked)) !== null) {
    const unit = match[1];
    const value = Number(match[2].replace(/_/g, ""));
    const factor = {
      seconds: 1,
      milliseconds: 0.001,
      minutes: 60,
      hours: 3600,
      days: 86400,
      from_secs: 1,
      from_millis: 0.001,
      from_secs_f64: 1,
    }[unit];
    results.push(value * factor);
  }
  return results;
}

// 判断一行里是否含贴近阈值的偏移（按语言解析 timedelta / 毫秒表达式 / Duration）。
function lineHasNearOffset(lineInfo, lang, vars) {
  const { masked } = lineInfo;
  if (lang === "py") {
    const offsets = [...pyTimedeltaSeconds(masked), ...pyPlainSecondsOffsets(masked)];
    return offsets.some(isNearThresholdSeconds);
  }
  if (lang === "rs") {
    return rsDurationSeconds(masked).some(isNearThresholdSeconds);
  }
  for (const seconds of jsOffsetSecondsAfterClock(masked, vars)) {
    if (isNearThresholdSeconds(seconds)) return true;
  }
  return false;
}

function parenDelta(masked) {
  let delta = 0;
  for (const ch of masked) {
    if (ch === "(") delta += 1;
    else if (ch === ")") delta -= 1;
  }
  return delta;
}

function trackPython(lines) {
  const records = [];
  const lineFn = new Array(lines.length).fill(null);
  const stack = [];
  for (let i = 0; i < lines.length; i += 1) {
    const { raw, stripped, masked } = lines[i];
    const trimmedRaw = raw.trim();
    const isBlank = trimmedRaw === "";
    const isCommentOnly = trimmedRaw.startsWith("#") || (stripped.trim() === "" && masked.trim() === "");
    const indent = /^[ \t]*/.exec(raw)[0].replace(/\t/g, "    ").length;
    // 多行函数签名的括号未闭合前不按缩进结束函数。
    const top = stack.length ? stack[stack.length - 1] : null;
    if (top && top.parens > 0) {
      if (!isBlank && !isCommentOnly) top.parens += parenDelta(masked);
      lineFn[i] = top.record;
      if (!isBlank && !isCommentOnly) top.record.lines.push(i);
      continue;
    }
    if (isBlank || isCommentOnly) {
      lineFn[i] = stack.length ? stack[stack.length - 1].record : null;
      continue;
    }
    while (stack.length && indent <= stack[stack.length - 1].indent) {
      const popped = stack.pop();
      popped.record.endLine = i;
    }
    const defMatch = /^\s*(?:async\s+)?def\s+(\w+)\s*\(/.exec(masked);
    if (defMatch) {
      lineFn[i] = stack.length ? stack[stack.length - 1].record : null;
      const record = {
        name: defMatch[1],
        zeroArgs: /^\s*(?:async\s+)?def\s+\w+\s*\(\s*\)/.test(masked),
        startLine: i + 1,
        endLine: lines.length,
        indent,
        lines: [],
      };
      records.push(record);
      stack.push({ indent, record, parens: Math.max(0, parenDelta(masked)) });
      continue;
    }
    const current = stack.length ? stack[stack.length - 1].record : null;
    lineFn[i] = current;
    if (current) current.lines.push(i);
  }
  return { records, lineFn };
}

function isFunctionOpener(masked, lang) {
  if (lang === "rs") return /\bfn\s+[A-Za-z_]\w*/.test(masked);
  return (
    /\bfunction\b/.test(masked) ||
    /=>/.test(masked) ||
    /^\s*(?:async\s+)?[A-Za-z_$][\w$]*\s*\([^)]*\)\s*\{\s*$/.test(masked)
  );
}

function trackBraced(lines, lang) {
  const records = [];
  const lineFn = new Array(lines.length).fill(null);
  const stack = [];
  for (let i = 0; i < lines.length; i += 1) {
    const { masked } = lines[i];
    const fnAtStart = stack.length ? stack[stack.length - 1].fn : null;
    lineFn[i] = fnAtStart;
    let opensFunction = isFunctionOpener(masked, lang);
    for (const ch of masked) {
      if (ch === "{") {
        const parentFn = stack.length ? stack[stack.length - 1].fn : null;
        if (opensFunction) {
          const record = { name: "", args: "", startLine: i + 1, endLine: i + 1, lines: [] };
          records.push(record);
          stack.push({ fn: record, owns: true });
          opensFunction = false;
        } else {
          stack.push({ fn: parentFn, owns: false });
        }
      } else if (ch === "}") {
        const frame = stack.pop();
        if (frame && frame.owns) frame.fn.endLine = i + 1;
      }
    }
  }
  for (let i = 0; i < lines.length; i += 1) {
    if (lineFn[i]) lineFn[i].lines.push(i);
  }
  return { records, lineFn };
}

function gatewaySrcTestMask(lines) {
  const inTest = new Array(lines.length).fill(false);
  let pending = false;
  const stack = [];
  for (let i = 0; i < lines.length; i += 1) {
    const { masked } = lines[i];
    if (/#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]/.test(masked)) pending = true;
    const isModOpen = pending && /\bmod\s+[A-Za-z_]\w*\s*\{/.test(masked);
    if (isModOpen) pending = false;
    let opensMod = isModOpen;
    for (const ch of masked) {
      if (ch === "{") {
        stack.push(opensMod);
        opensMod = false;
      } else if (ch === "}") {
        stack.pop();
      }
    }
    if (stack.some(Boolean)) inTest[i] = true;
  }
  return inTest;
}

function walkFiles(root, relDir, predicate, out) {
  const full = path.join(root, relDir);
  if (!existsSync(full)) return;
  const entries = readdirSync(full, { withFileTypes: true }).sort((a, b) =>
    a.name < b.name ? -1 : a.name > b.name ? 1 : 0,
  );
  for (const entry of entries) {
    const rel = `${relDir}/${entry.name}`;
    if (entry.isDirectory()) {
      walkFiles(root, rel, predicate, out);
    } else if (entry.isFile() && predicate(rel)) {
      out.push(rel);
    }
  }
}

function collectScanFiles(root) {
  const files = [];
  walkFiles(root, "aigateway-admin/tests/backend", (rel) => rel.endsWith(".py"), files);
  walkFiles(root, "aigateway-admin/tests/frontend", (rel) => rel.endsWith(".mjs"), files);
  const scriptsDir = path.join(root, "aigateway-admin/scripts");
  for (const entry of readdirSync(scriptsDir, { withFileTypes: true }).sort((a, b) =>
    a.name < b.name ? -1 : a.name > b.name ? 1 : 0,
  )) {
    if (entry.isFile() && /^check-.*\.mjs$/.test(entry.name)) {
      files.push(`aigateway-admin/scripts/${entry.name}`);
    }
  }
  walkFiles(root, "gateway/tests", (rel) => rel.endsWith(".rs"), files);
  const srcFiles = [];
  walkFiles(root, "gateway/src", (rel) => rel.endsWith(".rs"), srcFiles);
  files.push(...srcFiles);
  return files.sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

function analyzeFile(root, rel) {
  const lang = languageOf(rel);
  const rawText = readFileSync(path.join(root, rel), "utf8");
  const rawLines = rawText.split("\n").map((line) => line.replace(/\r$/, ""));
  const state = { block: false, triple: null };
  const lines = rawLines.map((raw) => {
    const analyzed = analyzeLine(raw, lang, state);
    return { raw, ...analyzed };
  });
  let lineFn;
  let records;
  if (lang === "py") {
    ({ lineFn, records } = trackPython(lines));
  } else {
    ({ lineFn, records } = trackBraced(lines, lang));
  }
  if (lang === "rs" && rel.startsWith("gateway/src/")) {
    const mask = gatewaySrcTestMask(lines);
    return { lang, lines, lineFn, records, scanMask: mask };
  }
  return { lang, lines, lineFn, records, scanMask: null };
}

function scanFile(root, rel) {
  const { lang, lines, lineFn, records, scanMask } = analyzeFile(root, rel);
  const hits = [];
  const addHit = (lineIndex, rule) => {
    hits.push({ path: rel, line: lineIndex + 1, rule, reason: REASONS[rule], rawLine: lines[lineIndex].raw });
  };
  const scanned = (i) => scanMask === null || scanMask[i];

  // 文件级真实时钟与当前日期断言，用于 R3 生效期/周期/用量字段的条件判断。
  let fileHasClock = false;
  let fileAssertsCurrent = false;
  for (let i = 0; i < lines.length; i += 1) {
    if (!scanned(i)) continue;
    if (CLOCK_RE[lang].test(lines[i].masked)) fileHasClock = true;
    if (isAssertionLine(lines[i].masked) && NOW_WORD_RE.test(lines[i].stripped)) fileAssertsCurrent = true;
  }

  // 识别返回真实时钟的无参辅助函数（如 _now()），用于函数级 R2/R4 判断。
  const clockHelpers = new Set();
  for (const record of records) {
    if (!record.zeroArgs) continue;
    const bodyHasClock = record.lines.some((idx) => scanned(idx) && CLOCK_RE[lang].test(lines[idx].masked));
    if (bodyHasClock && record.name) clockHelpers.add(record.name);
  }
  const helperCallRe = clockHelpers.size
    ? new RegExp(`\\b(?:${[...clockHelpers].map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})\\s*\\(\\s*\\)`)
    : null;
  const lineHasFnClock = (lineInfo) =>
    CLOCK_RE[lang].test(lineInfo.masked) || (helperCallRe !== null && helperCallRe.test(lineInfo.masked));

  const fnHasClock = new Map();
  for (const record of records) {
    const hasClock = record.lines.some((idx) => scanned(idx) && lineHasFnClock(lines[idx]));
    fnHasClock.set(record, hasClock);
  }

  const jsVars = lang === "mjs" ? collectJsConstVars(lines) : {};
  const hitKeys = new Set();
  const emit = (lineIndex, rule) => {
    const key = `${lineIndex + 1}:${rule}`;
    if (hitKeys.has(key)) return;
    hitKeys.add(key);
    addHit(lineIndex, rule);
  };

  for (let i = 0; i < lines.length; i += 1) {
    if (!scanned(i)) continue;
    const info = lines[i];
    const { masked, stripped } = info;

    // R1：模块加载取当前日期作共享基准。
    const moduleTop =
      lang === "py" ? lineFn[i] === null && !/^[ \t]/.test(info.raw) : lineFn[i] === null;
    if (moduleTop) {
      let r1 = false;
      if (lang === "py") {
        r1 =
          (/\bdatetime\.(?:now|utcnow)\s*\(/.test(masked) &&
            (/\.date\s*\(\s*\)/.test(masked) ||
              /strftime\s*\(\s*["']%Y-%m-%d/.test(stripped) ||
              /\.date\s*\(\s*\)\s*\.isoformat/.test(masked))) ||
          /\bdate\.today\s*\(/.test(masked);
      } else if (lang === "mjs") {
        r1 =
          (/\bnew\s+Date\s*\(\s*\)/.test(masked) || /\bDate\.now\s*\(/.test(masked)) &&
          /\.toISOString\s*\(\s*\)/.test(stripped) &&
          (/\.(?:slice|substring)\s*\(\s*0\s*,\s*10\s*\)/.test(masked) ||
            /\.split\s*\(\s*["']T["']/.test(stripped) ||
            /getFullYear\s*\(/.test(masked) ||
            /toLocaleDateString/.test(masked));
      } else if (lang === "rs") {
        r1 =
          /\b(?:Utc|Local)::now\s*\(/.test(masked) &&
          (/format\s*\(\s*["']%Y-%m-%d/.test(stripped) ||
            /\.date_naive\s*\(|\.date\s*\(/.test(masked));
      }
      if (r1) emit(i, "R1");
    }

    // R3：固定日历日期写死为到期/生效/周期边界。
    if (DATE_LITERAL_RE.test(stripped)) {
      if (EXPIRY_FIELD_RE.test(stripped)) {
        emit(i, "R3");
      } else if (EFFECTIVE_FIELD_RE.test(stripped) && (fileHasClock || fileAssertsCurrent)) {
        emit(i, "R3");
      }
    }
  }

  // R2/R4：按函数范围判断。
  for (const record of records) {
    if (!fnHasClock.get(record)) continue;
    for (const idx of record.lines) {
      if (!scanned(idx)) continue;
      const info = lines[idx];
      // R2：同一函数内真实时钟与固定日历日期断言混用。
      if (isAssertionLine(info.masked) && DATE_LITERAL_RE.test(info.stripped)) {
        emit(idx, "R2");
      }
      // R4：函数内贴近阈值的真实时钟偏移夹具（Python 辅助函数 _now() 形态需要函数级判断）。
      if (lang === "py" && lineHasNearOffset(info, lang, jsVars)) emit(idx, "R4");
    }
  }

  // 模块级或未落在函数体内的行：时钟与偏移同一行也命中 R4。
  for (let i = 0; i < lines.length; i += 1) {
    if (!scanned(i)) continue;
    const info = lines[i];
    if (!CLOCK_RE[lang].test(info.masked)) continue;
    if (lang === "mjs") {
      const offsets = jsOffsetSecondsAfterClock(info.masked, jsVars);
      if (offsets.some(isNearThresholdSeconds)) emit(i, "R4");
    } else {
      if (lineHasNearOffset(info, lang, jsVars)) emit(i, "R4");
    }
  }

  return hits;
}

function runGit(root, args) {
  return spawnSync("git", args, { cwd: root, encoding: "utf8" });
}

function resolveBaseCommit(root) {
  const baseRefRaw = process.env.GITHUB_BASE_REF;
  const inActions = process.env.GITHUB_ACTIONS === "true";
  const candidates = [];
  if (baseRefRaw && baseRefRaw.trim() !== "") {
    const ref = baseRefRaw.trim();
    candidates.push(ref, `refs/remotes/origin/${ref}`);
    if (inActions) candidates.push("FETCH_HEAD");
  } else {
    // 未设置 GITHUB_BASE_REF 时只解析 origin/main，不回退本地 main 或 HEAD，避免取不到基准时放行。
    candidates.push("origin/main");
  }
  for (const candidate of candidates) {
    const result = runGit(root, ["rev-parse", "--verify", "--quiet", `${candidate}^{commit}`]);
    if (result.status === 0 && result.stdout.trim()) {
      return { sha: result.stdout.trim(), error: null };
    }
  }
  return { sha: null, error: `基准 git 版本取不到（尝试：${candidates.join("、")}）` };
}

function readBaseManifest(root, sha) {
  const cat = runGit(root, ["cat-file", "-e", `${sha}:${MANIFEST_REL}`]);
  if (cat.status !== 0) return { exists: false, raw: null };
  const show = runGit(root, ["show", `${sha}:${MANIFEST_REL}`]);
  if (show.status !== 0) {
    throw new CheckerError(`读取基准清单失败：${(show.stderr || "").trim()}`);
  }
  return { exists: true, raw: show.stdout };
}

class CheckerError extends Error {}

function parseManifestRaw(raw, label) {
  let data;
  try {
    data = JSON.parse(raw);
  } catch (error) {
    throw new CheckerError(`${label} JSON 格式错误：${error.message}`);
  }
  if (
    data === null ||
    typeof data !== "object" ||
    Array.isArray(data) ||
    !Array.isArray(data.baseline) ||
    !Array.isArray(data.waivers)
  ) {
    throw new CheckerError(`${label} 结构错误：需为含 baseline 与 waivers 数组的对象`);
  }
  return data;
}

function canonicalEntry(entry) {
  if (entry === null || typeof entry !== "object" || Array.isArray(entry)) return JSON.stringify(entry);
  const keys = Object.keys(entry).sort();
  const normalized = {};
  for (const key of keys) normalized[key] = entry[key];
  return JSON.stringify(normalized);
}

function validateManifestEntries(root, manifest) {
  const illegal = [];
  const checkList = (list, kind) => {
    for (const entry of list) {
      const label = kind === "waiver" ? "豁免条目" : "基线条目";
      const pathText = entry && typeof entry === "object" && typeof entry.path === "string" ? entry.path : "";
      const ruleText = entry && typeof entry === "object" && typeof entry.rule === "string" ? entry.rule : "";
      const fail = (detail) => {
        illegal.push({
          path: pathText || String(entry && entry.path),
          rule: ruleText || "*",
          detail,
        });
      };
      if (entry === null || typeof entry !== "object" || Array.isArray(entry)) {
        fail(`${label}不是对象`);
        continue;
      }
      if (typeof entry.path !== "string" || entry.path.trim() === "") {
        fail(`${label}缺少 path`);
        continue;
      }
      if (/[*?[\]{}]/.test(entry.path)) {
        fail(`${label}使用通配或规则级路径：${entry.path}`);
        continue;
      }
      if (entry.path.includes("\\") || entry.path.startsWith("/") || entry.path.endsWith("/")) {
        fail(`${label}路径必须是仓库相对 POSIX 文件路径（非目录）：${entry.path}`);
        continue;
      }
      if (entry.path.split("/").some((seg) => seg === "" || seg === "." || seg === "..")) {
        fail(`${label}路径非法：${entry.path}`);
        continue;
      }
      const fullPath = path.join(root, entry.path);
      if (!existsSync(fullPath)) {
        fail(`${label}路径不是已存在的文件（禁止目录或通配）：${entry.path}`);
        continue;
      }
      let isFile = false;
      try {
        isFile = statSync(fullPath).isFile();
      } catch {
        isFile = false;
      }
      if (!isFile) {
        fail(`${label}路径是目录或不可读文件：${entry.path}`);
        continue;
      }
      if (typeof entry.rule !== "string" || !/^R[1-4]$/.test(entry.rule)) {
        fail(`${label}规则必须精确为 R1–R4（禁止规则级通配）：${entry.path} 规则=${entry.rule}`);
        continue;
      }
      if (kind === "waiver" && entry.rule !== "R3") {
        fail(`仅 R3 可豁免，${entry.rule} 不可豁免：${entry.path}`);
        continue;
      }
      if (typeof entry.fingerprint !== "string" || entry.fingerprint.trim() === "") {
        fail(`${label}缺少 fingerprint（禁止整类放行）：${entry.path}`);
        continue;
      }
      if (typeof entry.reason !== "string" || entry.reason.trim() === "") {
        fail(`${label}缺少 reason（理由）：${entry.path} [${entry.rule}]`);
        continue;
      }
      if (typeof entry.owner !== "string" || entry.owner.trim() === "") {
        fail(`${label}缺少 owner（责任边界）：${entry.path} [${entry.rule}]`);
        continue;
      }
      if (kind === "waiver" && !WAIVER_CATEGORIES.has(entry.category)) {
        fail(`豁免分类必须为固定枚举 fixed_input_parse/fixed_input_format/fixed_input_display：${entry.path}`);
        continue;
      }
    }
  };
  checkList(manifest.baseline, "baseline");
  checkList(manifest.waivers, "waiver");
  return illegal;
}

function compareBaseAndCurrentManifests(baseManifest, currentManifest) {
  const problems = [];
  const addedWaivers = [];
  const removedWaivers = [];

  const baseBaseline = baseManifest.baseline.map(canonicalEntry);
  const usedBaseBaseline = new Array(baseBaseline.length).fill(false);
  for (const entry of currentManifest.baseline) {
    const canonical = canonicalEntry(entry);
    const idx = baseBaseline.findIndex((item, i) => !usedBaseBaseline[i] && item === canonical);
    if (idx === -1) {
      problems.push({
        path: entry && typeof entry.path === "string" ? entry.path : "",
        rule: entry && typeof entry.rule === "string" ? entry.rule : "*",
        detail: "基线条目新增或内容变化（基线只许减少）",
      });
    } else {
      usedBaseBaseline[idx] = true;
    }
  }

  const baseWaivers = baseManifest.waivers.map(canonicalEntry);
  const usedBaseWaivers = new Array(baseWaivers.length).fill(false);
  for (const entry of currentManifest.waivers) {
    const canonical = canonicalEntry(entry);
    const idx = baseWaivers.findIndex((item, i) => !usedBaseWaivers[i] && item === canonical);
    if (idx === -1) {
      addedWaivers.push(entry);
    } else {
      usedBaseWaivers[idx] = true;
    }
  }
  for (let i = 0; i < baseManifest.waivers.length; i += 1) {
    if (!usedBaseWaivers[i]) removedWaivers.push(baseManifest.waivers[i]);
  }
  return { problems, addedWaivers, removedWaivers };
}

function compareByteOrder(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function sortViolationLines(items) {
  return items.sort((a, b) => {
    const byPath = compareByteOrder(a.path, b.path);
    if (byPath !== 0) return byPath;
    if (a.line !== b.line) return a.line - b.line;
    return compareByteOrder(a.rule, b.rule);
  });
}

function runChecker(root) {
  for (const rel of SCAN_ROOTS) {
    const full = path.join(root, rel);
    if (!existsSync(full) || !statSync(full).isDirectory()) {
      throw new CheckerError(`扫描根缺失：${rel}`);
    }
  }
  const base = resolveBaseCommit(root);
  if (!base.sha) throw new CheckerError(base.error);
  const baseManifestInfo = readBaseManifest(root, base.sha);
  const baseManifest = baseManifestInfo.exists ? parseManifestRaw(baseManifestInfo.raw, "基准清单") : null;

  const manifestFull = path.join(root, MANIFEST_REL);
  const currentExists = existsSync(manifestFull);
  let currentManifest = { baseline: [], waivers: [] };
  if (currentExists) {
    let raw;
    try {
      raw = readFileSync(manifestFull, "utf8");
    } catch (error) {
      throw new CheckerError(`读取清单失败：${error.message}`);
    }
    currentManifest = parseManifestRaw(raw, "当前清单");
  }

  const stdoutLines = [];
  const violationItems = [];

  if (baseManifest !== null && !currentExists) {
    violationItems.push({
      path: MANIFEST_REL,
      line: 0,
      rule: "R3",
      detail: "基准已有清单时不得删除清单文件",
    });
  }

  const illegal = validateManifestEntries(root, currentManifest);
  for (const item of illegal) {
    violationItems.push({ path: item.path, line: 0, rule: item.rule, detail: `清单非法：${item.detail}` });
  }

  let addedWaivers = [];
  let removedWaivers = [];
  if (baseManifest !== null && currentExists) {
    const comparison = compareBaseAndCurrentManifests(baseManifest, currentManifest);
    for (const problem of comparison.problems) {
      violationItems.push({
        path: problem.path,
        line: 0,
        rule: problem.rule,
        detail: `清单非法：${problem.detail}`,
      });
    }
    addedWaivers = comparison.addedWaivers;
    removedWaivers = comparison.removedWaivers;
  } else if (baseManifest === null && currentExists) {
    addedWaivers = [...currentManifest.waivers];
  }

  // 扫描仓库并计算指纹。
  const files = collectScanFiles(root);
  const hits = [];
  for (const rel of files) {
    hits.push(...scanFile(root, rel));
  }
  hits.sort((a, b) => {
    const byPath = compareByteOrder(a.path, b.path);
    if (byPath !== 0) return byPath;
    if (a.line !== b.line) return a.line - b.line;
    return compareByteOrder(a.rule, b.rule);
  });
  const occurrenceCounter = new Map();
  for (const hit of hits) {
    const key = `${hit.path}\u0000${hit.rule}`;
    const occurrence = (occurrenceCounter.get(key) || 0) + 1;
    occurrenceCounter.set(key, occurrence);
    hit.fingerprint = fingerprint(hit.rule, hit.rawLine, occurrence);
  }

  // 清单条目与命中匹配：豁免只解释 R3，基线解释其余。
  const baselineEntries = currentManifest.baseline.filter(
    (entry) => entry && typeof entry === "object" && !Array.isArray(entry),
  );
  const waiverEntries = currentManifest.waivers.filter(
    (entry) => entry && typeof entry === "object" && !Array.isArray(entry),
  );
  const usedBaseline = new Set();
  const usedWaiver = new Set();
  const waiverLines = [];
  for (const hit of hits) {
    const baselineKey = `${hit.path}\u0000${hit.rule}\u0000${hit.fingerprint}`;
    let explained = false;
    if (hit.rule === "R3") {
      const waiverIndex = waiverEntries.findIndex(
        (entry, i) => !usedWaiver.has(i) && `${entry.path}\u0000${entry.rule}\u0000${entry.fingerprint}` === baselineKey,
      );
      if (waiverIndex !== -1) {
        usedWaiver.add(waiverIndex);
        explained = true;
        waiverLines.push({
          path: hit.path,
          line: hit.line,
          rule: "R3",
          reason: waiverEntries[waiverIndex].reason,
        });
      }
    }
    if (!explained) {
      const baselineIndex = baselineEntries.findIndex(
        (entry, i) => !usedBaseline.has(i) && `${entry.path}\u0000${entry.rule}\u0000${entry.fingerprint}` === baselineKey,
      );
      if (baselineIndex !== -1) {
        usedBaseline.add(baselineIndex);
        explained = true;
      }
    }
    if (!explained) {
      violationItems.push({
        path: hit.path,
        line: hit.line,
        rule: hit.rule,
        detail: hit.reason,
        isHit: true,
      });
    }
  }
  baselineEntries.forEach((entry, i) => {
    if (!usedBaseline.has(i)) {
      violationItems.push({
        path: entry.path,
        line: 0,
        rule: entry.rule,
        detail: `陈旧基线条目：当前没有匹配命中（${String(entry.fingerprint).slice(0, 12)}…）`,
      });
    }
  });
  waiverEntries.forEach((entry, i) => {
    if (!usedWaiver.has(i)) {
      violationItems.push({
        path: entry.path,
        line: 0,
        rule: entry.rule,
        detail: `陈旧豁免条目：当前没有匹配命中（${String(entry.fingerprint).slice(0, 12)}…）`,
      });
    }
  });

  // 输出：违规行按路径、行号、规则排序；豁免行、豁免新增/移除单列且排序稳定。
  const dedupedViolations = [];
  const seenViolation = new Set();
  for (const item of violationItems) {
    const key = `${item.path}\u0000${item.line}\u0000${item.rule}\u0000${item.detail}`;
    if (seenViolation.has(key)) continue;
    seenViolation.add(key);
    dedupedViolations.push(item);
  }
  sortViolationLines(dedupedViolations);
  for (const item of dedupedViolations) {
    stdoutLines.push(`${item.path}:${item.line}: [${item.rule}] ${item.detail}`);
  }
  waiverLines.sort((a, b) => {
    const byPath = compareByteOrder(a.path, b.path);
    if (byPath !== 0) return byPath;
    return a.line - b.line;
  });
  for (const item of waiverLines) {
    stdoutLines.push(`waiver: ${item.path}:${item.line}: [${item.rule}] ${item.reason}`);
  }
  addedWaivers
    .slice()
    .sort((a, b) => {
      const byPath = compareByteOrder(a.path || "", b.path || "");
      if (byPath !== 0) return byPath;
      return compareByteOrder(a.fingerprint || "", b.fingerprint || "");
    })
    .forEach((entry) => {
      stdoutLines.push(`waiver-added: ${entry.path} [${entry.rule}] ${entry.fingerprint}`);
    });
  removedWaivers
    .slice()
    .sort((a, b) => {
      const byPath = compareByteOrder(a.path || "", b.path || "");
      if (byPath !== 0) return byPath;
      return compareByteOrder(a.fingerprint || "", b.fingerprint || "");
    })
    .forEach((entry) => {
      stdoutLines.push(`waiver-removed: ${entry.path} [${entry.rule}] ${entry.fingerprint}`);
    });

  return { status: dedupedViolations.length > 0 ? 1 : 0, stdoutLines };
}

function isMainModule() {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

function main() {
  try {
    const { status, stdoutLines } = runChecker(process.cwd());
    // 用 exitCode 让 stdout 写完再自然退出；console.log 后立即 process.exit 会在管道下截断输出
    if (stdoutLines.length > 0) process.stdout.write(`${stdoutLines.join("\n")}\n`);
    process.exitCode = status;
  } catch (error) {
    if (error instanceof CheckerError) {
      console.error(`[check-time-assumptions] ${error.message}`);
      process.exitCode = 2;
      return;
    }
    console.error(`[check-time-assumptions] 内部错误：${error && error.stack ? error.stack : error}`);
    process.exitCode = 2;
  }
}

if (isMainModule()) main();
