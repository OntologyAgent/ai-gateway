"""对话写表单预填单测：配置域预填（组织/主体/字典/接入方/接入点/密钥/设置）与 V1.2 治理预填。"""

from __future__ import annotations

import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import server.main as main
from server.auth.store import AuthStore
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp
from server.chat.prefills import v12_prefills as v12


def _new_model_keys_db(
    path: Path,
    *,
    future_expiry: str,
    past_expiry: str,
    with_dictionary: bool = True,
) -> None:
    """新身份模型就绪的身份库夹具（新模型表 + virtual_keys 新归属六列/默认归属三列/到期/封禁/别名等列）。"""
    conn = sqlite3.connect(path)
    dictionary_ddl = (
        "CREATE TABLE dictionary_entries ("
        "kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER);"
        if with_dictionary
        else ""
    )
    dictionary_rows = (
        "INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);"
        "INSERT INTO dictionary_entries VALUES ('application','app-off','t1','停用应用',0);"
        "INSERT INTO dictionary_entries VALUES ('tool','tool1','t1','工具一',1);"
        if with_dictionary
        else ""
    )
    conn.executescript(
        f"""
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT
        );
        CREATE TABLE users (
            id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, login_name TEXT,
            display_name TEXT, name TEXT, enabled INTEGER, status TEXT
        );
        CREATE TABLE organization_memberships (
            user_id TEXT, organization_id TEXT, user_role TEXT, enabled INTEGER,
            PRIMARY KEY (user_id, organization_id)
        );
        CREATE TABLE teams (
            id TEXT PRIMARY KEY, tenant_id TEXT, organization_id TEXT, name TEXT,
            team_alias TEXT, description TEXT, enabled INTEGER
        );
        CREATE TABLE team_memberships (
            team_id TEXT, user_id TEXT, role TEXT, enabled INTEGER,
            PRIMARY KEY (team_id, user_id)
        );
        CREATE TABLE projects (
            id TEXT PRIMARY KEY, tenant_id TEXT, team_id TEXT, project_alias TEXT,
            name TEXT, description TEXT, enabled INTEGER
        );
        CREATE TABLE agents (
            id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled INTEGER,
            kill_switch INTEGER NOT NULL DEFAULT 0
        );
        {dictionary_ddl}
        CREATE TABLE virtual_keys (
            id TEXT PRIMARY KEY, tenant_id TEXT, key_hash TEXT, enabled INTEGER,
            key_prefix TEXT, expires_at TEXT, default_project_id TEXT,
            default_application_id TEXT, default_tool_id TEXT, note TEXT,
            allowed_models TEXT, blocked INTEGER NOT NULL DEFAULT 0, key_alias TEXT,
            user_id TEXT, organization_id TEXT, team_id TEXT, project_id TEXT,
            agent_id TEXT, is_service_account INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO organizations (id, tenant_id, kind, enabled, name, cost_center)
            VALUES ('org-a','t1','internal',1,'研发部','CC-01');
        INSERT INTO users VALUES ('u1','t1','internal','alice','Alice','Alice',1,'active');
        INSERT INTO organization_memberships VALUES ('u1','org-a','org_member',1);
        INSERT INTO teams (id, tenant_id, organization_id, name, team_alias, description, enabled)
            VALUES ('tm1','t1','org-a','团队一','team-one','研发团队',1);
        INSERT INTO team_memberships VALUES ('tm1','u1','admin',1);
        INSERT INTO projects (id, tenant_id, team_id, project_alias, name, description, enabled)
            VALUES ('p1','t1','tm1','proj-one','项目一','研发项目',1);
        INSERT INTO agents VALUES ('a1','t1','Agent 1',1,0);
        {dictionary_rows}
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at,
            default_project_id, default_application_id, default_tool_id, user_id,
            organization_id, team_id, is_service_account)
            VALUES ('k1','t1','hash-k1',1,'agw-abc','{future_expiry}','p1','app1',NULL,'u1','org-a','tm1',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at,
            user_id, organization_id, team_id, is_service_account)
            VALUES ('k2','t1','hash-k2',0,'agw-off',NULL,'u1','org-a','tm1',0);
        INSERT INTO virtual_keys (id, tenant_id, key_hash, enabled, key_prefix, expires_at,
            user_id, organization_id, team_id, is_service_account)
            VALUES ('k3','t1','hash-k3',1,'agw-old','{past_expiry}','u1','org-a','tm1',0);
        """
    )
    conn.commit()
    conn.close()


class PrefillsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        # 相对当前 UTC 时间生成未来/过期密钥边界，避免跨日跨月后硬编码日期失效。
        _now = datetime.now(timezone.utc)
        self.future_expiry = (_now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.rotated_expiry = (_now + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.explicit_expiry = (_now + timedelta(days=3650)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.past_expiry = (_now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()

        _new_model_keys_db(
            self.keys,
            future_expiry=self.future_expiry,
            past_expiry=self.past_expiry,
        )

        conn = sqlite3.connect(self.registry)
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE providers (
                id TEXT PRIMARY KEY, name TEXT, credential_ref TEXT, enabled INTEGER,
                logo TEXT, logo_color TEXT, type TEXT, website TEXT, api_key_url TEXT,
                sort_order INTEGER, credential_hint TEXT, credential_fingerprint TEXT
            );
            CREATE TABLE endpoints (
                id TEXT PRIMARY KEY, provider_id TEXT, model_name TEXT, native_format TEXT,
                upstream_model TEXT, base_url TEXT, model_kind TEXT, priority INTEGER,
                enabled INTEGER, model_version TEXT, context_window INTEGER,
                max_output_tokens INTEGER, input_modalities TEXT, effort_levels TEXT, effort_default TEXT
            );
            INSERT INTO providers VALUES (
                'deepseek','DeepSeek','DEEPSEEK_API_KEY',1,'logo.svg','#000','deepseek',
                'https://deepseek.com','https://platform.deepseek.com',1,'sk-…abcd','fp1'
            );
            INSERT INTO endpoints VALUES (
                'e1','deepseek','deepseek-v4','openai_chat','deepseek-v4','https://api.deepseek.com',
                'chat',10,1,'2026-12-01',64000,8192,'["text","image"]','["low","high"]','high'
            );
            """
        )
        conn.execute("INSERT INTO settings(key, value) VALUES ('usage.day_offset', '+08:00')")
        conn.commit(); conn.close()

        conn = sqlite3.connect(self.usage)
        conn.executescript(
            "CREATE TABLE usage_meta (key TEXT PRIMARY KEY, value TEXT);"
            "INSERT INTO usage_meta VALUES ('day_offset_minutes','0');"
        )
        conn.commit(); conn.close()

        self.patches = [
            mock.patch.object(main, "ADMIN_DB", str(self.admin)),
            mock.patch.object(main, "REGISTRY_DB", str(self.registry)),
            mock.patch.object(main, "KEYS_DB", str(self.keys)),
            mock.patch.object(main, "USAGE_DB", str(self.usage)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_dictionary_prefills(self):
        values, err = cp.prefill_dictionary_upsert({"kind": "application", "id": "app1"})
        self.assertIsNone(err)
        self.assertEqual(values["name"], "应用一")
        self.assertTrue(values["enabled"])
        values, err = cp.prefill_dictionary_upsert({"kind": "tool", "id": "tool-new", "name": "新工具"})
        self.assertIsNone(err)
        self.assertEqual((values["id"], values["name"], values["enabled"]), ("tool-new", "新工具", True))
        self.assertIn("只能是 application / tool", cp.prefill_dictionary_upsert({"kind": "project", "id": "p1"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_upsert({"kind": "bad", "id": "x"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_upsert({"kind": "application"})[1])
        values, err = cp.prefill_dictionary_disable({"kind": "application", "id": "app1"})
        self.assertIsNone(err)
        self.assertEqual(values["id"], "app1")
        self.assertIn("已经停用", cp.prefill_dictionary_disable({"kind": "application", "id": "app-off"})[1])
        self.assertIn("没有这个", cp.prefill_dictionary_disable({"kind": "application", "id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_disable({"kind": "bad", "id": "x"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_disable({"kind": "project", "id": "p1"})[1])
        row, err = cp._dictionary_row("application", "app1")
        self.assertIsNone(err)
        self.assertEqual(row["id"], "app1")

    def test_org_prefills(self):
        values, err = cp.prefill_org_upsert({"id": "org-a"})
        self.assertIsNone(err)
        self.assertEqual(values["cost_center"], "CC-01")
        values, err = cp.prefill_org_upsert({"id": "org-new", "name": "新组织"})
        self.assertEqual((values["id"], values["kind"], values["name"]), ("org-new", "internal", ""))
        self.assertIsNotNone(cp.prefill_org_upsert({})[1])
        self.assertEqual(cp.prefill_org_disable({"id": "org-a"})[0]["id"], "org-a")
        self.assertIn("没有这个组织", cp.prefill_org_disable({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_org_disable({})[1])

    def test_provider_and_endpoint_prefills(self):
        values, err = cp.prefill_provider_upsert({"id": "deepseek"})
        self.assertIsNone(err)
        self.assertEqual(values["name"], "DeepSeek")
        values, err = cp.prefill_provider_upsert({"id": "", "name": "新接入方"})
        self.assertEqual(values["id"], "")
        self.assertEqual(values["credential_ref"], "")
        values, err = cp.prefill_provider_upsert({"id": "mini-max"})
        self.assertEqual(values["credential_ref"], "MINI_MAX_API_KEY")
        self.assertEqual(cp.derive_credential_ref("123-x"), "KEY_123_X_API_KEY")
        self.assertEqual(cp.derive_credential_ref("My.Provider-2"), "MY_PROVIDER_2_API_KEY")
        values, err = cp.prefill_provider_set_secret({"id": "deepseek"})
        self.assertIsNone(err)
        self.assertEqual(values["credential_hint"], "sk-…abcd")
        self.assertIn("没有这个接入方", cp.prefill_provider_set_secret({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_provider_set_secret({})[1])
        self.assertEqual(cp.prefill_provider_disable({"id": "deepseek"})[0]["id"], "deepseek")
        self.assertIn("没有这个接入方", cp.prefill_provider_disable({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_provider_disable({})[1])

        values, err = cp.prefill_endpoint_upsert({"id": "e1"})
        self.assertIsNone(err)
        self.assertEqual(values["input_modalities"], ["text", "image"])
        self.assertEqual(values["effort_levels"], ["low", "high"])
        values, err = cp.prefill_endpoint_upsert({"id": "e2", "provider_id": "deepseek", "model_name": "m2"})
        self.assertEqual(values["native_format"], "anthropic_messages")
        self.assertEqual(values["priority"], "100")
        self.assertIsNotNone(cp.prefill_endpoint_upsert({})[1])
        self.assertEqual(cp.prefill_endpoint_disable({"id": "e1"})[0]["id"], "e1")
        self.assertIn("没有这个接入点", cp.prefill_endpoint_disable({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_endpoint_disable({})[1])

    def test_key_prefills_and_rotation_rules(self):
        values, err = cp.prefill_key_create({
            "user_id": "sub-1", "organization_id": "org-a", "id": "k9", "note": "备注",
            "application_id": "app1", "tool_id": "tool1",
        })
        self.assertIsNone(err)
        self.assertEqual((values["user_id"], values["organization_id"], values["id"], values["note"]), ("sub-1", "org-a", "k9", "备注"))
        self.assertEqual((values["application_id"], values["tool_id"]), ("app1", "tool1"))
        blank_defaults, err = cp.prefill_key_create({"user_id": "sub-1", "organization_id": "org-a"})
        self.assertIsNone(err)
        self.assertEqual((blank_defaults["application_id"], blank_defaults["tool_id"]), ("", ""))
        self.assertIn("要给 user_id", cp.prefill_key_create({})[1])

        values, err = cp.prefill_key_revoke({"id": "k1"})
        self.assertIsNone(err)
        self.assertEqual(values["key_prefix"], "agw-abc")
        self.assertIn("没有这把密钥", cp.prefill_key_revoke({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_key_revoke({})[1])

        values, err = cp.prefill_key_rotate({"id": "k1"})
        self.assertIsNone(err)
        self.assertEqual(values["grace_hours"], "72")
        self.assertEqual(values["project_id"], "p1")
        self.assertIn("agw-abc", values["target"])
        values, err = cp.prefill_key_rotate({"id": "k1", "grace_hours": 12.5, "project_id": "", "new_expires_at": self.rotated_expiry})
        self.assertIsNone(err)
        self.assertEqual(values["grace_hours"], "12.5")
        self.assertEqual(values["project_id"], "")
        self.assertEqual(values["new_expires_at"], self.rotated_expiry)
        self.assertIn("已停用或吊销", cp.prefill_key_rotate({"id": "k2"})[1])
        self.assertIn("已经过期", cp.prefill_key_rotate({"id": "k3"})[1])
        self.assertIn("没有这把密钥", cp.prefill_key_rotate({"id": "missing"})[1])
        self.assertIn("要是数字", cp.prefill_key_rotate({"id": "k1", "grace_hours": "abc"})[1])
        self.assertIn("0 到 8760", cp.prefill_key_rotate({"id": "k1", "grace_hours": 0})[1])
        self.assertIn("最长 256", cp.prefill_key_rotate({"id": "k1", "note": "x" * 257})[1])
        self.assertIsNotNone(cp.prefill_key_rotate({})[1])

    def test_key_rotate_rejects_blocked_key(self):
        conn = sqlite3.connect(self.keys)
        conn.execute("UPDATE virtual_keys SET blocked = 1 WHERE id = 'k1'")
        conn.commit(); conn.close()
        values, err = cp.prefill_key_rotate({"id": "k1"})
        self.assertIsNone(values)
        self.assertIn("临时封禁", err)

    def test_key_prefills_fail_closed_when_new_identity_model_is_not_ready(self):
        old = Path(self.tmp.name) / "old-keys.db"
        conn = sqlite3.connect(old)
        conn.executescript(
            f"""
            CREATE TABLE organizations (
                id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT
            );
            CREATE TABLE dictionary_entries (
                kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, enabled INTEGER, key_prefix TEXT, expires_at TEXT,
                default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT
            );
            INSERT INTO organizations VALUES ('org-a','internal',1,'研发部','CC-01');
            INSERT INTO virtual_keys VALUES ('k1',1,'agw-old','{self.future_expiry}','p1','app1',NULL);
            """
        )
        conn.commit()
        conn.close()
        with mock.patch.object(main, "KEYS_DB", str(old)):
            for args in (
                {"user_id": "u1", "organization_id": "org-a"},
                {"user_id": "u1", "organization_id": "org-a", "project_id": "p1", "application_id": "app1"},
            ):
                values, err = cp.prefill_key_create(args)
                self.assertIsNone(values, "旧身份模型库不得产出可提交表单")
                self.assertIn("新身份模型", err or "")
                self.assertIn("缺", err or "")
                self.assertIn("virtual_keys", err or "", "迁移提示应指出虚拟密钥表缺新归属列")
                self.assertIn("admin migrate --keys", err or "")
                proposed = chat_write.propose("key_create", args)
                self.assertFalse(proposed["ok"])
                self.assertNotIn("form", proposed, "失败关闭时不返回表单规格")

            values, err = cp.prefill_key_rotate({"id": "k1"})
            self.assertIsNone(values, "旧身份模型库轮换也不得产出可提交表单")
            self.assertIn("新身份模型", err or "")
            self.assertIn("admin migrate --keys", err or "")
            proposed = chat_write.propose("key_rotate", {"id": "k1"})
            self.assertFalse(proposed["ok"])
            self.assertNotIn("form", proposed)

    def test_key_prefills_only_require_new_identity_model_not_dictionary_entries(self):
        """#91 旧库（身份模型就绪、仅缺归属字典能力）与 #98 旧库（未迁移新身份模型）区分：预填照常成功。"""
        no_dictionary = Path(self.tmp.name) / "keys-no-dictionary.db"
        _new_model_keys_db(
            no_dictionary,
            future_expiry=self.future_expiry,
            past_expiry=self.past_expiry,
            with_dictionary=False,
        )
        with mock.patch.object(main, "KEYS_DB", str(no_dictionary)):
            values, err = cp.prefill_key_create(
                {"user_id": "u1", "organization_id": "org-a", "application_id": "app-free"}
            )
            self.assertIsNone(err)
            self.assertEqual(values["application_id"], "app-free")
            rotate, err = cp.prefill_key_rotate({"id": "k1"})
            self.assertIsNone(err)
            self.assertEqual(rotate["application_id"], "app1")
            self.assertTrue(chat_write.propose("key_create", {"user_id": "u1", "organization_id": "org-a"})["ok"])

    def test_reload_setting_and_time_helpers(self):
        values, err = cp.prefill_reload({})
        self.assertIsNone(err)
        self.assertIn("scope", values)
        values, err = cp.prefill_setting_upsert({})
        self.assertIsNone(err)
        self.assertEqual(values["key"], "usage.day_offset")
        self.assertEqual(values["value"], "+08:00")
        self.assertIn("不一致", values["stored"])
        self.assertIn("只支持统计时区", cp.prefill_setting_upsert({"key": "other"})[1])
        values, err = cp.prefill_setting_upsert({"value": "UTC"})
        self.assertEqual(values["value"], "UTC")
        self.assertTrue(cp._past_iso("2020-01-01T00:00:00Z"))
        self.assertFalse(cp._past_iso("not a date"))
        self.assertFalse(cp._past_iso("2020-01-01T00:00:00"))

    def test_ops_alert_and_tracking_prefills(self):
        from server.chat.prefills import account_prefills as ap
        from server.chat.prefills import identity_prefills as ip
        from server.chat.prefills import ops_prefills as op

        conn = sqlite3.connect(self.admin)
        conn.executescript(
            """
            DELETE FROM notification_channels;
            DELETE FROM alert_rules;
            DELETE FROM alert_silences;
            DELETE FROM alert_events;
            INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at)
                VALUES ('ops-hook','webhook','运维群','{"url_ref":"AGW_NOTIFY_WEBHOOK_URL"}',1,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z');
            INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at)
                VALUES ('mail-ops','email','邮件','{"host":"smtp.example.com","port":587,"username":"u","password_ref":"SMTP_PASS","from":"a@example.com","to":["b@example.com","c@example.com"],"tls":"starttls"}',0,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z');
            INSERT INTO notification_channels (id, kind, name, config_json, enabled, created_by, created_at, updated_at)
                VALUES ('bad-cfg','webhook','坏配置','{bad',0,'root','2026-12-01T00:00:00Z','2026-12-01T00:00:00Z');
            INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, subscriber_roles_json, updated_by, updated_at)
                VALUES ('quota-default','quota_threshold','配额阈值告警',1,'{"thresholds":[50,80]}','["ops-hook"]','["ops@example.com"]','["ops"]','root','2026-12-01T00:00:00Z');
            INSERT INTO alert_rules (id, kind, name, enabled, config_json, channel_ids_json, recipients_json, subscriber_roles_json, updated_by, updated_at)
                VALUES ('bad-rule','security','坏配置',0,'{bad','{bad','{bad','{bad','root','2026-12-01T00:00:00Z');
            INSERT INTO alert_silences (id, reason, starts_at, ends_at, kinds_json, created_by, created_at)
                VALUES ('sil_1','维护窗口','2026-12-01T00:00:00Z','2030-01-01T00:00:00Z','["quota_threshold"]','root','2026-12-01T00:00:00Z');
            INSERT INTO alert_events (id, ts, rule_id, kind, severity, title, detail_json, status)
                VALUES (1,'2026-12-02T00:00:00Z','quota-default','quota_threshold','warning','配额接近上限','{}','open');
            INSERT INTO alert_events (id, ts, rule_id, kind, severity, title, detail_json, status)
                VALUES (2,'2026-12-03T00:00:00Z','quota-default','quota_threshold','warning','已处理','{}','acked');
            """
        )
        conn.commit(); conn.close()

        base, err = op.prefill_alert_channel_upsert({})
        self.assertIsNone(err)
        self.assertEqual((base["kind"], base["port"], base["tls"], base["enabled"]), ("webhook", "465", "ssl", True))
        webhook, err = op.prefill_alert_channel_upsert({"id": "ops-hook"})
        self.assertIsNone(err)
        self.assertEqual((webhook["url_ref"], webhook["name"]), ("AGW_NOTIFY_WEBHOOK_URL", "运维群"))
        email, err = op.prefill_alert_channel_upsert({"id": "mail-ops"})
        self.assertIsNone(err)
        self.assertEqual((email["to"], email["port"], email["tls"], email["enabled"]), ("b@example.com, c@example.com", "587", "starttls", False))
        bad_cfg, err = op.prefill_alert_channel_upsert({"id": "bad-cfg"})
        self.assertIsNone(err)
        self.assertEqual(bad_cfg["url_ref"], "")
        new_channel, err = op.prefill_alert_channel_upsert({"id": "new-channel", "kind": "feishu"})
        self.assertIsNone(err)
        self.assertEqual((new_channel["id"], new_channel["kind"]), ("new-channel", "feishu"))
        with mock.patch.object(main, "ADMIN_DB", str(Path(self.tmp.name) / "missing.db")):
            self.assertIn("管理库未配置", op.prefill_alert_channel_upsert({"id": "x"})[1])

        rule, err = op.prefill_alert_rule_upsert({"id": "quota-default"})
        self.assertIsNone(err)
        self.assertEqual((rule["channel_ids"], rule["recipients"], rule["subscriber_roles"]), ("ops-hook", "ops@example.com", "ops"))
        self.assertEqual(json.loads(rule["config_json"]), {"thresholds": [50, 80]})
        bad_rule, err = op.prefill_alert_rule_upsert({"id": "bad-rule"})
        self.assertIsNone(err)
        self.assertEqual((bad_rule["config_json"], bad_rule["channel_ids"], bad_rule["recipients"], bad_rule["subscriber_roles"]), ("{}", "", "", ""))
        new_rule, err = op.prefill_alert_rule_upsert({})
        self.assertIsNone(err)
        self.assertEqual((new_rule["kind"], new_rule["config_json"], new_rule["enabled"]), ("quota_threshold", "{}", True))

        self.assertIn("最长 500", op.prefill_alert_silence_add({"reason": "x" * 501})[1])
        default_silence, err = op.prefill_alert_silence_add({})
        self.assertIsNone(err)
        self.assertEqual((default_silence["hours"], default_silence["kinds"]), ("1", ""))
        silence, err = op.prefill_alert_silence_add({"reason": " 维护 ", "hours": 2, "kinds": ["quota_threshold", "cost_anomaly"]})
        self.assertIsNone(err)
        self.assertEqual((silence["reason"], silence["hours"], silence["kinds"]), ("维护", "2", "quota_threshold, cost_anomaly"))
        self.assertEqual(op.prefill_alert_silence_add({"kinds": "quota_threshold"})[0]["kinds"], "quota_threshold")

        self.assertEqual(op.prefill_alert_silence_end({})[1], "要给静默窗口编号")
        self.assertIn("非法", op.prefill_alert_silence_end({"silence_id": "Bad ID"})[1])
        self.assertIn("没有这个静默窗口", op.prefill_alert_silence_end({"silence_id": "missing"})[1])
        end, err = op.prefill_alert_silence_end({"silence_id": "sil_1"})
        self.assertIsNone(err)
        self.assertEqual((end["reason_text"], end["ends_at"]), ("维护窗口", "2030-01-01T00:00:00Z"))

        self.assertEqual(op.prefill_alert_event_ack({})[1], "要给告警事件编号")
        self.assertEqual(op.prefill_alert_event_ack({"event_id": "abc"})[1], "告警事件编号必须是正整数")
        self.assertIn("没有这条告警事件", op.prefill_alert_event_ack({"event_id": "99"})[1])
        ack_open, err = op.prefill_alert_event_ack({"event_id": "1"})
        self.assertIsNone(err)
        self.assertEqual((ack_open["title_text"], ack_open["kind_text"], ack_open["status_text"]), ("配额接近上限", "quota_threshold", "未确认"))
        ack_done, err = op.prefill_alert_event_ack({"id": "2"})
        self.assertIsNone(err)
        self.assertEqual(ack_done["status_text"], "已确认")
        self.assertIn("不改规则", op.prefill_alert_evaluate({})[0]["scope"])

        self.assertIn("二次验证", op.prefill_subscription_lifecycle_run({})[0]["scope"])
        period, err = op.prefill_cost_allocation_run({"period": " 2026-12 "})
        self.assertIsNone(err)
        self.assertEqual(period["period"], "2026-12")
        default_period, err = op.prefill_cost_allocation_run({})
        self.assertIsNone(err)
        self.assertRegex(default_period["period"], r"^\d{4}-(0[1-9]|1[0-2])$")
        self.assertIn("账期格式应为 YYYY-MM", op.prefill_cost_allocation_run({"period": "2026-13"})[1])
        self.assertEqual(op.prefill_model_sync({})[1], "要给接入方编号")
        self.assertIn("非法", op.prefill_model_sync({"provider_id": "Bad ID"})[1])
        self.assertIn("没有这个接入方", op.prefill_model_sync({"provider_id": "missing"})[1])
        sync, err = op.prefill_model_sync({"provider_id": "deepseek"})
        self.assertIsNone(err)
        self.assertEqual(sync["provider_name"], "DeepSeek")
        self.assertIn("只生成待确认的新增线路", sync["scope"])

        tracking, err = cp.prefill_tracking_run({"provider_id": " deepseek ", "source_id": " pricing "})
        self.assertIsNone(err)
        self.assertEqual((tracking["provider_id"], tracking["source_id"]), ("deepseek", "pricing"))
        self.assertIn("仅重试", tracking["scope"])
        self.assertIn("全量运行", cp.prefill_tracking_run({})[0]["scope"])
        self.assertIn("仅运行接入方", cp.prefill_tracking_run({"provider_id": "deepseek"})[0]["scope"])
        self.assertIn("需要同时填写接入方编号", cp.prefill_tracking_run({"source_id": "pricing"})[0]["scope"])

        conn = sqlite3.connect(self.keys)
        conn.execute("INSERT INTO virtual_keys (id, enabled, key_prefix, expires_at) VALUES ('k-past',1,'agw-past',?)", (self.past_expiry,))
        conn.commit(); conn.close()
        expiry, err = ip.prefill_key_set_expiry({"id": "k1"})
        self.assertIsNone(err)
        self.assertEqual((expiry["key_prefix"], expiry["current_expires_at"], expiry["expires_at"]), ("agw-abc", self.future_expiry, self.future_expiry))
        past, err = ip.prefill_key_set_expiry({"id": "k-past"})
        self.assertIsNone(err)
        self.assertEqual((past["current_expires_at"], past["expires_at"]), (self.past_expiry, self.past_expiry))
        explicit, err = ip.prefill_key_set_expiry({"id": "k1", "expires_at": self.explicit_expiry})
        self.assertIsNone(err)
        self.assertEqual(explicit["expires_at"], self.explicit_expiry)
        self.assertIn("没有这把密钥", ip.prefill_key_set_expiry({"id": "missing"})[1])
        self.assertIn("要给密钥编号", ip.prefill_key_set_expiry({})[1])

        backup, err = ap.prefill_backup({})
        self.assertIsNone(err)
        self.assertIn("admin restore", backup["scope"])

    def test_v12_prefills_and_chat_write_propose(self):
        values, err = v12.prefill_quota_upsert({"scope_kind": "key", "scope_id": "k1", "max_requests": 5})
        self.assertIsNone(err)
        self.assertEqual((values["scope_kind"], values["scope_id"], values["max_requests"]), ("key", "k1", "5"))
        self.assertEqual(v12.prefill_quota_remove({"scope_kind": "org", "scope_id": "org-a"})[0]["scope_id"], "org-a")
        values, err = v12.prefill_model_group_upsert(
            {"id": "m-alpha", "published": False, "visibility_mode": "selected", "visible_orgs": ["org-a", "org-b"]}
        )
        self.assertIsNone(err)
        self.assertEqual(values["published"], "0")
        self.assertEqual(values["visible_orgs"], "org-a, org-b")
        self.assertEqual(v12.prefill_key_set_allowed_models({"id": "k1", "allowed_models": ["a", "b"]})[0]["allowed_models"], "a, b")
        self.assertEqual(v12.prefill_key_set_allowed_models({"id": "k1", "allowed_models": "a"})[0]["allowed_models"], "a")

        for kind, args in [
            ("org_upsert", {"id": "org-a"}),
            ("dictionary_upsert", {"kind": "application", "id": "app1"}),
            ("provider_upsert", {"id": "deepseek"}),
            ("endpoint_upsert", {"id": "e1"}),
            ("key_rotate", {"id": "k1"}),
            ("reload", {}),
            ("setting_upsert", {}),
            ("quota_upsert", {"scope_kind": "org", "scope_id": "org-a"}),
            ("model_group_upsert", {"id": "m-alpha"}),
            ("key_set_allowed_models", {"id": "k1", "allowed_models": ["m-alpha"]}),
        ]:
            proposed = chat_write.propose(kind, args)
            self.assertTrue(proposed.get("ok"), f"{kind}: {proposed}")
            self.assertIn("fields", proposed["form"])
            fields = chat_write.form_spec(kind, args)
            self.assertTrue(fields["fields"])
        self.assertGreaterEqual(len(chat_write.WRITE_KINDS), 36)
        self.assertIn("id", [f["name"] for f in chat_write.form_fields("org_upsert")])
