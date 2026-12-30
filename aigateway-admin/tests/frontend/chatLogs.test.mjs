import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const sourceRoot = fileURLToPath(new URL("../../src", import.meta.url));
const read = (...parts) => readFileSync(join(sourceRoot, ...parts), "utf8");

const requireSource = (...parts) => {
  const full = join(sourceRoot, ...parts);
  assert.ok(existsSync(full), `缺少文件：src/${parts.join("/")}`);
  return readFileSync(full, "utf8");
};

function between(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.ok(start >= 0, `找不到片段起点：${startMarker}`);
  const end = source.indexOf(endMarker, start + startMarker.length);
  assert.ok(end > start, `找不到片段终点：${endMarker}`);
  return source.slice(start, end);
}

test("AC-1 对话日志入口与按会话展开页面接线", () => {
  const app = read("App.tsx");
  assert.match(app, /import\s*\{\s*ChatLogs\s*\}\s*from\s*["']@\/pages\/ChatLogs["']/, "App.tsx 必须引入 ChatLogs 页面");
  const routeAt = app.indexOf('path="chat-logs"');
  assert.ok(routeAt >= 0, "App.tsx 缺少 /chat-logs 路由");
  const routeSnippet = app.slice(Math.max(0, routeAt - 180), routeAt + 360);
  assert.match(routeSnippet, /RequireAction[^>]*action="chat\.use"/, "/chat-logs 路由必须包 RequireAction action=chat.use");
  assert.match(routeSnippet, /<ChatLogs\s*\/>/, "/chat-logs 路由必须渲染 ChatLogs");

  const sidebar = read("components/app/AppSidebar.tsx");
  const group = between(sidebar, 'label: "观测与系统"', "],");
  const usageIndex = group.indexOf('to: "/usage"');
  const chatIndex = group.indexOf('to: "/chat-logs"');
  const systemIndex = group.indexOf('to: "/system"');
  assert.ok(usageIndex >= 0 && chatIndex > usageIndex && chatIndex < systemIndex, "对话日志入口必须排在「用量事件」后；当前顺序不符合");
  const chatEntry = group.slice(chatIndex, group.indexOf("}", chatIndex) + 1);
  assert.match(chatEntry, /label:\s*"对话日志"/, "侧栏入口文字必须是「对话日志」");
  assert.match(chatEntry, /action:\s*"chat\.use"/, "侧栏入口必须按 chat.use 权限显示");

  const shell = read("components/app/AppShell.tsx");
  assert.match(shell, /"\/chat-logs"\s*:\s*"对话日志"/, "AppShell 面包屑 titles 缺 /chat-logs");

  const page = requireSource("pages/ChatLogs.tsx");
  const lib = requireSource("lib/chatLogs.ts");
  const combined = page + "\n" + lib;

  for (const text of ["对话日志", "导出", "重置筛选", "刷新", "会话编号", "账号", "时间范围", "状态", "没有符合条件的对话日志"]) {
    assert.ok(page.includes(text), `对话日志页面缺少文案或控件：${text}`);
  }
  for (const text of ["用户消息", "模型回答", "工具调用", "诊断", "错误", "已取消", "已截断"]) {
    assert.ok(page.includes(text), `对话日志页面缺少轮次详情展示：${text}`);
  }
  assert.match(combined, /"ok"[\s\S]*"error"[\s\S]*"cancelled"|ok[\s\S]*error[\s\S]*cancelled/, "状态取值需覆盖 ok / error / cancelled");
  for (const label of ["正常", "错误", "已取消"]) {
    assert.ok(combined.includes(label), `状态筛选缺少中文标签：${label}`);
  }
  assert.ok(page.includes("platform_admin"), "账号筛选必须仅对 platform_admin 显示");
  assert.match(combined, /listAccounts|\/api\/auth\/accounts/, "账号筛选选项应来自既有账号列表接口");
  assert.ok(page.includes("DateTimePicker"), "时间范围筛选应使用 DateTimePicker");
  assert.ok(page.includes("TableState"), "页面状态应走 TableState");
  assert.ok(page.includes("TablePagination"), "会话列表应使用 TablePagination");
  assert.match(page, /\[10,\s*20,\s*50\]/, "分页大小应提供 10/20/50");
  assert.match(page, /ChevronRight|ChevronDown/, "会话与轮次展开应使用展开图标");
  assert.match(page, /flex-wrap/, "筛选区在 1280px 下应换行不横向溢出");

  assert.ok(combined.includes("/api/chat/logs"), "必须请求既有 /api/chat/logs 接口");
  assert.ok(combined.includes("conversation_id"), "按会话展开必须带 conversation_id");
  assert.ok(combined.includes("offset") && combined.includes("total"), "按会话展开需按 offset/total 拉完");
  assert.match(lib, /while\s*\(|for\s*\(|do\s*\{/, "按会话展开应循环拉取直到取完 total");

  assert.doesNotMatch(combined, /localStorage|sessionStorage/, "页面与取数模块不得写入 localStorage/sessionStorage");
  assert.doesNotMatch(combined, /method\s*:\s*["'](?:POST|PUT|DELETE|PATCH)["']/i, "对话日志只读，不得发写请求");
});

test("AC-2/AC-3 对话日志筛选、导出下载与错误处理接线", () => {
  const page = requireSource("pages/ChatLogs.tsx");
  const lib = requireSource("lib/chatLogs.ts");
  const combined = page + "\n" + lib;

  for (const endpoint of ["/api/chat/logs/conversations", "/api/chat/logs/export", "/api/chat/logs"]) {
    assert.ok(combined.includes(endpoint), `缺少接口调用：${endpoint}`);
  }
  for (const param of ["conversation_id", "account_id", "from", "to", "status", "limit", "offset"]) {
    assert.ok(combined.includes(param), `筛选/分页参数缺少：${param}`);
  }

  assert.match(combined, /URL\.createObjectURL/, "导出下载必须使用 blob + URL.createObjectURL");
  assert.match(combined, /\.blob\(\)|new Blob/, "导出必须取回二进制 Blob");
  assert.match(combined, /agw:unauthorized/, "401 必须派发既有 agw:unauthorized 事件");
  assert.match(combined, /403/, "导出需处理 403 无权限原因");
  assert.match(combined, /422/, "导出需处理后端 422 提示并保留筛选");

  assert.match(page, /platform_admin/, "账号筛选仅对平台管理员展示");
  assert.match(combined, /listAccounts|\/api\/auth\/accounts/, "平台管理员账号筛选应读取账号列表");
  for (const label of ["正常", "错误", "已取消"]) {
    assert.ok(combined.includes(label), `状态筛选缺少标签：${label}`);
  }

  assert.doesNotMatch(combined, /localStorage|sessionStorage/, "导出与筛选不得写入 localStorage/sessionStorage");
  assert.doesNotMatch(combined, /method\s*:\s*["'](?:POST|PUT|DELETE|PATCH)["']/i, "对话日志只读，不得发写请求");
});

test("AC-3 对话面板、开关与对话日志入口按 chat.use 裁剪", () => {
  const shell = read("components/app/AppShell.tsx");
  assert.match(shell, /const chatAllowed = permissions\.actions\.includes\("chat\.use"\)/, "对话面板可见性必须绑定 chat.use 权限");
  assert.match(shell, /showAgentToggle=\{chatAllowed\}/, "无 chat.use 时顶栏不得显示对话开关");
  assert.match(shell, /agentOpen=\{chatAllowed && agentOpen\}/, "无 chat.use 时对话面板强制关闭");
  const panel = between(shell, "{chatAllowed ? (", ") : null}");
  assert.match(panel, /AgentPanelContent/, "对话面板渲染必须受 chatAllowed 控制");
  assert.doesNotMatch(panel, /chatAllowed\s*\|\|/, "对话面板不得因其他条件对无权账号开放");

  const sidebar = read("components/app/AppSidebar.tsx");
  assert.match(sidebar, /item\.action \|\| can\(item\.action\)/, "侧栏入口必须逐项按动作权限过滤");
  const app = read("App.tsx");
  assert.match(app, /RequireAction action="chat\.use"><ChatLogs \/>/, "对话日志路由必须被 chat.use 守卫拦截");
});
