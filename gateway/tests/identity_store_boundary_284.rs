//! #284 语义与存储边界门禁（AC-1、AC-2、AC-3 的可复现静态检查）。
//!
//! 口径真源：`docs/design/284-语义与存储各管各的.md` 第 3 节「可复现检索口径」。
//!
//! - AC-1：语义层生产代码（`gateway/src/identity/` 下非端口、非适配器、非测试支持模块，
//!   `#[cfg(test)]` 之前）先剔除注释，再按标识符整词匹配：存储驱动/连接/行类型、SQL 关键字
//!   （忽略大小写）、表名、`identity-schema.sql` 中 8 张身份表的全部列名命中为 0；
//!   豁免只有通用标识 `id`、语言通用类型名与注释/文档。语义单测不构造库表行类型、不直接碰 SQL。
//! - AC-2：适配器生产代码（`identity/store*.rs` 且文件名不以 `_tests.rs` 结尾，测试模块之前）中
//!   身份判定符号、原因字符串、语义取值字符串（"internal"/"external"/"disabled"）、
//!   `unwrap_or(false)`/`unwrap_or(true)` 与有效组织推导命中为 0；适配器测试只断言取回结果与
//!   结构兼容。`*_tests.rs` 共享契约测试套件（如 #285 的 `store_adapter_contract_285_tests.rs`，
//!   仅测试编译、需 SQLite 夹具与原因字符串）归 `ContractTest`，不计入适配器生产代码。
//! - AC-3：端口模块（`identity/port*.rs`）只定义一次逻辑读（`KeyStore` 恰好一个 `fn load`），
//!   不出现驱动、SQL、表名、列名、打开/探测/结构能力，`StoreUnavailable` 不带字段。
//!
//! 维护约定（同步写在 `docs/test/284-语义与存储各管各的.md`）：
//! - 列名集合从 `aigateway-admin/scripts/identity-schema.sql` 动态读取，不手抄全集；
//! - 语义模块与适配器文件里的 `#[cfg(test)]` 测试模块必须留在文件末尾（当前布局），
//!   拆分语义子模块时新增的语义子模块同样按「首个 `#[cfg(test)]` 之前」切分；
//! - `*_tests.rs` 契约测试套件（如 #285 的 `store_adapter_contract_285_tests.rs`）归 `ContractTest`，
//!   不参与 AC-1 语义单测与 AC-2 适配器生产扫描；这只是测试文件归类，不豁免任何生产代码；
//! - 豁免只允许设计列出的 `id` 与语言通用类型；新增豁免或调整规则须先改设计并重新审核。
//!
//! 失败消息包含 `文件:行 命中词（类别）`，先列计数再列前 40 条明细。

use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

const IDENTITY_DIR: &str = "gateway/src/identity";
const SCHEMA_SQL: &str = "aigateway-admin/scripts/identity-schema.sql";

const STORAGE_SYMBOLS: &[&str] = &[
    "sqlx",
    "rusqlite",
    "SqlitePool",
    "SqliteRow",
    "SqliteConnectOptions",
    "SqliteKeyStore",
    "SqliteKeyResolver",
    "SqliteStartupError",
    "OptionalColumns",
    "RequiredTable",
];

const SQL_KEYWORDS: &[&str] = &[
    "SELECT", "INSERT", "UPDATE", "DELETE", "PRAGMA", "CREATE", "DROP", "ALTER", "FROM", "WHERE",
    "JOIN",
];

const TABLE_NAMES: &[&str] = &[
    "virtual_keys",
    "organizations",
    "users",
    "organization_memberships",
    "teams",
    "team_memberships",
    "projects",
    "agents",
    "dictionary_entries",
    "sqlite_master",
    "schema_migrations",
];

/// 身份库 8 张表（`identity-schema.sql` 的其余表如 `schema_migrations` 不在列名黑名单来源内）。
const IDENTITY_TABLES: &[&str] = &[
    "organizations",
    "virtual_keys",
    "users",
    "organization_memberships",
    "teams",
    "team_memberships",
    "projects",
    "agents",
];

const LANGUAGE_TYPES: &[&str] = &[
    "Option", "Result", "String", "str", "bool", "i64", "u64", "usize", "Vec", "Box", "Pin",
    "Future", "dyn", "Send", "Sync",
];

const ROW_TYPES: &[&str] = &[
    "VirtualKeyRow",
    "UserRow",
    "TeamRow",
    "ProjectRow",
    "AgentRow",
    "OrganizationRow",
    "MembershipRow",
    "IdentityRows",
];

const SEMANTIC_FORBIDDEN_CAPABILITIES: &[&str] = &[
    "open_read_only",
    "probe_schema",
    "probe_optional_columns",
    "REQUIRED_TABLES",
    "RequiredTable",
    "OptionalColumns",
    "SqliteStartupError",
];

const ADAPTER_FORBIDDEN_IDENTIFIERS: &[&str] = &[
    "ChainReason",
    "IdentityFailure",
    "IdentityError",
    "validate_chain",
    "KeyType",
    "SubjectKind",
    "OrgKind",
    "unix_from_rfc3339",
    "effective_org",
];

const REASON_STRINGS: &[&str] = &[
    "malformed_authorization",
    "unknown_key",
    "key_disabled",
    "key_blocked",
    "key_expired",
    "key_expiry_invalid",
    "key_owner_missing",
    "service_account_invalid",
    "user_missing",
    "user_disabled",
    "org_member_missing",
    "org_member_disabled",
    "team_missing",
    "team_disabled",
    "team_member_missing",
    "team_member_disabled",
    "project_missing",
    "project_disabled",
    "project_team_mismatch",
    "agent_missing",
    "agent_disabled",
    "organization_missing",
    "organization_disabled",
    "organization_kind_invalid",
    "organization_team_mismatch",
    "tenant_mismatch",
    "store_unavailable",
];

const ADAPTER_FORBIDDEN_VALUES: &[&str] = &["internal", "external", "disabled"];

const PORT_FORBIDDEN_CAPABILITIES: &[&str] = &[
    "open",
    "open_read_only",
    "probe",
    "probe_schema",
    "probe_optional_columns",
    "REQUIRED_TABLES",
    "RequiredTable",
    "OptionalColumns",
    "SqliteStartupError",
    "schema",
    "store_sqlite",
    "sqlite",
    "SQLite",
];

#[derive(Debug, Clone, PartialEq, Eq)]
struct Hit {
    file: String,
    line: usize,
    token: String,
    category: &'static str,
}

#[derive(Debug, Clone)]
struct Token {
    text: String,
    line: usize,
    offset: usize,
    in_string: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ModuleKind {
    Semantic,
    Port,
    Adapter,
    TestSupport,
    /// `*_tests.rs` 共享契约测试套件（仅 `#[cfg(test)]` 编译的端到端测试）：需含 SQLite 夹具、
    /// 表列名与原因字符串，整份不参与语义单测/适配器生产扫描；边界由 #285 门禁守护。
    ContractTest,
}

fn is_ident_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

fn is_ident_continue(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

/// 识别 `r"..."` / `r#"..."#` / `br"..."` / `br#"..."#` 开头，返回 `(内容起点, # 个数)`。
fn raw_string_at(bytes: &[u8], i: usize) -> Option<(usize, usize)> {
    let mut j = i;
    if bytes.get(j) == Some(&b'b') {
        j += 1;
    }
    if bytes.get(j) != Some(&b'r') {
        return None;
    }
    j += 1;
    let mut hashes = 0usize;
    while bytes.get(j) == Some(&b'#') {
        hashes += 1;
        j += 1;
    }
    if bytes.get(j) != Some(&b'"') {
        return None;
    }
    Some((j + 1, hashes))
}

/// 逐 token 扫描：跳过注释；普通标识符与字符串内容里的标识符都产出 token（字符串内标记 `in_string`）。
fn tokens_with_lines(src: &str) -> Vec<Token> {
    let bytes = src.as_bytes();
    let mut tokens = Vec::new();
    let mut i = 0usize;
    let mut line = 1usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'/' && bytes.get(i + 1) == Some(&b'/') {
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        if b == b'/' && bytes.get(i + 1) == Some(&b'*') {
            let mut depth = 1usize;
            i += 2;
            while i < bytes.len() && depth > 0 {
                if bytes[i] == b'\n' {
                    line += 1;
                    i += 1;
                } else if bytes[i] == b'/' && bytes.get(i + 1) == Some(&b'*') {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && bytes.get(i + 1) == Some(&b'/') {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            continue;
        }
        if let Some((mut content, hashes)) = raw_string_at(bytes, i) {
            loop {
                if content >= bytes.len() {
                    i = content;
                    break;
                }
                if bytes[content] == b'"' {
                    let mut k = content + 1;
                    let mut matched = 0usize;
                    while matched < hashes && bytes.get(k) == Some(&b'#') {
                        matched += 1;
                        k += 1;
                    }
                    if matched == hashes {
                        i = k;
                        break;
                    }
                }
                if bytes[content] == b'\n' {
                    line += 1;
                    content += 1;
                } else if is_ident_start(bytes[content]) {
                    let start = content;
                    while content < bytes.len() && is_ident_continue(bytes[content]) {
                        content += 1;
                    }
                    tokens.push(Token {
                        text: src[start..content].to_string(),
                        line,
                        offset: start,
                        in_string: true,
                    });
                } else {
                    content += 1;
                }
            }
            continue;
        }
        if b == b'"' {
            let mut j = i + 1;
            loop {
                if j >= bytes.len() {
                    i = j;
                    break;
                }
                if bytes[j] == b'\\' {
                    j += 2;
                    continue;
                }
                if bytes[j] == b'"' {
                    i = j + 1;
                    break;
                }
                if bytes[j] == b'\n' {
                    line += 1;
                    j += 1;
                } else if is_ident_start(bytes[j]) {
                    let start = j;
                    while j < bytes.len() && is_ident_continue(bytes[j]) {
                        j += 1;
                    }
                    tokens.push(Token {
                        text: src[start..j].to_string(),
                        line,
                        offset: start,
                        in_string: true,
                    });
                } else {
                    j += 1;
                }
            }
            continue;
        }
        if b == b'\'' {
            // 字符字面量 `'x'` 或 `'\n'`；生命周期 `'a` 原样跳过引导符。
            if bytes.get(i + 1) == Some(&b'\\') {
                let mut j = i + 2;
                while j < bytes.len() && j < i + 10 && bytes[j] != b'\'' && bytes[j] != b'\n' {
                    j += 1;
                }
                if bytes.get(j) == Some(&b'\'') {
                    i = j + 1;
                    continue;
                }
            } else if bytes.get(i + 2) == Some(&b'\'') && bytes.get(i + 1) != Some(&b'\n') {
                i += 3;
                continue;
            }
            i += 1;
            continue;
        }
        if b == b'\n' {
            line += 1;
            i += 1;
            continue;
        }
        if is_ident_start(b) {
            let start = i;
            while i < bytes.len() && is_ident_continue(bytes[i]) {
                i += 1;
            }
            tokens.push(Token {
                text: src[start..i].to_string(),
                line,
                offset: start,
                in_string: false,
            });
            continue;
        }
        i += 1;
    }
    tokens
}

/// 去掉注释（`blank_strings` 为真时连字符串内容一起抹成空格），保持字节偏移与换行不变。
fn strip_comments(src: &str, blank_strings: bool) -> String {
    let bytes = src.as_bytes();
    let mut out = bytes.to_vec();
    let blank = |out: &mut Vec<u8>, from: usize, to: usize| {
        for slot in out.iter_mut().take(to).skip(from) {
            if *slot != b'\n' {
                *slot = b' ';
            }
        }
    };
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'/' && bytes.get(i + 1) == Some(&b'/') {
            let start = i;
            while i < bytes.len() && bytes[i] != b'\n' {
                i += 1;
            }
            blank(&mut out, start, i);
            continue;
        }
        if b == b'/' && bytes.get(i + 1) == Some(&b'*') {
            let start = i;
            let mut depth = 1usize;
            i += 2;
            while i < bytes.len() && depth > 0 {
                if bytes[i] == b'/' && bytes.get(i + 1) == Some(&b'*') {
                    depth += 1;
                    i += 2;
                } else if bytes[i] == b'*' && bytes.get(i + 1) == Some(&b'/') {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            blank(&mut out, start, i);
            continue;
        }
        if let Some((content, hashes)) = raw_string_at(bytes, i) {
            let mut j = content;
            while j < bytes.len() {
                if bytes[j] == b'"' {
                    let mut k = j + 1;
                    let mut matched = 0usize;
                    while matched < hashes && bytes.get(k) == Some(&b'#') {
                        matched += 1;
                        k += 1;
                    }
                    if matched == hashes {
                        j = k;
                        break;
                    }
                }
                j += 1;
            }
            if blank_strings {
                let body_start = content.min(j);
                blank(
                    &mut out,
                    body_start,
                    j.saturating_sub(hashes + 1).max(body_start),
                );
            }
            i = j;
            continue;
        }
        if b == b'"' {
            let start = i + 1;
            let mut j = start;
            while j < bytes.len() {
                if bytes[j] == b'\\' {
                    j += 2;
                    continue;
                }
                if bytes[j] == b'"' {
                    break;
                }
                j += 1;
            }
            if blank_strings {
                blank(&mut out, start, j.min(bytes.len()));
            }
            i = (j + 1).min(bytes.len());
            continue;
        }
        if b == b'\'' {
            if bytes.get(i + 1) == Some(&b'\\') {
                let mut j = i + 2;
                while j < bytes.len() && j < i + 10 && bytes[j] != b'\'' && bytes[j] != b'\n' {
                    j += 1;
                }
                if bytes.get(j) == Some(&b'\'') {
                    i = j + 1;
                    continue;
                }
            } else if bytes.get(i + 2) == Some(&b'\'') && bytes.get(i + 1) != Some(&b'\n') {
                i += 3;
                continue;
            }
        }
        i += 1;
    }
    // 注释与字符串都按 ASCII 字节抹成空格，可能破坏多字节 UTF-8；只用于 ASCII 结构解析，
    // 因此用 from_utf8_lossy 会把残缺字节变成替换符，但不影响后续偏移与标识符扫描。
    match String::from_utf8(out) {
        Ok(text) => text,
        Err(err) => String::from_utf8_lossy(err.as_bytes()).into_owned(),
    }
}

fn line_of(src: &str, offset: usize) -> usize {
    let bytes = src.as_bytes();
    1 + bytes[..offset.min(bytes.len())]
        .iter()
        .filter(|&&b| b == b'\n')
        .count()
}

/// 首个 `#[cfg(test)]` 属性的字节偏移（注释里的不算）。
fn cfg_test_offset(src: &str) -> Option<usize> {
    let stripped = strip_comments(src, true);
    let bytes = stripped.as_bytes();
    let mut i = 0usize;
    while i + 1 < bytes.len() {
        if bytes[i] == b'#' && bytes[i + 1] == b'[' {
            let start = i;
            let mut j = i + 2;
            while j < bytes.len() && bytes[j] != b']' {
                j += 1;
            }
            if j < bytes.len() {
                let inner: String = stripped[i + 2..j]
                    .chars()
                    .filter(|c| !c.is_whitespace())
                    .collect();
                if inner == "cfg(test)" {
                    return Some(start);
                }
                i = j + 1;
                continue;
            }
        }
        i += 1;
    }
    None
}

/// 按顶层逗号切分建表体，括号内的约束（如 `PRIMARY KEY (user_id, organization_id)`）不拆开。
fn split_top_level_commas(body: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut depth = 0i32;
    let mut start = 0usize;
    for (index, ch) in body.char_indices() {
        match ch {
            '(' => depth += 1,
            ')' => depth -= 1,
            ',' if depth == 0 => {
                parts.push(&body[start..index]);
                start = index + 1;
            }
            _ => {}
        }
    }
    parts.push(&body[start..]);
    parts
}

fn schema_columns(root: &Path) -> BTreeSet<String> {
    let path = root.join(SCHEMA_SQL);
    let sql = fs::read_to_string(&path)
        .unwrap_or_else(|err| panic!("{}：读取失败：{err}", path.display()));
    let mut columns = BTreeSet::new();
    for table in IDENTITY_TABLES {
        let marker = format!("CREATE TABLE {table} (");
        let start = sql
            .find(&marker)
            .unwrap_or_else(|| panic!("{SCHEMA_SQL} 找不到表 {table}"));
        let body_start = start + marker.len();
        let end = sql[body_start..]
            .find(");")
            .map(|offset| body_start + offset)
            .unwrap_or_else(|| panic!("{SCHEMA_SQL} 表 {table} 缺少 `);` 结束"));
        for item in split_top_level_commas(&sql[body_start..end]) {
            let item = item.trim();
            if item.is_empty() {
                continue;
            }
            let upper = item.to_ascii_uppercase();
            if [
                "PRIMARY KEY",
                "UNIQUE",
                "CHECK",
                "FOREIGN KEY",
                "CONSTRAINT",
            ]
            .iter()
            .any(|prefix| upper.starts_with(prefix))
            {
                continue;
            }
            let name = item.split_whitespace().next().unwrap_or("");
            assert!(
                !name.is_empty() && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_'),
                "{SCHEMA_SQL} 表 {table} 列名解析异常：{name:?}"
            );
            columns.insert(name.to_string());
        }
    }
    columns
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("CARGO_MANIFEST_DIR 应在 gateway/ 下，存在仓库根目录")
        .to_path_buf()
}

fn collect_rs(dir: &Path, out: &mut Vec<PathBuf>) {
    let entries =
        fs::read_dir(dir).unwrap_or_else(|err| panic!("读取目录 {} 失败：{err}", dir.display()));
    let mut paths: Vec<PathBuf> = entries
        .filter_map(|entry| entry.ok().map(|entry| entry.path()))
        .collect();
    paths.sort();
    for path in paths {
        if path.is_dir() {
            collect_rs(&path, out);
        } else if path.extension().and_then(|ext| ext.to_str()) == Some("rs") {
            out.push(path);
        }
    }
}

/// `(仓库相对路径, 绝对路径)`，按路径排序。
fn identity_rs_files(root: &Path) -> Vec<(String, PathBuf)> {
    let dir = root.join(IDENTITY_DIR);
    let mut paths = Vec::new();
    collect_rs(&dir, &mut paths);
    let mut files: Vec<(String, PathBuf)> = paths
        .into_iter()
        .map(|path| {
            let rel = path
                .strip_prefix(root)
                .expect("身份模块应在仓库根下")
                .to_string_lossy()
                .replace('\\', "/");
            (rel, path)
        })
        .collect();
    files.sort();
    files
}

fn relative_under_identity(file: &str) -> &str {
    file.strip_prefix("gateway/src/identity/").unwrap_or(file)
}

/// `*_tests.rs` / `*_tests` 命名：仅测试编译的共享契约测试套件（与 #285 门禁 `is_test_file` 口径一致）。
fn is_contract_test_suite(rel_under_identity: &str) -> bool {
    let first = rel_under_identity
        .split('/')
        .next()
        .unwrap_or(rel_under_identity);
    first.ends_with("_tests.rs") || first.ends_with("_tests")
}

/// AC-2 适配器生产代码：`store*.rs` 且不是 `*_tests.rs` 契约测试套件。
fn is_adapter_production(rel_under_identity: &str) -> bool {
    classify(rel_under_identity) == ModuleKind::Adapter
        && !is_contract_test_suite(rel_under_identity)
}

fn classify(rel_under_identity: &str) -> ModuleKind {
    let first = rel_under_identity
        .split('/')
        .next()
        .unwrap_or(rel_under_identity);
    if first == "port.rs" || first == "port" {
        return ModuleKind::Port;
    }
    // 契约测试套件虽可能以 `store` 开头（如 #285 的 `store_adapter_contract_285_tests.rs`），
    // 仍属测试文件而非适配器生产代码，必须在 Adapter 分支之前判定。
    if is_contract_test_suite(rel_under_identity) {
        return ModuleKind::ContractTest;
    }
    if first.starts_with("store") {
        return ModuleKind::Adapter;
    }
    if first == "test_support.rs"
        || first == "tests"
        || first.starts_with("test_")
        || first.starts_with("tests_")
    {
        return ModuleKind::TestSupport;
    }
    ModuleKind::Semantic
}

fn forbidden_ac1(token: &Token, columns: &BTreeSet<String>) -> Option<&'static str> {
    let text = token.text.as_str();
    if text == "id" || LANGUAGE_TYPES.contains(&text) {
        return None;
    }
    if STORAGE_SYMBOLS.contains(&text) {
        return Some("存储驱动/连接/行类型");
    }
    if SQL_KEYWORDS
        .iter()
        .any(|keyword| text.eq_ignore_ascii_case(keyword))
    {
        return Some("SQL 关键字");
    }
    if TABLE_NAMES.contains(&text) {
        return Some("表名");
    }
    if columns.contains(text) {
        return Some("身份库列名");
    }
    if ROW_TYPES.contains(&text) || text.ends_with("Row") || text.ends_with("Rows") {
        return Some("库表行类型");
    }
    None
}

fn forbidden_semantic_test(token: &Token) -> Option<&'static str> {
    let text = token.text.as_str();
    if ROW_TYPES.contains(&text) || text.ends_with("Row") || text.ends_with("Rows") {
        return Some("库表行类型");
    }
    if STORAGE_SYMBOLS.contains(&text) {
        return Some("存储驱动/连接类型");
    }
    // 单测里允许 Rust 方法名（如 `BTreeSet::insert`、`From::from`）；只拦截嵌在字符串里的 SQL/表名。
    if token.in_string
        && SQL_KEYWORDS
            .iter()
            .any(|keyword| text.eq_ignore_ascii_case(keyword))
    {
        return Some("SQL 关键字");
    }
    if token.in_string && TABLE_NAMES.contains(&text) {
        return Some("表名");
    }
    None
}

fn forbidden_semantic_capability(token: &Token) -> Option<&'static str> {
    if SEMANTIC_FORBIDDEN_CAPABILITIES.contains(&token.text.as_str()) {
        return Some("打开/探测/结构能力");
    }
    None
}

fn forbidden_adapter_prod(token: &Token) -> Option<&'static str> {
    let text = token.text.as_str();
    if ADAPTER_FORBIDDEN_IDENTIFIERS.contains(&text) {
        return Some("身份判定符号");
    }
    if token.in_string && REASON_STRINGS.contains(&text) {
        return Some("失败原因字符串");
    }
    if token.in_string && ADAPTER_FORBIDDEN_VALUES.contains(&text) {
        return Some("语义取值字符串");
    }
    None
}

fn forbidden_adapter_test(token: &Token) -> Option<&'static str> {
    let text = token.text.as_str();
    if ADAPTER_FORBIDDEN_IDENTIFIERS.contains(&text) {
        return Some("身份判定符号");
    }
    if token.in_string && REASON_STRINGS.contains(&text) {
        return Some("失败原因字符串");
    }
    None
}

fn forbidden_port(token: &Token, columns: &BTreeSet<String>) -> Option<&'static str> {
    if PORT_FORBIDDEN_CAPABILITIES.contains(&token.text.as_str()) {
        return Some("打开/探测/结构能力");
    }
    forbidden_ac1(token, columns)
}

fn scan_range(
    rel: &str,
    src: &str,
    range: std::ops::Range<usize>,
    check: &dyn Fn(&Token) -> Option<&'static str>,
) -> Vec<Hit> {
    tokens_with_lines(src)
        .into_iter()
        .filter(|token| range.contains(&token.offset))
        .filter_map(|token| {
            check(&token).map(|category| Hit {
                file: rel.to_string(),
                line: token.line,
                token: token.text,
                category,
            })
        })
        .collect()
}

fn unwrap_or_const_hits(
    rel: &str,
    src: &str,
    range: std::ops::Range<usize>,
    target: &str,
) -> Vec<Hit> {
    let masked = strip_comments(src, true);
    let bytes = masked.as_bytes();
    let pattern = b"unwrap_or";
    let target_bytes = target.as_bytes();
    let mut hits = Vec::new();
    let mut i = range.start;
    let end = range.end.min(bytes.len());
    while i + pattern.len() <= end {
        if &bytes[i..i + pattern.len()] == pattern {
            let before_ok = i == 0 || !is_ident_continue(bytes[i - 1]);
            let after = i + pattern.len();
            let after_ok = after >= bytes.len() || !is_ident_continue(bytes[after]);
            if before_ok && after_ok {
                let mut j = after;
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                if bytes.get(j) == Some(&b'(') {
                    j += 1;
                    while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                        j += 1;
                    }
                    if bytes.get(j..j + target_bytes.len()) == Some(target_bytes) {
                        let k = j + target_bytes.len();
                        let boundary = k >= bytes.len() || !is_ident_continue(bytes[k]);
                        let mut m = k;
                        while m < bytes.len() && bytes[m].is_ascii_whitespace() {
                            m += 1;
                        }
                        if boundary && bytes.get(m) == Some(&b')') {
                            hits.push(Hit {
                                file: rel.to_string(),
                                line: line_of(src, i),
                                token: format!("unwrap_or({target})"),
                                category: "业务默认折叠",
                            });
                        }
                    }
                }
            }
            i += pattern.len();
        } else {
            i += 1;
        }
    }
    hits
}

fn assert_no_hits(label: &str, hits: &[Hit]) {
    if hits.is_empty() {
        return;
    }
    let mut lines = Vec::new();
    lines.push(format!("{label}命中 {} 处（应全部为 0）：", hits.len()));
    for hit in hits.iter().take(40) {
        lines.push(format!(
            "  - {}:{} 命中 `{}`（{}）",
            hit.file, hit.line, hit.token, hit.category
        ));
    }
    if hits.len() > 40 {
        lines.push(format!("  …其余 {} 处省略", hits.len() - 40));
    }
    panic!("{}", lines.join("\n"));
}

fn assert_single_load_trait(rel: &str, src: &str) {
    let code = strip_comments(src, true);
    let start = code
        .find("trait KeyStore")
        .unwrap_or_else(|| panic!("{rel}: 端口缺少 trait KeyStore"));
    let bytes = code.as_bytes();
    let brace = code[start..]
        .find('{')
        .map(|offset| start + offset)
        .unwrap_or_else(|| panic!("{rel}: trait KeyStore 缺少方法体"));
    let mut depth = 0usize;
    let mut end = None;
    for (index, &byte) in bytes.iter().enumerate().skip(brace) {
        if byte == b'{' {
            depth += 1;
        } else if byte == b'}' {
            depth -= 1;
            if depth == 0 {
                end = Some(index);
                break;
            }
        }
    }
    let end = end.unwrap_or_else(|| panic!("{rel}: trait KeyStore 花括号不闭合"));
    let body = &code[brace + 1..end];
    let fn_count = tokens_with_lines(body)
        .iter()
        .filter(|token| token.text == "fn")
        .count();
    assert_eq!(
        fn_count, 1,
        "{rel}: KeyStore 必须恰好一次逻辑读（一个方法），实际有 {fn_count} 个 fn"
    );
    assert!(
        body.contains("fn load"),
        "{rel}: KeyStore 唯一方法必须是 load"
    );
    assert!(
        body.contains("StoreFuture"),
        "{rel}: KeyStore::load 必须返回 StoreFuture"
    );
    assert!(
        body.contains("IdentityFacts"),
        "{rel}: KeyStore::load 必须返回三段中立输入 IdentityFacts（替身存储契约）"
    );
    let unavailable = code
        .find("struct StoreUnavailable")
        .unwrap_or_else(|| panic!("{rel}: 端口缺少 struct StoreUnavailable"));
    let rest = code[unavailable + "struct StoreUnavailable".len()..].trim_start();
    assert!(
        rest.starts_with(';'),
        "{rel}: StoreUnavailable 必须是无字段单元结构，不得携带底层错误细节"
    );
}

#[test]
fn ac1_semantic_code_has_no_storage_or_schema_dependency() {
    let root = repo_root();
    let columns = schema_columns(&root);
    let files = identity_rs_files(&root);
    let semantic: Vec<&(String, PathBuf)> = files
        .iter()
        .filter(|(file, _)| classify(relative_under_identity(file)) == ModuleKind::Semantic)
        .collect();
    assert!(
        !semantic.is_empty(),
        "{IDENTITY_DIR}: 未找到语义层模块（如 mod.rs）"
    );
    let mut hits = Vec::new();
    for (rel, path) in semantic {
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let end = cfg_test_offset(&src).unwrap_or(src.len());
        hits.extend(scan_range(rel, &src, 0..end, &|token| {
            forbidden_ac1(token, &columns)
        }));
    }
    assert_no_hits("AC-1 语义层生产代码", &hits);
}

#[test]
fn ac1_semantic_unit_tests_do_not_use_store_row_types_or_sql() {
    let root = repo_root();
    let files = identity_rs_files(&root);
    let mut hits = Vec::new();
    for (rel, path) in &files {
        let kind = classify(relative_under_identity(rel));
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        match kind {
            ModuleKind::Semantic => {
                let start = cfg_test_offset(&src).unwrap_or(src.len());
                if start < src.len() {
                    hits.extend(scan_range(
                        rel,
                        &src,
                        start..src.len(),
                        &forbidden_semantic_test,
                    ));
                }
            }
            ModuleKind::TestSupport => {
                hits.extend(scan_range(
                    rel,
                    &src,
                    0..src.len(),
                    &forbidden_semantic_test,
                ));
            }
            ModuleKind::Port | ModuleKind::Adapter | ModuleKind::ContractTest => {}
        }
    }
    assert_no_hits("AC-1 语义层单测/测试支持", &hits);
}

#[test]
fn ac2_store_adapter_has_no_identity_rules_reasons_or_default_folding() {
    let root = repo_root();
    let files = identity_rs_files(&root);
    let adapters: Vec<&(String, PathBuf)> = files
        .iter()
        .filter(|(file, _)| is_adapter_production(relative_under_identity(file)))
        .collect();
    assert!(
        !adapters.is_empty(),
        "{IDENTITY_DIR}: 未找到存储适配模块（store_*.rs）"
    );
    let mut hits = Vec::new();
    for (rel, path) in adapters {
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let end = cfg_test_offset(&src).unwrap_or(src.len());
        hits.extend(scan_range(rel, &src, 0..end, &forbidden_adapter_prod));
        hits.extend(unwrap_or_const_hits(rel, &src, 0..end, "false"));
        hits.extend(unwrap_or_const_hits(rel, &src, 0..end, "true"));
    }
    assert_no_hits("AC-2 存储适配层生产代码", &hits);
}

#[test]
fn ac2_store_adapter_tests_assert_only_retrieval_and_schema_compatibility() {
    let root = repo_root();
    let files = identity_rs_files(&root);
    let mut hits = Vec::new();
    for (rel, path) in &files {
        if !is_adapter_production(relative_under_identity(rel)) {
            continue;
        }
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let start = cfg_test_offset(&src).unwrap_or(src.len());
        if start < src.len() {
            hits.extend(scan_range(
                rel,
                &src,
                start..src.len(),
                &forbidden_adapter_test,
            ));
        }
    }
    assert_no_hits("AC-2 存储适配层测试断言", &hits);
}

#[test]
fn ac3_port_is_neutral_single_read_without_storage_details() {
    let root = repo_root();
    let columns = schema_columns(&root);
    let files = identity_rs_files(&root);
    let ports: Vec<&(String, PathBuf)> = files
        .iter()
        .filter(|(file, _)| classify(relative_under_identity(file)) == ModuleKind::Port)
        .collect();
    assert!(
        !ports.is_empty(),
        "{IDENTITY_DIR}: 未找到端口模块（port.rs）"
    );
    let mut hits = Vec::new();
    let mut saw_key_store = false;
    for (rel, path) in &ports {
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let end = cfg_test_offset(&src).unwrap_or(src.len());
        hits.extend(scan_range(rel, &src, 0..end, &|token| {
            forbidden_port(token, &columns)
        }));
        if strip_comments(&src, true).contains("trait KeyStore") {
            saw_key_store = true;
        }
    }
    assert_no_hits("AC-3 端口生产代码", &hits);
    assert!(saw_key_store, "{IDENTITY_DIR}: 端口缺少 trait KeyStore");
    for (rel, path) in &ports {
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        if strip_comments(&src, true).contains("trait KeyStore") {
            assert_single_load_trait(rel, &src);
        }
    }

    let mut semantic_hits = Vec::new();
    for (rel, path) in &files {
        if classify(relative_under_identity(rel)) != ModuleKind::Semantic {
            continue;
        }
        let src = fs::read_to_string(path).unwrap_or_else(|err| panic!("读取 {rel} 失败：{err}"));
        let end = cfg_test_offset(&src).unwrap_or(src.len());
        semantic_hits.extend(scan_range(
            rel,
            &src,
            0..end,
            &forbidden_semantic_capability,
        ));
    }
    assert_no_hits("AC-3 语义层对打开/探测/结构能力的引用", &semantic_hits);
}

#[test]
fn gate_scanner_ignores_comments_and_exempts_id_and_language_types() {
    let columns: BTreeSet<String> = ["tenant_id", "enabled", "kind", "id"]
        .iter()
        .map(|name| name.to_string())
        .collect();
    let sample = r#"
        // tenant_id sqlx SELECT FROM virtual_keys
        /// enabled organization_id
        /* sqlx users tenant_id */
        pub struct Neutral {
            pub id: String,
            pub label: Option<Result<String, bool>>,
            pub refs: Vec<&str>,
        }
        fn count(x: i64) -> usize { x as usize }
        const NAME: &str = "enabled_state_ok";
    "#;
    let hits: Vec<Token> = tokens_with_lines(sample)
        .into_iter()
        .filter(|token| forbidden_ac1(token, &columns).is_some())
        .collect();
    assert!(
        hits.is_empty(),
        "注释、豁免标识 `id`、语言通用类型或非整词文件名被误判：{hits:?}"
    );
}

#[test]
fn gate_scanner_catches_forbidden_identifier_keyword_table_column_and_string() {
    let columns: BTreeSet<String> = ["tenant_id", "key_hash"]
        .iter()
        .map(|name| name.to_string())
        .collect();
    let sample = r#"
        use sqlx::SqlitePool;
        fn load() { let sql = "SELECT tenant_id FROM virtual_keys WHERE key_hash = ?"; }
    "#;
    let hits: BTreeSet<String> = tokens_with_lines(sample)
        .into_iter()
        .filter(|token| forbidden_ac1(token, &columns).is_some())
        .map(|token| token.text)
        .collect();
    for expected in [
        "sqlx",
        "SqlitePool",
        "SELECT",
        "FROM",
        "WHERE",
        "tenant_id",
        "virtual_keys",
        "key_hash",
    ] {
        assert!(hits.contains(expected), "门禁未命中 {expected}：{hits:?}");
    }
}

#[test]
fn gate_scanner_catches_adapter_reason_strings_and_default_folding() {
    let sample = r#"
        fn reason() -> &'static str { "tenant_mismatch" }
        fn kind() -> &'static str { "internal" }
        fn state() -> &'static str { "disabled" }
        fn org() -> bool { effective_org() }
        fn folded(v: Option<bool>) -> bool { v.unwrap_or(false) }
        fn folded_spaced(v: Option<bool>) -> bool { v.unwrap_or( true ) }
    "#;
    let hits: Vec<Hit> = tokens_with_lines(sample)
        .into_iter()
        .filter_map(|token| {
            forbidden_adapter_prod(&token).map(|category| Hit {
                file: "synthetic.rs".into(),
                line: token.line,
                token: token.text,
                category,
            })
        })
        .collect();
    for expected in ["tenant_mismatch", "internal", "disabled", "effective_org"] {
        assert!(
            hits.iter().any(|hit| hit.token == expected),
            "未命中 {expected}：{hits:?}"
        );
    }
    assert_eq!(
        unwrap_or_const_hits("synthetic.rs", sample, 0..sample.len(), "false").len(),
        1
    );
    assert_eq!(
        unwrap_or_const_hits("synthetic.rs", sample, 0..sample.len(), "true").len(),
        1
    );
    let allowed =
        "// unwrap_or(false)\nfn f(v: Option<bool>) -> bool { v.unwrap_or_else(|| false) }";
    assert!(unwrap_or_const_hits("allowed.rs", allowed, 0..allowed.len(), "false").is_empty());
    let comment_hidden = "// tenant_mismatch\nfn f() -> bool { true }";
    let hidden_hits: Vec<Token> = tokens_with_lines(comment_hidden)
        .into_iter()
        .filter(|token| token.in_string)
        .collect();
    assert!(hidden_hits.is_empty());
}

#[test]
fn gate_classify_splits_contract_suite_from_adapter_production() {
    assert_eq!(
        classify("store_adapter_contract_285_tests.rs"),
        ModuleKind::ContractTest
    );
    assert!(is_contract_test_suite(
        "store_adapter_contract_285_tests.rs"
    ));
    assert!(!is_adapter_production(
        "store_adapter_contract_285_tests.rs"
    ));
    // 真实适配器生产代码仍归 Adapter 并被 AC-2 生产扫描覆盖。
    assert_eq!(classify("store_sqlite.rs"), ModuleKind::Adapter);
    assert_eq!(classify("store_redis.rs"), ModuleKind::Adapter);
    assert!(!is_contract_test_suite("store_sqlite.rs"));
    assert!(is_adapter_production("store_sqlite.rs"));
    assert_eq!(classify("port.rs"), ModuleKind::Port);
    assert_eq!(classify("test_support.rs"), ModuleKind::TestSupport);
    assert_eq!(classify("tests_284.rs"), ModuleKind::TestSupport);
    assert_eq!(classify("mod.rs"), ModuleKind::Semantic);

    let root = repo_root();
    let files: BTreeSet<String> = identity_rs_files(&root)
        .into_iter()
        .map(|(rel, _)| rel)
        .collect();
    let contract_suite = format!("{IDENTITY_DIR}/store_adapter_contract_285_tests.rs");
    assert!(
        files.contains(&contract_suite),
        "身份目录应存在 #285 契约测试套件 {contract_suite}"
    );
    assert_eq!(
        classify(relative_under_identity(&contract_suite)),
        ModuleKind::ContractTest
    );
    let adapter_rel = format!("{IDENTITY_DIR}/store_sqlite.rs");
    let adapter_src = fs::read_to_string(root.join(&adapter_rel))
        .unwrap_or_else(|err| panic!("读取 {adapter_rel} 失败：{err}"));
    let cfg_test = cfg_test_offset(&adapter_src)
        .expect("store_sqlite.rs 应保留末尾 #[cfg(test)] 测试模块用于切分生产段");
    assert!(cfg_test > 0, "适配器生产段应非空");

    // 适配器生产段（首个 `#[cfg(test)]` 之前）新加原因字符串或默认折叠仍会被 AC-2 命中。
    let mutated = format!(
        "{}\nconst _MUTATED_REASON: &str = \"tenant_mismatch\";\nfn _folded(v: Option<bool>) -> bool {{ v.unwrap_or(false) }}\n",
        &adapter_src[..cfg_test]
    );
    let hits = scan_range(
        &adapter_rel,
        &mutated,
        0..mutated.len(),
        &forbidden_adapter_prod,
    );
    assert!(
        hits.iter().any(|hit| hit.token == "tenant_mismatch"),
        "适配器生产段新增原因字符串应被 AC-2 扫描命中：{hits:?}"
    );
    assert!(
        !unwrap_or_const_hits(&adapter_rel, &mutated, 0..mutated.len(), "false").is_empty(),
        "适配器生产段新增 unwrap_or(false) 应被 AC-2 扫描命中"
    );
}

#[test]
fn gate_schema_parser_reads_all_identity_table_columns() {
    let root = repo_root();
    let columns = schema_columns(&root);
    for expected in [
        "tenant_id",
        "key_hash",
        "organization_id",
        "status",
        "kill_switch",
        "models",
        "expires_at",
        "allowed_models",
        "is_service_account",
    ] {
        assert!(columns.contains(expected), "列名集合缺少 {expected}");
    }
    assert!(!columns.contains("PRIMARY"));
    assert!(!columns.contains("KEY"));
    assert!(
        columns.len() >= 30,
        "身份库 8 张表去重列名数量异常：{}",
        columns.len()
    );
}
