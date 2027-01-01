"""Cited sources an author should know about before publishing.

Two things that are otherwise found on the night of publishing, or by a reader:

* **Unarchivable.** No usable snapshot exists, and what this run saw says
  archive.org is unlikely to make one: the site refused our own request, or
  archive.org failed on it in a way that will repeat.
* **Snapshot predates the event.** The copy is older than a date the citation
  names, so it may not hold what is cited: a docket page saved on the 13th,
  cited for an order of the 17th.

Both are advisory. A date in a citation can be an effective date the page
announced in advance, which is why the wording asks the author to check.
"""

import datetime
import re

from . import draft_citations, wayback

UNARCHIVABLE = "unarchivable"
PREDATES = "snapshot_predates"

#: Refusals of our own request that archive.org's crawler tends to get too.
_REFUSALS = {"auth_required", "blocked"}

_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_MONTH = r"(?:%s)[a-z]*\.?" % "|".join(_MONTHS)
_DATE = re.compile(
    rf"\b(?:(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})"
    rf"|(?P<m1>{_MONTH})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y1>\d{{4}})"
    rf"|(?P<d2>\d{{1,2}})\s+(?P<m2>{_MONTH}),?\s+(?P<y2>\d{{4}}))\b",
    re.IGNORECASE,
)
#: A date that does not date the cited document: when the author looked, or
#: when something the page announces takes effect.
_ACCESSED = re.compile(
    r"(?:accessed|retrieved|visited|viewed|checked|verified|pulled|fetched|"
    r"downloaded|captured|read|as of|effective(?: from)?|in effect from)\W*(?:on\W*|as of\W*)?$",
    re.I,
)
_SNAPSHOT_STAMP = re.compile(r"/web/(\d{8})\d*")


def dates_in(text):
    """Full calendar dates named in ``text``, access dates left out."""
    found = []
    for match in _DATE.finditer(text or ""):
        if _ACCESSED.search(text[: match.start()]):
            continue
        part = match.groupdict()
        try:
            if part["iso"]:
                found.append(datetime.date.fromisoformat(part["iso"]))
                continue
            month = part["m1"] or part["m2"]
            found.append(
                datetime.date(
                    int(part["y1"] or part["y2"]),
                    _MONTHS.index(month[:3].lower()) + 1,
                    int(part["d1"] or part["d2"]),
                )
            )
        except ValueError:  # "June 31", or a word that only starts like a month
            continue
    return found


def snapshot_date(wb):
    """The day a snapshot was taken, or None."""
    stamp = str(wb.get("snapshot_ts") or "")
    if not stamp[:8].isdigit():
        match = _SNAPSHOT_STAMP.search(str(wb.get("snapshot_url") or ""))
        stamp = match.group(1) if match else ""
    try:
        return datetime.datetime.strptime(stamp[:8], "%Y%m%d").date()
    except ValueError:
        return None


def unarchived(entry):
    """True when no snapshot that holds the page is known."""
    wb = entry.get("wayback") or {}
    return wb.get("archived") is not True or bool(wb.get("snapshot_is_error_capture"))


def _why_unarchivable(wb, origin_failure):
    if wb.get("snapshot_is_error_capture"):
        return "the only snapshot is a capture of an error page"
    if wb.get("capture_redirected_off_site"):
        return "archive.org is redirected to another site when it captures it"
    category = wb.get("submission_retry_category") or wb.get("capture_retry_category")
    if category == "permanent":
        return "archive.org refused it in a way that will repeat"
    if origin_failure in _REFUSALS:
        label = wayback.FALLBACK_REASON_LABELS.get(origin_failure, origin_failure)
        return f"the site refused this run's request ({label}) and has no snapshot"
    return None


def find(entries, draft=None, links=None, today=None):
    """``[{"kind", "marker", "url", "detail"}]``, one per URL and kind.

    ``entries`` carry ``url`` and ``wayback``. ``draft`` supplies each URL's
    citation text, and ``links`` (the link check) how the site answered.
    """
    today = today or datetime.date.today()
    citations = draft_citations.DraftCitations(draft or "")
    refused = {
        link["url"]: link.get("origin_failure")
        for link in links or []
        if isinstance(link, dict) and link.get("url")
    }
    found = {}
    for entry in entries:
        url = entry.get("url") if isinstance(entry, dict) else None
        if not url:
            continue
        wb = entry.get("wayback") or {}
        marker = entry.get("marker")
        reason = unarchived(entry) and _why_unarchivable(
            wb, entry.get("origin_failure") or refused.get(url)
        )
        if reason:
            found[(UNARCHIVABLE, url)] = {"marker": marker, "detail": reason}
        taken = snapshot_date(wb) if wb.get("archived") else None
        if taken is None and draft_citations.is_archive_url(url):
            taken = snapshot_date({"snapshot_url": url})
        if taken is None:
            continue
        named = [
            day
            for text in citations.descriptions_for(url)
            for day in dates_in(text)
            if taken < day <= today
        ]
        if named:
            found[(PREDATES, url)] = {
                "marker": marker,
                "detail": f"saved {taken.isoformat()}, but the citation names "
                f"{max(named).isoformat()}; check the copy holds it",
            }
    return [{"kind": kind, "url": url, **rest} for (kind, url), rest in found.items()]


def lines(warnings):
    """One line each, for the console and the report."""
    heads = {
        UNARCHIVABLE: "May not be archivable",
        PREDATES: "Archive copy may predate what is cited",
    }
    out = []
    for warning in warnings:
        marker = f"[{warning['marker']}] " if warning.get("marker") else ""
        out.append(
            f"{heads[warning['kind']]}: {marker}{warning['url']} ({warning['detail']})"
        )
    return out
