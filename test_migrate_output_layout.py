import argparse
import errno
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import archive_montage as am
import migrate_output_layout as migration


class OutputMigrationTests(unittest.TestCase):
    def seed(self, conn, root, old):
        am.init_db(conn)
        conn.execute(
            "INSERT INTO scans (id, scan_started_utc, root_path, scanner_version) VALUES (?, ?, ?, ?)",
            ("scan", am.utc_now_iso(), str(root), "test"),
        )
        sheets = old / "nested" / "folder" / "montages"
        archives = old / "nested" / "folder" / "archives"
        sheets.mkdir(parents=True)
        archives.mkdir(parents=True)
        sheet = sheets / "contact-001.jpg"
        archive = archives / "clip.mp4.tar"
        sheet.write_bytes(b"sheet data")
        archive.write_bytes(b"archive data")
        (sheets / "empty-child").mkdir()
        (old / "keep.txt").write_text("unrelated")
        file_id = am.db_insert_row(conn, "files", {
            "scan_id": "scan", "full_path": str(sheet), "name": sheet.name,
            "scan_time_utc": am.utc_now_iso(),
        })
        conn.execute("INSERT INTO media_metadata (file_id, ffprobe_json) VALUES (?, ?)",
                     (file_id, json.dumps({"format": {"filename": str(sheet)}})))
        am.insert_generated_artifact(
            conn, "scan", file_id, "video_montage", sheets / "contact-%03d.jpg",
            {"output_files": [str(sheet)], "commands": [["magick", str(sheet)]], "cwd": str(sheets)},
            subprocess.CompletedProcess([], 0, "", ""),
        )
        am.insert_generated_artifact(
            conn, "scan", None, "video_archive", archive,
            {"steps": [{"command": ["7z", str(archive)], "cwd": str(root)}]},
            subprocess.CompletedProcess([], 0, "", ""),
        )
        conn.commit()
        return sheet, archive

    def test_moves_nested_outputs_and_updates_database_and_json(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "legacy-output"
            sheet, archive = self.seed(conn, root, old)
            migration.migrate(conn, old, root)
            new_sheet = root / "montages" / "nested" / "folder" / sheet.name
            new_archive = root / "archive" / "nested" / "folder" / archive.name
            self.assertEqual(new_sheet.read_bytes(), b"sheet data")
            self.assertEqual(new_archive.read_bytes(), b"archive data")
            self.assertTrue((new_sheet.parent / "empty-child").is_dir())
            self.assertFalse((old / "nested").exists())
            self.assertTrue((old / "keep.txt").exists())
            row = conn.execute("SELECT full_path, relative_path, parent_path, casefold_path FROM files").fetchone()
            self.assertEqual(row, (str(new_sheet), str(new_sheet.relative_to(root)),
                                   str(new_sheet.parent), str(new_sheet).casefold()))
            pattern, command = conn.execute("SELECT artifact_path, command FROM generated_artifacts ORDER BY id").fetchone()
            self.assertEqual(pattern, str(new_sheet.parent / "contact-%03d.jpg"))
            self.assertEqual(json.loads(command)["output_files"], [str(new_sheet)])
            self.assertEqual(json.loads(command)["commands"], [["magick", str(new_sheet)]])
            self.assertEqual(json.loads(command)["cwd"], str(new_sheet.parent))
            probe = conn.execute("SELECT ffprobe_json FROM media_metadata").fetchone()[0]
            self.assertEqual(json.loads(probe)["format"]["filename"], str(new_sheet))
            self.assertEqual(conn.execute("SELECT root_path FROM scans").fetchone()[0], str(root))

    def test_default_cli_paths_and_empty_source_removal(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            db = root / "archive_inventory.sqlite"
            old = root / "Montages"
            with closing(sqlite3.connect(db)) as conn:
                self.seed(conn, root, old)
            (old / "keep.txt").unlink()
            self.assertEqual(migration.main(["--root", str(root), "--database-backend", "sqlite"]), 0)
            self.assertTrue((root / "archive" / "nested" / "folder" / "clip.mp4.tar").is_file())
            self.assertTrue((root / "montages" / "nested" / "folder" / "contact-001.jpg").is_file())
            self.assertFalse((old / "nested" / "folder" / "archives").exists())
            self.assertFalse((old / "nested" / "folder" / "montages").exists())
            # On Windows, Montages and montages refer to the same directory.
            if am.os.name != "nt":
                self.assertFalse(old.exists())

    def test_dry_run_changes_neither_files_nor_database(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "old"
            sheet, archive = self.seed(conn, root, old)
            before = list(conn.iterdump())
            migration.migrate(conn, old, root, dry_run=True)
            self.assertEqual(list(conn.iterdump()), before)
            self.assertTrue(sheet.exists() and archive.exists())
            self.assertFalse((root / "archive").exists())

    def test_empty_groups_remain_as_destination_folders(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "Montages"
            (old / "root" / "montages" / "empty-child").mkdir(parents=True)
            am.init_db(conn)
            migration.migrate(conn, old, root)
            self.assertTrue((root / "montages" / "root" / "empty-child").is_dir())
            self.assertFalse((old / "root" / "montages").exists())

    def test_collision_is_detected_before_any_move(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "old"
            sheet, archive = self.seed(conn, root, old)
            target = root / "archive" / "nested" / "folder" / archive.name
            target.parent.mkdir(parents=True)
            target.write_bytes(b"existing data")
            with self.assertRaises(FileExistsError):
                migration.migrate(conn, old, root)
            self.assertEqual(target.read_bytes(), b"existing data")
            self.assertTrue(sheet.exists() and archive.exists())
            self.assertFalse((root / "montages").exists())

    def test_database_failure_restores_files_and_rolls_back_updates(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "old"
            sheet, archive = self.seed(conn, root, old)
            before = list(conn.iterdump())
            real_execute = am.db_execute

            def execute(connection, sql, params=None):
                if sql.startswith("UPDATE files"):
                    raise sqlite3.OperationalError("injected failure")
                return real_execute(connection, sql, params)

            with patch.object(am, "db_execute", side_effect=execute), self.assertRaisesRegex(sqlite3.OperationalError, "injected"):
                migration.migrate(conn, old, root)
            self.assertEqual(list(conn.iterdump()), before)
            self.assertEqual(sheet.read_bytes(), b"sheet data")
            self.assertEqual(archive.read_bytes(), b"archive data")
            self.assertFalse((root / "montages").exists())
            self.assertFalse((root / "archive").exists())

    def test_move_failure_restores_previously_moved_files(self):
        with tempfile.TemporaryDirectory() as td, closing(sqlite3.connect(":memory:")) as conn, redirect_stdout(io.StringIO()):
            root = am.safe_resolve_path(Path(td))
            old = root / "old"
            sheet, archive = self.seed(conn, root, old)
            real_move = migration.move_file
            calls = 0

            def move(source, destination):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("injected move failure")
                real_move(source, destination)

            with patch.object(migration, "move_file", side_effect=move), self.assertRaisesRegex(OSError, "injected"):
                migration.migrate(conn, old, root)
            self.assertTrue(sheet.exists() and archive.exists())
            self.assertEqual(conn.execute("SELECT full_path FROM files").fetchone()[0], str(sheet))

    def test_database_connection_failure_does_not_fall_back(self):
        args = argparse.Namespace(database_backend="auto", env_file=None, db=None)
        with patch.object(am, "mariadb_config_from_env", return_value=(object(), None, "")), \
                patch.object(am, "connect_mariadb", side_effect=RuntimeError("offline")), \
                patch.object(migration.sqlite3, "connect") as sqlite_connect:
            with self.assertRaisesRegex(RuntimeError, "offline"):
                migration.open_database(args, Path("."))
            sqlite_connect.assert_not_called()

    def test_cross_volume_move_preserves_contents(self):
        with tempfile.TemporaryDirectory() as td:
            source, destination = Path(td) / "source", Path(td) / "destination"
            source.write_bytes(b"complete archive contents")
            with patch.object(migration.os, "rename", side_effect=OSError(errno.EXDEV, "cross-volume")):
                migration.move_file(source, destination)
            self.assertFalse(source.exists())
            self.assertEqual(destination.read_bytes(), b"complete archive contents")

    def test_failed_cross_volume_copy_keeps_source_and_removes_partial_destination(self):
        with tempfile.TemporaryDirectory() as td:
            source, destination = Path(td) / "source", Path(td) / "destination"
            source.write_bytes(b"original contents")
            with patch.object(migration.os, "rename", side_effect=OSError(errno.EXDEV, "cross-volume")), \
                    patch.object(migration.shutil, "copyfileobj", side_effect=OSError("disk full")), \
                    self.assertRaisesRegex(OSError, "disk full"):
                migration.move_file(source, destination)
            self.assertEqual(source.read_bytes(), b"original contents")
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
