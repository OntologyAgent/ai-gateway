//! admin_apply · 报告的输出视图：带明文的那一条变更只在签发成功的报告出口出现。

use super::*;

// ─── 报告的输出视图（明文唯一的出口）──────────────────────────────────────────

/// 报告写往标准输出之前转成的视图。字段与 [`Report`] 一一对应，只多一处：
/// 带明文的那条改动序列化出 `secret`。全文件 `expose()` 只有两处调用，这里是其中之一，
/// 另一处在 [`SealedKey::issue`]（从明文算哈希与前缀）。
///
/// 两个 `From` 都按值解构：以后给 `Report` / `Change` 加字段而这里没跟上，编译不过，两份不会漂移。
#[derive(Serialize)]
pub(super) struct OutputReport {
    pub(super) ok: bool,
    pub(super) mode: String,
    pub(super) change_id: String,
    pub(super) replayed: bool,
    pub(super) exit_code: i32,
    pub(super) changes: Vec<OutputChange>,
    pub(super) errors: Vec<String>,
    pub(super) reload_required: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) write_blocked: Option<String>,
    #[serde(skip_serializing_if = "no_notes")]
    pub(super) notes: Option<Vec<String>>,
}

#[derive(Serialize)]
pub(super) struct OutputChange {
    pub(super) op: String,
    pub(super) id: String,
    pub(super) before: Option<serde_json::Value>,
    pub(super) after: Option<serde_json::Value>,
    /// 明文。只有 apply 第一次成功签发的那一条才有。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) secret: Option<Exposed>,
    /// #481：组织删除的影响清单。
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) org_delete: Option<serde_json::Value>,
}

/// 只为序列化明文而存在的包装：不产出中间的明文副本，直接写进输出缓冲。
pub(super) struct Exposed(SecretString);

impl Serialize for Exposed {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        // `expose()` 调用处 2／2：报告写往标准输出的唯一出口。
        serializer.serialize_str(self.0.expose())
    }
}

impl From<Report> for OutputReport {
    fn from(report: Report) -> Self {
        let Report {
            ok,
            mode,
            change_id,
            replayed,
            exit_code,
            changes,
            errors,
            reload_required,
            write_blocked,
            notes,
            org_deletes,
        } = report;
        Self {
            ok,
            mode,
            change_id,
            replayed,
            exit_code,
            changes: changes
                .into_iter()
                .enumerate()
                .map(|(index, change)| {
                    OutputChange::from_change(change, org_deletes.get(&index).cloned())
                })
                .collect(),
            errors,
            reload_required,
            write_blocked,
            notes,
        }
    }
}

impl OutputChange {
    pub(super) fn from_change(change: Change, org_delete: Option<serde_json::Value>) -> Self {
        let Change {
            op,
            id,
            before,
            after,
            secret,
        } = change;
        Self {
            op,
            id,
            before,
            after,
            secret: secret.map(Exposed),
            org_delete,
        }
    }
}

/// 报告写往标准输出的唯一出口：转成输出视图再序列化。`maybe_run` 里三处打印都走它
/// （两处提前返回的报告没有改动明细，本来就不可能有明文）。除签发成功那一条的 `secret` 之外，
/// 任何路径序列化出来的报告都不含明文——`Change` 的 `secret` 字段本身不序列化。
pub(super) fn stdout_report(report: Report) -> String {
    serde_json::to_string(&OutputReport::from(report)).unwrap_or_default()
}
