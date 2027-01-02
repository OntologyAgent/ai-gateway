//! M3.1 查看模型组选路顺序：GET /admin/routes[?model=…] 交出网关**已加载**的选路表。
//!
//! 契约要点：
//! - 每个模型组的候选接入点按实际尝试的顺序（priority 降序、同优先级 id 升序），组按名字排序；
//! - 只含已加载的行：停用的接入点不在里面；
//! - 「已加载」是关键字：改了库没重载，导出的顺序**不变**；重载之后才跟着变——
//!   界面照它展示，才不会在待重载时把库里的顺序当成网关实际会用的顺序；
//! - 给 model 就只回这一个组，没加载这个模型 → 404 group_not_found；
//! - 与 /admin/snapshot 的 content_hash 一致（同一个快照）；守卫与其它管理接口同族。
mod common;

use common::{
    build_registry_db, chat_client, mock_upstream, random_token, spawn_gateway, RegistrySeed,
    TestGateway,
};
use serde_json::Value;
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use std::path::Path;

async fn get(gw: &TestGateway, token: Option<&str>, path: &str) -> (u16, Value, String) {
    let mut req = chat_client().get(format!("{}{}", gw.base, path));
    if let Some(t) = token {
        req = req.header("authorization", format!("Bearer {t}"));
    }
    let resp = req.send().await.expect("send request");
    let status = resp.status().as_u16();
    let cache_control = resp
        .headers()
        .get("cache-control")
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string();
    let body = resp.json().await.expect("json body");
    (status, body, cache_control)
}

async fn exec_db(path: &Path, sql: &str) {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect_with(SqliteConnectOptions::new().filename(path))
        .await
        .expect("open db");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .expect("run sql");
    pool.close().await;
}

fn ids(body: &Value, model: &str) -> Vec<String> {
    body["groups"]
        .as_array()
        .expect("groups")
        .iter()
        .find(|group| group["model"] == model)
        .unwrap_or_else(|| panic!("{model} 不在选路表里"))["endpoints"]
        .as_array()
        .expect("endpoints")
        .iter()
        .map(|endpoint| endpoint["id"].as_str().unwrap().to_string())
        .collect()
}

fn seeds() -> Vec<RegistrySeed> {
    let mut off = RegistrySeed::chat("off-1", "m-alpha", 99);
    off.enabled = false;
    vec![
        RegistrySeed::chat("d1", "m-alpha", 10),
        RegistrySeed::chat("d2", "m-alpha", 20),
        RegistrySeed::chat("d3", "m-alpha", 20),
        RegistrySeed::chat("d9", "m-beta", 50),
        off,
    ]
}

/// 顺序就是选路器逐个尝试的顺序：priority 降序、同优先级 id 升序；停用的不在里面。
#[tokio::test]
async fn routes_follow_the_loaded_order() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&seeds()).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, body, cache_control) = get(&gw, Some(&admin), "/admin/routes").await;
    assert_eq!(status, 200);
    assert_eq!(cache_control, "no-store");

    let models: Vec<&str> = body["groups"]
        .as_array()
        .unwrap()
        .iter()
        .map(|group| group["model"].as_str().unwrap())
        .collect();
    assert_eq!(models, ["m-alpha", "m-beta"], "模型组按名字排序");
    assert_eq!(
        ids(&body, "m-alpha"),
        ["d2", "d3", "d1"],
        "priority 降序，同优先级 id 升序"
    );
    assert_eq!(ids(&body, "m-beta"), ["d9"]);
    assert!(
        !ids(&body, "m-alpha").contains(&"off-1".to_string()),
        "停用的接入点不在已加载的选路表里"
    );

    let first = &body["groups"][0]["endpoints"][0];
    assert_eq!(first["id"], "d2");
    assert_eq!(first["priority"], 20);
    assert_eq!(first["native_format"], "anthropic_messages");
    assert_eq!(first["upstream_model"], "m-alpha");
    assert_eq!(first["provider"], "Provider One");
    assert!(
        first.get("api_key").is_none() && first.get("base_url").is_none(),
        "只给选路要用的字段"
    );

    // 与快照是同一份：内容哈希一致
    let (_, snapshot, _) = get(&gw, Some(&admin), "/admin/snapshot").await;
    assert_eq!(body["content_hash"], snapshot["content_hash"]);
    assert_eq!(body["loaded_at"], snapshot["loaded_at"]);
}

/// 「已加载」是关键字：改了库没重载，导出的顺序不变；重载之后才跟着变。
#[tokio::test]
async fn routes_change_only_when_the_gateway_reloads() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&[
        RegistrySeed::chat("d1", "m-alpha", 10),
        RegistrySeed::chat("d2", "m-alpha", 20),
    ])
    .await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (_, before, _) = get(&gw, Some(&admin), "/admin/routes").await;
    assert_eq!(ids(&before, "m-alpha"), ["d2", "d1"]);

    // 直接改库，不重载
    exec_db(
        &registry.path,
        "UPDATE endpoints SET priority = 90 WHERE id = 'd1'",
    )
    .await;
    let (_, drifted, _) = get(&gw, Some(&admin), "/admin/routes").await;
    assert_eq!(
        ids(&drifted, "m-alpha"),
        ["d2", "d1"],
        "库改了没重载：网关实际会用的顺序没变"
    );
    let (_, snapshot, _) = get(&gw, Some(&admin), "/admin/snapshot").await;
    assert_eq!(snapshot["in_sync"], false);

    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {admin}"))
        .send()
        .await
        .expect("reload");
    assert_eq!(resp.status().as_u16(), 200);

    let (_, after, _) = get(&gw, Some(&admin), "/admin/routes").await;
    assert_eq!(ids(&after, "m-alpha"), ["d1", "d2"], "重载之后才是新的顺序");
}

/// 给 model 只回一个组；没加载这个模型 → 404；没配登记库 → 404。
#[tokio::test]
async fn routes_filter_by_model_and_reject_unknown() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&seeds()).await;
    let registry_path = registry.path.to_string_lossy().into_owned();
    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;

    let (status, body, _) = get(&gw, Some(&admin), "/admin/routes?model=m-beta").await;
    assert_eq!(status, 200);
    assert_eq!(body["groups"].as_array().unwrap().len(), 1);
    assert_eq!(body["groups"][0]["model"], "m-beta");

    let (status, body, _) = get(&gw, Some(&admin), "/admin/routes?model=ghost").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "group_not_found");

    let bare = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _) = get(&bare, Some(&admin), "/admin/routes").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "registry_not_configured");
}

/// 守卫与其它管理接口同族：没配令牌 → 404；配了但没带或带错 → 401。
#[tokio::test]
async fn routes_require_admin_token() {
    let (_up, base) = mock_upstream().await;
    let registry = build_registry_db(&seeds()).await;
    let registry_path = registry.path.to_string_lossy().into_owned();

    let disabled = spawn_gateway(
        &base,
        &[("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str())],
    )
    .await;
    let (status, body, _) = get(&disabled, Some(&random_token()), "/admin/routes").await;
    assert_eq!(status, 404);
    assert_eq!(body["error"], "admin_surface_disabled");

    let admin = random_token();
    let gw = spawn_gateway(
        &base,
        &[
            ("GATEWAY_REGISTRY_SQLITE_PATH", registry_path.as_str()),
            ("GATEWAY_ADMIN_TOKEN", admin.as_str()),
        ],
    )
    .await;
    let (status, _, _) = get(&gw, None, "/admin/routes").await;
    assert_eq!(status, 401);
    let wrong = random_token();
    let (status, body, _) = get(&gw, Some(&wrong), "/admin/routes").await;
    assert_eq!(status, 401);
    assert_eq!(body["error"]["message"], "invalid admin token");
}

/// M15.1：`/admin/presets` 带出每条 data_sources 的 priority；非空壳模板都要登记来源。
#[tokio::test]
async fn presets_expose_data_sources_with_priority() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _) = get(&gw, Some(&admin), "/admin/presets").await;
    assert_eq!(status, 200);
    let presets = body["presets"].as_array().expect("presets 数组");
    let mut prices = 0;
    for preset in presets {
        let id = preset["preset_id"].as_str().expect("preset_id");
        let sources = preset["data_sources"]
            .as_array()
            .expect("data_sources 数组");
        if id == "custom" {
            continue;
        }
        assert!(!sources.is_empty(), "{id} 未登记 data_sources");
        for source in sources {
            let priority = source["priority"]
                .as_i64()
                .unwrap_or_else(|| panic!("{id}/{} 缺 priority：{source}", source["source_id"]));
            assert!(
                (0..=10000).contains(&priority),
                "{id}/{} priority 越界：{priority}",
                source["source_id"]
            );
            if source["kind"] == "price" {
                prices += 1;
            }
        }
    }
    assert!(prices >= 12, "应有多个官方价格来源：{prices}");
    let dashscope = presets
        .iter()
        .find(|preset| preset["preset_id"] == "dashscope")
        .expect("dashscope 模板");
    let sources = dashscope["data_sources"].as_array().unwrap();
    assert_eq!(
        sources[0]["url"],
        "https://help.aliyun.com/zh/model-studio/model-pricing"
    );
    assert_eq!(sources[0]["kind"], "price");
}

/// #549：`/admin/presets` 返回 15 个内置模板，含相邻的两条 MiniMax 模板
/// （`minimax-cn` 国内版在前、`minimax` 国际版紧随），关键字段与随二进制模板 JSON 一致。
#[tokio::test]
async fn presets_expose_minimax_cn_and_international_names() {
    let (_up, base) = mock_upstream().await;
    let admin = random_token();
    let gw = spawn_gateway(&base, &[("GATEWAY_ADMIN_TOKEN", admin.as_str())]).await;
    let (status, body, _) = get(&gw, Some(&admin), "/admin/presets").await;
    assert_eq!(status, 200);
    let presets = body["presets"].as_array().expect("presets 数组");
    // 15 为 #549 设计定稿契约值（docs/design/549-MiniMax国内版模板.md：14 个既有 + minimax-cn）。
    assert_eq!(presets.len(), 15, "内置模板应为 15 个");
    let ids: Vec<&str> = presets
        .iter()
        .map(|preset| preset["preset_id"].as_str().expect("preset_id"))
        .collect();
    let cn = ids
        .iter()
        .position(|id| *id == "minimax-cn")
        .expect("缺 minimax-cn");
    let intl = ids
        .iter()
        .position(|id| *id == "minimax")
        .expect("缺 minimax");
    assert_eq!(cn + 1, intl, "minimax-cn 紧邻在 minimax 之前：{ids:?}");

    // 接口返回与随二进制模板 JSON 一致（按关键字段对照，避免序列化补齐可选字段空值）。
    let catalog: Value =
        serde_json::from_str(include_str!("../provider-presets.json")).expect("模板 JSON 合法");
    let catalog_presets = catalog["presets"].as_array().expect("catalog presets");
    for id in ["minimax-cn", "minimax"] {
        let from_api = presets
            .iter()
            .find(|preset| preset["preset_id"] == id)
            .unwrap_or_else(|| panic!("接口缺 {id}"));
        let from_json = catalog_presets
            .iter()
            .find(|preset| preset["preset_id"] == id)
            .unwrap_or_else(|| panic!("JSON 缺 {id}"));
        for field in [
            "preset_id",
            "name",
            "family",
            "category",
            "protocols",
            "base_urls",
            "icon_key",
            "brand_color",
            "website",
            "api_key_url",
            "models_url",
            "models_auth",
        ] {
            assert_eq!(
                from_api[field], from_json[field],
                "{id}.{field} 应与模板 JSON 一致"
            );
        }
        // 序列化会给 balance 补默认 `experimental: false`，按语义比较状态与原因。
        assert_eq!(
            from_api["balance"]["status"], from_json["balance"]["status"],
            "{id}.balance.status 应与模板 JSON 一致"
        );
        assert_eq!(
            from_api["balance"]["reason"], from_json["balance"]["reason"],
            "{id}.balance.reason 应与模板 JSON 一致"
        );
        let api_models: Vec<&str> = from_api["default_models"]
            .as_array()
            .expect("default_models")
            .iter()
            .map(|model| model["client"].as_str().expect("client"))
            .collect();
        let json_models: Vec<&str> = from_json["default_models"]
            .as_array()
            .expect("default_models")
            .iter()
            .map(|model| model["client"].as_str().expect("client"))
            .collect();
        assert_eq!(api_models, json_models, "{id} 推荐模型与模板 JSON 一致");
    }

    let cn_preset = presets
        .iter()
        .find(|preset| preset["preset_id"] == "minimax-cn")
        .unwrap();
    assert_eq!(cn_preset["name"], "MiniMax 国内版");
    assert_eq!(
        cn_preset["base_urls"]["openai_chat"],
        "https://api.minimax.cn/v1"
    );
    assert_eq!(
        cn_preset["base_urls"]["anthropic_messages"],
        "https://api.minimax.cn/anthropic"
    );
    assert_eq!(cn_preset["models_url"], "https://api.minimax.cn/v1/models");
    assert_eq!(cn_preset["website"], "https://platform.minimax.cn");
    assert_eq!(cn_preset["api_key_url"], "https://platform.minimax.cn");
    assert_eq!(cn_preset["balance"]["status"], "unsupported");
    assert_eq!(cn_preset["balance"]["reason"], "no_public_api");

    let intl_preset = presets
        .iter()
        .find(|preset| preset["preset_id"] == "minimax")
        .unwrap();
    assert_eq!(intl_preset["name"], "MiniMax 国际版");
    assert_eq!(
        intl_preset["base_urls"]["openai_chat"],
        "https://api.minimax.io/v1"
    );
    assert_eq!(
        intl_preset["models_url"],
        "https://api.minimax.io/v1/models"
    );
    assert_eq!(intl_preset["website"], "https://platform.minimax.io");
    assert_eq!(intl_preset["api_key_url"], "https://platform.minimax.io");
}
