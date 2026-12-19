"""M5.4 价格表管理面辅助单测（纯函数）。"""

from __future__ import annotations

import time
import unittest

from server import main
from server.chat import a2ui as chat_a2ui
from server.chat import tools as chat_tools
from server.chat import write as chat_write
from server.auth import permissions as permissions


class PriceStateTests(unittest.TestCase):
    def test_state_active_scheduled_expired(self):
        now = 1_785_000_000
        self.assertEqual(main._price_state(now, "2026-01-01T00:00:00Z", None), "active")
        self.assertEqual(main._price_state(now, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"), "active")
        self.assertEqual(main._price_state(now, "2027-01-01T00:00:00Z", None), "scheduled")
        self.assertEqual(main._price_state(now, "2026-01-01T00:00:00Z", "2026-06-01T00:00:00Z"), "expired")
        self.assertEqual(main._price_state(now, "not-a-time", None), "expired")

    def test_price_publish_is_sensitive(self):
        self.assertIn("price.publish", main.SENSITIVE_CHANGE_OPS)
        self.assertEqual(main._sensitive_ops([{"op": "price.publish", "id": "p"}]), ["price.publish"])

    def test_route_and_tool_mapping(self):
        self.assertEqual(permissions.classify_route("GET", "/api/prices"), ("action", "config.read"))
        self.assertEqual(permissions.tool_action("list_prices"), "config.read")
        self.assertEqual(permissions.tool_action("propose_price_publish"), "price.write")
        self.assertEqual(permissions.action_for_op("price.publish"), "price.write")

    def test_price_form_fields_and_validation(self):
        fields = [field["name"] for field in chat_write.form_spec("price_publish", {})["fields"]]
        self.assertEqual(
            fields,
            [
                "id", "provider_id", "model", "native_format", "currency",
                "input_price_micros", "output_price_micros", "cache_read_price_micros",
                "cache_write_price_micros", "effective_from", "effective_to", "note",
            ],
        )
        base = {
            "id": "ds-flash", "provider_id": "deepseek", "model": "deepseek-flash",
            "native_format": "anthropic_messages", "currency": "CNY",
            "input_price_micros": "300000", "output_price_micros": "1200000",
            "cache_read_price_micros": "6000", "cache_write_price_micros": "",
            "effective_from": "2027-01-01T00:00:00+08:00", "effective_to": "", "note": "",
        }
        self.assertEqual(chat_write.validate_values("price_publish", base), [])
        for key, value in [
            ("currency", "EUR"),
            ("input_price_micros", "-1"),
            ("output_price_micros", "abc"),
            ("cache_write_price_micros", "1000000001"),
            ("effective_from", "2027-01-01 00:00:00"),
            ("effective_to", "2026-12-31T00:00:00Z"),
            ("id", "Bad Id"),
        ]:
            bad = dict(base)
            bad[key] = value
            self.assertNotEqual(chat_write.validate_values("price_publish", bad), [], key)

    def test_tool_declared_and_a2ui_table(self):
        names = [item["name"] for item in chat_tools.DECLARATIONS]
        self.assertIn("list_prices", names)
        blocks, diagnostics = chat_a2ui.blocks_for_tool(
            "list_prices",
            {
                "ok": True,
                "prices": [
                    {
                        "id": "p1", "version": 1, "provider_id": "", "model": "m",
                        "native_format": "", "currency": "USD", "input_price_micros": 300000,
                        "output_price_micros": 1200000, "cache_read_price_micros": 6000,
                        "cache_write_price_micros": None, "effective_from": "2026-01-01T00:00:00Z",
                        "effective_to": None, "state": "active",
                    }
                ],
            },
            "p",
        )
        self.assertEqual(diagnostics, [])
        self.assertEqual(blocks[0]["component"], "Table")
        self.assertIn("$0.3", blocks[0]["rows"][0])
        self.assertEqual(blocks[0]["rows"][0][3], "通用")


if __name__ == "__main__":
    unittest.main()
