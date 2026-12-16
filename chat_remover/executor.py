"""Apply a deletion plan (SQLite transactions, files, JSON indexes)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .util import (
    atomic_write_bytes,
    connect_rw,
    ensure_within,
    load_json,
    walk_size,
)


class AppRunningError(RuntimeError):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class PlanValidationError(RuntimeError):
    pass


_DB_PRIORITY = {
    "state_5.sqlite": 0,
    "thread_history_1.sqlite": 1,
    "turn_metadata_1.sqlite": 2,
    "goals_1.sqlite": 3,
    "queue_1.sqlite": 4,
    "codex.db": 5,
    "logs_2.sqlite": 6,
    "memories_1.sqlite": 7,
}


def _validate_plan(plan: Dict[str, Any]) -> None:
    roots = plan.get("roots") or []
    if not roots:
        raise PlanValidationError("删除计划缺少数据根目录，已拒绝执行。")
    for action in plan.get("actions") or []:
        op = action.get("op")
        if op == "sql":
            if not ensure_within(action.get("db"), roots):
                raise PlanValidationError(
                    f"拒绝操作数据根目录之外的数据库：{action.get('db')}"
                )
        elif op == "delete_path":
            if not ensure_within(action.get("path"), roots):
                raise PlanValidationError(
                    f"拒绝删除数据根目录之外的路径：{action.get('path')}"
                )
        elif op in ("jsonl_remove_ids", "storage_cache_remove"):
            if not ensure_within(action.get("path"), roots):
                raise PlanValidationError(
                    f"拒绝修改数据根目录之外的文件：{action.get('path')}"
                )
        else:
            raise PlanValidationError(f"未知的删除动作：{op}")


def _apply_sqlite(db_path: str, actions: List[Dict[str, Any]]) -> Dict[str, Any]:
    con = connect_rw(Path(db_path))
    rows = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for action in actions:
            cur = con.execute(action["sql"], action.get("params") or [])
            if cur.rowcount and cur.rowcount > 0:
                rows += int(cur.rowcount)
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        raise
    finally:
        con.close()
    return {"rows": rows}


def _delete_path(path: str) -> Dict[str, int]:
    p = Path(path)
    files = 0
    size = 0
    if not p.exists() and not p.is_symlink():
        return {"files": 0, "bytes": 0}
    if p.is_symlink():
        files = 1
        try:
            size = p.lstat().st_size
        except OSError:
            size = 0
        os.unlink(p)
        return {"files": files, "bytes": size}
    if p.is_dir():
        size, files = walk_size(p)
        shutil.rmtree(p)
        return {"files": files, "bytes": size}
    try:
        size = p.stat().st_size
    except OSError:
        size = 0
    os.unlink(p)
    return {"files": 1, "bytes": size}


def _jsonl_remove_ids(path: str, ids: List[str], key: str = "id") -> int:
    p = Path(path)
    if not p.exists():
        return 0
    idset = {str(i) for i in ids}
    removed = 0
    kept_lines: List[str] = []
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                kept_lines.append(line)
                continue
            try:
                data = json.loads(stripped)
            except ValueError:
                kept_lines.append(line)
                continue
            if isinstance(data, dict) and str(data.get(key)) in idset:
                removed += 1
            else:
                kept_lines.append(line)
    if removed:
        atomic_write_bytes(p, "".join(kept_lines).encode("utf-8"))
    return removed


def _storage_cache_remove(path: str, ids: List[str]) -> Dict[str, int]:
    p = Path(path)
    data = load_json(p)
    if not isinstance(data, dict):
        return {"removed": 0, "bytes": 0}
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {"removed": 0, "bytes": 0}
    thread_bytes = usage.get("threadBytes")
    if not isinstance(thread_bytes, dict):
        return {"removed": 0, "bytes": 0}
    removed = 0
    removed_bytes = 0
    for i in ids:
        if i in thread_bytes:
            try:
                removed_bytes += int(thread_bytes.pop(i) or 0)
            except (TypeError, ValueError):
                pass
            removed += 1
    if removed:
        try:
            usage["totalBytes"] = max(
                0, int(usage.get("totalBytes") or 0) - removed_bytes
            )
        except (TypeError, ValueError):
            usage["totalBytes"] = 0
        data["usage"] = usage
        atomic_write_bytes(
            p, json.dumps(data, ensure_ascii=False).encode("utf-8")
        )
    return {"removed": removed, "bytes": removed_bytes}


def execute_plan(
    plan: Dict[str, Any], app_running: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """Execute a plan. Returns a structured summary; never deletes outside roots."""
    running = app_running if app_running is not None else plan.get("app_running")
    if isinstance(running, dict) and running.get("running"):
        raise AppRunningError(
            running.get("detail")
            or "ChatGPT/Codex 正在运行，请先完全退出应用后再删除。"
        )
    _validate_plan(plan)

    result: Dict[str, Any] = {
        "ok": True,
        "rows_deleted": 0,
        "paths_deleted": 0,
        "files_deleted": 0,
        "bytes_freed": 0,
        "json_entries_removed": 0,
        "reported_bytes_removed": 0,
        "stages": [],
        "errors": [],
    }

    sql_actions: Dict[str, List[Dict[str, Any]]] = {}
    for action in plan.get("actions") or []:
        if action.get("op") == "sql":
            sql_actions.setdefault(action["db"], []).append(action)
    ordered_dbs = sorted(
        sql_actions.keys(),
        key=lambda p: (_DB_PRIORITY.get(Path(p).name, 99), p),
    )

    for db_path in ordered_dbs:
        try:
            info = _apply_sqlite(db_path, sql_actions[db_path])
        except (sqlite3.Error, OSError, KeyError) as exc:
            result["ok"] = False
            result["errors"].append(
                {"stage": "sqlite", "path": db_path, "message": str(exc)}
            )
            # Do not continue deleting files after a DB failure: the thread
            # index would otherwise be left half-cleaned.
            return result
        result["rows_deleted"] += info["rows"]
        result["stages"].append(
            {"kind": "sqlite", "path": db_path, "rows": info["rows"]}
        )

    for action in plan.get("actions") or []:
        if action.get("op") != "delete_path":
            continue
        try:
            info = _delete_path(action["path"])
        except OSError as exc:
            result["ok"] = False
            result["errors"].append(
                {"stage": "file", "path": action["path"], "message": str(exc)}
            )
            continue
        if info["files"] > 0 or info["bytes"] > 0:
            result["paths_deleted"] += 1
        result["files_deleted"] += info["files"]
        result["bytes_freed"] += info["bytes"]
        result["stages"].append(
            {
                "kind": "file",
                "path": action["path"],
                "files": info["files"],
                "bytes": info["bytes"],
            }
        )

    for action in plan.get("actions") or []:
        op = action.get("op")
        try:
            if op == "jsonl_remove_ids":
                removed = _jsonl_remove_ids(
                    action["path"],
                    action.get("ids") or [],
                    action.get("key") or "id",
                )
                result["json_entries_removed"] += removed
                result["stages"].append(
                    {"kind": "jsonl", "path": action["path"], "entries": removed}
                )
            elif op == "storage_cache_remove":
                info = _storage_cache_remove(
                    action["path"], action.get("ids") or []
                )
                result["json_entries_removed"] += info["removed"]
                result["reported_bytes_removed"] += info["bytes"]
                result["stages"].append(
                    {
                        "kind": "storage_cache",
                        "path": action["path"],
                        "entries": info["removed"],
                        "bytes": info["bytes"],
                    }
                )
        except (OSError, ValueError, KeyError) as exc:
            result["ok"] = False
            result["errors"].append(
                {"stage": "json", "path": action.get("path"), "message": str(exc)}
            )
    return result


def verify_after(plan: Dict[str, Any], snapshot_after: Dict[str, Any]) -> Dict[str, Any]:
    """Check that every affected live thread is gone from the fresh snapshot."""
    affected = set(plan.get("affected_thread_ids") or [])
    remaining_threads: List[str] = []
    remaining_refs: List[Dict[str, str]] = []
    threads_by_id = snapshot_after.get("_threads_by_id", {})
    segments = snapshot_after.get("_segments_by_owner", {})
    history = snapshot_after.get("_history", {})
    plans = snapshot_after.get("_plans", {})
    locks = snapshot_after.get("_locks", {})
    files_by_owner = snapshot_after.get("_files_by_owner", {})
    session_index = snapshot_after.get("_session_index", {})

    for tid in sorted(affected):
        if tid in threads_by_id:
            remaining_threads.append(tid)
        ids = [tid] + list(segments.get(tid, []))
        for i in ids:
            if history.get(i):
                remaining_refs.append({"thread_id": i, "kind": "history"})
            if i in plans:
                remaining_refs.append({"thread_id": i, "kind": "plan"})
            if i in locks:
                remaining_refs.append({"thread_id": i, "kind": "lock"})
        if files_by_owner.get(tid):
            remaining_refs.append({"thread_id": tid, "kind": "session_files"})
        if tid in session_index:
            remaining_refs.append({"thread_id": tid, "kind": "session_index"})
    return {
        "checked_threads": len(affected),
        "remaining_threads": remaining_threads,
        "remaining_refs": remaining_refs,
        "clean": not remaining_threads and not remaining_refs,
    }
