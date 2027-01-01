#!/usr/bin/env node
// 检查器不得执行被扫文件：一旦被导入或执行，会写出 sentinel-executed.txt。
import { writeFileSync } from "node:fs";

writeFileSync(new URL("./sentinel-executed.txt", import.meta.url), "executed");

const TODAY = new Date().toISOString().slice(0, 10); // r1-hit

export { TODAY };
