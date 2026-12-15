"""SQLite storage for the WBS work-item tree.

One database file holds everything the scheduler needs, so a power cut can never
leave "half a state": every cross-table transition happens inside a single
``BEGIN IMMEDIATE`` transaction, with ``synchronous=FULL`` so a committed
transaction is on disk before the caller continues.

Layout (all next to ``config.yaml``)::

    wbs.db                  main database (WAL mode)
    wbs.db-wal / wbs.db-shm runtime files (truncated on clean shutdown)
    wbs.db.bak.1 .. .bak.3  rotating physical backups (VACUUM INTO)
    wbs.corrupt-<ts>/       quarantined suspects after a failed self-check
"""

import logging
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from src.trilobite.config import get_config_dir

_log = logging.getLogger(__name__)

SCHEMA_VERSION = 4
DB_FILENAME = "wbs.db"
BACKUP_SLOTS = 3

SCHEMA_V1 = """
CREATE TABLE work_items (
  wi_number     INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_wi     INTEGER REFERENCES work_items(wi_number) ON DELETE CASCADE,
  sequence_num  INTEGER NOT NULL,
  name          TEXT    NOT NULL,
  description   TEXT    NOT NULL DEFAULT '',
  role          TEXT,
  lane          TEXT,
  status        TEXT    NOT NULL DEFAULT 'ASN'
                CHECK (status IN ('ASN','WRK','CAN','CLS')),
  is_review_wi  INTEGER NOT NULL DEFAULT 0 CHECK (is_review_wi IN (0,1)),
  review_result TEXT    CHECK (review_result IN ('passed','rejected')),
  project_id    TEXT,
  work_dir      TEXT,
  iteration     INTEGER NOT NULL DEFAULT 0,
  iteration_of  INTEGER REFERENCES work_items(wi_number),
  attention     TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  create_time   REAL    NOT NULL,
  start_time    REAL,
  complete_time REAL,
  updated_at    REAL    NOT NULL
);

CREATE INDEX idx_wi_tree      ON work_items(parent_wi, sequence_num, wi_number);
CREATE INDEX idx_wi_status    ON work_items(status);
CREATE INDEX idx_wi_project   ON work_items(project_id);
CREATE INDEX idx_wi_attention ON work_items(attention) WHERE attention IS NOT NULL;

CREATE TABLE wi_notes (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  wi_number  INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  author     TEXT    NOT NULL,
  kind       TEXT    NOT NULL,
  text       TEXT    NOT NULL,
  created_at REAL    NOT NULL
);
CREATE INDEX idx_note_wi ON wi_notes(wi_number, id);

CREATE TABLE wi_lane_sessions (
  owner_wi   INTEGER NOT NULL,             -- 0 = top-level task list (no owner WI)
  lane       TEXT    NOT NULL,
  role       TEXT    NOT NULL,
  session_id TEXT    NOT NULL,
  state      TEXT    NOT NULL DEFAULT 'idle'
             CHECK (state IN ('idle','assigned','running','stalled','stopped')),
  current_wi INTEGER REFERENCES work_items(wi_number) ON DELETE SET NULL,
  nudges     INTEGER NOT NULL DEFAULT 0,
  created_at REAL    NOT NULL,
  updated_at REAL    NOT NULL,
  PRIMARY KEY (owner_wi, lane)
);
CREATE INDEX idx_wls_session ON wi_lane_sessions(session_id);
CREATE INDEX idx_wls_current ON wi_lane_sessions(current_wi);

CREATE TABLE wbs_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE wbs_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  wi_number  INTEGER,
  session_id TEXT,
  type       TEXT NOT NULL,
  payload    TEXT,
  created_at REAL NOT NULL
);
CREATE INDEX idx_events_wi ON wbs_events(wi_number, id);
"""

SCHEMA_V2 = """
-- A WI may need other WIs to be finished first, across the tree: the work graph
-- is a DAG on top of the parent/child tree. Cascading both ways keeps the table
-- clean when a WI or its subtree is deleted.
CREATE TABLE IF NOT EXISTS wi_deps (
  wi_number   INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  requires_wi INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  created_at  REAL    NOT NULL,
  PRIMARY KEY (wi_number, requires_wi)
);
CREATE INDEX IF NOT EXISTS idx_deps_requires ON wi_deps(requires_wi);
"""

# v3: only the children of a WI are ordered, so ``sequence_num`` becomes
# nullable -- top-level items carry none. SQLite cannot relax a NOT NULL, so the
# table is rebuilt (migrate() switches foreign keys off for it, otherwise the
# DROP would cascade into wi_notes / wi_deps / wi_lane_sessions).
SCHEMA_V3 = """
CREATE TABLE work_items_v3 (
  wi_number     INTEGER PRIMARY KEY AUTOINCREMENT,
  parent_wi     INTEGER REFERENCES work_items(wi_number) ON DELETE CASCADE,
  sequence_num  INTEGER,
  name          TEXT    NOT NULL,
  description   TEXT    NOT NULL DEFAULT '',
  role          TEXT,
  lane          TEXT,
  status        TEXT    NOT NULL DEFAULT 'ASN'
                CHECK (status IN ('ASN','WRK','CAN','CLS')),
  is_review_wi  INTEGER NOT NULL DEFAULT 0 CHECK (is_review_wi IN (0,1)),
  review_result TEXT    CHECK (review_result IN ('passed','rejected')),
  project_id    TEXT,
  work_dir      TEXT,
  iteration     INTEGER NOT NULL DEFAULT 0,
  iteration_of  INTEGER REFERENCES work_items(wi_number),
  attention     TEXT,
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  create_time   REAL    NOT NULL,
  start_time    REAL,
  complete_time REAL,
  updated_at    REAL    NOT NULL
);

INSERT INTO work_items_v3
  (wi_number, parent_wi, sequence_num, name, description, role, lane, status,
   is_review_wi, review_result, project_id, work_dir, iteration, iteration_of,
   attention, attempts, last_error, create_time, start_time, complete_time, updated_at)
SELECT
   wi_number, parent_wi,
   CASE WHEN parent_wi IS NULL THEN NULL ELSE sequence_num END,
   name, description, role, lane, status, is_review_wi, review_result, project_id,
   work_dir, iteration, iteration_of, attention, attempts, last_error, create_time,
   start_time, complete_time, updated_at
FROM work_items;

DROP TABLE work_items;
ALTER TABLE work_items_v3 RENAME TO work_items;

CREATE INDEX idx_wi_tree      ON work_items(parent_wi, sequence_num, wi_number);
CREATE INDEX idx_wi_status    ON work_items(status);
CREATE INDEX idx_wi_project   ON work_items(project_id);
CREATE INDEX idx_wi_attention ON work_items(attention) WHERE attention IS NOT NULL;
"""

# v4: images attached to a WI description are rows, never parsed back out of
# the text -- a description may quote markdown image syntax as an example.
SCHEMA_V4 = """
CREATE TABLE IF NOT EXISTS wi_files (
  wi_number INTEGER NOT NULL REFERENCES work_items(wi_number) ON DELETE CASCADE,
  filename  TEXT    NOT NULL,
  name      TEXT    NOT NULL DEFAULT '',
  position  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (wi_number, filename)
);
CREATE INDEX IF NOT EXISTS idx_wi_files_wi ON wi_files(wi_number, position);
"""

MIGRATIONS: dict[int, str] = {1: SCHEMA_V1, 2: SCHEMA_V2, 3: SCHEMA_V3, 4: SCHEMA_V4}

#: Migrations that rebuild a table: they need foreign keys off (see migrate()).
REBUILD_MIGRATIONS = frozenset({3})

#: Business defaults written once when the meta table is created.
META_DEFAULTS = {"scheduler_enabled": "1", "version_counter": "0"}


def get_wbs_db_path() -> Path:
    """Path of the WBS database (next to ``config.yaml``)."""
    return get_config_dir() / DB_FILENAME


class WbsDatabase:
    """A single SQLite connection plus the transaction discipline around it."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._depth = 0

    # -- connection ---------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA wal_autocheckpoint = 200")
        conn.execute("PRAGMA journal_size_limit = 67108864")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA temp_store = MEMORY")
        self._conn = conn
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self.connect()

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    # -- transactions -------------------------------------------------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` … ``COMMIT`` (nested calls use savepoints).

        Never hold this across an ``await``: SQLite writes here are synchronous
        and the connection lives on the event-loop thread.
        """
        conn = self.connect()
        depth = self._depth
        if depth == 0:
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute(f"SAVEPOINT wbs_sp_{depth}")
        self._depth += 1
        try:
            yield conn
        except BaseException:
            self._depth -= 1
            if depth == 0:
                conn.execute("ROLLBACK")
            else:
                conn.execute(f"ROLLBACK TO wbs_sp_{depth}")
                conn.execute(f"RELEASE wbs_sp_{depth}")
            raise
        self._depth -= 1
        if depth == 0:
            conn.execute("COMMIT")
        else:
            conn.execute(f"RELEASE wbs_sp_{depth}")

    # -- schema -------------------------------------------------------
    def user_version(self) -> int:
        row = self.conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def quick_check(self) -> str:
        try:
            row = self.conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as e:  # pragma: no cover - corrupt file
            return f"error: {e}"
        return str(row[0]) if row else "unknown"

    def migrate(self) -> None:
        current = self.user_version()
        if current > SCHEMA_VERSION:
            raise RuntimeError(
                f"wbs.db schema v{current} is newer than this build (v{SCHEMA_VERSION})"
            )
        conn = self.conn
        for version in range(current + 1, SCHEMA_VERSION + 1):
            script = MIGRATIONS[version]
            rebuild = version in REBUILD_MIGRATIONS
            if rebuild:
                # Foreign keys are a no-op inside a transaction, so switch them
                # off first: dropping a table would otherwise cascade.
                conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _split_sql(script):
                    conn.execute(stmt)
                for key, value in META_DEFAULTS.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO wbs_meta(key, value) VALUES (?, ?)", (key, value)
                    )
                if rebuild:
                    dangling = conn.execute("PRAGMA foreign_key_check").fetchall()
                    if dangling:
                        raise RuntimeError(
                            f"wbs.db v{version} migration left {len(dangling)} "
                            "rows with broken references"
                        )
                conn.execute(f"PRAGMA user_version = {version}")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                if rebuild:
                    conn.execute("PRAGMA foreign_keys = ON")

    # -- backups ------------------------------------------------------
    def backup(self) -> Path | None:
        """Rotate ``wbs.db.bak.{1..3}`` and write a fresh ``.bak.1``."""
        if not self.path.exists():
            return None
        for slot in range(BACKUP_SLOTS, 1, -1):
            older = self.path.with_name(f"{DB_FILENAME}.bak.{slot - 1}")
            newer = self.path.with_name(f"{DB_FILENAME}.bak.{slot}")
            if older.exists():
                newer.unlink(missing_ok=True)
                older.rename(newer)
        target = self.path.with_name(f"{DB_FILENAME}.bak.1")
        target.unlink(missing_ok=True)
        try:
            self.conn.execute("VACUUM INTO ?", (str(target),))
        except sqlite3.Error as e:  # pragma: no cover - disk full etc.
            _log.warning("wbs backup failed: %r", e)
            return None
        return target

    def checkpoint_and_backup(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as e:  # pragma: no cover
            _log.warning("wal checkpoint failed: %r", e)
        self.backup()

    def quarantine(self) -> Path | None:
        """Move the suspect database (with WAL/SHM) into ``wbs.corrupt-<ts>/``."""
        if not self.path.exists():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = self.path.parent / f"wbs.corrupt-{stamp}"
        target.mkdir(parents=True, exist_ok=True)
        self.close()
        for suffix in ("", "-wal", "-shm"):
            src = self.path.parent / f"{DB_FILENAME}{suffix}"
            if src.exists():
                src.replace(target / src.name)
        return target


def _split_sql(script: str) -> list[str]:
    """Split a DDL script into statements (no string literals contain ';')."""
    statements = []
    for chunk in script.split(";"):
        stmt = chunk.strip()
        if stmt:
            statements.append(stmt)
    return statements


def open_database(path: Path | None = None) -> tuple[WbsDatabase, dict[str, Any]]:
    """Open (creating/migrating/repairing as needed) the WBS database.

    Returns ``(db, health)`` where ``health`` is ``{"status", "detail", "at"}``
    and ``status`` is ``ok`` / ``recovered`` / ``reset``. The caller surfaces
    anything but ``ok`` in the UI banner.
    """
    path = Path(path) if path is not None else get_wbs_db_path()
    health: dict[str, Any] = {"status": "ok", "detail": "", "at": time.time()}
    existed = path.exists()

    db = WbsDatabase(path)
    try:
        db.connect()
        check = db.quick_check()
    except sqlite3.DatabaseError as e:
        check = f"error: {e}"
    if check != "ok":
        _log.error("wbs.db self-check failed (%s); running recovery ladder", check)
        corrupt_dir = db.quarantine()
        restored = _restore_from_backup(path)
        db = WbsDatabase(path)
        db.connect()
        if restored is not None:
            health = {
                "status": "recovered",
                "detail": f"database self-check failed, restored from backup {restored.name}",
                "at": time.time(),
            }
        else:
            health = {
                "status": "reset",
                "detail": f"database was corrupt with no usable backup; started empty (old file kept in {corrupt_dir.name if corrupt_dir else '—'})",
                "at": time.time(),
            }
        if db.quick_check() != "ok":  # pragma: no cover - backup also broken
            db.quarantine()
            db = WbsDatabase(path)
            db.connect()

    if existed and health["status"] == "ok" and db.user_version() < SCHEMA_VERSION:
        db.backup()
    db.migrate()
    if health["status"] == "ok":
        db.backup()
    return db, health


def _restore_from_backup(path: Path) -> Path | None:
    """Copy the newest quick_check-clean backup over ``path`` (if any)."""
    for slot in range(1, BACKUP_SLOTS + 1):
        candidate = path.with_name(f"{DB_FILENAME}.bak.{slot}")
        if not candidate.exists():
            continue
        probe = sqlite3.connect(f"file:{candidate}?mode=ro", uri=True)
        try:
            row = probe.execute("PRAGMA quick_check").fetchone()
            ok = bool(row) and str(row[0]) == "ok"
        except sqlite3.DatabaseError:
            ok = False
        finally:
            probe.close()
        if not ok:
            continue
        for suffix in ("-wal", "-shm"):
            (path.parent / f"{DB_FILENAME}{suffix}").unlink(missing_ok=True)
        shutil.copy2(candidate, path)
        return candidate
    return None
