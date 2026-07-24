#!/usr/bin/env python3
"""
Migrate an archive_montage SQLite inventory into MariaDB.

The destination MariaDB connection is read from the same .env format supported
by archive_montage.py. After a successful migration and consistency check, the
source SQLite file and any sidecars are renamed with a safe-to-delete suffix.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional, Sequence
from urllib.parse import quote
from importlib import import_module

import archive_montage as am

MIGRATION_VERSION = "2026.07.23-1"
SAFE_TO_DELETE_MARKER = "safe-to-delete"

TABLE_ORDER = ("scans", "files", "media_metadata", "generated_artifacts")

TABLE_PRIMARY_KEYS = {
    "scans": "id",
    "files": "id",
    "media_metadata": "file_id",
    "generated_artifacts": "id",
}

SCANS_COLUMNS = [
    "id",
    "scan_started_utc",
    "scan_finished_utc",
    "root_path",
    "scanner_version",
    "hostname",
    "username",
    "platform",
    "python_version",
    "ffmpeg_available",
    "ffprobe_available",
    "magick_available",
]

FILES_COLUMNS = [
    "id",
    "scan_id",
    "full_path",
    "relative_path",
    "parent_path",
    "name",
    "stem",
    "extension",
    "casefold_path",
    "size_bytes",
    "is_file",
    "is_dir",
    "is_symlink",
    "link_target",
    "device_id",
    "inode",
    "mode_text",
    "mode_octal",
    "readonly",
    "owner_name",
    "group_name",
    "uid",
    "gid",
    "created_time_utc",
    "birth_time_available",
    "modified_time_utc",
    "accessed_time_utc",
    "metadata_changed_time_utc",
    "ctime_raw_utc",
    "mime_guess",
    "sha256",
    "blake2b",
    "scan_time_utc",
    "stat_json",
    "error",
]

MEDIA_COLUMNS = [
    "file_id",
    "duration_seconds",
    "bit_rate",
    "format_name",
    "video_codec",
    "audio_codec",
    "width",
    "height",
    "frame_rate",
    "stream_count",
    "ffprobe_json",
    "magick_identify_json",
]

ARTIFACT_COLUMNS = [
    "id",
    "scan_id",
    "source_file_id",
    "artifact_type",
    "artifact_path",
    "command",
    "exit_code",
    "stdout",
    "stderr",
    "created_time_utc",
]

KNOWN_COLUMNS = {
    "scans": SCANS_COLUMNS,
    "files": FILES_COLUMNS,
    "media_metadata": MEDIA_COLUMNS,
    "generated_artifacts": ARTIFACT_COLUMNS,
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sqlite_readonly_uri(path: Path) -> str:
    sqlite_path = am.path_text(path.resolve()).replace("\\", "/")
    return f"file:{quote(sqlite_path, safe='/:')}?mode=ro"


def open_sqlite_source(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(sqlite_readonly_uri(path), uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def sqlite_source_family(sqlite_file: Path) -> list[Path]:
    return [
        sqlite_file,
        sqlite_file.with_name(sqlite_file.name + "-wal"),
        sqlite_file.with_name(sqlite_file.name + "-shm"),
        sqlite_file.with_name(sqlite_file.name + "-journal"),
    ]


def copy_sqlite_source_for_read(sqlite_file: Path, work_dir: Path) -> Path:
    copied_db = work_dir / sqlite_file.name
    for source in sqlite_source_family(sqlite_file):
        if am.path_exists(source):
            shutil.copy2(am.native_path(source), am.native_path(work_dir / source.name))
    return copied_db


def sqlite_source_family_sha256(sqlite_file: Path) -> str:
    digest = hashlib.sha256()
    for source in sqlite_source_family(sqlite_file):
        if not am.path_exists(source):
            continue
        digest.update(source.name.encode("utf-8", errors="surrogatepass"))
        digest.update(b"\0")
        with open(am.native_path(source), "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        digest.update(b"\0")
    return digest.hexdigest()


def sqlite_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def sqlite_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


def source_table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    source_columns = set(sqlite_columns(conn, table))
    known = KNOWN_COLUMNS[table]
    return [column for column in known if column in source_columns]


def require_source_schema(conn: sqlite3.Connection) -> dict[str, list[str]]:
    missing = [table for table in TABLE_ORDER if not sqlite_table_exists(conn, table)]
    if missing:
        raise RuntimeError("SQLite source is missing required table(s): " + ", ".join(missing))

    columns = {table: source_table_columns(conn, table) for table in TABLE_ORDER}
    required = {
        "scans": {"id"},
        "files": {"id", "scan_id", "full_path"},
        "media_metadata": {"file_id"},
        "generated_artifacts": {"id", "scan_id"},
    }
    bad_tables = [
        f"{table} missing {', '.join(sorted(required_columns - set(columns[table])))}"
        for table, required_columns in required.items()
        if not required_columns.issubset(columns[table])
    ]
    if bad_tables:
        raise RuntimeError("SQLite source has incompatible schema: " + "; ".join(bad_tables))
    return columns


def init_migration_tables(conn: am.MariaDbConnection) -> None:
    table_options = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    am.db_execute(
        conn,
        f"""
        CREATE TABLE IF NOT EXISTS sqlite_migration_runs (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            migration_version VARCHAR(64) NOT NULL,
            source_path LONGTEXT NOT NULL,
            source_size_bytes BIGINT,
            source_modified_time_utc VARCHAR(64),
            source_sha256 VARCHAR(64) NOT NULL,
            started_utc VARCHAR(64) NOT NULL,
            finished_utc VARCHAR(64),
            status VARCHAR(32) NOT NULL,
            source_counts_json LONGTEXT,
            destination_counts_json LONGTEXT,
            consistency_json LONGTEXT,
            error LONGTEXT
        ) {table_options}
        """,
    )
    am.db_execute(
        conn,
        f"""
        CREATE TABLE IF NOT EXISTS sqlite_migration_map (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            source_sha256 VARCHAR(64) NOT NULL,
            source_table VARCHAR(64) NOT NULL,
            source_id BIGINT NOT NULL,
            dest_id BIGINT NOT NULL,
            created_time_utc VARCHAR(64) NOT NULL,
            updated_time_utc VARCHAR(64) NOT NULL,
            UNIQUE KEY uq_sqlite_migration_map (source_sha256, source_table, source_id),
            INDEX idx_sqlite_migration_map_dest (source_table, dest_id)
        ) {table_options}
        """,
    )
    am.db_commit(conn)


def table_count_sqlite(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def mariadb_table_exists(conn: am.MariaDbConnection, table: str) -> bool:
    row = am.db_execute(
        conn,
        """
        SELECT COUNT(*)
        FROM information_schema.tables
        WHERE table_schema = DATABASE()
          AND table_name = ?
        """,
        (table,),
    ).fetchone()
    return bool(row and int(row[0]) > 0)


def table_count_mariadb(conn: am.MariaDbConnection, table: str) -> int:
    if not mariadb_table_exists(conn, table):
        return 0
    return int(am.db_execute(conn, f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def source_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {table: table_count_sqlite(conn, table) for table in TABLE_ORDER}


def destination_counts(conn: am.MariaDbConnection) -> dict[str, int]:
    counts = {table: table_count_mariadb(conn, table) for table in TABLE_ORDER}
    counts["sqlite_migration_map"] = table_count_mariadb(conn, "sqlite_migration_map")
    return counts


def start_migration_run(
    conn: am.MariaDbConnection,
    sqlite_file: Path,
    source_sha256: str,
    counts: dict[str, int],
) -> int:
    stat_result = os.stat(am.native_path(sqlite_file))
    values = {
        "migration_version": MIGRATION_VERSION,
        "source_path": am.path_text(sqlite_file),
        "source_size_bytes": stat_result.st_size,
        "source_modified_time_utc": datetime.fromtimestamp(stat_result.st_mtime, timezone.utc).isoformat(),
        "source_sha256": source_sha256,
        "started_utc": utc_now_iso(),
        "status": "running",
        "source_counts_json": json.dumps(counts, ensure_ascii=False, sort_keys=True),
    }
    return am.db_insert_row(conn, "sqlite_migration_runs", values)


def finish_migration_run(
    conn: am.MariaDbConnection,
    run_id: int,
    status: str,
    destination_count_payload: dict[str, int],
    consistency: dict[str, object],
    error: Optional[str] = None,
) -> None:
    am.db_execute(
        conn,
        """
        UPDATE sqlite_migration_runs
        SET finished_utc=?,
            status=?,
            destination_counts_json=?,
            consistency_json=?,
            error=?
        WHERE id=?
        """,
        (
            utc_now_iso(),
            status,
            json.dumps(destination_count_payload, ensure_ascii=False, sort_keys=True),
            json.dumps(consistency, ensure_ascii=False, sort_keys=True),
            error,
            run_id,
        ),
    )
    am.db_commit(conn)


def row_to_dict(row: sqlite3.Row, columns: Sequence[str]) -> dict[str, object]:
    return {column: row[column] for column in columns}


def select_sqlite_rows(conn: sqlite3.Connection, table: str, columns: Sequence[str]) -> Iterable[sqlite3.Row]:
    pk = TABLE_PRIMARY_KEYS[table]
    column_sql = ", ".join(columns)
    return conn.execute(f"SELECT {column_sql} FROM {table} ORDER BY {pk}")


def get_mapped_id(conn: am.MariaDbConnection, source_sha256: str, source_table: str, source_id: int) -> Optional[int]:
    row = am.db_execute(
        conn,
        """
        SELECT dest_id
        FROM sqlite_migration_map
        WHERE source_sha256=? AND source_table=? AND source_id=?
        """,
        (source_sha256, source_table, source_id),
    ).fetchone()
    return int(row[0]) if row else None


def upsert_migration_map(
    conn: am.MariaDbConnection,
    source_sha256: str,
    source_table: str,
    source_id: int,
    dest_id: int,
) -> None:
    now = utc_now_iso()
    am.db_execute(
        conn,
        """
        INSERT INTO sqlite_migration_map
        (source_sha256, source_table, source_id, dest_id, created_time_utc, updated_time_utc)
        VALUES (?, ?, ?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            dest_id=VALUES(dest_id),
            updated_time_utc=VALUES(updated_time_utc)
        """,
        (source_sha256, source_table, source_id, dest_id, now, now),
    )


def insert_dest_row(conn: am.MariaDbConnection, table: str, values: dict[str, object]) -> int:
    return am.db_insert_row(conn, table, values)


def update_dest_row(conn: am.MariaDbConnection, table: str, pk_column: str, pk_value: object, values: dict[str, object]) -> None:
    update_values = {column: value for column, value in values.items() if column != pk_column}
    if not update_values:
        return
    assignments = ", ".join(f"{column}=?" for column in update_values)
    params = [*update_values.values(), pk_value]
    am.db_execute(conn, f"UPDATE {table} SET {assignments} WHERE {pk_column}=?", params)


def fetch_dest_row(conn: am.MariaDbConnection, table: str, columns: Sequence[str], pk_column: str, pk_value: object) -> Optional[dict[str, object]]:
    column_sql = ", ".join(columns)
    row = am.db_execute(conn, f"SELECT {column_sql} FROM {table} WHERE {pk_column}=?", (pk_value,)).fetchone()
    if row is None:
        return None
    return {column: row[index] for index, column in enumerate(columns)}


def scan_exists(conn: am.MariaDbConnection, scan_id: str) -> bool:
    row = am.db_execute(conn, "SELECT 1 FROM scans WHERE id=? LIMIT 1", (scan_id,)).fetchone()
    return row is not None


def find_existing_file_id(conn: am.MariaDbConnection, values: dict[str, object]) -> Optional[int]:
    row = am.db_execute(
        conn,
        "SELECT id FROM files WHERE scan_id=? AND full_path=? LIMIT 1",
        (values["scan_id"], values["full_path"]),
    ).fetchone()
    return int(row[0]) if row else None


def find_existing_artifact_id(conn: am.MariaDbConnection, values: dict[str, object]) -> Optional[int]:
    source_file_id = values.get("source_file_id")
    if source_file_id is None:
        sql = """
            SELECT id
            FROM generated_artifacts
            WHERE scan_id=? AND source_file_id IS NULL AND artifact_type=?
              AND artifact_path=? AND created_time_utc=?
            LIMIT 1
        """
        params = (
            values.get("scan_id"),
            values.get("artifact_type"),
            values.get("artifact_path"),
            values.get("created_time_utc"),
        )
    else:
        sql = """
            SELECT id
            FROM generated_artifacts
            WHERE scan_id=? AND source_file_id=? AND artifact_type=?
              AND artifact_path=? AND created_time_utc=?
            LIMIT 1
        """
        params = (
            values.get("scan_id"),
            source_file_id,
            values.get("artifact_type"),
            values.get("artifact_path"),
            values.get("created_time_utc"),
        )
    row = am.db_execute(conn, sql, params).fetchone()
    return int(row[0]) if row else None


def migrate_scans(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    columns: Sequence[str],
    dry_run: bool,
) -> dict[str, int]:
    inserted = updated = 0
    for row in select_sqlite_rows(source, "scans", columns):
        values = row_to_dict(row, columns)
        if scan_exists(dest, str(values["id"])):
            updated += 1
            if not dry_run:
                update_dest_row(dest, "scans", "id", values["id"], values)
        else:
            inserted += 1
            if not dry_run:
                insert_dest_row(dest, "scans", values)
    return {"inserted": inserted, "updated": updated}


def migrate_files(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
    dry_run: bool,
    batch_size: int,
) -> dict[str, int]:
    inserted = updated = mapped = 0
    for index, row in enumerate(select_sqlite_rows(source, "files", columns), start=1):
        values = row_to_dict(row, columns)
        source_id = int(values["id"])
        mapped_id = get_mapped_id(dest, source_sha256, "files", source_id)
        insert_values = {column: value for column, value in values.items() if column != "id"}
        dest_id = mapped_id
        if dest_id is None:
            dest_id = find_existing_file_id(dest, insert_values)
        if dest_id is None:
            inserted += 1
            if not dry_run:
                dest_id = insert_dest_row(dest, "files", insert_values)
        else:
            updated += 1
            if not dry_run:
                update_dest_row(dest, "files", "id", dest_id, insert_values)
        if dest_id is not None:
            mapped += 1
            if not dry_run:
                upsert_migration_map(dest, source_sha256, "files", source_id, dest_id)
        if not dry_run and index % batch_size == 0:
            am.db_commit(dest)
            print(f"  files: processed {index}", flush=True)
    return {"inserted": inserted, "updated": updated, "mapped": mapped}


def migrate_media_metadata(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
    dry_run: bool,
    batch_size: int,
) -> dict[str, int]:
    inserted = updated = skipped = 0
    value_columns = [column for column in columns if column != "file_id"]
    for index, row in enumerate(select_sqlite_rows(source, "media_metadata", columns), start=1):
        values = row_to_dict(row, columns)
        source_file_id = int(values["file_id"])
        dest_file_id = get_mapped_id(dest, source_sha256, "files", source_file_id)
        if dest_file_id is None:
            skipped += 1
            continue
        dest_values = {"file_id": dest_file_id, **{column: values.get(column) for column in value_columns}}
        exists = fetch_dest_row(dest, "media_metadata", ["file_id"], "file_id", dest_file_id) is not None
        if exists:
            updated += 1
            if not dry_run:
                update_dest_row(dest, "media_metadata", "file_id", dest_file_id, dest_values)
        else:
            inserted += 1
            if not dry_run:
                insert_dest_row(dest, "media_metadata", dest_values)
        if not dry_run and index % batch_size == 0:
            am.db_commit(dest)
            print(f"  media_metadata: processed {index}", flush=True)
    return {"inserted": inserted, "updated": updated, "skipped": skipped}


def migrate_generated_artifacts(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
    dry_run: bool,
    batch_size: int,
) -> dict[str, int]:
    inserted = updated = mapped = skipped = 0
    for index, row in enumerate(select_sqlite_rows(source, "generated_artifacts", columns), start=1):
        values = row_to_dict(row, columns)
        source_id = int(values["id"])
        mapped_id = get_mapped_id(dest, source_sha256, "generated_artifacts", source_id)
        source_file_id = values.get("source_file_id")
        if source_file_id is not None:
            mapped_file_id = get_mapped_id(dest, source_sha256, "files", int(source_file_id))
            if mapped_file_id is None:
                skipped += 1
                continue
            values["source_file_id"] = mapped_file_id

        insert_values = {column: value for column, value in values.items() if column != "id"}
        dest_id = mapped_id
        if dest_id is None:
            dest_id = find_existing_artifact_id(dest, insert_values)
        if dest_id is None:
            inserted += 1
            if not dry_run:
                dest_id = insert_dest_row(dest, "generated_artifacts", insert_values)
        else:
            updated += 1
            if not dry_run:
                update_dest_row(dest, "generated_artifacts", "id", dest_id, insert_values)
        if dest_id is not None:
            mapped += 1
            if not dry_run:
                upsert_migration_map(dest, source_sha256, "generated_artifacts", source_id, dest_id)
        if not dry_run and index % batch_size == 0:
            am.db_commit(dest)
            print(f"  generated_artifacts: processed {index}", flush=True)
    return {"inserted": inserted, "updated": updated, "mapped": mapped, "skipped": skipped}


def normalize_value(value: object) -> object:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        return round(value, 9)
    return value


def comparable_row(row: dict[str, object], columns: Sequence[str]) -> dict[str, object]:
    return {column: normalize_value(row.get(column)) for column in columns}


def compare_rows(source_row: dict[str, object], dest_row: dict[str, object], columns: Sequence[str]) -> bool:
    return comparable_row(source_row, columns) == comparable_row(dest_row, columns)


def verify_scans(source: sqlite3.Connection, dest: am.MariaDbConnection, columns: Sequence[str]) -> tuple[int, list[str]]:
    checked = 0
    errors: list[str] = []
    for row in select_sqlite_rows(source, "scans", columns):
        source_values = row_to_dict(row, columns)
        dest_values = fetch_dest_row(dest, "scans", columns, "id", source_values["id"])
        checked += 1
        if dest_values is None:
            errors.append(f"missing scan {source_values['id']}")
        elif not compare_rows(source_values, dest_values, columns):
            errors.append(f"mismatch scan {source_values['id']}")
    return checked, errors


def verify_files(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
) -> tuple[int, list[str]]:
    checked = 0
    errors: list[str] = []
    compare_columns = [column for column in columns if column != "id"]
    for row in select_sqlite_rows(source, "files", columns):
        source_values = row_to_dict(row, columns)
        source_id = int(source_values["id"])
        dest_id = get_mapped_id(dest, source_sha256, "files", source_id)
        checked += 1
        if dest_id is None:
            errors.append(f"missing file map {source_id}")
            continue
        dest_values = fetch_dest_row(dest, "files", compare_columns, "id", dest_id)
        if dest_values is None:
            errors.append(f"missing file destination {source_id}->{dest_id}")
        elif not compare_rows(source_values, dest_values, compare_columns):
            errors.append(f"mismatch file {source_id}->{dest_id}")
    return checked, errors


def verify_media_metadata(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
) -> tuple[int, list[str]]:
    checked = 0
    errors: list[str] = []
    compare_columns = [column for column in columns if column != "file_id"]
    for row in select_sqlite_rows(source, "media_metadata", columns):
        source_values = row_to_dict(row, columns)
        source_file_id = int(source_values["file_id"])
        dest_file_id = get_mapped_id(dest, source_sha256, "files", source_file_id)
        checked += 1
        if dest_file_id is None:
            errors.append(f"missing media file map {source_file_id}")
            continue
        dest_values = fetch_dest_row(dest, "media_metadata", compare_columns, "file_id", dest_file_id)
        if dest_values is None:
            errors.append(f"missing media destination {source_file_id}->{dest_file_id}")
        elif not compare_rows(source_values, dest_values, compare_columns):
            errors.append(f"mismatch media {source_file_id}->{dest_file_id}")
    return checked, errors


def verify_generated_artifacts(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: Sequence[str],
) -> tuple[int, list[str]]:
    checked = 0
    errors: list[str] = []
    compare_columns = [column for column in columns if column != "id"]
    for row in select_sqlite_rows(source, "generated_artifacts", columns):
        source_values = row_to_dict(row, columns)
        source_id = int(source_values["id"])
        dest_id = get_mapped_id(dest, source_sha256, "generated_artifacts", source_id)
        checked += 1
        if dest_id is None:
            errors.append(f"missing artifact map {source_id}")
            continue

        expected_file_id = source_values.get("source_file_id")
        if expected_file_id is not None:
            expected_file_id = get_mapped_id(dest, source_sha256, "files", int(expected_file_id))
        expected_values = dict(source_values)
        expected_values["source_file_id"] = expected_file_id

        dest_values = fetch_dest_row(dest, "generated_artifacts", compare_columns, "id", dest_id)
        if dest_values is None:
            errors.append(f"missing artifact destination {source_id}->{dest_id}")
        elif not compare_rows(expected_values, dest_values, compare_columns):
            errors.append(f"mismatch artifact {source_id}->{dest_id}")
    return checked, errors


def verify_migration(
    source: sqlite3.Connection,
    dest: am.MariaDbConnection,
    source_sha256: str,
    columns: dict[str, list[str]],
    max_error_examples: int,
) -> dict[str, object]:
    checks = {
        "scans": verify_scans(source, dest, columns["scans"]),
        "files": verify_files(source, dest, source_sha256, columns["files"]),
        "media_metadata": verify_media_metadata(source, dest, source_sha256, columns["media_metadata"]),
        "generated_artifacts": verify_generated_artifacts(source, dest, source_sha256, columns["generated_artifacts"]),
    }
    result: dict[str, object] = {"ok": True, "tables": {}}
    total_errors = 0
    for table, (checked, errors) in checks.items():
        total_errors += len(errors)
        result["tables"][table] = {
            "checked": checked,
            "errors": len(errors),
            "examples": errors[:max_error_examples],
        }
    result["ok"] = total_errors == 0
    result["error_count"] = total_errors
    return result


def migration_map_count(conn: am.MariaDbConnection, source_sha256: str, source_table: str) -> int:
    if not mariadb_table_exists(conn, "sqlite_migration_map"):
        return 0
    row = am.db_execute(
        conn,
        """
        SELECT COUNT(*)
        FROM sqlite_migration_map
        WHERE source_sha256=? AND source_table=?
        """,
        (source_sha256, source_table),
    ).fetchone()
    return int(row[0])


def print_existing_state(conn: am.MariaDbConnection, source_sha256: str) -> None:
    counts = destination_counts(conn)
    print("Destination existing rows:")
    for table, count in counts.items():
        print(f"  {table}: {count}")
    mapped = {
        table: migration_map_count(conn, source_sha256, table)
        for table in ("files", "generated_artifacts")
    }
    if any(mapped.values()):
        print("Existing migration map for this SQLite source:")
        for table, count in mapped.items():
            print(f"  {table}: {count}")


def candidate_renamed_path(path: Path, timestamp: str) -> Path:
    base = path.with_name(f"{path.name}.{SAFE_TO_DELETE_MARKER}-{timestamp}")
    if not am.path_exists(base):
        return base
    for index in range(2, 1000):
        candidate = path.with_name(f"{path.name}.{SAFE_TO_DELETE_MARKER}-{timestamp}.{index}")
        if not am.path_exists(candidate):
            return candidate
    raise RuntimeError(f"Could not find an unused safe-to-delete name for {path}")


def rename_source_files(sqlite_file: Path) -> list[tuple[Path, Path]]:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    renamed: list[tuple[Path, Path]] = []
    for source in sqlite_source_family(sqlite_file):
        if not am.path_exists(source):
            continue
        destination = candidate_renamed_path(source, timestamp)
        source.rename(destination)
        renamed.append((source, destination))
    return renamed


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Migrate archive_montage SQLite metadata into MariaDB.")
    parser.add_argument("sqlite_file", nargs="?", type=Path, help="Source SQLite database file to migrate.")
    parser.add_argument("--env-file", type=Path, help="Path to .env containing MariaDB settings. Default: current/root/script .env lookup.")
    parser.add_argument("--batch-size", type=int, default=1000, help="Commit every N migrated rows. Default: 1000.")
    parser.add_argument("--dry-run", action="store_true", help="Check source/destination and report intended inserts/updates without writing.")
    parser.add_argument("--keep-source", action="store_true", help="Do not rename the source SQLite file after a successful migration.")
    parser.add_argument("--test-db-connection", action="store_true", help="Test the MariaDB .env connection only, with maximum diagnostic verbosity. sqlite_file is optional in this mode.")
    parser.add_argument("--max-error-examples", type=int, default=20, help="Maximum consistency mismatch examples to keep per table. Default: 20.")
    return parser.parse_args(argv)


def masked_value(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 2:
        return "*" * len(value)
    return value[0] + "*" * (len(value) - 2) + value[-1]


def import_candidate_status() -> list[tuple[str, bool, str]]:
    candidates = [
        ("mariadb", "mariadb"),
        ("mysql.connector", "mysql.connector"),
        ("pymysql", "pymysql"),
    ]
    statuses: list[tuple[str, bool, str]] = []
    for label, module_name in candidates:
        try:
            module = import_module(module_name)
            version = getattr(module, "__version__", None) or getattr(module, "version", None) or "version unknown"
            statuses.append((label, True, str(version)))
        except Exception as exc:
            statuses.append((label, False, repr(exc)))
    return statuses


def mariadb_config_for_root(root: Path, env_file: Optional[Path]) -> tuple[am.MariaDbConfig, Optional[Path]]:
    config, found_env, reason = am.mariadb_config_from_env(root, env_file)
    if config is None:
        source = f" in {found_env}" if found_env else ""
        raise RuntimeError(f"MariaDB configuration is unusable{source}: {reason}")
    return config, found_env


def connect_destination(sqlite_file: Path, env_file: Optional[Path]) -> am.MariaDbConnection:
    config, _found_env = mariadb_config_for_root(sqlite_file.parent, env_file)
    conn = am.connect_mariadb(config)
    print(f"Destination: {conn.description}", flush=True)
    return conn


def fetch_single_value(conn: am.MariaDbConnection, sql: str) -> object:
    row = am.db_execute(conn, sql).fetchone()
    if row is None:
        return None
    return row[0]


def print_connection_diagnostics(root: Path, env_file: Optional[Path]) -> int:
    print("MariaDB connection diagnostic")
    print(f"Diagnostic verbosity: maximum")
    print(f"Python: {sys.version.replace(os.linesep, ' ')}")
    print(f"Platform: {platform.platform()}")
    print(f"Root for .env lookup: {root}")
    print("Env lookup candidates:")
    for candidate in am.dotenv_candidates(root, env_file):
        exists = "exists" if am.path_is_file(candidate) else "missing"
        print(f"  {candidate}: {exists}")

    config, found_env, reason = am.mariadb_config_from_env(root, env_file)
    print(f".env: {found_env if found_env else '(not found)'}")
    if config is None:
        print(f"Configuration status: unusable ({reason})")
        print("Connector candidates:")
        for label, available, detail in import_candidate_status():
            state = "available" if available else "unavailable"
            print(f"  {label}: {state} ({detail})")
        raise RuntimeError(f"MariaDB configuration is unusable: {reason}")

    print("Configuration status: usable")
    print("Configured connection:")
    print(f"  host: {config.host}")
    print(f"  port: {config.port}")
    print(f"  user: {config.user}")
    print(f"  password: {masked_value(config.password)}")
    print(f"  database: {config.database}")
    print(f"  charset: {am.validate_mariadb_charset(config.charset)}")
    print(f"  connect_timeout: {config.connect_timeout}")
    print(f"  ssl_ca: {config.ssl_ca if config.ssl_ca else '(not set)'}")

    print("Connector candidates:")
    for label, available, detail in import_candidate_status():
        state = "available" if available else "unavailable"
        print(f"  {label}: {state} ({detail})")

    conn = am.connect_mariadb(config)
    try:
        print(f"Selected driver: {conn.driver_name}")
        print(f"Paramstyle: {conn.paramstyle}")
        print(f"Description: {conn.description}")
        print("Server/session:")
        diagnostic_queries = [
            ("version", "SELECT VERSION()"),
            ("database", "SELECT DATABASE()"),
            ("user", "SELECT USER()"),
            ("current_user", "SELECT CURRENT_USER()"),
            ("character_set_client", "SELECT @@character_set_client"),
            ("character_set_connection", "SELECT @@character_set_connection"),
            ("character_set_results", "SELECT @@character_set_results"),
            ("collation_connection", "SELECT @@collation_connection"),
            ("sql_mode", "SELECT @@sql_mode"),
            ("time_zone", "SELECT @@time_zone"),
        ]
        for label, sql in diagnostic_queries:
            try:
                print(f"  {label}: {fetch_single_value(conn, sql)}")
            except Exception as exc:
                print(f"  {label}: unavailable ({exc})")
        print("Connection test: OK")
        return 0
    finally:
        conn.close()


def migrate(args: argparse.Namespace) -> int:
    if args.test_db_connection:
        root = am.safe_resolve_path(args.sqlite_file).parent if args.sqlite_file else am.safe_resolve_path(Path.cwd())
        return print_connection_diagnostics(root, args.env_file)

    if args.sqlite_file is None:
        print("sqlite_file is required unless --test-db-connection is used.", file=sys.stderr)
        return 2

    sqlite_file = am.safe_resolve_path(args.sqlite_file)
    if not am.path_is_file(sqlite_file):
        print(f"SQLite source is not a file: {sqlite_file}", file=sys.stderr)
        return 2
    if args.batch_size < 1:
        print("--batch-size must be at least 1.", file=sys.stderr)
        return 2

    source_sha256 = sqlite_source_family_sha256(sqlite_file)
    print(f"Source: {sqlite_file}")
    print(f"Source family SHA256: {source_sha256}")

    with tempfile.TemporaryDirectory(prefix="sqlite-mariadb-migrate-") as temp_dir_text:
        temp_dir = Path(temp_dir_text)
        readable_sqlite = copy_sqlite_source_for_read(sqlite_file, temp_dir)
        with closing(open_sqlite_source(readable_sqlite)) as source:
            columns = require_source_schema(source)
            counts = source_counts(source)
            print("Source rows:")
            for table, count in counts.items():
                print(f"  {table}: {count}")

            with closing(connect_destination(sqlite_file, args.env_file)) as dest:
                print_existing_state(dest, source_sha256)

                if args.dry_run:
                    print("Dry run: no destination writes and no source rename.")
                    return 0

                am.init_database(dest)
                init_migration_tables(dest)

                run_id = start_migration_run(dest, sqlite_file, source_sha256, counts)
                am.db_commit(dest)
                consistency: dict[str, object] = {}
                try:
                    print("Migrating scans...")
                    scan_stats = migrate_scans(source, dest, columns["scans"], args.dry_run)
                    am.db_commit(dest)

                    print("Migrating files...")
                    file_stats = migrate_files(source, dest, source_sha256, columns["files"], args.dry_run, args.batch_size)
                    am.db_commit(dest)

                    print("Migrating media metadata...")
                    media_stats = migrate_media_metadata(
                        source,
                        dest,
                        source_sha256,
                        columns["media_metadata"],
                        args.dry_run,
                        args.batch_size,
                    )
                    am.db_commit(dest)

                    print("Migrating generated artifacts...")
                    artifact_stats = migrate_generated_artifacts(
                        source,
                        dest,
                        source_sha256,
                        columns["generated_artifacts"],
                        args.dry_run,
                        args.batch_size,
                    )
                    am.db_commit(dest)

                    stats = {
                        "scans": scan_stats,
                        "files": file_stats,
                        "media_metadata": media_stats,
                        "generated_artifacts": artifact_stats,
                    }
                    print("Migration writes complete:")
                    for table, table_stats in stats.items():
                        print(f"  {table}: {table_stats}")

                    print("Checking consistency against source...")
                    consistency = verify_migration(source, dest, source_sha256, columns, args.max_error_examples)
                    finish_migration_run(dest, run_id, "verified" if consistency["ok"] else "failed", destination_counts(dest), consistency)
                    if not consistency["ok"]:
                        print(json.dumps(consistency, ensure_ascii=False, indent=2), file=sys.stderr)
                        return 1
                except Exception as exc:
                    consistency = {"ok": False, "error": repr(exc)}
                    finish_migration_run(dest, run_id, "failed", destination_counts(dest), consistency, repr(exc))
                    raise

    if args.keep_source:
        print("Source kept in place because --keep-source was set.")
    else:
        renamed = rename_source_files(sqlite_file)
        print("Source renamed after verified migration:")
        for before, after in renamed:
            print(f"  {before} -> {after}")
    print("Migration verified successfully.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        return migrate(parse_args(argv))
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Migration failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
