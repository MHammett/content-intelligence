"""The archiving pass that runs after a review, slowly, in a process of its own.

Issue #497. A review hands its capture requests and snapshot comparisons to
``adapters.citation.archive_deferral`` instead of making them. When the review
has saved its report, ``spawn`` writes that work to
``run_N_<ts>_archive_work.json`` beside it and starts this module on it,
detached, so ``ci-review`` exits as it always did.

This process then:

1. takes ``archive_followup.lock`` under the history root, so two of these
   never talk to archive.org at once (a second one waits its turn);
2. waits while archive.org's machine-wide breaker is open, since a refused
   connection closes the address for about an hour;
3. looks up the URLs the review could not, because archive.org was refusing
   requests when it asked, so those are captured and compared like the rest;
4. submits and compares at one request every ``REQUEST_INTERVAL_SECONDS``
   instead of the review's three, polling capture jobs far longer than a
   review can afford to;
5. writes ``run_N_<ts>_archive_done.json`` beside the work file;
6. drains ``archive_queue``: whatever did not finish, here or in any earlier
   pass (``--archive-only`` included), is tried again until it is done, waiting
   out the breaker and each row's delay.

The queue is what survives this process. If it is killed, the machine restarts,
or it reaches ``MAX_DRAIN_SECONDS``, the next ``ci-review`` run starts another
one (``resume``).

The next review does not need to read that file. A completed capture is kept
in the shared lookup store as the URL's new answer and a comparison in its
``snapshot_matches`` table, so the next review reads both without asking
archive.org. A capture still running when this pass gives up is listed in the
done file, and the next follow-up asks archive.org about its job instead of
submitting the page again.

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

from .adapters.citation import archive_queue, resolver, wayback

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
#: How long the pass polls capture jobs it submitted. A review polls for 45s.
CAPTURE_POLL_SECONDS = 30 * 60
#: How long to wait for archive.org's breaker to close before giving up.
MAX_BREAKER_WAIT_SECONDS = 4 * 3600
#: How long to wait for another follow-up to finish before giving up.
MAX_LOCK_WAIT_SECONDS = 6 * 3600
_POLL_SLEEP_SECONDS = 60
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


def _detach(args, log_path):
    cmd = [sys.executable, "-m", "ci_article_review.archive_followup", *args]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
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


_ITEM_FLAGS = ("capture", "compare", "lookup", "citation", "retry")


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


def _archive(items, creds, pipeline_cfg, history_root, done_path=None):
    """Look up, capture and compare ``items``. Returns their entries."""
    entries = [_entry(item) for item in items]
    lookups = [e for e, i in zip(entries, items) if i.get("lookup")]
    log.info(
        "Archiving pass: %d lookup(s), %d capture(s), %d comparison(s) at one "
        "request every %ss",
        len(lookups),
        sum(1 for i in items if i.get("capture")),
        sum(1 for i in items if i.get("compare")),
        REQUEST_INTERVAL_SECONDS,
    )
    stale_days = pipeline_cfg.get("wayback_snapshot_stale_days")
    stale_days = None if stale_days is None else int(stale_days)
    # Job ids the queued items carry, taken before a lookup writes over them.
    pending = _prior_pending(history_root, exclude=done_path)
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
    resolver._submit_missing_archives(
        captures,
        creds,
        history_root,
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
    left = sum(1 for r in archive_queue.rows(history_root) if not r["gave_up"])
    if left:
        log.info("Archiving queue: %d URL(s) still to do", left)


def run(work_path, *, sleep=time.sleep):
    """Do the deferred work in ``work_path``. Returns the done file's path, or
    None when the work could not start (another pass held the lock, or the
    breaker never closed); what it held is in the queue for a later pass."""
    work_path = Path(work_path)
    work = json.loads(work_path.read_text(encoding="utf-8"))
    history_root = Path(work["history_root"])
    done_path = work_path.with_name(work_path.name.replace(WORK_SUFFIX, DONE_SUFFIX))
    creds, pipeline_cfg = _load_creds(work)

    _open(history_root, pipeline_cfg)
    lock = FileLock(str(history_root / LOCK_FILENAME))
    try:
        lock.acquire(timeout=MAX_LOCK_WAIT_SECONDS)
    except Timeout:
        log.warning("Another archiving pass held the lock too long; giving up")
        return None
    try:
        items = work["items"]
        kept = queueable(items)
        archive_queue.put(
            history_root,
            kept,
            config_dir=work["config_dir"],
            publication=work["publication"],
        )
        if not _wait_for_breaker(MAX_BREAKER_WAIT_SECONDS, sleep=sleep):
            log.warning("archive.org's breaker never closed; the queue keeps the work")
            return None
        _slow_down()
        entries = _archive(items, creds, pipeline_cfg, history_root, done_path)
        done = {
            "finished_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "work": work_path.name,
            "breaker": wayback.breaker_summary(),
            "archive_org_requests": wayback.request_summary(),
            "items": entries,
        }
        done_path.write_text(json.dumps(done, indent=2), encoding="utf-8")
        _settle(
            history_root,
            kept,
            [e for e, i in zip(entries, items) if i in kept],
        )
        log.info("Archiving pass done: %s", done_path)
        return done_path
    finally:
        lock.release()
        wayback.close_lookup_cache()


def _drain_group(history_root, rows, config_dir, publication):
    try:
        creds, pipeline_cfg = _load_creds(
            {"config_dir": config_dir, "publication": publication}
        )
    except Exception as exc:  # noqa: BLE001 - a deleted config dir, say
        log.warning(
            "Could not read the config in %s (%s); archiving without "
            "archive.org credentials",
            config_dir,
            exc,
        )
        creds, pipeline_cfg = None, {}
    _open(history_root, pipeline_cfg)
    try:
        _slow_down()
        items = [item for _, item, _, _ in rows]
        entries = _archive(items, creds, pipeline_cfg, history_root)
        _settle(history_root, items, entries)
    finally:
        wayback.close_lookup_cache()


def drain(history_root, *, sleep=time.sleep):
    """Work through the queue until nothing is waiting, or ``MAX_DRAIN_SECONDS``
    of waiting has passed. Returns the number of rows still waiting."""
    history_root = Path(history_root)
    lock = FileLock(str(history_root / LOCK_FILENAME))
    waited = 0.0
    while True:
        try:
            lock.acquire(timeout=MAX_LOCK_WAIT_SECONDS)
        except Timeout:
            log.warning("Another archiving pass held the lock too long; giving up")
            break
        try:
            rows = archive_queue.due(history_root)
            if rows:
                wayback.reset_rate_limit_state()
                wayback.enable_shared_rate_limit()
                if not _wait_for_breaker(MAX_BREAKER_WAIT_SECONDS, sleep=sleep):
                    log.warning("archive.org's breaker never closed; giving up")
                    break
                groups = {}
                for row in rows:
                    groups.setdefault((row[2], row[3]), []).append(row)
                for (config_dir, publication), group in groups.items():
                    _drain_group(history_root, group, config_dir, publication)
                continue
        finally:
            lock.release()
        due = archive_queue.next_due(history_root)
        if due is None:
            log.info("Archiving queue: nothing waiting")
            return 0
        wait = max((due - archive_queue.now()).total_seconds(), 1.0)
        if waited + wait > MAX_DRAIN_SECONDS:
            break
        log.info("Archiving queue: next try in %d min", wait // 60)
        sleep(wait)
        waited += wait
    left = sum(1 for r in archive_queue.rows(history_root) if not r["gave_up"])
    log.info("Archiving queue: %d URL(s) left for the next run to pick up", left)
    return left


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
    done = run(args.work)
    # Whatever this pass or an earlier one left unfinished.
    drain(json.loads(Path(args.work).read_text(encoding="utf-8"))["history_root"])
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
