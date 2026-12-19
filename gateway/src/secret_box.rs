//! 上游密钥的信封加密（M2.1）：库里只存密文，解开要一把总钥匙（KEK）。
//!
//! - 算法：XChaCha20-Poly1305（24 字节随机 nonce，拼在密文前面）；
//! - 总钥匙：`AGW_KEK`（64 位十六进制）优先，其次 `AGW_KEK_FILE` 指向的文件（十六进制或 32 字节原始值）；
//! - 指纹：`sha256(明文)` 的前 12 位十六进制，审计只记它，不记明文；
//! - 掩码：`sk-…3f9a` 这种，只给界面看。

use std::fs;

use chacha20poly1305::aead::{Aead, KeyInit};
use chacha20poly1305::{XChaCha20Poly1305, XNonce};
use sha2::{Digest, Sha256};

/// 总钥匙的环境变量名。防漂移测试会扫源码，两个名字都必须在 `config::ENV_ITEMS` 里登记。
pub const KEK_ENV: &str = "AGW_KEK";
pub const KEK_FILE_ENV: &str = "AGW_KEK_FILE";

const NONCE_LEN: usize = 24;
const KEY_LEN: usize = 32;

#[derive(Debug)]
pub enum SecretBoxError {
    /// 两个环境变量都没配，而库里存在密文。
    MissingKey,
    /// 钥匙形状不对（不是 32 字节、也不是 64 位十六进制）。
    BadKey(String),
    /// 读钥匙文件失败。
    Io(String),
    /// 加密失败（几乎只可能是 nonce 取不到）。
    Seal(String),
    /// 解密失败：钥匙不对、密文被改过、或格式不对。
    Open,
}

impl std::fmt::Display for SecretBoxError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::MissingKey => write!(
                f,
                "没有总钥匙：设 {KEK_ENV}（64 位十六进制）或 {KEK_FILE_ENV}（指向钥匙文件）"
            ),
            Self::BadKey(detail) => write!(f, "总钥匙形状不对：{detail}"),
            Self::Io(detail) => write!(f, "读钥匙文件失败：{detail}"),
            Self::Seal(detail) => write!(f, "加密失败：{detail}"),
            Self::Open => write!(f, "解不开密文：钥匙不对或密文被改过"),
        }
    }
}

impl std::error::Error for SecretBoxError {}

/// 一把总钥匙的封装。构造一次，进程里复用。
pub struct SecretBox {
    cipher: XChaCha20Poly1305,
}

impl SecretBox {
    /// 从环境变量读：`AGW_KEK` 优先，其次 `AGW_KEK_FILE`。
    pub fn from_env() -> Result<Self, SecretBoxError> {
        if let Ok(raw) = std::env::var(KEK_ENV) {
            let trimmed = raw.trim();
            if !trimmed.is_empty() {
                return Self::from_key_text(trimmed);
            }
        }
        if let Ok(path) = std::env::var(KEK_FILE_ENV) {
            let path = path.trim();
            if !path.is_empty() {
                let bytes =
                    fs::read(path).map_err(|error| SecretBoxError::Io(error.to_string()))?;
                return Self::from_key_bytes(&bytes);
            }
        }
        Err(SecretBoxError::MissingKey)
    }

    /// 从文本钥匙构造：64 位十六进制。
    pub fn from_key_text(text: &str) -> Result<Self, SecretBoxError> {
        let bytes = decode_hex(text.trim())
            .ok_or_else(|| SecretBoxError::BadKey("要 64 位十六进制（32 字节）".into()))?;
        Self::from_key_bytes(&bytes)
    }

    /// 从原始钥匙构造：32 字节；文件里的末尾空白先去掉。
    pub fn from_key_bytes(raw: &[u8]) -> Result<Self, SecretBoxError> {
        let trimmed_len = raw
            .iter()
            .rposition(|byte| !byte.is_ascii_whitespace())
            .map(|index| index + 1)
            .unwrap_or(0);
        let body = &raw[..trimmed_len];
        let key: [u8; KEY_LEN] = if body.len() == KEY_LEN {
            body.try_into()
                .map_err(|_| SecretBoxError::BadKey("长度不是 32 字节".into()))?
        } else if let Some(bytes) = decode_hex(std::str::from_utf8(body).unwrap_or("")) {
            bytes
                .try_into()
                .map_err(|_| SecretBoxError::BadKey("十六进制解出来不是 32 字节".into()))?
        } else {
            return Err(SecretBoxError::BadKey(
                "文件里要么是 32 字节原始钥匙，要么是 64 位十六进制".into(),
            ));
        };
        let cipher = XChaCha20Poly1305::new((&key).into());
        Ok(Self { cipher })
    }

    /// 加密：返回十六进制（nonce 在前 24 字节，密文在后）。
    pub fn seal(&self, plaintext: &str) -> Result<String, SecretBoxError> {
        let nonce = random_nonce().map_err(SecretBoxError::Seal)?;
        let sealed = self
            .cipher
            .encrypt(XNonce::from_slice(&nonce), plaintext.as_bytes())
            .map_err(|_| SecretBoxError::Seal("加密器拒绝这段明文".into()))?;
        let mut out = Vec::with_capacity(NONCE_LEN + sealed.len());
        out.extend_from_slice(&nonce);
        out.extend_from_slice(&sealed);
        Ok(encode_hex(&out))
    }

    /// 解密：输入是 `seal` 的输出。
    pub fn open(&self, sealed_hex: &str) -> Result<String, SecretBoxError> {
        let bytes = decode_hex(sealed_hex.trim()).ok_or(SecretBoxError::Open)?;
        if bytes.len() <= NONCE_LEN {
            return Err(SecretBoxError::Open);
        }
        let (nonce, body) = bytes.split_at(NONCE_LEN);
        let plaintext = self
            .cipher
            .decrypt(XNonce::from_slice(nonce), body)
            .map_err(|_| SecretBoxError::Open)?;
        String::from_utf8(plaintext).map_err(|_| SecretBoxError::Open)
    }
}

/// 明文的指纹：`sha256` 前 12 位十六进制。审计与「换没换钥」只看它。
pub fn fingerprint(plaintext: &str) -> String {
    let digest = Sha256::digest(plaintext.as_bytes());
    encode_hex(&digest)[..12].to_string()
}

/// 界面用的掩码：`sk-…3f9a`；太短的密钥整个隐去。
pub fn hint(plaintext: &str) -> String {
    let chars: Vec<char> = plaintext.chars().collect();
    if chars.len() <= 12 {
        return "…".to_string();
    }
    let head: String = chars[..4].iter().collect();
    let tail: String = chars[chars.len() - 4..].iter().collect();
    format!("{head}…{tail}")
}

fn random_nonce() -> Result<[u8; NONCE_LEN], String> {
    use std::io::Read;
    let mut bytes = [0_u8; NONCE_LEN];
    let mut file = fs::File::open("/dev/urandom").map_err(|error| error.to_string())?;
    file.read_exact(&mut bytes)
        .map_err(|error| error.to_string())?;
    Ok(bytes)
}

fn encode_hex(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        out.push_str(&format!("{byte:02x}"));
    }
    out
}

fn decode_hex(text: &str) -> Option<Vec<u8>> {
    if text.is_empty() || !text.len().is_multiple_of(2) {
        return None;
    }
    let mut out = Vec::with_capacity(text.len() / 2);
    for chunk in text.as_bytes().chunks(2) {
        let pair = std::str::from_utf8(chunk).ok()?;
        out.push(u8::from_str_radix(pair, 16).ok()?);
    }
    Some(out)
}
#[cfg(test)]
mod tests {
    use super::*;

    fn key_of(byte: u8) -> SecretBox {
        SecretBox::from_key_bytes(&[byte; KEY_LEN]).expect("32 字节钥匙")
    }

    #[test]
    fn roundtrip_and_tamper_detection() {
        let secrets = key_of(7);
        let plain = "sk-live-abcdefghijklmnop";
        let sealed = secrets.seal(plain).expect("加密");
        assert_ne!(sealed, plain);
        assert_eq!(secrets.open(&sealed).expect("解密"), plain);
        assert!(key_of(8).open(&sealed).is_err(), "换把钥匙解不开");
        let mut tampered = sealed.clone();
        let last = tampered.pop().expect("非空");
        tampered.push_str(if last.to_string() == "0" { "1" } else { "0" });
        assert!(secrets.open(&tampered).is_err(), "改一个字符就解不开");
    }

    #[test]
    fn nonce_is_random_per_call() {
        let secrets = key_of(3);
        let first = secrets.seal("same").expect("加密");
        let second = secrets.seal("same").expect("加密");
        assert_ne!(first, second, "同一明文两次加密不该相同");
    }

    #[test]
    fn key_text_must_be_hex_32_bytes() {
        assert!(SecretBox::from_key_text(&"ab".repeat(32)).is_ok());
        assert!(SecretBox::from_key_text("not-a-key").is_err());
        assert!(SecretBox::from_key_text(&"ab".repeat(31)).is_err());
        let mut raw = vec![65_u8; KEY_LEN];
        raw.push(b'\n');
        assert!(
            SecretBox::from_key_bytes(&raw).is_ok(),
            "文件里的换行要忽略"
        );
        assert!(SecretBox::from_key_bytes(format!("{}\n", "cd".repeat(32)).as_bytes()).is_ok());
    }

    #[test]
    fn fingerprint_and_hint_never_leak_the_secret() {
        let secret = "sk-live-abcdefghijklmnop";
        let print = fingerprint(secret);
        assert_eq!(print.len(), 12);
        assert!(!print.contains("sk-live"));
        assert_eq!(fingerprint(secret), print, "同一明文指纹稳定");
        assert_ne!(fingerprint("sk-other-abcdefghijklmnop"), print);
        assert_eq!(hint(secret), "sk-l…mnop");
        assert_eq!(hint("short"), "…");
    }
}
