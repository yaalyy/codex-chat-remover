"""Low-level helpers: roots, sqlite, atomic file IO, process detection."""

from __future__ import annotations

import json
import ntpath
import os
import posixpath
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


def _default_support_dir(home: Path) -> Path:
    if sys.platform != "win32":
        return home / "Library" / "Application Support" / "Codex"

    roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    candidates = [roaming / "Codex"]
    # Store/MSIX installations may redirect Electron's roaming app data.
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    packages = local / "Packages"
    try:
        candidates.extend(
            package / "LocalCache" / "Roaming" / "Codex"
            for package in sorted(packages.glob("OpenAI.Codex_*"))
        )
    except OSError:
        pass
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def resolve_roots(
    codex_home: Optional[str] = None, support_dir: Optional[str] = None
) -> Tuple[Path, Path]:
    home = Path.home()
    if codex_home:
        codex = Path(os.path.expanduser(str(codex_home)))
    elif os.environ.get("CODEX_HOME"):
        codex = Path(os.path.expanduser(os.environ["CODEX_HOME"]))
    else:
        codex = home / ".codex"

    if support_dir:
        support = Path(os.path.expanduser(str(support_dir)))
    elif os.environ.get("CODEX_SUPPORT_DIR"):
        support = Path(os.path.expanduser(os.environ["CODEX_SUPPORT_DIR"]))
    else:
        support = _default_support_dir(home)
    return codex.resolve(), support.resolve()


def sqlite_uri(path: Path, mode: str = "ro", immutable: bool = False) -> str:
    # as_uri handles drive letters, UNC paths and reserved URI characters.
    uri = f"{Path(path).resolve().as_uri()}?mode={mode}"
    if immutable:
        uri += "&immutable=1"
    return uri


def connect_ro(path: Path) -> sqlite3.Connection:
    """Open a SQLite DB read-only, falling back to immutable mode if needed."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(str(p))
    last_err: Optional[BaseException] = None
    for immutable in (False, True):
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(
                sqlite_uri(p, "ro", immutable), uri=True, timeout=1.5
            )
            con.execute("PRAGMA busy_timeout=1500")
            # Force a read so malformed / unreadable DBs fail here.
            con.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            return con
        except sqlite3.DatabaseError as exc:  # pragma: no cover - depends on FS state
            last_err = exc
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
    assert last_err is not None
    raise last_err


def connect_rw(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=8.0)
    con.execute("PRAGMA busy_timeout=8000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def _qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def table_exists(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def table_columns(con: sqlite3.Connection, table: str) -> List[str]:
    if not table_exists(con, table):
        return []
    return [r[1] for r in con.execute(f"PRAGMA table_info({_qident(table)})")]


def has_column(con: sqlite3.Connection, table: str, column: str) -> bool:
    return column in table_columns(con, table)


def table_rows(
    con: sqlite3.Connection, table: str, wanted: Sequence[str]
) -> List[Dict[str, Any]]:
    """SELECT the wanted columns (that actually exist) from a table."""
    cols = set(table_columns(con, table))
    sel = [c for c in wanted if c in cols]
    if not sel:
        return []
    q = ", ".join(_qident(c) for c in sel)
    try:
        cur = con.execute(f"SELECT {q} FROM {_qident(table)}")
        return [dict(zip(sel, row)) for row in cur.fetchall()]
    except sqlite3.Error:
        return []


def walk_size(path: Path) -> Tuple[int, int]:
    """Return (total_bytes, file_count) without following symlinks."""
    p = Path(path)
    if p.is_symlink():
        return 0, 0
    try:
        if p.is_file():
            return p.stat().st_size, 1
    except OSError:
        return 0, 0
    if not p.is_dir():
        return 0, 0
    total = 0
    files = 0
    for root, dirs, names in os.walk(p, followlinks=False):
        dirs[:] = [
            d for d in dirs if not (Path(root) / d).is_symlink()
        ]
        for name in names:
            fp = os.path.join(root, name)
            try:
                if os.path.islink(fp):
                    continue
                st = os.lstat(fp)
                total += st.st_size
                files += 1
            except OSError:
                continue
    return total, files


def human_bytes(n: Any) -> str:
    try:
        value = float(n or 0)
    except (TypeError, ValueError):
        value = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def now_ms() -> int:
    return int(datetime.now().timestamp() * 1000)


def iso_to_ms(value: Any) -> int:
    if not value:
        return 0
    try:
        return int(
            datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
            * 1000
        )
    except (ValueError, OSError, OverflowError):
        return 0


def load_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def atomic_write_bytes(path: Path, data: bytes, mode: Optional[int] = None) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is None and path.exists():
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                mode = None
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def ensure_within(path: Any, roots: Iterable[Any]) -> bool:
    try:
        target = Path(path).resolve()
    except OSError:
        return False
    for root in roots:
        try:
            base = Path(root).resolve()
        except OSError:
            continue
        if target == base:
            return False
        if base in target.parents:
            return True
    return False


def normalize_dir(value: Any) -> str:
    """Normalize a working directory path so equal directories group together."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        text = os.path.expanduser(text)
        # Keep POSIX paths (including WSL project paths) distinct on Windows.
        # Windows paths compare without case and separator differences.
        if ntpath.splitdrive(text)[0] or "\\" in text:
            text = text.replace("/", "\\")
            if text.lower().startswith("\\\\?\\unc\\"):
                text = "\\\\" + text[8:]
            elif text.startswith("\\\\?\\"):
                text = text[4:]
            return ntpath.normcase(ntpath.normpath(text))
        return posixpath.normpath(text)
    except (OSError, ValueError):
        return text


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) terminates processes on Windows. Query a handle instead.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no PID
        try:
            return kernel32.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0: exited
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _windows_processes() -> List[Tuple[str, int]]:
    """Enumerate process names with Toolhelp; no WMI or shell commands needed."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for name in ("Process32FirstW", "Process32NextW"):
        function = getattr(kernel32, name)
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        function.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        processes = []
        while found:
            processes.append((entry.szExeFile, int(entry.th32ProcessID)))
            found = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        error = ctypes.get_last_error()
        if error != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(error)
        return processes
    finally:
        kernel32.CloseHandle(snapshot)


def _detect_windows_app() -> Dict[str, Any]:
    try:
        for name, pid in _windows_processes():
            if name.lower() in {"codex.exe", "chatgpt.exe"}:
                return {
                    "running": True,
                    "detail": f"检测到正在运行的 ChatGPT/Codex（{name}，pid {pid}），请先完全退出应用及同名命令行进程。",
                }
    except OSError:
        # A failed check must not allow deletion while the app may be writing.
        return {
            "running": True,
            "detail": "无法检查 Windows 应用进程，已暂停删除。请检查系统进程查询权限后重新扫描。",
        }
    return {"running": False, "detail": "未检测到运行中的 ChatGPT/Codex。"}


def detect_app_running(
    support_dir: Path, use_pgrep: bool = False
) -> Dict[str, Any]:
    """Check SingletonLock and optionally the platform's process list.

    use_pgrep is the legacy name of the cross-platform process-check switch.
    """
    if use_pgrep and sys.platform == "win32":
        return _detect_windows_app()
    lock = Path(support_dir) / "SingletonLock"
    if lock.is_symlink():
        try:
            target = os.readlink(lock)
            m = re.search(r"-(\d+)$", target)
            if m and pid_alive(int(m.group(1))):
                return {
                    "running": True,
                    "detail": f"检测到正在运行的 ChatGPT/Codex（pid {m.group(1)}），请先完全退出应用。",
                }
        except OSError:
            pass
    if use_pgrep:
        patterns = (
            "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT",
            "com.openai.codex",
        )
        for pattern in patterns:
            try:
                proc = subprocess.run(
                    ["pgrep", "-f", pattern],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=1.0,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    return {
                        "running": True,
                        "detail": "检测到正在运行的 ChatGPT/Codex，请先完全退出应用。",
                    }
            except (OSError, subprocess.SubprocessError):
                break
    return {"running": False, "detail": "未检测到运行中的 ChatGPT/Codex。"}
