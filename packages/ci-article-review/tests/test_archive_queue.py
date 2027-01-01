"""A URL that wanted archiving and did not finish is saved and tried again
(issue #497, item 3).

On 2026-12-31 an ``--archive-only`` pass found archive.org's machine-wide
breaker already open, sent nothing, and left 19 URLs that nothing would ever
retry. They now go to ``archive_queue``, and ``archive_followup.drain`` works
through it. archive.org is stubbed at the ``wayback`` boundary.
"""

import json
from datetime import timedelta
from unittest.mock import patch

import pytest
from filelock import FileLock

from ci_article_review import archive_followup, pipeline
from ci_article_review.adapters.citation import archive_queue, resolver, wayback

URL = "https://www.ntsb.gov/SIR9601.pdf"
SNAP = f"https://web.archive.org/web/20261231000000/{URL}"
SKIPPED = {
    "archived": None,
    "error": "skipped: archive.org rate limit tripped earlier this run",
}
FOUND = {"archived": True, "snapshot_url": SNAP, "snapshot_stale": False}


def _item(url=URL, **extra):
    return {"url": url, "capture": True, "citation": True, **extra}


def _put(root, *items, **kw):
    kw.setdefault("config_dir", root)
    kw.setdefault("publication", "pub")
    archive_queue.put(root, list(items), **kw)


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves, so a drain's waits cost nothing."""
    state = {"now": archive_queue.now()}
    monkeypatch.setattr(archive_queue, "now", lambda: state["now"])

    def sleep(seconds):
        state["now"] += timedelta(seconds=seconds)

    state["sleep"] = sleep
    return state


@pytest.fixture
def quiet_drain(monkeypatch):
    """Drain without config files, pacing changes, or the shared state."""
    monkeypatch.setattr(archive_followup, "_load_creds", lambda work: (None, {}))
    monkeypatch.setattr(archive_followup, "_slow_down", lambda: None)
    monkeypatch.setattr(resolver, "classify_host", lambda url: "public")
    monkeypatch.setattr(archive_queue, "classify_host", lambda url: "public")


class TestWhatIsUnfinished:
    @pytest.mark.parametrize(
        "wb, reason, counted",
        [
            (SKIPPED, "not looked up", False),
            (
                {
                    "archived": False,
                    "archive_outcome": wayback.ARCHIVE_SUBMIT_FAILED,
                    "breaker_open_at_failure": True,
                },
                "archive.org refused the request",
                False,
            ),
            (
                {
                    "archived": False,
                    "archive_outcome": wayback.ARCHIVE_PENDING,
                    "submission_job_id": "j1",
                },
                "capture still running",
                True,
            ),
            (
                {"archived": False, "archive_outcome": wayback.ARCHIVE_SUBMITTED},
                "no answer to the submission",
                True,
            ),
            (
                {"archived": True, "snapshot_url": SNAP, "snapshot_stale": True},
                "not requested",
                True,
            ),
        ],
    )
    def test_it_is_queued(self, wb, reason, counted):
        left = archive_queue.unfinished({"url": URL, "wayback": dict(wb)})
        assert (left[0], left[2]) == (reason, counted)

    @pytest.mark.parametrize(
        "wb",
        [
            FOUND,
            {"archived": True, "archive_outcome": wayback.ARCHIVE_ARCHIVED},
            {
                "archived": False,
                "archive_outcome": wayback.ARCHIVE_SUBMIT_FAILED,
                "submission_retry_category": "permanent",
            },
            {
                "archived": False,
                "archive_outcome": wayback.ARCHIVE_CAPTURE_FAILED,
                "capture_redirected_off_site": True,
            },
        ],
    )
    def test_it_is_not(self, wb):
        assert archive_queue.unfinished({"url": URL, "wayback": dict(wb)}) is None

    @pytest.mark.parametrize(
        "code, detail, tries",
        [
            (
                "error:no-request",
                f"The target server blocks access to {URL}. (HTTP status=403)",
                2,
            ),
            (
                "error:not-found",
                f"The target server cannot find {URL}. (HTTP status=404)",
                2,
            ),
            ("error:no-request", "Job failed.", 6),
            (
                "please try again in ~10 min. crawling this host is paused",
                "Job failed.",
                6,
            ),
        ],
    )
    def test_a_site_refusal_is_given_up_on_sooner(self, tmp_path, code, detail, tries):
        entry = {
            "url": URL,
            "wayback": {
                "archived": False,
                "archive_outcome": wayback.ARCHIVE_CAPTURE_FAILED,
                "capture_error_code": code,
                "archive_outcome_detail": detail,
            },
        }
        _put(tmp_path, _item())
        for _ in range(tries - 1):
            assert archive_queue.settle(tmp_path, URL, _item(), entry) == "queued"
        assert archive_queue.settle(tmp_path, URL, _item(), entry) != "queued"
        (row,) = archive_queue.rows(tmp_path)
        assert (row["gave_up"], row["attempts"]) == (1, tries)

    def test_a_non_public_address_is_never_queued(self):
        entry = {
            "url": "http://10.0.0.1/x",
            "wayback": {
                "archived": False,
                "archive_outcome": wayback.ARCHIVE_NOT_ATTEMPTED,
            },
        }
        assert archive_queue.unfinished(entry) is None


class TestTheQueue:
    def test_tries_the_breaker_prevented_are_not_counted(self, tmp_path):
        _put(tmp_path, _item())
        entry = {"url": URL, "wayback": dict(SKIPPED)}
        for _ in range(archive_queue.MAX_ATTEMPTS + 2):
            assert archive_queue.settle(tmp_path, URL, _item(), entry) == "queued"
        [row] = archive_queue.rows(tmp_path)
        assert row["attempts"] == 0 and not row["gave_up"]

    def test_real_tries_run_out_and_the_row_stays_to_be_seen(self, tmp_path):
        _put(tmp_path, _item())
        entry = {
            "url": URL,
            "wayback": {
                "archived": False,
                "archive_outcome": wayback.ARCHIVE_CAPTURE_FAILED,
            },
        }
        results = [
            archive_queue.settle(tmp_path, URL, _item(), entry)
            for _ in range(archive_queue.MAX_ATTEMPTS)
        ]
        assert results[-1] == "gave_up"
        assert archive_queue.next_due(tmp_path) is None
        # A later run asking for the page starts it over.
        _put(tmp_path, _item())
        [row] = archive_queue.rows(tmp_path)
        assert row["attempts"] == 0 and not row["gave_up"]


class TestTheDrain:
    def test_it_retries_a_skipped_url_until_it_is_captured(
        self, tmp_path, clock, quiet_drain
    ):
        _put(tmp_path, _item(lookup=True, retry=True))
        lookups = iter([dict(SKIPPED), {"archived": False}])
        with (
            patch.object(wayback, "check", lambda *a, **k: next(lookups)),
            patch.object(
                wayback,
                "submit",
                return_value={
                    "submitted": True,
                    "archived": True,
                    "snapshot_url": SNAP,
                },
            ) as submit,
            patch.object(wayback, "capture_capacity", return_value={}),
        ):
            assert archive_followup.drain(tmp_path, sleep=clock["sleep"]) == 0
        assert submit.call_count == 1
        assert archive_queue.rows(tmp_path) == []

    def test_a_capture_that_landed_is_not_requested_again(
        self, tmp_path, clock, quiet_drain
    ):
        _put(tmp_path, _item(lookup=True, retry=True))
        with (
            patch.object(wayback, "check", return_value=dict(FOUND)),
            patch.object(wayback, "submit") as submit,
        ):
            archive_followup.drain(tmp_path, sleep=clock["sleep"])
        submit.assert_not_called()
        assert archive_queue.rows(tmp_path) == []

    def test_it_leaves_the_rest_for_the_next_run_when_time_runs_out(
        self, tmp_path, clock, quiet_drain, monkeypatch
    ):
        monkeypatch.setattr(archive_followup, "MAX_DRAIN_SECONDS", 7200)
        _put(tmp_path, _item(lookup=True, retry=True))
        with patch.object(wayback, "check", lambda *a, **k: dict(SKIPPED)):
            assert archive_followup.drain(tmp_path, sleep=clock["sleep"]) == 1

    def test_a_pass_that_cannot_outwait_the_breaker_keeps_the_work(
        self, tmp_path, monkeypatch, quiet_drain
    ):
        monkeypatch.setattr(archive_followup, "MAX_BREAKER_WAIT_SECONDS", 0)
        monkeypatch.setattr(wayback, "rate_limited_out", lambda: True)
        work = archive_followup.write_work(
            tmp_path / "run_1_x_report.json",
            [_item(), {"url": "https://link.example/only", "lookup": True}],
            history_root=tmp_path,
            config_dir=tmp_path,
            publication="pub",
        )
        assert archive_followup.run(work) is None
        # Both wait: the link check's URL still gets its one lookup, and is
        # dropped after it rather than captured.
        assert sorted(r["url"] for r in archive_queue.rows(tmp_path)) == sorted(
            [URL, "https://link.example/only"]
        )


class TestResume:
    def test_it_starts_a_drain_when_rows_wait(self, tmp_path, no_background_archiving):
        _put(tmp_path, _item())
        archive_followup.resume(tmp_path)
        assert no_background_archiving == [tmp_path]

    def test_not_when_nothing_waits(self, tmp_path, no_background_archiving):
        archive_followup.resume(tmp_path)
        assert no_background_archiving == []
        assert not archive_queue.exists(tmp_path)

    def test_not_while_a_pass_holds_the_lock(self, tmp_path, no_background_archiving):
        _put(tmp_path, _item())
        with FileLock(str(tmp_path / archive_followup.LOCK_FILENAME)):
            archive_followup.resume(tmp_path)
        assert no_background_archiving == []


class TestArchiveOnly:
    def test_an_open_breaker_saves_every_url_and_starts_the_pass(
        self, tmp_path, monkeypatch, capsys, no_background_archiving
    ):
        monkeypatch.setattr(pipeline, "HISTORY_ROOT", str(tmp_path / "history"))
        monkeypatch.setattr(pipeline, "load_user_config", lambda d: {})
        monkeypatch.setattr(pipeline, "load_publication_config", lambda n, d: {})
        monkeypatch.setattr(
            pipeline,
            "merge_configs",
            lambda u, p: {"api_keys": {}, "pipeline": {}},
        )
        monkeypatch.setattr(wayback, "check", lambda *a, **k: dict(SKIPPED))
        monkeypatch.setattr(archive_queue, "classify_host", lambda url: "public")
        draft = tmp_path / "d.md"
        draft.write_text(
            f"Body [1].\n\n## Sources\n\n1. {URL}\n2. https://example.gov/b\n",
            encoding="utf-8",
        )
        pipeline.run_archive_only(str(draft), "pub", config_dir=str(tmp_path))
        rows = archive_queue.rows(tmp_path / "history")
        assert sorted(json.loads(r["item"])["url"] for r in rows) == sorted(
            [URL, "https://example.gov/b"]
        )
        assert no_background_archiving == [str(tmp_path / "history")]
        assert "2 URL(s) not finished are saved" in capsys.readouterr().out
