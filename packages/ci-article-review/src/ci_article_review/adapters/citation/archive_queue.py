"""URLs that still want archiving, kept until they get it (issue #497).

A pass that trips archive.org's breaker sends nothing further, and before this
queue the URLs it skipped were only listed in the run's output. Archiving them
took someone remembering to run a second pass. Every URL that wanted archiving
and did not finish is written here instead, under the history root, and
``archive_followup`` drains it.

A queue of our own because spn-client has none (checked at 0.5.1: pacing, a
breaker and request counts, no saved work), and Save Page Now's own queue only
holds captures it has already accepted. SQLite, like the lookup store beside it,
because several runs write at once.

Rows are worked in priority order, then oldest first. ``URGENT`` is for an
article someone is waiting to publish (``--archive-only``), ``REVIEW`` for a
review's own sources, ``BACKLOG`` for back-fills nobody is waiting on;
``ci-archive bump`` moves rows between them.

A row leaves the queue when its page is archived, or when nothing is gained by
asking again (a non-public address, a permanent refusal). After
``MAX_ATTEMPTS`` real tries, or ``MAX_AGE_DAYS``, it is kept and marked
``gave_up``, so it is still there to see. A page the site blocks or says it does
not have gets ``REFUSED_ATTEMPTS``. A try the breaker or the daily quota
prevented is not counted.
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ci_core.http import HOST_NON_PUBLIC, classify_host

from . import draft_citations, resolver, wayback

QUEUE_FILENAME = "archive_queue.sqlite"
MAX_ATTEMPTS = 6
#: Tries for a page the site blocks or says it does not have. One retry, because
#: a single 404 has been a serving host's bad moment (eCFR, 2026-11-10).
REFUSED_ATTEMPTS = 2
_SITE_REFUSAL = "the site blocks archive.org or has no such page"
MAX_AGE_DAYS = 30

URGENT = 30
REVIEW = 20
BACKLOG = 10
PRIORITIES = {"urgent": URGENT, "review": REVIEW, "backlog": BACKLOG}

#: Wait before trying again. A breaker is waited out separately, so this only
#: keeps a refused URL from being asked about again straight away.
_RATE_LIMITED_DELAY = timedelta(hours=1)
_QUOTA_DELAY = timedelta(hours=12)
#: A capture with a job id can be asked about; one without cannot, and
#: archive.org's availability index lags a fresh capture by hours.
_PENDING_DELAY = timedelta(minutes=30)
_UNKNOWN_DELAY = timedelta(hours=6)
_MAX_BACKOFF = timedelta(hours=24)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
    url TEXT PRIMARY KEY,
    item TEXT NOT NULL,
    config_dir TEXT NOT NULL,
    publication TEXT NOT NULL,
    added_utc TEXT NOT NULL,
    not_before_utc TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    gave_up INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 20,
    label TEXT
)
"""
#: Columns added after the first release of the queue. Their defaults keep an
#: older checkout's ``INSERT``, which names its columns, working on the file.
_ADDED_COLUMNS = {
    "priority": "INTEGER NOT NULL DEFAULT 20",
    "label": "TEXT",
}


def now():
    return datetime.now(timezone.utc)


def _stamp(when):
    return when.isoformat(timespec="seconds")


def _connect(history_root):
    root = Path(history_root)
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / QUEUE_FILENAME, timeout=30)
    db.execute(_SCHEMA)
    have = {row[1] for row in db.execute("PRAGMA table_info(queue)")}
    for column, declaration in _ADDED_COLUMNS.items():
        if column not in have:
            try:
                db.execute(f"ALTER TABLE queue ADD COLUMN {column} {declaration}")
            except sqlite3.OperationalError as exc:
                # Another process added it between the check and here.
                if "duplicate column" not in str(exc):
                    raise
    return db


def exists(history_root):
    return (Path(history_root) / QUEUE_FILENAME).is_file()


def put(
    history_root,
    items,
    *,
    config_dir,
    publication,
    delay=timedelta(),
    priority=REVIEW,
    label=None,
):
    """Add work items, keyed by the URL archive.org is asked about.

    An item already queued is merged: it keeps its attempt count and what it
    knew, and gains any new flag. It keeps the higher of the two priorities.
    One that had been given up on starts over, because a run asking for it
    again is a new reason to try.
    """
    with closing(_connect(history_root)) as db, db:
        for item in items:
            url = resolver._archive_target(item)
            if not url:
                continue
            row = db.execute(
                "SELECT item, gave_up FROM queue WHERE url = ?", (url,)
            ).fetchone()
            merged = dict(item)
            if row:
                old = json.loads(row[0])
                merged = {**old, **item}
                for flag in ("capture", "compare", "lookup", "citation"):
                    merged[flag] = bool(old.get(flag) or item.get(flag))
                merged["wayback"] = {
                    **(old.get("wayback") or {}),
                    **(item.get("wayback") or {}),
                }
            db.execute(
                "INSERT INTO queue (url, item, config_dir, publication, "
                "added_utc, not_before_utc, priority, label) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(url) DO UPDATE SET item = excluded.item, "
                "config_dir = excluded.config_dir, "
                "publication = excluded.publication, "
                "not_before_utc = excluded.not_before_utc, "
                "attempts = CASE WHEN gave_up THEN 0 ELSE attempts END, "
                "added_utc = CASE WHEN gave_up THEN excluded.added_utc "
                "ELSE added_utc END, "
                "priority = CASE WHEN gave_up THEN excluded.priority "
                "ELSE max(priority, excluded.priority) END, "
                "label = coalesce(excluded.label, label), gave_up = 0",
                (
                    url,
                    json.dumps(merged),
                    str(Path(config_dir).resolve()),
                    publication,
                    _stamp(now()),
                    _stamp(now() + delay),
                    priority,
                    label,
                ),
            )


def due(history_root, limit=None):
    """``(url, item, config_dir, publication, priority, label)`` for rows ready
    to try: highest priority first, then oldest."""
    with closing(_connect(history_root)) as db:
        rows = db.execute(
            "SELECT url, item, config_dir, publication, priority, label "
            "FROM queue WHERE NOT gave_up AND not_before_utc <= ? "
            "ORDER BY priority DESC, added_utc, url LIMIT ?",
            (_stamp(now()), -1 if limit is None else limit),
        ).fetchall()
    return [(url, json.loads(item), *rest) for url, item, *rest in rows]


def bump(history_root, match, priority=URGENT):
    """Set the priority of every row whose label or URL contains ``match``, and
    make it due now. A row that had been given up on starts over. Returns the
    number of rows changed."""
    with closing(_connect(history_root)) as db, db:
        changed = db.execute(
            "UPDATE queue SET priority = ?, not_before_utc = ?, "
            "attempts = CASE WHEN gave_up THEN 0 ELSE attempts END, gave_up = 0 "
            "WHERE instr(lower(coalesce(label, '')), lower(?)) "
            "OR instr(lower(url), lower(?))",
            (priority, _stamp(now()), match, match),
        )
        return changed.rowcount


def next_due(history_root):
    """When the next waiting row is ready, or None when nothing is waiting."""
    with closing(_connect(history_root)) as db:
        (when,) = db.execute(
            "SELECT MIN(not_before_utc) FROM queue WHERE NOT gave_up"
        ).fetchone()
    return datetime.fromisoformat(when) if when else None


def rows(history_root):
    """Every row, given-up ones included, for logs and tests."""
    with closing(_connect(history_root)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM queue ORDER BY url")]


def remove(history_root, urls):
    """Drop rows another pass finished."""
    with closing(_connect(history_root)) as db, db:
        db.executemany("DELETE FROM queue WHERE url = ?", [(u,) for u in urls])


def _site_refused(wb):
    """True when the capture failed on the site's own answer.

    archive.org reports a blocking site as ``error:no-request``, a code it does
    not document and spn-client leaves uncategorised, so the message is read too.
    """
    codes = (wb.get("submission_error_code"), wb.get("capture_error_code"))
    if "error:not-found" in codes:
        return True
    return "error:no-request" in codes and "blocks access" in str(
        wb.get("archive_outcome_detail")
    )


def unfinished(entry, *, compare=False):
    """What is left to do for a citation a pass has just worked on.

    None when nothing is, otherwise ``(reason, delay, counted)``: how long to
    wait, and whether this was a real try that counts toward ``MAX_ATTEMPTS``.
    """
    wb = entry.get("wayback") or {}
    url = resolver._archive_target(entry)
    if not url:
        return None
    outcome = wb.get("archive_outcome")
    # A citation that is itself a snapshot is the archive: nothing to capture.
    if not draft_citations.is_archive_url(url):
        category = wb.get("submission_retry_category") or wb.get(
            "capture_retry_category"
        )
        if wb.get("archived") is None and not outcome:
            skipped = wayback.lookup_was_rate_limited(wb)
            return "not looked up", _RATE_LIMITED_DELAY, not skipped
        if outcome == wayback.ARCHIVE_NOT_ATTEMPTED:
            if classify_host(url) == HOST_NON_PUBLIC:
                return None
            if "quota" in str(wb.get("archive_outcome_detail")):
                return "daily capture quota used", _QUOTA_DELAY, False
            return "not requested", _RATE_LIMITED_DELAY, True
        if outcome in (wayback.ARCHIVE_PENDING, wayback.ARCHIVE_SUBMITTED):
            if wb.get("submission_job_id"):
                return "capture still running", _PENDING_DELAY, True
            return "no answer to the submission", _UNKNOWN_DELAY, True
        if outcome in (
            wayback.ARCHIVE_SUBMIT_FAILED,
            wayback.ARCHIVE_CAPTURE_FAILED,
        ):
            if wb.get("capture_redirected_off_site") or (
                category == "permanent"
                and "error:not-found"
                not in (
                    wb.get("submission_error_code"),
                    wb.get("capture_error_code"),
                )
            ):
                return None
            if category == "quota_exhausted":
                return "daily capture quota used", _QUOTA_DELAY, False
            if wb.get("breaker_open_at_failure") or (
                wb.get("submission_failure_kind") == "rate_limited"
            ):
                return "archive.org refused the request", _RATE_LIMITED_DELAY, False
            if _site_refused(wb):
                return _SITE_REFUSAL, _RATE_LIMITED_DELAY, True
            return "capture failed", _RATE_LIMITED_DELAY, True
        if outcome != wayback.ARCHIVE_ARCHIVED and (
            wb.get("archived") is False
            or wb.get("snapshot_stale")
            or wb.get("snapshot_is_error_capture")
        ):
            return "not requested", _RATE_LIMITED_DELAY, True
    if (
        compare
        and wb.get("snapshot_url")
        and entry.get("archive_match") == resolver.ARCHIVE_MATCH_UNCHECKED
        and wayback.rate_limited_out()
    ):
        return "not compared", _RATE_LIMITED_DELAY, False
    return None


def settle(history_root, url, item, entry):
    """Remove a row that is finished, or schedule its next try."""
    left = unfinished(entry, compare=item.get("compare", False))
    with closing(_connect(history_root)) as db, db:
        # A URL only the link check cited, or only to compare, gets one try:
        # it was never going to be captured.
        if left is None or not (item.get("capture") or item.get("citation")):
            db.execute("DELETE FROM queue WHERE url = ?", (url,))
            return None
        reason, delay, counted = left
        row = db.execute(
            "SELECT attempts, added_utc FROM queue WHERE url = ?", (url,)
        ).fetchone()
        if row is None:
            return None
        attempts = row[0] + (1 if counted else 0)
        if counted:
            delay = min(delay * 2 ** max(attempts - 1, 0), _MAX_BACKOFF)
        age = now() - datetime.fromisoformat(row[1])
        limit = REFUSED_ATTEMPTS if reason == _SITE_REFUSAL else MAX_ATTEMPTS
        gave_up = attempts >= limit or age >= timedelta(days=MAX_AGE_DAYS)
        # Always look the URL up again first: the capture may have landed.
        item = {**item, "lookup": True, "retry": True}
        item["wayback"] = dict(entry.get("wayback") or {})
        db.execute(
            "UPDATE queue SET item = ?, attempts = ?, not_before_utc = ?, "
            "reason = ?, gave_up = ? WHERE url = ?",
            (
                json.dumps(item),
                attempts,
                _stamp(now() + delay),
                reason,
                int(gave_up),
                url,
            ),
        )
    return "gave_up" if gave_up else "queued"
