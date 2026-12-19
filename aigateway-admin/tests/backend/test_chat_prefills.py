"""对话写表单预填单测：配置域预填（组织/主体/字典/接入方/接入点/密钥/设置）与 V1.2 治理预填。"""

from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import server.main as main
from server.auth.store import AuthStore
from server.chat import write as chat_write
from server.chat.prefills import config_prefills as cp
from server.chat.prefills import v12_prefills as v12


class PrefillsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.admin = root / "admin.db"
        self.registry = root / "reg.db"
        self.keys = root / "keys.db"
        self.usage = root / "usage.db"
        AuthStore(self.admin).initialize()

        conn = sqlite3.connect(self.keys)
        conn.executescript(
            """
            CREATE TABLE organizations (
                id TEXT PRIMARY KEY, kind TEXT, enabled INTEGER, name TEXT, cost_center TEXT
            );
            CREATE TABLE subjects (id TEXT PRIMARY KEY, kind TEXT, org_id TEXT, enabled INTEGER, name TEXT);
            CREATE TABLE dictionary_entries (
                kind TEXT, id TEXT, tenant_id TEXT, name TEXT, enabled INTEGER
            );
            CREATE TABLE virtual_keys (
                id TEXT PRIMARY KEY, subject_id TEXT, enabled INTEGER, key_prefix TEXT, expires_at TEXT,
                default_project_id TEXT, default_application_id TEXT, default_tool_id TEXT
            );
            INSERT INTO organizations VALUES ('org-a','internal',1,'研发部','CC-01');
            INSERT INTO subjects VALUES ('sub-1','user','org-a',1,'alice');
            INSERT INTO dictionary_entries VALUES ('project','p1','t1','项目一',1);
            INSERT INTO dictionary_entries VALUES ('project','p3','t1','停用项目',0);
            INSERT INTO dictionary_entries VALUES ('application','app1','t1','应用一',1);
            INSERT INTO virtual_keys VALUES ('k1','sub-1',1,'agw-abc','2027-01-01T00:00:00Z','p1','app1',NULL);
            INSERT INTO virtual_keys VALUES ('k2','sub-1',0,'agw-off',NULL,NULL,NULL,NULL);
            INSERT INTO virtual_keys VALUES ('k3','sub-1',1,'agw-old','2020-01-01T00:00:00Z',NULL,NULL,NULL);
            """
        )
        conn.commit(); conn.close()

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
        values, err = cp.prefill_dictionary_upsert({"kind": "project", "id": "p1"})
        self.assertIsNone(err)
        self.assertEqual(values["name"], "项目一")
        self.assertTrue(values["enabled"])
        values, err = cp.prefill_dictionary_upsert({"kind": "application", "id": "app-new", "name": "新应用"})
        self.assertIsNone(err)
        self.assertEqual((values["id"], values["name"], values["enabled"]), ("app-new", "新应用", True))
        self.assertIsNotNone(cp.prefill_dictionary_upsert({"kind": "bad", "id": "x"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_upsert({"kind": "project"})[1])
        values, err = cp.prefill_dictionary_disable({"kind": "project", "id": "p1"})
        self.assertIsNone(err)
        self.assertEqual(values["id"], "p1")
        self.assertIn("已经停用", cp.prefill_dictionary_disable({"kind": "project", "id": "p3"})[1])
        self.assertIn("没有这个", cp.prefill_dictionary_disable({"kind": "project", "id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_disable({"kind": "bad", "id": "x"})[1])
        self.assertIsNotNone(cp.prefill_dictionary_disable({"kind": "project"})[1])
        row, err = cp._dictionary_row("project", "p1")
        self.assertIsNone(err)
        self.assertEqual(row["id"], "p1")

    def test_org_and_subject_prefills(self):
        values, err = cp.prefill_org_upsert({"id": "org-a"})
        self.assertIsNone(err)
        self.assertEqual(values["cost_center"], "CC-01")
        values, err = cp.prefill_org_upsert({"id": "org-new", "name": "新组织"})
        self.assertEqual((values["id"], values["kind"], values["name"]), ("org-new", "internal", ""))
        self.assertIsNotNone(cp.prefill_org_upsert({})[1])
        self.assertEqual(cp.prefill_org_disable({"id": "org-a"})[0]["id"], "org-a")
        self.assertIn("没有这个组织", cp.prefill_org_disable({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_org_disable({})[1])

        values, err = cp.prefill_subject_upsert({"id": "sub-1"})
        self.assertIsNone(err)
        self.assertEqual(values["org_id"], "org-a")
        values, err = cp.prefill_subject_upsert({"id": "sub-new", "org_id": "org-a"})
        self.assertEqual((values["id"], values["org_id"]), ("sub-new", "org-a"))
        self.assertIsNotNone(cp.prefill_subject_upsert({})[1])
        self.assertEqual(cp.prefill_subject_disable({"id": "sub-1"})[0]["id"], "sub-1")
        self.assertIn("没有这个主体", cp.prefill_subject_disable({"id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_subject_disable({})[1])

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
        values, err = cp.prefill_key_create({"subject_id": "sub-1", "id": "k9", "note": "备注"})
        self.assertIsNone(err)
        self.assertEqual((values["subject_id"], values["id"], values["note"]), ("sub-1", "k9", "备注"))
        self.assertIn("没有这个主体", cp.prefill_key_create({"subject_id": "missing"})[1])
        self.assertIsNotNone(cp.prefill_key_create({})[1])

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
        values, err = cp.prefill_key_rotate({"id": "k1", "grace_hours": 12.5, "project_id": "", "new_expires_at": "2027-02-01T00:00:00Z"})
        self.assertIsNone(err)
        self.assertEqual(values["grace_hours"], "12.5")
        self.assertEqual(values["project_id"], "")
        self.assertEqual(values["new_expires_at"], "2027-02-01T00:00:00Z")
        self.assertIn("已停用或吊销", cp.prefill_key_rotate({"id": "k2"})[1])
        self.assertIn("已经过期", cp.prefill_key_rotate({"id": "k3"})[1])
        self.assertIn("没有这把密钥", cp.prefill_key_rotate({"id": "missing"})[1])
        self.assertIn("要是数字", cp.prefill_key_rotate({"id": "k1", "grace_hours": "abc"})[1])
        self.assertIn("0 到 8760", cp.prefill_key_rotate({"id": "k1", "grace_hours": 0})[1])
        self.assertIn("最长 256", cp.prefill_key_rotate({"id": "k1", "note": "x" * 257})[1])
        self.assertIsNotNone(cp.prefill_key_rotate({})[1])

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
            ("subject_upsert", {"id": "sub-1"}),
            ("dictionary_upsert", {"kind": "project", "id": "p1"}),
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
