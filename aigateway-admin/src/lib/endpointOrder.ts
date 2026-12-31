import type { Endpoint } from "./endpoints.ts";

const PRIORITY_MIN = 0;
const PRIORITY_MAX = 10000;

type Ranked = { priority: number; id: string };

/** 与网关选路一致的顺序：优先级降序，同优先级编号升序。 */
function before(left: Ranked, right: Ranked): boolean {
  return left.priority > right.priority || (left.priority === right.priority && left.id < right.id);
}

/** endpoint.upsert 是整行替换：与页面 endpointOp 同一份字段，漏带的会被清空。 */
function upsertOp(endpoint: Endpoint, priority: number): Record<string, unknown> {
  const op: Record<string, unknown> = {
    op: "endpoint.upsert",
    id: endpoint.id,
    provider_id: endpoint.provider_id,
    model_name: endpoint.model_name,
    native_format: endpoint.native_format,
    upstream_model: endpoint.upstream_model,
    base_url: endpoint.base_url,
    model_kind: endpoint.model_kind,
    priority,
    enabled: endpoint.enabled,
    model_version: endpoint.model_version ?? undefined,
    context_window: endpoint.context_window ?? undefined,
    max_output_tokens: endpoint.max_output_tokens ?? undefined,
  };
  // 展示字段有值才带。注意 [] 也是「有」：它表示登记过、这个模型不提供档位，省略就变成没登记了
  if (endpoint.input_modalities?.length) op.input_modalities = endpoint.input_modalities;
  if (endpoint.effort_levels) op.effort_levels = endpoint.effort_levels;
  if (endpoint.effort_default) op.effort_default = endpoint.effort_default;
  return op;
}

/** 上下移后只交换相邻两行：两行新优先级要落在这两行的位置上，不越过同组第三行。 */
function acceptsMove(
  current: Endpoint,
  neighbor: Endpoint,
  delta: number,
  above: Endpoint | undefined,
  below: Endpoint | undefined,
  currentPriority: number,
  neighborPriority: number,
): boolean {
  const movedCurrent = { priority: currentPriority, id: current.id };
  const movedNeighbor = { priority: neighborPriority, id: neighbor.id };
  const first = delta < 0 ? movedCurrent : movedNeighbor;
  const second = delta < 0 ? movedNeighbor : movedCurrent;
  if (!before(first, second)) return false;
  if (above && !before(above, first)) return false;
  if (below && !before(second, below)) return false;
  return true;
}

function movePriorities(list: Endpoint[], index: number, delta: number): [number, number] | null {
  const current = list[index];
  const neighbor = list[index + delta];
  if (!current || !neighbor) return null;
  const isUp = delta < 0;
  const above = list[isUp ? index - 2 : index - 1];
  const below = list[isUp ? index + 1 : index + 2];
  const ok = (currentPriority: number, neighborPriority: number) =>
    acceptsMove(current, neighbor, delta, above, below, currentPriority, neighborPriority);

  // 优先级不同时先直接互换原值，与既有页面交换语义一致。
  if (current.priority !== neighbor.priority && ok(neighbor.priority, current.priority)) {
    return [neighbor.priority, current.priority];
  }

  // 等优先级（或直接互换会撞上第三行）时，在相邻优先级里找改动最小且满足位置约束的一对取值。
  const bases = [current.priority, neighbor.priority, above?.priority, below?.priority].filter(
    (value): value is number => typeof value === "number",
  );
  const candidates = new Set<number>(bases);
  for (const base of bases) {
    if (base - 1 >= PRIORITY_MIN) candidates.add(base - 1);
    if (base + 1 <= PRIORITY_MAX) candidates.add(base + 1);
  }
  let best: { pair: [number, number]; cost: number } | null = null;
  for (const currentPriority of candidates) {
    for (const neighborPriority of candidates) {
      if (!ok(currentPriority, neighborPriority)) continue;
      const cost = Math.abs(currentPriority - current.priority) + Math.abs(neighborPriority - neighbor.priority);
      if (
        best === null ||
        cost < best.cost ||
        (cost === best.cost &&
          (currentPriority < best.pair[0] || (currentPriority === best.pair[0] && neighborPriority < best.pair[1])))
      ) {
        best = { pair: [currentPriority, neighborPriority], cost };
      }
    }
  }
  return best?.pair ?? null;
}

/**
 * 组内上移（delta=-1）/下移（delta=1）：只改同组相邻两行，返回两条整行 endpoint.upsert。
 * 等优先级上下移也要真的把两行位置换过来，且不能凭优先级 +1 撞上同组第三行。
 */
export function buildEndpointMoveOps(list: Endpoint[], index: number, delta: number): Record<string, unknown>[] {
  if (delta !== -1 && delta !== 1) return [];
  const current = list[index];
  const neighbor = list[index + delta];
  if (!current || !neighbor) return [];
  const priorities = movePriorities(list, index, delta);
  if (priorities) {
    const [currentPriority, neighborPriority] = priorities;
    return [upsertOp(current, currentPriority), upsertOp(neighbor, neighborPriority)];
  }
  // 相邻多行同优先级、整数区间挤满时无精确解，退回到至少让相邻两行换位的最小改动（不越界）。
  if (current.priority === neighbor.priority) {
    return delta < 0
      ? [upsertOp(current, current.priority), upsertOp(neighbor, Math.max(PRIORITY_MIN, neighbor.priority - 1))]
      : [upsertOp(neighbor, Math.min(PRIORITY_MAX, neighbor.priority + 1)), upsertOp(current, current.priority)];
  }
  return [upsertOp(current, neighbor.priority), upsertOp(neighbor, current.priority)];
}
