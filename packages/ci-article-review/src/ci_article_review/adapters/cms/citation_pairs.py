"""Does every cited address in a draft carry its archive copy beside it?

The house convention is that a source appears twice, the live address and an
archive snapshot of it::

    https://example.org/report (archived: https://web.archive.org/web/2026.../https://example.org/report)

Nothing used to check that at publish time. Section 9 of a review lists the
pairs, a person is meant to carry them into the draft, and a draft that skipped
that step published without a word: on 2026-11-28, nine articles from
2026-11-11 on had no archive link for most of their live sources, while the
2026-10-29 series had them all.

An archive copy is any of:

- a web.archive.org snapshot, which names the address it holds, so it pairs by
  address wherever it sits in the text;
- a link on another archive host (archive.ph and its mirrors), whose short form
  (``archive.ph/AbC12``) does not name the address, so it pairs by position: it
  must be the next address after the live one, with only a few words between.

A live address can also be settled by hand, with an ``ARCHIVE OVERRIDES`` line in
the publication handoff (see ``parse_overrides``): either an archive link the
pipeline could not have found, or ``none: <reason>`` for a source that stays
live-only on purpose. Links that are credits rather than sources (a licence, a
Commons file page) are never asked for a copy.
"""

import re
from urllib.parse import unquote, urlsplit

_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_WAYBACK = re.compile(
    r"^https?://(?:www\.)?web\.archive\.org/web/\d+[a-z_]*/(?P<orig>https?://.+)$",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?"

#: A Companies House "View PDF" link redirects to a signed S3 address, and
#: archive.org files the capture under that address, so the snapshot never names
#: the cited one. The copy is the next Wayback link after the live address, when
#: it holds the document store (the archive pass accepts it for the same reason).
_CH_DOCUMENT = re.compile(
    r"^https?://find-and-update\.company-information\.service\.gov\.uk/company/"
    r"[^/]+/filing-history/[^/]+/document(?:[?#]|$)",
    re.IGNORECASE,
)
_CH_STORE = re.compile(
    r"^https?://s3\.[a-z0-9-]+\.amazonaws\.com/document-api-images-live\.ch\.gov\.uk/"
    r"docs/[^/?#]+/application-pdf(?:[?#]|$)",
    re.IGNORECASE,
)

#: Hosts that hold an archive copy rather than a source. archive.ph answers to
#: several names, and links to all of them are in the wild.
ARCHIVE_HOSTS = frozenset(
    {
        "web.archive.org",
        "archive.org",
        "archive.ph",
        "archive.today",
        "archive.is",
        "archive.md",
        "archive.li",
        "archive.vn",
        "archive.fo",
        "ghostarchive.org",
        "perma.cc",
    }
)

#: Links a draft carries as credits, not as sources: nothing is being cited, so
#: nothing needs a copy. Matched against ``host + path``.
_CREDIT = re.compile(
    r"^(?:creativecommons\.org/(?:licenses|publicdomain)/"
    r"|commons\.wikimedia\.org/wiki/(?:file|category):)",
    re.IGNORECASE,
)

#: How far an archive link may sit from its live address, in characters of the
#: text between them, and still count as that address's copy: room for
#: " (archived: ", " | archive: " and a markdown close, not for a new sentence.
_GAP = 40


def _clean(url):
    return url.rstrip(_TRAILING)


def _host(url):
    return urlsplit(url).netloc.lower().removeprefix("www.")


def _key(url):
    """The address with scheme, ``www.``, fragment, trailing slash and percent-encoding ignored.

    Percent-encoding is ignored because the archive pass submits ``:`` in a query as
    ``%3A`` (Save Page Now fails on a literal colon), so the snapshot names the
    encoded address while the cited one has the colon.
    """
    parts = urlsplit(url)
    path = unquote(parts.path).rstrip("/")
    base = f"{_host(url)}{path}"
    query = unquote(parts.query)
    return f"{base}?{query}" if query else base


def is_archive_url(url):
    return _host(url) in ARCHIVE_HOSTS


def is_credit_url(url):
    return bool(_CREDIT.match(_key(url)))


def parse_overrides(section_text):
    """Read an ``ARCHIVE OVERRIDES`` section into ``{key: (kind, value)}``.

    One address per line, in either of two spellings. The handoff's own:
    ``<live URL> | <archive URL>`` or ``<live URL> | none: <reason>``. And the
    document repository's ``archive-exceptions.md`` line, so the same file can be
    pasted across: ``- <live URL>: <reason>``, where a reason that is an archive
    URL means a copy made by hand. ``kind`` is ``"archive"`` or ``"none"``;
    ``value`` is the archive URL or the reason. Lines that are not an address,
    and bracketed template notes, are skipped.
    """
    out = {}
    for line in (section_text or "").splitlines():
        line = line.strip().lstrip("-* ").strip()
        if not line or line.startswith("["):
            continue
        m = re.match(r"<?(https?://[^\s<>|]+?)>?\s*(?:\||:\s|\s[-–—]\s)\s*(.+)$", line)
        if not m:
            continue
        live, rest = m.group(1), m.group(2).strip()
        if rest.lower().startswith("none"):
            out[_key(live)] = ("none", rest[4:].lstrip(": ").strip())
        elif _URL.fullmatch(rest) and is_archive_url(rest):
            out[_key(live)] = ("archive", rest)
        elif not _URL.fullmatch(rest):
            out[_key(live)] = ("none", rest)
    return out


def _tokens(text):
    out = []
    for m in _URL.finditer(text):
        out.append((m.start(), m.start() + len(_clean(m.group(0))), _clean(m.group(0))))
    return out


def citation_pairs(text, own_hosts=(), overrides=None):
    """Classify a draft's external addresses.

    Returns ``(live, paired)``: ``live`` is the cited addresses in first-cited
    order, each once, credits and the publication's own site left out; ``paired``
    is the set of their keys that have an archive copy (found beside them, or
    settled by an override).
    """
    own = {h.lower().removeprefix("www.") for h in own_hosts if h}
    overrides = overrides or {}
    toks = _tokens(text)
    wayback = {}
    for _, _, url in toks:
        m = _WAYBACK.match(url)
        if m:
            wayback[_key(_clean(m.group("orig")))] = url

    live, seen, paired = [], set(), set()
    for i, (_, end, url) in enumerate(toks):
        if is_archive_url(url) or _host(url) in own or is_credit_url(url):
            continue
        k = _key(url)
        if k not in seen:
            seen.add(k)
            live.append(url)
        if k in wayback or k in overrides:
            paired.add(k)
            continue
        if i + 1 < len(toks):
            nxt_start, _, nxt = toks[i + 1]
            if not is_archive_url(nxt) or nxt_start - end > _GAP:
                continue
            nxt_wayback = _WAYBACK.match(nxt)
            if not nxt_wayback or (
                _CH_DOCUMENT.match(url) and _CH_STORE.match(nxt_wayback.group("orig"))
            ):
                paired.add(k)
    return live, paired


def unpaired_citations(text, own_hosts=(), overrides=None):
    """The live addresses in ``text`` with no archive copy of the same address."""
    live, paired = citation_pairs(text, own_hosts, overrides)
    return [u for u in live if _key(u) not in paired]


def describe_unpaired(text, own_hosts=(), overrides=None, limit=15):
    """A block of text for the console, or ``""`` when every citation is paired."""
    live, paired = citation_pairs(text, own_hosts, overrides)
    missing = [u for u in live if _key(u) not in paired]
    if not missing:
        return ""
    lines = [
        f"{len(missing)} of {len(live)} cited address(es) have no archive link beside them:",
    ]
    for url in missing[:limit]:
        lines.append(f"  - {url}")
    if len(missing) > limit:
        lines.append(f"  ... and {len(missing) - limit} more")
    lines += [
        "",
        "Each source should read: <live URL> (archived: <archive URL>). Section 9 of the",
        "review lists the pairs, and `ci-review --archive-only` captures any it lacks.",
        "A source that cannot be archived, or that you archived by hand (archive.ph),",
        "goes under ARCHIVE OVERRIDES in the publication handoff:",
        "  <live URL> | <archive URL>",
        "  <live URL> | none: <why it stays live-only>",
    ]
    return "\n".join(lines)
