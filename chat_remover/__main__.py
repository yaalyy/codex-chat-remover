"""CLI entry point: python3 -m chat_remover [serve|--scan]."""

from __future__ import annotations

import argparse
import json
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .discover import SnapshotBuilder, public_snapshot
from .server import AppState, create_server
from .util import human_bytes, resolve_roots


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m chat_remover",
        description="检查并清理 ChatGPT/Codex 桌面版本地会话记录（自用工具）。",
    )
    parser.add_argument(
        "--codex-home",
        default=None,
        help="应用数据目录，默认 ~/.codex（也可用 CODEX_HOME 指定）",
    )
    parser.add_argument(
        "--support-dir",
        default=None,
        help="应用支持目录，Windows 自动查找 %%APPDATA%%/Codex 或 Store 数据目录；macOS 默认 ~/Library/Application Support/Codex（也可用 CODEX_SUPPORT_DIR）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=17777,
        help="本地网页服务起始端口（默认 17777，占用时自动递增）",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="启动后不自动打开浏览器"
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help="只扫描并输出 JSON 快照，不启动服务",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    codex_home, support_dir = resolve_roots(args.codex_home, args.support_dir)

    if not codex_home.is_dir():
        print(f"找不到数据目录：{codex_home}", file=sys.stderr)
        return 2
    if not support_dir.is_dir():
        print(f"找不到应用支持目录：{support_dir}", file=sys.stderr)
        return 2

    if args.scan:
        snapshot = SnapshotBuilder(
            codex_home, support_dir, use_pgrep=False
        ).build()
        try:
            print(
                json.dumps(
                    public_snapshot(snapshot), ensure_ascii=False, indent=2
                )
            )
        except BrokenPipeError:
            # e.g. `--scan | head`; exit quietly.
            try:
                sys.stdout.close()
            except OSError:
                pass
        return 0

    state = AppState(codex_home, support_dir, use_pgrep=True)
    snapshot = state.get_snapshot(force=True)
    totals = snapshot["totals"]

    server = None
    for offset in range(0, 20):
        try:
            server = create_server("127.0.0.1", args.port + offset, state)
            break
        except OSError:
            continue
    if server is None:
        server = create_server("127.0.0.1", 0, state)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"

    print(f"ChatGPT/Codex 本地会话清理工具 v{__version__}")
    print(f"  数据目录 : {codex_home}")
    print(f"  支持目录 : {support_dir}")
    print(
        "  扫描结果 : "
        f"{totals['thread_count']} 个会话 · "
        f"{totals['empty_project_count']} 个空项目 · "
        f"{totals['orphan_items']} 项孤儿残留 ({human_bytes(totals['orphan_bytes'])})"
    )
    print(f"  本地访问 : {url}")
    if snapshot["app_running"].get("running"):
        print("  注意     : ChatGPT/Codex 正在运行，删除前请先完全退出应用。")
    print("按 Ctrl+C 停止服务。")

    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
