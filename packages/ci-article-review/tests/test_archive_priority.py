"""Which archiving work goes next, and what can be seen about it.

Several articles' sources share one queue. The one somebody is waiting to
publish has to be able to go first without anything being stopped, and a pass
has to be visible while it runs. No test reaches archive.org or starts a
process.
"""

import sqlite3
import subprocess
import sys
from datetime import timedelta
from unittest.mock import patch

import pytest
from filelock import FileLock

from ci_article_review import archive_cli, archive_followup
from ci_article_review.adapters.citation import (
    archive_jobs,
    archive_queue,
    resolver,
    wayback,
)


def _item(name, **extra):
    return {
        "url": f"https://example.org/{name}",
        "capture": True,
        "wayback": {"archived": False},
        **extra,
    }


def _put(root, *names, priority=archive_queue.REVIEW, label="article"):
    archive_queue.put(
        root,
        [_item(n) for n in names],
        config_dir=root,
        publication="p",
        priority=priority,
        label=label,
    )


def _order(root):
    return [url.rsplit("/", 1)[1] for url, *_ in archive_queue.due(root)]


@pytest.fixture
def worked(monkeypatch):
    """Drain with no archive.org: each batch is recorded, then called done."""
    batches = []

    def _archive(items, creds, pipeline_cfg, pending):
        batches.append([i["url"].rsplit("/", 1)[1] for i in items])
        return [
            {"url": i["url"], "wayback": {"archive_outcome": wayback.ARCHIVE_ARCHIVED}}
            for i in items
        ]

    monkeypatch.setattr(archive_followup, "_archive", _archive)
    monkeypatch.setattr(archive_followup, "_load_creds", lambda work: (None, {}))
    monkeypatch.setattr(archive_followup, "_slow_down", lambda: None)
    return batches


@pytest.mark.parametrize(
    "module",
    [
        "ci_article_review.adapters.citation.archive_queue",
        "ci_article_review.adapters.citation.archive_jobs",
        "ci_article_review.adapters.citation.resolver",
        "ci_article_review.archive_followup",
        "ci_article_review.archive_cli",
    ],
)
def test_each_module_imports_first(module):
    """The queue and the resolver import each other's neighbours, so the order
    matters, and a suite that has already imported everything cannot see it."""
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True)


class TestOrder:
    def test_higher_priority_goes_first_then_oldest(self, tmp_path):
        _put(tmp_path, "backfill", priority=archive_queue.BACKLOG)
        _put(tmp_path, "review")
        _put(tmp_path, "publishing", priority=archive_queue.URGENT)
        assert _order(tmp_path) == ["publishing", "review", "backfill"]

    def test_bump_by_label_or_url_moves_rows_to_the_top(self, tmp_path):
        _put(tmp_path, "a", label="first")
        _put(tmp_path, "b", label="demo-article")
        assert archive_queue.bump(tmp_path, "demo") == 1
        assert _order(tmp_path) == ["b", "a"]
        assert archive_queue.bump(tmp_path, "example.org/a") == 1
        assert archive_queue.bump(tmp_path, "nothing-like-this") == 0

    def test_asking_again_never_lowers_the_priority(self, tmp_path):
        _put(tmp_path, "a", priority=archive_queue.URGENT)
        _put(tmp_path, "a", priority=archive_queue.BACKLOG)
        [row] = archive_queue.rows(tmp_path)
        assert row["priority"] == archive_queue.URGENT

    def test_a_queue_written_before_priorities_is_upgraded(self, tmp_path):
        old = archive_queue._SCHEMA.split(",\n    priority")[0] + "\n)"
        db = sqlite3.connect(tmp_path / archive_queue.QUEUE_FILENAME)
        db.execute(old)
        db.execute(
            "INSERT INTO queue (url, item, config_dir, publication, added_utc, "
            "not_before_utc) VALUES ('u', '{}', 'c', 'p', '2026', '2026')"
        )
        db.commit()
        db.close()
        [row] = archive_queue.rows(tmp_path)
        assert row["priority"] == archive_queue.REVIEW and row["label"] is None


class TestTheArchiver:
    def test_a_bump_during_a_batch_decides_the_next_one(
        self, tmp_path, worked, monkeypatch
    ):
        monkeypatch.setattr(archive_followup, "BATCH_SIZE", 1)
        _put(tmp_path, "a1", "a2", label="first")
        _put(tmp_path, "z1", label="later")
        real = archive_followup._archive

        def _bump_while_working(*args):
            if not worked:
                archive_queue.bump(tmp_path, "later")
            return real(*args)

        monkeypatch.setattr(archive_followup, "_archive", _bump_while_working)
        assert archive_followup.drain(tmp_path) == 0
        assert worked == [["a1"], ["z1"], ["a2"]]

    def test_a_killed_pass_keeps_what_earlier_batches_did(
        self, tmp_path, worked, monkeypatch
    ):
        monkeypatch.setattr(archive_followup, "BATCH_SIZE", 1)
        _put(tmp_path, "a", "b")
        real = archive_followup._archive

        def _die_on_the_second(*args):
            if worked:
                raise KeyboardInterrupt
            return real(*args)

        monkeypatch.setattr(archive_followup, "_archive", _die_on_the_second)
        with pytest.raises(KeyboardInterrupt):
            archive_followup.drain(tmp_path)
        assert _order(tmp_path) == ["b"]

    def test_it_steps_aside_for_a_run_somebody_is_waiting_on(self, tmp_path, worked):
        _put(tmp_path, "a")
        waits = []
        with archive_jobs.register(
            tmp_path, "archive-only", priority=archive_queue.URGENT
        ):
            foreground = archive_jobs._current

            def _sleep(seconds):
                waits.append(seconds)
                assert not worked
                with sqlite3.connect(tmp_path / archive_queue.QUEUE_FILENAME) as db:
                    db.execute("DELETE FROM jobs WHERE id = ?", (foreground.id,))

            archive_followup.drain(tmp_path, sleep=_sleep)
        assert waits == [archive_followup._IDLE_SLEEP_SECONDS]
        assert worked == [["a"]]

    def test_it_stops_when_its_installation_is_deleted(
        self, tmp_path, worked, monkeypatch
    ):
        monkeypatch.setattr(archive_followup, "_environment_gone", lambda: True)
        _put(tmp_path, "a")
        assert archive_followup.drain(tmp_path) == 1
        assert worked == []

    def test_each_batch_is_added_to_the_reviews_done_file(
        self, tmp_path, worked, monkeypatch
    ):
        monkeypatch.setattr(archive_followup, "BATCH_SIZE", 1)
        report = tmp_path / "slug" / "run_1_x_report.json"
        report.parent.mkdir()
        work = archive_followup.write_work(
            report,
            [_item("a"), _item("b")],
            history_root=tmp_path,
            config_dir=tmp_path,
            publication="p",
        )
        done = archive_followup.run(work)
        text = done.read_text(encoding="utf-8")
        assert "example.org/a" in text and "example.org/b" in text

    def test_no_second_archiver_is_started_beside_a_sleeping_one(
        self, tmp_path, no_background_archiving
    ):
        _put(tmp_path, "a")
        with archive_jobs.register(tmp_path, archive_jobs.ARCHIVER):
            assert archive_followup.resume(tmp_path) is None
        assert no_background_archiving == []


class TestJobRecords:
    def test_progress_is_recorded_and_the_row_leaves_with_the_pass(self, tmp_path):
        with archive_jobs.register(tmp_path, "archive-only", label="demo"):
            archive_jobs.progress("lookup", 3, 10, "https://example.org/a")
            [job] = archive_jobs.live(tmp_path)
            assert (job["phase"], job["done"], job["total"]) == ("lookup", 3, 10)
        assert archive_jobs.live(tmp_path) == []

    def test_a_row_without_a_heartbeat_is_not_live(self, tmp_path, monkeypatch):
        with archive_jobs.register(tmp_path, "archive-only"):
            later = (
                archive_queue.now() + archive_jobs.STALE_AFTER + timedelta(seconds=1)
            )
            monkeypatch.setattr(archive_queue, "now", lambda: later)
            assert archive_jobs.live(tmp_path) == []

    def test_progress_without_a_record_only_logs(self, caplog):
        caplog.set_level("INFO")
        archive_jobs.progress("submit", 1, 2)
        assert "submit 1/2" in caplog.text


class TestCommand:
    def test_status_lists_the_running_passes_and_the_queue_in_order(
        self, tmp_path, capsys
    ):
        _put(tmp_path, "old", label="backfill", priority=archive_queue.BACKLOG)
        _put(tmp_path, "new", label="demo", priority=archive_queue.URGENT)
        with archive_jobs.register(tmp_path, "archive-only", label="demo"):
            archive_jobs.progress("lookup", 2, 5, "https://example.org/new")
            assert archive_cli.main(["--history-root", str(tmp_path), "status"]) == 0
        out = capsys.readouterr().out
        assert "lookup 2/5 [demo]" in out
        assert out.index("urgent   demo") < out.index("backlog  backfill")

    def test_status_says_when_an_unrecorded_process_holds_the_lock(
        self, tmp_path, capsys
    ):
        _put(tmp_path, "a")
        with FileLock(str(tmp_path / archive_followup.LOCK_FILENAME)):
            archive_cli.main(["--history-root", str(tmp_path), "status"])
        assert "keeps no record" in capsys.readouterr().out

    def test_bump_reorders_and_starts_the_archiver(
        self, tmp_path, capsys, no_background_archiving
    ):
        _put(tmp_path, "a", label="first")
        _put(tmp_path, "b", label="second")
        assert (
            archive_cli.main(["--history-root", str(tmp_path), "bump", "second"]) == 0
        )
        assert _order(tmp_path) == ["b", "a"]
        assert no_background_archiving == [tmp_path.resolve()]

    def test_no_queue_is_not_created_by_looking(self, tmp_path, capsys):
        assert archive_cli.main(["--history-root", str(tmp_path), "status"]) == 0
        assert not archive_queue.exists(tmp_path)

    def test_a_foreground_pass_reports_its_submissions(self, tmp_path):
        seen = []
        entries = [_item("a", resolved=True)]
        with (
            patch.object(archive_jobs, "progress", lambda *a: seen.append(a[:3])),
            patch.object(resolver, "classify_host", lambda url: "public"),
            patch.object(wayback, "capture_capacity", return_value={}),
            patch.object(
                wayback,
                "submit",
                return_value={
                    "submitted": True,
                    "archived": True,
                    "snapshot_url": "https://web.archive.org/web/2026/https://example.org/a",
                },
            ),
        ):
            resolver._submit_missing_archives(entries, {})
        assert ("submit", 1, 1) in seen
