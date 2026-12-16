"""Shared constants and path/name parsers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Tuple

EXPECTED_CONFIRM = "DELETE"

UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
UUID_RE = re.compile(UUID_PATTERN)
UUID_FIND_RE = re.compile(r"(" + UUID_PATTERN + r")")

# rollout-2026-12-16T19-18-40-<owner>[_<segment>].jsonl[.zst]
ROLLOUT_FILENAME_RE = re.compile(
    r"^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-("
    + UUID_PATTERN
    + r")(?:_("
    + UUID_PATTERN
    + r"))?\.jsonl(?:\.zst)?$"
)

STATE_DB = "state_5.sqlite"
HISTORY_DB = "thread_history_1.sqlite"
TURN_DB = "turn_metadata_1.sqlite"
GOALS_DB = "goals_1.sqlite"
QUEUE_DB = "queue_1.sqlite"
MEMORIES_DB = "memories_1.sqlite"
LOGS_DB = "logs_2.sqlite"
CATALOG_DB = Path("sqlite") / "codex.db"

SESSION_INDEX = "session_index.jsonl"


def parse_rollout_name(name: str) -> Optional[Tuple[str, Optional[str]]]:
    """Return (owner_thread_id, segment_id_or_none) for a rollout filename."""
    m = ROLLOUT_FILENAME_RE.match(name)
    if not m:
        return None
    return m.group(1), m.group(2)


def parse_rollout_path(path: str) -> Optional[Tuple[str, Optional[str]]]:
    return parse_rollout_name(Path(path).name)
