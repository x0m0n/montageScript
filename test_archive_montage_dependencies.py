import io
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import archive_montage as am


class ScanDependencyTests(unittest.TestCase):
    def options(self, root, *flags):
        args = am.build_parser().parse_args(["--root", str(root), *flags])
        return am.options_from_args(args, root, root / "inventory.sqlite", root)

    def test_output_trees_and_scan_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            options = self.options(root)
            self.assertEqual(am.artifact_dir_for(root / "one" / "two", root, root),
                             root / "montages" / "one" / "two")
            self.assertEqual(am.archive_dir_for(root / "one" / "two", root, root),
                             root / "archive" / "one" / "two")
            self.assertEqual(am.archive_dir_for(root, root, root), root / "archive" / "root")
            self.assertTrue(am.should_include(root / "source.mp4", options))
            for folder in ("archive", "montages"):
                self.assertFalse(am.should_include(root / folder / "child" / "generated.jpg", options))
            options.output_dir = root / "custom-output"
            self.assertFalse(am.should_include(options.output_dir / "generated.jpg", options))
            self.assertTrue(am.should_include(root / "source.mp4", options))

    def test_dependency_checks_follow_enabled_operations(self):
        cases = [
            ("clip.mp4", [], {"ffmpeg", "ffprobe", "magick"}),
            ("photo.jpg", [], {"magick"}),
            ("clip.mp4", ["--no-video-montage", "--no-ffprobe", "--archive-format", "tar"], {"7z"}),
            ("clip.mp4", ["--scan-only"], {"ffprobe"}),
            ("photo.jpg", ["--scan-only", "--no-magick-identify"], set()),
            ("clip.mp4", ["--scan-only", "--no-ffprobe"], set()),
            ("clip.mp4", ["--no-ffprobe"], {"ffmpeg", "ffprobe", "magick"}),
            ("clip.mp4", ["--montage-only", "--no-video-montage"], set()),
            ("notes.txt", [], set()),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, flags, expected in cases:
                with self.subTest(name=name, flags=flags):
                    with patch.object(am, "command_available", return_value=True) as available:
                        am.check_file_dependencies(root / name, self.options(root, *flags))
                    self.assertEqual({call.args[0] for call in available.call_args_list}, expected)

    def test_missing_dependency_cleans_committed_scan_and_preserves_prior_scan(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()):
            root = Path(td)
            db = root / "inventory.sqlite"
            old = root / "old.txt"
            old.write_text("prior scan")
            base = ["--root", str(root), "--db", str(db), "--database-backend", "sqlite", "--no-hash"]
            with patch.object(am, "iter_paths", return_value=iter([old])):
                self.assertEqual(am.main([*base, "--scan-only"]), 0)
            with closing(sqlite3.connect(db)) as conn:
                old_id = conn.execute("SELECT id FROM scans").fetchone()[0]

            first, second, third = [root / name for name in ("first.mp4", "second.mp4", "third.mp4")]
            for video in (first, second, third):
                video.write_bytes(b"video")
            tool_present = True
            processed = []

            def available(command):
                return command != "ffmpeg" or tool_present

            def generate(conn, scan_id, file_id, video, scan_root, options):
                nonlocal tool_present
                processed.append(video)
                am.db_execute(conn, "INSERT INTO media_metadata (file_id) VALUES (?)", (file_id,))
                am.insert_generated_artifact(conn, scan_id, file_id, "video_montage", root / "sheet.jpg",
                                             [], subprocess.CompletedProcess([], 0, "", ""))
                tool_present = False

            errors = io.StringIO()
            with patch.object(am, "iter_paths", return_value=iter([first, second, third])), \
                    patch.object(am, "command_available", side_effect=available), \
                    patch.object(am, "generate_video_montage", side_effect=generate), redirect_stderr(errors):
                result = am.main([*base, "--no-ffprobe", "--no-magick-identify"])
            self.assertEqual(result, 1)
            self.assertEqual(processed, [first])
            self.assertIn("ffmpeg", errors.getvalue())
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT id FROM scans").fetchall(), [(old_id,)])
                self.assertEqual(conn.execute("SELECT name FROM files").fetchall(), [("old.txt",)])
                for table in ("media_metadata", "generated_artifacts"):
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_missing_dependency_on_first_file_leaves_no_scan_rows(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(td)
            video = root / "first.mp4"
            video.write_bytes(b"video")
            with patch.object(am, "command_available", return_value=False), \
                    patch.object(am, "iter_paths", return_value=iter([video])):
                result = am.main(["--root", str(root), "--database-backend", "sqlite"])
            self.assertEqual(result, 1)
            with closing(sqlite3.connect(root / "archive_inventory.sqlite")) as conn:
                for table in ("scans", "files", "media_metadata", "generated_artifacts"):
                    self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_missing_dependency_when_flushing_image_page_cleans_scan(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            root = Path(td)
            image = root / "photo.jpg"
            image.write_bytes(b"image")
            tool_present = True

            def paths(*_):
                nonlocal tool_present
                yield image
                tool_present = False

            with patch.object(am, "iter_paths", side_effect=paths), \
                    patch.object(am, "command_available", side_effect=lambda _: tool_present):
                result = am.main(["--root", str(root), "--database-backend", "sqlite", "--no-magick-identify"])
            self.assertEqual(result, 1)
            with closing(sqlite3.connect(root / "archive_inventory.sqlite")) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
