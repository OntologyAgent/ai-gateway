import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { gatewayProxyError } from "../../src/lib/gatewayErrors.ts";

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const systemSource = readFileSync(join(sourceRoot, "pages/System.tsx"), "utf8");
const changesSource = readFileSync(join(sourceRoot, "lib/changes.ts"), "utf8");
const gatewaySource = readFileSync(join(sourceRoot, "lib/gateway.ts"), "utf8");

function sectionAfterHeading(source, heading, endMarker = "</section>") {
  const headingAt = source.indexOf(`>${heading}</h2>`);
  assert.ok(headingAt >= 0, `找不到标题「${heading}」`);
  const start = source.lastIndexOf("<section", headingAt);
  const end = source.indexOf(endMarker, headingAt);
  assert.ok(start >= 0 && end > start, `找不到标题「${heading}」所在的卡片`);
  return source.slice(start, end + endMarker.length);
}

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到片段起点：${startMarker}`);
  const end = source.indexOf(endMarker, start);
  assert.ok(end > start, `找不到片段终点：${endMarker}`);
  return source.slice(start, end);
}

test("系统信息页管理面卡与数据库备份卡只读展示字段且不渲染敏感值", () => {
  const adminCard = sectionAfterHeading(systemSource, "管理面");
  for (const label of [
    "网关地址",
    "网关管理令牌",
    "管理库",
    "写入二进制",
    "登记库",
    "密钥库",
    "用量库",
    "会话有效期",
    "变更计划有效期",
    "Cookie Secure",
  ]) {
    assert.match(adminCard, new RegExp(`label="${label}"`), `管理面卡缺少字段：${label}`);
  }
  assert.match(
    adminCard,
    /config\.gateway_admin_token_configured \? "已配置" : "未配置"/,
    "网关管理令牌只能显示已配置/未配置",
  );
  assert.match(
    adminCard,
    /config\.admin_db\.configured \? config\.admin_db\.path \?\? "已配置" : "未配置（账号登录不可用）"/,
    "管理库未配置时必须显示账号登录不可用提示",
  );
  assert.match(
    adminCard,
    /`空闲 \$\{Math\.round\(config\.session_idle_ttl_seconds \/ 60\)\} 分钟 \/ 最长 \$\{Math\.round\(config\.session_max_ttl_seconds \/ 60\)\} 分钟，单账号最多 \$\{config\.max_sessions_per_account\} 个会话`/,
    "会话有效期必须展示空闲、最长时长与每账号最多会话数",
  );
  assert.match(adminCard, /Math\.round\(config\.plan_ttl_seconds \/ 60\) \+ " 分钟"/);
  assert.match(adminCard, /config\.cookie_secure \? "开" : "关（内网 http）"/);
  assert.doesNotMatch(adminCard, /<(?:input|textarea|select)\b/i, "管理面卡必须是只读展示");
  assert.doesNotMatch(adminCard, /contentEditable|onChange=/, "管理面卡不能有可编辑控件");

  const backupCard = sectionAfterHeading(systemSource, "数据库备份");
  assert.match(backupCard, /<Row\s+key=\{dir\.path\}\s+label="备份目录"\s+value=\{dir\.path\}/, "数据库备份卡必须只读展示备份目录");
  assert.doesNotMatch(backupCard, /<(?:input|textarea|select)\b/i, "数据库备份目录不能可编辑");
  assert.doesNotMatch(backupCard, /contentEditable|onChange=/, "数据库备份目录不能有编辑回调");

  assert.match(changesSource, /gateway_admin_token_configured: boolean;/);
  assert.doesNotMatch(changesSource, /gateway_admin_token\s*:/, "管理面配置接口不返回令牌本身");
});

test("运行配置项卡片只显示名称、说明、必需标记与已配置/未配置，不渲染配置值", () => {
  const envRow = between(systemSource, "function EnvRow(", "function EnvCard(");
  assert.match(envRow, /\{item\.name\}/, "每行必须显示名称");
  assert.match(envRow, /\{item\.description\}/, "每行必须显示说明");
  assert.match(envRow, /必需/, "必需项必须带必需标记");
  assert.match(envRow, /\{item\.configured \? "已配置" : "未配置"\}/, "只显示二态状态");
  assert.doesNotMatch(envRow, /item\.(?:value|raw_value|secret_value)\b/, "不能读取配置值字段");
  assert.doesNotMatch(envRow, /\bvalue=/, "不能把配置值放进展示");

  const envCard = between(systemSource, "function EnvCard(", "const TZ_PRESETS");
  assert.match(
    envCard,
    /state\.info\.items\.map\(\(item\) => \(\s*<EnvRow key=\{item\.name\} item=\{item\} \/>\s*\)\)/,
    "页面必须逐项列出接口返回的全部运行配置项",
  );
  assert.match(envCard, /网关读取的环境变量。只显示是否已配置，永不显示值。/);
  assert.match(envCard, /ref\.configured \? "已配置" : "未配置"/, "登记引用的凭证变量同样只显示二态状态");
  assert.doesNotMatch(envCard, /ref\.(?:value|secret)\b/, "凭证变量不能显示值");
  assert.match(envCard, /<Row label="状态" value=\{state\.detail\} warn \/>/, "读取失败时显示类别提示");

  const envItemType = between(gatewaySource, "export type EnvItem = {", "};");
  for (const field of ["name", "description", "required", "secret", "configured"]) {
    assert.match(envItemType, new RegExp(`^\\s*${field}:`, "m"), `EnvItem 缺少字段：${field}`);
  }
  assert.doesNotMatch(envItemType, /^\s*(?:value|raw_value|secret_value)\??:/m, "EnvItem 类型不能有放值的字段");
  assert.match(gatewaySource, /fetch\("\/api\/gateway\/config"|call\("\/api\/gateway\/config"\)/, "配置项来自网关配置接口");
});

test("系统信息页副标题说明与同页实际展示一致且不再出现旧说法", () => {
  assert.ok(
    systemSource.includes(
      "网关令牌与环境配置项只显示「已配置/未配置」，不会显示具体值；管理面卡片展示网关地址与各库文件路径。",
    ),
    "副标题必须说明令牌与配置项只显示二态，管理面卡片展示网关地址与库文件路径",
  );
  assert.doesNotMatch(systemSource, /任何值都不显示/, "不能再出现与页面展示矛盾的旧说法");
  const envCard = between(systemSource, "function EnvCard(", "const TZ_PRESETS");
  assert.ok(envCard.includes("网关读取的环境变量。只显示是否已配置，永不显示值。"));
  const adminCard = sectionAfterHeading(systemSource, "管理面");
  assert.match(adminCard, /label="网关地址"/);
  for (const label of ["管理库", "登记库", "密钥库", "用量库"]) {
    assert.match(adminCard, new RegExp(`label="${label}"`), `副标题提到的库路径字段缺失：${label}`);
  }
});

test("网关配置读取失败按类别给出提示且不透出上游响应、令牌或配置值", () => {
  const secret = "secret-SENTINEL-3d81";
  assert.deepEqual(gatewayProxyError(502, { error: "gateway_unreachable", detail: "ConnectError", token: secret }), {
    kind: "unreachable",
    detail: "网关不可达（ConnectError）",
  });
  assert.deepEqual(gatewayProxyError(502, { error: "gateway_invalid_json", status: 502, secret }), {
    kind: "unreachable",
    detail: "网关返回格式不对（HTTP 502）",
  });
  assert.deepEqual(
    gatewayProxyError(503, { error: "gateway_auth_failed", detail: `invalid admin token ${secret}` }),
    { kind: "gateway_auth_failed", detail: "网关管理令牌错误：网关拒绝了管理面配置的令牌" },
  );
  assert.deepEqual(gatewayProxyError(404, { error: "admin_surface_disabled", secret }), {
    kind: "disabled",
    detail: "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置）",
  });
  assert.deepEqual(gatewayProxyError(401, { error: "unauthenticated", secret }), {
    kind: "unauthorized",
    detail: "会话已失效，请重新登录",
  });
  const messages = [
    gatewayProxyError(502, { detail: "ConnectError", secret }),
    gatewayProxyError(502, { error: "gateway_invalid_json", status: 502, secret }),
    gatewayProxyError(503, { error: "gateway_auth_failed", detail: `invalid admin token ${secret}` }),
  ];
  for (const message of messages) {
    assert.ok(message && !message.detail.includes(secret), `错误提示泄露了敏感值：${message.detail}`);
    assert.ok(message && !message.detail.includes("Traceback"));
  }
  const managementCard = sectionAfterHeading(systemSource, "管理面");
  assert.match(managementCard, /读取失败：\{error\}/, "管理面配置读取失败时页面给出读取失败提示");
  const envCard = between(systemSource, "function EnvCard(", "const TZ_PRESETS");
  assert.match(envCard, /<Row label="状态" value=\{state\.detail\} warn \/>/, "运行配置项读取失败时显示类别提示");
});
