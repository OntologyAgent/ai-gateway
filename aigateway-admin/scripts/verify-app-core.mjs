// verify-app 的纯函数与解析器：功能地图解析/校验、验收方案引用解析、脱敏、报告生成。
// 不依赖浏览器和网络，单元测试可直接通过 CLI 调用或导入本模块。
import path from "node:path";

export const KNOWN_FLOWS = [
  "login",
  "logout",
  "provider-detail",
  "wizard-open",
  "wizard-models",
  "wizard-preview",
  "upstreams-expand",
  "upstreams-controls",
  "upstreams-new",
  "key-detail",
  "keys-issue",
  "entity-detail",
  "select-option",
  "provider-edit-open",
  "provider-add-line-open",
  "provider-model-sync-precheck",
  "subscription-create-open",
  "wizard-new-subscription",
  "system-timezone-precheck",
  "system-backup-precheck",
];

export const REQUIRED_FIELDS = [
  "功能编号",
  "功能名称",
  "所属分组",
  "页面入口路径",
  "适用角色/权限",
  "读写分类与数据影响/恢复/清理",
  "自动化程度",
  "前置条件",
  "操作步骤",
  "期望结果",
  "verify-app 检查",
];

const FM_ID_RE = /^FM-\d{2,}$/;
const EVIDENCE_RELEASE_HEADER = /^###\s+(FM-\d+)\s+(.+?)\s*$/;

/** 从 markdown 文本解析功能地图条目（不校验，校验见 validateFeatureMap）。 */
export function parseFeatureMap(markdown) {
  const lines = markdown.split(/\r?\n/);
  const raw = [];
  let group = "";
  let current = null;
  let currentField = null;

  const flush = () => {
    if (!current) return;
    raw.push(current);
    current = null;
    currentField = null;
  };

  for (const line of lines) {
    if (/^##\s+/.test(line)) {
      flush();
      group = line.replace(/^##\s+/, "").replace(/\s+#+\s*$/, "").trim();
      continue;
    }
    const heading = line.match(EVIDENCE_RELEASE_HEADER);
    if (heading) {
      flush();
      current = {
        id: heading[1].trim(),
        headingName: heading[2].trim(),
        group,
        fields: {},
        steps: [],
        expected: [],
      };
      continue;
    }
    if (/^#\s+/.test(line)) {
      flush();
      continue;
    }
    if (/^###\s+/.test(line)) {
      flush();
      continue;
    }
    if (!current) continue;
    const field = line.match(/^- ([^：]+)：(.*)$/);
    if (field) {
      const label = field[1].trim();
      current.fields[label] = field[2].trim();
      currentField = label;
      continue;
    }
    if (currentField === "操作步骤" || currentField === "期望结果") {
      const item = line.match(/^\s+\d+\.\s+(.*)$/);
      if (item) {
        (currentField === "操作步骤" ? current.steps : current.expected).push(item[1].trim());
        continue;
      }
      if (line.trim() === "") continue;
    }
    // verify-app 检查允许下面跟一个 ```json 代码块
    if (currentField === "verify-app 检查" && line.trim() !== "") {
      current.fields["verify-app 检查"] =
        (current.fields["verify-app 检查"] ? current.fields["verify-app 检查"] + "\n" : "") + line.trim();
    }
  }
  flush();

  return raw.map((item) => {
    const value = (label) => (item.fields[label] ?? "").trim();
    const specRaw = (value("verify-app 检查") || "").replace(/^```(?:json)?\s*/i, "").replace(/\s*```$/i, "").trim();
    let spec = null;
    let specError = null;
    if (specRaw) {
      try {
        spec = JSON.parse(specRaw);
      } catch (error) {
        specError = `verify-app 检查 不是合法 JSON：${error.message}`;
      }
    }
    return {
      id: item.id,
      name: value("功能名称") || item.headingName,
      headingName: item.headingName,
      group: value("所属分组") || item.group,
      route: value("页面入口路径"),
      roles: value("适用角色/权限"),
      impact: value("读写分类与数据影响/恢复/清理"),
      automation: value("自动化程度"),
      preconditions: value("前置条件"),
      steps: item.steps,
      expected: item.expected,
      specRaw,
      spec,
      specError,
      fields: item.fields,
    };
  });
}

/** 从 App.tsx 提取已接入的路由（index 记作 /）。 */
export function extractAppRoutes(appSource) {
  const routes = new Set();
  const tagRe = /<Route\b([^>]*?)\/?>/gs;
  let match;
  while ((match = tagRe.exec(appSource)) !== null) {
    const attrs = match[1];
    const pathMatch = attrs.match(/\bpath="([^"]+)"/);
    if (pathMatch) {
      routes.add("/" + pathMatch[1].replace(/^\/+/, ""));
    } else if (/\bindex\b/.test(attrs)) {
      routes.add("/");
    }
  }
  return routes;
}

/** 页面入口路径字段里的第一个路由（必须是 App.tsx 已接入的路由）。 */
export function routeFromEntry(routeField) {
  const text = String(routeField ?? "");
  const ticked = text.match(/`([^`]+)`/);
  if (ticked && ticked[1].startsWith("/")) return ticked[1].trim();
  const plain = text.match(/\/[A-Za-z0-9_:/-]*/);
  return plain ? plain[0] : "";
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function validateApiRequest(request, prefix, errors) {
  if (!isObject(request)) {
    errors.push(`${prefix} 必须是对象`);
    return;
  }
  if (typeof request.path !== "string" || !request.path.startsWith("/api/")) {
    errors.push(`${prefix}.path 必须以 /api/ 开头`);
  }
  const statusOk =
    typeof request.expectStatus === "number" ||
    (Array.isArray(request.expectStatus) && request.expectStatus.every((item) => typeof item === "number"));
  if (!statusOk) errors.push(`${prefix}.expectStatus 必须是状态码或状态码数组`);
}

function validateSpec(feature, routes, errors) {
  if (feature.specError) {
    errors.push(`${feature.id}: ${feature.specError}`);
    return;
  }
  const spec = feature.spec;
  if (!isObject(spec)) {
    errors.push(`${feature.id}: verify-app 检查 必须是 JSON 对象`);
    return;
  }
  if (typeof spec.requiresWrite !== "undefined" && typeof spec.requiresWrite !== "boolean") {
    errors.push(`${feature.id}: requiresWrite 必须是布尔值`);
  }
  if (spec.type === "page") {
    if (typeof spec.path !== "string" || !spec.path.startsWith("/")) {
      errors.push(`${feature.id}: page.path 必须以 / 开头`);
    } else if (!routes.has(spec.path)) {
      errors.push(`${feature.id}: page.path ${spec.path} 不在 App.tsx 路由里`);
    }
    if (spec.expect !== undefined && !isObject(spec.expect)) {
      errors.push(`${feature.id}: page.expect 必须是对象`);
    }
    if (spec.apiChecks !== undefined) {
      if (!Array.isArray(spec.apiChecks)) errors.push(`${feature.id}: page.apiChecks 必须是数组`);
      else spec.apiChecks.forEach((request, index) => validateApiRequest(request, `${feature.id}.apiChecks[${index}]`, errors));
    }
    return;
  }
  if (spec.type === "api") {
    const requests = Array.isArray(spec.requests) ? spec.requests : spec.request ? [spec.request] : [];
    if (requests.length === 0) errors.push(`${feature.id}: api 检查缺少 request 或 requests`);
    requests.forEach((request, index) => validateApiRequest(request, `${feature.id}.${Array.isArray(spec.requests) ? `requests[${index}]` : "request"}`, errors));
    return;
  }
  if (spec.type === "flow") {
    if (!KNOWN_FLOWS.includes(spec.flow)) {
      errors.push(`${feature.id}: 未知 flow「${spec.flow}」`);
      return;
    }
    if (spec.flow === "upstreams-controls" && !["toggle", "order"].includes(spec.kind)) {
      errors.push(`${feature.id}: upstreams-controls.kind 必须是 toggle 或 order`);
    }
    if (spec.flow === "entity-detail") {
      if (typeof spec.listPath !== "string" || !routes.has(spec.listPath)) {
        errors.push(`${feature.id}: entity-detail.listPath 不在 App.tsx 路由里`);
      }
      if (typeof spec.linkPrefix !== "string" || !spec.linkPrefix.startsWith("/")) {
        errors.push(`${feature.id}: entity-detail.linkPrefix 必须以 / 开头`);
      }
      if (typeof spec.listHeading !== "string" || !spec.listHeading) {
        errors.push(`${feature.id}: entity-detail.listHeading 必填`);
      }
      if (!Array.isArray(spec.detailText) || spec.detailText.length === 0) {
        errors.push(`${feature.id}: entity-detail.detailText 必须是非空数组`);
      }
    }
    if (spec.flow === "select-option") {
      if (typeof spec.path !== "string" || !routes.has(spec.path)) {
        errors.push(`${feature.id}: select-option.path 不在 App.tsx 路由里`);
      }
      if (typeof spec.heading !== "string" || !spec.heading) {
        errors.push(`${feature.id}: select-option.heading 必填`);
      }
      if (typeof spec.triggerLabel !== "string" || !spec.triggerLabel) {
        errors.push(`${feature.id}: select-option.triggerLabel 必填`);
      }
      if (typeof spec.option !== "string" || !spec.option) {
        errors.push(`${feature.id}: select-option.option 必填`);
      }
      if (typeof spec.expectText !== "string" || !spec.expectText) {
        errors.push(`${feature.id}: select-option.expectText 必填`);
      }
    }
    return;
  }
  errors.push(`${feature.id}: verify-app 检查 type 必须是 page、api 或 flow`);
}

/** 校验功能地图：编号唯一、字段齐全、页面路径都在 App.tsx 路由里、搜索规格可执行。 */
export function validateFeatureMap(features, { routes }) {
  const errors = [];
  const seen = new Set();
  for (const feature of features) {
    if (!FM_ID_RE.test(feature.id)) errors.push(`${feature.id}: 功能编号格式应为 FM-01 这类固定编号`);
    if (seen.has(feature.id)) errors.push(`${feature.id}: 功能编号重复`);
    seen.add(feature.id);

    for (const field of REQUIRED_FIELDS) {
      if (field === "操作步骤" || field === "期望结果") {
        const list = field === "操作步骤" ? feature.steps : feature.expected;
        if (list.length === 0) errors.push(`${feature.id}: 缺少字段「${field}」或没有编号条目`);
        continue;
      }
      const value = (feature.fields[field] ?? "").trim();
      if (!value) errors.push(`${feature.id}: 缺少字段「${field}」或内容为空`);
    }
    if (feature.fields["功能编号"] && feature.fields["功能编号"].trim() !== feature.id) {
      errors.push(`${feature.id}: 标题编号与「功能编号」字段不一致（${feature.fields["功能编号"]}）`);
    }
    if (feature.headingName && feature.name !== feature.headingName) {
      errors.push(`${feature.id}: 标题名称与「功能名称」字段不一致（${feature.name} / ${feature.headingName}）`);
    }
    if (feature.steps.length === 0) errors.push(`${feature.id}: 操作步骤至少要有 1 条编号步骤`);
    if (feature.expected.length === 0) errors.push(`${feature.id}: 期望结果至少要有 1 条编号结果`);

    const automation = (feature.automation || "").trim();
    if (automation && !/^(自动|部分自动|人工)/.test(automation)) {
      errors.push(`${feature.id}: 自动化程度必须以「自动」「部分自动」或「人工」开头`);
    }

    const productText = [
      ["前置条件", feature.fields["前置条件"] || ""],
      ["操作步骤", feature.steps.join("\n")],
      ["期望结果", feature.expected.join("\n")],
    ];
    for (const [fieldName, text] of productText) {
      const forbidden = [/\/api\//, /\bGATEWAY_[A-Z_]+\b/, /\bHTTP\b/i, /\bCookie\b/i, /\bJSON\b/, /\bAuthorization\b/i];
      for (const pattern of forbidden) {
        if (pattern.test(text)) {
          errors.push(`${feature.id}: ${fieldName} 不应包含接口路径、环境变量、状态码或内部字段（匹配 ${pattern}）`);
          break;
        }
      }
    }

    const route = routeFromEntry(feature.route);
    if (!route) {
      errors.push(`${feature.id}: 页面入口路径里找不到以 / 开头的路由`);
    } else if (!routes.has(route)) {
      errors.push(`${feature.id}: 页面入口路径 ${route} 不在 App.tsx 路由里`);
    }

    validateSpec(feature, routes, errors);
  }
  if (features.length === 0) errors.push("功能地图里没有任何 FM-XX 条目");
  return errors;
}

function parseAcList(values) {
  const list = [];
  for (const value of values) {
    for (const part of String(value).split(/[,\s]+/)) {
      const ac = part.trim().toUpperCase();
      if (ac) list.push(ac);
    }
  }
  return [...new Set(list)];
}

/**
 * 从测试方案文件里按 AC 编号取出引用的 FM 编号。
 * 返回 { map: Map<FM, AC[]>, errors: string[] }。
 */
export function resolvePlanAcs(markdown, acValues, features) {
  const acs = parseAcList(acValues);
  const errors = [];
  if (acs.length === 0) {
    errors.push("--plan 需要同时提供 --ac AC-1（可多个）");
    return { map: new Map(), errors };
  }
  const known = new Set(features.map((feature) => feature.id));
  const rows = markdown.split(/\r?\n/);
  const result = new Map();
  for (const ac of acs) {
    const row = rows.find((line) => {
      if (!line.trim().startsWith("|")) return false;
      const cells = line.split("|").map((cell) => cell.replace(/`/g, "").trim());
      // cells[0] 是表格最前面的空串
      return cells[1] === ac || cells[1] === `${ac}：` || cells[1]?.startsWith(ac + " ");
    });
    if (!row) {
      errors.push(`测试方案里找不到验收条件 ${ac} 的表格行（要求 AC 在首列）`);
      continue;
    }
    const fms = [...new Set(row.match(/FM-\d{2,}/g) ?? [])];
    if (fms.length === 0) {
      errors.push(`${ac} 的表格行没有引用功能地图编号（FM-XX）`);
      continue;
    }
    for (const fm of fms) {
      if (!known.has(fm)) {
        errors.push(`${ac} 引用了功能地图里不存在的编号 ${fm}`);
        continue;
      }
      const list = result.get(fm) ?? [];
      if (!list.includes(ac)) list.push(ac);
      result.set(fm, list);
    }
  }
  return { map: result, errors };
}

export function parseFeatureArg(values) {
  const ids = [];
  for (const value of values) {
    for (const part of String(value).split(/[,\s]+/)) {
      const id = part.trim().toUpperCase();
      if (id) ids.push(id);
    }
  }
  return [...new Set(ids)];
}

const SENSITIVE_ASSIGN_RE = /((?:password|passwd|pwd|token|secret|api[_-]?key|authorization|cookie|set-cookie|session[_-]?id|access[_-]?token|refresh[_-]?token)[A-Za-z0-9_-]*\s*[:=]\s*)([^\s,;"'}]+)/gi;

function isSensitiveKey(key) {
  const normalized = String(key).toLowerCase().replace(/[^a-z0-9]/g, "");
  return (
    normalized === "password" ||
    normalized === "passwd" ||
    normalized === "pwd" ||
    normalized === "secret" ||
    normalized === "token" ||
    normalized === "cookie" ||
    normalized === "setcookie" ||
    normalized === "authorization" ||
    normalized === "apikey" ||
    normalized === "credentialvalue" ||
    normalized === "sessionid" ||
    normalized.endsWith("password") ||
    normalized.endsWith("secret") ||
    normalized.endsWith("token") ||
    normalized.endsWith("cookie")
  );
}

/** 把文本里的口令、Cookie、令牌脱敏。secrets 是本次运行见过的敏感字面值。 */
export function sanitizeText(text, secrets = []) {
  let out = String(text ?? "");
  for (const secret of secrets) {
    if (!secret || String(secret).length < 4) continue;
    out = out.split(String(secret)).join("[已脱敏]");
  }
  out = out.replace(/Bearer\s+[A-Za-z0-9._~+/=-]+/gi, "Bearer [已脱敏]");
  out = out.replace(SENSITIVE_ASSIGN_RE, "$1[已脱敏]");
  out = out.replace(/([A-Za-z0-9_-]+)=(?!\[已脱敏\])[A-Za-z0-9%._~+/=-]{16,}/g, "$1=[已脱敏]");
  return out;
}

/** 递归脱敏 JSON 值中的敏感字段，并替换字符串里的敏感字面值。 */
export function sanitizeValue(value, secrets = []) {
  if (typeof value === "string") return sanitizeText(value, secrets);
  if (Array.isArray(value)) return value.map((item) => sanitizeValue(item, secrets));
  if (value && typeof value === "object") {
    const out = {};
    for (const [key, item] of Object.entries(value)) {
      if (isSensitiveKey(key)) {
        out[key] = "[已脱敏]";
      } else {
        out[key] = sanitizeValue(item, secrets);
      }
    }
    return out;
  }
  return value;
}

/** 期望 JSON 是实际 JSON 的子集（对象递归、数组按元素子集匹配）。 */
export function jsonSubsetMatch(actual, expected) {
  if (expected === undefined) return true;
  if (expected === null || typeof expected !== "object") return actual === expected;
  if (Array.isArray(expected)) {
    if (!Array.isArray(actual)) return false;
    return expected.every((item, index) => jsonSubsetMatch(actual[index], item));
  }
  if (!actual || typeof actual !== "object" || Array.isArray(actual)) return false;
  return Object.entries(expected).every(([key, item]) => jsonSubsetMatch(actual[key], item));
}

export function localIso(date = new Date()) {
  const pad = (n, width = 2) => String(Math.abs(n)).padStart(width, "0");
  const offsetMinutes = -date.getTimezoneOffset();
  const sign = offsetMinutes >= 0 ? "+" : "-";
  const abs = Math.abs(offsetMinutes);
  return (
    `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}` +
    `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}` +
    `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
  );
}

export function timezoneName() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "本地时区";
  } catch {
    return "本地时区";
  }
}

export function makeRunId(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-` +
    `${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}-${process.pid}`
  );
}

export function isLoopbackUrl(raw) {
  try {
    const url = new URL(raw);
    return ["127.0.0.1", "localhost", "::1", "[::1]"].includes(url.hostname);
  } catch {
    return false;
  }
}

export function normalizeBase(raw, fallback) {
  const value = (raw ?? "").trim() || fallback;
  return value.replace(/\/+$/, "");
}

export function environmentSummary(env = {}) {
  const parts = [];
  if (env.adminBase) parts.push(`管理面 ${env.adminBase}`);
  if (env.webBase && env.webBase !== env.adminBase) parts.push(`页面 ${env.webBase}`);
  if (env.gatewayBase) parts.push(`网关 ${env.gatewayBase}`);
  return parts.join("；") || "—";
}

/** 生成可直接粘贴的功能验收表格行（含时间、环境、构建提交、执行者、期望与实际摘要）。 */
export function buildTableRow(record) {
  const ac = record.ac && record.ac.length > 0 ? record.ac.join(", ") : "—";
  const verdict = record.verdict === "通过" && record.manualPending ? "通过（仅自动部分）" : record.verdict;
  const evidence = record.evidence?.dir ? record.evidence.dir : "—";
  const failed = record.failedStep ? `步骤 ${record.failedStep.step}：${record.failedStep.description}` : "—";
  const expected = (record.expected || []).join(" ");
  const actual = record.actual || (record.verdict === "跳过" ? "未执行" : "");
  const executor = record.executor?.name || "—";
  const cell = (value) => String(value ?? "").replace(/\|/g, "\\|").replace(/\n/g, " ");
  return `| ${cell(record.fm)} | ${cell(record.name)} | ${cell(ac)} | ${cell(record.runAt)} | ${cell(environmentSummary(record.environment))} | ${cell(record.buildCommit || "未知")} | ${cell(executor)} | ${cell(expected)} | ${cell(actual)} | ${cell(verdict)} | ${cell(record.automation)} | ${cell(record.manualPending ? "有，见功能地图" : "无")} | ${cell(evidence)} | ${cell(failed)} |`;
}

/** 生成 summary.md。 */
export function renderSummaryMarkdown(manifest) {
  const lines = [];
  lines.push(`# verify-app 运行摘要 ${manifest.runId}`);
  lines.push("");
  lines.push(`- 运行时间：${manifest.startedAt}（${manifest.timezone}）`);
  lines.push(`- 环境地址：管理面 ${manifest.environment.adminBase}；网关 ${manifest.environment.gatewayBase ?? "未指定"}；页面 ${manifest.environment.webBase}`);
  if (manifest.environment.warning) lines.push(`- 环境提示：${manifest.environment.warning}`);
  lines.push(`- 被测构建提交：${manifest.buildCommit || "未知"}`);
  lines.push(`- 执行者/方式：${manifest.operator} / verify-app（Playwright + 管理面接口）`);
  lines.push(`- 证据目录：${manifest.evidenceDir}`);
  lines.push(`- 结论：通过 ${manifest.summary.passed}，失败 ${manifest.summary.failed}，跳过 ${manifest.summary.skipped}，退出码 ${manifest.summary.exitCode}`);
  lines.push("");
  if (manifest.error) {
    lines.push("## 运行级错误");
    lines.push("");
    lines.push(manifest.error);
    lines.push("");
  }
  if (manifest.health) {
    lines.push("## 健康探活");
    lines.push("");
    lines.push(`- 管理面 /api/health：${manifest.health.admin.ok ? "通过" : "失败"}（HTTP ${manifest.health.admin.status ?? "无响应"}）${manifest.health.admin.detail ? "：" + manifest.health.admin.detail : ""}`);
    if (manifest.health.gateway.checked) {
      lines.push(`- 网关 /healthz：${manifest.health.gateway.ok ? "通过" : "失败"}（HTTP ${manifest.health.gateway.status ?? "无响应"}）${manifest.health.gateway.detail ? "：" + manifest.health.gateway.detail : ""}`);
    } else {
      lines.push("- 网关 /healthz：未检查（未设置 AGW_GATEWAY_BASE 且本次检查未要求）");
    }
    lines.push("");
  }
  lines.push("## 摘要表");
  lines.push("");
  lines.push("| FM | 功能名称 | 关联 AC | 运行时间 | 环境地址 | 被测构建提交 | 执行者/操作者 | 期望摘要 | 实际摘要 | 判定 | 自动化程度 | 手工步骤 | 证据目录 | 失败步骤 |");
  lines.push("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |");
  for (const record of manifest.features) lines.push(buildTableRow(record));
  lines.push("");
  lines.push("## 可直接粘贴的表格行");
  lines.push("");
  lines.push("```markdown");
  for (const record of manifest.features) lines.push(buildTableRow(record));
  lines.push("```");
  lines.push("");
  for (const record of manifest.features) {
    lines.push(`## ${record.fm} ${record.name}`);
    lines.push("");
    lines.push(`- 关联 AC：${record.ac.length ? record.ac.join(", ") : "—"}`);
    lines.push(`- 判定：${record.verdict}${record.skipReason ? `（跳过原因：${record.skipReason}）` : ""}`);
    lines.push(`- 自动化程度：${record.automation}${record.manualPending ? "（含人工/写操作步骤，未自动执行）" : ""}`);
    lines.push(`- 执行者/操作者：${record.executor.name}；执行方式：${record.executor.mode}`);
    lines.push(`- 运行时间：${record.runAt}（${record.timezone}）`);
    lines.push(`- 环境地址：管理面 ${record.environment.adminBase}；网关 ${record.environment.gatewayBase ?? "未指定"}；页面 ${record.environment.webBase}`);
    lines.push(`- 被测构建提交：${record.buildCommit || "未知"}`);
    lines.push(`- 前置条件：${record.preconditions}`);
    lines.push(`- 读写与数据影响/清理恢复：${record.dataImpact}`);
    lines.push(`- 期望结果：${record.expected.map((item, index) => `${index + 1}. ${item}`).join(" ")}`);
    lines.push(`- 实际结果：${record.actual || "未执行"}`);
    lines.push(`- 证据文件：${record.evidence.files.length ? record.evidence.files.join("、") : "无"}`);
    if (record.failedStep) {
      lines.push(`- 失败步骤：步骤 ${record.failedStep.step} ${record.failedStep.description}；证据：${record.failedStep.evidence}`);
    }
    if (record.documentedSteps && record.documentedSteps.length > 0) {
      lines.push("");
      lines.push("功能地图操作步骤：");
      record.documentedSteps.forEach((step, index) => lines.push(`${index + 1}. ${step}`));
      if (record.manualPending) lines.push("（含人工/写操作步骤，verify-app 默认只读，未自动执行）");
    }
    if (record.autoChecks && record.autoChecks.length > 0) {
      lines.push("");
      lines.push("| 自动检查（接口/会话） | 期望 | 实际 | 结论 | 证据 |");
      lines.push("| --- | --- | --- | --- | --- |");
      const esc = (value) => String(value ?? "").replace(/\|/g, "\\|").replace(/\n/g, " ");
      for (const check of record.autoChecks) {
        lines.push(`| ${esc(check.name)} | ${esc(check.expected)} | ${esc(check.actual)} | ${esc(check.verdict)} | ${esc((check.evidence ?? []).join("、") || "—")} |`);
      }
    }
    if (record.steps.length > 0) {
      lines.push("");
      lines.push("| 步骤 | 操作/检查 | 期望 | 实际 | 结论 | 证据 |");
      lines.push("| --- | --- | --- | --- | --- | --- |");
      for (const step of record.steps) {
        const esc = (v) => String(v ?? "").replace(/\|/g, "\\|").replace(/\n/g, " ");
        lines.push(`| ${step.step} | ${esc(step.description)} | ${esc(step.expected)} | ${esc(step.actual)} | ${esc(step.verdict)} | ${esc((step.evidence ?? []).join("、") || "—")} |`);
      }
    }
    lines.push("");
  }
  return lines.join("\n") + "\n";
}

export function relativePath(from, to) {
  return path.relative(from, to).split(path.sep).join("/");
}
