/**
 * 表单「未保存修改」判断：拿打开表单时的初值（props / 默认值算出的普通对象）与当前状态比较。
 * 只比较可序列化的普通值、数组与对象，不依赖 JSON 字符串键顺序；初始值还没准备好（null）时按未修改处理。
 */
export function formValuesEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== typeof b) return false;
  if (a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((item, index) => formValuesEqual(item, b[index]));
  }
  if (typeof a === "object" && typeof b === "object") {
    const left = a as Record<string, unknown>;
    const right = b as Record<string, unknown>;
    const leftKeys = Object.keys(left);
    if (leftKeys.length !== Object.keys(right).length) return false;
    return leftKeys.every(
      (key) => Object.prototype.hasOwnProperty.call(right, key) && formValuesEqual(left[key], right[key]),
    );
  }
  return false;
}

/** 表单打开且当前值与初值不同才算「有未保存修改」。 */
export function isFormDirty(open: boolean, initial: unknown, current: unknown): boolean {
  if (!open || initial === null || initial === undefined) return false;
  return !formValuesEqual(initial, current);
}
