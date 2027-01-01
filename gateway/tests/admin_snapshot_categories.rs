//! #186：待重载判断覆盖配置类改动与凭证来源。
//!
//! 通过真实网关子进程 + 完整登记库夹具，覆盖 AC-1 至 AC-4 的网关侧行为：
//! - 七类配置指纹：模型组属性与可见性、配额策略、选路策略、超时重试、熔断阈值、
//!   统计时区、接入点（含凭证来源）；
//! - `changed_categories` 固定顺序、不含配置值与凭证；
//! - 停用接入点、非对话模型、展示/目录/审计字段与设置写法变化不误报；
//! - 原有参与选路字段检测不回退；
//! - 重载后 `in_sync`、两侧哈希、`changed_categories` 与 `loaded_at` 更新。
mod common;

use common::{
    build_full_registry_db, build_registry_db, chat_client, random_token, spawn_gateway,
    RegistrySeed, TempDb, TestGateway,
};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::path::Path;

const UPSTREAM: &str = "http://127.0.0.1:9";

async fn get_snapshot(gw: &TestGateway, token: &str) -> (u16, Value) {
    let resp = chat_client()
        .get(format!("{}/admin/snapshot", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send snapshot request");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("snapshot body is json");
    (status, body)
}

async fn post_reload(gw: &TestGateway, token: &str) -> (u16, Value) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .send()
        .await
        .expect("send reload request");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("reload body is json");
    (status, body)
}

/// 清空全部启用接入点/接入方后确认重载：与 #188 约定，确认请求体带
/// `confirm_empty_endpoints: true`。当前分支网关忽略请求体仍返回 200；
/// #188 合并后不带确认会返回 409，带确认才按成功返回 200。
async fn post_reload_confirm_empty(gw: &TestGateway, token: &str) -> (u16, Value) {
    let resp = chat_client()
        .post(format!("{}/admin/reload", gw.base))
        .header("authorization", format!("Bearer {token}"))
        .header("content-type", "application/json")
        .body(r#"{"confirm_empty_endpoints":true}"#)
        .send()
        .await
        .expect("send confirmed reload request");
    let status = resp.status().as_u16();
    let body: Value = resp.json().await.expect("reload body is json");
    (status, body)
}

async fn exec_db(path: &Path, sql: &str) {
    use sqlx::sqlite::SqliteConnectOptions;
    let pool = sqlx::SqlitePool::connect_with(
        SqliteConnectOptions::new()
            .filename(path)
            .create_if_missing(false),
    )
    .await
    .expect("open fixture db for write");
    sqlx::query(sqlx::AssertSqlSafe(sql))
        .execute(&pool)
        .await
        .unwrap_or_else(|error| panic!("execute fixture sql failed: {error}\n{sql}"));
    pool.close().await;
}

fn sql_quote(raw: &str) -> String {
    format!("'{}'", raw.replace('\'', "''"))
}

async fn spawn_with(db: &TempDb, admin: &str, extra: &[(&str, &str)]) -> TestGateway {
    let path = db.path.to_string_lossy().into_owned();
    let mut env = vec![
        ("GATEWAY_REGISTRY_SQLITE_PATH", path.as_str()),
        ("GATEWAY_ADMIN_TOKEN", admin),
    ];
    env.extend_from_slice(extra);
    spawn_gateway(UPSTREAM, &env).await
}

fn categories(body: &Value) -> Vec<String> {
    let Some(array) = body.get("changed_categories").and_then(Value::as_array) else {
        panic!("snapshot 缺少 changed_categories 数组: {body}");
    };
    array
        .iter()
        .map(|item| {
            item.as_str()
                .unwrap_or_else(|| panic!("changed_categories 元素必须是字符串: {body}"))
                .to_string()
        })
        .collect()
}

fn assert_synced(body: &Value) {
    assert_eq!(body["in_sync"], true, "应已同步: {body}");
    assert_eq!(
        body["content_hash"], body["db_content_hash"],
        "已同步时两侧哈希必须一致: {body}"
    );
    assert!(
        categories(body).is_empty(),
        "已同步时 changed_categories 必须为空: {body}"
    );
}

fn assert_pending(body: &Value, expected: &[&str]) {
    assert_eq!(body["in_sync"], false, "应待重载: {body}");
    assert_ne!(
        body["content_hash"], body["db_content_hash"],
        "待重载时两侧哈希必须不同: {body}"
    );
    let got = categories(body);
    let want: Vec<String> = expected.iter().map(|key| key.to_string()).collect();
    assert_eq!(got, want, "changed_categories 不符: {body}");
}

async fn assert_still_synced_after(gw: &TestGateway, admin: &str) {
    let (_, body) = get_snapshot(gw, admin).await;
    assert_synced(&body);
}

async fn assert_pending_then_reload(gw: &TestGateway, admin: &str, expected: &[&str]) {
    let (status, body) = get_snapshot(gw, admin).await;
    assert_eq!(status, 200, "{body}");
    assert_pending(&body, expected);
    let (status, reloaded) = post_reload(gw, admin).await;
    assert_eq!(status, 200, "重载应成功: {reloaded}");
    assert_still_synced_after(gw, admin).await;
}

async fn set_setting(db: &TempDb, key: &str, value: &str) {
    exec_db(
        &db.path,
        &format!(
            "INSERT INTO settings (key, value) VALUES ({}, {}) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            sql_quote(key),
            sql_quote(value)
        ),
    )
    .await;
}

async fn delete_setting(db: &TempDb, key: &str) {
    exec_db(
        &db.path,
        &format!("DELETE FROM settings WHERE key = {}", sql_quote(key)),
    )
    .await;
}

fn top_kek() -> ([u8; 32], String) {
    let mut key = [0_u8; 32];
    for (index, byte) in key.iter_mut().enumerate() {
        *byte = index as u8;
    }
    let hex = key.iter().map(|byte| format!("{byte:02x}")).collect();
    (key, hex)
}

/// 与 secret_box::seal 相同格式：24 字节 nonce 在前 + XChaCha20-Poly1305 密文，十六进制。
fn seal_for_test(key: &[u8; 32], nonce: [u8; 24], plaintext: &str) -> String {
    use chacha20poly1305::aead::{Aead, KeyInit};
    use chacha20poly1305::{Key, XChaCha20Poly1305, XNonce};

    let cipher = XChaCha20Poly1305::new(Key::from_slice(key));
    let sealed = cipher
        .encrypt(XNonce::from_slice(&nonce), plaintext.as_bytes())
        .expect("seal test credential");
    let mut out = nonce.to_vec();
    out.extend_from_slice(&sealed);
    out.iter().map(|byte| format!("{byte:02x}")).collect()
}

fn sha256_hex(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

// ─── AC-1：七类配置指纹与 changed_categories ───────────────────────────────

/// 模型组属性逐项变化与可见组织集合变化都要触发 model_groups；
/// 空 id 行与没有对应模型组的可见行按加载口径忽略，可见组织与插入顺序无关。
#[tokio::test]
async fn model_group_attributes_and_visibility_flag_model_groups() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        "INSERT INTO model_groups (id, display_name, description, published, default_context_window, default_max_output_tokens, sort_strategy, sort_order) VALUES ('g', 'Display', 'Desc', 1, 1000, 100, 'priority', 1)",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_synced(&body);

    for mutation in [
        "UPDATE model_groups SET display_name = 'Display 2' WHERE id = 'g'",
        "UPDATE model_groups SET description = 'Desc 2' WHERE id = 'g'",
        "UPDATE model_groups SET published = 0 WHERE id = 'g'",
        "UPDATE model_groups SET default_context_window = 2048 WHERE id = 'g'",
        "UPDATE model_groups SET default_max_output_tokens = 256 WHERE id = 'g'",
        "UPDATE model_groups SET sort_strategy = 'cost' WHERE id = 'g'",
        "UPDATE model_groups SET sort_order = 2 WHERE id = 'g'",
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('g', 'org-a')",
    ] {
        exec_db(&db.path, mutation).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["model_groups"]);
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "重载应成功: {reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }

    // 加第二个可见组织 → 待重载；同一集合换插入顺序仍已同步。
    exec_db(
        &db.path,
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('g', 'org-b')",
    )
    .await;
    assert_pending_then_reload(&gw, &admin, &["model_groups"]).await;
    exec_db(
        &db.path,
        "DELETE FROM model_group_visibility WHERE model_group_id = 'g'",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('g', 'org-b'), ('g', 'org-a')",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;

    // 空 id 模型组与没有对应模型组的可见行按加载口径忽略。
    exec_db(
        &db.path,
        "INSERT INTO model_groups (id, display_name, published, sort_strategy) VALUES ('', 'Ignored', 1, 'priority')",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO model_group_visibility (model_group_id, org_id) VALUES ('missing-group', 'org-a')",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;
}

/// 配额策略各参与字段变化都要触发 quotas；reason 与审计列不计入，空 scope 行忽略。
#[tokio::test]
async fn quota_policies_flag_quotas_and_ignore_reason_and_audit_columns() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason, updated_by, updated_at) VALUES ('team', 'tm1', 'month', 1000, 100, 10, 5, 500, 2, 'soft', 'alert', 'initial', 'u1', '2026-12-29T00:00:00Z')",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_synced(&body);

    for mutation in [
        "UPDATE quota_policies SET period = 'day' WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET max_amount_micros = 2000 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET max_tokens = 200 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET max_requests = 20 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET rpm = 6 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET tpm = 600 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET concurrency = 3 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET limit_mode = 'hard' WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET overage_action = 'reject' WHERE scope_kind = 'team' AND scope_id = 'tm1'",
        "UPDATE quota_policies SET max_tokens = NULL WHERE scope_kind = 'team' AND scope_id = 'tm1'",
    ] {
        exec_db(&db.path, mutation).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["quotas"]);
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "重载应成功: {reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }

    // 只改 reason 与审计列：不误报。
    exec_db(
        &db.path,
        "UPDATE quota_policies SET reason = 'edited reason', updated_by = 'u2', updated_at = '2026-12-29T01:00:00Z' WHERE scope_kind = 'team' AND scope_id = 'tm1'",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;

    // 空 scope_kind / scope_id 行按加载口径忽略。
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, limit_mode, overage_action) VALUES ('', 'org-empty', 'month', 'soft', 'alert'), ('team', '', 'month', 'soft', 'alert')",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;
}

/// 选路策略按加载器解析结果比较：未知键、键序、空白与非法 JSON 不误报；有效字段变化触发 routing。
#[tokio::test]
async fn routing_policy_flags_routing_and_ignores_json_spelling() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    // 默认写法的合法 JSON、重排键序与未知键、非法 JSON 都解析成同一默认策略。
    for raw in [
        "{}",
        r#"{ "allow_cross_provider" : true, "unknown": 1, "failover_enabled": true, "candidate_order": [] }"#,
        "not json",
        "{",
    ] {
        set_setting(&db, "routing.policy", raw).await;
        assert_still_synced_after(&gw, &admin).await;
    }

    for (raw, after_reload) in [
        (r#"{"failover_enabled":false}"#, true),
        (
            r#"{"failover_enabled":false,"allow_cross_provider":false}"#,
            true,
        ),
        (r#"{"candidate_order":["a","b"]}"#, true),
        (r#"{"candidate_order":["b","a"]}"#, true),
        (
            r#"{ "candidate_order" : ["b","a"], "unknown": "x" }"#,
            false,
        ),
    ] {
        set_setting(&db, "routing.policy", raw).await;
        if after_reload {
            let (_, body) = get_snapshot(&gw, &admin).await;
            assert_pending(&body, &["routing"]);
            let (status, reloaded) = post_reload(&gw, &admin).await;
            assert_eq!(status, 200, "{reloaded}");
            assert_still_synced_after(&gw, &admin).await;
        } else {
            assert_still_synced_after(&gw, &admin).await;
        }
    }
}

/// candidate_order 元素里的 0x1F、换行与空串走长度前缀编码，字段拆分不碰撞。
#[tokio::test]
async fn routing_candidate_order_uses_length_prefix_for_free_text() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    async fn set_order(db: &TempDb, order: &[&str]) {
        let raw = serde_json::json!({ "candidate_order": order }).to_string();
        set_setting(db, "routing.policy", &raw).await;
    }

    for order in [
        &["a\u{1f}b", "c"][..],
        &["a", "b\u{1f}c"][..],
        &["row1\nrow2", "tail"][..],
        &["row1", "row2\ntail"][..],
        &[][..],
        &[""][..],
    ] {
        set_order(&db, order).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["routing"]);
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "{reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }
}

/// 超时重试设置：Some 与 None 分开编码；{}、null、显式默认与自定义值的语义。
#[tokio::test]
async fn timing_policy_flags_timing_with_some_and_none_semantics() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    // 缺键是无有效设置；{} 是有效设置，覆盖环境变量 → 变成待重载。
    set_setting(&db, "upstream.timing", "{}").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["timing"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // {} 与显式默认字段、空白/未知键、加载器忽略的 0 值互改不误报。
    for raw in [
        r#"{"connect_timeout_ms":5000,"headers_timeout_ms":60000,"max_retries":1}"#,
        r#"{ "max_retries" : 1, "unknown": true, "connect_timeout_ms": 5000, "headers_timeout_ms": 60000 }"#,
        r#"{"connect_timeout_ms":0,"headers_timeout_ms":0}"#,
    ] {
        set_setting(&db, "upstream.timing", raw).await;
        assert_still_synced_after(&gw, &admin).await;
    }

    // 有效设置改非法 JSON → None，与已加载的 Some 不同。
    set_setting(&db, "upstream.timing", "{").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["timing"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // 非法 JSON 之间、与删键之间都是 None：互改不误报。
    set_setting(&db, "upstream.timing", "not json").await;
    assert_still_synced_after(&gw, &admin).await;
    delete_setting(&db, "upstream.timing").await;
    assert_still_synced_after(&gw, &admin).await;

    // null 是合法 JSON，属于 Some（默认值），与缺键不同；与 {} 相同。
    set_setting(&db, "upstream.timing", "null").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["timing"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;
    set_setting(&db, "upstream.timing", "{}").await;
    assert_still_synced_after(&gw, &admin).await;

    // 有效值逐项变化触发 timing。
    for raw in [
        r#"{"connect_timeout_ms":1234}"#,
        r#"{"connect_timeout_ms":1234,"headers_timeout_ms":3000}"#,
        r#"{"connect_timeout_ms":1234,"headers_timeout_ms":3000,"max_retries":2}"#,
    ] {
        set_setting(&db, "upstream.timing", raw).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["timing"]);
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "{reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }
    set_setting(
        &db,
        "upstream.timing",
        r#"{ "max_retries" : 2, "unknown": 1, "connect_timeout_ms": 1234, "headers_timeout_ms": 3000 }"#,
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;
}

/// 熔断阈值设置：与 timing 同样的 Some/None 语义，默认值与忽略值归一化。
#[tokio::test]
async fn circuit_policy_flags_circuit_with_some_and_none_semantics() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    set_setting(&db, "circuit.policy", "{}").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["circuit"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    for raw in [
        r#"{"failure_threshold":5,"open_cooldown_ms":30000,"half_open_successes":2,"half_open_permits":1}"#,
        r#"{ "half_open_permits" : 1, "unknown": 1, "failure_threshold": 5, "open_cooldown_ms": 30000, "half_open_successes": 2 }"#,
        r#"{"failure_threshold":0,"half_open_successes":0,"half_open_permits":0}"#,
    ] {
        set_setting(&db, "circuit.policy", raw).await;
        assert_still_synced_after(&gw, &admin).await;
    }

    set_setting(&db, "circuit.policy", "{").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["circuit"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    set_setting(&db, "circuit.policy", "not json").await;
    assert_still_synced_after(&gw, &admin).await;
    delete_setting(&db, "circuit.policy").await;
    assert_still_synced_after(&gw, &admin).await;

    set_setting(&db, "circuit.policy", "null").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["circuit"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;
    set_setting(&db, "circuit.policy", "{}").await;
    assert_still_synced_after(&gw, &admin).await;

    for raw in [
        r#"{"failure_threshold":7}"#,
        r#"{"failure_threshold":7,"open_cooldown_ms":45000}"#,
        r#"{"failure_threshold":7,"open_cooldown_ms":45000,"half_open_successes":3}"#,
        r#"{"failure_threshold":7,"open_cooldown_ms":45000,"half_open_successes":3,"half_open_permits":4}"#,
    ] {
        set_setting(&db, "circuit.policy", raw).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["circuit"]);
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "{reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }
    set_setting(
        &db,
        "circuit.policy",
        r#"{ "failure_threshold" : 7, "unknown": "ignored", "open_cooldown_ms": 45000, "half_open_successes": 3, "half_open_permits": 4 }"#,
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;
}

/// 统计时区按解析后的偏移分钟数比较：等价写法与不可解析值不误报，偏移变化触发 usage_timezone。
#[tokio::test]
async fn usage_timezone_flags_usage_timezone_and_normalizes_offsets() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    for raw in ["UTC", "+00:00", "UTC+00:00", "Asia/Shanghai", ""] {
        set_setting(&db, "usage.day_offset", raw).await;
        assert_still_synced_after(&gw, &admin).await;
    }

    set_setting(&db, "usage.day_offset", "+08:00").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["usage_timezone"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // 等价写法 UTC+08:00 与 +08:00 同值。
    set_setting(&db, "usage.day_offset", "UTC+08:00").await;
    assert_still_synced_after(&gw, &admin).await;

    set_setting(&db, "usage.day_offset", "-05:30").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["usage_timezone"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    set_setting(&db, "usage.day_offset", "UTC").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["usage_timezone"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    delete_setting(&db, "usage.day_offset").await;
    assert_still_synced_after(&gw, &admin).await;
}

/// 长度前缀编码：含 0x1F、换行、空串与多字节文本的不同字段拆分不得得到同一哈希。
#[tokio::test]
async fn free_text_fields_use_length_prefix_encoding_without_collisions() {
    async fn hash_of(display_name: &str, description: &str) -> String {
        let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
        exec_db(
            &db.path,
            &format!(
                "INSERT INTO model_groups (id, display_name, description, published, sort_strategy) VALUES ('g', {}, {}, 1, 'priority')",
                sql_quote(display_name),
                sql_quote(description)
            ),
        )
        .await;
        let admin = random_token();
        let gw = spawn_with(&db, &admin, &[]).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        body["content_hash"]
            .as_str()
            .expect("content_hash")
            .to_string()
    }

    // 0x1F 撞字段边界。
    let left = hash_of("a\u{1f}b", "c").await;
    let right = hash_of("a", "b\u{1f}c").await;
    assert_ne!(left, right, "0x1F 不能把字段边界拆出同一序列化");

    // 空串 + 0x1F + 多字节字符。
    let left = hash_of("你\u{1f}好", "").await;
    let right = hash_of("你", "好\u{1f}").await;
    assert_ne!(left, right, "空串与多字节字符必须带 UTF-8 字节长度前缀");

    // 换行在自由文本里。
    let left = hash_of("row1\nrow2", "tail").await;
    let right = hash_of("row1", "row2\ntail").await;
    assert_ne!(left, right, "换行不能把字段边界拆出同一序列化");
}

/// 凭证来源：stored 归一化（大小写不敏感）、非 stored 归一化为空、密文只写摘要；
/// 响应不出现明文、密文与摘要本身。
#[tokio::test]
async fn stored_credential_source_changes_flag_endpoints_without_leaking_secrets() {
    const SECRET_ONE: &str = "sk-186-secret-one-0123456789abcdef";
    const SECRET_TWO: &str = "sk-186-secret-two-fedcba9876543210";
    let (key, kek) = top_kek();
    let sealed_one = seal_for_test(&key, [1_u8; 24], SECRET_ONE);
    let sealed_two = seal_for_test(&key, [2_u8; 24], SECRET_TWO);

    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[("AGW_KEK", kek.as_str())]).await;
    assert_still_synced_after(&gw, &admin).await;

    // 环境变量改 stored：endpoints 类别变化。
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = {}, credential_fingerprint = 'FP-MARKER-186', credential_hint = 'sk-…cdef' WHERE id = 'p1'",
            sql_quote(&sealed_one)
        ),
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let raw = body.to_string();
    assert!(!raw.contains(&sealed_one), "响应不得含密文原文: {raw}");
    assert!(!raw.contains(SECRET_ONE), "响应不得含明文密钥: {raw}");
    assert!(
        !raw.contains(&sha256_hex(&sealed_one)),
        "响应不得含密文摘要: {raw}"
    );
    assert!(!raw.contains("FP-MARKER-186"), "响应不得含展示指纹: {raw}");
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // mode 大小写不敏感：Stored 与 stored 同值。
    exec_db(
        &db.path,
        "UPDATE providers SET credential_mode = 'StOrEd' WHERE id = 'p1'",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;

    // stored 改回环境变量（非 stored 归一化为空）：触发 endpoints。
    exec_db(
        &db.path,
        "UPDATE providers SET credential_mode = 'env' WHERE id = 'p1'",
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // 非 stored 模式下 mode 写 NULL 或其它值都归一化为空。
    exec_db(
        &db.path,
        "UPDATE providers SET credential_mode = NULL WHERE id = 'p1'",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;

    // 再切回 stored，并直接改密文：密文摘要变化触发 endpoints。
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&sealed_one)
        ),
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&sealed_two)
        ),
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let raw = body.to_string();
    assert!(!raw.contains(&sealed_two), "响应不得含新密文: {raw}");
    assert!(!raw.contains(SECRET_TWO), "响应不得含新明文: {raw}");
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // credential_hint / credential_fingerprint 只作展示，不计入。
    exec_db(
        &db.path,
        "UPDATE providers SET credential_hint = 'sk-…5678', credential_fingerprint = 'changed-fp' WHERE id = 'p1'",
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;
}

/// stored 密文按去掉首尾空白后的值取摘要：包裹空白与原文同值不误报，
/// 全空白、空串与 NULL 都归一化为空摘要。
#[tokio::test]
async fn stored_credential_ciphertext_trims_whitespace_in_fingerprint() {
    const SECRET: &str = "sk-186-whitespace-0123456789abcdef";
    let (key, kek) = top_kek();
    let sealed = seal_for_test(&key, [5_u8; 24], SECRET);
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&sealed)
        ),
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[("AGW_KEK", kek.as_str())]).await;
    assert_still_synced_after(&gw, &admin).await;

    // 首尾空白包裹同一密文：按去空白后的密文取摘要，不误报。
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&format!(" \n{sealed}\t "))
        ),
    )
    .await;
    assert_still_synced_after(&gw, &admin).await;

    // 全是空白：去掉首尾空白后为空，按无密文摘要处理并触发 endpoints。
    exec_db(
        &db.path,
        "UPDATE providers SET credential_ciphertext = '  \n\t ' WHERE id = 'p1'",
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let raw = body.to_string();
    assert!(!raw.contains(&sealed), "响应不得含密文原文: {raw}");
    assert!(!raw.contains(SECRET), "响应不得含明文密钥: {raw}");
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;

    // 空白、空串与 NULL 都归一化为空摘要：互改不误报。
    for sql in [
        "UPDATE providers SET credential_ciphertext = '' WHERE id = 'p1'",
        "UPDATE providers SET credential_ciphertext = NULL WHERE id = 'p1'",
    ] {
        exec_db(&db.path, sql).await;
        assert_still_synced_after(&gw, &admin).await;
    }

    // 重新写入有效密文：触发 endpoints，重载后恢复已同步。
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&sealed)
        ),
    )
    .await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;
}

/// 管理面换密钥后自动重载失败：库已改但重载失败保留旧快照，仍待重载且只报类别，不泄露凭证。
#[tokio::test]
async fn failed_reload_after_credential_change_stays_pending_and_hides_secrets() {
    const SECRET_ONE: &str = "sk-186-reload-old-0123456789abcdef";
    const SECRET_TWO: &str = "sk-186-reload-new-fedcba9876543210";
    let (key, kek) = top_kek();
    let sealed_one = seal_for_test(&key, [3_u8; 24], SECRET_ONE);
    let sealed_two = seal_for_test(&key, [4_u8; 24], SECRET_TWO);

    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_mode = 'stored', credential_ciphertext = {} WHERE id = 'p1'",
            sql_quote(&sealed_one)
        ),
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[("AGW_KEK", kek.as_str())]).await;
    let (_, before) = get_snapshot(&gw, &admin).await;
    assert_synced(&before);
    let loaded_hash = before["content_hash"].as_str().expect("hash").to_string();

    // 换密钥写入库，同时另一条启用接入点地址不合法，自动重载会失败并保留旧快照。
    exec_db(
        &db.path,
        &format!(
            "UPDATE providers SET credential_ciphertext = {}, credential_fingerprint = 'new-fp' WHERE id = 'p1'",
            sql_quote(&sealed_two)
        ),
    )
    .await;
    exec_db(
        &db.path,
        "UPDATE endpoints SET base_url = 'http://example.com/v1' WHERE id = 'd1'",
    )
    .await;

    let (status, failed) = post_reload(&gw, &admin).await;
    assert_eq!(status, 500, "重载应失败: {failed}");
    assert_eq!(failed["error"], "registry_reload_failed");
    assert_eq!(
        failed["kept_content_hash"].as_str(),
        Some(loaded_hash.as_str())
    );
    assert!(
        failed.get("changed_categories").is_none(),
        "重载响应不新增 changed_categories 字段: {failed}"
    );
    let failed_raw = failed.to_string();
    assert!(
        !failed_raw.contains(&sealed_two),
        "失败体不得含密文: {failed_raw}"
    );
    assert!(
        !failed_raw.contains(SECRET_TWO),
        "失败体不得含明文: {failed_raw}"
    );

    let (_, pending) = get_snapshot(&gw, &admin).await;
    assert_pending(&pending, &["endpoints"]);
    assert_eq!(
        pending["content_hash"].as_str(),
        Some(loaded_hash.as_str()),
        "重载失败必须保留旧加载哈希: {pending}"
    );
    let pending_raw = pending.to_string();
    assert!(
        !pending_raw.contains(&sealed_two),
        "响应不得含密文: {pending_raw}"
    );
    assert!(
        !pending_raw.contains(&sealed_one),
        "响应不得含旧密文: {pending_raw}"
    );
    assert!(
        !pending_raw.contains(SECRET_TWO),
        "响应不得含新明文: {pending_raw}"
    );
    assert!(
        !pending_raw.contains(SECRET_ONE),
        "响应不得含旧明文: {pending_raw}"
    );

    // 修好地址后重载成功，回到已同步。
    exec_db(
        &db.path,
        "UPDATE endpoints SET base_url = 'http://127.0.0.1:9' WHERE id = 'd1'",
    )
    .await;
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "重载应成功: {reloaded}");
    assert_still_synced_after(&gw, &admin).await;
}

// ─── AC-3：不参与生效的改动不误报 ────────────────────────────────────────

/// 停用接入点、非对话模型、接入点/接入方展示与目录列、凭证展示列都不进指纹。
#[tokio::test]
async fn disabled_non_chat_and_display_fields_do_not_flag_pending() {
    let mut disabled = RegistrySeed::chat("d2", "g", 5);
    disabled.enabled = false;
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10), disabled]).await;
    exec_db(
        &db.path,
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('embed-1', 'p1', 'g-embed', 'openai_chat', 'embed-v1', 'http://127.0.0.1:9', 'embedding', 1, 1)",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    for mutation in [
        // 新增、修改停用接入点。
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('d3', 'p1', 'g', 'anthropic_messages', 'g', 'https://example.test/v1', 'chat', 99, 0)",
        "UPDATE endpoints SET priority = 88, base_url = 'https://example.test/v2', model_name = 'g-other' WHERE id = 'd2'",
        // 接入方展示与目录列、凭证展示列。
        "UPDATE providers SET logo = 'logo-2', logo_color = '#123456', type = 'openai', website = 'https://example.test', api_key_url = 'https://example.test/key', sort_order = 9 WHERE id = 'p1'",
        "UPDATE providers SET credential_hint = 'sk-…abcd', credential_fingerprint = 'fp-display' WHERE id = 'p1'",
        // 接入点展示列。
        "UPDATE endpoints SET input_modalities = '[\"text\",\"image\"]', effort_levels = '[\"low\",\"high\"]', effort_default = 'high', system_prompt_update = 'leading-only', tool_update = 'addition-only' WHERE id = 'd1'",
        // 非对话模型新增与修改。
        "INSERT INTO endpoints (id, provider_id, model_name, native_format, upstream_model, base_url, model_kind, priority, enabled) VALUES ('embed-2', 'p1', 'g-embed', 'openai_chat', 'embed-v2', 'http://127.0.0.1:9', 'embedding', 2, 1)",
        "UPDATE endpoints SET upstream_model = 'embed-v2-new', priority = 5, base_url = 'https://embed.example.test' WHERE id = 'embed-1'",
    ] {
        exec_db(&db.path, mutation).await;
        assert_still_synced_after(&gw, &admin).await;
    }
}

// ─── AC-4：原有参与选路字段检测不回退 ────────────────────────────────────

/// 启用接入点与接入方中参与选路的字段变化仍触发 endpoints，并保持条数口径。
#[tokio::test]
async fn routing_participating_fields_flag_endpoints_without_regression() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    for mutation in [
        "UPDATE endpoints SET priority = 30 WHERE id = 'd1'",
        "UPDATE endpoints SET base_url = 'https://example.test/v1' WHERE id = 'd1'",
        "UPDATE endpoints SET model_name = 'g2' WHERE id = 'd1'",
        "UPDATE endpoints SET upstream_model = 'upstream-2' WHERE id = 'd1'",
        "UPDATE endpoints SET native_format = 'openai_chat' WHERE id = 'd1'",
        "UPDATE endpoints SET model_version = 'v2' WHERE id = 'd1'",
        "UPDATE endpoints SET context_window = 4096 WHERE id = 'd1'",
        "UPDATE endpoints SET max_output_tokens = 1024 WHERE id = 'd1'",
        "UPDATE providers SET name = 'Provider Renamed' WHERE id = 'p1'",
        "UPDATE providers SET credential_ref = 'OTHER_API_KEY' WHERE id = 'p1'",
    ] {
        exec_db(&db.path, mutation).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_pending(&body, &["endpoints"]);
        assert_eq!(body["endpoint_count"], body["db_endpoint_count"], "{body}");
        let (status, reloaded) = post_reload(&gw, &admin).await;
        assert_eq!(status, 200, "{reloaded}");
        assert_still_synced_after(&gw, &admin).await;
    }

    // 启用状态变化：接入点停用与接入方停用都改变参与选路的行集合。
    exec_db(&db.path, "UPDATE endpoints SET enabled = 0 WHERE id = 'd1'").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    assert_eq!(body["endpoint_count"], 1);
    assert_eq!(body["db_endpoint_count"], 0);
    let (status, reloaded) = post_reload_confirm_empty(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    let (_, synced) = get_snapshot(&gw, &admin).await;
    assert_synced(&synced);
    assert_eq!(synced["endpoint_count"], 0);
    assert_eq!(synced["db_endpoint_count"], 0);
    exec_db(&db.path, "UPDATE endpoints SET enabled = 1 WHERE id = 'd1'").await;
    assert_pending_then_reload(&gw, &admin, &["endpoints"]).await;

    exec_db(&db.path, "UPDATE providers SET enabled = 0 WHERE id = 'p1'").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints"]);
    assert_eq!(body["db_endpoint_count"], 0);
    let (status, reloaded) = post_reload_confirm_empty(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_still_synced_after(&gw, &admin).await;
}

/// changed_categories 固定顺序、只含类别键，响应不回显配置值。
#[tokio::test]
async fn changed_categories_use_fixed_order_and_never_echo_values() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    exec_db(
        &db.path,
        "UPDATE endpoints SET priority = 77 WHERE id = 'd1'",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO model_groups (id, display_name, description, published, sort_strategy) VALUES ('g', 'AGW-MARKER-DISPLAY', 'AGW-MARKER-DESC', 1, 'priority')",
    )
    .await;
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, max_tokens, reason, updated_by, updated_at) VALUES ('team', 'tm1', 987654321, 'AGW-MARKER-REASON', 'u1', 't1')",
    )
    .await;
    set_setting(
        &db,
        "routing.policy",
        r#"{"candidate_order":["AGW-MARKER-ORDER"]}"#,
    )
    .await;
    set_setting(&db, "upstream.timing", r#"{"connect_timeout_ms":777777}"#).await;
    set_setting(&db, "circuit.policy", "{}").await;
    set_setting(&db, "usage.day_offset", "+08:00").await;

    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(
        &body,
        &[
            "endpoints",
            "model_groups",
            "quotas",
            "routing",
            "timing",
            "circuit",
            "usage_timezone",
        ],
    );
    assert_eq!(
        body["endpoint_count"], body["db_endpoint_count"],
        "配置类改动不改变参与选路的行数: {body}"
    );
    let raw = body.to_string();
    for marker in [
        "AGW-MARKER-DISPLAY",
        "AGW-MARKER-DESC",
        "AGW-MARKER-REASON",
        "AGW-MARKER-ORDER",
    ] {
        assert!(!raw.contains(marker), "响应不得回显配置值 {marker}: {raw}");
    }

    // 子集仍按固定顺序排列。
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    exec_db(
        &db.path,
        "UPDATE endpoints SET priority = 78 WHERE id = 'd1'",
    )
    .await;
    set_setting(&db, "circuit.policy", r#"{"failure_threshold":9}"#).await;
    set_setting(&db, "usage.day_offset", "+09:00").await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_pending(&body, &["endpoints", "circuit", "usage_timezone"]);
}

/// 探测失败时 changed_categories 为空数组，不假装同步。
#[tokio::test]
async fn probe_failure_returns_empty_changed_categories() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    assert_still_synced_after(&gw, &admin).await;

    exec_db(&db.path, "DROP TABLE endpoints").await;
    let (status, body) = get_snapshot(&gw, &admin).await;
    assert_eq!(status, 200, "{body}");
    assert_eq!(body["in_sync"], false, "{body}");
    assert!(body["db_error"].is_string(), "{body}");
    assert!(body["db_content_hash"].is_null(), "{body}");
    assert!(
        categories(&body).is_empty(),
        "库探测失败时 changed_categories 必须为空: {body}"
    );
}

/// 老库缺可选表与凭证列仍可加载并与探测一致，changed_categories 为空数组。
#[tokio::test]
async fn old_database_without_optional_tables_and_columns_stays_synced() {
    let db = build_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, body) = get_snapshot(&gw, &admin).await;
    assert_synced(&body);
    assert_eq!(body["endpoint_count"], 1);
    assert_eq!(body["db_endpoint_count"], 1);
}

// ─── AC-2：重载后恢复已同步 ────────────────────────────────────────────────

/// 配置类改动待重载时重载：成功提示数据齐全、两侧一致、类别清空、加载时间更新。
#[tokio::test]
async fn reload_restores_in_sync_clears_categories_and_updates_loaded_at() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, max_tokens) VALUES ('team', 'tm1', 100)",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, before) = get_snapshot(&gw, &admin).await;
    assert_synced(&before);
    let loaded_at = before["loaded_at"].as_str().expect("loaded_at").to_string();
    let endpoint_count = before["endpoint_count"].clone();

    exec_db(
        &db.path,
        "UPDATE quota_policies SET max_tokens = 200 WHERE scope_kind = 'team' AND scope_id = 'tm1'",
    )
    .await;
    let (_, pending) = get_snapshot(&gw, &admin).await;
    assert_pending(&pending, &["quotas"]);

    tokio::time::sleep(std::time::Duration::from_millis(1100)).await;
    let (status, reloaded) = post_reload(&gw, &admin).await;
    assert_eq!(status, 200, "{reloaded}");
    assert_eq!(reloaded["reloaded"], true, "{reloaded}");
    assert_eq!(
        reloaded["content_hash"].as_str().map(str::len),
        Some(64),
        "{reloaded}"
    );
    assert!(
        reloaded.get("changed_categories").is_none(),
        "重载响应保持原形状，不新增字段: {reloaded}"
    );
    let reloaded_at = reloaded["loaded_at"]
        .as_str()
        .expect("reload loaded_at")
        .to_string();
    assert_ne!(reloaded_at, loaded_at, "重载后加载时间必须更新");

    let (_, after) = get_snapshot(&gw, &admin).await;
    assert_synced(&after);
    assert_eq!(after["loaded_at"], reloaded["loaded_at"]);
    assert_eq!(after["content_hash"], reloaded["content_hash"]);
    assert_eq!(after["endpoint_count"], endpoint_count);
}

/// #140 共享配额契约：组织层与密钥层配额移出快照与指纹，变化不报待重载；其他作用域仍报 quotas。
#[tokio::test]
async fn org_and_key_quota_changes_do_not_flag_quotas_or_change_fingerprint() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason) VALUES \
         ('org', 'o1', 'month', 1000, 100, 10, 5, 500, 2, 'soft', 'alert', '组织预算'), \
         ('key', 'k1', 'month', 2000, 200, 20, 6, 600, 3, 'hard', 'reject', '密钥预算')",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, before) = get_snapshot(&gw, &admin).await;
    assert_synced(&before);
    let baseline_hash = before["content_hash"].clone();

    for mutation in [
        "UPDATE quota_policies SET period = 'day' WHERE scope_kind = 'org' AND scope_id = 'o1'",
        "UPDATE quota_policies SET max_amount_micros = 999999 WHERE scope_kind = 'org' AND scope_id = 'o1'",
        "UPDATE quota_policies SET limit_mode = 'hard', overage_action = 'reject' WHERE scope_kind = 'key' AND scope_id = 'k1'",
        "UPDATE quota_policies SET max_tokens = NULL WHERE scope_kind = 'key' AND scope_id = 'k1'",
        "DELETE FROM quota_policies WHERE scope_kind = 'key' AND scope_id = 'k1'",
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES ('org', 'o2', 'total', 0, 'hard', 'reject', '新增组织配额')",
    ] {
        exec_db(&db.path, mutation).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_synced(&body);
        assert_eq!(
            body["content_hash"], baseline_hash,
            "组织/密钥配额变化不得改变快照内容哈希: {mutation}: {body}"
        );
    }

    // 其他作用域仍进入快照与指纹：团队配额变化报 quotas
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES ('team', 'tm1', 'month', 5, 'hard', 'reject', '团队配额')",
    )
    .await;
    let (_, pending) = get_snapshot(&gw, &admin).await;
    assert_pending(&pending, &["quotas"]);
    // 未重载前已加载快照哈希不变；team 配额变化体现在数据库侧哈希（db_content_hash）。
    assert_eq!(
        pending["content_hash"], baseline_hash,
        "未重载前 content_hash 应保持已加载快照哈希: {pending}"
    );
    assert_ne!(
        pending["db_content_hash"], baseline_hash,
        "team 配额变化应改变 db_content_hash: {pending}"
    );
}

/// #485：团队成员预算移出快照与指纹，变化不报待重载也不改变内容哈希；团队配额仍报 quotas。
#[tokio::test]
async fn team_member_quota_changes_do_not_flag_quotas_or_change_fingerprint_485() {
    let db = build_full_registry_db(&[RegistrySeed::chat("d1", "g", 10)]).await;
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_amount_micros, max_tokens, max_requests, rpm, tpm, concurrency, limit_mode, overage_action, reason) VALUES \
         ('team_member', 'tm1:u1', 'month', 20000000, 500000, 200, 50, 500, 5, 'hard', 'reject', '团队成员预算')",
    )
    .await;
    let admin = random_token();
    let gw = spawn_with(&db, &admin, &[]).await;
    let (_, before) = get_snapshot(&gw, &admin).await;
    assert_synced(&before);
    let baseline_hash = before["content_hash"].clone();

    for mutation in [
        "UPDATE quota_policies SET period = 'day' WHERE scope_kind = 'team_member' AND scope_id = 'tm1:u1'",
        "UPDATE quota_policies SET max_amount_micros = 999999 WHERE scope_kind = 'team_member' AND scope_id = 'tm1:u1'",
        "UPDATE quota_policies SET limit_mode = 'soft', overage_action = 'alert' WHERE scope_kind = 'team_member' AND scope_id = 'tm1:u1'",
        "UPDATE quota_policies SET max_requests = NULL WHERE scope_kind = 'team_member' AND scope_id = 'tm1:u1'",
        "DELETE FROM quota_policies WHERE scope_kind = 'team_member' AND scope_id = 'tm1:u1'",
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES ('team_member', 'tm1:u2', 'total', 0, 'hard', 'reject', '新增团队成员预算')",
    ] {
        exec_db(&db.path, mutation).await;
        let (_, body) = get_snapshot(&gw, &admin).await;
        assert_synced(&body);
        assert_eq!(
            body["content_hash"], baseline_hash,
            "团队成员预算变化不得改变快照内容哈希或报待重载: {mutation}: {body}"
        );
    }

    // 对照：团队层配额变化仍进入快照与指纹并报 quotas。
    exec_db(
        &db.path,
        "INSERT INTO quota_policies (scope_kind, scope_id, period, max_requests, limit_mode, overage_action, reason) VALUES ('team', 'tm1', 'month', 5, 'hard', 'reject', '团队配额')",
    )
    .await;
    let (_, pending) = get_snapshot(&gw, &admin).await;
    assert_pending(&pending, &["quotas"]);
    assert_eq!(
        pending["content_hash"], baseline_hash,
        "未重载前 content_hash 应保持已加载快照哈希: {pending}"
    );
    assert_ne!(
        pending["db_content_hash"], baseline_hash,
        "团队配额变化应改变 db_content_hash: {pending}"
    );
}
