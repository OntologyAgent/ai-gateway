//! 接入方模板（M2.1）：谁提供 API、默认协议面与地址、品牌资产、推荐模型。
//!
//! 目录是仓库里的 `gateway/provider-presets.json`，编译期嵌进二进制，`GET /admin/presets` 只读给出。
//! 为什么不进登记库：它是产品知识，跟版本走，不需要迁移，也没有「谁能改模板」的权限问题。

use std::collections::BTreeMap;
use std::sync::OnceLock;

use serde::{Deserialize, Serialize};

const PRESETS_JSON: &str = include_str!("../provider-presets.json");

/// 目录里允许的协议面：与 `registry::NativeFormat` 一一对应。
pub const ALLOWED_PROTOCOLS: [&str; 3] = ["anthropic_messages", "openai_chat", "openai_responses"];

/// 模板卡上的小标签：官方 / 云厂商 / 聚合网关。custom 这类空壳模板不填。
pub const ALLOWED_CATEGORIES: [&str; 3] = ["official", "cloud", "aggregator"];

/// 拉模型列表时怎么带密钥：Bearer（多数）、Anthropic 头（x-api-key + anthropic-version）、不用密钥。
pub const ALLOWED_MODELS_AUTH: [&str; 3] = ["bearer", "anthropic", "none"];

/// 推荐模型最多带多少个思考档位：与 admin apply 对 endpoint 的上限一致。
const MAX_EFFORT_LEVELS: usize = 16;

/// 上游动态跟踪（M15）：模板可登记的价格 / 模型 / 产品 / 更新日志来源类型。
pub const ALLOWED_SOURCE_KINDS: [&str; 4] = ["price", "model", "product", "changelog"];
const MAX_DATA_SOURCES: usize = 32;
const MAX_SOURCE_ID_CHARS: usize = 64;
const MAX_SOURCE_URL_CHARS: usize = 2048;
const MAX_SOURCE_LABEL_CHARS: usize = 128;
const MAX_SOURCE_HINT_CHARS: usize = 500;

fn default_source_enabled() -> bool {
    true
}

/// 模板里的一个上游数据源（M15.1）：只给管理面跟踪任务登记公开页面，模板本身不抓取。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PresetDataSource {
    pub source_id: String,
    pub kind: String,
    pub url: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub extract_hint: String,
    #[serde(default = "default_source_enabled")]
    pub enabled_by_default: bool,
}

/// 模板里的一个推荐模型：只是建议，新建接入点时预填，人还可以改。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PresetModel {
    pub client: String,
    pub upstream: String,
    #[serde(default)]
    pub context_window: Option<i64>,
    #[serde(default)]
    pub max_output_tokens: Option<i64>,
    #[serde(default)]
    pub input_modalities: Vec<String>,
    /// 思考档位（M2.1 补）：与 endpoint 的 effort_levels 同一套命名规则；空数组表示模板没给。
    #[serde(default)]
    pub effort_levels: Vec<String>,
    #[serde(default)]
    pub effort_default: Option<String>,
}

/// 一个接入方模板。字段含义见 provider-presets.json 顶部的 `_schema`。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Preset {
    pub preset_id: String,
    pub name: String,
    #[serde(default)]
    pub family: Option<String>,
    /// 小标签用的归类（设计 4.3）：official / cloud / aggregator；空壳模板可以不填。
    #[serde(default)]
    pub category: Option<String>,
    pub protocols: Vec<String>,
    /// 按协议面各给一个默认地址：同一家不同协议面地址不同（DeepSeek 就是）。
    pub base_urls: BTreeMap<String, String>,
    pub icon_key: String,
    pub brand_color: String,
    #[serde(default)]
    pub website: Option<String>,
    #[serde(default)]
    pub api_key_url: Option<String>,
    /// 获取模型列表的地址（GET，OpenAI 兼容的 {"data":[{"id":...}]}）；空壳模板可以不填，界面退回 default_models。
    #[serde(default)]
    pub models_url: Option<String>,
    /// 拉模型列表怎么带密钥：bearer / anthropic / none；写了 models_url 就必须写它。
    #[serde(default)]
    pub models_auth: Option<String>,
    #[serde(default)]
    pub default_models: Vec<PresetModel>,
    /// 上游动态跟踪来源（M15.1）；老模板没有这个字段时按空列表处理。
    #[serde(default)]
    pub data_sources: Vec<PresetDataSource>,
}

#[derive(Deserialize)]
struct PresetFile {
    presets: Vec<Preset>,
}

fn parse(text: &str) -> Result<Vec<Preset>, String> {
    let file: PresetFile = serde_json::from_str(text)
        .map_err(|error| format!("provider-presets.json 解析失败：{error}"))?;
    let problems = validate(&file.presets);
    if !problems.is_empty() {
        return Err(problems.join("；"));
    }
    Ok(file.presets)
}

/// 目录自检：形状与约定。新增一家时不必改代码，但下面每一条都得成立。
pub fn validate(presets: &[Preset]) -> Vec<String> {
    let mut problems = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for preset in presets {
        let id = &preset.preset_id;
        if !seen.insert(id.clone()) {
            problems.push(format!("模板 id 重复：{id}"));
        }
        let id_ok = !id.is_empty()
            && id
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_');
        if !id_ok {
            problems.push(format!(
                "模板 id 只能用大写字母以外的小写字母、数字、- 与 _：{id}"
            ));
        }
        if let Some(category) = &preset.category {
            if !ALLOWED_CATEGORIES.contains(&category.as_str()) {
                problems.push(format!(
                    "{id} 的 category 只能是 {}：{category}",
                    ALLOWED_CATEGORIES.join(" / ")
                ));
            }
        }
        if preset.protocols.is_empty() {
            problems.push(format!("{id} 没写 protocols"));
        }
        for protocol in &preset.protocols {
            if !ALLOWED_PROTOCOLS.contains(&protocol.as_str()) {
                problems.push(format!("{id} 的协议面不认识：{protocol}"));
            }
        }
        for protocol in &preset.protocols {
            match preset.base_urls.get(protocol) {
                None => problems.push(format!("{id} 缺 {protocol} 的默认地址")),
                Some(url) => {
                    // custom 是空壳模板，地址留给人填；其余必须 https。
                    if id != "custom" && !url.starts_with("https://") {
                        problems.push(format!("{id} 的 {protocol} 默认地址必须是 https：{url}"));
                    }
                }
            }
        }
        match (&preset.models_url, &preset.models_auth) {
            (Some(url), Some(auth)) => {
                if !url.starts_with("https://") {
                    problems.push(format!("{id} 的 models_url 必须是 https：{url}"));
                }
                if !ALLOWED_MODELS_AUTH.contains(&auth.as_str()) {
                    problems.push(format!(
                        "{id} 的 models_auth 只能是 {}：{auth}",
                        ALLOWED_MODELS_AUTH.join(" / ")
                    ));
                }
            }
            (Some(_), None) => problems.push(format!("{id} 写了 models_url 却没写 models_auth")),
            (None, Some(_)) => problems.push(format!("{id} 写了 models_auth 却没写 models_url")),
            (None, None) => {}
        }
        if !valid_color(&preset.brand_color) {
            problems.push(format!(
                "{id} 的 brand_color 要是 #RRGGBB：{}",
                preset.brand_color
            ));
        }
        if preset.data_sources.len() > MAX_DATA_SOURCES {
            problems.push(format!("{id} 的 data_sources 最多 {MAX_DATA_SOURCES} 条"));
        }
        let mut seen_sources = std::collections::BTreeSet::new();
        for source in &preset.data_sources {
            let source_id = source.source_id.as_str();
            let id_ok = !source_id.is_empty()
                && source_id.len() <= MAX_SOURCE_ID_CHARS
                && source_id
                    .chars()
                    .next()
                    .map(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
                    .unwrap_or(false)
                && source_id
                    .chars()
                    .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_');
            if !id_ok {
                problems.push(format!(
                    "{id} 的数据源编号非法：{source_id}（小写字母或数字开头，只含小写字母、数字、- _，最长 {MAX_SOURCE_ID_CHARS}）"
                ));
            } else if !seen_sources.insert(source_id.to_string()) {
                problems.push(format!("{id} 的数据源编号重复：{source_id}"));
            }
            if !ALLOWED_SOURCE_KINDS.contains(&source.kind.as_str()) {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 类型不合法：{}（只能是 {}）",
                    source.kind,
                    ALLOWED_SOURCE_KINDS.join(" / ")
                ));
            }
            let url = source.url.trim();
            let host_part = url
                .strip_prefix("https://")
                .unwrap_or("")
                .split(['/', '?', '#'])
                .next()
                .unwrap_or("");
            if !url.starts_with("https://")
                || url.len() > MAX_SOURCE_URL_CHARS
                || url.chars().any(|c| c.is_whitespace() || c.is_control())
            {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 网址必须是 https 且不超过 {MAX_SOURCE_URL_CHARS} 字：{}",
                    source.url
                ));
            } else if host_part.contains('@') {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 网址不能内嵌用户名或密码"
                ));
            }
            let label = source.label.trim();
            if label.is_empty() || label.chars().count() > MAX_SOURCE_LABEL_CHARS {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 名称必填且最长 {MAX_SOURCE_LABEL_CHARS} 字"
                ));
            } else if source.label.chars().any(|c| c.is_control()) {
                problems.push(format!("{id} 的数据源 {source_id} 名称不能有控制字符"));
            }
            if source.extract_hint.chars().count() > MAX_SOURCE_HINT_CHARS {
                problems.push(format!(
                    "{id} 的数据源 {source_id} 抽取提示最长 {MAX_SOURCE_HINT_CHARS} 字"
                ));
            } else if source.extract_hint.chars().any(|c| c.is_control()) {
                problems.push(format!("{id} 的数据源 {source_id} 抽取提示不能有控制字符"));
            }
        }
        for model in &preset.default_models {
            if model.client.trim().is_empty() || model.upstream.trim().is_empty() {
                problems.push(format!("{id} 有一个推荐模型缺 client 或 upstream"));
            }
            if model.effort_levels.len() > MAX_EFFORT_LEVELS {
                problems.push(format!(
                    "{id} 的 {} 思考档位最多 {MAX_EFFORT_LEVELS} 个",
                    model.client
                ));
            }
            let mut seen_levels = std::collections::BTreeSet::new();
            for level in &model.effort_levels {
                if !valid_effort_level(level) {
                    problems.push(format!(
                        "{id} 的 {} 有一个不合法档位：{level}（小写字母开头，只能小写字母、数字、- 与 _，最长 32）",
                        model.client
                    ));
                }
                if !seen_levels.insert(level) {
                    problems.push(format!("{id} 的 {} 思考档位重复：{level}", model.client));
                }
            }
            if let Some(default_level) = &model.effort_default {
                if model.effort_levels.is_empty() {
                    problems.push(format!(
                        "{id} 的 {} 写了默认档位 {default_level}，却没给 effort_levels",
                        model.client
                    ));
                } else if !model.effort_levels.contains(default_level) {
                    problems.push(format!(
                        "{id} 的 {} 默认档位 {default_level} 不在 effort_levels 里",
                        model.client
                    ));
                }
            }
        }
    }
    problems
}

/// 与 admin apply 对 endpoint.effort_levels 的规则一致：小写字母开头，小写字母/数字/-/_，最长 32。
fn valid_effort_level(raw: &str) -> bool {
    let mut chars = raw.chars();
    match chars.next() {
        Some(first) if first.is_ascii_lowercase() => {}
        _ => return false,
    }
    raw.len() <= 32
        && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-' || c == '_')
}

fn valid_color(raw: &str) -> bool {
    raw.len() == 7 && raw.starts_with('#') && raw[1..].chars().all(|c| c.is_ascii_hexdigit())
}

fn cache() -> Result<&'static [Preset], String> {
    static CACHE: OnceLock<Result<Vec<Preset>, String>> = OnceLock::new();
    let parsed = CACHE.get_or_init(|| parse(PRESETS_JSON));
    match parsed {
        Ok(list) => Ok(list.as_slice()),
        Err(error) => Err(error.clone()),
    }
}

/// 全部模板。解析失败返回原因——接口据此报 500，不假装目录是空的。
pub fn all() -> Result<&'static [Preset], String> {
    cache()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_shipped_catalog_is_valid() {
        let presets = all().expect("随二进制的目录要能解析通过");
        assert!(presets.len() >= 8, "内置模板至少八家：{}", presets.len());
        for preset in presets {
            assert!(
                !preset.name.trim().is_empty(),
                "{} 缺名字",
                preset.preset_id
            );
            assert!(
                !preset.icon_key.trim().is_empty(),
                "{} 缺图标键",
                preset.preset_id
            );
        }
    }

    #[test]
    fn every_protocol_has_its_own_default_base_url() {
        for preset in all().expect("目录有效") {
            for protocol in &preset.protocols {
                let url = preset
                    .base_urls
                    .get(protocol)
                    .unwrap_or_else(|| panic!("{} 缺 {protocol} 地址", preset.preset_id));
                if preset.preset_id != "custom" {
                    assert!(
                        url.starts_with("https://"),
                        "{} 的 {protocol} 不是 https",
                        preset.preset_id
                    );
                }
            }
        }
    }

    #[test]
    fn the_catalog_carries_the_expected_deepseek_entry() {
        let presets = all().expect("目录有效");
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        assert_eq!(
            deepseek.protocols,
            vec!["anthropic_messages", "openai_chat", "openai_responses"],
            "DeepSeek 的三种协议面（Messages / Chat Completions / Responses）"
        );
        assert_eq!(
            deepseek
                .base_urls
                .get("anthropic_messages")
                .map(String::as_str),
            Some("https://api.deepseek.com/anthropic")
        );
        assert_eq!(
            deepseek.base_urls.get("openai_chat").map(String::as_str),
            Some("https://api.deepseek.com")
        );
        assert_eq!(
            deepseek
                .base_urls
                .get("openai_responses")
                .map(String::as_str),
            Some("https://api.deepseek.com")
        );
        assert!(deepseek
            .default_models
            .iter()
            .any(|model| model.client == "deepseek-v4-pro"));
        assert!(presets
            .iter()
            .all(|preset| preset.preset_id != "no-such-provider"));
    }

    #[test]
    fn bad_catalogs_are_rejected_with_reasons() {
        let not_json = "{ nope";
        assert!(parse(not_json).is_err(), "不是 JSON 就要报错");

        let wrong_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "http://x"}, "icon_key": "k", "brand_color": "#12XZZZ"}]}"##;
        let error = parse(wrong_url).unwrap_err();
        assert!(error.contains("https"), "地址要 https：{error}");
        assert!(error.contains("brand_color"), "颜色形状错也要报：{error}");

        let unknown_protocol = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["grpc"],
            "base_urls": {"grpc": "https://x"}, "icon_key": "k", "brand_color": "#112233"}]}"##;
        let error = parse(unknown_protocol).unwrap_err();
        assert!(error.contains("协议面不认识"), "{error}");

        let unknown_category = r##"{"presets": [{"preset_id": "ok", "name": "n", "category": "vendor",
            "protocols": ["anthropic_messages"], "base_urls": {"anthropic_messages": "https://x"},
            "icon_key": "k", "brand_color": "#112233"}]}"##;
        let error = parse(unknown_category).unwrap_err();
        assert!(error.contains("category"), "小标签写错也要报：{error}");
    }

    /// DeepSeek 的推荐模型要跟随官方 GET /models 的元数据（2026-12-14 实测返回）。
    #[test]
    fn deepseek_models_match_the_published_metadata() {
        let presets = all().expect("目录有效");
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        for model in &deepseek.default_models {
            assert_eq!(
                model.context_window,
                Some(1_048_576),
                "{} 的上下文",
                model.client
            );
            assert_eq!(
                model.max_output_tokens,
                Some(393_216),
                "{} 的输出上限",
                model.client
            );
            assert_eq!(
                model.effort_levels,
                vec!["low", "high", "max"],
                "{} 的思考档位",
                model.client
            );
            assert_eq!(
                model.effort_default.as_deref(),
                Some("high"),
                "{} 的默认档位",
                model.client
            );
        }
        let flash = deepseek
            .default_models
            .iter()
            .find(|model| model.client == "deepseek-flash")
            .expect("有 deepseek-flash");
        assert_eq!(
            flash.input_modalities,
            vec!["text", "image"],
            "flash 支持图片"
        );
        let pro = deepseek
            .default_models
            .iter()
            .find(|model| model.client == "deepseek-v4-pro")
            .expect("有 deepseek-v4-pro");
        assert_eq!(pro.input_modalities, vec!["text"], "v4-pro 仅文本");
    }

    /// 智谱两种接入方式各一份模板：协议面相同、Chat 地址与取 Key 页不同，模型参数按官方模型页。
    #[test]
    fn zhipu_splits_standard_api_and_coding_plan() {
        let presets = all().expect("目录有效");
        let standard = presets
            .iter()
            .find(|preset| preset.preset_id == "zhipu")
            .expect("内置要包含智谱标准 API");
        let coding = presets
            .iter()
            .find(|preset| preset.preset_id == "zhipu-coding")
            .expect("内置要包含智谱 Coding Plan");

        for preset in [standard, coding] {
            assert_eq!(
                preset.protocols,
                vec!["anthropic_messages", "openai_chat", "openai_responses"],
                "{} 的三种协议面",
                preset.preset_id
            );
            assert_eq!(
                preset
                    .base_urls
                    .get("anthropic_messages")
                    .map(String::as_str),
                Some("https://open.bigmodel.cn/api/anthropic"),
                "{} 的 Anthropic 地址",
                preset.preset_id
            );
            assert_eq!(
                preset.base_urls.get("openai_responses").map(String::as_str),
                Some("https://open.bigmodel.cn/api/v1"),
                "{} 的 Responses 地址",
                preset.preset_id
            );
            let model = &preset.default_models[0];
            assert_eq!(model.client, "glm-5.4");
            assert_eq!(model.context_window, Some(1_000_000));
            assert_eq!(model.max_output_tokens, Some(131_072));
            assert_eq!(model.effort_levels, vec!["low", "high", "max"]);
            assert_eq!(model.effort_default.as_deref(), Some("max"));
            assert_eq!(
                model.input_modalities,
                vec!["text", "image", "video", "file"]
            );
        }
        // 区分两家的地方：名字、Chat 地址、取 Key 页面
        assert_eq!(
            standard.base_urls.get("openai_chat").map(String::as_str),
            Some("https://open.bigmodel.cn/api/paas/v4")
        );
        assert_eq!(
            coding.base_urls.get("openai_chat").map(String::as_str),
            Some("https://open.bigmodel.cn/api/coding/paas/v4")
        );
        assert_ne!(standard.name, coding.name);
        assert_ne!(standard.api_key_url, coding.api_key_url);
        // 模型列表地址也按各自端点：标准 /api/paas/v4/models vs Coding Plan /api/coding/paas/v4/models
        assert_eq!(
            standard.models_url.as_deref(),
            Some("https://open.bigmodel.cn/api/paas/v4/models")
        );
        assert_eq!(
            coding.models_url.as_deref(),
            Some("https://open.bigmodel.cn/api/coding/paas/v4/models")
        );
        assert_eq!(standard.models_auth.as_deref(), Some("bearer"));
        assert_eq!(coding.models_auth.as_deref(), Some("bearer"));
    }

    #[test]
    fn models_list_fields_must_be_https_and_pair_with_auth() {
        let only_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "https://x/models"}]}"##;
        assert!(parse(only_url).unwrap_err().contains("models_auth"));
        let only_auth = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_auth": "bearer"}]}"##;
        assert!(parse(only_auth).unwrap_err().contains("models_url"));
        let bad_auth = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "https://x/models", "models_auth": "basic"}]}"##;
        assert!(parse(bad_auth).unwrap_err().contains("models_auth"));
        let bad_url = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "models_url": "http://x/models", "models_auth": "bearer"}]}"##;
        assert!(parse(bad_url).unwrap_err().contains("https"));
    }

    /// 默认档位不在档位表里：解析阶段就要报出来。
    #[test]
    fn effort_default_must_be_one_of_the_levels() {
        let bad = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "default_models": [{"client": "m", "upstream": "m", "effort_levels": ["low"], "effort_default": "high"}]}]}"##;
        let error = parse(bad).unwrap_err();
        assert!(error.contains("默认档位"), "{error}");
    }

    /// 除了空壳的自定义模板，随二进制的每家都要有小标签（设计 4.3 的官方 / 云厂商 / 聚合网关）。
    #[test]
    fn shipped_catalog_labels_every_vendor() {
        for preset in all().expect("目录有效") {
            if preset.preset_id == "custom" {
                continue;
            }
            let category = preset
                .category
                .as_deref()
                .unwrap_or_else(|| panic!("{} 缺 category", preset.preset_id));
            assert!(
                ALLOWED_CATEGORIES.contains(&category),
                "{} 的 category 不合法：{category}",
                preset.preset_id
            );
        }
    }

    #[test]
    fn shipped_catalog_registers_tracking_sources() {
        let presets = all().expect("目录有效");
        let mut kinds = std::collections::BTreeSet::new();
        for id in [
            "deepseek",
            "openrouter",
            "zhipu",
            "zhipu-coding",
            "moonshot",
        ] {
            let preset = presets
                .iter()
                .find(|preset| preset.preset_id == id)
                .unwrap_or_else(|| panic!("内置要包含 {id}"));
            assert!(!preset.data_sources.is_empty(), "{id} 应登记跟踪来源");
            for source in &preset.data_sources {
                assert!(ALLOWED_SOURCE_KINDS.contains(&source.kind.as_str()));
                assert!(source.url.starts_with("https://"));
                kinds.insert(source.kind.clone());
            }
        }
        for kind in ALLOWED_SOURCE_KINDS {
            assert!(kinds.contains(kind), "首批模板应覆盖来源类型 {kind}");
        }
        let deepseek = presets
            .iter()
            .find(|preset| preset.preset_id == "deepseek")
            .expect("内置要包含 DeepSeek");
        let price = deepseek
            .data_sources
            .iter()
            .find(|source| source.source_id == "price")
            .expect("DeepSeek 应有价格来源");
        assert!(price.enabled_by_default);
        assert!(price.url.contains("api-docs.deepseek.com"));
    }

    #[test]
    fn old_templates_without_data_sources_stay_compatible() {
        let old = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233"}]}"##;
        let parsed = parse(old).expect("老模板缺 data_sources 也要能解析");
        assert!(parsed[0].data_sources.is_empty());
        let with_source = r##"{"presets": [{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {"anthropic_messages": "https://x"}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{"source_id": "price", "kind": "price", "url": "https://x/pricing", "label": "价格"}]}]}"##;
        let parsed = parse(with_source).expect("只写必填字段的数据源应能解析");
        assert_eq!(parsed[0].data_sources.len(), 1);
        assert!(parsed[0].data_sources[0].enabled_by_default);
        assert_eq!(parsed[0].data_sources[0].extract_hint, "");
    }

    #[test]
    fn bad_data_sources_are_rejected() {
        let cases = [
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "a"}, {"source_id": "price", "kind": "product", "url": "https://x/q", "label": "b"}]"##,
                "重复",
            ),
            (
                r##"[{"source_id": "price", "kind": "bogus", "url": "https://x/p", "label": "a"}]"##,
                "类型不合法",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "http://x/p", "label": "a"}]"##,
                "https",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://user:pass@x/p", "label": "a"}]"##,
                "用户名或密码",
            ),
            (
                r##"[{"source_id": "Bad Id", "kind": "price", "url": "https://x/p", "label": "a"}]"##,
                "数据源编号非法",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": ""}]"##,
                "名称",
            ),
            (
                r##"[{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "x", "extract_hint": "bad\u0001"}]"##,
                "抽取提示",
            ),
        ];
        for (sources, fragment) in cases {
            let raw = format!(
                r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
                "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
                "data_sources": {sources}}}]}}"##
            );
            let error = parse(&raw).unwrap_err();
            assert!(error.contains(fragment), "期望 {fragment} 实际 {error}");
        }
        let long_label = "长".repeat(129);
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "{long_label}"}}]}}]}}"##
        );
        assert!(parse(&raw).unwrap_err().contains("名称"));
        let long_hint = "h".repeat(501);
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{{"source_id": "price", "kind": "price", "url": "https://x/p", "label": "a", "extract_hint": "{long_hint}"}}]}}]}}"##
        );
        assert!(parse(&raw).unwrap_err().contains("抽取提示"));
        let many: Vec<String> = (0..33)
            .map(|i| {
                format!(
                    r#"{{"source_id": "s{i}", "kind": "price", "url": "https://x/p{i}", "label": "l{i}"}}"#
                )
            })
            .collect();
        let raw = format!(
            r##"{{"presets": [{{"preset_id": "ok", "name": "n", "protocols": ["anthropic_messages"],
            "base_urls": {{"anthropic_messages": "https://x"}}, "icon_key": "k", "brand_color": "#112233",
            "data_sources": [{}]}}]}}"##,
            many.join(",")
        );
        assert!(parse(&raw).unwrap_err().contains("最多 32"));
    }
}
