"""WP02 T008：邀请模板默认值、校验、转义、渲染与版本测试（标准库 unittest）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from server.auth.store import AuthStore
from server.onboarding import templates
from server.onboarding.templates import (
    ALLOWED_VARIABLES,
    TEMPLATE_KEYS,
    TemplateError,
    default_templates,
    init_default_templates,
    render_template,
    reset_template,
    save_template,
    validate_public_base_url,
    validate_template,
)
from server.onboarding.store import OnboardingStore


class FakeClock:
    def __init__(self, start=1_800_000_000.0):
        self.t = float(start)

    def __call__(self):
        return self.t


BASE_URL = "https://admin.example.com"

VALID_HTML = (
    '<p>你好 {{recipient_email}}</p>'
    '<p><a href="{{invitation_link}}">接受邀请</a></p>'
    "<p>支持：{{ support_contact }}</p>"
)
VALID_TEXT = "你好 {{recipient_email}}\n接受邀请：{{ invitation_link }}"


def _template(subject="[{{site_name}}] 邀请", html=VALID_HTML, text=VALID_TEXT):
    return {"subject": subject, "html_body": html, "text_body": text}


class TemplateValidationTests(unittest.TestCase):
    def test_default_templates_cover_three_keys_and_validate(self):
        defaults = default_templates()
        self.assertEqual(set(defaults), set(TEMPLATE_KEYS))
        self.assertEqual(set(TEMPLATE_KEYS), {"account_invite", "organization_invite", "team_invite"})
        for key, tpl in defaults.items():
            validated = validate_template(key, tpl["subject"], tpl["html_body"], tpl["text_body"])
            self.assertEqual(validated["template_key"], key)
            self.assertIn("{{invitation_link}}", tpl["html_body"])
            self.assertIn("{{invitation_link}}", tpl["text_body"])
            lowered = tpl["html_body"].lower()
            for forbidden in ("<script", "<img", "<style", "<iframe", "javascript:", "http://", "https://"):
                self.assertNotIn(forbidden, lowered, key)
            self.assertIn("{{site_name}}", tpl["text_body"])
            self.assertIn("如果不是你本人", tpl["text_body"])
        self.assertIn("{{organization_name}}", defaults["organization_invite"]["subject"])
        self.assertIn("{{team_name}}", defaults["team_invite"]["subject"])
        self.assertTrue(defaults["account_invite"]["subject"].startswith("[{{site_name}}]"))

    def test_defaults_are_copies(self):
        defaults = default_templates()
        defaults["account_invite"]["subject"] = "changed"
        self.assertNotEqual(default_templates()["account_invite"]["subject"], "changed")

    def test_whitespace_placeholder_and_allowed_variables(self):
        for var in ALLOWED_VARIABLES:
            if var == "invitation_link":
                continue
            self.assertIsInstance(var, str)
        tpl = _template(
            subject="[{{ site_name }}] 邀请",
            html='<div><strong>{{ recipient_email }}</strong><a href="{{ invitation_link }}">x</a>'
            '<a href="mailto:{{ support_email }}">mail</a></div>',
            text="链接 {{  invitation_link  }}",
        )
        validate_template("account_invite", tpl["subject"], tpl["html_body"], tpl["text_body"])

    def test_subject_rules(self):
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "", VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "subject_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "x" * 201, VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "subject_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "hello\r\nBcc: x@y.com", VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "subject_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "{{invitation_link}}", VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "subject_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "   ", VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "subject_invalid")

    def test_body_length_rules(self):
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "s", "", VALID_TEXT)
        self.assertEqual(ctx.exception.code, "html_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "s", VALID_HTML, "")
        self.assertEqual(ctx.exception.code, "text_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "s", VALID_HTML + "x" * 50_001, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "html_invalid")
        with self.assertRaises(TemplateError) as ctx:
            validate_template("account_invite", "s", VALID_HTML, VALID_TEXT + "x" * 50_001)
        self.assertEqual(ctx.exception.code, "text_invalid")

    def test_missing_invitation_link(self):
        for field in ("html", "text"):
            html = "<p>没有链接</p>" if field == "html" else VALID_HTML
            text = "没有链接" if field == "text" else VALID_TEXT
            with self.assertRaises(TemplateError) as ctx:
                validate_template("account_invite", "s", html, text)
            self.assertEqual(ctx.exception.code, "missing_invitation_link")
            self.assertEqual(ctx.exception.field, "html_body" if field == "html" else "text_body")

    def test_variable_syntax_rejections(self):
        bad_templates = [
            "<p>{{secret}}</p>",
            "<p>{{}}</p>",
            "<p>{{   }}</p>",
            "<p>{{{{invitation_link}}}}</p>",
            "<p>{{ {{site_name}} }}</p>",
            "<p>{{Site_Name}}</p>",
            "<p>{% for x in y %}{{invitation_link}}{% endfor %}</p>",
            "<p>{{invitation_link</p>",
            "<p>invitation_link}}</p>",
            "<p>{invitation_link}</p>",
            "<p>{{invitation_link}}{{ bad-name }}</p>",
        ]
        for html in bad_templates:
            with self.subTest(html=html):
                with self.assertRaises(TemplateError) as ctx:
                    validate_template("account_invite", "s", html, VALID_TEXT)
                self.assertEqual(ctx.exception.code, "unknown_variable")

    def test_html_forbidden_tags_and_attributes(self):
        bad_html = [
            "<script>alert(1)</script>{{invitation_link}}",
            "<iframe src='{{invitation_link}}'></iframe>",
            "<object data='{{invitation_link}}'></object>",
            "<embed src='{{invitation_link}}'>",
            "<form action='{{invitation_link}}'></form>",
            "<input value='{{invitation_link}}'>",
            "<style>p{color:red}</style>{{invitation_link}}",
            "<link rel='stylesheet' href='{{invitation_link}}'>",
            "<meta http-equiv='refresh' content='0'>{{invitation_link}}",
            "<svg><a href='{{invitation_link}}'></a></svg>",
            "<math><a href='{{invitation_link}}'></a></math>",
            "<img src='{{invitation_link}}'>",
            "<p onclick='alert(1)'>{{invitation_link}}</p>",
            "<p style='color:red'>{{invitation_link}}</p>",
            "<div srcdoc='{{invitation_link}}'>x</div>",
            "<a href='{{invitation_link}}' target='_blank'>x</a>",
            "<a href='http://evil.example/{{invitation_link}}'>x</a>",
            "<a href='javascript:alert(1)'>{{invitation_link}}</a>",
            "<a href='{{invitation_link}}'>x</a><p data-x='javascript:alert(1)'>y</p>",
            "<p>java&#115;cript:alert(1) {{invitation_link}}</p>",
            "<p>data : image/png;base64,xx {{invitation_link}}</p>",
            "<p>vb\nscript:msgbox(1) {{invitation_link}}</p>",
            "<p><a href='{{invitation_link}}'>{{invitation_link}}</a></p><!-- comment -->",
            "<p><a href='{{invitation_link}}'>x</a></p><unknown>y</unknown>",
        ]
        for html in bad_html:
            with self.subTest(html=html):
                with self.assertRaises(TemplateError) as ctx:
                    validate_template("account_invite", "s", html, VALID_TEXT)
                self.assertEqual(ctx.exception.code, "html_invalid")

    def test_html_allowed_structures(self):
        html = (
            "<div><h1>标题</h1><h6>小标题</h6>"
            "<p><strong>粗</strong><em>斜</em><span>文</span><br/>"
            "<a href=\"{{invitation_link}}\">链接</a>"
            "<a href=\"mailto:{{support_email}}\">支持</a></p>"
            "<ul><li>一</li></ul><ol><li>二</li></ol><hr/>"
            "</div>"
        )
        validate_template("account_invite", "s", html, VALID_TEXT)

    def test_unknown_key_rejected(self):
        with self.assertRaises(TemplateError) as ctx:
            validate_template("other", "s", VALID_HTML, VALID_TEXT)
        self.assertEqual(ctx.exception.code, "invalid_template_key")


class TemplateRenderTests(unittest.TestCase):
    def setUp(self):
        self.template = _template()
        self.context = {
            "site_name": "AI Gateway",
            "recipient_email": "alice@example.com",
            "inviter_name": "管理员",
            "expires_at": "2026-12-31 12:00 UTC",
            "organization_name": "",
            "team_name": "",
            "role_name": "成员",
            "invitation_scope": "账号激活",
            "support_contact": "support@example.com",
            "support_email": "support@example.com",
            "token": "tok_EN-123",
        }

    def test_render_html_text_subject(self):
        rendered = render_template(self.template, self.context, BASE_URL)
        self.assertEqual(rendered["subject"], "[AI Gateway] 邀请")
        self.assertIn("alice@example.com", rendered["html"])
        self.assertIn("https://admin.example.com/accept-invite#token=tok_EN-123", rendered["html"])
        self.assertIn("https://admin.example.com/accept-invite#token=tok_EN-123", rendered["text"])
        self.assertIn("support@example.com", rendered["html"])

    def test_html_escaping_and_text_newline_sanitising(self):
        ctx = dict(
            self.context,
            inviter_name='<script>alert("x")</script>&\'',
            recipient_email="a@b.com\r\nBcc: evil@example.com",
        )
        tpl = dict(
            self.template,
            subject="[{{site_name}}] 邀请 {{inviter_name}}",
            html_body=VALID_HTML + "<p>邀请人：{{inviter_name}}</p>",
        )
        rendered = render_template(tpl, ctx, BASE_URL)
        self.assertNotIn("<script>", rendered["html"])
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;&#x27;", rendered["html"])
        self.assertIn("a@b.com", rendered["html"])
        self.assertIn("Bcc: evil@example.com", rendered["html"])
        self.assertNotIn("\r", rendered["text"])
        self.assertNotIn("\nBcc", rendered["text"])
        self.assertIn("a@b.com Bcc: evil@example.com", rendered["text"])
        self.assertIn("https://admin.example.com/accept-invite#token=tok_EN-123", rendered["text"])

    def test_subject_newline_removed_and_truncated(self):
        tpl = _template(subject="{{site_name}} - {{inviter_name}}")
        ctx = dict(self.context, inviter_name="恶意\r\nBcc: x@y.com", site_name="S" * 300)
        rendered = render_template(tpl, ctx, BASE_URL)
        self.assertNotIn("\r", rendered["subject"])
        self.assertNotIn("\n", rendered["subject"])
        self.assertLessEqual(len(rendered["subject"]), 200)

    def test_public_base_url_validation_and_path(self):
        for bad in (
            "",
            "ftp://admin.example.com",
            "admin.example.com",
            "https://user:pass@admin.example.com",
            "https://admin.example.com?x=1",
            "https://admin.example.com/#frag",
            "javascript:alert(1)",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(TemplateError) as ctx:
                    validate_public_base_url(bad)
                self.assertEqual(ctx.exception.code, "public_base_url_invalid")
        self.assertEqual(validate_public_base_url("https://admin.example.com/"), "https://admin.example.com")
        self.assertEqual(
            validate_public_base_url("https://admin.example.com/admin/"),
            "https://admin.example.com/admin",
        )
        rendered = render_template(
            {"subject": "s", "html_body": VALID_HTML, "text_body": VALID_TEXT},
            self.context,
            "https://admin.example.com/admin/",
        )
        self.assertIn("https://admin.example.com/admin/accept-invite#token=tok_EN-123", rendered["html"])

    def test_link_host_cannot_be_overridden_by_context_and_token_encoded(self):
        ctx = dict(
            self.context,
            invitation_link="https://evil.example/phish#token=attacker",
            token="a/b+c=",
        )
        rendered = render_template(self.template, ctx, BASE_URL)
        self.assertNotIn("evil.example", rendered["html"])
        self.assertNotIn("evil.example", rendered["text"])
        self.assertIn("https://admin.example.com/accept-invite#token=a%2Fb%2Bc%3D", rendered["html"])

    def test_missing_variable_or_token_fails_closed(self):
        ctx = dict(self.context)
        ctx.pop("recipient_email")
        with self.assertRaises(TemplateError) as exc:
            render_template(self.template, ctx, BASE_URL)
        self.assertEqual(exc.exception.code, "missing_variable")
        for key in ("token", "invitation_token"):
            ctx2 = dict(self.context)
            ctx2.pop("token", None)
            ctx2.pop("invitation_token", None)
            if key == "invitation_token":
                ctx2["invitation_token"] = "alt-token"
            else:
                with self.assertRaises(TemplateError) as exc:
                    render_template(self.template, ctx2, BASE_URL)
                self.assertEqual(exc.exception.code, "missing_invitation_token")
                continue
            rendered = render_template(self.template, ctx2, BASE_URL)
            self.assertIn("token=alt-token", rendered["html"])

    def test_invalid_template_fails_at_render(self):
        bad = {"subject": "s", "html_body": "<script>x</script>{{invitation_link}}", "text_body": VALID_TEXT}
        with self.assertRaises(TemplateError) as ctx:
            render_template(bad, self.context, BASE_URL)
        self.assertEqual(ctx.exception.code, "html_invalid")

    def test_sample_context_is_not_a_real_token(self):
        sample = templates.sample_context()
        for key in ALLOWED_VARIABLES:
            self.assertIn(key, sample)
        self.assertIn("token", sample)
        self.assertIn("preview", sample["token"].lower())
        self.assertNotIn("preview", "secret-real-token")


class TemplateVersioningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "admin.db")
        self.clock = FakeClock()
        auth = AuthStore(self.db_path, now_fn=self.clock)
        auth.initialize()
        self.store = OnboardingStore(self.db_path, now_fn=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def test_init_defaults_idempotent_and_version_one(self):
        created = init_default_templates(self.store, actor="system")
        self.assertEqual({t["template_key"] for t in created}, set(TEMPLATE_KEYS))
        for item in created:
            self.assertEqual(item["version"], 1)
            self.assertEqual(len(self.store.get_mail_template_versions(item["template_key"])), 1)
        again = init_default_templates(self.store, actor="system")
        self.assertEqual(len(again), 3)
        for item in again:
            self.assertEqual(item["version"], 1)

    def test_save_creates_new_version_and_keeps_history(self):
        init_default_templates(self.store, actor="system")
        saved = save_template(
            self.store, "account_invite",
            "[{{site_name}}] 新版", VALID_HTML, VALID_TEXT, actor="admin-1",
        )
        self.assertEqual(saved["version"], 2)
        self.assertEqual(saved["subject"], "[{{site_name}}] 新版")
        self.assertEqual(
            [v["version"] for v in self.store.get_mail_template_versions("account_invite")],
            [2, 1],
        )
        with self.assertRaises(TemplateError):
            save_template(self.store, "account_invite", "s", "<script>x</script>{{invitation_link}}", VALID_TEXT)
        self.assertEqual(self.store.get_mail_template("account_invite")["version"], 2)
        self.assertEqual(len(self.store.get_mail_template_versions("account_invite")), 2)

    def test_reset_defaults_generates_new_version(self):
        init_default_templates(self.store, actor="system")
        save_template(self.store, "team_invite", "[{{site_name}}] 自定义", VALID_HTML, VALID_TEXT)
        reset = reset_template(self.store, "team_invite", actor="admin-2")
        self.assertEqual(reset["version"], 3)
        default = default_templates()["team_invite"]
        self.assertEqual(reset["subject"], default["subject"])
        self.assertEqual(reset["html_body"], default["html_body"])
        self.assertEqual(reset["text_body"], default["text_body"])
        self.assertEqual(
            [v["version"] for v in self.store.get_mail_template_versions("team_invite")],
            [3, 2, 1],
        )

    def test_save_on_empty_store_initialises_version_one_then_two(self):
        saved = save_template(self.store, "account_invite", "[{{site_name}}] 自定义", VALID_HTML, VALID_TEXT)
        self.assertEqual(saved["version"], 2)
        self.assertEqual(len(self.store.get_mail_template_versions("account_invite")), 2)


if __name__ == "__main__":
    unittest.main()
