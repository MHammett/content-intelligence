"""
Render a consolidated review report (the dict produced by
``consolidation.build_report``) into a human-readable markdown document.

The saved JSON report holds everything the ensemble found, but nothing
renders it as prose a human can paste into a chat model or read directly —
only aggregate counts are printed to the console. This module fills that
gap, following the SECTION 1-8 structure documented in
``handoff_templates/review_report.md`` (section 9, citations, was added to
the pipeline after that template was written).

The no-dependency rule below is about the *provider adapters* — importing
``analysis.seo_suggest`` or ``adapters.citation.wayback`` would pull ``requests``
and the model clients in behind them, so their constants are duplicated here and
kept in step by a test. ``adapters.citation.disposition`` is exempt because it is
a leaf: a tuple, a lookup and a pure function, importing nothing itself.
"""

import re

from .adapters.citation import archive_warnings
from .adapters.citation.disposition import DISPOSITIONS, disposition
from .adapters.citation.wayback import lookup_was_rate_limited

# ``worklist`` is a second exempt import, for the same reason: it reads the same
# plain report dict, imports only the stdlib and the leaf module above, and so
# pulls nothing in behind it.
from .worklist import build_worklist, render_worklist

# ``claim_status`` is a third, on the same grounds: it reads the report dict
# and imports only ``passage_match``, ``fact_check_scope`` and the leaf above.
from . import claim_status

#: Order the suggested SEO fields render in: publication.md's SEO METADATA
#: order, then schema type, which that block no longer carries. Duplicated
#: from ``analysis.seo_suggest.FIELD_ORDER`` rather than imported so
#: this module stays a dependency-free renderer over a plain dict — importing
#: the suggestion module would pull the provider adapters in behind it. A test
#: asserts the two stay in step.
_SEO_FIELD_ORDER = ("meta_description", "og_title", "og_description", "schema_type")

#: Archive outcome vocabulary, duplicated from ``adapters.citation.wayback``'s
#: ``ARCHIVE_*`` constants rather than imported, for the same reason as
#: ``_SEO_FIELD_ORDER`` above: this module is a dependency-free renderer over a
#: plain dict, and importing the adapter would pull ``requests`` in behind it. A
#: test asserts the two sets stay in step.
_ARCHIVE_SUBMITTED = "submitted"
_ARCHIVE_ARCHIVED = "archived"
_ARCHIVE_PENDING = "pending"
_ARCHIVE_CAPTURE_FAILED = "capture_failed"
_ARCHIVE_SUBMIT_FAILED = "submit_failed"
_ARCHIVE_NOT_ATTEMPTED = "not_attempted"


def _wayback_summary(wb):
    """One line describing a wayback result, for a reader rather than a debugger.

    A wayback result is a dict, and ``_kv_lines`` dumped it raw — putting a
    reader in front of ``{'archived': None, 'error': '...'}`` and asking them to
    work out what it meant.

    The ``archived is None`` case is the one that has to be right: it means the
    lookup never completed, which is NOT "there is no snapshot". Since the rate
    limiter's circuit breaker skips every remaining lookup once it trips, a null
    is the common case in a throttled run rather than a rare one, and rendering
    it as anything resembling "not archived" would assert something the run
    never established.

    Deliberately duplicated from ``adapters.citation.wayback.format_summary``
    rather than imported, for the same reason ``_SEO_FIELD_ORDER`` above is:
    this module is a dependency-free renderer over a plain dict, and importing
    the wayback adapter would pull ``requests`` in behind it. A test asserts the
    two stay in step across all four states.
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
    age_str = f"{age}d ago" if age is not None else "age unknown"
    flag = " [STALE]" if wb.get("snapshot_stale") else ""
    return f"Archived — latest snapshot {age_str}{flag}: {wb.get('snapshot_url', '')}"


def _render_alternates(urls, indent="  "):
    """The other URLs tried for the same claim: a count first, then the list.

    ``_kv_lines`` dumped this as a raw Python list repr, which for a
    grounded-model citation is two or three 271-character opaque redirect URLs
    run together on a single line — 546 of the 2,682 characters in the Honda
    run's one content-mismatch entry, sitting above the line the author acts on.

    The URLs stay, because a reader auditing a tier has to be able to see which
    sources were tried. What changes is that the count leads, so the fact ("two
    other sources were checked") is legible without reading 546 characters of
    tracking URL, and each URL is its own subordinate line rather than part of a
    wrapped blob with quotes and brackets in it.

    Saying none of *them* supported the claim is safe in both places the
    resolver sets this field: the checksum branch records the attempts that
    failed *before* the one that succeeded, and the mismatch branch records
    every attempt other than the best one. Neither list ever holds a supporting
    source.

    The wording has to stop there, though. The resolver's own note says "none
    supported it either", which is true where it is written — under a refuted
    claim — and false under the five real checksum entries that also carry this
    field, where the primary source did support the claim. This renderer is
    shared by every tier, so it says only what is true of the alternates.
    """
    urls = [u for u in (urls or []) if u]
    if not urls:
        return []
    lines = [
        f"{indent}- Alternates checked: {len(urls)} other source(s) cited for "
        f"this claim were also fetched; none of them supported it."
    ]
    lines.extend(f"{indent}  - {u}" for u in urls)
    return lines


#: Reproducibility bookkeeping written onto findings by ``reproducibility
#: .annotate``. Excluded from the generic key/value dump everywhere, because
#: every site that shows them renders them deliberately through
#: ``_reproduction_note`` — "Reproduced in: 3" with no denominator beside it
#: says nothing a reader can use.
_REPRODUCIBILITY_FIELDS = ("reproduced_in", "reproduced_of")


def _kv_lines(d, exclude=()):
    """Render remaining key/value pairs of a flag dict as indented bullets."""
    lines = []
    for key, value in d.items():
        if key in exclude or key in _REPRODUCIBILITY_FIELDS:
            continue
        if value in (None, "", [], {}):
            continue
        if key == "wayback" and isinstance(value, dict):
            lines.append(f"  - Wayback: {_wayback_summary(value)}")
            continue
        if key == "read_coverage" and isinstance(value, dict):
            # On every entry that reached a verdict, so "not there" and "not
            # found in the part read" are never the same line.
            lines.append(f"  - Read: {_coverage_summary(value)}")
            continue
        if key == "alternates_checked" and isinstance(value, (list, tuple)):
            lines.extend(_render_alternates(value))
            continue
        label = key.replace("_", " ").capitalize()
        lines.append(f"  - {label}: {value}")
    return lines


def _coverage_summary(read):
    """``read_coverage`` as one line: what was read, and what stopped it."""
    from .adapters.citation.resolver import _LIMIT_NAMES, _coverage_sentence

    sentence = _coverage_sentence(read)
    limits = [_LIMIT_NAMES.get(limit, limit) for limit in read.get("limits") or ()]
    if limits:
        return (
            f"IN PART — {sentence} Left unread by {', '.join(limits)}; a claim not "
            f"found here may still be in the document."
        )
    return f"in full — {sentence}"


def _dicts(entries):
    """The dict entries of ``entries``, and how many were dropped.

    A findings list is meant to hold records, but a model can return text where
    a record was expected. Rendering used to raise ``AttributeError`` on the
    first one. Skipping is the smaller loss, so the count comes back alongside
    the survivors instead of being swallowed — see ``_skipped_note``.

    Not a truncation artifact, though this said so until measured.
    ``extract_json_with_salvage`` cuts only at complete-element boundaries and
    deliberately refuses to cut inside an object, so a truncated response drops
    whole entries rather than leaving partial ones — checked against five
    truncation shapes, none of which produced a non-dict element. What reaches
    here is a well-formed response whose elements are the wrong type, which a
    response schema would normally prevent. Every provider here enforces one
    except grounded gemini, which cannot; see ``ci_core.llm.schema``.
    """
    entries = entries or []
    kept = [e for e in entries if isinstance(e, dict)]
    return kept, len(entries) - len(kept)


def _mapping(value):
    """``value`` if it is a dict, else an empty one.

    The companion to ``_dicts`` for the case where a whole section, rather than
    one entry in it, arrived as something other than a record. Section 2 handles
    that case itself with a message saying so; this is for the call sites that
    only need to reach through it without raising.
    """
    return value if isinstance(value, dict) else {}


def _skipped_note(dropped_by_field):
    """One line accounting for entries dropped by ``_dicts``, or [].

    Dropping them silently would repeat the mistake the rest of this module is
    built to avoid: a section short by a finding reads exactly like a section
    that had one fewer finding to report. So it is counted and named. The field
    name is what makes it actionable: the entry cannot be rendered, but it was
    already written to the run's ``_report.json`` before this point, and the
    field says where to find it.
    """
    dropped_by_field = {f: n for f, n in dropped_by_field.items() if n}
    total = sum(dropped_by_field.values())
    if not total:
        return []
    where = ", ".join(f"`{f}` ({n})" for f, n in sorted(dropped_by_field.items()))
    one = total == 1
    field_ref = "that field" if len(dropped_by_field) == 1 else "those fields"
    return [
        f"> **{total} malformed {'entry' if one else 'entries'} skipped** — "
        f"{where}. {'That finding' if one else 'Those findings'} arrived as "
        f"something other than a record — a model returned text where a "
        f"finding was expected. This section is short by "
        f"{total}; the raw {'entry is' if one else 'entries are'} in this run's "
        f"`_report.json` under {field_ref}.",
        "",
    ]


#: Section keys carrying per-finding reproduction counts, with the labels used
#: in the summary table. Kept in the renderer rather than imported so this
#: module stays a dependency-free renderer over a plain dict; a test asserts it
#: stays in step with ``reproducibility``.
_REPRODUCIBILITY_SECTIONS = (
    ("section_1_consensus", "1 Consensus"),
    ("section_2_fact_check", "2 Fact-check"),
    ("section_3_voice", "3 Voice"),
    ("section_4_argument", "4 Argument"),
    ("section_5_completeness", "5 Completeness"),
)


def _render_reading_note(report):
    """The variance caveat, at the top where it frames everything below it.

    This is the honest core of the report. Every count, weight and ordering
    below is a property of one non-deterministic run at least as much as it is
    a property of the draft, and a reader who does not know that will read "4
    consensus flags" as a fact about their article. Measured: four full live
    runs of one unedited article produced 259 distinct findings, of which 18
    appeared in three or more of the four.

    It is deliberately not a footnote. A caveat placed after the findings is
    read after the reader has already formed a view of them.
    """
    repro = report.get("reproducibility") or {}
    calibration = repro.get("calibration") or {}
    runs = repro.get("comparable_run_count") or 0

    lines = [
        "## Reading this report",
        "",
        "**This is one run, and one run is not a measurement.** The review "
        "pipeline is not deterministic: repeat runs over an unedited draft "
        "return substantially different findings. The counts, the weights and "
        "the order of Section 1 are properties of this run at least as much as "
        "properties of the draft.",
        "",
    ]

    if runs:
        totals = repro.get("sections") or {}
        found = sum(s.get("findings", 0) for s in totals.values())
        at_least_half = sum(s.get("at_least_half", 0) for s in totals.values())
        never = sum(
            s.get("findings", 0) - s.get("reproduced", 0) for s in totals.values()
        )
        lines.append(
            f"**Measured on this draft.** This run was compared against "
            f"{runs} earlier run(s) of the same draft with the same ensemble "
            f"configuration — already on disk, so the comparison cost nothing. "
            f"Of {found} findings, {at_least_half} were raised again in at least "
            f"half of those runs and {never} appeared in none of them."
        )
        lines.append("")
        lines.append("| Section | Findings | Also in >=1 prior run | In >=half |")
        lines.append("|---|---:|---:|---:|")
        for key, label in _REPRODUCIBILITY_SECTIONS:
            stats = totals.get(key)
            if not stats:
                continue
            lines.append(
                f"| {label} | {stats.get('findings', 0)} | "
                f"{stats.get('reproduced', 0)} | {stats.get('at_least_half', 0)} |"
            )
        lines.append("")
        degraded = repro.get("degraded_runs") or 0
        if degraded:
            lines.append(
                f"{degraded} of the {runs} comparable run(s) were themselves "
                f"missing model passes. A run that never ran a domain cannot "
                f"reproduce a finding from it, so counts above are conservative "
                f"— read them as a floor, not a point estimate."
            )
            lines.append("")
    else:
        skipped = repro.get("skipped_count") or 0
        why = (
            f" {skipped} earlier run(s) of this article exist but none were "
            f"comparable — a different draft, or a different ensemble "
            f"configuration."
            if skipped
            else ""
        )
        lines.append(
            f"**Not measured for this draft.** No earlier run of this exact "
            f"draft and ensemble configuration was available, so nothing below "
            f"has been checked for reproducibility.{why} For calibration, a "
            f"{calibration.get('runs', 4)}-run test of one article found only "
            f"{calibration.get('reproduced_in_3_or_more', 18)} of "
            f"{calibration.get('distinct_findings', 259)} distinct findings "
            f"reproduced in three or more of the "
            f"{calibration.get('runs', 4)} runs. Running the same draft again "
            f"makes this section a measurement instead of an estimate."
        )
        lines.append("")

    lines.append(
        "A finding raised only once is not thereby wrong — most findings here "
        "are single-run, and single-run findings include real ones. It means "
        "the evidence for it is one sample."
    )
    lines.append("")
    lines.extend(_render_dropped(repro))
    return lines


#: How each tracked section is named in the dropped-findings list. A reader
#: being shown a finding this run never made needs to know which section would
#: have carried it; the numbers match the section headings below.
_DROPPED_SECTION_LABELS = {
    "section_1_consensus": "Section 1, consensus",
    "section_2_fact_check": "Section 2, fact-check",
    "section_3_voice": "Section 3, voice",
    "section_4_argument": "Section 4, argument",
    "section_5_completeness": "Section 5, completeness",
}


def _render_dropped(repro):
    """Findings every comparable prior run raised and this one did not.

    The other half of the reproducibility story, and the half a reader cannot
    reconstruct for themselves: the rest of this report can only annotate
    findings that are present. What this run *missed* is invisible by
    construction, and on measured history each run misses a great many.

    Safe to state plainly because comparability pins the draft: these runs
    reviewed the same text, so a finding here was not fixed between runs. It is
    noise in the earlier runs or a miss in this one.
    """
    dropped = repro.get("dropped") or {}
    findings = dropped.get("findings") or []
    if not findings:
        return []

    total = dropped.get("total", len(findings))
    lines = [
        f"### What this run may have missed ({total})",
        "",
        "Raised by **every** comparable prior run of this same draft, and not "
        "raised here. The draft did not change between those runs and this one "
        "— that is what makes them comparable — so nothing below was fixed in "
        "the meantime. Each is either noise in the earlier runs or a miss in "
        "this one, and the report cannot tell you which. They are listed "
        "because the alternative is that they vanish.",
        "",
    ]
    for finding in findings:
        label = _DROPPED_SECTION_LABELS.get(
            finding.get("section"), finding.get("section", "?")
        )
        bucket = finding.get("bucket")
        if bucket:
            label += f" / {bucket}"
        passage = finding.get("passage", "")
        lines.append(
            f"- **{label}** — raised in {finding.get('raised_in')} of "
            f'{finding.get("of")} prior runs: "{passage}"'
        )
    if total > len(findings):
        lines.append(
            f"- _...and {total - len(findings)} more, not listed. The full set "
            f"is in this run's `_report.json` under `reproducibility.dropped`._"
        )
    lines.append("")
    lines.append(
        "A `fact-check / confirmed` entry means a claim earlier runs verified "
        "went unchecked this time — a gap in coverage rather than a problem "
        "missed."
    )
    lines.append("")
    return lines


def _reproduction_note(finding):
    """Inline note saying how many comparable prior runs also raised a finding.

    Empty when the comparison could not be made, which is the first run of a
    draft and every run of an article whose history holds nothing comparable.
    Silence there is correct: an absent measurement must not read as a zero.
    """
    if not isinstance(finding, dict):
        return ""
    denominator = finding.get("reproduced_of")
    if not denominator:
        return ""
    seen = finding.get("reproduced_in", 0)
    if seen == 0:
        return f" [new — in none of {denominator} comparable prior runs]"
    return f" [also in {seen} of {denominator} comparable prior runs]"


#: Section 1 bands, strongest evidence first. Which one is used depends on
#: whether this draft has comparable history: with it, findings are grouped by
#: how often they actually reproduced, which is a measurement; without it, by
#: how many model passes flagged them, which is at least an integer count of
#: evidence rather than a weighted score that varies run to run.
def _consensus_bands(consensus_flags, comparable_runs):
    """Group Section 1 findings into bands, returning (title, note, entries).

    The list used to be rendered as a strict ranking by ``weight_sum``. On this
    project's own history that ranking is misleading: in one measured run the
    top-ranked finding (weight 2.5) appeared in none of the four comparable
    prior runs, while the finding ranked third appeared in all four. Ordering
    within a band is not meaningful and the bands say so.

    Deliberately says "reproduced", never "corroborated". This report already
    uses corroboration for a different axis — several models agreeing inside a
    single run, in Section 8's ranking and in the Ensemble Width block. Two
    findings can be corroborated and not reproduced, or the reverse, so reusing
    the word would leave the reader unable to tell which claim is being made.
    """
    if comparable_runs:
        strong, partial, unseen = [], [], []
        for entry in consensus_flags:
            denominator = entry.get("reproduced_of") or 0
            seen = entry.get("reproduced_in", 0)
            if denominator and seen * 2 >= denominator:
                strong.append(entry)
            elif seen:
                partial.append(entry)
            else:
                unseen.append(entry)
        return [
            (
                "Reproduced in earlier runs",
                "Raised again in at least half of the comparable prior runs of "
                "this same draft. The strongest signal this report has. "
                "Distinct from corroboration elsewhere in this report, which "
                "means several models agreed within this one run.",
                strong,
            ),
            (
                "Partly reproduced",
                "Raised in at least one comparable prior run, but not most.",
                partial,
            ),
            (
                "New in this run",
                "Raised only in this run. That does not make a finding wrong — "
                "most findings here are single-run — but it is the weakest "
                "evidence in the section.",
                unseen,
            ),
        ]

    multi, pair = [], []
    for entry in consensus_flags:
        if len(entry.get("models") or []) >= 3:
            multi.append(entry)
        else:
            pair.append(entry)
    return [
        ("Flagged by three or more passes", "", multi),
        ("Flagged by two passes", "", pair),
    ]


def numbered_consensus_bands(consensus_flags, comparable_runs=0):
    """Section 1's non-empty bands, each entry with the number the review prints.

    ``[(title, note, [(number, entry), ...]), ...]``. The numbers run on across
    the bands (1, 2, 3 ... with no restart), which is what ``#### N.`` in
    ``review.md`` shows and what the pull request review's ``F<N>`` items cite,
    so both are built from this one function and cannot drift apart.
    ``consensus_flags`` is the list of entries that could be read (``_dicts``).
    """
    counter = 0
    bands = []
    for title, note, entries in _consensus_bands(consensus_flags, comparable_runs):
        if not entries:
            continue
        numbered = []
        for entry in entries:
            counter += 1
            numbered.append((counter, entry))
        bands.append((title, note, numbered))
    return bands


def consensus_findings(report):
    """Section 1's findings of a saved report as ``[(number, entry)]``, in review order.

    ``number`` is the one ``review.md`` prints before the passage.
    """
    entries, _dropped = _dicts(report.get("section_1_consensus", []))
    runs = (report.get("reproducibility") or {}).get("comparable_run_count") or 0
    return [
        item
        for _title, _note, numbered in numbered_consensus_bands(entries, runs)
        for item in numbered
    ]


def _render_section_1(consensus_flags, comparable_runs=0):
    lines = ["## SECTION 1: Consensus Flags", ""]
    consensus_flags, dropped = _dicts(consensus_flags)
    lines.extend(_skipped_note({"section_1_consensus": dropped}))
    if not consensus_flags:
        lines.append(
            "_No consensus flag entry in this run could be read._"
            if dropped
            else "_No consensus flags._"
        )
        return lines

    lines.append(
        "> Grouped into bands, not ranked. Order within a band carries no "
        "meaning, and neither does the exact weight: the same finding on the "
        "same draft scored anywhere from 2.0 to 7.4 across repeat runs of this "
        "pipeline. See *Reading this report* above."
    )
    lines.append("")

    for title, note, numbered in numbered_consensus_bands(
        consensus_flags, comparable_runs
    ):
        lines.append(f"### {title} ({len(numbered)})")
        if note:
            lines.append(f"_{note}_")
        lines.append("")
        for counter, entry in numbered:
            passage = entry.get("passage", "")
            models = entry.get("models") or []
            weight = entry.get("weight_sum")
            lt = (
                " (LanguageTool also flagged)"
                if entry.get("languagetool_also_flagged")
                else ""
            )
            lines.append(f'#### {counter}. "{passage}"')
            # One decimal, and called a "run weight" rather than a weight. Two
            # decimals implied a precision the process does not have: the same
            # finding on the same draft scored 2.0 to 7.4 across repeat runs.
            # The pass count beside it is the actual evidence, and is an integer.
            attribution = f"- Flagged by {len(models)} pass(es): {', '.join(models)}"
            if isinstance(weight, (int, float)):
                attribution += f" — run weight {weight:.1f}"
            lines.append(f"{attribution}{lt}")
            note_text = _reproduction_note(entry)
            if note_text:
                lines.append(f"- Reproducibility:{note_text}")
            flags, flags_dropped = _dicts(entry.get("flags", []))
            lines.extend(_skipped_note({"section_1_consensus[].flags": flags_dropped}))
            for flag in flags:
                source = flag.get("source_model", "?")
                domain = flag.get("domain", "?")
                lines.append(f"  - **{source}:{domain}**")
                for kv in _kv_lines(
                    flag,
                    exclude=(
                        "domain",
                        "source_model",
                        "type",
                        "passage",
                        "passage_reference",
                        # Fact-check findings reach Section 1 now, and their
                        # quoted text lives in "claim" rather than "passage" —
                        # which is already the heading directly above, so
                        # printing it again under every source repeated the
                        # passage five or six times per entry.
                        "claim",
                    ),
                ):
                    lines.append(f"  {kv}")
            lines.append("")
    return lines


#: Buckets that state a verdict about a claim, and so are expected to carry
#: evidence for it. ``unverifiable`` and ``primary_source_needed`` are excluded
#: deliberately: both are the model declining to reach a verdict, which is the
#: honest answer when it has nothing to quote, and counting them as missing
#: evidence would penalise exactly the behaviour the prompt asks for.
_VERDICT_BUCKETS = ("confirmed", "outdated", "contradicted")


def _render_evidence_coverage(fact_check, quote_check=None):
    """A line saying how many verdicts arrived with checkable evidence.

    Section 9 exists because "a model asserts this" and "a document was read"
    are different things. The same gap opens one section earlier: a `confirmed`
    verdict is a model's judgment, and until the prompt asked for a verbatim
    quote and a direct URL there was nothing in the output to tell a reader
    whether it rested on anything they could open. In the 2026-08-12 run 85
    claims came back confirmed and 50 carried no URL at all.

    Since 2026-10-05 consolidation also enforces it: a verdict without both is
    moved to `unverifiable` or `primary_source_needed` and marked
    `demoted_from` (``consolidation._demote_unevidenced_verdicts``). So on a
    current report the counts below are full, and the line that matters is how
    many were moved; a report built before then still shows the shortfall.

    Since issue #344 a verdict is also moved when its quote was looked for on its
    cited page and not found (`quote_check: "not_found"` on the moved entry), and
    ``quote_check`` is the run's tally of that pass. The two kinds of move are
    counted apart: the first sentence below is about what the model failed to
    supply, the second about what the page did not say.
    """
    items = [i for b in _VERDICT_BUCKETS for i in (fact_check.get(b) or [])]
    demoted = [
        i
        for b in ("unverifiable", "primary_source_needed")
        for i in (fact_check.get(b) or [])
        if i.get("demoted_from")
    ]
    lines = []
    missed = [i for i in demoted if i.get("quote_check") == "not_found"]
    demoted = [i for i in demoted if i.get("quote_check") != "not_found"]
    if missed:
        lines += [
            f"**{len(missed)} verdict(s) quoted text that is not on the page they "
            "cite, and are listed under Unverifiable instead.** The page was "
            "fetched and read. A quote can be missing because it was paraphrased "
            "or reconstructed, or because it sits somewhere the fetch could not "
            "see (a script-rendered table, a later page of a listing), so open "
            "the page before treating the verdict as wrong. Each says which page "
            "in its own reason.",
            "",
        ]
    if demoted:
        lines += [
            f"**{len(demoted)} verdict(s) came back without the evidence the "
            "fact-check prompt requires — a direct URL and a verbatim quote from "
            "a page other than this article's own — and are listed under "
            "Unverifiable or Primary source resolution required instead.** Each "
            "says why in its own reason.",
            "",
        ]
    if quote_check and quote_check.get("verdicts"):
        lines += [
            f"**Quote check: {quote_check.get('found', 0)} of "
            f"{quote_check['verdicts']} verdict quote(s) were found on the page "
            f"they cite, {quote_check.get('not_found', 0)} were not, and "
            f"{quote_check.get('unchecked', 0)} could not be checked (page not "
            "readable, or over the run's limit).** An unchecked quote leaves its "
            "verdict where it is.",
            "",
        ]
    if not items:
        return lines
    quoted = sum(1 for i in items if (i.get("supporting_quote") or "").strip())
    linked = sum(1 for i in items if (i.get("source_url") or "").strip())
    lines += [
        f"**{quoted} of {len(items)} verdict(s) arrived with a verbatim "
        f"supporting quote; {linked} with a direct source URL.**",
        "",
    ]
    if quoted < len(items) or linked < len(items):
        lines += [
            "A verdict missing either one is the model's assertion rather than "
            "something you can open and check. It is not necessarily wrong — but "
            "it has not been shown to be right, and Section 9 will not be able "
            "to confirm it against a document either.",
            "",
        ]
    return lines


def _render_model_failures(report):
    """The failed passes, why they failed, and which section is short a model.

    "WARNING — failed model passes: openai:fact_check" was the whole of it.
    That says a pass died, but not that it died with "Response ended
    prematurely" after 413 seconds, and not that Section 2 was consequently
    built from four models instead of five. The second is the part that changes
    how the rest of the report should be read: consensus counts are votes, and
    a missing voter moves the threshold without moving the number printed
    beside it.
    """
    failures = report.get("model_failures") or []
    if not failures:
        return []

    details = report.get("model_failure_details") or []
    lines = [f"## ⚠ Failed model passes ({len(failures)})", ""]
    if not details:
        # A report written before the details existed. Say what is known.
        lines.append(f"Failed: {', '.join(failures)}")
        lines.append("")
        return lines

    for detail in details:
        elapsed = detail.get("elapsed_seconds")
        after = f" after {elapsed:.0f}s" if isinstance(elapsed, (int, float)) else ""
        lines.append(
            f"- **{detail.get('pass')}** ({detail.get('model')}) failed{after}: "
            f"{detail.get('error')}"
        )
        section = detail.get("section")
        if section:
            lines.append(
                f"  - {section} was built without this model. Its consensus "
                f"counts are out of a smaller pool than the run intended."
            )
    lines.append("")
    return lines


_SEVERITY_HEADING = {
    "critical": "Changed what the models were asked",
    "degrading": "Context the models would have used",
    "advisory": "Run bookkeeping",
}


def _render_handoff_gaps(report):
    """Which handoff fields were missing, what each cost, and the line to paste.

    Sits in the header rather than among the numbered sections, for the same
    reason the failed-passes block does: an incomplete handoff is not a finding
    about the article, it is context for reading every finding below. A reader
    who reaches SECTION 5 without knowing that `PRIMARY CLAIM` was empty will
    read a generic completeness flag as a fact about the draft rather than as
    an artefact of what the pass was told.

    The proposed values are **proposals**. The run was not conducted against
    them and never will be — ``handoff_gaps.assess`` runs after the last model
    call precisely so that it cannot be. Pasting one into the handoff and
    re-running is what makes it real.
    """
    gaps = report.get("handoff_gaps") or []
    if not gaps:
        return []

    lines = [f"## ⚠ Handoff metadata gaps ({len(gaps)})", ""]
    lines.append(
        "These fields were absent from the handoff. Each entry says what the "
        "absence cost *this* run, and what to write instead. Nothing proposed "
        "here was used in the review — a value you have not accepted is not a "
        "value the pipeline may act on. Paste the fix into the handoff and "
        "re-run to get the review these sections could not give you."
    )
    lines.append("")

    for severity in ("critical", "degrading", "advisory"):
        in_tier = [g for g in gaps if g.get("severity") == severity]
        if not in_tier:
            continue
        lines.append(f"### {_SEVERITY_HEADING[severity]}")
        lines.append("")
        for gap in in_tier:
            flag = (
                " — left as its template placeholder" if gap.get("placeholder") else ""
            )
            lines.append(f"**`{gap.get('label', gap.get('field', ''))}`**{flag}")
            lines.append("")
            lines.append(gap.get("impact", ""))
            lines.append("")
            suggestion = gap.get("suggestion")
            if suggestion:
                basis = gap.get("suggestion_basis")
                lines.append(
                    f"*Proposed, not used in this run. From {basis}. Paste it "
                    f"into the handoff if you agree with it:*"
                    if basis
                    else "*Proposed, not used in this run. Paste it into the "
                    "handoff if you agree with it:*"
                )
                lines.append("")
                lines.append("```")
                lines.extend(suggestion.splitlines())
                lines.append("```")
                lines.append("")
            elif gap.get("guidance"):
                lines.append(f"*What to add: {gap['guidance']}*")
                lines.append("")
    return lines


def _metadata_gap_note(report, domain):
    """One line naming the handoff fields this section was built without, or []."""
    missing = [
        g.get("label", g.get("field", ""))
        for g in (report.get("handoff_gaps") or [])
        if domain in (g.get("domains") or [])
    ]
    if not missing:
        return []
    fields = ", ".join(f"`{m}`" for m in missing)
    return [
        f"> **Built without {fields}** — those handoff fields were missing or "
        f"unfilled this run (see *Handoff metadata gaps* above). Findings here "
        f"reflect what the pass was told, not only what is in the draft.",
        "",
    ]


def _render_degradations(report):
    """Knock-on effects of a failed pass — what it cost a *different* section.

    ``report["degradations"]`` has had a producer and a console reader since it
    was added, and no reader for the report itself: the entry that says
    "Sections 2 and 9 are working from an incomplete claim list" scrolled past
    in the terminal and never reached ``run_N_*_review.md`` — the file the
    author keeps, re-reads, and pastes into a chat model. Of the two places it
    could be said, it was only ever said in the one that disappears.

    Sits with the failure blocks for the same reason the console prints it
    there: "perplexity:fact_check failed" and "9 claims verified" are
    separately unremarkable, and it is the link between them that tells a
    reader which numbers below to distrust.
    """
    degradations = report.get("degradations") or []
    if not degradations:
        return []

    lines = [f"## ⚠ Knock-on effects of failed passes ({len(degradations)})", ""]
    for entry in degradations:
        # ``section`` is a comma-joined title string; older reports predate the
        # key entirely. Neither is worth failing a render over.
        where = entry.get("section")
        caused_by = entry.get("caused_by") or []
        heading = where or "Affected sections"
        lines.append(f"**{heading}**")
        if caused_by:
            lines.append(f"- Caused by: {', '.join(caused_by)}")
        lines.append("")
        lines.append(entry.get("detail", ""))
        lines.append("")
    return lines


def _render_domains_not_run(report):
    """Header block naming domains no model reviewed, or [].

    Sits beside the failed-passes block rather than inside it because the two
    say different things about how to read the report. A failed pass narrows
    the pool a section was built from. This removes the section's basis
    entirely, and it is the one a reader is least equipped to notice on their
    own — there is no error, no warning count, and no missing model name
    anywhere in the report to prompt the question.
    """
    details = report.get("domains_not_run") or []
    if not details:
        return []

    lines = [f"## ⚠ Domains not reviewed ({len(details)})", ""]
    for detail in details:
        section = detail.get("section") or detail.get("domain")
        lines.append(
            f"- **{detail.get('domain')}** — {detail.get('reason')}. "
            f"{section} is empty because nothing ran, not because the draft "
            f"is clean."
        )
    lines.append("")
    return lines


def _code_list(names):
    """Bucket names as a reader-facing list: `a`, `b` and `c`."""
    quoted = [f"`{n}`" for n in names]
    if len(quoted) < 3:
        return " and ".join(quoted)
    return ", ".join(quoted[:-1]) + f" and {quoted[-1]}"


def _cut_description(detail):
    """Where a truncated pass stopped, in one clause, or ''.

    ``cut_in`` — the bucket the raw text was inside — says which of two very
    different things happened: cut partway through a bucket that therefore
    arrived short, or cut inside the first entry of the next one, which salvage
    then dropped whole. The parsed data alone cannot tell them apart.
    """
    if detail.get("continued"):
        return _continued_description(detail)
    missing = detail.get("missing_buckets") or []
    last = detail.get("last_bucket")
    cut_in = detail.get("cut_in")
    if cut_in and cut_in in missing:
        rest = [b for b in missing if b != cut_in]
        text = f"cut off inside `{cut_in}` before a single entry of it was complete"
        return text + (f"; {_code_list(rest)} never started" if rest else "")
    if cut_in and cut_in == last:
        text = f"cut off partway through `{cut_in}`, which may be short"
        return text + (f"; {_code_list(missing)} never started" if missing else "")
    # No raw text to place the cut: say only what the parsed data shows.
    if missing and last:
        return (
            f"{_code_list(missing)} never arrived, and `{last}`, the last bucket "
            f"that did, may be short"
        )
    if missing:
        return f"none of its output arrived intact ({_code_list(missing)})"
    if last:
        return f"only its last bucket, `{last}`, was cut short"
    return ""


def _cut_partway(detail):
    """True when the first call was cut inside a bucket it had started filling.

    That bucket arrived short and is not asked for again by a continuation
    call: re-asking would re-send every entry already delivered.
    """
    cut_in = detail.get("cut_in")
    return bool(cut_in) and cut_in == detail.get("last_bucket")


def _continued_description(detail):
    """``_cut_description`` for a pass a continuation call followed up.

    Says where the first call stopped, what the follow-up delivered, what
    neither did, and that the bucket the cut fell inside may still be short —
    the one loss a follow-up cannot repair.
    """
    cut_in = detail.get("cut_in")
    last = detail.get("last_bucket")
    recovered = detail.get("recovered_buckets") or []
    still = detail.get("still_missing") or []
    if _cut_partway(detail):
        entries = detail.get("cut_in_entries")
        after = (
            f" after {entries:,} entr{'y' if entries == 1 else 'ies'}"
            if isinstance(entries, int)
            else ""
        )
        parts = [f"cut off partway through `{cut_in}`{after}"]
    elif cut_in:
        parts = [f"cut off inside `{cut_in}` before a single entry of it was complete"]
    elif last:
        parts = [f"cut off after `{last}`"]
    else:
        parts = ["cut off before any bucket was complete"]
    if recovered:
        parts.append(f"a follow-up call delivered {_code_list(recovered)}")
    if still:
        why = {
            "failed": "the follow-up call failed",
            "truncated": "the follow-up call was cut off too",
        }.get(
            detail.get("continuation_outcome"), "the follow-up call did not return them"
        )
        parts.append(f"{_code_list(still)} never arrived ({why})")
    if _cut_partway(detail):
        parts.append(f"`{cut_in}` may be incomplete")
    elif not cut_in and last:
        # No raw text to place the cut, so the last bucket written may be short.
        parts.append(f"`{last}` may be incomplete")
    return "; ".join(parts)


def _still_short(detail):
    """Whether anything of a truncated pass is still known to be missing."""
    if not detail.get("continued"):
        return True
    return bool(
        detail.get("still_missing")
        or _cut_partway(detail)
        or (not detail.get("cut_in") and detail.get("last_bucket"))
    )


def _render_truncations(report):
    """The passes cut off at their output-token ceiling, and what each one lost.

    This was one line naming the passes, and it was the only place a
    truncation showed. A truncated fact-check reads exactly like a finished
    one below it — its findings are well-formed and nothing says the model
    stopped before `contradicted` — so the part a reader needs is which
    buckets never arrived, not just which pass.
    """
    truncated = report.get("truncated_results") or []
    if not truncated:
        return []

    details = report.get("truncated_result_details") or []
    lines = [f"## ⚠ Truncated model passes ({len(truncated)})", ""]
    if not details:
        # A report written before the details existed. Say what is known.
        lines.append(
            "These hit their output-token ceiling: complete findings were kept, "
            f"the rest lost. Passes: {', '.join(truncated)}"
        )
        lines.append("")
        return lines

    lines.append(
        "Each of these hit its output-token ceiling before it finished. Every "
        "complete finding it wrote is in the sections below; whatever it had not "
        "written yet is not, and nothing in those sections marks where."
        + (
            " Where a follow-up call is named, the pipeline asked the same model "
            "again for the buckets the first call never reached, and what it "
            "delivered is in those sections too."
            if any(d.get("continued") for d in details)
            else ""
        )
    )
    lines.append("")
    for detail in details:
        used = detail.get("completion_tokens")
        ceiling = detail.get("max_tokens")
        used_str = f" after {used:,} output tokens" if isinstance(used, int) else ""
        # Unknown is not "the model's own limit": a capture from before the
        # ceiling was recorded hit a 16,000 ceiling it simply did not write down.
        limit = (
            f"its {ceiling:,}-token output ceiling"
            if isinstance(ceiling, int)
            else "its output-token ceiling"
        )
        if isinstance(used, int) and isinstance(ceiling, int) and used > ceiling:
            # Not a contradiction: a grounded claude call runs a server-side
            # search loop, each iteration gets the full ceiling, and the
            # reported output is their sum. Said here because the bare numbers
            # read as though the ceiling could not have been the cause.
            used_str += (
                " across its search iterations, each of which gets the full ceiling"
            )
        line = (
            f"- **{detail.get('pass')}** ({detail.get('model')}) hit {limit}{used_str}"
        )
        cut = _cut_description(detail)
        lines.append(f"{line} — {cut}." if cut else f"{line}.")
        if detail.get("section") and _still_short(detail):
            lines.append(
                f"  - {detail['section']} is missing anything only this model "
                f"would have added there."
            )
        elif detail.get("section"):
            lines.append(
                f"  - {detail['section']} has the rest of this model's output, "
                f"from the follow-up call."
            )
    lines.append("")
    return lines


def _truncated_models_note(report, domain):
    """One line per model cut off on ``domain``, saying what never arrived, or []."""
    lines = []
    for detail in report.get("truncated_result_details") or []:
        if detail.get("domain") != domain:
            continue
        cut = _cut_description(detail)
        who = detail.get("model") or detail.get("pass")
        if not _still_short(detail):
            # Repaired in full: a follow-up delivered every bucket the cut
            # lost, and the cut fell where no entry had been written yet.
            lines.append(
                f"> **Cut off, then continued: {who} hit its output-token ceiling**"
                + (f" — {cut}" if cut else "")
                + ". Nothing from that model is known to be missing here (see "
                "*Truncated model passes* above)."
            )
            lines.append("")
            continue
        lines.append(
            f"> **Incomplete: {who} hit its "
            f"output-token ceiling before it finished**"
            + (f" — {cut}" if cut else "")
            + ". Anything only that model would have put there is missing here, "
            "not absent from the draft (see *Truncated model passes* above)."
        )
        lines.append("")
    return lines


def _missing_models_note(report, domain):
    """One line naming the models that failed on ``domain``, or []."""
    missing = [
        d.get("model") or d.get("pass")
        for d in (report.get("model_failure_details") or [])
        if d.get("domain") == domain
    ]
    if not missing:
        return []
    return [
        f"> **Built without {', '.join(missing)}** — that pass failed this run "
        f"(see *Failed model passes* above). Anything only that model would have "
        f"caught is missing here, not absent from the draft.",
        "",
    ]


def _not_run_note(report, domain):
    """One line saying ``domain`` had no reviewer at all, or [].

    The empty section is the whole problem. "_No flags._" under a heading reads
    as a clean result, and for a domain nothing ran it is the opposite — an
    absence of evidence presented in the same words the report uses for
    evidence of absence. Measured 2026-09-05: rendering the never-ran case and
    the clean case produced byte-identical markdown.
    """
    for detail in report.get("domains_not_run") or []:
        if detail.get("domain") != domain:
            continue
        return [
            f"> **Not reviewed this run** — {detail.get('reason')}. This "
            f"section is empty because nothing ran, not because the draft is "
            f"clean.",
            "",
        ]
    return []


def _domain_notes(report, domain):
    """Every caveat that belongs above ``domain``'s section.

    One call site per section so a new caveat reaches all of them at once, and
    so the two cases cannot both be claimed: a domain with a failed pass has a
    result entry, which is exactly what keeps it out of ``domains_not_run``.
    """
    return (
        _missing_models_note(report, domain)
        + _truncated_models_note(report, domain)
        + _not_run_note(report, domain)
        + _metadata_gap_note(report, domain)
    )


#: How an out-of-scope claim's category reads to someone who did not write the
#: enum. Kept here rather than in ``fact_check_scope`` for the same reason
#: ``_SEO_FIELD_ORDER`` is duplicated: this module stays a renderer over a plain
#: dict. A test asserts every category has a phrase.
_CLAIM_TYPE_PHRASES = {
    "first_person": "a first-person statement only the author can confirm",
    "author_hypothesis": "the author's own hypothesis, framed as such in the draft",
    "internal_arithmetic": "arithmetic derived from figures already in the draft",
    "subjective_judgment": "an evaluation or editorial stance, with no truth value",
    "future_prediction": "a claim about the future, which no current source settles",
    "other": "out of scope for a reason outside the standard categories",
}


def _net_status_counts(statuses):
    """``"3 confirmed, source read, 1 unverified"`` for the non-zero statuses, in
    precedence order; empty string when there are none."""
    counts = {}
    for status in statuses:
        counts[status] = counts.get(status, 0) + 1
    return ", ".join(
        f"{counts[key]} {claim_status.label_for(key).lower()}"
        for key, _ in claim_status.STATUSES
        if counts.get(key)
    )


def _render_net_status_counts(ledger):
    """The Section 2 header's one line of net-status counts, from the ledger.

    Placed above the buckets so a reader meets the run's answer before the
    per-model verdicts, which can disagree with each other and with Section 9.
    """
    if not isinstance(ledger, dict) or not ledger.get("claims"):
        return []
    claims = [c for c in ledger["claims"] if isinstance(c, dict)]
    counts = _net_status_counts(c.get("status") for c in claims)
    line = (
        f"**Net status across {len(claims)} claim(s):** {counts}. Each entry "
        "below carries its own Net status line. Where that line disagrees with "
        "the bucket the entry sits under, the net status is the one to act on: "
        "the bucket is one model's verdict, and the net status also reads "
        "Section 9."
    )
    if not ledger.get("citations_resolved"):
        line += (
            " Section 9 did not run this time, so nothing here can rank above "
            "a model's confirmation."
        )
    return [line, ""]


def _net_status_line(item):
    """The claim's one net status, first under the claim, where a reader looks.

    Stamped on each Section 2 entry by ``claim_status.annotate_fact_check`` once
    the ledger is built (issue #338). A report saved before the ledger existed
    has no ``net_status`` and renders as it always did.
    """
    status = item.get("net_status")
    if not status:
        return []
    return [f"  - Net status: {claim_status.label_for(status)}"]


def _render_out_of_scope(items):
    """The claims that were never candidates for external verification.

    Rendered by hand rather than through ``_kv_lines`` because the two fields
    that matter most here are lists — which models made the call, and what
    verdict an author marking overrode. ``_kv_lines`` would print those as raw
    Python reprs, and the withdrawn verdict is the whole reason the entry is
    worth reading: "the author marked this out of scope, and openai had it as
    confirmed against <url>" is a disagreement the author should see, not a
    detail to bury.
    """
    if not items:
        return []
    excluded = [i for i in items if i.get("excluded")]
    reported = [i for i in items if not i.get("excluded")]

    lines = [f"### Out of scope for verification ({len(items)})", ""]
    lines.append(
        f"_{len(excluded)} claim(s) were held out of the fact-check verdicts and "
        f"out of Section 9 entirely — no source can settle them, so resolving one "
        f"could only ever return 'the page does not say this'. Nothing here is a "
        f"finding against the claim. Nothing here has been checked either._"
    )
    if reported:
        lines.append("")
        was_were = "was" if len(reported) == 1 else "were"
        lines.append(
            f"_{len(reported)} more {was_were} classified out of scope by a model "
            f"but NOT excluded, so the claim stayed in verification: either this "
            f"publication does not act on that category unprompted, or other "
            f"models' sourced verdicts outvoted the call. Its Reason line says "
            f"which. It is listed so you can see the judgment that was made and "
            f"overruled._"
        )
    lines.append("")

    for item in items:
        lines.append(f'- "{item.get("claim", "")}"')
        lines.extend(_net_status_line(item))
        state = "excluded" if item.get("excluded") else "reported only, still checked"
        lines.append(f"  - Status: {state}")
        lines.append(f"  - Decided by: {item.get('excluded_by', 'unknown')}")
        claim_type = item.get("claim_type") or ""
        if claim_type:
            phrase = _CLAIM_TYPE_PHRASES.get(claim_type, claim_type)
            lines.append(f"  - Category: {claim_type} — {phrase}")
        models = item.get("classified_by") or []
        if models:
            lines.append(f"  - Classified out of scope by: {', '.join(models)}")
        if item.get("reason"):
            lines.append(f"  - Reason: {item['reason']}")
        for withdrawn in item.get("withdrawn_verdicts") or []:
            source = (
                withdrawn.get("source_url")
                or withdrawn.get("source")
                or "no source given"
            )
            lines.append(
                f"  - Overrode a verdict: {withdrawn.get('model') or 'a model'} "
                f"had this as `{withdrawn.get('bucket')}` citing {source}. "
                f"The marking wins; the verdict is recorded here rather than used."
            )
    lines.append("")
    return lines


def _render_section_2(fact_check, report=None):
    lines = ["## SECTION 2: Factual Verification", ""]
    lines.extend(_domain_notes(report or {}, "fact_check"))
    if not fact_check:
        lines.append("_No fact-check results._")
        return lines
    if not isinstance(fact_check, dict):
        # The whole pass salvaged to something that is not a mapping. Rare, but
        # it reaches here the same way a bad entry does, and "_No fact-check
        # results._" would describe a pass that never ran.
        lines.append(
            "_The fact-check pass returned something this report cannot read. "
            "Its raw output is in this run's `_report.json` under "
            "`section_2_fact_check`._"
        )
        return lines

    labels = {
        "confirmed": "Confirmed",
        "outdated": "Outdated",
        "contradicted": "Contradicted",
        "unverifiable": "Unverifiable",
        "primary_source_needed": "Primary source resolution required",
    }

    # Filter every findings list before anything reads it, rather than at each
    # of the loops below: ``_render_evidence_coverage`` takes the whole mapping
    # and reaches into the verdict buckets itself, and ``_render_out_of_scope``
    # reads ``excluded`` off every entry it is handed — so a bare string in
    # either would raise before the first heading is written.
    dropped = {}
    cleaned = dict(fact_check)
    for key in tuple(labels) + ("additional_observations", "out_of_scope"):
        if key not in fact_check:
            continue
        cleaned[key], n = _dicts(fact_check.get(key))
        dropped[key] = n
    fact_check = cleaned

    # Above the counts it qualifies, so a reader meets the shortfall before the
    # numbers it applies to rather than after.
    lines.extend(_skipped_note(dropped))
    lines.extend(
        _render_evidence_coverage(fact_check, (report or {}).get("quote_check"))
    )
    lines.extend(_render_net_status_counts((report or {}).get("claim_ledger")))
    for key, label in labels.items():
        items = fact_check.get(key, [])
        if not items:
            continue
        lines.append(f"### {label}")
        for item in items:
            claim = item.get("claim", "")
            lines.append(f'- "{claim}"{_reproduction_note(item)}')
            lines.extend(_net_status_line(item))
            for kv in _kv_lines(item, exclude=("claim", "net_status")):
                lines.append(kv)
        lines.append("")

    lines.extend(_render_out_of_scope(fact_check.get("out_of_scope") or []))

    observations = fact_check.get("additional_observations", [])
    if observations:
        lines.append("### Additional observations (fact-check pass)")
        for obs in observations:
            passage = obs.get("passage") or obs.get("observation", "")
            lines.append(f'- "{passage}"')
            for kv in _kv_lines(obs, exclude=("passage",)):
                lines.append(kv)
        lines.append("")

    return lines


def _render_flags_section(title, flags, passage_key="passage", note=(), field=None):
    lines = [f"## {title}", ""]
    lines.extend(note)
    flags, dropped = _dicts(flags)
    lines.extend(_skipped_note({field or title: dropped}))
    if not flags:
        lines.append(
            "_No flag entry in this run could be read._" if dropped else "_No flags._"
        )
        return lines
    for flag in flags:
        passage = flag.get(passage_key, "")
        lines.append(f'- "{passage}"{_reproduction_note(flag)}')
        for kv in _kv_lines(flag, exclude=(passage_key,)):
            lines.append(kv)
    lines.append("")
    return lines


def _render_red_team_entry(label, item):
    lines = [f'- **{label}**: "{item.get("passage", "")}"']
    for kv in _kv_lines(item, exclude=("passage",)):
        lines.append(kv)
    return lines


def _render_section_6(red_team, note=()):
    header = ["## SECTION 6: Red Team Findings", ""]
    header.extend(note)
    if not red_team:
        header.append("_No red team results._")
        return header
    if not isinstance(red_team, dict):
        # The whole pass salvaged to something that is not a mapping — same
        # failure mode as a bare string among a findings list, one level up.
        header.append(
            "_The red-team pass returned something this report cannot read. "
            "Its raw output is in this run's `_report.json` under "
            "`section_6_red_team`._"
        )
        return header

    rt_keys = (
        ("most_vulnerable_claim", "Most vulnerable claim"),
        ("highest_audience_risk", "Highest audience risk"),
        ("highest_credibility_risk", "Highest credibility risk"),
    )

    # Not list-shaped, so ``_dicts`` doesn't apply directly — each entry is
    # reached by key rather than by iterating a findings list — but a salvaged
    # non-dict value in any of these spots raises the same
    # ``AttributeError: 'str' object has no attribute 'get'`` a bare list entry
    # does, so it gets the same tolerance and the same count.
    body = []
    dropped = 0
    if "most_vulnerable_claim" in red_team or "highest_audience_risk" in red_team:
        # Single-source: flat dict with the three well-known keys.
        for key, label in rt_keys:
            item = red_team.get(key)
            if item is None:
                continue
            if not isinstance(item, dict):
                dropped += 1
                continue
            body.extend(_render_red_team_entry(label, item))
        body.append("")
    else:
        # Multi-source: keyed by model name.
        for model_name, data in red_team.items():
            if not isinstance(data, dict):
                dropped += 1
                continue
            weight = data.get("_weight")
            weight_str = f" (weight {weight})" if weight is not None else ""
            body.append(f"### {model_name}{weight_str}")
            for key, label in rt_keys:
                item = data.get(key)
                if item is None:
                    continue
                if not isinstance(item, dict):
                    dropped += 1
                    continue
                body.extend(_render_red_team_entry(label, item))
            body.append("")

    return header + _skipped_note({"section_6_red_team": dropped}) + body


def _render_section_7(low_confidence):
    lines = [
        "## SECTION 7: Low-Confidence Flags",
        "_For awareness only — dismiss unless something catches your attention._",
        "",
    ]
    low_confidence, dropped = _dicts(low_confidence)
    lines.extend(_skipped_note({"section_7_low_confidence": dropped}))
    if not low_confidence:
        lines.append(
            "_No low-confidence entry in this run could be read._"
            if dropped
            else "_None._"
        )
        return lines
    for item in low_confidence:
        passage = item.get("passage") or item.get("passage_reference", "")
        source = item.get("source_model", "?")
        domain = item.get("domain", "?")
        lines.append(f'> "{passage}" — {source}:{domain}')
        for kv in _kv_lines(
            item, exclude=("passage", "passage_reference", "source_model", "domain")
        ):
            lines.append(f"> {kv.strip('- ')}")
    lines.append("")
    return lines


def _render_section_8(additional):
    lines = ["## SECTION 8: Additional Findings", ""]
    additional, dropped = _dicts(additional)
    lines.extend(_skipped_note({"section_8_additional": dropped}))
    if not additional:
        lines.append(
            "_No additional-findings entry in this run could be read._"
            if dropped
            else "_None._"
        )
        return lines
    lines.append(
        "_Most-corroborated first, then by the flagging model's stated "
        "confidence. Confidence is self-reported and not comparable between "
        "providers, so it only breaks ties between observations no other model "
        "raised._"
    )
    lines.append("")
    for obs in additional:
        passage = obs.get("passage", "")
        category = obs.get("category", "?")
        models = obs.get("models") or [obs.get("source_model", "?")]
        domain = obs.get("source_domain", "?")
        if len(models) > 1:
            who = f"{', '.join(models)} — {len(models)} models agree"
        else:
            who = f"{models[0]}:{domain}"
        lines.append(f'- [{category}] "{passage}" — flagged by {who}')
        for kv in _kv_lines(
            obs,
            exclude=(
                "passage",
                "category",
                "source_model",
                "source_domain",
                # Rendered in the bullet above; repeating them reads as data the
                # model supplied rather than as bookkeeping this pass added.
                "models",
                "model_count",
            ),
        ):
            lines.append(kv)
    lines.append("")
    return lines


#: Retrieval fields ``_render_archive_pair`` renders itself, beside the URLs
#: they are about. Appended to each caller's own exclude list so nothing is said
#: twice, and so the access story stays next to the links it governs. (``url``
#: and ``final_url`` are excluded by the callers directly — the pair block has
#: rendered those since the redirector fix.)
#:
#: ``verified_via`` is here because it is an enum — ``tls_impersonation`` told a
#: reader nothing, and the resolver already writes the sentence that does: one
#: per retrieval route, ``reader_access`` for an escalated fetch and
#: ``archive_provenance`` for one read from the archive. ``archive_provenance``
#: stays in the dump below, where it has always rendered, so each route states
#: itself exactly once.
#:
#: A plain direct fetch says nothing at all, which is the point: it is the
#: unremarkable case, and a line on every entry reporting that nothing happened
#: would bury the entries where something did.
_PAIR_RENDERED_FIELDS = ("verified_via", "reader_access")


#: How a proposal's URL check renders. Only ``missing`` shouts, and that is the
#: whole point of the tiering: a fabricated URL beside a confident description
#: is the one thing here that actively misleads, while a 403 means a real page
#: refused us and deserves none of that heat. Calling both "LINK FAILED" told
#: the author two genuine sleep-society position statements were probably
#: invented.
#: The second, deeper check: not "does the link answer" but "does the page say
#: what the proposal claims it says". Only ``does_not_support`` is an adverse
#: finding — ``unreadable`` means we could not form an opinion, and saying
#: otherwise would repeat the mistake the URL tiers exist to prevent.
_SOURCE_VERDICT_MARK = {
    "supported": "READ — supports what it claims to establish",
    "does_not_support": "READ — does NOT support what it claims to establish",
    "unreadable": "could not be read — no opinion formed",
    "unchecked": None,
}


_URL_STATUS_MARK = {
    "ok": "link OK",
    "redirected": "REDIRECTED — check it is the right page",
    # Not "origin refused": a timeout, an unreachable host and a certificate
    # that failed verification reach the archive too, and none was a refusal.
    # The item's own url_error says which it was.
    "archived": "live page not read; read from archive",
    "blocked": "could not read — not disproved",
    "missing": "LINK DEAD — likely invented",
    "not_citable": "not citable",
    "no_url": "no URL — lead only",
    "unchecked": "link not checked",
}


def _render_expansion_item(item, headline_field, exclude):
    """One proposal: what it is, who proposed it, and whether its link is real.

    The URL and its verdict share a line directly under the headline, because
    they are read together — a URL is worth copying only once you know it
    resolves, and the verdict means nothing without the address it applies to.
    """
    lines = []
    headline = item.get(headline_field, "")
    proposers = ", ".join(item.get("proposed_by") or []) or "?"
    suffix = " [also proposed independently]" if item.get("convergent") else ""
    lines.append(f"- **{headline}** — proposed by {proposers}{suffix}")

    status = item.get("url_status")
    if status:
        mark = _URL_STATUS_MARK.get(status, status)
        error = item.get("url_error")
        detail = f"{mark}: {error}" if error else mark
        url = item.get("url")
        lines.append(f"  - {url} — _{detail}_" if url else f"  - _{detail}_")

    verdict = item.get("source_verdict")
    mark = _SOURCE_VERDICT_MARK.get(verdict)
    if mark:
        reason = (item.get("source_verdict_reason") or "").strip()
        lines.append(f"  - _{mark}_" + (f" — {reason}" if reason else ""))
        quote = (item.get("source_verdict_quote") or "").strip()
        if quote:
            # Stored because it was checked against the page: a reader can open
            # the source, search for this sentence, and see the same evidence.
            lines.append(f'    > "{quote}"')

    if item.get("reuses_proposed_source"):
        lines.append("  - _points at a source already proposed above — not new ground_")

    for kv in _kv_lines(
        item,
        exclude=(
            headline_field,
            "proposed_by",
            "convergent",
            "source_weight",
            "source_verdict",
            "source_verdict_reason",
            "source_verdict_quote",
            "reuses_proposed_source",
            # Rendered on the status line above, with its verdict attached.
            *(("url", "url_status", "url_error") if status else ()),
            *exclude,
        ),
    ):
        lines.append(kv)
    return lines


#: (bucket, heading, the field that names the proposal)
_EXPANSION_LAYOUT = (
    ("sources", "Sources to bring in", "title"),
    ("topics", "Topics not covered", "topic"),
    ("angles", "Angles on the existing argument", "angle"),
    ("data_points", "Data worth finding", "data_point"),
)


def _expansion_counts_by_model(expansion):
    """``{model: {bucket: n}}`` — every model credited for a proposal.

    A merged candidate counts for everyone in ``proposed_by``, which is the
    honest reading: both models did propose it.
    """
    counts = {}
    for bucket, _, _ in _EXPANSION_LAYOUT:
        for item in expansion.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            for model in item.get("proposed_by") or []:
                counts.setdefault(model, {})[bucket] = (
                    counts.setdefault(model, {}).get(bucket, 0) + 1
                )
    return counts


def _render_section_10(expansion):
    """Render the opt-in expansion proposals.

    Last in the report on purpose. Sections 1-9 are what is wrong with the
    draft and the order to fix it in; this is a menu of what could be added,
    and putting a menu above a triage list is how the triage list stops getting
    read. It is also the only section the author is expected to mostly decline.
    """
    lines = [
        "## SECTION 10: Expansion Candidates",
        "_Proposals, not findings. Nothing here is wrong with the draft — "
        "each is material that would fit the claim you are already making. "
        "Declining most of them is the expected outcome._",
        "",
    ]
    if not expansion:
        lines.append("_Expansion pass did not run (enable it with `--expand`)._")
        lines.append("")
        return lines

    checks = expansion.get("url_check") or {}
    total = sum(len(expansion.get(b) or []) for b, _, _ in _EXPANSION_LAYOUT)

    # Per model, not just a combined total. Two models returning 17 each and one
    # returning 30 alone are very different runs, and the combined number hides
    # which. It is also the only way to see which model ignored the ceiling.
    per_model = _expansion_counts_by_model(expansion)
    breakdown = ", ".join(
        f"{model} {sum(buckets.values())}" for model, buckets in per_model.items()
    )
    models = ", ".join(expansion.get("models") or []) or "no model"
    lines.append(f"Proposed by: {breakdown or models} — {total} candidate(s) in total")

    cap = expansion.get("max_per_bucket")
    if cap:
        over = [
            f"{model} ({', '.join(f'{b}: {n}' for b, n in sorted(buckets.items()) if n > cap)})"
            for model, buckets in per_model.items()
            if any(n > cap for n in buckets.values())
        ]
        if over:
            lines.append(
                f"Over the {cap}-per-bucket ceiling the prompt set: "
                + "; ".join(over)
                + ". Nothing was trimmed — but a model that ignored the limit "
                "handed you an unranked list, so read its ordering as arbitrary."
            )
    if checks.get("checked") or checks.get("not_citable"):
        # Each tier only appears when it happened, so the line stays short on a
        # clean run and gets longer exactly when there is something to say.
        parts = [f"{checks.get('resolved', 0)} of {checks.get('checked', 0)} resolved"]
        for key, phrasing in (
            ("archived", "{} read from an archive snapshot"),
            # Not "blocked": the tier also holds timeouts and certificates
            # that failed verification. Each item's line says which.
            ("blocked", "{} could not be read (not disproved)"),
            ("missing", "{} dead"),
            ("not_citable", "{} were search redirects, not citable URLs"),
            ("no_url", "{} lead(s) offered without a URL"),
        ):
            if checks.get(key):
                parts.append(phrasing.format(checks[key]))
        lines.append("Link check: " + "; ".join(parts))

        # Drawn from `missing` alone. A 403 is the origin refusing us, which
        # says nothing about whether the page exists — treating it as evidence
        # of invention is the accusation this section must not make.
        source_check = expansion.get("source_check") or {}
        if source_check.get("checked"):
            read_parts = [f"{source_check.get('supported', 0)} support the claim made"]
            if source_check.get("does_not_support"):
                read_parts.append(f"{source_check['does_not_support']} do NOT")
            if source_check.get("unreadable"):
                read_parts.append(f"{source_check['unreadable']} could not be read")
            lines.append(
                f"Source check: of {source_check['checked']} page(s) fetched and "
                "read, " + ", ".join(read_parts)
            )

        reuse = expansion.get("cross_bucket_reuse")
        if reuse:
            lines.append(
                f"{reuse} data point(s) only re-point at a source already "
                "proposed above, so the headline count overstates how much new "
                "ground is on offer."
            )

        if checks.get("missing"):
            lines.append("")
            lines.append(
                f"> {checks['missing']} URL(s) returned 404 or named a host that "
                "does not exist. Those were very likely invented, so read the "
                "rest of what those models proposed — especially anything "
                "carrying no link to check — with that in mind."
            )
    lines.append("")

    if not total:
        lines.append("_Ran, and proposed nothing that survived its fit test._")
        lines.append("")
        return lines

    for bucket, heading, headline_field in _EXPANSION_LAYOUT:
        items = expansion.get(bucket) or []
        if not items:
            continue
        lines.append(f"### {heading}")
        lines.append("")
        for item in items:
            lines.extend(_render_expansion_item(item, headline_field, exclude=()))
        lines.append("")

    return lines


def _citation_pair(citation):
    """Return the live URL and its archive URL, for a citation the author can paste.

    A citation that names only a live URL is durable until the page moves,
    changes, or 403s — which link-check runs show happening constantly. Pairing
    every live link with its Wayback snapshot is what makes the citation survive
    the source. The pipeline has always *collected* the snapshot URL; it was
    never rendered anywhere a human would see it, so the pairing existed in the
    data and nowhere in the output.

    Returns ``(live_url, archive_url_or_None)``.
    """
    wayback = citation.get("wayback") or {}
    # The resolved URL when the citation came in through a redirector. A
    # grounded model cites as `vertexaisearch.cloud.google.com/
    # grounding-api-redirect/AUZIY...` — 271 opaque characters that name no
    # publication, and that the reader is being asked to go and check. The page
    # behind it was fetched and read by this pass, so its address is known.
    live = citation.get("final_url") or citation.get("url", "")
    return live, wayback.get("snapshot_url")


#: Verdicts from ``resolver._verify_archive_matches``. Duplicated rather than
#: imported for the same reason as ``_ARCHIVE_*`` — see the note there.
_MATCH_IDENTICAL = "identical"
_MATCH_DIFFERS = "differs"
_MATCH_UNCHECKED = "unchecked"


def _archive_match_lines(citation, indent):
    """Whether the archived copy was confirmed to say what the live page said.

    The report tells the author to *cite both* the live URL and the archive
    copy. That is a recommendation they act on, and nothing used to establish
    that the two say the same thing — a snapshot of a paywall, a cookie wall, a
    bot block, or a much older version of the page renders exactly like a good
    one. The pairing now carries the result of actually checking.

    Silent when nothing was checked and nothing is wrong to report, so an
    ordinary verified citation does not grow a line saying so twice.
    """
    verdict = citation.get("archive_match")
    if not verdict:
        return []
    detail = citation.get("archive_match_detail") or ""
    if verdict == _MATCH_IDENTICAL:
        return [
            f"{indent}- Archive verified: the snapshot's text is identical to "
            f"the live page this run checked, so the pairing below is safe to "
            f"publish."
        ]
    if verdict == _MATCH_DIFFERS:
        return [f"{indent}- **Archive does NOT match the live page.** {detail}"]
    return [
        f"{indent}- Archive not verified against the live page — {detail} The "
        f"snapshot may or may not contain the document."
    ]


def _capture_note(citation):
    """Suffix for the Archive line saying what this run's submission produced.

    Only ever describes the snapshot's own timestamp, because that is the only
    thing actually known. Save Page Now does not always make a new capture: on
    2026-09-05 a live save of an IANA page redirected to a snapshot dated
    2026-08-31, five days old. The first version of this line said "captured
    this run" for any submission that came back with a URL, which would have
    reported that five-day-old copy as fresh — the same species of overstatement
    as calling a submission "archived".

    An existing snapshot returned instead of a new capture is worth saying out
    loud rather than papering over: it tells the author archive.org declined to
    re-capture, which is why a page they just asked to archive still carries an
    older date.
    """
    wb = citation.get("wayback") or {}
    if wb.get("archive_outcome") != _ARCHIVE_ARCHIVED:
        return ""
    age = wb.get("snapshot_age_days")
    if age == 0:
        return " — snapshot dated today"
    if age:
        plural = "day" if age == 1 else "days"
        return (
            f" — archive.org returned an existing snapshot {age} {plural} old "
            f"rather than making a new capture"
        )
    return ""


def _revisit_note(citation):
    """Suffix for the Archive line when the snapshot is a revisit record.

    archive.org stores a ``warc/revisit`` pointer, not new bytes, when a capture
    finds the page unchanged, and the availability API never lists one. A
    snapshot reaching this renderer as a revisit therefore came from the CDX
    second opinion, which only trusts one whose digest matches a ``200``
    capture. Saying so keeps the date honest: it is the day archive.org
    confirmed the page unchanged, not the day it last stored new bytes.
    """
    if not (citation.get("wayback") or {}).get("snapshot_is_revisit"):
        return ""
    return (
        " — a revisit record: archive.org confirmed the page unchanged on that "
        "date, with the same content as an earlier capture"
    )


#: archive.org's code for a URL that has hit its per-day capture cap. Duplicated
#: from spn-client for the same reason as ``_ARCHIVE_*`` above, and kept in step
#: by a test. It gets its own wording because the cap is the one refusal whose
#: message *establishes* something about the page: "already captured N times
#: today" means a capture from today exists.
_ERROR_DAILY_CAP = "error:too-many-daily-captures"


def _submission_failed_lines(wb, detail, indent):
    """The Archive line for a capture request archive.org did not accept.

    What the author should do next depends on *why*, and the answers differ the
    way a failed capture's do (see the ``capture_failed`` branch): a refusal
    spn-client categorizes as permanent will be refused identically every time,
    so "re-run" is wrong advice; a transient one will be retried by the next
    run; and one it does not recognize is unknown, which is the wording this
    branch used for every case before archive.org's own codes reached it.

    The daily cap is the exception worth special-casing. The old text said "It
    is NOT archived", and for a URL archive.org says it has already captured
    today that is untrue: a capture exists, and the lookup simply has not listed
    it. The lookup lags fresh captures by hours (Internet Archive's own help
    centre says so), so the honest advice is to look again, or retry tomorrow.
    """
    code = wb.get("submission_error_code")
    category = wb.get("submission_retry_category")
    why = detail or "no reason given"
    if code == _ERROR_DAILY_CAP:
        return [
            f"{indent}- Archive: NOT RE-SUBMITTED TODAY — archive.org says it "
            f"has already captured this URL the maximum number of times today "
            f"({why}). A capture from today therefore exists, even though the "
            f"lookup lists no snapshot yet. Look it up again in a few hours, or "
            f"retry tomorrow."
        ]
    code_note = f", code {code}" if code else ""
    if category == "permanent":
        advice = (
            "archive.org will refuse it the same way every time, so re-running "
            "will not help. Archive it by hand, or re-source the claim."
        )
    elif category == "transient":
        advice = (
            "the refusal looks temporary, and the next run will try again on "
            "its own. Archive it by hand only if it keeps recurring."
        )
    elif category == "quota_exhausted":
        advice = (
            "archive.org refused on a limit that covers the account, this "
            "address or the target host, so asking again sooner will not "
            "help. Retry later."
        )
    else:
        advice = "Archive it by hand, or re-run."
    return [
        f"{indent}- Archive: SUBMISSION FAILED — archive.org did not accept "
        f"the request to capture this URL ({why}{code_note}). It is NOT "
        f"archived. {advice}"
    ]


def _render_archive_pair(citation, indent="  "):
    """Lines pairing a citation's live URL with its archive copy.

    Says which state applies rather than silently omitting the archive line,
    because the states need different follow-up from the author.

    The distinction this function exists to hold, and which it previously did
    not: **"submitted" is not "archived".** The old wording — "submitted to the
    Wayback Machine this run; the snapshot URL appears on the next run once
    archive.org has captured it" — asserted a future that nothing checked. A
    capture archive.org accepted and then dropped rendered identically to one it
    completed, and the author had no way to tell, this run or any later one.
    Only ``archived`` says a snapshot exists, and it is only ever set alongside
    the URL of that snapshot.

    The negative states are the ones worth being careful about, and there are
    five, not two:

    * ``archived: None`` — a lookup was made and did not complete (the circuit
      breaker tripped, or the request failed). NOT the same as "there is no
      snapshot"; reporting it as "none" would assert something this run never
      established, and the breaker makes it the common case rather than a rare
      one. Re-running can still answer it.
    * no ``wayback`` key at all — archive.org was never asked, because the fetch
      failed in a way the archive fallback deliberately does not cover (404,
      5xx) or must not be used for (a non-public address). Rendering that as
      "NOT CHECKED" would imply a lookup that could succeed next time; none was
      attempted and none will be.
    * ``archived: False`` — archive.org answered and has no snapshot.
    * submission failed — archive.org refused the request outright.
    * capture failed — archive.org took the job and then could not capture it.
      This is the one that used to be invisible, and the one that repeats
      silently run after run if nobody names it.

    The missing-key branch has to come before the null one: ``{}.get("archived")
    is None`` is True, so an absent dict would otherwise fall into "NOT CHECKED".

    Reading "never asked" out of an absent key is only sound because the
    resolver now always records the answer when a lookup ran, and because
    ``history.save_run`` renders a report as it is built rather than re-rendering
    old JSON — citations written before that change dropped the answer on the
    failure path, and would land here claiming nobody looked.
    """
    live, archive = _citation_pair(citation)
    if not live:
        return []
    out = [f"{indent}- Live: {live}"]
    # Immediately under the URL, not down in the key/value dump: this is what
    # the author needs while deciding what to paste into the article.
    friction = citation.get("reader_access")
    if friction:
        out.append(f"{indent}- Reader access: {friction}")
    wb = citation.get("wayback") or {}
    outcome = wb.get("archive_outcome")
    detail = wb.get("archive_outcome_detail")

    if archive:
        stale = (
            " (STALE — re-archive before relying on it)"
            if wb.get("snapshot_stale")
            else ""
        )
        out.append(
            f"{indent}- Archive: {archive}{stale}{_capture_note(citation)}"
            f"{_revisit_note(citation)}"
        )
        if wb.get("snapshot_is_error_capture"):
            # A snapshot exists, and it is a capture of an error page. "Archived"
            # would be true and useless: what is preserved is the refusal, not
            # the document. Our own captures cannot produce this (capture_all=0),
            # but a pre-existing snapshot is outside our control.
            out.append(
                f"{indent}- **This snapshot is a capture of an HTTP "
                f"{wb.get('snapshot_status')} response, not of the document.** "
                f"Something is archived at that URL; the source is not. Archive "
                f"it by hand or re-source the claim."
            )
        out.extend(_archive_match_lines(citation, indent))
        out.append(f"{indent}- Cite both: {live} (archived: {archive})")
    elif outcome == _ARCHIVE_SUBMIT_FAILED:
        out.extend(_submission_failed_lines(wb, detail, indent))
    elif outcome == _ARCHIVE_NOT_ATTEMPTED:
        # "re-run once archiving succeeds" would be a promise nothing is going
        # to keep for an internal address, and a misleading one for a host that
        # would not resolve — same reasoning as the unresolved-citation branch
        # at the bottom of this function.
        out.append(
            f"{indent}- Archive: NOT SUBMITTED — {detail or 'no reason recorded'}. "
            f"This URL is not archived and nothing in this run tried to archive "
            f"it."
        )
    elif outcome == _ARCHIVE_CAPTURE_FAILED:
        # What to do next depends on spn-client's category for archive.org's own
        # error code, and the three answers are genuinely different. This line
        # used to tell every author that "re-running will most likely fail the
        # same way" — true for a permanent code, wrong for a transient one, and
        # unknowable for a code spn-client does not recognize. Asserting the
        # pessimistic case for all three sent authors off to archive by hand
        # pages that the next run would have captured on its own.
        code = wb.get("capture_error_code")
        code_note = f", code {code}" if code else ""
        category = wb.get("capture_retry_category")
        if category == "permanent":
            advice = (
                "archive.org will refuse it the same way every time, so this "
                "run was the last one to try. Archive it by hand, or re-source "
                "the claim."
            )
        elif category == "transient":
            advice = (
                "the failure looks transient, and the next run will try again "
                "on its own. Archive it by hand only if it keeps recurring."
            )
        else:
            advice = (
                "archive.org gave no error code this run maps to a known "
                "cause, so whether a retry would help is genuinely unknown. "
                "The next run will try again."
            )
        out.append(
            f"{indent}- Archive: CAPTURE FAILED — archive.org accepted the "
            f"request and then could not capture the page "
            f"({detail or 'no reason given'}{code_note}). It is NOT archived; "
            f"{advice}"
        )
    elif outcome == _ARCHIVE_PENDING:
        out.append(
            f"{indent}- Archive: SUBMITTED, OUTCOME UNKNOWN — archive.org was "
            f"still capturing this URL when the report was written"
            f"{f' ({detail})' if detail else ''}. Nothing here establishes that "
            f"the capture succeeded; the next run reads the job's outcome and "
            f"says which way it went."
        )
    elif outcome == _ARCHIVE_SUBMITTED or wb.get("submitted"):
        # Deliberately does not say archive.org "accepted" anything: this branch
        # also covers a request that timed out or was abandoned, where even the
        # acceptance is unestablished. Everything asserted here is something the
        # run actually observed.
        out.append(
            f"{indent}- Archive: SUBMITTED, OUTCOME UNKNOWN — a capture request "
            f"went out for this URL and no snapshot came back"
            f"{f' ({detail})' if detail else ''}. That it was asked for is all "
            f"this establishes — treat the URL as unarchived until a snapshot "
            f"appears."
        )
    elif not wb:
        out.append(
            f"{indent}- Archive: NOT LOOKED UP — archive.org was never asked "
            f"about this URL, because the fetch failed in a way an archived copy "
            f"does not stand in for (a 404 or 5xx), or the address was not one we "
            f"would hand to a third party. Re-running will not ask either. This "
            f"says nothing about whether the page is archived — check by hand."
        )
    elif wb.get("archived") is None:
        out.append(
            f"{indent}- Archive: NOT CHECKED — the archive.org lookup did not "
            f"complete this run. This says nothing about whether the page is "
            f"archived; re-run to find out."
        )
    elif citation.get("resolved"):
        # A citation that only came back because the fetch escalated is the one
        # case where "as durable as the live URL" understates the problem: the
        # live URL already refused a client once. Saying the absence out loud is
        # the point — an escalated citation with no archive beside it is the
        # weakest thing this section can produce, and it should not read like
        # the ordinary not-yet-archived case.
        if citation.get("verified_via") == "tls_impersonation":
            out.append(
                f"{indent}- Archive: NONE — and this is the citation that most "
                f"needed one. The source refused an ordinary automated request, "
                f"so the live URL is both the only copy and the fragile kind. "
                f"Archive it by hand before publishing, or re-source the claim."
            )
        else:
            out.append(
                f"{indent}- Archive: none. This citation is only as durable as "
                f"the live URL — re-run once archiving succeeds, or archive it "
                f"by hand."
            )
    else:
        # Unresolved: the live URL did not yield readable content this run, and
        # archive.org confirmed it has no snapshot either. Neither half of the
        # resolved wording holds — there is no fetched copy for the live URL to
        # be "as durable as", and archiving is never submitted for an unresolved
        # citation (see resolver._submit_missing_archives, which requires
        # `resolved`), so "re-run once archiving succeeds" would be a promise
        # nothing in the pipeline is going to keep.
        out.append(
            f"{indent}- Archive: none — archive.org answered and has no snapshot "
            f"of this URL, and the live fetch did not succeed either, so no "
            f"readable copy was obtained from anywhere. Unresolved citations are "
            f"not submitted for archiving; archive it by hand if you keep it."
        )

    # The escalation warning above lives in the `resolved` branch, which only
    # citations that were never submitted ever reach — and an escalated citation
    # is resolved, so `_submit_missing_archives` always submits it. That made the
    # warning nearly unreachable in a real run: it fired only for the rare
    # escalated-and-non-public combination, and the common case (submitted,
    # capture pending or failed) quietly got the milder wording meant for
    # ordinary citations. An escalated source with no snapshot is in the same
    # weak position however the archiving ended, so say it there too — once,
    # only when the branch above did not already say it.
    if (
        citation.get("verified_via") == "tls_impersonation"
        and not archive
        and outcome
        and outcome != _ARCHIVE_ARCHIVED
    ):
        out.append(
            f"{indent}- This is the citation that most needed an archive: the "
            f"source refused an ordinary automated request, so the live URL is "
            f"both the only copy and the fragile kind. Archive it by hand before "
            f"publishing, or re-source the claim."
        )

    # A capture that failed on an earlier run and is being retried. Worth a line
    # of its own: a URL that never archives across several runs looks like bad
    # luck one report at a time, and like a page archive.org cannot capture once
    # you can see the reason repeating.
    prior = wb.get("prior_capture_failure")
    if prior and outcome != _ARCHIVE_ARCHIVED:
        run = prior.get("run_number")
        where = f" (run {run})" if run else ""
        out.append(
            f"{indent}- Archive history: a previous capture of this URL "
            f"failed{where} — {prior.get('reason') or 'no reason given'}."
        )

    # The CDX second opinion was asked for and did not answer. The availability
    # API it backs up never lists a revisit record and can lag a fresh capture by
    # hours, so a "none" or a STALE above came from the weaker source alone, and
    # without this line a failed second opinion reads exactly like a confirmed
    # absence.
    cdx_error = wb.get("cdx_error")
    if cdx_error:
        out.append(
            f"{indent}- Archive lookup note: archive.org's CDX index could not "
            f"be asked ({cdx_error}), so the answer above rests on the "
            f"availability API alone. It never lists a revisit record and can "
            f'lag a fresh capture by hours, so "none" or STALE here does not '
            f"prove the page is unarchived."
        )
    return out


#: Disposition buckets, strongest retrieval first. The order is the order the
#: reader meets them: "we fetched and read the document" before "we never looked
#: it up", so the section opens on its best evidence and degrades honestly.
#:
#: Keyed by ``verification`` tier, with the untiered entries split in two. That
#: split matters: an entry with no tier but a URL was a real fetch that was
#: refused (403, 404, DNS), which is a different fact about the claim than never
#: having had a URL at all — and it is usually actionable, because a publisher
#: that refuses an automated fetch will often serve the same page to a person.
#: Re-exported from the citation adapters so this renderer and the console run
#: summary classify identically. They used to do it separately and disagreed.
_DISPOSITIONS = DISPOSITIONS

#: The two dispositions where a document was genuinely retrieved *and* its text
#: read by the relevance check. "Checked" means these and only these — the
#: verdict then splits them. Conflating "checked" with "supports" is the same
#: mistake this section exists to stop a reader making, one level up.


_disposition = disposition


#: How each re-ask answer reads to someone deciding what to do about the claim.
_REASK_LEAD = {
    "correct_claim": "says the source is right and the claim was wrong",
    "different_source": "stands by the claim and proposes a different source",
    "withdraw": "withdraws the claim",
    "stand": "maintains the claim and disputes the refutation",
}

#: Re-ask answers in which the asserting model faulted the *claim* rather than
#: the citation. Both mean the draft is what has to change: ``correct_claim``
#: supplies replacement wording, ``withdraw`` says the claim should go.
#:
#: The other two deliberately do not belong here. ``different_source`` stands by
#: the claim and blames the URL, which is precisely the citation problem the
#: default guidance describes; ``stand`` disputes the refutation outright and
#: concedes nothing. Reading either as "the claim was wrong" would put words in
#: the model's mouth in the one block where the section is trying to stop
#: exactly that kind of substitution.
_REASK_CONCEDES = frozenset({"correct_claim", "withdraw"})


def _render_reask(reask):
    """What the asserting model said when handed its own refutation.

    Rendered as the model's answer, never as a resolution. The verdict above it
    is unchanged and stays unchanged: this is the author being told what the
    model would do about it, and a ``stand`` is reported as plainly as a
    ``withdraw`` so that "the model disagrees" is visible rather than absorbed.
    """
    if not reask:
        return []
    action = reask.get("action", "")
    who = reask.get("asked_model", "the asserting model")
    lead = _REASK_LEAD.get(action, "responded")
    lines = [f"  - **Asked {who} again** — {lead}."]
    if reask.get("reason"):
        lines.append(f"    - Its reason: {reask['reason']}")
    if action == "correct_claim" and reask.get("corrected_claim"):
        lines.append(f'    - Proposed wording: "{reask["corrected_claim"]}"')
    if action == "different_source" and reask.get("source_url"):
        lines.append(f"    - Proposed source: {reask['source_url']}")

    check = reask.get("source_check")
    if check:
        # The proposal was put through the same resolution the original URL
        # failed. Reporting the proposal without this would hand the author a
        # URL on the strength of the model having named it, which is the tier
        # confusion the whole section exists to prevent.
        verification = check.get("verification")
        if verification == "checksum":
            outcome = "fetched, read, and it does support the claim"
        elif verification == "content_mismatch":
            verdict = check.get("relevance_verdict") or "does not support"
            outcome = f"fetched and read, and it does NOT support the claim ({verdict})"
        elif verification == "partial_read":
            outcome = (
                "fetched and read in part, and the claim was not in the part read "
                "— a limit of the read, not a finding against the source"
            )
        elif verification == "unverifiable":
            outcome = "fetched, but its content could not be read or assessed"
        else:
            outcome = "could not be resolved"
        lines.append(f"    - That proposed source was checked: {outcome}.")
        # The run already archived this URL if it needed archiving, so the
        # author gets the durable address here rather than being sent to find
        # it. Only offered when the pairing is safe — the same three states the
        # reference list withholds.
        snapshot = check.get("snapshot_url")
        if snapshot and not check.get("snapshot_is_error_capture"):
            if check.get("archive_match") == _MATCH_DIFFERS:
                lines.append(
                    f"    - Archive of that source: {snapshot} — **does not "
                    f"match the live page**; check before citing it."
                )
            elif check.get("archive_match") == _MATCH_IDENTICAL:
                lines.append(
                    f"    - Archive of that source: {snapshot} (verified "
                    f"identical to the live page)."
                )
            else:
                lines.append(f"    - Archive of that source: {snapshot}")
    elif action == "different_source":
        lines.append("    - That proposed source was NOT checked. Treat it as a lead.")
    return lines


def _render_mismatch_entry(citation):
    """One content-mismatch entry, with the actionable content at the top.

    Fields used to render in whatever order the resolver happened to write them,
    which put a 546-character ``content_summary``, a 271-character opaque
    redirect URL and two more of them under ``alternates_checked`` above the one
    line an author acts on. On the Honda run the re-ask's proposed correction —
    the draft says "January 1, 2003" where the source says "1998 or 2002" — was
    the last line of a 2,682-character entry.

    The order is now: what the check found, what to do about it, then the
    evidence it rests on. The verdict still leads, so ``_render_reask``'s framing
    survives the move: the reader meets the finding before the asserting model's
    answer to it, and the answer is never presented as having settled anything.

    Nothing is dropped, because the point of the section is that a reader can
    audit a tier instead of trusting it — the checksum, the relevance quote, the
    archive pairing and the alternate URLs all still render. ``note`` is the sole
    suppression, and only in the specific case where it restates the relevance
    reason printed two lines above it: the resolver builds it as verdict +
    reason + alternates count, and all three of those now have their own lines.
    A ``note`` that says anything else is kept, so the test is on the string
    rather than on the disposition.
    """
    c = citation
    lines = [f'- "{c.get("claim", "")}"']

    verdict = c.get("relevance_verdict")
    if verdict:
        lines.append(f"  - Relevance verdict: {verdict}")
    reason = c.get("relevance_reason")
    if reason:
        lines.append(f"  - Relevance reason: {reason}")

    # Directly under the verdict, because it is the fastest way to dismiss an
    # entry: the same run confirmed the same point under another phrasing, so
    # the disagreement is between two restatements of one sentence rather than
    # between the draft and the document. It cannot ride along in ``note`` —
    # that field is suppressed below whenever it repeats the relevance reason,
    # which for a mismatch entry it always does.
    for sibling in c.get("confirmed_elsewhere") or ():
        lines.append(
            "  - ⚠ This run ALSO confirmed a closely-worded version of this "
            f"claim, against {sibling.get('url')}"
        )
        lines.append(f'      Confirmed wording: "{sibling.get("claim", "")}"')

    lines.extend(_render_reask(c.get("reask")))
    lines.extend(_render_archive_pair(c))

    exclude = [
        "claim",
        "resolved",
        "reask",
        "url",
        "final_url",
        "relevance_verdict",
        "relevance_reason",
        "confirmed_elsewhere",
        *_PAIR_RENDERED_FIELDS,
    ]
    if reason and reason in (c.get("note") or ""):
        exclude.append("note")
    lines.extend(_kv_lines(c, exclude=tuple(exclude)))
    return lines


def _html_escape(value):
    """Escape a URL for use inside an HTML attribute and as link text.

    Four replacements rather than ``html.escape`` so this module keeps the
    zero-import property the comments above rely on. Ampersand first, or it
    would double-escape the entities the other replacements introduce.

    Query strings routinely carry ``&`` (``?a=1&b=2``), and pasting that raw
    into an ``href`` produces a link that silently drops everything after the
    first parameter — a broken citation that looks fine in the editor.
    """
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _publishable_archive(citation, archive):
    """The archive URL only when the pairing is safe to publish unreviewed.

    Withholds exactly the three states the per-entry list flags: a snapshot that
    captured an error page rather than the document, one whose text does not
    match the live page, and one that could not be checked this run. A
    copy-paste block is acted on without re-reading the reasoning above it, so
    anything questionable must not be in it — the markdown list above still
    names them, with why.
    """
    if not archive:
        return None
    wb = citation.get("wayback") or {}
    if wb.get("snapshot_is_error_capture"):
        return None
    if citation.get("archive_match") in (_MATCH_DIFFERS, _MATCH_UNCHECKED):
        return None
    return archive


def _html_reference_block(entries):
    """The same reference list as pasteable HTML.

    The markdown above is paste-ready for a markdown-authored article; a
    WordPress block editor wants anchors. Same sources, same order, and every
    source appears — one that has no publishable archive copy is still a
    reference the article cites, so it goes in as a plain link rather than
    being dropped from the list the author pastes.
    """
    if not entries:
        return []
    lines = ["```html", "<ol>"]
    withheld = 0
    for live, archive, c in entries:
        safe = _publishable_archive(c, archive)
        if archive and not safe:
            withheld += 1
        href = _html_escape(live)
        if safe:
            lines.append(
                f'  <li><a href="{href}">{href}</a> '
                f'(<a href="{_html_escape(safe)}">archived</a>)</li>'
            )
        else:
            lines.append(f'  <li><a href="{href}">{href}</a></li>')
    lines.append("</ol>")
    lines.append("```")
    lines.append("")
    carrying = sum(1 for live, a, c in entries if _publishable_archive(c, a))
    note = f"{carrying} of {len(entries)} carry an archive link."
    if withheld:
        note += (
            f" {withheld} archived source(s) are linked live-only here because "
            f"the snapshot was not confirmed to match the page — see the list "
            f"above for which and why."
        )
    lines.append(note)
    lines.append("")
    return lines


def _render_reference_list(citations):
    """Every cited address once, with its archive copy, ready to publish.

    The pairing already existed per citation, but only inside the diagnostic
    entries — spread over five disposition buckets and interleaved with claim
    text, verification tiers and relevance notes. That is the right shape for
    deciding whether to trust a citation and the wrong shape for the job the
    author actually has next, which is putting both addresses into the article.
    Getting a reference list out of it meant reading the whole section and
    transcribing by hand, and a source backing three claims appeared three
    times.

    So: one entry per address, in the order first cited, deduplicated, split by
    whether an archive copy exists. Sources with no snapshot are listed rather
    than dropped — the author needs to know which references the article cannot
    carry an archive link for, and silence would read as "all of them are fine".

    Where the archive was checked against the live page (see
    ``resolver._verify_archive_matches``) an unconfirmed pairing is marked. It
    is the only part of this list that is a judgement rather than a fact, and it
    is the one the author would otherwise publish blind.
    """
    paired, live_only, seen = [], [], set()
    for c in citations:
        live, archive = _citation_pair(c)
        if not live or live in seen:
            continue
        seen.add(live)
        (paired if archive else live_only).append((live, archive, c))

    if not paired and not live_only:
        return []

    lines = [
        f"### Reference list — live and archived addresses "
        f"({len(paired) + len(live_only)} source(s))",
        "",
        "Each source once, in the order first cited. Paste-ready: the archive "
        "address is what keeps the citation readable after the live page moves, "
        "changes, or starts refusing readers.",
        "",
    ]

    if paired:
        for i, (live, archive, c) in enumerate(paired, 1):
            lines.append(f"{i}. {live}")
            wb = c.get("wayback") or {}
            note = ""
            if wb.get("snapshot_is_error_capture"):
                note = (
                    f"  — **do not publish this pairing**: the snapshot captured "
                    f"an HTTP {wb.get('snapshot_status')} response, not the document"
                )
            elif c.get("archive_match") == _MATCH_DIFFERS:
                note = "  — **archive does not match the live page**; check before publishing"
            elif c.get("archive_match") == _MATCH_UNCHECKED:
                note = "  — archive not verified against the live page this run"
            elif wb.get("snapshot_stale"):
                note = "  — snapshot is stale; re-archive before relying on it"
            lines.append(f"   archived: {archive}{note}")
        lines.append("")

    if live_only:
        lines.append(
            f"**No archive copy ({len(live_only)})** — publishable only as a "
            f"live link, and only as durable as that link:"
        )
        for live, _archive, c in live_only:
            wb = c.get("wayback")
            if not isinstance(wb, dict):
                why = "archive.org was never asked about this URL"
            elif wb.get("archived") is None:
                why = "the archive.org lookup did not complete this run"
            elif wb.get("archive_outcome") == _ARCHIVE_CAPTURE_FAILED:
                why = "archive.org tried to capture it and could not"
            elif wb.get("archive_outcome") in (_ARCHIVE_PENDING, _ARCHIVE_SUBMITTED):
                why = "submitted for archiving this run; no snapshot yet"
            elif wb.get("archive_outcome") == _ARCHIVE_NOT_ATTEMPTED:
                why = "not submitted for archiving"
            else:
                why = "archive.org has no snapshot of this URL"
            lines.append(f"- {live} — {why}")
        lines.append("")

    lines.append("For pasting into an HTML editor:")
    lines.append("")
    lines.extend(_html_reference_block(paired + live_only))
    return lines


def _render_section_9_net_status(ledger):
    """What the ledger says about the claims that have a citation here.

    The tiers in this section are what retrieval established; the ``Bucket``
    on each entry is what a model asserted. Neither is the claim's status. The
    ledger's is, and this line gives it for exactly the claims in this section,
    so the arithmetic matches the table that follows.
    """
    if not isinstance(ledger, dict):
        return []
    here = [
        c
        for c in ledger.get("claims") or []
        if isinstance(c, dict) and (c.get("evidence") or {}).get("citation")
    ]
    if not here:
        return []
    counts = _net_status_counts(c.get("status") for c in here)
    return [
        f"**Net status of the {len(here)} claim(s) in this section:** {counts}. "
        "The `Bucket` on an entry is one model's verdict and the tier is what "
        "retrieval found; the net status weighs both, and it is the one on the "
        "claim's Section 2 entry.",
        "",
    ]


def _render_section_9(citations, out_of_scope=(), ledger=None):
    # The heading carries the framing deliberately. "Citations" alone reads as a
    # list of sources backing the article, which invites more confidence than
    # the tiers below have earned — in a real run 18 of 144 claims had a document
    # fetched and read, and the rest rested on a model asserting a source
    # exists. "SECTION 9" and "Citations" both stay greppable: the paste-based
    # revision loop in handoff_templates/revise_after_review_prompt.md refers to
    # this section by name.
    lines = ["## SECTION 9: Citations — what was actually checked", ""]

    # Once, at the top: every count, percentage and tier below is derived from
    # this list, and ``_render_reference_list`` re-reads it, so filtering here
    # is what keeps all of them consistent with each other. ``out_of_scope`` is
    # filtered on the same line because it is read the same way, one statement
    # later.
    citations, dropped = _dicts(citations)
    scoped, scoped_dropped = _dicts(out_of_scope)
    lines.extend(
        _skipped_note({"section_9_citations": dropped, "out_of_scope": scoped_dropped})
    )
    held = [i for i in scoped if i.get("excluded")]
    if held:
        # Before the "N of M were checked" line, not after: M is a smaller
        # number than the fact-check pass raised, and a reader who works that
        # out for themselves will read it as claims having gone missing.
        lines.append(
            f"**{len(held)} claim(s) never entered resolution** — they were "
            f"marked out of scope for verification, so no source was fetched for "
            f"them and they are not counted below. They are listed in Section 2 "
            f"under *Out of scope for verification*, with the reason for each."
        )
        lines.append("")
    if not citations:
        # Distinguished because "not attempted" is a claim about the run, and
        # with entries dropped it is false — resolution ran and its output was
        # unreadable. This also keeps ``total`` non-zero for the percentage.
        lines.append(
            "_No citation entry in this run could be read._"
            if dropped
            else "_No citation resolution attempted._"
        )
        return lines

    grouped = {key: [] for key, _ in _DISPOSITIONS}
    for c in citations:
        grouped[_disposition(c)].append(c)

    verified = grouped["checksum"]
    mismatch = grouped["content_mismatch"]
    partial = grouped["partial_read"]
    unverifiable = grouped["unverifiable"]
    fetch_failed = grouped["fetch_failed"]
    resolution_error = grouped["resolution_error"]
    pointer = grouped["pointer"]
    no_source = grouped["no_source"]
    total = len(citations)
    checked = len(verified) + len(mismatch)

    # Lead with the fraction, not a tier breakdown. The breakdown was accurate
    # but made the reader do arithmetic across four numbers to learn the one
    # thing that governs how much of this section to trust.
    #
    # "Checked" counts both read dispositions, not just the supporting one. A
    # claim whose source was fetched, read, and found not to back it was checked
    # — the check returned "no". Reporting only the confirmations as "checked"
    # would repeat, in the summary line, exactly the conflation between "a model
    # says so" and "a document was read" that the tiers below exist to separate.
    lines.append(
        f"**{checked} of {total} claim(s) ({round(100 * checked / total)}%) were "
        f"checked against a document the pipeline fetched and read in full** — "
        f"{len(verified)} where the document supported the claim, "
        f"{len(mismatch)} where it did not."
    )
    if partial:
        # Its own sentence, in bold, because this is the number a reader most
        # easily mistakes for refutations. It is the opposite: these claims
        # are open, and the reading stopped before them.
        lines.append(
            f"**A further {len(partial)} had a document fetched and read IN PART, "
            f"and the claim was not in the part read.** Those are not "
            f"refutations: one of the pipeline's own limits (the PDF time budget, "
            f"the pagination cap or the excerpt window) stopped the read, and "
            f"each entry below says where. Open the document at the "
            f"cited page."
        )
    lines.append("")
    lines.append(
        f"For the other {total - checked}, no document was read. What stands "
        "behind those claims is a model asserting that a source exists and "
        "supports it — recalled from training data or read off a search result. "
        "That is a research lead, not a verification. The table says which is "
        "which; every claim is in exactly one row."
    )
    lines.append("")
    lines.extend(_render_section_9_net_status(ledger))
    lines.append("| What happened | Claims |")
    lines.append("| --- | ---: |")
    for key, label in _DISPOSITIONS:
        lines.append(f"| {label} | {len(grouped[key])} |")
    lines.append("")

    # The deliverable, before the diagnostics. Everything below this point helps
    # the author decide what to trust; this is what they act on once they have.
    lines.extend(_render_reference_list(citations))

    # Relate the fact-check pass's own verdict to whether anything was retrieved.
    # These are independent — one is model judgment, the other is retrieval — and
    # a reader who sees "Bucket: confirmed" beside a claim with no URL reasonably
    # reads it as corroboration. In the run that motivated this, 85 claims came
    # back "confirmed"; 9 were read and supported, 9 were read and were not, and
    # for the remaining 67 no document was read at all.
    confirmed = [c for c in citations if c.get("fact_check_bucket") == "confirmed"]
    if confirmed:
        supported = sum(1 for c in confirmed if _disposition(c) == "checksum")
        refuted = sum(1 for c in confirmed if _disposition(c) == "content_mismatch")
        in_part = sum(1 for c in confirmed if _disposition(c) == "partial_read")
        unread = len(confirmed) - supported - refuted - in_part
        part_clause = (
            f" {in_part} had one read in part with the claim not found in that part,"
            if in_part
            else ""
        )
        lines.append(
            f"> **The fact-check pass called {len(confirmed)} of these claims "
            f'"confirmed." Of those, {supported} had a document fetched and read '
            f"here that supports the claim, {refuted} had one that does not,"
            f"{part_clause} and for {unread} no document was read at all.** A "
            "`confirmed` bucket is that pass's judgment about the claim, not a "
            "retrieval result. Where the two disagree, this section is the one "
            "that opened the document."
        )
        lines.append("")

    # A wholesale archive-lookup failure is invisible one entry at a time: every
    # citation reads "Archive: NOT CHECKED", and a reader skimming for archive
    # coverage concludes nothing is archived. Say it once, with a count.
    #
    # The circuit breaker makes this the common case rather than a rare one —
    # once archive.org has 429'd enough times the run stops asking, so every
    # remaining citation carries a null from that point on. That is a statement
    # about the run, not about the pages.
    unchecked = [
        c
        for c in citations
        if isinstance(c.get("wayback"), dict)
        and c["wayback"].get("archived") is None
        and c.get("url")
    ]
    if unchecked:
        rate_limited = sum(
            1 for c in unchecked if lookup_was_rate_limited(c["wayback"])
        )
        # A sentence of its own, ended once, so a run with no known reason does
        # not render ``citations.**.``.
        reason = (
            " archive.org rate-limited this run (HTTP 429)."
            if rate_limited == len(unchecked)
            else f" {rate_limited} of them were refused by archive.org's rate "
            "limit (HTTP 429)."
            if rate_limited
            else ""
        )
        # Handed to the archiving pass after the review (issue #497), which
        # looks them up again and captures or compares what it finds.
        deferred = sum(1 for c in unchecked if c["wayback"].get("lookup_deferred"))
        retry = (
            " The archiving pass that runs after this review looks "
            + ("them" if deferred == len(unchecked) else f"{deferred} of them")
            + " up again, slowly, and archives what it finds missing; a review "
            "run after it reads the answers without asking archive.org."
            if deferred
            else " To retry just the archive lookups, with no review and no "
            "model calls, run `ci-review --archive-only` on the draft."
        )
        lines.append(
            f"> **Archive status is unknown for {len(unchecked)} of these "
            f"citations.**{reason} `archived: null` means the lookup did not "
            f"complete, **not** that the page is unarchived, and nothing was "
            f"submitted for archiving on that basis.{retry}"
        )
        lines.append("")

    # Text that changed since an earlier run checksummed it. Only the checksum
    # tier is compared (``resolver._check_drift``), so every entry here was read
    # again in this run and still supports its claim: the change asks nothing
    # of this article's author. It used to head a warning section of its own,
    # which on news pages (a rotating "related stories" block changes the
    # extracted text daily) fired on six still-supporting sources in one run
    # (brockovich-fact-check run 2, issue #446). It is now a note, and a line
    # under each entry in the block below.
    changed = [c for c in verified if c.get("content_changed_since")]
    if changed:
        lines.append(
            f"_{len(changed)} source(s) in the next block have changed text since "
            "an earlier run checksummed them (each is marked). Each was read again "
            "in this run and still supports its claim, so nothing here needs "
            "re-checking; the note is for other articles that cite the same page._"
        )
        lines.append("")

    if verified:
        # One-line gloss per tier. CITATIONS.md calibrates these carefully, but
        # the reader meets them here first, and "Verified" alone invites more
        # trust than the tier earns (audit finding 18).
        lines.append(
            f"### Read, and supports the claim ({len(verified)}) — checksummed "
            "against fetched content"
        )
        lines.append(
            "_Source fetched, checksummed, and a model confirmed the extracted "
            "text supports the claim — with a quote checked against the page. "
            "The strongest tier; still one cheap model call, not a human._"
        )
        lines.append("")
        for c in verified:
            lines.append(f'- "{c.get("claim", "")}"')
            lines.extend(_render_archive_pair(c))
            drift = c.get("content_changed_since")
            if drift:
                when = f" on {drift['prior_date']}" if drift.get("prior_date") else ""
                lines.append(
                    f"  - Text changed since run {drift.get('prior_run')} of "
                    f"'{drift.get('prior_article')}'{when}; read again and still "
                    "supports this claim."
                )
            for kv in _kv_lines(
                c,
                exclude=(
                    "claim",
                    "resolved",
                    "url",
                    "final_url",
                    "content_changed_since",
                )
                + _PAIR_RENDERED_FIELDS,
            ):
                lines.append(kv)
        lines.append("")

    if mismatch:
        # These used to render inside "Unresolved", indistinguishable from
        # claims nothing was ever fetched for. They are the opposite: the only
        # rows in the section where a document was retrieved, read, and found
        # not to back the claim it was cited for. README.md calls them among the
        # most actionable findings a run produces, so they get their own block,
        # directly under the confirmed ones.
        lines.append(
            f"### Read, and does NOT support the claim ({len(mismatch)}) — check these"
        )
        lines.append(
            "_The source fetched and read cleanly; the relevance check came back "
            "saying it does not back this specific claim. Read the verdict before "
            "reacting to it, because the two kinds mean different things._"
        )
        lines.append("")
        # "contradicts" means the document says otherwise and the draft may be
        # wrong. "not_addressed"/"inconclusive" much more often means the URL was
        # wrong or the extraction missed the relevant part — a citation problem,
        # not a factual one. Collapsing them would overstate the first and bury
        # the second.
        #
        # "Much more often", though, is not "always", and this guidance used to
        # be written as though it were: with nothing marked `contradicts` it told
        # the reader, unconditionally, to go and check the URL. On the Honda run
        # the single `not_addressed` entry carried a re-ask in which the
        # asserting model read its own refutation and concluded the *claim* was
        # wrong — the draft said the clock advanced to "January 1, 2003" where
        # the source says "1998 or 2002" — and attached the corrected wording.
        # The header pointed the reader away from the one actionable finding in
        # the block.
        #
        # So the guidance is conditional on what the entries actually contain,
        # and each sentence is scoped to the entries it is true of. The
        # all-`not_addressed` wording is kept verbatim for the case it was
        # written for: on the dc-environment run that was 47 of 49 refutations,
        # and the advice is right there.
        contradicted = [
            c for c in mismatch if c.get("relevance_verdict") == "contradicts"
        ]
        # Identity, not equality: two citations can compare equal as dicts, and
        # `in` on a list of dicts would fold them together and undercount.
        contradicted_ids = {id(c) for c in contradicted}
        conceded = [
            c
            for c in mismatch
            if id(c) not in contradicted_ids
            and (c.get("reask") or {}).get("action") in _REASK_CONCEDES
        ]
        remaining = len(mismatch) - len(contradicted) - len(conceded)
        if contradicted:
            lines.append(
                f"⚠ {len(contradicted)} of these came back `contradicts` — the "
                "source says something that conflicts with the claim. Treat those "
                "as a possible factual error, not a citation error."
            )
        if conceded:
            n = len(conceded)
            lines.append(
                f"⚠ The model that asserted the claim was handed its own "
                f"refutation for {n} of these and concluded the claim — not the "
                f"citation — was wrong. What it proposes is near the top of "
                f"{'that entry' if n == 1 else 'those entries'}. Do not read "
                f"{'it' if n == 1 else 'them'} as "
                f"{'a citation problem' if n == 1 else 'citation problems'}."
            )
        if remaining and (contradicted or conceded):
            lead = (
                "The one remaining entry is"
                if remaining == 1
                else f"The remaining {remaining} entries are"
            )
            lines.append(
                f"{lead} `not_addressed` or `inconclusive` with no re-ask that "
                "faulted the claim: the page did not cover it. That usually means "
                "the wrong URL was checked, or the relevant part of the page did "
                "not extract — verify the source is the one intended before "
                "treating it as a problem with the claim."
            )
        elif remaining:
            lines.append(
                "None came back `contradicts`. Every entry here is "
                "`not_addressed` or `inconclusive`: the page did not cover the "
                "claim. That usually means the wrong URL was checked, or the "
                "relevant part of the page did not extract — verify the source is "
                "the one intended before treating it as a problem with the claim."
            )
        lines.append("")
        for c in mismatch:
            lines.extend(_render_mismatch_entry(c))
        lines.append("")

    if partial:
        # Deliberately not folded into the block above. A reader who sees a
        # verdict and a reason beside a claim reads them as a finding; these
        # carry the same two fields and mean something weaker, so they get
        # their own heading that says so before any entry is read.
        lines.append(
            f"### Read in part only — not found in the part read ({len(partial)}) "
            "— open these at the cited page (NOT evidence against the claim)"
        )
        from ci_core.extract import PDF_MAX_SECONDS

        lines.append(
            "_The document was fetched and part of it read, and the claim was "
            "not in that part. Each entry's `Read:` line says what was read and "
            "which limit stopped it: the PDF time budget "
            f"({PDF_MAX_SECONDS} seconds of text extraction per document), the "
            "pagination cap, or the excerpt window the verifier is shown. A "
            "verdict here is a verdict about the part read. The claim may sit further on in the document, and the "
            "only way to settle it is to open the document at the page the "
            "draft cites._"
        )
        lines.append("")
        for c in partial:
            lines.extend(_render_mismatch_entry(c))
        lines.append("")

    if unverifiable:
        lines.append(
            f"### Fetched, but could not be read ({len(unverifiable)}) — its "
            "content could NOT be read or assessed (this is NOT a finding "
            "against the source)"
        )
        lines.append(
            "_A scanned PDF, a JavaScript-rendered page, a bot wall, or a "
            "relevance check that could not run. Treat exactly like pointer-only. "
            "The one thing it never means is that the source failed to back you._"
        )
        lines.append("")
        for c in unverifiable:
            lines.append(f'- "{c.get("claim", "")}"')
            lines.extend(_render_archive_pair(c))
            for kv in _kv_lines(
                c,
                exclude=("claim", "resolved", "url", "final_url")
                + _PAIR_RENDERED_FIELDS,
            ):
                lines.append(kv)
        lines.append("")

    if fetch_failed:
        # Split out of the old "Unresolved" pile because it is the one bucket in
        # the section a reader can usually clear by hand: the exact document is
        # named, and a publisher that refuses an automated fetch (403) will often
        # serve the same page to a person in a browser. Lumping it in with claims
        # that never had a URL hid that.
        lines.append(
            f"### Source URL identified, but the fetch was refused "
            f"({len(fetch_failed)}) — worth opening by hand"
        )
        lines.append(
            "_A specific URL was named for these claims and the fetch did not "
            "succeed: refused (403), missing (404), or unreachable. A 403 here "
            "is the hard kind — a 403 this run could get past was retried as a "
            "browser and read, so what is left refused that too, which in "
            "practice means a subscription gate or a JS/CAPTCHA challenge rather "
            "than a bot policy. Some are still readable to a logged-in person. "
            "Where an archive copy exists it is listed below, and for these URLs "
            "that copy may be the only readable version. Nothing here is "
            "evidence either way._"
        )
        lines.append("")
        for c in fetch_failed:
            lines.append(f'- "{c.get("claim", "")}"')
            lines.extend(_render_archive_pair(c))
            for kv in _kv_lines(
                c,
                exclude=("claim", "resolved", "url", "final_url")
                + _PAIR_RENDERED_FIELDS,
            ):
                lines.append(kv)
        lines.append("")

    if resolution_error:
        # Its own block (issue #340). It used to be filed under "No source
        # identified" and described as "no URL was found", which is false for a
        # claim whose source was named and whose fetch simply did not finish.
        lines.append(
            f"### Resolution did not complete (error or timeout) "
            f"({len(resolution_error)}) — re-run to retry"
        )
        lines.append(
            "_The job that resolves each of these claims timed out or raised "
            "before it finished, so nothing about the source was checked. That "
            "is a fact about this run, not about the claim or its source, and "
            "it is not the same as no URL being found: where a URL was named it "
            "is listed. A re-run usually clears a timeout, and each entry says "
            "which it was. Nothing here is evidence either way._"
        )
        lines.append("")
        for c in resolution_error:
            lines.append(f'- "{c.get("claim", "")}"')
            for kv in _kv_lines(
                c, exclude=("claim", "resolved", "final_url", "verification")
            ):
                lines.append(kv)
        lines.append("")

    if pointer:
        lines.append(
            f"### Pointer only ({len(pointer)}) — topic-relevant source "
            "identified, NOT independently verified (confirm manually before citing)"
        )
        lines.append(
            "_A keyword match pointed at a portal that is probably about the right "
            "topic. Nothing was retrieved or confirmed. Treat as a research lead._"
        )
        lines.append("")
        for c in pointer:
            lines.append(f'- "{c.get("claim", "")}"')
            lines.extend(_render_archive_pair(c))
            for kv in _kv_lines(
                c,
                exclude=("claim", "resolved", "url", "final_url")
                + _PAIR_RENDERED_FIELDS,
            ):
                lines.append(kv)
        lines.append("")

    if no_source:
        # Previously "Unresolved", which quietly also held every content mismatch
        # and every refused fetch. Naming it for what happened keeps the bucket
        # honest: no URL was ever found, so nothing here is evidence either way.
        lines.append(f"### No source identified ({len(no_source)})")
        lines.append(
            "_No URL was found for these claims, so nothing was fetched and "
            "nothing was checked. This is not evidence against the claims — it is "
            "the absence of evidence about them. Usually the largest group, and "
            "the one most worth reading as "
            '"still to do" rather than as a result._'
        )
        lines.append("")
        for c in no_source:
            lines.append(f'- "{c.get("claim", "")}"')
            for kv in _kv_lines(c, exclude=("claim", "resolved", "url", "final_url")):
                lines.append(kv)
        lines.append("")

    return lines


#: Domains whose loss costs more than their own section, and what it costs.
#: fact_check is the only source of claims: nothing reaches citation resolution
#: without it, so Sections 2 and 9 both go with it.
_DOMAIN_STAKES = {
    "fact_check": (
        "it is the only source of claims, so Section 2 and Section 9 both depend on it"
    ),
}


def _render_ensemble_width(report):
    """How wide the ensemble was, in the report the author reads.

    Reduced cost is meant to mean reduced functionality. The defect was that it
    meant it silently: the only record of how narrow a run had become was the
    API call table, and reading width off that means knowing
    `_THOROUGHNESS_PRESETS` by heart and subtracting the models the preset
    disabled. At `economy` that is five domains on three distinct models, every
    one of them single-model — a report that reads exactly like a six-model run
    that happened to agree less.

    Consensus is the part that actually changes meaning. Section 1 needs
    ``consensus_min_models`` distinct sources, so on a run where every domain
    has one model, a consensus flag can only come from two domains agreeing —
    and where the whole voter pool is smaller than the minimum, Section 1 cannot
    flag anything at all, however much the models agree.

    Returns [] for reports written before the width block existed, so they
    render exactly as they did before.
    """
    ensemble = report.get("ensemble") or {}
    width = ensemble.get("width")
    if not width:
        return []

    models_by_domain = width.get("models_by_domain") or {}
    if not models_by_domain:
        return []

    distinct = width.get("distinct_models") or []
    single = width.get("domains_single_model") or []
    min_models = width.get("consensus_min_models")
    total_domains = len(width.get("domains_expected") or models_by_domain)

    preset = ensemble.get("cost_preset")
    thoroughness = ensemble.get("thoroughness", "standard")
    preset_line = (
        f"`{preset}` (thoroughness `{thoroughness}`)"
        if preset
        else f"thoroughness `{thoroughness}`"
    )

    lines = ["## Ensemble Width", ""]
    lines.append(
        "_What this run actually bought. A cost preset trades models for money; "
        "these are the numbers that trade moves, and they change how everything "
        "below should be read._"
    )
    lines.append("")
    lines.append(f"- **Preset:** {preset_line}")
    lines.append(
        f"- **Distinct models that ran:** {len(distinct)}"
        + (f" — {', '.join(distinct)}" if distinct else "")
    )
    lines.append(
        f"- **Domains run by a single model:** {len(single)} of {total_domains}"
        + (f" — {', '.join(single)}" if single else "")
    )
    lines.append("")

    lines.append("| Domain | Models that ran |")
    lines.append("| --- | --- |")
    for domain, models in models_by_domain.items():
        cell = ", ".join(models) if models else "**none — did not run**"
        lines.append(f"| {domain} | {cell} |")
    lines.append("")

    # A single-model domain has no internal corroboration: whatever that one
    # model missed is missing from the section, and nothing in the section says
    # so. Worth naming the domains where that costs more than their own section.
    for domain in single:
        stake = _DOMAIN_STAKES.get(domain)
        if stake:
            lines.append(
                f"**{domain} ran on one model.** Nothing corroborates it, and "
                f"{stake}. A single provider failing there empties those "
                f"sections without failing the run."
            )
            lines.append("")

    # A domain nothing reviewed is deliberately NOT narrated here. The
    # "Domains not reviewed" header block and the per-section note above it
    # already say so, and say it better: they carry the reason and they sit
    # directly above the empty section, where the reader meets the problem.
    # Repeating it inside a block about width would give one fact two voices
    # that could drift apart.

    lines.extend(_consensus_meaning(width, min_models))

    backfilled = width.get("backfilled") or []
    if backfilled:
        # A backfill is an assignment, not a result. The backfilled pass can
        # fail or come back empty, and ``models_by_domain`` already leaves
        # those out, so it is what says whether the second pass arrived. On
        # the 2026-11-15 federal-network-outages `wide` run, gemini was
        # backfilled into voice_style and returned nothing. This block still
        # said "no finding in them rests on a single pass", three lines below
        # a table that listed voice_style as single-model.
        unmet = {
            entry
            for entry in backfilled
            if (domain := _backfilled_domain(entry)) is not None
            and len(models_by_domain.get(domain) or []) < 2
        }
        if unmet:
            lines.append(
                "**Backfilled for corroboration.** These domains lost a model "
                "the preset names and were given a second one from what was "
                "available. Not every backfill delivered: a domain marked "
                "below still rests on a single pass or none."
            )
        else:
            lines.append(
                "**Backfilled for corroboration.** These domains lost a model "
                "the preset names and were given a second one from what was "
                "available, so no finding in them rests on a single pass:"
            )
        lines.append("")
        for entry in backfilled:
            if entry in unmet:
                lines.append(
                    f"- {entry} — **the backfilled pass produced no findings "
                    f"(failed or empty), so this domain is not corroborated**"
                )
            else:
                lines.append(f"- {entry}")
        lines.append("")

    return lines


#: ``pipeline._build_assignments`` writes each backfill line as
#: ``"<model> → <domain> — the preset names ..."``.
_BACKFILL_LINE = re.compile(r"^\s*(\S+)\s+→\s+(\S+)")


def _backfilled_domain(entry):
    """The domain a backfill line names, or None for a line in another shape."""
    match = _BACKFILL_LINE.match(entry) if isinstance(entry, str) else None
    return match.group(2) if match else None


def _consensus_meaning(width, min_models):
    """State what this ensemble's width does to Section 1, in the report."""
    if not min_models:
        return []

    pool = width.get("voter_pool") or 0
    lt = " (including LanguageTool)" if width.get("languagetool_voted") else ""

    if not width.get("consensus_reachable"):
        return [
            f"**SECTION 1 CANNOT FLAG ANYTHING.** Consensus requires "
            f"{min_models} distinct sources agreeing on a passage, and this run "
            f"had {pool}{lt}. An empty Section 1 here means the run could not "
            f"reach consensus, not that the models found nothing to agree on.",
            "",
        ]

    if width.get("consensus_needs_cross_domain"):
        return [
            f"**Consensus is reachable only across domains.** Section 1 needs "
            f"{min_models} distinct sources on the same passage, and every "
            f"domain here ran a single model — so no passage can reach it from "
            f"within one domain. It takes two different domains flagging the "
            f"same passage, out of a pool of {pool}{lt}. A thin Section 1 is "
            f"the expected shape at this width, not a verdict on the draft.",
            "",
        ]

    return [
        f"Section 1 needs {min_models} distinct sources on a passage; this run "
        f"had a pool of {pool}{lt}.",
        "",
    ]


def _render_model_currency(report):
    """What is known about the age of the models this run used.

    Two sources, deliberately labelled apart. ``ci_core.llm.model_registry``
    reads a hand-maintained table, so it can only name a replacement somebody
    already wrote down — it will never mention a model released after the last
    audit. The live check asks the providers, so it can, but only for the
    providers it actually reached.

    Everything here is advisory, and the section says so. Newer is not better
    and often is not cheaper, and a model too new for ``pricing.yaml`` would be
    costed at the unknown-model fallback rather than its real rate — so the
    listing flags what the price table does not know instead of implying a
    recommendation the data cannot support.

    Returns [] when the report carries no currency block, so reports written
    before this section render exactly as they did before.
    """
    currency = report.get("model_currency")
    if not currency:
        return []

    live = currency.get("live") or {}
    warnings = currency.get("warnings") or []
    notices = currency.get("notices") or []
    newer = live.get("newer") or []
    current = live.get("current") or []
    unchecked = live.get("unchecked") or []

    if not (warnings or notices or newer or current or unchecked):
        return []

    lines = ["## Model Currency", ""]
    lines.append(
        "_Advisory. Nothing here has been changed for you, and a newer model is "
        "not automatically a better or a cheaper one._"
    )
    lines.append("")

    # "configured", not "ran": the registry half is checked against the config
    # before the run, so on a run where a pass fell back to another model the
    # two halves of this section legitimately name different models. Saying
    # "ran" in both places would make that look like a contradiction.
    if warnings:
        lines.append("### Superseded models configured")
        lines.append("")
        for w in warnings:
            note = f" — {w['note']}" if w.get("note") else ""
            lines.append(
                f"- **{w['provider']}** is configured for `{w['model']}`, which "
                f"the registry lists as superseded by `{w['replacement']}`{note}"
            )
        lines.append("")

    if notices:
        lines.append("### Soft upgrades noted in the registry")
        lines.append("")
        for n in notices:
            note = f" — {n['note']}" if n.get("note") else ""
            lines.append(
                f"- **{n['provider']}** is configured for `{n['model']}`; "
                f"`{n['newer']}` exists{note}"
            )
        lines.append("")

    if newer:
        lines.append("### Newer models the providers are offering")
        lines.append("")
        lines.append(
            "_Read from the provider's own model list — what exists, not what "
            "you should switch to._"
        )
        lines.append("")
        for finding in newer:
            lines.append(
                f"- **{finding['provider']}** ran `{finding['model']}`. "
                f"{finding['provider']} also lists:"
            )
            for m in finding["newer"]:
                released = f" — released {m['released']}" if m.get("released") else ""
                priced = (
                    ""
                    if m.get("price_known")
                    else " (no entry in `pricing.yaml`; a run on it would be "
                    "costed at the unknown-model fallback rate)"
                )
                lines.append(f"  - `{m['model']}`{released}{priced}")
            if finding.get("undated_models"):
                lines.append(
                    f"  - _{finding['undated_models']} further model(s) carry no "
                    "release date and could not be compared._"
                )
        lines.append("")

    if current:
        names = ", ".join(f"**{c['provider']}** (`{c['model']}`)" for c in current)
        lines.append(f"Checked and nothing newer offered: {names}.")
        lines.append("")

    if unchecked and not (newer or current):
        # No provider was reached at all — the default, since the live check is
        # opt-in. One line rather than a roll-call: with nothing to contrast it
        # against, naming each provider separately adds length, not meaning.
        lines.append(
            "_No provider was asked for its live model list this run, so the "
            "registry below is the only source here — and it can only name "
            "models a human already recorded. `uv run ci-discover` asks the "
            "providers directly; `live_model_check: true` in the pipeline "
            "config does it as part of the run._"
        )
        lines.append("")
    elif unchecked:
        # The distinction this section exists to protect: an empty "newer" list
        # is evidence only for the providers that were actually asked.
        lines.append("Not checked against the provider's live model list:")
        lines.append("")
        for u in unchecked:
            lines.append(f"- **{u['provider']}** (`{u['model']}`) — {u['reason']}")
        lines.append("")
        lines.append(
            "_No conclusion either way for these — run `uv run ci-discover` to "
            "ask the providers directly._"
        )
        lines.append("")

    reg_date = currency.get("registry_date")
    if reg_date:
        age = currency.get("registry_age_days", 0)
        staleness = ""
        if currency.get("registry_warning"):
            staleness = " — overdue for review"
        elif currency.get("registry_stale"):
            staleness = " — worth re-checking"
        lines.append(
            f"_Built-in model registry last updated {reg_date} ({age} days ago)"
            f"{staleness}. It can only name replacements a human recorded, which "
            "is why the live check above exists._"
        )
        lines.append("")

    return lines


def _render_seo_suggestions(pre_analysis):
    """Render the SEO suggestion block, if the pass produced one.

    This section exists to reach the chat revision round-trip (see
    ``handoff_templates/revise_after_review_prompt.md``), so it is written for
    a model as much as for a person — hence the explicit instruction not to
    treat any of it as decided. Keyword choice is the author's call, and a
    revision pass that quietly picks one would be making it for them.

    Returns [] when no suggestion pass ran, so reports predating this section
    (and runs with the pass disabled) render exactly as they did before.
    """
    suggestions = (pre_analysis or {}).get("seo", {}).get("suggestions")
    if not suggestions:
        return []

    lines = ["## SEO Suggestions", ""]
    if suggestions.get("status") != "ok":
        lines.append(
            f"_Not available this run: {suggestions.get('reason', 'unknown reason')}._"
        )
        lines.append("")
        return lines

    lines.append(
        "_Proposed, not decided. Nothing here has been written to any config, "
        "handoff, or WordPress metadata. Do not select a focus keyword on the "
        "author's behalf — that is a strategic choice about what to rank for._"
    )
    lines.append("")

    candidates = suggestions.get("keyword_candidates") or []
    if candidates:
        lines.append("### Focus keyword candidates")
        for c in candidates:
            rationale = f" — {c['rationale']}" if c.get("rationale") else ""
            lines.append(f"- **{c['keyword']}**{rationale}")
            usage = _keyword_usage_line(c.get("usage"))
            if usage:
                lines.append(f"  - {usage}")
        lines.append("")

    fields = suggestions.get("fields") or {}
    if fields:
        lines.append("### SEO METADATA fields")
        lines.append("")
        for name in _SEO_FIELD_ORDER:
            field = fields.get(name)
            if field:
                lines.extend(_render_seo_field(field))

    return lines


def _keyword_usage_line(usage):
    """Where a candidate phrase actually appears in the article.

    A mechanical scan, not a judgement — and the reason keyword candidates
    surface at draft stage at all. A phrase the article never uses is the
    finding a revision pass most needs to see.
    """
    if not usage:
        return ""
    if not usage.get("body_count"):
        return (
            "**The article never uses this phrase.** Either work it in where it "
            "fits naturally, or pick a candidate the piece already speaks to."
        )

    where = []
    if usage.get("in_title"):
        where.append("the title")
    if usage.get("in_opening"):
        where.append("the opening")
    headings = usage.get("in_headings") or []
    if headings:
        where.append(f"{len(headings)} heading(s)")
    placement = ", ".join(where) if where else "the body only"
    return f"Appears {usage['body_count']}x — in {placement}."


def _render_seo_content_review(pre_analysis):
    """Render the structural findings from the search-reader review pass."""
    content_review = (pre_analysis or {}).get("seo", {}).get("content_review")
    if not content_review:
        return []

    lines = ["## SEO Structure Review", ""]
    if content_review.get("status") != "ok":
        lines.append(
            f"_Not available this run: "
            f"{content_review.get('reason', 'unknown reason')}._"
        )
        lines.append("")
        return lines

    findings = content_review.get("findings") or []
    if not findings:
        lines.append(
            "_Nothing flagged — headings, opening, and title all read as "
            "delivering what a search reader arrived for._"
        )
        lines.append("")
        return lines

    lines.append(
        "_How the article reads to someone who just arrived from a search "
        "result. Structure only — the review sections above cover argument, "
        "completeness, and voice._"
    )
    lines.append("")
    for finding in findings:
        target = f': "{finding["target"]}"' if finding.get("target") else ""
        lines.append(f"- **{finding['type']}**{target}")
        lines.append(f"  - {finding['problem']}")
        if finding.get("suggestion"):
            lines.append(f"  - Suggested: {finding['suggestion']}")
    lines.append("")
    return lines


def _render_seo_field(field):
    """One row of the SEO METADATA table of outcomes.

    Fields with no proposed value still render. Two of them (OG title, OG
    description) have defaults the WordPress push applies on its own, and
    naming the default that would take effect is more use to the author than
    omitting the field and leaving them to wonder whether it was considered.
    """
    label = field.get("label", "")
    if not field.get("value"):
        return [f"**{label}:** {field.get('default_note', '_not proposed_')}", ""]

    measured = (
        f" ({field['chars']}/{field['limit']} chars)"
        if field.get("limit") is not None
        else ""
    )
    over = " — **over the limit, trim before use**" if field.get("over_limit") else ""
    lines = [f"**{label}**{measured}{over}", ""]

    if field.get("recognized") is False:
        lines.append(
            "_Not one of Rank Math's article types — confirm Rank Math accepts "
            "it before setting it in the post's Schema tab._"
        )
        lines.append("")
    elif field.get("differs_from_default"):
        lines.append(
            f"_Differs from the configured default "
            f"(`{field['configured_default']}`). The push does not set schema "
            f"— to use this type, set it in the post's Rank Math Schema tab._"
        )
        lines.append("")

    lines.append(f"> {field['value']}")
    if field.get("rationale"):
        lines.append("")
        lines.append(f"_{field['rationale']}_")
    lines.append("")
    return lines


def _render_provenance(report):
    """Which provider drafted the article, and whether it marks its text.

    Declared, never measured, and the block says so on every render. A
    statistical watermark is recovered with the provider's secret key; without
    it, marked and unmarked text are statistically indistinguishable by design.
    So this reports what the handoff said, and an author who reads it as a
    detection result has been misled by us rather than by the tool they used.

    Silent for a provider that does not mark, and silent for a report written
    before this block existed -- there is nothing to say, and a line saying
    nothing is a line that trains people to skip the section.
    """
    prov = report.get("provenance")
    if not prov or not prov.get("marked"):
        return []

    lines = ["## Authorship Provenance", ""]
    declared = prov.get("drafted_with")
    lines.append(f"- Drafted with: **{declared}**")

    status = prov.get("status")
    if status == "partial":
        lines.append(
            "- This provider marks text on some surfaces; the API path was "
            "unconfirmed when the registry was last checked. Treat the mark as "
            "present rather than absent."
        )
    else:
        since = prov.get("since")
        lines.append(
            "- This provider embeds a statistical watermark in generated text"
            + (f", since {since}." if since else ".")
        )
    if prov.get("scope"):
        lines.append(f"- Scope: {prov['scope']}")

    lines.append(
        f"- Basis: {prov.get('basis')}. Nothing in this pipeline can detect a "
        "statistical watermark — that needs the provider's key."
    )

    if prov.get("registry_staleness") in ("notice", "warning"):
        age = prov.get("registry_age_days")
        lines.append(
            f"- NOTE: the watermarking registry was last verified "
            f"{prov.get('registry_date')} ({age} days ago). These facts move "
            "quickly; re-check configs/watermarking.yaml before relying on this."
        )
    if prov.get("note"):
        lines.append("")
        lines.append(f"_{prov['note']}_")
    if prov.get("source"):
        lines.append("")
        lines.append(f"Source: {prov['source']}")
    lines.append("")
    return lines


def render_report_markdown(report):
    """Render a review report dict into a readable markdown document.

    ``report`` has the same shape saved to ``run_N_<timestamp>_report.json``
    by ``consolidation.build_report``.
    """
    lines = [
        "# CONSOLIDATED REVIEW REPORT",
        f"Generated: {report.get('generated', '')}",
        f"Pipeline run: {report.get('run_number', '')}",
        f"Article: {report.get('article_title', '')}",
        f"Publication: {report.get('publication', '')}",
        "",
    ]

    corrections = report.get("lt_corrections_applied", [])
    if report.get("lt_skipped"):
        # Name the actual reason. Every skip path lands here, and asserting "no
        # credentials configured" at a reader who had turned the pass off in
        # config, or run --offline, sends them to fix something that is not
        # broken — the same wrong-message bug the console summary was already
        # corrected for. A saved report from before the reason was recorded has
        # none, and keeps the message it always had. (The wording matches the
        # console's; test_grammar_skip_reasons.py holds the two together.)
        why = {
            "disabled": "grammar_pass is set to false in the pipeline config",
            "offline": "--offline was set, and the grammar check is a network call",
        }.get(report.get("lt_skipped_reason"), "no LanguageTool credentials configured")
        lines.append(f"LanguageTool: skipped ({why})")
    elif report.get("lt_failed"):
        lines.append("LanguageTool: FAILED — draft not grammar-corrected")
    else:
        lines.append(f"LanguageTool corrections applied: {len(corrections)}")
    lines.append("")

    lines.extend(_render_model_failures(report))
    lines.extend(_render_domains_not_run(report))
    lines.extend(_render_degradations(report))
    lines.extend(_render_truncations(report))

    if report.get("empty_results"):
        lines.append(
            "WARNING — model passes that returned a well-formed but completely "
            "empty result. These did not fail and were not truncated, so the "
            "sections they feed are simply short a model: "
            f"{', '.join(report['empty_results'])}"
        )
        lines.append("")

    lines.extend(_render_handoff_gaps(report))

    delta = report.get("delta")
    if delta:
        lines.append("## Delta From Prior Run")
        compared = (delta.get("compared_against") or {}).get("report")
        if compared:
            lines.append(f"- Compared against: `{compared}`")
        lines.append(f"- Word change: {delta.get('word_change_pct')}%")
        lines.append(
            f"- Resolved consensus flags: {delta.get('resolved_consensus_count')}/{delta.get('prior_consensus_count')}"
        )
        lines.append(f"- New consensus flags: {delta.get('new_consensus_count')}")
        if delta.get("claim_changed"):
            lines.append("- Primary claim: CHANGED since prior run")
        if delta.get("structure_changed"):
            lines.append("- Heading structure: CHANGED since prior run")
        lines.append("")

    # Run metadata, like the failed-passes block above it — how old the models
    # behind this report are is context for reading it, not a finding about the
    # article, so it sits in the header rather than among the sections.
    lines.extend(_render_ensemble_width(report))

    lines.extend(_render_model_currency(report))
    lines.extend(_render_provenance(report))

    # Above the worklist, not below it. The worklist is the part the author acts
    # on directly, so it is the part most in need of saying how much of it is a
    # property of this run rather than of the draft.
    lines.extend(_render_reading_note(report))

    lines.append("---")
    lines.append("")

    # The worklist comes before the findings because it is the only part of this
    # file the author acts on directly; everything below it is the evidence it
    # points back at. It is deliberately not a "## SECTION N" heading, so the
    # paste-into-a-chat-model revision loop does not sweep it up — see
    # worklist.HEADING for why that matters.
    lines.extend(render_worklist(build_worklist(report)))
    lines.append("---")
    lines.append("")

    lines.extend(
        _render_section_1(
            report.get("section_1_consensus", []),
            (report.get("reproducibility") or {}).get("comparable_run_count") or 0,
        )
    )
    lines.extend(_render_section_2(report.get("section_2_fact_check", {}), report))
    lines.extend(
        _render_flags_section(
            "SECTION 3: Voice and AI-Speak",
            report.get("section_3_voice", []),
            note=_domain_notes(report, "voice_style"),
            field="section_3_voice",
        )
    )
    lines.extend(
        _render_flags_section(
            "SECTION 4: Argument Integrity",
            report.get("section_4_argument", []),
            note=_domain_notes(report, "argument_integrity"),
            field="section_4_argument",
        )
    )
    lines.extend(
        _render_flags_section(
            "SECTION 5: Completeness and Framing",
            report.get("section_5_completeness", []),
            passage_key="passage_reference",
            note=_domain_notes(report, "completeness"),
            field="section_5_completeness",
        )
    )
    lines.extend(
        _render_section_6(
            report.get("section_6_red_team", {}),
            note=_domain_notes(report, "red_team"),
        )
    )
    lines.extend(_render_section_7(report.get("section_7_low_confidence", [])))
    lines.extend(_render_section_8(report.get("section_8_additional", [])))
    lines.extend(
        _render_section_9(
            report.get("section_9_citations", []),
            _mapping(report.get("section_2_fact_check")).get("out_of_scope") or [],
            ledger=report.get("claim_ledger"),
        )
    )
    if report.get("archive_warnings"):
        lines += ["", "## Sources to fix before publishing", ""]
        lines += [f"- {w}" for w in archive_warnings.lines(report["archive_warnings"])]
    lines.extend(_render_section_10(report.get("section_10_expansion", {})))
    lines.extend(_render_seo_suggestions(report.get("pre_analysis", {})))
    lines.extend(_render_seo_content_review(report.get("pre_analysis", {})))

    return "\n".join(lines).rstrip() + "\n"
