"""The background archiver: works the archiving queue, one instance at a time.

Issue #497. A review hands its capture requests and snapshot comparisons to
``adapters.citation.archive_deferral`` instead of making them. When the review
has saved its report, ``spawn`` writes that work to
``run_N_<ts>_archive_work.json`` beside it and starts this module on it,
detached, so ``ci-review`` exits as it always did.

That process puts the work in ``archive_queue`` and then, if no archiver is
running, becomes it. If one is, it exits: the running one picks the rows up.
The archiver:

1. holds ``archive_followup.lock`` under the history root, so only one talks to
   archive.org from the queue at once;
2. takes ``BATCH_SIZE`` rows at a time, highest priority first, and saves each
   batch's results before taking the next, so a bumped article goes next and a
   killed process loses one batch at most;
3. steps aside while a run somebody is waiting on (``--archive-only``) is
   working at the same or a higher priority;
4. waits while archive.org's machine-wide breaker is open, since a refused
   connection closes the address for about an hour;
5. looks up the URLs the review could not, because archive.org was refusing
   requests when it asked, so those are captured and compared like the rest;
6. submits and compares at one request every ``REQUEST_INTERVAL_SECONDS``
   instead of the review's three. A capture still running after
   ``CAPTURE_POLL_SECONDS`` goes back in the queue with its job id;
7. adds each result to ``run_N_<ts>_archive_done.json`` beside the work file.

The queue is what survives this process. If it is killed, the machine restarts,
or it reaches ``MAX_DRAIN_SECONDS``, the next ``ci-review`` run starts another
one (``resume``). ``ci-archive status`` says what it is doing.

The next review does not need to read the done file. A completed capture is kept
in the shared lookup store as the URL's new answer and a comparison in its
``snapshot_matches`` table, so the next review reads both without asking
archive.org.

Run by hand: ``python -m ci_article_review.archive_followup <work file>``, or
``--drain <history root>`` for the queue alone.
"""

import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from filelock import FileLock, Timeout

from . import archive_notify
from .adapters.citation import (
    archive_jobs,
    archive_queue,
    archive_warnings,
    resolver,
    wayback,
)

log = logging.getLogger("archive_followup")

WORK_SUFFIX = "_archive_work.json"
DONE_SUFFIX = "_archive_done.json"
LOG_SUFFIX = "_archive.log"
LOCK_FILENAME = "archive_followup.lock"
DRAIN_LOG_FILENAME = "archive_queue.log"

#: Gap between archive.org requests in this pass, against the review's 3s.
#: Nothing waits on this process, so its pace can be as gentle as archive.org
#: wants; 20s is three a minute, the anonymous capture ceiling. Not a measured
#: threshold: archive.org does not publish what closes an address.
REQUEST_INTERVAL_SECONDS = 20.0
#: How long the archiver polls the captures of one batch. Short, so the next
#: batch is chosen soon; what is still running is asked about again later.
CAPTURE_POLL_SECONDS = 60
#: URLs worked between one choice of what is most urgent and the next.
BATCH_SIZE = 4
#: How long to wait for archive.org's breaker to close before giving up.
MAX_BREAKER_WAIT_SECONDS = 4 * 3600
_POLL_SLEEP_SECONDS = 60
#: How often the archiver looks again while it is idle or stepping aside.
_IDLE_SLEEP_SECONDS = 15
#: How long one process stays to drain the queue before leaving it to the next.
MAX_DRAIN_SECONDS = 24 * 3600
#: Rows queued by a review are left alone this long, for its own pass to take.
QUEUE_DELAY = timedelta(hours=1)


def work_path_for(report_path):
    """``run_N_<ts>_archive_work.json`` beside ``run_N_<ts>_report.json``."""
    p = Path(report_path)
    return p.with_name(p.name.replace("_report.json", WORK_SUFFIX))


def write_work(report_path, items, *, history_root, config_dir, publication):
    """Write a run's deferred archive.org work beside its report. Returns the path."""
    path = work_path_for(report_path)
    payload = {
        "written_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "report": Path(report_path).name,
        "history_root": str(Path(history_root).resolve()),
        "config_dir": str(Path(config_dir).resolve()),
        "publication": publication,
        "items": items,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def spawn(work_path):
    """Start this module on ``work_path`` in a detached process. Returns its pid,
    or None if it could not be started (logged; the work file stays, and the
    command to run it by hand is in the log)."""
    work_path = Path(work_path)
    log_path = work_path.with_name(work_path.name.replace(WORK_SUFFIX, LOG_SUFFIX))
    return _detach([str(work_path)], log_path)


def spawn_drain(history_root):
    """Start a detached process that drains the queue. As ``spawn`` returns."""
    root = Path(history_root).resolve()
    return _detach(["--drain", str(root)], root / DRAIN_LOG_FILENAME)


def resume(history_root):
    """Start a drain if rows are waiting and no pass is working on them.

    Every ``ci-review`` run calls this, so a queue left by a process that died,
    or by a restart, does not wait for anyone to remember it. Returns the pid,
    or None when there was nothing to start. Never raises."""
    try:
        if not (
            archive_queue.exists(history_root) and archive_queue.next_due(history_root)
        ):
            return None
        # One already sleeping until its next row is due holds no lock.
        if any(
            job["kind"] == archive_jobs.ARCHIVER
            for job in archive_jobs.live(history_root)
        ):
            return None
        lock = FileLock(str(Path(history_root) / LOCK_FILENAME))
        try:
            lock.acquire(timeout=0)
        except Timeout:
            return None
        lock.release()
    except Exception as exc:  # noqa: BLE001 - archiving never fails a review
        log.warning("Could not check the archiving queue: %s", exc)
        return None
    pid = spawn_drain(history_root)
    if pid is not None:
        log.info(
            "Archiving queue: started a background pass (pid %s); log: %s",
            pid,
            Path(history_root) / DRAIN_LOG_FILENAME,
        )
    return pid


def _interpreter():
    """The Python a detached pass runs on: the main checkout's, from a worktree.

    A worktree's archiver outlives the branch it was started from and works the
    queue every checkout shares, on whatever that branch had. Anywhere else, or
    where the main checkout has no environment or no archiver, this one's.
    """
    from . import history_import

    roots = history_import.checkout_roots()
    if len(roots) == 2:
        main = roots[1]
        python = (
            main / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        )
        module = main / "packages/ci-article-review/src/ci_article_review"
        if python.is_file() and (module / "archive_followup.py").is_file():
            return str(python)
    return sys.executable


def _detach(args, log_path):
    python = _interpreter()
    cmd = [python, "-m", "ci_article_review.archive_followup", *args]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if python != sys.executable:
        # Either would put this checkout's code back in front of the main one's.
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    try:
        with open(log_path, "ab") as out:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
                close_fds=True,
                **kwargs,
            )
    except OSError as exc:
        log.warning(
            "Could not start the archiving pass (%s). Run it by hand: %s",
            exc,
            subprocess.list2cmdline(cmd),
        )
        return None
    return proc.pid


_ITEM_FLAGS = ("capture", "compare", "lookup", "citation", "retry", "done_file")


def _entry(item):
    """A citation-shaped dict the resolver's passes accept, from a work item."""
    entry = {k: v for k, v in item.items() if k not in _ITEM_FLAGS}
    entry["resolved"] = True
    entry["wayback"] = dict(item.get("wayback") or {})
    return entry


def _prior_pending(history_root, exclude):
    """url -> ``{"job_id"}`` for captures an earlier follow-up left running."""
    pending = {}
    for path in sorted(Path(history_root).glob(f"*/*{DONE_SUFFIX}")):
        if path == exclude:
            continue
        try:
            done = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for row in done.get("items") or []:
            wb = row.get("wayback") or {}
            if wb.get("archive_outcome") in (
                wayback.ARCHIVE_PENDING,
                wayback.ARCHIVE_SUBMITTED,
            ) and wb.get("submission_job_id"):
                pending[resolver._archive_target(row)] = {
                    "job_id": wb["submission_job_id"]
                }
            else:
                # A later outcome for the URL settles an earlier pending one.
                pending.pop(resolver._archive_target(row), None)
    return pending


def _slow_down():
    """Pace this process at ``REQUEST_INTERVAL_SECONDS`` and poll for longer.

    ``_MIN_INTERVAL_SECONDS`` is spn-client's private base interval; it has no
    public setter, and this process is the only thing it affects. The shared
    machine-wide clock still applies on top, so a review starting meanwhile
    and this pass never send at once."""
    import spn_client.client as engine

    # A capture passes its own interval instead of the base one, so both of
    # its intervals are raised too.
    for name in (
        "_MIN_INTERVAL_SECONDS",
        "_AUTHENTICATED_SUBMIT_INTERVAL_SECONDS",
        "_ANONYMOUS_SUBMIT_INTERVAL_SECONDS",
    ):
        setattr(engine, name, max(getattr(engine, name), REQUEST_INTERVAL_SECONDS))
    resolver._MAX_SUBMIT_PARALLEL = 1
    resolver._MAX_MATCH_PARALLEL = 1
    resolver._MATCH_READ_INTERVAL_SECONDS = REQUEST_INTERVAL_SECONDS
    resolver._MATCH_TIMEOUT_SECONDS = 3 * REQUEST_INTERVAL_SECONDS
    resolver._SUBMIT_TIMEOUT_SECONDS = max(
        resolver._SUBMIT_TIMEOUT_SECONDS, 3 * REQUEST_INTERVAL_SECONDS
    )
    resolver._CAPTURE_POLL_BUDGET_SECONDS = CAPTURE_POLL_SECONDS


def _look_up(entries, stale_days):
    """Ask archive.org about each entry the review could not, in place.

    The answer replaces the entry's ``wayback``, as the review's own lookup
    would have, and lands in the shared lookup store for the next review. A
    lookup refused again leaves the entry with no answer, so nothing is
    captured or compared for it this time."""
    for entry in entries:
        entry["wayback"] = resolver._wayback_check(
            resolver._archive_target(entry), stale_days
        )


def _look_up_again(entries, stale_days):
    """``_look_up`` for a queued retry, asking the CDX index as well.

    A capture made since the last try is often missing from the availability
    API for hours, and without the second opinion it would be captured again."""
    for entry in entries:
        entry["wayback"] = wayback.check(
            resolver._archive_target(entry),
            cdx_fallback=True,
            **({} if stale_days is None else {"stale_days": stale_days}),
        )


def _wait_for_breaker(max_wait, sleep=time.sleep):
    """Wait while archive.org's breaker is open. False if it never closed."""
    waited = 0.0
    while wayback.rate_limited_out():
        if waited >= max_wait:
            return False
        if waited == 0:
            log.info("archive.org's breaker is open; waiting for it to close")
        sleep(_POLL_SLEEP_SECONDS)
        waited += _POLL_SLEEP_SECONDS
        wayback.reopen_breaker_if_cooled()
    return True


def _load_creds(work):
    from .config_loader import load_publication_config, load_user_config, merge_configs

    config_dir = work["config_dir"]
    config = merge_configs(
        load_user_config(config_dir),
        load_publication_config(work["publication"], config_dir),
    )
    return config["api_keys"].get("archive_org"), config["pipeline"]


def _open(history_root, pipeline_cfg):
    wayback.reset_rate_limit_state()
    wayback.enable_shared_rate_limit(
        pipeline_cfg.get("wayback_shared_rate_limit", True)
    )
    wayback.open_lookup_cache(
        history_root if pipeline_cfg.get("wayback_lookup_cache", True) else None
    )


def _archive(items, creds, pipeline_cfg, pending):
    """Look up, capture and compare ``items``. Returns their entries.

    ``pending`` is url -> ``{"job_id"}`` for captures already running; the
    items' own job ids are added to it."""
    entries = [_entry(item) for item in items]
    stale_days = pipeline_cfg.get("wayback_snapshot_stale_days")
    stale_days = None if stale_days is None else int(stale_days)
    # Job ids the queued items carry, taken before a lookup writes over them.
    for entry, item in zip(entries, items):
        wb = item.get("wayback") or {}
        if item.get("retry") and wb.get("submission_job_id"):
            if wb.get("archive_outcome") in (
                wayback.ARCHIVE_PENDING,
                wayback.ARCHIVE_SUBMITTED,
            ):
                pending[resolver._archive_target(entry)] = {
                    "job_id": wb["submission_job_id"]
                }
    _look_up(
        [e for e, i in zip(entries, items) if i.get("lookup") and not i.get("retry")],
        stale_days,
    )
    _look_up_again([e for e, i in zip(entries, items) if i.get("retry")], stale_days)
    # A citation looked up here is offered for capture too; the resolver
    # submits only the ones the lookup found missing or stale. A URL only
    # the link check cited is never captured, as in a review.
    captures = [
        e
        for e, i in zip(entries, items)
        if i.get("capture") or (i.get("lookup") and i.get("citation"))
    ]
    # No history root: the caller read history once, into ``pending``, rather
    # than parsing every saved report again for each batch.
    resolver._submit_missing_archives(
        captures,
        creds,
        None,
        pipeline_cfg.get("wayback_capture"),
        prior_pending=pending,
    )
    resolver._verify_archive_matches(entries)
    return entries


def queueable(items):
    """The items worth keeping if unfinished: a URL only the link check looked
    up was never going to be captured."""
    return [i for i in items if i.get("capture") or i.get("citation")]


def _settle(history_root, items, entries):
    for item, entry in zip(items, entries):
        url = resolver._archive_target(item)
        if archive_queue.settle(history_root, url, item, entry) == "gave_up":
            log.warning("Archiving queue: giving up on %s", url)


def _record_done(done_path, entries):
    """Add ``entries`` to a review's done file, replacing any earlier answer
    for the same URL."""
    try:
        done = json.loads(done_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        done = {"items": []}
    rows = {resolver._archive_target(row): row for row in done.get("items") or []}
    rows.update({resolver._archive_target(entry): entry for entry in entries})
    done.update(
        finished_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        work=done_path.name.replace(DONE_SUFFIX, WORK_SUFFIX),
        breaker=wayback.breaker_summary(),
        archive_org_requests=wayback.request_summary(),
        items=list(rows.values()),
    )
    try:
        done_path.write_text(json.dumps(done, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write %s: %s", done_path, exc)


def run(work_path, *, sleep=time.sleep):
    """Queue the deferred work in ``work_path`` and work what is due, unless an
    archiver is already doing that. Does not wait for retries (``drain`` does).
    Returns the done file's path, or None when no results were written; what it
    held is in the queue."""
    work_path = Path(work_path)
    work = json.loads(work_path.read_text(encoding="utf-8"))
    history_root = Path(work["history_root"])
    done_path = work_path.with_name(work_path.name.replace(WORK_SUFFIX, DONE_SUFFIX))
    archive_queue.put(
        history_root,
        [{**item, "done_file": str(done_path)} for item in work["items"]],
        config_dir=work["config_dir"],
        publication=work["publication"],
        label=work_path.parent.name,
    )
    drain(history_root, sleep=sleep, wait=False)
    return done_path if done_path.exists() else None


def _settings(config_dir, publication):
    try:
        return _load_creds({"config_dir": config_dir, "publication": publication})
    except Exception as exc:  # noqa: BLE001 - a deleted config dir, say
        log.warning(
            "Could not read the config in %s (%s); archiving without "
            "archive.org credentials",
            config_dir,
            exc,
        )
        return None, {}


def _environment_gone():
    """True when this process's own installation has been deleted under it, as
    removing the git worktree it was started from does. Every request would then
    fail and use up the rows' attempts."""
    import certifi

    return not (Path(__file__).exists() and Path(certifi.where()).exists())


def _known_pending(history_root):
    """Captures left running, according to saved reports and done files."""
    try:
        pending = dict(resolver.build_pending_capture_index(history_root))
    except Exception as exc:  # noqa: BLE001 - history is a convenience here
        log.warning("Could not read prior Wayback capture jobs: %s", exc)
        pending = {}
    for url, prior in _prior_pending(history_root, exclude=None).items():
        pending.setdefault(url, prior)
    return pending


def _notify_finished(history_root, label, failed, pipeline_cfg):
    """Say an article's archiving is over, once none of its rows is waiting."""
    rows = [r for r in archive_queue.rows(history_root) if r["label"] == label]
    if any(not r["gave_up"] for r in rows):
        return
    failed = failed | {r["url"] for r in rows}
    if failed:
        body = f"{len(failed)} source(s) could not be archived and need you."
    else:
        body = "Every source has a snapshot."
    archive_notify.send(
        f"Archiving finished: {label}",
        body,
        enabled=pipeline_cfg.get("archive_notify", True),
    )


def _work_batch(history_root, rows, job, settings, pending, failures):
    """Archive one batch of queue rows and save what became of each."""
    groups = {}
    for row in rows:
        groups.setdefault((row[2], row[3]), []).append(row)
    for (config_dir, publication), group in groups.items():
        key = (config_dir, publication)
        if key not in settings:
            settings[key] = _settings(config_dir, publication)
        creds, pipeline_cfg = settings[key]
        wayback.enable_shared_rate_limit(
            pipeline_cfg.get("wayback_shared_rate_limit", True)
        )
        wayback.open_lookup_cache(
            history_root if pipeline_cfg.get("wayback_lookup_cache", True) else None
        )
        if job is not None:
            labels = sorted({row[5] for row in group if row[5]})
            job.update(phase="archiving", label=", ".join(labels), url=group[0][0])
        items = [row[1] for row in group]
        try:
            entries = _archive(items, creds, pipeline_cfg, pending)
            _settle(history_root, items, entries)
            for row, item, entry in zip(group, items, entries):
                wanted = item.get("capture") or item.get("citation")
                if row[5] and wanted and archive_warnings.unarchived(entry):
                    failures.setdefault(row[5], set()).add(row[0])
            by_file = {}
            for item, entry in zip(items, entries):
                if item.get("done_file"):
                    by_file.setdefault(item["done_file"], []).append(entry)
            for done_file, done_entries in by_file.items():
                _record_done(Path(done_file), done_entries)
            left = {
                r["url"] for r in archive_queue.rows(history_root) if not r["gave_up"]
            }
            for label in sorted({row[5] for row in group if row[5]}):
                # A URL waiting for another try has not failed yet.
                failed = failures.get(label, set()) - left
                _notify_finished(history_root, label, failed, pipeline_cfg)
        finally:
            wayback.close_lookup_cache()


def _tell_blocked(history_root, rows, settings):
    """Say that archiving is waiting on archive.org."""
    key = (rows[0][2], rows[0][3])
    if key not in settings:
        settings[key] = _settings(*key)
    ready = len(archive_queue.due(history_root))
    archive_notify.send(
        "Archiving is waiting on archive.org",
        f"It is refusing requests. {ready} URL(s) are ready and will go when it "
        "lets up.",
        enabled=settings[key][1].get("archive_notify", True),
    )


def _drain_while_due(history_root, job, sleep, state):
    """Work rows until none is due. False when the archiver has to stop."""
    settings = {}
    pending = None
    done = 0
    while True:
        if _environment_gone():
            log.warning(
                "This archiver's installation has been removed (a deleted git "
                "worktree?); stopping. The next ci-review run restarts it."
            )
            return False
        rows = archive_queue.due(history_root, limit=BATCH_SIZE)
        if not rows:
            return True
        blocker = archive_jobs.blocking(history_root, rows[0][4])
        if blocker is not None:
            if job is not None:
                job.update(phase=f"paused for {blocker['label'] or blocker['kind']}")
            sleep(_IDLE_SLEEP_SECONDS)
            continue
        if wayback.rate_limited_out() and not state["told_blocked"]:
            state["told_blocked"] = True
            _tell_blocked(history_root, rows, settings)
        if not _wait_for_breaker(MAX_BREAKER_WAIT_SECONDS, sleep=sleep):
            log.warning("archive.org's breaker never closed; the queue keeps the work")
            return False
        _slow_down()
        if pending is None:
            pending = _known_pending(history_root)
        _work_batch(history_root, rows, job, settings, pending, state["failures"])
        done += len(rows)
        waiting = sum(1 for r in archive_queue.rows(history_root) if not r["gave_up"])
        due = len(archive_queue.due(history_root))
        log.info("Archiving queue: %d URL(s) still to do", waiting)
        if job is not None:
            job.update(done=done, total=done + due)


def drain(history_root, *, sleep=time.sleep, wait=True):
    """Work through the queue until nothing is waiting, or ``MAX_DRAIN_SECONDS``
    of waiting has passed; with ``wait=False``, only until nothing is due.
    Returns the number of rows still waiting.

    Returns at once when another archiver holds the lock: it takes whatever is
    in the queue, rows added after it started included."""
    history_root = Path(history_root)
    lock = FileLock(str(history_root / LOCK_FILENAME))
    wayback.reset_rate_limit_state()
    wayback.enable_shared_rate_limit()
    if not _lock_free(lock):
        log.info("An archiver is already running; it will take the queue")
    else:
        with archive_jobs.register(history_root, archive_jobs.ARCHIVER) as job:
            if _drain_loop(history_root, lock, job, sleep, wait):
                return 0
    left = sum(1 for r in archive_queue.rows(history_root) if not r["gave_up"])
    log.info("Archiving queue: %d URL(s) left for a running or later pass", left)
    return left


def _lock_free(lock):
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return False
    lock.release()
    return True


def _drain_loop(history_root, lock, job, sleep, keep_waiting):
    state = {"failures": {}, "told_blocked": False}
    """True once nothing is waiting; False when rows are left behind."""
    waited = 0.0
    while True:
        try:
            lock.acquire(timeout=0)
        except Timeout:
            log.info("Another archiver took the queue over")
            return False
        try:
            carry_on = _drain_while_due(history_root, job, sleep, state)
        finally:
            lock.release()
        if not carry_on:
            return False
        due = archive_queue.next_due(history_root)
        if due is None:
            log.info("Archiving queue: nothing waiting")
            return True
        wait = (due - archive_queue.now()).total_seconds()
        # Rows queued between the last look and the release: whoever added them
        # saw the lock held and left them to this process.
        if wait <= 0:
            continue
        if not keep_waiting:
            return False
        if waited + wait > MAX_DRAIN_SECONDS:
            return False
        log.info("Archiving queue: next try in %d min", wait // 60)
        if job is not None:
            job.update(phase=f"idle, next try at {due.astimezone():%H:%M}", url="")
        # In short steps, so a row added or bumped meanwhile is not left until
        # the old next time.
        while wait > 0 and not archive_queue.due(history_root, limit=1):
            step = min(max(wait, 1.0), _POLL_SLEEP_SECONDS)
            sleep(step)
            waited += step
            wait -= step


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m ci_article_review.archive_followup"
    )
    parser.add_argument("work", nargs="?", help="a run_N_<ts>_archive_work.json")
    parser.add_argument(
        "--drain", metavar="HISTORY_ROOT", help="work through the saved queue only"
    )
    args = parser.parse_args(argv)
    if bool(args.work) == bool(args.drain):
        parser.error("give a work file or --drain HISTORY_ROOT")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    if args.drain:
        drain(args.drain)
        return 0
    run(args.work)
    # Whatever is left, here or from an earlier pass, once it is due.
    drain(json.loads(Path(args.work).read_text(encoding="utf-8"))["history_root"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
