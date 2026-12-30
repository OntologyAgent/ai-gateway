//! #349 MCP connector 声明解析与仅 HTTPS 校验（AC-2 / AC-7）。
//!
//! 全部校验在发起任何 DNS/TCP/TLS/HTTP 前完成：结构不合法返回声明错误，
//! 任一服务器地址不是 `https://` 返回非 HTTPS 错误。校验覆盖全部声明服务器。

use std::collections::{HashMap, HashSet};

use serde_json::{Map, Value};
use url::Url;

use super::error::BridgeErrorKind;

/// 与 MCP 服务器协商的协议版本。
pub const PROTOCOL_VERSION: &str = "2025-06-18";

/// 一个 `mcp_toolset` 的启用范围配置：`configs[工具名].enabled` 优先，其次 `default_config.enabled`，
/// 都没有按启用；`defer_loading`、`cache_control` 与钉住的 `tools` 清单不生效。
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Toolset {
    pub default_enabled: Option<bool>,
    pub configs: Map<String, Value>,
}

impl Toolset {
    pub fn tool_enabled(&self, tool: &str) -> bool {
        if let Some(enabled) = self
            .configs
            .get(tool)
            .and_then(|config| config.get("enabled"))
            .and_then(Value::as_bool)
        {
            return enabled;
        }
        self.default_enabled.unwrap_or(true)
    }
}

/// 一个声明过的 MCP 服务器及其对应 toolset。
///
/// `authorization_token` 在 `Debug` 输出里脱敏（#352）。
#[derive(Clone, PartialEq, Eq)]
pub struct ServerDecl {
    pub name: String,
    pub url: String,
    pub authorization_token: Option<String>,
    pub toolset: Toolset,
}

impl std::fmt::Debug for ServerDecl {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ServerDecl")
            .field("name", &self.name)
            .field("url", &self.url)
            .field(
                "authorization_token",
                &self.authorization_token.as_ref().map(|_| "<redacted>"),
            )
            .field("toolset", &self.toolset)
            .finish()
    }
}

/// 请求是否带 MCP connector 声明：`mcp_servers` 非空数组，或 `tools` 含 `type: "mcp_toolset"`。
pub fn has_mcp_declaration(request: &Value) -> bool {
    let has_servers = request
        .get("mcp_servers")
        .and_then(Value::as_array)
        .is_some_and(|servers| !servers.is_empty());
    let has_toolset = request
        .get("tools")
        .and_then(Value::as_array)
        .is_some_and(|tools| {
            tools
                .iter()
                .any(|tool| tool.get("type").and_then(Value::as_str) == Some("mcp_toolset"))
        });
    has_servers || has_toolset
}

struct RawServer {
    name: String,
    url: String,
    authorization_token: Option<String>,
}

/// 解析并校验声明。先校验结构（服务器字段、名称唯一、每个服务器恰被一个 toolset 引用），
/// 再校验全部服务器地址必须是 https。
pub fn parse_declaration(request: &Value) -> Result<Vec<ServerDecl>, BridgeErrorKind> {
    let servers = request
        .get("mcp_servers")
        .and_then(Value::as_array)
        .ok_or(BridgeErrorKind::InvalidDeclaration)?;
    if servers.is_empty() {
        return Err(BridgeErrorKind::InvalidDeclaration);
    }
    let mut raw_servers = Vec::with_capacity(servers.len());
    let mut names: HashSet<String> = HashSet::new();
    for server in servers {
        let Some(object) = server.as_object() else {
            return Err(BridgeErrorKind::InvalidDeclaration);
        };
        if object.get("type").and_then(Value::as_str) != Some("url") {
            return Err(BridgeErrorKind::InvalidDeclaration);
        }
        let name = non_empty_str(object.get("name"))
            .ok_or(BridgeErrorKind::InvalidDeclaration)?
            .to_string();
        let url = non_empty_str(object.get("url"))
            .ok_or(BridgeErrorKind::InvalidDeclaration)?
            .to_string();
        if !names.insert(name.clone()) {
            return Err(BridgeErrorKind::InvalidDeclaration);
        }
        let authorization_token = object
            .get("authorization_token")
            .and_then(Value::as_str)
            .filter(|token| !token.is_empty())
            .map(str::to_string);
        raw_servers.push(RawServer {
            name,
            url,
            authorization_token,
        });
    }

    let mut toolsets: HashMap<String, Toolset> = HashMap::new();
    if let Some(tools) = request.get("tools").and_then(Value::as_array) {
        for tool in tools {
            let Some(object) = tool.as_object() else {
                continue;
            };
            if object.get("type").and_then(Value::as_str) != Some("mcp_toolset") {
                continue;
            }
            let server_name = non_empty_str(object.get("mcp_server_name"))
                .ok_or(BridgeErrorKind::InvalidDeclaration)?;
            if !names.contains(server_name) || toolsets.contains_key(server_name) {
                return Err(BridgeErrorKind::InvalidDeclaration);
            }
            let default_enabled = object
                .get("default_config")
                .and_then(Value::as_object)
                .and_then(|config| config.get("enabled"))
                .and_then(Value::as_bool);
            let configs = match object.get("configs") {
                Some(Value::Object(map)) => map.clone(),
                None | Some(Value::Null) => Map::new(),
                Some(_) => return Err(BridgeErrorKind::InvalidDeclaration),
            };
            toolsets.insert(
                server_name.to_string(),
                Toolset {
                    default_enabled,
                    configs,
                },
            );
        }
    }

    let mut decls = Vec::with_capacity(raw_servers.len());
    for raw in raw_servers {
        let Some(toolset) = toolsets.remove(&raw.name) else {
            return Err(BridgeErrorKind::InvalidDeclaration);
        };
        decls.push(ServerDecl {
            name: raw.name,
            url: raw.url,
            authorization_token: raw.authorization_token,
            toolset,
        });
    }
    if !toolsets.is_empty() {
        return Err(BridgeErrorKind::InvalidDeclaration);
    }
    for decl in &decls {
        if !is_https_url(&decl.url) {
            return Err(BridgeErrorKind::NonHttpsUrl);
        }
    }
    Ok(decls)
}

/// 仅允许 `https://`：协议大小写不敏感，端口不改变结论；缺协议、其他协议或解析不出主机都拒绝。
pub fn is_https_url(raw: &str) -> bool {
    let Ok(parsed) = Url::parse(raw) else {
        return false;
    };
    parsed.scheme() == "https" && parsed.host().is_some()
}

fn non_empty_str(value: Option<&Value>) -> Option<&str> {
    value
        .and_then(Value::as_str)
        .filter(|text| !text.is_empty())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn request(servers: Value, tools: Value) -> Value {
        json!({
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
            "mcp_servers": servers,
            "tools": tools
        })
    }

    fn server(name: &str, url: &str) -> Value {
        json!({"type": "url", "name": name, "url": url})
    }

    #[test]
    fn declaration_detection_covers_servers_and_toolsets() {
        assert!(!has_mcp_declaration(&json!({"messages": []})));
        assert!(!has_mcp_declaration(&json!({"mcp_servers": []})));
        assert!(has_mcp_declaration(&request(
            json!([server("s", "https://a.test/mcp")]),
            json!([])
        )));
        assert!(has_mcp_declaration(&json!({
            "mcp_servers": [],
            "tools": [{"type": "mcp_toolset", "mcp_server_name": "s"}]
        })));
        assert!(!has_mcp_declaration(&json!({
            "tools": [{"name": "calc", "input_schema": {"type": "object"}}]
        })));
    }

    #[test]
    fn declaration_parses_valid_servers_and_toolsets() {
        let parsed = parse_declaration(&request(
            json!([
                server("s1", "https://a.test/mcp"),
                {"type": "url", "name": "s2", "url": "HTTPS://B.TEST:443/mcp", "authorization_token": "tok"}
            ]),
            json!([
                {"type": "mcp_toolset", "mcp_server_name": "s1", "default_config": {"enabled": false}, "configs": {"x": {"enabled": true}}},
                {"type": "mcp_toolset", "mcp_server_name": "s2"},
                {"name": "local_calc"}
            ]),
        ))
        .expect("合法声明");
        assert_eq!(parsed.len(), 2);
        assert_eq!(parsed[0].name, "s1");
        assert_eq!(parsed[0].authorization_token, None);
        assert_eq!(parsed[1].authorization_token.as_deref(), Some("tok"));
        assert!(parsed[0].toolset.tool_enabled("x"));
        assert!(!parsed[0].toolset.tool_enabled("y"));
        assert!(parsed[1].toolset.tool_enabled("anything"));
    }

    #[test]
    fn declaration_rejects_invalid_shapes() {
        let cases = [
            request(json!([]), json!([])),
            request(json!({"type": "url"}), json!([])),
            request(
                json!([{"type": "sse", "name": "s", "url": "https://a.test"}]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "s"}]),
            ),
            request(
                json!([{"type": "url", "name": "", "url": "https://a.test"}]),
                json!([{"type": "mcp_toolset", "mcp_server_name": ""}]),
            ),
            request(
                json!([server("s", "")]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "s"}]),
            ),
            request(json!([server("s", "https://a.test")]), json!([])),
            request(
                json!([server("s", "https://a.test")]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "other"}]),
            ),
            request(
                json!([server("s", "https://a.test")]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "s"}, {"type": "mcp_toolset", "mcp_server_name": "s"}]),
            ),
            request(
                json!([server("s", "https://a.test"), server("s", "https://b.test")]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "s"}]),
            ),
            request(
                json!([server("s", "https://a.test")]),
                json!([{"type": "mcp_toolset", "mcp_server_name": "s", "configs": []}]),
            ),
        ];
        for case in cases {
            assert_eq!(
                parse_declaration(&case),
                Err(BridgeErrorKind::InvalidDeclaration)
            );
        }
    }

    #[test]
    fn only_https_urls_are_accepted() {
        for ok in [
            "https://mcp.example.test",
            "https://mcp.example.test/mcp",
            "https://mcp.example.test:443/mcp",
            "HTTPS://MCP.EXAMPLE.TEST/mcp",
            "https://127.0.0.1:8443/mcp",
            "https://[::1]:8443/mcp",
        ] {
            assert!(is_https_url(ok), "应接受: {ok}");
        }
        for bad in [
            "",
            "mcp.example.test/mcp",
            "http://mcp.example.test",
            "http://127.0.0.1:8080",
            "http://[::1]:8080",
            "http://mcp.example.test:443",
            "HTTP://MCP.EXAMPLE.TEST",
            "ftp://mcp.example.test",
            "https://",
        ] {
            assert!(!is_https_url(bad), "应拒绝: {bad}");
        }
        let case = request(
            json!([
                server("ok", "https://a.test"),
                server("plain", "http://b.test")
            ]),
            json!([
                {"type": "mcp_toolset", "mcp_server_name": "ok"},
                {"type": "mcp_toolset", "mcp_server_name": "plain"}
            ]),
        );
        assert_eq!(parse_declaration(&case), Err(BridgeErrorKind::NonHttpsUrl));
    }
}
