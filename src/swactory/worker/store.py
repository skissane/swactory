"""The worker's own SQLite database: its jobs, and what it hasn't yet told the controller about them.

It lets the worker lose nothing while the controller is down, and pick up
where it left off when it starts again.
"""

import fcntl
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

from swactory.protocol import MAX_LINES, WorkerSettings
from swactory.worker.client import Ending, Line

# The most characters of log lines in one update, to stay within the limits that proxies set.
MAX_BATCH_LENGTH = 200_000

_SCHEMA = """
-- The lease of the next claim, saved before the claim is made.
CREATE TABLE IF NOT EXISTS claim (lease TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS job (
    id INTEGER PRIMARY KEY,
    lease TEXT NOT NULL,
    next_sequence INTEGER NOT NULL DEFAULT 0,
    -- Its command's process, and when that started, as another process may get the same ID later.
    pid INTEGER,
    pid_started TEXT,
    repoutils_resolved TEXT,
    repoutils_resolved_confirmed INTEGER NOT NULL DEFAULT 0,
    exit_code INTEGER,
    result TEXT
);
-- The log lines that the controller hasn't confirmed.
CREATE TABLE IF NOT EXISTS line (
    job_id INTEGER NOT NULL REFERENCES job (id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    time TEXT NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (job_id, sequence)
);
-- The last settings accepted from the controller, used if the worker restarts while the controller is down.
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_jobs INTEGER NOT NULL,
    isolate INTEGER NOT NULL
);
"""


class InUseError(Exception):
    """Another worker is using the same directory."""


class Process(NamedTuple):
    pid: int
    started: str


class StoredJob(NamedTuple):
    id: int
    lease: str
    process: Process | None
    ended: bool


class Batch(NamedTuple):
    """What to tell the controller next about a job."""

    lines: list[Line]
    # Only once these are the last lines.
    ending: Ending | None
    repoutils_resolved: str | None = None


class Store:
    """The database in directory, which one worker at a time can use, from any of its threads."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_file = (directory / "lock").open("w", encoding="utf-8")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            self._lock_file.close()
            raise InUseError(f"Another worker is using {directory}.") from e
        self._lock = threading.Lock()
        self._db = sqlite3.connect(directory / "worker.sqlite3", isolation_level=None, check_same_thread=False)
        # Together, these keep every write if the worker dies, without waiting for the disk each time.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(job)").fetchall()}
        if "repoutils_resolved" not in columns:
            self._db.execute("ALTER TABLE job ADD COLUMN repoutils_resolved TEXT")
        if "repoutils_resolved_confirmed" not in columns:
            self._db.execute("ALTER TABLE job ADD COLUMN repoutils_resolved_confirmed INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self._db.close()
        self._lock_file.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def next_lease(self) -> str:
        """The lease to claim the next job with: the same one until `add_job` or `drop_lease` uses it up."""
        with self._transaction() as db:
            row = db.execute("SELECT lease FROM claim").fetchone()
            if row is not None:
                return str(row[0])
            lease = secrets.token_urlsafe(32)
            db.execute("INSERT INTO claim (lease) VALUES (?)", (lease,))
            return lease

    def drop_lease(self) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM claim")

    def add_job(self, job_id: int, lease: str) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM claim")
            db.execute("INSERT INTO job (id, lease) VALUES (?, ?)", (job_id, lease))

    def set_process(self, job_id: int, process: Process) -> None:
        with self._transaction() as db:
            db.execute("UPDATE job SET pid = ?, pid_started = ? WHERE id = ?", (*process, job_id))

    def set_repoutils_resolved(self, job_id: int, resolved: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE job SET repoutils_resolved = ?, repoutils_resolved_confirmed = 0 WHERE id = ?",
                (resolved, job_id),
            )

    def add_line(self, job_id: int, time: str, text: str) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO line (job_id, sequence, time, text) SELECT id, next_sequence, ?, ? FROM job WHERE id = ?",
                (time, text, job_id),
            )
            db.execute("UPDATE job SET next_sequence = next_sequence + 1 WHERE id = ?", (job_id,))

    def end_job(self, job_id: int, ending: Ending) -> None:
        with self._transaction() as db:
            db.execute("UPDATE job SET exit_code = ?, result = ? WHERE id = ?", (*ending, job_id))

    def batch(self, job_id: int) -> Batch:
        """The oldest lines that the controller hasn't confirmed, and the job's ending if they're all of them."""
        with self._transaction() as db:
            rows = db.execute(
                "SELECT sequence, time, text FROM line WHERE job_id = ? ORDER BY sequence LIMIT ?",
                (job_id, MAX_LINES + 1),
            ).fetchall()
            exit_code, result, repoutils_resolved, repoutils_resolved_confirmed = db.execute(
                "SELECT exit_code, result, repoutils_resolved, repoutils_resolved_confirmed FROM job WHERE id = ?",
                (job_id,),
            ).fetchone()
        lines: list[Line] = []
        length = 0
        for line in map(Line._make, rows[:MAX_LINES]):
            length += len(line.text)
            if lines and length > MAX_BATCH_LENGTH:
                break
            lines.append(line)
        is_last = exit_code is not None and len(lines) == len(rows)
        resolved = repoutils_resolved if repoutils_resolved and not repoutils_resolved_confirmed else None
        return Batch(lines, Ending(exit_code, result) if is_last else None, resolved)

    def confirm(self, job_id: int, batch: Batch) -> None:
        """Forget what the controller now has: the lines, resolved version, and the whole job once it has the ending."""
        with self._transaction() as db:
            if batch.ending is not None:
                db.execute("DELETE FROM job WHERE id = ?", (job_id,))
            else:
                if batch.lines:
                    last = batch.lines[-1].sequence
                    db.execute("DELETE FROM line WHERE job_id = ? AND sequence <= ?", (job_id, last))
                if batch.repoutils_resolved is not None:
                    db.execute("UPDATE job SET repoutils_resolved_confirmed = 1 WHERE id = ?", (job_id,))

    def drop_job(self, job_id: int) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM job WHERE id = ?", (job_id,))

    def jobs(self) -> list[StoredJob]:
        """The jobs that the controller doesn't know the ending of."""
        with self._transaction() as db:
            rows = db.execute("SELECT id, lease, pid, pid_started, exit_code FROM job ORDER BY id").fetchall()
        return [
            StoredJob(job_id, lease, Process(pid, started) if pid is not None else None, exit_code is not None)
            for job_id, lease, pid, started, exit_code in rows
        ]

    def get_settings(self) -> WorkerSettings | None:
        """The last settings accepted from the controller, or None if none have been stored."""
        with self._transaction() as db:
            row = db.execute("SELECT max_jobs, isolate FROM settings WHERE id = 1").fetchone()
        if row is None:
            return None
        return WorkerSettings(int(row[0]), bool(row[1]))

    def set_settings(self, settings: WorkerSettings) -> None:
        """Remember the latest settings accepted from the controller."""
        with self._transaction() as db:
            db.execute(
                "INSERT INTO settings (id, max_jobs, isolate) VALUES (1, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET max_jobs = excluded.max_jobs, isolate = excluded.isolate",
                (settings.max_jobs, int(settings.isolate)),
            )
