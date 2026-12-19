"""account_forms：WRITE_KINDS 对应域的表单定义（字段与文案与原注册表逐字一致）。"""

from __future__ import annotations

from server.chat.forms.common import (
    ACCOUNT_ROLE_OPTIONS,
    _field,
)


def build(prefills: dict) -> dict:
    return {
        "account_create": {
            "title": "新建账号",
            "description": "创建内部或外部账号。提交后弹出确认框；确认后生成一次性邀请链接，链接只在面板提示中出现一次，不发进对话记录。",
            "op": "account.create",
            "prefill": prefills["prefill_account_create"],
            "summary": "创建内部 / 外部账号并生成一次性邀请链接。出表单，不直接创建。",
            "properties": {
                "login_name": {"type": "string", "description": "登录名（必填，唯一）"},
                "kind": {"type": "string", "enum": ["internal", "external"], "description": "账号类型，默认 internal"},
                "role": {"type": "string", "enum": [role for role, _ in ACCOUNT_ROLE_OPTIONS], "description": "内部账号初始角色，默认 internal_readonly"},
                "display_name": {"type": "string", "description": "展示名（可选）"},
            },
            "required": [],
            "submit_label": "下一步：确认创建",
            "fields": [
                _field("login_name", "登录名", required=True, placeholder="zhangsan 或邮箱"),
                _field("kind", "账号类型", required=True, kind="select", options=(("internal", "内部账号"), ("external", "外部账号"))),
                _field("role", "初始角色（仅内部账号使用）", kind="select", options=ACCOUNT_ROLE_OPTIONS, help_text="外部账号不分配内部角色；默认内部只读"),
                _field("display_name", "展示名（可选）", placeholder="张三"),
            ],
        },
        "account_disable": {
            "title": "停用账号",
            "description": "停用后该账号全部会话立即撤销，下一个请求即失效；之后可启用恢复。",
            "op": "account.disable",
            "prefill": prefills["prefill_account_disable"],
            "summary": "停用一个账号（立即撤销其全部会话）。出表单，确认后才停用。",
            "properties": {"id": {"type": "string", "description": "账号编号"}},
            "required": ["id"],
            "submit_label": "下一步：确认停用",
            "fields": [
                _field("id", "账号编号", required=True, placeholder="u-1"),
                _field("login_name", "登录名（只读展示）", placeholder=""),
                _field("kind_text", "账号类型（只读展示）", placeholder=""),
                _field("role_text", "当前角色（只读展示）", placeholder=""),
                _field("status_text", "当前状态（只读展示）", placeholder=""),
            ],
        },
        "account_enable": {
            "title": "启用账号",
            "description": "恢复已停用账号：有密码的恢复为已激活，未激活的回到待激活。",
            "op": "account.enable",
            "prefill": prefills["prefill_account_enable"],
            "summary": "启用一个已停用账号。出表单，确认后才启用。",
            "properties": {"id": {"type": "string", "description": "账号编号"}},
            "required": ["id"],
            "submit_label": "下一步：确认启用",
            "fields": [
                _field("id", "账号编号", required=True, placeholder="u-1"),
                _field("login_name", "登录名（只读展示）", placeholder=""),
                _field("kind_text", "账号类型（只读展示）", placeholder=""),
                _field("role_text", "当前角色（只读展示）", placeholder=""),
                _field("status_text", "当前状态（只读展示）", placeholder=""),
            ],
        },
        "account_role": {
            "title": "修改账号角色",
            "description": "只适用于内部账号；改角色会撤销目标全部会话，且不能降级最后一个启用的平台超管。",
            "op": "account.role",
            "prefill": prefills["prefill_account_role"],
            "summary": "修改内部账号的角色（四类 V1.0 可分配角色）。出表单，确认后才生效。",
            "properties": {"id": {"type": "string", "description": "账号编号"}, "role": {"type": "string", "enum": [role for role, _ in ACCOUNT_ROLE_OPTIONS], "description": "新角色"}},
            "required": ["id"],
            "submit_label": "下一步：确认改角色",
            "fields": [
                _field("id", "账号编号", required=True, placeholder="u-1"),
                _field("login_name", "登录名（只读展示）", placeholder=""),
                _field("role_text", "当前角色（只读展示）", placeholder=""),
                _field("role", "新角色", required=True, kind="select", options=ACCOUNT_ROLE_OPTIONS),
            ],
        },
        "account_invite": {
            "title": "重发邀请",
            "description": "仅待激活或已停用账号可重发邀请；旧邀请失效，生成新的 7 天一次性链接，只在面板提示出现一次。",
            "op": "account.invite",
            "prefill": prefills["prefill_account_invite"],
            "summary": "给待激活或已停用账号重发一次性邀请链接。出表单，确认后生成。",
            "properties": {"id": {"type": "string", "description": "账号编号"}},
            "required": ["id"],
            "submit_label": "下一步：确认重发邀请",
            "fields": [
                _field("id", "账号编号", required=True, placeholder="u-1"),
                _field("login_name", "登录名（只读展示）", placeholder=""),
                _field("status_text", "当前状态（只读展示）", placeholder=""),
            ],
        },
        "account_reset_password": {
            "title": "重置账号密码",
            "description": "仅已激活账号可重置；确认框里输入你当前的管理员密码与新临时密码。成功后强制下次登录改密并撤销目标全部会话，密码不进对话与日志。",
            "op": "account.reset_password",
            "prefill": prefills["prefill_account_reset_password"],
            "summary": "管理员重置已激活账号密码（需当前管理员密码再认证）。出表单，确认框里填密码，不写库。",
            "properties": {"id": {"type": "string", "description": "账号编号"}},
            "required": ["id"],
            "submit_label": "下一步：确认重置密码",
            "fields": [
                _field("id", "账号编号", required=True, placeholder="u-1"),
                _field("login_name", "登录名（只读展示）", placeholder=""),
                _field("status_text", "当前状态（只读展示）", placeholder=""),
                _field("hint", "说明（只读展示）", placeholder=""),
            ],
        },
        "backup": {
            "title": "立即备份",
            "description": "立即生成一份数据库快照写入所有备份目录；恢复只在停机窗口走命令行 admin restore，网页不提供恢复。",
            "op": "backup.run",
            "prefill": prefills["prefill_backup"],
            "summary": "出立即备份确认表单，确认后调用管理面备份接口生成带清单与 SHA-256 的快照包。",
            "properties": {},
            "required": [],
            "submit_label": "下一步：确认备份",
            "fields": [
                _field("scope", "将执行（只读展示）", placeholder=""),
            ],
        },
    }
