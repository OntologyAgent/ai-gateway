//! 议题 #312 AC-2 / AC-3：启动配置错误拒绝启动且不泄露值；合法配置可启动并探活。
//!
//! 错误样本以子进程黑盒启动网关（`env_clear` 避免继承宿主环境造成假通过），
//! 核对退出码 2、标准错误只含配置项名称与原因、不含任何标记值或地址；
//! 合法配置用 HTTPS 上游与回环 HTTP 上游各验证一次 `/healthz`。

mod common;

use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{gateway_bin, random_token, spawn_gateway};

struct StartupResult {
    exit_code: Option<i32>,
    stderr: String,
}

/// 启动网关并等待它退出；配置错误样本应很快退出。超时视为「未拒绝启动」。
fn run_gateway_until_exit(env: &[(&str, &str)]) -> StartupResult {
    let mut child = Command::new(gateway_bin())
        .env_clear()
        .env("PATH", std::env::var("PATH").unwrap_or_default())
        .envs(env.iter().copied())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn gateway binary");

    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    panic!("网关 10s 内没有退出——它本应拒绝启动；env={env:?}");
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => panic!("try_wait 失败: {e}"),
        }
    }
    let out = child.wait_with_output().expect("collect gateway output");
    StartupResult {
        exit_code: out.status.code(),
        stderr: String::from_utf8_lossy(&out.stderr).into_owned(),
    }
}

fn assert_refused(env: &[(&str, &str)], variable_names: &[&str], forbidden: &[&str]) {
    let result = run_gateway_until_exit(env);
    assert_eq!(
        result.exit_code,
        Some(2),
        "配置错误必须以退出码 2 拒绝启动；stderr={}",
        result.stderr
    );
    for name in variable_names {
        assert!(
            result.stderr.contains(name),
            "stderr 应指出配置项 {name}；实际 stderr={}",
            result.stderr
        );
    }
    for value in forbidden {
        assert!(
            !result.stderr.contains(value),
            "stderr 不得回显值 {value}；实际 stderr={}",
            result.stderr
        );
    }
}

/// 逐类启动错误配置：退出码 2，只报配置项名称，不回显令牌、密钥或地址值。
#[test]
fn config_errors_exit_with_code_2_and_name_only() {
    let token = format!("client-token-{}", random_token());
    let key = format!("upstream-key-{}", random_token());
    let secret_marker = format!("secret-value-{}", random_token());

    assert_refused(
        &[("DEEPSEEK_API_KEY", key.as_str())],
        &["GATEWAY_TOKEN"],
        &[&key],
    );
    assert_refused(
        &[("GATEWAY_TOKEN", ""), ("DEEPSEEK_API_KEY", key.as_str())],
        &["GATEWAY_TOKEN"],
        &[&key],
    );
    assert_refused(
        &[("GATEWAY_TOKEN", token.as_str())],
        &["DEEPSEEK_API_KEY"],
        &[&token],
    );
    assert_refused(
        &[("GATEWAY_TOKEN", token.as_str()), ("DEEPSEEK_API_KEY", "")],
        &["DEEPSEEK_API_KEY"],
        &[&token],
    );
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", token.as_str()),
        ],
        &["GATEWAY_TOKEN", "DEEPSEEK_API_KEY"],
        &[&token],
    );
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
            ("GATEWAY_ADMIN_TOKEN", token.as_str()),
        ],
        &["GATEWAY_ADMIN_TOKEN", "GATEWAY_TOKEN"],
        &[&token, &key],
    );

    let bad_listen = format!("not-an-addr-{secret_marker}");
    assert_refused(
        &[
            ("GATEWAY_LISTEN_ADDR", bad_listen.as_str()),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_LISTEN_ADDR"],
        &[&secret_marker, &token, &key],
    );

    let bad_url_host = format!("{secret_marker}.example.com");
    let bad_http_upstream = format!("http://{bad_url_host}");
    // 公网监听配明文 HTTP 上游：有开关、无开关都必须拒绝。
    assert_refused(
        &[
            ("GATEWAY_LISTEN_ADDR", "0.0.0.0:0"),
            ("GATEWAY_UPSTREAM_BASE_URL", bad_http_upstream.as_str()),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&bad_url_host, &token, &key],
    );
    assert_refused(
        &[
            ("GATEWAY_LISTEN_ADDR", "0.0.0.0:0"),
            ("GATEWAY_UPSTREAM_BASE_URL", bad_http_upstream.as_str()),
            ("GATEWAY_UPSTREAM_ALLOW_HTTP", "1"),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&bad_url_host, &token, &key],
    );
    // 回环监听但未开允许开关：http 上游同样拒绝。
    assert_refused(
        &[
            ("GATEWAY_LISTEN_ADDR", "127.0.0.1:0"),
            ("GATEWAY_UPSTREAM_BASE_URL", bad_http_upstream.as_str()),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&bad_url_host, &token, &key],
    );

    let bad_scheme = format!("ftp://{bad_url_host}");
    assert_refused(
        &[
            ("GATEWAY_UPSTREAM_BASE_URL", bad_scheme.as_str()),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&bad_url_host, &token, &key],
    );
    assert_refused(
        &[
            ("GATEWAY_UPSTREAM_BASE_URL", "https://"),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&token, &key],
    );
    assert_refused(
        &[
            ("GATEWAY_UPSTREAM_BASE_URL", "api.deepseek.com/anthropic"),
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
        ],
        &["GATEWAY_UPSTREAM_BASE_URL"],
        &[&token, &key],
    );

    let bad_number = format!("not-a-number-{secret_marker}");
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
            ("GATEWAY_CHAT_DEFAULT_MAX_TOKENS", bad_number.as_str()),
        ],
        &["GATEWAY_CHAT_DEFAULT_MAX_TOKENS"],
        &[&secret_marker, &token, &key],
    );
    let bad_choice = format!("mysql-{secret_marker}");
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
            ("GATEWAY_KEYS_STORE", bad_choice.as_str()),
        ],
        &["GATEWAY_KEYS_STORE"],
        &[&secret_marker, &token, &key],
    );
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
            ("GATEWAY_USAGE_SINK", bad_choice.as_str()),
        ],
        &["GATEWAY_USAGE_SINK"],
        &[&secret_marker, &token, &key],
    );
    let bad_origin = format!("bad-origin-{secret_marker}");
    assert_refused(
        &[
            ("GATEWAY_TOKEN", token.as_str()),
            ("DEEPSEEK_API_KEY", key.as_str()),
            ("GATEWAY_CORS_ORIGINS", bad_origin.as_str()),
        ],
        &["GATEWAY_CORS_ORIGINS"],
        &[&secret_marker, &token, &key],
    );
}

/// 回环监听 + `GATEWAY_UPSTREAM_ALLOW_HTTP=1` 时，明文 HTTP 上游主机本身也必须是回环地址。
#[test]
fn loopback_listen_http_upstream_requires_loopback_host() {
    let token = format!("client-token-{}", random_token());
    let key = format!("upstream-key-{}", random_token());
    let host_marker = format!("upstream-host-{}", random_token());

    let bad_hosts = [
        format!("{host_marker}.example.com"),
        "example.com".to_string(),
        "10.0.0.1".to_string(),
        "localhost.evil.com".to_string(),
        "0.0.0.0".to_string(),
        "[2001:db8::1]".to_string(),
    ];

    for host in &bad_hosts {
        let upstream = format!("http://{host}:8080");
        for allow_http in [Some("1"), None] {
            let mut env = vec![
                ("GATEWAY_LISTEN_ADDR", "127.0.0.1:0"),
                ("GATEWAY_UPSTREAM_BASE_URL", upstream.as_str()),
                ("GATEWAY_TOKEN", token.as_str()),
                ("DEEPSEEK_API_KEY", key.as_str()),
            ];
            if let Some(flag) = allow_http {
                env.push(("GATEWAY_UPSTREAM_ALLOW_HTTP", flag));
            }
            let forbidden = [
                host.as_str(),
                host_marker.as_str(),
                token.as_str(),
                key.as_str(),
            ];
            assert_refused(&env, &["GATEWAY_UPSTREAM_BASE_URL"], &forbidden);
        }
    }
}

/// AC-3：满足校验的 HTTPS 上游配置能启动并保持运行，`/healthz` 返回 200 ok / no-store。
#[tokio::test]
async fn valid_https_config_starts_and_healthz_reports_ok_no_store() {
    let mut gw = spawn_gateway("https://api.deepseek.com/anthropic", &[]).await;
    let resp = reqwest::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .expect("GET /healthz");
    assert_eq!(resp.status(), 200);
    assert_eq!(
        resp.headers()
            .get("cache-control")
            .and_then(|v| v.to_str().ok()),
        Some("no-store")
    );
    assert_eq!(
        resp.headers()
            .get("content-type")
            .and_then(|v| v.to_str().ok()),
        Some("text/plain")
    );
    assert!(resp.headers().get("x-request-id").is_none());
    assert_eq!(resp.bytes().await.expect("healthz body").as_ref(), b"ok");
    assert!(
        gw.child.try_wait().expect("try_wait").is_none(),
        "网关进程应保持运行"
    );
}

/// AC-3 回归：回环监听 + 允许开关 + 回环 HTTP 上游的本地联调配置仍可启动。
#[tokio::test]
async fn loopback_listen_with_allow_http_and_loopback_upstream_still_starts() {
    for upstream in ["http://127.0.0.1:9", "http://localhost:9", "http://[::1]:9"] {
        let gw = spawn_gateway(upstream, &[]).await;
        let resp = reqwest::Client::builder()
            .no_proxy()
            .build()
            .unwrap()
            .get(format!("{}/healthz", gw.base))
            .send()
            .await
            .expect("GET /healthz");
        assert_eq!(resp.status(), 200, "upstream={upstream}");
        assert_eq!(
            resp.headers()
                .get("cache-control")
                .and_then(|v| v.to_str().ok()),
            Some("no-store"),
            "upstream={upstream}"
        );
        assert_eq!(
            resp.bytes().await.expect("healthz body").as_ref(),
            b"ok",
            "upstream={upstream}"
        );
    }
}
