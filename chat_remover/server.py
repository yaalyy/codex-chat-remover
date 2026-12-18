"""Local HTTP server (127.0.0.1 only) for the web UI and JSON API."""

from __future__ import annotations

import json
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from . import __version__
from . import constants as C
from .discover import SnapshotBuilder, public_snapshot
from .executor import (
    AppRunningError,
    PlanValidationError,
    execute_plan,
    verify_after,
)
from .planner import build_plan

WEB_DIR = Path(__file__).resolve().parent / "web"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
}


class AppState:
    def __init__(
        self,
        codex_home: Path,
        support_dir: Path,
        ttl: float = 2.0,
        use_pgrep: bool = True,
    ) -> None:
        self.codex_home = Path(codex_home)
        self.support_dir = Path(support_dir)
        self.ttl = ttl
        self.use_pgrep = use_pgrep
        self._lock = threading.Lock()
        self._snapshot: Optional[Dict[str, Any]] = None
        self._snapshot_at = 0.0

    def get_snapshot(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            fresh = (
                self._snapshot is not None
                and (time.time() - self._snapshot_at) <= self.ttl
            )
            if force or not fresh:
                builder = SnapshotBuilder(
                    self.codex_home, self.support_dir, use_pgrep=self.use_pgrep
                )
                self._snapshot = builder.build()
                self._snapshot_at = time.time()
            return self._snapshot

    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None
            self._snapshot_at = 0.0


def _overview(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    groups = snapshot.get("orphans", {}).get("groups", [])
    return {
        "generated_at_ms": snapshot["generated_at_ms"],
        "roots": snapshot["roots"],
        "app_running": snapshot["app_running"],
        "totals": snapshot["totals"],
        "orphans": {
            "deletable_items": snapshot["orphans"]["deletable_items"],
            "deletable_bytes": snapshot["orphans"]["deletable_bytes"],
            "groups": [
                {
                    "key": g["key"],
                    "label": g["label"],
                    "count": g["count"],
                    "bytes": g["bytes"],
                    "deletable": g["deletable"],
                }
                for g in groups
            ],
        },
    }


def _filter_threads(
    snapshot: Dict[str, Any],
    q: str,
    filter_key: str,
    sort_key: str,
    order: str,
) -> List[Dict[str, Any]]:
    q = (q or "").strip().lower()
    filter_key = (filter_key or "all").strip().lower()
    sort_key = (sort_key or "updated").strip().lower()
    order = (order or "desc").strip().lower()

    out: List[Dict[str, Any]] = []
    for t in snapshot.get("threads", []):
        if filter_key == "archived" and not t.get("archived"):
            continue
        if filter_key == "active" and t.get("archived"):
            continue
        if filter_key == "project" and not t.get("project_id"):
            continue
        if filter_key == "no_project" and t.get("project_id"):
            continue
        if filter_key == "missing" and t.get("rollout_exists") is not False:
            continue
        if q:
            hay = " ".join(
                str(x or "")
                for x in (
                    t.get("title"),
                    t.get("preview"),
                    t.get("cwd"),
                    t.get("id"),
                    t.get("project_name"),
                )
            ).lower()
            if q not in hay:
                continue
        out.append(t)

    if sort_key == "size":
        key = lambda t: t.get("breakdown", {}).get("total_bytes", 0)
    elif sort_key == "created":
        key = lambda t: t.get("created_at_ms", 0)
    elif sort_key == "title":
        key = lambda t: t.get("title", "").lower()
    else:
        key = lambda t: (t.get("updated_at_ms", 0), t.get("id", ""))
    out.sort(key=key, reverse=(order != "asc"))
    return [public_snapshot(t) for t in out]


def _sanitize_options(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    keys = (
        "include_logs",
        "include_memories",
        "include_artifacts",
        "cascade_threads",
        "include_directory_threads",
        "delete_projects",
    )
    out: Dict[str, Any] = {k: bool(raw.get(k)) for k in keys if k in raw}
    project_ids = raw.get("project_ids")
    if isinstance(project_ids, list):
        clean = [str(x) for x in project_ids if str(x or "").strip()]
        if clean:
            out["project_ids"] = clean
    return out


class RemoverHandler(BaseHTTPRequestHandler):
    server_version = f"ChatRemover/{__version__}"
    app_state: Optional[AppState] = None

    # ---- plumbing -----------------------------------------------------------
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        if host.startswith("["):
            name = host.split("]")[0] + "]"
        else:
            name = host.split(":")[0]
        return name in {"127.0.0.1", "localhost", "[::1]", "::1"}

    def _send(
        self, status: int, data: bytes, content_type: str, extra: Optional[Dict[str, str]] = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, obj: Any, status: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(status, data, "application/json; charset=utf-8")

    def _serve_file(self, path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._json({"error": "not_found"}, 404)
            return
        ctype = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        self._send(200, data, ctype)

    def _read_json(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("无效的 Content-Length。")
        if length <= 0:
            raise ValueError("请求体不能为空。")
        if length > 2_000_000:
            raise ValueError("请求体过大。")
        ctype = self.headers.get("Content-Type") or ""
        if "application/json" not in ctype.lower():
            raise ValueError("Content-Type 必须是 application/json。")
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("请求体不是有效的 JSON。")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        return data

    # ---- GET ----------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._json({"error": "forbidden_host"}, 403)
            return
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            state = self.app_state
            assert state is not None

            if path == "/":
                self._serve_file(WEB_DIR / "index.html")
                return
            if path.startswith("/assets/"):
                name = path[len("/assets/") :]
                if not name or any(c in name for c in ("/", "\\", ":")) or name.startswith("."):
                    self._json({"error": "not_found"}, 404)
                    return
                self._serve_file(WEB_DIR / name)
                return
            if path == "/api/health":
                self._json({"ok": True, "version": __version__})
                return
            if path == "/api/all":
                qs = parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                self._json(public_snapshot(state.get_snapshot(force=force)))
                return
            if path == "/api/overview":
                qs = parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0] == "1"
                self._json(_overview(state.get_snapshot(force=force)))
                return
            if path == "/api/threads":
                qs = parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                filter_key = (qs.get("filter") or ["all"])[0]
                sort_key = (qs.get("sort") or ["updated"])[0]
                order = (qs.get("order") or ["desc"])[0]
                snapshot = state.get_snapshot()
                threads = _filter_threads(
                    snapshot, q, filter_key, sort_key, order
                )
                self._json(
                    {
                        "generated_at_ms": snapshot["generated_at_ms"],
                        "total": len(snapshot["threads"]),
                        "filtered": len(threads),
                        "threads": threads,
                    }
                )
                return
            if path == "/api/projects":
                snapshot = state.get_snapshot()
                self._json(
                    {
                        "generated_at_ms": snapshot["generated_at_ms"],
                        "projects": public_snapshot(snapshot["projects"]),
                    }
                )
                return
            if path == "/api/orphans":
                snapshot = state.get_snapshot()
                self._json(
                    {
                        "generated_at_ms": snapshot["generated_at_ms"],
                        "orphans": public_snapshot(snapshot["orphans"]),
                    }
                )
                return
            if path.startswith("/api/thread/"):
                tid = path[len("/api/thread/") :]
                snapshot = state.get_snapshot()
                thread = snapshot.get("_threads_by_id", {}).get(tid)
                if thread is None:
                    self._json({"error": "not_found"}, 404)
                    return
                self._json(public_snapshot(thread))
                return
            self._json({"error": "not_found"}, 404)
        except Exception as exc:  # pragma: no cover - defensive
            traceback.print_exc()
            self._json({"error": "internal_error", "message": str(exc)}, 500)

    # ---- POST ---------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            self._json({"error": "forbidden_host"}, 403)
            return
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            state = self.app_state
            assert state is not None
            if path not in ("/api/preview", "/api/delete"):
                self._json({"error": "not_found"}, 404)
                return
            body = self._read_json()
            execute = path == "/api/delete"
            kind = str(body.get("kind") or "")
            ids = body.get("ids") or []
            groups = body.get("groups") or {}
            options = _sanitize_options(body.get("options"))

            snapshot = state.get_snapshot(force=execute)
            plan = build_plan(
                snapshot, kind, ids=ids, groups=groups, options=options
            )

            if not execute:
                self._json(
                    {
                        "plan": plan,
                        "app_running": snapshot["app_running"],
                    }
                )
                return

            if body.get("confirm") != C.EXPECTED_CONFIRM:
                self._json(
                    {
                        "error": "confirm_required",
                        "message": f"请输入 {C.EXPECTED_CONFIRM} 确认删除。",
                    },
                    400,
                )
                return
            if snapshot["app_running"].get("running"):
                self._json(
                    {
                        "error": "app_running",
                        "message": snapshot["app_running"].get("detail"),
                        "app_running": snapshot["app_running"],
                    },
                    409,
                )
                return

            result = execute_plan(plan, app_running=snapshot["app_running"])
            state.invalidate()
            snapshot_after = state.get_snapshot(force=True)
            if kind in ("threads", "projects"):
                result["verification"] = verify_after(plan, snapshot_after)
            result["overview"] = _overview(snapshot_after)
            self._json(result, 200 if result.get("ok") else 500)
        except ValueError as exc:
            self._json({"error": "bad_request", "message": str(exc)}, 400)
        except AppRunningError as exc:
            self._json({"error": "app_running", "message": exc.detail}, 409)
        except PlanValidationError as exc:
            self._json(
                {"error": "invalid_plan", "message": str(exc)}, 400
            )
        except Exception as exc:  # pragma: no cover - defensive
            traceback.print_exc()
            self._json({"error": "internal_error", "message": str(exc)}, 500)


def create_server(
    host: str, port: int, state: AppState
) -> ThreadingHTTPServer:
    class Handler(RemoverHandler):
        app_state = state

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
