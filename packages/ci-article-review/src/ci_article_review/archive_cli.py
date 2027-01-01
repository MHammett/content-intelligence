"""``ci-archive``: what is archiving, how far along it is, and what goes next.

``status`` reads; it makes no request to archive.org and changes no queued row.
``bump`` moves an article's URLs up (or down) the archiving queue; the running
archiver takes the new order at its next batch, without anything being stopped.
"""

import argparse
import sys

from filelock import FileLock, Timeout

from ci_core.console import force_utf8_stdio

from . import archive_followup, pipeline
from .adapters.citation import archive_jobs, archive_queue, wayback

force_utf8_stdio()

_NAMES = {value: name for name, value in archive_queue.PRIORITIES.items()}


def _minutes(seconds):
    minutes = max(int(seconds // 60), 0)
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def _lock_held(root):
    lock = FileLock(str(root / archive_followup.LOCK_FILENAME))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        return True
    lock.release()
    return False


def _job_line(job):
    line = f"  {job['kind']} (pid {job['pid']}): {job['phase']}"
    if job["total"]:
        line += f" {job['done']}/{job['total']}"
    if job["label"]:
        line += f" [{job['label']}]"
    line += f", running {_minutes(archive_jobs.age_seconds(job['started_utc']))}"
    if job["url"]:
        line += f"\n      {job['url']}"
    return line


def status_lines(root):
    jobs = archive_jobs.live(root)
    lines = ["Running:"]
    lines += [_job_line(job) for job in jobs] or ["  nothing"]
    archiving = any(job["kind"] == archive_jobs.ARCHIVER for job in jobs)
    if not archiving and root.is_dir() and _lock_held(root):
        lines.append(
            "  The archive lock is held by a process that keeps no record (an "
            "older checkout's archiving pass, or one just starting)."
        )

    wayback.enable_shared_rate_limit()
    lines.append(
        "archive.org cool-down: "
        + ("ON, nothing is being sent" if wayback.rate_limited_out() else "off")
    )

    rows = archive_queue.rows(root) if archive_queue.exists(root) else []
    if not rows:
        return lines + ["Queue: empty"]
    now = archive_queue._stamp(archive_queue.now())
    groups = {}
    for row in rows:
        key = (row["priority"], row["label"] or "(no label)")
        group = groups.setdefault(key, {"due": 0, "later": 0, "gave_up": 0})
        if row["gave_up"]:
            group["gave_up"] += 1
        elif row["not_before_utc"] <= now:
            group["due"] += 1
        else:
            group["later"] += 1
    lines.append("Queue, in the order it will be worked:")
    ordered = sorted(groups.items(), key=lambda kv: (-kv[0][0], kv[0][1]))
    for (priority, label), group in ordered:
        lines.append(
            f"  {_NAMES.get(priority, priority):8} {label}: {group['due']} ready, "
            f"{group['later']} waiting to retry, {group['gave_up']} given up"
        )
    due = sum(group["due"] for group in groups.values())
    if due:
        # One request per URL at the archiver's pace is the least it can take.
        least = due * archive_followup.REQUEST_INTERVAL_SECONDS
        lines.append(
            f"{due} URL(s) ready now; at least {_minutes(least)} of work, more "
            f"where a page needs capturing."
        )
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ci-archive", description=__doc__)
    parser.add_argument(
        "--history-root",
        help="History root holding the queue. Default: $CI_HISTORY_ROOT, else "
        "pipeline_history in the current directory.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="what is running and what is queued")
    bump = sub.add_parser("bump", help="move an article or URL up the queue")
    bump.add_argument("match", help="part of an article's label or of a URL")
    bump.add_argument(
        "--priority",
        choices=list(archive_queue.PRIORITIES),
        default="urgent",
        help="default: urgent",
    )
    args = parser.parse_args(argv)

    from pathlib import Path

    root = Path(args.history_root or pipeline._history_root()).resolve()
    if not archive_queue.exists(root):
        print(f"No archiving queue under {root}.")
        return 0 if args.command == "status" else 1

    if args.command == "status":
        print("\n".join(status_lines(root)))
        return 0

    changed = archive_queue.bump(
        root, args.match, archive_queue.PRIORITIES[args.priority]
    )
    if not changed:
        print(f"Nothing queued matches {args.match!r}.")
        return 1
    print(f"{changed} URL(s) set to {args.priority}.")
    pid = archive_followup.resume(root)
    if pid is not None:
        print(f"Started the archiver (pid {pid}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
