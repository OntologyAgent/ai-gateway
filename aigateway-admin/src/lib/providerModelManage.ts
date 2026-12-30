/**
 * 已有接入方模型管理与线路移除的纯逻辑（#353）：
 * 按模型分组线路、生成与解析候选模型、计算勾选增减的变更操作与预览文案、分段提交与待重载提示。
 * 只复用现有 endpoint.upsert / endpoint.disable；「删除」数据上就是停用，不生成物理删除。
 */
import type { Endpoint } from "./endpoints.ts";
import { pendingReason } from "./pendingNotice.ts";
import { buildEndpointLines } from "./providerModelOps.ts";
import type { Preset, ProviderModel } from "./presets.ts";

/** 单份变更最多 50 条操作，与网关变更校验上限一致。 */
const MAX_OPS_PER_CHANGE = 50;

export type ManageGroupLine = {
  endpointId: string;
  nativeFormat: string;
  enabled: boolean;
};

export type ManageGroup = {
  modelName: string;
  /** 是否至少有一条启用线路；全部停用即未勾选。 */
  checked: boolean;
  lines: ManageGroupLine[];
};

export type ManageCandidateLine = {
  endpointId: string;
  nativeFormat: string;
  baseUrl: string;
  conflict: boolean;
  conflictReason: string | null;
};

export type ManageCandidate = {
  id: string;
  name: string;
  client: string;
  upstream: string;
  selectable: boolean;
  conflictReason: string | null;
  lines: ManageCandidateLine[];
};

export type ManageView = {
  groups: ManageGroup[];
  candidates: ManageCandidate[];
};

export type ManageDiffEntry = { modelName: string; endpointId: string };

export type ManageDiff = {
  ops: Record<string, unknown>[];
  added: ManageDiffEntry[];
  restored: ManageDiffEntry[];
  disabled: ManageDiffEntry[];
};

/** 按 model_name 分组该接入方的全部线路（含停用），勾选状态=是否至少有一条启用线路。 */
export function groupProviderModels(endpoints: Endpoint[]): ManageGroup[] {
  const order: string[] = [];
  const linesByModel = new Map<string, ManageGroupLine[]>();
  for (const endpoint of endpoints) {
    let lines = linesByModel.get(endpoint.model_name);
    if (!lines) {
      lines = [];
      linesByModel.set(endpoint.model_name, lines);
      order.push(endpoint.model_name);
    }
    lines.push({
      endpointId: endpoint.id,
      nativeFormat: endpoint.native_format,
      enabled: endpoint.enabled,
    });
  }
  return order.map((modelName) => {
    const lines = linesByModel.get(modelName) ?? [];
    return { modelName, checked: lines.some((line) => line.enabled), lines };
  });
}

function buildCandidates(input: {
  providerId: string;
  preset?: Preset | null;
  endpoints: Endpoint[];
  remoteModels?: ProviderModel[] | null;
}): ManageCandidate[] {
  const { providerId, preset, endpoints, remoteModels } = input;
  if (!preset) return [];
  const local = endpoints.filter((endpoint) => endpoint.provider_id === providerId);
  const localNames = new Set<string>();
  for (const endpoint of local) {
    localNames.add(endpoint.model_name);
    localNames.add(endpoint.upstream_model);
  }
  const takenIds = new Set(endpoints.map((endpoint) => endpoint.id));
  // 与新建向导同源：模板有 models_url 用上游检测清单，否则退回模板 default_models。
  const source: ProviderModel[] = preset.models_url
    ? (remoteModels ?? [])
    : preset.default_models.map((model) => ({ id: model.client, name: "" }));
  const candidates: ManageCandidate[] = [];
  for (const model of source) {
    const meta = preset.default_models.find(
      (item) => item.client === model.id || item.upstream === model.id,
    );
    const client = meta?.client ?? model.id;
    const upstream = meta?.upstream ?? model.id;
    if (localNames.has(model.id) || localNames.has(client) || localNames.has(upstream)) continue;
    const lines: ManageCandidateLine[] = buildEndpointLines({
      providerId,
      template: preset,
      modelId: model.id,
      firstPriority: 100,
    }).map((line) => {
      const conflictReason = line.baseUrlMissing
        ? "base_url_missing"
        : takenIds.has(line.endpointId)
          ? "endpoint_id_exists"
          : null;
      return {
        endpointId: line.endpointId,
        nativeFormat: line.nativeFormat,
        baseUrl: line.baseUrl,
        conflict: conflictReason !== null,
        conflictReason,
      };
    });
    const firstConflict = lines.find((line) => line.conflict)?.conflictReason ?? null;
    candidates.push({
      id: model.id,
      name: model.name ?? "",
      client,
      upstream,
      selectable: firstConflict === null,
      conflictReason: firstConflict,
      lines,
    });
  }
  return candidates;
}

/** 组装管理对话框要展示的分组模型与可新增候选。 */
export function buildManageView(input: {
  providerId: string;
  preset?: Preset | null;
  endpoints: Endpoint[];
  remoteModels?: ProviderModel[] | null;
}): ManageView {
  const { providerId, preset, endpoints, remoteModels } = input;
  const local = endpoints.filter((endpoint) => endpoint.provider_id === providerId);
  return {
    groups: groupProviderModels(local),
    candidates: buildCandidates({ providerId, preset, endpoints, remoteModels }),
  };
}

/** 重新启用已有线路：整行带回原字段并置 enabled=true，路由与原编号不变。 */
function restoreEndpointOp(endpoint: Endpoint): Record<string, unknown> {
  const op: Record<string, unknown> = {
    op: "endpoint.upsert",
    id: endpoint.id,
    provider_id: endpoint.provider_id,
    model_name: endpoint.model_name,
    native_format: endpoint.native_format,
    upstream_model: endpoint.upstream_model,
    base_url: endpoint.base_url,
    model_kind: endpoint.model_kind,
    priority: endpoint.priority,
    enabled: true,
  };
  if (endpoint.model_version !== null && endpoint.model_version !== undefined) {
    op.model_version = endpoint.model_version;
  }
  if (endpoint.context_window !== null && endpoint.context_window !== undefined) {
    op.context_window = endpoint.context_window;
  }
  if (endpoint.max_output_tokens !== null && endpoint.max_output_tokens !== undefined) {
    op.max_output_tokens = endpoint.max_output_tokens;
  }
  if (endpoint.input_modalities !== null && endpoint.input_modalities !== undefined) {
    op.input_modalities = endpoint.input_modalities;
  }
  if (endpoint.effort_levels !== null && endpoint.effort_levels !== undefined) {
    op.effort_levels = endpoint.effort_levels;
  }
  if (endpoint.effort_default !== null && endpoint.effort_default !== undefined) {
    op.effort_default = endpoint.effort_default;
  }
  return op;
}

/**
 * 按当前勾选与单条移除标记计算差异：
 * - 勾选新增模型（仅可选候选）→ 按协议生成 endpoint.upsert，编号冲突不覆盖；
 * - 重新勾选全部停用的已有模型 → 整行带回原字段的 endpoint.upsert 置 enabled=true；
 * - 取消勾选已有模型 / 单条删除 → 只对其当前启用线路生成 endpoint.disable。
 */
export function buildManageDiff(input: {
  providerId: string;
  preset?: Preset | null;
  endpoints: Endpoint[];
  remoteModels?: ProviderModel[] | null;
  selectedModels: Set<string>;
  removedLineIds?: Set<string>;
}): ManageDiff {
  const { providerId, preset, endpoints, remoteModels, selectedModels } = input;
  const removedLineIds = input.removedLineIds ?? new Set<string>();
  const local = endpoints.filter((endpoint) => endpoint.provider_id === providerId);
  const groups = groupProviderModels(local);
  const endpointsById = new Map(local.map((endpoint) => [endpoint.id, endpoint]));
  const ops: Record<string, unknown>[] = [];
  const added: ManageDiffEntry[] = [];
  const restored: ManageDiffEntry[] = [];
  const disabled: ManageDiffEntry[] = [];

  let lineIndex = 0;
  if (preset) {
    for (const candidate of buildCandidates({ providerId, preset, endpoints, remoteModels })) {
      if (!candidate.selectable || !selectedModels.has(candidate.id)) continue;
      const lines = buildEndpointLines({
        providerId,
        template: preset,
        modelId: candidate.id,
        firstPriority: 100 - lineIndex,
      });
      for (const line of lines) {
        ops.push(line.op);
        added.push({ modelName: line.client, endpointId: line.endpointId });
        lineIndex += 1;
      }
    }
  }

  const disabledIds = new Set<string>();
  const pushDisable = (endpointId: string, modelName: string) => {
    if (disabledIds.has(endpointId)) return;
    disabledIds.add(endpointId);
    ops.push({ op: "endpoint.disable", id: endpointId });
    disabled.push({ modelName, endpointId });
  };

  for (const group of groups) {
    if (!selectedModels.has(group.modelName)) {
      for (const line of group.lines) {
        if (line.enabled) pushDisable(line.endpointId, group.modelName);
      }
      continue;
    }
    if (!group.checked) {
      for (const line of group.lines) {
        if (line.enabled || removedLineIds.has(line.endpointId)) continue;
        const endpoint = endpointsById.get(line.endpointId);
        if (!endpoint) continue;
        ops.push(restoreEndpointOp(endpoint));
        restored.push({ modelName: group.modelName, endpointId: line.endpointId });
      }
    }
  }

  for (const endpoint of local) {
    if (!removedLineIds.has(endpoint.id) || !endpoint.enabled) continue;
    pushDisable(endpoint.id, endpoint.model_name);
  }

  return { ops, added, restored, disabled };
}

function formatDiffEntries(entries: ManageDiffEntry[]): string {
  const order: string[] = [];
  const idsByModel = new Map<string, string[]>();
  for (const entry of entries) {
    let ids = idsByModel.get(entry.modelName);
    if (!ids) {
      ids = [];
      idsByModel.set(entry.modelName, ids);
      order.push(entry.modelName);
    }
    if (!ids.includes(entry.endpointId)) ids.push(entry.endpointId);
  }
  return order
    .map((modelName) => modelName + "（" + (idsByModel.get(modelName) ?? []).join("、") + "）")
    .join("；");
}

/** 变更前预览文案：逐条列出将新增/重新启用/停用的模型与线路编号；空差异返回「没有改动」。 */
export function modelManagePreview(diff: ManageDiff): string {
  if (diff.ops.length === 0) return "没有改动";
  const parts: string[] = [];
  if (diff.added.length > 0) parts.push("将新增模型 " + formatDiffEntries(diff.added));
  if (diff.restored.length > 0) parts.push("将重新启用模型 " + formatDiffEntries(diff.restored));
  if (diff.disabled.length > 0) parts.push("将停用模型 " + formatDiffEntries(diff.disabled));
  return parts.join("；");
}

/** 变更操作按固定顺序拆段，每段不超过 50 条；保持原操作对象与顺序。 */
export function chunkChangeOps<T>(ops: T[]): T[][] {
  const chunks: T[][] = [];
  for (let index = 0; index < ops.length; index += MAX_OPS_PER_CHANGE) {
    chunks.push(ops.slice(index, index + MAX_OPS_PER_CHANGE));
  }
  return chunks;
}

export type ManagePendingSnapshot = {
  registry_loaded?: boolean;
  in_sync?: boolean;
  db_error?: string | null;
  changed_categories?: readonly string[] | null;
};

/** 快照未同步时给管理模型对话框的待重载提示与 /pending 链接；已同步或拿不到快照返回 null。 */
export function managePendingHint(
  snapshot: ManagePendingSnapshot | null | undefined,
): { link: string; text: string } | null {
  if (!snapshot || snapshot.in_sync) return null;
  return {
    link: "/pending",
    text: "待重载：" + pendingReason(snapshot.changed_categories) + "，改动需重载后才生效。",
  };
}
