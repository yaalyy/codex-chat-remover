"""Tests for discovery, planning, execution and the HTTP API.

Every test runs against an isolated fake ~/.codex + support dir, never the
real user data.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
from pathlib import Path

from chat_remover import constants as K
from chat_remover.discover import SnapshotBuilder, public_snapshot
from chat_remover.executor import (
    AppRunningError,
    PlanValidationError,
    execute_plan,
    verify_after,
)
from chat_remover.planner import build_plan
from chat_remover.server import AppState, create_server


A = "019f0000-0000-7000-8000-000000000001"
A_SEG = "019f0000-0000-7000-8000-000000000002"
B = "019f0000-0000-7000-8000-000000000003"
ORPHAN_H = "019f0000-0000-7000-8000-000000000004"
ORPHAN_S = "019f0000-0000-7000-8000-000000000005"
STALE = "019f0000-0000-7000-8000-000000000006"
PROJECT_EMPTY = "019f0000-0000-7000-8000-000000000007"
PROJECT_ACTIVE = "019f0000-0000-7000-8000-000000000008"
LOCK_ORPHAN = "019f0000-0000-7000-8000-000000000009"
ATT_A = "019f0000-0000-7000-8000-00000000000a"
ATT_REF = "019f0000-0000-7000-8000-00000000000b"
ATT_ORPHAN = "019f0000-0000-7000-8000-00000000000c"
ART_ORPHAN = "019f0000-0000-7000-8000-00000000000d"
CATALOG_ORPHAN = "019f0000-0000-7000-8000-00000000000e"
CLOUD_ID = "019f0000-0000-7000-8000-00000000000f"
C = "019f0000-0000-7000-8000-000000000010"


def _exec(con: sqlite3.Connection, sql: str, params=()) -> None:
    con.execute(sql, params)


def _make_tables(con: sqlite3.Connection, statements) -> None:
    for stmt in statements:
        con.execute(stmt)
    con.commit()


class Fixture:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.codex = self.root / "codex"
        self.support = self.root / "support"
        self.codex.mkdir(parents=True)
        self.support.mkdir(parents=True)
        self._build()

    # -- helpers -----------------------------------------------------------
    def _rel(self, *parts: str) -> str:
        return str(self.codex.joinpath(*parts))

    def _session(self, name: str, content: str, archived: bool = False) -> Path:
        base = self.codex / ("archived_sessions" if archived else "sessions/2026/12/01")
        base.mkdir(parents=True, exist_ok=True)
        path = base / name
        path.write_text(content, encoding="utf-8")
        return path

    def _build(self) -> None:
        # ---- files & rollouts ------------------------------------------------
        self.file_a = self._session(
            f"rollout-2026-12-01T10-00-00-{A}.jsonl", "alpha base\n"
        )
        self.file_a_seg = self._session(
            f"rollout-2026-12-01T11-00-00-{A}_{A_SEG}.jsonl", "alpha seg\n"
        )
        self.file_b = self._session(
            f"rollout-2026-12-02T10-00-00-{B}.jsonl", "beta\n"
        )
        self.file_b_arch = self._session(
            f"rollout-2026-11-01T10-00-00-{B}.jsonl.zst",
            "beta archived\n",
            archived=True,
        )
        self.file_orphan = self._session(
            f"rollout-2026-12-03T10-00-00-{ORPHAN_S}.jsonl",
            json.dumps(
                {
                    "type": "session_meta",
                    "payload": {"id": ORPHAN_S, "cwd": "/tmp/alpha"},
                }
            )
            + "\n",
        )
        self.file_c = self._session(
            f"rollout-2026-12-04T10-00-00-{C}.jsonl", "gamma\n"
        )

        self.plan_a = self.codex / "plans" / A
        self.plan_a.mkdir(parents=True)
        (self.plan_a / "plan.md").write_text("plan A\n", encoding="utf-8")

        self.locks = self.codex / "thread-writer-locks"
        self.locks.mkdir(parents=True)
        self.lock_a = self.locks / f"{A}.lock"
        self.lock_a.write_text("", encoding="utf-8")
        self.lock_orphan = self.locks / f"{LOCK_ORPHAN}.lock"
        self.lock_orphan.write_text("", encoding="utf-8")
        (self.locks / ".coordination.lock").write_text("", encoding="utf-8")

        self.attachments = self.codex / "attachments"
        self.attachments.mkdir(parents=True)
        self.att_a = self.attachments / ATT_A
        self.att_ref = self.attachments / ATT_REF
        self.att_orphan = self.attachments / ATT_ORPHAN
        for d, text in (
            (self.att_a, "attached to A\n"),
            (self.att_ref, "referenced by pasted json\n"),
            (self.att_orphan, "nobody references me\n"),
        ):
            d.mkdir()
            (d / "pasted-text.txt").write_text(text, encoding="utf-8")
        (self.attachments / "pasted-text-attachments.json").write_text(
            json.dumps(
                {
                    "attachmentPaths": [str(self.att_ref / "pasted-text.txt")],
                    "pendingRemovalPaths": [],
                    "textExcerptsByPath": {},
                }
            ),
            encoding="utf-8",
        )

        # ---- session_index.jsonl --------------------------------------------
        self.session_index = self.codex / "session_index.jsonl"
        self.session_index.write_text(
            "\n".join(
                [
                    json.dumps({"id": A, "thread_name": "Alpha", "updated_at": "2026-12-01T10:00:00Z"}),
                    json.dumps({"id": B, "thread_name": "Beta", "updated_at": "2026-12-02T10:00:00Z"}),
                    json.dumps({"id": C, "thread_name": "Gamma", "updated_at": "2026-12-04T10:00:00Z"}),
                    json.dumps({"id": STALE, "thread_name": "Stale", "updated_at": "2026-01-01T00:00:00Z"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # ---- state_5.sqlite ---------------------------------------------------
        self.state_db = self.codex / K.STATE_DB
        con = sqlite3.connect(str(self.state_db))
        _make_tables(
            con,
            [
                """CREATE TABLE threads (
                    id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                    source TEXT NOT NULL, model_provider TEXT NOT NULL,
                    cwd TEXT NOT NULL, title TEXT NOT NULL,
                    sandbox_policy TEXT NOT NULL, approval_mode TEXT NOT NULL,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    has_user_event INTEGER NOT NULL DEFAULT 0,
                    archived INTEGER NOT NULL DEFAULT 0, archived_at INTEGER,
                    first_user_message TEXT NOT NULL DEFAULT '',
                    preview TEXT NOT NULL DEFAULT '',
                    created_at_ms INTEGER, updated_at_ms INTEGER,
                    source_kind TEXT, name TEXT, is_pinned INTEGER NOT NULL DEFAULT 0,
                    project_id TEXT, model TEXT, attached_thread_parent_id TEXT,
                    thread_source TEXT, recency_at_ms INTEGER NOT NULL DEFAULT 0
                )""",
                """CREATE TABLE projects (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}', position INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
                )""",
                """CREATE TABLE project_roots (
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL, path TEXT NOT NULL,
                    PRIMARY KEY (project_id, position)
                )""",
                """CREATE TABLE project_idempotency_keys (
                    key TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                    created_at_ms INTEGER NOT NULL
                )""",
                """CREATE TABLE thread_attachments (
                    id TEXT PRIMARY KEY, thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    attachment_type TEXT NOT NULL, identity_key TEXT NOT NULL,
                    payload TEXT NOT NULL, created_at INTEGER NOT NULL
                )""",
                """CREATE TABLE thread_dynamic_tools (
                    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL, name TEXT NOT NULL,
                    description TEXT NOT NULL, input_schema TEXT NOT NULL,
                    defer_loading INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (thread_id, position)
                )""",
                """CREATE TABLE guardian_review_feedback (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
                    record BLOB NOT NULL
                )""",
                """CREATE TABLE thread_read_receipts (
                    thread_id TEXT PRIMARY KEY NOT NULL,
                    first_unread_turn TEXT, revision TEXT NOT NULL,
                    last_published_turn TEXT
                )""",
                """CREATE TABLE thread_spawn_edges (
                    parent_thread_id TEXT NOT NULL, child_thread_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL
                )""",
                """CREATE TABLE session_model_ids (
                    session_id TEXT NOT NULL, kind TEXT NOT NULL,
                    external_key TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    initial_state TEXT,
                    PRIMARY KEY (session_id, kind, external_key)
                )""",
                """CREATE TABLE thread_sections (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, appearance TEXT
                )""",
            ],
        )
        con.executemany(
            "INSERT INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, tokens_used, has_user_event, archived, archived_at, first_user_message, preview, created_at_ms, updated_at_ms, source_kind, name, is_pinned, project_id, model, attached_thread_parent_id, thread_source, recency_at_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    A, str(self.file_a), 1000, 2000, "app", "openai", "/tmp/alpha",
                    "Alpha thread", "workspace-write", "never", 12, 1, 0, None,
                    "hello alpha", "alpha preview", 1000000, 2000000, "local",
                    "Alpha thread", 0, PROJECT_ACTIVE, "gpt-5", None, "app", 2000,
                ),
                (
                    B, str(self.file_b), 3000, 4000, "app", "openai", "/tmp/beta",
                    "Beta thread", "workspace-write", "never", 5, 1, 1, 4500000,
                    "hello beta", "beta preview", 3000000, 4000000, "local",
                    "Beta thread", 0, None, "gpt-5", None, "app", 4000,
                ),
                (
                    C, str(self.file_c), 5000, 6000, "app", "openai", "/tmp/empty-project",
                    "Gamma thread", "workspace-write", "never", 1, 1, 0, None,
                    "hello gamma", "gamma preview", 5000000, 6000000, "local",
                    "Gamma thread", 0, None, "gpt-5", None, "app", 6000,
                ),
            ],
        )
        con.executemany(
            "INSERT INTO projects (id, name, metadata, position, created_at_ms, updated_at_ms) VALUES (?,?,?,?,?,?)",
            [
                (PROJECT_EMPTY, "Empty Project", "{}", 0, 100, 100),
                (PROJECT_ACTIVE, "Active Project", "{}", 1, 200, 200),
            ],
        )
        con.executemany(
            "INSERT INTO project_roots (project_id, position, path) VALUES (?,?,?)",
            [
                (PROJECT_EMPTY, 0, "/tmp/empty-project"),
                (PROJECT_ACTIVE, 0, "/tmp/alpha"),
                (PROJECT_ACTIVE, 1, "/tmp/extra"),
            ],
        )
        con.executemany(
            "INSERT INTO project_idempotency_keys (key, project_id, created_at_ms) VALUES (?,?,?)",
            [("k-empty", PROJECT_EMPTY, 1), ("k-active", PROJECT_ACTIVE, 2)],
        )
        con.execute(
            "INSERT INTO thread_attachments (id, thread_id, attachment_type, identity_key, payload, created_at) VALUES (?,?,?,?,?,?)",
            (
                "att-row-1", A, "pasted_text",
                json.dumps([str(self.att_a / "pasted-text.txt")]),
                json.dumps({"path": str(self.att_a / "pasted-text.txt")}), 1,
            ),
        )
        con.executemany(
            "INSERT INTO thread_dynamic_tools (thread_id, position, name, description, input_schema, defer_loading) VALUES (?,?,?,?,?,0)",
            [(A, 0, "tool_a", "desc", "{}"), (B, 0, "tool_b", "desc", "{}")],
        )
        con.executemany(
            "INSERT INTO guardian_review_feedback (id, thread_id, record) VALUES (?,?,?)",
            [("g1", A, b"a"), ("g2", B, b"b")],
        )
        con.executemany(
            "INSERT INTO thread_read_receipts (thread_id, revision) VALUES (?,?)",
            [(A, "rev1"), (B, "rev2")],
        )
        con.executemany(
            "INSERT INTO thread_spawn_edges (parent_thread_id, child_thread_id, status) VALUES (?,?,?)",
            [(A, B, "done"), (B, "019f0000-0000-7000-8000-0000000000aa", "done")],
        )
        con.executemany(
            "INSERT INTO session_model_ids (session_id, kind, external_key, ordinal, initial_state) VALUES (?,?,?,?,?)",
            [(A, "model", "gpt-5", 0, "{}"), (B, "model", "gpt-5", 0, "{}")],
        )
        con.execute("INSERT INTO thread_sections (id, name) VALUES ('s1', 'Section')")
        con.commit()
        con.close()

        # ---- thread_history_1.sqlite ------------------------------------------
        self.history_db = self.codex / K.HISTORY_DB
        con = sqlite3.connect(str(self.history_db))
        _make_tables(
            con,
            [
                """CREATE TABLE thread_items (
                    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    item_id TEXT NOT NULL, rollout_ordinal INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL, item_json TEXT NOT NULL,
                    item_type TEXT NOT NULL DEFAULT '',
                    updated_at_ordinal INTEGER NOT NULL DEFAULT 0,
                    started_at_ms INTEGER, completed_at_ms INTEGER,
                    PRIMARY KEY (thread_id, turn_id, item_id)
                )""",
                """CREATE TABLE thread_turns (
                    thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                    rollout_ordinal INTEGER NOT NULL, status TEXT NOT NULL,
                    PRIMARY KEY (thread_id, turn_id)
                )""",
                """CREATE TABLE thread_realtime_items (
                    thread_id TEXT NOT NULL, item_id TEXT NOT NULL,
                    rollout_ordinal INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
                    item_type TEXT NOT NULL, item_json TEXT NOT NULL,
                    PRIMARY KEY (thread_id, item_id)
                )""",
                """CREATE TABLE thread_history_projection_state (
                    thread_id TEXT PRIMARY KEY,
                    next_rollout_byte_offset INTEGER NOT NULL,
                    next_rollout_ordinal INTEGER NOT NULL
                )""",
                """CREATE TRIGGER thread_realtime_items_projection_cleanup
                   AFTER DELETE ON thread_history_projection_state
                   BEGIN
                     DELETE FROM thread_realtime_items WHERE thread_id = OLD.thread_id;
                   END""",
            ],
        )
        items = []
        for idx, payload in enumerate(("a-one", "a-two")):
            items.append((A, "t-a", f"i-a-{idx}", idx, 1000 + idx, json.dumps({"text": payload}), "userMessage"))
        items.append((A_SEG, "t-a-seg", "i-a-seg-0", 0, 1500, json.dumps({"text": "a-seg"}), "assistantMessage"))
        items.append((B, "t-b", "i-b-0", 0, 3000, json.dumps({"text": "b"}), "userMessage"))
        items.append((C, "t-c", "i-c-0", 0, 7000, json.dumps({"text": "c"}), "userMessage"))
        items.append((ORPHAN_H, "t-o1", "i-o1", 0, 5000, json.dumps({"text": "orphan"}), "userMessage"))
        items.append((ORPHAN_H, "t-o1", "i-o2", 1, 5001, json.dumps({"text": "orphan2"}), "assistantMessage"))
        items.append((ORPHAN_S, "t-o2", "i-o3", 0, 6000, json.dumps({"text": "orphan-file"}), "userMessage"))
        con.executemany(
            "INSERT INTO thread_items (thread_id, turn_id, item_id, rollout_ordinal, created_at_ms, item_json, item_type) VALUES (?,?,?,?,?,?,?)",
            items,
        )
        con.executemany(
            "INSERT INTO thread_turns (thread_id, turn_id, rollout_ordinal, status) VALUES (?,?,?,?)",
            [
                (A, "t-a", 0, "done"),
                (A_SEG, "t-a-seg", 0, "done"),
                (B, "t-b", 0, "done"),
                (C, "t-c", 0, "done"),
                (ORPHAN_H, "t-o1", 0, "done"),
            ],
        )
        con.execute(
            "INSERT INTO thread_realtime_items (thread_id, item_id, rollout_ordinal, created_at_ms, item_type, item_json) VALUES (?,?,?,?,?,?)",
            (A, "rt-a", 0, 1000, "realtime", "{}"),
        )
        con.executemany(
            "INSERT INTO thread_history_projection_state (thread_id, next_rollout_byte_offset, next_rollout_ordinal) VALUES (?,?,?)",
            [(A, 10, 1), (A_SEG, 5, 1), (B, 8, 1), (C, 8, 1)],
        )
        con.commit()
        con.close()

        # ---- turn_metadata_1.sqlite -------------------------------------------
        self.turn_db = self.codex / K.TURN_DB
        con = sqlite3.connect(str(self.turn_db))
        _make_tables(
            con,
            [
                """CREATE TABLE turns (
                    id INTEGER PRIMARY KEY, rollout TEXT NOT NULL,
                    turn_id TEXT NOT NULL, position INTEGER NOT NULL,
                    final_agent_ordinal INTEGER, UNIQUE(rollout, turn_id)
                )""",
                """CREATE TABLE facts (
                    turn INTEGER NOT NULL REFERENCES turns(id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL, fact_index INTEGER NOT NULL,
                    item_id TEXT, payload BLOB, PRIMARY KEY (turn, ordinal, fact_index)
                )""",
            ],
        )
        con.execute(
            "INSERT INTO turns (id, rollout, turn_id, position) VALUES (1, ?, 't-a', 1)",
            (A,),
        )
        con.execute(
            "INSERT INTO turns (id, rollout, turn_id, position) VALUES (2, ?, 't-a2', 2)",
            (A,),
        )
        con.execute(
            "INSERT INTO turns (id, rollout, turn_id, position) VALUES (3, ?, 't-a-seg', 1)",
            (A_SEG,),
        )
        con.execute(
            "INSERT INTO turns (id, rollout, turn_id, position) VALUES (4, ?, 't-b', 1)",
            (B,),
        )
        con.execute(
            "INSERT INTO turns (id, rollout, turn_id, position) VALUES (5, ?, 't-o1', 1)",
            (ORPHAN_H,),
        )
        con.executemany(
            "INSERT INTO facts (turn, ordinal, fact_index, payload) VALUES (?,?,?,?)",
            [(1, 0, 0, b"x"), (1, 0, 1, b"y"), (2, 0, 0, b"z"), (3, 0, 0, b"w"), (4, 0, 0, b"b"), (5, 0, 0, b"o")],
        )
        con.commit()
        con.close()

        # ---- goals / queue / memories / logs ----------------------------------
        self.goals_db = self.codex / K.GOALS_DB
        con = sqlite3.connect(str(self.goals_db))
        _make_tables(
            con,
            [
                """CREATE TABLE thread_goals (
                    thread_id TEXT PRIMARY KEY NOT NULL, goal_id TEXT NOT NULL,
                    objective TEXT NOT NULL, status TEXT NOT NULL,
                    token_budget INTEGER, tokens_used INTEGER NOT NULL DEFAULT 0,
                    time_used_seconds INTEGER NOT NULL DEFAULT 0,
                    created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
                )""",
                """CREATE TABLE thread_goal_continuation_deferrals (
                    thread_id TEXT PRIMARY KEY NOT NULL,
                    FOREIGN KEY (thread_id) REFERENCES thread_goals(thread_id) ON DELETE CASCADE
                )""",
            ],
        )
        con.executemany(
            "INSERT INTO thread_goals (thread_id, goal_id, objective, status, created_at_ms, updated_at_ms) VALUES (?,?,?,?,?,?)",
            [(A, "goal-a", "alpha", "active", 1, 2), (B, "goal-b", "beta", "active", 1, 2)],
        )
        con.execute("INSERT INTO thread_goal_continuation_deferrals (thread_id) VALUES (?)", (A,))
        con.commit()
        con.close()

        self.queue_db = self.codex / K.QUEUE_DB
        con = sqlite3.connect(str(self.queue_db))
        _make_tables(
            con,
            [
                """CREATE TABLE queued_items (
                    id TEXT PRIMARY KEY NOT NULL, thread_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL, queue_order INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
                )""",
                """CREATE TABLE queued_thread_revisions (
                    revision INTEGER PRIMARY KEY AUTOINCREMENT,
                    thread_id TEXT NOT NULL UNIQUE
                )""",
            ],
        )
        con.executemany(
            "INSERT INTO queued_items (id, thread_id, payload_json, queue_order, created_at_ms, updated_at_ms) VALUES (?,?,?,?,?,?)",
            [("q1", A, "{}", 0, 1, 1), ("q2", A, "{}", 1, 2, 2), ("q3", B, "{}", 0, 3, 3)],
        )
        con.executemany(
            "INSERT INTO queued_thread_revisions (thread_id) VALUES (?)", [(A,), (B,)]
        )
        con.commit()
        con.close()

        self.memories_db = self.codex / K.MEMORIES_DB
        con = sqlite3.connect(str(self.memories_db))
        _make_tables(
            con,
            [
                """CREATE TABLE stage1_outputs (
                    thread_id TEXT PRIMARY KEY, source_updated_at INTEGER NOT NULL,
                    raw_memory TEXT NOT NULL
                )"""
            ],
        )
        con.executemany(
            "INSERT INTO stage1_outputs (thread_id, source_updated_at, raw_memory) VALUES (?,?,?)",
            [(A, 1, "mem-a"), (B, 2, "mem-b")],
        )
        con.commit()
        con.close()

        self.logs_db = self.codex / K.LOGS_DB
        con = sqlite3.connect(str(self.logs_db))
        _make_tables(
            con,
            [
                """CREATE TABLE logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,
                    ts_nanos INTEGER NOT NULL, level TEXT NOT NULL,
                    target TEXT NOT NULL, feedback_log_body TEXT,
                    module_path TEXT, file TEXT, line INTEGER, thread_id TEXT,
                    process_uuid TEXT, estimated_bytes INTEGER NOT NULL DEFAULT 0
                )"""
            ],
        )
        con.executemany(
            "INSERT INTO logs (ts, ts_nanos, level, target, thread_id, estimated_bytes) VALUES (?,?,?,?,?,?)",
            [(1, 0, "INFO", "t", A, 10), (2, 0, "INFO", "t", A, 20), (3, 0, "INFO", "t", B, 30)],
        )
        con.commit()
        con.close()

        # ---- sqlite/codex.db (local catalog) ----------------------------------
        self.catalog_db = self.codex / K.CATALOG_DB
        self.catalog_db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.catalog_db))
        _make_tables(
            con,
            [
                """CREATE TABLE local_thread_catalog (
                    host_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    display_title TEXT NOT NULL,
                    source_created_at REAL NOT NULL,
                    source_updated_at REAL NOT NULL,
                    cwd TEXT, source_kind TEXT NOT NULL, source_detail TEXT,
                    model_provider TEXT, git_branch TEXT,
                    observation_sequence INTEGER NOT NULL,
                    missing_candidate INTEGER NOT NULL DEFAULT 0,
                    thread_source TEXT, source_recency_at REAL NOT NULL DEFAULT 0,
                    pending_observed_title INTEGER NOT NULL DEFAULT 0,
                    project_id TEXT,
                    PRIMARY KEY (host_id, thread_id)
                )""",
                """CREATE TABLE local_thread_catalog_scan_entries (
                    host_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    removed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (host_id, thread_id)
                )""",
                """CREATE TABLE thread_timeline_ledger (
                    host_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL, record_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (host_id, thread_id, sequence)
                )""",
                """CREATE TABLE active_chat_turns (
                    profile TEXT NOT NULL, account_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    launch_id TEXT NOT NULL, observed_at_ms INTEGER NOT NULL,
                    PRIMARY KEY (profile, account_id, user_id, thread_id)
                )""",
                """CREATE TABLE live_visualization_suggestions (
                    account_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    host_id TEXT NOT NULL, thread_id TEXT NOT NULL,
                    id TEXT NOT NULL, title TEXT NOT NULL,
                    description TEXT NOT NULL, status TEXT NOT NULL,
                    PRIMARY KEY (account_id, user_id, host_id, thread_id)
                )""",
            ],
        )
        con.executemany(
            "INSERT INTO local_thread_catalog (host_id, thread_id, display_title, source_created_at, source_updated_at, source_kind, observation_sequence, missing_candidate, project_id, cwd) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("local", A, "Alpha thread", 1, 2, "app", 1, 0, PROJECT_ACTIVE, "/tmp/alpha"),
                ("local", B, "Beta thread", 3, 4, "app", 2, 0, None, "/tmp/beta"),
                ("local", C, "Gamma thread", 5, 6, "app", 2, 0, None, "/tmp/empty-project"),
                ("local", CATALOG_ORPHAN, "Dead catalog row", 5, 6, "app", 3, 1, None, "/tmp/alpha"),
                ("chatgpt:abc", CLOUD_ID, "Cloud row", 7, 8, "cloud", 4, 0, None, "/tmp/cloud"),
            ],
        )
        con.executemany(
            "INSERT INTO local_thread_catalog_scan_entries (host_id, thread_id, removed) VALUES (?,?,?)",
            [("local", A, 0), ("local", B, 0)],
        )
        con.execute(
            "INSERT INTO thread_timeline_ledger (host_id, thread_id, sequence, record_id, payload_json) VALUES (?,?,?,?,?)",
            ("local", A, 1, "r1", "{}"),
        )
        con.execute(
            "INSERT INTO active_chat_turns (profile, account_id, user_id, thread_id, launch_id, observed_at_ms) VALUES (?,?,?,?,?,?)",
            ("default", "acc", "user", A, "launch", 1),
        )
        con.execute(
            "INSERT INTO live_visualization_suggestions (account_id, user_id, host_id, thread_id, id, title, description, status) VALUES (?,?,?,?,?,?,?,?)",
            ("acc", "user", "local", A, "v1", "viz", "desc", "pending"),
        )
        con.commit()
        con.close()

        # ---- storage-cache ----------------------------------------------------
        self.cache_path = self.support / "storage-cache" / "cache.json"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps(
                {
                    "version": 5,
                    "measuredAt": 123,
                    "usage": {
                        "codexHome": str(self.codex),
                        "totalBytes": 1250,
                        "threadBytes": {A: 400, B: 300, C: 250, STALE: 100},
                    },
                }
            ),
            encoding="utf-8",
        )

        # ---- artifact-sessions ------------------------------------------------
        self.art_store = self.support / "artifact-sessions" / "store"
        for sub in ("threads", "documents", "document-payloads"):
            (self.art_store / sub).mkdir(parents=True, exist_ok=True)
        self.art_row_a = self.art_store / "threads" / "a.json"
        self.art_row_a.write_text(
            json.dumps(
                {
                    "payload": {
                        "threadId": A,
                        "refs": [{"documentId": "document_a", "artifactRef": "artifact_a"}],
                    }
                }
            ),
            encoding="utf-8",
        )
        self.art_row_orphan = self.art_store / "threads" / "o.json"
        self.art_row_orphan.write_text(
            json.dumps(
                {
                    "payload": {
                        "threadId": ART_ORPHAN,
                        "refs": [{"documentId": "document_o", "artifactRef": "artifact_o"}],
                    }
                }
            ),
            encoding="utf-8",
        )
        for stem, doc_id in (("doc_a", "document_a"), ("doc_o", "document_o")):
            (self.art_store / "documents" / f"{stem}.json").write_text(
                json.dumps(
                    {
                        "payload": {
                            "documentId": doc_id,
                            "initialArtifactProtoFile": {"fileName": f"{stem}.proto"},
                            "checkpointCrdtStateFile": {"fileName": f"{stem}.checkpoint"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            (self.art_store / "document-payloads" / f"{stem}.proto").write_text("proto", encoding="utf-8")
            (self.art_store / "document-payloads" / f"{stem}.checkpoint").write_text("checkpoint", encoding="utf-8")

    # -- helpers for assertions ------------------------------------------------
    def snapshot(self):
        return SnapshotBuilder(self.codex, self.support, use_pgrep=False).build()

    def q(self, db: Path, sql: str, params=()):
        con = sqlite3.connect(str(db))
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def count(self, db: Path, table: str, column: str, value: str) -> int:
        return self.q(db, f'SELECT COUNT(*) FROM "{table}" WHERE "{column}"=?', (value,))[0][0]


class RemoverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.fix = Fixture(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ---- discovery / orphans -------------------------------------------------
    def test_rollout_name_parsing(self):
        self.assertEqual(
            K.parse_rollout_name(f"rollout-2026-12-16T19-18-40-{A}.jsonl.zst"),
            (A, None),
        )
        self.assertEqual(
            K.parse_rollout_name(f"rollout-2026-12-16T19-18-40-{A}_{A_SEG}.jsonl"),
            (A, A_SEG),
        )
        self.assertIsNone(K.parse_rollout_name("not-a-rollout.jsonl"))

    def test_discovery_threads_segments_and_projects(self):
        snap = self.fix.snapshot()
        tids = {t["id"] for t in snap["threads"]}
        self.assertEqual(tids, {A, B, C})
        a = snap["_threads_by_id"][A]
        self.assertEqual(a["segments"], [A_SEG])
        self.assertEqual(a["project_id"], PROJECT_ACTIVE)
        self.assertEqual(a["project_name"], "Active Project")
        self.assertEqual(snap["_threads_by_id"][B]["project_name"], "")
        self.assertTrue(snap["_threads_by_id"][B]["archived"])

        empty = [p["id"] for p in snap["projects"] if p["empty"]]
        self.assertEqual(empty, [PROJECT_EMPTY])
        active = next(p for p in snap["projects"] if p["id"] == PROJECT_ACTIVE)
        self.assertEqual(active["thread_count"], 1)
        self.assertEqual(active["roots"], ["/tmp/alpha", "/tmp/extra"])

        # A's segment id is part of A, not an orphan.
        raw = snap["_orphans_raw"]
        self.assertNotIn(A_SEG, raw["orphan_history_ids"])
        self.assertIn(ORPHAN_H, raw["orphan_history_ids"])
        self.assertIn(ORPHAN_S, raw["orphan_history_ids"])
        self.assertEqual(raw["empty_projects"], [PROJECT_EMPTY])
        self.assertEqual(raw["orphan_locks"], [LOCK_ORPHAN])
        self.assertEqual(raw["unreferenced_attachments"], [ATT_ORPHAN])
        self.assertEqual(raw["stale_session_index"], [STALE])
        self.assertEqual(raw["stale_storage_cache"], [STALE])
        self.assertEqual(raw["orphan_catalog"], [CATALOG_ORPHAN])
        self.assertNotIn(CLOUD_ID, raw["orphan_catalog"])
        self.assertEqual(len(raw["orphan_session_files"]), 1)
        self.assertIn(ORPHAN_S, raw["orphan_session_files"][0])
        self.assertEqual(len(raw["orphan_artifacts"]), 1)
        self.assertIn("o.json", raw["orphan_artifacts"][0])

        pub = public_snapshot(snap)
        self.assertFalse(any(k.startswith("_") for k in pub.keys()))
        json.dumps(pub)  # must be JSON-serializable

    def test_thread_footprint_includes_segment_history(self):
        snap = self.fix.snapshot()
        b = snap["_threads_by_id"][A]["breakdown"]
        self.assertEqual(b["history_rows"], 3)  # 2 rows for A + 1 for A_SEG
        self.assertEqual(b["history_turns"], 2)
        self.assertEqual(b["realtime_rows"], 1)
        self.assertEqual(b["turn_rows"], 3)
        self.assertEqual(b["session_file_count"], 2)
        self.assertEqual(b["plan_files"], 1)
        self.assertEqual(b["attachment_files"], 1)
        self.assertEqual(b["logs_rows"], 2)
        self.assertEqual(b["memories_rows"], 1)
        self.assertEqual(b["artifact_count"], 1)

    # ---- project directories --------------------------------------------------
    def _plan_tables(self, plan):
        return [i["table"] for g in plan["groups"] if g["kind"] == "db" for i in g["items"]]

    def test_directories_group_threads_and_project_roots(self):
        snap = self.fix.snapshot()
        dirs = {d["key"]: d for d in snap["directories"]}
        self.assertEqual(
            set(dirs),
            {"/tmp/alpha", "/tmp/extra", "/tmp/beta", "/tmp/empty-project"},
        )
        alpha = dirs["/tmp/alpha"]
        self.assertEqual([t["id"] for t in alpha["threads"]], [A])
        self.assertEqual([p["name"] for p in alpha["project_refs"]], ["Active Project"])
        self.assertEqual(alpha["orphan_session_files"], 1)
        self.assertEqual(alpha["orphan_catalog_rows"], 1)
        self.assertEqual(dirs["/tmp/extra"]["thread_count"], 0)
        self.assertEqual(
            [p["name"] for p in dirs["/tmp/extra"]["project_refs"]],
            ["Active Project"],
        )
        self.assertEqual([t["id"] for t in dirs["/tmp/beta"]["threads"]], [B])
        self.assertEqual(dirs["/tmp/beta"]["project_refs"], [])
        self.assertEqual(
            [t["id"] for t in dirs["/tmp/empty-project"]["threads"]], [C]
        )
        self.assertEqual(snap["totals"]["directory_count"], 4)

        active = next(p for p in snap["projects"] if p["id"] == PROJECT_ACTIVE)
        self.assertEqual(active["dir_keys"], ["/tmp/alpha", "/tmp/extra"])
        self.assertEqual(active["matched_thread_count"], 1)
        empty = next(p for p in snap["projects"] if p["id"] == PROJECT_EMPTY)
        self.assertEqual(empty["dir_keys"], ["/tmp/empty-project"])
        self.assertEqual(empty["matched_thread_count"], 1)

        empty_group = next(
            g for g in snap["orphans"]["groups"] if g["key"] == "empty_projects"
        )
        item = empty_group["items"][0]
        self.assertEqual(item["roots"], ["/tmp/empty-project"])
        self.assertEqual(item["matched_thread_count"], 1)

    def test_directory_plan_respects_full_root_coverage(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "directories", ids=["/tmp/alpha"])
        self.assertEqual(plan["affected_thread_ids"], [A])
        tables = self._plan_tables(plan)
        self.assertNotIn("projects", tables)  # /tmp/extra not selected
        files = {
            i["path"]
            for g in plan["groups"]
            if g["kind"] == "files"
            for i in g["items"]
        }
        self.assertIn(str(self.fix.file_a), files)
        self.assertIn(str(self.fix.file_orphan), files)
        self.assertNotIn(str(self.fix.file_c), files)

        covered = build_plan(snap, "directories", ids=["/tmp/alpha", "/tmp/extra"])
        self.assertIn("projects", self._plan_tables(covered))

        keep = build_plan(
            snap,
            "directories",
            ids=["/tmp/empty-project"],
            options={"delete_projects": False},
        )
        self.assertNotIn("projects", self._plan_tables(keep))

        explicit = build_plan(
            snap,
            "directories",
            ids=["/tmp/empty-project"],
            options={
                "delete_projects": False,
                "project_ids": [PROJECT_EMPTY],
            },
        )
        project_rows = [
            i["rows"]
            for g in explicit["groups"]
            if g["kind"] == "db"
            for i in g["items"]
            if i["table"] == "projects"
        ]
        self.assertEqual(project_rows, [1])

    def test_directory_delete_removes_all_directory_records(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "directories", ids=["/tmp/alpha", "/tmp/extra"])
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"),
            [(B,), (C,)],
        )
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM projects ORDER BY id"),
            [(PROJECT_EMPTY,)],
        )
        self.assertFalse(self.fix.file_a.exists())
        self.assertFalse(self.fix.file_orphan.exists())
        self.assertTrue(self.fix.file_b.exists())
        self.assertTrue(self.fix.file_c.exists())
        self.assertEqual(
            self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", A), 0
        )
        self.assertEqual(
            self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", CATALOG_ORPHAN), 0
        )
        self.assertEqual(
            self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", C), 1
        )
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", C), 1)
        lines = [
            json.loads(x)["id"]
            for x in self.fix.session_index.read_text().splitlines()
            if x.strip()
        ]
        self.assertEqual(set(lines), {B, C, STALE})
        cache = json.loads(self.fix.cache_path.read_text())
        self.assertEqual(set(cache["usage"]["threadBytes"]), {B, C, STALE})
        self.assertEqual(cache["usage"]["totalBytes"], 850)

        after = self.fix.snapshot()
        keys = [d["key"] for d in after["directories"]]
        self.assertNotIn("/tmp/alpha", keys)
        self.assertIn("/tmp/beta", keys)
        self.assertIn("/tmp/empty-project", keys)
        self.assertTrue(verify_after(plan, after)["clean"])

    def test_directory_delete_with_explicit_project(self):
        snap = self.fix.snapshot()
        plan = build_plan(
            snap,
            "directories",
            ids=["/tmp/empty-project"],
            options={
                "delete_projects": False,
                "project_ids": [PROJECT_EMPTY],
            },
        )
        self.assertEqual(plan["affected_thread_ids"], [C])
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"),
            [(A,), (B,)],
        )
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM projects"),
            [(PROJECT_ACTIVE,)],
        )
        self.assertFalse(self.fix.file_c.exists())
        self.assertTrue(self.fix.file_a.exists())
        self.assertTrue(self.fix.file_b.exists())

    def test_empty_project_cleanup_can_include_directory_threads(self):
        snap = self.fix.snapshot()
        default_plan = build_plan(
            snap, "orphans", groups={"empty_projects": [PROJECT_EMPTY]}
        )
        self.assertEqual(default_plan["affected_thread_ids"], [])
        plan = build_plan(
            snap,
            "orphans",
            groups={"empty_projects": [PROJECT_EMPTY]},
            options={"include_directory_threads": True},
        )
        self.assertEqual(plan["affected_thread_ids"], [C])
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"),
            [(A,), (B,)],
        )
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT id FROM projects"),
            [(PROJECT_ACTIVE,)],
        )
        self.assertFalse(self.fix.file_c.exists())
        self.assertTrue(self.fix.file_a.exists())

    # ---- planning / execution ------------------------------------------------
    def test_preview_thread_plan_lists_all_targets(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "threads", ids=[A])
        by_table = {}
        for g in plan["groups"]:
            if g["kind"] == "db":
                for item in g["items"]:
                    by_table[item["table"]] = item["rows"]
        self.assertEqual(by_table["threads"], 1)
        self.assertEqual(by_table["thread_items"], 3)
        self.assertEqual(by_table["thread_turns"], 2)
        self.assertEqual(by_table["thread_realtime_items"], 1)
        self.assertEqual(by_table["thread_history_projection_state"], 2)
        self.assertEqual(by_table["turns"], 3)
        self.assertEqual(by_table["facts"], 4)
        self.assertEqual(by_table["thread_goals"], 1)
        self.assertEqual(by_table["queued_items"], 2)
        self.assertEqual(by_table["local_thread_catalog"], 1)
        self.assertEqual(by_table["thread_spawn_edges"], 1)
        self.assertNotIn("logs", by_table)
        self.assertNotIn("stage1_outputs", by_table)

        file_paths = set()
        for g in plan["groups"]:
            if g["kind"] == "files":
                file_paths = {i["path"] for i in g["items"]}
        self.assertIn(str(self.fix.file_a), file_paths)
        self.assertIn(str(self.fix.file_a_seg), file_paths)
        self.assertIn(str(self.fix.plan_a), file_paths)
        self.assertIn(str(self.fix.lock_a), file_paths)
        self.assertIn(str(self.fix.att_a), file_paths)
        self.assertNotIn(str(self.fix.att_ref), file_paths)
        self.assertNotIn(str(self.fix.file_b), file_paths)

        json_items = [i for g in plan["groups"] if g["kind"] == "json" for i in g["items"]]
        labels = {i["label"]: i["count"] for i in json_items}
        self.assertEqual(labels.get("删除 session_index.jsonl 条目"), 1)
        self.assertEqual(labels.get("删除 storage-cache 条目"), 1)

    def test_execute_thread_delete_removes_all_references(self):
        snap = self.fix.snapshot()
        plan = build_plan(
            snap,
            "threads",
            ids=[A],
            options={"include_logs": True, "include_memories": True, "include_artifacts": True},
        )
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["rows_deleted"], plan["totals"]["rows"])

        # state_5: A gone, B intact
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"), [(B,), (C,)])
        for table in (
            "thread_attachments",
            "thread_dynamic_tools",
            "guardian_review_feedback",
            "thread_read_receipts",
            "session_model_ids",
        ):
            col = "session_id" if table == "session_model_ids" else "thread_id"
            self.assertEqual(self.fix.count(self.fix.state_db, table, col, A), 0, table)
        for table in (
            "thread_dynamic_tools",
            "guardian_review_feedback",
            "thread_read_receipts",
            "session_model_ids",
        ):
            col = "session_id" if table == "session_model_ids" else "thread_id"
            self.assertEqual(self.fix.count(self.fix.state_db, table, col, B), 1, table)
        self.assertEqual(self.fix.count(self.fix.state_db, "thread_attachments", "thread_id", B), 0)
        self.assertEqual(
            self.fix.q(self.fix.state_db, "SELECT COUNT(*) FROM thread_spawn_edges WHERE parent_thread_id=? OR child_thread_id=?", (A, A))[0][0],
            0,
        )
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT COUNT(*) FROM thread_spawn_edges")[0][0], 1)

        # history: A and segment gone, B + orphan rows untouched
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", A_SEG), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", B), 1)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", ORPHAN_H), 2)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_history_projection_state", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_history_projection_state", "thread_id", A_SEG), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_realtime_items", "thread_id", A), 0)

        # turn metadata
        self.assertEqual(self.fix.q(self.fix.turn_db, "SELECT rollout FROM turns ORDER BY rollout"), [(B,), (ORPHAN_H,)])
        self.assertEqual(self.fix.q(self.fix.turn_db, "SELECT COUNT(*) FROM facts")[0][0], 2)

        # goals / queue / memories / logs / catalog
        self.assertEqual(self.fix.q(self.fix.goals_db, "SELECT thread_id FROM thread_goals ORDER BY thread_id"), [(B,)])
        self.assertEqual(self.fix.q(self.fix.queue_db, "SELECT COUNT(*) FROM queued_items")[0][0], 1)
        self.assertEqual(self.fix.count(self.fix.memories_db, "stage1_outputs", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.logs_db, "logs", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", A), 0)
        self.assertEqual(self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", CATALOG_ORPHAN), 1)
        self.assertEqual(self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", CLOUD_ID), 1)

        # files
        self.assertFalse(self.fix.file_a.exists())
        self.assertFalse(self.fix.file_a_seg.exists())
        self.assertFalse(self.fix.plan_a.exists())
        self.assertFalse(self.fix.lock_a.exists())
        self.assertFalse(self.fix.att_a.exists())
        self.assertTrue(self.fix.file_b.exists())
        self.assertTrue(self.fix.file_b_arch.exists())
        self.assertTrue(self.fix.att_ref.exists())
        self.assertTrue(self.fix.att_orphan.exists())
        self.assertTrue(self.fix.lock_orphan.exists())
        self.assertFalse(self.fix.art_row_a.exists())

        # json indexes
        lines = [json.loads(x) for x in self.fix.session_index.read_text().splitlines() if x.strip()]
        self.assertEqual({x["id"] for x in lines}, {B, C, STALE})
        cache = json.loads(self.fix.cache_path.read_text())
        self.assertEqual(set(cache["usage"]["threadBytes"]), {B, C, STALE})
        self.assertEqual(cache["usage"]["totalBytes"], 850)

        # fresh scan sees no residue of A
        after = self.fix.snapshot()
        self.assertEqual({t["id"] for t in after["threads"]}, {B, C})
        self.assertNotIn(A, after["_orphans_raw"]["orphan_history_ids"])
        self.assertNotIn(A_SEG, after["_orphans_raw"]["orphan_history_ids"])
        self.assertNotIn(ATT_A, after["_orphans_raw"]["unreferenced_attachments"])

        # B remains clean
        result_check = verify_after(plan, after)
        self.assertTrue(result_check["clean"], result_check)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", B), 1)
        self.assertTrue(self.fix.file_b.exists())

    def test_execute_is_idempotent(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "threads", ids=[A])
        first = execute_plan(plan, app_running={"running": False})
        self.assertTrue(first["ok"])
        second = execute_plan(plan, app_running={"running": False})
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["rows_deleted"], 0)
        self.assertEqual(second["files_deleted"], 0)
        self.assertEqual(second["errors"], [])

    def test_delete_project_unlinks_threads_by_default(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "projects", ids=[PROJECT_ACTIVE])
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT id FROM projects ORDER BY id"), [(PROJECT_EMPTY,)])
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT project_id FROM threads WHERE id=?", (A,))[0][0], None)
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT COUNT(*) FROM threads")[0][0], 3)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", A), 2)

    def test_delete_project_with_cascade_removes_threads(self):
        snap = self.fix.snapshot()
        plan = build_plan(
            snap, "projects", ids=[PROJECT_ACTIVE], options={"cascade_threads": True}
        )
        self.assertEqual(plan["affected_thread_ids"], [A])
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"), [(B,), (C,)])
        self.assertFalse(self.fix.file_a.exists())
        self.assertFalse(self.fix.plan_a.exists())
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", A), 0)

    def test_orphan_cleanup_removes_only_orphans(self):
        snap = self.fix.snapshot()
        groups = {}
        for g in snap["orphans"]["groups"]:
            if g["deletable"] and g["count"]:
                groups[g["key"]] = [i["id"] for i in g["items"]]
        self.assertIn("empty_projects", groups)
        self.assertIn("orphan_history_ids", groups)
        self.assertIn("orphan_session_files", groups)
        self.assertIn("unreferenced_attachments", groups)
        self.assertIn("orphan_locks", groups)
        self.assertIn("orphan_artifacts", groups)
        self.assertIn("stale_session_index", groups)
        self.assertIn("stale_storage_cache", groups)
        self.assertIn("orphan_catalog", groups)

        plan = build_plan(snap, "orphans", groups=groups)
        result = execute_plan(plan, app_running={"running": False})
        self.assertTrue(result["ok"], result)

        # orphan data gone
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", ORPHAN_H), 0)
        self.assertEqual(self.fix.count(self.fix.history_db, "thread_items", "thread_id", ORPHAN_S), 0)
        self.assertFalse(self.fix.file_orphan.exists())
        self.assertFalse(self.fix.att_orphan.exists())
        self.assertFalse(self.fix.lock_orphan.exists())
        self.assertFalse(self.fix.art_row_orphan.exists())
        self.assertFalse((self.fix.art_store / "documents" / "doc_o.json").exists())
        self.assertFalse((self.fix.art_store / "document-payloads" / "doc_o.proto").exists())
        self.assertEqual(self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", CATALOG_ORPHAN), 0)
        self.assertEqual(self.fix.count(self.fix.catalog_db, "local_thread_catalog", "thread_id", CLOUD_ID), 1)
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT COUNT(*) FROM projects")[0][0], 1)

        # live data untouched
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT id FROM threads ORDER BY id"), [(A,), (B,), (C,)])
        self.assertTrue(self.fix.file_a.exists())
        self.assertTrue(self.fix.file_a_seg.exists())
        self.assertTrue(self.fix.file_b.exists())
        self.assertTrue(self.fix.att_ref.exists())
        self.assertTrue(self.fix.art_row_a.exists())
        self.assertTrue((self.fix.art_store / "documents" / "doc_a.json").exists())
        lines = [json.loads(x)["id"] for x in self.fix.session_index.read_text().splitlines() if x.strip()]
        self.assertEqual(set(lines), {A, B, C})
        cache = json.loads(self.fix.cache_path.read_text())
        self.assertEqual(set(cache["usage"]["threadBytes"]), {A, B, C})

        after = self.fix.snapshot()
        self.assertEqual(after["orphans"]["deletable_items"], 0, after["_orphans_raw"])

    def test_app_running_blocks_delete(self):
        snap = self.fix.snapshot()
        plan = build_plan(snap, "threads", ids=[A])
        with self.assertRaises(AppRunningError):
            execute_plan(plan, app_running={"running": True, "detail": "running"})
        # nothing was touched
        self.assertEqual(self.fix.q(self.fix.state_db, "SELECT COUNT(*) FROM threads")[0][0], 3)
        self.assertTrue(self.fix.file_a.exists())

        # SingletonLock with a live pid must be detected as running.
        lock = self.fix.support / "SingletonLock"
        # Simulate the macOS lock without requiring Windows symlink privileges.
        with patch.object(Path, "is_symlink", lambda p: p == lock), patch(
            "chat_remover.util.os.readlink", return_value=f"{socket.gethostname()}-{os.getpid()}"
        ):
            self.assertTrue(self.fix.snapshot()["app_running"]["running"])

    def test_plan_validation_rejects_outside_paths(self):
        bad = {
            "roots": [str(self.fix.codex), str(self.fix.support)],
            "actions": [{"op": "delete_path", "path": "/etc/passwd"}],
            "app_running": {"running": False},
        }
        with self.assertRaises(PlanValidationError):
            execute_plan(bad)

    # ---- HTTP API ------------------------------------------------------------
    def test_http_api_preview_and_delete(self):
        state = AppState(self.fix.codex, self.fix.support, ttl=0, use_pgrep=False)
        try:
            server = create_server("127.0.0.1", 0, state)
        except PermissionError:
            self.skipTest("本地端口监听在当前沙箱中不可用")
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            def request(path, payload=None, headers=None):
                data = None if payload is None else json.dumps(payload).encode()
                req = urllib.request.Request(base + path, data=data, headers=headers or {})
                if payload is not None:
                    req.add_header("Content-Type", "application/json")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode())

            status, snap = request("/api/all")
            self.assertEqual(status, 200)
            self.assertEqual(snap["totals"]["thread_count"], 3)

            status, page = None, None
            with urllib.request.urlopen(base + "/", timeout=5) as resp:
                status = resp.status
                page = resp.read().decode()
            self.assertEqual(status, 200)
            self.assertIn("本地会话清理", page)

            # Windows separators and drive letters must not escape web assets.
            for asset_path in (r"/assets/..\util.py", r"/assets/C:\Windows\win.ini"):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    request(asset_path)
                self.assertEqual(caught.exception.code, 404)
                caught.exception.close()

            status, preview = request("/api/preview", {"kind": "threads", "ids": [A]})
            self.assertEqual(status, 200)
            self.assertEqual(preview["plan"]["kind"], "threads")
            self.assertGreater(preview["plan"]["totals"]["rows"], 0)

            status, dir_preview = request(
                "/api/preview", {"kind": "directories", "ids": ["/tmp/empty-project"]}
            )
            self.assertEqual(status, 200)
            self.assertEqual(dir_preview["plan"]["affected_thread_ids"], [C])
            self.assertIn("projects", self._plan_tables(dir_preview["plan"]))

            status, orphan_preview = request(
                "/api/preview",
                {
                    "kind": "orphans",
                    "groups": {"empty_projects": [PROJECT_EMPTY]},
                    "options": {"include_directory_threads": True},
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(orphan_preview["plan"]["affected_thread_ids"], [C])

            # missing confirmation
            try:
                request("/api/delete", {"kind": "threads", "ids": [A]})
                self.fail("expected 400")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 400)
                exc.close()

            status, result = request(
                "/api/delete", {"kind": "threads", "ids": [A], "confirm": "DELETE"}
            )
            self.assertEqual(status, 200)
            self.assertTrue(result["ok"], result)
            self.assertTrue(result["verification"]["clean"], result["verification"])
            self.assertEqual(result["overview"]["totals"]["thread_count"], 2)

            status, snap = request("/api/all")
            self.assertEqual(snap["totals"]["thread_count"], 2)

            # Host header check (DNS rebinding protection)
            req = urllib.request.Request(base + "/api/all", headers={"Host": "evil.example"})
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("expected 403")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 403)
                exc.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
