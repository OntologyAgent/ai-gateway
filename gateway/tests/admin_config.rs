//! M0.5 运行配置项：`GET /admin/config` 列出网关读取的环境变量，每项只报「是否已配置」。
//!
//! 契约要点：
//! - 永不显示值：不是「过滤掉敏感值」，而是条目恰好五个字段（名字、说明、是否必需、是否密钥、
//!   是否已配置），没有任何放值的字段；
//! - 一个不漏：清单本身由 config.rs 的防漂移测试守着（扫源码里出现的变量名）；
//! - 「已配置」= 设置了且不是空白；
//! - 登记引用的凭证变量（`credential_refs`）是数据驱动的名字，单独列，同样只报是否已配置；
//! - 守卫与其它管理接口同族：未配置令牌 → 404，令牌错误 → 401；`cache-control: no-store`。
mod common;

use common::{
    build_key_db, build_registry_db, chat_client, mock_upstream, random_token, spawn_gateway,
    RegistrySeed, TestGateway, CHAT_KEY,
};
use serde_json::{json, Value};

async fn get_config(gw: &TestGateway, token: Option<&str>) -> (u16, Value, String, String) {
    let mut req = chat_client().get(format!("{}/admin/config", gw.base));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send config request");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let raw = resp.text().await.unwrap_or_default();
    let body = serde_json::from_str(&raw).unwrap_or(Value::Null);
    (status, body, cache_control, raw)
}

fn item<'a>(body: &'a Value, name: &str) -> &'a Value {
    body["items"]
        .as_array()
        .expect("items list")
        .iter()
        .find(|item| item["name"] == name)
        .unwrap_or_else(|| panic!("{name} 不在清单里"))
}

/// 清单齐、字段恰好五个、必需项已配置、没设的可选项如实报未配置。
#[tokio::test]
async fn config_lists_every_variable_with_only_a_configured_flag() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, body, cache_control, _) = get_config(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");

    let items = body["items"].as_array().expect("items list");
    assert!(items.len() >= 20, "21 个运行配置项: {}", items.len());
    for entry in items {
        let object = entry.as_object().expect("item is an object");
        let mut keys: Vec<&str> = object.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            ["configured", "description", "name", "required", "secret"],
            "条目只能有这五个字段，多一个放值的字段都不行: {entry}"
        );
        let name = entry["name"].as_str().expect("name");
        assert!(
            name.chars()
                .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == '_'),
            "{name} 不像环境变量名"
        );
        assert!(
            entry["configured"].is_boolean(),
            "{name}: configured 必须是布尔"
        );
    }

    // 必需的两项一定已配置，否则网关起不来
    for name in ["GATEWAY_TOKEN", "DEEPSEEK_API_KEY"] {
        let entry = item(&body, name);
        assert_eq!(entry["required"], true);
        assert_eq!(entry["secret"], true);
        assert_eq!(entry["configured"], true, "{name}");
    }
    // 这次显式设了的
    for name in [
        "GATEWAY_ADMIN_TOKEN",
        "GATEWAY_KEYS_STORE",
        "GATEWAY_KEYS_SQLITE_PATH",
    ] {
        assert_eq!(item(&body, name)["configured"], true, "{name}");
    }
    // 这次没设的：如实报未配置
    for name in [
        "GATEWAY_USAGE_SINK",
        "GATEWAY_USAGE_SQLITE_PATH",
        "GATEWAY_CHAT_DEFAULT_MAX_TOKENS",
    ] {
        assert_eq!(item(&body, name)["configured"], false, "{name} 这次没设");
    }

    // 登记引用的凭证变量：夹具的 provider 指向 DEEPSEEK_API_KEY
    let refs = body["credential_refs"]
        .as_array()
        .expect("credential_refs list");
    assert_eq!(refs.len(), 1, "{refs:?}");
    assert_eq!(refs[0]["name"], "DEEPSEEK_API_KEY");
    assert_eq!(refs[0]["configured"], true);
}

/// 零泄露：响应原文里不能出现任何值——三把令牌、两个库路径、上游地址、监听地址。
#[tokio::test]
async fn config_response_never_carries_a_value() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[RegistrySeed::chat("d1", "m1", 10)]).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let keys = build_key_db(CHAT_KEY, &[], None).await;
    let keys_path = keys.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_KEYS_STORE", "sqlite"),
            ("GATEWAY_KEYS_SQLITE_PATH", keys_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, _, _, raw) = get_config(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    let listen = gw.addr.to_string();
    let port = gw.addr.port().to_string();
    for (what, value) in [
        ("管理令牌", admin.as_str()),
        ("客户端令牌", gw.gateway_token.as_str()),
        ("上游密钥", gw.upstream_key.as_str()),
        ("登记库路径", registry_path.as_str()),
        ("密钥库路径", keys_path.as_str()),
        ("上游地址", base.as_str()),
        ("监听地址", listen.as_str()),
        ("监听端口", port.as_str()),
    ] {
        assert!(
            !raw.contains(value),
            "响应里出现了{what}的值（{value}）——这个接口永不显示值: {raw}"
        );
    }
    // 只报状态，连「像值的东西」都不该有：变量名之外不含等号与路径分隔
    assert!(!raw.contains('='), "响应不该出现赋值形态: {raw}");
    assert!(!raw.contains("/tmp/"), "响应不该带任何路径: {raw}");
}

/// 没有登记库：credential_refs 是空表，清单照样全。
#[tokio::test]
async fn config_without_registry_reports_no_credential_refs() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _, _) = get_config(&gw, Some(&admin)).await;
    assert_eq!(status, 200);
    assert_eq!(body["credential_refs"], json!([]));
    assert_eq!(
        item(&body, "GATEWAY_REGISTRY_SQLITE_PATH")["configured"],
        false
    );
}

/// 守卫与其它管理接口同族：没配令牌 → 404；配了但没带或带错 → 401。
#[tokio::test]
async fn config_requires_admin_token() {
    let (_up, base) = mock_upstream().await;

    let disabled = spawn_gateway(&base, &[]).await;
    let (status, body, _, _) = get_config(&disabled, Some(&random_token())).await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, _, _, _) = get_config(&gw, None).await;
    assert_eq!(status, 401);
    let wrong = random_token();
    let (status, body, _, raw) = get_config(&gw, Some(&wrong)).await;
    assert_eq!(status, 401);
    assert_eq!(body["error"]["message"], "invalid admin token");
    assert!(
        !raw.contains(&admin) && !raw.contains(&wrong),
        "401 不回显令牌"
    );
}

/// AC-3：接口列出的就是网关读取的全部运行配置项，与 config.rs 的 `ENV_ITEMS` 一致，一项不漏。
#[tokio::test]
async fn config_api_lists_every_declared_runtime_item() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _, _) = get_config(&gw, Some(&admin)).await;
    assert_eq!(status, 200);

    for entry in body["items"].as_array().expect("items list") {
        let object = entry.as_object().expect("item is an object");
        let mut keys: Vec<&str> = object.keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(
            keys,
            ["configured", "description", "name", "required", "secret"],
            "条目只能有这五个字段，多一个放值的字段都不行: {entry}"
        );
    }
    let names: Vec<&str> = body["items"]
        .as_array()
        .expect("items list")
        .iter()
        .map(|entry| entry["name"].as_str().expect("name"))
        .collect();
    let expected = [
        "AGW_KEK",
        "AGW_KEK_FILE",
        "DEEPSEEK_API_KEY",
        "GATEWAY_ADMIN_TOKEN",
        "GATEWAY_CHAT_DEFAULT_MAX_TOKENS",
        "GATEWAY_CIRCUIT_FAILURE_THRESHOLD",
        "GATEWAY_CIRCUIT_HALF_OPEN_PERMITS",
        "GATEWAY_CIRCUIT_HALF_OPEN_SUCCESSES",
        "GATEWAY_CIRCUIT_OPEN_COOLDOWN_MS",
        "GATEWAY_CORS_ORIGINS",
        "GATEWAY_KEYS_SQLITE_PATH",
        "GATEWAY_KEYS_STORE",
        "GATEWAY_LISTEN_ADDR",
        "GATEWAY_REGISTRY_SQLITE_PATH",
        "GATEWAY_TOKEN",
        "GATEWAY_UPSTREAM_ALLOW_HTTP",
        "GATEWAY_UPSTREAM_BASE_URL",
        "GATEWAY_UPSTREAM_CONNECT_TIMEOUT_MS",
        "GATEWAY_UPSTREAM_HEADERS_TIMEOUT_MS",
        "GATEWAY_UPSTREAM_MAX_RETRIES",
        "GATEWAY_USAGE_QUEUE_CAPACITY",
        "GATEWAY_USAGE_SINK",
        "GATEWAY_USAGE_SQLITE_PATH",
        "RUST_LOG",
    ];
    assert_eq!(names, expected, "运行配置项清单必须一项不漏且顺序稳定");
}

/// AC-3：更换配置值并重启网关后，对应项的状态随配置变化；前后响应都不出现配置值。
#[tokio::test]
async fn restart_reflects_config_change_without_exposing_value() {
    let (_up, base) = mock_upstream().await;

    let admin_a = random_token();
    let first = spawn_gateway(
        &base,
        &[
            ("GATEWAY_ADMIN_TOKEN", admin_a.as_str()),
            ("GATEWAY_CORS_ORIGINS", ""),
        ],
    )
    .await;
    let (status, body_a, _, raw_a) = get_config(&first, Some(&admin_a)).await;
    assert_eq!(status, 200);
    assert_eq!(
        item(&body_a, "GATEWAY_CORS_ORIGINS")["configured"],
        false,
        "未设置配置项必须是未配置"
    );
    drop(first);

    let origin = "https://config-value-SENTINEL-5c2d.example.test";
    let admin_b = random_token();
    let second = spawn_gateway(
        &base,
        &[
            ("GATEWAY_ADMIN_TOKEN", admin_b.as_str()),
            ("GATEWAY_CORS_ORIGINS", origin),
        ],
    )
    .await;
    let (status, body_b, _, raw_b) = get_config(&second, Some(&admin_b)).await;
    assert_eq!(status, 200);
    assert_eq!(
        item(&body_b, "GATEWAY_CORS_ORIGINS")["configured"],
        true,
        "重启后已设置的配置项必须变为已配置"
    );
    assert!(
        !raw_a.contains(origin) && !raw_b.contains(origin),
        "重启前后响应都不能出现配置值"
    );
    assert!(
        !raw_a.contains(admin_a.as_str()) && !raw_b.contains(admin_b.as_str()),
        "重启前后响应都不能出现管理令牌"
    );

    let items_a = body_a["items"].as_array().expect("items A");
    let items_b = body_b["items"].as_array().expect("items B");
    assert_eq!(items_a.len(), items_b.len());
    for (left, right) in items_a.iter().zip(items_b.iter()) {
        let name = left["name"].as_str().expect("name");
        assert_eq!(name, right["name"].as_str().expect("name"));
        if name != "GATEWAY_CORS_ORIGINS" {
            assert_eq!(
                left["configured"], right["configured"],
                "{name} 的已配置状态不应随重启改变"
            );
        }
    }
}
