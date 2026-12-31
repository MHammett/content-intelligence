"""Citation-review-specific wayback policy, on top of the shared ``spn_client`` engine.

The archive.org submit/check engine itself (rate pacing, circuit breaker,
dual-mode SPN2 submission, the archive-outcome vocabulary) moved to the
standalone ``spn-client`` package — extracted from this module so it could be
shared with other projects that were each independently re-implementing the
same thing. This module now holds only what's specific to citation review:
which HTTP failures on a citation's live link justify falling back to an
archive copy, and how to summarize a wayback result for a human reader.
"""

import logging
import os
import re
import ssl
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import requests

from ci_core.http import UnsafeURLError

from spn_client import (
    ARCHIVE_ARCHIVED,
    ARCHIVE_CAPTURE_FAILED,
    ARCHIVE_NOT_ATTEMPTED,
    ARCHIVE_OUTCOME_LABELS,
    ARCHIVE_PENDING,
    ARCHIVE_SUBMIT_FAILED,
    ARCHIVE_SUBMITTED,
    DEFAULT_STALE_DAYS,
    SHARED_STATE_ENV,
    CaptureCapacityResult,
    CheckResult,
    JobStatusResult,
    SubmitResult,
    SystemStatusResult,
    breaker_reason,
    capture_capacity,
    categorize_job_error,
    check_job_status,
    default_shared_state_path,
    note_outcome,
    pace,
    paced_get,
    rate_limited_out,
    request_counts,
    service_health_note,
    snapshot_raw_url,
    submit,
    system_status,
    use_shared_state,
)
from spn_client import check as _spn_check
from spn_client import reset_rate_limit_state as _spn_reset_rate_limit_state

from .wayback_lookup_cache import STORE_FILENAME, LookupCache

#: The spn-client 0.5.0 functions this module calls, under private names so a
#: test can put a fake in one place (and so the suite can keep every test off
#: the real per-user file: see ``no_machine_wide_archive_clock`` in conftest).
_spn_pace = pace
_spn_note_outcome = note_outcome
_spn_breaker_reason = breaker_reason
_spn_use_shared_state = use_shared_state
_spn_default_shared_state_path = default_shared_state_path
_spn_request_counts = request_counts

__all__ = [
    "ARCHIVE_ARCHIVED",
    "ARCHIVE_CAPTURE_FAILED",
    "ARCHIVE_NOT_ATTEMPTED",
    "ARCHIVE_OUTCOME_LABELS",
    "ARCHIVE_PENDING",
    "ARCHIVE_SUBMIT_FAILED",
    "ARCHIVE_SUBMITTED",
    "DEFAULT_STALE_DAYS",
    "FALLBACK_REASON_LABELS",
    "SHARED_STATE_ENV",
    "ArchiveBreakerOpen",
    "CaptureCapacityResult",
    "CheckResult",
    "JobStatusResult",
    "SubmitResult",
    "SystemStatusResult",
    "CAPTURE_SECRET_OPTIONS",
    "breaker_reason",
    "CAPTURE_SETTING_OPTIONS",
    "capture_capacity",
    "capture_options",
    "categorize_job_error",
    "certificate_error",
    "certificate_failure_summary",
    "check",
    "check_job_status",
    "cached_archive_match",
    "close_lookup_cache",
    "default_shared_state_path",
    "enable_shared_rate_limit",
    "fallback_reason_for_exception",
    "fallback_reason_for_status",
    "forget_lookup",
    "format_request_summary",
    "format_summary",
    "lookup_cache_summary",
    "lookup_was_rate_limited",
    "note_outcome",
    "open_lookup_cache",
    "pace",
    "paced_fetch",
    "remember_archive_match",
    "paced_get",
    "polite_fetch",
    "rate_limited_out",
    "remember_lookup",
    "request_counts",
    "request_summary",
    "reset_rate_limit_state",
    "service_health_note",
    "snapshot_raw_url",
    "submit",
    "system_status",
    "transport_failure_summary",
    "use_shared_state",
]

log = logging.getLogger(__name__)


#: The lookup memo every ``check()`` in this process reads first. Module-level
#: for the same reason spn-client's pacing state is: the link pass and the
#: citation resolver are separate modules that must share one answer per URL,
#: and threading a cache object through both call chains would touch every
#: signature between the pipeline and the lookup. Memory-only until the
#: pipeline opens a store; ``open_lookup_cache`` replaces it at run start,
#: which also empties the memo so one run's answers do not leak into the next
#: run in the same process (tests, mostly).
_lookup_cache = LookupCache()


#: How long archive.org's circuit breaker stays shut before this run tries
#: again. spn-client's breaker, once tripped, stays open for the rest of the
#: process, and archive.org's throttle is episodic: all 429s for a few minutes,
#: then all 200s (spn-client's own notes, 2026-08-12 and 08-15). On
#: brockovich-fact-check run 2 it tripped in link validation at 05:47 and
#: Section 9, 40 minutes later, skipped all 188 of its lookups and the archive
#: fallback for the pages that refused us (issue #445).
BREAKER_COOLDOWN_SECONDS = 300

#: Reopenings per run. Each costs at most the five refused lookups it takes to
#: trip again, so two bound the extra load on archive.org to ten requests.
_MAX_BREAKER_REOPENS = 2

_breaker = {"seen_open": None, "first_seen_open_utc": None, "reopened": 0}


def submission_url(url):
    """The form of ``url`` to hand to Save Page Now.

    Save Page Now answers "unreachable" (``error:no-captures``) for a URL whose
    query string holds a literal colon, though the site is up and answers a
    direct request. Observed 2026-11-30 on RIPEstat:
    ``...asn-neighbours/data.json?resource=AS12389&query_time=2026-11-29T00:00:00``
    failed, and the same URL with ``T00%3A00%3A00`` captured the real JSON.
    The Wayback availability API resolves the colon form to that capture, so
    the citation need not change. Only the query string is touched, and only
    colons in it; a URL without one is returned as it came.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if ":" not in parts.query:
        return url
    return urlunsplit(parts._replace(query=parts.query.replace(":", "%3A")))


def reset_rate_limit_state():
    """spn-client's run-start reset, plus this module's record of the breaker."""
    _spn_reset_rate_limit_state()
    _breaker.update(seen_open=None, first_seen_open_utc=None, reopened=0)


def enable_shared_rate_limit(enabled=True):
    """Put this process on the machine-wide archive.org clock. Returns the
    file's path, or None when the clock is this process's own.

    archive.org limits per IP address. Several reviews and archive passes run
    on one machine at once, and until this each paced itself as if it had the
    whole budget: four runs inside 45 minutes on 2026-10-29, and on 2026-11-11
    archive passes whose connections archive.org refused outright. With the
    shared file every process on the machine takes turns on one clock, a 429
    or a refused connection in one backs all of them off, and the breaker one
    trips stops the rest.

    The file is spn-client's per-user default, so any other project using
    spn-client shares it too. ``SPN_CLIENT_SHARED_STATE`` names a different
    one; ``pipeline.wayback_shared_rate_limit: false`` turns it off. A file
    that cannot be opened is spn-client's to report: it logs and paces the
    process on its own.
    """
    if not enabled:
        _spn_use_shared_state(None)
        return None
    path = os.environ.get(SHARED_STATE_ENV) or _spn_default_shared_state_path()
    _spn_use_shared_state(path)
    log.info("archive.org pacing is shared machine-wide through %s", path)
    return path


class ArchiveBreakerOpen(Exception):
    """An archive.org fetch that was not made because the breaker is open."""

    def __init__(self, message=None):
        # A default, because this reaches reports through ``str(exc)`` at
        # call sites that know nothing about it.
        super().__init__(
            message
            or "archive.org's rate-limit breaker is open, so the request was not sent"
        )


def _retry_after(resp):
    """The response's ``Retry-After`` in seconds, or None to let spn-client
    choose. Only the delta-seconds form; archive.org does not send a date."""
    try:
        return float(resp.headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        return None


def paced_fetch(fetch, url, timeout, *, min_interval=None, **kwargs):
    """``fetch(url, timeout=timeout, **kwargs)`` for an archive.org URL, on spn-client's clock.

    For the snapshot reads that cannot go through spn-client's own GET because
    they need ``safe_get``'s SSRF guard: the resolver's archive fallback, the
    archive-match comparison and link validation's fallback. They used to call
    ``safe_get`` directly, so they were neither paced nor counted, and a run
    kept reading snapshots while spn-client was backing off its own calls to
    the same address.

    Nothing is sent while the breaker is open (``ArchiveBreakerOpen``). The
    caller passes its own ``fetch`` so the name its tests patch still works.

    ``min_interval`` widens the gap before this request on the shared clock,
    the way ``submit()`` widens it for a capture; ``None`` is spn-client's
    default. It is not passed to ``fetch``.
    Whatever ``fetch`` returns or raises is passed on unchanged, after
    spn-client has been told about it: a 429 or a refused connection here
    backs off and counts exactly as one inside spn-client would.
    """
    if rate_limited_out():
        raise ArchiveBreakerOpen()
    _spn_pace(min_interval)
    try:
        resp = fetch(url, timeout=timeout, **kwargs)
    except Exception as exc:
        _spn_note_outcome(exc=exc)
        raise
    _spn_note_outcome(
        status_code=getattr(resp, "status_code", None),
        retry_after=_retry_after(resp),
    )
    return resp


def _on_archive_org(url):
    """True when ``url``'s host is archive.org or under it.

    The host, parsed: ``example.com/web.archive.org/x`` and
    ``web.archive.org.example.com`` are not archive.org. archive.today is a
    different service with its own limits and is not on this clock.
    """
    try:
        host = (urlsplit(url).hostname or "").lower()
    except (AttributeError, TypeError, ValueError):
        return False
    return host == "archive.org" or host.endswith(".archive.org")


def polite_fetch(fetch, url, timeout, **kwargs):
    """``fetch(url, timeout=timeout, **kwargs)``, on archive.org's clock when
    that is where ``url`` points.

    For every fetch of a URL the pipeline did not choose: a cited source, a
    link, a page handed in to build a handoff from. A draft can cite a
    ``web.archive.org`` URL outright (the report itself recommends citing the
    archived copy), and that page was read by the same code as any other
    source, off the clock and uncounted (issue #489). Any other host is
    fetched exactly as before.

    Decided on the URL asked for. A page elsewhere that redirects to
    archive.org is still followed unpaced; ``safe_get`` follows redirects
    itself and that hop is not visible here.
    """
    if _on_archive_org(url):
        return paced_fetch(fetch, url, timeout, **kwargs)
    return fetch(url, timeout=timeout, **kwargs)


#: Reasons ``reopen_breaker_if_cooled`` leaves alone. A refused connection is
#: archive.org closing the address rather than pacing it (third-party reports
#: put a firewall block at an hour), so five minutes is not a cooldown for it.
#: A machine-wide trip lives in the shared file, which a reset here does not
#: touch and which closes on its own.
_NEVER_REOPENED = ("connection_refused", "machine_wide")


def note_breaker_state():
    """Record when the breaker was first seen open; return whether it is open.

    spn-client does not say when it tripped, so this records when a caller
    first saw it open, which is the latest it can have tripped.
    """
    if not rate_limited_out():
        return False
    if _breaker["seen_open"] is None:
        _breaker["seen_open"] = time.monotonic()
        if _breaker["first_seen_open_utc"] is None:
            _breaker["first_seen_open_utc"] = datetime.now(timezone.utc)
    return True


def reopen_breaker_if_cooled(cooldown=BREAKER_COOLDOWN_SECONDS, now=None):
    """Close an open breaker that has been open at least ``cooldown`` seconds.

    Called before Section 9 resolves, so a throttle that ended while the
    ensemble ran does not cost every citation its archive lookup. Returns True
    when it reopened. If archive.org is still refusing, the breaker trips again
    after spn-client's usual five refused lookups.
    """
    if not note_breaker_state():
        return False
    if _spn_breaker_reason() in _NEVER_REOPENED:
        return False
    now = time.monotonic() if now is None else now
    waited = now - _breaker["seen_open"]
    if waited < cooldown or _breaker["reopened"] >= _MAX_BREAKER_REOPENS:
        return False
    _spn_reset_rate_limit_state()
    _breaker["seen_open"] = None
    _breaker["reopened"] += 1
    log.info(
        "archive.org's rate-limit breaker had been open for %d min; trying "
        "archive lookups again (reopening %d of %d this run)",
        waited // 60,
        _breaker["reopened"],
        _MAX_BREAKER_REOPENS,
    )
    return True


def breaker_summary():
    """``{}`` when the breaker never opened this run, else when and what followed."""
    first = _breaker["first_seen_open_utc"]
    if first is None and not rate_limited_out():
        return {}
    summary = {
        "first_seen_open_utc": first.isoformat(timespec="seconds") if first else None,
        "reopened": _breaker["reopened"],
        "open_at_end": rate_limited_out(),
    }
    reason = _spn_breaker_reason()
    if reason is not None:
        # Present only while the breaker is open.
        summary["reason"] = reason
    return summary


def request_summary():
    """Requests sent to archive.org: by this run, and by this machine today.

    ``{}`` for a run that sent none, so a report archive.org never heard from
    carries no new field. Otherwise ``run`` (per endpoint) and ``run_total``,
    and, when the machine-wide clock is on, ``machine_today_utc`` and its
    total: every run on this machine since midnight UTC, this one included.
    That second number is the one archive.org limits and the one no single
    run could see. Counts are requests, retries included, not URLs.
    """
    run = _spn_request_counts()
    if not run:
        return {}
    summary = {"run": dict(sorted(run.items())), "run_total": sum(run.values())}
    machine = _spn_request_counts(machine_wide=True)
    if machine:
        summary["machine_today_utc"] = dict(sorted(machine.items()))
        summary["machine_today_utc_total"] = sum(machine.values())
    return summary


def format_request_summary(summary):
    """One log line for ``request_summary()``, or None when it is empty."""
    if not summary:
        return None
    parts = ", ".join(f"{name} {n}" for name, n in summary["run"].items())
    text = f"archive.org requests: {summary['run_total']} this run ({parts})"
    if "machine_today_utc_total" in summary:
        text += f"; {summary['machine_today_utc_total']} from this machine today (UTC)"
    return text


def open_lookup_cache(history_root=None):
    """Start a run's lookup memo, backed by the store under ``history_root``.

    ``None`` keeps the memo in memory only, which is how ``--offline`` and the
    tests run: one answer per URL per run, nothing on disk. Returns the cache so
    a caller that wants to inspect it can.
    """
    global _lookup_cache
    _lookup_cache.close()
    path = Path(history_root) / STORE_FILENAME if history_root else None
    _lookup_cache = LookupCache(path)
    if path is not None and not _lookup_cache.summary()["persistent"]:
        log.warning(
            "Wayback lookup store %s could not be opened; lookups are not "
            "remembered across runs this time",
            path,
        )
    return _lookup_cache


def close_lookup_cache():
    """Close the store. The memo stays readable for the rest of the process."""
    _lookup_cache.close()


def lookup_cache_summary():
    """Counts for the log and report: see ``LookupCache.summary``."""
    return _lookup_cache.summary()


def cached_archive_match(snapshot_url, checksum):
    """A remembered snapshot-vs-live comparison, or None. See ``LookupCache.match_get``."""
    return _lookup_cache.match_get(snapshot_url, checksum)


def remember_archive_match(snapshot_url, checksum, verdict, detail):
    """Remember a snapshot-vs-live comparison. See ``LookupCache.match_put``."""
    _lookup_cache.match_put(snapshot_url, checksum, verdict, detail)


def forget_lookup(url):
    """Drop the remembered answer for ``url``; the next ``check()`` goes live."""
    _lookup_cache.forget(url)


def remember_lookup(url, answer):
    """Remember ``answer`` (a ``wayback`` dict naming a snapshot) as what a
    lookup of ``url`` would return.

    For a capture this run completed. archive.org's availability index lags a
    fresh capture by hours (spn-client's ``check`` docstring, point 3; seen
    here 2026-10-28: a PDF captured at 21:15 UTC read "not archived" two
    minutes later and was captured again). The capture's own answer is the
    truth for the next run, where a live lookup would be a second capture.
    """
    _lookup_cache.put(url, answer)


def check(
    url,
    timeout=10,
    stale_days=None,
    cdx_fallback=False,
    cdx_timeout=60,
):
    """``spn_client.check`` behind the run's lookup memo.

    Same signature and the same result shape, plus ``lookup_cached: True`` and
    ``lookup_checked_at`` on an answer that came from the memo rather than from
    archive.org, so a report can tell the two apart. See
    :mod:`.wayback_lookup_cache` for what is remembered and for how long.

    Concurrent misses for one URL take turns on a per-URL lock, so the second
    asks the memo again and finds the first's answer instead of paying a paced
    live call for it. A lookup that did not complete is not remembered, so a
    waiter whose leader got ``archived: None`` asks archive.org itself, which
    is exactly what it would have done without the memo.
    """
    cache = _lookup_cache
    if not isinstance(url, str):
        # Let spn-client raise its own ValueError for a non-URL.
        return _spn_check(
            url,
            timeout=timeout,
            stale_days=stale_days,
            cdx_fallback=cdx_fallback,
            cdx_timeout=cdx_timeout,
        )
    cache.note("lookups")
    hit, source = cache.lookup(url, stale_days=stale_days, cdx_fallback=cdx_fallback)
    if hit is not None:
        cache.note(f"{source}_hits")
        return hit
    with cache.lock_for(url):
        hit, _ = cache.lookup(url, stale_days=stale_days, cdx_fallback=cdx_fallback)
        if hit is not None:
            # The leader's answer, written while this thread waited for the lock.
            cache.note("run_hits")
            return hit
        result = _spn_check(
            url,
            timeout=timeout,
            stale_days=stale_days,
            cdx_fallback=cdx_fallback,
            cdx_timeout=cdx_timeout,
        )
        # Counted after the call, because only its answer says whether a
        # request went out: an open breaker and an archive URL are both
        # answered by spn-client without one. Counting before it reported 306
        # breaker skips as "sent to archive.org" (2026-10-29).
        if _lookup_was_skipped(result):
            cache.note("skipped")
        elif isinstance(result, dict) and result.get("is_archive_url"):
            cache.note("archive_urls")
        else:
            cache.note("live")
        cache.put(url, result, cdx_fallback=cdx_fallback)
        # A lookup refused for the rate limit is handed to the pass after the
        # review (issue #497), when a review has one open. Imported here, not
        # at the top: ``archive_deferral`` imports this module.
        if lookup_was_rate_limited(result):
            from . import archive_deferral

            deferral = archive_deferral.active()
            if deferral is not None:
                deferral.defer_lookup({"url": url})
        return result


#: The SPN2 capture options spn-client exposes on ``submit()`` that carry no
#: secret, with the type each must be. Safe to read from ``user.yaml``.
#:
#: ``js_behavior_timeout`` is bounded 0-30 by archive.org, not by us; a value
#: outside it is rejected by archive.org rather than clamped, which would cost
#: a capture request to discover.
CAPTURE_SETTING_OPTIONS = {
    "js_behavior_timeout": int,
    "skip_first_archive": bool,
    "capture_screenshot": bool,
    "outlinks_availability": bool,
    "delay_wb_availability": bool,
    "use_user_agent": str,
}

#: The three that carry a secret: a login for the page being captured, and a
#: cookie sent to it. These are read from the archive.org *credentials* entry,
#: never from ``pipeline.wayback_capture`` — a password belongs in the channel
#: the rest of this repo's secrets already use, not in a settings file that gets
#: copied between checkouts and pasted into issues.
#:
#: Worth knowing before enabling any of them: a source that needs a login to
#: read is one a reader cannot verify. Archiving it produces a snapshot of a
#: page nobody else can reach, which is a weaker citation than an honest "this
#: is paywalled". They exist here because archive.org supports them and the
#: choice is the author's, not because this pipeline recommends them.
CAPTURE_SECRET_OPTIONS = ("target_username", "target_password", "capture_cookie")


def capture_options(settings=None, creds=None):
    """Assemble ``submit()`` capture kwargs from config and credentials.

    Returns only keys the caller actually set. Every option archive.org offers
    defaults to off, and an omitted key is how spn-client is told "use the
    default" — passing an explicit ``False`` for each would send archive.org a
    capture request full of fields nobody asked about.

    An unknown or mistyped key is dropped with a warning rather than raising. A
    typo in an optional capture setting should not fail a review that would
    otherwise complete; but it must not pass silently either, because the
    failure mode is a run that quietly ignores what the author configured.
    """
    out = {}
    for key, value in (settings or {}).items():
        expected = CAPTURE_SETTING_OPTIONS.get(key)
        if expected is None:
            log.warning(
                "Ignoring unknown wayback_capture option %r (known: %s)",
                key,
                ", ".join(sorted(CAPTURE_SETTING_OPTIONS)),
            )
            continue
        # bool is a subclass of int, so an explicit bool check has to come first
        # or `capture_screenshot: true` would satisfy an int-typed option.
        if isinstance(value, bool) != (expected is bool) or not isinstance(
            value, expected
        ):
            log.warning(
                "Ignoring wayback_capture.%s: expected %s, got %r",
                key,
                expected.__name__,
                value,
            )
            continue
        if key == "js_behavior_timeout" and not 0 <= value <= 30:
            log.warning(
                "Ignoring wayback_capture.js_behavior_timeout=%r: archive.org "
                "accepts 0-30 seconds and refuses anything else",
                value,
            )
            continue
        if value in (False, ""):
            # Off is the default; saying so explicitly buys nothing.
            continue
        out[key] = value

    for key in CAPTURE_SECRET_OPTIONS:
        value = (creds or {}).get(key)
        if value:
            out[key] = value
    return out


#: HTTP statuses where the origin is reachable but refuses to serve *us* the
#: document. The resource itself is not claimed to be gone, so reading
#: archive.org's copy answers the question the origin declined to.
#:
#: Deliberately excluded:
#:   404 / 410 — the resource is genuinely gone. Surfacing that is the whole
#:     point of link validation; an archive copy would mask a real problem the
#:     author has to fix by re-sourcing the claim.
#:   5xx — the origin's own failure, not a refusal aimed at us. A transient 5xx
#:     will be fine by the time a reader clicks, and a persistent one means the
#:     source needs replacing; standing in an archived copy hides both. (A 5xx
#:     is also the shape a misconfigured origin returns for a page it no longer
#:     has, so treating it as "reachable content" is not safe.)
_FALLBACK_STATUSES = {
    401: "auth_required",
    403: "blocked",
    # Rate limiting is transient in a way the others aren't, but it is still
    # "the origin won't serve us right now" rather than "this is gone", and a
    # run shouldn't report a good link as broken because we asked too fast.
    # The distinct reason label keeps that visible in the report.
    429: "rate_limited",
}

#: Human-readable phrasing for each reason, for report output.
FALLBACK_REASON_LABELS = {
    "auth_required": "401 auth required",
    "blocked": "403 blocked",
    "rate_limited": "429 rate limited",
    "timeout": "origin timed out",
    "tls_untrusted": "origin's TLS certificate could not be verified",
    "unreachable": "origin unreachable",
}


#: The two texts spn-client's ``check()`` puts in ``error`` when archive.org's
#: rate limit is why a lookup came back ``archived: None``: the last 429 of a
#: lookup that exhausted its attempts ("429 Client Error: Too Many Requests for
#: url: ..."), and the circuit breaker's skip ("skipped: archive.org rate limit
#: tripped earlier this run ..."). ``check()`` sets no field for either; only
#: ``submit()`` sets ``rate_limited``. Matched on the words, lower-cased, so a
#: change of status-line casing does not hide it.
_BREAKER_SKIP_MARKER = "rate limit tripped"
_RATE_LIMIT_ERROR_MARKERS = ("too many requests", _BREAKER_SKIP_MARKER)


def _lookup_was_skipped(result):
    """True if spn-client's circuit breaker answered ``check()`` without asking
    archive.org. Unlike a 429, which is a request archive.org refused, a skip
    sent nothing, so it must not count as a lookup archive.org saw."""
    if not isinstance(result, dict) or result.get("archived") is not None:
        return False
    return _BREAKER_SKIP_MARKER in str(result.get("error") or "").lower()


def lookup_was_rate_limited(result):
    """True if a Wayback lookup returned no answer because archive.org refused it.

    Only an ``archived: None`` result can be one: ``True`` and ``False`` are
    archive.org's answer. An explicit ``rate_limited`` flag wins, in case a
    newer spn-client sets one on ``check()``; otherwise the ``error`` text is
    read, which is all 0.4.0 provides. ``TestLookupWasRateLimited`` feeds this
    the real ``check()`` output so a reworded message fails there.
    """
    if not isinstance(result, dict) or result.get("archived") is not None:
        return False
    if result.get("rate_limited"):
        return True
    error = str(result.get("error") or "").lower()
    return any(marker in error for marker in _RATE_LIMIT_ERROR_MARKERS)


def fallback_reason_for_status(status):
    """Reason label if an HTTP ``status`` warrants an archive fallback, else None.

    See ``_FALLBACK_STATUSES`` for what is in scope and, more importantly, what
    is deliberately not.
    """
    return _FALLBACK_STATUSES.get(status)


def fallback_reason_for_exception(exc):
    """Reason label if a fetch exception warrants an archive fallback, else None.

    Covers the "we never read the origin" failures — connect/read timeouts,
    connection errors (which is where ``requests`` puts DNS resolution
    failures), and a certificate that failed verification. These say nothing
    about whether the resource exists, only that we couldn't ask, so an archived
    copy is a legitimate substitute in exactly the way it is for a 403.

    A certificate failure is ``"tls_untrusted"``, not ``"unreachable"``, even
    though ``requests`` files ``SSLError`` under ``ConnectionError``. The two
    say different things about the link. "Unreachable" is also what a hostname
    that does not resolve gets, which the expansion pass reads as a sign the URL
    was invented; a certificate failure means a server answered, and the
    handshake stopped before any page was asked for. Every www.ntia.gov link in
    the 2026-09-17 smoke test was filed as "unreachable" this way. See
    ``certificate_error`` for why only certificate failures qualify, and not
    every TLS error.

    The archive fallback still applies to it. That is not because archive.org
    vouches for the origin's certificate — its crawler does not necessarily
    check one (Heritrix's default trust level accepts self-signed and expired
    certificates) — but because the fallback only ever answers what the page
    said, from a copy fetched over archive.org's own connection, which we do
    verify. ``archive_provenance`` says the content came from the archive, and
    the reason stays on the result, so the certificate failure is not hidden.
    It is never escalated to the TLS-impersonation tier: both tiers verify
    against the same roots, so a chain one rejects the other rejects too.

    An ``HTTPError`` is dispatched to ``fallback_reason_for_status`` so callers
    with one bare ``except`` don't have to special-case it.
    """
    if isinstance(exc, requests.exceptions.HTTPError):
        status = exc.response.status_code if exc.response is not None else None
        return fallback_reason_for_status(status)
    # Timeout first: ConnectTimeout subclasses both Timeout and ConnectionError,
    # and "timed out" is the more specific description of it.
    if isinstance(exc, requests.exceptions.Timeout):
        return "timeout"
    # Before ConnectionError, which is where requests files SSLError.
    if certificate_error(exc) is not None:
        return "tls_untrusted"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "unreachable"
    return None


def certificate_error(exc):
    """The certificate-verification failure behind ``exc``, or None.

    ``requests`` never raises ``ssl.SSLCertVerificationError`` itself. What a
    caller catches is ``requests.exceptions.SSLError`` wrapping urllib3's
    ``MaxRetryError``, whose ``reason`` is urllib3's ``SSLError``, whose first
    argument is the ``ssl`` error. So this follows the chain — ``args``,
    ``reason`` and ``__cause__`` — instead of testing the outer type, which
    cannot answer the question anyway: every TLS failure arrives as the same
    ``requests.exceptions.SSLError``, and most kinds are not about the
    certificate. A protocol mismatch, or a server that resets the handshake, is
    a connection that failed, not one that was refused trust, so those stay
    ``"unreachable"``. ``__context__`` is deliberately not followed: it records
    what was being handled when an exception was raised, not what caused it.

    Matched on type, never on message text. OpenSSL's message says "certificate
    verify failed", but truststore — the OS trust-store verifier — raises the
    same type with the *platform's* wording (on Windows, "A certificate chain
    processed, but terminated in a root certificate which is not trusted by the
    trust provider."), which a substring match would miss.
    """
    pending = [exc]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return current
        pending.extend(arg for arg in current.args if isinstance(arg, BaseException))
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            pending.append(reason)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return None


def _certificate_reason(err):
    """The verifier's own reason, e.g. "unable to get local issuer certificate".

    ``verify_message`` is set by OpenSSL's path in ``ssl`` and by truststore;
    a hand-built error has only its message.
    """
    return getattr(err, "verify_message", None) or str(err)


#: Last path segments that name a directory's own page, so a redirect from one
#: to the directory is a tidier address and not a lost document.
_SAME_PAGE_SEGMENTS = re.compile(r"(?i)^(index\.\w+|default\.\w+|amp)$")


def redirected_to_front_page(requested: str, landed: str) -> bool:
    """True when a deep link ended on the site's root or a parent of its path.

    What a site does when the document is unavailable or gone: every
    cia.gov/readingroom document answered 302 to the reading room's front page
    while it was down (issue #521). The answer is a 200, so only the address
    gives it away. Not proof the page is dead, since it can come back.

    A search-provider wrapper is excluded: its path says nothing about the page
    it forwards to.
    """
    if not requested or not landed or "grounding-api-redirect" in requested:
        return False
    was, now = urlsplit(requested), urlsplit(landed)
    before = [s for s in was.path.split("/") if s]
    after = [s for s in now.path.split("/") if s]
    if before and _SAME_PAGE_SEGMENTS.match(before[-1]):
        before = before[:-1]
    # A query on the landing address can name the document (/?p=5).
    if not before or len(after) >= len(before) or now.query:
        return False
    if not after:
        return True
    host = lambda parts: (parts.hostname or "").removeprefix("www.")  # noqa: E731
    return host(was) == host(now) and before[: len(after)] == after


def certificate_failure_summary(exc):
    """A reader-facing phrase for a certificate failure, or None for anything else.

    Stands in for the raw exception, which is what reports carried before:
    ``HTTPSConnectionPool(host='www.ntia.gov', port=443): Max retries exceeded
    with url: ... (Caused by SSLError(SSLCertVerificationError(1, '[SSL:
    CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local
    issuer certificate (_ssl.c:1032)')))``, on every www.ntia.gov link on
    2026-09-17. The one part of that an author can act on is the verifier's
    reason, and that is kept.
    """
    err = certificate_error(exc)
    if err is None:
        return None
    return f"TLS certificate could not be verified: {_certificate_reason(err)}"


def transport_failure_summary(exc, what):
    """One reader-facing sentence for an archive.org fetch that did not complete.

    Lives here rather than in ``spn_client`` for two reasons, and the second is
    the operative one:

    1. spn-client's README draws the responsibility line at "anything whose
       correct answer depends on archive.org's own API behavior" — how a report
       phrases a failure is explicitly on our side of it.
    2. The call site this exists for does not go through spn-client at all.
       ``_verify_archive_match`` reads a snapshot's raw bytes with ``safe_get``,
       our own SSRF-guarded fetch, so the exception it catches can be
       ``UnsafeURLError`` — raised when a hop resolves to a non-public address.
       spn-client has no reason to know that type exists, and its own summary
       would fold it into the generic "the request failed", which is exactly
       backwards: a guard rejection is a statement about the URL, not about
       archive.org being unreachable.

    The raw exception belongs in the log. Left unfiltered it reaches whoever
    reads the report as ``HTTPSConnectionPool(host='web.archive.org', port=443):
    Max retries exceeded with url: /save/status/... (Caused by
    NewConnectionError(... [WinError 10061] ...))`` — observed verbatim in a real
    run 2026-09-06. That invites the reader to debug our networking instead of
    telling them what it means for their citation.
    """
    if isinstance(exc, UnsafeURLError):
        return f"the address {what} resolved to a non-public host and was not fetched"
    if isinstance(exc, ArchiveBreakerOpen):
        return (
            f"archive.org's rate-limit breaker was open, so the request {what} "
            f"was not fetched"
        )
    if isinstance(exc, requests.exceptions.Timeout):
        return f"archive.org did not answer {what} within the timeout"
    # Before ConnectionError, which is where requests files SSLError. A
    # connection that was made and then not trusted is none of "refused,
    # dropped, or did not resolve".
    cert = certificate_error(exc)
    if cert is not None:
        return (
            f"archive.org's TLS certificate could not be verified {what} "
            f"({_certificate_reason(cert)})"
        )
    if isinstance(exc, requests.exceptions.ConnectionError):
        return (
            f"could not reach archive.org {what} — the connection was refused, "
            f"dropped, or the host did not resolve"
        )
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status:
        return f"archive.org answered HTTP {status} {what}"
    return f"the request to archive.org {what} failed"


def format_summary(wb):
    """One-line human-readable summary of a wayback result.

    The ``archived is None`` branch is the one that matters. It means the lookup
    never completed — the circuit breaker tripped, or the request failed — which
    is NOT the same as "there is no snapshot". Since the breaker makes a null the
    common case rather than a rare one, this says outright that it implies
    nothing about the page.
    """
    if wb.get("archived") is None:
        return (
            f"NOT CHECKED — the archive.org lookup did not complete "
            f"({wb.get('error', 'unknown error')}). This says nothing about "
            f"whether the page is archived."
        )
    if not wb.get("archived"):
        return "Not archived in Wayback Machine"
    age = wb.get("snapshot_age_days")
    stale = wb.get("snapshot_stale")
    age_str = f"{age}d ago" if age is not None else "age unknown"
    flag = " [STALE]" if stale else ""
    return f"Archived — latest snapshot {age_str}{flag}: {wb.get('snapshot_url', '')}"
