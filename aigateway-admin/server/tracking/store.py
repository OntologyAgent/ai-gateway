"""跟踪存储层（M15 / V1.2 WP5A）：来源、快照、运行、提案与事件。"""

from __future__ import annotations

import gzip
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from server.auth.store import REQUIRED_TABLES as _ADMIN_REQUIRED_TABLES
from server.tracking import common
from server.tracking import sources as sources_service

# 共享定义只有一份：跟踪表的列清单直接引用 auth.REQUIRED_TABLES 里的 tracking_* 子集。
TRACKING_TABLES: dict[str, tuple[str, ...]] = {
    table: tuple(columns)
    for table, columns in _ADMIN_REQUIRED_TABLES.items()
    if table.startswith("tracking_")
}


class TrackingNotReady(Exception):
    """管理库缺少跟踪表、文件缺失或登记库不可读。"""


class TrackingValidationError(Exception):
    """来源或提案参数不合法。"""


class TrackingNotFound(Exception):
    """来源或对象不存在。"""


class TrackingConflict(Exception):
    """提案状态冲突：非待处理状态不能编辑、确认或重复确认。"""

    def __init__(self, message: str, *, code: str = "tracking_proposal_conflict", status: str | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def _connect(admin_db: str | None) -> sqlite3.Connection:
    if not admin_db or not Path(admin_db).exists():
        raise TrackingNotReady("管理库没有配置或文件不存在，无法读写上游跟踪数据。")
    try:
        conn = sqlite3.connect(admin_db, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        raise TrackingNotReady("管理库打不开：" + type(exc).__name__) from exc
    try:
        if not tracking_tables_ready(conn):
            raise TrackingNotReady(
                "管理库还没有跟踪表（tracking_*），请确认管理库已升级到 v5。"
            )
    except TrackingNotReady:
        conn.close()
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise TrackingNotReady("管理库结构读取失败：" + type(exc).__name__) from exc
    return conn


def tracking_tables_ready(conn: sqlite3.Connection) -> bool:
    try:
        for table, columns in TRACKING_TABLES.items():
            present = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if not present or not set(columns).issubset(present):
                return False
    except sqlite3.Error:
        return False
    return True


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    if "enabled" in item and isinstance(item["enabled"], int):
        item["enabled"] = bool(item["enabled"])
    if "template_overridden" in item and isinstance(item["template_overridden"], int):
        item["template_overridden"] = bool(item["template_overridden"])
    if "is_latest" in item and isinstance(item["is_latest"], int):
        item["is_latest"] = bool(item["is_latest"])
    return item


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def read_registry_providers(registry_db: str | None) -> list[dict[str, Any]]:
    """读登记库的接入方与启用接入点数量；停用接入方也返回，由范围规则筛选。"""
    if not registry_db or not Path(registry_db).exists():
        raise TrackingNotReady("管理面没有配置登记库或登记库文件不存在。")
    try:
        conn = sqlite3.connect(f"file:{registry_db}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise TrackingNotReady("登记库打不开：" + type(exc).__name__) from exc
    try:
        provider_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(providers)").fetchall()}
        if not provider_cols:
            raise TrackingNotReady("登记库缺少 providers 表。")
        type_col = "type" if "type" in provider_cols else "NULL AS type"
        name_col = "name" if "name" in provider_cols else "id AS name"
        rows = conn.execute(
            f"SELECT id, {name_col}, enabled, {type_col} FROM providers ORDER BY id"
        ).fetchall()
        endpoint_counts: dict[str, int] = {}
        endpoint_cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(endpoints)").fetchall()}
        if endpoint_cols:
            for row in conn.execute(
                "SELECT provider_id, COUNT(*) FROM endpoints WHERE enabled = 1 GROUP BY provider_id"
            ).fetchall():
                endpoint_counts[str(row[0])] = int(row[1])
    except sqlite3.Error as exc:
        raise TrackingNotReady("登记库读取失败：" + type(exc).__name__) from exc
    finally:
        conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        provider_id = str(row["id"])
        raw_type = row["type"] if "type" in row.keys() else None
        result.append(
            {
                "provider_id": provider_id,
                "name": str(row["name"] or provider_id),
                "enabled": bool(row["enabled"]),
                "type": str(raw_type).strip() if isinstance(raw_type, str) and raw_type.strip() else None,
                "enabled_endpoints": endpoint_counts.get(provider_id, 0),
            }
        )
    return result


def read_tracking_providers(admin_db: str | None) -> dict[str, dict[str, Any]]:
    conn = _connect(admin_db)
    try:
        rows = conn.execute("SELECT provider_id, enabled, updated_by, updated_at FROM tracking_providers").fetchall()
        return {str(row["provider_id"]): _row_dict(row) for row in rows}
    finally:
        conn.close()


def set_provider_tracking(
    admin_db: str | None,
    provider_id: str,
    enabled: bool,
    *,
    actor: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    if not isinstance(provider_id, str) or not sources_service._SOURCE_ID_RE.match(provider_id):
        raise TrackingValidationError("接入方编号非法")
    if not isinstance(enabled, bool):
        raise TrackingValidationError("enabled 必须是布尔值")
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO tracking_providers (provider_id, enabled, updated_by, updated_at)"
            " VALUES (?, ?, ?, ?)",
            (provider_id, 1 if enabled else 0, actor, stamp),
        )
        conn.commit()
        return {"provider_id": provider_id, "enabled": enabled, "updated_by": actor, "updated_at": stamp}
    finally:
        conn.close()


def load_tracking_sources(
    admin_db: str | None,
    *,
    provider_id: str | None = None,
    enabled_only: bool = False,
) -> list[dict[str, Any]]:
    conn = _connect(admin_db)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if provider_id is not None:
            clauses.append("provider_id = ?")
            params.append(provider_id)
        if enabled_only:
            clauses.append("enabled = 1")
        sql = "SELECT * FROM tracking_sources"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY provider_id, source_id"
        return [_row_dict(row) for row in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        conn.close()


def _get_source_row(conn: sqlite3.Connection, provider_id: str, source_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM tracking_sources WHERE provider_id = ? AND source_id = ?",
        (provider_id, source_id),
    ).fetchone()
    return _row_dict(row) if row is not None else None


def sync_template_sources(
    admin_db: str | None,
    provider_id: str,
    template_sources: list[dict[str, Any]],
    *,
    now_iso: str | None = None,
    allow_loopback: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    """把模板来源合并进 tracking_sources；返回实际执行的 insert / update / disable 计划。"""
    stamp = now_iso or common.utc_now_iso()
    normalized: list[dict[str, Any]] = []
    problems: list[str] = []
    for source in template_sources:
        errors = sources_service.validate_source_fields(source, allow_loopback=allow_loopback)
        if errors:
            problems.extend(errors)
            continue
        normalized.append(sources_service.normalize_source(source, allow_loopback=allow_loopback))
    if problems:
        raise TrackingValidationError("；".join(problems))
    conn = _connect(admin_db)
    try:
        existing = [
            _row_dict(row)
            for row in conn.execute(
                "SELECT * FROM tracking_sources WHERE provider_id = ?", (provider_id,)
            ).fetchall()
        ]
        actions = sources_service.plan_source_sync(existing, normalized)
        for source in actions["insert"]:
            conn.execute(
                "INSERT INTO tracking_sources (provider_id, source_id, kind, url, label, extract_hint,"
                " enabled, origin, template_overridden, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'template', 0, ?, ?)",
                (
                    provider_id, source["source_id"], source["kind"], source["url"],
                    source["label"], source["extract_hint"],
                    1 if source["enabled_by_default"] else 0, stamp, stamp,
                ),
            )
        for source in actions["update"]:
            conn.execute(
                "UPDATE tracking_sources SET kind = ?, url = ?, label = ?, extract_hint = ?, updated_at = ?"
                " WHERE provider_id = ? AND source_id = ?",
                (
                    source["kind"], source["url"], source["label"], source["extract_hint"], stamp,
                    provider_id, source["source_id"],
                ),
            )
        for source in actions["disable"]:
            conn.execute(
                "UPDATE tracking_sources SET enabled = 0, updated_at = ?"
                " WHERE provider_id = ? AND source_id = ?",
                (stamp, provider_id, source["source_id"]),
            )
        conn.commit()
        return actions
    finally:
        conn.close()


def override_source(
    admin_db: str | None,
    provider_id: str,
    source_id: str,
    *,
    enabled: bool | None = None,
    url: str | None = None,
    label: str | None = None,
    extract_hint: str | None = None,
    kind: str | None = None,
    now_iso: str | None = None,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """按接入方覆盖或启停已有来源；标记 template_overridden 后模板同步不再覆盖。"""
    if enabled is not None and not isinstance(enabled, bool):
        raise TrackingValidationError("enabled 必须是布尔值")
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        row = _get_source_row(conn, provider_id, source_id)
        if row is None:
            raise TrackingNotFound(f"找不到数据源：{provider_id}/{source_id}")
        merged = dict(row)
        if kind is not None:
            merged["kind"] = kind
        if url is not None:
            merged["url"] = url
        if label is not None:
            merged["label"] = label
        if extract_hint is not None:
            merged["extract_hint"] = extract_hint
        errors = sources_service.validate_source_fields(
            {
                "source_id": source_id,
                "kind": merged.get("kind"),
                "url": merged.get("url"),
                "label": merged.get("label") or "",
                "extract_hint": merged.get("extract_hint") or "",
                "enabled_by_default": True,
            },
            allow_loopback=allow_loopback,
        )
        if errors:
            raise TrackingValidationError("；".join(errors))
        next_enabled = row["enabled"] if enabled is None else bool(enabled)
        conn.execute(
            "UPDATE tracking_sources SET kind = ?, url = ?, label = ?, extract_hint = ?, enabled = ?,"
            " template_overridden = 1, updated_at = ? WHERE provider_id = ? AND source_id = ?",
            (
                str(merged.get("kind") or ""), str(merged.get("url") or "").strip(),
                str(merged.get("label") or "").strip(), str(merged.get("extract_hint") or "").strip(),
                1 if next_enabled else 0, stamp, provider_id, source_id,
            ),
        )
        conn.commit()
        updated = _get_source_row(conn, provider_id, source_id)
        return updated or {}
    finally:
        conn.close()


def create_custom_source(
    admin_db: str | None,
    provider_id: str,
    source: dict[str, Any],
    *,
    now_iso: str | None = None,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """新增自定义来源；origin=custom 且 template_overridden=1，模板同步永不覆盖。"""
    try:
        normalized = sources_service.normalize_source(source, allow_loopback=allow_loopback)
    except sources_service.SourceValidationError as exc:
        raise TrackingValidationError(str(exc)) from exc
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        if _get_source_row(conn, provider_id, normalized["source_id"]) is not None:
            raise TrackingValidationError(f"数据源已存在：{provider_id}/{normalized['source_id']}")
        count = int(
            conn.execute(
                "SELECT COUNT(*) FROM tracking_sources WHERE provider_id = ?", (provider_id,)
            ).fetchone()[0]
        )
        if count >= sources_service.MAX_SOURCES_PER_PROVIDER:
            raise TrackingValidationError(f"每个接入方最多 {sources_service.MAX_SOURCES_PER_PROVIDER} 个数据源")
        conn.execute(
            "INSERT INTO tracking_sources (provider_id, source_id, kind, url, label, extract_hint,"
            " enabled, origin, template_overridden, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'custom', 1, ?, ?)",
            (
                provider_id, normalized["source_id"], normalized["kind"], normalized["url"],
                normalized["label"], normalized["extract_hint"],
                1 if normalized["enabled_by_default"] else 0, stamp, stamp,
            ),
        )
        conn.commit()
        return _get_source_row(conn, provider_id, normalized["source_id"]) or {}
    finally:
        conn.close()


def create_run(
    admin_db: str | None,
    run_id: str,
    *,
    trigger: str,
    triggered_by: str | None,
    now_iso: str | None = None,
    provider_count: int = 0,
    source_count: int = 0,
) -> None:
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute(
            "INSERT INTO tracking_runs (run_id, started_at, trigger, status, provider_count,"
            " source_count, changed_count, failed_count, triggered_by) VALUES (?, ?, ?, 'running', ?, ?, 0, 0, ?)",
            (run_id, stamp, trigger, int(provider_count), int(source_count), triggered_by),
        )
        conn.commit()
    finally:
        conn.close()


def finish_run(
    admin_db: str | None,
    run_id: str,
    *,
    status: str,
    changed_count: int,
    failed_count: int,
    analysis_mode: str | None,
    error_summary: str | None,
    now_iso: str | None = None,
) -> None:
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute(
            "UPDATE tracking_runs SET finished_at = ?, status = ?, changed_count = ?, failed_count = ?,"
            " analysis_mode = ?, error_summary = ? WHERE run_id = ?",
            (
                stamp, status, int(changed_count), int(failed_count),
                analysis_mode, (error_summary or "")[:1000] or None, run_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def add_run_item(
    admin_db: str | None,
    run_id: str,
    provider_id: str,
    source_id: str,
    *,
    status: str,
    http_status: int | None = None,
    snapshot_id: int | None = None,
    error: str | None = None,
) -> None:
    conn = _connect(admin_db)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO tracking_run_items (run_id, provider_id, source_id, status,"
            " http_status, snapshot_id, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, provider_id, source_id, status, http_status, snapshot_id, (error or "")[:500] or None),
        )
        conn.commit()
    finally:
        conn.close()


def get_run(admin_db: str | None, run_id: str) -> dict[str, Any] | None:
    conn = _connect(admin_db)
    try:
        row = conn.execute("SELECT * FROM tracking_runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["items"] = [
            dict(item_row)
            for item_row in conn.execute(
                "SELECT * FROM tracking_run_items WHERE run_id = ? ORDER BY provider_id, source_id",
                (run_id,),
            ).fetchall()
        ]
        return item
    finally:
        conn.close()


def list_runs(admin_db: str | None, *, limit: int = 50) -> list[dict[str, Any]]:
    conn = _connect(admin_db)
    try:
        rows = conn.execute(
            "SELECT * FROM tracking_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def update_source_success(
    admin_db: str | None,
    provider_id: str,
    source_id: str,
    *,
    checked_at: str,
    http_status: int | None,
    changed_at: str | None = None,
    content_hash: str | None = None,
    snapshot_id: int | None = None,
    now_iso: str | None = None,
) -> None:
    stamp = now_iso or checked_at
    assignments = ["last_checked_at = ?", "last_error = NULL", "updated_at = ?"]
    params: list[Any] = [checked_at, stamp]
    if http_status is not None:
        assignments.append("last_http_status = ?")
        params.append(int(http_status))
    if changed_at is not None:
        assignments.append("last_changed_at = ?")
        params.append(changed_at)
    if content_hash is not None:
        assignments.append("last_content_hash = ?")
        params.append(content_hash)
    if snapshot_id is not None:
        assignments.append("last_snapshot_id = ?")
        params.append(int(snapshot_id))
    params.extend([provider_id, source_id])
    conn = _connect(admin_db)
    try:
        conn.execute(
            f"UPDATE tracking_sources SET {', '.join(assignments)} WHERE provider_id = ? AND source_id = ?",
            tuple(params),
        )
        conn.commit()
    finally:
        conn.close()


def update_source_failure(
    admin_db: str | None,
    provider_id: str,
    source_id: str,
    *,
    checked_at: str,
    error: str,
    http_status: int | None = None,
    now_iso: str | None = None,
) -> None:
    stamp = now_iso or checked_at
    conn = _connect(admin_db)
    try:
        if http_status is not None:
            conn.execute(
                "UPDATE tracking_sources SET last_checked_at = ?, last_http_status = ?, last_error = ?,"
                " updated_at = ? WHERE provider_id = ? AND source_id = ?",
                (checked_at, int(http_status), str(error)[:500], stamp, provider_id, source_id),
            )
        else:
            conn.execute(
                "UPDATE tracking_sources SET last_checked_at = ?, last_error = ?, updated_at = ?"
                " WHERE provider_id = ? AND source_id = ?",
                (checked_at, str(error)[:500], stamp, provider_id, source_id),
            )
        conn.commit()
    finally:
        conn.close()


def save_snapshot(
    admin_db: str | None,
    *,
    provider_id: str,
    source_id: str,
    url: str,
    fetched_at: str,
    content_hash: str,
    raw_hash: str | None,
    http_status: int | None,
    content_type: str | None,
    title: str,
    text_content: str,
    raw_body: bytes | None,
    now_iso: str | None = None,
) -> int:
    stamp = now_iso or fetched_at
    compressed = gzip.compress(raw_body, mtime=0) if raw_body else None
    conn = _connect(admin_db)
    try:
        cursor = conn.execute(
            "INSERT INTO tracking_snapshots (provider_id, source_id, url, fetched_at, content_hash,"
            " raw_hash, http_status, content_type, title, text_content, raw_body_gz, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                provider_id, source_id, url, fetched_at, content_hash, raw_hash,
                http_status, content_type, title, text_content, compressed, stamp,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)
    finally:
        conn.close()


def latest_snapshot(admin_db: str | None, provider_id: str, source_id: str) -> dict[str, Any] | None:
    conn = _connect(admin_db)
    try:
        row = conn.execute(
            "SELECT * FROM tracking_snapshots WHERE provider_id = ? AND source_id = ?"
            " ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (provider_id, source_id),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def prune_snapshots(admin_db: str | None, *, now_iso: str, keep_days: int = 180) -> int:
    """保留每源最近一次快照与最近 keep_days 天内的变化快照，删除更早的非最新快照。"""
    try:
        now_dt = datetime.strptime(now_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        now_dt = datetime.now(timezone.utc)
    cutoff = (now_dt - timedelta(days=max(1, int(keep_days)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = _connect(admin_db)
    try:
        latest_ids = [
            int(row[0])
            for row in conn.execute(
                "SELECT MAX(id) FROM tracking_snapshots GROUP BY provider_id, source_id"
            ).fetchall()
        ]
        placeholders = ",".join("?" for _ in latest_ids)
        params: list[Any] = [cutoff]
        sql = "DELETE FROM tracking_snapshots WHERE created_at < ?"
        if latest_ids:
            sql += f" AND id NOT IN ({placeholders})"
            params.extend(latest_ids)
        cursor = conn.execute(sql, tuple(params))
        conn.commit()
        return int(cursor.rowcount)
    finally:
        conn.close()


def source_failure_streak(admin_db: str | None, provider_id: str, source_id: str) -> int:
    """按运行时间倒序统计该来源连续失败次数。"""
    conn = _connect(admin_db)
    try:
        rows = conn.execute(
            "SELECT ri.status FROM tracking_run_items ri JOIN tracking_runs r ON r.run_id = ri.run_id"
            " WHERE ri.provider_id = ? AND ri.source_id = ?"
            " ORDER BY r.started_at DESC, ri.rowid DESC",
            (provider_id, source_id),
        ).fetchall()
    finally:
        conn.close()
    streak = 0
    for row in rows:
        if str(row["status"]) == "failed":
            streak += 1
        else:
            break
    return streak


def record_event(
    admin_db: str | None,
    event: str,
    *,
    proposal_id: str | None = None,
    actor_id: str | None = None,
    detail: dict[str, Any] | None = None,
    now_iso: str | None = None,
) -> int:
    stamp = now_iso or common.utc_now_iso()
    payload = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    conn = _connect(admin_db)
    try:
        cursor = conn.execute(
            "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json) VALUES (?, ?, ?, ?, ?)",
            (stamp, proposal_id, event, actor_id, payload),
        )
        conn.commit()
        return int(cursor.lastrowid)
    finally:
        conn.close()


def _insert_evidence(
    conn: sqlite3.Connection,
    proposal_id: str,
    evidence: list[dict[str, Any]],
    *,
    snapshot_id: int | None,
    observed_at: str,
    now_iso: str,
    is_latest: bool = True,
) -> None:
    for item in evidence:
        conn.execute(
            "INSERT INTO tracking_proposal_evidence (proposal_id, snapshot_id, source_id, url, excerpt,"
            " observed_at, is_latest, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal_id, snapshot_id, str(item.get("source_id") or ""), str(item.get("url") or ""),
                str(item.get("excerpt") or ""), observed_at, 1 if is_latest else 0, now_iso,
            ),
        )


def persist_finding(
    admin_db: str | None,
    *,
    provider_id: str,
    finding: dict[str, Any],
    source: dict[str, Any],
    snapshot_id: int | None,
    observed_at: str,
    now_iso: str | None = None,
    analysis_mode: str,
    analysis_model: str | None,
    prompt_version: str | None,
) -> dict[str, Any]:
    """写入待处理提案；同逻辑键已有待处理提案时合并并追加证据与修订。"""
    if not isinstance(finding, dict):
        raise TrackingValidationError("finding 必须是对象")
    logical_key = str(finding.get("logical_key") or "").strip()
    change_type = str(finding.get("change_type") or "").strip()
    if not logical_key or not change_type:
        raise TrackingValidationError("finding 缺少 logical_key 或 change_type")
    stamp = now_iso or observed_at
    payload = {
        "summary": str(finding.get("summary") or ""),
        "proposed_fields": finding.get("proposed_fields") if isinstance(finding.get("proposed_fields"), dict) else {},
        "requires_review": bool(finding.get("requires_review")),
        "logical_key_hint": finding.get("logical_key_hint"),
    }
    payload_text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    evidence = [item for item in (finding.get("evidence") or []) if isinstance(item, dict)]
    effective_from = finding.get("effective_from")
    effective_to = finding.get("effective_to")
    confidence = finding.get("confidence")
    conn = _connect(admin_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id, merge_count FROM tracking_proposals WHERE logical_key = ? AND status = 'pending'",
            (logical_key,),
        ).fetchone()
        if existing is not None:
            proposal_id = str(existing["id"])
            new_count = int(existing["merge_count"] or 1) + 1
            conn.execute(
                "UPDATE tracking_proposals SET payload_json = ?, effective_from = ?, effective_to = ?,"
                " confidence = ?, analysis_mode = ?, analysis_model = ?, prompt_version = ?,"
                " merge_count = ?, last_seen_at = ?, updated_at = ? WHERE id = ?",
                (
                    payload_text, effective_from, effective_to, confidence, analysis_mode,
                    analysis_model, prompt_version, new_count, observed_at, stamp, proposal_id,
                ),
            )
            conn.execute(
                "UPDATE tracking_proposal_evidence SET is_latest = 0 WHERE proposal_id = ?",
                (proposal_id,),
            )
            _insert_evidence(
                conn, proposal_id, evidence, snapshot_id=snapshot_id, observed_at=observed_at,
                now_iso=stamp, is_latest=True,
            )
            next_revision = int(
                conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) + 1 FROM tracking_proposal_revisions WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()[0]
            )
            conn.execute(
                "INSERT INTO tracking_proposal_revisions (proposal_id, revision, created_at, reason,"
                " payload_json, effective_from, effective_to, snapshot_id) VALUES (?, ?, ?, 'merge', ?, ?, ?, ?)",
                (proposal_id, next_revision, stamp, payload_text, effective_from, effective_to, snapshot_id),
            )
            conn.execute(
                "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
                " VALUES (?, ?, 'merged', NULL, ?)",
                (
                    stamp, proposal_id,
                    json.dumps(
                        {"merge_count": new_count, "source_id": source.get("source_id"), "snapshot_id": snapshot_id},
                        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                    ),
                ),
            )
            conn.execute("COMMIT")
            return {"proposal_id": proposal_id, "merged": True, "merge_count": new_count}
        proposal_id = "tp_" + uuid.uuid4().hex[:16]
        conn.execute(
            "INSERT INTO tracking_proposals (id, provider_id, change_type, change_level, logical_key,"
            " title, status, target_op, payload_json, effective_from, effective_to, confidence,"
            " analysis_mode, analysis_model, prompt_version, merge_count, first_seen_at, last_seen_at,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (
                proposal_id, provider_id, change_type, str(finding.get("change_level") or "info"),
                logical_key, str(finding.get("title") or "上游变化"), finding.get("target_op"),
                payload_text, effective_from, effective_to, confidence, analysis_mode,
                analysis_model, prompt_version, observed_at, observed_at, stamp, stamp,
            ),
        )
        _insert_evidence(
            conn, proposal_id, evidence, snapshot_id=snapshot_id, observed_at=observed_at,
            now_iso=stamp, is_latest=True,
        )
        conn.execute(
            "INSERT INTO tracking_proposal_revisions (proposal_id, revision, created_at, reason,"
            " payload_json, effective_from, effective_to, snapshot_id) VALUES (?, 1, ?, 'initial', ?, ?, ?, ?)",
            (proposal_id, stamp, payload_text, effective_from, effective_to, snapshot_id),
        )
        conn.execute(
            "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
            " VALUES (?, ?, 'discovered', NULL, ?)",
            (
                stamp, proposal_id,
                json.dumps(
                    {"source_id": source.get("source_id"), "snapshot_id": snapshot_id, "analysis_mode": analysis_mode},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ),
            ),
        )
        conn.execute("COMMIT")
        return {"proposal_id": proposal_id, "merged": False, "merge_count": 1}
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def pending_proposal_counts(admin_db: str | None) -> dict[str, int]:
    """按变化类型统计待处理提案数量（overview 用）。"""
    conn = _connect(admin_db)
    try:
        rows = conn.execute(
            "SELECT change_type, COUNT(*) FROM tracking_proposals WHERE status = 'pending'"
            " GROUP BY change_type ORDER BY change_type"
        ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}
    finally:
        conn.close()


_PRICE_PROPOSAL_TYPES = ("price", "rule")
_PRICE_PROPOSAL_OPS = ("price.publish", "price_rule.publish")


def _connect_readonly(admin_db: str | None) -> sqlite3.Connection:
    """只读打开管理库并确认跟踪表齐全；供草案解析等只读消费方使用，绝不写入。"""
    if not admin_db or not Path(admin_db).exists():
        raise TrackingNotReady("管理库没有配置或文件不存在，无法读取上游跟踪提案。")
    try:
        conn = sqlite3.connect(f"file:{Path(admin_db)}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        raise TrackingNotReady("管理库打不开：" + type(exc).__name__) from exc
    try:
        if not tracking_tables_ready(conn):
            raise TrackingNotReady("管理库还没有跟踪表（tracking_*），跳过提案来源。")
    except TrackingNotReady:
        conn.close()
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise TrackingNotReady("管理库结构读取失败：" + type(exc).__name__) from exc
    return conn


def _proposal_with_evidence(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["payload_json"] = _parse_json_object(item.get("payload_json"))
    evidence: list[dict[str, Any]] = []
    for ev in conn.execute(
        "SELECT source_id, url, excerpt, observed_at, is_latest FROM tracking_proposal_evidence"
        " WHERE proposal_id = ? ORDER BY is_latest DESC, observed_at DESC, id DESC LIMIT 10",
        (item["id"],),
    ).fetchall():
        record = dict(ev)
        record["is_latest"] = bool(record.get("is_latest"))
        evidence.append(record)
    item["evidence"] = evidence
    return item


TRACKING_LIFECYCLE_EVENTS = (
    "discovered", "merged", "edited", "applying", "applied", "apply_failed", "ignored", "rejected",
)
TRACKING_PRICE_TARGET_OPS = frozenset({
    "price.publish", "price_rule.publish", "billing_plan.publish", "credit_pack.publish", "provider_fee.publish",
})
_TRACKING_RESULT = {
    "applied": "applied",
    "apply_failed": "failed",
    "ignored": "rejected",
    "rejected": "rejected",
}


def _tracking_change_reason(event: str, detail: dict[str, Any], merge_count: Any, change_id: str | None) -> str:
    raw_reason = common.redact_text(detail.get("reason"), 200)
    if event == "ignored":
        return "忽略提案" + ("：" + raw_reason if raw_reason else "")
    if event == "rejected":
        return "驳回提案" + ("：" + raw_reason if raw_reason else "")
    if event == "merged":
        count = int(merge_count or 0)
        return "与待处理提案合并" + (f"（第 {count} 次）" if count else "")
    if event == "applied":
        return "确认生效" + (f"：{change_id}" if change_id else "")
    if event == "apply_failed":
        error = common.redact_text(detail.get("error"), 200)
        return "生效失败" + ("：" + error if error else "")
    if event == "edited":
        return "编辑提案"
    if event == "applying":
        return "确认生效中"
    return "上游页面发现变化"


def tracking_changes(admin_db: str | None, *, limit: int = 200) -> list[dict[str, Any]]:
    """M15.11：把跟踪提案的发现/合并/忽略/驳回/生效/失败生命周期投影成 /api/changes 行。

    只输出脱敏后的摘要、来源 URL 与证据片段；不返回 payload 原始字段、快照正文或用量明细。
    跟踪表不存在时返回空列表，让既有变更记录继续可读。
    """
    safe_limit = max(1, min(int(limit), 200))
    try:
        conn = _connect_readonly(admin_db)
    except TrackingNotReady:
        return []
    try:
        rows = conn.execute(
            "SELECT e.id AS event_id, e.ts AS event_ts, e.proposal_id AS event_proposal_id,"
            " e.event AS event_name, e.actor_id AS event_actor, e.detail_json AS event_detail_json,"
            " p.provider_id AS provider_id, p.change_type AS change_type, p.title AS proposal_title,"
            " p.target_op AS target_op, p.payload_json AS payload_json, p.applied_change_id AS applied_change_id,"
            " p.merge_count AS merge_count, p.effective_from AS effective_from"
            " FROM tracking_events e LEFT JOIN tracking_proposals p ON p.id = e.proposal_id"
            " WHERE e.proposal_id IS NOT NULL AND e.proposal_id != ''"
            f" AND e.event IN ({','.join('?' for _ in TRACKING_LIFECYCLE_EVENTS)})"
            " ORDER BY e.ts DESC, e.id DESC LIMIT ?",
            (*TRACKING_LIFECYCLE_EVENTS, safe_limit),
        ).fetchall()
        proposal_ids = sorted({str(row["event_proposal_id"]) for row in rows})
        evidence: dict[str, dict[str, Any]] = {}
        if proposal_ids:
            placeholders = ",".join("?" for _ in proposal_ids)
            for ev_row in conn.execute(
                f"SELECT proposal_id, source_id, url, excerpt FROM tracking_proposal_evidence"
                f" WHERE proposal_id IN ({placeholders})"
                " ORDER BY is_latest DESC, observed_at DESC, id DESC",
                tuple(proposal_ids),
            ).fetchall():
                key = str(ev_row["proposal_id"])
                if key not in evidence:
                    evidence[key] = {
                        "source_id": ev_row["source_id"],
                        "url": ev_row["url"],
                        "excerpt": ev_row["excerpt"],
                    }
    except sqlite3.Error:
        return []
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for row in rows:
        event = str(row["event_name"] or "")
        proposal_id = str(row["event_proposal_id"] or "")
        detail = _parse_json_object(row["event_detail_json"])
        payload = _parse_json_object(row["payload_json"])
        title = common.redact_text(row["proposal_title"] or "", 200) or f"跟踪提案 {proposal_id}"
        summary = common.redact_text(payload.get("summary") or payload.get("title") or title, 300)
        target_op = str(row["target_op"] or "").strip() or None
        category = "price" if target_op in TRACKING_PRICE_TARGET_OPS else "config"
        found = evidence.get(proposal_id, {})
        source_url = common.redact_text(found.get("url"), 500)
        excerpt = common.redact_text(found.get("excerpt"), 200)
        change_id = str(row["applied_change_id"] or detail.get("change_id") or "").strip() or None
        merge_count = row["merge_count"]
        reason = _tracking_change_reason(event, detail, merge_count, change_id)
        detail_parts = [summary] if summary else []
        if source_url:
            detail_parts.append("来源：" + source_url)
        if excerpt:
            detail_parts.append("证据：" + excerpt)
        op_name = f"tracking.{event}"
        out.append(
            {
                "change_id": f"tracking-{row['event_id']}",
                "ts": str(row["event_ts"] or ""),
                "actor": str(row["event_actor"] or "system"),
                "source_ip": None,
                "reason": reason,
                "result": _TRACKING_RESULT.get(event, "pending"),
                "ops": [{"op": op_name, "id": proposal_id, "provider_id": row["provider_id"]}],
                "category": category,
                "scope": None,
                "detail": "；".join(detail_parts)[:600],
                "changes": [],
                "source": "tracking_changes",
                "event": event,
                "target": op_name,
                "proposal_id": proposal_id,
                "applied_change_id": change_id,
                "provider_id": row["provider_id"],
                "title": title,
                "summary": summary,
                "source_url": source_url or None,
                "evidence_excerpt": excerpt or None,
                "effective_from": row["effective_from"],
            }
        )
    return out


def latest_evidence_by_proposal(admin_db: str | None, proposal_ids: list[str]) -> dict[str, dict[str, Any]]:
    """批量取各提案最新一条证据的 source_id / url（overview 卡片展示来源用）。"""
    ids = [str(item) for item in proposal_ids if item]
    if not ids:
        return {}
    conn = _connect_readonly(admin_db)
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT proposal_id, source_id, url, observed_at FROM tracking_proposal_evidence"
            f" WHERE proposal_id IN ({placeholders})"
            " ORDER BY is_latest DESC, observed_at DESC, id DESC",
            tuple(ids),
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            key = str(row["proposal_id"])
            if key not in out:
                out[key] = {
                    "source_id": row["source_id"],
                    "url": row["url"],
                    "observed_at": row["observed_at"],
                }
        return out
    finally:
        conn.close()


def pending_price_proposals(admin_db: str | None, provider_id: str) -> list[dict[str, Any]]:
    """只读列出某接入方待处理的价格 / 规则提案与最新证据（按更新时间倒序）。"""
    if not isinstance(provider_id, str) or not provider_id:
        return []
    conn = _connect_readonly(admin_db)
    try:
        rows = conn.execute(
            "SELECT * FROM tracking_proposals WHERE status = 'pending' AND provider_id = ?"
            " AND (change_type IN (?, ?) OR target_op IN (?, ?))"
            " ORDER BY updated_at DESC, id DESC LIMIT 100",
            (provider_id, _PRICE_PROPOSAL_TYPES[0], _PRICE_PROPOSAL_TYPES[1], _PRICE_PROPOSAL_OPS[0], _PRICE_PROPOSAL_OPS[1]),
        ).fetchall()
        return [_proposal_with_evidence(conn, row) for row in rows]
    except sqlite3.Error as exc:
        raise TrackingNotReady("跟踪提案读取失败：" + type(exc).__name__) from exc
    finally:
        conn.close()


def get_pending_price_proposal(admin_db: str | None, proposal_id: str) -> dict[str, Any] | None:
    """只读取单条待处理价格 / 规则提案（含最新证据）；不存在返回 None。"""
    if not isinstance(proposal_id, str) or not proposal_id:
        return None
    conn = _connect_readonly(admin_db)
    try:
        row = conn.execute(
            "SELECT * FROM tracking_proposals WHERE id = ? AND status = 'pending'"
            " AND (change_type IN (?, ?) OR target_op IN (?, ?))",
            (proposal_id, _PRICE_PROPOSAL_TYPES[0], _PRICE_PROPOSAL_TYPES[1], _PRICE_PROPOSAL_OPS[0], _PRICE_PROPOSAL_OPS[1]),
        ).fetchone()
        if row is None:
            return None
        return _proposal_with_evidence(conn, row)
    except sqlite3.Error as exc:
        raise TrackingNotReady("跟踪提案读取失败：" + type(exc).__name__) from exc
    finally:
        conn.close()


def get_proposal(admin_db: str | None, proposal_id: str) -> dict[str, Any] | None:
    """提案详情：主表 + 证据 + 修订 + 生命周期事件。"""
    conn = _connect(admin_db)
    try:
        row = conn.execute("SELECT * FROM tracking_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            return None
        proposal = dict(row)
        proposal["payload_json"] = _parse_json_object(proposal.get("payload_json"))
        evidence = []
        for item in conn.execute(
            "SELECT id, proposal_id, snapshot_id, source_id, url, excerpt, observed_at, is_latest, created_at"
            " FROM tracking_proposal_evidence WHERE proposal_id = ? ORDER BY observed_at DESC, id DESC",
            (proposal_id,),
        ).fetchall():
            record = dict(item)
            record["is_latest"] = bool(record.get("is_latest"))
            evidence.append(record)
        revisions = []
        for item in conn.execute(
            "SELECT id, proposal_id, revision, created_at, reason, payload_json, effective_from, effective_to, snapshot_id"
            " FROM tracking_proposal_revisions WHERE proposal_id = ? ORDER BY revision DESC",
            (proposal_id,),
        ).fetchall():
            record = dict(item)
            record["payload_json"] = _parse_json_object(record.get("payload_json"))
            revisions.append(record)
        events = []
        for item in conn.execute(
            "SELECT id, ts, proposal_id, event, actor_id, detail_json FROM tracking_events"
            " WHERE proposal_id = ? ORDER BY id DESC",
            (proposal_id,),
        ).fetchall():
            record = dict(item)
            record["detail_json"] = _parse_json_object(record.get("detail_json"))
            events.append(record)
        return {"proposal": proposal, "evidence": evidence, "revisions": revisions, "events": events}
    finally:
        conn.close()

def update_proposal(
    admin_db: str | None,
    proposal_id: str,
    *,
    updates: dict[str, Any],
    actor_id: str | None,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    """编辑待处理提案的标题、摘要、拟改字段或生效期；仅 pending 允许，写修订与事件。"""
    if not isinstance(updates, dict) or not updates:
        raise TrackingValidationError("至少提供 title / summary / proposed_fields / requires_review / effective_from / effective_to 之一")
    allowed = {"title", "summary", "proposed_fields", "requires_review", "effective_from", "effective_to"}
    unknown = sorted(set(updates.keys()) - allowed)
    if unknown:
        raise TrackingValidationError("不支持编辑字段：" + "、".join(str(key) for key in unknown))
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM tracking_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise TrackingNotFound(f"找不到跟踪提案：{proposal_id}")
        current = dict(row)
        if str(current.get("status")) != "pending":
            raise TrackingConflict(
                f"提案当前状态为 {current.get('status')}，只有待处理提案可以编辑。",
                code="tracking_proposal_not_pending",
                status=str(current.get("status")),
            )
        payload = _parse_json_object(current.get("payload_json"))
        if "summary" in updates:
            payload["summary"] = updates["summary"]
        if "proposed_fields" in updates:
            payload["proposed_fields"] = updates["proposed_fields"]
        if "requires_review" in updates:
            payload["requires_review"] = bool(updates["requires_review"])
        payload_text = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        title = str(updates["title"]) if "title" in updates else str(current.get("title") or "")
        effective_from = updates["effective_from"] if "effective_from" in updates else current.get("effective_from")
        effective_to = updates["effective_to"] if "effective_to" in updates else current.get("effective_to")
        if effective_from and effective_to and str(effective_to) <= str(effective_from):
            raise TrackingValidationError("effective_to 必须晚于 effective_from")
        conn.execute(
            "UPDATE tracking_proposals SET title = ?, payload_json = ?, effective_from = ?, effective_to = ?,"
            " updated_at = ? WHERE id = ? AND status = 'pending'",
            (title, payload_text, effective_from, effective_to, stamp, proposal_id),
        )
        next_revision = int(
            conn.execute(
                "SELECT COALESCE(MAX(revision), 0) + 1 FROM tracking_proposal_revisions WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO tracking_proposal_revisions (proposal_id, revision, created_at, reason,"
            " payload_json, effective_from, effective_to, snapshot_id) VALUES (?, ?, ?, 'manual_edit', ?, ?, ?, NULL)",
            (proposal_id, next_revision, stamp, payload_text, effective_from, effective_to),
        )
        detail = json.dumps(
            {"fields": sorted(updates.keys()), "revision": next_revision},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        conn.execute(
            "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json) VALUES (?, ?, 'edited', ?, ?)",
            (stamp, proposal_id, actor_id, detail),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return get_proposal(admin_db, proposal_id)


def decide_proposal(
    admin_db: str | None,
    proposal_id: str,
    *,
    action: str,
    reason: str,
    actor_id: str | None,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    """忽略或驳回待处理提案；必须填写理由，写事件与操作人。"""
    if action not in ("ignore", "reject"):
        raise TrackingValidationError("action 只能是 ignore 或 reject")
    text = str(reason or "").strip()
    if not text:
        raise TrackingValidationError("忽略或驳回需要填写理由")
    if len(text) > 500:
        raise TrackingValidationError("理由最长 500 字")
    if common.has_control(text.replace("\n", "").replace("\t", "")):
        raise TrackingValidationError("理由不能包含控制字符")
    status = "ignored" if action == "ignore" else "rejected"
    event = status
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status FROM tracking_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise TrackingNotFound(f"找不到跟踪提案：{proposal_id}")
        if str(row["status"]) != "pending":
            raise TrackingConflict(
                f"提案当前状态为 {row['status']}，只有待处理提案可以{('忽略' if action == 'ignore' else '驳回')}。",
                code="tracking_proposal_not_pending",
                status=str(row["status"]),
            )
        conn.execute(
            "UPDATE tracking_proposals SET status = ?, decided_by = ?, decided_at = ?,"
            " decision_reason = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
            (status, actor_id, stamp, text, stamp, proposal_id),
        )
        detail = json.dumps({"reason": text}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        conn.execute(
            "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json) VALUES (?, ?, ?, ?, ?)",
            (stamp, proposal_id, event, actor_id, detail),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return get_proposal(admin_db, proposal_id)


def begin_proposal_applying(
    admin_db: str | None,
    proposal_id: str,
    *,
    actor_id: str | None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """确认前把 pending 原子切到 applying；非 pending 一律冲突。"""
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM tracking_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            raise TrackingNotFound(f"找不到跟踪提案：{proposal_id}")
        current = dict(row)
        if str(current.get("status")) != "pending":
            raise TrackingConflict(
                f"提案当前状态为 {current.get('status')}，不能确认。",
                code="tracking_proposal_not_pending",
                status=str(current.get("status")),
            )
        updated = conn.execute(
            "UPDATE tracking_proposals SET status = 'applying', updated_at = ? WHERE id = ? AND status = 'pending'",
            (stamp, proposal_id),
        )
        if updated.rowcount != 1:
            raise TrackingConflict("提案状态已变化，请刷新后重试。", code="tracking_proposal_not_pending")
        conn.execute(
            "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json) VALUES (?, ?, 'applying', ?, '{}')",
            (stamp, proposal_id, actor_id),
        )
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    current["payload_json"] = _parse_json_object(current.get("payload_json"))
    current["status"] = "applying"
    current["updated_at"] = stamp
    return current


def finish_proposal_applying(
    admin_db: str | None,
    proposal_id: str,
    *,
    success: bool,
    change_id: str | None = None,
    error: str | None = None,
    actor_id: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    """写入结束后的状态收尾：成功标记 applied；失败恢复 pending，若同逻辑键已有新待处理提案则合并到新提案。"""
    stamp = now_iso or common.utc_now_iso()
    conn = _connect(admin_db)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM tracking_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if row is None:
            conn.execute("ROLLBACK")
            return None
        current = dict(row)
        if str(current.get("status")) != "applying":
            conn.execute("ROLLBACK")
            return get_proposal(admin_db, proposal_id)
        if success:
            conn.execute(
                "UPDATE tracking_proposals SET status = 'applied', applied_change_id = ?, decided_by = ?,"
                " decided_at = ?, decision_reason = NULL, updated_at = ? WHERE id = ?",
                (change_id, actor_id, stamp, stamp, proposal_id),
            )
            detail = json.dumps(
                {"change_id": change_id}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            conn.execute(
                "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
                " VALUES (?, ?, 'applied', ?, ?)",
                (stamp, proposal_id, actor_id, detail),
            )
            conn.execute("COMMIT")
        else:
            error_text = (error or "写入失败")[:500]
            other = conn.execute(
                "SELECT * FROM tracking_proposals WHERE logical_key = ? AND status = 'pending' AND id <> ?"
                " ORDER BY updated_at DESC, id DESC LIMIT 1",
                (current["logical_key"], proposal_id),
            ).fetchone()
            if other is not None:
                target_id = str(other["id"])
                conn.execute("UPDATE tracking_proposal_evidence SET is_latest = 0 WHERE proposal_id = ?", (target_id,))
                for ev in conn.execute(
                    "SELECT source_id, url, excerpt FROM tracking_proposal_evidence WHERE proposal_id = ? ORDER BY id",
                    (proposal_id,),
                ).fetchall():
                    conn.execute(
                        "INSERT INTO tracking_proposal_evidence (proposal_id, snapshot_id, source_id, url, excerpt,"
                        " observed_at, is_latest, created_at) VALUES (?, NULL, ?, ?, ?, ?, 0, ?)",
                        (target_id, ev["source_id"], ev["url"], ev["excerpt"], stamp, stamp),
                    )
                new_count = int(other["merge_count"] or 1) + 1
                conn.execute(
                    "UPDATE tracking_proposals SET merge_count = ?, updated_at = ? WHERE id = ?",
                    (new_count, stamp, target_id),
                )
                next_revision = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(revision), 0) + 1 FROM tracking_proposal_revisions WHERE proposal_id = ?",
                        (target_id,),
                    ).fetchone()[0]
                )
                merged_payload = _parse_json_object(current.get("payload_json"))
                conn.execute(
                    "INSERT INTO tracking_proposal_revisions (proposal_id, revision, created_at, reason,"
                    " payload_json, effective_from, effective_to, snapshot_id) VALUES (?, ?, ?,"
                    " 'merge_after_failed_apply', ?, ?, ?, NULL)",
                    (
                        target_id, next_revision, stamp,
                        json.dumps(merged_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                        current.get("effective_from"), current.get("effective_to"),
                    ),
                )
                merge_detail = json.dumps(
                    {"from_proposal_id": proposal_id, "merge_count": new_count, "reason": "apply_failed"},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                )
                conn.execute(
                    "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
                    " VALUES (?, ?, 'merged', NULL, ?)",
                    (stamp, target_id, merge_detail),
                )
                conn.execute(
                    "UPDATE tracking_proposals SET status = 'stale', decided_by = ?, decided_at = ?,"
                    " decision_reason = ?, updated_at = ? WHERE id = ?",
                    (actor_id, stamp, ("确认失败，已合并到新提案 " + target_id)[:500], stamp, proposal_id),
                )
                fail_detail = json.dumps(
                    {"error": error_text, "merged_into": target_id},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                )
                conn.execute(
                    "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
                    " VALUES (?, ?, 'apply_failed', ?, ?)",
                    (stamp, proposal_id, actor_id, fail_detail),
                )
                conn.execute("COMMIT")
            else:
                conn.execute(
                    "UPDATE tracking_proposals SET status = 'pending', updated_at = ? WHERE id = ?",
                    (stamp, proposal_id),
                )
                fail_detail = json.dumps(
                    {"error": error_text}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                conn.execute(
                    "INSERT INTO tracking_events (ts, proposal_id, event, actor_id, detail_json)"
                    " VALUES (?, ?, 'apply_failed', ?, ?)",
                    (stamp, proposal_id, actor_id, fail_detail),
                )
                conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    return get_proposal(admin_db, proposal_id)


def list_proposals(
    admin_db: str | None,
    *,
    status: str | None = None,
    provider_id: str | None = None,
    change_type: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    conn = _connect(admin_db)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if provider_id:
            clauses.append("provider_id = ?")
            params.append(provider_id)
        if change_type:
            clauses.append("change_type = ?")
            params.append(change_type)
        sql = "SELECT * FROM tracking_proposals"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        result: list[dict[str, Any]] = []
        for row in conn.execute(sql, tuple(params)).fetchall():
            item = dict(row)
            item["payload_json"] = _parse_json_object(item.get("payload_json"))
            result.append(item)
        return result
    finally:
        conn.close()
