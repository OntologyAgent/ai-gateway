//! WP06 T029：Config 不变量在**启动时**校验（子进程黑盒）。
//!
//! 每个失败用例：退出码非零、stderr 只含**变量名**、不含任何传入的密钥值。
//! 阳性对照：合法 env 能启动并通过 /healthz——证明失败用例不是「二进制本身起不来」。
mod common;

use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use common::{gateway_bin, random_token, spawn_gateway};

/// env_clear()：不继承本进程环境，否则继承来的 GATEWAY_TOKEN 会让「缺变量」用例假通过。
///
/// 必须自己加超时：`Command::output()` 在子进程不退出时会永久阻塞——配置校验一旦退化，
/// 用例会挂死而不是失败（自检 3 实测踩到过：去掉 TokensEqual 校验后网关正常启动，
/// `output()` 等了 400s 还没返回）。
fn run_gateway(env: &[(&str, &str)]) -> (bool, String) {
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
                    panic!("网关 10s 内没有退出——它本应启动失败（配置校验可能退化了）");
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => panic!("try_wait 失败: {e}"),
        }
    }
    let out = child.wait_with_output().expect("collect gateway output");
    (
        out.status.success(),
        String::from_utf8_lossy(&out.stderr).into_owned(),
    )
}

#[test]
fn missing_gateway_token_refuses_to_start() {
    let key = random_token();
    let (ok, err) = run_gateway(&[("DEEPSEEK_API_KEY", &key)]);
    assert!(!ok, "缺 GATEWAY_TOKEN 必须拒绝启动");
    assert!(err.contains("GATEWAY_TOKEN"), "stderr 应指出变量名: {err}");
    assert!(!err.contains(&key), "stderr 不得含密钥值");
}

#[test]
fn empty_gateway_token_refuses_to_start() {
    let key = random_token();
    let (ok, err) = run_gateway(&[("GATEWAY_TOKEN", ""), ("DEEPSEEK_API_KEY", &key)]);
    assert!(!ok);
    assert!(err.contains("GATEWAY_TOKEN"), "stderr: {err}");
    assert!(!err.contains(&key));
}

#[test]
fn missing_upstream_key_refuses_to_start() {
    let token = random_token();
    let (ok, err) = run_gateway(&[("GATEWAY_TOKEN", &token)]);
    assert!(!ok);
    assert!(err.contains("DEEPSEEK_API_KEY"), "stderr: {err}");
    assert!(!err.contains(&token));
}

#[test]
fn equal_tokens_refuse_to_start() {
    let same = random_token();
    let (ok, err) = run_gateway(&[("GATEWAY_TOKEN", &same), ("DEEPSEEK_API_KEY", &same)]);
    assert!(!ok, "两把密钥相同必须拒绝启动");
    assert!(err.contains("GATEWAY_TOKEN"), "stderr: {err}");
    assert!(err.contains("DEEPSEEK_API_KEY"), "stderr: {err}");
    assert!(!err.contains(&same), "stderr 不得含密钥值");
}

#[test]
fn invalid_listen_addr_refuses_to_start() {
    let token = random_token();
    let key = random_token();
    let (ok, err) = run_gateway(&[
        ("GATEWAY_LISTEN_ADDR", "not-an-addr"),
        ("GATEWAY_TOKEN", &token),
        ("DEEPSEEK_API_KEY", &key),
    ]);
    assert!(!ok);
    assert!(err.contains("GATEWAY_LISTEN_ADDR"), "stderr: {err}");
    assert!(!err.contains(&token) && !err.contains(&key));
}

#[test]
fn http_upstream_on_public_listen_refuses_to_start() {
    let token = random_token();
    let key = random_token();
    let (ok, err) = run_gateway(&[
        ("GATEWAY_LISTEN_ADDR", "0.0.0.0:0"),
        ("GATEWAY_UPSTREAM_BASE_URL", "http://example.com"),
        ("GATEWAY_TOKEN", &token),
        ("DEEPSEEK_API_KEY", &key),
    ]);
    assert!(!ok, "非 loopback 监听 + http 上游必须拒绝");
    assert!(err.contains("GATEWAY_UPSTREAM_BASE_URL"), "stderr: {err}");
    assert!(!err.contains(&token) && !err.contains(&key));
}

#[test]
fn http_upstream_with_allow_flag_on_public_listen_still_refuses() {
    let token = random_token();
    let key = random_token();
    let (ok, err) = run_gateway(&[
        ("GATEWAY_LISTEN_ADDR", "0.0.0.0:0"),
        ("GATEWAY_UPSTREAM_BASE_URL", "http://example.com"),
        ("GATEWAY_UPSTREAM_ALLOW_HTTP", "1"),
        ("GATEWAY_TOKEN", &token),
        ("DEEPSEEK_API_KEY", &key),
    ]);
    assert!(!ok, "守卫在 Config 层，ALLOW_HTTP 不能绕过非 loopback 监听");
    assert!(err.contains("GATEWAY_UPSTREAM_BASE_URL"), "stderr: {err}");
    assert!(!err.contains(&token) && !err.contains(&key));
}

#[test]
fn non_https_scheme_refuses_to_start() {
    let token = random_token();
    let key = random_token();
    let (ok, err) = run_gateway(&[
        ("GATEWAY_UPSTREAM_BASE_URL", "ftp://x"),
        ("GATEWAY_TOKEN", &token),
        ("DEEPSEEK_API_KEY", &key),
    ]);
    assert!(!ok);
    assert!(err.contains("GATEWAY_UPSTREAM_BASE_URL"), "stderr: {err}");
    assert!(!err.contains(&token) && !err.contains(&key));
}

/// 阳性对照：合法 env 能启动并通过 /healthz。
#[tokio::test]
async fn valid_env_starts_successfully() {
    let gw = spawn_gateway("https://api.deepseek.com/anthropic", &[]).await;
    let resp = reqwest::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .get(format!("{}/healthz", gw.base))
        .send()
        .await
        .unwrap();
    assert_eq!(resp.status(), 200);
}
