/** A2UI 1.0 前端纯逻辑：信封合并与组件树展开（不依赖 React/DOM，可被 Node 纯测）。 */

export type A2uiComponent = { id: string; component: string; [key: string]: unknown };

export type A2uiState = {
  surfaceId: string | null;
  components: Record<string, A2uiComponent>;
  data: Record<string, unknown>;
};

export const emptySurface: A2uiState = { surfaceId: null, components: {}, data: {} };

/** 与服务端 server/chat/a2ui.py 的 COMPONENTS 保持一致；前端只画目录内的组件。 */
export const KNOWN_COMPONENTS = ["Column", "Text", "Table", "BarChart", "Form", "TextField", "Button"] as const;

/** 嵌套 Column 的最大展开深度，避免环或过深结构把面板撑爆。 */
export const MAX_COLUMN_DEPTH = 8;

export type A2uiTreeNode = {
  id: string;
  item: A2uiComponent;
  children: A2uiTreeNode[];
};

/** 把一条 A2UI 信封并进本地状态。认不出的消息原样忽略（协议允许扩展）。 */
export function applyA2ui(state: A2uiState, message: Record<string, unknown>): A2uiState {
  const create = message.createSurface as { surfaceId?: string; components?: A2uiComponent[] } | undefined;
  if (create?.surfaceId) {
    const components: Record<string, A2uiComponent> = {};
    for (const item of create.components ?? []) {
      if (item && typeof item.id === "string" && typeof item.component === "string") components[item.id] = item;
    }
    return { surfaceId: create.surfaceId, components, data: {} };
  }
  const update = message.updateComponents as { components?: A2uiComponent[] } | undefined;
  if (update?.components) {
    const components = { ...state.components };
    for (const item of update.components) {
      if (item && typeof item.id === "string" && typeof item.component === "string") components[item.id] = item;
    }
    return { ...state, components };
  }
  const data = message.updateDataModel as { value?: Record<string, unknown> } | undefined;
  if (data?.value) {
    return { ...state, data: { ...state.data, ...data.value } };
  }
  return state;
}

/** 从 root 展开 Column 树：跳过未知组件、环与超过 MAX_COLUMN_DEPTH 的节点。 */
export function buildA2uiTree(state: A2uiState, rootId = "root", maxDepth = MAX_COLUMN_DEPTH): A2uiTreeNode | null {
  const visit = (id: string, depth: number, path: Set<string>): A2uiTreeNode | null => {
    if (depth > maxDepth || path.has(id)) return null;
    const item = state.components[id];
    if (!item) return null;
    if (!(KNOWN_COMPONENTS as readonly string[]).includes(item.component)) return null;
    const nextPath = new Set(path);
    nextPath.add(id);
    const children: A2uiTreeNode[] = [];
    if (item.component === "Column" && Array.isArray(item.children)) {
      for (const child of item.children) {
        const childId = typeof child === "string" ? child : "";
        const node = childId ? visit(childId, depth + 1, nextPath) : null;
        if (node) children.push(node);
      }
    }
    return { id, item, children };
  };
  return visit(rootId, 0, new Set());
}
