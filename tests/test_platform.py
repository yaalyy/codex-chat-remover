"""Platform regressions using temporary data, never the user's app data."""

from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from chat_remover.__main__ import main
from chat_remover.executor import AppRunningError, execute_plan
from chat_remover.planner import build_plan
from chat_remover.util import (
    _windows_processes,
    connect_ro,
    detect_app_running,
    ensure_within,
    normalize_dir,
    pid_alive,
    resolve_roots,
    sqlite_uri,
)
from tests.test_remover import A, B, CATALOG_ORPHAN, PROJECT_ACTIVE, Fixture


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_windows_default_roots_and_store_redirection(self):
        roaming = self.root / "Roaming"
        local = self.root / "Local"
        with patch("chat_remover.util.sys.platform", "win32"), patch.object(
            Path, "home", return_value=self.root
        ), patch.dict(os.environ, {"APPDATA": str(roaming), "LOCALAPPDATA": str(local)}, clear=True):
            codex, support = resolve_roots()
            self.assertEqual(codex, self.root / ".codex")
            self.assertEqual(support, roaming / "Codex")
            store = local / "Packages" / "OpenAI.Codex_test" / "LocalCache" / "Roaming" / "Codex"
            store.mkdir(parents=True)
            self.assertEqual(resolve_roots()[1], store)
            (roaming / "Codex").mkdir(parents=True)
            self.assertEqual(resolve_roots()[1], roaming / "Codex")

    def test_windows_missing_appdata_environment(self):
        with patch("chat_remover.util.sys.platform", "win32"), patch.object(
            Path, "home", return_value=self.root
        ), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_roots()[1], self.root / "AppData" / "Roaming" / "Codex")

    def test_macos_default_is_preserved(self):
        with patch("chat_remover.util.sys.platform", "darwin"), patch.object(
            Path, "home", return_value=self.root
        ), patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_roots()[1], self.root / "Library" / "Application Support" / "Codex")

    def test_root_overrides_take_precedence(self):
        env_codex, env_support = self.root / "env-codex", self.root / "env-support"
        with patch.dict(os.environ, {"CODEX_HOME": str(env_codex), "CODEX_SUPPORT_DIR": str(env_support)}):
            self.assertEqual(resolve_roots(), (env_codex, env_support))
            cli_codex, cli_support = self.root / "cli-codex", self.root / "cli-support"
            self.assertEqual(resolve_roots(str(cli_codex), str(cli_support)), (cli_codex, cli_support))

    def test_windows_directory_aliases(self):
        for value in ("C:/Work/Alpha/", r"c:\work\alpha", r"\\?\C:\WORK\Alpha", r"C:\Work\temp\..\Alpha"):
            with self.subTest(value=value):
                self.assertEqual(normalize_dir(value), r"c:\work\alpha")
        for value in (r"\\SERVER\Share\Project", "//server/share/PROJECT/", r"\\?\UNC\server\share\Project"):
            with self.subTest(value=value):
                self.assertEqual(normalize_dir(value), r"\\server\share\project")
        self.assertNotEqual(normalize_dir("C:/Work/Alpha"), normalize_dir("D:/Work/Alpha"))
        self.assertEqual(normalize_dir("/tmp/Alpha/../Beta/"), "/tmp/Beta")
        self.assertNotEqual(normalize_dir("/tmp/Alpha"), normalize_dir("/tmp/alpha"))

    def test_sqlite_uri_reserved_characters_and_readonly(self):
        db = self.root / "数据 #100%.sqlite"
        with closing(sqlite3.connect(str(db))) as con:
            con.execute("CREATE TABLE sample (id INTEGER)")
            con.commit()
        uri = sqlite_uri(db)
        self.assertTrue(uri.startswith("file:"))
        self.assertIn("%23", uri)
        self.assertIn("%25", uri)
        self.assertIn("?mode=ro", uri)
        with closing(connect_ro(db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 0)
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("INSERT INTO sample VALUES (1)")

    def test_windows_process_detection_and_deletion_guard(self):
        for name in ("Codex.exe", "ChatGPT.exe", "CODEX.EXE"):
            with self.subTest(name=name), patch("chat_remover.util.sys.platform", "win32"), patch(
                "chat_remover.util._windows_processes", return_value=[(name, 123)]
            ):
                status = detect_app_running(self.root, use_pgrep=True)
                self.assertTrue(status["running"])
                self.assertIn("123", status["detail"])
                with self.assertRaises(AppRunningError):
                    execute_plan({"actions": []}, app_running=status)

    def test_windows_process_absent_and_check_disabled(self):
        with patch("chat_remover.util.sys.platform", "win32"), patch(
            "chat_remover.util._windows_processes", return_value=[("python.exe", 123)]
        ) as run:
            self.assertFalse(detect_app_running(self.root, use_pgrep=True)["running"])
            run.reset_mock()
            self.assertFalse(detect_app_running(self.root, use_pgrep=False)["running"])
            run.assert_not_called()

    def test_windows_process_check_failure_blocks_deletion(self):
        for failure in (PermissionError(), OSError("process snapshot failed")):
            with self.subTest(failure=failure), patch("chat_remover.util.sys.platform", "win32"), patch(
                "chat_remover.util._windows_processes", side_effect=failure
            ):
                self.assertTrue(detect_app_running(self.root, use_pgrep=True)["running"])

    @unittest.skipUnless(sys.platform == "win32", "Windows process API")
    def test_windows_native_process_enumeration(self):
        processes = dict((pid, name) for name, pid in _windows_processes())
        self.assertIn(os.getpid(), processes)
        self.assertTrue(processes[os.getpid()].lower().endswith(".exe"))

    @unittest.skipUnless(sys.platform == "win32", "Windows process API")
    def test_windows_pid_query_never_sends_signals(self):
        with patch("chat_remover.util.os.kill", side_effect=AssertionError("must not signal")):
            self.assertTrue(pid_alive(os.getpid()))
            self.assertFalse(pid_alive(0))
            self.assertFalse(pid_alive(-1))

    def test_delete_path_boundaries(self):
        inside = self.root / "data"
        inside.mkdir()
        self.assertTrue(ensure_within(inside / "file", [inside]))
        self.assertFalse(ensure_within(inside, [inside]))
        self.assertFalse(ensure_within(self.root / "data-other" / "file", [inside]))
        self.assertFalse(ensure_within(inside / ".." / "outside", [inside]))
        if sys.platform == "win32":
            self.assertTrue(ensure_within(str(inside / "file").upper(), [inside]))
            other_drive = "Z" if inside.drive[0].upper() != "Z" else "Y"
            self.assertFalse(ensure_within(other_drive + ":/outside", [inside]))

    def test_windows_project_directory_delete(self):
        fix = Fixture(self.root)
        with closing(sqlite3.connect(str(fix.state_db))) as con:
            con.execute("UPDATE threads SET cwd=? WHERE id=?", (r"\\?\C:\Work\Alpha", A))
            con.execute("UPDATE project_roots SET path=? WHERE project_id=? AND position=0", ("c:/WORK/alpha/", PROJECT_ACTIVE))
            con.commit()
        with closing(sqlite3.connect(str(fix.codex / "sqlite" / "codex.db"))) as con:
            con.execute("UPDATE local_thread_catalog SET cwd=? WHERE thread_id IN (?, ?)", (r"C:\work\ALPHA", A, CATALOG_ORPHAN))
            con.commit()
        fix.file_orphan.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": "C:/work/alpha"}}) + "\n", encoding="utf-8")
        snap = fix.snapshot()
        directory = snap["_directories_by_key"][r"c:\work\alpha"]
        self.assertEqual(directory["thread_count"], 1)
        self.assertEqual(directory["orphan_session_files"], 1)
        self.assertEqual(directory["orphan_catalog_rows"], 1)
        self.assertEqual(directory["project_refs"][0]["id"], PROJECT_ACTIVE)
        plan = build_plan(snap, "directories", ids=["C:/WORK/Alpha/"])
        self.assertEqual(plan["affected_thread_ids"], [A])
        result = execute_plan(plan)
        self.assertTrue(result["ok"], result)
        self.assertFalse(fix.file_a.exists())
        self.assertFalse(fix.file_orphan.exists())
        self.assertTrue(fix.file_b.exists())
        self.assertEqual(fix.count(fix.state_db, "threads", "id", B), 1)

    def test_cli_scan_with_explicit_directories(self):
        fix = Fixture(self.root)
        output = io.StringIO()
        with patch("sys.stdout", output):
            result = main(["--scan", "--codex-home", str(fix.codex), "--support-dir", str(fix.support)])
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output.getvalue())["totals"]["thread_count"], 3)


if __name__ == "__main__":
    unittest.main()
