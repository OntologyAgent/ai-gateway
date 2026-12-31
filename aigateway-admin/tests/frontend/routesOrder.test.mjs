import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

import { gatewayProxyError } from "../../src/lib/gatewayErrors.ts";

const sourceRoot = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "src");
const read = (relativePath) => readFileSync(join(sourceRoot, relativePath), "utf8");

/**
 * #75 查看模型组实际选路顺序（页面线）：
 * - RouteOrder 只读网关已加载快照（useGatewayRoutes），显示序号与接入点编号；
 * - 待重载时仍展示旧快照并警示；未加载/全停用模型组不给可路由顺序；
 * - 表格行的优先级数字取登记库值（现状口径），RouteOrder 不显示优先级；
 * - 网关不可达/管理接口未开启时明确提示，不伪造顺序；
 * - 恢复靠轮询刷新与重载后刷新选路表；
 * - 不调用 #79 选路预演接口（/api/routes/preview）。
 */
function routeOrderSource() {
  const page = read("pages/Upstreams.tsx");
  const start = page.indexOf("function RouteOrder");
  assert.ok(start >= 0, "Upstreams.tsx 应定义 RouteOrder");
  const end = page.indexOf("type ProbeState", start);
  assert.ok(end > start);
  return { page, routeOrder: page.slice(start, end) };
}

test("AC-1 模型与路由页接线：RouteOrder 按已加载快照显示顺序、待重载警示与未加载/全停用提示", () => {
  const { page, routeOrder } = routeOrderSource();

  // 数据源：网关已加载选路表 + 快照同步状态
  assert.match(routeOrder, /const routes = useGatewayRoutes\(\)/);
  assert.match(routeOrder, /const \{ state \} = useGatewayStatus\(\)/);
  assert.match(routeOrder, /state\?\.kind === "ok" \? state\.snapshot : null/);
  assert.match(routeOrder, /snapshot\.registry_loaded && !snapshot\.in_sync/);
  // 首次加载前不编造顺序
  assert.match(routeOrder, /if \(!routes\) return null/);

  // 不可达 / 管理接口未开启：明确说确认不了，不伪造顺序
  assert.match(routeOrder, /routes\.kind !== "ok"/);
  assert.match(routeOrder, /routes\.kind === "unreachable" \? "不可达" : "管理接口未开启"/);
  assert.match(routeOrder, /实际的尝试顺序暂时确认不了/);

  // 按客户端模型找已加载分组；找不到就是未加载（全停用模型组同样落到这里，不显示为可路由）
  assert.match(routeOrder, /routes\.info\.groups\.find\(\(item\) => item\.model === model\)/);
  assert.match(routeOrder, /if \(!group\)/);
  assert.match(routeOrder, /网关还没加载这个模型/);
  assert.ok(
    routeOrder.indexOf("if (!group)") < routeOrder.indexOf('data-slot="route-chip"'),
    "未加载/全停用分支在渲染接入点顺序之前返回，不会给出可路由顺序",
  );
  assert.equal(
    (routeOrder.match(/data-slot="route-chip"/g) ?? []).length,
    1,
    "顺序标签只渲染已加载分组里的接入点编号",
  );
  assert.match(routeOrder, /<span className="text-faint">\{index \+ 1\}<\/span> \{entry\.id\}/);
  // 待重载警示：以旧快照为准，不冒充库内改动
  assert.match(routeOrder, /（库已改、网关未重载：以上才是网关现在会用的顺序）/);

  // 现状口径：RouteOrder 标签只显示序号与接入点编号，不显示优先级（表里的优先级取库值）
  assert.doesNotMatch(routeOrder, /entry\.priority/, "RouteOrder 不展示已加载优先级，表行优先级取库值（现状口径）");
  assert.match(page, /\{ep\.priority\}/, "表格行优先级仍显示登记库值 ep.priority");
  assert.match(page, /b\.priority - a\.priority \|\| a\.id\.localeCompare\(b\.id\)/, "表行按登记库优先级排序（待重载时可能与已加载顺序不同）");
  assert.match(page, /<RouteOrder model=\{model\} \/>/, "每个模型组表头渲染一次 RouteOrder");
});

test("AC-1/AC-2 与 #79 选路预演区分：模型与路由页和已加载选路表不调用 /api/routes/preview", () => {
  const { page, routeOrder } = routeOrderSource();
  for (const source of [page, routeOrder, read("lib/gateway-routes.ts"), read("lib/gateway.ts")]) {
    assert.doesNotMatch(source, /\/api\/routes\/preview|route-preview|routePreview/, "已加载顺序查询不是 #79 选路预演");
  }
  // #79 预演走独立入口，仍在 v12.ts 单独调用
  assert.match(read("lib/v12.ts"), /request\("\/api\/routes\/preview"/);
  // 选路表接口契约来自已加载快照：字段里是 provider（名称），工具侧 provider_id 现状为空
  const gateway = read("lib/gateway.ts");
  assert.match(gateway, /export type RouteEntry = \{[\s\S]*?provider: string;[\s\S]*?\};/);
  assert.doesNotMatch(gateway, /export type RouteEntry = \{[\s\S]*?provider_id:[\s\S]*?\};/);
});

test("AC-1/AC-3 恢复接线：轮询刷新、重载刷新选路表，错误状态映射不伪装正常", () => {
  const routesStore = read("lib/gateway-routes.ts");
  assert.match(routesStore, /fetchGatewayRoutes/);
  assert.match(routesStore, /window\.setInterval\(\(\) => void refreshGatewayRoutes\(\), 15000\)/, "每 15 秒轮询，网关恢复后能自动刷新");
  assert.match(routesStore, /window\.clearInterval\(timer\)/, "最后一个订阅取消后停止轮询");
  assert.match(routesStore, /export async function refreshGatewayRoutes/);
  assert.match(routesStore, /export function subscribeGatewayRoutes/);

  const gatewayStore = read("lib/gateway-store.ts");
  const reloadFn = gatewayStore.slice(
    gatewayStore.indexOf("export async function reloadGatewayState"),
    gatewayStore.indexOf("function ensurePolling"),
  );
  assert.match(reloadFn, /await refreshGateway\(\)/);
  assert.match(reloadFn, /await refreshGatewayRoutes\(\)/, "重载成功后一起刷新已加载选路表");
  assert.match(reloadFn, /return result/);

  const gateway = read("lib/gateway.ts");
  const fetchRoutes = gateway.slice(
    gateway.indexOf("export async function fetchGatewayRoutes"),
    gateway.indexOf("/** M1.4"),
  );
  assert.match(fetchRoutes, /call\("\/api\/gateway\/routes"\)/);
  assert.match(fetchRoutes, /gatewayProxyError\(res\.status, body\)/);
  assert.match(fetchRoutes, /\{ kind: "unreachable", detail:/);

  // RouteOrder 依赖的 routes.kind 映射：不可达、管理接口未开启、会话失效、令牌错误各归各位
  assert.deepEqual(gatewayProxyError(502, { error: "gateway_unreachable", detail: "ConnectError" }), {
    kind: "unreachable",
    detail: "网关不可达（ConnectError）",
  });
  assert.equal(gatewayProxyError(404, { error: "admin_surface_disabled" }).kind, "disabled");
  assert.equal(gatewayProxyError(503, { error: "admin_token_not_configured" }).kind, "disabled");
  assert.equal(gatewayProxyError(503, { error: "gateway_auth_failed" }).kind, "gateway_auth_failed");
  assert.equal(gatewayProxyError(401, {}).kind, "unauthorized");
});
