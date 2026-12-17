"""Durable handoff records for previously authorized Linear activities."""

import fcntl
import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from enum import Enum, auto
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NamedTuple


class Activity(NamedTuple):
    """Provider IDs only. Redelivery can have a different delivery ID."""

    workspace: str
    app: str
    session: str
    activity: str


class Evidence(Enum):
    UNKNOWN = auto()
    NEVER_SENT = auto()
    COMPLETED = auto()


class Receipts:
    """Serialize each handoff on one POSIX host with a private local directory."""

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

    @contextmanager
    def _ownership(self, key: Activity) -> Iterator[bool]:
        # Lock the same inode across restarts. Never unlink live lock files.
        name = hashlib.sha256(json.dumps(tuple(key)).encode()).hexdigest()
        with (self.path.parent / f"{name}.lock").open("ab") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def dispatch(
        self,
        key: Activity,
        send: Callable[[], Evidence],
        *,
        reconcile: Callable[[], Evidence] | None = None,
    ) -> None:
        """Run blocking callbacks off the event loop. Hold ownership through dispatch.

        Only positive evidence that an earlier attempt never reached the
        receiver permits a retry. Never infer this from a timeout or silence.
        """
        if not isinstance(key, Activity) or not all(
            isinstance(v, str) and v.strip() for v in key
        ):
            raise ValueError("An activity requires four nonempty identifiers")
        with self._ownership(key) as acquired:
            if not acquired:
                return
            with closing(sqlite3.connect(self.path)) as db:
                with db:
                    created = db.execute(
                        """
                        INSERT INTO receipts (workspace, app, session, activity)
                        VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING
                    """,
                        key,
                    ).rowcount
                if not created:
                    if reconcile is None or self._status(db, key) != 0:
                        return
                    evidence = reconcile()
                    if evidence is Evidence.COMPLETED:
                        self._settle(db, key)
                        return
                    if evidence is not Evidence.NEVER_SENT:
                        return
                if send() is Evidence.COMPLETED:
                    self._settle(db, key)

    @staticmethod
    def _settle(db: sqlite3.Connection, key: Activity) -> None:
        with db:
            db.execute(
                """
                UPDATE receipts SET settled = 1
                WHERE workspace = ? AND app = ? AND session = ? AND activity = ?
            """,
                key,
            )

    @staticmethod
    def _status(db: sqlite3.Connection, key: Activity) -> int | None:
        row: tuple[int] | None = db.execute(
            """
            SELECT settled FROM receipts
            WHERE workspace = ? AND app = ? AND session = ? AND activity = ?
        """,
            key,
        ).fetchone()
        return row[0] if row else None

    def settled(self, key: Activity) -> bool:
        """A busy activity may be absent from unresolved while still pending."""
        with closing(sqlite3.connect(self.path)) as db:
            return self._status(db, key) == 1

    def unresolved(self) -> set[Activity]:
        """Return an advisory snapshot. Only dispatch may authorize another send."""
        result = set()
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""
                SELECT workspace, app, session, activity FROM receipts WHERE settled = 0
            """).fetchall()
            for row in rows:
                key = Activity(*row)
                with self._ownership(key) as acquired:
                    if acquired and self._status(db, key) == 0:
                        result.add(key)
        return result
