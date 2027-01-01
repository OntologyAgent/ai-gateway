"""议题 #281：身份链不成立必须失败关闭（测试方案 docs/test/281-身份链不成立必须失败关闭.md）。

本文件只放测试与测试夹具，不改实现。数据面（四入口、断链类别、恢复免重载、启动失败关闭）的
真实网关端到端由 Rust 集成测试 `gateway/tests/identity_281_chain.rs` 与
`gateway/tests/identity_281_startup.rs` 覆盖（按任务轻量约定本机不跑 cargo，由 CI 数据面覆盖）。

本文件覆盖管理面 Python 侧的两条契约：
- AC-2：对话/管理面 `key.create` 表单不本地拒绝「服务账号 + Agent」，也不吞字段、不改写，
  原样交共享预览/网关校验统一拒绝（设计：页面与对话签发共用同一网关校验，不新增分支或旁路）；
- AC-2 / #280 边界：用户 + Agent 混合归属允许；管理面归属分类 `key_type_of` 按
  「服务账号 → Agent → 纯团队 → 团队成员 → 个人」顺序返回 `key_type=agent`，
  网关侧 `subject_kind=person` 由 Rust 集成测试断言（双列口径）。
"""

from __future__ import annotations

import unittest

from server.chat import validation
from server.chat import write as chat_write
from server.system import change_routes
from server.usage.key_query import key_type_of


class IdentityChainFailClosed281Test(unittest.TestCase):
    """#281 AC-2：服务账号 + Agent 交共享校验拒绝，用户 + Agent 双列口径。"""

    def test_ac2_key_create_form_passes_service_account_with_agent_to_shared_validation(self):
        # 服务账号 + Agent 是非法归属组合（设计确认 A）：拒绝由网关共享校验统一给出，
        # 管理面表单校验与计划前校验不得自行吞字段、改写组合或在本地另起一套拒绝口径。
        values = {
            "service_account": True,
            "team_id": "tm-1",
            "organization_id": "org-1",
            "agent_id": "agent-1",
        }
        errors = validation.validate_detailed("key_create", values, chat_write.WRITE_KINDS)
        self.assertEqual(errors, [], "管理面表单校验不应本地拒绝或改写服务账号 + Agent")

        op = {"op": "key.create", **values}
        plan_errors = change_routes._plan_form_errors({}, [op])
        self.assertEqual(plan_errors, [], "管理面计划前校验不应本地拒绝服务账号 + Agent")
        self.assertEqual(op, {"op": "key.create", **values}, "计划前校验不得改写 op 的归属字段")

        # 对照：允许的服务账号 + 项目组合同样只做基础字段校验，交给共享校验。
        allowed = {
            "service_account": True,
            "team_id": "tm-1",
            "organization_id": "org-1",
            "project_id": "p-1",
        }
        self.assertEqual(
            validation.validate_detailed("key_create", allowed, chat_write.WRITE_KINDS),
            [],
        )

    def test_ac2_key_type_of_user_plus_agent_is_agent(self):
        # #280 确认的 key_type_of 顺序：服务账号 → Agent → 纯团队 → 团队成员 → 个人。
        # 用户 + Agent 混合允许（确认 B），管理面归属分类取 key_type=agent；
        # 网关主体优先级用户 > Agent > 团队给出 subject_kind=person（Rust 集成测试断言）。
        cases = [
            ({"user_id": "u-1"}, "personal"),
            ({"user_id": "u-1", "team_id": "tm-1"}, "team_member"),
            ({"team_id": "tm-1"}, "team"),
            ({"is_service_account": True, "team_id": "tm-1"}, "service_account"),
            ({"agent_id": "agent-1"}, "agent"),
            ({"user_id": "u-1", "agent_id": "agent-1"}, "agent"),
        ]
        for row, expected in cases:
            with self.subTest(row=row):
                self.assertEqual(key_type_of(row), expected)


if __name__ == "__main__":
    unittest.main()
