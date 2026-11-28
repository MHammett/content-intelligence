# Close-out notes: handing an article between Code and the drafting chat

An article drafted in a claude.ai project and reviewed by this pipeline changes
hands more than once before it publishes. The Code session says where the piece
stands, and the drafting side sends back what it holds that Code does not. Each
hand-off is a **close-out note**, written from
[`close_out.md`](../packages/ci-article-review/src/ci_article_review/handoff_templates/close_out.md)
(Template D). One template serves both directions; its `Direction:` line says
which. "The author" below means the person who publishes.

Nothing in this repo parses a close-out note. Template A (the draft submission,
with `metadata_only.md` as its two-file form) and Template C (publication) are
read by `handoff_parser.py`; D is read only by a model on the other side. Its
shape is held by convention, which makes the drafting side's own copy of it (see
[The drafting project's copy](#the-drafting-projects-copy)) the thing to keep
in step.

Google Drive is no longer used for articles (retired 2026-11-28). Notes live in
the private GitHub document repository
([GITHUB-DOCUMENTS.md](GITHUB-DOCUMENTS.md)). Older notes may still say `Drive
folder:`; that label is kept in the template for now and holds a repository path.

## Where the notes live

In the document repository, in the article's folder `articles/<slug>/`, committed
to the **open round's branch** (`round/<slug>/rN`) under **fixed names**, beside
the draft and the pipeline's review:

```
articles/<slug>/close-out-to-chat.md    the latest note to the drafting chat (written by a Code session)
articles/<slug>/close-out-to-code.md    the latest note to a Code session (written by the chat)
```

There is one file per direction. A newer note **replaces the older one in place**;
the older versions are in git, so `git log -- articles/<slug>/close-out-to-chat.md`
is the sequence of notes, and the round (`rN`) and the run a note takes into account
are in the commit message and the note's `Round:` line, not in the file name. The
committed file is the record. Pasting it into the other session is transport: a
paste can be cut off, and a summary of it is not the note, because an
all-or-nothing edit needs the literal text. The branch reaches `main` when the
round's pull request is merged, so `main` holds the notes of the last accepted
round. In a note, `Drive folder:` holds `<owner>/<repo>:<path>` and `Drive folder
id:` the commit SHA the note was written against. `ci-docs ls <slug>` shows the
article's rounds and the files of the open round's branch, each with its last
commit.

`r<N>` in a note is the last pipeline run it takes into account: the
`run_number` of `pipeline/run.json` and the marker of the pull request review.

## Check the names first

An article has two names that are meant to be one string: the article folder
`articles/<slug>/` and the pipeline's history key. The pipeline files its runs
under `pipeline_history/<key>/`, and the delta baseline, the reproducibility
context and the phrasing-habit counts all hang on that key (`_history_key` in
`pipeline.py`). The first article to go through this process had two different
names, and both sides found out only at the end: the folder had been created
under the drafting side's early slug, and the pipeline's first two runs, made
with no `History key:`, had filed themselves under the 60-character slug of the
title.

So `Names match:` is the first thing a note records, and the comparison is made
at the first run, not at close-out:

1. **Before the first run.** The slug is confirmed with the author and goes into
   the metadata's `History key:` line. The run's handoff-gap report flags a
   missing line. Then nothing needs reconciling.
2. **After the first run.** Read the directory name from disk (`ls
   pipeline_history/`) and compare it with the article folder name. Read it from
   disk, not from the metadata: the pipeline normalizes a `History key:`
   (`history._slug`: lowercase, punctuation dropped, cut to 60 characters, and
   fewer than 8 letters or digits files under `untitled/`), so the line and the
   directory can differ. A run with no `History key:` names the directory it used
   (`filed itself under the title (...)` in its handoff-gap report).
3. **If they differ, record a decision.** The pipeline directory is the fixed
   point, because history cannot be split, so the choice is about the article
   folder and it is the author's. Rename it, or leave it and carry the mismatch,
   the reason and who decided in `Names match:` on every note. "Not yet decided"
   is not a value; it is the first item under DECISIONS.

Every file added to a wrong-named folder, and every note that cites its name,
makes the rename dearer. That is why this is a step at the first run.

## Writing a note

- Read the current note at its fixed path (on the round's branch, and on `main`)
  before writing: yours replaces it, and `Supersedes:` names the **commit** of the
  note it replaces (`list_commits` with `path` gives it, or `git log -1 --format=%h
  -- <path>`). The first close-out came out twice, about 16 minutes apart, and
  neither note mentions the other.
- Copy the identity block forward from the last note and re-derive only what may
  have changed.
- The configured repository (`github_documents.repo`) is Code's standing
  permission, limited to committing one file to the open round's branch: Code runs
  `ci-docs put <slug> close-out-to-chat.md`, which commits the file under that
  fixed name (the local file's own name is the name it gets), refuses any other
  name, `review.md` and anything under `pipeline/`, never writes to `main`, and
  replaces an existing note only if it is still the version `put` read. It then
  announces the note with a comment on the round's pull request, a link to the
  note at its commit, which is how the chat learns there is one. `put` is Code's
  only route to that repository: Code does not edit it any other way. The
  repository's own `AGENTS.md` (written by `ci-docs init`) tells the chat the same
  steps for its side: commit to the branch with `close-out: <slug> rN to-code`,
  then announce with a pull request comment.
- The rules for each section are in the template's bracketed notes. They are the
  ones the drafting side needs at the moment of writing, so they live there and
  not here.

## Receiving a note

1. **Get the file, not the paste.** Read the note's file from the round's branch
   (`ci-docs ls <slug>` lists it; the connector's `get_file_contents` or `git
   show <ref>:<path>` returns its bytes). Do not work from a rendering of it: a
   renderer can turn `## Heading` into `\#\# Heading`, add trailing spaces, or
   collapse `FIND:    - text` to `FIND: - text`, and a FIND copied from that can
   fail to match a draft that contains it.
2. **Check the note against what you hold.** The `Contains:` counts match what you
   see (if not, the paste was cut off), `Draft revision:` names the file you
   have, and `History key:` matches `pipeline_history/`.
3. **Apply EDITS TO APPLY all-or-nothing.** Count each FIND in its `In:` file.
   Every count must equal its `Occurrences:` line; if any does not, apply none,
   and report which failed with the nearest text you can find. Do not fuzzy-match
   and do not apply a REPLACE in spirit. Typography (curly quotes, dashes,
   non-breaking hyphens) is the usual cause. No `{{TOKEN}}` may remain afterwards.
4. **Everything else.** Apply or decline each OPTIONAL edit and say which. Answer
   each question, or say you cannot. Relay each decision to the author with its
   recommendation and apply nothing. Run the checks you own. Leave locked things
   alone; dispute with evidence instead.
5. **Reconcile the metadata.** An edit's `Metadata effect:` names the KNOWN GAPS
   or UNCERTAIN SECTIONS entries it closes or opens. Update them in the same
   pass, because a stale entry is re-flagged on every later run.
6. **Record an outcome for every id**, in the reply to the author and under
   `Outcomes of the previous note:` on the next note.

## Why one template, not two

The first close-out produced two notes on the same ground, framed differently,
and nothing in either says which one counts. Two templates, one per direction,
would keep that ambiguity on the sending side ("which is this?") and double what
the drafting project's copy has to track. The receiver's job is the
same either way: apply exact edits all-or-nothing, route decisions to the author,
honour the locks. So the sections are the same both ways and only their weight
differs; the template's header comment says which lean where.

## Where the sections came from

"The precedent" is the 2026-09-27 pair, `close-out-instructions-2026-09-27.md` and
`sync-back-from-drafting-chat-2026-09-27.md`, and the Code-side sync note that
prompted them.

| Section | Kept from the precedent | Added, and why |
|---|---|---|
| Identity block | the notes' opening lines; the history-key correction | `Names match` (found only at the end); `Supersedes` and `In reply to` (two notes, one ground); `Contains` (the close-out counts four open items and three answered without saying which, and pastes get cut off) |
| WHERE THE ARTICLE IS | "where the article actually is", and working from the files, not memory | `Outcomes of the previous note`, an outcome per id |
| LOCKED | locks with their reasons; "do not change"; accepting the other side's locks | `Locks received`; the reason is required |
| EDITS TO APPLY | FIND and REPLACE | `Occurrences`, `In`, and FIND covering the whole unit. One of the precedent's four edits was verbatim; the rest quoted an opening, a tail fragment, or nothing |
| OPTIONAL EDITS | two optional items, each resting on a stated assumption | a fixed shape (`Not established`, `If it holds`, `If it fails`); the hedge must reach the REPLACE text |
| QUESTIONS | open items only the other side could answer | split from decisions; the exact current text is quoted |
| DECISIONS | "decisions that are not mine": a recommendation and reasons | `If nobody decides`; a recommendation, or none and why |
| BEFORE PUBLISHING | the re-check for a dated claim, the archive check, a redaction note | an owner, `Gates`, `As of`, `Could not check` (stated in the first note, missing from the second) |
| INPUTS | title and meta description candidates | Template C's labels; lengths |

A check is good for the day it ran. Where a date in the article moves to a later
day, the check is re-run that day and whoever moves the date owns it; an earlier
check by either side is dated corroboration. This is a default the template
states, and a note can override it.

## The drafting project's copy

The drafting project does not read this repo, so it works from a copy of
`close_out.md` and of the rules for naming the note. **`ci-docs init` renders
that copy.** It commits `close_out.md` into the document repository's `templates/`
folder, and the two fixed file names, the `close-out: <slug> rN to-code` commit
message and the announce-by-comment step into the repository's `AGENTS.md`, from
sources kept here
([docs/GITHUB-DOCUMENTS.md](GITHUB-DOCUMENTS.md#bootstrapping-the-repository-ci-docs-init)).
A change to a header or a label in `close_out.md` therefore
reaches the drafting side by merging it here and re-running `ci-docs init`; a copy
someone edited in the document repository is left alone and listed, and
`--overwrite-edited` replaces it. The template's header comment says so.

The old hand-kept copy in Drive (`mikehammett-project-instructions.md`) is
retired. Do not update it; put drafting-chat rules in
`document_repo/AGENTS.md.tmpl` and re-run `ci-docs init`.

## Not built

- A tool that applies a note's edits. The format parses simply (a fenced `FIND`
  and `REPLACE` per edit, an `Occurrences` count), but no code reads it yet.
- A check of a note's shape: `Contains:` counts, ids that resolve, `Names match:`
  not blank.
- `ci-setup` does not copy `close_out.md` into a working directory
  (`_WORKING_TEMPLATES` in `setup.py`). Whether other users want it is undecided.
- `DRAFT_HEADERS` in `handoff_parser.py` has the same out-of-repo consumer and
  carries no comment saying so.
- Renaming the `Drive folder:` and `Drive folder id:` labels in the template, which
  would need the document repository's copy and any parser of them changed together.
