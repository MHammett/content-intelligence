"""Which archiving processes are running, and how far along each one is.

Before this, the only way to tell a working pass from a waiting or dead one was
the operating system's process list. Each pass now keeps a row in the archiving
queue's database: what it is, its phase, how many URLs of how many, and the URL
it is on. ``ci-archive status`` reads those rows, and the background archiver
reads them to step aside for a run somebody is waiting on.

A row is alive while its heartbeat is fresh. A thread writes it, so a pass deep
in one slow request still counts, and no process-id check is needed (on Windows
``os.kill(pid, 0)`` is not a harmless probe). A row a killed process leaves
behind goes stale in ``STALE_AFTER`` and is dropped by the next registration.

Nothing here may fail an archiving pass: a write that cannot be made is logged
at debug level and the pass goes on.
"""

import contextlib
import logging
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta

from . import archive_queue

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10.0
STALE_AFTER = timedelta(seconds=90)
ARCHIVER = "archiver"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid INTEGER NOT NULL,
    kind TEXT NOT NULL,
    label TEXT,
    priority INTEGER NOT NULL,
    phase TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    url TEXT,
    started_utc TEXT NOT NULL,
    heartbeat_utc TEXT NOT NULL
)
"""


def _connect(history_root):
    db = archive_queue._connect(history_root)
    db.execute(_SCHEMA)
    return db


def _stamp():
    return archive_queue._stamp(archive_queue.now())


class Job:
    """One pass's row. Use through ``register``."""

    def __init__(self, history_root, job_id, kind):
        self.history_root = history_root
        self.id = job_id
        self.kind = kind

    def update(self, phase=None, done=None, total=None, url=None, label=None):
        fields = {
            name: value
            for name, value in (
                ("phase", phase),
                ("done", done),
                ("total", total),
                ("url", url),
                ("label", label),
            )
            if value is not None
        }
        fields["heartbeat_utc"] = _stamp()
        columns = ", ".join(f"{name} = ?" for name in fields)
        try:
            with closing(_connect(self.history_root)) as db, db:
                db.execute(
                    f"UPDATE jobs SET {columns} WHERE id = ?",
                    (*fields.values(), self.id),
                )
        except (sqlite3.Error, OSError) as exc:
            log.debug("Could not update the archiving job record: %s", exc)


_current: Job | None = None


@contextlib.contextmanager
def register(history_root, kind, *, label=None, priority=None):
    """Record this pass while it runs. Yields its ``Job``, or None when the
    record could not be written."""
    global _current
    # Not a default argument: the queue imports the resolver, which imports
    # this module, so its names are not there yet when this one is defined.
    priority = archive_queue.REVIEW if priority is None else priority
    job = None
    try:
        with closing(_connect(history_root)) as db, db:
            db.execute(
                "DELETE FROM jobs WHERE heartbeat_utc < ?",
                (archive_queue._stamp(archive_queue.now() - STALE_AFTER),),
            )
            row = db.execute(
                "INSERT INTO jobs (pid, kind, label, priority, phase, "
                "started_utc, heartbeat_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (os.getpid(), kind, label, priority, "starting", _stamp(), _stamp()),
            )
            job = Job(history_root, row.lastrowid, kind)
    except (sqlite3.Error, OSError) as exc:
        log.debug("Could not record the archiving job: %s", exc)
    if job is None:
        yield None
        return

    stop = threading.Event()

    def _beat():
        while not stop.wait(HEARTBEAT_SECONDS):
            job.update()

    beat = threading.Thread(target=_beat, daemon=True)
    beat.start()
    previous, _current = _current, job
    try:
        yield job
    finally:
        _current = previous
        stop.set()
        beat.join(timeout=5)
        try:
            with closing(_connect(history_root)) as db, db:
                db.execute("DELETE FROM jobs WHERE id = ?", (job.id,))
        except (sqlite3.Error, OSError) as exc:
            log.debug("Could not remove the archiving job record: %s", exc)


def progress(phase, done, total, url=None):
    """Say where the running pass is: a log line, and its record if it has one.

    Called from the lookup and submission loops, which do not know which kind of
    pass they are in. The log line is what makes a long run visible when its
    output is piped."""
    log.info("Archiving: %s %d/%d%s", phase, done, total, f" {url}" if url else "")
    if _current is None:
        return
    if _current.kind == ARCHIVER:
        # Its counts are for the whole queue, not the batch these loops are on.
        _current.update(phase=phase, url=url or "")
    else:
        _current.update(phase=phase, done=done, total=total, url=url or "")


def live(history_root):
    """The running passes, oldest first, as dicts."""
    if not archive_queue.exists(history_root):
        return []
    cutoff = archive_queue._stamp(archive_queue.now() - STALE_AFTER)
    with closing(_connect(history_root)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute(
                "SELECT * FROM jobs WHERE heartbeat_utc >= ? ORDER BY id", (cutoff,)
            )
        ]


def blocking(history_root, priority):
    """The foreground pass the archiver should wait for before working on rows
    of ``priority``, or None."""
    for job in live(history_root):
        if job["kind"] != ARCHIVER and job["priority"] >= priority:
            return job
    return None


def age_seconds(stamp):
    return (archive_queue.now() - datetime.fromisoformat(stamp)).total_seconds()
