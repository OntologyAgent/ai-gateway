"""预填模块共用的动态依赖入口：转调 chat_write._admin / chat_write._ro。

测试会 patch chat_write._admin（见 test_permissions），预填迁出后仍走同一模块属性；
运行时的 ADMIN_DB/KEYS_DB/REGISTRY_DB 等配置仍从返回的 main 模块读取。
"""

from __future__ import annotations


def _admin():
    from server.chat import write as chat_write

    return chat_write._admin()


def _ro(path):
    from server.chat import write as chat_write

    return chat_write._ro(path)
