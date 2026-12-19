"""把 M5.4 的登记库 model_prices 一次性迁入管理库(ADMIN_DB) v5。

边界：
- 只读登记库；不改登记库（移除价格表由网关 admin migrate --registry v7 负责）；
- 迁移前后校验行数与内容哈希，失败回滚；
- 预览(--plan)不写管理库；
- 重复执行幂等：管理库已有相同数据时不重复插入，数据不一致时拒绝覆盖。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from server.pricing import service as pricing
from server.auth.store import (
    AuthError,
    AuthStore,
)

COLUMNS = list(pricing.PRICE_COLUMNS)


class PricingMigrationError(Exception):
    """迁移参数或源 / 目标数据不满足要求。"""


def _canonical_row(row: Any) -> list[Any]:
    values: list[Any] = []
    for col in COLUMNS:
        value = row[col] if isinstance(row, sqlite3.Row) else row.get(col)
        if col in ("version", "input_price_micros", "output_price_micros", "cache_read_price_micros", "cache_write_price_micros"):
            value = None if value is None else int(value)
        values.append(value)
    return values


def canonical_rows(rows: list[Any]) -> list[list[Any]]:
    result = [_canonical_row(row) for row in rows]
    result.sort(key=lambda item: (str(item[0]), int(item[1])))
    return result


def price_rows_hash(rows: list[Any]) -> str:
    payload = json.dumps(canonical_rows(rows), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _read_registry(registry_path: str) -> tuple[list[dict[str, Any]], bool, int]:
    path = Path(registry_path)
    if not registry_path or not path.exists():
        raise PricingMigrationError("登记库文件不存在")
    try:
        conn = sqlite3.connect(f"file:{registry_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            cols = pricing._table_columns(conn, "model_prices")
            if not cols:
                return [], False, version
            missing = [col for col in COLUMNS if col not in cols]
            if missing:
                raise PricingMigrationError("登记库 model_prices 缺列：" + "、".join(missing))
            rows = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM model_prices ORDER BY id, version"
            ).fetchall()]
            return rows, True, version
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise PricingMigrationError("登记库读不了：" + type(exc).__name__) from exc


def _read_admin(admin_db: str) -> tuple[list[dict[str, Any]], bool]:
    if not admin_db or not Path(admin_db).exists():
        return [], False
    try:
        conn = sqlite3.connect(f"file:{admin_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            cols = pricing._table_columns(conn, "model_prices")
            if not cols or not set(COLUMNS).issubset(cols):
                return [], False
            rows = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM model_prices ORDER BY id, version"
            ).fetchall()]
            return rows, True
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise PricingMigrationError("管理库读不了：" + type(exc).__name__) from exc


def _insert_rows(conn: sqlite3.Connection, rows: list[dict[str, Any]]) -> None:
    placeholders = ",".join("?" for _ in COLUMNS)
    sql = f"INSERT INTO model_prices ({', '.join(COLUMNS)}) VALUES ({placeholders})"
    conn.executemany(sql, [tuple(row.get(col) for col in COLUMNS) for row in rows])


def migrate_prices(
    registry_path: str,
    admin_db_path: str,
    *,
    plan_only: bool = False,
) -> dict[str, Any]:
    if not registry_path:
        raise PricingMigrationError("缺少 --registry 登记库路径")
    if not admin_db_path:
        raise PricingMigrationError("缺少 --admin-db 管理库路径")
    source_rows, table_present, registry_version = _read_registry(registry_path)
    source_count = len(source_rows)
    source_hash = price_rows_hash(source_rows) if table_present else None

    if plan_only:
        admin_rows, admin_table = _read_admin(admin_db_path)
    else:
        try:
            AuthStore(admin_db_path).initialize()
        except (AuthError, OSError, sqlite3.Error) as exc:
            raise PricingMigrationError("管理库无法初始化：" + type(exc).__name__) from exc
        admin_rows, admin_table = _read_admin(admin_db_path)
        if not admin_table:
            raise PricingMigrationError("管理库没有 model_prices 表（需要先升级到 v5）")

    before_count = len(admin_rows)
    before_hash = price_rows_hash(admin_rows) if admin_table else None
    report: dict[str, Any] = {
        "ok": True,
        "mode": "plan" if plan_only else "apply",
        "registry_table_present": table_present,
        "registry_user_version": registry_version,
        "source_count": source_count,
        "source_hash": source_hash,
        "target_count_before": before_count,
        "target_hash_before": before_hash,
        "target_count_after": before_count,
        "target_hash_after": before_hash,
        "inserted": 0,
        "idempotent": False,
    }

    if not table_present:
        report["message"] = (
            "登记库没有 model_prices（已升到 v7 或从未建过价格表）；无需迁入"
            if not admin_rows
            else "登记库没有 model_prices；管理库已有数据，按已迁移处理"
        )
        report["idempotent"] = bool(admin_table)
        if admin_table and before_hash is not None:
            report["target_hash_after"] = before_hash
        return report

    if admin_rows:
        if source_hash == before_hash:
            report["idempotent"] = True
            report["message"] = "管理库已有相同的价格数据，未重复写入"
            return report
        raise PricingMigrationError(
            "管理库已有价格数据与登记库不一致，拒绝覆盖；"
            f"登记库 {source_count} 行/{source_hash[:12]}，管理库 {before_count} 行/{str(before_hash)[:12]}"
        )

    if source_count == 0:
        report["message"] = "登记库价格表为空，无需迁入"
        if plan_only:
            report["target_count_after"] = 0
            report["target_hash_after"] = price_rows_hash([])
        return report

    if plan_only:
        report["would_insert"] = source_count
        report["target_count_after"] = source_count
        report["target_hash_after"] = source_hash
        report["message"] = "预览：将把登记库全部价格版本迁入管理库"
        return report

    try:
        conn = sqlite3.connect(admin_db_path, timeout=5, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM model_prices ORDER BY id, version"
            ).fetchall()]
            if existing:
                if price_rows_hash(existing) == source_hash:
                    conn.execute("ROLLBACK")
                    report["idempotent"] = True
                    report["message"] = "管理库已有相同的价格数据，未重复写入"
                    return report
                conn.execute("ROLLBACK")
                raise PricingMigrationError("管理库在迁移期间出现价格数据不一致，已回滚")
            _insert_rows(conn, source_rows)
            after_rows = [dict(row) for row in conn.execute(
                f"SELECT {', '.join(COLUMNS)} FROM model_prices ORDER BY id, version"
            ).fetchall()]
            after_count = len(after_rows)
            after_hash = price_rows_hash(after_rows)
            if after_count != source_count or after_hash != source_hash:
                conn.execute("ROLLBACK")
                raise PricingMigrationError(
                    f"迁移校验失败：源 {source_count} 行/{source_hash[:12]}，目标 {after_count} 行/{after_hash[:12]}"
                )
            conn.execute("COMMIT")
        finally:
            conn.close()
    except PricingMigrationError:
        raise
    except sqlite3.Error as exc:
        raise PricingMigrationError("写管理库失败：" + type(exc).__name__) from exc

    report.update({
        "inserted": source_count,
        "target_count_after": after_count,
        "target_hash_after": after_hash,
        "message": "已迁入管理库，并通过行数与哈希一致性校验",
    })
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把登记库 model_prices 迁入管理库(ADMIN_DB) v5")
    parser.add_argument("--registry", default="", help="登记库 SQLite 路径")
    parser.add_argument("--admin-db", default=os.environ.get("ADMIN_DB", ""), help="管理库路径，默认取 ADMIN_DB")
    parser.add_argument("--plan", action="store_true", dest="plan_only", help="只预览，不写管理库")
    args = parser.parse_args(argv)
    try:
        report = migrate_prices(args.registry, args.admin_db, plan_only=args.plan_only)
    except PricingMigrationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": type(exc).__name__}, ensure_ascii=False))
        return 4
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
