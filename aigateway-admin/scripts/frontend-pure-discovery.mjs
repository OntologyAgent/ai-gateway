// #492 前端纯函数测试自动发现：固定目录 tests/frontend/，平铺不递归。
// 命名约定：tests/frontend/ 下以 .test.mjs 结尾的普通文件自动纳入 check-frontend-pure.mjs；
// helper/fixture 不得使用 .test.mjs 后缀（如 xxx.helper.mjs）。
// 只做只读枚举，无副作用；目录不存在、非目录或不可读时直接抛错，由调用方非零退出。
import { readdirSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const DEFAULT_TESTS_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../tests/frontend",
);

export function discoverFrontendPureTests(testsDir = DEFAULT_TESTS_DIR) {
  return readdirSync(testsDir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && entry.name.endsWith(".test.mjs"))
    .map((entry) => entry.name)
    .sort();
}
