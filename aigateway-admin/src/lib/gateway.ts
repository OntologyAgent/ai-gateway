/** 管理面 API（server/main.py）转发的网关管理接口。浏览器不持有网关令牌。 */
import { confirmHeaders } from "@/lib/confirm";
import { gatewayProxyError, gatewayReloadErrorText, type GatewayProxyError } from "./gatewayErrors.ts";

export type Snapshot = {
  registry_loaded: boolean;
  endpoint_count: number;
  content_hash: string | null;
  loaded_at: string | null;
  db_sampled_at: string | null;
  db_endpoint_count: number | null;
  db_content_hash: string | null;
  in_sync: boolean;
  /** #186：本次库侧与原快照不一致的配置类别，按固定顺序；已同步或探测失败为空数组，旧网关没有这个键。 */
  changed_categories?: string[];
  db_error: string | null;
  /** 库探测失败的中文原因（新版网关给）；旧网关没有这个键，回退 db_error。探测成功为 null。 */
  db_error_text?: string | null;
  /** M2.1：启动时被跳过的接入点（缺密钥、缺总钥匙、解不开密文），每条是一句人话，
   *  形如「接入点 xxx 的凭证环境变量 KEY 没设或为空：已跳过」。旧网关没有这个键。 */
  diagnostics?: string[];
};

export type GatewayState =
  | { kind: "ok"; snapshot: Snapshot }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

const BASE = import.meta.env.VITE_ADMIN_API_BASE ?? "";

function notifyUnauthorized(error: GatewayProxyError | null): void {
  if (error?.kind === "unauthorized") window.dispatchEvent(new Event("agw:unauthorized"));
}

async function call(path: string, init?: RequestInit): Promise<Response> {
  return fetch(`${BASE}${path}`, {
    ...init,
    headers: { Accept: "application/json", ...(init?.headers ?? {}) },
  });
}

export async function fetchSnapshot(): Promise<GatewayState> {
  let res: Response;
  try {
    res = await call("/api/gateway/status");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(res.status, body, "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 或登记库未配置）");
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", snapshot: body as Snapshot };
}

/** M0.1：版本、构建提交号、启动时刻、运行时长。不依赖登记库，单上游模式也能答。 */
export type GatewayVersion = {
  version: string;
  build_commit: string;
  started_at: string | null;
  uptime_seconds: number | null;
};

export type GatewayVersionState =
  | { kind: "ok"; info: GatewayVersion }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

export async function fetchGatewayVersion(): Promise<GatewayVersionState> {
  let res: Response;
  try {
    res = await call("/api/gateway/version");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(res.status, body);
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", info: body as GatewayVersion };
}

/** M0.4：一个库的结构报告。兼容与否只看本版本要读写的表和列在不在；版本号与指纹仅作信息。 */
export type StoreSchema = {
  configured: boolean;
  error?: string;
  compatible: boolean | null;
  user_version: number | null;
  fingerprint?: string;
  required: { name: string; columns: string[] }[];
  tables: { name: string; columns: string[] }[];
  missing: string[];
  /** schema_migrations 里 version 最大的一行；老库或没有迁移记录时为 null。 */
  migration_version?: number | null;
  last_migration_at: string | null;
  /** 网关启动时看到的可选列（只有密钥库那一份有）。键是列名，值是在不在。 */
  gateway_sees?: Record<string, boolean>;
};

export type GatewaySchema = { registry: StoreSchema; keys: StoreSchema; write_allowed: boolean };

export type GatewaySchemaState =
  | { kind: "ok"; info: GatewaySchema }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

export async function fetchGatewaySchema(): Promise<GatewaySchemaState> {
  let res: Response;
  try {
    res = await call("/api/gateway/schema");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(res.status, body);
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", info: body as GatewaySchema };
}

/** M0.5：一个运行配置项。网关只报「是否已配置」——条目恰好这五个字段，没有任何放值的字段。 */
export type EnvItem = {
  name: string;
  description: string;
  required: boolean;
  secret: boolean;
  configured: boolean;
};

export type GatewayConfig = {
  items: EnvItem[];
  /** 登记里各接入点引用的凭证变量名，同样只报是否已配置。 */
  credential_refs: { name: string; configured: boolean }[];
};

export type GatewayConfigState =
  | { kind: "ok"; info: GatewayConfig }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

export async function fetchGatewayConfig(): Promise<GatewayConfigState> {
  let res: Response;
  try {
    res = await call("/api/gateway/config");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(res.status, body);
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", info: body as GatewayConfig };
}

/** M3.1：网关已加载的选路表。每组里的顺序就是选路器逐个尝试的顺序。 */
export type RouteEntry = {
  id: string;
  priority: number;
  native_format: string;
  upstream_model: string;
  provider: string;
};

export type RouteGroup = { model: string; endpoints: RouteEntry[] };

export type GatewayRoutes = {
  registry_loaded: boolean;
  loaded_at: string | null;
  content_hash: string | null;
  groups: RouteGroup[];
};

export type GatewayRoutesState =
  | { kind: "ok"; info: GatewayRoutes }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

export async function fetchGatewayRoutes(): Promise<GatewayRoutesState> {
  let res: Response;
  try {
    res = await call("/api/gateway/routes");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(res.status, body);
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", info: body as GatewayRoutes };
}

/** M1.4 / 7.4：熔断器只读快照。时间是 RFC 3339 UTC；进程内状态，网关重启清零。 */
export type CircuitConfig = {
  failure_threshold: number;
  open_cooldown_ms: number;
  half_open_successes: number;
  half_open_permits: number;
};

export type CircuitInfo = {
  /** 熔断器键：登记路径是接入点编号；单上游兜底是 ::single-upstream::。 */
  key: string;
  state: "closed" | "open" | "half_open" | string;
  consecutive_failures: number;
  consecutive_successes: number;
  half_open_in_flight: number;
  opened_at: string | null;
  open_until: string | null;
  cooldown_remaining_ms: number | null;
  last_failure_at: string | null;
  /** 这个键是否在当前已加载的选路表里（重载后残留的旧键为 false）。 */
  loaded: boolean;
  provider: string | null;
  model_name: string | null;
  upstream_model: string | null;
  native_format: string | null;
};

export type GatewayCircuits = {
  sampled_at: string;
  config: CircuitConfig;
  circuits: CircuitInfo[];
  /** #352：MCP 桥接按来源的熔断快照与配置（只读）。 */
  mcp_circuits?: CircuitInfo[];
  mcp_config?: CircuitConfig;
  bridge_mcp_config?: CircuitConfig;
};

export type GatewayCircuitsState =
  | { kind: "ok"; info: GatewayCircuits }
  | { kind: "unreachable" | "disabled" | "unauthorized" | "gateway_auth_failed"; detail: string };

export async function fetchGatewayCircuits(): Promise<GatewayCircuitsState> {
  let res: Response;
  try {
    res = await call("/api/gateway/circuits");
  } catch (e) {
    return { kind: "unreachable", detail: e instanceof Error ? e.message : "network" };
  }
  const body = await res.json().catch(() => ({}));
  const error = gatewayProxyError(
    res.status,
    body,
    "网关管理接口未开启（GATEWAY_ADMIN_TOKEN 未配置，或网关版本还不支持 /admin/circuits）",
  );
  if (error) {
    notifyUnauthorized(error);
    return error;
  }
  return { kind: "ok", info: body as GatewayCircuits };
}

/** 重载成功只返回 { reloaded, endpoint_count, group_count, ... }，不含 in_sync——成功后必须重新拉快照。 */
/** 对话页重载确认框用：多带回加载后的接入点与模型组数量，便于展示结果。 */
export type ReloadDetailedResult =
  | { ok: true; endpointCount?: number; groupCount?: number }
  | { ok: false; detail: string };

export async function reloadRegistryDetailed(options: { confirmToken?: string } = {}): Promise<ReloadDetailedResult> {
  let res: Response;
  try {
    res = await call("/api/gateway/reload", {
      method: "POST",
      headers: confirmHeaders(options.confirmToken),
    });
  } catch (e) {
    return { ok: false, detail: "管理面不可达：" + (e instanceof Error ? e.message : "network") };
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  const error = gatewayProxyError(res.status, body);
  if (error?.kind === "unauthorized") {
    notifyUnauthorized(error);
    return { ok: false, detail: "会话已失效" };
  }
  if (!res.ok) {
    const reason = gatewayReloadErrorText(res.status, body);
    const kept = typeof body.kept_endpoint_count === "number" ? "，仍在使用 " + body.kept_endpoint_count + " 个接入点的旧快照" : "";
    return { ok: false, detail: reason + kept };
  }
  return {
    ok: true,
    endpointCount: typeof body.endpoint_count === "number" ? body.endpoint_count : undefined,
    groupCount: typeof body.group_count === "number" ? body.group_count : undefined,
  };
}

/** #190：被跳过接入点的内部字段（网关 JSON 为 snake_case，这里统一 camelCase）。 */
export type SkippedEndpoint = { endpointId: string; reason: string; reasonText: string };

function parseSkippedEndpoints(value: unknown): SkippedEndpoint[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value.flatMap((item) => {
    if (typeof item !== "object" || item === null) return [];
    const row = item as Record<string, unknown>;
    if (typeof row.endpoint_id !== "string" || row.endpoint_id === "") return [];
    if (typeof row.reason_text !== "string" || row.reason_text === "") return [];
    return [
      {
        endpointId: row.endpoint_id,
        reason: typeof row.reason === "string" ? row.reason : "",
        reasonText: row.reason_text,
      },
    ];
  });
}

export type ReloadRegistryResult =
  | {
      ok: true;
      loadedAt: string | null;
      endpointsCleared: boolean;
      loadedEndpointCount?: number;
      skippedEndpoints?: SkippedEndpoint[];
    }
  | { ok: false; detail: string; errorBody?: Record<string, unknown> };

/** #188：确认清空启用接入点时带 `confirm_empty_endpoints: true`；其余情况不带请求体。 */
export async function reloadRegistry(
  options: { confirmEmptyEndpoints?: boolean; confirmToken?: string } = {},
): Promise<ReloadRegistryResult> {
  let res: Response;
  try {
    const init: RequestInit = { method: "POST" };
    const headers: Record<string, string> = { ...confirmHeaders(options.confirmToken) };
    if (options.confirmEmptyEndpoints) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify({ confirm_empty_endpoints: true });
    }
    if (Object.keys(headers).length > 0) init.headers = headers;
    res = await call("/api/gateway/reload", init);
  } catch (e) {
    return { ok: false, detail: e instanceof Error ? e.message : "network" };
  }
  const body = (await res.json().catch(() => ({}))) as Record<string, unknown>;
  const error = gatewayProxyError(res.status, body);
  if (error?.kind === "unauthorized") {
    notifyUnauthorized(error);
    return { ok: false, detail: "会话已失效" };
  }
  if (!res.ok) {
    return { ok: false, detail: gatewayReloadErrorText(res.status, body), errorBody: body };
  }
  return {
    ok: true,
    loadedAt: typeof body.loaded_at === "string" ? body.loaded_at : null,
    endpointsCleared: body.endpoints_cleared === true,
    ...(typeof body.loaded_endpoint_count === "number"
      ? { loadedEndpointCount: body.loaded_endpoint_count }
      : {}),
    ...(typeof body.skipped_endpoints !== "undefined"
      ? { skippedEndpoints: parseSkippedEndpoints(body.skipped_endpoints) }
      : {}),
  };
}
