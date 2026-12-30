//! #349 MCP 工具发现结果 → OpenAI Chat 普通函数工具的确定性名称映射（AC-2）。
//!
//! 映射名 `mcp__<server>__<tool>`，非字母数字下划线换成 `_`；超过 64 字符或与普通工具 /
//! 其它启用桥接工具撞名时截断到 55 字符并追加 `_` 与 `SHA-256(server_name + "\0" + tool)` 前 8 位。

use std::collections::{HashMap, HashSet};

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::anthropic_chat::request::{BridgeContext, BridgeTool};

use super::client::McpTool;
use super::declaration::ServerDecl;

pub const MAX_TOOL_NAME_CHARS: usize = 64;
const HASH_PREFIX_CHARS: usize = 55;

/// 一个启用范围内的 MCP 工具及其映射结果。
#[derive(Debug, Clone)]
pub struct MappedTool {
    pub upstream_name: String,
    pub server_name: String,
    pub tool_name: String,
    pub server_index: usize,
    pub description: Option<String>,
    pub input_schema: Value,
}

/// 本次请求的桥接启用映射表：上游函数名 → MCP 工具。
#[derive(Debug, Clone, Default)]
pub struct ToolMapping {
    pub enabled: Vec<MappedTool>,
    by_upstream: HashMap<String, usize>,
}

impl ToolMapping {
    pub fn lookup(&self, upstream_name: &str) -> Option<&MappedTool> {
        self.by_upstream
            .get(upstream_name)
            .and_then(|index| self.enabled.get(*index))
    }

    /// 给请求转换用的桥接上下文（只含启用工具，按声明顺序）。
    pub fn context(&self) -> BridgeContext {
        BridgeContext {
            tools: self
                .enabled
                .iter()
                .map(|tool| BridgeTool {
                    upstream_name: tool.upstream_name.clone(),
                    server_name: tool.server_name.clone(),
                    tool_name: tool.tool_name.clone(),
                    description: tool.description.clone(),
                    parameters: tool.input_schema.clone(),
                })
                .collect(),
        }
    }
}

/// 普通（非 MCP）工具名集合：用来判断上游调用是否属于普通工具，以及桥接工具撞名检测。
pub fn ordinary_tool_names(request: &Value) -> HashSet<String> {
    request
        .get("tools")
        .and_then(Value::as_array)
        .map(|tools| {
            tools
                .iter()
                .filter(|tool| tool.get("type").and_then(Value::as_str) != Some("mcp_toolset"))
                .filter_map(|tool| {
                    tool.get("name")
                        .and_then(Value::as_str)
                        .filter(|name| !name.is_empty())
                        .map(str::to_string)
                })
                .collect()
        })
        .unwrap_or_default()
}

struct Candidate {
    server_index: usize,
    server_name: String,
    tool_name: String,
    description: Option<String>,
    input_schema: Value,
    base: String,
}

/// 按声明顺序构建启用映射表：筛选启用范围、生成确定性名称、处理超长与撞名。
pub fn build_mapping(
    decls: &[ServerDecl],
    tools_by_server: &[Vec<McpTool>],
    ordinary: &HashSet<String>,
) -> ToolMapping {
    let mut candidates: Vec<Candidate> = Vec::new();
    let mut seen: HashSet<(usize, String)> = HashSet::new();
    for (server_index, decl) in decls.iter().enumerate() {
        let tools = tools_by_server
            .get(server_index)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        for tool in tools {
            if !decl.toolset.tool_enabled(&tool.name) {
                continue;
            }
            if !seen.insert((server_index, tool.name.clone())) {
                continue;
            }
            let base = base_tool_name(&decl.name, &tool.name);
            candidates.push(Candidate {
                server_index,
                server_name: decl.name.clone(),
                tool_name: tool.name.clone(),
                description: tool.description.clone(),
                input_schema: tool.input_schema.clone(),
                base,
            });
        }
    }

    let mut base_counts: HashMap<String, usize> = HashMap::new();
    for candidate in &candidates {
        *base_counts.entry(candidate.base.clone()).or_default() += 1;
    }

    let mut mapping = ToolMapping::default();
    for candidate in candidates {
        let too_long = candidate.base.chars().count() > MAX_TOOL_NAME_CHARS;
        let collides = base_counts.get(&candidate.base).copied().unwrap_or(0) > 1
            || ordinary.contains(&candidate.base);
        let upstream_name = if too_long || collides {
            hashed_tool_name(
                &candidate.base,
                &candidate.server_name,
                &candidate.tool_name,
            )
        } else {
            candidate.base.clone()
        };
        let index = mapping.enabled.len();
        mapping.by_upstream.insert(upstream_name.clone(), index);
        mapping.enabled.push(MappedTool {
            upstream_name,
            server_name: candidate.server_name,
            tool_name: candidate.tool_name,
            server_index: candidate.server_index,
            description: candidate.description,
            input_schema: candidate.input_schema,
        });
    }
    mapping
}

/// 基础名：`mcp__<server>__<tool>`，非法字符逐个换成 `_`。
pub fn base_tool_name(server: &str, tool: &str) -> String {
    format!("mcp__{}__{}", sanitize(server), sanitize(tool))
}

/// 函数名字符集：只保留 ASCII 字母、数字与 `_`。
pub fn sanitize(raw: &str) -> String {
    raw.chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || ch == '_' {
                ch
            } else {
                '_'
            }
        })
        .collect()
}

/// 截断到 55 字符并追加 `_` 与 `server_name + "\0" + tool` 的 SHA-256 前 8 位十六进制。
pub fn hashed_tool_name(base: &str, server: &str, tool: &str) -> String {
    let truncated: String = base.chars().take(HASH_PREFIX_CHARS).collect();
    format!("{truncated}_{}", sha8(server, tool))
}

fn sha8(server: &str, tool: &str) -> String {
    let mut input = Vec::with_capacity(server.len() + 1 + tool.len());
    input.extend_from_slice(server.as_bytes());
    input.push(0);
    input.extend_from_slice(tool.as_bytes());
    let digest = Sha256::digest(&input);
    digest
        .iter()
        .take(4)
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mcp_bridge::declaration::Toolset;
    use serde_json::{json, Map};

    fn decl(name: &str, toolset: Toolset) -> ServerDecl {
        ServerDecl {
            name: name.to_string(),
            url: "https://mcp.example.test".to_string(),
            authorization_token: None,
            toolset,
        }
    }

    fn tool(name: &str, description: &str) -> McpTool {
        McpTool {
            name: name.to_string(),
            description: Some(description.to_string()),
            input_schema: json!({"type": "object", "properties": {}}),
        }
    }

    fn configs(pairs: &[(&str, bool)]) -> Toolset {
        let mut map = Map::new();
        for (name, enabled) in pairs {
            map.insert((*name).to_string(), json!({"enabled": enabled}));
        }
        Toolset {
            default_enabled: Some(false),
            configs: map,
        }
    }

    #[test]
    fn mapping_only_includes_enabled_tools_and_keeps_schema() {
        let decls = vec![decl(
            "srv",
            configs(&[("weather", true), ("search", false)]),
        )];
        let tools = vec![vec![
            tool("weather", "天气"),
            tool("search", "搜索"),
            tool("clock", "时间"),
        ]];
        let mapping = build_mapping(&decls, &tools, &HashSet::new());
        assert_eq!(mapping.enabled.len(), 1);
        let mapped = mapping.lookup("mcp__srv__weather").expect("映射存在");
        assert_eq!(mapped.tool_name, "weather");
        assert_eq!(mapped.description.as_deref(), Some("天气"));
        assert!(mapping.lookup("mcp__srv__search").is_none());
        assert!(mapping.lookup("mcp__srv__clock").is_none());
    }

    #[test]
    fn default_enabled_applies_when_tool_has_no_config() {
        let decls = vec![decl(
            "srv",
            Toolset {
                default_enabled: Some(true),
                configs: Map::new(),
            },
        )];
        let tools = vec![vec![tool("a", "A"), tool("b", "B")]];
        let mapping = build_mapping(&decls, &tools, &HashSet::new());
        assert_eq!(mapping.enabled.len(), 2);
        let no_config = Toolset::default();
        assert!(no_config.tool_enabled("anything"));
    }

    #[test]
    fn mapping_sanitizes_and_handles_long_names_and_collisions() {
        let long_tool = "x".repeat(70);
        let decls = vec![
            decl(
                "srv",
                Toolset {
                    default_enabled: Some(true),
                    configs: Map::new(),
                },
            ),
            decl(
                "a",
                Toolset {
                    default_enabled: Some(true),
                    configs: Map::new(),
                },
            ),
            decl(
                "a__b",
                Toolset {
                    default_enabled: Some(true),
                    configs: Map::new(),
                },
            ),
        ];
        let tools = vec![
            vec![
                tool("plain-tool", "1"),
                tool("get-weather.v2", "2"),
                tool(&long_tool, "3"),
            ],
            vec![tool("b__c", "4")],
            vec![tool("c", "5")],
        ];
        let mut ordinary = HashSet::new();
        ordinary.insert("mcp__srv__get_weather_v2".to_string());
        let mapping = build_mapping(&decls, &tools, &ordinary);
        let names: Vec<&str> = mapping
            .enabled
            .iter()
            .map(|tool| tool.upstream_name.as_str())
            .collect();
        assert!(names.contains(&"mcp__srv__plain_tool"));
        let collided = hashed_tool_name("mcp__srv__get_weather_v2", "srv", "get-weather.v2");
        assert!(names.contains(&collided.as_str()));
        let long_base = format!("mcp__srv__{long_tool}");
        let long_name = hashed_tool_name(&long_base, "srv", &long_tool);
        assert_eq!(long_name.chars().count(), 64);
        assert!(names.contains(&long_name.as_str()));
        let collision_a = hashed_tool_name("mcp__a__b__c", "a", "b__c");
        let collision_ab = hashed_tool_name("mcp__a__b__c", "a__b", "c");
        assert!(names.contains(&collision_a.as_str()));
        assert!(names.contains(&collision_ab.as_str()));
        for name in names {
            assert!(name.chars().count() <= MAX_TOOL_NAME_CHARS, "{name}");
        }
        // 上下文只带启用工具，名称一致。
        let context = mapping.context();
        assert_eq!(context.tools.len(), mapping.enabled.len());
        assert_eq!(
            context.tools[0].upstream_name,
            mapping.enabled[0].upstream_name
        );
    }

    #[test]
    fn ordinary_tool_names_ignore_mcp_toolsets() {
        let request = json!({
            "tools": [
                {"name": "local_calc", "input_schema": {"type": "object"}},
                {"type": "mcp_toolset", "mcp_server_name": "srv"},
                {"name": ""},
                "invalid"
            ]
        });
        let names = ordinary_tool_names(&request);
        assert_eq!(names.len(), 1);
        assert!(names.contains("local_calc"));
        assert!(ordinary_tool_names(&json!({"tools": "bad"})).is_empty());
    }
}
