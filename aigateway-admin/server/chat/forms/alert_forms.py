"""alert_forms：告警通知渠道 / 规则 / 静默 / 事件确认 / 立即评估的写表单（M12.12）。"""

from __future__ import annotations

from server.chat.forms.common import _field
from server.system.alerts import CHANNEL_KINDS, RULE_KINDS

_CHANNEL_KIND_LABELS = {
    "webhook": "Webhook",
    "feishu": "飞书",
    "wecom": "企业微信",
    "email": "邮件",
}
_RULE_KIND_LABELS = {
    "quota_threshold": "配额阈值",
    "cost_anomaly": "成本异常",
    "upstream_failure": "上游故障",
    "credential_expiry": "凭证到期",
    "security": "安全通知",
    "onboarding_failure": "入驻任务失败",
    "tracking_failure": "上游跟踪失败",
}
CHANNEL_KIND_OPTIONS = tuple((kind, _CHANNEL_KIND_LABELS.get(kind, kind)) for kind in CHANNEL_KINDS)
RULE_KIND_OPTIONS = tuple((kind, _RULE_KIND_LABELS.get(kind, kind)) for kind in RULE_KINDS)


def build(prefills: dict) -> dict:
    return {
        "alert_channel_upsert": {
            "title": "新建 / 修改通知渠道",
            "description": "通知渠道只保存环境变量名（url_ref / password_ref），不保存明文 URL 或口令；保存后立即生效。",
            "op": "alert.channel.upsert",
            "prefill": prefills["prefill_alert_channel_upsert"],
            "summary": "新建或修改告警通知渠道（Webhook / 飞书 / 企业微信 / 邮件）；出表单，人确认后才保存。",
            "properties": {
                "id": {"type": "string", "description": "渠道编号（小写字母、数字、-、_，1–64）"},
                "kind": {"type": "string", "enum": list(CHANNEL_KINDS), "description": "渠道类型"},
                "name": {"type": "string", "description": "渠道名称，最长 64 字"},
                "enabled": {"type": "boolean", "description": "是否启用"},
            },
            "required": ["id", "kind", "name"],
            "submit_label": "下一步：确认保存渠道",
            "fields": [
                _field("id", "渠道编号", required=True, placeholder="ops-webhook"),
                _field("kind", "渠道类型", required=True, kind="select", options=CHANNEL_KIND_OPTIONS),
                _field("name", "渠道名称", required=True, placeholder="运维告警群"),
                _field("enabled", "启用", kind="checkbox"),
                _field("url_ref", "回调地址环境变量名（非邮件渠道）", placeholder="AGW_NOTIFY_WEBHOOK_URL", help_text="只填环境变量名，不填明文 URL"),
                _field("host", "SMTP 主机（邮件渠道）", placeholder="smtp.example.com"),
                _field("port", "SMTP 端口（邮件渠道）", placeholder="465"),
                _field("username", "SMTP 用户名（可选）", placeholder="alerts@example.com"),
                _field("password_ref", "SMTP 口令环境变量名（邮件渠道）", placeholder="AGW_NOTIFY_SMTP_PASSWORD"),
                _field("from", "发件人邮箱（邮件渠道）", placeholder="alerts@example.com"),
                _field("to", "收件人邮箱（邮件渠道，逗号分隔）", placeholder="ops@example.com, finance@example.com"),
                _field("tls", "传输加密（邮件渠道）", kind="select", options=(("ssl", "SSL"), ("starttls", "STARTTLS"), ("none", "不加密"))),
            ],
        },
        "alert_rule_upsert": {
            "title": "新建 / 修改告警规则",
            "description": "配置各类告警的阈值、通知渠道、额外收件人与内部订阅角色；保存后立即影响后续评估。",
            "op": "alert.rule.upsert",
            "prefill": prefills["prefill_alert_rule_upsert"],
            "summary": "新建或修改告警规则（配额阈值 / 成本异常 / 上游故障 / 凭证到期 / 安全 / 入驻 / 跟踪）；出表单，人确认后才保存。",
            "properties": {
                "id": {"type": "string", "description": "规则编号（小写字母、数字、-、_，1–64）"},
                "kind": {"type": "string", "enum": list(RULE_KINDS), "description": "规则类型"},
                "name": {"type": "string", "description": "规则名称，最长 64 字"},
                "enabled": {"type": "boolean", "description": "是否启用"},
            },
            "required": ["id", "kind", "name"],
            "submit_label": "下一步：确认保存规则",
            "fields": [
                _field("id", "规则编号", required=True, placeholder="quota-default"),
                _field("kind", "规则类型", required=True, kind="select", options=RULE_KIND_OPTIONS),
                _field("name", "规则名称", required=True, placeholder="配额阈值告警"),
                _field("enabled", "启用", kind="checkbox"),
                _field("channel_ids", "通知渠道编号（逗号分隔，留空 = 全部启用渠道）", placeholder="ops-webhook"),
                _field("recipients", "额外收件人邮箱（逗号分隔）", placeholder="ops@example.com"),
                _field("subscriber_roles", "订阅角色（逗号分隔：platform_admin,ops,cost_admin,internal_readonly）", placeholder="ops,cost_admin"),
                _field("config_json", "规则配置 JSON（对象）", kind="textarea", placeholder='{"thresholds": [50, 80, 100]}'),
            ],
        },
        "alert_silence_add": {
            "title": "新建告警静默窗口",
            "description": "静默窗口内命中的告警仍记录事件，但不发送通知；可选限定告警类型，留空表示全部类型。",
            "op": "alert.silence.add",
            "prefill": prefills["prefill_alert_silence_add"],
            "summary": "创建一个告警静默窗口（理由、持续小时、告警类型）；出表单，人确认后才创建。",
            "properties": {
                "reason": {"type": "string", "description": "静默理由，最长 500 字"},
                "hours": {"type": "number", "description": "持续小时数"},
                "kinds": {"type": "string", "description": "告警类型，逗号分隔；留空表示全部"},
            },
            "required": ["reason", "hours"],
            "submit_label": "下一步：确认创建静默",
            "fields": [
                _field("reason", "静默理由", required=True, placeholder="计划内维护窗口"),
                _field("hours", "持续小时数", required=True, placeholder="1", help_text="例如 1、2.5、24"),
                _field("kinds", "静默类型（逗号分隔，留空 = 全部）", placeholder="quota_threshold,cost_anomaly"),
            ],
        },
        "alert_silence_end": {
            "title": "立即结束静默窗口",
            "description": "把静默窗口的结束时间改为当前时刻；之后命中告警会恢复发送通知。",
            "op": "alert.silence.end",
            "prefill": prefills["prefill_alert_silence_end"],
            "summary": "立即结束一个告警静默窗口；出表单，人确认后才结束。",
            "properties": {"silence_id": {"type": "string", "description": "静默窗口编号"}},
            "required": ["silence_id"],
            "submit_label": "下一步：确认结束静默",
            "fields": [
                _field("silence_id", "静默窗口编号", required=True, placeholder="sil_…"),
                _field("reason_text", "理由（只读展示）"),
                _field("ends_at", "当前结束时间（只读展示）"),
            ],
        },
        "alert_event_ack": {
            "title": "确认告警事件",
            "description": "把未确认的告警事件标记为已确认，只改事件状态，不删除事件与投递记录。",
            "op": "alert.event.ack",
            "prefill": prefills["prefill_alert_event_ack"],
            "summary": "确认一条告警事件；出表单，人确认后才标记。",
            "properties": {"event_id": {"type": "string", "description": "告警事件编号"}},
            "required": ["event_id"],
            "submit_label": "下一步：确认告警事件",
            "fields": [
                _field("event_id", "告警事件编号", required=True, placeholder="12"),
                _field("title_text", "标题（只读展示）"),
                _field("kind_text", "类型（只读展示）"),
                _field("status_text", "当前状态（只读展示）"),
            ],
        },
        "alert_evaluate": {
            "title": "立即评估告警规则",
            "description": "按当前规则计算并生成去重后的告警事件；可能触发通知投递，不修改规则与静默配置。",
            "op": "alert.evaluate",
            "prefill": prefills["prefill_alert_evaluate"],
            "summary": "立即执行一次告警规则评估；出确认表单，确认后才评估与投递通知。",
            "properties": {},
            "required": [],
            "submit_label": "下一步：确认评估",
            "fields": [
                _field("scope", "将执行（只读展示）", placeholder=""),
            ],
        },
    }
