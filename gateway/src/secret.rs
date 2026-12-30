//! 密钥的新类型：`Debug` / `Display` 脱敏，读明文只有 `expose()` 一个入口。
//!
//! 配置、登记库、鉴权、出站头都要拿它，共享定义只有这一份（原则 12）。
//! **不**实现 `Deref` / `AsRef<str>`，避免无意的明文泄露。

use std::fmt;

// ─── SecretString ──────────────────────────────────────────────────────────────

/// 包住密钥的新类型：`Debug` 与 `Display` 都脱敏，且**不**实现 `Deref` / `AsRef<str>`，
/// 避免 `&secret[..]`、`secret.as_ref()` 之类的无意泄露。读明文只有一个入口 `expose()`。
#[derive(Clone)]
pub struct SecretString(String);

impl SecretString {
    pub(crate) fn new(raw: String) -> Self {
        Self(raw)
    }

    /// 登记加载专用构造器：凭证值来自 `credential_ref` 指向的环境变量。
    ///
    /// 生产代码里只有 `registry::Registry::load` 走这里；其余路径仍走
    /// `Config::try_from_env` 的 `read_secret`。
    pub(crate) fn from_env_value(raw: String) -> Self {
        Self(raw)
    }

    /// 测试专用构造器。
    #[cfg(test)]
    pub(crate) fn from_str_for_test(s: &str) -> Self {
        Self(s.to_string())
    }

    /// 唯一的明文读取入口：供 WP03 入口鉴权比较与出站设置 `x-api-key`。
    pub(crate) fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("SecretString(<redacted>)")
    }
}

impl fmt::Display for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<redacted>")
    }
}
