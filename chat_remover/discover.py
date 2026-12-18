"""Read-only discovery of threads, projects and orphaned local data."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from . import constants as C
from .util import (
    connect_ro,
    detect_app_running,
    iso_to_ms,
    load_json,
    normalize_dir,
    now_ms,
    table_columns,
    table_exists,
    table_rows,
    walk_size,
)


def _ro(path: Path) -> Optional[sqlite3.Connection]:
    try:
        return connect_ro(path)
    except (FileNotFoundError, sqlite3.Error):
        return None


def _num(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _clean_text(value: Any, limit: int = 120) -> str:
    if not value:
        return ""
    return " ".join(str(value).split())[:limit]


def _read_state(codex_home: Path) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "threads": [],
        "projects": [],
        "project_roots": {},
        "project_keys": {},
        "thread_attachments": [],
    }
    con = _ro(codex_home / C.STATE_DB)
    if con is None:
        return out
    try:
        out["threads"] = table_rows(
            con,
            "threads",
            [
                "id",
                "rollout_path",
                "created_at",
                "updated_at",
                "source",
                "cwd",
                "title",
                "archived",
                "archived_at",
                "first_user_message",
                "preview",
                "created_at_ms",
                "updated_at_ms",
                "thread_source",
                "name",
                "is_pinned",
                "project_id",
                "model",
                "tokens_used",
                "recency_at_ms",
                "attached_thread_parent_id",
            ],
        )
        out["projects"] = table_rows(
            con,
            "projects",
            ["id", "name", "metadata", "position", "created_at_ms", "updated_at_ms"],
        )
        if table_exists(con, "project_roots"):
            for pid, pos, path in con.execute(
                "SELECT project_id, position, path FROM project_roots ORDER BY position"
            ):
                out["project_roots"].setdefault(pid, []).append(path)
        if table_exists(con, "project_idempotency_keys"):
            for pid, cnt in con.execute(
                "SELECT project_id, COUNT(*) FROM project_idempotency_keys GROUP BY project_id"
            ):
                out["project_keys"][pid] = int(cnt)
        out["thread_attachments"] = table_rows(
            con,
            "thread_attachments",
            ["id", "thread_id", "attachment_type", "identity_key", "payload", "created_at"],
        )
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


def _read_history(codex_home: Path) -> Dict[str, Dict[str, Any]]:
    stats: Dict[str, Dict[str, Any]] = {}
    con = _ro(codex_home / C.HISTORY_DB)
    if con is None:
        return stats
    try:
        if table_exists(con, "thread_items"):
            cols = set(table_columns(con, "thread_items"))
            time_col = (
                "created_at_ms"
                if "created_at_ms" in cols
                else ("created_at" if "created_at" in cols else None)
            )
            q = (
                "SELECT thread_id, COUNT(*), "
                "COALESCE(SUM(LENGTH(CAST(item_json AS BLOB))), 0)"
            )
            if time_col:
                q += f', MIN("{time_col}"), MAX("{time_col}")'
            q += " FROM thread_items GROUP BY thread_id"
            for row in con.execute(q):
                item = stats.setdefault(row[0], {})
                item["history_rows"] = int(row[1])
                item["history_bytes"] = int(row[2])
                if time_col and len(row) >= 5:
                    try:
                        if row[3] is not None:
                            item["first_ms"] = int(row[3])
                        if row[4] is not None:
                            item["last_ms"] = int(row[4])
                    except (TypeError, ValueError):
                        pass
        for table, key in (
            ("thread_turns", "history_turns"),
            ("thread_realtime_items", "realtime_rows"),
            ("thread_history_projection_state", "projection_rows"),
        ):
            if table_exists(con, table):
                for tid, cnt in con.execute(
                    f'SELECT thread_id, COUNT(*) FROM "{table}" GROUP BY thread_id'
                ):
                    stats.setdefault(tid, {})[key] = int(cnt)
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return stats


def _group_counts(
    codex_home: Path,
    db_name: str,
    table: str,
    id_col: str = "thread_id",
    bytes_expr: Optional[str] = None,
) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    con = _ro(codex_home / db_name)
    if con is None:
        return out
    try:
        if not table_exists(con, table) or id_col not in table_columns(con, table):
            return out
        q = f'SELECT "{id_col}", COUNT(*)'
        if bytes_expr:
            q += f", COALESCE(SUM({bytes_expr}), 0)"
        q += f' FROM "{table}" WHERE "{id_col}" IS NOT NULL GROUP BY "{id_col}"'
        for row in con.execute(q):
            out[row[0]] = {
                "rows": int(row[1]),
                "bytes": int(row[2]) if bytes_expr and len(row) > 2 else 0,
            }
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return out


def _scan_sessions(
    codex_home: Path,
) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, Set[str]], List[str]]:
    files_by_owner: Dict[str, List[Dict[str, Any]]] = {}
    segments_by_owner: Dict[str, Set[str]] = {}
    unparsed: List[str] = []
    bases = (
        (codex_home / "sessions", False),
        (codex_home / "archived_sessions", True),
    )
    for base, archived in bases:
        if not base.is_dir():
            continue
        for root, _dirs, names in os.walk(base):
            for name in names:
                if not (name.endswith(".jsonl") or name.endswith(".jsonl.zst")):
                    continue
                parsed = C.parse_rollout_name(name)
                if not parsed:
                    unparsed.append(os.path.join(root, name))
                    continue
                owner, seg = parsed
                fp = Path(root) / name
                try:
                    st = fp.stat()
                except OSError:
                    continue
                files_by_owner.setdefault(owner, []).append(
                    {
                        "path": str(fp),
                        "name": name,
                        "bytes": st.st_size,
                        "mtime_ms": int(st.st_mtime * 1000),
                        "archived": archived,
                        "segment": seg,
                    }
                )
                if seg:
                    segments_by_owner.setdefault(owner, set()).add(seg)
    return files_by_owner, segments_by_owner, unparsed


def _read_session_cwd(path: Path) -> str:
    """Read cwd from the first session_meta line of an orphan rollout file."""
    try:
        if path.name.endswith(".jsonl.zst"):
            try:
                import zstandard  # type: ignore
            except ImportError:
                return ""
            with open(path, "rb") as fh:
                reader = zstandard.ZstdDecompressor().stream_reader(fh)
                try:
                    raw = reader.read(65536)
                finally:
                    reader.close()
            line = raw.split(b"\n", 1)[0].decode("utf-8", "replace")
        else:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                line = fh.readline(65536)
        data = json.loads(line)
        if isinstance(data, dict):
            payload = data.get("payload")
            if isinstance(payload, dict):
                return normalize_dir(payload.get("cwd"))
    except (OSError, ValueError):
        pass
    return ""


def _scan_plans(codex_home: Path) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    base = codex_home / "plans"
    if not base.is_dir():
        return out
    try:
        children = list(base.iterdir())
    except OSError:
        return out
    for child in children:
        if child.name.startswith(".") or not child.is_dir():
            continue
        size, files = walk_size(child)
        out[child.name] = {"path": str(child), "bytes": size, "files": files}
    return out


def _scan_locks(codex_home: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    base = codex_home / "thread-writer-locks"
    if not base.is_dir():
        return out
    try:
        children = list(base.iterdir())
    except OSError:
        return out
    for child in children:
        if (
            child.is_file()
            and child.name.endswith(".lock")
            and not child.name.startswith(".")
        ):
            out[child.name[: -len(".lock")]] = str(child)
    return out


def _scan_attachments(
    codex_home: Path, attachment_rows: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    base = codex_home / "attachments"
    dirs: Dict[str, Dict[str, Any]] = {}
    if base.is_dir():
        try:
            children = list(base.iterdir())
        except OSError:
            children = []
        for child in children:
            if child.is_dir() and not child.name.startswith("."):
                size, files = walk_size(child)
                dirs[child.name] = {"path": str(child), "bytes": size, "files": files}

    pasted_path = base / "pasted-text-attachments.json"
    pasted = load_json(pasted_path) if pasted_path.exists() else None
    if not isinstance(pasted, dict):
        pasted = {}

    def _ref_from_path(value: Any) -> Optional[str]:
        m = re.search(r"/attachments/([0-9a-fA-F-]{36})/", str(value).replace("\\", "/"))
        if m:
            return m.group(1)
        try:
            pp = Path(str(value))
            if pp.parent.parent == base:
                return pp.parent.name
        except (OSError, ValueError):
            pass
        return None

    pasted_refs: Set[str] = set()
    for key in ("attachmentPaths", "pendingRemovalPaths"):
        for value in pasted.get(key) or []:
            ref = _ref_from_path(value)
            if ref:
                pasted_refs.add(ref)
    excerpts = pasted.get("textExcerptsByPath")
    if isinstance(excerpts, dict):
        for key in excerpts.keys():
            ref = _ref_from_path(key)
            if ref:
                pasted_refs.add(ref)

    refs_by_thread: Dict[str, Set[str]] = {}
    all_thread_refs: Set[str] = set()
    for row in attachment_rows:
        tid = row.get("thread_id")
        if not tid:
            continue
        blob = f"{row.get('payload') or ''} {row.get('identity_key') or ''}"
        for found in C.UUID_FIND_RE.findall(blob):
            if found in dirs:
                refs_by_thread.setdefault(tid, set()).add(found)
                all_thread_refs.add(found)

    return {
        "dirs": dirs,
        "pasted_refs": pasted_refs,
        "refs_by_thread": refs_by_thread,
        "referenced": pasted_refs | all_thread_refs,
        "pasted_path": str(pasted_path) if pasted_path.exists() else None,
    }


def _read_storage_cache(
    support_dir: Path,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    entries: List[Dict[str, Any]] = []
    merged: Dict[str, int] = {}
    base = support_dir / "storage-cache"
    if not base.is_dir():
        return entries, merged
    try:
        files = sorted(base.glob("*.json"))
    except OSError:
        return entries, merged
    for path in files:
        data = load_json(path)
        if not isinstance(data, dict):
            continue
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        raw = usage.get("threadBytes")
        thread_bytes: Dict[str, int] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                try:
                    thread_bytes[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
        entries.append(
            {
                "path": str(path),
                "thread_bytes": thread_bytes,
                "total_bytes": _num(usage.get("totalBytes")),
                "measured_at": data.get("measuredAt"),
            }
        )
        for key, value in thread_bytes.items():
            merged[key] = merged.get(key, 0) + value
    return entries, merged


def _read_session_index(codex_home: Path) -> Tuple[Dict[str, Dict[str, Any]], Path]:
    path = codex_home / C.SESSION_INDEX
    entries: Dict[str, Dict[str, Any]] = {}
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        data = json.loads(s)
                    except ValueError:
                        continue
                    if isinstance(data, dict) and data.get("id"):
                        entries[str(data["id"])] = data
        except OSError:
            pass
    return entries, path


def _read_catalog(codex_home: Path) -> List[Dict[str, Any]]:
    con = _ro(codex_home / C.CATALOG_DB)
    if con is None:
        return []
    try:
        return table_rows(
            con,
            "local_thread_catalog",
            [
                "host_id",
                "thread_id",
                "display_title",
                "missing_candidate",
                "project_id",
                "source_kind",
                "cwd",
                "source_updated_at",
            ],
        )
    finally:
        con.close()


def _read_artifacts(support_dir: Path) -> List[Dict[str, Any]]:
    base = support_dir / "artifact-sessions" / "store" / "threads"
    out: List[Dict[str, Any]] = []
    if not base.is_dir():
        return out
    try:
        files = sorted(base.glob("*.json"))
    except OSError:
        return out
    for path in files:
        data = load_json(path)
        if not isinstance(data, dict):
            continue
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        tid = payload.get("threadId")
        if not tid:
            continue
        refs = payload.get("refs") if isinstance(payload.get("refs"), list) else []
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        out.append(
            {
                "path": str(path),
                "thread_id": str(tid),
                "refs": refs,
                "bytes": size,
            }
        )
    return out


def _entry(
    item_id: str, label: str, detail: str = "", size: int = 0, **extra: Any
) -> Dict[str, Any]:
    entry = {
        "id": item_id,
        "label": label,
        "detail": detail,
        "bytes": int(size or 0),
    }
    entry.update(extra)
    return entry


def _group(
    key: str,
    label: str,
    description: str,
    items: List[Dict[str, Any]],
    deletable: bool = True,
) -> Dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "description": description,
        "count": len(items),
        "bytes": sum(int(i.get("bytes") or 0) for i in items),
        "deletable": deletable,
        "items": items,
    }


class SnapshotBuilder:
    def __init__(
        self, codex_home: Path, support_dir: Path, use_pgrep: bool = False
    ) -> None:
        self.codex_home = Path(codex_home)
        self.support_dir = Path(support_dir)
        self.use_pgrep = use_pgrep

    def build(self) -> Dict[str, Any]:
        state = _read_state(self.codex_home)
        files_by_owner, segments_by_owner, unparsed = _scan_sessions(self.codex_home)

        live_ids: Set[str] = {
            str(t["id"]) for t in state["threads"] if t.get("id")
        }
        for thread in state["threads"]:
            rollout_path = thread.get("rollout_path")
            if rollout_path:
                parsed = C.parse_rollout_path(str(rollout_path))
                if parsed and parsed[1]:
                    segments_by_owner.setdefault(parsed[0], set()).add(parsed[1])

        # Only segments that belong to a still-existing thread are "known".
        # A segment attached to an orphan rollout stays orphaned so its
        # history rows are reported for cleanup too.
        all_segments: Set[str] = set()
        for owner, segs in segments_by_owner.items():
            if owner in live_ids:
                all_segments |= segs
        known_ids = set(live_ids) | all_segments

        history = _read_history(self.codex_home)
        turn_counts = _group_counts(
            self.codex_home, C.TURN_DB, "turns", id_col="rollout"
        )
        goal_counts = _group_counts(self.codex_home, C.GOALS_DB, "thread_goals")
        queue_counts = _group_counts(self.codex_home, C.QUEUE_DB, "queued_items")
        log_counts = _group_counts(
            self.codex_home,
            C.LOGS_DB,
            "logs",
            bytes_expr="estimated_bytes",
        )
        memory_counts = _group_counts(
            self.codex_home,
            C.MEMORIES_DB,
            "stage1_outputs",
            bytes_expr="LENGTH(CAST(raw_memory AS BLOB))",
        )
        plans = _scan_plans(self.codex_home)
        locks = _scan_locks(self.codex_home)
        attachments = _scan_attachments(
            self.codex_home, state["thread_attachments"]
        )
        storage_cache, reported_bytes = _read_storage_cache(self.support_dir)
        session_index, session_index_path = _read_session_index(self.codex_home)
        catalog = _read_catalog(self.codex_home)
        artifacts = _read_artifacts(self.support_dir)

        project_names = {
            str(p["id"]): _clean_text(p.get("name"), 80)
            for p in state["projects"]
            if p.get("id")
        }

        def _segments_for(owner: str) -> List[str]:
            segs = {
                s
                for s in segments_by_owner.get(owner, set())
                if s not in live_ids or s == owner
            }
            return sorted(segs)

        artifact_refs_by_thread: Dict[str, List[Dict[str, Any]]] = {}
        for art in artifacts:
            artifact_refs_by_thread.setdefault(art["thread_id"], []).append(art)

        threads: List[Dict[str, Any]] = []
        for raw in state["threads"]:
            tid = str(raw["id"])
            segs = _segments_for(tid)
            ids = [tid] + segs

            hist_rows = sum(history.get(i, {}).get("history_rows", 0) for i in ids)
            hist_bytes = sum(history.get(i, {}).get("history_bytes", 0) for i in ids)
            hist_turns = sum(history.get(i, {}).get("history_turns", 0) for i in ids)
            realtime_rows = sum(
                history.get(i, {}).get("realtime_rows", 0) for i in ids
            )
            projection_rows = sum(
                history.get(i, {}).get("projection_rows", 0) for i in ids
            )
            turn_rows = sum(turn_counts.get(i, {}).get("rows", 0) for i in ids)
            goals_rows = sum(goal_counts.get(i, {}).get("rows", 0) for i in ids)
            queue_rows = sum(queue_counts.get(i, {}).get("rows", 0) for i in ids)
            logs_rows = sum(log_counts.get(i, {}).get("rows", 0) for i in ids)
            logs_bytes = sum(log_counts.get(i, {}).get("bytes", 0) for i in ids)
            memories_rows = sum(
                memory_counts.get(i, {}).get("rows", 0) for i in ids
            )
            memories_bytes = sum(
                memory_counts.get(i, {}).get("bytes", 0) for i in ids
            )
            plan_bytes = sum(plans.get(i, {}).get("bytes", 0) for i in ids)
            plan_files = sum(plans.get(i, {}).get("files", 0) for i in ids)
            lock_count = sum(1 for i in ids if i in locks)

            session_files = sorted(
                files_by_owner.get(tid, []),
                key=lambda f: f.get("mtime_ms", 0),
                reverse=True,
            )
            session_bytes = sum(int(f.get("bytes") or 0) for f in session_files)

            att_uuids = attachments["refs_by_thread"].get(tid, set())
            att_bytes = sum(
                attachments["dirs"].get(u, {}).get("bytes", 0) for u in att_uuids
            )
            att_files = sum(
                attachments["dirs"].get(u, {}).get("files", 0) for u in att_uuids
            )
            arts = []
            for i in ids:
                arts.extend(artifact_refs_by_thread.get(i, []))
            artifact_bytes = sum(int(a.get("bytes") or 0) for a in arts)

            total_bytes = (
                hist_bytes
                + session_bytes
                + plan_bytes
                + att_bytes
                + memories_bytes
                + logs_bytes
                + artifact_bytes
            )

            rollout_path = str(raw.get("rollout_path") or "")
            rollout_exists: Optional[bool] = None
            if rollout_path:
                p = Path(rollout_path)
                rollout_exists = p.exists() or Path(str(p) + ".zst").exists()

            index_entry = session_index.get(tid) or {}
            title = ""
            for candidate in (
                raw.get("name"),
                raw.get("title"),
                index_entry.get("thread_name"),
                raw.get("preview"),
                raw.get("first_user_message"),
            ):
                cleaned = _clean_text(candidate, 120)
                if cleaned:
                    title = cleaned
                    break
            if not title:
                title = "未命名会话"

            created_ms = _num(raw.get("created_at_ms")) or _num(
                raw.get("created_at")
            ) * 1000
            updated_ms = _num(raw.get("updated_at_ms")) or _num(
                raw.get("updated_at")
            ) * 1000
            if not updated_ms:
                updated_ms = iso_to_ms(index_entry.get("updated_at"))
            if not updated_ms:
                updated_ms = created_ms

            project_id = raw.get("project_id")
            if project_id not in project_names:
                project_id = None

            threads.append(
                {
                    "id": tid,
                    "title": title,
                    "preview": _clean_text(
                        raw.get("preview") or raw.get("first_user_message"), 160
                    ),
                    "cwd": str(raw.get("cwd") or ""),
                    "project_id": project_id,
                    "project_name": project_names.get(project_id, "") if project_id else "",
                    "created_at_ms": created_ms,
                    "updated_at_ms": updated_ms,
                    "archived": bool(raw.get("archived")),
                    "is_pinned": bool(raw.get("is_pinned")),
                    "source": str(raw.get("source") or ""),
                    "model": str(raw.get("model") or ""),
                    "rollout_path": rollout_path,
                    "rollout_exists": rollout_exists,
                    "segments": segs,
                    "session_files": session_files,
                    "reported_bytes": reported_bytes.get(tid),
                    "breakdown": {
                        "history_rows": hist_rows,
                        "history_bytes": hist_bytes,
                        "history_turns": hist_turns,
                        "realtime_rows": realtime_rows,
                        "projection_rows": projection_rows,
                        "turn_rows": turn_rows,
                        "goals_rows": goals_rows,
                        "queue_rows": queue_rows,
                        "logs_rows": logs_rows,
                        "logs_bytes": logs_bytes,
                        "memories_rows": memories_rows,
                        "memories_bytes": memories_bytes,
                        "session_file_count": len(session_files),
                        "session_bytes": session_bytes,
                        "plan_files": plan_files,
                        "plan_bytes": plan_bytes,
                        "lock_files": lock_count,
                        "attachment_files": att_files,
                        "attachment_bytes": att_bytes,
                        "artifact_count": len(arts),
                        "artifact_bytes": artifact_bytes,
                        "total_bytes": total_bytes,
                    },
                }
            )

        threads.sort(key=lambda t: (t["updated_at_ms"], t["id"]), reverse=True)
        thread_bytes_by_id = {
            t["id"]: t["breakdown"]["total_bytes"] for t in threads
        }

        linked_by_project: Dict[str, List[Dict[str, Any]]] = {}
        for t in threads:
            pid = t.get("project_id")
            if pid:
                linked_by_project.setdefault(pid, []).append(t)

        projects: List[Dict[str, Any]] = []
        for raw in state["projects"]:
            pid = str(raw["id"])
            linked = linked_by_project.get(pid, [])
            projects.append(
                {
                    "id": pid,
                    "name": _clean_text(raw.get("name"), 80) or "未命名项目",
                    "roots": state["project_roots"].get(pid, []),
                    "position": _num(raw.get("position")),
                    "created_at_ms": _num(raw.get("created_at_ms")),
                    "updated_at_ms": _num(raw.get("updated_at_ms")),
                    "thread_count": len(linked),
                    "thread_bytes": sum(
                        t["breakdown"]["total_bytes"] for t in linked
                    ),
                    "keys_count": state["project_keys"].get(pid, 0),
                    "empty": len(linked) == 0,
                }
            )
        projects.sort(key=lambda p: (p["position"], p["created_at_ms"]))

        # ---- Project directories (grouped by thread cwd) -------------------
        dir_threads: Dict[str, List[Dict[str, Any]]] = {}
        for t in threads:
            dir_threads.setdefault(normalize_dir(t.get("cwd")), []).append(t)

        root_refs: Dict[str, List[Dict[str, Any]]] = {}
        for p in projects:
            dir_keys = sorted(
                {
                    normalize_dir(r)
                    for r in (p.get("roots") or [])
                    if normalize_dir(r)
                }
            )
            p["dir_keys"] = dir_keys
            for k in dir_keys:
                root_refs.setdefault(k, []).append(
                    {"id": p["id"], "name": p["name"], "all_roots": dir_keys}
                )
            matched: List[Dict[str, Any]] = []
            seen: Set[str] = set()
            for k in dir_keys:
                for t in dir_threads.get(k, []):
                    if t["id"] not in seen:
                        seen.add(t["id"])
                        matched.append(t)
            p["matched_thread_count"] = len(matched)
            p["matched_thread_bytes"] = sum(
                t["breakdown"]["total_bytes"] for t in matched
            )

        # ---- Orphans -------------------------------------------------------
        orphan_history_ids = sorted(
            tid for tid in history.keys() if tid not in known_ids
        )
        orphan_turn_rollouts = sorted(
            rid for rid in turn_counts.keys() if rid not in known_ids
        )
        stale_session_index = sorted(
            tid for tid in session_index.keys() if tid not in known_ids
        )
        stale_storage_cache = sorted(
            tid for tid in reported_bytes.keys() if tid not in known_ids
        )
        orphan_locks = sorted(
            tid for tid in locks.keys() if tid not in known_ids
        )
        orphan_catalog = [
            row
            for row in catalog
            if row.get("host_id") == "local"
            and str(row.get("thread_id") or "") not in known_ids
        ]
        orphan_session_files: List[Dict[str, Any]] = []
        for owner, files in files_by_owner.items():
            if owner in live_ids:
                continue
            for f in files:
                orphan_session_files.append(
                    {
                        **f,
                        "owner": owner,
                        "cwd": _read_session_cwd(Path(f["path"])),
                    }
                )
        orphan_session_files.sort(key=lambda f: f.get("mtime_ms", 0), reverse=True)
        orphan_artifacts = [
            a for a in artifacts if a["thread_id"] not in known_ids
        ]
        unreferenced_attachments = sorted(
            (
                {"id": uuid, **info}
                for uuid, info in attachments["dirs"].items()
                if uuid not in attachments["referenced"]
            ),
            key=lambda x: x["id"],
        )
        empty_projects = [p for p in projects if p["empty"]]
        missing_rollouts = [t for t in threads if t["rollout_exists"] is False]

        orphan_session_by_cwd: Dict[str, List[str]] = {}
        for f in orphan_session_files:
            k = normalize_dir(f.get("cwd"))
            if k:
                orphan_session_by_cwd.setdefault(k, []).append(f["path"])
        orphan_catalog_by_cwd: Dict[str, List[str]] = {}
        for row in orphan_catalog:
            k = normalize_dir(row.get("cwd"))
            if k:
                orphan_catalog_by_cwd.setdefault(k, []).append(
                    str(row.get("thread_id"))
                )

        directory_keys = (
            set(dir_threads)
            | set(root_refs)
            | set(orphan_session_by_cwd)
            | set(orphan_catalog_by_cwd)
        )
        directories: List[Dict[str, Any]] = []
        for key in directory_keys:
            ts = sorted(
                dir_threads.get(key, []),
                key=lambda t: (t["updated_at_ms"], t["id"]),
                reverse=True,
            )
            directories.append(
                {
                    "key": key,
                    "path": key,
                    "label": key or "（未记录工作目录）",
                    "thread_count": len(ts),
                    "thread_bytes": sum(
                        t["breakdown"]["total_bytes"] for t in ts
                    ),
                    "archived_count": sum(1 for t in ts if t["archived"]),
                    "last_updated_ms": max(
                        (t["updated_at_ms"] for t in ts), default=0
                    ),
                    "project_refs": sorted(
                        root_refs.get(key, []),
                        key=lambda r: (r["name"], r["id"]),
                    ),
                    "threads": [
                        {
                            "id": t["id"],
                            "title": t["title"],
                            "updated_at_ms": t["updated_at_ms"],
                            "total_bytes": t["breakdown"]["total_bytes"],
                            "archived": t["archived"],
                        }
                        for t in ts
                    ],
                    "orphan_session_files": len(
                        orphan_session_by_cwd.get(key, [])
                    ),
                    "orphan_catalog_rows": len(
                        orphan_catalog_by_cwd.get(key, [])
                    ),
                }
            )
        directories.sort(
            key=lambda d: (
                0 if d["key"] else 1,
                -d["thread_count"],
                -d["thread_bytes"],
                d["key"],
            )
        )

        def _ts_detail(ms: int) -> str:
            if not ms:
                return ""
            try:
                from datetime import datetime

                return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
            except (OSError, OverflowError, ValueError):
                return ""

        groups = [
            _group(
                "empty_projects",
                "空项目",
                "state_5.projects 中已没有任何关联会话的项目记录。",
                [
                    _entry(
                        p["id"],
                        p["name"],
                        "",
                        0,
                        roots=p.get("roots") or [],
                        dir_keys=p.get("dir_keys") or [],
                        matched_thread_count=p.get("matched_thread_count", 0),
                        matched_thread_bytes=p.get("matched_thread_bytes", 0),
                    )
                    for p in empty_projects
                ],
            ),
            _group(
                "orphan_history_ids",
                "孤儿历史记录",
                "对话内容库中存在、但不属于任何现存会话（也不是其延续段）的 thread_id。",
                [
                    _entry(
                        tid,
                        f"未知会话 {tid[:8]}",
                        " · ".join(
                            x
                            for x in (
                                f"历史 {history.get(tid, {}).get('history_rows', 0)} 行",
                                _ts_detail(history.get(tid, {}).get("last_ms", 0)),
                            )
                            if x
                        ),
                        history.get(tid, {}).get("history_bytes", 0),
                    )
                    for tid in orphan_history_ids
                ],
            ),
            _group(
                "orphan_turn_rollouts",
                "孤立 turn 元数据",
                "turn_metadata 中存在、但对应 rollout 已不存在的记录。",
                [
                    _entry(
                        rid,
                        f"未知 rollout {rid[:8]}",
                        f"{turn_counts.get(rid, {}).get('rows', 0)} 个 turn",
                    )
                    for rid in orphan_turn_rollouts
                ],
            ),
            _group(
                "orphan_session_files",
                "孤立会话文件",
                "sessions/ 或 archived_sessions/ 中，所属会话已不在索引里的 rollout 文件。",
                [
                    _entry(
                        f["path"],
                        f["name"],
                        " · ".join(
                            x for x in (f"归属 {f['owner'][:8]}", f.get("cwd") or "") if x
                        ),
                        f.get("bytes", 0),
                    )
                    for f in orphan_session_files
                ],
            ),
            _group(
                "unreferenced_attachments",
                "未引用附件",
                "attachments/ 下既不被 pasted-text-attachments.json 引用、也不属于任何现存会话的目录。",
                [
                    _entry(
                        item["id"],
                        item["id"],
                        f"{item.get('files', 0)} 个文件",
                        item.get("bytes", 0),
                    )
                    for item in unreferenced_attachments
                ],
            ),
            _group(
                "orphan_locks",
                "孤立锁文件",
                "thread-writer-locks/ 中对应 thread_id 已不存在的锁文件。",
                [
                    _entry(
                        tid,
                        os.path.basename(locks[tid]),
                        "thread-writer-locks",
                    )
                    for tid in orphan_locks
                ],
            ),
            _group(
                "orphan_artifacts",
                "孤立产物会话",
                "artifact-sessions 中 threadId 已不存在的产物登记文件。",
                [
                    _entry(
                        a["path"],
                        f"产物 {a['thread_id'][:8]}",
                        f"{len(a.get('refs') or [])} 个文档引用",
                        a.get("bytes", 0),
                    )
                    for a in orphan_artifacts
                ],
            ),
            _group(
                "stale_session_index",
                "过期 session_index 条目",
                "session_index.jsonl 中已不存在的 thread_id 条目。",
                [
                    _entry(
                        tid,
                        _clean_text(session_index[tid].get("thread_name"), 80)
                        or f"未知会话 {tid[:8]}",
                        "session_index.jsonl",
                    )
                    for tid in stale_session_index
                ],
            ),
            _group(
                "stale_storage_cache",
                "过期存储统计条目",
                "storage-cache 的 threadBytes 中已不存在的 thread_id。",
                [
                    _entry(
                        tid,
                        f"未知会话 {tid[:8]}",
                        "storage-cache",
                        reported_bytes.get(tid, 0),
                    )
                    for tid in stale_storage_cache
                ],
            ),
            _group(
                "orphan_catalog",
                "过期本地目录条目",
                "sqlite/codex.db 的 local 主机目录中已不存在的 thread_id（云端目录不计入）。",
                [
                    _entry(
                        str(row.get("thread_id")),
                        _clean_text(row.get("display_title"), 80)
                        or f"未知会话 {str(row.get('thread_id'))[:8]}",
                        str(row.get("host_id") or "local"),
                    )
                    for row in orphan_catalog
                ],
            ),
            _group(
                "missing_rollouts",
                "缺失 rollout 文件的会话（仅提示）",
                "索引里存在、但对应 rollout 文件已找不到的会话。仅提示，不会自动删除。",
                [
                    _entry(
                        t["id"],
                        t["title"],
                        f"缺失：{t['rollout_path']}",
                    )
                    for t in missing_rollouts
                ],
                deletable=False,
            ),
        ]

        deletable_groups = [g for g in groups if g["deletable"]]
        orphan_items = sum(g["count"] for g in deletable_groups)
        orphan_bytes = sum(g["bytes"] for g in deletable_groups)

        codex_bytes, _ = walk_size(self.codex_home)
        support_bytes, _ = walk_size(self.support_dir)
        storage_reported = sum(int(e.get("total_bytes") or 0) for e in storage_cache)

        orphans_raw = {
            "empty_projects": [p["id"] for p in empty_projects],
            "orphan_history_ids": orphan_history_ids,
            "orphan_turn_rollouts": orphan_turn_rollouts,
            "stale_session_index": stale_session_index,
            "stale_storage_cache": stale_storage_cache,
            "orphan_locks": orphan_locks,
            "orphan_catalog": [
                str(row.get("thread_id")) for row in orphan_catalog
            ],
            "unreferenced_attachments": [
                i["id"] for i in unreferenced_attachments
            ],
            "orphan_session_files": [f["path"] for f in orphan_session_files],
            "orphan_artifacts": [a["path"] for a in orphan_artifacts],
        }

        app_state = detect_app_running(
            self.support_dir, use_pgrep=self.use_pgrep
        )

        snapshot: Dict[str, Any] = {
            "generated_at_ms": now_ms(),
            "roots": {
                "codex_home": str(self.codex_home),
                "support_dir": str(self.support_dir),
            },
            "app_running": app_state,
            "threads": threads,
            "projects": projects,
            "directories": directories,
            "orphans": {
                "groups": groups,
                "deletable_items": orphan_items,
                "deletable_bytes": orphan_bytes,
            },
            "totals": {
                "thread_count": len(threads),
                "project_count": len(projects),
                "directory_count": len(directories),
                "empty_project_count": len(empty_projects),
                "thread_bytes": sum(thread_bytes_by_id.values()),
                "orphan_items": orphan_items,
                "orphan_bytes": orphan_bytes,
                "codex_home_bytes": codex_bytes,
                "support_bytes": support_bytes,
                "local_bytes": codex_bytes + support_bytes,
                "storage_reported_bytes": storage_reported,
                "reported_thread_bytes_total": sum(reported_bytes.values()),
                "unparsed_session_files": len(unparsed),
                "known_segment_count": len(all_segments),
            },
            # ---- internal (stripped before sending to the browser) ----------
            "_threads_by_id": {t["id"]: t for t in threads},
            "_projects": state["projects"],
            "_project_roots": state["project_roots"],
            "_directories_by_key": {d["key"]: d for d in directories},
            "_orphan_session_by_path": {
                f["path"]: f for f in orphan_session_files
            },
            "_orphan_catalog_by_id": {
                str(row.get("thread_id")): row for row in orphan_catalog
            },
            "_live_ids": sorted(live_ids),
            "_known_ids": sorted(known_ids),
            "_segments_by_owner": {
                k: _segments_for(k) for k in list(segments_by_owner.keys())
            },
            "_files_by_owner": files_by_owner,
            "_plans": plans,
            "_locks": locks,
            "_attachments": attachments,
            "_storage_cache": storage_cache,
            "_session_index": session_index,
            "_session_index_path": str(session_index_path),
            "_catalog": catalog,
            "_artifacts": artifacts,
            "_history": history,
            "_turn_counts": turn_counts,
            "_goals": goal_counts,
            "_queue": queue_counts,
            "_logs": log_counts,
            "_memories": memory_counts,
            "_orphans_raw": orphans_raw,
        }
        return snapshot


def strip_private(value: Any) -> Any:
    """Remove internal keys (starting with '_') and make sets JSON-safe."""
    if isinstance(value, dict):
        return {
            k: strip_private(v)
            for k, v in value.items()
            if not str(k).startswith("_")
        }
    if isinstance(value, (set, tuple)):
        return [strip_private(v) for v in sorted(value, key=str)]
    if isinstance(value, list):
        return [strip_private(v) for v in value]
    return value


def public_snapshot(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    return strip_private(snapshot)
