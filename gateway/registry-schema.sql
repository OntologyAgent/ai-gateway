-- AiGateway 登记表（v1 最简化版）
--
-- 用法：启动网关时设 GATEWAY_REGISTRY_SQLITE_PATH 指向这个库。
-- 与身份表（organizations / subjects / virtual_keys）可以同库，也可以分库。
-- 没设这个变量 = 完全不加载登记，行为与单上游时一致。
--
-- 顺序口径：endpoints.priority 越大越先试；同优先级按 id 升序。
--
-- 没有「模型组」表：组名就是 endpoints.model_name 这个值本身，同名部署构成一组候选。
-- 等真需要组级属性（开关、排序策略、对外清单）时再建表，不提前预留。

PRAGMA foreign_keys = ON;

-- 接入方：谁提供 API（DeepSeek 官方 / 阿里百炼 / 火山方舟…）。不含地址、不含模型。
CREATE TABLE IF NOT EXISTS providers (
  id             TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  -- 迁移来源备注（M2.1）：不再参与取钥。老行留着原来的环境变量名，
  -- 记「这把钥当初从哪个环境变量导进来」；新行可空。
  credential_ref TEXT NOT NULL,
  enabled        INTEGER NOT NULL DEFAULT 1,
  -- 展示属性：图标键（前端映射到内置 SVG）与品牌色。数据面不读。
  -- 存键而不是图片 URL：上游换 CDN 不会裂图，也不在渲染时向外发请求。
  logo           TEXT,
  logo_color     TEXT,
  -- 接入方目录（M2.1）：模板键、官网、取 key 链接、列表排序。数据面不读。
  type           TEXT DEFAULT 'custom',
  website        TEXT,
  api_key_url    TEXT,
  sort_order     INTEGER,
  -- 上游密钥（M2.1）：密文、明文指纹、掩码。明文永不落库。
  -- 不给默认值：老行留 NULL（仍按 credential_ref 走环境变量），导入或界面写入后才是 stored。
  credential_mode        TEXT,
  credential_ciphertext  TEXT,
  credential_fingerprint TEXT,
  credential_hint        TEXT
);

-- 部署：一个「凭证 x 模型 x 接入点」组合。真正被选路的对象。
--
-- base_url 是协议面前缀，不含 /v1/messages。同一家厂商的不同协议面地址不同，
-- 所以地址挂在这里而不是 providers 上。
CREATE TABLE IF NOT EXISTS endpoints (
  id             TEXT PRIMARY KEY,
  provider_id    TEXT NOT NULL REFERENCES providers(id),
  -- 客户端请求里写的 model，也就是选路的入口单位。同名部署构成一组候选。
  model_name    TEXT NOT NULL,
  -- anthropic_messages | openai_chat | openai_responses。入口协议与它一致时整条链路直通。
  native_format  TEXT NOT NULL DEFAULT 'anthropic_messages',
  upstream_model TEXT NOT NULL,
  base_url       TEXT NOT NULL,
  model_kind     TEXT NOT NULL DEFAULT 'chat',
  priority       INTEGER NOT NULL DEFAULT 0,
  enabled        INTEGER NOT NULL DEFAULT 1,
  -- 模型版本快照名，如 DeepSeek-V4.1-Flash-1017。上游会悄悄切换，
  -- 所以它只做展示与告警，不参与路由判断。
  model_version        TEXT,
  -- 上下文窗口总容量：输入与输出 token 合计，不是输入上限。
  context_window       INTEGER,
  -- 单次响应输出上限，含思考 token（DeepSeek 的思考计入 output_tokens）。
  max_output_tokens    INTEGER,
  -- 以下为导入的模型元数据。v1 只登记，不参与选路。
  input_modalities     TEXT,   -- JSON: ["text","image"]
  effort_levels        TEXT,   -- JSON: ["low","high","max"]
  effort_default       TEXT,   -- "high"
  -- 按协议声明的行为差异：同一模型换协议，这两个值可能不同。
  system_prompt_update TEXT,   -- in-history | leading-only
  tool_update          TEXT,   -- addition-only | leading-only
  -- #349：是否对 OpenAI Chat 上游启用 MCP 桥接；默认关闭，只有 openai_chat 可开。
  mcp_bridge_enabled   INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_endpoints_model ON endpoints(model_name);

-- 全局设置（M5.2/M5.3 统计时区）：键值对。当前只读写 usage.day_offset（UTC 或 ±HH:MM）。
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);


-- 模型组属性与对外发布范围（M3.2 / M3.3，V1.2）
CREATE TABLE IF NOT EXISTS model_groups (
  id TEXT PRIMARY KEY,
  display_name TEXT,
  description TEXT,
  published INTEGER NOT NULL DEFAULT 1,
  default_context_window INTEGER,
  default_max_output_tokens INTEGER,
  sort_strategy TEXT NOT NULL DEFAULT 'priority',
  sort_order INTEGER
);
CREATE TABLE IF NOT EXISTS model_group_visibility (
  model_group_id TEXT NOT NULL,
  org_id TEXT NOT NULL,
  PRIMARY KEY (model_group_id, org_id)
);

-- 配额与限流策略（M4.5 / M6，V1.2）
CREATE TABLE IF NOT EXISTS quota_policies (
  scope_kind TEXT NOT NULL CHECK(scope_kind IN ('org','team','team_member','project','user','key','agent')),
  scope_id TEXT NOT NULL,
  period TEXT NOT NULL DEFAULT 'month' CHECK(period IN ('day','month','total')),
  max_amount_micros INTEGER,
  max_tokens INTEGER,
  max_requests INTEGER,
  rpm INTEGER,
  tpm INTEGER,
  concurrency INTEGER,
  limit_mode TEXT NOT NULL DEFAULT 'soft' CHECK(limit_mode IN ('soft','hard')),
  overage_action TEXT NOT NULL DEFAULT 'alert' CHECK(overage_action IN ('alert','reject','downgrade')),
  reason TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (scope_kind, scope_id)
);

-- ─── 示例 seed：DeepSeek 的两个模型（本仓库唯一在真实上游验证过的一家） ───
-- 参数取自 https://api-docs.deepseek.com/zh-cn/api/list-models 的实时响应。
-- 用 INSERT OR IGNORE，重复执行安全。按需改 priority 调整全局默认顺序。
INSERT OR IGNORE INTO providers (id, name, credential_ref, enabled, logo)
  VALUES ('deepseek', 'DeepSeek', 'DEEPSEEK_API_KEY', 1, 'deepseek');

INSERT OR IGNORE INTO endpoints (
  id, provider_id, model_name, native_format, upstream_model, base_url,
  model_kind, priority, enabled, model_version, context_window, max_output_tokens,
  input_modalities, effort_levels, effort_default, system_prompt_update, tool_update
) VALUES
  ('deepseek-flash-anthropic', 'deepseek', 'deepseek-flash', 'anthropic_messages', 'deepseek-flash',
   'https://api.deepseek.com/anthropic', 'chat', 20, 1,
   'DeepSeek-V4.1-Flash', 1048576, 393216, '["text","image"]', '["low","high","max"]', 'high', 'in-history', 'addition-only'),
  ('deepseek-flash-chat', 'deepseek', 'deepseek-flash', 'openai_chat', 'deepseek-flash',
   'https://api.deepseek.com', 'chat', 20, 1,
   'DeepSeek-V4.1-Flash', 1048576, 393216, '["text","image"]', '["low","high","max"]', 'high', 'in-history', 'addition-only'),
  ('deepseek-flash-responses', 'deepseek', 'deepseek-flash', 'openai_responses', 'deepseek-flash',
   'https://api.deepseek.com', 'chat', 20, 1,
   'DeepSeek-V4.1-Flash', 1048576, 393216, '["text","image"]', '["low","high","max"]', 'high', 'in-history', 'addition-only'),
  ('deepseek-v4-pro-anthropic', 'deepseek', 'deepseek-v4-pro', 'anthropic_messages', 'deepseek-v4-pro',
   'https://api.deepseek.com/anthropic', 'chat', 10, 1,
   'DeepSeek-V4-Pro', 1048576, 393216, '["text"]', '["low","high","max"]', 'high', 'leading-only', 'leading-only'),
  ('deepseek-v4-pro-chat', 'deepseek', 'deepseek-v4-pro', 'openai_chat', 'deepseek-v4-pro',
   'https://api.deepseek.com', 'chat', 10, 1,
   'DeepSeek-V4-Pro', 1048576, 393216, '["text"]', '["low","high","max"]', 'high', 'leading-only', 'leading-only'),
  ('deepseek-v4-pro-responses', 'deepseek', 'deepseek-v4-pro', 'openai_responses', 'deepseek-v4-pro',
   'https://api.deepseek.com', 'chat', 10, 1,
   'DeepSeek-V4-Pro', 1048576, 393216, '["text"]', '["low","high","max"]', 'high', 'leading-only', 'leading-only');

-- #352：MCP 桥接保存的按来源凭证（迁移版本 13）。只存密文、指纹、掩码与更新时间。
CREATE TABLE IF NOT EXISTS mcp_credentials (
  origin      TEXT PRIMARY KEY,
  ciphertext  TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  hint        TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);
