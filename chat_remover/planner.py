"""Build exact, previewable deletion plans without modifying anything."""

from __future__ import annotations

import json
import sqlite3
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from . import constants as C
from .util import (
    connect_ro,
    load_json,
    normalize_dir,
    now_ms,
    table_columns,
    table_exists,
    walk_size,
)


def _ph(count: int) -> str:
    return ",".join(["?"] * count)


class PlanBuilder:
    def __init__(self, snapshot: Dict[str, Any]) -> None:
        self.snap = snapshot
        self.codex_home = Path(snapshot["roots"]["codex_home"])
        self.support_dir = Path(snapshot["roots"]["support_dir"])
        self.actions: List[Dict[str, Any]] = []
        self.warnings: List[str] = []
        self.target: Dict[str, Any] = {}
        self.kind: str = ""
        self.affected_thread_ids: Set[str] = set()
        self._conns: Dict[str, sqlite3.Connection] = {}
        self._paths_added: Set[str] = set()
        self._live_ids: Set[str] = set(snapshot.get("_live_ids", []))
        self._known_ids: Set[str] = set(snapshot.get("_known_ids", []))
        self._threads_by_id: Dict[str, Any] = snapshot.get("_threads_by_id", {})

    # ---- connection handling ------------------------------------------------
    def con(self, path: Path) -> sqlite3.Connection:
        key = str(path)
        if key not in self._conns:
            self._conns[key] = connect_ro(path)
        return self._conns[key]

    def close(self) -> None:
        for con in self._conns.values():
            try:
                con.close()
            except Exception:
                pass
        self._conns.clear()

    # ---- SQL helpers --------------------------------------------------------
    def _append_sql(
        self,
        db: Path,
        table: str,
        sql: str,
        params: Sequence[Any],
        count: int,
        label: str,
    ) -> None:
        if count <= 0:
            return
        self.actions.append(
            {
                "op": "sql",
                "db": str(db),
                "table": table,
                "sql": sql,
                "params": list(params),
                "count": int(count),
                "label": label,
            }
        )

    def delete_in(
        self,
        db: Path,
        table: str,
        column: str,
        values: Iterable[Any],
        label: Optional[str] = None,
    ) -> int:
        vals = sorted({str(v) for v in values if v is not None})
        db = Path(db)
        if not vals or not db.exists():
            return 0
        try:
            con = self.con(db)
            if not table_exists(con, table):
                return 0
            if column not in table_columns(con, table):
                return 0
            where = f'"{column}" IN ({_ph(len(vals))})'
            cnt = con.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {where}', vals
            ).fetchone()[0]
            self._append_sql(
                db,
                table,
                f'DELETE FROM "{table}" WHERE {where}',
                vals,
                cnt,
                label or f"删除 {table}",
            )
            return int(cnt)
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 {db.name} · {table} 失败：{exc}")
            return 0

    def delete_where(
        self,
        db: Path,
        table: str,
        where: str,
        params: Sequence[Any],
        label: str,
    ) -> int:
        db = Path(db)
        if not db.exists():
            return 0
        try:
            con = self.con(db)
            if not table_exists(con, table):
                return 0
            cnt = con.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {where}', list(params)
            ).fetchone()[0]
            self._append_sql(
                db,
                table,
                f'DELETE FROM "{table}" WHERE {where}',
                list(params),
                cnt,
                label,
            )
            return int(cnt)
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 {db.name} · {table} 失败：{exc}")
            return 0

    def update_where(
        self,
        db: Path,
        table: str,
        set_sql: str,
        where: str,
        params: Sequence[Any],
        label: str,
    ) -> int:
        db = Path(db)
        if not db.exists():
            return 0
        try:
            con = self.con(db)
            if not table_exists(con, table):
                return 0
            cnt = con.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE {where}', list(params)
            ).fetchone()[0]
            self._append_sql(
                db,
                table,
                f'UPDATE "{table}" SET {set_sql} WHERE {where}',
                list(params),
                cnt,
                label,
            )
            return int(cnt)
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 {db.name} · {table} 失败：{exc}")
            return 0

    # ---- path / JSON helpers ------------------------------------------------
    def add_path(self, path: Any, label: str) -> None:
        p = Path(path)
        key = str(p)
        if key in self._paths_added:
            return
        try:
            exists = p.exists() or p.is_symlink()
        except OSError:
            exists = False
        if not exists:
            return
        if p.is_dir() and not p.is_symlink():
            size, files = walk_size(p)
            is_dir = True
        else:
            try:
                size = p.lstat().st_size
            except OSError:
                size = 0
            files = 1
            is_dir = False
        self._paths_added.add(key)
        self.actions.append(
            {
                "op": "delete_path",
                "path": key,
                "is_dir": is_dir,
                "bytes": int(size),
                "files": int(files),
                "label": label,
            }
        )

    def add_jsonl_remove(self, path: Any, ids: Iterable[str], label: str) -> int:
        idset = {str(i) for i in ids if i}
        p = Path(path)
        if not idset or not p.exists():
            return 0
        count = 0
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        data = json.loads(s)
                    except ValueError:
                        continue
                    if isinstance(data, dict) and str(data.get("id")) in idset:
                        count += 1
        except OSError as exc:
            self.warnings.append(f"读取 {p.name} 失败：{exc}")
            return 0
        if count > 0:
            self.actions.append(
                {
                    "op": "jsonl_remove_ids",
                    "path": str(p),
                    "ids": sorted(idset),
                    "key": "id",
                    "count": count,
                    "label": label,
                }
            )
        return count

    def add_storage_cache_remove(self, ids: Iterable[str], label: str) -> int:
        idset = {str(i) for i in ids if i}
        total = 0
        for entry in self.snap.get("_storage_cache", []):
            tb = entry.get("thread_bytes") or {}
            hit = sorted(idset & set(tb.keys()))
            if not hit:
                continue
            removed_bytes = sum(int(tb.get(i) or 0) for i in hit)
            total += len(hit)
            self.actions.append(
                {
                    "op": "storage_cache_remove",
                    "path": entry["path"],
                    "ids": hit,
                    "count": len(hit),
                    "removed_bytes": removed_bytes,
                    "label": label,
                }
            )
        return total

    # ---- artifact helpers ---------------------------------------------------
    def add_artifact_entries(self, entries: Sequence[Dict[str, Any]]) -> None:
        if not entries:
            return
        arts = self.snap.get("_artifacts", [])
        selected_paths = {str(e.get("path")) for e in entries}
        remaining = [
            a for a in arts if str(a.get("path")) not in selected_paths
        ]
        remaining_docs: Set[str] = set()
        for a in remaining:
            for ref in a.get("refs") or []:
                if isinstance(ref, dict) and ref.get("documentId"):
                    remaining_docs.add(str(ref["documentId"]))

        delete_docs: Set[str] = set()
        for entry in entries:
            self.add_path(entry.get("path"), "产物会话登记")
            for ref in entry.get("refs") or []:
                if not isinstance(ref, dict):
                    continue
                doc_id = ref.get("documentId")
                if doc_id and str(doc_id) not in remaining_docs:
                    delete_docs.add(str(doc_id))

        if not delete_docs:
            return
        store = self.support_dir / "artifact-sessions" / "store"
        docs_dir = store / "documents"
        if not docs_dir.is_dir():
            return
        try:
            doc_files = list(docs_dir.glob("*.json"))
        except OSError:
            doc_files = []
        for doc_file in doc_files:
            data = load_json(doc_file)
            if not isinstance(data, dict):
                continue
            payload = data.get("payload")
            if not isinstance(payload, dict):
                continue
            if str(payload.get("documentId")) not in delete_docs:
                continue
            self.add_path(doc_file, "产物文档")
            for key in ("initialArtifactProtoFile", "checkpointCrdtStateFile"):
                fobj = payload.get(key)
                if isinstance(fobj, dict) and fobj.get("fileName"):
                    self.add_path(
                        store / "document-payloads" / str(fobj["fileName"]),
                        "产物文档载荷",
                    )

    # ---- threads ------------------------------------------------------------
    def add_thread_actions(
        self, owner_ids: Sequence[str], options: Optional[Dict[str, Any]] = None
    ) -> None:
        options = options or {}
        selected = [str(i) for i in owner_ids if str(i) in self._threads_by_id]
        if not selected:
            return
        self.affected_thread_ids.update(selected)

        seg_map = self.snap.get("_segments_by_owner", {})
        ids: Set[str] = set(selected)
        for tid in selected:
            for seg in seg_map.get(tid, []):
                if seg not in self._live_ids:
                    ids.add(seg)
        ids_sorted = sorted(ids)

        state_db = self.codex_home / C.STATE_DB
        for table in (
            "thread_attachments",
            "thread_dynamic_tools",
            "guardian_review_feedback",
            "thread_read_receipts",
        ):
            self.delete_in(state_db, table, "thread_id", ids_sorted)
        self.delete_in(state_db, "session_model_ids", "session_id", ids_sorted)

        try:
            con = self.con(state_db)
            if table_exists(con, "thread_spawn_edges"):
                ph = _ph(len(ids_sorted))
                where = (
                    f'"parent_thread_id" IN ({ph}) OR '
                    f'"child_thread_id" IN ({ph})'
                )
                params = ids_sorted + ids_sorted
                cnt = con.execute(
                    f'SELECT COUNT(*) FROM "thread_spawn_edges" WHERE {where}',
                    params,
                ).fetchone()[0]
                self._append_sql(
                    state_db,
                    "thread_spawn_edges",
                    f'DELETE FROM "thread_spawn_edges" WHERE {where}',
                    params,
                    cnt,
                    "删除 thread_spawn_edges",
                )
            if (
                table_exists(con, "threads")
                and "attached_thread_parent_id"
                in table_columns(con, "threads")
            ):
                ph = _ph(len(ids_sorted))
                where = f'"attached_thread_parent_id" IN ({ph})'
                cnt = con.execute(
                    f'SELECT COUNT(*) FROM "threads" WHERE {where}', ids_sorted
                ).fetchone()[0]
                self._append_sql(
                    state_db,
                    "threads",
                    f'UPDATE "threads" SET "attached_thread_parent_id" = NULL WHERE {where}',
                    ids_sorted,
                    cnt,
                    "解除子会话父级引用",
                )
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 state_5.sqlite 失败：{exc}")
        self.delete_in(
            state_db, "threads", "id", selected, "删除会话索引行"
        )

        history_db = self.codex_home / C.HISTORY_DB
        for table in (
            "thread_items",
            "thread_turns",
            "thread_realtime_items",
            "thread_history_projection_state",
        ):
            self.delete_in(history_db, table, "thread_id", ids_sorted)

        turn_db = self.codex_home / C.TURN_DB
        try:
            con = self.con(turn_db)
            if table_exists(con, "turns") and "rollout" in table_columns(
                con, "turns"
            ):
                ph = _ph(len(ids_sorted))
                where = f'"rollout" IN ({ph})'
                if table_exists(con, "facts"):
                    cnt = con.execute(
                        'SELECT COUNT(*) FROM "facts" WHERE "turn" IN '
                        f'(SELECT "id" FROM "turns" WHERE {where})',
                        ids_sorted,
                    ).fetchone()[0]
                    self._append_sql(
                        turn_db,
                        "facts",
                        'DELETE FROM "facts" WHERE "turn" IN '
                        f'(SELECT "id" FROM "turns" WHERE {where})',
                        ids_sorted,
                        cnt,
                        "删除 turn facts",
                    )
                cnt2 = con.execute(
                    f'SELECT COUNT(*) FROM "turns" WHERE {where}', ids_sorted
                ).fetchone()[0]
                self._append_sql(
                    turn_db,
                    "turns",
                    f'DELETE FROM "turns" WHERE {where}',
                    ids_sorted,
                    cnt2,
                    "删除 turns",
                )
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 turn_metadata_1.sqlite 失败：{exc}")

        self.delete_in(
            self.codex_home / C.GOALS_DB,
            "thread_goal_continuation_deferrals",
            "thread_id",
            ids_sorted,
        )
        self.delete_in(
            self.codex_home / C.GOALS_DB,
            "thread_goals",
            "thread_id",
            ids_sorted,
        )
        self.delete_in(
            self.codex_home / C.QUEUE_DB,
            "queued_items",
            "thread_id",
            ids_sorted,
        )
        self.delete_in(
            self.codex_home / C.QUEUE_DB,
            "queued_thread_revisions",
            "thread_id",
            ids_sorted,
        )

        cat_db = self.codex_home / C.CATALOG_DB
        try:
            con = self.con(cat_db)
            if table_exists(con, "local_thread_catalog"):
                ph = _ph(len(ids_sorted))
                where = f"host_id = 'local' AND thread_id IN ({ph})"
                cnt = con.execute(
                    f'SELECT COUNT(*) FROM "local_thread_catalog" WHERE {where}',
                    ids_sorted,
                ).fetchone()[0]
                self._append_sql(
                    cat_db,
                    "local_thread_catalog",
                    f'DELETE FROM "local_thread_catalog" WHERE {where}',
                    ids_sorted,
                    cnt,
                    "删除本地目录条目",
                )
        except (OSError, sqlite3.Error) as exc:
            self.warnings.append(f"读取 sqlite/codex.db 失败：{exc}")
        for table in (
            "local_thread_catalog_scan_entries",
            "thread_timeline_ledger",
            "active_chat_turns",
            "live_visualization_suggestions",
        ):
            self.delete_in(cat_db, table, "thread_id", ids_sorted)

        if options.get("include_logs"):
            self.delete_in(
                self.codex_home / C.LOGS_DB, "logs", "thread_id", ids_sorted
            )
        if options.get("include_memories"):
            self.delete_in(
                self.codex_home / C.MEMORIES_DB,
                "stage1_outputs",
                "thread_id",
                ids_sorted,
            )

        # ---- files --------------------------------------------------------
        files_by_owner = self.snap.get("_files_by_owner", {})
        plans = self.snap.get("_plans", {})
        locks = self.snap.get("_locks", {})
        for tid in selected:
            for f in files_by_owner.get(tid, []):
                label = "归档会话记录" if f.get("archived") else "会话记录文件"
                self.add_path(f["path"], label)
            for i in [tid] + list(seg_map.get(tid, [])):
                plan_info = plans.get(i)
                if plan_info:
                    self.add_path(plan_info["path"], "计划文件")
                if i in locks:
                    self.add_path(locks[i], "会话写入锁")

        # ---- attachments GC ----------------------------------------------
        attachments = self.snap.get("_attachments", {})
        refs_by_thread = attachments.get("refs_by_thread", {})
        pasted_refs = attachments.get("pasted_refs", set())
        att_dirs = attachments.get("dirs", {})
        remaining_live = self._live_ids - set(selected)
        remaining_refs: Set[str] = set()
        for tid in remaining_live:
            remaining_refs |= set(refs_by_thread.get(tid, set()))
        selected_refs: Set[str] = set()
        for tid in selected:
            selected_refs |= set(refs_by_thread.get(tid, set()))
        for uuid in sorted(selected_refs - remaining_refs - set(pasted_refs)):
            info = att_dirs.get(uuid)
            if info:
                self.add_path(info["path"], "会话附件")

        if options.get("include_artifacts"):
            arts = self.snap.get("_artifacts", [])
            id_set = set(ids_sorted)
            self.add_artifact_entries(
                [a for a in arts if a.get("thread_id") in id_set]
            )

        self.add_jsonl_remove(
            self.codex_home / C.SESSION_INDEX,
            ids_sorted,
            "删除 session_index.jsonl 条目",
        )
        self.add_storage_cache_remove(ids_sorted, "删除 storage-cache 条目")

    # ---- projects -----------------------------------------------------------
    def add_project_actions(
        self,
        project_ids: Sequence[str],
        cascade: bool = False,
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        wanted = {str(i) for i in project_ids}
        selected = [
            p for p in self.snap.get("_projects", []) if str(p.get("id")) in wanted
        ]
        if not selected:
            return
        pids = [str(p["id"]) for p in selected]
        linked = [
            t["id"]
            for t in self.snap.get("threads", [])
            if t.get("project_id") in set(pids)
        ]
        if cascade and linked:
            self.add_thread_actions(linked, options)

        state_db = self.codex_home / C.STATE_DB
        if not cascade:
            ph = _ph(len(pids))
            self.update_where(
                state_db,
                "threads",
                '"project_id" = NULL',
                f'"project_id" IN ({ph})',
                pids,
                "解除会话与项目的关联",
            )
        self.delete_in(
            state_db, "project_roots", "project_id", pids, "删除项目路径"
        )
        self.delete_in(
            state_db,
            "project_idempotency_keys",
            "project_id",
            pids,
            "删除项目幂等键",
        )
        self.delete_in(
            state_db, "projects", "id", pids, "删除项目记录"
        )

        cat_db = self.codex_home / C.CATALOG_DB
        ph = _ph(len(pids))
        self.update_where(
            cat_db,
            "local_thread_catalog",
            '"project_id" = NULL',
            f'"project_id" IN ({ph})',
            pids,
            "解除目录项目引用",
        )

    # ---- directories --------------------------------------------------------
    def _add_directory_orphan_actions(self, keyset: Set[str]) -> None:
        for path, info in self.snap.get("_orphan_session_by_path", {}).items():
            if normalize_dir(info.get("cwd")) in keyset:
                self.add_path(path, "孤立会话文件")
        cat_ids = [
            str(row.get("thread_id"))
            for row in self.snap.get("_catalog", [])
            if row.get("host_id") == "local"
            and str(row.get("thread_id") or "") not in self._known_ids
            and normalize_dir(row.get("cwd")) in keyset
        ]
        if cat_ids:
            ph = _ph(len(cat_ids))
            cat_db = self.codex_home / C.CATALOG_DB
            self.delete_where(
                cat_db,
                "local_thread_catalog",
                f"host_id = 'local' AND thread_id IN ({ph})",
                cat_ids,
                "删除过期目录条目",
            )
            for table in (
                "local_thread_catalog_scan_entries",
                "thread_timeline_ledger",
                "active_chat_turns",
                "live_visualization_suggestions",
            ):
                self.delete_in(cat_db, table, "thread_id", cat_ids)

    def add_directory_actions(
        self,
        keys: Sequence[str],
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        options = options or {}
        keyset: Set[str] = set()
        for k in keys or []:
            norm = normalize_dir(k)
            if norm or k == "":
                keyset.add(norm)
        if not keyset:
            return

        selected_thread_ids = [
            t["id"]
            for t in self.snap.get("threads", [])
            if normalize_dir(t.get("cwd")) in keyset
        ]
        if selected_thread_ids:
            self.add_thread_actions(selected_thread_ids, options)

        self._add_directory_orphan_actions(keyset)

        project_ids = {str(i) for i in (options.get("project_ids") or [])}
        if options.get("delete_projects", True):
            for p in self.snap.get("projects", []):
                roots = {
                    normalize_dir(r)
                    for r in (p.get("roots") or [])
                    if normalize_dir(r)
                }
                if roots and roots <= keyset:
                    project_ids.add(str(p["id"]))
        valid_projects = {
            str(p["id"]) for p in self.snap.get("_projects", [])
        }
        project_ids &= valid_projects
        if project_ids:
            self.add_project_actions(
                sorted(project_ids), cascade=False, options=options
            )

    # ---- orphans ------------------------------------------------------------
    def _resolve_group_ids(
        self, raw_values: Sequence[str], spec: Any
    ) -> List[str]:
        raw = [str(v) for v in raw_values]
        if spec in (None, True, "*"):
            return raw
        if isinstance(spec, str):
            spec = [spec]
        wanted = {str(v) for v in (spec or [])}
        return [v for v in raw if v in wanted]

    def add_orphan_actions(
        self,
        groups: Dict[str, Any],
        options: Optional[Dict[str, Any]] = None,
    ) -> None:
        options = options or {}
        raw = self.snap.get("_orphans_raw", {})
        if not isinstance(groups, dict):
            groups = {}
        cat_db = self.codex_home / C.CATALOG_DB
        history_db = self.codex_home / C.HISTORY_DB
        turn_db = self.codex_home / C.TURN_DB
        plans = self.snap.get("_plans", {})
        locks = self.snap.get("_locks", {})
        att_dirs = self.snap.get("_attachments", {}).get("dirs", {})
        artifacts = self.snap.get("_artifacts", [])

        if "empty_projects" in groups:
            pids = self._resolve_group_ids(
                raw.get("empty_projects", []), groups["empty_projects"]
            )
            if options.get("include_directory_threads") and pids:
                pid_set = set(pids)
                dir_keys: Set[str] = set()
                for p in self.snap.get("projects", []):
                    if p["id"] in pid_set:
                        dir_keys |= {
                            normalize_dir(r)
                            for r in (p.get("roots") or [])
                            if normalize_dir(r)
                        }
                if dir_keys:
                    selected_thread_ids = [
                        t["id"]
                        for t in self.snap.get("threads", [])
                        if normalize_dir(t.get("cwd")) in dir_keys
                    ]
                    if selected_thread_ids:
                        self.add_thread_actions(selected_thread_ids, options)
                    self._add_directory_orphan_actions(dir_keys)
            self.add_project_actions(pids, cascade=False, options=options)

        if "orphan_history_ids" in groups:
            ids = self._resolve_group_ids(
                raw.get("orphan_history_ids", []),
                groups["orphan_history_ids"],
            )
            if ids:
                state_db = self.codex_home / C.STATE_DB
                for table in (
                    "thread_attachments",
                    "thread_dynamic_tools",
                    "guardian_review_feedback",
                    "thread_read_receipts",
                ):
                    self.delete_in(state_db, table, "thread_id", ids)
                self.delete_in(
                    state_db, "session_model_ids", "session_id", ids
                )
                for table in (
                    "thread_items",
                    "thread_turns",
                    "thread_realtime_items",
                    "thread_history_projection_state",
                ):
                    self.delete_in(history_db, table, "thread_id", ids)
                try:
                    con = self.con(turn_db)
                    if table_exists(con, "turns") and "rollout" in table_columns(
                        con, "turns"
                    ):
                        ph = _ph(len(ids))
                        where = f'"rollout" IN ({ph})'
                        if table_exists(con, "facts"):
                            cnt = con.execute(
                                'SELECT COUNT(*) FROM "facts" WHERE "turn" IN '
                                f'(SELECT "id" FROM "turns" WHERE {where})',
                                ids,
                            ).fetchone()[0]
                            self._append_sql(
                                turn_db,
                                "facts",
                                'DELETE FROM "facts" WHERE "turn" IN '
                                f'(SELECT "id" FROM "turns" WHERE {where})',
                                ids,
                                cnt,
                                "删除 turn facts",
                            )
                        cnt2 = con.execute(
                            f'SELECT COUNT(*) FROM "turns" WHERE {where}', ids
                        ).fetchone()[0]
                        self._append_sql(
                            turn_db,
                            "turns",
                            f'DELETE FROM "turns" WHERE {where}',
                            ids,
                            cnt2,
                            "删除 turns",
                        )
                except (OSError, sqlite3.Error) as exc:
                    self.warnings.append(
                        f"读取 turn_metadata_1.sqlite 失败：{exc}"
                    )
                self.delete_in(
                    self.codex_home / C.GOALS_DB,
                    "thread_goal_continuation_deferrals",
                    "thread_id",
                    ids,
                )
                self.delete_in(
                    self.codex_home / C.GOALS_DB,
                    "thread_goals",
                    "thread_id",
                    ids,
                )
                self.delete_in(
                    self.codex_home / C.QUEUE_DB,
                    "queued_items",
                    "thread_id",
                    ids,
                )
                self.delete_in(
                    self.codex_home / C.QUEUE_DB,
                    "queued_thread_revisions",
                    "thread_id",
                    ids,
                )
                ph = _ph(len(ids))
                self.delete_where(
                    cat_db,
                    "local_thread_catalog",
                    f"host_id = 'local' AND thread_id IN ({ph})",
                    ids,
                    "删除过期目录条目",
                )
                for table in (
                    "local_thread_catalog_scan_entries",
                    "thread_timeline_ledger",
                    "active_chat_turns",
                    "live_visualization_suggestions",
                ):
                    self.delete_in(cat_db, table, "thread_id", ids)
                if options.get("include_logs"):
                    self.delete_in(
                        self.codex_home / C.LOGS_DB, "logs", "thread_id", ids
                    )
                if options.get("include_memories"):
                    self.delete_in(
                        self.codex_home / C.MEMORIES_DB,
                        "stage1_outputs",
                        "thread_id",
                        ids,
                    )
                for tid in ids:
                    if tid in plans:
                        self.add_path(plans[tid]["path"], "孤儿计划文件")

        if "orphan_turn_rollouts" in groups:
            ids = self._resolve_group_ids(
                raw.get("orphan_turn_rollouts", []),
                groups["orphan_turn_rollouts"],
            )
            if ids:
                try:
                    con = self.con(turn_db)
                    if table_exists(con, "turns") and "rollout" in table_columns(
                        con, "turns"
                    ):
                        ph = _ph(len(ids))
                        where = f'"rollout" IN ({ph})'
                        if table_exists(con, "facts"):
                            cnt = con.execute(
                                'SELECT COUNT(*) FROM "facts" WHERE "turn" IN '
                                f'(SELECT "id" FROM "turns" WHERE {where})',
                                ids,
                            ).fetchone()[0]
                            self._append_sql(
                                turn_db,
                                "facts",
                                'DELETE FROM "facts" WHERE "turn" IN '
                                f'(SELECT "id" FROM "turns" WHERE {where})',
                                ids,
                                cnt,
                                "删除 turn facts",
                            )
                        cnt2 = con.execute(
                            f'SELECT COUNT(*) FROM "turns" WHERE {where}', ids
                        ).fetchone()[0]
                        self._append_sql(
                            turn_db,
                            "turns",
                            f'DELETE FROM "turns" WHERE {where}',
                            ids,
                            cnt2,
                            "删除 turns",
                        )
                except (OSError, sqlite3.Error) as exc:
                    self.warnings.append(
                        f"读取 turn_metadata_1.sqlite 失败：{exc}"
                    )

        if "orphan_session_files" in groups:
            paths = self._resolve_group_ids(
                raw.get("orphan_session_files", []),
                groups["orphan_session_files"],
            )
            for p in paths:
                self.add_path(p, "孤立会话文件")

        if "unreferenced_attachments" in groups:
            ids = self._resolve_group_ids(
                raw.get("unreferenced_attachments", []),
                groups["unreferenced_attachments"],
            )
            for uuid in ids:
                info = att_dirs.get(uuid)
                if info:
                    self.add_path(info["path"], "未引用附件目录")

        if "orphan_locks" in groups:
            ids = self._resolve_group_ids(
                raw.get("orphan_locks", []), groups["orphan_locks"]
            )
            for tid in ids:
                if tid in locks:
                    self.add_path(locks[tid], "孤立锁文件")

        if "orphan_artifacts" in groups:
            paths = set(
                self._resolve_group_ids(
                    raw.get("orphan_artifacts", []),
                    groups["orphan_artifacts"],
                )
            )
            self.add_artifact_entries(
                [a for a in artifacts if str(a.get("path")) in paths]
            )

        if "stale_session_index" in groups:
            ids = self._resolve_group_ids(
                raw.get("stale_session_index", []),
                groups["stale_session_index"],
            )
            if ids:
                self.add_jsonl_remove(
                    self.codex_home / C.SESSION_INDEX,
                    ids,
                    "删除过期 session_index 条目",
                )

        if "stale_storage_cache" in groups:
            ids = self._resolve_group_ids(
                raw.get("stale_storage_cache", []),
                groups["stale_storage_cache"],
            )
            if ids:
                self.add_storage_cache_remove(ids, "删除过期 storage-cache 条目")

        if "orphan_catalog" in groups:
            ids = self._resolve_group_ids(
                raw.get("orphan_catalog", []), groups["orphan_catalog"]
            )
            if ids:
                ph = _ph(len(ids))
                self.delete_where(
                    cat_db,
                    "local_thread_catalog",
                    f"host_id = 'local' AND thread_id IN ({ph})",
                    ids,
                    "删除过期目录条目",
                )
                for table in (
                    "local_thread_catalog_scan_entries",
                    "thread_timeline_ledger",
                    "active_chat_turns",
                    "live_visualization_suggestions",
                ):
                    self.delete_in(cat_db, table, "thread_id", ids)

    # ---- finalization -------------------------------------------------------
    def finish(self) -> Dict[str, Any]:
        self.close()
        db_groups: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        file_items: List[Dict[str, Any]] = []
        json_items: List[Dict[str, Any]] = []
        sql_count = 0
        for action in self.actions:
            op = action["op"]
            if op == "sql":
                key = action["db"]
                grp = db_groups.get(key)
                if grp is None:
                    grp = {
                        "kind": "db",
                        "label": Path(key).name,
                        "path": key,
                        "items": [],
                        "rows": 0,
                    }
                    db_groups[key] = grp
                grp["items"].append(
                    {
                        "table": action["table"],
                        "label": action["label"],
                        "rows": action["count"],
                    }
                )
                grp["rows"] += action["count"]
                sql_count += action["count"]
            elif op == "delete_path":
                file_items.append(
                    {
                        "path": action["path"],
                        "label": action["label"],
                        "bytes": action["bytes"],
                        "files": action["files"],
                        "is_dir": action["is_dir"],
                    }
                )
            elif op in ("jsonl_remove_ids", "storage_cache_remove"):
                json_items.append(
                    {
                        "path": action["path"],
                        "label": action["label"],
                        "count": action["count"],
                        "bytes": action.get("removed_bytes", 0),
                        "op": op,
                    }
                )

        groups: List[Dict[str, Any]] = list(db_groups.values())
        if file_items:
            groups.append(
                {
                    "kind": "files",
                    "label": "文件与目录",
                    "items": file_items,
                    "rows": 0,
                    "bytes": sum(i["bytes"] for i in file_items),
                    "files": sum(i["files"] for i in file_items),
                    "paths": len(file_items),
                }
            )
        if json_items:
            groups.append(
                {
                    "kind": "json",
                    "label": "索引与缓存",
                    "items": json_items,
                    "rows": 0,
                    "entries": sum(i["count"] for i in json_items),
                }
            )

        totals = {
            "rows": sql_count,
            "paths": len(file_items),
            "files": sum(i["files"] for i in file_items),
            "bytes": sum(i["bytes"] for i in file_items),
            "json_entries": sum(
                i["count"] for i in json_items
            ),
            "reported_bytes_removed": sum(
                int(i.get("bytes") or 0) for i in json_items
            ),
        }

        return {
            "kind": self.kind,
            "generated_at_ms": now_ms(),
            "roots": [str(self.codex_home), str(self.support_dir)],
            "target": self.target,
            "affected_thread_ids": sorted(self.affected_thread_ids),
            "app_running": self.snap.get("app_running"),
            "groups": groups,
            "actions": self.actions,
            "totals": totals,
            "warnings": self.warnings,
        }


def build_plan(
    snapshot: Dict[str, Any],
    kind: str,
    ids: Optional[Sequence[str]] = None,
    groups: Optional[Dict[str, Any]] = None,
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    options = options or {}
    kind = (kind or "threads").strip().lower()
    builder = PlanBuilder(snapshot)
    builder.kind = kind
    try:
        if kind == "threads":
            live = set(snapshot.get("_threads_by_id", {}).keys())
            selected = [str(i) for i in (ids or []) if str(i) in live]
            if not selected:
                raise ValueError("没有选择任何现存会话。")
            builder.target = {"thread_ids": selected}
            builder.add_thread_actions(selected, options)
        elif kind == "projects":
            projects = {
                str(p.get("id")) for p in snapshot.get("_projects", [])
            }
            selected = [str(i) for i in (ids or []) if str(i) in projects]
            if not selected:
                raise ValueError("没有选择任何现存项目。")
            cascade = bool(options.get("cascade_threads"))
            builder.target = {
                "project_ids": selected,
                "cascade_threads": cascade,
            }
            builder.add_project_actions(
                selected, cascade=cascade, options=options
            )
        elif kind == "orphans":
            if not isinstance(groups, dict) or not groups:
                raise ValueError("没有选择任何孤儿清理项。")
            valid_keys = {
                k
                for k in snapshot.get("_orphans_raw", {}).keys()
            }
            clean_groups: Dict[str, Any] = {}
            for key, spec in groups.items():
                if key not in valid_keys:
                    continue
                clean_groups[key] = spec
            if not clean_groups:
                raise ValueError("没有有效的孤儿清理项。")
            builder.target = {"groups": sorted(clean_groups.keys())}
            builder.add_orphan_actions(clean_groups, options)
        elif kind == "directories":
            valid = set(snapshot.get("_directories_by_key", {}).keys())
            selected: List[str] = []
            for raw_key in ids or []:
                key = normalize_dir(raw_key)
                if key in valid and key not in selected:
                    selected.append(key)
            if not selected:
                raise ValueError("没有选择任何项目目录。")
            builder.target = {"directory_keys": selected}
            builder.add_directory_actions(selected, options)
        else:
            raise ValueError(f"未知的清理类型：{kind}")
    except Exception:
        builder.close()
        raise
    return builder.finish()
