"""SQLite persistence layer for the diorama lamp-panel maintenance service.

Everything the crew has physically reported (shade in place / removed, panel
broken / replaced) lives in SQLite, so the service can be restarted at any
point and continue from the exact next pending instruction.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS dioramas (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shades (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    in_place    INTEGER NOT NULL DEFAULT 1 CHECK (in_place IN (0, 1)),
    UNIQUE (diorama_id, name)
);

CREATE TABLE IF NOT EXISTS panels (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'ok'
                CHECK (status IN ('ok', 'broken', 'replaced')),
    UNIQUE (diorama_id, name)
);

-- An edge means: `shade_id` physically blocks target (a shade or a panel).
-- The shade graph must stay acyclic.
CREATE TABLE IF NOT EXISTS blocks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    shade_id    INTEGER NOT NULL REFERENCES shades(id) ON DELETE CASCADE,
    target_type TEXT NOT NULL CHECK (target_type IN ('shade', 'panel')),
    target_id   INTEGER NOT NULL,
    UNIQUE (diorama_id, shade_id, target_type, target_id)
);

CREATE TABLE IF NOT EXISTS instructions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    batch       INTEGER NOT NULL,
    action      TEXT NOT NULL
                CHECK (action IN ('remove_shade', 'replace_panel', 'reinstall_shade')),
    target_type TEXT NOT NULL CHECK (target_type IN ('shade', 'panel')),
    target_id   INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'done', 'cancelled')),
    created_at  TEXT NOT NULL,
    done_at     TEXT,
    cancelled_at TEXT,
    result_json TEXT,
    note        TEXT,
    report_note TEXT,
    UNIQUE (diorama_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_instructions_diorama_status
    ON instructions (diorama_id, status, seq);
CREATE INDEX IF NOT EXISTS idx_blocks_diorama ON blocks (diorama_id);

-- ------------------------------------------------------------------ spare
-- One spare-parts table per diorama.  Registering the row *enables* the
-- spare flow for that landscape; dioramas without a row keep the original
-- instruction-only process.
CREATE TABLE IF NOT EXISTS spare_tables (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL UNIQUE REFERENCES dioramas(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL
);

-- Each spare piece has a unique serial number within its landscape.
CREATE TABLE IF NOT EXISTS spare_parts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    table_id    INTEGER NOT NULL REFERENCES spare_tables(id) ON DELETE CASCADE,
    part_no     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (diorama_id, part_no)
);

-- Compatibility edges: a spare part can replace one or more lamp panels.
-- The registration form normally gives one panel per piece; a list is also
-- accepted for multi-compatible spares.
CREATE TABLE IF NOT EXISTS spare_part_panels (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    part_id     INTEGER NOT NULL REFERENCES spare_parts(id) ON DELETE CASCADE,
    panel_id    INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    UNIQUE (part_id, panel_id)
);

-- The current 1:1 pairing.  One row per paired panel AND per paired part
-- (both UNIQUE).  status='allocated' is a provisional 预配 that 调件 may
-- move; status='claimed' is a 领件 lock that no rematch may touch.
CREATE TABLE IF NOT EXISTS spare_pairings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    panel_id    INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    part_id     INTEGER NOT NULL REFERENCES spare_parts(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT 'allocated'
                CHECK (status IN ('allocated', 'claimed')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    claimed_at  TEXT,
    UNIQUE (diorama_id, panel_id),
    UNIQUE (diorama_id, part_id)
);

-- Every 申领 (allocation request) is retained, even when a later 调件 moves
-- the provisional pair.  `seq` is the ledger order inside the diorama.
CREATE TABLE IF NOT EXISTS spare_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    panel_id    INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    note        TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (diorama_id, seq)
);

-- 领件 records: the auditable pickup ledger used by 换片报工 to find the
-- part actually handed to the crew for a panel (survives replanning).
CREATE TABLE IF NOT EXISTS spare_claims (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    panel_id    INTEGER NOT NULL REFERENCES panels(id) ON DELETE CASCADE,
    part_id     INTEGER NOT NULL REFERENCES spare_parts(id) ON DELETE CASCADE,
    part_no     TEXT NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE (diorama_id, seq)
);

-- Unified 入账流水: allocate / reassign / claim / register events share one
-- monotonic per-diorama sequence, so interleaved operations take effect in
-- committed entry order.  detail_json keeps before/after pairings for 调件.
CREATE TABLE IF NOT EXISTS spare_ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    diorama_id  INTEGER NOT NULL REFERENCES dioramas(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL
                CHECK (kind IN ('register', 'allocate', 'reassign', 'claim')),
    detail_json TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (diorama_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_spare_parts_diorama ON spare_parts (diorama_id);
CREATE INDEX IF NOT EXISTS idx_spare_pairings_diorama ON spare_pairings (diorama_id);
CREATE INDEX IF NOT EXISTS idx_spare_claims_panel ON spare_claims (diorama_id, panel_id);
CREATE INDEX IF NOT EXISTS idx_spare_requests_panel ON spare_requests (diorama_id, panel_id);
"""


class Database:
    def __init__(self, path: str | os.PathLike[str] = "data/diorama.db") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after an earlier database was created."""
        with self.connect() as conn:
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(instructions)")
            }
            if "report_note" not in columns:
                conn.execute("ALTER TABLE instructions ADD COLUMN report_note TEXT")

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=30,
            isolation_level=None,  # explicit transactions below
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def transaction(self):
        """Serialized write transaction (BEGIN IMMEDIATE)."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def reader(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()
