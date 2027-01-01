# Content Intelligence

Content Intelligence is a [uv](https://docs.astral.sh/uv/) workspace of tools for
producing and reviewing written content. Code lives under `packages/`, one package
per capability (see [docs/NAMING.md](docs/NAMING.md) for the naming convention):

> **Status: in active development, not finished.** `ci-article-review` is public so
> others can read and try it, and it is used on real articles, but it is not a
> finished or stable tool, and its output is a set of leads for a human editor, not a
> verdict.
>
> **Works today:** an ensemble review of a draft across several model providers
> (fact check, voice and style, completeness, argument integrity, red team); a
> consolidated report with a worklist of what only a person can settle; citation
> resolution (Section 9), where each cited page is fetched and a model judges whether
> it supports the claim, and a "supports" verdict is only kept if its quote appears
> (ignoring case and spacing) in the fetched page; run history and change tracking between runs;
> free replay of a saved run; and publishing a new post to WordPress.
>
> **Does not work yet:** one review run is not reproducible, so a single run's findings
> are unverified (the pipeline reports how few findings recurred across repeated runs);
> the fact-check models' own quoted evidence is checked for being present but is not
> checked against the page it cites; the citation resolver reads only the first page of
> a source and does not follow pagination; publishing can only create a post, never
> update one. The open issues list is the current record.


- **ci-core** (`ci_core`) — the shared foundation both application packages build on.
  It owns the LLM layer (`ci_core.llm`: one streaming call path to all six
  providers via litellm, robust JSON extraction, token and cost accounting, the
  sliding-scale timeout model, and the model registry), outbound HTTP identity
  (`ci_core.http`), response-body
  text extraction (`ci_core.extract`), secret redaction
  (`ci_core.redact`), and the shared config helpers (`ci_core.config_helpers`). The
  provider/model reference data those read — `pricing.yaml`, `timeouts.yaml`,
  `output_tokens.yaml`, `model_registry.yaml` — lives in `ci_core/configs/`
  alongside its loaders.
  Dependencies flow one way, and the applications do not depend on each other; see
  [docs/NAMING.md](docs/NAMING.md#dependency-direction).

  It also carries settings (`ci_core.config`), SQLAlchemy persistence (`ci_core.db`,
  `ci_core.models`) and structured logging (`ci_core.logging`), driven by `alembic/`.
  Those are implemented and tested but have no production consumers yet — nothing
  outside ci-core's own tests and `alembic/env.py` imports them. Because of that
  they live behind an optional extra rather than being installed for everyone:

  ```powershell
  uv sync --extra persistence
  ```

  A normal `uv sync` skips them, so a plain install no longer pulls an async
  PostgreSQL driver (`asyncpg`, which builds a C extension) or an ASGI web
  framework (`starlette`) for a command-line tool. Their tests skip cleanly when
  the extra is absent; the dev dependency group installs it, so CI coverage is
  unchanged.
- **ci-article-review** (`ci_article_review`) — the article-review pipeline: runs a
  drafted or already-published article through grammar correction and ensemble
  multi-model AI review, then publishes to WordPress on approval. The most developed
  package, and still in active development (see the status note above).
- **ci-style-profile** (`ci_style_profile`) — style-profile bootstrapping: analyzes a writing
  corpus across multiple sources and synthesizes a structured style profile for `publication.yaml`.
  Early-stage.

The rest of this README covers **ci-article-review**, the primary tool today.

---

## Article Review

A multi-pass automated review pipeline for published web content. Takes a drafted article through deterministic grammar correction and ensemble multi-model AI review, consolidates weighted feedback into a single prioritized report, and publishes to WordPress when you approve.

At `standard` thoroughness (one model per domain), typical cost is under $1.00 per article. At `thorough` or `maximum` thoroughness with all optional providers configured, expect $2–5 per run. Grammar correction (optional — skip if you already do a manual pass yourself) can be free by self-hosting LanguageTool, or run through their hosted API starting around $40/month — see [docs/PROVIDERS.md](docs/PROVIDERS.md#languagetool-optional) for both options.

---

## Requirements

- Python 3.10 or higher — https://www.python.org/downloads/
- [uv](https://docs.astral.sh/uv/) — fast Python package manager
- Git — https://git-scm.com/downloads

---

## Installation

All commands run in **PowerShell** on Windows. macOS/Linux: use forward slashes.

```powershell
git clone https://github.com/MHammett/content-intelligence.git
cd content-intelligence
uv sync
```

`uv sync` installs all dependencies (including dev tools) into a local `.venv/` — no `pip install` or manual venv activation needed.

---

## Quick start

**1. Run setup:**

```powershell
uv run ci-setup
```

This creates `configs/`, copies the example templates, prompts for your publication name, and prints exactly what to fill in next. Run it with `--publication NAME` to skip the interactive prompt:

```powershell
uv run ci-setup --publication dnacom
```

**2. Fill in `configs/user.yaml`** with your API keys and model selection. See [docs/PROVIDERS.md](docs/PROVIDERS.md) for account setup instructions per provider. See [docs/CONFIGURATION.md](docs/CONFIGURATION.md) for the full config reference.

**3. Fill in `configs/your_publication_name.yaml`** with your style profile, audience description, and WordPress credentials.

**4. Verify your setup:**

```powershell
uv run ci-check --publication your_publication_name
```

Makes one minimal call to each configured service and reports pass/fail with specific error messages before you run a real article through.

If a review ever seems to be using the wrong account or org, run `ci-check --publication your_publication_name --show-keys` before anything else. It prints a masked view of every configured key (`sk-proj-xV...xkA` style) and where each one actually came from. Credentials resolve through four tiers, most to least specific: a `--api-key` CLI override, then a publication config's own `api_keys` section, then `user.yaml`/`.env`, then a bare OS environment variable as the last resort — a `.env`-defined value always wins over a same-named OS variable, not the reverse, so editing `.env` always takes effect regardless of what else is set in your shell. See [docs/CONFIGURATION.md](docs/CONFIGURATION.md#api-key-precedence) for the full precedence and how to override it per publication or per run. The two sources disagreeing still prints an unprompted `NOTE` on every `ci-check`/`ci-review` run, no flag required — informational now, not a warning that something is broken.

**Check for newer models** (optional, run any time):

```powershell
uv run ci-discover
```

Queries each provider's live models API and reports what's available — so you always know when a newer model exists without reading every provider's changelog. Compares against your configured models and flags anything newer.

Each sweep is cached to `.cache/model_discovery.json`, and **the run report reads
that cache**: after running `ci-discover` once, every review for the next 24
hours carries a *Model Currency* section naming any model newer than the one the
run actually used, with no extra network calls. To refresh the cache during the
run instead of relying on a manual sweep, set `live_model_check: true` under
`pipeline:` in `configs/user.yaml`.

Both paths are advisory and neither can fail a run: a provider that cannot be
reached is reported as unchecked rather than as "you're up to date", and
`--offline` never queries at all. Newer is not necessarily better or cheaper —
the report says what shipped and whether `pricing.yaml` knows its rate, and
leaves the choice to you.

**5. Run the pipeline:**

```powershell
uv run ci-review --draft path/to/handoff.md --publication your_publication_name
```

`ci-setup` copies `handoff_templates/draft_submission.template.md` into your
working directory. Fill it in and pass it as the `--draft` argument.

A complete worked example, with every section filled out, ships alongside it at
`handoff_templates/examples/draft_submission.filled-example.md`. Read it to see
what a good PRE-DRAFT ANALYSIS looks like; do not edit it as your starting
point. It is a short illustrative piece (about 1,600 words with its handoff),
not for publication: the article `draft_submission.short-example.md` uses,
without that file's planted overreach.

For routine dev-loop testing — "did this code change work" — use
`handoff_templates/examples/draft_submission.short-example.md` instead: a
~1,000-word fixture, still with real citations, a genuine argument structure,
and one deliberately planted overreach so a healthy run has something to
catch. A `--cost-preset economy` run against it costs about $0.03-0.05,
live-verified end to end (fact_check, voice_style, completeness,
argument_integrity, and red_team all produced real findings, including
catching the planted overreach).

For smoke-testing a pipeline *code* change instead of a draft, use
`handoff_templates/examples/draft_submission.short-example.full-coverage.md` —
a similarly short fixture deliberately engineered to touch more of the
pipeline's edges in one pass: a mix of resolving, dead, and mismatched
citations, a claim that needs a live web search, an AI-speak passage several
models should flag in consensus, and a vague SEO heading. A `--cost-preset
wide` run against it costs about $0.40 as the report prices it, live-verified
end to end (2026-09-28: 44 API calls, all 12 ensemble calls completed after
three transient OpenAI HTTP 500s were retried, process exited cleanly in five
minutes); with `--offline` it makes only the 12 ensemble calls, about $0.38.
More than half of either figure is search fees at list price, most of them
Gemini's queries, which Google's free monthly allowance covers until it is
spent — see "What a run costs" in
[docs/CONFIGURATION.md](docs/CONFIGURATION.md#cost-presets).

**6. Publish an approved draft:**

```powershell
uv run ci-review --publish path/to/publication_handoff.md --publication your_publication_name
```

Always saves as a WordPress draft unless you add `--publish-live`. A post needs a
`Featured image:` line naming an image file, or it is refused before anything is
sent; a page does not. See [Slug, excerpt and featured image](docs/CONFIGURATION.md#slug-excerpt-and-featured-image).

Images in the FINAL DRAFT are ordinary Markdown,
`![alt text](path/to/file.png "optional caption")`, alone on a line. A file on
disk is uploaded to the WordPress media library and becomes a native Image
block you can edit in the block editor; an `https://` URL is linked and not
uploaded. A `.jpg`, `.png`, `.webp` or `.avif` is uploaded as a scrubbed copy —
EXIF (including the GPS position a phone writes), XMP, IPTC and any comment
removed, the orientation applied to the pixels, the ICC profile kept — and your
own file is not modified. A `.heic` stops the publish, because its metadata can
be neither removed nor read; `--keep-image-metadata` turns all of this off. See
[Images in the FINAL DRAFT](docs/CONFIGURATION.md#images-in-the-final-draft).

**Analyze an existing web page:**

```powershell
uv run ci-review --url https://example.com/some-published-post --publication your_publication_name
```

Instead of a local handoff file, this fetches the page, extracts the main
article text (stripping nav/header/footer boilerplate), and runs the same
multi-model review on it — useful for an in-depth analysis of your own published
articles or a third-party piece.

Main-content extraction uses [`trafilatura`](https://trafilatura.readthedocs.io/),
which is installed as a standard dependency (citation verification depends on
extraction quality, so it is no longer optional). A built-in heuristic extractor
remains as a fallback. URL mode only fetches
public hosts (an SSRF guard blocks private/loopback/cloud-metadata addresses)
and infers only the title and body — it cannot supply an author's
`primary_claim`, target audience, or pre-draft analysis (see
[docs/CONFIGURATION.md](docs/CONFIGURATION.md#url-input-mode)).

---

## Expansion pass

Every domain above asks what is wrong with the draft. `--expand` adds one that
does the opposite: it proposes **additional sources, topics, angles and data
points** that fit the article you are already writing.

```powershell
uv run ci-review --draft handoff.md --publication your_publication_name --expand
```

It is off by default, and that is a recommendation rather than a technicality.
The review loop runs on every revision; an additions pass on revision six is an
invitation to reopen a draft that should be converging. Run it early, or when
you are deliberately between drafts and looking for what to research next.

**It proposes; it never rewrites.** Output lands in SECTION 10, last in the
report, below the findings you are meant to act on. Most candidates are meant
to be declined.

**What it is told not to propose.** Each candidate has to pass a fit test
before the model returns it: does it serve the PRIMARY CLAIM *as written* — if
adopting it would mean revising the claim, it is a different article and gets
discarded; is it already in the draft or in SOURCES ALREADY CITED; was it
already rejected on purpose in the pre-draft analysis's *counterarguments
dismissed*. KNOWN GAPS is read as a target list here rather than as a
suppression list, which is the reverse of how the `completeness` domain uses it.

**Search-provider wrappers are followed, not rejected.** Gemini's grounding
metadata returns every citation as a `vertexaisearch.../grounding-api-redirect/`
URL rather than the publisher's own — [documented behaviour, and the subject of
a standing feature request](https://discuss.ai.google.dev/t/feature-request-provide-actual-source-urls-in-grounding-metadata/107352).
The pipeline follows the redirect and carries on with the real address, keeping
the wrapper as provenance. That matters for more than tidiness: the single
wrapper one live run produced resolved to a **Facebook page**, which the model
had hung three separate economic figures on. Rejecting the wrapper would have
hidden that. They are resolved during the run rather than stored because they
expire after a few days.

**Every proposed URL is fetched.** A suggestion pass with nothing checking it
will invent plausible-looking sources, and an invented URL beside a confident
description is the one thing in this report that can actively mislead. The
pipeline HEAD-requests every URL the pass returns and files the result under one
of these:

| Verdict | Meaning |
|---|---|
| `link OK` | read directly |
| `REDIRECTED` | read, but the server sent us to a different document — check it is the one being described |
| `live page not read; read from archive` | the live page could not be read and an archive.org snapshot served it. The source is real |
| `could not read — not disproved` | 401/403/429/timeout, or a TLS certificate that failed verification. Existence unconfirmed, **no suspicion of invention** |
| `LINK DEAD — likely invented` | 404, or a hostname that does not exist |
| `not citable` | a search-provider redirect that could not be followed — these expire after a few days |
| `no URL — lead only` | the model declined to guess and named the source in prose |

Failures are **marked, not removed** — the proportion that came back dead is how
you judge whether that model's unlinked suggestions are worth anything either.

**And every source that resolves is then read.** A URL answering 200 is not the
same as a page saying what was claimed about it: one live run proposed a
Smithsonian link that resolved *and* served an article about the casting of The
Godfather. So each proposed source is fetched, its text extracted, and a model
asked whether the page actually supports the `what_it_establishes` the proposal
stated — the same standard Section 9 holds citations to. Proposals were
otherwise being trusted more than the citations they might become. Verdicts:
`supports what it claims to establish`, `does NOT`, or `could not be read — no
opinion formed`, which is never treated as evidence against a source.

Each check is one cheap `mistral-small` call plus a page fetch, so the whole
pass adds a fraction of a cent.

The distinction between *dead* and *blocked* is the one that matters, and the
report's "very likely invented" warning is drawn from the dead count alone. A
403 means a real page refused our fetch; reporting that as a fabrication is the
same error [docs/CITATIONS.md](docs/CITATIONS.md) rules out everywhere else in
this pipeline. A model that cannot produce a real URL is asked to return `null`
and name the source in prose instead; that is recorded as a lead, not a failure.

**Which models run it.** The drafting model is excluded, for a stronger reason
than the one that excludes it from `voice_style`: the sources and topics it
would propose now are the ones it already considered and dropped while writing.
Search-grounded models come first (`perplexity`, then `gemini`), since the
bucket carrying most of the value is `sources` and a model that cannot fetch is
guessing at URLs.

**Padding is capped and, when it happens, named.** The prompt sets a ceiling of
three candidates per bucket — an unbounded "do not pad" is not an instruction,
and the first two runs returned 34 and 25 for a ~1,000-word draft. Nothing is
trimmed: a model that goes over is named in the report, because a model
ignoring the limit handed you an unranked list. Section 10 also breaks counts
out per model, and flags data points that only re-point at a source already
proposed above — the per-bucket ceiling counts per bucket, so it cannot see
that on its own.

**Consensus does not apply.** Sections 1-6 treat two models agreeing as
corroboration worth ranking first. Nothing of the sort holds for a suggestion —
two models proposing the same source usually means it was the obvious one, and
the proposal only one model made is regularly the one that justified the pass.
Section 10 therefore unions every model's output instead of scoring it: nothing
is dropped for lack of agreement, repeats merge into a single entry naming
everyone who proposed it, and `[also proposed independently]` is left for you
to weigh.

---

## The revision loop

The pipeline is built for a round trip between this tool and whatever chat model you drafted with. Each run writes three files side by side in `pipeline_history/<article-slug>/`:

- `run_N_<timestamp>_report.json` — the full machine-readable report
- `run_N_<timestamp>_review.md` — the same findings rendered as readable prose, SECTION 1 through SECTION 10
- `run_N_<timestamp>_worklist.md` — the things the run could not settle *and a person can*, as ranked actions

The markdown one is the artifact you actually work from. The end of every run prints both paths:

```
Readable review (paste into chat): pipeline_history/my-article/run_1_20260809_143022_review.md
Your worklist (do NOT paste; these are yours): pipeline_history/my-article/run_1_20260809_143022_worklist.md
```

**One run is not a measurement.** Repeat runs of an unedited draft return substantially different findings — in a four-run test of one article, only 18 of 259 distinct findings recurred in three or more of the four runs. Every review therefore opens with a **Reading this report** block saying what its counts are and are not, and Section 1 is grouped into bands rather than ranked, because ordering by weight does not order by reliability.

Runs of the same draft are scored against each other automatically, from the reports already in `pipeline_history/` — so the second and later runs of a draft get that measurement for free, with no extra model calls. **Running a draft twice before you revise it is the cheapest way to tell a real finding from a fluke.** See [Reproducibility context](docs/CONFIGURATION.md#reproducibility-context).

That works in both directions. A **What this run may have missed** block lists findings every earlier run of the same draft raised and this one did not — the half of the variance you cannot see from a single report, because a missing finding leaves no trace in it. Nothing there was fixed in the meantime: the runs reviewed identical text, which is what made them comparable in the first place.

### The worklist

A run ends with gaps: a source that 403'd, a page that fetched but would not extract, a bulletin the fact-check pass could name but not link. The report describes those honestly and stops. The worklist turns them into errands, and it is also rendered at the top of `review.md`.

It is grouped by the kind of action rather than by report section, because you work through it in one pass — open a page, find a copy, track down a document, confirm what only you can confirm. Each item says what is needed, why the run could not get it, and the most specific next step there is: the publisher's real URL (recovered from the failure message, since the stored one is often an expiring search redirect), what archive.org did or did not answer, the document's own bulletin number.

Two things it does deliberately:

- **It collapses by target and ranks what is left.** Eight claims behind one refused URL are one page to open, not eight items. A list nobody finishes is worse than a short one that gets cleared, so it caps — and counts what it held back rather than dropping it.
- **It separates what is yours forever from what is a missing tool.** `[you]` is judgement, a paywall, or your own observation. `[tool gap]` is something a tool could do and this pipeline cannot — rendering JavaScript, reading a scanned PDF, fetching with a real browser session. Those are totalled at the bottom as a roadmap.

**Do not paste the worklist into the revision model.** It is a list of documents nobody has read yet, which is an invitation to invent them — that is why it is not numbered as a SECTION and sits outside the range step 3 asks for.

**The loop:**

1. **Run the pipeline** on your draft handoff (`--draft`) or a plain draft file (`--raw-draft`).
2. **Open the `review.md`.** Read it directly, or hand it to a model.
3. **Paste `handoff_templates/revise_after_review_prompt.md` into the same chat thread** that has the article's context, followed by the review's SECTION 1 through SECTION 10 content, plus the SEO blocks at the end of the file. SECTION 10 is the exception to "paste all of it" — it only exists on an `--expand` run, and you paste the candidates you decided to adopt, not the whole menu. Include SECTION 9 — it is long and easy to skip, but its "Read, and does NOT support the claim" block (sources read and found *not* to support the claim they were cited for) is among the most actionable findings a run produces, and it appears nowhere in SECTIONS 1-8. The section opens with the fraction of claims actually checked against a fetched document, which is the number to read first. That prompt has the model revise the draft *and* regenerate the metadata in one pass — so PRIMARY CLAIM, UNCERTAIN SECTIONS, KNOWN GAPS and the rest don't silently go stale against the revised text. Those sections are fed straight to the review models, so a stale KNOWN GAPS entry gets re-flagged on every subsequent run.
4. **Save what comes back** as two files: the revised draft, and the metadata block (the format matches `handoff_templates/metadata_only.md`).
5. **Re-run:**

   ```powershell
   uv run ci-review --raw-draft revised_draft.md --metadata metadata.md --publication your_publication_name
   ```

   The run number increments and the report gains a **Delta From Prior Run** block — word change, how many prior consensus flags you resolved, how many new ones appeared, and whether the primary claim or heading structure moved.

6. Repeat until the findings are ones you're content to ship, then publish with `--publish`.

**Drafting in a separate chat project?** When the article changes hands between that project and a Code session, write the hand-off from `handoff_templates/close_out.md` (Template D) instead of free-hand: settled edits as exact find-and-replace text, decisions kept apart from edits, and a check that the Drive folder and the pipeline's `History key` name the same article. See [docs/CLOSE-OUT.md](docs/CLOSE-OUT.md). The files can also go through a private GitHub repository instead of Drive and paste: the chat project commits a draft to a branch and opens a pull request, `ci-review --github SLUG` reads it and commits the review back to the branch, a Code session puts a close-out note on the branch with `ci-docs put`, and the chat merges the pull request when the author says so (the merge is tagged for you). See [The document repository](#the-document-repository-ci-docs) and [docs/GITHUB-DOCUMENTS.md](docs/GITHUB-DOCUMENTS.md).

`--raw-draft` on its own works too — it just uses the whole file as the article body and skips the metadata context, which means the review models lose the author-supplied framing. Pair it with `--metadata` whenever you have that context to give.

---

## Authorship markers

Step 4 of the loop above is where machine typography enters the article. The draft goes out to a chat model, comes back revised, and gets pasted into a file — and what comes back is not punctuated like something typed on a keyboard. Measured across `pipeline_history/` and `handoff_templates/`: 2,258 em dashes, 1,782 curly apostrophes, and 376 non-breaking hyphens, a character no one types on purpose. The author's own drafts carry four em dashes and nothing else.

`ci-markers` reports that residue and optionally removes it.

```powershell
uv run ci-markers revised_draft.md                    # what is in there
uv run ci-markers revised_draft.md --fix              # remove the invisible residue
uv run ci-markers revised_draft.md --fix --aggressive # also flatten typography to ASCII
```

**What this is not.** There is no recoverable watermark in the text this pipeline handles, and this tool does not remove one. The review models never write the article, the revise step rewrites whatever the draft model produced, and a scan of the whole corpus found no zero-width character anywhere. Stripping typography is cosmetic. It also will not fool a classifier, which keys on sentence rhythm and word choice far more than on punctuation — prose style is `banned_phrases` territory in the publication config, not a character-level problem. Whether to run a commercial classifier *at all* was evaluated and declined; see [docs/AI-DETECTORS.md](docs/AI-DETECTORS.md) for the evidence and for what separates a heuristic classifier from the keyed watermark detection described under [Authorship provenance](#authorship-provenance) below.

**Two tiers, because they are different decisions.** The default `--fix` changes no glyph: it removes characters that render as nothing and normalises the spaces that only pretend to be one. `--aggressive` also flattens em dashes, curly quotes and known lookalike letters, which visibly changes the prose — an author who uses em dashes is entitled to keep using them, so that stays opt-in.

**Built for the marker that does not exist yet.** Detection keys on Unicode *classes*, not a list of bad characters: format characters, private-use and unassigned code points, separators, orphaned variation selectors, and scripts mixed inside a single word. Anything built from those is caught without a change to the code. The one trap worth naming is that variation selectors are category `Mn`, not `Cf` — a scanner that sweeps format characters and stops there misses `U+E0100`–`U+E01EF` entirely, which is the channel currently used to hide bytes in text. For a marker built from none of that, `--inventory` counts every distinct non-ASCII code point and judges nothing; diff it between drafts and a character that was not there last week shows up on its own.

| Flag | Purpose |
|---|---|
| `--fix` | Rewrite each file with its markers removed. Without this the tool only reports — it never writes |
| `--aggressive` | With `--fix`, also flatten typography to ASCII and substitute known confusables. Changes visible text |
| `--inventory` | Also list every distinct non-ASCII code point, with no verdicts |
| `--stdin` | Read from stdin, write sanitized text to stdout, report to stderr, so it composes in a pipe |
| `--json` | Machine-readable output |
| `--verbose`, `-v` | DEBUG logging |

Findings are grouped by what they mean, and two of the groups are not markers at all:

- **Invisible** — renders as nothing; never innocent in prose. Removed by `--fix`.
- **Decode damage** — a replacement character or an unassigned code point, meaning bytes were lost upstream. **Reported and never removed**, by either tier: deleting the scar leaves the wound. Finding these is what surfaced a citation fetch storing a PDF's raw binary as a source's content summary.
- **Mixed-script words** — a Cyrillic `а` inside an otherwise-Latin word. A whole Cyrillic word is a quotation and is left alone.
- **Lookalike spaces** and **typography** — cosmetic.

The exit code suits a publish gate: `1` when a file contains an invisible character, a mixed-script word, or decode damage; `0` when it is clean or the only findings are cosmetic. An em dash should not fail a build.

---

## Authorship provenance

Since August 2026, Anthropic embeds a statistical watermark in Claude's text output. It is applied at the model level, so it is present worldwide rather than only in the EU, and it covers the API and Claude Code, not just claude.ai. Google ships SynthID-Text across the Gemini consumer products.

That mark lives in word choice, not in characters, and **nothing in this repo can detect it**. Detection means re-running a keyed pseudorandom function over the token stream; without the provider's secret key, marked and unmarked text are statistically indistinguishable — that is the scheme's design guarantee, not a gap in the tooling. A heuristic pretending otherwise would be unfalsifiable, wrong in ways nobody here could measure.

So the report states provenance rather than pretending to detect. You already declare the drafting model with `Drafted with:` in the handoff, where the pipeline uses it to keep a model from reviewing its own prose. That same declaration now reaches `report.json` and the `review.md` header:

```
## Authorship Provenance

- Drafted with: **claude**
- This provider embeds a statistical watermark in generated text, since 2026-08-02.
- Scope: API, Claude Code, and consumer surfaces; applied at model level, worldwide
- Basis: declared in the handoff, not measured from the text. Nothing in this
  pipeline can detect a statistical watermark — that needs the provider's key.
```

The block is silent when the declared provider does not mark text, and silent when nothing was declared. A line that says nothing trains people to skip the section.

Which providers mark text is a dated table in `packages/ci-core/src/ci_core/configs/watermarking.yaml`, following the same pattern as `model_registry.yaml`: bump `registry_date` when you re-check it against provider documentation, and the report starts warning once the table goes stale. It *will* go stale — every signatory to the EU Code of Practice is still shipping changes.

Two rules in that table are deliberate:

- **An unlisted or unverified provider records as `unknown`, never as `no`.** Reporting an unverified provider as clean is the one error worth engineering against, so absence of evidence is recorded as absence of evidence.
- **`partial` counts as marked.** A provider that marks on some surfaces but not confirmably on its API — Gemini, at the time of writing — is a reason to assume the mark is present, not a reason to assume it is absent.

Recording this in `report.json` matters more than printing it. By the time anyone asks whether a piece published months ago carries a mark, the chat thread that produced it is long gone.

If you need actual detection rather than bookkeeping, Anthropic runs a third-party detection API — in private preview at the time of writing, with media and fact-checkers among the eligible categories.

---

## Cross-run analytics

A single run tells you about one article. `ci-history-report` reads every `run_*_report.json` under `pipeline_history/` and reports what only shows up across many runs:

```powershell
uv run ci-history-report
```

| Flag | Purpose |
|---|---|
| `--history-root DIR` | Directory containing per-article run history (default `$CI_HISTORY_ROOT` if set, else `pipeline_history`) |
| `--article SLUG` | Scope to one article — the `pipeline_history/` subdirectory name, not the article title |
| `--recent-window N` | How many of the most recent calls/runs count as "recent" vs. baseline (default 5) |
| `--json` | Print the raw result as JSON instead of the console summary |
| `--verbose`, `-v` | DEBUG logging |

What it reports:

- **Provider reliability** — per-provider success rate over the most recent calls versus the historical baseline, with a `DEGRADED` flag when the recent failure rate is at least 40 points worse. This is the check that catches an expired API key failing across every domain, instead of noticing after several bad runs. Providers need at least 3 baseline calls before a comparison is made.
- **Cost** — total spend, average per run, and recent-versus-baseline direction (`increasing` / `decreasing` / `flat`, at a 15% relative threshold). Direction only — cost has no "better" way to editorialize.
- **Quality trends** — Flesch-Kincaid grade, SEO issue count, and broken link count, both globally (recent vs. baseline average) and per article across its own revision history (first measurement vs. latest, as `improved` / `worsened` / `unchanged`, or `unknown` when no run measured it). Each metric counts only the runs that measured it.

- **Per-pass contribution** — for each `model:domain` pass: how often it ran, what it cost, how many of its findings reached consensus, and how many of those *only* it raised. This is the data for deciding whether every call in a `maximum` run earns its keep. Read it to form a hypothesis and confirm with `--only-model` / `--only-domain`; a pass with many sole-source findings scores badly on cost-per-hit and may still be the most valuable one you have.

A `--retry-failed` run is saved beside the run it re-ran, and its report also lists every call it carried over from that run's capture. Since 2026-09-18 those calls are marked, and each counts once, in the run that made it: in spend, provider reliability and per-pass contribution alike. The cost trend also adds what a retry spent to the run whose failed calls it re-ran, so a few cents of gap-filling is not averaged as a run of its own, and the cost section says how many retries it folded in. A `--retry-failed` run from before 2026-09-18 carries no mark, so it counts as a full run.

A run that never checked its links — `--offline`, or `link_validation: false` — has no broken-link count, rather than a count of zero. Its report writes `pre_analysis.links` as `null`, with `links_skipped_reason` saying which (`offline` or `disabled`), and the console summary prints `Links: not checked`. The link trends leave it out entirely, recent window included, so it cannot turn them. A report from before 2026-09-18 wrote an empty list for such a run, which is also what a checked draft with no links gets. Nothing in such a report says which it was, so it counts as zero broken.

It reads `pipeline_history/` fresh every time — no database, no index. Reports missing a field are treated as "not enough history" rather than an error, since the report schema has grown over time.

### Recurring voice patterns

The review pipeline flags AI-speak in `section_3_voice` fresh on every run, so the same tic gets caught and re-litigated article after article. `ci-voice-patterns` reads the same `pipeline_history/` files and reports the patterns that keep recurring — the ones that have earned a permanent `style_rules.banned_words` / `banned_phrases` entry instead:

```powershell
uv run ci-voice-patterns --publication NAME --config configs/NAME.yaml
```

| Flag | Purpose |
|---|---|
| `--history-root DIR` | Directory containing per-article run history (default `$CI_HISTORY_ROOT` if set, else `pipeline_history`) |
| `--publication NAME` | Scope to reports whose `publication` field matches this value |
| `--config PATH` | Publication config YAML to read existing `style_rules.banned_words`/`banned_phrases` from, so already-banned patterns are excluded (read-only, never modified) |
| `--min-articles N` | Minimum distinct articles a pattern must appear in to be reported (default 3) |
| `--similarity-threshold N` | Normalized-text similarity ratio (0-1) for two findings to count as the same pattern (default 0.82) |
| `--json` | Print the raw result as JSON instead of the console summary |
| `--verbose`, `-v` | DEBUG logging |

What it reports:

- **Recurring flagged passages** — candidate `banned_phrases` entries: the actual passage text that keeps getting flagged across articles.
- **Recurring voice problems** — the same critique showing up repeatedly, which points at a pattern worth reviewing even when the wording differs each time.

Both are clustered with a normalized-text `difflib` similarity check rather than any NLP/ML clustering — the goal is surfacing obvious repeats, not perfect semantic dedup. A pattern must appear in at least `--min-articles` *distinct* articles to qualify, so one model flagging the same phrase twice in a single draft isn't cross-article evidence.

It is a suggestion report only. Nothing is written to `pipeline_history/` or to any publication config — a human decides whether each candidate actually becomes a rule.

---

## Command-line options

```powershell
uv run ci-review --draft HANDOFF --publication NAME [options]
```

Exactly one of `--draft`, `--raw-draft`, `--url`, `--github`, or `--publish` is required — they are mutually exclusive.

| Flag | Purpose |
|---|---|
| `--draft PATH` | Run the review pipeline on a draft handoff document |
| `--raw-draft PATH` | Run on a plain article file with no handoff headers (e.g. pasted straight out of a chat session) — the whole file becomes the article body |
| `--url URL` | Fetch a published web page and run the review on its extracted content |
| `--github SLUG` | Read the article folder `SLUG` from the GitHub document repository (`github_documents` in `user.yaml`) at the head of the article's one open round (an open pull request from a branch `round/SLUG/rN`) unless `--pr`, `--round` or `--github-ref` says otherwise. See [Reading a draft from GitHub](#reading-a-draft-from-github). Not combinable with `--metadata`. |
| `--pr N` | With `--github`: read pull request `N`, which must be from a branch `round/SLUG/rN` of the document repository. Use it when the article has more than one open round. |
| `--round N` | With `--github`: read round `N`: the open pull request from `round/SLUG/rN` if there is one, else the tag `SLUG/rN`. Only the open pull request can be written back to. |
| `--github-ref REF` | With `--github`: read a branch, tag or commit SHA as it is. Never written back: a usage error with `--write-back`. |
| `--github-repo OWNER/NAME` | With `--github`: read from this repository instead of `github_documents.repo`, for this run only |
| `--write-back` / `--no-write-back` | With `--github`: deliver the review to the round's pull request (a commit to its branch and one pull request review), or don't, overriding `github_documents.write_back`. A usage error without `--github`, and `--write-back` is one with `--replay`, `--offline`, `--only-model`, `--only-domain`, `--no-timeout` or `--github-ref`. See [Writing the review back](#writing-the-review-back-to-github) |
| `--allow-stale` | Run `--write-back` although this checkout is behind `origin/master`. Every run prints how many commits it lacks (after a `git fetch`); a `--write-back` from an out-of-date checkout is refused without this flag. Nothing is checked when git, `origin` or a checkout is missing |
| `--publish PATH` | Publish an approved publication handoff (saves as draft unless `--publish-live`) |
| `--metadata PATH` | Metadata-only file (PRIMARY CLAIM, TARGET AUDIENCE, etc., no DRAFT section) to pair with `--raw-draft`. Requires `--raw-draft`. |
| `--publication NAME` | Publication config to use (`configs/NAME.yaml`) — **required** |
| `--publish-live` | Publish live instead of as a WordPress draft |
| `--config-dir DIR` | Config directory (default `configs`) |
| `--cost-preset PRESET` | Override `cost_preset` for this run: `economy` / `wide` / `balanced` / `thorough` / `maximum`. Doesn't modify `user.yaml`. (`standard` was retired 2026-09-05; it still runs, as `wide`, with a warning.) |
| `--api-key PROVIDER[.FIELD]=VALUE` | Override one credential field for this run only — highest tier of the credential precedence (CLI > publication config > `.env`/`user.yaml` > OS environment variable). Repeatable. `PROVIDER=VALUE` is shorthand for `api_key` (`openai`, `gemini`, `mistral`, `grok`, `perplexity`, `claude`); multi-field credentials need `PROVIDER.FIELD` (`languagetool.username`, `archive_org.secret_key`, etc.). See [docs/CONFIGURATION.md](docs/CONFIGURATION.md#api-key-precedence). |
| `--keep-image-metadata` | Upload each local image exactly as it is (`--publish` mode). By default a `.jpg`/`.png`/`.webp`/`.avif` is uploaded as a scrubbed copy — EXIF (including the GPS position a phone writes), XMP, IPTC and any comment removed, the EXIF orientation applied to the pixels, the ICC colour profile kept — and a `.heic`, whose metadata can be neither removed nor read, stops the publish instead. A media-library file is public the moment it is uploaded, so this flag publishes whatever the camera recorded. |
| `--wp-user USERNAME` | Override the WordPress username for this run only (`--publish` mode) — same precedence idea as `--api-key`, applied to `publication.wordpress`. |
| `--wp-password APPLICATION_PASSWORD` | Override the WordPress application password for this run only (`--publish` mode). |
| `--expand` | Add the **expansion pass**: a sixth review domain that proposes additional sources, topics, angles and data fitting the draft's existing primary claim, instead of judging what is already there. Its output is SECTION 10, and every URL it proposes is fetched and marked resolved or not. Off by default — it costs extra model calls, and it earns them early in a draft rather than on a final revision. See [Expansion pass](#expansion-pass). |
| `--no-seo-suggestions` | Skip both SEO model calls for this run — the [metadata suggestions](docs/CONFIGURATION.md#seo-suggestions) (focus keyword candidates, meta description, OG title, OG description, schema type) and the [structure review](docs/CONFIGURATION.md#seo-structure-review). Deterministic on-page checks still run. Permanent off: `seo_rules.suggestions` / `seo_rules.content_review`. |
| `--retry-failed RESULTS_JSON` | Fill in the gaps from a prior run: make model calls only for the (model, domain) pairs marked failed in a `run_N_results.json`, merging the new attempts onto everything that already succeeded. Requires the same draft-loading flags (`--draft`/`--url`/`--raw-draft`/`--github`) as the original run. Mutually exclusive with `--replay`, which makes no model calls at all. |
| `--archive-only` | Submit/verify Wayback snapshots for every URL in the draft's own citation block, then exit — zero model-provider calls, only HTTP to archive.org. Requires `--draft`, `--raw-draft` or `--github`; mutually exclusive with `--offline`. With `--github` it commits `pipeline/archive.md` and `pipeline/archive.json` to the round's branch unless `--no-write-back` or `--github-ref`. See [Archiving citations without the rest of the pipeline](#archiving-citations-without-the-rest-of-the-pipeline). |
| `--verbose`, `-v` | DEBUG logging |

**Calibration flags** (for measuring/tuning timeouts — see [docs/CONFIGURATION.md](docs/CONFIGURATION.md#wall-clock-backstop-is-automatic-sliding-scale)):

| Flag | Purpose |
|---|---|
| `--no-timeout` | Disable timeout truncation so true completion times are measured, never cut off |
| `--only-model PROVIDER` | Run only one provider (e.g. `openai`) instead of the full ensemble |
| `--only-domain DOMAIN` | Run only one domain (`fact_check`, `voice_style`, `completeness`, `argument_integrity`, `red_team`, or `expansion` with `--expand`) |
| `--replay RESULTS_JSON` | Replay a captured ensemble instead of calling any models — free |
| `--offline` | Skip every pass that reaches the network (LanguageTool grammar, link validation, Wayback, citation resolution, the SEO model calls) |

### Reading a draft from GitHub

`--github SLUG` reads a draft from a separate GitHub repository instead of a local file, so the drafting side and the review share one versioned copy. It is additive: `--draft`, `--raw-draft`, `--url` and the Drive-and-paste workflow work exactly as before, and a run without `--github` never imports the GitHub client or looks for a token.

A round is a branch `round/<slug>/rN` with an open pull request into the base branch; an accepted round is tagged `<slug>/rN`. Each article is a folder named by its slug, under `path_prefix` (default `articles`), with fixed file names:

```
articles/<slug>/draft.md       the two-file form: the draft ...
articles/<slug>/metadata.md    ... and its metadata (read as --raw-draft --metadata reads them)
articles/<slug>/handoff.md     Template A in one file (read as --draft reads it), when there is no draft.md
```

```powershell
uv run ci-review --github my-article --publication your_publication_name
uv run ci-review --github my-article --round 3 --publication your_publication_name
uv run ci-review --github my-article --pr 12 --publication your_publication_name
uv run ci-review --github my-article --github-ref main --publication your_publication_name
```

- **Which round.** With no flag, the head of the article's one open pull request from a branch `round/<slug>/...`; none open is an error that lists the article's tags, and two open is an error that lists them and asks for `--pr N`. `--pr N` reads that pull request. `--round N` reads the open pull request from `round/<slug>/rN`, else the tag `<slug>/rN`, else lists the rounds that exist. `--github-ref REF` reads any branch, tag or commit as it is. The three are mutually exclusive, and a pull request from a fork is refused. Only an open pull request can be written back to.
- **Which files.** `draft.md` wins, read with `metadata.md` if present, otherwise as `--raw-draft` reads one, with the same warning about lost context; with a `handoff.md` beside it the run warns that it is stale. A folder with only `handoff.md` is read as Template A. The old per-round names (`<slug>-draft-r4.md`) are not read.
- **One commit.** The pull request, tag or ref is resolved to a commit SHA once, and every file is read at that SHA, so a draft and its metadata cannot come from two different commits.
- **History key.** When the handoff has no `History key:`, it is set to the slug, so `pipeline_history/<slug>/` and the document folder are one string. When it has one that is not the slug, the run warns, names both, and keeps the `History key:`, because history is the fixed point.
- **Run number.** A `Pipeline run:` line in the handoff (or metadata) is used as written. When there is none, the run is one more than the highest run number in local history and in `articles/<slug>/pipeline/run.json` at the commit read and at the base branch (a run made on another machine is known only there), or 1 when there are none. The round is not the run number.
- **Provenance.** `report.json` gains a `document_source` block: `kind`, `repo`, `ref` (the branch, tag or `REF`), `commit_sha`, `round` (the `N` of the branch or tag), `pull_request`, `base_sha` (the merge base of the pull request's base and the commit read), and each file's `path` and git `blob_sha`.
- **Offline and replay.** `--offline` still reads from GitHub (the read is the input, as the page fetch is for `--url`); `--replay` and `--retry-failed` work as they do with `--raw-draft`. Nothing is written back to the repository unless you ask for it with `--write-back`, which a replay or an offline run can never do.

Configuration is an optional `github_documents` block in `configs/user.yaml` (commented out in `user.example.yaml`):

| Key | Default | Meaning |
|---|---|---|
| `repo` | `MHammett/mikehammett.net-articles` | `OWNER/NAME` of the document repository. `--github-repo` overrides it. An empty string is an error. |
| `branch` | the repository's default branch | The base branch rounds merge into; its head is where `pipeline/run.json` is read for run numbers already taken |
| `path_prefix` | `articles` | The folder that holds the article folders (empty: the repository root) |
| `write_back` | `false` | Deliver the review to the round's pull request after every `--github` run, as if `--write-back` were given. `--no-write-back` overrides it; it is set aside, with one INFO line, on a replay, an offline run or a calibration run |
| `include_capture` | `false` | Also commit the run's raw ensemble as `pipeline/results.json` |
| `allow_public_repo` | `false` | Let write-back commit to a public repository, where the review and the worklist would be published |

There is no token key. The token is `GITHUB_TOKEN` if set, else the output of `gh auth token`; a fine-grained personal access token limited to the one repository, with Contents read, is the narrowest choice. A public repository needs no token, but the run warns because drafts committed there are published.

Every failure stops the run before a model is called, with one message and exit status 1: an empty `repo`, a private repository and no token (set `GITHUB_TOKEN` or run `gh auth login`), a rejected token (401), a repository that is "missing, or not visible to this token" (GitHub answers 404 for both), a missing article folder (the message lists the article folders that exist), a missing round (it lists the rounds that exist), and an exhausted rate limit (it names the reset time).

### Writing the review back to GitHub

`--write-back` delivers the run's review to the round's pull request, so the drafting side reads it without anybody pasting a file. It is off unless the flag or `write_back: true` turns it on, and it needs `--github` and a round's open pull request.

```powershell
uv run ci-review --github my-article --write-back --publication your_publication_name
```

It does two things, in this order. The first is one commit to the pull request's head branch, from run N (the run number the run actually used), under fixed names:

| Local file in `pipeline_history/<key>/` | Path in the document repository |
|---|---|
| `run_N_<ts>_review.md` | `<slug>/review.md` |
| (built from the report) | `<slug>/pipeline/run.json` |
| `run_N_<ts>_report.json` | `<slug>/pipeline/report.json` |
| `run_N_<ts>_worklist.md` | `<slug>/pipeline/worklist.md` |
| `run_N_<ts>_results.json` (only with `include_capture: true`) | `<slug>/pipeline/results.json` |

The paths are relative to `path_prefix`. `run.json` holds `run_number`, `history_key`, `history_name`, `reviewed_commit`, `round`, `pull_request`, `preset` and `cost_reported_usd`, which is how a later run, on any machine, numbers itself past this one. Line endings are converted to LF. The commit message names the draft files and the commit they were read at, the pull request, the run, its preset and reported cost, and the files, and says so when a reviewed draft has since been edited at its own path.

The second is one pull request review (event `COMMENT`, no line comments) of the commit that was read. Its first line is a marker, `<!-- ci-review run=N commit=SHA -->`. The body is the run, preset and cost; the commit reviewed and any edits since; a line saying one run is not a measurement; one line per section with its count of findings; every Section 1 finding as a task, `- [ ] **F3** "the passage": the finding`, where `F3` is the number the finding has in Section 1 of `review.md`; and where the whole review is, with the connector call to read it. **The worklist is never in the body.** It lists documents nobody has read yet, so it is only in `pipeline/worklist.md` and the WORKLIST block that opens `review.md`. A body is cut to 60,000 characters (GitHub's limit is about 65,000): the per-section lines go first, then whole checklist items from the end, and the body says what was cut.

- **Checked before any model call.** A token, push permission on the repository, an open pull request to commit to (a tag, a merged or closed round, a fork, or `--github-ref` is refused), and a private repository unless `allow_public_repo: true`. Each refusal is one message and exit status 1 and costs nothing. The run number also moves past every number in `pipeline/run.json` at the round's head and at the base branch.
- **Only the pipeline's own files are replaced.** A file that was there at the commit the run reviewed is replaced only if it is still what it was; one that was absent must still be absent. If anyone changed one since, the write-back is refused and nothing is overwritten. There is no force. Edits to other files, such as the drafting side's revisions, are kept: the commit is built on top of them, up to three more times if the branch keeps moving, and the review still says it is of the commit that was read.
- **If the pull request was merged or closed during the run,** nothing is written (a commit to its branch would never reach the base branch), the run exits 1, and the review stays in local history.
- **No secrets.** Every outgoing file, the commit message and the review body are scanned for the token and for every configured API key value; a hit refuses the write before anything is sent.
- **If it fails after the review,** the local files are already saved. The run prints the reason, says so, gives the retry command, and exits 1.
- **Never from a replay.** A replay's report goes to `_replay/` and is a code test, not a review of the article. `--write-back` with `--replay`, `--offline`, `--only-model`, `--only-domain` or `--no-timeout` is a usage error; with `write_back: true` in config those runs ignore it and log one INFO line. `--retry-failed` may write back.

The retry, and the way to hand over a run whose commit or review failed, is `ci-docs push-run`: see [`ci-docs`](#the-document-repository-ci-docs).

### Iterating on the code without paying for the ensemble

The ensemble is nearly all of a run's cost, and most changes don't touch it: of the 25 PRs merged to 2026-08-15, **15 touched no live-LLM code at all**. Every run now writes a `run_N_<ts>_results.json` beside its report holding the raw ensemble output, so that run can be replayed for free:

```powershell
uv run ci-review --draft handoff.md --publication mypub --replay pipeline_history/<article>/run_16_20260815_140635_results.json --offline
```

That re-runs consolidation, claim collection, report building, markdown rendering and the history save over real captured model output, with **no model calls and no network**. It's the fast loop for anything in `consolidation.py`, `report_markdown.py`, `history.py`, `config_loader.py` or the analysis passes.

`--offline` on its own (without `--replay`) still calls the models but skips the network passes. LanguageTool is one of them, so the models review the draft as written, without its corrections, and the report says the grammar pass was skipped for `--offline`. `--replay` on its own replays the ensemble but still resolves citations and checks links, which is what you want when changing the citation adapters themselves.

Example — measure one model/domain's true latency cheaply:

```powershell
uv run ci-review --draft handoff.md --publication mypub --cost-preset maximum --only-model openai --only-domain fact_check --no-timeout
```

> On Windows `cmd.exe`, keep the whole command on one line — backslash line-continuation is a bash feature and will split the command.

### Archiving citations without the rest of the pipeline

Every other way to reach the Wayback archiving machinery runs it behind fact-check claim resolution: `--replay` on its own still resolves citations and checks links on the way to archiving them (adding `--offline` skips citation resolution entirely instead, so Section 9 comes back empty), and `--only-domain` only isolates an ensemble domain, not a pipeline pass. `--archive-only` calls the archiving primitives directly instead — no ensemble, no SEO calls, no citation *relevance* checking, so it makes zero model-provider calls and costs nothing in provider terms:

```powershell
uv run ci-review --raw-draft handoff.md --publication mypub --archive-only
```

It reads every URL out of the draft's own citation block (`## Sources` / `## Citations` / etc. — whatever heading [docs/CITATIONS.md](docs/CITATIONS.md) documents), checks each one's current Wayback status, and submits the ones that are missing or stale — the same dedupe-by-URL, pacing and outcome bookkeeping a normal run's Pass 3 uses, just run directly against the draft's URLs instead of only the ones a resolved fact-check claim cites. Each URL's outcome prints in the same wording Section 9 uses, ending with `Estimated cost: $0.0000 (no model calls)` so it's never mistaken for a real spend line. Requires `--draft`, `--raw-draft` or `--github`; mutually exclusive with `--offline`, which turns off the very network calls this flag exists to make.

**For an article in the document repository**, read the round from GitHub and write the result back to it:

```powershell
uv run ci-review --archive-only --github my-article --publication mypub
```

It reads the round's `draft.md` at the head of its open pull request, archives every URL in its Sources list, and commits `pipeline/archive.md` (one row per cited URL: its snapshot, or why there is none) and `pipeline/archive.json` (the same, with the capture jobs still running) to the round's branch. The next pass on that round asks archive.org about those jobs before submitting again. `--no-write-back` prints the result without committing; `--github-ref` reads a ref and never commits. The managed `AGENTS.md` makes this pass, on the head commit, the last step before a round merges ([docs/GITHUB-DOCUMENTS.md](docs/GITHUB-DOCUMENTS.md#archiving-before-a-merge)).

**What the pass says about a failure.** A refused or dropped connection to archive.org is reported as that, apart from archive.org's own refusals, with whether the rate-limit breaker had tripped: on 2026-11-10 web.archive.org refused every connection for about 50 seconds, with no 429 first, while archive.org answered on the same address. Run the pass again later. A URL archive.org refused because it was already captured that day gets that day's snapshot recorded. A capture that came back 404 from a host that served other captures in the same pass is retried once.

**A page that has not changed is not re-submitted.** archive.org's availability API never lists a `warc/revisit` record (its pointer for an unchanged page), so an unchanged page reads stale on every run however often it is captured. For a URL that API calls stale or missing, this mode also asks archive.org's CDX index, which does list them, and trusts a revisit only after finding a `200` capture with the same content digest. That second lookup is slow, roughly 10 to 50 seconds per URL when it answers, so a draft with many stale sources takes minutes; a URL the first lookup already shows as fresh costs one request. The full review's own lookups do not use it. A CDX lookup that fails is printed as an `Archive lookup note`, because the answer then rests on the weaker source alone.

---

## The document repository (`ci-docs`)

An article can live in a private GitHub repository instead of a shared Drive folder. [docs/GITHUB-DOCUMENTS.md](docs/GITHUB-DOCUMENTS.md) is the design, and has the steps for connecting a claude.ai project to it. `ci-docs` has seven subcommands: `init` (below), `push-run`, `ls`, `put`, `tag`, `accept` and `import` (`scan` and `check`, last). `ci-docs init` is the first piece: it creates that repository, if it is missing, and commits the files that make it describe itself to whatever attaches to it (`AGENTS.md` for Codex, `CLAUDE.md` for Claude Code, a stanza for a claude.ai project's instructions, and the templates), rendered from sources packaged here. `AGENTS.md` teaches the drafting side the round loop: a branch and a pull request per round, a revision commit message that says which review findings it addressed, deferred and declined, and a merge only on the author's word.

```powershell
uv run ci-docs init --dry-run                            # print the plan; write nothing
uv run ci-docs init --create --seed-instructions PATH    # first run: make the repository and fill it
uv run ci-docs init                                      # later: refresh the managed files
```

| Flag | Meaning |
|---|---|
| `--repo OWNER/NAME` | the document repository; default `github_documents.repo` in `user.yaml`, else `MHammett/mikehammett.net-articles` |
| `--branch NAME` | the branch to commit to; default `github_documents.branch`, else `main` |
| `--dry-run` | print the plan, including the `gh repo create` command a missing repository would get, the settings it would change and the labels it would create; make no request that writes and run no `gh` command |
| `--create` | if the repository does not exist, create it, always private. Without it a missing repository is reported and nothing is made |
| `--seed-instructions PATH` | commit this local file once as `instructions/publication.md`, the publication's own drafting rules. It stays out of this repository; once it exists it is the author's file and is never touched again |
| `--overwrite-edited` | also replace managed files that were edited in the document repository |
| `--config-dir DIR` | where `user.yaml` is read from (default `configs`) |

The token is `GITHUB_TOKEN`, else the output of `gh auth token`. A re-run adds what is missing, skips what is identical, and replaces a managed file only if the repository still holds the version the last run wrote (`.ci-docs/manifest.json` records it); one edited there is listed and left alone. `articles/README.md` is managed like the other files; no article and no existing `instructions/publication.md` is ever touched. It refuses a public repository.

It also sets the repository's merge settings, once, and only when they differ: merge commits on, squash and rebase merges off, branches kept after a merge (one `PATCH`; a squash merge would replace a round's draft, review and revision commits with one, and a rebase merge would rewrite them). And it creates the issue labels `round`, `known-gap`, `research`, `decision`, `correction` and `from-review` when they are missing, never editing or deleting one that exists. The run prints both before it writes anything, and a re-run on a repository already set up sends neither.

### `ci-docs push-run`

`push-run` writes back a run that is already saved on disk, without running it again. It is the retry for a `ci-review --github ... --write-back` whose commit or review failed (the error prints the exact command), and the way to hand over a run you decided about later.

```powershell
uv run ci-docs push-run pipeline_history/my-article/run_4_20261026_143022_report.json
```

It reads `document_source` from the report to find the repository, the pull request and the article folder, maps the files beside the report as in [Writing the review back](#writing-the-review-back-to-github), and does the same two steps with the same refusals. It first tags any merged, untagged round of the article ([Tagging an accepted round](#tagging-an-accepted-round)). Both are safe to repeat: when every file is already identical it makes no commit, and when the pull request already has a review with this run's marker it posts none. So after a failed review post it posts only the review, and run twice it does nothing. A report under `_replay/`, one not named `run_N_<timestamp>_report.json`, one without a `document_source`, and one whose pull request is merged or closed are refused. A report whose `document_source` names no pull request (a run of an accepted round's tag, `--round N`) is refused unless `--pr N` names an open round pull request whose head descends from the commit it reviewed; it is then written there and says which tag it was read from. It prints the commit URL and then the review URL.

| Flag | Meaning |
|---|---|
| `REPORT_JSON` | the run's `pipeline_history/<key>/run_N_<timestamp>_report.json` |
| `--github-repo OWNER/NAME` | commit to this repository instead of the one the report names |
| `--config-dir DIR` | where `user.yaml` is read from, for `github_documents` and the API keys the commit must not contain (default `configs`) |

### Tagging an accepted round

A round is accepted by merging its pull request (a merge commit), and the merge is marked by an annotated tag `<slug>/rN`, dated at the merge and tagged by the token's user, with a message such as `my-article r3: PR #12, runs 6 and 7` (the runs are read from the `<!-- ci-review run=N -->` markers of the pull request's reviews). **Nobody has to do this by hand:** the drafting chat merges the pull request when the author says so, and the next command that writes to the article tags any merged, untagged round of it first.

- **When it runs.** Before their own work, in `ci-review --github SLUG --write-back` (after the permission check, before any model call), `ci-docs push-run`, `ci-docs put` and `ci-docs accept --yes` (before and after its merge).
- **When it never runs.** In `ci-docs ls`, in a `ci-review --github` run without `--write-back`, and in `--replay`, `--offline` and calibration runs, which cannot write back. No read-only command gains a write. A round that is merged and never written to again stays untagged until the next write, or until `ci-docs tag`; the merge commit is the record either way.
- **Safe to repeat and to race.** A round that has its tag is skipped, so a second run writes nothing. Creating the tag's ref is the compare-and-swap: if two commands tag at once, one wins and the other reads the tag back and counts it as done. A tag that exists but points at another commit is reported and left alone. No tag is ever moved or deleted.
- **A failure is a warning.** A network error, a rate limit or a token that cannot read `GET /user` prints a warning and the command goes on with its own work.

`ci-docs tag` and `ci-docs accept` are conveniences. The round loop needs neither.

```powershell
uv run ci-docs tag my-article --dry-run     # say which tags would be made; write nothing
uv run ci-docs tag my-article               # tag now, without doing anything else
uv run ci-docs accept my-article            # show the open round; merge nothing
uv run ci-docs accept my-article --yes      # merge it (merge commit), then tag it
```

`accept` shows the article's one open round pull request, its head, the run of the newest `ci-review` review and whether any commit has landed since that review's commit. With `--yes` it merges with `sha` set to the head it showed, so a commit pushed after that is not merged unseen (GitHub answers 409 and nothing merges), then tags. **A merge is the author's acceptance:** a Code session passes `--yes` only when the author has said to accept the round. The normal path is the chat merging on the author's word.

| Flag | Meaning |
|---|---|
| `SLUG` | the article's folder name |
| `--dry-run` | `tag` only: say what would be tagged and write nothing |
| `--pr N` | `accept` only: the round's pull request, when the article has more than one open |
| `--yes` | `accept` only: merge (without it, only show) |
| `--github-repo OWNER/NAME` | the document repository; default `github_documents.repo` in `user.yaml`, else `MHammett/mikehammett.net-articles` |
| `--config-dir DIR` | where `user.yaml` is read from (default `configs`) |

### `ci-docs ls` and `ci-docs put`

`ls` shows an article: its rounds (tags with their dates, merged and open pull requests with branch, head and the run of the last review), then the files of `articles/<slug>/` at a ref with each file's last commit. It reads and writes nothing, tagging included. `put` commits **one** local file to the open round's branch, never to `main`: it is how a Code session hands a close-out note (Template D) to the drafting chat, and it takes the drafting side's own files too.

```powershell
uv run ci-docs ls my-article
uv run ci-docs ls my-article --ref main
uv run ci-docs put my-article close-out-to-chat.md
uv run ci-docs put my-article draft.md --pr 12     # when two rounds are open
```

The file's own name is the name it gets, and it must be `close-out-to-chat.md`, `close-out-to-code.md`, `draft.md`, `metadata.md`, `publication.md` or `archive-exceptions.md` (the author's accepted archive gaps, which the archive gate check reads). `review.md` and everything under `pipeline/` belong to the pipeline and are refused, as is any other name, before a request is sent. An existing file is replaced only if it is still the blob `put` read (an edit in between is refused), and the same bytes make no commit, so the history of the file in git is the history of its versions. The commit message is `close-out: my-article r4 to-chat` (`<kind>: <slug> rN` for the others), with the note's `Contains:` line as its body. After a close-out note's commit, `put` comments on the pull request with a link to the note at that commit, which is how the other side finds out. The file is checked for the token and every configured API key, and a public repository is refused unless `allow_public_repo` is set. The old per-round names (`my-article-close-out-r4-to-chat-v2.md`) are gone.

| Flag | Meaning |
|---|---|
| `SLUG`, `FILE` | the article's folder name; the local file to commit (`put` only) |
| `--ref REF` | `ls` only: list the files at this branch, tag or commit (default: the open round's branch if exactly one is open, else the base branch) |
| `--pr N` | `put` only: the round's pull request, when the article has more than one open |
| `--github-repo OWNER/NAME` | the document repository; default `github_documents.repo` in `user.yaml`, else `MHammett/mikehammett.net-articles` |
| `--config-dir DIR` | where `user.yaml` is read from (default `configs`); `put` also needs it for the API keys the file must not contain |
| `--publication NAME` | `put` only: also scan for the keys in `configs/NAME.yaml` |

### `ci-docs import scan` and `ci-docs import check`

Step 1 of importing an article's history that predates the repository (the design is [Decision 7](docs/GITHUB-DOCUMENTS.md#importing-an-articles-history)). `scan` merges one article's local sources into an editable `plan.json` and prints a timeline; `check` validates the plan after you have edited it. Neither writes to GitHub or calls a model, and neither prints a file's contents: the plan holds paths, hashes, times and counts.

```powershell
uv run ci-docs import scan my-article --history-key my-article --history-key an-older-title-derived-key `
    --files $HOME\Downloads\my-article-v27 --drive-dir D:\import\drive --recovered D:\import\recovered `
    --out D:\private\my-article-plan.json
uv run ci-docs import check D:\private\my-article-plan.json
```

A draft that is the same text in two places is one version (CRLF and trailing whitespace do not count), dated by its earliest source unless a more trusted one is within five minutes: a saved run (`generated`) beats a Drive `createdTime` beats a file's modification time. A run is linked to the submitted draft it reviewed, after undoing its LanguageTool corrections. A new round starts at each submitted draft (one a run reviewed, one with a `vNN`/`rN` label in its name, or one from Drive); later drafts are revisions inside it. A run that matches no other source, or that is one of several on one draft within 30 minutes, is marked `suspect: "experiment?"` and kept: the author sets `include: false`. A version a chat reproduced from its context (`--recovered`) is the least trusted source: it is dated only by a `<file>.json` sidecar's `claimed_at`, dropped in favour of any other source holding that version, and otherwise kept and flagged `recovered: true`. The claude.ai export (`--chat-export`) adds the versions a drafting chat produced between submissions, and it is trusted as much as a run: its time is the server's, so a chat copy of a version moves that version's date earlier if the chat held it first. Conversations carry no project id, so each is matched to the article by what it says (the slug in its text or in a file name a tool call wrote, or the title from the metadata, which is a weak link whose versions are left out of the plan for you to decide). A conversation's tool calls are replayed in order, so a `create_file` and each `str_replace` after it are separate versions; attachments and long messages come after. A text is kept only if it is a whole version of the draft (it shares most of its words with a known version and carries at least half of that version's), so outlines, sections and talk about the draft are counted and dropped. Chat versions between two submissions are revisions inside the earlier round, and a version a reproduction claimed can be confirmed or replaced by the export's copy. The summary prints the linked conversations' ids, dates and message counts, and counts per tool; names and text are never printed or written to the plan. A map (`--chat-map`) replaces the matching by what a conversation says, and a conversation it links keeps its whole documents (a file-writing tool call's full content, an attachment, a project knowledge file of at least `--min-chat-words` words) even when nothing else holds a similar version, so an article that exists only in chats still gets a history; with no run and no labelled file, such versions form one round per silence of more than 48 hours. How to produce the map and what is kept is in [Decision 7](docs/GITHUB-DOCUMENTS.md#importing-an-articles-history). `--out` inside this checkout is refused, as are a Drive file whose MD5 differs from `drive-manifest.json` and any `--history-key` that names `_experiments`, `_replay` or `_nested`.

| Flag | Meaning |
|---|---|
| `SLUG` | the article's slug; a file is considered only if its name mentions it (or a history key) |
| `--history-key KEY` | a `pipeline_history/` directory that belongs to the article; repeatable; default `SLUG` |
| `--history-root DIR` | where the keys live; default `$CI_HISTORY_ROOT`, else the main checkout's `pipeline_history/`; the output says which |
| `--files DIR` | a directory to scan, non-recursive plus one level; repeatable |
| `--include NAME` | also read this file name from `--files`, whatever it is called; repeatable |
| `--drive-dir DIR` | files a Code session downloaded with `download_file_content`, plus `drive-manifest.json` |
| `--recovered DIR` | versions a chat reproduced from its context, with optional `<file>.json` sidecars |
| `--chat-export PATH` | a claude.ai data export (the extracted directory, the ZIP, or `conversations.json`); its in-chat versions of the draft become sources, below |
| `--conversation UUID` | a conversation of the export that belongs to the article though it never names it; repeatable; needs `--chat-export` |
| `--chat-map FILE` | a TSV with a header `conversation<TAB>slug` (other columns ignored) saying which conversation belongs to which article; with it the linked conversations are exactly the rows for `SLUG` plus any `--conversation`, none is linked by what it says, and their whole documents are kept even when no other source holds a similar version (marked `corroborated: false` and `chat-only` in the timeline); needs `--chat-export` |
| `--min-chat-words N` | the fewest words such a chat-only document may have (default 300) |
| `--out PLAN.json` | where the plan goes; must be outside the checkout |

### `ci-docs import apply`

Step 2: write the checked plan into the document repository as **merged pull requests, one per round, in order, with the original dates on every commit** (issue #421; [Decision 7](docs/GITHUB-DOCUMENTS.md#importing-an-articles-history)).

```powershell
uv run ci-docs import apply D:\private\my-article-plan.json --repo OWNER/NAME --dry-run
uv run ci-docs import apply D:\private\my-article-plan.json --repo OWNER/NAME
```

`--repo` is required and there is no default, so the real repository is never written by accident. `--dry-run` reads GitHub (to run every refusal below) and prints each write it would make, and makes none, not even to the plan file. For each round with an included event it writes, in order: the branch `round/<slug>/rN` from `main`; one commit per event, `author` and `committer` the token's user with the event's time as the date (`draft:` and `revise:` write `draft.md` and `metadata.md`, or `handoff.md` for a Template A round, and a commit that moves between the two forms deletes the other; `review:` writes `review.md` and `pipeline/run.json`, `report.json` and `worklist.md` as `--write-back` does; `close-out:` and `publication:` write their fixed names); the pull request, labelled `round` and `article:<slug>`; one pull request review per run (the `--write-back` body and marker, no line comments); the merge, which moves `main` to a merge commit dated `accepted_at` and reads the merged flag back; and the annotated tag `<slug>/rN` dated `accepted_at`. Every commit message ends in trailers naming where each text came from (`Imported-from: file <name>`, `drive <id>`, `chat <conversation>/<message>`, `run <name>`), never what it says, plus `Imported-at:` and `Plan-event:`; a reproduction adds `Recovered: reproduced by a chat from its context; not the original bytes`. A pull request's own timestamps are the import's (GitHub does not let anyone set them); only the commits carry the original dates. A file that holds a configured API key stops the import before anything is sent.

**Refused before any write:** a plan `ci-docs import check` rejects; a public repository (no override); a token that cannot push; a repository that is not merge-commit-only (run `ci-docs init`); `main` already having `articles/<slug>/`; and any `round/<slug>/...` branch or `<slug>/...` tag that the plan's `applied` block does not account for. Nothing is ever deleted, moved or force-pushed.

**Resuming.** After every step the plan file is rewritten with that step's result in its `applied` block (`branch`, `commits`, `pull_request`, `reviews`, `merge`, `tag` per round). After a failure, run the same command again: a step that is recorded and still true is skipped, one that is recorded and gone is an error and is never redone, and one GitHub has but the plan does not record (the process died between the two) is adopted when its commit carries this import's `Plan-event` trailer. Running it on a finished plan makes no write.

| Flag | Meaning |
|---|---|
| `PLAN.json` | the plan, outside the checkout (it is rewritten as the import proceeds) |
| `--repo OWNER/NAME` | the document repository to write; required |
| `--dry-run` | print every write and make none |
| `--config-dir DIR` | where `user.yaml` is read from, for `path_prefix` and the API keys no file may contain (default `configs`) |

---

## Running the tests

```powershell
uv run pytest packages/
```

Around 2,830 tests in roughly 45 seconds, all external API calls mocked — no
keys required.

### The suite does not touch the network

`addopts` passes `--disable-socket --allow-hosts=127.0.0.1,::1`, so a unit test
that opens a connection to anything but loopback fails instead of waiting on it.

That covers collection and fixture teardown as well as the tests. pytest-socket
on its own guards a test's setup and call, and nothing before the first test, so
every conftest and test module used to be imported with the network open:
`import litellm` at the
top of ci-style-profile's `test_callers.py` downloaded a tokenizer file
mid-collection on a fresh Windows venv, while the same import inside a test was
blocked. `-p socket_guard`
([`pytest_plugins/socket_guard.py`](pytest_plugins/socket_guard.py))
applies the same restrictions from before the first conftest is imported until
collection ends, so a network call made at import time now fails the run — as a
collection error, or as a conftest that could not be loaded. There is no test to
mark at that point, so `--force-enable-socket` is the way past it. Subprocesses
are not covered, by decision; the plugin's docstring says why, and what would
change that.

Fixture teardown was open too, though pytest-socket lifts its guard in the
teardown hook itself: it lifts it before pytest has torn down a single fixture,
so every yield fixture's teardown and every `addfinalizer` callback, at every
scope, ran unguarded while the same code in the fixture's setup was blocked. The
same plugin holds pytest-socket's lift back until the fixtures are gone, so a
teardown runs under the restrictions its test ran with — markers included — and
a network call made there fails the run, as an error at teardown. The one-line
upstream fix is filed as
[miketheman/pytest-socket#537](https://github.com/miketheman/pytest-socket/issues/537)
([UPSTREAM.md](UPSTREAM.md) entry 7); when it ships, this part of the plugin
goes.

This is a correctness guard first. Twenty tests were reaching the real network
without meaning to — fifteen of them opening TCP connections to archive.org on
every single run — and all twenty passed either way, because the production code
they exercise correctly swallows a transport failure. The calls were invisible
except as wall-clock time: 61 seconds of a 182-second run, and load on a public
service that owes us nothing.

Loopback stays allowed because `ci-core`'s db and logging tests bind real local
sockets. A test that genuinely needs the network opts back in with
`@pytest.mark.enable_socket`; nothing does today.

If you add a test that trips this, the fix is almost always a missing stub one
layer below the one you already wrote — the collaborator that runs *after* the
thing you are asserting on. `pytest --force-enable-socket` will show you what it
was reaching for.

`import litellm` makes two network calls as a side effect, and a `conftest.py`
at each package's root switches both off before anything can import it — in
this process, where the guard would otherwise fail collection, and in any child
process, which inherits the environment but not the guard.
`LITELLM_LOCAL_MODEL_COST_MAP=True` skips the model-cost-map fetch, and
`CUSTOM_TIKTOKEN_CACHE_DIR` points tiktoken at a byte-exact `cl100k_base`,
rebuilt at conftest import from litellm's own bundled copy by
`pytest_plugins/offline_tiktoken.py` (the file is not kept in this repository).
That copy, in litellm's Windows wheel, has CRLF line endings that fail
tiktoken's hash check, so a fresh Windows venv downloads it again on first
import — or, under the guard, fails collection and every test that touches
litellm. `packages/ci-core/conftest.py` has the details, including why those
files sit at the package root rather than in `tests/`.

### The `slow` marker

Three tests are inherently wall-clock-bound, because each proves that something
*hangs* and the only way to show a hang is to wait one out:
`test_the_executor_form_really_did_hang`,
`test_without_it_the_process_really_does_hang`, and
`test_a_model_with_no_backstop_does_not_hold_the_process_open` (~5s, ~5s, ~1.5s).

**`slow` tests are not skipped by default** — a green `uv run pytest packages/`
means the whole suite passed, with nothing quietly sitting out. Deselect them
only when you want a tighter inner loop:

```powershell
uv run pytest packages/ -m "not slow"
```

To run just those tests:

```powershell
uv run pytest packages/ -m slow
```

The marker and the socket guard — `-p socket_guard` and its `pythonpath`
included — are registered in the root `pyproject.toml` **and** in
each package's own `pyproject.toml`. The duplication
is load-bearing: pytest picks the nearest config file to the paths you pass, so
the root file is the inifile only for the repo-wide `pytest packages/` run. Pass
a single package or a single file and the root `addopts` is not read at all —
which is exactly the invocation you use while iterating, and exactly where an
unguarded suite would go back to dialling out. `test_socket_guard.py` fails if
an inifile drops the guard or the plugin. Reach for the marker sparingly: almost every
slow test this suite has had was slow by accident — a real `time.sleep`, an
unstubbed network call, or a per-test fixture doing shared work — and those
should be fixed, not marked.

### Test directories are not packages

No `packages/*/tests/` has an `__init__.py`, and none should. The repo-wide run
uses `--import-mode=importlib`, which names each test module after its path —
`packages.ci-core.tests.test_import` — only while its directory is not a
package. With an `__init__.py`, the module is named after its package instead:
every package's tests become `tests`, and a file that shares a name with one in
another package silently runs that other file's code. Until 2026-09-17 that is
how ci-style-profile's `test_import.py` ran ci-core's, under the same test name
and the same count. [`conftest.py`](conftest.py) at the repo root now stops the
run, naming the files, if it happens again.

Each package's `pyproject.toml` sets the same import mode, so relative imports
between test modules resolve the same way whether a package runs alone or with
the others.

---

## Marking claims out of scope for fact-checking

Some claims have no external source and never will. Sending them to the fact-check
pass and to citation resolution cannot produce a finding — only one of two wrong
answers.

Both were measured on real runs, 2026-09-05. `"I have a side job."` was resolved
against a company team page, came back `not_addressed`, and every provider then
advised **withdrawing a true first-person statement**. In the other direction,
`"Divide by seven and you get 1,024. Exactly."` came back `confirmed` with the
source `"Manual Calculation"` — the model did the arithmetic and reported the
result as an established fact.

### How to mark a passage

**In the draft**, wrap it in HTML comments. This is the only method that works with
`--raw-draft`, which carries no metadata at all, and the markers are invisible to a
reader once published:

```
<!-- ci:no-verify: only I can confirm this -->
I have a day job running network infrastructure. I have a side job. I have a family.
<!-- /ci:no-verify -->
```

The reason after the colon is optional. A marker that is never closed is warned about
and **ignored** — excluding more than you meant is invisible in the report, while
excluding nothing is obvious the moment the claim turns up fact-checked, so an
ambiguous marker fails toward checking.

**In the handoff**, list them under `OUT OF SCOPE FOR FACT-CHECK`, one per line:

```
OUT OF SCOPE FOR FACT-CHECK
- I have a side job — only I can confirm this
- The 7,168-day figure is arithmetic from two dates already in the piece
```

**In the publication config**, for passages that recur across every article:

```yaml
fact_check_scope:
  exclude_passages:
    - passage: "This site is a real expense, and there's no way to recoup it"
      reason: "standing statement about the author's own finances"
```

### What the models decide on their own

The fact-check pass classifies claims itself, into one of six categories:
`first_person`, `author_hypothesis`, `internal_arithmetic`, `subjective_judgment`,
`future_prediction`, `other`. The models already made this distinction unprompted —
one described a claim as "an author's hypothesis about the internal logic, not
[verifiable]" while filing it as a finding anyway — so the output shape now has
somewhere to put it.

**An author marking outranks a model classification, and the author's categories
bound what a model may rule out alone.** `exclude_types` is the list this
publication accepts on a model's say-so; it defaults to the five specific
categories and **not** `other`, so a model reaching for the catch-all is reported
rather than obeyed. Turn model classification off entirely with
`trust_model_classification: false`:

```yaml
fact_check_scope:
  exclude_types: [first_person, internal_arithmetic]
  trust_model_classification: true
```

### This is not the same fix as `author_name`

Both answer the same measured incident from opposite ends, and they are meant to
be used together.

Setting `author_name` in the publication config (or an `Author:` line in the
handoff) tells citation verification who "I" is, so a first-person claim a public
page *can* settle gets checked properly instead of binding "I" to whoever the
page happens to name. Marking a passage out of scope covers the claims no page
will ever settle, whatever name it is given — `"I have a side job."` is not on
anyone's team page.

So set `author_name` first: it is one line and it fixes the larger group. Reach
for a scope marking for what is left. The fact-check prompt is told to judge
`first_person` by whether a source *could* settle the claim rather than by the
pronoun, so a role a bio page states stays in the normal buckets.

### What exclusion actually does

| Pass | Effect |
|---|---|
| `fact_check` verdicts | The claim moves to an `out_of_scope` bucket. It is not in `confirmed`, `unverifiable`, or any other. |
| Section 9 citation resolution | The claim never enters the list. No source is fetched for it. |
| `red_team`, `argument_integrity`, `voice_style`, `completeness` | **Unchanged.** Every pass still sees the whole draft. |

That last row is the point. A first-person claim can still be an argumentative
weakness or a credibility risk, and hiding it from every reviewer to spare it from
one would cost more findings than it saves.

**One model cannot erase two sources.** A model's scope call is acted on unless it
is alone and two or more other models gave the claim a sourced verdict (`confirmed`,
`outdated` or `contradicted`, each naming a real URL; a page counts once however
many models cite it). Then the claim stays in verification, the verdicts stay in
their buckets, and the entry says who outvoted whom. One sourced verdict is not
enough: the case this exists for is a single false `confirmed` whose URL was a real
page about somebody else. Change the number with `min_sources_to_overrule`; an
author marking is never outvoted, and `trust_model_classification: false` or a
narrower `exclude_types` still switches the model path off.

**Nothing disappears.** Section 2 gets an *Out of scope for verification* block
listing every excluded claim, who decided it, the category, and the reason. Where an
exclusion overrode a verdict a model had already reached, that verdict is printed
too — "the author marked this out of scope, and openai had it as `confirmed` citing
<url>" — because that disagreement is the author's to judge. Section 9 opens by
saying how many claims never entered resolution, so its total does not silently
shrink.

## Project structure

The repository is a [uv](https://docs.astral.sh/uv/) workspace. Code lives under
`packages/`, one package per tool, each with its own `pyproject.toml`, `src/`
layout, and `tests/`. The article-review pipeline is the mature package; the
others are early-stage.

```
content-intelligence/
├── pyproject.toml                workspace root — [tool.uv.workspace] members, dev deps, mypy config
├── uv.lock                       resolved lockfile for the whole workspace
├── LICENSE                       MIT license, Copyright (c) 2026 Mike Hammett
├── Makefile                      common dev tasks
├── requirements.txt              runtime dependencies
├── requirements-dev.txt          adds pytest and other dev tooling
├── .env.example                  documents all supported environment variables
├── .pre-commit-config.yaml       ruff + mypy pre-commit hooks
├── alembic.ini                   Alembic config for the ci-core database schema
├── alembic/                      migrations for ci_core.models (not used at runtime yet)
├── .github/                      CI workflows
├── pytest_plugins/               socket_guard.py — extends pytest-socket's guard to collection
│
├── packages/
│   ├── ci-article-review/        the article-review pipeline (the bulk of the code)
│   │   ├── pyproject.toml
│   │   ├── src/ci_article_review/
│   │   │   ├── pipeline.py            orchestration engine — start here
│   │   │   ├── setup.py               first-run scaffolding for configs/
│   │   │   ├── config_loader.py       config parsing and validation
│   │   │   ├── consolidation.py       weighted ensemble consolidation → one report
│   │   │   ├── ensemble_capture.py    saves/loads raw ensemble output for --replay
│   │   │   ├── archive_followup.py    the background archiver: works the saved queue, most urgent first
│   │   │   ├── fact_check_scope.py    claims no source can settle — author markings,
│   │   │   │                          model classification, and what they exclude
│   │   │   ├── claim_status.py        one net status per claim across Sections 1, 2
│   │   │   │                          and 9 (the claim ledger), built once after
│   │   │   │                          citation resolution
│   │   │   ├── handoff_parser.py      parses Template A and Template C documents
│   │   │   ├── handoff_gaps.py        what each missing handoff field cost the run, and the line to paste
│   │   │   ├── github_documents.py    reads one round of an article from a GitHub repository (--github)
│   │   │   ├── github_writeback.py    commits a run's review to the round's branch and posts the pull request review (--write-back, ci-docs push-run)
│   │   │   ├── github_archive.py      pipeline/archive.md and archive.json: every cited URL's Wayback status on the round's branch (--archive-only --github)
│   │   │   ├── review_body.py         the body of that review: summary and a checklist of the Section 1 findings
│   │   │   ├── github_put.py          ci-docs ls and put: an article's rounds and files; one file onto the open round's branch
│   │   │   ├── github_rounds.py       automatic round tagging, and ci-docs tag and accept
│   │   │   ├── history.py             saves run artifacts to pipeline_history/
│   │   │   ├── chat_export.py         reads a claude.ai data export for ci-docs import scan (--chat-export)
│   │   │   ├── history_import.py      ci-docs import scan/check: merge an article's local sources into an editable plan
│   │   │   ├── history_apply.py       ci-docs import apply: write a checked plan as merged, dated pull requests; resumes from the plan
│   │   │   ├── archive_notify.py      the Windows toast: finished, blocked, needs you
│   │   │   ├── archive_cli.py         ci-archive: what is archiving, what is queued, what goes next
│   │   │   ├── history_analytics.py   cross-run analytics over pipeline_history/ (ci-history-report)
│   │   │   ├── prompt_date.py         puts today's date ahead of every review prompt
│   │   │   ├── passage_match.py       decides when two quoted passages are the same passage
│   │   │   ├── voice_pattern_report.py  recurring voice patterns across articles (ci-voice-patterns)
│   │   │   ├── documents_cli.py       ci-docs: the entry point for the private document repository
│   │   │   ├── documents_init.py      what `ci-docs init` renders, and its never-clobber plan
│   │   │   ├── markers.py           reports/strips machine-authorship markers in a
│   │   │   │                        draft (ci-markers); --fix removes, default only reports
│   │   │   ├── report_markdown.py     renders the readable run_N_*_review.md from the report
│   │   │   ├── worklist.py            turns what the run could not settle into ranked
│   │   │   │                          actions — run_N_*_worklist.md, and the block that
│   │   │   │                          opens the review
│   │   │   ├── reproducibility.py     scores this run's findings against earlier runs of
│   │   │   │                          the same draft, free, from pipeline_history/
│   │   │   ├── check.py               connectivity/credential check for all services
│   │   │   ├── checkout_freshness.py  warns, or refuses a write-back, when the running checkout is behind origin/master
│   │   │   ├── discover.py            live model discovery — queries provider APIs
│   │   │   ├── live_model_check.py    caches that discovery and reports, in the run
│   │   │   │                          report, when a model newer than the one used shipped
│   │   │   ├── probe.py               lightweight provider reachability probe
│   │   │   │                          (the provider adapters, timeout model, model
│   │   │   │                          registry, cost, and redaction live in ci-core)
│   │   │   │
│   │   │   ├── adapters/
│   │   │   │   ├── grammar/languagetool.py   grammar correction (Pass 1)
│   │   │   │   ├── cms/wordpress.py          WordPress REST API publisher
│   │   │   │   ├── cms/blocks.py             Markdown -> WordPress block markup
│   │   │   │   ├── cms/images.py             image sources, and the checks on local image files
│   │   │   │   ├── cms/citation_pairs.py     publish-time check: each cited URL has its archive.org copy beside it
│   │   │   │   └── citation/
│   │   │   │       ├── resolver.py           primary source resolution, checksums, confidence tiers
│   │   │   │       ├── disposition.py        the one vocabulary for what happened to a citation
│   │   │   │       ├── draft_citations.py    traces a claim to the citation the draft cites for it
│   │   │   │       ├── reask.py             hands a refuted citation back to the model that asserted it
│   │   │   │       ├── quote_check.py        looks for a fact-check verdict's quote on the page it cites
│   │   │   │       ├── page_cache.py         one fetch per page per run, shared by the quote check and Section 9
│   │   │   │       ├── pagination.py         reads past page one of a paginated source
│   │   │   │       ├── wayback.py            Wayback archive check + Save Page Now submission
│   │   │   │       ├── wayback_lookup_cache.py  one archive.org lookup per URL per run, remembered across runs
│   │   │   │       ├── archive_warnings.py   sources to fix before publishing
│   │   │   │       ├── archive_jobs.py       which archiving passes are running, and how far along
│   │   │   │       ├── archive_deferral.py   the captures and comparisons a review hands to archive_followup
│   │   │   │       ├── archive_queue.py      URLs that did not finish archiving, kept until they do
│   │   │   │       ├── topic_match.py        keyword gating for pointer-only adapters
│   │   │   │       └── sources/              10 adapters: census, crossref, eia, epa, ferc,
│   │   │   │                                 fhwa, fred, icc, ilga, pjm
│   │   │   │
│   │   │   ├── analysis/
│   │   │   │   ├── readability.py     Flesch-Kincaid grade, word count, sentence stats
│   │   │   │   ├── links.py           URL extraction, HTTP status check, Wayback archive check
│   │   │   │   ├── seo.py             title length, heading structure, meta description
│   │   │   │   ├── seo_suggest.py     proposes the whole SEO METADATA block (advisory)
│   │   │   │   ├── seo_content.py     structure review from a search reader's side
│   │   │   │   ├── seo_style.py       the publication's writing rules, as a block for the two SEO prompts
│   │   │   │   └── webpage.py         webpage fetch/extraction helpers
│   │   │   │
│   │   │   ├── prompts/               system prompts for each review domain
│   │   │   ├── schemas.py             JSON schemas mirroring each prompt's RETURN
│   │   │   │                          FORMAT, so providers enforce the shape
│   │   │   ├── configs/               committed defaults: presets.yaml + *.example.yaml
│   │   │   │                          (real user.yaml + publication.yaml are gitignored;
│   │   │   │                          pricing/timeouts/model_registry live in ci-core)
│   │   │   ├── document_repo/         sources (*.tmpl) for the files `ci-docs init` commits
│   │   │   │                          to the document repository
│   │   │   └── handoff_templates/     fill these out to submit drafts, publish, and
│   │   │                              hand an article between sessions
│   │   └── tests/                     pipeline test suite, all external calls mocked
│   │
│   ├── ci-core/                  the shared foundation both applications import
│   │   ├── pyproject.toml
│   │   ├── src/ci_core/
│   │   │   ├── llm/
│   │   │   │   ├── client.py          the litellm shim: five providers through
│   │   │   │   │                      completion(), OpenAI through responses(),
│   │   │   │   │                      all streaming under a first-byte allowance
│   │   │   │   │                      plus an independent stall detector
│   │   │   │   ├── vertex.py          where a Gemini model is served on Vertex AI:
│   │   │   │   │                      3.x at `global` and the `us`/`eu` multi-regions
│   │   │   │   │                      only, 2.5 at the US regions; defaults to `us`
│   │   │   │   ├── cache.py           marks the cacheable prefix in each provider's
│   │   │   │   │                      own terms (Anthropic caches nothing without it)
│   │   │   │   ├── schema.py          puts a caller's JSON schema on the wire in each
│   │   │   │   │                      provider's own spelling
│   │   │   │   ├── json_utils.py      robust JSON extraction (fences, think-preambles,
│   │   │   │   │                      truncation salvage)
│   │   │   │   ├── tokens.py          normalizes each provider's usage shape to
│   │   │   │   │                      {prompt, completion, cached}
│   │   │   │   ├── cost.py            token-based cost estimation, incl. cache hits
│   │   │   │   ├── timeout_model.py   sliding-scale timeout from size × model × effort
│   │   │   │   ├── output_tokens.py   output-token ceiling for claude/mistral reasoning
│   │   │   │   │                      passes: reasoning + answer × the same size table
│   │   │   │   ├── model_registry.py  current/superseded model detection
│   │   │   │   ├── ratelimit.py       per-provider tokens-per-minute meter: a call waits for room
│   │   │   │   │                      instead of drawing a 429 (rate_limits: in user.yaml)
│   │   │   │   └── watermarking.py    which providers mark generated text;
│   │   │   │                          provenance bookkeeping, not detection
│   │   │   ├── extract.py        HTML/PDF -> readable text, claim-centred excerpts
│   │   │   ├── text_repair.py    undoes Perplexity's low-byte narrowing of
│   │   │   │                     General Punctuation (U+2019 arriving as 0x19)
│   │   │   ├── http.py           USER_AGENT + DEFAULT_HEADERS for all outbound calls
│   │   │   ├── github_repo.py    thin GitHub REST client: read at a ref, list a directory,
│   │   │   │                     fast-forward-only multi-file commit (no clone, no library)
│   │   │   ├── concurrency.py    run_with_timeout — the wall-clock backstop both
│   │   │   │                     applications run their provider calls under
│   │   │   ├── redact.py         scrubs API keys from error output before logging;
│   │   │   │                     mask_secret() masks a key for display (ci-check --show-keys)
│   │   │   ├── env_provenance.py detects a pre-existing OS env var silently shadowing
│   │   │   │                     a .env value (python-dotenv's override=False)
│   │   │   ├── console.py        force_utf8_stdio — every CLI calls it first, so a
│   │   │   │                     cp1252 Windows console cannot kill a report mid-print
│   │   │   ├── text_markers.py  detects invisible characters, mixed-script words and
│   │   │   │                     decode damage in article text, by Unicode class rather
│   │   │   │                     than a denylist; inventory() censuses the rest
│   │   │   ├── config_helpers.py load_yaml, resolve_env_recursive, normalize_model_configs
│   │   │   ├── configs/          pricing.yaml, timeouts.yaml, output_tokens.yaml,
│   │   │   │                     model_registry.yaml, watermarking.yaml
│   │   │   ├── config.py         pydantic settings (no production consumer yet)
│   │   │   ├── db.py             async SQLAlchemy engine/session (no production consumer yet)
│   │   │   ├── models.py         ORM models (no production consumer yet)
│   │   │   └── logging.py        structured logging (no production consumer yet)
│   │   └── tests/
│   │
│   └── ci-style-profile/         style-profile bootstrapping (see PLAN.md)
│       ├── pyproject.toml
│       ├── sources.example.yaml  copy to src/ci_style_profile/sources.yaml
│       ├── src/ci_style_profile/
│       │   ├── bootstrap.py      entry point (style-profile-bootstrap)
│       │   ├── configs/          presets.yaml: the five --preset tiers (required)
│       │   ├── collectors/       wordpress, gmail, outlook365, twitter, textfiles, custom/
│       │   ├── detect.py         style detection pass
│       │   ├── synthesize.py     profile synthesis
│       │   ├── style_consolidation.py
│       │   ├── normalize.py, callers.py, output.py, logging_config.py
│       │   ├── staging/          cached source text (gitignored)
│       │   └── profiles/         timestamped profile snapshots (gitignored)
│       └── tests/
│
├── pipeline_history/             run reports, readable reviews, and daily pipeline logs
│                                 (gitignored, local only)
└── docs/                         extended documentation
    ├── ARCHITECTURE.md           pass structure, data flow, design rationale
    ├── PROVIDERS.md              account setup for every service
    ├── CONFIGURATION.md          full config reference, thoroughness, ensemble weights
    ├── CITATIONS.md              Section 9 confidence tiers and archiving behavior
    ├── CLOSE-OUT.md              handing an article between Code and the drafting chat
    ├── NAMING.md                 package/module naming convention
    ├── TERMINOLOGY.md            "voice" vs. "style" and other term definitions
    └── TROUBLESHOOTING.md        error messages and fixes
```

---

## Documentation

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — How the pipeline works as a whole: the pass structure, what flows between passes, why consolidation is weighted the way it is, the review→revise→re-run loop end to end, and the extension points. Start here to understand the design rather than the configuration.

- **[docs/PROVIDERS.md](docs/PROVIDERS.md)** — Account setup and API keys for every service: OpenAI, Gemini (AI Studio + Vertex AI), Mistral, Perplexity, Grok, Claude, LanguageTool, WordPress.

- **[docs/CONFIGURATION.md](docs/CONFIGURATION.md)** — Full `user.yaml` reference: model config (simple and extended forms), web search, Vertex AI, Azure, thoroughness levels, ensemble weighting.

- **[docs/CITATIONS.md](docs/CITATIONS.md)** — How Section 9 resolves claims to primary sources: the three confidence tiers (verified / pointer-only / unresolved), what each one does and doesn't prove, and the Wayback Machine archiving behavior.

- **[docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)** — Error messages and fixes for every service, plus pipeline behavior edge cases.

- **[docs/CLOSE-OUT.md](docs/CLOSE-OUT.md)** — How an article is handed between a Code session and the claude.ai drafting project: the close-out template, where its files live and how they are named, the check that the Drive folder and the pipeline's `History key` name the same article, and how a note's exact-text edits are applied all-or-nothing.

- **[docs/AI-DETECTORS.md](docs/AI-DETECTORS.md)** — Why this pipeline does not call a commercial AI-text detector (GPTZero, Originality.ai, Pangram, Turnitin). Evidence on detector accuracy for LLM-assisted-then-edited prose, false positives on technical writing, API cost against this repo's own per-run numbers, and the specific findings that would reverse the decision.

- **[docs/NAMING.md](docs/NAMING.md)** / **[docs/TERMINOLOGY.md](docs/TERMINOLOGY.md)** — Package naming convention, and the deliberate "voice" vs. "style" distinction.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 Mike Hammett.

Much of this code was written with AI assistance (Claude Code). The commits
that were carry a `Co-Authored-By` trailer. Mike Hammett directs, reviews and
takes responsibility for it, and licenses it under the MIT License above.

Dependencies keep their own licenses. Data copied from litellm carries its
notice in
`packages/ci-core/src/ci_core/configs/litellm_pending_models.NOTICE.md`.
