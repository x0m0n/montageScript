#!/usr/bin/env python3
"""Move legacy archive_montage output trees and update their inventory paths."""
from __future__ import annotations

import argparse
import errno
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import archive_montage as am


def open_database(args, root: Path):
    """Use existing inventory only; never silently fall back to another backend."""
    if args.database_backend != "sqlite":
        config, env_path, reason = am.mariadb_config_from_env(root, args.env_file)
        if config is not None:
            return am.connect_mariadb(config)
        if args.database_backend == "mariadb" or (
            env_path is not None and reason not in {"configured for SQLite", "no MariaDB settings found"}
        ):
            raise ValueError(f"MariaDB configuration unusable: {reason}")
    db = am.safe_resolve_path(args.db or root / "archive_inventory.sqlite")
    return sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)


def find_groups(old_output: Path, output: Path) -> list[tuple[Path, Path]]:
    """Identify legacy <source-dir>/{archives,montages} subtrees."""
    groups = []
    for directory, dirs, files in os.walk(am.native_path(old_output), followlinks=False):
        parent = Path(am.path_text(directory))
        for name in [*dirs, *files]:
            child = parent / name
            if child.is_symlink() or (hasattr(child, "is_junction") and child.is_junction()):
                raise ValueError(f"Links inside the old output tree are not supported: {child}")
        # The output base itself is commonly named Montages; it is not a group.
        if parent == old_output or parent.name.lower() not in {"archives", "archive", "montages"}:
            continue
        relative = parent.parent.relative_to(old_output)
        if relative == Path("."):
            # Legacy root-level files lived in the explicit root/ directory.
            continue
        kind = "montages" if parent.name.lower() == "montages" else "archive"
        groups.append((parent, output / kind / relative))
        dirs.clear()
    return groups


def make_plan(groups):
    moves = []
    directories = []
    targets = set()
    for source, destination in groups:
        for directory, dirs, files in os.walk(am.native_path(source), followlinks=False):
            current = Path(am.path_text(directory))
            target_dir = destination / current.relative_to(source)
            if am.path_exists(target_dir) and not am.path_is_dir(target_dir):
                raise FileExistsError(f"Destination is not a directory: {target_dir}")
            directories.append(target_dir)
            for name in [*dirs, *files]:
                child = current / name
                if child.is_symlink() or (hasattr(child, "is_junction") and child.is_junction()):
                    raise ValueError(f"Links inside the old output tree are not supported: {child}")
            for name in files:
                old, new = current / name, target_dir / name
                key = am.comparable_path_text(new)
                if key in targets or os.path.lexists(am.native_path(new)):
                    raise FileExistsError(f"Destination already exists or is planned twice: {new}")
                targets.add(key)
                moves.append((old, new))
    # A destination must never itself be a legacy group awaiting migration.
    for destination in directories:
        if any(am.is_relative_to(destination, source) for source, _ in groups):
            raise ValueError(f"Destination overlaps a legacy output subtree: {destination}")
    return moves, directories


def rewrite_path(value, groups):
    if not isinstance(value, str) or not os.path.isabs(am.path_text(value)):
        return value
    expanded = am.path_text(am.safe_resolve_path(Path(am.path_text(value))))
    comparable = os.path.normcase(expanded)
    for source, destination in groups:
        prefix = am.path_text(source)
        key = os.path.normcase(prefix)
        if comparable == key or comparable.startswith(key + os.sep):
            return am.path_text(destination) + expanded[len(prefix):]
    return value


def rewrite_json(value, groups):
    if isinstance(value, dict):
        return {key: rewrite_json(item, groups) for key, item in value.items()}
    if isinstance(value, list):
        return [rewrite_json(item, groups) for item in value]
    return rewrite_path(value, groups)


def database_updates(conn, groups):
    """Prepare all SQL before moving files, including JSON output path lists."""
    updates = []
    rows = am.db_execute(conn, "SELECT id, artifact_path, command FROM generated_artifacts").fetchall()
    for row_id, artifact_path, command in rows:
        new_path = rewrite_path(artifact_path, groups)
        new_command = command
        if command:
            parsed = json.loads(command)
            rewritten = rewrite_json(parsed, groups)
            if rewritten != parsed:
                new_command = json.dumps(rewritten, ensure_ascii=False)
        if (new_path, new_command) != (artifact_path, command):
            updates.append(("UPDATE generated_artifacts SET artifact_path=?, command=? WHERE id=?",
                            (new_path, new_command, row_id)))

    roots = dict(am.db_execute(conn, "SELECT id, root_path FROM scans").fetchall())
    rows = am.db_execute(conn, "SELECT id, scan_id, full_path FROM files").fetchall()
    for row_id, scan_id, full_path in rows:
        new_path = rewrite_path(full_path, groups)
        if new_path == full_path:
            continue
        path = Path(new_path)
        relative = am.safe_relative(path, am.safe_resolve_path(Path(roots[scan_id])))
        updates.append((
            "UPDATE files SET full_path=?, relative_path=?, parent_path=?, name=?, stem=?, "
            "extension=?, casefold_path=? WHERE id=?",
            (new_path, relative, am.path_text(path.parent), path.name, path.stem,
             path.suffix.lower(), new_path.casefold(), row_id),
        ))
    for row_id, probe, identify in am.db_execute(
        conn, "SELECT file_id, ffprobe_json, magick_identify_json FROM media_metadata"
    ).fetchall():
        values = []
        for value in (probe, identify):
            try:
                parsed = json.loads(value) if value else None
            except (ValueError, TypeError):
                # ImageMagick may store plain identify text instead of JSON.
                values.append(value)
                continue
            rewritten = rewrite_json(parsed, groups)
            values.append(json.dumps(rewritten, ensure_ascii=False) if rewritten != parsed else value)
        if tuple(values) != (probe, identify):
            updates.append(("UPDATE media_metadata SET ffprobe_json=?, magick_identify_json=? WHERE file_id=?",
                            (*values, row_id)))
    return updates


def move_file(source: Path, destination: Path) -> None:
    if os.path.lexists(am.native_path(destination)):
        raise FileExistsError(f"Refusing to overwrite: {destination}")
    try:
        os.rename(am.native_path(source), am.native_path(destination))
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    # Across volumes, keep the source until the complete copy succeeds.
    created = False
    try:
        with open(am.native_path(source), "rb") as reader, open(am.native_path(destination), "xb") as writer:
            created = True
            shutil.copyfileobj(reader, writer)
        shutil.copystat(am.native_path(source), am.native_path(destination))
        os.unlink(am.native_path(source))
    except Exception:
        if created:
            os.unlink(am.native_path(destination))
        raise


def remove_empty_sources(old_output: Path, groups, destinations) -> None:
    # rmdir only: unrelated files and nonempty source folders are retained.
    candidates = set()
    protected = {am.comparable_path_text(directory) for directory in destinations}
    for source, _ in groups:
        for directory, _, _ in os.walk(am.native_path(source)):
            candidates.add(Path(am.path_text(directory)))
        parent = source.parent
        while am.is_relative_to(parent, old_output):
            candidates.add(parent)
            if parent == old_output:
                break
            parent = parent.parent
    for directory in sorted(candidates, key=lambda path: len(path.parts), reverse=True):
        if am.comparable_path_text(directory) in protected:
            continue
        try:
            os.rmdir(am.native_path(directory))
        except OSError as exc:
            if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT}:
                print(f"Could not remove empty source folder {directory}: {exc}", file=sys.stderr)


def migrate(conn, old_output: Path, output: Path, dry_run: bool = False) -> None:
    if not am.path_is_dir(old_output):
        raise ValueError(f"Old output folder is not a directory: {old_output}")
    groups = find_groups(old_output, output)
    moves, directories = make_plan(groups)
    am.db_execute(conn, "START TRANSACTION" if am.db_backend(conn) == "mariadb" else "BEGIN IMMEDIATE")
    completed = []
    created_dirs = []
    try:
        updates = database_updates(conn, groups)
        for source, destination in groups:
            print(f"{source} -> {destination}")
        print(f"{'Would move' if dry_run else 'Moving'} {len(moves)} files; {len(updates)} database rows to update.")
        if dry_run:
            rollback(conn)
            return
        for directory in sorted(set(directories), key=lambda path: len(path.parts)):
            missing = []
            parent = directory
            while not am.path_exists(parent):
                missing.append(parent)
                parent = parent.parent
            for parent in reversed(missing):
                os.mkdir(am.native_path(parent))
                created_dirs.append(parent)
        for source, destination in moves:
            move_file(source, destination)
            completed.append((source, destination))
        for sql, params in updates:
            am.db_execute(conn, sql, params)
        am.db_commit(conn)
    except Exception:
        rollback(conn)
        for source, destination in reversed(completed):
            move_file(destination, source)
        for directory in reversed(created_dirs):
            os.rmdir(am.native_path(directory))
        raise
    remove_empty_sources(old_output, groups, directories)
    print("Migration complete.")


def rollback(conn):
    connection = conn.connection if isinstance(conn, am.MariaDbConnection) else conn
    connection.rollback()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="Original scan root (not the legacy output folder).")
    parser.add_argument("--old-output-dir", type=Path, help="Legacy output base. Default: <root>/Montages")
    parser.add_argument("--output-dir", type=Path, help="New archive/ and montages/ base. Default: <root>")
    parser.add_argument("--db", type=Path, help="Existing SQLite inventory. Default: <root>/archive_inventory.sqlite")
    parser.add_argument("--database-backend", choices=("auto", "sqlite", "mariadb"), default="auto")
    parser.add_argument("--env-file", type=Path, help="MariaDB .env file, using the main scanner's settings.")
    parser.add_argument("--dry-run", action="store_true", help="Preview moves and database updates without changing anything.")
    args = parser.parse_args(argv)
    root = am.safe_resolve_path(args.root)
    old_output = am.safe_resolve_path(args.old_output_dir or root / "Montages")
    output = am.safe_resolve_path(args.output_dir or root)
    try:
        with closing(open_database(args, root)) as conn:
            migrate(conn, old_output, output, args.dry_run)
    except Exception as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
