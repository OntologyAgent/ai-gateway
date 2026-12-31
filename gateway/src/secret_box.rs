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

    /// 从文本钥匙构造：64 位十六进制。只裁剪解码前的装饰性空白；
    /// 解码出的 32 字节是密钥数据，末字节为 ASCII 空白也不得再裁。
    pub fn from_key_text(text: &str) -> Result<Self, SecretBoxError> {
        let bytes = decode_hex(text.trim())
            .ok_or_else(|| SecretBoxError::BadKey("要 64 位十六进制（32 字节）".into()))?;
        if bytes.len() != KEY_LEN {
            return Err(SecretBoxError::BadKey(format!(
                "长度不是 32 字节（{} 字节）",
                bytes.len()
            )));
        }
        let key = bytes
            .try_into()
            .map_err(|_| SecretBoxError::BadKey("长度不是 32 字节".into()))?;
        Ok(Self::from_key(key))
    }

    /// 从钥匙文件内容构造：先去掉文件末尾的装饰性空白（如换行），剩下的要么是
    /// 32 字节原始钥匙，要么是 64 位十六进制文本。原始二进制 32 字节的末字节空白
    /// 与文件尾随空白不可区分，按去尾空白处理。
    pub fn from_key_bytes(raw: &[u8]) -> Result<Self, SecretBoxError> {
        let trimmed_len = raw
            .iter()
            .rposition(|byte| !byte.is_ascii_whitespace())
            .map(|index| index + 1)
            .unwrap_or(0);
        let body = &raw[..trimmed_len];
        if body.len() == KEY_LEN {
            let key = body
                .try_into()
                .map_err(|_| SecretBoxError::BadKey("长度不是 32 字节".into()))?;
            return Ok(Self::from_key(key));
        }
        let Some(bytes) = decode_hex(std::str::from_utf8(body).unwrap_or("")) else {
            return Err(SecretBoxError::BadKey(
                "文件里要么是 32 字节原始钥匙，要么是 64 位十六进制".into(),
            ));
        };
        let key = bytes
            .try_into()
            .map_err(|_| SecretBoxError::BadKey("十六进制解出来不是 32 字节".into()))?;
        Ok(Self::from_key(key))
    }

    fn from_key(key: [u8; KEY_LEN]) -> Self {
        let cipher = XChaCha20Poly1305::new((&key).into());
        Self { cipher }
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

    // ─── #438：总钥匙末字节为 ASCII 空白时不得被裁剪成 31 字节 ───────────────

    const WS_LAST_BYTES: [u8; 6] = [0x20, 0x09, 0x0a, 0x0d, 0x0b, 0x0c];

    /// 只记末字节类别名称，不记录字节值或密钥片段。
    fn ws_label(last: u8) -> &'static str {
        match last {
            0x20 => "空格",
            0x09 => "制表",
            0x0a => "换行",
            0x0d => "回车",
            0x0b => "垂直制表",
            0x0c => "换页",
            _ => "非空白",
        }
    }

    /// 固定密钥字节的合法 32 字节夹具：前 31 字节非空白，末字节由用例指定。
    fn key_with_last_byte(last: u8) -> [u8; KEY_LEN] {
        let mut key = [0_u8; KEY_LEN];
        for (index, slot) in key.iter_mut().take(KEY_LEN - 1).enumerate() {
            *slot = 0x80 + index as u8;
        }
        key[KEY_LEN - 1] = last;
        key
    }

    /// 独立于 `SecretBox` 的加密，用来核对实现确实用了完整 32 字节钥匙。
    fn seal_with_key(key: &[u8; KEY_LEN], nonce: [u8; NONCE_LEN], plaintext: &str) -> String {
        use chacha20poly1305::aead::{Aead, KeyInit};
        use chacha20poly1305::{XChaCha20Poly1305, XNonce};

        let cipher = XChaCha20Poly1305::new((key).into());
        let sealed = cipher
            .encrypt(XNonce::from_slice(&nonce), plaintext.as_bytes())
            .expect("独立加密夹具");
        let mut out = nonce.to_vec();
        out.extend_from_slice(&sealed);
        encode_hex(&out)
    }

    fn open_with_key(key: &[u8; KEY_LEN], sealed_hex: &str) -> Option<String> {
        use chacha20poly1305::aead::{Aead, KeyInit};
        use chacha20poly1305::{XChaCha20Poly1305, XNonce};

        let bytes = decode_hex(sealed_hex)?;
        if bytes.len() <= NONCE_LEN {
            return None;
        }
        let (nonce, body) = bytes.split_at(NONCE_LEN);
        let cipher = XChaCha20Poly1305::new((key).into());
        let plaintext = cipher.decrypt(XNonce::from_slice(nonce), body).ok()?;
        String::from_utf8(plaintext).ok()
    }

    /// AC-1：六类 ASCII 空白末字节的合法 32 字节总钥匙经 64 位十六进制文本输入，
    /// 按完整 32 字节接受并解密，不得裁成 31 字节。原始二进制 32 字节文件末字节空白
    /// 按 AC-2 保留去尾空白、不纳入 AC-1（见非法原始样本守卫）。
    #[test]
    fn whitespace_last_byte_key_from_text_keeps_full_32_bytes_and_decrypts() {
        let mut rejected = Vec::new();
        for last in WS_LAST_BYTES {
            let key = key_with_last_byte(last);
            let hex = encode_hex(&key);
            let keys = match SecretBox::from_key_text(&hex) {
                Ok(keys) => keys,
                Err(_) => {
                    rejected.push(ws_label(last));
                    continue;
                }
            };
            let plain = format!("sk-kek-unit-{last:02x}-0123456789");
            let sealed = seal_with_key(&key, [0x5a; NONCE_LEN], &plain);
            assert_eq!(
                keys.open(&sealed).expect("末字节空白的文本总钥匙应能解密"),
                plain,
                "末字节类别{}",
                ws_label(last)
            );
            let roundtrip = keys.seal(&plain).expect("加密");
            assert_eq!(
                open_with_key(&key, &roundtrip).expect("按完整 32 字节独立解密"),
                plain,
                "末字节类别{}",
                ws_label(last)
            );
        }
        assert!(
            rejected.is_empty(),
            "以下末字节类别的合法 32 字节总钥匙未被接受（共 {} 类）：{rejected:?}",
            rejected.len()
        );
    }

    /// AC-2：文本/文件读取时装饰性的尾随空白先去除再解码；解码得到的 32 字节密钥
    /// 末字节为空白的部分属于密钥数据，不得再裁剪。32 字节非空白原始钥匙加装饰换行仍接受。
    #[test]
    fn hex_text_and_file_trailing_whitespace_trim_but_decoded_whitespace_tail_is_data() {
        let plain = "sk-kek-trim-0123456789";
        let mut rejected = Vec::new();
        for last in WS_LAST_BYTES {
            let key = key_with_last_byte(last);
            let hex = encode_hex(&key);
            let sealed = seal_with_key(&key, [0x33; NONCE_LEN], plain);
            for suffix in ["\n", "\r\n", " \t\n", "\n\n"] {
                match SecretBox::from_key_text(&format!("{hex}{suffix}")) {
                    Ok(from_text) => {
                        assert_eq!(from_text.open(&sealed).expect("文本总钥匙解密"), plain);
                    }
                    Err(_) => rejected.push(format!(
                        "文本/{}/尾部{len}",
                        ws_label(last),
                        len = suffix.len()
                    )),
                }
                match SecretBox::from_key_bytes(format!("{hex}{suffix}").as_bytes()) {
                    Ok(from_file) => {
                        assert_eq!(
                            from_file.open(&sealed).expect("文件十六进制总钥匙解密"),
                            plain
                        );
                    }
                    Err(_) => rejected.push(format!(
                        "文件/{}/尾部{len}",
                        ws_label(last),
                        len = suffix.len()
                    )),
                }
            }
        }
        let legacy = key_with_last_byte(0xae);
        let legacy_hex = encode_hex(&legacy);
        let legacy_sealed = seal_with_key(&legacy, [0x44; NONCE_LEN], plain);
        let from_hex_file = SecretBox::from_key_bytes(format!("{legacy_hex}\n").as_bytes())
            .expect("十六进制文本加装饰换行");
        assert_eq!(from_hex_file.open(&legacy_sealed).expect("解密"), plain);
        let mut raw_with_newline = legacy.to_vec();
        raw_with_newline.push(b'\n');
        let from_raw_file =
            SecretBox::from_key_bytes(&raw_with_newline).expect("32 字节原始钥匙加装饰换行");
        assert_eq!(from_raw_file.open(&legacy_sealed).expect("解密"), plain);
        assert!(
            rejected.is_empty(),
            "以下尾随空白样本未被接受（共 {} 个）：{rejected:?}",
            rejected.len()
        );
    }

    /// AC-2：末字节非空白总钥匙与固定既有密文样本保持可解；样本由固定密钥与固定
    /// nonce 预先生成，不经过 `SecretBox::seal`。
    #[test]
    fn static_legacy_ciphertext_and_non_whitespace_key_stay_compatible_in_secret_box() {
        const KEY_HEX: &str = "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1fae";
        const SEALED_HEX: &str = "a0a1a2a3a4a5a6a7a8a9aaabacadaeafb0b1b2b3b4b5b6b79ef012bc71fee5445a5a5a3457042b115dec8feed80b48c37a6d34a6535f575e09da5aa18cbeeb8886794aa4d018fbb5";
        const PLAIN: &str = "sk-legacy-kek-fixture-0123456789";

        let key: [u8; KEY_LEN] = decode_hex(KEY_HEX)
            .expect("固定密钥样本")
            .try_into()
            .expect("32 字节");
        assert_eq!(
            open_with_key(&key, SEALED_HEX).as_deref(),
            Some(PLAIN),
            "静态样本本身应能用完整密钥解开"
        );
        for text in [
            KEY_HEX.to_string(),
            format!("{KEY_HEX}\n"),
            format!("{KEY_HEX} \t\r\n"),
        ] {
            let keys = SecretBox::from_key_text(&text).expect("非空白末字节合法文本总钥匙");
            assert_eq!(keys.open(SEALED_HEX).expect("既有密文应仍可解"), PLAIN);
        }
        let from_raw = SecretBox::from_key_bytes(&key).expect("原始 32 字节总钥匙");
        assert_eq!(from_raw.open(SEALED_HEX).expect("既有密文应仍可解"), PLAIN);
        let from_hex_file = SecretBox::from_key_bytes(KEY_HEX.as_bytes()).expect("十六进制文件");
        assert_eq!(
            from_hex_file.open(SEALED_HEX).expect("既有密文应仍可解"),
            PLAIN
        );
    }

    /// AC-2：长度不足、超长、奇数位、非法编码与空值都失败关闭，不截短成其他长度，
    /// 错误信息不含总钥匙内容。
    #[test]
    fn invalid_kek_shapes_fail_closed_without_echoing_key_material() {
        let text_cases = [
            "ab".repeat(31),
            format!("{}20", "ab".repeat(30)),
            format!("{}00", "ab".repeat(32)),
            format!("{}2", "ab".repeat(31)),
            format!("{}0", "ab".repeat(32)),
            "zz".repeat(32),
            String::new(),
            " \t\r\n".to_string(),
        ];
        for sample in &text_cases {
            let error = SecretBox::from_key_text(sample)
                .err()
                .expect("非法文本总钥匙必须拒绝");
            let message = error.to_string();
            assert!(
                message.contains("总钥匙"),
                "错误应指明总钥匙（错误信息不打印）"
            );
            if !sample.is_empty() {
                assert!(
                    !message.contains(sample.as_str()),
                    "错误不得回显总钥匙内容（错误信息不打印）"
                );
            }
            assert!(
                !message.to_ascii_lowercase().contains(&"ab".repeat(8)),
                "错误不得回显样本片段（错误信息不打印）"
            );
        }

        let mut short_whitespace = vec![0x41_u8; 30];
        short_whitespace.push(b'\n');
        let mut raw_cases: Vec<Vec<u8>> = vec![
            vec![0x41; 31],
            vec![0x41; 33],
            Vec::new(),
            "ab".repeat(31).into_bytes(),
            short_whitespace,
            format!("{}00", "ab".repeat(32)).into_bytes(),
            "zz".repeat(32).into_bytes(),
        ];
        // 设计边界：原始二进制 32 字节密钥文件末字节空白按 AC-2 保留去尾空白、不纳入 AC-1，
        // 不要求支持。既有空白判定不把垂直制表当空白，这里也不对原始文件的垂直制表设断言，
        // 避免把未纳入范围的原始文件行为锁死。
        for last in WS_LAST_BYTES.into_iter().filter(|byte| *byte != 0x0b) {
            raw_cases.push(key_with_last_byte(last).to_vec());
        }
        for (index, sample) in raw_cases.iter().enumerate() {
            let error = SecretBox::from_key_bytes(sample)
                .err()
                .unwrap_or_else(|| panic!("非法原始总钥匙必须拒绝（样本序号 {}）", index + 1));
            let message = error.to_string();
            assert!(
                message.contains("总钥匙"),
                "错误应指明总钥匙（错误信息不打印）"
            );
            let lossy = String::from_utf8_lossy(sample);
            if lossy.len() >= 4 {
                assert!(
                    !message.contains(lossy.as_ref()),
                    "错误不得回显总钥匙文件内容（错误信息不打印）"
                );
            }
            assert!(
                !message.to_ascii_lowercase().contains(&"ab".repeat(8)),
                "错误不得回显样本片段（错误信息不打印）"
            );
        }
    }
}
