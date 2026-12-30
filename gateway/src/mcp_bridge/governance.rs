//! #352 MCP 桥接安全连接准备：白名单与地址校验、固定解析客户端、凭证选择与熔断放行。
//!
//! 全部校验（来源精确匹配、userinfo、解析全部 IP 与地址分类）都在发起任何 MCP 连接前完成；
//! 客户端禁用环境代理、固定本次解析地址并保持 TLS 主机名校验、不跟随重定向。

use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use url::Url;

use crate::app::AppState;
use crate::circuit::{CircuitBreakers, Permit};
use crate::secret::SecretString;

use super::client::RpcLimits;
use super::declaration::ServerDecl;
use super::error::BridgeErrorKind;
use super::policy::{classify_ip, url_origin, IpClass, McpPolicy, UrlOrigin};

/// 一个已通过全部安全校验的 MCP 服务器运行时（本请求专用）。
pub(crate) struct ServerRuntime {
    pub origin: String,
    pub client: reqwest::Client,
    pub token: Option<SecretString>,
    pub limits: RpcLimits,
    pub circuits: Arc<CircuitBreakers>,
    /// 准备阶段放行的熔断名额：首次发现（或工具调用）消费后归还。
    pub permit: Option<Permit>,
}

/// 校验全部声明服务器并准备运行时。任一服务器不通过即整体拒绝且不建立任何连接。
pub(crate) async fn prepare_servers(
    state: &AppState,
    decls: &[ServerDecl],
) -> Result<(McpPolicy, Vec<ServerRuntime>), BridgeErrorKind> {
    let registry = state.registry_snapshot();
    let policy = registry
        .as_ref()
        .map(|registry| registry.mcp_policy().clone())
        .unwrap_or_default();

    // 1. 静态校验：URL 形状、userinfo 与允许来源精确匹配（全部服务器）。
    let mut origins: Vec<UrlOrigin> = Vec::with_capacity(decls.len());
    for decl in decls {
        let parsed = Url::parse(&decl.url).map_err(|_| BridgeErrorKind::AddressNotAllowed)?;
        let origin = url_origin(&parsed).map_err(|_| BridgeErrorKind::AddressNotAllowed)?;
        if !policy.origin_allowed(&origin.origin) {
            return Err(BridgeErrorKind::AddressNotAllowed);
        }
        origins.push(origin);
    }

    // 2. 熔断放行：在白名单校验之后、域名解析与连接之前。
    let mut permits: Vec<(Arc<CircuitBreakers>, String, Permit)> =
        Vec::with_capacity(origins.len());
    for origin in origins.iter() {
        let breaker = state.mcp_circuits.for_key(&origin.origin);
        let permit = breaker.allow();
        if !permit.allowed {
            return Err(BridgeErrorKind::CircuitOpen);
        }
        permits.push((state.mcp_circuits.clone(), origin.origin.clone(), permit));
    }

    // 3. 解析全部地址并分类；任一非公网或受限地址整体拒绝。
    let mut resolved: Vec<Vec<SocketAddr>> = Vec::with_capacity(origins.len());
    for origin in &origins {
        let addresses = resolve_and_validate(origin).await?;
        resolved.push(addresses);
    }

    // 4. 凭证选择：请求令牌优先；否则按规范化来源取保存凭证，不可用时失败关闭。
    let mut runtimes = Vec::with_capacity(decls.len());
    for (index, (decl, origin)) in decls.iter().zip(origins.iter()).enumerate() {
        let token = match decl
            .authorization_token
            .as_deref()
            .filter(|token| !token.is_empty())
        {
            Some(raw) => Some(SecretString::new(raw.to_string())),
            None => match registry
                .as_ref()
                .and_then(|registry| registry.mcp_credential(&origin.origin))
            {
                Some(credential) => match &credential.token {
                    Some(token) => Some(token.clone()),
                    None => return Err(BridgeErrorKind::CredentialUnavailable),
                },
                None => None,
            },
        };
        let client = build_fixed_client(origin, &resolved[index], policy.request_timeout_ms)?;
        let (circuits, key, permit) = permits.remove(0);
        debug_assert_eq!(key, origin.origin);
        runtimes.push(ServerRuntime {
            origin: origin.origin.clone(),
            client,
            token,
            limits: RpcLimits {
                timeout_ms: policy.request_timeout_ms,
                max_retries: policy.max_retries,
            },
            circuits,
            permit: Some(permit),
        });
    }
    Ok((policy, runtimes))
}

async fn resolve_and_validate(origin: &UrlOrigin) -> Result<Vec<SocketAddr>, BridgeErrorKind> {
    if let Some(ip) = origin.literal_ip {
        return match classify_ip(ip) {
            IpClass::Forbidden => Err(BridgeErrorKind::AddressNotAllowed),
            // 私有与回环字面量只有被白名单显式列出才走到这里；公网字面量放行。
            IpClass::PrivateOrLoopback | IpClass::Public => {
                Ok(vec![SocketAddr::new(ip, origin.port)])
            }
        };
    }
    let lookup = tokio::net::lookup_host((origin.host.as_str(), origin.port))
        .await
        .map_err(|_| BridgeErrorKind::ConnectionFailed)?;
    let addresses: Vec<SocketAddr> = lookup.collect();
    if addresses.is_empty() {
        return Err(BridgeErrorKind::ConnectionFailed);
    }
    for address in &addresses {
        if classify_ip(address.ip()) != IpClass::Public {
            return Err(BridgeErrorKind::AddressNotAllowed);
        }
    }
    Ok(addresses)
}

fn build_fixed_client(
    origin: &UrlOrigin,
    addresses: &[SocketAddr],
    timeout_ms: u64,
) -> Result<reqwest::Client, BridgeErrorKind> {
    let mut builder = reqwest::Client::builder()
        // 禁用环境代理：不继承 HTTP(S)_PROXY，也不走系统代理。
        .no_proxy()
        .no_gzip()
        .no_brotli()
        .no_deflate()
        .no_zstd()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_millis(timeout_ms.max(1)));
    if origin.literal_ip.is_none() {
        // 一次写入全部已校验地址，避免循环 resolve 覆盖只留最后一个。
        builder = builder.resolve_to_addrs(&origin.host, addresses);
    }
    builder
        .build()
        .map_err(|_| BridgeErrorKind::ConnectionFailed)
}
