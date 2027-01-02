use super::*;
use crate::identity::{Organization, Subject, VirtualKey};

fn key_with(project: Option<&str>, application: Option<&str>, tool: Option<&str>) -> VirtualKey {
    VirtualKey {
        id: "k1".into(),
        tenant: "t1".into(),
        active: true,
        default_project_ref: project.map(str::to_string),
        default_application_ref: application.map(str::to_string),
        default_tool_ref: tool.map(str::to_string),
        model_allowlist: None,
    }
}

fn resolved() -> ResolvedKey {
    ResolvedKey {
        key: key_with(Some("proj-key"), Some("app-key"), Some("tool-key")),
        subject: Subject {
            id: "u1".into(),
            tenant: "t1".into(),
            subject_type: SubjectKind::Person,
            organization_ref: "o1".into(),
            active: true,
        },
        organization: Organization {
            id: "o1".into(),
            tenant: "t1".into(),
            org_type: OrgKind::Internal,
            active: true,
        },
        user_ref: Some("u1".into()),
        team_ref: None,
        project_ref: None,
        agent_ref: None,
        key_type: KeyType::Personal,
        organization_model_limit: None,
        team_model_limit: None,
        project_model_limit: None,
    }
}

// ─── 格式 ───

#[test]
fn blank_is_missing_not_invalid() {
    assert_eq!(classify_attribution(""), AttributionValue::Missing);
    assert_eq!(classify_attribution("   "), AttributionValue::Missing);
    assert_eq!(classify_attribution("\t\n"), AttributionValue::Missing);
}

#[test]
fn allowed_charset_is_valid() {
    for v in ["payment-gateway", "IDE_1", "a.b/c:d", "Z"] {
        assert_eq!(classify_attribution(v), AttributionValue::Valid, "{v}");
    }
}

#[test]
fn illegal_charset_is_invalid() {
    for v in ["has space", "中文项目", "a;b", "a?b=1", "x@y"] {
        assert_eq!(classify_attribution(v), AttributionValue::Invalid, "{v}");
    }
}

#[test]
fn length_bound_is_64_bytes() {
    let ok = "a".repeat(64);
    let too_long = "a".repeat(65);
    assert_eq!(classify_attribution(&ok), AttributionValue::Valid);
    assert_eq!(classify_attribution(&too_long), AttributionValue::Invalid);
    // 多字节字符即使字节数达标也因字符集被拒。
    let multibyte = "项".repeat(10);
    assert_eq!(classify_attribution(&multibyte), AttributionValue::Invalid);
}

#[test]
fn valid_value_is_trimmed() {
    assert_eq!(valid_value("  proj-1  ").as_deref(), Some("proj-1"));
}

// ─── 合并 ───

#[test]
fn request_valid_overrides_key() {
    let mut d = AttributionDiscards::default();
    let a = merge_attribution(Some("proj-req"), Some("proj-key"), &mut d);
    assert_eq!(a.value.as_deref(), Some("proj-req"));
    assert_eq!(a.source, Some(AttributionSource::Request));
    assert_eq!(d.invalid_request_values, 0);
}

#[test]
fn missing_request_falls_back_to_key() {
    for raw in [None, Some(""), Some("   ")] {
        let mut d = AttributionDiscards::default();
        let a = merge_attribution(raw, Some("proj-key"), &mut d);
        assert_eq!(a.value.as_deref(), Some("proj-key"));
        assert_eq!(a.source, Some(AttributionSource::Key));
        assert_eq!(d.invalid_request_values, 0, "空值不是非法值: {raw:?}");
    }
}

#[test]
fn invalid_request_does_not_override_key_and_counts() {
    let mut d = AttributionDiscards::default();
    let a = merge_attribution(Some("bad value"), Some("proj-key"), &mut d);
    assert_eq!(a.value.as_deref(), Some("proj-key"));
    assert_eq!(a.source, Some(AttributionSource::Key));
    assert_eq!(d.invalid_request_values, 1);
}

#[test]
fn invalid_request_without_binding_is_null() {
    let mut d = AttributionDiscards::default();
    let a = merge_attribution(Some("bad value"), None, &mut d);
    assert_eq!(a, Attribution::default());
    assert_eq!(d.invalid_request_values, 1);
}

#[test]
fn no_request_no_binding_is_null() {
    let mut d = AttributionDiscards::default();
    assert_eq!(
        merge_attribution(None, None, &mut d),
        Attribution::default()
    );
}

#[test]
fn invalid_key_binding_is_treated_as_unbound() {
    let mut d = AttributionDiscards::default();
    let a = merge_attribution(None, Some("bad binding"), &mut d);
    assert_eq!(a, Attribution::default());
    assert_eq!(
        d.invalid_request_values, 0,
        "库里的非法绑定不计入调用端丢弃"
    );
}

#[test]
fn three_fields_merge_independently() {
    let key = key_with(Some("app-shared"), Some("app-key"), Some("tool-key"));
    let (a, d) = merge_attributions(
        RequestAttributionInput {
            project: Some("proj-req"),
            application: Some("   "),
            tool: Some("bad tool"),
        },
        &key,
    );
    assert_eq!(a.project.value.as_deref(), Some("proj-req"));
    assert_eq!(a.project.source, Some(AttributionSource::Request));
    assert_eq!(a.application.value.as_deref(), Some("app-key"));
    assert_eq!(a.application.source, Some(AttributionSource::Key));
    // tool 非法 → 回退到 key 绑定
    assert_eq!(a.tool.value.as_deref(), Some("tool-key"));
    assert_eq!(a.tool.source, Some(AttributionSource::Key));
    assert_eq!(d.invalid_request_values, 1);
}

// ─── token 归一化 ───

#[test]
fn not_captured_forces_null_tokens() {
    let partial = TokenUsage {
        tokens_in: Some(10),
        tokens_out: None,
        cached_tokens: Some(3),
    };
    assert_eq!(partial.state(), UsageState::NotCaptured);
    assert_eq!(partial.normalized(), TokenUsage::default());
}

#[test]
fn real_zero_is_captured_not_null() {
    let zero = TokenUsage {
        tokens_in: Some(0),
        tokens_out: Some(0),
        cached_tokens: Some(0),
    };
    assert_eq!(zero.state(), UsageState::Captured);
    let n = zero.normalized();
    assert_eq!(n.tokens_in, Some(0), "真实 0 值不得被抹成 null");
}

// ─── finish ───

fn record() -> CallRecord {
    let key = key_with(Some("proj-key"), None, None);
    let (attributions, discards) = merge_attributions(RequestAttributionInput::default(), &key);
    CallRecord::new(
        "2026-12-08T00:00:00Z".into(),
        "req-1".into(),
        resolved(),
        attributions,
        discards,
    )
}

#[test]
fn served_attempt_sets_provider() {
    let mut r = record();
    r.served = true;
    r.upstream_host = Some("api.deepseek.com".into());
    r.served_model = Some("deepseek-chat".into());
    match r.finish(12, Some(3), 200) {
        Finish::Fact(f) => {
            assert_eq!(f.provider.as_deref(), Some("api.deepseek.com"));
            assert_eq!(f.model, "deepseek-chat");
            assert_eq!(f.status_code, 200);
            assert_eq!(f.tenant_id, "t1");
            assert_eq!(f.virtual_key_id, "k1");
            assert_eq!(f.org_id, "o1");
            assert_eq!(f.usage_state, UsageState::NotCaptured);
        }
        other => panic!("expected fact: {other:?}"),
    }
}

#[test]
fn unserved_attempt_has_null_provider() {
    let mut r = record();
    r.requested_model = Some("deepseek-chat".into());
    match r.finish(5, None, 502) {
        Finish::Fact(f) => {
            assert_eq!(f.provider, None);
            assert_eq!(f.model, "deepseek-chat");
            assert_eq!(f.status_code, 502);
            assert_eq!(f.ttft_ms, None);
        }
        other => panic!("expected fact: {other:?}"),
    }
}

#[test]
fn served_model_wins_over_requested_model() {
    let mut r = record();
    r.served = true;
    r.served_model = Some("actual-model".into());
    r.requested_model = Some("requested-model".into());
    match r.finish(1, None, 200) {
        Finish::Fact(f) => assert_eq!(f.model, "actual-model"),
        other => panic!("expected fact: {other:?}"),
    }
}

#[test]
fn missing_model_yields_no_fact() {
    let r = record();
    assert_eq!(r.finish(1, None, 200), Finish::MissingModel);
    let mut blank = record();
    blank.requested_model = Some("   ".into());
    assert_eq!(blank.finish(1, None, 200), Finish::MissingModel);
}
