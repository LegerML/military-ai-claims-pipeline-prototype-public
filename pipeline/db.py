"""
db.py - opens the pipeline's working database (SQLite) and creates its tables.

The tables are defined in schema.sql, next to this file, with a comment on
every column. Opening the database twice is harmless: tables that already
exist are left as they are.
"""

import sqlite3
from pathlib import Path

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def connect(path):
    """Opens (or creates) the database at `path` and makes sure all tables exist."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row            # rows can be read by column name
    conn.execute("PRAGMA foreign_keys = ON")  # links between tables are enforced
    upgrade(conn)
    conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
    return conn


def upgrade(conn):
    """Brings a database made by an earlier version up to date, keeping its data.

    Version 2: org_mentions also holds names found in the article text, so the
    column in_title became "confirmed" and the column found_in was added."""
    columns = [row[1] for row in conn.execute("PRAGMA table_info(org_mentions)")]
    if "in_title" in columns:
        conn.execute("ALTER TABLE org_mentions RENAME COLUMN in_title TO confirmed")
        conn.execute("ALTER TABLE org_mentions ADD COLUMN found_in TEXT NOT NULL DEFAULT 'title'"
                     " CHECK (found_in IN ('title', 'text'))")
        conn.commit()
