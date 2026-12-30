#!/usr/bin/env python3
"""
archive_montage.py

Cross-platform archival scanner and montage generator.

Primary goals:
  - Walk directories with Unicode-safe Python pathlib/os APIs.
  - Record portable archival file properties to SQLite, or MariaDB from .env.
  - Capture technical media metadata using ffprobe and ImageMagick when available.
  - Generate video contact sheets from ffmpeg frames with ImageMagick montage.
  - Generate image contact sheets with ImageMagick magick montage.

Works on Windows, Linux, and macOS with Python 3.9+.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import math
import mimetypes
import os
import platform
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

SCANNER_VERSION = "2026.07.23-1"

VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".wmv", ".webm", ".flv",
    ".mpg", ".mpeg", ".m2ts", ".mts", ".ts", ".3gp", ".ogv",
}

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp",
    ".heic", ".heif", ".avif",
}

DEFAULT_EXCLUDE_NAMES = {
    "thumbs.db", ".ds_store", ".env", ".env.local",
}

DEFAULT_EXCLUDE_EXTENSIONS = {
    ".db", ".sqlite", ".sqlite3", ".ini", ".xml", ".7z", ".zip",".py",".ps1",".git",".md"
}

ARCHIVE_FORMAT_SUFFIXES = {
    "tar": ".tar",
    "tar.gz": ".tar.gz",
    "tar.xz": ".tar.xz",
    "tar.bz2": ".tar.bz2",
}

ARCHIVE_COMPRESSOR_SWITCHES = {
    "tar.gz": "-tgzip",
    "tar.xz": "-txz",
    "tar.bz2": "-tbzip2",
}

ProgressCallback = Callable[[str], None]
WINDOWS_LONG_PATH_THRESHOLD = 240
WINDOWS_LONG_PATH_PREFIX = "\\\\?\\"
WINDOWS_LONG_UNC_PREFIX = "\\\\?\\UNC\\"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso_from_timestamp(value: Optional[float]) -> Optional[str]:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def strip_windows_long_path_prefix(value: str) -> str:
    if value.startswith(WINDOWS_LONG_UNC_PREFIX):
        return "\\\\" + value[len(WINDOWS_LONG_UNC_PREFIX):]
    if value.startswith(WINDOWS_LONG_PATH_PREFIX):
        return value[len(WINDOWS_LONG_PATH_PREFIX):]
    return value


def path_text(path: Path | str) -> str:
    return strip_windows_long_path_prefix(str(path))


def safe_resolve_path(path: Path) -> Path:
    try:
        return Path(path_text(path.expanduser().resolve(strict=False)))
    except OSError:
        return Path(path_text(path.expanduser().absolute()))


def _absolute_path_text(path: Path | str) -> str:
    value = Path(path_text(path)).expanduser()
    try:
        absolute = value if value.is_absolute() else value.absolute()
    except OSError:
        absolute = Path(os.path.abspath(path_text(value)))
    return path_text(absolute)


def windows_extended_path(path: Path | str) -> str:
    value = path_text(path)
    if value.startswith(WINDOWS_LONG_PATH_PREFIX):
        return value
    absolute = _absolute_path_text(value)
    if absolute.startswith("\\\\"):
        return WINDOWS_LONG_UNC_PREFIX + absolute[2:]
    return WINDOWS_LONG_PATH_PREFIX + absolute


def native_path(path: Path | str, *, force_long: bool = False) -> str:
    value = path_text(path)
    if os.name != "nt":
        return value
    absolute = _absolute_path_text(value)
    if force_long or len(absolute) >= WINDOWS_LONG_PATH_THRESHOLD:
        return windows_extended_path(absolute)
    return value


def comparable_path_text(path: Path | str) -> str:
    try:
        resolved = safe_resolve_path(Path(path_text(path)))
    except OSError:
        resolved = Path(_absolute_path_text(path))
    value = os.path.normpath(path_text(resolved))
    if os.name == "nt":
        value = os.path.normcase(value)
    return value


def safe_relative(path: Path, root: Path) -> str:
    try:
        return path_text(path.relative_to(root))
    except ValueError:
        return path_text(path)


def path_lstat(path: Path) -> os.stat_result:
    return os.lstat(native_path(path))


def path_exists(path: Path) -> bool:
    return os.path.exists(native_path(path))


def path_is_file(path: Path) -> bool:
    return os.path.isfile(native_path(path))


def path_is_dir(path: Path) -> bool:
    return os.path.isdir(native_path(path))


def path_is_symlink(path: Path) -> bool:
    return os.path.islink(native_path(path))


def ensure_dir(path: Path) -> None:
    os.makedirs(native_path(path), exist_ok=True)


def safe_readlink(path: Path) -> Optional[str]:
    try:
        return path_text(os.readlink(native_path(path)))
    except OSError:
        return None


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(native_path(path), "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def blake2b_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.blake2b()
    with open(native_path(path), "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_native(
    exe: str,
    args: Sequence[str],
    cwd: Optional[Path] = None,
    timeout: Optional[int] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a native command with argument-array semantics and UTF-8 text capture."""
    command = [exe, *args]
    try:
        return subprocess.run(
            command,
            cwd=native_path(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(command, 1, "", repr(exc))


def command_available(name: str) -> bool:
    return shutil.which(name) is not None


class MissingDependencyError(RuntimeError):
    """A required native tool is missing; report only to the console."""


def require_commands(*commands: str) -> None:
    missing = [command for command in dict.fromkeys(commands) if not command_available(command)]
    if missing:
        raise MissingDependencyError("Required dependencies not found: " + ", ".join(missing))


class MariaDbConnection:
    """Small DB-API adapter that lets the scanner use qmark placeholders."""

    backend = "mariadb"

    def __init__(self, connection: object, driver_name: str, paramstyle: str, description: str):
        self.connection = connection
        self.driver_name = driver_name
        self.paramstyle = paramstyle
        self.description = description

    def execute(self, sql: str, params: Optional[Sequence[object]] = None):
        cursor = self.connection.cursor()
        bound_sql = sql
        if self.paramstyle == "format":
            bound_sql = sql.replace("?", "%s")
        cursor.execute(bound_sql, tuple(params or ()))
        return cursor

    def commit(self) -> None:
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


@dataclass(frozen=True)
class MariaDbConfig:
    host: str
    port: int
    user: str
    password: str
    database: str
    charset: str = "utf8mb4"
    connect_timeout: int = 10
    ssl_ca: Optional[str] = None


def db_backend(conn) -> str:
    return getattr(conn, "backend", "sqlite")


def db_execute(conn, sql: str, params: Optional[Sequence[object]] = None):
    if isinstance(conn, MariaDbConnection):
        return conn.execute(sql, params)
    if params is None:
        return conn.execute(sql)
    return conn.execute(sql, params)


def db_commit(conn) -> None:
    conn.commit()


def cleanup_scan(conn, scan_id: str) -> None:
    """Remove this run's rows, including rows committed before a dependency failed."""
    db_execute(conn, "DELETE FROM generated_artifacts WHERE scan_id=?", (scan_id,))
    db_execute(
        conn,
        "DELETE FROM media_metadata WHERE file_id IN (SELECT id FROM files WHERE scan_id=?)",
        (scan_id,),
    )
    db_execute(conn, "DELETE FROM files WHERE scan_id=?", (scan_id,))
    db_execute(conn, "DELETE FROM scans WHERE id=?", (scan_id,))
    db_commit(conn)


def db_last_insert_id(conn, cursor) -> int:
    cursor_id = getattr(cursor, "lastrowid", None)
    if cursor_id:
        return int(cursor_id)
    if db_backend(conn) == "mariadb":
        row = db_execute(conn, "SELECT LAST_INSERT_ID()").fetchone()
    else:
        row = db_execute(conn, "SELECT last_insert_rowid()").fetchone()
    return int(row[0])


def db_insert_row(conn, table: str, values: dict[str, object]) -> int:
    cols = list(values.keys())
    placeholders = ",".join("?" for _ in cols)
    cursor = db_execute(
        conn,
        f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})",
        tuple(values[col] for col in cols),
    )
    return db_last_insert_id(conn, cursor)


def load_dotenv_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.lower().startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def dotenv_candidates(root: Path, env_file: Optional[Path]) -> list[Path]:
    if env_file is not None:
        return [safe_resolve_path(env_file)]

    candidates = [
        safe_resolve_path(Path.cwd() / ".env"),
        safe_resolve_path(root / ".env"),
        safe_resolve_path(Path(__file__).resolve().parent / ".env"),
    ]
    result: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        comparable = comparable_path_text(candidate)
        if comparable not in seen:
            result.append(candidate)
            seen.add(comparable)
    return result


def load_first_dotenv(root: Path, env_file: Optional[Path]) -> tuple[Optional[Path], dict[str, str]]:
    for candidate in dotenv_candidates(root, env_file):
        if path_is_file(candidate):
            values = load_dotenv_file(candidate)
            if values:
                return candidate, values
    return None, {}


def env_first(values: dict[str, str], names: Sequence[str]) -> Optional[str]:
    for name in names:
        value = values.get(name)
        if value not in (None, ""):
            return value
    return None


def mariadb_config_from_env(root: Path, env_file: Optional[Path]) -> tuple[Optional[MariaDbConfig], Optional[Path], str]:
    env_path, values = load_first_dotenv(root, env_file)
    if env_path is None:
        return None, None, "no .env file found"

    backend = (env_first(values, ("MONTAGE_DB_BACKEND", "DB_BACKEND", "DB_DRIVER", "DATABASE_DRIVER")) or "").lower()
    if backend in {"sqlite", "sqlite3"}:
        return None, env_path, "configured for SQLite"
    if backend and backend not in {"mariadb", "mysql"}:
        return None, env_path, f"unsupported database backend {backend!r}"

    host = env_first(values, ("MARIADB_HOST", "MYSQL_HOST", "DB_HOST", "DATABASE_HOST"))
    user = env_first(values, ("MARIADB_USER", "MYSQL_USER", "DB_USER", "DATABASE_USER"))
    database = env_first(values, ("MARIADB_DATABASE", "MYSQL_DATABASE", "DB_DATABASE", "DB_NAME", "DATABASE_NAME"))
    password = env_first(values, ("MARIADB_PASSWORD", "MYSQL_PASSWORD", "DB_PASSWORD", "DATABASE_PASSWORD")) or ""

    if not backend and host is None and user is None and database is None:
        return None, env_path, "no MariaDB settings found"

    missing = [
        name
        for name, value in (("host", host), ("user", user), ("database", database))
        if not value
    ]
    if missing:
        return None, env_path, "missing MariaDB " + ", ".join(missing)

    port_text = env_first(values, ("MARIADB_PORT", "MYSQL_PORT", "DB_PORT", "DATABASE_PORT")) or "3306"
    timeout_text = env_first(values, ("MARIADB_CONNECT_TIMEOUT", "MYSQL_CONNECT_TIMEOUT", "DB_CONNECT_TIMEOUT")) or "10"
    try:
        port = int(port_text)
        connect_timeout = int(timeout_text)
    except ValueError:
        return None, env_path, "MariaDB port/connect timeout must be integers"

    charset = env_first(values, ("MARIADB_CHARSET", "MYSQL_CHARSET", "DB_CHARSET")) or "utf8mb4"
    ssl_ca = env_first(values, ("MARIADB_SSL_CA", "MYSQL_SSL_CA", "DB_SSL_CA"))
    return MariaDbConfig(host, port, user or "", password, database or "", charset, connect_timeout, ssl_ca), env_path, ""


def import_mariadb_driver():
    try:
        import mariadb  # type: ignore
        return "mariadb", mariadb, "qmark"
    except ImportError as mariadb_error:
        try:
            import mysql.connector  # type: ignore
            return "mysql.connector", mysql.connector, "format"
        except ImportError:
            try:
                import pymysql  # type: ignore
                return "pymysql", pymysql, "format"
            except ImportError as pymysql_error:
                raise RuntimeError(
                    "MariaDB settings were found, but no supported Python connector is installed "
                    "(tried mariadb, mysql-connector-python, and PyMySQL)."
                ) from pymysql_error


def validate_mariadb_charset(charset: str) -> str:
    normalized = (charset or "utf8mb4").strip()
    if not normalized:
        return "utf8mb4"
    if not re.fullmatch(r"[A-Za-z0-9_]+", normalized):
        raise ValueError("MariaDB charset must contain only letters, numbers, and underscores.")
    return normalized


def configure_mariadb_connection_charset(connection: object, charset: str) -> None:
    cursor = connection.cursor()
    try:
        cursor.execute(f"SET NAMES {validate_mariadb_charset(charset)}")
    finally:
        close = getattr(cursor, "close", None)
        if callable(close):
            close()


def connect_mariadb(config: MariaDbConfig) -> MariaDbConnection:
    driver_name, driver, paramstyle = import_mariadb_driver()
    charset = validate_mariadb_charset(config.charset)
    kwargs: dict[str, object] = {
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "password": config.password,
        "database": config.database,
    }
    if driver_name in {"mysql.connector", "pymysql"}:
        kwargs["charset"] = charset
    if config.ssl_ca:
        kwargs["ssl_ca"] = config.ssl_ca
    if driver_name == "mysql.connector":
        kwargs["connection_timeout"] = config.connect_timeout
    else:
        kwargs["connect_timeout"] = config.connect_timeout
    if driver_name == "pymysql":
        kwargs["autocommit"] = False

    connection = driver.connect(**kwargs)
    configure_mariadb_connection_charset(connection, charset)
    description = f"MariaDB ({driver_name}) {config.user}@{config.host}:{config.port}/{config.database}"
    return MariaDbConnection(connection, driver_name, paramstyle, description)


def open_metadata_database(root: Path, sqlite_db: Path, env_file: Optional[Path], backend: str):
    selected_backend = backend.lower()
    if selected_backend not in {"auto", "sqlite", "mariadb"}:
        raise ValueError("--database-backend must be auto, sqlite, or mariadb")

    if selected_backend != "sqlite":
        config, env_path, reason = mariadb_config_from_env(root, env_file)
        if config is not None:
            try:
                conn = connect_mariadb(config)
                print(f"Metadata DB: {conn.description}", flush=True)
                return conn
            except Exception as exc:
                source = f" from {env_path}" if env_path else ""
                print(f"MariaDB unavailable{source}: {exc}. Falling back to SQLite.", file=sys.stderr, flush=True)
        elif selected_backend == "mariadb":
            source = f" in {env_path}" if env_path else ""
            print(f"MariaDB configuration unusable{source}: {reason}. Falling back to SQLite.", file=sys.stderr, flush=True)

    ensure_dir(sqlite_db.parent)
    print(f"Metadata DB: SQLite {sqlite_db}", flush=True)
    return sqlite3.connect(native_path(sqlite_db))


def file_birth_time(st: os.stat_result) -> tuple[Optional[float], bool]:
    """Return best available birth/creation time and whether it is true birth time."""
    birth = getattr(st, "st_birthtime", None)
    if birth is not None:
        return float(birth), True
    if platform.system().lower() == "windows":
        # On Windows, st_ctime is creation time.
        return float(st.st_ctime), True
    return None, False


def metadata_changed_time(st: os.stat_result) -> Optional[float]:
    if platform.system().lower() == "windows":
        # Windows st_ctime is creation time, not POSIX metadata-change time.
        return None
    return float(st.st_ctime)


def get_owner_group(path: Path) -> tuple[Optional[str], Optional[str], Optional[int], Optional[int]]:
    owner = group = None
    uid = gid = None
    try:
        st = path_lstat(path)
        uid = getattr(st, "st_uid", None)
        gid = getattr(st, "st_gid", None)
        if os.name != "nt":
            try:
                import pwd
                owner = pwd.getpwuid(uid).pw_name if uid is not None else None
            except Exception:
                owner = None
            try:
                import grp
                group = grp.getgrgid(gid).gr_name if gid is not None else None
            except Exception:
                group = None
    except OSError:
        pass
    return owner, group, uid, gid


def ffprobe_json(path: Path, ffprobe_exe: str, timeout: int) -> Optional[dict]:
    result = run_native(
        ffprobe_exe,
        [
            "-v", "quiet",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            native_path(path),
        ],
        timeout=timeout,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"_parse_error": True, "stdout": result.stdout, "stderr": result.stderr}


def magick_identify_json(path: Path, magick_exe: str, timeout: int) -> Optional[dict | str]:
    # ImageMagick v7 usually supports JSON via identify -format %j.
    result = run_native(
        magick_exe,
        ["identify", "-format", "%j", native_path(path)],
        timeout=timeout,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return result.stdout


def extract_media_summary(probe: Optional[dict]) -> dict:
    summary = {
        "duration_seconds": None,
        "bit_rate": None,
        "format_name": None,
        "video_codec": None,
        "audio_codec": None,
        "width": None,
        "height": None,
        "frame_rate": None,
        "stream_count": None,
    }
    if not probe:
        return summary

    fmt = probe.get("format") or {}
    summary["duration_seconds"] = _float_or_none(fmt.get("duration"))
    summary["bit_rate"] = _int_or_none(fmt.get("bit_rate"))
    summary["format_name"] = fmt.get("format_name")

    streams = probe.get("streams") or []
    summary["stream_count"] = len(streams)
    for stream in streams:
        codec_type = stream.get("codec_type")
        if codec_type == "video" and summary["video_codec"] is None:
            summary["video_codec"] = stream.get("codec_name")
            summary["width"] = _int_or_none(stream.get("width"))
            summary["height"] = _int_or_none(stream.get("height"))
            summary["frame_rate"] = stream.get("avg_frame_rate") or stream.get("r_frame_rate")
        elif codec_type == "audio" and summary["audio_codec"] is None:
            summary["audio_codec"] = stream.get("codec_name")
    return summary


def _float_or_none(value) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _int_or_none(value) -> Optional[int]:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


SQLITE_INT_MIN = -(2**63)
SQLITE_INT_MAX = 2**63 - 1


def sqlite_int_or_none(value) -> Optional[int]:
    int_value = _int_or_none(value)
    if int_value is None:
        return None
    if SQLITE_INT_MIN <= int_value <= SQLITE_INT_MAX:
        return int_value
    return None


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS scans (
            id TEXT PRIMARY KEY,
            scan_started_utc TEXT NOT NULL,
            scan_finished_utc TEXT,
            root_path TEXT NOT NULL,
            scanner_version TEXT NOT NULL,
            hostname TEXT,
            username TEXT,
            platform TEXT,
            python_version TEXT,
            ffmpeg_available INTEGER,
            ffprobe_available INTEGER,
            magick_available INTEGER
        );

        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id TEXT NOT NULL,
            full_path TEXT NOT NULL,
            relative_path TEXT,
            parent_path TEXT,
            name TEXT NOT NULL,
            stem TEXT,
            extension TEXT,
            casefold_path TEXT,
            size_bytes INTEGER,
            is_file INTEGER,
            is_dir INTEGER,
            is_symlink INTEGER,
            link_target TEXT,
            device_id INTEGER,
            inode INTEGER,
            mode_text TEXT,
            mode_octal TEXT,
            readonly INTEGER,
            owner_name TEXT,
            group_name TEXT,
            uid INTEGER,
            gid INTEGER,
            created_time_utc TEXT,
            birth_time_available INTEGER,
            modified_time_utc TEXT,
            accessed_time_utc TEXT,
            metadata_changed_time_utc TEXT,
            ctime_raw_utc TEXT,
            mime_guess TEXT,
            sha256 TEXT,
            blake2b TEXT,
            scan_time_utc TEXT NOT NULL,
            stat_json TEXT,
            error TEXT,
            FOREIGN KEY(scan_id) REFERENCES scans(id)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_files_scan_path ON files(scan_id, full_path);
        CREATE INDEX IF NOT EXISTS idx_files_sha256 ON files(sha256);
        CREATE INDEX IF NOT EXISTS idx_files_extension ON files(extension);
        CREATE INDEX IF NOT EXISTS idx_files_relative_path ON files(relative_path);

        CREATE TABLE IF NOT EXISTS media_metadata (
            file_id INTEGER PRIMARY KEY,
            duration_seconds REAL,
            bit_rate INTEGER,
            format_name TEXT,
            video_codec TEXT,
            audio_codec TEXT,
            width INTEGER,
            height INTEGER,
            frame_rate TEXT,
            stream_count INTEGER,
            ffprobe_json TEXT,
            magick_identify_json TEXT,
            FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS generated_artifacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_id TEXT NOT NULL,
            source_file_id INTEGER,
            artifact_type TEXT NOT NULL,
            artifact_path TEXT NOT NULL,
            command TEXT,
            exit_code INTEGER,
            stdout TEXT,
            stderr TEXT,
            created_time_utc TEXT NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES scans(id),
            FOREIGN KEY(source_file_id) REFERENCES files(id)
        );
        """
    )
    conn.commit()


def init_mariadb_db(conn: MariaDbConnection) -> None:
    table_options = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"
    statements = [
        f"""
        CREATE TABLE IF NOT EXISTS scans (
            id VARCHAR(64) PRIMARY KEY,
            scan_started_utc VARCHAR(64) NOT NULL,
            scan_finished_utc VARCHAR(64),
            root_path LONGTEXT NOT NULL,
            scanner_version VARCHAR(64) NOT NULL,
            hostname TEXT,
            username TEXT,
            platform TEXT,
            python_version TEXT,
            ffmpeg_available TINYINT,
            ffprobe_available TINYINT,
            magick_available TINYINT
        ) {table_options}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS files (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            scan_id VARCHAR(64) NOT NULL,
            full_path LONGTEXT NOT NULL,
            relative_path LONGTEXT,
            parent_path LONGTEXT,
            name TEXT NOT NULL,
            stem TEXT,
            extension VARCHAR(64),
            casefold_path LONGTEXT,
            size_bytes BIGINT,
            is_file TINYINT,
            is_dir TINYINT,
            is_symlink TINYINT,
            link_target LONGTEXT,
            device_id BIGINT,
            inode BIGINT,
            mode_text VARCHAR(32),
            mode_octal VARCHAR(32),
            readonly TINYINT,
            owner_name TEXT,
            group_name TEXT,
            uid BIGINT,
            gid BIGINT,
            created_time_utc VARCHAR(64),
            birth_time_available TINYINT,
            modified_time_utc VARCHAR(64),
            accessed_time_utc VARCHAR(64),
            metadata_changed_time_utc VARCHAR(64),
            ctime_raw_utc VARCHAR(64),
            mime_guess TEXT,
            sha256 VARCHAR(64),
            blake2b VARCHAR(128),
            scan_time_utc VARCHAR(64) NOT NULL,
            stat_json LONGTEXT,
            error LONGTEXT,
            FOREIGN KEY(scan_id) REFERENCES scans(id)
        ) {table_options}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS media_metadata (
            file_id BIGINT PRIMARY KEY,
            duration_seconds DOUBLE,
            bit_rate BIGINT,
            format_name TEXT,
            video_codec TEXT,
            audio_codec TEXT,
            width INT,
            height INT,
            frame_rate TEXT,
            stream_count INT,
            ffprobe_json LONGTEXT,
            magick_identify_json LONGTEXT,
            FOREIGN KEY(file_id) REFERENCES files(id) ON DELETE CASCADE
        ) {table_options}
        """,
        f"""
        CREATE TABLE IF NOT EXISTS generated_artifacts (
            id BIGINT PRIMARY KEY AUTO_INCREMENT,
            scan_id VARCHAR(64) NOT NULL,
            source_file_id BIGINT,
            artifact_type VARCHAR(128) NOT NULL,
            artifact_path LONGTEXT NOT NULL,
            command LONGTEXT,
            exit_code INT,
            stdout LONGTEXT,
            stderr LONGTEXT,
            created_time_utc VARCHAR(64) NOT NULL,
            FOREIGN KEY(scan_id) REFERENCES scans(id),
            FOREIGN KEY(source_file_id) REFERENCES files(id)
        ) {table_options}
        """,
    ]
    for statement in statements:
        db_execute(conn, statement)

    index_statements = [
        ("files", "idx_files_scan_path_prefix", "CREATE INDEX idx_files_scan_path_prefix ON files(scan_id, full_path(512))"),
        ("files", "idx_files_sha256", "CREATE INDEX idx_files_sha256 ON files(sha256)"),
        ("files", "idx_files_extension", "CREATE INDEX idx_files_extension ON files(extension)"),
        ("files", "idx_files_relative_path_prefix", "CREATE INDEX idx_files_relative_path_prefix ON files(relative_path(512))"),
        ("generated_artifacts", "idx_generated_artifacts_scan_id", "CREATE INDEX idx_generated_artifacts_scan_id ON generated_artifacts(scan_id)"),
    ]
    for table_name, index_name, statement in index_statements:
        exists = db_execute(
            conn,
            """
            SELECT COUNT(*)
            FROM information_schema.statistics
            WHERE table_schema = DATABASE()
              AND table_name = ?
              AND index_name = ?
            """,
            (table_name, index_name),
        ).fetchone()[0]
        if not exists:
            db_execute(conn, statement)
    db_commit(conn)


def init_database(conn) -> None:
    if db_backend(conn) == "mariadb":
        init_mariadb_db(conn)
    else:
        init_db(conn)


@dataclass
class Options:
    root: Path
    db: Path
    output_dir: Path
    scan_only: bool
    montage_only: bool
    no_hash: bool
    blake2b: bool
    no_ffprobe: bool
    no_magick_identify: bool
    no_video_montage: bool
    no_image_montage: bool
    recursive: bool
    per_directory_montage: bool
    video_fps: str
    video_scale_width: int
    video_tile: str
    minimum_step_seconds: float
    image_tile: str
    image_geometry: str
    image_page_size: int
    ffmpeg: str
    ffprobe: str
    magick: str
    seven_zip: str
    archive_format: Optional[str]
    delete_source_after_archive: bool
    timeout: int
    include_exts: Optional[set[str]]
    exclude_exts: set[str]
    exclude_names: set[str]
    dry_run: bool


def check_file_dependencies(path: Path, options: Options) -> None:
    """Check only tools needed by the enabled operations for this file."""
    commands: list[str] = []
    ext = path.suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        if not options.montage_only and not options.no_ffprobe:
            commands.append(options.ffprobe)
        if not options.scan_only:
            if not options.no_video_montage:
                commands.extend((options.ffmpeg, options.ffprobe, options.magick))
            if options.archive_format is not None:
                commands.append(options.seven_zip)
    elif ext in IMAGE_EXTENSIONS:
        if not options.montage_only and not options.no_magick_identify:
            commands.append(options.magick)
        if not options.scan_only and not options.no_image_montage and not path.name.lower().startswith("montage-"):
            commands.append(options.magick)
    require_commands(*commands)


def is_relative_to(path: Path, parent: Path) -> bool:
    path_value = comparable_path_text(path)
    parent_value = comparable_path_text(parent)
    try:
        return os.path.commonpath([path_value, parent_value]) == parent_value
    except ValueError:
        return False


def should_include(path: Path, options: Options) -> bool:
    try:
        resolved = comparable_path_text(path)
        db_resolved = comparable_path_text(options.db)
        db_sidecars = {
            comparable_path_text(options.db.with_name(options.db.name + suffix))
            for suffix in ("-wal", "-shm", "-journal")
        }
        output_paths = (options.output_dir / "archive", options.output_dir / "montages")
        if comparable_path_text(options.output_dir) != comparable_path_text(options.root):
            output_paths += (options.output_dir,)
        if resolved == db_resolved or resolved in db_sidecars or any(is_relative_to(path, output) for output in output_paths):
            return False
    except OSError:
        pass
    name_l = path.name.lower()
    ext_l = path.suffix.lower()

    if name_l in options.exclude_names:
        return False
    if ext_l in options.exclude_exts:
        return False
    if options.include_exts is not None:
        return ext_l in options.include_exts
    return True


def iter_paths(root: Path, recursive: bool) -> Iterable[Path]:
    def walk(directory: Path) -> Iterable[Path]:
        try:
            with os.scandir(native_path(directory)) as entries:
                for entry in entries:
                    child = Path(path_text(entry.path))
                    yield child
                    if recursive:
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = path_is_dir(child)
                        if is_dir:
                            yield from walk(child)
        except OSError as exc:
            print(f"Skipping unreadable directory: {directory} ({exc})", file=sys.stderr, flush=True)

    yield from walk(root)


def insert_file_record(conn, scan_id: str, root: Path, path: Path, options: Options) -> int:
    scan_time = utc_now_iso()
    try:
        st = path_lstat(path)
        birth_ts, birth_available = file_birth_time(st)
        meta_ts = metadata_changed_time(st)
        owner, group, uid, gid = get_owner_group(path)
        is_file = path_is_file(path)
        is_dir = path_is_dir(path)
        is_symlink = path_is_symlink(path)
        link_target = None
        if is_symlink:
            link_target = safe_readlink(path)

        sha256 = None
        blake2b = None

        if is_file and not options.no_hash:
            size_bytes = st.st_size if is_file else None
            #print(size_bytes)
            modified_time_utc = iso_from_timestamp(st.st_mtime)
            #print(modified_time_utc)
            existing = db_execute(
                conn,
                """
                SELECT id
                FROM files
                WHERE size_bytes = ?
                AND modified_time_utc = ?
                LIMIT 1
            """,(size_bytes, modified_time_utc,)).fetchone()
            #print(existing)
            if existing:
                print(
                    f"Skipping duplicate size_byte and modified_time_utc: {path} "
                    f"(matches {existing[0]})",
                    flush=True,
                )
                return 0  # special value indicating skipped
            else:
                sha256 = sha256_file(path)
                existing = db_execute(
                    conn,
                    """
                    SELECT id, full_path
                    FROM files
                    WHERE sha256 = ?
                    LIMIT 1
                    """,
                    (sha256,)
                ).fetchone()
                if existing:
                    print(
                        f"Skipping duplicate SHA256: {path} "
                        f"(matches {existing[0]})",
                        flush=True,
                    )
                    return 0  # special value indicating skipped

                if options.blake2b:
                    blake2b = blake2b_file(path)

        stat_payload = {
            key: getattr(st, key)
            for key in dir(st)
            if key.startswith("st_") and isinstance(getattr(st, key), (int, float, str, type(None)))
        }

        values = {
            "scan_id": scan_id,
            "full_path": path_text(path),
            "relative_path": safe_relative(path, root),
            "parent_path": path_text(path.parent),
            "name": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "casefold_path": path_text(path).casefold(),
            "size_bytes": st.st_size if is_file else None,
            "is_file": int(is_file),
            "is_dir": int(is_dir),
            "is_symlink": int(is_symlink),
            "link_target": link_target,
            "device_id": sqlite_int_or_none(getattr(st, "st_dev", None)),
            "inode": sqlite_int_or_none(getattr(st, "st_ino", None)),
            "mode_text": stat.filemode(st.st_mode),
            "mode_octal": oct(st.st_mode),
            "readonly": int(not bool(st.st_mode & stat.S_IWUSR)),
            "owner_name": owner,
            "group_name": group,
            "uid": sqlite_int_or_none(uid),
            "gid": sqlite_int_or_none(gid),
            "created_time_utc": iso_from_timestamp(birth_ts),
            "birth_time_available": int(birth_available),
            "modified_time_utc": iso_from_timestamp(st.st_mtime),
            "accessed_time_utc": iso_from_timestamp(st.st_atime),
            "metadata_changed_time_utc": iso_from_timestamp(meta_ts),
            "ctime_raw_utc": iso_from_timestamp(st.st_ctime),
            "mime_guess": mimetypes.guess_type(path.name)[0],
            "sha256": sha256,
            "blake2b": blake2b,
            "scan_time_utc": scan_time,
            "stat_json": json.dumps(stat_payload, ensure_ascii=False, sort_keys=True),
            "error": None,
        }
    except Exception as exc:
        values = {
            "scan_id": scan_id,
            "full_path": path_text(path),
            "relative_path": safe_relative(path, root),
            "parent_path": path_text(path.parent),
            "name": path.name,
            "stem": path.stem,
            "extension": path.suffix.lower(),
            "casefold_path": path_text(path).casefold(),
            "size_bytes": None,
            "is_file": None,
            "is_dir": None,
            "is_symlink": None,
            "link_target": None,
            "device_id": None,
            "inode": None,
            "mode_text": None,
            "mode_octal": None,
            "readonly": None,
            "owner_name": None,
            "group_name": None,
            "uid": None,
            "gid": None,
            "created_time_utc": None,
            "birth_time_available": 0,
            "modified_time_utc": None,
            "accessed_time_utc": None,
            "metadata_changed_time_utc": None,
            "ctime_raw_utc": None,
            "mime_guess": None,
            "sha256": None,
            "blake2b": None,
            "scan_time_utc": scan_time,
            "stat_json": None,
            "error": repr(exc),
        }

    return db_insert_row(conn, "files", values)


def insert_media_metadata(conn, file_id: int, path: Path, options: Options) -> None:
    ext = path.suffix.lower()
    probe = None
    identify = None
    if ext in VIDEO_EXTENSIONS and not options.no_ffprobe:
        require_commands(options.ffprobe)
        probe = ffprobe_json(path, options.ffprobe, options.timeout)
    if ext in IMAGE_EXTENSIONS and not options.no_magick_identify:
        require_commands(options.magick)
        identify = magick_identify_json(path, options.magick, options.timeout)

    if probe is None and identify is None:
        return

    summary = extract_media_summary(probe)
    verb = "REPLACE INTO" if db_backend(conn) == "mariadb" else "INSERT OR REPLACE INTO"
    db_execute(
        conn,
        f"""
        {verb} media_metadata (
            file_id, duration_seconds, bit_rate, format_name, video_codec, audio_codec,
            width, height, frame_rate, stream_count, ffprobe_json, magick_identify_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            file_id,
            summary["duration_seconds"],
            summary["bit_rate"],
            summary["format_name"],
            summary["video_codec"],
            summary["audio_codec"],
            summary["width"],
            summary["height"],
            summary["frame_rate"],
            summary["stream_count"],
            json.dumps(probe, ensure_ascii=False, sort_keys=True) if probe is not None else None,
            json.dumps(identify, ensure_ascii=False, sort_keys=True) if identify is not None else None,
        ),
    )


def artifact_dir_for(source_dir: Path, root: Path, output_dir: Path) -> Path:
    rel = safe_relative(safe_resolve_path(source_dir), safe_resolve_path(root))
    safe_rel = Path(rel) if rel not in (".", "") else Path("root")
    return output_dir / "montages" / safe_rel


def parse_tile_dimensions(tile: str) -> tuple[int, int]:
    parts = tile.lower().split("x", 1)
    if len(parts) != 2:
        raise ValueError(f"Tile must be formatted as COLUMNSxROWS, got: {tile!r}")
    try:
        columns = int(parts[0])
        rows = int(parts[1])
    except ValueError as exc:
        raise ValueError(f"Tile must contain integer dimensions, got: {tile!r}") from exc
    if columns < 1 or rows < 1:
        raise ValueError(f"Tile dimensions must be positive, got: {tile!r}")
    return columns, rows


def parse_video_tile_dimensions(tile: str) -> tuple[int, int, int]:
    normalized = tile.lower().replace("*", "x")
    parts = normalized.split("x")
    if len(parts) not in (2, 3):
        raise ValueError(f"Video tile must be formatted as COLUMNSxROWS or COLUMNSxROWSxPAGES, got: {tile!r}")
    try:
        columns = int(parts[0])
        rows = int(parts[1])
        pages = int(parts[2]) if len(parts) == 3 else 1
    except ValueError as exc:
        raise ValueError(f"Video tile must contain integer dimensions, got: {tile!r}") from exc
    if columns < 1 or rows < 1 or pages < 1:
        raise ValueError(f"Video tile dimensions must be positive, got: {tile!r}")
    return columns, rows, pages


def video_tile_text(columns: int, rows: int, pages: int) -> str:
    return f"{columns}x{rows}x{pages}"


def video_sheet_output_files(out_file: Path, sheet_count: int) -> list[Path]:
    sheet_count = max(1, sheet_count)
    if sheet_count == 1:
        return [out_file]
    suffix = out_file.suffix
    stem = out_file.name[:-len(suffix)] if suffix else out_file.name
    return [out_file.with_name(f"{stem}.page-{page:03d}{suffix}") for page in range(1, sheet_count + 1)]


def video_sheet_artifact_path(out_file: Path, sheet_count: int) -> str:
    if sheet_count <= 1:
        return path_text(out_file)
    suffix = out_file.suffix
    stem = out_file.name[:-len(suffix)] if suffix else out_file.name
    return path_text(out_file.with_name(f"{stem}.page-%03d{suffix}"))


def probe_video_duration_seconds(video: Path, options: Options) -> Optional[float]:
    if options.no_ffprobe or not command_available(options.ffprobe):
        return None
    probe = ffprobe_json(video, options.ffprobe, options.timeout)
    duration = _float_or_none(extract_media_summary(probe)["duration_seconds"])
    if duration is not None and duration > 0:
        return duration
    return None


def video_duration_seconds(conn, source_file_id: int, video: Path, options: Options) -> Optional[float]:
    row = db_execute(
        conn,
        "SELECT duration_seconds FROM media_metadata WHERE file_id=?",
        (source_file_id,),
    ).fetchone()
    if row is not None:
        duration = _float_or_none(row[0])
        if duration is not None and duration > 0:
            return duration

    if options.dry_run or options.no_ffprobe or not command_available(options.ffprobe):
        return None

    return probe_video_duration_seconds(video, options)


def video_montage_timestamps(
    duration_seconds: float,
    thumbnail_count: int,
    minimum_step_seconds: float = 0.0,
) -> tuple[list[float], float]:
    if thumbnail_count < 1:
        raise ValueError("Thumbnail count must be positive.")
    natural_step = max(0.000001, round(duration_seconds / thumbnail_count, 6))
    minimum_step = max(0.0, round(float(minimum_step_seconds), 6))
    step_seconds = max(natural_step, minimum_step)
    max_timestamp = max(0.0, duration_seconds - 0.000001)
    if minimum_step > 0 and natural_step < minimum_step:
        thumbnail_count = min(thumbnail_count, max(1, int(math.floor(max_timestamp / step_seconds)) + 1))
    timestamps = [min(round(i * step_seconds, 6), max_timestamp) for i in range(thumbnail_count)]
    return timestamps, step_seconds


def format_ffmpeg_timestamp(seconds: float) -> str:
    seconds = max(0.0, seconds)
    whole_seconds = int(seconds)
    microseconds = int(round((seconds - whole_seconds) * 1_000_000))
    if microseconds == 1_000_000:
        whole_seconds += 1
        microseconds = 0
    hours, remainder = divmod(whole_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{microseconds:06d}"


def ffmpeg_filter_escape(value: str) -> str:
    return (
        value
        .replace("\\", "/")
        .replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
    )


def ffmpeg_drawtext_fontfile() -> Optional[str]:
    if platform.system().lower() != "windows":
        return None
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    for font_name in ("arial.ttf", "segoeui.ttf", "calibri.ttf"):
        font_file = windir / "Fonts" / font_name
        if path_exists(font_file):
            return native_path(font_file)
    return None


def ffmpeg_drawtext_filter(label: str, width: int) -> str:
    escaped_label = ffmpeg_filter_escape(label)
    fontfile = ffmpeg_drawtext_fontfile()
    fontfile_option = f"fontfile='{ffmpeg_filter_escape(fontfile)}':" if fontfile else ""
    font_size = max(12, min(32, width // 18))
    return (
        "drawtext="
        f"{fontfile_option}"
        f"text='{escaped_label}':"
        f"fontsize={font_size}:"
        "fontcolor=white:"
        "box=1:"
        "boxcolor=black@0.65:"
        "boxborderw=4:"
        "x=6:"
        "y=h-th-6"
    )


def run_native_result(exe: str, args: Sequence[str], timeout: Optional[int] = None) -> subprocess.CompletedProcess[str]:
    try:
        return run_native(exe, args, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess([exe, *args], 1, "", repr(exc))


def build_ffmpeg_video_sheet_args(
    video: Path,
    out_file: Path,
    thumbnail_width: int,
    tile: str,
    timestamps: Sequence[float],
) -> list[str]:
    args: list[str] = ["-hide_banner", "-y"]
    labels = [format_ffmpeg_timestamp(timestamp) for timestamp in timestamps]
    for label in labels:
        args.extend(["-ss", label, "-i", native_path(video)])

    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for index, label in enumerate(labels):
        out_name = f"v{index}"
        filter_parts.append(
            f"[{index}:v]trim=end_frame=1,setpts=PTS-STARTPTS,"
            f"scale={thumbnail_width}:-1,{ffmpeg_drawtext_filter(label, thumbnail_width)}[{out_name}]"
        )
        concat_inputs.append(f"[{out_name}]")
    filter_parts.append(
        f"{''.join(concat_inputs)}concat=n={len(timestamps)}:v=1:a=0,"
        f"tile={tile}[out]"
    )
    args.extend([
        "-filter_complex", ";".join(filter_parts),
        "-map", "[out]",
        "-frames:v", "1",
        "-update", "1",
        native_path(out_file),
    ])
    return args


def build_ffmpeg_thumbnail_args(
    video: Path,
    out_file: Path,
    thumbnail_width: int,
    timestamp: float,
    overlay_timestamp: bool,
) -> list[str]:
    label = format_ffmpeg_timestamp(timestamp)
    vf = f"scale={thumbnail_width}:-1"
    if overlay_timestamp:
        vf = f"{vf},{ffmpeg_drawtext_filter(label, thumbnail_width)}"
    return [
        "-hide_banner", "-y",
        "-ss", label,
        "-i", native_path(video),
        "-map", "0:v:0",
        "-frames:v", "1",
        "-update", "1",
        "-vf", vf,
        native_path(out_file),
    ]


def build_magick_video_sheet_args(
    thumb_files: Sequence[Path],
    timestamps: Sequence[float],
    tile: str,
    out_file: Path,
    labels_needed: bool,
) -> list[str]:
    args: list[str] = ["montage"]
    if labels_needed:
        args.extend(["-background", "#000000", "-fill", "white", "-pointsize", "14"])
        for thumb, timestamp in zip(thumb_files, timestamps):
            args.extend(["-label", format_ffmpeg_timestamp(timestamp), native_path(thumb)])
    else:
        args.extend(native_path(thumb) for thumb in thumb_files)
    args.extend([
        "-mode", "concatenate",
        "-tile", tile,
        "-background", "#000000",
        native_path(out_file),
    ])
    return args


def video_sheet_command_record(
    commands: Sequence[Sequence[str]],
    output_files: Sequence[Path],
    columns: int,
    rows: int,
    pages: int,
    step_seconds: float,
    requested_frames: int,
    actual_frames: int,
    minimum_step_seconds: float,
) -> dict[str, object]:
    return {
        "method": "ffmpeg-thumbnails-magick-montage",
        "video_tile": video_tile_text(columns, rows, pages),
        "page_tile": f"{columns}x{rows}",
        "requested_frames": requested_frames,
        "actual_frames": actual_frames,
        "step_seconds": step_seconds,
        "minimum_step_seconds": minimum_step_seconds,
        "output_files": [path_text(path) for path in output_files],
        "commands": [list(command) for command in commands],
    }


def generate_video_sheet_with_magick(
    video: Path,
    out_files: Sequence[Path],
    thumbnail_width: int,
    page_tile: str,
    page_capacity: int,
    timestamps: Sequence[float],
    options: Options,
    progress: Optional[ProgressCallback] = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    commands: list[list[str]] = []
    with tempfile.TemporaryDirectory(prefix="archive-montage-video-") as tmp:
        tmp_dir = Path(tmp)
        thumb_files = [tmp_dir / f"thumb-{index + 1:03d}.jpg" for index in range(len(timestamps))]

        result: subprocess.CompletedProcess[str] = subprocess.CompletedProcess([], 0, "", "")
        overlay_timestamp = True
        for attempt in range(2):
            overlay_timestamp = attempt == 0
            if progress is not None:
                suffix = " with timestamp overlay" if overlay_timestamp else " without timestamp overlay"
                progress(f"Extracting {len(timestamps)} thumbnails{suffix}")
            failed = False
            for index, (thumb_file, timestamp) in enumerate(zip(thumb_files, timestamps), start=1):
                if progress is not None:
                    progress(f"Thumbnail {index}/{len(timestamps)} at {format_ffmpeg_timestamp(timestamp)}\r")
                thumb_args = build_ffmpeg_thumbnail_args(video, thumb_file, thumbnail_width, timestamp, overlay_timestamp)
                commands.append([options.ffmpeg, *thumb_args])
                result = run_native_result(options.ffmpeg, thumb_args, timeout=options.timeout)
                if result.returncode != 0:
                    failed = True
                    break
            if not failed:
                break
        else:
            return result, commands

        if progress is not None:
            progress("Assembling sheet with ImageMagick")
        page_capacity = max(1, page_capacity)
        for page_index, page_out_file in enumerate(out_files):
            start = page_index * page_capacity
            end = start + page_capacity
            page_thumb_files = thumb_files[start:end]
            page_timestamps = timestamps[start:end]
            if not page_thumb_files:
                continue
            ensure_dir(page_out_file.parent)
            magick_args = build_magick_video_sheet_args(
                page_thumb_files,
                page_timestamps,
                page_tile,
                page_out_file,
                labels_needed=not overlay_timestamp,
            )
            commands.append([options.magick, *magick_args])
            result = run_native_result(options.magick, magick_args, timeout=options.timeout)
            if result.returncode != 0:
                break
        return result, commands


def generate_video_sheet_with_magick_fallback(
    video: Path,
    out_file: Path,
    thumbnail_width: int,
    tile: str,
    timestamps: Sequence[float],
    options: Options,
    progress: Optional[ProgressCallback] = None,
) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    return generate_video_sheet_with_magick(
        video,
        [out_file],
        thumbnail_width,
        tile,
        len(timestamps),
        timestamps,
        options,
        progress,
    )


def insert_generated_artifact(
    conn,
    scan_id: str,
    source_file_id: Optional[int],
    artifact_type: str,
    artifact_path: Path | str,
    command,
    result: subprocess.CompletedProcess[str],
) -> None:
    artifact_path_text = path_text(artifact_path) if isinstance(artifact_path, Path) else artifact_path
    db_execute(
        conn,
        """
        INSERT INTO generated_artifacts
        (scan_id, source_file_id, artifact_type, artifact_path, command, exit_code, stdout, stderr, created_time_utc)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan_id,
            source_file_id,
            artifact_type,
            artifact_path_text,
            json.dumps(command, ensure_ascii=False),
            result.returncode,
            result.stdout,
            result.stderr,
            utc_now_iso(),
        ),
    )


def normalize_archive_format(value: str) -> str:
    normalized = value.strip().lower().lstrip(".")
    if normalized not in ARCHIVE_FORMAT_SUFFIXES:
        choices = ", ".join(ARCHIVE_FORMAT_SUFFIXES)
        raise ValueError(f"Archive format must be one of: {choices}")
    return normalized


def archive_format_arg(value: str) -> str:
    try:
        return normalize_archive_format(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def non_negative_float_arg(value: str) -> float:
    try:
        result = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected a number, got: {value!r}") from exc
    if result < 0:
        raise argparse.ArgumentTypeError("Value must be zero or greater.")
    return result


def archive_suffix_for_format(archive_format: str) -> str:
    return ARCHIVE_FORMAT_SUFFIXES[normalize_archive_format(archive_format)]


def archive_dir_for(source_dir: Path, root: Path, output_dir: Path) -> Path:
    rel = safe_relative(safe_resolve_path(source_dir), safe_resolve_path(root))
    safe_rel = Path(rel) if rel not in (".", "") else Path("root")
    return output_dir / "archive" / safe_rel


def archive_path_for_video(video: Path, root: Path, output_dir: Path, archive_format: str) -> Path:
    return archive_dir_for(video.parent, root, output_dir) / f"{video.name}{archive_suffix_for_format(archive_format)}"


def build_7z_tar_args(input_file: Path, output_file: Path) -> list[str]:
    return ["a", "-y", "-ttar", native_path(output_file), input_file.name]


def build_7z_compression_args(tar_file: Path, output_file: Path, archive_format: str) -> list[str]:
    archive_format = normalize_archive_format(archive_format)
    compressor = ARCHIVE_COMPRESSOR_SWITCHES.get(archive_format)
    if compressor is None:
        raise ValueError(f"Archive format does not need a compression step: {archive_format}")
    return ["a", "-y", compressor, native_path(output_file), tar_file.name]


def archive_step_record(seven_zip: str, args: Sequence[str], cwd: Path) -> dict[str, object]:
    return {
        "cwd": path_text(cwd),
        "command": [seven_zip, *args],
    }


def archive_command_record(steps: Sequence[dict[str, object]], delete_source: bool) -> dict[str, object]:
    record: dict[str, object] = {"steps": list(steps)}
    if delete_source:
        record["delete_source_after_archive"] = True
    return record


def combine_archive_results(command: object, results: Sequence[subprocess.CompletedProcess[str]]) -> subprocess.CompletedProcess[str]:
    if not results:
        return subprocess.CompletedProcess(command, 0, "", "")
    stdout = "\n".join(result.stdout.strip() for result in results if result.stdout.strip())
    stderr = "\n".join(result.stderr.strip() for result in results if result.stderr.strip())
    return subprocess.CompletedProcess(command, results[-1].returncode, stdout, stderr)


def archive_video_file_with_7z(
    video: Path,
    archive_file: Path,
    archive_format: str,
    seven_zip: str = "7z",
    timeout: Optional[int] = None,
    dry_run: bool = False,
    delete_source: bool = False,
    progress: Optional[ProgressCallback] = None,
) -> tuple[subprocess.CompletedProcess[str], object]:
    try:
        archive_format = normalize_archive_format(archive_format)
    except ValueError as exc:
        return subprocess.CompletedProcess([], 2, "", str(exc)), {}

    if comparable_path_text(video) == comparable_path_text(archive_file):
        return subprocess.CompletedProcess([], 2, "", "Archive output path must differ from the source video."), {}

    steps: list[dict[str, object]] = []

    def add_step(args: list[str], cwd: Path) -> None:
        steps.append(archive_step_record(seven_zip, args, cwd))

    def run_step(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        add_step(args, cwd)
        return run_native(seven_zip, args, cwd=cwd, timeout=timeout)

    if archive_format == "tar":
        tar_args = build_7z_tar_args(video, archive_file)
        add_step(tar_args, video.parent)
    else:
        dry_run_tar = archive_file.with_name(f".{archive_file.name}.tmp.tar")
        add_step(build_7z_tar_args(video, dry_run_tar), video.parent)
        add_step(build_7z_compression_args(dry_run_tar, archive_file, archive_format), dry_run_tar.parent)

    if dry_run:
        command = archive_command_record(steps, delete_source)
        return subprocess.CompletedProcess(command, 0, "DRY RUN", ""), command

    if not command_available(seven_zip):
        command = archive_command_record(steps, delete_source)
        return subprocess.CompletedProcess(command, 1, "", f"7z not found: {seven_zip}"), command

    ensure_dir(archive_file.parent)
    results: list[subprocess.CompletedProcess[str]] = []

    if archive_format == "tar":
        if progress is not None:
            progress(f"Creating {archive_format} archive with 7z")
        steps.clear()
        results.append(run_step(build_7z_tar_args(video, archive_file), video.parent))
    else:
        with tempfile.TemporaryDirectory(prefix="archive-montage-7z-") as tmp:
            tmp_dir = Path(tmp)
            temp_tar = tmp_dir / f"{video.name}.tar"
            steps.clear()
            if progress is not None:
                progress("Creating temporary tar with 7z")
            tar_result = run_step(build_7z_tar_args(video, temp_tar), video.parent)
            results.append(tar_result)
            if tar_result.returncode == 0:
                if progress is not None:
                    progress(f"Compressing tar as {archive_format} with 7z")
                results.append(run_step(build_7z_compression_args(temp_tar, archive_file, archive_format), tmp_dir))

    command = archive_command_record(steps, delete_source)
    result = combine_archive_results(command, results)

    if result.returncode == 0 and delete_source:
        try:
            if path_exists(video):
                os.remove(native_path(video))
        except OSError as exc:
            stderr = "\n".join(part for part in (result.stderr, f"Archived but failed to delete source: {exc}") if part)
            result = subprocess.CompletedProcess(result.args, 1, result.stdout, stderr)

    if progress is not None:
        if result.returncode == 0:
            progress("Archive complete")
        else:
            progress("Archive failed")
    return result, command


def generate_video_thumbnail_sheet(
    video: Path,
    out_file: Path,
    options: Options,
    duration_seconds: Optional[float] = None,
    progress: Optional[ProgressCallback] = None,
) -> tuple[subprocess.CompletedProcess[str], object]:
    if not command_available(options.ffmpeg):
        return (
            subprocess.CompletedProcess([], 1, "", f"ffmpeg not found: {options.ffmpeg}"),
            [],
        )
    if not command_available(options.magick):
        return (
            subprocess.CompletedProcess([], 1, "", f"magick not found: {options.magick}"),
            [],
        )

    ensure_dir(out_file.parent)
    try:
        columns, rows, pages = parse_video_tile_dimensions(options.video_tile)
    except ValueError as exc:
        return subprocess.CompletedProcess([], 2, "", str(exc)), []

    page_capacity = columns * rows
    requested_thumbnail_count = page_capacity * pages
    if duration_seconds is None:
        if progress is not None:
            progress("Reading video duration with ffprobe")
        if options.dry_run:
            duration_seconds = probe_video_duration_seconds(video, options) or float(requested_thumbnail_count)
        else:
            duration_seconds = probe_video_duration_seconds(video, options)
    if duration_seconds is None:
        return (
            subprocess.CompletedProcess(
                [],
                1,
                "",
                "Unable to determine video duration; ffprobe metadata is required for duration-based thumbnails.",
            ),
            [],
        )

    timestamps, step_seconds = video_montage_timestamps(
        duration_seconds,
        requested_thumbnail_count,
        options.minimum_step_seconds,
    )
    actual_pages = max(1, math.ceil(len(timestamps) / page_capacity))
    out_files = video_sheet_output_files(out_file, actual_pages)
    page_tile = f"{columns}x{rows}"
    if progress is not None:
        progress(
            f"Preparing {len(timestamps)} thumbnails "
            f"({video_tile_text(columns, rows, pages)}, step {step_seconds:.6f}s, width {options.video_scale_width}px)"
        )

    if options.dry_run:
        tmp_dir = Path("archive-montage-video-temp")
        thumb_files = [tmp_dir / f"thumb-{index + 1:03d}.jpg" for index in range(len(timestamps))]
        commands: list[list[str]] = [
            [options.ffmpeg, *build_ffmpeg_thumbnail_args(video, thumb_file, options.video_scale_width, timestamp, True)]
            for thumb_file, timestamp in zip(thumb_files, timestamps)
        ]
        for page_index, page_out_file in enumerate(out_files):
            start = page_index * page_capacity
            end = start + page_capacity
            page_thumb_files = thumb_files[start:end]
            page_timestamps = timestamps[start:end]
            if page_thumb_files:
                commands.append([
                    options.magick,
                    *build_magick_video_sheet_args(page_thumb_files, page_timestamps, page_tile, page_out_file, labels_needed=False),
                ])
        command = video_sheet_command_record(
            commands,
            out_files,
            columns,
            rows,
            pages,
            step_seconds,
            requested_thumbnail_count,
            len(timestamps),
            options.minimum_step_seconds,
        )
        if progress is not None:
            progress("Dry run: built FFmpeg thumbnail plus ImageMagick montage commands")
        return subprocess.CompletedProcess(command, 0, "DRY RUN", ""), command

    if progress is not None:
        progress("Generating sheet with FFmpeg thumbnails plus ImageMagick")
    result, commands = generate_video_sheet_with_magick(
        video,
        out_files,
        options.video_scale_width,
        page_tile,
        page_capacity,
        timestamps,
        options,
        progress,
    )
    command: object = video_sheet_command_record(
        commands,
        out_files,
        columns,
        rows,
        pages,
        step_seconds,
        requested_thumbnail_count,
        len(timestamps),
        options.minimum_step_seconds,
    )

    if progress is not None:
        if result.returncode == 0:
            progress("Thumbnail sheet complete")
        else:
            progress("Thumbnail sheet failed")
    return result, command


def generate_video_montage(conn: sqlite3.Connection, scan_id: str, source_file_id: int, video: Path, root: Path, options: Options) -> None:
    if options.no_video_montage or options.scan_only:
        return
    require_commands(options.ffmpeg, options.ffprobe, options.magick)
    out_dir = artifact_dir_for(video.parent, root, options.output_dir)
    out_file = out_dir / f"{video.name}.jpg"
    duration_seconds = video_duration_seconds(conn, source_file_id, video, options)
    result, command = generate_video_thumbnail_sheet(
        video,
        out_file,
        options,
        duration_seconds,
        progress=lambda message: print(f"  {message}", flush=True),
    )
    artifact_path: Path | str = out_file
    if isinstance(command, dict):
        output_files = command.get("output_files")
        if isinstance(output_files, list):
            artifact_path = output_files[0] if len(output_files) == 1 else video_sheet_artifact_path(out_file, len(output_files))
    insert_generated_artifact(
        conn,
        scan_id,
        source_file_id,
        "video_montage",
        artifact_path,
        command,
        result,
    )


def generate_video_archive(conn: sqlite3.Connection, scan_id: str, source_file_id: int, video: Path, root: Path, options: Options) -> None:
    if options.archive_format is None or options.scan_only:
        return
    require_commands(options.seven_zip)
    out_file = archive_path_for_video(video, root, options.output_dir, options.archive_format)
    result, command = archive_video_file_with_7z(
        video,
        out_file,
        options.archive_format,
        seven_zip=options.seven_zip,
        timeout=options.timeout,
        dry_run=options.dry_run,
        delete_source=options.delete_source_after_archive,
        progress=lambda message: print(f"  {message}", flush=True),
    )
    insert_generated_artifact(
        conn,
        scan_id,
        source_file_id,
        "video_archive",
        out_file,
        command,
        result,
    )
    if result.returncode != 0 and result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr, flush=True)


def chunks(items: Sequence[Path], size: int) -> Iterable[Sequence[Path]]:
    size = max(1, size)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def generate_image_montage_page(
    conn: sqlite3.Connection,
    scan_id: str,
    root: Path,
    source_dir: Path,
    page_files: Sequence[Path],
    page_num: int,
    options: Options,
) -> None:
    if options.no_image_montage or options.scan_only:
        return
    if not page_files:
        return
    require_commands(options.magick)
    out_dir = artifact_dir_for(source_dir, root, options.output_dir)
    ensure_dir(out_dir)
    out_file = out_dir / f"montage-{page_num:03d}.jpg"
    args: list[str] = ["montage"]
    for image in page_files:
        # ImageMagick geometry suffix is intentionally a separate path-like token.
        args.append(f"{native_path(image)}[{options.image_geometry}]")
    args.extend([
        "-auto-orient",
        "-mode", "concatenate",
        "-set", "label", "%f",
        "-tile", options.image_tile,
        "-background", "#AB82FF",
        native_path(out_file),
    ])
    if options.dry_run:
        result = subprocess.CompletedProcess([options.magick, *args], 0, "DRY RUN", "")
    else:
        result = run_native(options.magick, args, timeout=options.timeout)
    db_execute(
        conn,
        """
        INSERT INTO generated_artifacts
        (scan_id, source_file_id, artifact_type, artifact_path, command, exit_code, stdout, stderr, created_time_utc)
        VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            scan_id,
            "image_montage",
            path_text(out_file),
            json.dumps([options.magick, *args], ensure_ascii=False),
            result.returncode,
            result.stdout,
            result.stderr,
            utc_now_iso(),
        ),
    )


@dataclass
class ImageMontageState:
    buffers: dict[Path, list[Path]] = field(default_factory=dict)
    next_page_numbers: dict[Path, int] = field(default_factory=dict)
    source_count: int = 0

    def add(self, image: Path, root: Path, options: Options) -> Optional[tuple[Path, int, list[Path]]]:
        self.source_count += 1
        if options.no_image_montage or options.scan_only:
            return None
        source_dir = image.parent if options.per_directory_montage else root
        buffer = self.buffers.setdefault(source_dir, [])
        buffer.append(image)
        if len(buffer) >= max(1, options.image_page_size):
            return self._take_page(source_dir)
        return None

    def flush_remaining(self) -> Iterable[tuple[Path, int, list[Path]]]:
        for source_dir in sorted(self.buffers, key=path_text):
            if self.buffers[source_dir]:
                yield self._take_page(source_dir)

    def _take_page(self, source_dir: Path) -> tuple[Path, int, list[Path]]:
        page_num = self.next_page_numbers.get(source_dir, 1)
        self.next_page_numbers[source_dir] = page_num + 1
        page_files = list(self.buffers[source_dir])
        self.buffers[source_dir].clear()
        return source_dir, page_num, page_files


def generate_image_montages(conn: sqlite3.Connection, scan_id: str, root: Path, image_files: Sequence[Path], options: Options) -> None:
    if options.no_image_montage or options.scan_only:
        return
    if not image_files:
        return

    by_dir: dict[Path, list[Path]] = {}
    if options.per_directory_montage:
        for p in image_files:
            by_dir.setdefault(p.parent, []).append(p)
    else:
        by_dir[root] = list(image_files)

    for source_dir, files in by_dir.items():
        for page_num, page_files in enumerate(chunks(files, options.image_page_size), start=1):
            generate_image_montage_page(conn, scan_id, root, source_dir, page_files, page_num, options)


def parse_ext_list(value: Optional[str]) -> Optional[set[str]]:
    if not value:
        return None
    result = set()
    for item in value.split(","):
        item = item.strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = "." + item
        result.add(item)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cross-platform archival scanner and montage generator.")
    parser.add_argument("--root", type=Path, help="Root folder to scan/process. Required unless --video-file is used.")
    parser.add_argument("--video-file", type=Path, help="Generate one video thumbnail sheet and exit without scanning or writing SQLite metadata.")
    parser.add_argument("--video-output", "--thumbnail-sheet", dest="video_output", type=Path, help="Output JPG path for --video-file. Default: <video-file>.jpg, or <output-dir>/<video-name>.jpg when --output-dir is set.")
    parser.add_argument("--db", type=Path, help="SQLite fallback database path. Default: <root>/archive_inventory.sqlite")
    parser.add_argument("--env-file", type=Path, help="Path to a .env file with MariaDB settings. Default: first .env found in current folder, root, or script folder.")
    parser.add_argument("--database-backend", choices=("auto", "sqlite", "mariadb"), default="auto", help="Metadata database backend. Default: auto uses MariaDB when .env is usable, otherwise SQLite.")
    parser.add_argument("--output-dir", type=Path, help="Base folder for archive/ and montages/ output trees. Default: <root>")
    parser.add_argument("--scan-only", action="store_true", help="Record SQLite metadata only; do not generate montages.")
    parser.add_argument("--montage-only", action="store_true", help="Generate montages only; still records minimal scan rows for artifact linkage.")
    parser.add_argument("--no-hash", action="store_true", help="Skip SHA256 hashing.")
    parser.add_argument("--blake2b", action="store_true", help="Also compute BLAKE2b checksums.")
    parser.add_argument("--no-ffprobe", action="store_true", help="Skip ffprobe media metadata.")
    parser.add_argument("--no-magick-identify", action="store_true", help="Skip ImageMagick identify metadata.")
    parser.add_argument("--no-video-montage", action="store_true", help="Do not generate video contact sheets.")
    parser.add_argument("--no-image-montage", action="store_true", help="Do not generate image contact sheets.")
    parser.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=True, help="Walk recursively. Default: true.")
    parser.add_argument("--per-directory-montage", action=argparse.BooleanOptionalAction, default=True, help="Create image montages per source directory. Default: true.")
    parser.add_argument("--video-fps", default="9999", help="Deprecated; video montages now sample by duration and tile count.")
    parser.add_argument("--video-thumbnail-width", "--video-scale-width", dest="video_scale_width", type=int, default=640, help="Video thumbnail width in horizontal pixels; vertical size is auto (-1). Default: 640.")
    parser.add_argument("--video-tile", default="15x15", help="Video tile layout as columns x rows x pages; pages defaults to 1. Accepts 15x15, 15x15x2, or 15*15*2. Default: 15x15.")
    parser.add_argument("--minimum-step-seconds", "--min-step-seconds", "--video-min-step", dest="minimum_step_seconds", type=non_negative_float_arg, default=0.0, help="Minimum seconds between sampled video frames. If duration/(columns*rows*pages) is smaller, fewer frames are sampled at this interval. Default: 0.")
    parser.add_argument("--archive-format", "--archive-type", dest="archive_format", type=archive_format_arg, default=None, metavar="FORMAT", help="Archive videos with 7z using tar, tar.gz, tar.xz, or tar.bz2. When used with --root, each scanned video gets its own archive. When used with --video-file, that video is archived.")
    parser.add_argument("--archive-output", type=Path, help="Output archive path for --video-file with --archive-format. Default: <video-file>.<format>, or <output-dir>/<video-name>.<format> when --output-dir is set.")
    parser.add_argument("--delete-source-after-archive", "--archive-delete-source", "--delete-source", dest="delete_source_after_archive", action="store_true", help="Delete a source video only after its 7z archive succeeds.")
    parser.add_argument("--image-tile", default="15x15", help="ImageMagick montage tile layout. Default: 15x15.")
    parser.add_argument("--image-geometry", default="300x300>", help="Image resize geometry before montage. Default: 300x300>.")
    parser.add_argument("--image-page-size", type=int, default=225, help="Images per montage page. Default: 225.")
    parser.add_argument("--ffmpeg", default="ffmpeg", help="ffmpeg executable name/path.")
    parser.add_argument("--ffprobe", default="ffprobe", help="ffprobe executable name/path.")
    parser.add_argument("--magick", default="magick", help="ImageMagick executable name/path.")
    parser.add_argument("--seven-zip", "--7z", dest="seven_zip", default="7z", help="7z executable name/path. Default: 7z.")
    parser.add_argument("--timeout", type=int, default=3600, help="Per-command timeout in seconds. Default: 3600.")
    parser.add_argument("--include-exts", default=None, help="Comma-separated extension allowlist, e.g. .mp4,.jpg. Default: scan all non-excluded files.")
    parser.add_argument("--exclude-exts", default=",".join(sorted(DEFAULT_EXCLUDE_EXTENSIONS)), help="Comma-separated extension blocklist.")
    parser.add_argument("--exclude-names", default=",".join(sorted(DEFAULT_EXCLUDE_NAMES)), help="Comma-separated filename blocklist.")
    parser.add_argument("--dry-run", action="store_true", help="Do not run ffmpeg/magick/7z commands; record intended commands.")
    return parser


def options_from_args(args: argparse.Namespace, root: Path, db: Path, output_dir: Path) -> Options:
    return Options(
        root=root,
        db=db,
        output_dir=output_dir,
        scan_only=args.scan_only,
        montage_only=args.montage_only,
        no_hash=args.no_hash,
        blake2b=args.blake2b,
        no_ffprobe=args.no_ffprobe,
        no_magick_identify=args.no_magick_identify,
        no_video_montage=args.no_video_montage,
        no_image_montage=args.no_image_montage,
        recursive=args.recursive,
        per_directory_montage=args.per_directory_montage,
        video_fps=args.video_fps,
        video_scale_width=args.video_scale_width,
        video_tile=args.video_tile,
        minimum_step_seconds=args.minimum_step_seconds,
        image_tile=args.image_tile,
        image_geometry=args.image_geometry,
        image_page_size=args.image_page_size,
        ffmpeg=args.ffmpeg,
        ffprobe=args.ffprobe,
        magick=args.magick,
        seven_zip=args.seven_zip,
        archive_format=args.archive_format,
        delete_source_after_archive=args.delete_source_after_archive,
        timeout=args.timeout,
        include_exts=parse_ext_list(args.include_exts),
        exclude_exts=parse_ext_list(args.exclude_exts) or set(),
        exclude_names={x.strip().lower() for x in args.exclude_names.split(",") if x.strip()},
        dry_run=args.dry_run,
    )


def output_path_for_single_video(args: argparse.Namespace, video: Path) -> Path:
    if args.video_output is not None:
        return safe_resolve_path(args.video_output)
    if args.output_dir is not None:
        return safe_resolve_path(safe_resolve_path(args.output_dir) / f"{video.name}.jpg")
    return safe_resolve_path(video.with_name(f"{video.name}.jpg"))


def output_path_for_single_video_archive(args: argparse.Namespace, video: Path) -> Path:
    if args.archive_format is None:
        raise ValueError("Archive output requires --archive-format.")
    if args.archive_output is not None:
        return safe_resolve_path(args.archive_output)
    suffix = archive_suffix_for_format(args.archive_format)
    if args.output_dir is not None:
        return safe_resolve_path(safe_resolve_path(args.output_dir) / f"{video.name}{suffix}")
    return safe_resolve_path(video.with_name(f"{video.name}{suffix}"))


def process_single_video_file(args: argparse.Namespace) -> int:
    video = safe_resolve_path(args.video_file)
    if not path_is_file(video):
        print(f"Video file is not a file: {video}", file=sys.stderr)
        return 2

    root = safe_resolve_path(args.root) if args.root else video.parent
    db = safe_resolve_path(args.db or (root / "archive_inventory.sqlite"))
    output_dir = safe_resolve_path(args.output_dir) if args.output_dir else video.parent
    options = options_from_args(args, root, db, output_dir)
    dry_run_commands: dict[str, object] = {}

    if args.no_video_montage and args.archive_format is None:
        print("Nothing to do: --no-video-montage requires --archive-format in --video-file mode.", file=sys.stderr)
        return 2

    try:
        if not args.no_video_montage:
            require_commands(options.ffmpeg, options.ffprobe, options.magick)
        if args.archive_format is not None:
            require_commands(options.seven_zip)
    except MissingDependencyError as exc:
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        return 1

    if not args.no_video_montage:
        out_file = output_path_for_single_video(args, video)
        result, command = generate_video_thumbnail_sheet(
            video,
            out_file,
            options,
            progress=lambda message: print(f"[video] {message}", flush=True),
        )
        if args.dry_run:
            dry_run_commands["video_sheet"] = command
        elif result.stdout.strip():
            print(result.stdout.strip())
        if result.returncode != 0:
            if result.stderr.strip():
                print(result.stderr.strip(), file=sys.stderr)
            return result.returncode or 1

        output_files = command.get("output_files") if isinstance(command, dict) else None
        if isinstance(output_files, list) and len(output_files) > 1:
            print("Thumbnail sheets:")
            for output_file in output_files:
                print(f"  {output_file}")
        else:
            print(f"Thumbnail sheet: {out_file}")

    if args.archive_format is not None:
        archive_file = output_path_for_single_video_archive(args, video)
        result, command = archive_video_file_with_7z(
            video,
            archive_file,
            args.archive_format,
            seven_zip=args.seven_zip,
            timeout=args.timeout,
            dry_run=args.dry_run,
            delete_source=args.delete_source_after_archive,
            progress=lambda message: print(f"[archive] {message}", flush=True),
        )
        if args.dry_run:
            dry_run_commands["video_archive"] = command
        elif result.stdout.strip():
            print(result.stdout.strip())
        if result.returncode != 0:
            if result.stderr.strip():
                print(result.stderr.strip(), file=sys.stderr)
            return result.returncode or 1

        print(f"Archive: {archive_file}")
        if args.delete_source_after_archive and not args.dry_run:
            print(f"Deleted source: {video}")

    if args.dry_run and dry_run_commands:
        print(json.dumps(dry_run_commands, ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.delete_source_after_archive and args.archive_format is None:
        print("--delete-source-after-archive requires --archive-format.", file=sys.stderr)
        return 2
    if args.archive_output is not None and args.video_file is None:
        print("--archive-output can only be used with --video-file.", file=sys.stderr)
        return 2
    if args.video_file is not None:
        return process_single_video_file(args)

    if args.root is None:
        print("Root is required unless --video-file is used.", file=sys.stderr)
        return 2

    root = safe_resolve_path(args.root)
    if not path_is_dir(root):
        print(f"Root is not a directory: {root}", file=sys.stderr)
        return 2

    db = safe_resolve_path(args.db or (root / "archive_inventory.sqlite"))
    output_dir = safe_resolve_path(args.output_dir or root)
    ensure_dir(db.parent)
    ensure_dir(output_dir)

    options = options_from_args(args, root, db, output_dir)

    scan_id = str(uuid.uuid4())
    started = utc_now_iso()
    image_montages = ImageMontageState()
    count = 0
    metadata_db_description = f"SQLite {db}"

    with closing(open_metadata_database(root, db, args.env_file, args.database_backend)) as conn:
        metadata_db_description = getattr(conn, "description", metadata_db_description)
        if db_backend(conn) == "sqlite":
            db_execute(conn, "PRAGMA foreign_keys=ON")
        init_database(conn)
        db_execute(
            conn,
            """
            INSERT INTO scans
            (id, scan_started_utc, root_path, scanner_version, hostname, username, platform,
             python_version, ffmpeg_available, ffprobe_available, magick_available)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan_id,
                started,
                path_text(root),
                SCANNER_VERSION,
                socket.gethostname(),
                getpass.getuser(),
                platform.platform(),
                sys.version,
                int(command_available(options.ffmpeg)),
                int(command_available(options.ffprobe)),
                int(command_available(options.magick)),
            ),
        )
        db_commit(conn)

        try:
            for path in iter_paths(root, options.recursive):
                if not should_include(path, options):
                    continue
                if not path_exists(path) and not path_is_symlink(path):
                    continue
                if path_is_file(path):
                    check_file_dependencies(path, options)
                file_id = insert_file_record(conn, scan_id, root, path, options)
                if file_id == 0:
                    continue
                count += 1
                if path_is_file(path):
                    ext = path.suffix.lower()
                    if not options.montage_only:
                        insert_media_metadata(conn, file_id, path, options)
                    if ext in VIDEO_EXTENSIONS:
                        if not options.no_video_montage and not options.scan_only:
                            db_commit(conn)
                            print(f"Video montage: {path}", flush=True)
                            generate_video_montage(conn, scan_id, file_id, path, root, options)
                            db_commit(conn)
                        if options.archive_format is not None and not options.scan_only:
                            db_commit(conn)
                            print(f"Video archive: {path}", flush=True)
                            generate_video_archive(conn, scan_id, file_id, path, root, options)
                            db_commit(conn)
                    elif ext in IMAGE_EXTENSIONS and not path.name.lower().startswith("montage-"):
                        page = image_montages.add(path, root, options)
                        if page is not None:
                            source_dir, page_num, page_files = page
                            db_commit(conn)
                            print(f"Image montage page {page_num}: {source_dir}", flush=True)
                            generate_image_montage_page(conn, scan_id, root, source_dir, page_files, page_num, options)
                            db_commit(conn)
                if count % 100 == 0:
                    db_commit(conn)
                    print(f"Recorded {count} paths...", flush=True)

            db_commit(conn)

            print(f"Image montage source files: {image_montages.source_count}", flush=True)
            for source_dir, page_num, page_files in image_montages.flush_remaining():
                db_commit(conn)
                print(f"Image montage page {page_num}: {source_dir}", flush=True)
                generate_image_montage_page(conn, scan_id, root, source_dir, page_files, page_num, options)
                db_commit(conn)

            db_execute(conn, "UPDATE scans SET scan_finished_utc=? WHERE id=?", (utc_now_iso(), scan_id))
            db_commit(conn)
        except MissingDependencyError as exc:
            cleanup_scan(conn, scan_id)
            print(f"Error: {exc}. Aborted scan database entries removed.", file=sys.stderr, flush=True)
            return 1

    print(f"Done. Recorded {count} paths.")
    print(f"Metadata DB: {metadata_db_description}")
    print(f"Montages: {output_dir / 'montages'}")
    if options.archive_format is not None:
        print(f"Archives: {output_dir / 'archive'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
