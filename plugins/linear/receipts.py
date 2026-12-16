"""Durable handoff records for previously authorized Linear activities."""

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple


class Activity(NamedTuple):
    """Provider IDs only. Redelivery can have a different delivery ID."""

    workspace: str
    app: str
    session: str
    activity: str


class Receipts:
    """Claim before dispatch. Reconcile any unresolved claim before retrying work."""

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "receipts.sqlite3"
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS receipts (
                    workspace TEXT NOT NULL,
                    app TEXT NOT NULL,
                    session TEXT NOT NULL,
                    activity TEXT NOT NULL,
                    settled INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (workspace, app, session, activity)
                ) WITHOUT ROWID
            """)

    def claim(self, key: Activity) -> bool:
        """Only the first caller may dispatch this activity."""
        if not all(isinstance(value, str) and value.strip() for value in key):
            raise ValueError("An activity requires four nonempty identifiers")
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute(
                """
                INSERT INTO receipts (workspace, app, session, activity)
                VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING
            """,
                key,
            )
            return result.rowcount == 1

    def settle(self, key: Activity) -> None:
        """Record a verified outcome. A scheduling acknowledgement is insufficient."""
        with closing(sqlite3.connect(self.path)) as db, db:
            result = db.execute(
                """
                UPDATE receipts SET settled = 1
                WHERE workspace = ? AND app = ? AND session = ? AND activity = ?
            """,
                key,
            )
            if not result.rowcount:
                raise KeyError(key)

    def unresolved(self) -> set[Activity]:
        """Return IDs that require reconciliation, including interrupted dispatches."""
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT workspace, app, session, activity FROM receipts WHERE settled = 0
            """)
            return {Activity(*row) for row in rows}
