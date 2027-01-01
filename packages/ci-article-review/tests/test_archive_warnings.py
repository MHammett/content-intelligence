"""What an author is told before publishing, and when a toast goes up."""

import datetime
import subprocess
from unittest.mock import patch

import pytest

from ci_article_review import archive_followup, archive_notify, report_markdown
from ci_article_review.adapters.citation import (
    archive_queue,
    archive_warnings,
    wayback,
)

URL = "https://agency.example/docket/1"
TODAY = datetime.date(2027, 1, 1)
SNAPSHOT = {"archived": True, "snapshot_ts": "20261213090000"}
DRAFT = "The order came later. [1]\n\n## Sources\n\n[1] {} " + URL + "\n"


def _entry(wb, **extra):
    return {"url": URL, "marker": "1", "wayback": wb, **extra}


def _find(entries, text="Docket", **kw):
    return archive_warnings.find(entries, draft=DRAFT.format(text), today=TODAY, **kw)


class TestDates:
    @pytest.mark.parametrize(
        "text",
        [
            "Order of December 17, 2026",
            "Order of Dec. 17th 2026",
            "released 17 December 2026",
            "filed 2026-12-17",
        ],
    )
    def test_the_common_spellings(self, text):
        assert archive_warnings.dates_in(text) == [datetime.date(2026, 12, 17)]

    @pytest.mark.parametrize(
        "text",
        [
            "accessed December 30, 2026",
            "checked November 22, 2026",
            "as of December 20, 2026",
            "rates in effect from December 20, 2026",
            "June 31, 2026",
            "December 2026",
        ],
    )
    def test_what_is_not_an_event_date(self, text):
        assert archive_warnings.dates_in(text) == []


class TestSnapshotPredates:
    def test_a_copy_older_than_the_cited_order_is_flagged(self):
        [warning] = _find([_entry(SNAPSHOT)], "Order of December 17, 2026")
        assert warning["kind"] == archive_warnings.PREDATES
        assert "2026-12-13" in warning["detail"]
        assert "2026-12-17" in warning["detail"]

    @pytest.mark.parametrize(
        "text",
        [
            "Order of December 13, 2026",
            "Notice of December 1, 2026",
            "Rule taking effect March 1, 2027",  # announced, not yet happened
        ],
    )
    def test_a_copy_that_can_hold_it_is_not(self, text):
        assert _find([_entry(SNAPSHOT)], text) == []

    def test_a_cited_snapshot_is_dated_by_its_url(self):
        url = "https://web.archive.org/web/20261213000000/https://agency.example/d"
        draft = f"X. [1]\n\n## Sources\n\n[1] Order of December 17, 2026 {url}\n"
        [warning] = archive_warnings.find(
            [{"url": url, "wayback": {}}], draft=draft, today=TODAY
        )
        assert warning["kind"] == archive_warnings.PREDATES


class TestUnarchivable:
    @pytest.mark.parametrize(
        "wb",
        [
            {"archived": False, "capture_retry_category": "permanent"},
            {"archived": False, "capture_redirected_off_site": True},
            {"archived": True, "snapshot_is_error_capture": True},
        ],
    )
    def test_what_archive_org_showed(self, wb):
        [warning] = _find([_entry(wb)])
        assert warning["kind"] == archive_warnings.UNARCHIVABLE

    def test_a_site_that_refused_us_and_has_no_snapshot(self):
        links = [{"url": URL, "origin_failure": "blocked"}]
        [warning] = _find([_entry({"archived": False})], links=links)
        assert "403" in warning["detail"]

    @pytest.mark.parametrize(
        "entry",
        [
            # Deferred to the background pass: nothing is known against it.
            _entry(
                {"archived": False, "archive_outcome": wayback.ARCHIVE_NOT_ATTEMPTED}
            ),
            _entry({"archived": False}, origin_failure="timeout"),
            _entry(SNAPSHOT, origin_failure="blocked"),
        ],
    )
    def test_what_is_not_flagged(self, entry):
        assert _find([entry]) == []

    def test_the_report_has_a_section_for_them(self):
        warnings = _find([_entry({"archived": True, "snapshot_is_error_capture": 1})])
        text = report_markdown.render_report_markdown({"archive_warnings": warnings})
        assert "## Sources to fix before publishing" in text
        assert f"[1] {URL}" in text


class TestNotifications:
    @pytest.fixture
    def archiver(self, monkeypatch):
        """Drain with no archive.org; ``outcomes`` decides each URL's answer."""
        outcomes = {}

        def _archive(items, creds, pipeline_cfg, pending):
            return [
                {"url": i["url"], "wayback": outcomes.get(i["url"], SNAPSHOT)}
                for i in items
            ]

        monkeypatch.setattr(archive_followup, "_archive", _archive)
        monkeypatch.setattr(archive_followup, "_load_creds", lambda w: (None, {}))
        monkeypatch.setattr(archive_followup, "_slow_down", lambda: None)
        monkeypatch.setattr(archive_followup, "BATCH_SIZE", 1)
        monkeypatch.setattr(archive_queue, "classify_host", lambda url: "public")
        return outcomes

    def _put(self, root, *names):
        archive_queue.put(
            root,
            [
                {"url": f"https://example.org/{n}", "capture": True, "wayback": {}}
                for n in names
            ],
            config_dir=root,
            publication="p",
            label="demo",
        )

    def test_one_toast_when_an_articles_last_source_is_done(
        self, tmp_path, archiver, no_desktop_notifications
    ):
        self._put(tmp_path, "a", "b")
        archive_followup.drain(tmp_path, wait=False)
        assert no_desktop_notifications == [
            ("Archiving finished: demo", "Every source has a snapshot.")
        ]

    def test_it_says_how_many_need_the_author(
        self, tmp_path, archiver, no_desktop_notifications
    ):
        archiver["https://example.org/a"] = {
            "archived": False,
            "archive_outcome": wayback.ARCHIVE_SUBMIT_FAILED,
            "submission_retry_category": "permanent",
        }
        self._put(tmp_path, "a", "b")
        archive_followup.drain(tmp_path, wait=False)
        [(_, body)] = no_desktop_notifications
        assert body.startswith("1 source(s) could not be archived")

    def test_nothing_while_a_source_is_still_waiting(
        self, tmp_path, archiver, no_desktop_notifications
    ):
        archiver["https://example.org/a"] = {"archived": False}
        self._put(tmp_path, "a")
        archive_followup.drain(tmp_path, wait=False)
        assert no_desktop_notifications == []

    def test_a_blocked_archiver_says_so_once(
        self, tmp_path, archiver, monkeypatch, no_desktop_notifications
    ):
        monkeypatch.setattr(wayback, "rate_limited_out", lambda: True)
        monkeypatch.setattr(archive_followup, "MAX_BREAKER_WAIT_SECONDS", 0)
        self._put(tmp_path, "a")
        archive_followup.drain(tmp_path, wait=False)
        [(title, _)] = no_desktop_notifications
        assert title == "Archiving is waiting on archive.org"

    def test_turned_off_it_only_logs(self, no_desktop_notifications, caplog):
        caplog.set_level("INFO")
        archive_notify.send("T", "B", enabled=False)
        assert no_desktop_notifications == [] and "T: B" in caplog.text


def test_the_text_is_never_part_of_the_script():
    with patch.object(archive_notify.sys, "platform", "win32"):
        with patch.object(
            archive_notify.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0),
        ) as run:
            assert _REAL_SHOW("$(Remove-Item x)", "body") is True
    assert "Remove-Item" not in " ".join(run.call_args.args[0])
    assert run.call_args.kwargs["env"]["CI_TOAST_TITLE"] == "$(Remove-Item x)"


#: Taken at import, before the autouse fixture replaces it.
_REAL_SHOW = archive_notify._show
