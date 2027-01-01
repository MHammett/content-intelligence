#!/usr/bin/env python3
"""
Article Review Pipeline — orchestration engine.

Usage:
  python pipeline.py --draft path/to/handoff.md --publication your_publication_name
  python pipeline.py --publish path/to/publication_handoff.md --publication your_publication_name [--publish-live]
"""

import sys

# Reconfigure stdout/stderr to UTF-8 on Windows (default cp1252 breaks on non-ASCII report content)
from ci_core.console import force_utf8_stdio

force_utf8_stdio()

# Version guard — must run before any other imports
if sys.version_info < (3, 10):
    print(f"ERROR: Python 3.10 or higher is required. You are running {sys.version}.")
    print("Download the latest Python at https://www.python.org/downloads/")
    sys.exit(1)

# Dependency check — catch missing pip packages before any work starts
_REQUIRED_PACKAGES = {
    "requests": "requests",
    "yaml": "pyyaml",
    "dotenv": "python-dotenv",
}
_missing = []
for _import_name, _pkg_name in _REQUIRED_PACKAGES.items():
    try:
        __import__(_import_name)
    except ImportError:
        _missing.append(_pkg_name)
if _missing:
    print("ERROR: Required packages are not installed. Run:")
    print(f"  pip install {' '.join(_missing)}")
    print("Or install all dependencies at once:")
    print("  pip install -r requirements.txt")
    sys.exit(1)

import argparse
import logging
import re
import threading
import time

import requests
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .config_loader import (
    apply_api_key_overrides,
    apply_wordpress_overrides,
    load_user_config,
    load_publication_config,
    merge_configs,
    normalize_github_documents,
    parse_api_key_overrides,
    preset_names,
    retired_preset_names,
    validate_publication_name,
)
from .handoff_parser import (
    parse_draft_submission,
    describe_unread_label,
    parse_publication_handoff,
    build_handoff_from_raw_text,
    build_handoff_from_raw_draft_and_metadata,
)
from . import history as hist
from .history_analytics import resolve_history_root
from . import checkout_freshness
from . import consolidation
from . import archive_notify
from . import claim_status
from . import handoff_gaps
from . import reproducibility
from ci_core import redact
from ci_core.config_helpers import has_credentials, normalize_model_configs
from ci_core import llm
from . import schemas
from .prompt_date import dated
from ci_core.concurrency import (
    run_all_bounded,
    exit_without_waiting_for_foreign_threads,
    run_all_with_timeout,
)
from ci_core.http import (
    close_page_store,
    impersonation_available,
    open_page_store,
    page_store_stats,
)
from ci_core.llm.model_registry import check_model_currency
from ci_core.llm import output_tokens
from ci_core.llm import timeout_model
from . import live_model_check
from .analysis import readability as readability_analysis
from .analysis import seo as seo_analysis
from .analysis import seo_content
from .analysis import seo_suggest
from ci_core.llm import cost as cost_analysis
from .analysis.webpage import build_handoff_from_url
from . import fact_check_scope
from .adapters.citation import archive_warnings, draft_citations
from .adapters.citation import archive_deferral
from .adapters.citation import archive_jobs
from .adapters.citation import archive_queue
from .adapters.citation.resolver import _archive_target
from .adapters.citation import wayback
from .adapters.cms import citation_pairs
from . import ensemble_capture
from .passage_match import same_passage
from .adapters.citation.disposition import DISPOSITIONS
from .adapters.citation.disposition import disposition as citation_disposition

log = logging.getLogger("pipeline")

HISTORY_ROOT = "pipeline_history"
#: The page store's file under the history root (see ``ci_core.http``).
PAGE_STORE_FILENAME = "page_store.sqlite"


def _history_root():
    """Where this run reads and writes history: ``$CI_HISTORY_ROOT``, else ``HISTORY_ROOT``.

    Every reader and writer in this module goes through here, not through the
    constant, so one variable moves the daily log, the saved runs, the
    ``_replay/`` tree and the archive lookups together. ``HISTORY_ROOT`` stays the
    default (and what the tests patch); see ``history_analytics.resolve_history_root``.
    """
    return resolve_history_root(HISTORY_ROOT)


# Module-level prompt cache — files are read once per process lifetime.
_PROMPT_CACHE: dict[str, str] = {}


# ---------------------------------------------------------------------------
# Ensemble assignment system
# ---------------------------------------------------------------------------

#: Maps domain names to their prompt file.
_DOMAIN_PROMPTS: dict[str, str] = {
    "fact_check": "fact_check.txt",
    "voice_style": "ai_speak.txt",
    "completeness": "completeness.txt",
    "argument_integrity": "argument_integrity.txt",
    "red_team": "red_team.txt",
    "expansion": "expansion.txt",
}

#: Appended to a domain's own prompt for a continuation call: the follow-up a
#: pass cut off at its output ceiling gets for the buckets it never delivered
#: (``_continue_truncated_passes``). Not a domain, so not in the table above.
_CONTINUATION_PROMPT = "continuation.txt"

#: The one domain that proposes material instead of judging it.
#:
#: Kept out of the default ensemble and gated behind ``--expand``. The review
#: loop runs on every revision; an additions pass on revision six is an
#: invitation to reopen a draft that should be closing. It is also the only
#: domain whose findings are not defects, which is why consolidation unions its
#: output instead of scoring it for consensus.
_EXPANSION_DOMAIN = "expansion"

#: The per-bucket ceiling the expansion prompt states, substituted into it as
#: ``{max_per_bucket}`` so the number the models are told and the number the
#: report measures them against cannot drift apart.
#:
#: Three, because the first two live runs returned 34 and 25 candidates for a
#: ~1,000-word draft against a prompt that only said "do not pad". An unbounded
#: instruction to be selective is not an instruction. Nothing truncates the
#: response — going over is reported, not silently trimmed, for the same reason
#: a dead URL is reported rather than dropped.
_EXPANSION_MAX_PER_BUCKET = 3

#: Providers that already search without a ``web_search`` entry, for two
#: different reasons — so telling either of them to add one would be telling the
#: author to fix something that is not broken.
#:
#: perplexity: the sonar line searches on every call, by design.
#: gemini:     ``ci_core.llm.client`` attaches ``tools=[{"googleSearch": {}}]``
#:             to *every* gemini call unconditionally, whatever the config says.
_SEARCH_ALWAYS_ON_PROVIDERS = frozenset({"perplexity", "gemini"})

#: Providers where a ``web_search`` entry actually changes the request. Mirrors
#: the two places in ``ci_core.llm.client`` that read the flag: the
#: ``_WEB_SEARCH_PROVIDERS`` set (grok, claude) and the OpenAI Responses path.
#: Anything outside this set ignores ``web_search`` entirely, so recommending it
#: would be advice that silently does nothing.
_WEB_SEARCH_HONOURING_PROVIDERS = frozenset({"openai", "grok", "claude"})


#: Providers this pipeline can call — the six the shared LLM layer routes.
_PROVIDERS: tuple[str, ...] = llm.PROVIDERS

#: Which models run which domains at each thoroughness level.
#: Models are listed in preference order; unconfigured ones are skipped.
_THOROUGHNESS_PRESETS: dict[str, dict[str, list[str]]] = {
    "standard": {
        # One primary model per domain — current baseline behavior.
        "fact_check": ["gemini"],
        "voice_style": ["openai"],
        "completeness": ["openai"],
        "argument_integrity": ["mistral", "claude"],
        "red_team": ["mistral", "grok"],
        # Opt-in (--expand). Search-grounded first: the bucket that carries
        # most of the value is `sources`, and a model that cannot fetch is
        # guessing at URLs.
        "expansion": ["perplexity"],
    },
    "thorough": {
        # Two to three well-suited models per domain.
        # fact_check limited to search-grounded models for quality.
        "fact_check": ["gemini", "perplexity"],
        "voice_style": ["openai", "claude"],
        "completeness": ["openai", "mistral"],
        "argument_integrity": ["mistral", "claude", "openai"],
        "red_team": ["mistral", "grok", "claude"],
        # grok is deliberately absent, on evidence rather than taste. It
        # already runs red_team at this level, so adding expansion doubled its
        # concurrent calls against the provider with the tightest timeout
        # budget of the six (180s at ~6.7k chars, against openai's 945s). It
        # then failed *both* domains on two consecutive live runs — stream
        # stalled before the first chunk, ~280s and ~456s — recovering neither,
        # and contributed nothing while adding minutes of wall time. It stays
        # in the `maximum` list, where the run has already opted into that.
        "expansion": ["perplexity", "gemini"],
    },
    "maximum": {
        # Every configured model runs every domain.
        # Domain-specific weights in consolidation sort the signal from the noise.
        "fact_check": ["gemini", "perplexity", "openai", "mistral", "grok", "claude"],
        "voice_style": ["gemini", "perplexity", "openai", "mistral", "grok", "claude"],
        "completeness": ["gemini", "perplexity", "openai", "mistral", "grok", "claude"],
        "argument_integrity": [
            "gemini",
            "perplexity",
            "openai",
            "mistral",
            "grok",
            "claude",
        ],
        "red_team": ["gemini", "perplexity", "openai", "mistral", "grok", "claude"],
        "expansion": [
            "perplexity",
            "gemini",
            "grok",
            "openai",
            "mistral",
            "claude",
        ],
    },
}


def _warn_on_ungrounded_expansion(assignments, model_configs):
    """Warn when a model proposes sources for a domain it cannot search.

    Asked for sources with no search, a model can only recall URLs from
    training, and a recalled URL is a plausible string rather than a page. The
    verification layers catch them, so nothing false reaches the author, but
    every one costs a fetch and arrives with no usable source attached.

    **Scoped to the providers the flag reaches**, which is narrower than it
    looks and was got wrong here once. The first version of this warning told
    the author to add ``web_search: [fact_check, expansion]`` under
    ``models.gemini`` after four live runs in which gemini produced nearly every
    dead URL. That advice does nothing: gemini is not in
    ``_WEB_SEARCH_PROVIDERS``, its grounding is attached unconditionally in the
    LLM layer, and it was already searching on expansion. The dead URLs have
    some other cause — plausibly that grounded gemini returns its citations as
    ``grounding-api-redirect`` wrappers and writes prose URLs from recall
    anyway — and a warning pointing at a config key that is never read would
    have sent the author to fix the wrong thing.

    Warned rather than corrected where it does apply: search bills per search,
    which is the author's call.
    """
    for model_name, domain in assignments:
        if domain != _EXPANSION_DOMAIN:
            continue
        if model_name in _SEARCH_ALWAYS_ON_PROVIDERS:
            continue
        if model_name not in _WEB_SEARCH_HONOURING_PROVIDERS:
            continue
        cfg = model_configs.get(model_name)
        cfg = cfg if isinstance(cfg, dict) else {}
        if _web_search_enabled(cfg.get("web_search"), _EXPANSION_DOMAIN):
            continue
        log.warning(
            "%s is assigned 'expansion' with no live search for that domain, so "
            "it will propose sources from training recall — which produces "
            "plausible URLs that do not exist. Add it under models.%s in "
            "user.yaml:\n"
            "    web_search: [fact_check, expansion]\n"
            "Search bills per search, so this is left as your call. Every URL is "
            "checked either way and a dead one is reported, not hidden.",
            model_name,
            model_name,
        )


#: How many models a domain needs before backfill stops topping it up.
#:
#: Two, because that is what corroboration costs: one model flagging a passage
#: is a finding, two is agreement, and consolidation's ``consensus_min_models``
#: (also 2) will not promote anything to Section 1 below it. Topping a domain
#: up past this buys a third voter for a passage that already had a second —
#: measured 2026-09-05 as +30% cost at `thorough` with one key missing, for
#: zero change in how many domains were left uncorroborated. Restoring the
#: preset's full width is the more faithful reading of the preset and the more
#: expensive one; this is the cheaper reading of the same intent.
_BACKFILL_TARGET_MODELS = 2


def _preset_domains(thoroughness: str) -> list[str]:
    """The built-in domains a thoroughness preset asks for, in preset order.

    The expected set of domains has to come from the preset, not from what the
    run produced. A domain whose every model was excluded is never assigned, so
    it never reaches ``raw_results`` and has no result key that could be found
    empty — which makes the domain that lost *everything* the one case a
    results-derived set cannot see. ``docs/CONFIGURATION.md`` documents the
    shape under "Drafting model": at ``standard`` thoroughness ``voice_style``
    is a single model, and drafting with that model empties the domain.
    """
    preset = _THOROUGHNESS_PRESETS.get(thoroughness, _THOROUGHNESS_PRESETS["standard"])
    # expansion is excluded, and not merely because it is opt-in. This function
    # answers "which domains did this run owe the draft a review of", and feeds
    # the substitution pass and the never-attempted report through
    # _domains_with_nothing_usable. expansion reviews nothing — it proposes
    # material — so a run that did not ask for it owes no coverage, and a run
    # that did should not have a *substitute* bought for it: the point of the
    # flag is that the author chose the spend. Its own two warnings
    # (_warn_on_ungrounded_expansion, and the "--expand scheduled nothing" case)
    # cover the empty outcome.
    return [d for d in preset if d != _EXPANSION_DOMAIN]


def _model_has_credentials(model_name: str, api_keys: dict, model_cfg: dict) -> bool:
    """Return True if the model has credentials to run."""
    api_key = (api_keys.get(model_name) or {}).get("api_key")
    return has_credentials(model_name, api_key, model_cfg)


#: Domains the drafting model is not allowed to review.
#:
#: voice_style runs ai_speak.txt, which is a list of AI tells — hedging,
#: throat-clearing, vague significance gesturing, the problem→cause→solution
#: skeleton. Asking the model that wrote the draft to find those is asking it
#: to notice its own defaults, and it under-reports them.
#:
#: Deliberately just this one, and as of 2026-09-05 measured rather than
#: argued. The re-examination was prompted by the citation re-ask (407b82b),
#: where every provider asked to reconsider its own refuted assertion defended
#: it or over-corrected. That result does not transfer here: _build_user_prompt
#: never passes ``drafted_with`` to anyone, so a reviewer is never told who
#: wrote the draft. The re-ask measured defensiveness about a claim explicitly
#: attributed to the model; this asks whether a model shares the blind spot
#: that produced prose it is not told is its own. Different mechanism, so it
#: needed its own evidence.
#:
#: The three dc-environment runs of 2026-06-22 predate this exclusion, so
#: claude — which drafts every article here (pipeline.drafting_model) — ran all
#: five domains on its own draft beside the five other models: same text, same
#: run, same prompt. Flags emitted, as a ratio to the median of the peers that
#: ran that domain in that run:
#:
#:     voice_style          0.57  0.44  0.50    below parity in all three
#:     argument_integrity      -  1.67  0.80    at or above parity
#:     completeness         0.89  1.75  0.83    at or above parity
#:     red_team             3.00  3.00  3.00    well above parity
#:
#: voice_style is the only domain where the drafter trails, and it trails by
#: about half. In both runs where claude ran both domains, its voice ratio sits
#: below its argument ratio. The cheap explanations do not hold: claude spent
#: ~7,500 completion tokens on voice_style, more than gemini, grok, perplexity
#: or openai spent, and was never truncated, so it is not being terse; its
#: voice flags average 629 characters against a 410-818 peer range, so it is
#: not folding many observations into few; and voice_style and
#: argument_integrity share one schema and one code path
#: (_build_flags_section), so it is not a counting artifact.
#:
#: So the narrow scope stands on evidence now. argument_integrity is not
#: compromised — the drafter is one of its stronger contributors — and cutting
#: it would drop an above-parity reviewer to fix something that does not show
#: up in the data.
#:
#: If widening is ever reconsidered, the coverage cost is known: simulated over
#: every preset × drafter pair, adding argument_integrity leaves that domain
#: unassigned in exactly one configuration — economy with a mistral drafter,
#: since economy disables claude and grok and leaves mistral alone on it. The
#: current list has the same shape already: an openai drafter leaves
#: voice_style unassigned at economy and standard. Neither is a blank section
#: any more. _warn_on_domains_left_unreviewed names the domain, and since
#: 03382fc _domains_with_nothing_usable takes the preset's domain set as what
#: the run should have covered, so a never-assigned domain is visible to the
#: substitution pass and buys one call from a provider that is not the drafter.
#: The cost of widening at a cheap preset is that substitute call, not an
#: empty section.
#:
#: Substitution does not reach every run, though: it is skipped on a replay,
#: skipped when substitute_failed_domains is false, finds nothing when no other
#: configured model can take the domain, and stops after one substitute that
#: also fails. There the section really is empty, so _domains_never_attempted
#: names it in the report — a header block and a note above the section — and
#: the worst case of widening is a labelled empty section rather than one that
#: reads as a clean result.
#:
#: Caveat, so the next reader weighs this correctly: every draft in
#: pipeline_history/ was written by claude, so the peer panel is the control
#: and there is no true cross-review arm. This shows the drafter is
#: domain-specifically low on voice_style against five models reading the same
#: text; it cannot separate that from claude simply being weaker at the voice
#: task. The decision is the same either way. n = 3 runs on one draft — the
#: direction is unanimous, but a second article would strengthen it.
#:
#: expansion (added 2026-09-05) is excluded on a different basis, and a weaker
#: one, which is worth stating plainly next to the measured case above. The
#: argument is a priori: the drafting model already searched this space, so the
#: sources and topics it would propose now are the ones it considered and
#: dropped while writing, and the value seen from this pass has come from
#: handing the article to a model that was not in the room.
#:
#: No measurement backs that, and the table above arguably cuts against it —
#: the drafter sits at or above parity on completeness (0.89, 1.75, 0.83),
#: which is the closest domain in kind. The distinction claimed is that
#: completeness judges the draft in front of it while expansion asks what to go
#: and find, and it is the *search* that was already done. That is a claim
#: about mechanism, not evidence.
#:
#: Cheap to hold and cheap to reverse: expansion is opt-in, so this costs a run
#: that does not ask for it nothing, and both _warn_on_ungrounded_expansion and
#: the "--expand scheduled nothing" warning name the consequence when it empties
#: the domain. To settle it: run --expand at `maximum` on a claude-drafted
#: article with claude restored here, and compare its proposals against the
#: peers' for overlap with what the draft already cites.
_DRAFTER_EXCLUDED_DOMAINS: tuple[str, ...] = ("voice_style", "expansion")


def _history_key(handoff: dict) -> str:
    """Return the key naming this article's history directory.

    The directory is normally slugged from the title, which makes the title the
    de-facto primary key for an article's history. That breaks the moment the
    title is revised: "…They Have Eight of Them." became "…Ten of Them." and
    then "…Twelve of Them.", and one article ended up spread over three
    directories. Nothing errors — the runs simply stop finding each other, so
    delta comparison loses its baseline and voice_pattern_report counts one
    article as three distinct ones when deciding whether a phrasing habit
    recurs across the body of work.

    ``History key:`` in the handoff pins the directory to something the author
    controls and can keep stable while the title moves. Absent, the title is
    used exactly as before.
    """
    return (handoff.get("history_key") or "").strip() or handoff.get("title", "")


def _declared_drafter(handoff: dict, pipeline_cfg: dict) -> str:
    """The drafting model as declared, verbatim, or "" if undeclared.

    Split out from :func:`_drafting_model` because the two callers need
    different things from the same declaration. Excluding a self-review needs a
    provider this pipeline can match against, so an unrecognised name has to
    become None there. Reporting provenance needs the string the author
    actually wrote, including one that matches no provider -- "drafted with
    gpt-4o" is still worth printing, and silently reporting it as "undeclared"
    would be a lie about what the handoff said.
    """
    return (handoff.get("drafted_with") or "").strip() or (
        pipeline_cfg.get("drafting_model") or ""
    ).strip()


def _drafting_model(handoff: dict, pipeline_cfg: dict) -> str | None:
    """Return the model that drafted the article, or None if undeclared.

    Two sources, because they answer different questions. ``pipeline.
    drafting_model`` in user.yaml is the default for someone who always drafts
    the same way; a ``Drafted with:`` line in the handoff states it for one
    article and wins when both are present, since the drafting tool can change
    between pieces while the config does not.

    An unrecognised name is a no-op with a warning rather than an error: the
    cost of a typo here is a review pass that should have been dropped, and
    failing the whole run over it would be worse.
    """
    declared = _declared_drafter(handoff, pipeline_cfg)
    if not declared:
        return None

    name = declared.lower()
    if name not in _PROVIDERS:
        log.warning(
            "Declared drafting model %r is not one of %s — no review pass will "
            "be excluded. Check 'Drafted with:' in the handoff, or "
            "pipeline.drafting_model in user.yaml.",
            declared,
            ", ".join(sorted(_PROVIDERS)),
        )
        return None
    return name


def _drafter_is_excluded(model_name: str, domain: str, drafting_model: str | None):
    """True when this pair is the drafting model judging its own prose."""
    return (
        drafting_model is not None
        and model_name == drafting_model
        and domain in _DRAFTER_EXCLUDED_DOMAINS
    )


def _warn_on_domains_left_unreviewed(
    assignments, drafting_model: str | None, requested_domains=None
) -> None:
    """Warn when excluding the drafter leaves a domain with no reviewer at all.

    At ``maximum`` thoroughness every model runs every domain, so this cannot
    happen. At ``standard`` it can: voice_style is one model, and if that model
    drafted the article the domain empties.

    The earliest of three signals, and the only one that fires before any money
    is spent — it runs at assignment time, so a misconfiguration is visible
    while the run can still be stopped. ``_substitute_for_empty_domains`` then
    repairs the domain if another provider can take it, and
    ``_domains_never_attempted`` puts it in the report if nothing did. A log
    line alone was not enough: the report is what gets read, and there an empty
    voice section is otherwise indistinguishable from nobody finding anything.
    """
    if drafting_model is None:
        return
    covered = {domain for _, domain in assignments}
    for domain in _DRAFTER_EXCLUDED_DOMAINS:
        # A domain this run never asked for is not "left unreviewed" — expansion
        # is absent from every run that did not pass --expand, and warning that
        # nobody reviewed it would be noise on the common path.
        if requested_domains is not None and domain not in requested_domains:
            continue
        if domain not in covered:
            log.warning(
                "No model is reviewing '%s': %s drafted this article and is "
                "excluded from it, and no other model was assigned. That "
                "section will be empty because it never ran, not because the "
                "draft is clean. Add another model to %s, or raise "
                "thoroughness.",
                domain,
                drafting_model,
                domain,
            )


def _model_blocked_reason(model_name: str, cfg: dict, api_keys: dict) -> str | None:
    """Return why a model can run no domain at all, or None if it can run.

    Model-level gates only. A ``prompts:`` override narrows which domains a
    model runs but never stops it running, so it is not checked here.
    """
    if not cfg.get("enabled", True):
        return "disabled in config (enabled: false)"
    if not _model_has_credentials(model_name, api_keys, cfg):
        return "no credentials configured"
    return None


def _prompt_override(cfg: dict) -> list[str] | None:
    """Return the domains a model's ``prompts:`` override limits it to.

    ``None`` means no override is set — the model runs whatever the preset
    asks of it. An empty list (``prompts:`` written with no value) means the
    override admits no domains at all.
    """
    if "prompts" not in cfg:
        return None
    return cfg["prompts"] or []


def _build_assignments(
    thoroughness: str,
    model_configs: dict,
    api_keys: dict,
    drafting_model: str | None = None,
    skips: list[str] | None = None,
    include_expansion: bool = False,
    backfill: bool = True,
    backfills: list[str] | None = None,
) -> list[tuple[str, str]]:
    """Return list of (model_name, domain) pairs to execute.

    ``model_configs`` accepts either form documented in user.example.yaml —
    simple (``openai: gpt-5.5``) or extended (a dict). The pipeline hands over
    configs already normalised by config_loader; normalising again here is what
    lets a direct call with a hand-written config behave the same way.

    Assignment logic:
    1. Start with the thoroughness preset.
    2. Skip models that are disabled (enabled: false).
    3. Skip models that have no credentials.
    4. Respect per-model prompt overrides (models.<name>.prompts:) — if set,
       that model only runs those domains regardless of the preset.
    5. Drop the drafting model from the domains it cannot judge.
    6. Deduplicate (model, domain) pairs.
    7. Backfill any domain left narrower than its own preset entry asked for,
       from the models that are still available (``backfill=False`` to skip).

    Pass a list as ``backfills`` to find out what step 7 added: one line per
    substituted-in (model, domain) pair, naming the preset entry it is standing
    in for.

    ``include_expansion`` gates the one opt-in domain. It is applied before
    everything else and overrides a per-model ``prompts:`` entry naming it,
    deliberately: the flag answers "should this run spend money proposing new
    material", which is a per-run question, and a config that could answer it
    permanently would put that spend back on every revision.

    Pass a list as ``skips`` to find out what steps 2-5 dropped: every model the
    preset (or an explicit ``prompts:`` entry) asked for but that contributes
    fewer calls than asked appends one line naming it, the reason, and the
    domains it did not run. Without that, an ensemble smaller than the preset
    implies looks identical to one the preset never asked for.
    """
    model_configs = normalize_model_configs(model_configs)
    preset = _THOROUGHNESS_PRESETS.get(thoroughness, _THOROUGHNESS_PRESETS["standard"])
    if not include_expansion:
        preset = {d: m for d, m in preset.items() if d != _EXPANSION_DOMAIN}
    assignments: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    # What each model was asked to run, in preset order — the denominator every
    # skip line below is measured against.
    requested: dict[str, list[str]] = {}
    for domain, model_list in preset.items():
        for model_name in model_list:
            requested.setdefault(model_name, []).append(domain)
    # An explicit prompts: entry can name domains the preset never asked this
    # model for; the second loop below assigns those, so they count as requested.
    for model_name, cfg in model_configs.items():
        for domain in _prompt_override(cfg) or []:
            if domain == _EXPANSION_DOMAIN and not include_expansion:
                continue
            if domain in _DOMAIN_PROMPTS and domain not in requested.get(
                model_name, []
            ):
                requested.setdefault(model_name, []).append(domain)

    # Model-level verdicts, resolved once per model rather than once per pair,
    # so the assignment loops and the skip report cannot disagree.
    blocked: dict[str, str] = {}
    for model_name in requested:
        reason = _model_blocked_reason(
            model_name, model_configs.get(model_name, {}), api_keys
        )
        if reason:
            blocked[model_name] = reason

    for domain, model_list in preset.items():
        for model_name in model_list:
            if model_name in blocked:
                continue
            # Per-model prompt override: skip this domain if not in the list
            allowed = _prompt_override(model_configs.get(model_name, {}))
            if allowed is not None and domain not in allowed:
                continue
            if _drafter_is_excluded(model_name, domain, drafting_model):
                continue
            pair = (model_name, domain)
            if pair not in seen:
                seen.add(pair)
                assignments.append(pair)

    # Handle explicit per-model prompts for models not covered by the preset
    # (e.g. a model configured with prompts: [fact_check] that isn't in standard preset)
    for model_name, cfg in model_configs.items():
        if model_name in blocked:
            continue
        for domain in _prompt_override(cfg) or []:
            if domain == _EXPANSION_DOMAIN and not include_expansion:
                continue
            if _drafter_is_excluded(model_name, domain, drafting_model):
                continue
            pair = (model_name, domain)
            if pair not in seen and domain in _DOMAIN_PROMPTS:
                seen.add(pair)
                assignments.append(pair)

    # Backfill — restore the width the preset asked for, from the models that
    # are actually available.
    #
    # A disabled or uncredentialled model does not only remove itself; it can
    # take a domain's whole second opinion with it. At `economy` (grok and
    # claude both off) the `standard` map loses argument_integrity's second
    # model and red_team's second model, because both are mistral-paired — and
    # perplexity, which economy configures as a cheap grounded model, that map
    # never assigns anything at all. Five single-model domains and three
    # distinct models, with the cheapest available second opinion sitting idle.
    #
    # A domain is topped up only to _BACKFILL_TARGET_MODELS, and never past
    # what its own preset entry asked for, so a run with every model available
    # is untouched and a thick preset pays almost nothing for this.
    # Rebalancing the fixed lists instead would fix one arrangement of disabled
    # models; this fixes whichever arrangement a given run actually has.
    if backfill:
        for domain, model_list in preset.items():
            target = min(len(model_list), _BACKFILL_TARGET_MODELS)
            short = target - len([m for m, d in assignments if d == domain])
            for _ in range(short):
                # Recomputed per pick: the previous pick changes both who is
                # already on this domain and how loaded each candidate is.
                tried = {m for m, d in assignments if d == domain}
                load: dict[str, int] = {}
                for assigned_model, _assigned_domain in assignments:
                    load[assigned_model] = load.get(assigned_model, 0) + 1
                pool = _substitute_candidates(
                    domain, tried, model_configs, api_keys, drafting_model
                )
                if not pool:
                    break
                # Fewest domains already carried first, so the width bought here
                # is distinct-model coverage rather than a third and fourth
                # domain piled onto whichever model happens to sort first.
                #
                # Except on fact_check, where a search-grounded candidate comes
                # first whatever it already carries. Load used to decide there
                # too, with grounding only breaking ties, so the least-loaded
                # model won even when it could not search: measured 2026-09-28,
                # with perplexity unavailable at wide, balanced and thorough the
                # seat went to grok, which has no working search, while openai
                # sat configured `web_search: [fact_check]`. A fact_check voter
                # checking claims from training recall is the weakness the
                # grounded pair exists to avoid. With no grounded candidate
                # left, load decides as before.
                pool.sort(
                    key=lambda m: (
                        domain == "fact_check"
                        and not _is_grounded_for(m, domain, model_configs.get(m, {})),
                        load.get(m, 0),
                    )
                )
                chosen = pool[0]
                # Named before the pick is recorded, so the line says which of
                # the preset's own models is being stood in for.
                absent = [m for m in model_list if (m, domain) not in seen]
                seen.add((chosen, domain))
                assignments.append((chosen, domain))
                if backfills is not None:
                    backfills.append(
                        f"{chosen} → {domain} — the preset names "
                        f"{', '.join(model_list)} here; "
                        f"{', '.join(absent)} could not run"
                    )

    _warn_on_domains_left_unreviewed(assignments, drafting_model, set(preset))

    if skips is not None:
        for model_name, domains in requested.items():
            reason = blocked.get(model_name)
            if reason:
                skips.append(
                    f"{model_name} — {reason}; {len(domains)} domain(s) not run: "
                    + ", ".join(domains)
                )
                continue
            allowed = _prompt_override(model_configs.get(model_name, {}))
            by_override = [
                d for d in domains if allowed is not None and d not in allowed
            ]
            # Same precedence as the loops above, which apply the override
            # first: a domain it already dropped is not re-attributed here.
            by_drafter = [
                d
                for d in domains
                if d not in by_override
                and _drafter_is_excluded(model_name, d, drafting_model)
            ]
            groups = []
            if by_override:
                groups.append(
                    f"{', '.join(by_override)} "
                    f"(prompts: override limits it to {allowed})"
                )
            if by_drafter:
                groups.append(
                    f"{', '.join(by_drafter)} "
                    f"(drafted this article — it cannot judge its own prose)"
                )
            if groups:
                skips.append(
                    f"{model_name} — {len(by_override) + len(by_drafter)} "
                    "domain(s) not run: " + "; ".join(groups)
                )

    return assignments


def _build_custom_assignments(
    pub_config,
    model_configs,
    api_keys,
    skips: list[str] | None = None,
):
    """Return (assignments, prompts_by_domain) for publication-defined custom domains.

    Each entry in pub_config.custom_domains has:
      prompt:      inline prompt string  (one of these is required)
      prompt_file: path to a .txt file
      models:      list of model names to run for this domain
      weight:      ensemble weight (optional, default 1.0)

    ``model_configs`` accepts either form documented in user.example.yaml —
    simple (``openai: gpt-5.5``) or extended (a dict). The pipeline hands over
    configs already normalised by config_loader; normalising again here is what
    lets a direct call with a hand-written config behave the same way.

    Pass a list as ``skips`` to find out which of the models a custom domain
    named it did not get: every model held back by ``enabled: false`` or by
    missing credentials appends one line naming it, the reason, and the custom
    domains it did not run. Unknown model names and unresolvable prompts already
    warn for themselves; those two gates were the silent ones, so a domain
    configured for three models could come back with one and say nothing.

    Returns:
      assignments       — list of (model_name, domain_name) tuples
      prompts_by_domain — dict[domain_name, prompt_str]
    """
    custom_domains = pub_config.get("custom_domains") or {}
    model_configs = normalize_model_configs(model_configs)
    assignments = []
    prompts_by_domain = {}
    # model -> (reason, custom domains it was asked for but cannot run). The
    # reason is resolved where the drop happens, so the assignment loop and the
    # skip report below cannot drift apart, and domains accumulate across the
    # whole config so a model named by three of them is one line — the same
    # one-line-per-model shape _build_assignments reports.
    blocked: dict[str, tuple[str, list[str]]] = {}

    for domain_name, cfg in custom_domains.items():
        if not isinstance(cfg, dict):
            log.warning("custom_domains.%s must be a mapping — skipping", domain_name)
            continue

        # Resolve prompt text
        if cfg.get("prompt"):
            prompt_str = cfg["prompt"]
        elif cfg.get("prompt_file"):
            p = Path(cfg["prompt_file"])
            if not p.exists():
                log.warning(
                    "Custom domain %r: prompt_file %r not found — skipping",
                    domain_name,
                    str(p),
                )
                continue
            prompt_str = p.read_text(encoding="utf-8")
        else:
            log.warning(
                "Custom domain %r has no prompt or prompt_file — skipping", domain_name
            )
            continue

        prompts_by_domain[domain_name] = prompt_str

        for model_name in cfg.get("models") or []:
            if model_name not in _PROVIDERS:
                log.warning(
                    "Custom domain %r: unknown model %r — skipping",
                    domain_name,
                    model_name,
                )
                continue
            model_cfg = model_configs.get(model_name, {})
            reason = _model_blocked_reason(model_name, model_cfg, api_keys)
            if reason:
                dropped = blocked.setdefault(model_name, (reason, []))[1]
                if domain_name not in dropped:
                    dropped.append(domain_name)
                continue
            pair = (model_name, domain_name)
            if pair not in assignments:
                assignments.append(pair)

    if skips is not None:
        for model_name, (reason, dropped) in blocked.items():
            skips.append(
                f"{model_name} — {reason}; {len(dropped)} custom domain(s) "
                "not run: " + ", ".join(dropped)
            )

    return assignments, prompts_by_domain


# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------


def _load_prompt(name: str) -> str:
    if name not in _PROMPT_CACHE:
        # Prompts are packaged alongside this module, so resolve relative to the
        # package — not the current working directory (which broke when the code
        # moved into packages/ci-article-review and is invoked as a module).
        path = Path(__file__).parent / "prompts" / name
        if not path.exists():
            raise FileNotFoundError(f"Prompt file not found: {path}")
        _PROMPT_CACHE[name] = path.read_text(encoding="utf-8")
    return _PROMPT_CACHE[name]


def _render_prompt(template: str, **kwargs) -> str:
    for key, value in kwargs.items():
        template = template.replace(f"{{{key}}}", str(value) if value else "")
    return template


_CACHE_LAYOUT_SYSTEM = (
    "You are a meticulous editorial reviewer. The article and its context come "
    "first; your specific review task is stated at the end of this message. "
    "Follow that task exactly and return only the JSON it specifies."
)


def _cache_friendly_layout(system: str, user: str) -> tuple[str, str, str]:
    """Move the domain instruction after the draft so the prefix is shareable.

    Returns ``(system, user, cacheable_prefix)`` with the per-domain text
    relocated to the end of
    ``user``. The model still receives the entire domain prompt — only its
    position changes — and putting the task after a long document is a normal
    long-context arrangement rather than an exotic one.

    The shared prefix is ``_CACHE_LAYOUT_SYSTEM`` plus the article, which is
    byte-identical across all five domains of a run.
    """
    # The prefix is returned rather than left to be re-derived: whoever
    # marks the cache breakpoint has to split at exactly this point, and
    # two copies of that boundary would drift apart.
    separator = "=" * 60
    prefix = f"{user}\n\n{separator}\nYOUR REVIEW TASK\n{separator}\n"
    return _CACHE_LAYOUT_SYSTEM, prefix + system, prefix


def _web_search_enabled(setting, domain: str) -> bool:
    """Resolve a model's ``web_search`` setting for one domain.

    Accepts either shape:

    ``web_search: true``          — every domain searches (the original meaning,
                                    kept so existing configs are unaffected).
    ``web_search: [fact_check]``  — only the listed domains search.

    Anything else is falsy and disables search, so a typo fails closed rather
    than quietly billing a search on all five domains.
    """
    if isinstance(setting, str):
        # A bare string is almost certainly one domain name rather than a
        # truthy value; treating it as a one-element list is what the author
        # meant, and `bool("fact_check")` being True on every domain is not.
        return domain == setting
    if isinstance(setting, (list, tuple, set)):
        return domain in setting
    return bool(setting)


#: Most persistent prior findings to replay to the models, and how much of each
#: passage to quote. A cap because this rides on every one of the run's calls.
_PRIOR_FINDINGS_SHOWN = 8
_PRIOR_PASSAGE_CHARS = 160


def _build_review_context(pre_analysis: dict, prior_report: dict | None) -> str:
    """What the pipeline already measured, in a form the review models can use.

    Everything here was computed before the ensemble ran and then withheld from
    it. Link validation knows which cited sources are dead; readability has
    measured the prose; the prior run knows which passages were flagged and
    survived the author's revision. Six models were asked to review the draft
    while the process holding all three said nothing.

    The concrete cost of that: on the 2026-09-04 test draft the link checker
    reported a confirmed 404 and a timeout, then fact_check was asked to verify
    claims resting on those sources with no mention that one was gone. And a
    run 20 of an article opened as cold as run 1, so a passage flagged by four
    models three runs running looked new every time.

    Labelled as measurement rather than opinion, because it is: these are
    observations about the artefact, not another reviewer's findings, and a
    model that treats them as a verdict to agree with would be double-counting.
    """
    lines: list[str] = []

    broken = [r for r in (pre_analysis.get("links") or []) if not r.get("ok")]
    if broken:
        lines.append(
            f"- Link check: {len(broken)} of {len(pre_analysis['links'])} cited "
            f"URLs could not be read. A claim resting on one of these has no "
            f"working source behind it right now:"
        )
        for r in broken[:6]:
            why = r.get("status") or r.get("error") or "unreachable"
            lines.append(f"    {r.get('url', '')} — {why}")

    read = pre_analysis.get("readability") or {}
    if read:
        lines.append(
            f"- Readability (measured): {read.get('word_count')} words, "
            f"Flesch-Kincaid grade {read.get('flesch_kincaid_grade')} "
            f"({read.get('reading_level')}), average sentence "
            f"{read.get('avg_sentence_length')} words, longest paragraph "
            f"{read.get('longest_paragraph_words')} words."
        )

    if prior_report:
        prior = prior_report.get("section_1_consensus") or []
        run = prior_report.get("run_number")
        if prior:
            lines.append(
                f"- Prior run ({'run ' + str(run) if run else 'previous'}) "
                f"reached consensus on {len(prior)} passage(s). These were "
                f"raised before; judge the current draft on its own terms, but "
                f"say so if a flagged problem is still present:"
            )
            for entry in prior[:_PRIOR_FINDINGS_SHOWN]:
                passage = (entry.get("passage") or "")[:_PRIOR_PASSAGE_CHARS]
                models = len({m.split(":")[0] for m in entry.get("models") or []})
                lines.append(f'    "{passage}" — flagged by {models} model(s)')

    if not lines:
        return ""
    return (
        "PIPELINE OBSERVATIONS (measured by this pipeline before the review, "
        "not written by the author):\n" + "\n".join(lines) + "\n"
    )


def _build_user_prompt(draft: str, handoff: dict, review_context: str = "") -> str:
    parts = [f"ARTICLE TITLE: {handoff['title']}\n"]
    if handoff.get("target_audience"):
        parts.append(f"TARGET AUDIENCE: {handoff['target_audience']}\n")
    if handoff.get("primary_claim"):
        parts.append(f"PRIMARY CLAIM: {handoff['primary_claim']}\n")
    if handoff.get("pre_draft_analysis"):
        parts.append(f"PRE-DRAFT ANALYSIS:\n{handoff['pre_draft_analysis']}\n")
    if handoff.get("sources_cited"):
        parts.append(f"SOURCES ALREADY CITED:\n{handoff['sources_cited']}\n")
    if handoff.get("uncertain_sections"):
        parts.append(
            f"UNCERTAIN SECTIONS (author-flagged — focus scrutiny here):\n"
            f"{handoff['uncertain_sections']}\n"
        )
    if handoff.get("known_gaps"):
        parts.append(
            f"KNOWN GAPS (author is already aware of these — don't just restate "
            f"them, assess whether they're acceptable or need closing):\n"
            f"{handoff['known_gaps']}\n"
        )
    if handoff.get("additional_context"):
        parts.append(f"ADDITIONAL CONTEXT:\n{handoff['additional_context']}\n")
    if review_context:
        parts.append(review_context)
    parts.append(f"\nDRAFT:\n{draft}")
    return "\n".join(parts)


# Lives in consolidation now, which needs it to decide whether a verdict has an
# openable URL and cannot import from here (this module imports it).
_extract_source_url = consolidation.extract_source_url


#: Fact-check buckets fed into citation resolution, mapped to the item key that
#: may carry a source URL for that bucket.
#:
#: ``confirmed`` is here because those are the claims that ship *as written*.
#: Leaving it out meant the pipeline verified and archived the claims the author
#: was about to change, and did nothing for the ones about to be published —
#: which inverts the risk. ``primary_source_needed`` names its URL field
#: ``best_candidate_source``, not ``source``; reading the wrong key meant the one
#: bucket that exists to say "here is where to find the primary source" was the
#: one bucket whose candidate was never fetched.
_CITATION_CLAIM_BUCKETS = {
    "confirmed": "source",
    "outdated": "source",
    "contradicted": "source",
    "unverifiable": None,
    "primary_source_needed": "best_candidate_source",
    # Present so a claim classified out of scope but *not* excluded — a category
    # this publication does not honour on a model's say-so — is still resolved,
    # exactly as ``unverifiable`` is. The entries that ARE excluded are filtered
    # out before this loop; see ``_collect_citation_claims``.
    "out_of_scope": None,
}


_CLAIM_STOPWORDS = frozenset(
    "the a an of in to and is are was were that for on at by its with as from".split()
)

#: Token-overlap threshold above which two claims are treated as the same one.
#: Calibrated on the 2026-08-12 run (144 claims): 0.9 collapses 7 and every pair
#: it merges is a genuine restatement; 0.8 collapses 12 but starts reaching for
#: claims that differ in a material number. Set high deliberately — merging two
#: distinct claims silently drops one from verification, which is worse than
#: verifying a near-duplicate twice.
_CLAIM_SIMILARITY = 0.9


def _claim_key(claim: str) -> frozenset:
    """Content words of a claim, for identity comparison."""
    words = re.sub(r"[^a-z0-9 ]", " ", claim.lower()).split()
    return frozenset(w for w in words if w not in _CLAIM_STOPWORDS)


#: A parenthetical that carries a year: ``(2022-23)``, ``(January 2018)``.
_YEAR_PARENTHETICAL = re.compile(r"\((?=[^()]*\b(?:19|20)\d\d)[^()]*\)")


def _fold(text: str) -> str:
    """Case, whitespace, dash and quote variants folded, for containment tests."""
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text or "")
    return " ".join(text.casefold().split())


def _claim_for_verifier(claim: str, source: str, draft: str) -> str:
    """``claim`` without the date parentheticals the model copied from its own source label.

    The fact-check prompt asks for the draft's own words, and a model sometimes
    writes "Honda ServiceNews A21120A (2022-23) covers the Accord, Odyssey ..."
    instead of the draft's "[3] covers the Accord, Odyssey ...": the marker
    became the reference-list entry, and the entry's ``(2022-23)`` came with it.
    That is the bulletin's date range. The verifier read it as model years and
    refuted the claim against a page listing exactly the vehicles named: "does
    not include the 2022-23 Accord, Odyssey, Pilot ..." (2026-09-18 GPS run,
    issue #302).

    A parenthetical goes only when it is in the model's own ``source`` text and
    nowhere in the draft. Both halves matter. The first keeps a date the claim
    got from somewhere else; the second keeps one the author wrote, such as
    "IARC Monograph 98 (2010)", which is part of the assertion and which a
    "year in parentheses" rule alone would delete (measured: grok, 2026-09-09).
    """
    if not source:
        return claim
    folded_source, folded_draft = _fold(source), _fold(draft)
    stripped = claim
    for found in _YEAR_PARENTHETICAL.findall(claim):
        folded = _fold(found)
        if folded in folded_source and folded not in folded_draft:
            stripped = stripped.replace(found, "")
    if stripped == claim:
        return claim
    stripped = re.sub(r"\s+([,.;:])", r"\1", " ".join(stripped.split()))
    return stripped or claim


def _is_duplicate_claim(key: frozenset, seen_keys: list) -> bool:
    """True if ``key`` restates a claim already collected.

    Delegates to :func:`ci_article_review.passage_match.same_passage`, the one
    place that decides whether two quotations point at the same spot in the
    draft. ``key`` is already a set of content words (see :func:`_claim_key`),
    so the containment test runs on those rather than on raw tokens.

    The Jaccard-only test this replaces missed the dominant case. Every model is
    quoting one draft, so the usual duplicate is a nested quotation — a sentence
    and the paragraph around it — which scores near zero on Jaccard while being
    the same claim. Of the 45 claims collected on 2026-09-03, 36 pairs had a
    containment of 1.00 against another claim and every one cleared the 0.9
    threshold as "distinct", so the run put the same claim through citation
    resolution several times over.
    """
    if not key:
        return False
    return any(same_passage(key, other) for other in seen_keys)


def _record_fact_check_degradation(report: dict, results: dict) -> None:
    """Record that a failed fact-check pass left Sections 2 and 9 incomplete.

    A failed pass in one place quietly degrades another, and nothing in the
    output used to connect the two: the run summary said
    "perplexity:fact_check FAILED" in one place and "9 verified" in another,
    and the drop read as an unexplained regression rather than a known
    consequence.

    **The mechanism this describes is not the one it originally described.**
    Until citations resolved against the draft's own sources, a failed
    fact-check pass cost Section 9 its *grounded-search URLs* — that pass was
    their only supplier, and losing it took citation resolution from 48% to 22%
    in the 2026-08-12 run. Grounded URLs are gone; claims are now anchored to
    the draft's citation block, which no model pass supplies. What a failure
    costs now is the *claims themselves*: every claim only that pass would have
    raised is missing from the fact-check results and therefore from citation
    resolution too. Narrower in effect, wider in scope — it degrades Section 2
    as well, which the old warning never said.
    """
    failed = sorted(
        f"{model}:{domain}"
        for (model, domain), r in results.items()
        if domain == "fact_check" and r.get("failed") and not r.get("skipped")
    )
    if not failed:
        return
    total = sum(1 for (_model, domain) in results if domain == "fact_check")
    detail = (
        f"Sections 2 and 9 are working from an incomplete claim list: "
        f"{len(failed)} of {total} fact-check pass(es) failed "
        f"({', '.join(failed)}). Any claim only those passes would have raised "
        f"is missing from the fact-check results, and so was never put through "
        f"citation resolution either. Counts in both sections are lower than a "
        f"clean run would produce — re-run once the provider recovers before "
        f"treating them as final."
    )
    log.warning("Citations: %s", detail)
    report.setdefault("degradations", []).append(
        {
            "section": "SECTION 2: Factual Verification, SECTION 9: Citations",
            "caused_by": failed,
            "detail": detail,
        }
    )


def _record_impersonation_degradation(report: dict, pre_analysis: dict) -> None:
    """Record that blocked links were never escalated, because the tier is absent.

    ``impersonating_get`` returns ``None`` both when a block held and when
    ``curl_cffi`` was never installed, and every caller treats ``None`` as "the
    block held". That is the right default for a fetch and the wrong one for a
    report: one of the two is a property of the source, the other is a property
    of this machine, and only the second is fixable.

    The cost of not saying so is measured. The escalation tier sat inert from
    2026-08-12 to 2026-09-06 — the extra was in no dependency group, so no
    ``uv run`` invocation had it — and nothing in any run said a word. Every
    affected citation was reported exactly as if the source had refused a
    browser, which is the one reading that makes the missing dependency
    invisible.

    Fires only when a link was actually blocked. A run with nothing to escalate
    lost nothing by not being able to, and saying so would be noise.
    """
    if impersonation_available():
        return
    blocked = [
        r
        for r in (pre_analysis.get("links") or [])
        if r.get("escalation_unavailable") or r.get("status_code") in (403, 429)
    ]
    if not blocked:
        return
    detail = (
        f"{len(blocked)} cited link(s) returned HTTP 403, 429 or an empty 404 and were never put "
        f"through the TLS-impersonation escalation: the optional 'unblock' "
        f"extra (curl_cffi) is not installed. They are reported as blocked or missing, "
        f"which is indistinguishable in this report from a source that refuses "
        f"browsers too — but the attempt was never made, so treat that "
        f"here as 'unknown'. Install with `uv sync --extra unblock` and re-run "
        f"before concluding a source is unreachable."
    )
    log.warning("Links: %s", detail)
    report.setdefault("degradations", []).append(
        {
            "section": "SECTION 9: Citations, link validation",
            "caused_by": ["curl_cffi not installed (ci-core[unblock])"],
            "detail": detail,
        }
    )


def _claim_level_urls(item: dict) -> list[str]:
    """URLs the model attributed to *this* claim, from the no-verdict buckets.

    ``unverifiable.sources_checked`` is the list of pages it actually opened;
    ``primary_source_needed.best_candidate_url`` is the primary source it found
    but could not use to settle the claim. Both are per-claim, which is what
    makes them safe to resolve — unlike a provider's response-level citation
    list, where nothing says which claim a given URL was for.

    Filtered to http(s) because models fill these with prose when they have no
    URL: measured before the fields existed, ``best_candidate_source`` came back
    as "the publication's own post archive or sitemap.xml" and ``checked`` as
    "Google Search". Neither is fetchable, and passing them on would turn a
    model's shrug into a broken-link finding.
    """
    out: list[str] = []
    for value in (
        *(item.get("sources_checked") or []),
        item.get("best_candidate_url"),
    ):
        url = _extract_source_url(str(value or ""))
        if url and url not in out:
            out.append(url)
    return out


def _collect_citation_claims(fact_check: dict, draft: str) -> list[dict]:
    """Build the Pass 3 claim list from consolidated fact-check output.

    Every bucket contributes its claims.

    **Which URLs a claim is checked against.** The draft's own citation for the
    claim comes first: Section 9 audits the article's citations, so "does the
    source you cited say this" is the question worth answering. See
    ``draft_citations`` for how a claim is traced back to a marker. The URL named
    in the claim's own source field follows as a fallback, for claims the draft
    attaches no citation to.

    What used to sit in that fallback slot was a *response-level* grounded URL —
    the first entry of the provider's search-results list for the whole response,
    which is not about any particular claim. In one real run that stamped a
    single LBNL energy report onto 44 unrelated claims and produced 47 false
    "the source does not mention this" findings around two real ones. A claim
    with no traceable citation now gets no URL, which is both true and useful:
    "the draft cites nothing here" is something an author can act on.

    **Deduplication is on claim *meaning*, not exact text.** It used to be exact
    text, which meant five models paraphrasing one fact produced five claims: the
    2026-08-12 run carried 29 near-duplicate pairs among 144 claims, one differing
    from its twin only by a trailing full stop. Each duplicate bought its own
    resolution fetch, its own verification call, and its own line in Section 9.

    **Claims marked out of scope never reach this list.** Resolving a claim no
    source can settle cannot produce a finding — only a false negative, since
    the answer is always "the page does not say this". They are seeded into the
    dedup set first so a *second* model's verdict on the same claim cannot let
    it back in through another bucket. See
    :mod:`ci_article_review.fact_check_scope`.
    """
    cited = draft_citations.DraftCitations(draft)
    if cited:
        log.info(
            "Citations: draft citation block parsed — %d marker(s) available "
            "for claim anchoring",
            cited.marker_count,
        )
    else:
        log.info(
            "Citations: no citation block found in the draft; claims fall back "
            "to the source URL named by the fact-check model"
        )

    claims: list[dict] = []
    seen_keys: list[frozenset] = []
    anchored = 0

    excluded = [
        item
        for item in fact_check.get("out_of_scope") or []
        if item.get("excluded") and item.get("claim")
    ]
    for item in excluded:
        seen_keys.append(_claim_key(item["claim"]))
    if excluded:
        log.info(
            "Citations: %d claim(s) held out of resolution as out of scope for "
            "verification (%s)",
            len(excluded),
            ", ".join(sorted({item.get("excluded_by", "?") for item in excluded})),
        )

    for bucket, url_key in _CITATION_CLAIM_BUCKETS.items():
        for item in fact_check.get(bucket, []) or []:
            claim = item.get("claim", "")
            if not claim:
                continue
            if bucket == "out_of_scope" and item.get("excluded"):
                continue
            key = _claim_key(claim)
            if _is_duplicate_claim(key, seen_keys):
                continue
            seen_keys.append(key)
            source_field = item.get(url_key, "") if url_key else ""
            known_urls = cited.candidates_for(claim, source_field)
            anchored_this_claim = bool(known_urls)
            if known_urls:
                anchored += 1
            # ``source_url`` is a dedicated field the prompt asks for outright;
            # ``source`` is free text a URL has to be dug out of. Prefer the
            # explicit one and fall back to scraping, so a model that answers
            # the new schema is not held to the old one — and one that ignores
            # it still resolves exactly as before.
            own = _extract_source_url(item.get("source_url", "")) or (
                _extract_source_url(source_field) if url_key else None
            )
            if own and own not in known_urls:
                known_urls = known_urls + [own]

            # Claim-level URLs from the two buckets that reach no verdict.
            #
            # These are the claims most worth resolving — the model looked and
            # could not settle it — and until the schema gained these fields
            # they were the only ones carrying no URL at all: 50 `unverifiable`
            # findings in the 2026-09-04 run, one of them from a perplexity pass
            # holding 15 freshly retrieved citations with nowhere to put them.
            #
            # This is what separates it from the response-level fallback
            # described above, which guessed the mapping and stamped one energy
            # report onto 44 claims. Here the model states which pages it opened
            # for *this* claim, and the resolver's relevance check still has to
            # agree before any of it is reported as support.
            for extra in _claim_level_urls(item):
                if extra not in known_urls:
                    known_urls = known_urls + [extra]

            # Last of all, and only for a claim the draft's citation block could
            # not place: a span it *nearly* matched, when that span beats its
            # runner-up decisively. See ``fallback_candidates_for``.
            #
            # Appended behind everything above rather than returned by
            # ``candidates_for``, which is the whole safety property: a weak
            # match can never displace a source that would have resolved the
            # claim, and is only fetched once every better candidate has already
            # failed — i.e. only for claims that were going to be reported
            # unsupported anyway.
            weak_urls = []
            if not anchored_this_claim:
                for weak in cited.fallback_candidates_for(claim):
                    if weak not in known_urls:
                        known_urls = known_urls + [weak]
                        weak_urls.append(weak)

            entry = {
                "claim": claim,
                "known_urls": known_urls,
                # Which of those URLs got in only on a weak span match, so
                # a resolution that ends up resting on one can say so.
                "weak_source_urls": weak_urls,
                "fact_check_bucket": bucket,
                # Which model asserted this. `_build_fact_check` tags every
                # merged item with it; it was being dropped here, which is
                # why a refuted claim had no one to hand back to.
                "source_model": item.get("source_model", ""),
            }
            # What the verifier is shown, when that differs from what the model
            # wrote. The report keeps the model's wording: it is what the
            # fact-check section says, and other passes match on it.
            verify_claim = _claim_for_verifier(claim, source_field, draft)
            if verify_claim != claim:
                entry["verify_claim"] = verify_claim
            hints = _locate_hints(cited, known_urls, own, item)
            if hints:
                entry["locate_hints"] = hints
            # URLs that reached this claim only as the preceding span's markers.
            # They may support it; they are not reported as its failed source
            # when its own was tried (issue #441). A URL the model named itself
            # is its own source even if a neighbouring marker also carries it.
            neighbours = [
                u
                for u in (
                    cited.neighbour_urls_for(claim, source_field) if cited else []
                )
                if u in known_urls and u != own
            ]
            if neighbours:
                entry["neighbour_urls"] = neighbours
            claims.append(entry)
    log.info(
        "Citations: %d of %d claim(s) traced to a citation in the draft",
        anchored,
        len(claims),
    )
    return claims


def _locate_hints(cited, known_urls, own_url, item) -> dict:
    """``{url: [text, ...]}``: where in each candidate the evidence probably is.

    Two sources, both already in hand. The draft's citation entry for the URL,
    which often names the place ("p. 110 (Council Bluffs, IA: 1,410.3 million
    gallons withdrawn ...)"), and the fact-check model's quote from the URL it
    named itself. The resolver uses them only to choose which part of a long
    document the verifier is shown (``extract.select_excerpt_with_window``,
    issue #440); the verdict is still the verifier's, on the claim alone. A
    paraphrased quote still helps here: its figures are the page's.
    """
    hints: dict = {}
    quote = consolidation._evidence_quote(item) if isinstance(item, dict) else ""
    for url in known_urls:
        texts = list(cited.descriptions_for(url)) if cited else []
        if quote and own_url and url == own_url:
            texts.append(quote)
        if texts:
            hints[url] = texts
    return hints


def _read_handoff_file(path: str) -> str:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(
            f"Handoff file not found: {path}\nCheck the path and try again."
        )
    try:
        return p.read_text(encoding="utf-8")
    except OSError as e:
        raise OSError(f"Cannot read handoff file {path}: {e}") from e


# ---------------------------------------------------------------------------
# Generic domain runner
# ---------------------------------------------------------------------------


def _run_domain(
    model_name: str,
    domain: str,
    draft: str,
    handoff: dict,
    pub_config: dict,
    api_keys: dict,
    pipeline_cfg: dict,
    model_configs: dict,
    prompt_str: str | None = None,
    scope=None,
    review_context: str = "",
    continuation: dict | None = None,
) -> dict:
    """Call one model on one domain and return the adapter result dict.

    The result is tagged with ``_model`` and ``_domain`` so the caller can
    build the keyed results dict without re-parsing the runner name string.
    prompt_str overrides the built-in prompt file for custom publication domains.

    ``continuation`` (``{"delivered": {bucket: count}, "missing": [bucket]}``)
    makes this the follow-up to a pass cut off at its output ceiling: the same
    prompt, draft, ceiling and provider settings, plus a block naming what the
    earlier response delivered, under a schema of only the missing buckets.
    Built here rather than beside its caller so the follow-up cannot drift from
    the call it continues. See ``_continue_truncated_passes``.
    """
    template = (
        prompt_str if prompt_str is not None else _load_prompt(_DOMAIN_PROMPTS[domain])
    )
    style = pub_config.get("style_rules", {})
    system = _render_prompt(
        template,
        publication_description=pub_config.get("publication_description", ""),
        audience=str(pub_config.get("audience", {})),
        # ci-style-profile emits `style_profile`; fall back to the legacy
        # `voice_profile` key so existing publication.yaml files keep working.
        voice_profile=pub_config.get("style_profile")
        or pub_config.get("voice_profile", ""),
        banned_words=", ".join(style.get("banned_words", [])),
        banned_phrases=", ".join(style.get("banned_phrases", [])),
        positive_rules="\n".join(f"- {r}" for r in style.get("positive_rules", [])),
        primary_claim=handoff.get("primary_claim", ""),
        pre_draft_analysis=handoff.get("pre_draft_analysis", ""),
        max_per_bucket=_EXPANSION_MAX_PER_BUCKET,
        # Only fact_check's prompt has this placeholder, so every other domain
        # renders unchanged. Telling the model *and* filtering its output is
        # deliberate: the instruction saves the search spend, the filter is what
        # actually holds when a model ignores it.
        out_of_scope_passages=scope.prompt_block() if scope is not None else "",
    )
    # Before the cache layout below moves the instruction, so the date goes with it.
    system = dated(system)
    response_schema = schemas.for_domain(domain)
    if continuation:
        # Appended to the domain instruction, before the cache layout moves
        # that instruction, so the two always travel together.
        system += _continuation_block(continuation)
        response_schema = {
            "name": f"{domain}_continuation",
            "schema": schemas.subset(domain, continuation["missing"]),
        }
    user = _build_user_prompt(draft, handoff, review_context)

    # Off by default: it relocates the domain instruction from before the
    # article to after it, and this pipeline's output is the product. Turn it
    # on, diff a run against a prior live run, and keep it if the findings hold.
    if pipeline_cfg.get("prompt_cache_layout", False):
        system, user, cache_prefix = _cache_friendly_layout(system, user)
    else:
        # Layout off, but the user prompt is still cacheable — all of it. It is
        # the draft and handoff with no domain text in it, so it is
        # byte-identical across all five domains and stable within a call.
        #
        # Marking it buys nothing across domains (`system` carries the
        # per-domain instruction and renders ahead of `messages`, so each
        # domain's prefix diverges before this block is reached). What it buys
        # is caching *within* one request, and that is where the tokens are:
        # measured on run_2 of honda-navigation-clock, 2026-09-09, fact_check
        # alone was 141,259 of claude's 169,791 input tokens — 83% — because
        # server-side web_search runs an agentic loop that re-reads a growing
        # context on every internal turn. The four domains without search sat
        # at ~9,500 each. Anthropic also inserts its own cache writes after
        # tool results, but only for a request that already carries a marker.
        #
        # Verified live 2026-09-10, one opus-5 fact_check call on the
        # short-example draft: 86,159 of 138,533 input tokens read from cache
        # — 62% of a single request's input, where it had been 0 by
        # construction. Note the draft's own user prompt is only ~3,954
        # tokens; the other 134k is the search loop reading itself back.
        #
        # The four domains without search have no internal loop, so they read
        # nothing back and pay the 1.25x write premium for an entry nobody
        # reads: ~$0.012 a run against ~$0.39 saved. Left unconditional at
        # that ratio rather than gated on `web_search`, which would silently
        # stop caching the day another domain gains a tool — and a stream-stall
        # retry (see ci_core.llm.client) re-sends the whole prompt within the
        # 5-minute TTL, so the "wasted" write is what makes the retry cheap.
        #
        # This is deliberately NOT the layout change, and does not reopen the
        # question PLAN.md §5 decision 2 closed: nothing about the prompt moves,
        # so there is no quality question to re-litigate — only a marker on
        # bytes that were already being sent in exactly this order.
        cache_prefix = user

    api_key = api_keys.get(model_name, {}).get("api_key", "")

    # Live web search is a per-model flag, but only one domain has any use for
    # it: fact_check, where it replaces training recall with a live-fetched
    # source. voice_style matches the draft against a voice profile, and
    # completeness, argument_integrity and red_team all reason about the draft
    # in front of them — none are improved by fetching a page, and every one of
    # them bills per search anyway. Resolving the flag here, where the domain is
    # known, turns five paid search contexts per run into one. A bare
    # `web_search: true` still means every domain, so existing configs keep
    # their behaviour.
    provider_config = dict(model_configs.get(model_name, {}))
    if "web_search" in provider_config:
        provider_config["web_search"] = _web_search_enabled(
            provider_config["web_search"], domain
        )

    # The output-token ceiling, sized for this pass rather than per provider:
    # fact_check writes one entry per claim and needs more room than a domain
    # returning a handful of flags. Sized here for the same reason the search
    # flag is — this is the first point that knows the domain. An explicit
    # max_tokens (user.yaml, preset_overrides, or --no-timeout's calibration
    # lift) is left alone.
    if "max_tokens" not in provider_config:
        ceiling = output_tokens.compute_max_tokens(
            model_name, provider_config, domain, len(draft)
        )
        if ceiling:
            provider_config["max_tokens"] = ceiling

    result = llm.call_provider(
        model_name,
        system,
        user,
        api_key,
        retry=pipeline_cfg.get("retry_on_failure", True),
        retry_delay=pipeline_cfg.get("retry_delay_seconds", 10),
        provider_config=provider_config,
        # Let the provider enforce the shape the prompt asks for. None for a
        # custom domain, which has a prompt but no declared schema — and for
        # gemini while grounded, which the LLM layer drops on its own.
        response_schema=response_schema,
        # Where the shared article ends and this domain's task begins.
        # None unless the cache layout is on — without it there is no
        # shared prefix to point at.
        cache_prefix=cache_prefix,
    )
    result["_model"] = model_name
    result["_domain"] = domain
    return result


#: Expansion buckets that can carry a URL, and the item key holding it.
_EXPANSION_URL_BUCKETS = ("sources", "data_points")

#: Search-provider wrappers: URLs that answer 200 but name no publisher.
#: Gemini's grounding metadata returns every citation this way — the documented
#: behaviour of Grounding with Google Search, and the subject of a standing
#: feature request asking Google to expose the real URL instead.
#:
#: These are **followed, not rejected.** Rejecting them on shape (the first
#: version of this) threw away the source entirely. Following the redirect is
#: the established workaround and recovers the publisher URL — and it recovers
#: more than that: the single wrapper gemini returned in live run 1 resolved to
#: a *Facebook page*, which it had hung three separate economic figures on. The
#: wrapper had concealed the provenance, and rejecting it concealed the
#: concealment.
#:
#: Resolved eagerly rather than stored, because these are documented as
#: temporary and expire after a few days — a report keeping the wrapper would
#: hold a link that stops working while the article is still being revised.
_URL_REDIRECTOR_MARKERS = (
    "grounding-api-redirect",
    "vertexaisearch.cloud.google.com",
    "google.com/url?",
    "duckduckgo.com/l/",
    "bing.com/ck/a",
)

#: ``origin_failure`` values meaning *we could not read it*, which is not the
#: same claim as *it does not exist*. A 403 survives a GET retry and a TLS
#: impersonation attempt inside links.py before it reaches here, so by this
#: point it means a determined block: the page is very probably real and simply
#: refusing us.
#:
#: ``tls_untrusted`` — a certificate that failed verification — belongs here
#: rather than with ``missing``, although nobody refused us. The tiers sort
#: proposals by what we know of the page, and only ``missing`` is read as a sign
#: of invention. A certificate failure means a server answered, and the
#: handshake stopped before any page was asked for, so it is no evidence either
#: way. Filed with the other "unreachable" failures, it landed in the bucket
#: that calls a URL invented. What differs from a block — nobody refused us,
#: and a bad certificate warns readers too — is carried on the item's
#: ``url_error``.
_URL_BLOCKED_REASONS = frozenset(
    {"blocked", "auth_required", "rate_limited", "timeout", "tls_untrusted"}
)


def _is_redirector_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _URL_REDIRECTOR_MARKERS)


def _redirect_is_material(url: str, redirected_to: str) -> bool:
    """True when a redirect landed on a different *document*, not a tidier URL.

    Normalising away the scheme, a leading www and a trailing slash means the
    routine redirects — http to https, adding or dropping either — are ignored,
    and a genuine path change is what gets flagged.

    Worth flagging because of what it looked like live: a Smithsonian URL for
    the 1974 daylight-saving experiment returned 200 and redirected to an
    article about the casting of The Godfather. It scored as a clean resolution
    while carrying two specific figures the model had hung on it.
    """

    return bool(redirected_to) and consolidation.url_key(url) != consolidation.url_key(
        redirected_to
    )


def _resolve_redirector_urls(items, canonical, counts, links_analysis):
    """Rewrite each wrapper URL in place to the publisher page it forwards to.

    Mutates ``item["url"]`` so every later stage works with the real address,
    and keeps the wrapper in ``url_via_redirect`` so the provenance is not
    lost — "this came out of a search tool's citation list" is worth knowing
    when judging a source.

    A wrapper that will not resolve is left alone; the caller reports it as
    ``not_citable``. That is the honest outcome for an expired forwarder, which
    names a page nobody can now recover.
    """
    wrappers = sorted({url for url in canonical.values() if _is_redirector_url(url)})
    if not wrappers:
        return

    log.info(
        "Expansion: following %d search-provider redirect(s) to their sources",
        len(wrappers),
    )
    resolved = {}
    for result in links_analysis.validate_links(
        " ".join(wrappers), check_wayback=False
    ):
        destination = result.get("redirected_to")
        if result.get("ok") and destination and not _is_redirector_url(destination):
            resolved[result["url"]] = destination

    for item in items:
        original = canonical.get(id(item))
        destination = resolved.get(original) if original else None
        if not destination:
            continue
        item["url_via_redirect"] = original
        item["url"] = destination
        canonical[id(item)] = destination
    counts["followed_redirects"] = len(resolved)


def _verify_expansion_urls(expansion: dict, offline: bool = False) -> dict:
    """Fetch every URL the expansion pass proposed and record what happened.

    The failure mode this exists for is the one that would make the whole pass
    worthless: a model that cannot find a real source inventing a plausible one.
    A fabricated URL is not a weaker suggestion than a real one, it is a
    liability, and it is indistinguishable from a good suggestion by reading.

    **Failures are marked, not dropped.** Dropping them would produce a tidier
    report that lies about the pass's reliability — the invention rate is the
    number saying whether these proposals can be trusted at all, so it is
    reported rather than quietly cleaned up.

    **A failure to read is not an accusation of invention.** This is what the
    first live run got wrong: two real sleep-society position statements came
    back 403 and were reported under the same "very likely invented" banner as a
    hostname that does not exist. That is exactly what CITATIONS.md forbids
    everywhere else in this pipeline — "we could not read it" reported as "it is
    not there" — so the verdicts are tiered:

      ok          — read directly
      redirected  — read, but the server sent us to a different document
      archived    — the origin was not read and an archive.org snapshot served
                    it; the source is real either way
      blocked     — 401/403/429/timeout, or a certificate that failed
                    verification, with no snapshot. Existence unconfirmed, and
                    it carries no suspicion of invention.
      missing     — 404/410, or a hostname that does not resolve. The bucket
                    that means invented, and the only one the report's warning
                    is drawn from.
      not_citable — resolves, but is a search-engine redirector
      no_url      — the prompt asks for null over a guess; an honest lead

    So neither ``url: null`` nor a 403 counts against a model.
    """
    if not expansion:
        return expansion

    from .analysis import links as links_analysis

    # Canonicalise through the same extractor that will validate them, so the
    # lookup below matches exactly rather than by luck of trailing punctuation.
    canonical: dict[int, str] = {}
    items = []
    for bucket in _EXPANSION_URL_BUCKETS:
        for item in expansion.get(bucket) or []:
            items.append(item)
            found = links_analysis.extract_urls(item.get("url") or "")
            if found:
                canonical[id(item)] = found[0]

    counts = {
        "checked": 0,
        "resolved": 0,
        "archived": 0,
        "blocked": 0,
        "missing": 0,
        "not_citable": 0,
        "no_url": 0,
        "followed_redirects": 0,
    }

    if offline:
        for item in items:
            item["url_status"] = "unchecked" if id(item) in canonical else "no_url"
            if item["url_status"] == "no_url":
                counts["no_url"] += 1
        counts["unchecked"] = len(canonical)
        expansion["url_check"] = counts
        return expansion

    # Follow any search-provider wrapper to the page it names, and carry on
    # with that. Everything downstream — the URL check, the source check, the
    # dedup key, the cross-bucket comparison — then sees a real publisher URL
    # instead of an opaque forwarder.
    _resolve_redirector_urls(items, canonical, counts, links_analysis)

    fetchable = {url for url in canonical.values() if not _is_redirector_url(url)}
    checked = (
        {
            r["url"]: r
            # Space-joined: extract_urls splits on whitespace, so this is just a
            # bag of URLs for it to find — no document is being reconstructed.
            for r in links_analysis.validate_links(
                " ".join(sorted(fetchable)), check_wayback=False
            )
        }
        if fetchable
        else {}
    )

    for item in items:
        url = canonical.get(id(item))
        if url is None:
            item["url_status"] = "no_url"
            counts["no_url"] += 1
            continue
        if _is_redirector_url(url):
            # Still a wrapper, so following it failed — these expire after a
            # few days, and an expired one names nothing at all.
            item["url_status"] = "not_citable"
            item["url_error"] = (
                "a search-provider redirect that could not be followed to its "
                "source — these expire after a few days, so the page it named "
                "is unrecoverable from the report"
            )
            counts["not_citable"] += 1
            continue
        result = checked.get(url)
        if result is None:
            # Survived extraction on the way in but not on the way out; treat as
            # unchecked rather than claiming either verdict.
            item["url_status"] = "unchecked"
            continue

        counts["checked"] += 1
        origin_failure = result.get("origin_failure")

        if result.get("ok"):
            if result.get("verified_via") == "wayback_fallback":
                item["url_status"] = "archived"
                reason = wayback.FALLBACK_REASON_LABELS.get(
                    origin_failure, origin_failure or "unknown"
                )
                item["url_error"] = (
                    f"origin did not serve it ({reason}); "
                    "read from an archive.org snapshot instead"
                )
                if result.get("wayback_snapshot_url"):
                    item["url_snapshot"] = result["wayback_snapshot_url"]
                counts["archived"] += 1
            elif _redirect_is_material(url, result.get("redirected_to")):
                item["url_status"] = "redirected"
                item["url_redirected_to"] = result["redirected_to"]
                item["url_error"] = (
                    "resolved, but the server sent us to a different page — "
                    "confirm it is the document being described"
                )
                counts["resolved"] += 1
            else:
                item["url_status"] = "ok"
                counts["resolved"] += 1
            continue

        status_code = result.get("status_code")
        if origin_failure in _URL_BLOCKED_REASONS:
            item["url_status"] = "blocked"
            if origin_failure == "tls_untrusted":
                # Not a refusal, so it must not read as one — see
                # _URL_BLOCKED_REASONS. links.py puts the verifier's reason in
                # `error`; the raw exception it replaced used to land here.
                item["url_error"] = (
                    f"{result.get('error') or 'TLS certificate could not be verified'}"
                    " — a server answered, so this is no sign the page is "
                    "missing. Open it in a browser: if it warns too, readers "
                    "will see that warning"
                )
            else:
                item["url_error"] = (
                    f"{origin_failure} ({status_code or 'no response'}) — the page "
                    "very likely exists; we were refused, not told it is missing"
                )
            counts["blocked"] += 1
        else:
            item["url_status"] = "missing"
            item["url_error"] = (
                f"HTTP {status_code}"
                if status_code
                else (result.get("error") or "host does not resolve")
            )
            counts["missing"] += 1

    expansion["url_check"] = counts
    return expansion


#: url_status values worth spending a fetch and a model call on. A dead link
#: has nothing to read, and a search redirector is not a source.
_EXPANSION_VERIFIABLE_STATUSES = frozenset({"ok", "redirected", "archived"})

#: Per-source budget for reading a proposed page. The resolver's own fetch
#: timeout is 15s and the relevance call is a small mistral request, so this
#: is a backstop for a source that hangs rather than a working limit.
_EXPANSION_SOURCE_TIMEOUT = 90


def _verify_expansion_sources(expansion, api_keys, call_log=None, offline=False):
    """Check each proposed source against what the model said it establishes.

    The URL check answers "does this address respond". This answers the
    question that actually matters: **does the page say what the proposal
    claims it says.** They are not the same, and the gap between them is where
    this pass could otherwise mislead — a URL that returns 200 while serving
    something unrelated is invisible to an HTTP check. Live run 3 produced
    exactly that: a Smithsonian link that resolved and served an article about
    the casting of The Godfather. It was caught only because the server issued
    a redirect; had it returned 200 directly, nothing would have noticed.

    Section 9 has held the rest of this pipeline to "fetched, and read, and
    confirmed to support the claim" since the citation work landed. Proposals
    were being held to a weaker standard than the citations they might become,
    which is backwards — the author has *less* reason to trust a source they
    have never seen than one they chose.

    ``what_it_establishes`` is the assertion under test: it is the model's own
    statement of what the source lets the author say. The verdict lands on each
    item as ``source_verdict``:

      supported       the page was read and backs the stated claim
      does_not_support the page was read and does not
      unreadable      fetched but nothing usable came out, or the relevance
                      check could not run. **Not** evidence against the source.
      unchecked       skipped (offline, dead link, redirector, no claim)

    Nothing is dropped on any verdict, for the same reason dead URLs are not.
    """
    if not expansion:
        return expansion

    sources = expansion.get("sources") or []
    counts = {
        "checked": 0,
        "supported": 0,
        "does_not_support": 0,
        "unreadable": 0,
        "unchecked": 0,
    }

    def _skip(item, reason):
        item["source_verdict"] = "unchecked"
        item["source_verdict_reason"] = reason
        counts["unchecked"] += 1

    pending = []
    for item in sources:
        claim = (item.get("what_it_establishes") or "").strip()
        url = item.get("url")
        if offline:
            _skip(item, "offline: no fetch attempted")
        elif item.get("url_status") not in _EXPANSION_VERIFIABLE_STATUSES:
            _skip(item, f"url_status is {item.get('url_status')!r}; nothing to read")
        elif not (claim and url):
            _skip(item, "no URL, or the model stated nothing for it to establish")
        else:
            pending.append((item, claim, url))

    if pending:
        from .adapters.citation.resolver import verify_source_supports

        log.info(
            "Expansion: verifying %d proposed source(s) actually support what "
            "they claim to establish",
            len(pending),
        )
        # run_all_bounded, not a ThreadPoolExecutor: every job gets its own
        # daemon thread and the semaphore bounds how many are working, so a
        # verification parked inside a call cannot join atexit and hang the
        # process. See ci_core.concurrency for the incident that rule came from.
        jobs = [
            (
                str(index),
                (
                    lambda c=claim, u=url: verify_source_supports(
                        c, u, api_keys, call_log
                    )
                ),
                _EXPANSION_SOURCE_TIMEOUT,
            )
            for index, (_item, claim, url) in enumerate(pending)
        ]
        outcomes = run_all_bounded(jobs, max_parallel=4)

        for index, (item, _claim, _url) in enumerate(pending):
            counts["checked"] += 1
            result, exc = outcomes.get(str(index), (None, None))
            if exc is not None or result is None:
                # Never fail the run over a suggestion.
                item["source_verdict"] = "unreadable"
                item["source_verdict_reason"] = (
                    f"verification error: {exc}"
                    if exc
                    else "verification returned nothing"
                )
                counts["unreadable"] += 1
                continue

            verification = result.get("verification")
            if verification == "checksum":
                item["source_verdict"] = "supported"
                counts["supported"] += 1
            elif verification == "content_mismatch":
                item["source_verdict"] = "does_not_support"
                counts["does_not_support"] += 1
            else:
                item["source_verdict"] = "unreadable"
                counts["unreadable"] += 1
            item["source_verdict_reason"] = (
                result.get("relevance_reason")
                or result.get("note")
                or "no reason recorded"
            )
            if result.get("relevance_quote"):
                item["source_verdict_quote"] = result["relevance_quote"]

    expansion["source_check"] = counts
    return expansion


#: Buckets whose URLs are compared for cross-bucket reuse.
_EXPANSION_REUSE_BUCKETS = ("sources", "data_points")


def _flag_expansion_reuse(expansion):
    """Mark data points that only re-point at a source already proposed.

    The per-bucket ceiling cannot see this, because it counts per bucket. In
    live run 1 every one of the eight data points with a URL pointed at a source
    already listed above it, so ``34 candidates`` overstated what was actually
    on offer by a quarter. The proposals are not illegitimate — "here is a
    source" and "here is the figure to pull from it" are different asks — but a
    reader deciding what to research next needs to see which are new ground.
    """
    if not expansion:
        return expansion
    source_urls = {
        consolidation.url_key(item.get("url"))
        for item in expansion.get("sources") or []
        if item.get("url")
    }
    reused = 0
    for item in expansion.get("data_points") or []:
        if item.get("url") and consolidation.url_key(item["url"]) in source_urls:
            item["reuses_proposed_source"] = True
            reused += 1
    expansion["cross_bucket_reuse"] = reused
    return expansion


# ---------------------------------------------------------------------------
# Draft mode
# ---------------------------------------------------------------------------


def _stagger_offsets(runner_names, stagger_seconds):
    """Return ``{runner_name: seconds to wait before starting}``.

    Providers rate-limit per account, not per call, so firing all five of a
    provider's domain calls in the same instant makes them compete for one
    quota. Observed 2026-08-12: two Perplexity calls returned HTTP 429 within a
    second of each other, and the one whose retry also hit the limit failed
    outright — which then cost Section 9 every claim that pass would have
    raised. (It also cost Section 9 its grounded-search URLs at the time;
    citations now resolve against the draft's own sources, so that particular
    consequence no longer applies — see :func:`_collect_citation_claims`.)

    Only calls sharing a provider are spread; calls to *different* providers all
    start at 0, because the parallelism that matters is across providers, not
    within one. The cost is negligible — these calls run 60-400s, so a few
    seconds of offset is noise against the total.

    ``stagger_seconds`` of 0 disables it and every offset is 0.
    """
    offsets = {}
    seen: dict[str, int] = {}
    for name in runner_names:
        provider = name.split(":")[0]
        offsets[name] = stagger_seconds * seen.get(provider, 0)
        seen[provider] = seen.get(provider, 0) + 1
    return offsets


def _delay_start(fn, delay):
    """Wrap ``fn`` so it sleeps ``delay`` seconds before running."""
    if not delay:
        return fn

    def _delayed():
        time.sleep(delay)
        return fn()

    return _delayed


def _warn_about_unmetered_refusals(report):
    """Say, once per provider, that it refused calls this run with no limit set.

    The meter in ``ci_core.llm.ratelimit`` waits for room only where
    ``rate_limits:`` names the provider; with nothing configured it is a no-op
    and a run finds out about the account's limit from 429s, each of which
    costs a retry wait and can cost a finding (#361, #389). The client counts
    every 429 whether or not a limit is set, so the run can point at the key to
    set and where the figure comes from. Recorded on the report too, so a saved
    run says how often it was refused.
    """
    refused = llm.ratelimit.refusals()
    if refused:
        report["rate_limit_refusals"] = refused
    for provider, count in sorted(llm.ratelimit.unmetered_refusals().items()):
        log.warning(
            "%s refused %d request(s) with HTTP 429 this run and no rate_limits.%s "
            "is configured, so nothing waited for room. Set tokens_per_minute "
            "and requests_per_minute from the account's console (Mistral: "
            "admin.mistral.ai > API > Limits, per model) under rate_limits: in "
            "user.yaml; see docs/CONFIGURATION.md.",
            provider,
            count,
            provider,
        )


def _global_ceiling(per_task_timeouts, retry_delay):
    """Outer wall-clock bound for the whole parallel batch.

    Must sit comfortably above the slowest task's own timeout so that (a) a task's
    own timeout fires and is collected cleanly rather than being masked as a
    global-ceiling cancellation, and (b) a transient retry (which costs an extra
    retry_delay plus a second attempt) isn't prematurely killed. We allow the
    slowest timeout + one retry_delay + 30s of scheduling/propagation slack.
    """
    if not per_task_timeouts:
        return retry_delay + 30
    return max(per_task_timeouts) + retry_delay + 30


def _run_reviews_in_parallel(runners, pipeline_cfg, model_configs, task_timeout):
    """Fire every (model, domain) review call concurrently and collect results.

    Two budgets bound each call: its own per-model timeout (config key
    ``timeout_seconds``, falling back to the pipeline-level ``task_timeout``),
    and a shared global ceiling sized to comfortably clear the slowest one
    (see :func:`_global_ceiling`). Whichever fires first is recorded as that
    call's outcome; the other side of the race is simply abandoned rather than
    killed — a running thread cannot be killed, and stopping *waiting* on it is
    the whole point of a wall-clock backstop.

    Runs on :func:`ci_core.concurrency.run_all_with_timeout`, i.e. one daemon
    thread per call, not a ``ThreadPoolExecutor``. A ``with ThreadPoolExecutor``
    block's own exit — and the atexit hook ``concurrent.futures.thread``
    registers regardless of how you shut it down — joins every worker with a
    bare, untimed ``t.join()``, so one abandoned call held the interpreter open
    for exactly as long as it kept running: measured 2026-08-16 at ``ci-review``
    processes still alive two days after their report was written. Daemon
    threads can't do that; an abandoned one goes with the interpreter instead
    of holding it open.
    """

    def _per_model_timeout(runner_name):
        m, _, domain = runner_name.partition(":")
        return _call_budget(m, domain, model_configs.get(m, {}), task_timeout)

    def _configured_model_id(runner_name):
        m = runner_name.split(":")[0]
        return model_configs.get(m, {}).get("model", m)

    stagger = pipeline_cfg.get("provider_stagger_seconds", 3)
    offsets = _stagger_offsets([name for name, _ in runners], stagger)
    if any(offsets.values()):
        log.info(
            "Staggering same-provider calls by %ss to avoid self-inflicted "
            "rate limiting (max offset %ss)",
            stagger,
            max(offsets.values()),
        )

    def _own_timeout(runner_name):
        # None is a real, reachable value here — an explicit
        # `task_timeout_seconds: null` in user.yaml survives config_loader's
        # 180-default (dict.get only falls back when the key is *absent*, and
        # this key is present with value None), which is exactly the shape of
        # the PR #105 regression. run_all_with_timeout treats a None per-call
        # timeout as "no budget of its own" and falls back to the group's
        # global_ceiling, so this must not raise trying to add an offset to it.
        per = _per_model_timeout(runner_name)
        return per + offsets[runner_name] if per is not None else None

    # The offset is added to the budget, not spent from it: a staggered call
    # still gets the full timeout its model was calibrated for.
    runner_timeouts = [
        (name, _delay_start(fn, offsets[name]), _own_timeout(name))
        for name, fn in runners
    ]
    global_ceiling = _global_ceiling(
        [t for _, _, t in runner_timeouts if t is not None],
        pipeline_cfg.get("retry_delay_seconds", 10),
    )

    raw_results = {}
    for name, (value, error) in run_all_with_timeout(
        runner_timeouts, global_ceiling
    ).items():
        if error is None:
            raw_results[name] = value
            continue
        per_timeout = _per_model_timeout(name)
        timed_out = isinstance(error, TimeoutError)
        hit_global_ceiling = timed_out and "global timeout" in str(error).lower()
        if hit_global_ceiling:
            log.error(
                f"Review pass {name} exceeded global ceiling {global_ceiling}s and was cancelled."
            )
            raw_results[name] = {
                "failed": True,
                "error": f"Exceeded global timeout of {global_ceiling}s",
                "model": _configured_model_id(name),
                "tokens": {},
                # The call was cancelled at the global ceiling, so we don't know
                # the true elapsed time — record the ceiling as a lower bound
                # rather than leaving it None (breaks [CALIBRATION] log parsing).
                "elapsed_seconds": global_ceiling,
                "_model": name.split(":")[0],
                "_domain": name.split(":", 1)[1] if ":" in name else name,
            }
        else:
            log.error(
                f"Review pass {name} {'timed out after ' + str(per_timeout) + 's' if timed_out else 'raised exception: ' + str(error)}"
            )
            raw_results[name] = {
                "failed": True,
                "error": str(error),
                "model": _configured_model_id(name),
                "tokens": {},
                # Best available lower bound on elapsed time — the task ran
                # at least this long before being cancelled. Avoids "elapsed=Nones"
                # in the [CALIBRATION] log line for timed-out passes.
                "elapsed_seconds": per_timeout if timed_out else None,
                "_model": name.split(":")[0],
                "_domain": name.split(":", 1)[1] if ":" in name else name,
            }
    return raw_results


# Mirrors ci_core.llm.client._TERMINAL_QUOTA_MARKERS, but matched against the
# already-redacted `error` string a failed raw_results entry carries, not a
# live exception — a recovery pass never sees the original exception, only
# what _run_domain/_attempt already turned it into. Broader than the client's
# list because raw_results also surfaces auth/config failures (bad key,
# archived project) that never reach litellm as a quota error at all.
# Measured 2026-08-25: an archived OpenAI project failed all 5 domains
# identically on every attempt — retrying it costs money to learn nothing.
_PERMANENT_FAILURE_MARKERS = (
    "invalid api key",
    "invalid_api_key",
    # Gemini says it the other way round, in both the prose and the reason
    # code, so neither spelling above matched and a dead key was retried after
    # the full recovery delay. Measured 2026-09-05: "API key not valid. Please
    # pass a valid API key." with reason "API_KEY_INVALID".
    "api key not valid",
    "api_key_invalid",
    # litellm normalises auth failures across providers to this exception, so
    # the class name catches phrasings no one has written down yet. The entry
    # below it has an underscore and matches the provider error *code*; this
    # one matches the exception litellm raises.
    "authenticationerror",
    "unauthorized",
    "not_authorized",
    "archived",
    "authentication_error",
    "insufficient_quota",
    "no credits remaining",
    "insufficient credit",
    "exceeded your current quota",
    "billing",
    "payment required",
    "account is not active",
)


def _looks_permanent(error_text):
    """True when a retry cannot possibly fix this failure — skip recovery."""
    text = (error_text or "").lower()
    return any(marker in text for marker in _PERMANENT_FAILURE_MARKERS)


def _run_reviews_for_names(names, runners, pipeline_cfg, model_configs, task_timeout):
    """Run only the runners in ``names`` through the normal parallel batch.

    Shared by the recovery pass here and by ``--retry-failed``'s manual
    re-attempt — both need "the same fan-out machinery, restricted to a
    subset of calls" rather than a second implementation of it.

    A requested name with no matching runner is *reported*, not silently
    skipped. It cannot happen on the recovery path, where the names come from
    the runners just built, but ``--retry-failed`` reads them from a capture
    written by an earlier run — so any config change since then (a model
    disabled, thoroughness lowered, a domain dropped from a preset) leaves
    names behind that this run cannot schedule. Dropping them quietly made the
    caller's "N attempted" count a claim about work that never happened.
    """
    available = {name for name, _ in runners}
    unschedulable = sorted(set(names) - available)
    if unschedulable:
        log.warning(
            "%d requested call(s) have no runner in this configuration and were "
            "NOT re-attempted: %s. The capture was written by a run whose "
            "assignments differ from this one's — check thoroughness, enabled "
            "models, and --expand.",
            len(unschedulable),
            ", ".join(unschedulable),
        )
    subset = [(name, fn) for name, fn in runners if name in names]
    return _run_reviews_in_parallel(subset, pipeline_cfg, model_configs, task_timeout)


def _keep_earlier_streams(failed, fresh):
    """Carry a failed dispatch's ``stream_timing`` into the result replacing it.

    The recovery pass replaces a failed result wholesale, and the streams that
    failed are the observations stream timing exists for. On the 2026-09-09
    ``maximum`` run, seven calls lost both of their streams to stalls under the
    full 29-call fan-out; the recovery pass got all seven back with only seven
    in flight, and the report kept no trace of the fourteen stalls. Replaced
    as-is, a dataset built from reports would say ``maximum`` never stalls.

    Marked ``before_recovery``: those streams ran under a heavier fan-out than
    the one that finally answered, and fan-out is the variable being measured.
    """
    earlier = failed.get("stream_timing") if isinstance(failed, dict) else None
    if not earlier or not isinstance(fresh, dict):
        return
    fresh["stream_timing"] = [
        {**s, "before_recovery": True} for s in earlier if isinstance(s, dict)
    ] + list(fresh.get("stream_timing") or [])


#: The client's own exceptions, by the text of the failure each one becomes —
#: which says what happened but not which class raised it. Read from the text
#: for the reason ``_PERMANENT_FAILURE_MARKERS`` is: a recovery pass sees the
#: string a failure was turned into, never the exception.
_CLIENT_FAILURE_MARKERS = (
    ("stream stalled", llm.client.StreamStalled.__name__),
    ("malformed json response", llm.client.MalformedJSONError.__name__),
)

#: litellm leads its exceptions' text with their class:
#: "litellm.RateLimitError: RateLimitError: MistralException - ...".
_ERROR_CLASS_PREFIX = re.compile(r"(?:litellm\.)?([A-Z]\w*):")

#: The TimeoutError ci_core.concurrency raises when the pipeline stops waiting
#: on a call: "Timed out after 300s", "Exceeded global timeout of 1100s".
_TIMEOUT_MARKERS = ("timed out", "exceeded global timeout")


def _failure_reason(error_text):
    """The exception class a failed result's ``error`` text names, if any.

    A class the text names outranks the timeout wording, which a provider's
    own message can contain too. ``unknown`` is what the client's summary
    already records for an attempt with no reason.
    """
    text = str(error_text or "")
    lowered = text.lower()
    for marker, reason in _CLIENT_FAILURE_MARKERS:
        if marker in lowered:
            return reason
    named = _ERROR_CLASS_PREFIX.match(text)
    if named:
        return named.group(1)
    if any(marker in lowered for marker in _TIMEOUT_MARKERS):
        return TimeoutError.__name__
    return "unknown"


def _capture_could_have_searched(model_name, result):
    """Whether a captured result with no ``searches`` may have paid search fees.

    Captures written before calls recorded their searches (PR #230,
    2026-09-19) carry no count at all. Which of their calls could have searched
    is known by provider, not from the ``grounding_available`` they did record:
    googleSearch rides on every gemini call and the model decides per prompt
    whether to use it, and litellm can drop gemini's grounding metadata on some
    stream shapes (BerriAI/litellm#41492), so a gemini result that reads
    ungrounded does not prove no search ran. Every sonar request pays a fee.
    claude's and openai's search is a per-domain setting, so only a result that
    shows it grounded proves one ran. A call that never answered billed
    nothing, searches included.
    """
    if not isinstance(result, dict):
        return False
    tokens = result.get("tokens") or {}
    if result.get("failed") and not (tokens.get("prompt") or tokens.get("completion")):
        return False
    if model_name in ("gemini", "perplexity"):
        return True
    return bool(result.get("grounding_available"))


#: The ``reasons`` entry for an attempt that answered but was set aside because
#: its answer was empty where siblings' were not (see ``_empty_despite_siblings``).
#: Not an exception class: the call succeeded.
_EMPTY_RESULT_REASON = "EmptyResult"


def _keep_earlier_billing(failed, fresh):
    """Carry what a failed dispatch was billed for into the result replacing it.

    The wholesale replacement ``_keep_earlier_streams`` repairs for timing
    also dropped the billing. A failed result carries two kinds: the attempts
    its own retry already threw away (``discarded_attempts``), and the attempt
    that failed last, whose usage is its ``tokens``. ``cost.calculate`` sees
    only the results that reach ``api_call_log``, so the 2026-09-09 ``maximum``
    run reported 3 unpriced attempts while the fourteen stalled attempts behind
    its seven recovered calls appeared nowhere. A malformed-JSON failure is
    worse: its response is complete and billed with real usage, and that
    dropped out of the dollar total itself.

    Folded into the replacement's own ``discarded_attempts``, which cost
    accounting already prices and counts: tokens are billed at the
    replacement's model rate, and an attempt with none — a stall reports no
    usage — is counted in ``uncosted_calls``, where it marks the total as a
    floor. That rate is the failed model's in every run on record — no run log
    in any checkout shows a fallback, to 2026-09-18 — and would differ only if
    a capacity fallback answered one of the two calls and not the other.

    Recovery replaces failed results, so ``failed`` is nearly always one. The
    exception is an empty ``fact_check`` answer that was asked again: that
    attempt succeeded and was billed like any other, and is recorded under
    ``_EMPTY_RESULT_REASON``. The same function folds the retry into the
    original when the retry is the one set aside. Not applied to
    ``--retry-failed``: a capture's attempts were billed in the report of the
    run that made them.
    """
    if not isinstance(failed, dict) or not isinstance(fresh, dict):
        return
    tokens = failed.get("tokens") or {}
    last_attempt = {
        "count": 1,
        "costed": 1 if tokens.get("prompt") or tokens.get("completion") else 0,
        "reasons": [
            _failure_reason(failed.get("error"))
            if failed.get("failed")
            else _EMPTY_RESULT_REASON
        ],
        "tokens": tokens,
    }
    # The client marks a failure it refused before generating, which is not
    # something this text can say: Perplexity's 429 reads "Error code: 429 - ..."
    # and names no class, so its reason above is "unknown" (issue #331).
    if failed.get("unbilled") is True:
        last_attempt["unbilled"] = 1
    # A malformed-JSON failure on a grounded call searched before it failed,
    # and those searches were billed like its tokens.
    if "searches" in failed:
        last_attempt["searches"] = [failed["searches"]]
    summaries = [
        failed.get("discarded_attempts") or {},
        last_attempt,
        fresh.get("discarded_attempts") or {},
    ]
    total = {"prompt": 0, "completion": 0}
    for summary in summaries:
        for key, value in (summary.get("tokens") or {}).items():
            total[key] = total.get(key, 0) + (value or 0)
    fresh["discarded_attempts"] = {
        "count": sum(s.get("count", 0) for s in summaries),
        "costed": sum(s.get("costed", 0) for s in summaries),
        "reasons": sorted({r for s in summaries for r in s.get("reasons") or ()}),
        # Summed key by key, so each attempt's `cached` share keeps its
        # cheaper rate; cost.py prices a missing share at the full input rate.
        "tokens": total,
    }
    # One count per attempt, concatenated rather than summed: cost.py bills a
    # per-prompt fee once per attempt.
    searches = [n for s in summaries for n in s.get("searches") or ()]
    if searches:
        fresh["discarded_attempts"]["searches"] = searches
    # Only where something was, so a record with none keeps the shape it had.
    unbilled = sum(s.get("unbilled", 0) for s in summaries)
    if unbilled:
        fresh["discarded_attempts"]["unbilled"] = unbilled


#: Domains where a schema-valid answer with every bucket empty is missing
#: coverage and not a result. ``fact_check`` files each claim it reviews into
#: one of its seven buckets, so an all-empty answer says no claim was reviewed.
#: The other domains return flags, where "no flags" is an ordinary answer, and
#: asking again there would spend money on every clean draft.
_EMPTY_IS_MISSING_COVERAGE = ("fact_check",)


def _empty_despite_siblings(raw_results):
    """Calls that answered with nothing where another model's answer had items.

    A call ``failed`` neither recovery nor substitution looks at: it is
    ``failed: False`` with a truthy ``data`` dict, which both read as a good
    result (issue #342). In ``_EMPTY_IS_MISSING_COVERAGE`` domains, when at
    least one *other* model in the same domain returned something, the empty
    answer is the odd one out, and is worth one more call. When every model is
    empty, or the model has the domain to itself, nothing says the answer is
    wrong and this returns nothing for it.
    """

    def _answered(result):
        return not result.get("failed") and not result.get("skipped")

    out = []
    for name, result in raw_results.items():
        domain = result.get("_domain") or name.partition(":")[2]
        if domain not in _EMPTY_IS_MISSING_COVERAGE:
            continue
        if not _answered(result) or not consolidation.result_is_empty(result):
            continue
        if any(
            other_name != name
            and (other.get("_domain") or other_name.partition(":")[2]) == domain
            and _answered(other)
            and not consolidation.result_is_empty(other)
            for other_name, other in raw_results.items()
        ):
            out.append(name)
    return out


def _recover_failed_calls(
    raw_results, runners, pipeline_cfg, model_configs, task_timeout
):
    """Re-attempt calls still marked failed, up to ``recovery_passes`` times.

    A run that comes back 28/30 calls costs the same as a clean one, and until
    now the only way to fill the gap was a full re-run. This retries just the
    gaps in place, on a coarser delay than the per-call retry in
    ``ci_core.llm.client`` — a "give the provider a breather" pause between
    whole passes, not a per-socket backoff. Calls ``_looks_permanent`` flags
    are skipped: retrying a dead account identically every pass spends money
    to learn nothing new.

    An empty ``fact_check`` answer beside siblings that found items is retried
    too, once whatever ``recovery_passes`` says (``_empty_despite_siblings``).
    The earlier answer stays if the retry does no better, and either way both
    attempts are billed.
    """
    recovery_passes = pipeline_cfg.get("recovery_passes", 1)
    recovery_delay = pipeline_cfg.get("recovery_delay_seconds", 30)
    originally_failed = {name for name, r in raw_results.items() if r.get("failed")}
    empty_to_retry = (
        set(_empty_despite_siblings(raw_results)) if recovery_passes > 0 else set()
    )
    if (not originally_failed and not empty_to_retry) or recovery_passes <= 0:
        return raw_results

    empty_retried, empty_recovered = [], []
    for pass_num in range(1, recovery_passes + 1):
        failed_names = [
            name
            for name, r in raw_results.items()
            if r.get("failed") and not _looks_permanent(r.get("error", ""))
        ]
        empty_names = sorted(empty_to_retry)
        empty_to_retry = set()
        names_to_retry = failed_names + empty_names
        if not names_to_retry:
            break
        if failed_names:
            log.info(
                "Recovery pass %d/%d: retrying %d failed call(s): %s",
                pass_num,
                recovery_passes,
                len(failed_names),
                ", ".join(sorted(failed_names)),
            )
        if empty_names:
            log.info(
                "Recovery pass %d/%d: retrying %d empty fact_check call(s) whose "
                "siblings found items: %s",
                pass_num,
                recovery_passes,
                len(empty_names),
                ", ".join(empty_names),
            )
        time.sleep(recovery_delay)
        retried = _run_reviews_for_names(
            names_to_retry, runners, pipeline_cfg, model_configs, task_timeout
        )
        for name, fresh in retried.items():
            earlier = raw_results.get(name)
            if name in empty_names:
                empty_retried.append(name)
                if fresh.get("failed") or consolidation.result_is_empty(fresh):
                    # The earlier answer was real, only empty, and the retry did
                    # no better. Keep the answer and charge it for the attempt.
                    # The retry's streams are not carried over: they would be
                    # marked ``before_recovery``, which they were not.
                    _keep_earlier_billing(fresh, earlier)
                    continue
                empty_recovered.append(name)
            _keep_earlier_streams(earlier, fresh)
            _keep_earlier_billing(earlier, fresh)
            raw_results[name] = fresh

    if empty_retried:
        log.info(
            "Empty-result retry: %d of %d returned items on the second ask%s.",
            len(empty_recovered),
            len(empty_retried),
            f" ({', '.join(sorted(empty_recovered))})" if empty_recovered else "",
        )

    still_failed = [name for name, r in raw_results.items() if r.get("failed")]
    recovered = len(originally_failed) - len(still_failed)
    if originally_failed:
        log.info(
            "Recovery summary: %d recovered, %d still failing out of %d originally failed.",
            recovered,
            len(still_failed),
            len(originally_failed),
        )
    return raw_results


# ---------------------------------------------------------------------------
# Continuing a pass cut off at its output ceiling
# ---------------------------------------------------------------------------
#
# Checked before building, 2026-10-23: no provider in the ensemble and no
# library offers "continue a truncated structured output". litellm has no such
# primitive. OpenAI's `previous_response_id` would carry the first response
# over, but needs `store=True`, which this pipeline deliberately sends as False.
# The usual chat workaround — append the partial assistant message and say
# "continue" — is reported on community.openai.com to break JSON mode, and a
# strict schema cannot describe "the rest of an object already half written".
# So the follow-up is a fresh, complete request for a smaller object: the
# buckets that never arrived, under a schema holding only those.


def _delivered_counts(data):
    """``{bucket: entries}`` for what a response delivered, in written order.

    None for a bucket that is not a list (red_team's three findings are
    objects), which the continuation block words as "delivered".
    """
    if not isinstance(data, dict):
        return {}
    return {k: (len(v) if isinstance(v, list) else None) for k, v in data.items()}


def _continuation_block(continuation):
    """The text appended to a domain prompt for its continuation call."""

    def _phrase(count):
        if count is None:
            return "delivered"
        return f"{count} entr{'y' if count == 1 else 'ies'}"

    delivered = continuation.get("delivered") or {}
    lines = [f"- {name}: {_phrase(count)}" for name, count in delivered.items()]
    return _render_prompt(
        _load_prompt(_CONTINUATION_PROMPT),
        delivered_buckets="\n".join(lines) or "- nothing complete",
        missing_buckets=", ".join(continuation["missing"]),
    )


def _continuation_record(fresh, asked):
    """What one continuation call cost and returned, for ``continuations``.

    Everything ``cost.calculate`` needs to bill it as a call of its own: its
    tokens, its searches, the model that answered and the attempts its own
    retry threw away. Kept beside the pass it continued rather than as a second
    result, because the report has one entry per (model, domain) and the
    follow-up is not a second opinion.
    """
    record = {
        "buckets_requested": list(asked),
        "model": fresh.get("model"),
        "tokens": fresh.get("tokens") or {},
        "elapsed_seconds": fresh.get("elapsed_seconds"),
        "max_tokens": fresh.get("max_tokens"),
        "truncated": bool(fresh.get("truncated")),
        "failed": bool(fresh.get("failed")),
        "error": fresh.get("error") if fresh.get("failed") else None,
    }
    if "searches" in fresh:
        record["searches"] = fresh["searches"]
    if fresh.get("provider_cost_usd") is not None:
        record["provider_cost_usd"] = fresh["provider_cost_usd"]
    if fresh.get("discarded_attempts"):
        record["discarded_attempts"] = fresh["discarded_attempts"]
    # A request refused before generating (a 429) billed nothing, and is not
    # spend the summary should call missing. Absent unless it was.
    if fresh.get("unbilled") is True:
        record["unbilled"] = True
    return record


def _accepted_buckets(domain, fresh, asked):
    """The buckets of a continuation's answer that can be merged, in order.

    Only those that were asked for: a schema-free provider (grounded gemini)
    can re-send a delivered bucket, and the original's copy is the one kept.
    A follow-up that was cut off too keeps only the buckets it finished — the
    one it was inside when it stopped may be short, and a short bucket with
    nothing saying so is what this pass exists to prevent.
    """
    if fresh.get("failed") or not isinstance(fresh.get("data"), dict):
        return []
    written = [k for k in fresh["data"] if k in asked]
    if not fresh.get("truncated") or not written:
        return written
    extent = consolidation._truncation_extent(domain, fresh["data"], fresh.get("raw"))
    # The raw text shows whether the cut came inside the last bucket written
    # or inside one after it that salvage dropped; without raw, assume the worst.
    if extent["cut_in"] in (None, written[-1]):
        return written[:-1]
    return written


def _continue_truncated_passes(
    raw_results, make_runner, pipeline_cfg, model_configs, task_timeout
):
    """Ask a pass cut off at its output ceiling for the buckets it never sent.

    Measured 2026-10-23, a ``maximum`` run on a 169,940-character draft:
    mistral:fact_check spent its 50,000-token ceiling on 154 confirmations and
    never wrote a single other bucket. The run said so and did nothing about it;
    recovery retries failed calls only, and a truncated pass succeeded.

    For each truncated result whose domain has a schema and whose cut lost
    whole buckets, one follow-up call to the same model: the same prompt and
    ceiling (``_run_domain``'s ``continuation``), told which buckets already
    arrived and asked only for the rest. The answer's buckets are merged under
    the original's, which wins on any key both have. ``truncated`` is cleared
    only when every missing bucket arrived; the bucket the first call was cut
    inside is not asked for again and may still be short, which ``continued``
    records for the report. Never recursive: a follow-up that is cut off or
    fails is recorded and left there.

    Also repairs a ``--retry-failed`` capture's truncated passes, and one a
    previous continuation left incomplete (it asks for ``still_missing``).

    Returns ``(raw_results, continued_from)``: the second maps each pass
    continued here to the result it replaced, so the call log can tell the
    original's spend (a capture's, under ``--retry-failed``) from the
    follow-up's (this run's). Off with ``continue_truncated_passes: false``.
    """
    if not pipeline_cfg.get("continue_truncated_passes", True):
        return raw_results, {}

    plans = {}
    for name, result in raw_results.items():
        if not isinstance(result, dict) or result.get("failed"):
            continue
        model_name = result.get("_model") or name.partition(":")[0]
        domain = result.get("_domain") or name.partition(":")[2]
        if domain not in schemas.BY_DOMAIN:
            continue
        earlier = result.get("continued")
        if isinstance(earlier, dict):
            asked = list(earlier.get("still_missing") or [])
            extent = earlier
        elif result.get("truncated"):
            extent = consolidation._truncation_extent(
                domain, result.get("data"), result.get("raw")
            )
            asked = list(extent["missing_buckets"])
        else:
            continue
        if not asked:
            continue
        plans[name] = (model_name, domain, asked, extent)
    if not plans:
        return raw_results, {}

    log.info(
        "Continuation: %d pass(es) cut off at the output-token ceiling, asking "
        "each for the buckets it never delivered: %s",
        len(plans),
        ", ".join(sorted(plans)),
    )
    runners = [
        make_runner(
            model_name,
            domain,
            continuation={
                "delivered": _delivered_counts(raw_results[name].get("data")),
                "missing": asked,
            },
        )
        for name, (model_name, domain, asked, _extent) in plans.items()
    ]
    answers = _run_reviews_in_parallel(
        runners, pipeline_cfg, model_configs, task_timeout
    )

    continued_from = {}
    for name, (model_name, domain, asked, extent) in plans.items():
        original = raw_results[name]
        fresh = answers.get(name) or {
            "failed": True,
            "error": "no result",
            "tokens": {},
        }
        accepted = _accepted_buckets(domain, fresh, asked)
        data = dict(original.get("data") or {})
        for bucket in accepted:
            data.setdefault(bucket, fresh["data"][bucket])
        still_missing = [b for b in asked if b not in accepted]

        earlier = (
            original.get("continued")
            if isinstance(original.get("continued"), dict)
            else None
        )
        merged = dict(original)
        merged["data"] = data
        merged["truncated"] = bool(still_missing)
        merged["continued"] = {
            # What the first call never delivered, where it was cut, and how
            # much of each bucket it had written: the report's account of the
            # cut, which the merged data no longer shows.
            "asked_for": list(earlier["asked_for"]) if earlier else asked,
            "last_bucket": extent.get("last_bucket"),
            "cut_in": extent.get("cut_in"),
            "delivered": (
                dict(earlier.get("delivered") or {})
                if earlier
                else _delivered_counts(original.get("data"))
            ),
            "recovered_buckets": list((earlier or {}).get("recovered_buckets") or [])
            + accepted,
            "still_missing": still_missing,
        }
        merged["continuations"] = list(original.get("continuations") or []) + [
            _continuation_record(fresh, asked)
        ]
        raw_results[name] = merged
        continued_from[name] = original

        tokens = fresh.get("tokens") or {}
        log.info(
            "Continuation: %s asked for %d missing bucket(s) (%s), got %d, "
            "%s+%s tokens",
            name,
            len(asked),
            ", ".join(asked),
            len(accepted),
            tokens.get("prompt", 0) or 0,
            tokens.get("completion", 0) or 0,
        )
        if still_missing:
            why = (
                f"the follow-up failed ({fresh.get('error') or 'no error recorded'})"
                if fresh.get("failed")
                else "the follow-up was cut off at its ceiling too"
                if fresh.get("truncated")
                else "the follow-up did not return them"
            )
            log.warning(
                "Continuation: %s still missing %s — %s; kept everything that "
                "arrived complete.",
                name,
                ", ".join(still_missing),
                why,
            )
    return raw_results, continued_from


#: Models that consult live sources without being asked to. gemini is sent
#: `tools: [googleSearch]` on every call and perplexity is a search product, so
#: neither can be un-grounded from config. openai, grok and claude ground only
#: when `web_search` covers the domain — see `_is_grounded_for`, which is what
#: callers should use.
_SEARCH_GROUNDED_MODELS = ("gemini", "perplexity")


def _is_grounded_for(model_name: str, domain: str, cfg: dict) -> bool:
    """True if ``model_name`` would consult live sources for ``domain``.

    There are two ways to be grounded and the static tuple above only knows
    one. `maximum` sets `web_search: [fact_check]` on claude precisely so that
    domain searches — its own comment counts the grounded models on fact_check
    in the plural because of it — while a membership test against the tuple
    reports claude as ungrounded. The effect was narrow but backwards: choosing
    a fact_check substitute, an ungrounded model outranked one the config had
    explicitly grounded, on the single domain where grounding is the reason the
    ensemble is shaped the way it is.

    Reading configuration rather than asserting from the model name is the same
    correction `grounding_bonus` already made in consolidation, and for the same
    reason: the guess and the configuration drift apart, and only one of them is
    what the run will actually do.
    """
    if model_name in _SEARCH_GROUNDED_MODELS:
        return True
    # Callers normalise, but this runs on the path taken *after* calls have
    # already failed, so the simple config form documented in user.example.yaml
    # (`openai: gpt-5.5`) degrades to "not grounded" here rather than raising
    # AttributeError at the least recoverable moment. `_prompt_override` on the
    # same object already fails soft; matching that is deliberate.
    if not isinstance(cfg, dict):
        return False
    return _web_search_enabled(cfg.get("web_search"), domain)


def _call_budget(model_name: str, domain: str, cfg, default=None):
    """The wall-clock budget one (model, domain) call runs under.

    The model's ``timeout_seconds``, except where this domain searches because
    the model's ``web_search`` covers it: then ``search_timeout_seconds``, which
    the run sizes alongside it (``timeout_model.search_budget``). Read here, in
    one place, by both the task that enforces the budget and the call log that
    reports it, so the two cannot disagree about which one a call ran under.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    searching = cfg.get("search_timeout_seconds")
    if searching is not None and _web_search_enabled(cfg.get("web_search"), domain):
        return searching
    return cfg.get("timeout_seconds", default)


def _domains_with_nothing_usable(raw_results, expected_domains=None):
    """Domains the run should have covered and got no usable result from.

    A domain with two models loses coverage when one fails. A domain with one
    model loses the domain, and `fact_check` losing the domain loses the two
    sections that justify the run: it is the only source of claims, so Section 2
    is empty, no claim reaches citation resolution, and Section 9 is empty too.
    Measured 2026-09-05: `gemini:fact_check` stalled before its first chunk,
    the recovery pass retried the same model and it stalled again, and the run
    exited 0 having spent $0.64 with both sections blank.

    ``expected_domains`` is what the preset asked for. Without it this saw only
    domains that were *attempted*, which misses the other way a domain ends up
    empty: its only model was never assigned. Draft with openai at ``economy``
    and ``voice_style`` has no reviewer at all — the edge case documented under
    "Drafting model" in docs/CONFIGURATION.md — so there is no result key, and
    the domain was invisible to the pass meant to repair exactly that.

    An all-empty ``fact_check`` payload counts as usable here, deliberately. A
    model that is alone in its domain, or beside models that are empty too, has
    given no sign its answer is wrong, and a substitute would be a paid call
    that a draft with nothing to check gets for nothing. The case with evidence,
    one empty model beside siblings that found items, is
    ``_empty_despite_siblings``, and it retries the same model once (#342).
    """
    covered: dict[str, bool] = {d: False for d in (expected_domains or ())}
    for name, result in raw_results.items():
        _model, _, domain = name.partition(":")
        usable = bool(not result.get("failed") and result.get("data"))
        covered[domain] = covered.get(domain, False) or usable
    return sorted(domain for domain, usable in covered.items() if not usable)


def _substitute_candidates(domain, tried, model_configs, api_keys, drafting_model):
    """Configured models that could stand in for ``domain``, best first.

    Drawn from the `maximum` preset, which lists every model, so this stays in
    step with the presets rather than keeping a second ordering of its own.
    Anything already tried for this domain is excluded — the point is a
    *different* provider, since retrying the failed one is what the recovery
    pass already did.
    """
    pool = _THOROUGHNESS_PRESETS["maximum"].get(domain, [])
    if domain == "fact_check":

        def _grounded(m):
            return _is_grounded_for(m, domain, model_configs.get(m, {}))

        pool = [m for m in pool if _grounded(m)] + [m for m in pool if not _grounded(m)]
    out = []
    for model_name in pool:
        if model_name in tried:
            continue
        if _model_blocked_reason(
            model_name, model_configs.get(model_name, {}), api_keys
        ):
            continue
        allowed = _prompt_override(model_configs.get(model_name, {}))
        if allowed is not None and domain not in allowed:
            continue
        if _drafter_is_excluded(model_name, domain, drafting_model):
            continue
        out.append(model_name)
    return out


def _substitute_for_empty_domains(
    raw_results,
    make_runner,
    pipeline_cfg,
    model_configs,
    api_keys,
    task_timeout,
    drafting_model=None,
    expected_domains=None,
):
    """Run a different provider for any domain that came back empty.

    Only ever adds calls that would not otherwise have run, and only after
    recovery has already retried the original model — so a clean run pays
    nothing for this, and a run that would have produced an empty Section 2
    pays for one substitute call instead of being re-run whole.

    One substitute per domain. If that one also fails the domain stays empty
    and the report says so: the alternative is a run that keeps buying calls
    while a provider is having an outage.

    ``expected_domains`` covers the domain that was never assigned a model in
    the first place, which produces no result to be found empty — see
    ``_domains_with_nothing_usable``.
    """
    if not pipeline_cfg.get("substitute_failed_domains", True):
        return raw_results

    empty = _domains_with_nothing_usable(raw_results, expected_domains)
    # The opt-in domain is never substituted for. `expected_domains` already
    # excludes it (see _preset_domains), but _domains_with_nothing_usable also
    # derives domains from the *results*, and a --retry-failed capture written
    # by an --expand run carries a failed expansion pass into a run that asked
    # for no such thing. Substituting there buys a model call the author did not
    # request, which is the one thing the flag exists to prevent. Reproduced by
    # test_a_capture_naming_a_pass_this_run_cannot_schedule_says_so.
    empty = [d for d in empty if d != _EXPANSION_DOMAIN]
    if not empty:
        return raw_results

    for domain in empty:
        tried = {
            name.partition(":")[0]
            for name in raw_results
            if name.endswith(f":{domain}")
        }
        candidates = _substitute_candidates(
            domain, tried, model_configs, api_keys, drafting_model
        )
        if not candidates:
            log.warning(
                "Domain %s produced nothing and no other configured model can "
                "stand in for it — the report will show it as not run.",
                domain,
            )
            continue
        substitute = candidates[0]
        log.info(
            "Domain %s produced nothing from %s; substituting %s.",
            domain,
            ", ".join(sorted(tried)) or "no model",
            substitute,
        )
        name, fn = make_runner(substitute, domain)
        raw_results.update(
            _run_reviews_for_names(
                [name], [(name, fn)], pipeline_cfg, model_configs, task_timeout
            )
        )
        if raw_results.get(name, {}).get("failed"):
            log.warning(
                "Substitute %s also failed for %s; leaving the domain empty.",
                substitute,
                domain,
            )

    return raw_results


def _domains_never_attempted(results, expected_domains, drafting_model=None):
    """Expected domains that made no model call at all, mapped to why.

    Distinct from a domain whose models *failed*. A failure leaves a result
    entry, so it reaches ``model_failure_details`` and the report says which
    section was built short a model. A domain that was never attempted leaves
    no entry anywhere — not in the results, not in the failure list, and not in
    ``ensemble.assignments``, which consolidation derives from the results —
    so its section renders exactly like one where every model ran and found
    nothing.

    Called after recovery and substitution have both had their chance, so what
    it returns is what genuinely never ran: substitution repairs this case
    whenever a candidate provider exists, and the domains left here are the
    ones it could not reach — ``substitute_failed_domains: false``, a replay
    (which makes no calls), or no other configured model able to take the
    domain.
    """
    attempted = {domain for _model, domain in results}
    not_run: dict[str, str] = {}
    for domain in sorted(expected_domains or ()):
        if domain in attempted:
            continue
        if drafting_model and domain in _DRAFTER_EXCLUDED_DOMAINS:
            not_run[domain] = (
                f"{drafting_model} drafted this article and is excluded from "
                f"{domain}, and no other model was assigned"
            )
        else:
            not_run[domain] = (
                "every model the preset assigned to it was unavailable — "
                "disabled, missing credentials, or narrowed out by a "
                "prompts: override"
            )
    return not_run


def _merge_recovered_results(prior_results, retried_results):
    """Combine a ``--retry-failed`` capture with the calls just re-attempted.

    Previously-successful entries pass through unchanged. Previously-failed
    entries are replaced by whatever the new attempt produced — win or lose,
    the fresh result is more useful than the stale failure it replaces.
    """
    merged = dict(prior_results)
    merged.update(retried_results)
    return merged


def _calibration_timing(streams):
    """The ``first_byte=`` and ``max_gap=`` values of a [CALIBRATION] line.

    One value per stream the call opened, oldest first, comma-separated — so a
    stall that a retry or the recovery pass got past stays visible on a line
    whose status says ok. A value the stream was cut short during is written
    ``>X``: a lower bound, never a measurement. ``-`` where there is nothing
    to report: no stream was recorded (a capture from before this existed, or
    a call abandoned at the wall-clock budget), or real output never began.
    """
    records = [s for s in streams or () if isinstance(s, dict)]
    if not records:
        return "-", "-"

    def _value(record, key):
        value = record.get(f"{key}_s")
        if value is None:
            return "-"
        return f"{'>' if record.get(f'{key}_censored') else ''}{value}s"

    return (
        ",".join(_value(r, "first_byte") for r in records),
        ",".join(_value(r, "max_gap") for r in records),
    )


def _grammar_skipped(reason):
    """The Pass 1 result for a grammar pass that was decided against, not tried.

    Not a failure. A skip is a decision, and marking it failed put
    ``lt_failed: true`` into every report of a run that had deliberately
    disabled grammar checking. The console and the markdown both test
    ``skipped`` first so they read correctly; only anything consuming the JSON
    was misled.

    ``reason`` records which decision: ``"disabled"`` (``grammar_pass: false``),
    ``"no_credentials"`` or ``"offline"`` (``--offline``). ``skipped`` alone
    cannot say, and the summary used to print the credentials message for any of
    them — telling an operator with working credentials in .env to go and
    configure credentials.
    """
    return {
        "failed": False,
        "skipped": True,
        "skipped_reason": reason,
        "change_log": [],
        "flagged_matches": [],
    }


def _warn_if_draft_already_reviewed(draft_text, handoff, handoff_path, publication):
    """Say so before the ensemble runs on a draft history already has a run of.

    A warning, never a block: re-running an unchanged draft is how
    reproducibility is measured, and some of the zero-change runs in history
    were exactly that. But most were not. Full-cost runs at
    ``word_change_pct`` 0.0 cost $4.50, $5.66, $7.37 and $11.59 (issue #454),
    and ``--replay`` re-runs everything downstream of the ensemble from the
    earlier run's capture for nothing.

    Returns the matches, newest first, for tests.
    """
    try:
        matches = reproducibility.prior_runs_of_this_draft(
            draft_text, _history_root(), _history_key(handoff)
        )
    except Exception as exc:  # an advisory must never stop a run
        log.debug("Unchanged-draft check failed: %s", exc)
        return []
    if not matches:
        return []
    latest = matches[0]
    with_capture = next((m for m in matches if m["results"]), None)
    cost = latest["total_usd"]
    preset = latest["cost_preset"]
    detail = ", ".join(
        part
        for part in (
            f"{preset}" if preset else "",
            f"${cost:.2f}" if isinstance(cost, (int, float)) else "",
        )
        if part
    )
    lines = [
        f"This draft is unchanged since run {latest['run_number']}"
        f"{f' ({detail})' if detail else ''}"
        + (f" and {len(matches) - 1} earlier run(s)" if len(matches) > 1 else "")
        + ". This run will pay for the ensemble again."
    ]
    if with_capture:
        source = f"--draft {handoff_path}" if handoff_path else "<same draft flags>"
        lines.append(
            "To re-run consolidation, citations and the report from that run's "
            "ensemble for nothing, stop now and use:"
        )
        lines.append(
            f"  uv run ci-review {source} --publication {publication} "
            f"--replay {with_capture['results']} --offline"
        )
    else:
        lines.append(
            "No ensemble capture of it survives, so --replay is not available; "
            "carry on if a fresh review is what you want."
        )
    # The console handler shows WARNING, so this reaches the terminal as well as
    # the day's log file, before the first model call goes out.
    log.warning("\n".join(lines))
    return matches


def _finish_link_archive_lookups(thread, links):
    """Wait for the link check's background Wayback lookups, then report them.

    ``None`` when none were started (offline, disabled, or no links). Pass 3 is
    the first reader of a link's ``wayback``, so this is where the run waits;
    by then the model reviews have usually given the lookups all the time they
    needed. The wait is bounded by ``run_all_bounded``'s own ceiling inside
    ``lookup_archives``; the join timeout here is only a backstop.
    """
    if thread is None:
        return
    started = time.monotonic()
    thread.join(timeout=60 * 60)
    waited = time.monotonic() - started
    if thread.is_alive():
        log.warning(
            "Link validation's Wayback lookups were still running; not waited for"
        )
    not_archived = [
        r for r in links or [] if (r.get("wayback") or {}).get("archived") is False
    ]
    log.info(
        "Links: %d not archived in Wayback (lookups waited for %.0fs before Pass 3)",
        len(not_archived),
        waited,
    )
    # When archive.org's breaker opened, if it did, so Section 9 can tell
    # whether it has been shut long enough to try again (issue #445).
    if wayback.note_breaker_state():
        log.warning(
            "archive.org rate-limited link validation; its lookups were "
            "skipped after the breaker opened. Section 9 tries again if "
            "it starts at least %d min from now.",
            wayback.BREAKER_COOLDOWN_SECONDS // 60,
        )


def run_draft_pipeline(
    handoff_path,
    publication_name,
    config_dir="configs",
    cost_preset=None,
    no_timeout=False,
    only_model=None,
    only_domain=None,
    handoff=None,
    seo_suggestions=None,
    replay_results=None,
    retry_failed_results=None,
    offline=False,
    api_key_overrides=None,
    expand=False,
    write_back=False,
):
    """Run the full draft review pipeline.

    Normally ``handoff_path`` points at a handoff document that is read and
    parsed here. URL mode (and tests) may instead pass a pre-built ``handoff``
    dict — must contain at least ``title`` and ``draft`` — in which case the
    file read/parse step is skipped and the rest of the pipeline is shared.

    ``seo_suggestions=False`` suppresses the SEO suggestion call for this run
    only, overriding the publication config's ``seo_rules.suggestions``. None
    (the default) leaves the decision to the config.

    ``expand=True`` (``--expand``) adds the ``expansion`` domain, which proposes
    sources, topics, angles and data the draft does not have rather than judging
    what it does. Off by default: it costs extra calls, and it is useful early
    in a draft's life and actively unhelpful late, when the piece should be
    converging rather than growing.

    ``write_back=True`` (``--github ... --write-back``) commits the saved review
    back to the article folder the draft was read from, after the run is saved
    and summarised. The pre-flight (token, push permission, a private
    repository, taken run numbers) already ran when the handoff was read, so a
    refusal cost nothing; a failure here leaves the local files and raises.

    ``api_key_overrides`` (``{(provider, field): value}``, from ``--api-key``
    on the CLI) is the highest tier of this project's credential precedence —
    CLI > publication config file > user.yaml/.env > OS environment variable
    — and is applied last, after the other three have already been merged.

    ``retry_failed_results`` (a path, from ``--retry-failed``) is the manual
    counterpart to the automatic recovery pass: it loads a prior run's capture,
    makes model calls only for the (model, domain) pairs marked failed in it,
    and merges the new attempts back over everything that already succeeded.
    Unlike ``replay_results`` this still spends money and still writes a new,
    distinct ``run_N`` — it fills gaps, it does not replay a whole run for free.
    It bills only the calls it makes: the results it carries over are marked
    ``replayed`` in the call log, as a replay's are, so ``incurred_usd`` is
    what the retry cost, and the report names the capture in
    ``retry_failed_from``.
    """
    t_start = time.monotonic()

    log.info(f"Loading configs (publication={publication_name})")
    user_config = load_user_config(config_dir)
    pub_config_raw = load_publication_config(publication_name, config_dir)
    if cost_preset:
        # CLI override for this run only — does not modify user.yaml on disk.
        user_config.setdefault("pipeline", {})["cost_preset"] = cost_preset
        log.info(f"cost_preset overridden via --cost-preset: {cost_preset}")
    config = merge_configs(user_config, pub_config_raw)
    llm.ratelimit.configure(config.get("rate_limits"))
    if api_key_overrides:
        config = apply_api_key_overrides(config, api_key_overrides)
        log.info(
            "api_key overridden via --api-key for: %s",
            ", ".join(f"{p}.{f}" for p, f in sorted(api_key_overrides)),
        )

    # Model currency check — runs against the fully resolved (post-preset) model config.
    currency = check_model_currency(config.get("models", {}))
    for w in currency["warnings"]:
        log.warning(
            f"Model currency: {w['provider']} is using {w['model']!r}, "
            f"which has been superseded by {w['replacement']!r}. "
            + (w["note"] + ". " if w["note"] else "")
            + "Update user.yaml to use the newer model."
        )
    if currency["registry_warning"]:
        log.warning(
            f"Model registry is {currency['registry_age_days']} days old "
            f"(last updated {currency['registry_date']}). "
            "Provider APIs change frequently — re-check available models and pricing."
        )
    elif currency["registry_stale"]:
        log.info(
            f"Model registry last updated {currency['registry_date']} "
            f"({currency['registry_age_days']} days ago). "
            "Consider re-checking for newer models."
        )

    api_keys = config["api_keys"]
    pipeline_cfg = config["pipeline"]
    pub_config = config["publication"]
    delta_cfg = config["delta"]
    ensemble_cfg = config.get("ensemble", {})
    model_configs = config.get("models", {})
    task_timeout = pipeline_cfg.get("task_timeout_seconds", 180)
    thoroughness = pipeline_cfg.get("thoroughness", "standard")

    if handoff is None:
        log.info(f"Parsing draft submission: {handoff_path}")
        handoff_text = _read_handoff_file(handoff_path)
        handoff = parse_draft_submission(handoff_text)
    else:
        log.info(f"Using pre-built handoff: {handoff.get('title', 'Untitled')!r}")

    if not handoff["draft"]:
        log.error(
            "No DRAFT section found in handoff document. "
            "Ensure the document contains a 'DRAFT' header followed by the article text."
        )
        sys.exit(1)

    run_start_ts = datetime.now(timezone.utc)
    # archive.org pacing state is module-level and therefore process-wide. A
    # breaker tripped by an earlier run in this process would otherwise skip
    # every archive lookup here, reporting each citation as "rate limit tripped
    # earlier this run" for a limit that expired before this run began.
    wayback.reset_rate_limit_state()
    # One archive.org clock for every run on this machine, not one per process:
    # see ``wayback.enable_shared_rate_limit``. --offline asks archive.org
    # nothing, so it has no reason to open the file.
    if not offline:
        wayback.enable_shared_rate_limit(
            pipeline_cfg.get("wayback_shared_rate_limit", True)
        )
    # Fetched citation pages kept for the next run and reused only when the
    # origin answers 304 Not Modified (ci_core.http, "Page store"). Off for
    # --offline, which fetches nothing.
    close_page_store()
    if pipeline_cfg.get("page_store", True) and not offline:
        open_page_store(Path(_history_root()) / PAGE_STORE_FILENAME)
    # One archive.org answer per URL per run, shared by link validation and
    # Section 9, and kept under the history root for the next run. Memory-only
    # when the store is switched off; --offline makes no lookups at all, and
    # opening the store would create history for a run that writes none.
    wayback.open_lookup_cache(
        _history_root()
        if pipeline_cfg.get("wayback_lookup_cache", True) and not offline
        else None
    )
    # Capture requests and snapshot comparisons are handed to a slow pass that
    # runs after the review, in a process of its own (``archive_followup``,
    # issue #497). Lookups and snapshot reads that resolution needs stay here.
    # ``archive_followup: false`` makes them inline again, as before.
    if not offline and pipeline_cfg.get("archive_followup", True):
        archive_deferral.begin()
    else:
        archive_deferral.end()
    # The handoff declares the run number, so re-running without editing it
    # writes a second report with the same number — pipeline_history ended up
    # with two run_16_* files for one article, and the later one is not
    # obviously the later one. Trust the handoff unless history already has that
    # number, and say so rather than silently renumbering.
    run_number = handoff.get("run_number", 1)
    _existing = hist.existing_run_numbers(_history_root(), _history_key(handoff))
    # A run read from a document repository (--github) may have been made on
    # another machine or another checkout; local history never saw it, but the
    # repository's pipeline/run.json (at the round's head and at the base branch)
    # did. The handoff carries those numbers as taken_run_numbers, and the same
    # bump moves past them, so run numbers keep counting up across rounds.
    _existing |= set(handoff.get("taken_run_numbers") or ())
    if handoff.get("run_number_declared") is False:
        # The handoff has no 'Pipeline run:' line, and the parser's 1 stands for
        # "no line" there. Nothing was declared, so there is nothing to warn
        # about: the run is one past the highest number known, local or taken
        # (1 when there are none), not 1 unless 1 happens to be taken.
        run_number = max(_existing, default=0) + 1
    elif run_number in _existing:
        _next = max(_existing) + 1
        log.warning(
            "Run %d already exists for this article; using %d instead. Update "
            "the handoff's 'Run:' line so the two agree.",
            run_number,
            _next,
        )
        run_number = _next
    article_title = handoff.get("title", "Untitled")
    lt_config = pub_config.get("languagetool", {})

    # Pass 1: LanguageTool grammar correction (optional)
    grammar_enabled = pipeline_cfg.get("grammar_pass", True)
    lt_creds = api_keys.get("languagetool", {})
    # A self-hosted server (server_url set) needs no auth. Otherwise this is
    # the hosted API, which does.
    lt_has_creds = bool(lt_creds.get("server_url")) or bool(
        lt_creds.get("username") and lt_creds.get("api_key")
    )

    if not grammar_enabled:
        log.info("Pass 1: Grammar pass disabled (grammar_pass: false) — skipping.")
        lt_result = _grammar_skipped("disabled")
        corrected_draft = handoff["draft"]
    elif not lt_has_creds:
        log.info(
            "Pass 1: No LanguageTool credentials configured — skipping grammar pass."
        )
        lt_result = _grammar_skipped("no_credentials")
        corrected_draft = handoff["draft"]
    elif offline:
        # After the two config reasons, the way links_skipped_reason ranks them:
        # "offline" is recorded only when --offline is what stopped a pass that
        # would otherwise have run. The pass posts the whole draft to a server,
        # hosted or self-hosted, so it is one of the passes --offline exists to
        # suppress. It was the one missed: a `--replay --offline` of an
        # unpublished draft sent its text to the hosted API while the flag's
        # help promised a run with no network calls at all.
        log.info("Pass 1: --offline — skipping the LanguageTool grammar pass.")
        lt_result = _grammar_skipped("offline")
        corrected_draft = handoff["draft"]
    else:
        log.info("Pass 1: LanguageTool grammar correction")
        from .adapters.grammar import languagetool as lt

        lt_result = lt.run(
            handoff["draft"],
            lt_config,
            lt_creds.get("username"),
            lt_creds.get("api_key"),
            retry=pipeline_cfg.get("retry_on_failure", True),
            retry_delay=pipeline_cfg.get("retry_delay_seconds", 10),
            url=lt_creds.get("server_url") or lt.LANGUAGETOOL_API_URL,
        )
        if lt_result["failed"]:
            log.warning(
                f"LanguageTool failed ({lt_result.get('elapsed_seconds', '?')}s): "
                f"{lt_result.get('error')}. Proceeding with uncorrected draft."
            )
            corrected_draft = handoff["draft"]
        else:
            corrected_draft = lt_result["corrected_text"]
            log.info(
                f"LanguageTool: {len(lt_result['change_log'])} corrections "
                f"in {lt_result.get('elapsed_seconds', '?')}s."
            )

    # Pre-analysis: readability, link validation, SEO (no API calls required)
    log.info("Pre-analysis: readability, links, SEO")
    pre_analysis = {}

    pre_analysis["readability"] = readability_analysis.analyze(corrected_draft)
    log.info(
        "Readability: %s words, FK grade %.1f (%s)",
        pre_analysis["readability"]["word_count"],
        pre_analysis["readability"]["flesch_kincaid_grade"],
        pre_analysis["readability"]["reading_level"],
    )

    # --offline suppresses every pass that reaches the network, so the parts of
    # the pipeline that only transform data the run already has can be exercised
    # with no connection and no spend.
    link_validation = pipeline_cfg.get("link_validation", True)
    link_check_enabled = link_validation and not offline
    if offline:
        log.info(
            "Offline: skipping LanguageTool, link validation, Wayback, citation "
            "resolution and the SEO model calls"
        )
    link_archive_lookups = None
    if link_check_enabled:
        from .analysis import links as links_analysis

        check_wayback_links = pipeline_cfg.get("wayback_link_check", True)
        # Use `is not None` rather than `or` so an explicit 0 isn't coalesced to the default.
        wayback_stale_days = pipeline_cfg.get("wayback_snapshot_stale_days")
        if wayback_stale_days is not None:
            wayback_stale_days = int(wayback_stale_days)
        log.info(
            "Link validation: scanning for URLs%s",
            " + Wayback check" if check_wayback_links else "",
        )
        # The HTTP checks now, because the review context the models read
        # names the broken links. The archive lookups alongside the models,
        # because nothing before Pass 3 reads them; joined there by
        # ``_finish_link_archive_lookups`` (issue #497).
        pre_analysis["links"] = links_analysis.validate_links(
            corrected_draft,
            check_wayback=False,
            wayback_stale_days=wayback_stale_days,
        )
        broken = [r for r in pre_analysis["links"] if not r.get("ok")]
        log.info(
            "Links: %d found, %d broken/error",
            len(pre_analysis["links"]),
            len(broken),
        )
        if check_wayback_links and pre_analysis["links"]:
            link_archive_lookups = threading.Thread(
                target=links_analysis.lookup_archives,
                args=(pre_analysis["links"],),
                kwargs={"wayback_stale_days": wayback_stale_days},
                name="link-archive-lookups",
                daemon=True,
            )
            link_archive_lookups.start()
            log.info(
                "Link validation: Wayback lookups for %d URL(s) running "
                "alongside the review",
                len(pre_analysis["links"]),
            )
    else:
        # Not checked, rather than checked and empty. An empty list here was
        # indistinguishable from a draft with no links, so every reader took it
        # as "no link is broken": one --offline run at the end of an article's
        # history turned its broken-link trend from worsened to improved
        # (2026-09-18). The config wins as the reason when both apply, because
        # an online run would not have checked the links either.
        pre_analysis["links"] = None
        pre_analysis["links_skipped_reason"] = (
            "offline" if link_validation else "disabled"
        )

    # A calibration run is scoped to one model or domain on purpose and should
    # not pay for the two SEO calls it did not ask for. Cheap (~$0.0006 on the
    # 2026-09-05 runs) but billed, logged and printed, which makes a deliberately
    # narrowed run's output and cost harder to read than it needs to be. Routed
    # through the existing flag rather than a second suppression path.
    if seo_suggestions is False or offline or only_model or only_domain:
        # CLI override for this run only — does not modify the publication
        # config on disk. Mirrors --cost-preset above. Assigned rather than
        # setdefault'd because a bare `seo_rules:` line in YAML parses to None,
        # not to an empty dict. Covers both SEO model calls: the flag is about
        # not paying for the SEO extras, not about one of the two.
        #
        # --offline suppresses these too. Both are live model calls over the
        # network, and the flag promises "a run that makes no network calls at
        # all". They were exempt, so `--replay --offline` billed two Mistral
        # calls on every run while printing "Cost: $0.0000 — replayed from a
        # capture, no model calls made" (measured 2026-09-03, reproduced twice).
        pub_config["seo_rules"] = {**(pub_config.get("seo_rules") or {})}
        pub_config["seo_rules"]["suggestions"] = False
        pub_config["seo_rules"]["content_review"] = False

    pre_analysis["seo"] = seo_analysis.analyze(
        corrected_draft,
        handoff,
        seo_rules=pub_config.get("seo_rules"),
        mode=seo_analysis.DRAFT_MODE,
        site_url=(pub_config.get("wordpress") or {}).get("site_url"),
    )
    seo_issues = pre_analysis["seo"]["issues"]
    if seo_issues:
        log.info(
            "SEO: %d issue(s): %s",
            len(seo_issues),
            "; ".join(i["type"] for i in seo_issues),
        )
    else:
        log.info("SEO: no issues detected")

    # SEO suggestions — one cheap model call proposing focus keywords, a meta
    # description, and (when the title is over the ceiling) an OG title. Runs
    # here, at draft time, so the output feeds the chat revision round-trip and
    # can be regenerated each pass. Advisory only: nothing is written to any
    # config, handoff, or WordPress metadata. Its cost entry joins api_call_log
    # further down, once that list exists.
    seo_suggestion_result, seo_suggestion_call = seo_suggest.generate(
        corrected_draft,
        handoff=handoff,
        pub_config=pub_config,
        api_keys=api_keys,
        seo_result=pre_analysis["seo"],
    )
    seo_analysis.apply_suggestions(
        pre_analysis["seo"],
        seo_suggestion_result,
        text=corrected_draft,
        title=article_title,
    )

    # SEO content review — a second cheap call judging the article's structure
    # from a search reader's side (heading descriptiveness, whether the opening
    # delivers, title promise vs delivery). Separate from the suggestion call
    # because it answers a different question and is separately disableable;
    # it takes the keyword candidates as the search intent to judge against.
    seo_content_result, seo_content_call = seo_content.review(
        corrected_draft,
        handoff=handoff,
        pub_config=pub_config,
        api_keys=api_keys,
        suggestions=seo_suggestion_result,
    )
    pre_analysis["seo"]["content_review"] = seo_content_result

    # Sliding-scale timeouts: size the per-model timeout from the draft length, the
    # model, and the reasoning effort. A timeout_seconds set explicitly in user.yaml
    # is treated as an override and left untouched.
    #
    # Since the review adapters stream (SSE), this computed value is the per-task
    # thread WALL-CLOCK BACKSTOP enforced by _run_reviews_in_parallel — NOT a socket
    # timeout. Streaming does not make a long generation finish faster (a gpt-5.5
    # xhigh call still emits tokens for ~800s); it changes the socket read timeout,
    # which the adapters now hold at a small constant inter-token gap (see
    # ci_core/llm/streaming.py) instead of the whole-generation budget. So this
    # ceiling must still cover the genuine total generation time; what it no longer
    # has to absorb is "model buffered everything and sent nothing" — a stall is now
    # caught in ~120s by the adapter's read-gap timeout, not here. Writing into
    # model_configs means _per_model_timeout below picks it up with no further
    # wiring; the adapters ignore timeout_seconds for the socket entirely.
    char_count = len(corrected_draft)
    if no_timeout:
        # Calibration aid: remove timeout truncation so true completion times are
        # measured, never cut off. Uses a large finite value (interruptible with Ctrl-C).
        CALIBRATION_TIMEOUT = 3600
        for _prov, _cfg in model_configs.items():
            if isinstance(_cfg, dict) and _cfg.get("enabled", True):
                _cfg["timeout_seconds"] = CALIBRATION_TIMEOUT
                # And the output ceiling, for the same reason: a call cut off at
                # its ceiling reports the ceiling, not its real length, so a
                # measurement taken under one is censored. The largest value
                # the model accepts; left alone where that is unknown.
                _lift = output_tokens.calibration_ceiling(_prov, _cfg)
                if _lift:
                    _cfg["max_tokens"] = _lift
        log.info(
            "Timeouts DISABLED for calibration (--no-timeout): all models set to "
            "%ds; claude/mistral output ceilings lifted to the model's own limit",
            CALIBRATION_TIMEOUT,
        )
    else:
        # Catch a stale explicit timeout_seconds before it silently caps a run —
        # the bug that hit perplexity (fixed 2026-08-16) and claude (fixed
        # 2026-08-18, cost 3 of 5 domains on a real run) the same way: an
        # override left over from a lighter preset undercutting what the
        # model's current effort actually needs, with no signal that it's
        # doing so. Read against the config as the caller passed it in, before
        # the mutation loop below back-fills computed values into it.
        for _prov, _override, _formula in timeout_model.flag_stale_overrides(
            char_count, model_configs, task_timeout
        ):
            log.warning(
                "%s has an explicit timeout_seconds=%ds in configs/user.yaml, but "
                "the sliding-scale formula computes %ds for this run (%d chars). "
                "The override may be truncating calls that would otherwise "
                "succeed — remove timeout_seconds to let it size automatically, "
                "or raise it to at least %ds if you want to keep an explicit "
                "ceiling.",
                _prov,
                _override,
                _formula,
                char_count,
                _formula,
            )

        # An explicit timeout_seconds is the user's budget for every call the
        # model makes, searching or not, so it gets no search budget beside it.
        _explicit = {
            _prov
            for _prov, _cfg in model_configs.items()
            if isinstance(_cfg, dict) and _cfg.get("timeout_seconds") is not None
        }
        computed_timeouts = timeout_model.compute_all(
            char_count, model_configs, task_timeout
        )
        _searching = {}
        for _prov, _t in computed_timeouts.items():
            _cfg = model_configs.get(_prov)
            if not isinstance(_cfg, dict):
                continue
            _cfg["timeout_seconds"] = _t
            # gemini and perplexity search on every call, and their model
            # multipliers already carry it (configs/timeouts.yaml).
            if (
                _prov not in _explicit
                and _prov not in _SEARCH_GROUNDED_MODELS
                and _cfg.get("web_search")
            ):
                _cfg["search_timeout_seconds"] = _searching[_prov] = (
                    timeout_model.search_budget(_t, task_timeout)
                )
        if computed_timeouts:
            log.info(
                "Timeouts (%d chars): %s",
                char_count,
                ", ".join(
                    f"{p}={t}s"
                    + (f" ({_searching[p]}s when searching)" if p in _searching else "")
                    for p, t in sorted(computed_timeouts.items())
                ),
            )

    # Pre-load all prompt files before spawning threads (warms the cache)
    for prompt_name in _DOMAIN_PROMPTS.values():
        _load_prompt(prompt_name)

    if not (replay_results or retry_failed_results):
        _warn_if_draft_already_reviewed(
            corrected_draft, handoff, handoff_path, publication_name
        )

    # Pass 2: Ensemble model review — built-in domains
    drafting_model = _drafting_model(handoff, pipeline_cfg)
    if drafting_model:
        log.info(
            "Drafting model: %s — excluded from %s",
            drafting_model,
            ", ".join(_DRAFTER_EXCLUDED_DOMAINS),
        )
    assignment_skips: list[str] = []
    assignment_backfills: list[str] = []
    assignments = _build_assignments(
        thoroughness,
        model_configs,
        api_keys,
        drafting_model,
        assignment_skips,
        include_expansion=expand,
        # Off under a calibration filter, on the same reasoning that scopes
        # the substitution pass below: `--only-model gemini` exists to price one
        # cell, and topping gemini up to a second and third domain first is the
        # opposite of what was asked for.
        backfill=(
            pipeline_cfg.get("backfill_narrowed_domains", True)
            and not (only_model or only_domain)
        ),
        backfills=assignment_backfills,
    )

    # Custom publication-defined domains
    custom_skips: list[str] = []
    custom_assignments, custom_prompts = _build_custom_assignments(
        pub_config, model_configs, api_keys, custom_skips
    )
    if custom_assignments:
        log.info("Custom domains: %d assignment(s)", len(custom_assignments))
        for model_name, domain in custom_assignments:
            log.info("  Custom: %s → %s", model_name, domain)
    # Outside the block above on purpose: a custom domain whose every model was
    # dropped contributes no assignment, so that header never prints — and that
    # is the run whose silence is hardest to account for.
    for skip_line in custom_skips:
        log.info("  Custom skipped: %s", skip_line)

    # --expand that scheduled nothing. At `standard` the domain is one model
    # deep, so an author without that provider configured gets a flag that
    # silently does nothing: the skip line explains it, among every other skip
    # line in the run. Asking for a pass and getting no pass deserves its own
    # warning.
    if expand:
        _warn_on_ungrounded_expansion(assignments, model_configs)

    if expand and not any(d == _EXPANSION_DOMAIN for _, d in assignments):
        wanted = _THOROUGHNESS_PRESETS.get(
            thoroughness, _THOROUGHNESS_PRESETS["standard"]
        ).get(_EXPANSION_DOMAIN, [])
        log.warning(
            "--expand was requested but no model is available to run it. The "
            "%s preset assigns expansion to: %s. Each was disabled, missing "
            "credentials, or drafted this article (the drafting model cannot "
            "propose for it). Configure one of those providers or raise "
            "thoroughness; Section 10 will otherwise be empty because it never "
            "ran, not because there was nothing to propose.",
            thoroughness,
            ", ".join(wanted) or "no model",
        )

    if not assignments:
        # The reasons matter most here — this is the run that produced nothing.
        for skip_line in assignment_skips:
            log.info(f"  Skipped: {skip_line}")
        log.error(
            "No model assignments could be built. "
            "Check that at least one model has credentials and is enabled."
        )
        sys.exit(1)

    # Calibration filters: restrict the run to a subset so a single cell (e.g.
    # one gpt-5.5 xhigh call) can be measured without the full ensemble.
    if only_model:
        assignments = [a for a in assignments if a[0] == only_model]
        custom_assignments = [a for a in custom_assignments if a[0] == only_model]
    if only_domain:
        assignments = [a for a in assignments if a[1] == only_domain]
        custom_assignments = [a for a in custom_assignments if a[1] == only_domain]
    # What the run should have covered, for the substitution pass below.
    #
    # Normally that is everything the preset asked for, so a domain whose only
    # model was never assigned — the drafter-exclusion case — is repairable and
    # not merely invisible. Under a calibration filter it is what actually got
    # assigned: `--only-domain fact_check` deliberately skips the other four,
    # and substituting for them would defeat the flag.
    if only_model or only_domain:
        expected_domains = {d for _m, d in assignments + custom_assignments}
    else:
        expected_domains = set(_preset_domains(thoroughness))

    if (only_model or only_domain) and not (assignments or custom_assignments):
        # The spelling advice is wrong for exactly one input, and it is an easy
        # one to type: `--only-domain expansion` without `--expand`. The domain
        # name is correct, it was simply never scheduled, and sending the author
        # to check their spelling costs them the one hint that would fix it.
        if only_domain == _EXPANSION_DOMAIN and not expand:
            log.error(
                "--only-domain=expansion needs --expand as well. The expansion "
                "domain is opt-in, so it was never scheduled for this run and "
                "there was nothing for the filter to keep."
            )
        else:
            log.error(
                "No assignments match the calibration filters (--only-model=%r --only-domain=%r). "
                "Check spelling against the configured models and domain names.",
                only_model,
                only_domain,
            )
        sys.exit(1)

    all_assignments = assignments + custom_assignments
    log.info(
        f"Pass 2: Ensemble review — {len(all_assignments)} call(s) "
        f"({len(assignments)} built-in, {len(custom_assignments)} custom), "
        f"thoroughness={thoroughness!r}, "
        f"parallel={pipeline_cfg.get('parallel_review_calls', True)}, "
        f"timeout={task_timeout}s"
    )
    for model_name, domain in assignments:
        log.info(f"  Assigned: {model_name} → {domain}")
    for skip_line in assignment_skips:
        log.info(f"  Skipped: {skip_line}")
    for backfill_line in assignment_backfills:
        log.info(f"  Backfilled: {backfill_line}")

    # What this run will not try to verify. Built from the draft the models are
    # about to see — inline markers live in the text, so it must be the
    # corrected one — plus the handoff and the publication config. Used twice:
    # in the fact-check prompt below, and again on the merged results in
    # `build_report`.
    scope = fact_check_scope.ScopeRules.from_run(corrected_draft, handoff, pub_config)

    # Loaded here rather than after the ensemble, which is where it used to sit.
    # It is only a file read, and having it beforehand is what lets the review
    # models be told which passages were already flagged and survived a
    # revision — otherwise run 20 of an article opens exactly as cold as run 1.
    prior_report, prior_report_path = hist.load_prior_report(
        _history_root(), _history_key(handoff), before_ts=run_start_ts
    )

    # Everything the pipeline measured before this point, handed to the models
    # that are about to review the draft. Withholding it meant six models were
    # asked to fact-check claims whose sources this process already knew were
    # dead.
    review_context = _build_review_context(pre_analysis, prior_report)
    if review_context:
        log.info(
            "Review context: passing %d line(s) of pipeline observations to the "
            "review models (link check, readability, prior findings).",
            review_context.count("\n") - 1,
        )

    # Build runner list — custom domains pass their prompt string directly.
    # Factored into a maker so a substitute call (below) is built exactly the
    # same way as the calls the preset asked for, rather than by a second
    # construction that could drift from this one.
    def _make_runner(model_name, domain, continuation=None):
        return (
            f"{model_name}:{domain}",
            lambda m=model_name, d=domain, ps=custom_prompts.get(domain), c=continuation: (
                _run_domain(
                    m,
                    d,
                    corrected_draft,
                    handoff,
                    pub_config,
                    api_keys,
                    pipeline_cfg,
                    model_configs,
                    prompt_str=ps,
                    scope=scope,
                    review_context=review_context,
                    **({"continuation": c} if c else {}),
                )
            ),
        )

    runners = [
        _make_runner(model_name, domain) for model_name, domain in all_assignments
    ]

    raw_results: dict[str, dict] = {}
    # What --retry-failed loaded, kept so the call log below can tell the
    # results it passed through from the calls this run made.
    prior_results: dict[str, dict] = {}

    if replay_results:
        # Replay: hand back a previously captured ensemble instead of paying for
        # it again. The capture is keyed exactly like raw_results, so everything
        # downstream — re-keying, the call log, consolidation, citations, the
        # report — runs unchanged and unaware.
        raw_results = ensemble_capture.load(replay_results)
        log.info("Pass 2: REPLAY — %s", ensemble_capture.describe(replay_results))
        log.info("No model calls made; this run costs nothing.")
    elif retry_failed_results:
        # Manual gap-fill: make model calls only for the (model, domain) pairs
        # a prior capture marked failed, then merge onto everything that
        # already succeeded. Unlike replay this does cost money — just not for
        # the calls that already worked, which the call log marks as history.
        prior_results = ensemble_capture.load(retry_failed_results)
        names_to_retry = [name for name, r in prior_results.items() if r.get("failed")]
        log.info(
            "Pass 2: RETRY-FAILED — %s", ensemble_capture.describe(retry_failed_results)
        )
        if names_to_retry:
            log.info(
                "Re-attempting %d failed call(s): %s",
                len(names_to_retry),
                ", ".join(sorted(names_to_retry)),
            )
            retried = _run_reviews_for_names(
                names_to_retry, runners, pipeline_cfg, model_configs, task_timeout
            )
        else:
            log.info("No failed calls in the prior capture — nothing to retry.")
            retried = {}
        raw_results = _merge_recovered_results(prior_results, retried)
        still_failed = [name for name, r in raw_results.items() if r.get("failed")]
        log.info(
            "Retry-failed summary: %d attempted, %d still failing out of %d total.",
            len(names_to_retry),
            len(still_failed),
            len(raw_results),
        )
        # Not re-run: a truncated pass's complete buckets are good, and a full
        # call would pay for them again. The continuation pass below asks it
        # for only what it never delivered.
        truncated_in_capture = sorted(
            name
            for name, r in prior_results.items()
            if not r.get("failed")
            and (r.get("truncated") or (r.get("continued") or {}).get("still_missing"))
        )
        if truncated_in_capture and pipeline_cfg.get("continue_truncated_passes", True):
            log.info(
                "%d pass(es) in the capture were cut off at their output-token "
                "ceiling and get a continuation call, not a re-run: %s",
                len(truncated_in_capture),
                ", ".join(truncated_in_capture),
            )
    elif pipeline_cfg.get("parallel_review_calls", True):
        raw_results = _run_reviews_in_parallel(
            runners, pipeline_cfg, model_configs, task_timeout
        )
    else:
        for name, fn in runners:
            try:
                raw_results[name] = fn()
            except Exception as e:
                log.error(f"Review pass {name} raised exception: {e}")
                raw_results[name] = {
                    "failed": True,
                    "error": str(e),
                    "model": "unknown",
                    "tokens": {},
                    "_model": name.split(":")[0],
                    "_domain": name.split(":", 1)[1] if ":" in name else name,
                }

    # Replay makes no model calls at all, so there is nothing to recover.
    # Applies to the parallel, serial, and retry-failed branches above alike —
    # each of them can strand the same kind of transient failure.
    if not replay_results and pipeline_cfg.get("recovery_passes", 1) > 0:
        raw_results = _recover_failed_calls(
            raw_results, runners, pipeline_cfg, model_configs, task_timeout
        )

    # Recovery retries the model that failed. When that model is the only one
    # assigned to a domain and it is failing rather than flaking, retrying it
    # cannot bring the domain back — so a domain still empty at this point gets
    # a different provider instead. Skipped on replay, which makes no calls.
    if not replay_results:
        raw_results = _substitute_for_empty_domains(
            raw_results,
            _make_runner,
            pipeline_cfg,
            model_configs,
            api_keys,
            task_timeout,
            drafting_model=drafting_model,
            # What the preset asked for, so a domain whose only model was never
            # assigned is repairable too, not just one whose model failed.
            expected_domains=expected_domains,
        )

    # A pass cut off at its output ceiling gets one follow-up call for the
    # buckets it never delivered. After recovery and substitution, so a
    # recovered or substitute call that was cut off is covered too, and on
    # --retry-failed for the capture's truncated passes as well. Skipped on
    # replay: a replayed result is history, and a replay makes no calls.
    continued_from: dict[str, dict] = {}
    if not replay_results:
        raw_results, continued_from = _continue_truncated_passes(
            raw_results, _make_runner, pipeline_cfg, model_configs, task_timeout
        )

    # Hold the raw ensemble output for capture. Written next to the report once
    # the save path is known, so a later run can replay this one for free.
    captured_raw_results = dict(raw_results)

    # Write the capture now, before any post-ensemble step can crash the
    # process. A native fault later on (for example in lxml under trafilatura
    # during the quote check, which no try/except can catch) previously took
    # the paid ensemble with it, because the capture was written only after
    # the report was saved. The file lands beside where the report will go,
    # under the report's own name, and is a valid capture on its own. It is
    # not a run: no `_report.json` exists until the report is saved, so history
    # readers, which look for reports, never count it. Skipped on replay, as
    # below.
    if not replay_results and captured_raw_results:
        early_cap_path = ensemble_capture.capture_path_for(
            Path(_history_root())
            / hist._slug(_history_key(handoff))
            / f"run_{run_number}_{run_start_ts.strftime('%Y%m%d_%H%M%S')}_report.json"
        )
        if ensemble_capture.save(
            early_cap_path,
            captured_raw_results,
            article_title=article_title,
            run_number=run_number,
        ):
            log.info(f"Ensemble captured early: {early_cap_path}")

    # Re-key results as {(model_name, domain): result}
    results: dict[tuple[str, str], dict] = {}
    for result in raw_results.values():
        model_name = result.get("_model", "unknown")
        domain = result.get("_domain", "unknown")
        results[(model_name, domain)] = result

    # Build API call log. Each entry also carries the calibration inputs (effort,
    # the timeout budget that was actually applied, and the draft size) so the
    # report is a self-contained record for retuning configs/timeouts.yaml — no
    # cross-referencing other files needed.
    #
    # On a failed call whose adapter captured the raw response text (e.g.
    # "Malformed JSON response"), a redacted/truncated excerpt is kept in the
    # report so the failure is diagnosable after the fact. The full `raw` field
    # is never persisted — only a bounded excerpt, and only on failure.
    def _raw_excerpt(raw):
        return redact.truncate_excerpt(redact.redact_url_keys(raw))

    api_call_log = []
    for (model_name, domain), result in results.items():
        status_ok = not result.get("failed")
        model_tag = result.get("model", model_name)
        if result.get("fallback_from"):
            model_tag = f"{model_tag} [FALLBACK from {result['fallback_from']}]"
        grounding = " [grounded]" if result.get("grounding_available") else ""
        mcfg = (
            model_configs.get(model_name)
            if isinstance(model_configs.get(model_name), dict)
            else {}
        )
        # What the pass ran at, not what the config spelled out: a claude model
        # that thinks with no effort set ran at high, and this field sits beside
        # the ceiling and budget sized for that. Read off the model that
        # answered, since a fallback need not think the way the primary does.
        # Only the key the provider's request reads (claude's `effort`, the
        # others' `reasoning_effort`): the client drops the other spelling, so a
        # value under it never ran and must not be filed as though it had.
        effort_key = output_tokens.effort_key(model_name)
        configured = mcfg.get(effort_key) if effort_key else None
        if (
            model_name == "claude"
            and isinstance(configured, str)
            and configured.lower() == "none"
        ):
            # Not sent: litellm drops a claude "none", so the pass ran with no
            # effort, exactly as unset (output_tokens.effort_none_warnings).
            configured = None
        effort = (
            configured
            or output_tokens.effort_when_unset(
                model_name, result.get("model") or (mcfg or {}).get("model")
            )
            or "none"
        )
        budget = _call_budget(model_name, domain, mcfg)
        elapsed = result.get("elapsed_seconds")
        out_tokens = (result.get("tokens") or {}).get("completion")
        timed_out = "timed out" in str(result.get("error", "")).lower()
        # The entry's tokens and ceiling are the first call's, so its status is
        # too: a pass a continuation call repaired was still cut off, and the
        # calibration record must say so. The follow-up is in `continuations`.
        continued = (
            result.get("continued")
            if isinstance(result.get("continued"), dict)
            else None
        )
        truncated = bool(result.get("truncated")) or continued is not None
        # A call that succeeded and returned a schema-valid payload with nothing
        # in it is a third outcome, and the status line is where a reader looks
        # to see whether a pass ran. Same predicate consolidation uses to build
        # the end-of-run `empty_results` warning, so the two cannot disagree —
        # they did until now, and the earlier line is the one people read.
        is_empty = (
            status_ok
            and not result.get("skipped")
            and consolidation.result_is_empty(result)
        )
        status = (
            "empty"
            if is_empty
            else "ok"
            if status_ok and not truncated
            else "partial"
            if status_ok and truncated
            else ("timeout" if timed_out else "failed")
        )
        headroom = (
            round(budget - elapsed, 1)
            if (budget is not None and elapsed is not None)
            else None
        )
        # The output ceiling the call was actually sent — the token-side twin
        # of the timeout budget. None for the providers that send none.
        ceiling = result.get("max_tokens")
        log_entry = {
            "pass": f"{model_name}:{domain}",
            "model": f"{model_tag}{grounding}",
            "failed": not status_ok,
            "truncated": truncated,
            "tokens": result.get("tokens", {}),
            "elapsed_seconds": elapsed,
            "error": result.get("error") if not status_ok else None,
            # calibration fields
            "effort": effort,
            "timeout_budget_seconds": budget,
            "headroom_seconds": headroom,
            "max_tokens": ceiling,
            # Why the provider stopped, as the client read it ("stop",
            # "length", ...). None on a capture from before it was recorded,
            # and on a failure that never reached a stop.
            "finish_reason": result.get("finish_reason"),
            "char_count": char_count,
            "status": status,
        }
        # Billable searches, beside the tokens: present only on a call that
        # could search, and None where the provider did not say how many.
        if "searches" in result:
            log_entry["searches"] = result["searches"]
        # What the provider itself billed, where it says (Perplexity's Agent
        # API): beside the tokens so the table's figure can be checked.
        if result.get("provider_cost_usd") is not None:
            log_entry["provider_cost_usd"] = result["provider_cost_usd"]
        if result.get("discarded_attempts"):
            log_entry["discarded_attempts"] = result["discarded_attempts"]
        # A grounded answer that did not parse and was reformatted with search
        # off. Its tokens are already in `tokens`; this says they are there.
        if result.get("json_repair"):
            log_entry["json_repair"] = result["json_repair"]
        # How long each stream went silent, before and after real output — the
        # numbers the socket budgets bound. See ci_core.llm.client._StreamTiming.
        if result.get("stream_timing"):
            log_entry["stream_timing"] = result["stream_timing"]
        # The follow-up calls a truncated pass got, each billed on its own by
        # cost.calculate. Copied, because the replayed marking below is this
        # run's bookkeeping and must not leak into the capture.
        pass_name = f"{model_name}:{domain}"
        if result.get("continuations"):
            log_entry["continuations"] = [
                dict(c) for c in result["continuations"] if isinstance(c, dict)
            ]
        # A pass this run continued is a new object; whether its first call is
        # history depends on the one it replaced.
        before_continuing = continued_from.get(pass_name, result)
        if replay_results or prior_results.get(pass_name) is before_continuing:
            # These token counts came out of a capture file — they are the
            # captured run's spend, not this one's. A replay re-reports its
            # whole capture; --retry-failed re-reports each result it passed
            # through untouched, which is still the very object it loaded.
            # Anything this run re-attempted, recovered or substituted is a new
            # one. Marked so the cost summary can separate history from what
            # this run actually bought. Without it a replay reported the
            # capture's total as its own, and a --retry-failed run billed every
            # call that had already worked, with any attempts those calls had
            # discarded (2026-09-18, in the end-to-end suite's stubs: $0.0315
            # incurred for one $0.0045 retry).
            log_entry["replayed"] = True
            if "searches" not in log_entry and _capture_could_have_searched(
                model_name, result
            ):
                # Captured before calls recorded their searches (PR #230). It
                # may have searched, and nothing says how often, so the replay
                # calls its total "at least" rather than "exact".
                log_entry["searches"] = None
            if pass_name in continued_from:
                # --retry-failed continued a pass it loaded: the first call is
                # the capture's spend, the follow-up this run's. A continuation
                # that arrived in the capture stays history with its entry.
                already = len(continued_from[pass_name].get("continuations") or [])
                for record in log_entry.get("continuations", [])[already:]:
                    record["replayed"] = False
        if (not status_ok or truncated) and result.get("raw"):
            log_entry["raw_excerpt"] = _raw_excerpt(result["raw"])
        if not status_ok and result.get("error_body"):
            # Adapters already redact/truncate this via redact.capture_error_body()
            # before returning it, so it's safe to persist as-is.
            log_entry["error_body_excerpt"] = result["error_body"]
        api_call_log.append(log_entry)
        # Machine-facing structured record — one grep-able line per call, persisted
        # to pipeline_history/pipeline_<date>.log for cross-run calibration analysis.
        # first_byte/max_gap, then max_tokens, are appended rather than
        # interleaved so the first nine fields keep their positions for anything
        # that splits the line.
        first_byte, max_gap = _calibration_timing(result.get("stream_timing"))
        log.info(
            "[CALIBRATION] model=%s domain=%s effort=%s chars=%s budget=%ss "
            "elapsed=%ss out_tokens=%s status=%s headroom=%ss "
            "first_byte=%s max_gap=%s max_tokens=%s",
            model_tag.split(" ")[0],
            domain,
            effort,
            char_count,
            budget,
            elapsed,
            out_tokens,
            status,
            headroom,
            first_byte,
            max_gap,
            # "-" for none sent, the way first_byte/max_gap write an absence.
            ceiling if ceiling else "-",
        )
        if is_empty:
            # Deliberately a warning, and deliberately not the word "OK". This
            # is the line that told a reader argument_integrity had three
            # voters on the 2026-09-09 honda-navigation run when it had two.
            # The end-of-run block says the same thing at more length; this one
            # has to survive being the only line anyone sees.
            also_truncated = " (response was also truncated)" if truncated else ""
            log.warning(
                f"  {model_name}:{domain}: EMPTY — well-formed response with no "
                f"findings; contributed nothing{also_truncated} "
                f"({result.get('elapsed_seconds', '?')}s, {model_tag}{grounding})"
            )
        elif status_ok and not truncated:
            log.info(
                f"  {model_name}:{domain}: OK "
                f"({result.get('elapsed_seconds', '?')}s, {model_tag}{grounding})"
            )
        elif status_ok and truncated:
            against = f" against a {ceiling}-token ceiling" if ceiling else ""
            if continued is None:
                outcome = "complete findings kept, the rest lost"
            else:
                recovered = continued.get("recovered_buckets") or []
                missing = continued.get("still_missing") or []
                outcome = "complete findings kept; a follow-up call " + (
                    f"delivered {', '.join(recovered)}"
                    if recovered
                    else "delivered nothing"
                )
                if missing:
                    outcome += f"; still missing {', '.join(missing)}"
            log.warning(
                f"  {model_name}:{domain}: PARTIAL — cut off at the output-token "
                f"ceiling after {out_tokens} output tokens{against}; {outcome}"
            )
            if "raw_excerpt" in log_entry:
                log.debug(
                    f"  {model_name}:{domain}: raw response excerpt:\n"
                    f"{log_entry['raw_excerpt']}"
                )
        else:
            log.warning(
                f"  {model_name}:{domain}: FAILED — {result.get('error', 'unknown error')}"
            )
            if "raw_excerpt" in log_entry:
                log.debug(
                    f"  {model_name}:{domain}: raw response excerpt:\n"
                    f"{log_entry['raw_excerpt']}"
                )
            if "error_body_excerpt" in log_entry:
                log.debug(
                    f"  {model_name}:{domain}: error body excerpt:\n"
                    f"{log_entry['error_body_excerpt']}"
                )

    report_baseline_warning = None
    all_failed = all(r.get("failed") for r in results.values())
    if all_failed and pipeline_cfg.get("abort_if_all_provider_calls_fail", False):
        log.error("All review model calls failed. Aborting.")
        sys.exit(1)

    if prior_report is None and run_number > 1:
        log.warning(
            f"No earlier report found for '{article_title}', but the handoff declares "
            f"run {run_number} — continuity tracking (claim/structure delta, "
            "consensus-flag carryover) is being skipped for this run, same as a first "
            "run. If this article was actually reviewed before, check that the "
            "handoff's 'Article:' title matches the prior run exactly — history is "
            "kept per article title."
        )
    elif prior_report is not None:
        log.info(f"Comparing against prior run: {Path(prior_report_path).name}")
        # A baseline that was itself missing model passes makes the delta
        # unreadable. On 2026-08-12 the comparison ran against a run whose five
        # OpenAI passes had all failed on a dead API key, so nine "new consensus
        # flags" were mostly OpenAI voting for the first time — with the draft
        # unchanged at 0.0% word change, and a "re-run after editing"
        # recommendation on top. Name it, so the numbers below are read as a
        # coverage difference rather than as movement in the article.
        prior_failures = prior_report.get("model_failures") or []
        if prior_failures:
            log.warning(
                "Baseline run was incomplete — %d pass(es) failed in it (%s). "
                "Findings that look new may simply be those models voting for "
                "the first time; treat the delta as indicative, not as movement "
                "in the draft.",
                len(prior_failures),
                ", ".join(prior_failures),
            )
            report_baseline_warning = (
                f"Baseline run {Path(prior_report_path).name} was itself missing "
                f"{len(prior_failures)} model pass(es) ({', '.join(prior_failures)}). "
                f"New findings below may be those models voting for the first time "
                f"rather than changes in the draft."
            )
        else:
            report_baseline_warning = None

    # Tag ensemble config with thoroughness for the report
    ensemble_cfg_tagged = {
        **ensemble_cfg,
        "thoroughness": thoroughness,
        # The preset the operator actually chose, so the report names the thing
        # they set rather than only the thoroughness it implies. The two are
        # not interchangeable: `economy` and `standard` are both thoroughness
        # `standard`, and they run very different ensembles.
        "cost_preset": pipeline_cfg.get("cost_preset"),
        # Preset order first, then anything else that ran (custom domains).
        # Scoped by the calibration filter above, so `--only-domain fact_check`
        # reports a one-domain run rather than four domains nobody reviewed.
        "preset_domains": [
            d for d in _preset_domains(thoroughness) if d in expected_domains
        ]
        + sorted(expected_domains - set(_preset_domains(thoroughness))),
        "backfilled_assignments": assignment_backfills,
    }

    # What still never ran, after recovery and substitution have both tried.
    # Passed to the report because nothing else in it records the difference
    # between "no model reviewed this" and "every model reviewed it and the
    # draft was clean" — both render as an empty section.
    domains_not_run = _domains_never_attempted(
        results, expected_domains, drafting_model
    )

    # Read the page behind every fact-check verdict's quote (issue #344), before
    # consolidation so Sections 1, 2 and 9 and the contradiction list all see
    # the same buckets. Skipped offline: it is a network pass, and an empty
    # answer changes nothing downstream. Best-effort for the same reason as the
    # reproducibility pass below: it must never take down a run that has
    # already paid for its findings.
    #
    # One page cache per run, shared with Section 9 below so a cited page is
    # fetched once (issue #356). A local, never stored: a replay or a second run
    # starts from an empty one.
    from .adapters.citation.page_cache import PageCache

    page_cache = PageCache()
    quote_checks, quote_summary = {}, None
    if not offline and pipeline_cfg.get("quote_check", True):
        from .adapters.citation import quote_check

        try:
            quote_checks, quote_summary = quote_check.check_quotes(
                results, cache=page_cache
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("Quote check unavailable: %s", exc)
            quote_checks = {}

    log.info("Consolidating review report")
    report = consolidation.build_report(
        article_title=article_title,
        publication_name=publication_name,
        run_number=run_number,
        corrected_draft=corrected_draft,
        lt_result=lt_result,
        results=results,
        ensemble_cfg=ensemble_cfg_tagged,
        api_call_log=api_call_log,
        prior_report=prior_report,
        prior_report_path=prior_report_path,
        primary_claim=handoff.get("primary_claim", ""),
        fact_check_scope=scope,
        domains_not_run=domains_not_run,
        drafted_with=_declared_drafter(handoff, pipeline_cfg),
        own_site_url=(pub_config.get("wordpress") or {}).get("site_url"),
        quote_checks=quote_checks,
    )
    if quote_summary:
        report["quote_check"] = quote_summary

    # A replay is a code test over captured results, and it lands in the
    # _replay/ quarantine tree rather than the article's real history (see
    # save_run below). Reproducibility has to read the same tree it writes: a
    # replay compared against the live run its capture came from would rediscover
    # its own findings and report near-perfect reproduction, which is the one
    # number this whole feature exists to stop the report from implying.
    history_root = (
        str(Path(_history_root()) / "_replay") if replay_results else _history_root()
    )

    # Measure this run against every earlier run of the same draft under the
    # same ensemble configuration. Those runs are already on disk and already
    # paid for, so the Nth run of a draft gets the benefit of the previous N-1
    # for free — no extra model calls, no extra spend. Without it the report
    # presents one non-deterministic run's findings as a definitive list.
    #
    # Best-effort by construction: a history directory that cannot be read must
    # degrade to "not measured for this draft" in the report, never take down a
    # run that has already spent money on its findings.
    try:
        reproducibility.annotate(
            report,
            history_root,
            _history_key(handoff),
            before_ts=run_start_ts,
        )
        repro_runs = (report.get("reproducibility") or {}).get("comparable_run_count")
        if repro_runs:
            log.info(
                "Reproducibility: compared against %d earlier run(s) of this "
                "draft (free — read from pipeline_history/)",
                repro_runs,
            )
        else:
            log.info(
                "Reproducibility: no comparable earlier run of this draft; "
                "findings in this report are unverified single-run output"
            )
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("Reproducibility context unavailable: %s", exc)

    # Pass 3: Citation resolution — extract factual claims from fact-check results
    #
    # Deliberately NOT gated on citation_sources. The known_url path never reads
    # that list — _resolve_one branches to _resolve_known_url and returns before
    # the adapter loop — so gating the whole pass on it meant a publication with
    # no matching adapter silently lost all citation verification, including the
    # publication-agnostic half. Every shipped adapter is US-specific and most
    # are Illinois/energy-specific, so that is the common case for a second user,
    # not an edge case. The adapter loop itself is still skipped when the list is
    # empty; see resolve_citations.
    _finish_link_archive_lookups(link_archive_lookups, pre_analysis.get("links"))
    citation_sources = pub_config.get("citation_sources", [])
    log.info(
        "Pass 3: Citation resolution (%d source adapter(s) configured)",
        len(citation_sources),
    )
    from .adapters.citation.resolver import resolve_citations
    from .adapters.citation import reask as citation_reask

    fact_check = report.get("section_2_fact_check") or {}
    _record_fact_check_degradation(report, results)
    _record_impersonation_degradation(report, pre_analysis)
    claims = _collect_citation_claims(fact_check, corrected_draft)
    if offline:
        # Claim collection above still runs — it is pure parsing over the draft
        # and the fact-check section, and it is the part that changes. Only the
        # network resolution below is skipped.
        log.info(
            "Offline: %d claim(s) collected, resolution skipped "
            "(Section 9 will be empty)",
            len(claims),
        )
        claims = []
    citation_author = (
        (handoff.get("author") or "").strip()
        or (pub_config.get("author_name") or "").strip()
        or None
    )
    # Same threshold the link pass uses (issue #438). Read here, not reused from
    # the link block, because that block is skipped under --offline and
    # link_validation: false while Section 9 still looks snapshots up.
    wayback_stale_days = pipeline_cfg.get("wayback_snapshot_stale_days")
    if wayback_stale_days is not None:
        wayback_stale_days = int(wayback_stale_days)
    if claims:
        # A breaker the link pass tripped half an hour ago is not a reason for
        # every citation to go without its archive lookup (issue #445).
        wayback.reopen_breaker_if_cooled()
        citation_results = resolve_citations(
            claims,
            citation_sources,
            api_keys,
            verification_call_log=api_call_log,
            history_root=_history_root(),
            # Who "I" is. A first-person claim cannot be checked against a page
            # without it. Told nothing, the verifier bound "I" to the first
            # person it found and offered a stranger's family as evidence; told
            # only not to guess, it answered not_addressed against a page
            # carrying the author's own bio. Both measured 2026-09-04 against
            # fd-ix.com/about/team/, where the author is in fact listed.
            #
            # The handoff's own "Author:" line wins, so a guest or co-authored
            # piece is not attributed to the publication's usual byline; the
            # publication default covers everything else, including --raw-draft,
            # which carries no metadata at all.
            author=citation_author,
            capture_settings=pipeline_cfg.get("wayback_capture"),
            stale_days=wayback_stale_days,
            page_cache=page_cache,
        )
        verified_count = sum(
            1 for r in citation_results if r.get("verification") == "checksum"
        )
        pointer_count = sum(
            1 for r in citation_results if r.get("verification") == "pointer"
        )
        unverifiable_count = sum(
            1 for r in citation_results if r.get("verification") == "unverifiable"
        )
        # Fetched, read, and found not to support the claim. Counted explicitly
        # rather than falling into the "unresolved" remainder below, which is
        # meant to hold claims no adapter could even attempt.
        refuted_count = sum(
            1 for r in citation_results if r.get("verification") == "content_mismatch"
        )
        # Read in part, claim not found in that part. Counted on its own line
        # so it is never mistaken for a refutation: the number here is a
        # reading limit, not a finding.
        partial_count = sum(
            1 for r in citation_results if r.get("verification") == "partial_read"
        )
        log.info(
            "Citations: %d claim(s), %d verified, %d read but NOT supporting "
            "the claim, %d read in part with the claim not found in the part "
            "read, %d pointer-only, %d could not be read, %d unresolved",
            len(claims),
            verified_count,
            refuted_count,
            partial_count,
            pointer_count,
            unverifiable_count,
            len(claims)
            - verified_count
            - pointer_count
            - unverifiable_count
            - refuted_count
            - partial_count,
        )

        # Pass 3b — hand each refutation back to the model that asserted it.
        #
        # `resolve_citations` returns results in claim order, so the asserting
        # model is joined on here rather than threaded through the resolver's
        # normalise/parallel path, which takes a claim string and knows nothing
        # about who produced it.
        for _claim, _result in zip(claims, citation_results):
            if not _result.get("source_model"):
                _result["source_model"] = _claim.get("source_model", "")

        if not offline and pipeline_cfg.get("citation_reask", True):
            asked = citation_reask.reask_refuted(
                citation_results,
                api_keys=api_keys,
                model_configs=model_configs,
                call_log=api_call_log,
                limit=int(
                    pipeline_cfg.get(
                        "citation_reask_limit", citation_reask.DEFAULT_REASK_LIMIT
                    )
                ),
                author=citation_author,
            )
            if asked:
                # An alternative source the model proposed is a suggestion, not
                # a citation. It goes back through the same resolution the
                # original URL failed, so what reaches the report is what the
                # page was found to say rather than what the model said it says.
                pending = citation_reask.proposed_source_claims(citation_results)
                if pending:
                    log.info(
                        "Citations: re-checking %d model-proposed source(s)",
                        len(pending),
                    )
                    checked = resolve_citations(
                        [entry for _r, entry in pending],
                        citation_sources,
                        api_keys,
                        verification_call_log=api_call_log,
                        history_root=_history_root(),
                        author=citation_author,
                        capture_settings=pipeline_cfg.get("wayback_capture"),
                        page_cache=page_cache,
                        stale_days=wayback_stale_days,
                    )
                    citation_reask.attach_source_checks(pending, checked)
                log.info(
                    "Citations: %d refuted claim(s) handed back to the asserting "
                    "model, %d proposed a different source",
                    asked,
                    len(pending),
                )
    else:
        citation_results = []
        log.info("Citations: no actionable claims to resolve")
    cache_stats = page_cache.stats()
    if cache_stats["fetched"] or cache_stats["reused"]:
        log.info(
            "Page cache: %d page fetch(es) made, %d more request(s) served from "
            "the quote check's and earlier claims' reads",
            cache_stats["fetched"],
            cache_stats["reused"],
        )
    report["section_9_citations"] = citation_results

    # Every URL in the Sources list, not only the claim citations that resolved.
    # Pass 3 archives those; this archives the rest (data queries no claim names,
    # pages the relevance check read as not supporting the claim) and records
    # the status of every one. Same machinery as --archive-only, without its
    # CDX second opinion, which is too slow for a full review (#305).
    # Only when the draft has a citation block, so a draft without one carries no
    # new field (and the golden report stays as it was).
    if not offline and pipeline_cfg.get("archive_all_sources", True):
        source_archive = _archive_remaining_sources(
            handoff.get("draft") or corrected_draft,
            citation_results,
            pre_analysis.get("links"),
            api_keys,
            pipeline_cfg.get("wayback_capture"),
        )
        if source_archive is not None:
            report["source_archive"] = source_archive
        unsent = _unsent_archive_note(citation_results, source_archive)
        if unsent is not None:
            report["archive_unsent"] = unsent
        # Now, while the author can still change a source: pages that may not
        # be archivable, and copies older than what is cited.
        warnings = archive_warnings.find(
            list(citation_results or []) + (report.get("source_archive") or []),
            draft=handoff.get("draft") or corrected_draft,
            links=pre_analysis.get("links"),
        )
        if warnings:
            report["archive_warnings"] = warnings
            for line in archive_warnings.lines(warnings):
                log.warning(line)

    # With a deferral open the unfinished work is queued when the pass after
    # this review is started; without one, what was tried inline is.
    if not offline and archive_deferral.active() is None:
        _queue_unfinished(
            list(citation_results or []) + (report.get("source_archive") or []),
            config_dir,
            publication_name,
        )

    # One net status per claim, built here and only here: after consolidation
    # (Section 2 is final) and after citation resolution and re-ask (Section 9
    # is final). Every reader — the Section 2 entries, the console line below,
    # and later the worklist — takes it from the report rather than deriving its
    # own, which is how four places came to disagree about one claim (#338).
    report["claim_ledger"] = claim_status.build_claim_ledger(
        report, author_hosts=claim_status.author_hosts(pub_config)
    )
    claim_status.annotate_fact_check(
        report.get("section_2_fact_check"), report["claim_ledger"]
    )
    log.info(claim_status.summary_line(report["claim_ledger"]))

    # Every URL the expansion pass proposed, checked. Cheap (HEAD requests, no
    # model calls) and it runs whenever the pass ran.
    expansion = report.get("section_10_expansion") or {}
    if expansion:
        # Stamped into the report rather than read from the constant at render
        # time, so a report saved today still says which ceiling its models
        # were actually given after the constant moves.
        expansion["max_per_bucket"] = _EXPANSION_MAX_PER_BUCKET
        _verify_expansion_urls(expansion, offline=offline)
        _verify_expansion_sources(expansion, api_keys, api_call_log, offline=offline)
        _flag_expansion_reuse(expansion)
        checks = expansion.get("url_check", {})
        # Every tier by name. Spelled out rather than summarised because this
        # line is what cross-run analysis reads later, and because the version
        # that said "%d did not" went on reading a count the tier split had
        # renamed away — logging a confident "0 did not" on a run with two dead
        # links. A stale key in a log line fails silently and reads as fact.
        log.info(
            "Expansion: %d proposal(s) across %d bucket(s) from %s; URLs "
            "%d resolved, %d archived, %d blocked, %d dead, %d not citable, "
            "%d lead(s) with no URL",
            sum(
                len(expansion.get(b) or [])
                for b in (*_EXPANSION_URL_BUCKETS, "topics", "angles")
            ),
            4,
            ", ".join(expansion.get("models") or []) or "no model",
            checks.get("resolved", 0),
            checks.get("archived", 0),
            checks.get("blocked", 0),
            checks.get("missing", 0),
            checks.get("not_citable", 0),
            checks.get("no_url", 0),
        )

    # The SEO calls happened back in pre-analysis, before this list existed.
    # Fold their cost in here so each lands in cost_summary under its own pass
    # name rather than going untracked.
    for seo_call in (seo_suggestion_call, seo_content_call):
        if seo_call is not None:
            api_call_log.append(seo_call)

    # Cost tracking
    cost_summary = cost_analysis.calculate(api_call_log)
    report["cost_summary"] = cost_summary
    # Spend the provider billed that this run has no number for. Each makes
    # the total a floor.
    unpriced = []
    uncosted_continuations = cost_summary.get("uncosted_continuation_calls", 0)
    uncosted_retries = cost_summary.get("uncosted_calls", 0) - uncosted_continuations
    if uncosted_retries:
        # Retried attempts the provider billed for and this run cannot price,
        # because a stalled stream reports no usage.
        unpriced.append(
            f"{uncosted_retries} retried attempt(s) "
            f"were billed by the provider with no usage reported"
        )
    if uncosted_continuations:
        unpriced.append(
            f"{uncosted_continuations} continuation call(s) may have been billed "
            f"with no usage reported"
        )
    if cost_summary.get("unmeasured_search_calls"):
        unpriced.append(
            f"{cost_summary['unmeasured_search_calls']} attempt(s) that could "
            f"search did not report how many searches they ran"
        )
    if cost_summary.get("unpriced_searches"):
        unpriced.append(
            f"{cost_summary['unpriced_searches']} search(es) ran on a model "
            f"with no search fee in pricing.yaml"
        )
    if not cost_summary["pricing_known"]:
        cost_basis = "estimated — some model prices unknown"
    elif unpriced:
        cost_basis = "at least — " + "; ".join(unpriced)
    else:
        cost_basis = "exact"
    log.info("Estimated cost: $%.4f (%s)", cost_summary["total_usd"], cost_basis)
    if cost_summary.get("search_units"):
        log.info(
            "Search and grounding fees: $%.4f of that, for %d billed unit(s) at "
            "list price, before any free allowance.",
            cost_summary["total_search_usd"],
            cost_summary["search_units"],
        )
    if cost_summary.get("discarded_calls"):
        refused = cost_summary.get("refused_calls", 0)
        log.info(
            "Retries: %d attempt(s) discarded and re-run; %d of them had usage "
            "the cost above includes%s.",
            cost_summary["discarded_calls"],
            cost_summary["discarded_calls"] - uncosted_retries - refused,
            f", and {refused} refused before generating, so cost nothing"
            if refused
            else "",
        )
    if cost_summary.get("continuation_calls"):
        log.info(
            "Continuations: %d follow-up call(s) for passes cut off at their "
            "output ceiling, $%.4f of the cost above.",
            cost_summary["continuation_calls"],
            cost_summary.get("continuation_usd", 0.0),
        )
    _warn_about_unmetered_refusals(report)

    # Attach pre-analysis
    report["pre_analysis"] = pre_analysis
    # How many archive.org lookups the run asked for and how many it answered
    # itself. The number that matters is `live`: it is what archive.org saw,
    # and what the circuit breaker counts against.
    report["wayback_lookups"] = wayback.lookup_cache_summary()
    wayback.close_lookup_cache()
    # Only when the breaker opened, so a run archive.org never refused carries
    # no new field (and the golden report stays as it was).
    breaker = wayback.breaker_summary()
    if breaker:
        report["wayback_breaker"] = breaker
    # Requests, not URLs: what this run sent archive.org and, with the
    # machine-wide clock, what the whole machine has sent today. Absent when
    # the run sent none.
    archive_requests = wayback.request_summary()
    if archive_requests:
        report["archive_org_requests"] = archive_requests
        log.info(wayback.format_request_summary(archive_requests))
    if report["wayback_lookups"]["lookups"]:
        wl = report["wayback_lookups"]
        not_sent = (
            f", {wl['skipped']} not sent because archive.org's rate limit had "
            f"tripped the circuit breaker"
            if wl["skipped"]
            else ""
        )
        log.info(
            "Wayback lookups: %d asked, %d sent to archive.org, %d answered from "
            "this run, %d from earlier runs%s",
            wl["lookups"],
            wl["live"],
            wl["run_hits"],
            wl["store_hits"],
            not_sent,
        )
    # Pages an origin answered 304 for, and the body bytes that saved it.
    report["page_store"] = page_store_stats()
    close_page_store()
    ps = report["page_store"]
    if ps["stored_hits"] or ps["live"]:
        log.info(
            "Page store: %d page(s) unchanged since an earlier run (304, %.1f MB "
            "not downloaded), %d fetched in full",
            ps["stored_hits"],
            ps["bytes_not_downloaded"] / 1_000_000,
            ps["live"],
        )

    # Fallback warnings
    fallback_warnings = [
        {
            "pass": f"{model}:{domain}",
            "used": r.get("model"),
            "requested": r.get("fallback_from"),
        }
        for (model, domain), r in results.items()
        if r and r.get("fallback_from")
    ]
    if fallback_warnings:
        report["fallback_warnings"] = fallback_warnings

    if report_baseline_warning:
        report["baseline_warning"] = report_baseline_warning

    # Model currency, part two — what the providers themselves say.
    #
    # The registry check at the top of the run knows only what a human last
    # wrote into model_registry.yaml, so by construction it cannot mention a
    # model released after the last audit: "you ran gpt-5.5 and gpt-5.6 shipped
    # last week" is exactly what it is unable to say. This reads the discovery
    # cache — written by `ci-discover`, and refreshed here when
    # live_model_check is on — and reports against the models that actually
    # ran, which is why it happens here rather than beside the registry check.
    #
    # Advisory in every direction: --offline never queries, a check that fails
    # is reported as a check that failed, and nothing about it can fail the run.
    try:
        currency["live"] = live_model_check.check(
            live_model_check.models_that_ran(api_call_log),
            api_keys,
            refresh=pipeline_cfg.get("live_model_check", False) and not offline,
            max_age_hours=pipeline_cfg.get("live_model_check_max_age_hours", 24),
            model_configs=model_configs,
        )
    except Exception as exc:  # noqa: BLE001 — advisory information, never fatal
        log.debug("Live model check failed: %s", exc)
        currency["live"] = {
            "status": "unavailable",
            "newer": [],
            "current": [],
            "unchecked": [],
            "error": str(exc),
        }

    # Attach currency check results so they appear in the saved report JSON
    # and can be rendered by _print_draft_summary.
    report["model_currency"] = currency

    # Which handoff fields were missing, what each one cost this run, and — where
    # the run can infer a candidate — the line to paste into the handoff.
    #
    # Deliberately here, at the end: everything above has already been sent,
    # scored and consolidated, so nothing this produces can reach a model
    # prompt. That ordering is the safeguard, not a convenience. A proposed
    # primary claim the author has not accepted must never be reviewed against
    # as though they had — see handoff_gaps' module docstring.
    gaps = handoff_gaps.assess(
        handoff,
        pub_config=pub_config,
        draft=corrected_draft,
        domains_ran=sorted({domain for (_model, domain) in results}),
        pipeline_cfg=pipeline_cfg,
        has_prior_run=prior_report is not None,
        citations=report.get("section_9_citations") or (),
    )
    # Which committed draft this review read, when it came from a document
    # repository (--github): the repository, the ref, the commit it was pinned
    # to, the round, and each file's blob SHA.
    if handoff.get("document_source"):
        report["document_source"] = handoff["document_source"]
    if gaps:
        report["handoff_gaps"] = gaps
        log.warning(
            "Handoff metadata: %d field(s) missing (%s) — see the report's "
            "'Handoff metadata gaps' section for what each one degraded.",
            len(gaps),
            ", ".join(g["label"] for g in gaps),
        )

    # Mark a replayed run. Its cost figures are the captured run's, carried in
    # the api_call_log — real when they were incurred, but not spent again here.
    # Without this the report reads as though every replay cost money, and any
    # tool summing history would count one run's spend as many.
    if replay_results:
        report["replayed_from"] = str(replay_results)
    # Likewise a --retry-failed run, for the part of its ensemble it carried
    # over. Unlike a replay it is saved in the article's own history, so this
    # is how a reader tells its ``replayed`` entries from a replay's.
    elif retry_failed_results:
        report["retry_failed_from"] = str(retry_failed_results)

    # Saved under the ``history_root`` chosen before consolidation, above. A
    # replay is a code test, not a review of the article. Writing it into the
    # article's own history would give the next real run a replay as its delta
    # baseline, and would count toward the distinct-article totals in
    # ci-voice-patterns. It goes to a sibling tree instead: still exercises the
    # whole save path, still readable, invisible to anything scanning
    # pipeline_history/ for real runs (that scan looks for reports one level
    # down, and finds only the nested _replay/<slug>/ directory).
    deferral = archive_deferral.active()
    archive_deferral.end()
    deferred_items = deferral.items() if deferral is not None else []
    if deferred_items:
        report["archive_followup"] = {
            "urls": len(deferred_items),
            "captures": sum(1 for i in deferred_items if i.get("capture")),
            "comparisons": sum(1 for i in deferred_items if i.get("compare")),
            "lookups": sum(1 for i in deferred_items if i.get("lookup")),
        }

    paths = hist.save_run(
        history_root,
        _history_key(handoff),
        run_number,
        report,
        lt_result.get("change_log", []),
        run_ts=run_start_ts,
    )
    if paths["report_path"]:
        log.info(f"Report saved: {paths['report_path']}")
    if paths.get("markdown_path"):
        log.info(f"Readable review: {paths['markdown_path']}")
    if paths.get("worklist_path"):
        log.info(f"Worklist: {paths['worklist_path']}")
    if deferred_items and paths["report_path"]:
        _start_archive_followup(
            paths["report_path"], deferred_items, config_dir, publication_name
        )
    elif not offline:
        _drain_archive_queue(pipeline_cfg)

    # Capture the raw ensemble beside the report so this run can be replayed.
    # Skipped on a replay: re-writing a capture from a capture adds nothing and
    # would quietly make a copy look like a fresh measurement.
    if paths["report_path"] and not replay_results and captured_raw_results:
        cap_path = ensemble_capture.save(
            ensemble_capture.capture_path_for(paths["report_path"]),
            captured_raw_results,
            article_title=article_title,
            run_number=run_number,
        )
        if cap_path:
            log.info(f"Ensemble captured: {cap_path}")
            log.info(
                f"  Replay it free with:  ci-review --replay {cap_path} "
                f"--draft <handoff> --publication {publication_name} --offline"
            )

    elapsed_total = round(time.monotonic() - t_start, 1)
    _print_draft_summary(
        report,
        delta_cfg,
        elapsed_total,
        markdown_path=paths.get("markdown_path"),
        worklist_path=paths.get("worklist_path"),
    )

    if write_back:
        # Imported here so a run without --write-back never loads the GitHub code.
        from . import github_writeback

        if not paths["report_path"]:
            raise github_writeback.GitHubDocumentsError(
                "The report could not be saved, so there is nothing to write back."
            )
        github_writeback.write_back_after_run(
            paths["report_path"],
            settings=normalize_github_documents(config.get("github_documents")),
            api_keys=api_keys,
            config_dir=config_dir,
        )

    return report


# ---------------------------------------------------------------------------
# Summary printer
# ---------------------------------------------------------------------------


def _keyword_usage_summary(usage):
    """One-line "where this phrase actually appears" summary, or "" if unscanned.

    The absent case is the one worth reading, so it gets said outright rather
    than implied by three "no"s.
    """
    if not usage:
        return ""
    if not usage.get("body_count"):
        return "NOT USED anywhere in the article"

    where = []
    if usage.get("in_title"):
        where.append("title")
    if usage.get("in_opening"):
        where.append("opening")
    headings = usage.get("in_headings") or []
    if headings:
        where.append(f"{len(headings)} heading(s)")
    placement = ", ".join(where) if where else "body only"
    return f"{usage['body_count']}x — {placement}"


def _print_seo_content_review(content_review):
    """Console rendering of the structural findings, under the suggestions."""
    if not content_review:
        return
    if content_review.get("status") != "ok":
        print(
            f"SEO structure review: unavailable — "
            f"{content_review.get('reason', 'unknown reason')}"
        )
        return

    findings = content_review.get("findings") or []
    if not findings:
        print("SEO structure review: nothing flagged")
        return

    print(f"SEO structure review ({len(findings)} finding(s)):")
    for f in findings:
        target = f' "{f["target"]}"' if f.get("target") else ""
        print(f"  [{f['type']}]{target}")
        print(f"    {f['problem']}")
        if f.get("suggestion"):
            print(f"    → {f['suggestion']}")


def _print_seo_suggestions(suggestions):
    """Console rendering of the SEO suggestion block, under the SEO issues.

    Prints the unavailable reason too, rather than nothing: a run whose
    suggestions silently vanished looks identical to one where the pass was
    never wired up.
    """
    if not suggestions:
        return

    status = suggestions.get("status")
    if status != "ok":
        print(
            f"SEO suggestions: unavailable — {suggestions.get('reason', 'unknown reason')}"
        )
        return

    print("SEO suggestions (advisory — none of this is applied automatically):")

    candidates = suggestions.get("keyword_candidates") or []
    if candidates:
        print("  Focus keyword candidates — choose one yourself:")
        for i, c in enumerate(candidates, 1):
            rationale = f" — {c['rationale']}" if c.get("rationale") else ""
            print(f"    {i}. {c['keyword']}{rationale}")
            usage = _keyword_usage_summary(c.get("usage"))
            if usage:
                print(f"       in article: {usage}")

    fields = suggestions.get("fields") or {}
    for name in seo_suggest.FIELD_ORDER:
        field = fields.get(name)
        if not field:
            continue
        label = field.get("label", name)
        if not field.get("value"):
            # Every field reports an outcome: for the OG fields, the default
            # the WordPress push applies; for schema type, Rank Math's own.
            print(f"  {label}: {field.get('default_note', 'not proposed')}")
            continue

        measured = (
            f" ({field['chars']}/{field['limit']} chars)"
            if field.get("limit") is not None
            else ""
        )
        over = " — OVER LIMIT, trim before use" if field.get("over_limit") else ""
        print(f"  {label}{measured}{over}:")
        print(f"    {field['value']}")
        if field.get("rationale"):
            print(f"      {field['rationale']}")
        if field.get("recognized") is False:
            print(
                "      Unrecognized type — confirm Rank Math accepts it before "
                "setting it in the post's Schema tab"
            )
        elif field.get("differs_from_default"):
            print(
                f"      Differs from the configured default: "
                f"{field['configured_default']} — the push does not set "
                f"schema; change it in the post's Rank Math Schema tab"
            )


def _print_live_model_check(live):
    """The providers' own answer about newer models, for the terminal summary.

    Prints nothing when there is nothing to say — a run with no discovery data
    at all should not grow a block explaining that. The one thing it will not
    do is let an empty result read as reassurance: providers that could not be
    checked are named, because "nothing newer found" is only true of the
    providers actually asked.
    """
    if not live:
        return

    newer = live.get("newer") or []
    current = live.get("current") or []
    unchecked = live.get("unchecked") or []
    if not (newer or current or unchecked):
        return

    for finding in newer:
        heads = ", ".join(
            f"{m['model']}"
            + (f" ({m['released']})" if m.get("released") else "")
            + ("" if m.get("price_known") else " [not in pricing.yaml]")
            for m in finding["newer"][:3]
        )
        extra = len(finding["newer"]) - 3
        if extra > 0:
            heads += f", +{extra} more"
        print(
            f"\n{finding['provider']}: ran {finding['model']!r}; "
            f"{finding['provider']} now also offers {heads}"
        )

    if newer:
        # Deliberately not a recommendation. See live_model_check's docstring:
        # newer is not better, and a model pricing.yaml has not caught up with
        # would be costed at the unknown-model fallback rather than its rate.
        print(
            "  Newer is not necessarily better or cheaper — this is what the "
            "provider lists, not advice to switch."
        )

    if unchecked and not (newer or current):
        # The default path: live_model_check is off and nobody has run
        # ci-discover, so there is no provider data at all. One line saying the
        # check did not happen, not a roll-call of every provider — this prints
        # on every single run, and the registry line above already covers what
        # is known about model age.
        print(
            "\nNewer-model check: not run — the built-in registry above is the "
            "only source. `uv run ci-discover` asks your providers directly."
        )
    elif unchecked:
        names = ", ".join(f"{u['provider']} ({u['reason']})" for u in unchecked)
        print(f"\nNot checked for newer models: {names}")

    age = live.get("oldest_check_age_hours")
    if (newer or current) and age is not None:
        source = "refreshed this run" if live.get("refreshed") else "from cache"
        print(f"  (model availability data {source}; oldest entry {age}h old)")


def _reproducibility_line(report):
    """One console line qualifying the section counts printed under it.

    The summary's "Section 1 - Consensus flags: 3" is the number a reader most
    readily mistakes for a property of their draft. It is substantially a
    property of the run: repeat runs of an unedited article reproduce roughly a
    quarter of their findings. The counts stay, with a line above them saying
    what they are.
    """
    repro = report.get("reproducibility") or {}
    runs = repro.get("comparable_run_count") or 0
    if not runs:
        calibration = repro.get("calibration") or {}
        return (
            "\nReproducibility: NOT MEASURED — no earlier run of this draft "
            "and ensemble to compare against. The counts below are one "
            "non-deterministic run; in a "
            f"{calibration.get('runs', 4)}-run test only "
            f"{calibration.get('reproduced_in_3_or_more', 18)} of "
            f"{calibration.get('distinct_findings', 259)} findings recurred in "
            "3+ runs. Re-run the same draft to measure it."
        )
    sections = repro.get("sections") or {}
    found = sum(v.get("findings", 0) for v in sections.values())
    at_least_half = sum(v.get("at_least_half", 0) for v in sections.values())
    degraded = (
        f", {repro['degraded_runs']} of them missing passes"
        if repro.get("degraded_runs")
        else ""
    )
    return (
        f"\nReproducibility: {at_least_half} of {found} findings recurred in "
        f"at least half of {runs} comparable earlier run(s) of this "
        f"draft{degraded}. The counts below are one run's."
    )


def _print_draft_summary(
    report, delta_cfg, elapsed_total=None, markdown_path=None, worklist_path=None
):
    print("\n" + "=" * 60)
    print(f"REVIEW COMPLETE: {report['article_title']}")
    print(f"Run #{report['run_number']} — {report['generated']}")
    if elapsed_total is not None:
        print(f"Total elapsed: {elapsed_total}s")

    ensemble_meta = report.get("ensemble", {})
    thoroughness = ensemble_meta.get("thoroughness", "standard")
    n_calls = len(ensemble_meta.get("assignments", []))
    print(f"Thoroughness: {thoroughness} ({n_calls} model-domain calls)")
    print("=" * 60)

    if report.get("baseline_warning"):
        print(f"\nWARNING: {report['baseline_warning']}")

    if report.get("model_failures"):
        print(f"\nWARNING: {len(report['model_failures'])} model pass(es) failed:")
        details = report.get("model_failure_details") or []
        if details:
            for detail in details:
                elapsed = detail.get("elapsed_seconds")
                after = (
                    f" after {elapsed:.0f}s"
                    if isinstance(elapsed, (int, float))
                    else ""
                )
                print(f"  - {detail['pass']} failed{after}: {detail['error']}")
                if detail.get("section"):
                    print(f"    {detail['section']} is short one model.")
        else:
            print(f"  {', '.join(report['model_failures'])}")

    if report.get("empty_results"):
        print(
            f"\nWARNING: {len(report['empty_results'])} model pass(es) returned "
            f"nothing:"
        )
        for detail in report.get("empty_result_details") or []:
            tokens = detail.get("completion_tokens")
            spent = (
                f" after spending {tokens} completion token(s)"
                if isinstance(tokens, int)
                else ""
            )
            print(f"  - {detail['pass']} returned an empty result{spent}.")
            if detail.get("section"):
                print(f"    {detail['section']} is short one model.")
        print(
            "  A well-formed empty response is not the same claim as "
            "'reviewed and found nothing' — treat these as missing coverage."
        )

    # Truncations, beside failures and empties because they are the same kind
    # of news: a section built from less than the run intended. They were in
    # the per-call log and the report's header, and nowhere in this block — the
    # one people read — so a fact-check cut off before `contradicted` finished
    # the run looking exactly like one that completed.
    if report.get("truncated_results"):
        print(
            f"\nWARNING: {len(report['truncated_results'])} model pass(es) were "
            f"cut off at their output-token ceiling:"
        )
        details = report.get("truncated_result_details") or []
        if details:
            for detail in details:
                used = detail.get("completion_tokens")
                ceiling = detail.get("max_tokens")
                at = f" (ceiling {ceiling})" if ceiling else ""
                spent = f" after {used} output tokens{at}" if used else at
                print(f"  - {detail['pass']} truncated{spent}.")
                missing = detail.get("missing_buckets") or []
                continued = bool(detail.get("continued"))
                if continued:
                    recovered = detail.get("recovered_buckets") or []
                    print(
                        "    Recovered by a follow-up call: "
                        + (", ".join(recovered) if recovered else "nothing")
                        + "."
                    )
                if missing:
                    print(f"    Never arrived: {', '.join(missing)}.")
                cut_in = detail.get("cut_in")
                partway = cut_in and cut_in == detail.get("last_bucket")
                if continued and partway:
                    entries = detail.get("cut_in_entries")
                    after = f" after {entries} entries" if entries is not None else ""
                    print(
                        f"    {cut_in} was cut off partway{after} and may be "
                        "incomplete; it is not asked for again."
                    )
                if detail.get("section") and (missing or partway or not continued):
                    print(f"    {detail['section']} is incomplete for this model.")
        else:
            print(f"  {', '.join(report['truncated_results'])}")
        print(
            "  Complete findings were kept; the rest is missing, not absent "
            "from the draft."
        )

    # Knock-on effects of those failures. Printed adjacent to the failure list
    # because the two are only useful together: "perplexity:fact_check failed"
    # and "9 claims verified" are separately unremarkable, and it is the link
    # between them that tells a reader which numbers below to distrust.
    for degradation in report.get("degradations") or []:
        print(f"\nWARNING: {degradation['detail']}")

    if report.get("fallback_warnings"):
        print(f"\n{'!' * 60}")
        print(
            "WARNING: One or more passes ran on fallback models due to capacity limits."
        )
        print(
            "Results from fallback models may be less thorough than preferred models."
        )
        for fw in report["fallback_warnings"]:
            print(
                f"  {fw['pass']}: ran on '{fw['used']}' (preferred: '{fw['requested']}')"
            )
        print("Re-run when preferred models are available to confirm findings.")
        print("!" * 60)

    currency = report.get("model_currency")
    if currency:
        if currency.get("warnings"):
            print(f"\n{'!' * 60}")
            print("MODEL CURRENCY: Outdated model(s) detected — update user.yaml")
            for w in currency["warnings"]:
                note = f" ({w['note']})" if w.get("note") else ""
                print(
                    f"  {w['provider']}: {w['model']!r} → replace with {w['replacement']!r}{note}"
                )
            print("!" * 60)
        if currency.get("notices"):
            print("\nModel upgrades available (optional):")
            for n in currency["notices"]:
                print(
                    f"  {n['provider']}: {n['model']!r} — {n.get('note') or 'newer: ' + n['newer']}"
                )
        age = currency.get("registry_age_days", 0)
        reg_date = currency.get("registry_date", "unknown")
        if currency.get("registry_warning"):
            print(
                f"\n{'!' * 60}\n"
                f"MODEL REGISTRY is {age} days old (last updated {reg_date}).\n"
                f"Provider APIs change frequently — re-check models, pricing, and\n"
                f"reasoning flags before your next run.  See docs/PROVIDERS.md.\n"
                f"{'!' * 60}"
            )
        elif currency.get("registry_stale"):
            print(
                f"\nNote: model registry last updated {reg_date} ({age} days ago). "
                "Consider re-checking for newer models."
            )
        else:
            print(
                f"\nModel registry: current (last updated {reg_date}, {age} days ago)"
            )

        _print_live_model_check(currency.get("live") or {})

    if report.get("lt_skipped"):
        # Every skip path sets lt_skipped, and this printed the credentials
        # message for any of them — telling an operator whose credentials are
        # sitting in .env and working to go and configure credentials, when the
        # actual cause was grammar_pass: false in the config, or --offline. A
        # saved report from before the reason was recorded has none, and keeps
        # the message it always had.
        why = {
            "disabled": "grammar_pass is set to false in the pipeline config",
            "offline": "--offline was set, and the grammar check is a network call",
        }.get(report.get("lt_skipped_reason"), "no LanguageTool credentials configured")
        print(
            f"\nGrammar pass: skipped ({why} — run a manual Grammarly pass "
            f"before publishing)"
        )
    elif report.get("lt_failed"):
        print("\nWARNING: LanguageTool failed — draft not grammar-corrected")
    else:
        print(
            f"\nLanguageTool: {len(report['lt_corrections_applied'])} corrections applied"
        )

    print(_reproducibility_line(report))
    print(f"\nSection 1 — Consensus flags: {len(report['section_1_consensus'])}")
    fact = report["section_2_fact_check"]
    fact_count = (
        sum(len(v) for v in fact.values() if isinstance(v, list)) if fact else 0
    )
    print(f"Section 2 — Fact check items: {fact_count}")
    # Say it here as well as in the report. This count drops when claims are
    # marked out of scope — several models' verdicts on one claim collapse into
    # a single entry — and a smaller number with no explanation beside it reads
    # as findings having gone missing, which is the failure the whole feature
    # exists to avoid.
    _out_of_scope = (fact or {}).get("out_of_scope") or []
    _held = sum(1 for i in _out_of_scope if i.get("excluded"))
    if _out_of_scope:
        print(
            f"  of which {len(_out_of_scope)} out of scope for verification "
            f"({_held} also held out of Section 9) — see 'Out of scope for "
            f"verification' in the review"
        )
    # The per-claim rollup. A report saved before the ledger existed has none,
    # and this summary also prints saved reports, so the line is conditional.
    if report.get("claim_ledger") is not None:
        print(f"  {claim_status.summary_line(report['claim_ledger'])}")
    print(f"Section 3 — Voice flags: {len(report['section_3_voice'])}")
    print(f"Section 4 — Argument flags: {len(report['section_4_argument'])}")
    print(f"Section 5 — Completeness flags: {len(report['section_5_completeness'])}")

    rt = report["section_6_red_team"]
    if not rt:
        _rt_display = "none"
    elif "most_vulnerable_claim" in rt:
        _rt_display = "3 findings (1 source)"
    else:
        n_src = len(rt)
        _rt_display = f"{n_src * 3} findings ({n_src} sources)"
    print(f"Section 6 — Red team: {_rt_display}")
    print(
        f"Section 7 — Low-confidence flags: {len(report['section_7_low_confidence'])}"
    )

    additional = report.get("section_8_additional", [])
    if additional:
        by_cat: dict[str, int] = {}
        for obs in additional:
            cat = obs.get("category", "unknown")
            by_cat[cat] = by_cat.get(cat, 0) + 1
        cat_summary = ", ".join(f"{c}: {n}" for c, n in sorted(by_cat.items()))
        print(
            f"Section 8 — Cross-model observations: {len(additional)} ({cat_summary})"
        )
    else:
        print("Section 8 — Cross-model observations: 0")

    # Pre-analysis block
    pre = report.get("pre_analysis", {})
    if pre:
        r = pre.get("readability", {})
        if r:
            print(
                f"\nReadability: {r['word_count']} words, {r['sentence_count']} sentences, "
                f"FK grade {r['flesch_kincaid_grade']} ({r['reading_level']}), "
                f"avg sentence {r['avg_sentence_length']} words"
            )
        seo = pre.get("seo", {})
        if seo:
            seo_issues = seo.get("issues", [])
            if seo_issues:
                print(f"SEO issues ({len(seo_issues)}):")
                for iss in seo_issues:
                    print(f"  [{iss['type']}] {iss['detail']}")
            else:
                print("SEO: no issues")
            _print_seo_suggestions(seo.get("suggestions"))
            _print_seo_content_review(seo.get("content_review"))
        links = pre.get("links", [])
        skipped = pre.get("links_skipped_reason")
        if skipped:
            # Said rather than left blank. A run that never checked its links
            # printed nothing here, which is also what a draft with no links
            # prints, and so read as nothing to report.
            why = {
                "disabled": "link_validation is set to false in the pipeline config",
                "offline": "--offline",
            }.get(skipped, skipped)
            print(f"\nLinks: not checked ({why})")
        if links:
            broken = [lk for lk in links if not lk.get("ok")]
            # A link we couldn't read — the origin refused us (401/403/429), we
            # never reached it (timeout, DNS/connection failure), or its
            # certificate failed verification — and that had no archive
            # snapshot to fall back on is likely still a live page, unlike a
            # 404/410, which is confirmed dead. Both count toward "broken" above
            # (we couldn't verify the content either way), but a reader has to
            # treat them differently before acting on the report.
            unread = [lk for lk in broken if lk.get("origin_failure")]
            confirmed_dead = [
                lk for lk in broken if lk.get("status_code") in (404, 410)
            ]
            via_archive = [
                lk for lk in links if lk.get("verified_via") == "wayback_fallback"
            ]
            not_archived = [
                lk for lk in links if lk.get("wayback", {}).get("archived") is False
            ]
            stale_archive = [
                lk
                for lk in links
                if lk.get("wayback", {}).get("snapshot_stale") is True
            ]
            print(f"\nLinks: {len(links)} found", end="")
            if broken:
                print(f", {len(broken)} broken/error", end="")
            if via_archive:
                print(f", {len(via_archive)} recovered via archive", end="")
            if not_archived:
                print(f", {len(not_archived)} not archived", end="")
            if stale_archive:
                print(f", {len(stale_archive)} stale archive", end="")
            print()
            if unread:
                detail = ", ".join(
                    sorted(
                        {
                            wayback.FALLBACK_REASON_LABELS.get(
                                lk["origin_failure"], lk["origin_failure"]
                            )
                            for lk in unread
                        }
                    )
                )
                print(
                    f"  Note: {len(unread)} of the broken link(s) could not be read "
                    f"({detail}) with no archive snapshot to fall back on — likely "
                    "still valid; "
                    "verify manually. This is distinct from a 404, which is "
                    "confirmed dead."
                )
            if confirmed_dead:
                print(
                    f"  Note: {len(confirmed_dead)} of the broken link(s) returned "
                    "404/410 — confirmed gone, and deliberately not substituted with "
                    "an archive copy. These need re-sourcing."
                )
            front_page = [lk for lk in links if lk.get("redirected_to_front_page")]
            if front_page:
                print(
                    f"  Note: {len(front_page)} link(s) redirected to a front page "
                    "or a parent page, so the document may not be there. Open "
                    "them and check; this is not counted as dead."
                )
            for lk in links:
                if lk.get("verified_via") == "wayback_fallback":
                    # Never just "OK": the content came from archive.org, and
                    # which way the origin failed changes what that means.
                    reason = lk.get("origin_failure")
                    label = wayback.FALLBACK_REASON_LABELS.get(reason, reason)
                    status = (
                        f"OK (via archive: {label})" if label else "OK (via archive)"
                    )
                elif lk.get("redirected_to_front_page"):
                    status = "REDIRECTED TO FRONT PAGE"
                elif lk.get("ok"):
                    status = "OK"
                else:
                    status = f"BROKEN ({lk.get('status_code') or lk.get('error', '?')})"
                wb = lk.get("wayback", {})
                age = wb.get("snapshot_age_days")
                if wb.get("is_archive_url"):
                    # The cited link is itself a Wayback snapshot; HTTP status (OK/BROKEN
                    # above) is the functional check. Flag staleness from its own timestamp.
                    stale = " STALE" if wb.get("snapshot_stale") else ""
                    wb_str = (
                        f"archive link{stale} ({age}d)"
                        if age is not None
                        else "archive link"
                    )
                elif wb.get("archived") is False:
                    wb_str = "not archived"
                elif wb.get("snapshot_stale"):
                    wb_str = f"stale archive ({age}d)"
                elif wb.get("archived"):
                    wb_str = f"archived ({age}d)"
                elif wb:
                    # archived is None: the lookup never completed. Rendering
                    # this as blank let it read as "nothing to report", which is
                    # the opposite of true — and the rate limiter's circuit
                    # breaker makes it the common case in a throttled run, so a
                    # whole column of blanks would mean "we stopped asking".
                    wb_str = "archive not checked"
                else:
                    wb_str = ""
                extras = f"  [{wb_str}]" if wb_str else ""
                redirect = (
                    f" → {lk['redirected_to']}" if lk.get("redirected_to") else ""
                )
                print(f"  {status:36s} {lk['url'][:60]}{redirect}{extras}")

    if report.get("api_call_log"):
        print("\nAPI call times  (elapsed / budget — headroom shows timeout margin):")
        for entry in report["api_call_log"]:
            status = (
                "PARTIAL"
                if entry.get("truncated")
                else "OK"
                if not entry["failed"]
                else "FAILED"
            )
            elapsed = (
                f"{entry['elapsed_seconds']}s"
                if entry.get("elapsed_seconds") is not None
                else "?"
            )
            budget = entry.get("timeout_budget_seconds")
            head = entry.get("headroom_seconds")
            budget_str = f"/{budget}s" if budget is not None else ""
            head_str = f"(+{head}s)" if head is not None else ""
            effort = entry.get("effort", "")
            tokens = entry.get("tokens", {})
            tok_str = (
                f"{tokens.get('prompt', 0)}+{tokens.get('completion', 0)} tok"
                if tokens
                else ""
            )
            if "searches" in entry:
                # "?" where the provider did not say how many it ran.
                n = entry["searches"]
                tok_str += f"  {'?' if n is None else n} search(es)"
            print(
                f"  {entry['pass']:30s} {status:6s} {elapsed:>8s}{budget_str:>7s} {head_str:>10s}  "
                f"{entry['model']}  effort={effort}  {tok_str}"
            )

    delta = report.get("delta")
    if delta:
        print("\nDelta from prior run:")
        compared = (delta.get("compared_against") or {}).get("report")
        if compared:
            print(f"  Compared against: {compared}")
        print(f"  Word change: {delta['word_change_pct']}%")
        print(
            f"  Resolved consensus flags: {delta['resolved_consensus_count']}/{delta['prior_consensus_count']}"
        )
        print(f"  New consensus flags: {delta['new_consensus_count']}")
        if delta.get("claim_changed"):
            print("  Primary claim: CHANGED since prior run")
        if delta.get("structure_changed"):
            print("  Heading structure: CHANGED since prior run")
        if consolidation.rerun_recommended(delta, delta_cfg):
            print(
                "\n  RECOMMENDATION: Re-run after editing (significant changes detected)"
            )
        else:
            print(
                "\n  RECOMMENDATION: Draft appears stable — proceed to Grammarly pass"
            )

    # Cost summary
    cost = report.get("cost_summary")
    if cost and report.get("replayed_from"):
        # Say plainly that this number was not spent here. A replay carries the
        # captured run's token counts, so the figure is real history, not a bill.
        incurred = cost.get("incurred_usd", 0.0)
        replayed = cost.get("replayed_usd", cost["total_usd"])
        if incurred:
            # A replay skips the ensemble, not necessarily everything. Anything
            # still live — the SEO passes, citation verification — is real spend,
            # and saying "no model calls made" over the top of it was simply
            # untrue (measured 2026-09-03: two billed Mistral calls under a
            # "$0.0000" line). Use --offline to suppress those too.
            print(
                f"\nCost: ${incurred:.4f} — the ensemble was replayed, but this "
                f"run still made live calls."
                f"\n  (the replayed capture's own run cost ${replayed:.4f})"
                f"\n  Add --offline to skip every pass that reaches the network."
            )
        else:
            print(
                f"\nCost: $0.0000 — replayed from a capture, no model calls made."
                f"\n  (the capture's own run cost ${replayed:.4f})"
            )
    elif cost:
        known_flag = (
            ""
            if cost["pricing_known"]
            else " (estimated — unknown model in pricing table)"
        )
        # A --retry-failed run carries the calls that already worked over from
        # its capture, and their cost is in the total as history. Lead with
        # what this run bought and list only that; the carried calls were paid
        # for by the capture's own run. Any other run carries nothing, and
        # prints exactly as it always has.
        carried = [e for e in cost.get("by_pass") or () if e.get("replayed")]
        spent = cost["incurred_usd"] if carried else cost["total_usd"]
        print(f"\nEstimated cost: ${spent:.4f}{known_flag}")
        search_usd = 0.0
        for entry in cost.get("by_pass") or ():
            if entry["total_usd"] > 0 and not entry.get("replayed"):
                fee = entry.get("search_usd") or 0.0
                search_usd += fee
                print(
                    f"  {entry['pass']:30s}  ${entry['total_usd']:.4f}  {entry['model']}"
                    + (f"  (incl. ${fee:.4f} search fees)" if fee else "")
                )
        if search_usd:
            # Its own line as well as inside each pass, so the fee that used
            # to be missing entirely cannot be mistaken for token spend.
            # Parenthesised like the other notes here: every other line in
            # this block is a pass.
            print(
                f"  (search and grounding fees: ${search_usd:.4f} of that, at "
                f"list price, before any free allowance)"
            )
        if cost.get("unmeasured_search_calls"):
            print(
                f"  ({cost['unmeasured_search_calls']} attempt(s) could search but "
                f"did not report how many searches they ran — those fees are not "
                f"in the total)"
            )
        if cost.get("unpriced_searches"):
            print(
                f"  ({cost['unpriced_searches']} search(es) ran on a model with no "
                f"search fee in pricing.yaml — not in the total)"
            )
        if carried:
            print(
                f"  ({len(carried)} call(s) carried over from the capture were "
                f"not re-run — the capture's own run paid "
                f"${cost['replayed_usd']:.4f} for them)"
            )

    # Contradiction summary
    contradictions = report.get("contradictions", [])
    if contradictions:
        print(f"\n{'!' * 60}")
        print(
            f"FACT-CHECK CONTRADICTIONS: {len(contradictions)} claim(s) confirmed by one model, challenged by another"
        )
        for c in contradictions:
            print(
                f"  [{c['challenge_type'].upper()}] confirmed by {', '.join(c['confirmed_by'])}; "
                f"challenged by {', '.join(c['challenged_by'])}"
            )
            print(f"    Claim: {c['claim'][:100]}")
        print("!" * 60)
    excluded = report.get("contradictions_unsearched_excluded", 0)
    if excluded:
        print(
            f"\n({excluded} more claim(s) were 'unverifiable' only from a model "
            "that did not search on that call; not counted as contradictions.)"
        )

    # Citation resolution summary
    citations = report.get("section_9_citations", [])
    if citations:
        resolved = [c for c in citations if c.get("resolved")]
        # Classified by the same function SECTION 9 uses, so the console and the
        # readable report cannot drift apart again. Doing it separately here was
        # the bug: "resolved" was treated as the dividing line and the remainder
        # called "unresolved", which filed the five citations that were fetched,
        # read, and found NOT to support their claim — they carry resolved=False
        # — alongside the ones no adapter ever attempted, under a line that in
        # the same breath reported "0 could not be verified" (2026-09-03).
        by_disposition = {key: [] for key, _ in DISPOSITIONS}
        for c in citations:
            by_disposition[citation_disposition(c)].append(c)
        verified = by_disposition["checksum"]
        refuted = by_disposition["content_mismatch"]
        partial = by_disposition["partial_read"]
        unverifiable = by_disposition["unverifiable"]
        pointer = by_disposition["pointer"]
        # Every citation is in exactly one bucket, so this is a true remainder
        # and the printed numbers always add up to the total.
        resolution_errors = by_disposition["resolution_error"]
        unresolved = (
            by_disposition["fetch_failed"]
            + by_disposition["no_source"]
            + resolution_errors
        )
        not_archived = [
            c for c in resolved if c.get("wayback", {}).get("archived") is False
        ]
        # Bucketed by what the run established about archiving, not by what it
        # asked for. Counting `submitted` was the old summary's whole answer,
        # and it could not tell a completed capture from one archive.org
        # dropped. Note these are keyed off `resolved`, not `not_archived`: a
        # capture that completed inline flips `archived` to True and would
        # otherwise fall out of every bucket and be reported nowhere.
        by_outcome = {}
        for c in resolved:
            outcome = c.get("wayback", {}).get("archive_outcome")
            if outcome:
                by_outcome.setdefault(outcome, []).append(c)
        newly_archived = by_outcome.get(wayback.ARCHIVE_ARCHIVED, [])
        capture_unknown = by_outcome.get(wayback.ARCHIVE_PENDING, []) + by_outcome.get(
            wayback.ARCHIVE_SUBMITTED, []
        )
        capture_failed = by_outcome.get(wayback.ARCHIVE_CAPTURE_FAILED, [])
        submission_failed = by_outcome.get(wayback.ARCHIVE_SUBMIT_FAILED, [])
        not_submitted = by_outcome.get(wayback.ARCHIVE_NOT_ATTEMPTED, [])
        stale = [c for c in resolved if c.get("wayback", {}).get("snapshot_stale")]
        print(
            f"\nSection 9 — Citations: {len(citations)} claim(s) — "
            f"{len(verified)} verified, {len(refuted)} read but NOT supporting "
            f"the claim, {len(partial)} read in part only (claim not found in "
            f"the part read — a reading limit, not a finding), {len(pointer)} "
            f"pointer-only (not independently verified), {len(unverifiable)} "
            f"could not be read, {len(unresolved)} unresolved"
        )
        if resolution_errors:
            timed_out = sum(
                1 for c in resolution_errors if c.get("error_kind") == "timeout"
            )
            print(
                f"  {len(resolution_errors)} citation(s) did not finish resolving "
                f"({timed_out} timed out, {len(resolution_errors) - timed_out} "
                "raised) — nothing was checked for them; a re-run usually clears it"
            )
        if refuted:
            print(
                f"  {len(refuted)} citation(s) were fetched and read, and the "
                "source does not support the claim it was attached to. These "
                "are the ones to act on — see Section 9."
            )
        from_archive = [
            c for c in resolved if c.get("verified_via") == "wayback_fallback"
        ]
        if from_archive:
            # These were checksummed and verified against archive.org's copy,
            # not the live page. Same tier, weaker provenance — say so rather
            # than folding them into the verified count silently.
            detail = ", ".join(
                sorted(
                    {
                        wayback.FALLBACK_REASON_LABELS.get(
                            c.get("origin_failure"), c.get("origin_failure") or "?"
                        )
                        for c in from_archive
                    }
                )
            )
            print(
                f"  {len(from_archive)} resolved from an archive.org snapshot rather "
                f"than the live source ({detail}) — content checked is the archived copy"
            )
        if newly_archived:
            print(
                f"  {len(newly_archived)} resolved URL(s) archived this run "
                "— snapshot URL recorded against the citation"
            )
        if capture_unknown:
            print(
                f"  {len(capture_unknown)} resolved URL(s) submitted for archiving, "
                "capture NOT confirmed — reported as pending, not as archived"
            )
        if capture_failed:
            print(
                f"  {len(capture_failed)} resolved URL(s) accepted by archive.org "
                "and then failed to capture — still not archived"
            )
        if submission_failed:
            print(
                f"  {len(submission_failed)} resolved URL(s) failed Wayback submission "
                "— still not archived"
            )
        if not_submitted:
            print(
                f"  {len(not_submitted)} resolved URL(s) were NOT submitted for "
                "archiving (non-public address, or the host did not resolve)"
            )
        not_attempted = [
            c for c in not_archived if not c.get("wayback", {}).get("archive_outcome")
        ]
        if not_attempted:
            print(
                f"  {len(not_attempted)} resolved URL(s) not archived in Wayback Machine"
            )
        if stale:
            print(
                f"  {len(stale)} resolved URL(s) have a stale Wayback snapshot (>180 days)"
            )
        # A note, not a warning: every source here was read again this run and
        # still supports its claim (issue #446; see the report's drift note).
        changed = [c for c in verified if c.get("content_changed_since")]
        if changed:
            print(
                f"  {len(changed)} verified source(s) have changed text since an "
                "earlier run checksummed them; each still supports its claim."
            )

    # Section 10 — only on an --expand run. Silence otherwise: a line reading
    # "0 candidates" for a pass nobody asked for is worse than no line.
    if report.get("archive_warnings"):
        print(f"\nSources to fix before publishing: {len(report['archive_warnings'])}")
        for line in archive_warnings.lines(report["archive_warnings"]):
            print(f"  {line}")

    expansion = report.get("section_10_expansion") or {}
    if expansion:
        counts = {
            bucket: len(expansion.get(bucket) or [])
            for bucket in ("sources", "topics", "angles", "data_points")
        }
        checks = expansion.get("url_check") or {}
        breakdown = ", ".join(
            f"{bucket.replace('_', ' ')}: {n}" for bucket, n in counts.items()
        )
        proposers = ", ".join(expansion.get("models") or []) or "no model"
        print(
            f"\nSection 10 — Expansion candidates: {sum(counts.values())} "
            f"({breakdown}) from {proposers}"
        )
        if checks.get("checked") or checks.get("not_citable"):
            print(
                f"  Links: {checks.get('resolved', 0)}/{checks.get('checked', 0)} "
                "resolved"
            )
            # Only `missing` is evidence of invention. `blocked` is the origin
            # refusing us — or never answering, or failing certificate
            # verification — and saying so here matters as much as in the
            # report; otherwise the summary keeps making the accusation the
            # report itself no longer makes.
            for key, phrasing in (
                ("archived", "  {} read from an archive snapshot instead"),
                (
                    "blocked",
                    "  {} could not be read (403/401/429, timeout, or a "
                    "certificate that failed verification) — not disproved",
                ),
                (
                    "missing",
                    "  {} DEAD (404 or no such host) — very likely invented; "
                    "treat that model's unlinked suggestions with the same "
                    "suspicion",
                ),
                ("not_citable", "  {} were search redirects, not citable URLs"),
                ("no_url", "  {} lead(s) named without a URL"),
            ):
                if checks.get(key):
                    print(phrasing.format(checks[key]))

        # The deeper check. It was reaching the markdown report but not the
        # terminal, which is the summary most runs are actually read from.
        source_check = expansion.get("source_check") or {}
        if source_check.get("checked"):
            print(
                f"  Sources read: {source_check.get('supported', 0)}/"
                f"{source_check['checked']} support the claim made for them"
            )
            for key, phrasing in (
                ("does_not_support", "  {} page(s) read and do NOT support it"),
                ("unreadable", "  {} page(s) could not be read — no opinion formed"),
            ):
                if source_check.get(key):
                    print(phrasing.format(source_check[key]))
        if expansion.get("cross_bucket_reuse"):
            print(
                f"  {expansion['cross_bucket_reuse']} data point(s) only re-point "
                "at a source already proposed"
            )

    # Derive the directory from the file actually written rather than re-slugging
    # the title. A handoff with a `History key:` saves under that key, so
    # re-slugging the title printed a path that does not exist.
    if markdown_path:
        report_dir = Path(markdown_path).parent
    else:
        report_dir = Path(_history_root()) / hist._slug(report.get("article_title", ""))
    print(f"\nFull report: {report_dir}")
    if markdown_path:
        print(f"Readable review (paste into chat): {markdown_path}")
    # Printed after the review and before the revise-loop instructions, which
    # is the order the two are used in: the worklist is the author's own
    # errands, and it is deliberately NOT part of what gets pasted into a
    # chat model. Handing a model a list of documents nobody has read yet is
    # an invitation to invent them.
    if worklist_path:
        print(f"Your worklist (do NOT paste; these are yours): {worklist_path}")
    if markdown_path:
        _print_next_step(markdown_path)
    print("=" * 60)


def _print_next_step(markdown_path):
    """Point at the revision prompt that pairs with the review just written.

    The packaged templates live inside the installed package, so the path is
    neither guessable nor the same as the user's own handoff_templates/
    directory (which holds their articles, not these templates). Resolving it
    here — at the one moment the next step is obviously relevant — beats
    copying the template into the working tree, where it would drift out of
    sync with the shipped version.
    """
    prompt_path = (
        Path(__file__).parent / "handoff_templates" / "revise_after_review_prompt.md"
    )
    if not prompt_path.exists():
        return
    print(
        "\nNext step — revise the draft and reconcile its metadata in one pass:\n"
        f"  1. Open  {prompt_path}\n"
        "  2. Paste that prompt into a chat session, followed by the review above.\n"
        "  3. Save the revised draft + metadata it returns, then re-run."
    )


# ---------------------------------------------------------------------------
# Publish mode
# ---------------------------------------------------------------------------


def _suggest_seo_for_publish(pub_handoff, pub_config, api_keys):
    """Offer SEO suggestions at publish time for fields the handoff left empty.

    Draft time is where the suggestion pass earns its keep — it's free to
    regenerate each round and it feeds the revision loop. This is the safety
    net for a handoff that reached Template C with SEO METADATA still on its
    placeholders: bracketed, as the template writes them ("[keyword or phrase
    | or: derive from primary claim]"), or bare ("derive from primary claim").
    ``_parse_seo_block`` drops both, so they arrive here as absent rather than
    as literal text.

    Triggered by the two SEO METADATA fields the push has no fallback for —
    focus keyword and meta description. OG title and OG description resolve
    to sensible defaults on their own (the article title, the meta
    description), and schema type is not the push's to set at all, so none of
    those is a hole worth paying for a call over. Once the call is made
    though, all five fields report, since they cost nothing extra.
    """
    seo_meta = pub_handoff.get("seo") or {}
    if seo_meta.get("focus_keyword") and seo_meta.get("meta_description"):
        return

    seo_result = seo_analysis.analyze(
        pub_handoff["final_draft"],
        pub_handoff,
        seo_rules=pub_config.get("seo_rules"),
        mode=seo_analysis.PUBLISH_MODE,
    )
    suggestions, _ = seo_suggest.generate(
        pub_handoff["final_draft"],
        handoff=pub_handoff,
        pub_config=pub_config,
        api_keys=api_keys,
        seo_result=seo_result,
    )
    if not suggestions or suggestions.get("status") != "ok":
        return

    missing = [
        label
        for label, key in (
            ("focus keyword", "focus_keyword"),
            ("meta description", "meta_description"),
        )
        if not seo_meta.get(key)
    ]
    print(
        f"\nThis handoff's SEO METADATA has no {' and no '.join(missing)}. "
        "Suggestions follow — they are NOT applied to the post. To use one, "
        "cancel the push, paste it into the handoff's SEO METADATA block, and "
        "re-run."
    )
    _print_seo_suggestions(suggestions)


def run_publish_pipeline(
    handoff_path,
    publication_name,
    publish_live=False,
    config_dir="configs",
    seo_suggestions=None,
    api_key_overrides=None,
    wp_user=None,
    wp_password=None,
    strip_image_metadata=True,
):
    log.info(f"Loading configs (publication={publication_name})")
    user_config = load_user_config(config_dir)
    pub_config_raw = load_publication_config(publication_name, config_dir)
    config = merge_configs(user_config, pub_config_raw)
    llm.ratelimit.configure(config.get("rate_limits"))
    if api_key_overrides:
        config = apply_api_key_overrides(config, api_key_overrides)
        log.info(
            "api_key overridden via --api-key for: %s",
            ", ".join(f"{p}.{f}" for p, f in sorted(api_key_overrides)),
        )
    if wp_user is not None or wp_password is not None:
        config = apply_wordpress_overrides(
            config, username=wp_user, application_password=wp_password
        )
        log.info(
            "WordPress credentials overridden via %s",
            ", ".join(
                f
                for f, v in [("--wp-user", wp_user), ("--wp-password", wp_password)]
                if v is not None
            ),
        )

    pub_config = config["publication"]
    wp_config = pub_config.get("wordpress", {})
    rank_math_config = pub_config.get("rank_math", {})

    log.info(f"Parsing publication handoff: {handoff_path}")
    handoff_text = _read_handoff_file(handoff_path)
    pub_handoff = parse_publication_handoff(handoff_text)
    if pub_handoff.get("unread_labels"):
        # Above everything else, including the refusals below: this is the
        # moment a person is reading, and a refusal is often the symptom.
        print("\nHANDOFF LINES THAT WERE NOT READ (check the label spelling):")
        for item in pub_handoff["unread_labels"]:
            print(f"  - {describe_unread_label(item)}")
        print()

    if not pub_handoff["final_draft"]:
        log.error(
            "No FINAL DRAFT section found in publication handoff. "
            "Ensure the document contains a 'FINAL DRAFT' header followed by the article text."
        )
        sys.exit(1)

    if not pub_handoff["title"]:
        # Refused rather than published untitled, which a blank line used to do
        # without a word. WordPress accepts a post with no title, and the push
        # drops the draft's leading "# " heading because the theme renders the
        # title itself, so the post would carry no title anywhere. Rank Math's
        # title falls back to this one as well. Checked before the SEO
        # suggestion call is paid for, and before the checklist asks for a yes.
        heading = re.match(r"# (.+)", pub_handoff["final_draft"])
        log.error(
            "The publication handoff has no title: 'Article:' is missing, blank, "
            "or still the template's bracketed placeholder, and WordPress would "
            "create the post untitled. Set it and re-run.%s",
            f" If the FINAL DRAFT's heading is the title, the line is: "
            f"Article: {heading.group(1).strip()}"
            if heading
            else "",
        )
        sys.exit(1)

    # A page ignores category and tags entirely — wp.push skips the term
    # lookup for one, and the template tells the author to leave both fields
    # on their placeholder for exactly that reason ("A page ignores the
    # category and tag fields below."). So the check below only applies to
    # the post type that actually uses them.
    placeholder_fields = pub_handoff.get("placeholder_publication_fields") or set()
    post_type_value = (
        (pub_handoff["publication_parameters"].get("post_type") or "").strip().lower()
    )
    if post_type_value != "page":
        unfilled = [
            label
            for label, key in (
                ("WordPress category:", "wordpress_category"),
                ("Tags:", "tags"),
            )
            if key in placeholder_fields
        ]
        if unfilled:
            # Refused rather than published uncategorised without a word.
            # Post type and WordPress author fall back safely when left on
            # their placeholder — default to post, default to the
            # authenticated WordPress user — so their placeholder reads as
            # blank like any other unset field (see _extract_field). Category
            # and tags have no such fallback: an absent one is never checked,
            # so WordPress silently files the post under "Uncategorized",
            # live or not. Collapsing a placeholder to blank here would trade
            # today's (accidental) protection — the placeholder text fails a
            # live WordPress term lookup and refuses the publish — for a
            # silent uncategorised one, which is worse than doing nothing.
            # Checked before the SEO suggestion call is paid for, and before
            # the checklist asks for a yes that would come to nothing.
            log.error(
                "The publication handoff has not filled in: %s — each still "
                "reads as the template's bracketed placeholder. An absent "
                "category or tags list is never checked, so a live publish "
                "would go out uncategorised without a word, unlike a "
                "genuinely blank line, which is left alone. Fill in a real "
                "value, delete the line entirely if this really has none, "
                "or set 'Post type: page' if this is a standing page, which "
                "ignores both fields. Set it and re-run.",
                ", ".join(unfilled),
            )
            sys.exit(1)

        if not (
            pub_handoff["publication_parameters"].get("featured_image") or ""
        ).strip():
            # Every post needs one: it is the share card (og:image), the archive
            # thumbnail and the schema image, and a post without one went out with
            # nothing on its share card (post 327, November 2026). An absent,
            # blank or placeholder line all read as blank here. A page is exempt,
            # as it is from category and tags. Checked before the SEO suggestion
            # call is paid for, and before the checklist asks for a yes.
            log.error(
                "The publication handoff has no featured image. Every post needs "
                "one: it is the share card (og:image) and the archive thumbnail. "
                "Add a 'Featured image:' line under PUBLICATION PARAMETERS naming "
                "an image file (1200x630), relative to the handoff, with alt text: "
                "Featured image: ![What it shows](img/<slug>.jpg) "
                "Set it and re-run."
            )
            sys.exit(1)

    from .adapters.cms import wordpress as wp

    # Images are refused here with the other bad handoffs: before the SEO
    # suggestion call is paid for, and before the checklist asks for a yes that
    # would come to nothing. A relative path is relative to the handoff file, not
    # to wherever this was run from, so the same handoff finds the same files.
    #
    # The handoff's Featured image: line is checked here too. It is a file that
    # gets uploaded, so a missing or non-image one has to stop the publish at the
    # same point a bad image in the draft does.
    image_base_dir = Path(handoff_path).resolve().parent
    image_plan = wp.plan_images(
        pub_handoff["final_draft"],
        image_base_dir,
        strip_image_metadata,
        featured_image=pub_handoff["publication_parameters"].get("featured_image"),
    )
    if image_plan.problems:
        log.error(wp.describe_problems(image_plan))
        sys.exit(1)

    if seo_suggestions is not False:
        _suggest_seo_for_publish(pub_handoff, pub_config, config["api_keys"])

    wp.print_image_plan(image_plan)
    # Refused, not just listed: a source with no archive link beside it is the
    # gap that let nine articles ship without any (2026-11-28). A source settled
    # by hand goes under ARCHIVE OVERRIDES in the handoff.
    _own_host = urlsplit(wp_config.get("site_url") or "").netloc
    _overrides = citation_pairs.parse_overrides(pub_handoff.get("archive_overrides"))
    _unpaired = citation_pairs.describe_unpaired(
        pub_handoff["final_draft"], own_hosts=[_own_host], overrides=_overrides
    )
    if _unpaired and publish_live:
        log.error("Not publishing live: " + _unpaired)
        sys.exit(1)
    if _unpaired:
        print("\nWARNING (a live publish would refuse): " + _unpaired + "\n")

    confirmed = wp.print_checklist_and_confirm(wp_config)
    if not confirmed:
        sys.exit(0)

    # A placeholder can only still be here for a page (the check above refused
    # it for every other post type), where it is not read at all — but it
    # would otherwise reach wp.push as literal bracket text and print in its
    # "a page has no categories or tags" note as if it had been named for
    # real. Normalized to blank the same as a field with no fallback, now
    # that the "was this a placeholder" question has already been answered.
    def _param_or_blank(key):
        value = pub_handoff["publication_parameters"].get(key)
        return "" if key in placeholder_fields else value

    pub_params = {
        "title": pub_handoff.get("title", ""),
        "wordpress_category": _param_or_blank("wordpress_category"),
        "tags": [
            t.strip() for t in (_param_or_blank("tags") or "").split(",") if t.strip()
        ],
        # "WordPress author:" is the current spelling; "Author:" is the
        # original and still parsed, because existing publication handoffs
        # use it. The rename exists because Template A's "Author:" means
        # something else entirely — who "I" is, for citation verification —
        # and a byline pasted into this field is a WordPress login that does
        # not exist.
        "author": (
            pub_handoff["publication_parameters"].get("wordpress_author")
            or pub_handoff["publication_parameters"].get("author")
        ),
        "seo": pub_handoff.get("seo", {}),
        # "Post type:" selects post (default) vs page. Absent means post, so
        # every handoff written before the field existed still publishes as an
        # article.
        "post_type": pub_handoff["publication_parameters"].get("post_type"),
        # Optional, and blank when the line is absent or still on its
        # placeholder, which wp.push reads as "leave it to WordPress": the slug
        # and excerpt it derives itself, and a post with no featured image.
        "slug": pub_handoff["publication_parameters"].get("slug"),
        "excerpt": pub_handoff["publication_parameters"].get("excerpt"),
        "featured_image": pub_handoff["publication_parameters"].get("featured_image"),
    }

    content = pub_handoff["final_draft"]

    log.info(
        "Pushing to WordPress (type=%s, status=%s)",
        pub_params["post_type"] or "post",
        "publish" if publish_live else "draft",
    )
    result = wp.push(
        content,
        pub_params,
        wp_config,
        rank_math_config,
        publish_live=publish_live,
        image_base_dir=image_base_dir,
        strip_image_metadata=strip_image_metadata,
    )

    if result["success"]:
        print("\nWordPress push successful.")
        print(f"Type:     {result.get('post_type', 'post')}")
        print(f"Post URL: {result['post_url']}")
        print(f"Post ID:  {result['post_id']}")
        if publish_live and result.get("sitemap_flushed") is False:
            print(
                "WARNING: the sitemap cache was NOT flushed, so this post may be "
                f"missing from post-sitemap.xml: {result.get('sitemap_error')}"
            )
        if publish_live:
            # Nothing submits a new post to Google: the sitemap lags (Rank Math
            # served a 2026-11-18 lastmod for posts published a week later) and
            # a post can sit unknown to Google. 2026-11-28: two articles from
            # 2026-11-11 had never been requested.
            print(
                "NEXT: request indexing in Google Search Console: URL Inspection,"
                f" paste {result['post_url']}, REQUEST INDEXING."
            )
        wp.print_post_fields_result(result)
        wp.print_image_result(result)
        if result.get("ignored_terms"):
            # A page cannot carry them. Said plainly, because the handoff named
            # them and the author would otherwise assume they applied.
            print(
                "NOTE: a page has no categories or tags. These were named in "
                "the handoff and NOT applied:"
            )
            for term in result["ignored_terms"]:
                print(f"  - {term}")
        if pub_handoff.get("ignored_schema_type"):
            # The template no longer offers this line, but older copies of it
            # still do. Said next to the post ID, which is where it gets set.
            print(
                f"NOTE: the handoff's schema type "
                f"({pub_handoff['ignored_schema_type']}) was NOT applied — this "
                "script does not set schema. Set it in the post's Rank Math "
                "Schema tab; AboutPage and ContactPage are site-wide, under "
                "Rank Math SEO > Titles & Meta > Local SEO."
            )
        if result.get("unresolved_terms"):
            # Loud, and next to the success line rather than in a log above it.
            # The post exists but is missing metadata the author asked for.
            print(f"\n{'!' * 60}")
            print(
                "WARNING: these categories/tags did not exist in WordPress and "
                "were NOT applied:"
            )
            for term in result["unresolved_terms"]:
                print(f"  - {term}")
            print("Create them in WP admin, then set them on the post.")
            print("!" * 60)
        wp.print_author_result(result)
        print(
            f"Status:   {'PUBLISHED' if publish_live else 'DRAFT (pass --publish-live to publish)'}"
        )
    else:
        print(f"\nWordPress push FAILED: {result['error']}")
        sys.exit(1)


def archive_draft_sources(
    text,
    api_keys,
    capture_settings=None,
    *,
    handled=None,
    known=None,
    cdx_fallback=True,
    prior_pending=None,
):
    """Archive every URL in ``text``'s citation block; return one entry per URL.

    Returns ``None`` when the text has no citation block, else a list of
    ``{"marker", "url", "wayback", "source"}`` in citation-block order, one per
    (marker, URL) pair. ``source`` says where the status came from: ``"claim"``
    for a URL the full review's Pass 3 already looked up and submitted
    (``handled``: url -> that citation's ``wayback`` dict, copied, never shared),
    ``"sources"`` for one this pass looked up and submitted itself.

    ``known`` (url -> ``wayback`` dict) is a lookup already made this run, the
    link pass's, used instead of asking archive.org again. ``prior_pending`` is
    passed through to the reconcile step: job ids an earlier archive pass left
    running that local history does not hold.

    This is the one place both ``--archive-only`` and a full review archive a
    draft's Sources list. A full review used to archive only claim citations
    that resolved, and on 2026-11-10 that left 30 of 87 and 28 of 103 cited URLs
    in two articles without a snapshot: data queries no claim pointed at, pages
    the relevance check marked ``content_mismatch``, and URLs added after the
    review ran.
    """
    citations = draft_citations.DraftCitations(text or "")
    if not citations:
        return None
    from .adapters.citation.resolver import _submit_missing_archives

    handled = handled or {}
    known = known or {}
    targets = [
        (marker, url)
        for marker, entry in citations.entries.items()
        for url in entry["urls"]
    ]
    checked = {}
    wanted = list(dict.fromkeys(u for _, u in targets if u not in handled))
    for number, url in enumerate(wanted, 1):
        archive_jobs.progress("lookup", number, len(wanted), url)
        prior = known.get(url)
        if isinstance(prior, dict) and prior.get("archived") is not None:
            checked[url] = dict(prior)
        else:
            checked[url] = wayback.check(url, cdx_fallback=cdx_fallback)
    results = []
    to_submit = []
    for marker, url in targets:
        if url in handled:
            results.append(
                {
                    "marker": marker,
                    "url": url,
                    "wayback": dict(handled[url] or {}),
                    "source": "claim",
                }
            )
            continue
        entry = {
            # ``resolved`` is what the submission pass filters on. Here it means
            # "a cited URL", which is the whole point of this pass.
            "resolved": True,
            "marker": marker,
            "url": url,
            "wayback": dict(checked[url]),
            "source": "sources",
        }
        if draft_citations.is_archive_url(url):
            # The citation is a snapshot: it is the archive, at the date the
            # author chose. Its age is not staleness, and there is nothing to
            # capture (the submission pass skips it for the same reason).
            entry["wayback"].update(
                archived=True,
                snapshot_url=url,
                snapshot_stale=False,
                cited_snapshot=True,
            )
        results.append(entry)
        to_submit.append(entry)
    if to_submit:
        _submit_missing_archives(
            to_submit,
            api_keys.get("archive_org"),
            _history_root(),
            capture_settings,
            prior_pending=prior_pending,
        )
    # Every entry, the looked-up and the handled ones too: a lookup can return
    # an old capture of a bot wall just as a new capture can.
    from .adapters.citation.resolver import demote_off_site_snapshots

    demote_off_site_snapshots(results)
    return results


def _archive_remaining_sources(text, citation_results, links, api_keys, capture):
    """A full review's archive pass over the Sources list. Returns the
    ``archive_draft_sources`` entries, or ``None`` when there is no list.

    A URL Pass 3 submitted (a resolved claim citation) keeps the status Pass 3
    gave it; everything else is looked up (the link pass's answer when it has
    one) and submitted if missing or stale. Never raises: archiving is a
    side-duty of a review, and a failure here leaves the report without the
    field rather than without the review.
    """
    handled = {}
    for r in citation_results or []:
        if r.get("resolved") and r.get("url") and r["url"] not in handled:
            handled[r["url"]] = r.get("wayback") or {}
    known = {
        entry["url"]: entry["wayback"]
        for entry in links or []
        if isinstance(entry, dict) and entry.get("url") and entry.get("wayback")
    }
    try:
        wayback.reopen_breaker_if_cooled()
        results = archive_draft_sources(
            text,
            api_keys,
            capture,
            handled=handled,
            known=known,
            cdx_fallback=False,
        )
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("Sources archive pass failed: %s", exc)
        return None
    if results:
        c = archive_status_counts(results)
        own = sum(1 for r in results if r.get("source") == "sources")
        log.info(
            "Sources archive: %d cited URL(s), %d of them beyond the claim "
            "citations; %d with a fresh snapshot, %d stale only, %d without, "
            "%d not checked",
            len(results),
            own,
            c["fresh"],
            c["stale"],
            c["missing"],
            c["unchecked"],
        )
    return results


def archive_status_counts(results):
    """``{"fresh", "stale", "missing", "unchecked"}`` over ``archive_draft_sources`` results."""
    counts = {"fresh": 0, "stale": 0, "missing": 0, "unchecked": 0}
    for entry in results or []:
        wb = entry.get("wayback") or {}
        if wb.get("snapshot_url") and not wb.get("snapshot_is_error_capture"):
            counts["stale" if wb.get("snapshot_stale") else "fresh"] += 1
        elif wb.get("archived") is None and not wb.get("snapshot_is_error_capture"):
            counts["unchecked"] += 1
        else:
            counts["missing"] += 1
    return counts


def _archive_label(draft_path, handoff):
    """What ``ci-archive`` calls this article: the document repository's slug,
    else the draft file's name."""
    if handoff is not None:
        slug = (handoff.get("document_source") or {}).get("slug")
        return slug or "github round"
    return Path(draft_path).stem


def _queue_unfinished(
    entries, config_dir, publication, *, priority=archive_queue.REVIEW, label=None
):
    """Save every URL a pass wanted archived and did not finish (``archive_queue``,
    issue #497), and drop saved ones it did finish. Returns how many are queued.

    Never raises: archiving does not fail the run it follows."""
    root = _history_root()
    try:
        items = {}
        for entry in entries or []:
            if not (isinstance(entry, dict) and entry.get("url")):
                continue
            if entry.get("resolved") is False:
                continue
            wb = entry.get("wayback")
            if not isinstance(wb, dict):
                continue
            left = archive_queue.unfinished(entry)
            url = _archive_target(entry)
            if left is None:
                if url not in items:
                    items[url] = None
                continue
            item = {
                k: entry[k]
                for k in ("url", "final_url", "checksum", "checksum_basis")
                if k in entry
            }
            item.update(
                capture=True,
                citation=True,
                compare="checksum" in item,
                lookup=True,
                retry=True,
                wayback=dict(wb),
            )
            items[url] = item
        finished = [url for url, item in items.items() if item is None]
        queued = [item for item in items.values() if item is not None]
        if finished and archive_queue.exists(root):
            archive_queue.remove(root, finished)
        if queued:
            archive_queue.put(
                root,
                queued,
                config_dir=config_dir,
                publication=publication,
                priority=priority,
                label=label,
            )
        return len(queued)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"Could not save the archiving queue: {exc}")
        return 0


def _drain_archive_queue(pipeline_cfg):
    """Start the background pass on the queue, unless ``archive_followup`` is
    off, in which case say how to drain it."""
    from . import archive_followup
    from .adapters.citation import archive_queue

    root = _history_root()
    if pipeline_cfg.get("archive_followup", True):
        archive_followup.resume(root)
    elif archive_queue.exists(root) and archive_queue.next_due(root):
        log.info(
            "Archiving queue has URLs waiting and pipeline.archive_followup is off. "
            f'Run: python -m ci_article_review.archive_followup --drain "{root}"'
        )


def _start_archive_followup(report_path, items, config_dir, publication):
    """Write the run's deferred archive.org work and start the pass on it.

    Never raises: the review is done and saved, and archiving is the one part
    of it that can always be finished later by hand."""
    from . import archive_followup
    from .adapters.citation import archive_queue

    try:
        # Saved before the pass starts, so a pass that never runs loses nothing.
        archive_queue.put(
            _history_root(),
            archive_followup.queueable(items),
            config_dir=config_dir,
            publication=publication,
            delay=archive_followup.QUEUE_DELAY,
            label=Path(report_path).parent.name,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning(f"Could not save the archiving queue: {exc}")

    try:
        work = archive_followup.write_work(
            report_path,
            items,
            history_root=_history_root(),
            config_dir=config_dir,
            publication=publication,
        )
    except OSError as exc:
        log.warning(f"Could not write the archiving pass's work file: {exc}")
        return
    pid = archive_followup.spawn(work)
    if pid is not None:
        log.info(
            f"Archiving pass started in the background (pid {pid}) for "
            f"{len(items)} URL(s); it waits for archive.org and goes slowly. "
            f"Work: {work}"
        )


def _unsent_archive_note(citation_results, source_archive):
    """Say which URLs the breaker kept from being archived.

    ``None`` when there are none. Otherwise logs a warning and returns
    ``{"count", "command"}`` for the report. The URLs are saved in the archiving
    queue (``_queue_unfinished``), so ``command`` is only for someone who would
    rather not wait for the background pass.
    """
    urls = set()
    for entry in list(citation_results or []) + list(source_archive or []):
        wb = entry.get("wayback") if isinstance(entry, dict) else None
        if (
            isinstance(wb, dict)
            and wb.get("breaker_open_at_failure")
            and not wb.get("submitted")
            and entry.get("url")
        ):
            urls.add(entry["url"])
    if not urls:
        return None
    command = (
        f'python -m ci_article_review.archive_followup --drain "{_history_root()}"'
    )
    log.warning(
        "%d URL(s) were never sent to archive.org because its breaker was open. "
        "They are saved in the archiving queue and retried in the background.",
        len(urls),
    )
    return {"count": len(urls), "command": command}


def run_archive_only(
    draft_path,
    publication_name,
    config_dir="configs",
    api_key_overrides=None,
    handoff=None,
    write_back=False,
):
    """``--archive-only``: submit/verify Wayback snapshots for a draft's cited
    URLs, with zero model-provider calls.

    Every other way to touch the archiving machinery goes through a fact-check
    claim first: ``--replay`` still runs Pass 3's citation *relevance*
    checking (model calls) on the way to the archiving it does for free, and
    there is no flag to isolate one pipeline pass the way ``--only-domain``
    isolates one ensemble domain. This calls the same archiving primitives
    directly instead of reimplementing pacing, dedupe-by-URL, staleness or the
    outcome bookkeeping (``archive_draft_sources``, which a full review now
    calls too), and renders with ``report_markdown``'s own archive-outcome
    prose so the wording matches Section 9 exactly rather than a second copy
    of it.

    The draft is ``draft_path`` (``--draft``/``--raw-draft``) or, with
    ``--github``, ``handoff``: the round read from the document repository.
    With ``write_back`` the per-URL status is committed to the round's branch
    as ``pipeline/archive.md`` and ``pipeline/archive.json``
    (``github_archive``), so the drafting side can see which cited URLs still
    have no snapshot without reading the review's report. Capture jobs still
    running in the last ``archive.json`` on that branch are asked about first,
    since local history never held them.
    """
    if handoff is not None:
        text = handoff.get("draft") or ""
        where = (handoff.get("document_source") or {}).get("commit_sha", "")[:12]
        where = f"the round at {where}" if where else "the round"
    else:
        text = _read_handoff_file(draft_path)
        where = draft_path

    user_config = load_user_config(config_dir)
    pub_config_raw = load_publication_config(publication_name, config_dir)
    config = merge_configs(user_config, pub_config_raw)
    if api_key_overrides:
        config = apply_api_key_overrides(config, api_key_overrides)
    api_keys = config["api_keys"]
    capture_settings = config["pipeline"].get("wayback_capture")

    prior = {}
    if handoff is not None:
        from . import github_archive

        prior = github_archive.prior_pending_jobs(handoff, user_config)

    # cdx_fallback=True because this mode's whole job is to decide, from this
    # answer, whether to spend a capture request. The availability API alone
    # never lists a warc/revisit record, so a page that has not changed reads
    # stale on every run and would be re-submitted every time (measured
    # 2026-09-28 on one NHTSA PDF). The fallback is slow, up to cdx_timeout per
    # stale or unarchived URL, which is why the full review's own lookups do not
    # use it; see content-intelligence#289 for measuring that before widening it.
    #
    # The lookup memo is opened too: a URL this mode asked about yesterday, or
    # a full review did, is answered from the store. A cached negative or stale
    # answer is taken only if CDX was consulted when it was stored, a fresh
    # positive from anyone (see wayback_lookup_cache).
    wayback.reset_rate_limit_state()
    # An archive pass is nothing but archive.org requests, and several run at
    # once: the case the machine-wide clock exists for.
    wayback.enable_shared_rate_limit(
        config["pipeline"].get("wayback_shared_rate_limit", True)
    )
    wayback.open_lookup_cache(
        _history_root()
        if config["pipeline"].get("wayback_lookup_cache", True)
        else None
    )
    label = _archive_label(draft_path, handoff)
    try:
        # Urgent: somebody is waiting on this answer, so the background
        # archiver steps aside while it runs.
        with archive_jobs.register(
            _history_root(),
            "archive-only",
            label=label,
            priority=archive_queue.URGENT,
        ):
            results = archive_draft_sources(
                text,
                api_keys,
                capture_settings,
                cdx_fallback=True,
                prior_pending=prior,
            )
    finally:
        lookups = wayback.lookup_cache_summary()
        wayback.close_lookup_cache()
    breaker = wayback.breaker_summary()
    archive_requests = wayback.request_summary()
    if archive_requests:
        log.info(wayback.format_request_summary(archive_requests))
    queued = _queue_unfinished(
        results,
        config_dir,
        publication_name,
        priority=archive_queue.URGENT,
        label=label,
    )

    if results is None:
        print(
            f"No citation block found in {where} (looked for a heading like "
            f"'## Sources' / '## Citations' / '## References'). Nothing to archive."
        )
        print(f"\nEstimated cost: ${0.0:.4f} (no model calls)")
        return None
    if not results:
        print(
            f"The citation block in {where} has entries but no URLs. "
            f"Nothing to archive."
        )
        print(f"\nEstimated cost: ${0.0:.4f} (no model calls)")
        return results
    log.info(
        "Archive-only: %d citation URL(s) found in %s (%d unique)",
        len(results),
        where,
        len({r["url"] for r in results}),
    )

    from .report_markdown import _render_archive_pair

    for entry in results:
        print(f"\n[{entry['marker']}]")
        for line in _render_archive_pair(entry):
            print(line)

        wb = entry.get("wayback") or {}
        outcome = wb.get("archive_outcome")
        if wb.get("snapshot_url") and outcome not in (None, wayback.ARCHIVE_ARCHIVED):
            # _render_archive_pair shows a snapshot that exists and stops, so a
            # stale one whose re-capture this run requested and did not get
            # rendered exactly like one nobody asked about. For a mode whose whole
            # job is that request, the outcome is the point. Seen in the first
            # live run: one source printed only its 2024 snapshot flagged STALE,
            # with no trace of what happened to the re-archive.
            label = wayback.ARCHIVE_OUTCOME_LABELS.get(outcome, outcome)
            detail = wb.get("archive_outcome_detail")
            print(
                f"  - Re-archive attempt: {label}"
                f"{f' — {detail}' if detail else ''}. "
                f"The snapshot above is the one that exists."
            )

    counts = archive_status_counts(results)
    # A lookup that did not complete (breaker tripped, archive.org refused it)
    # establishes nothing about the page, and the second live run showed what
    # counting it as "none" does: both sources printed "NOT CHECKED" above and
    # the summary called them "0 with a snapshot, 2 with none".
    not_checked = (
        f", {counts['unchecked']} not checked (the archive.org lookup did not "
        f"complete, which says nothing about whether they are archived)"
        if counts["unchecked"]
        else ""
    )
    print(
        f"\n{len(results)} citation URL(s): {counts['fresh']} with a fresh Wayback "
        f"snapshot, {counts['stale']} with only a stale one, {counts['missing']} "
        f"with none{not_checked}."
    )
    refused = sum(
        1
        for r in results
        if (r.get("wayback") or {}).get("submission_failure_kind") == "connection"
    )
    if refused:
        print(
            f"{refused} submission(s) got no answer from archive.org (connection "
            f"refused or dropped). That is the connection, not archive.org's "
            f"policy; the rate-limit breaker "
            f"{'had tripped' if breaker else 'never tripped'} this run."
        )
    remembered = lookups["store_hits"]
    skipped = lookups["skipped"]
    if remembered or skipped:
        print(
            f"{lookups['live']} lookup(s) sent to archive.org; {remembered} answered "
            f"from earlier runs"
            + (
                f"; {skipped} not sent because archive.org's rate limit had "
                f"tripped the circuit breaker."
                if skipped
                else "."
            )
        )
    warnings = archive_warnings.find(results, draft=text)
    if warnings:
        print(f"\nSources to fix before publishing: {len(warnings)}")
        for line in archive_warnings.lines(warnings):
            print(f"  {line}")
    # Somebody started this and has probably looked away: it can take an hour.
    left = f"{queued} URL(s) still queued" if queued else "nothing left queued"
    archive_notify.send(
        f"Archive pass finished: {label}",
        f"{left}; {len(warnings)} source(s) to check.",
        enabled=config["pipeline"].get("archive_notify", True),
    )
    if write_back and handoff is not None:
        from . import github_archive

        github_archive.write_archive_status(
            handoff,
            results,
            settings=user_config.get("github_documents"),
            api_keys=api_keys,
            breaker=breaker,
            lookups=lookups,
        )
    if queued:
        print(
            f"{queued} URL(s) not finished are saved in the archiving queue and "
            f"retried in the background; nothing needs rerunning to archive them."
            + (
                " pipeline/archive.md shows what this pass saw; a later "
                "--archive-only pass records the new snapshots."
                if write_back and handoff is not None
                else ""
            )
        )
    _drain_archive_queue(config["pipeline"])
    print(f"\nEstimated cost: ${0.0:.4f} (no model calls)")
    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser():
    """Construct the CLI parser.

    Split out of main() so tests can introspect the flags without running the
    pipeline — see tests/test_docs_current.py, which asserts every long-form
    flag is documented in the README.
    """
    parser = argparse.ArgumentParser(
        description="Article Review Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  uv run ci-review --draft handoff.md --publication myblog\n"
            "  uv run ci-review --url https://example.com/post --publication myblog\n"
            "  uv run ci-review --publish pub_handoff.md --publication myblog --publish-live\n"
            "  uv run ci-review --draft handoff.md --publication myblog --verbose\n"
        ),
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--draft",
        metavar="HANDOFF_PATH",
        help="Path to draft submission handoff document",
    )
    group.add_argument(
        "--url",
        metavar="URL",
        help="Fetch a published web page and run the review on its extracted content",
    )
    group.add_argument(
        "--publish", metavar="HANDOFF_PATH", help="Path to publication handoff document"
    )
    group.add_argument(
        "--raw-draft",
        metavar="DRAFT_PATH",
        help="Path to a plain draft file with no handoff headers (e.g. pasted "
        "straight out of a chat session) — the whole file is used as the "
        "article body. Skips primary_claim/target_audience/etc.; use --draft "
        "with a full handoff document for full review context, or pair with "
        "--metadata to supply that context from a separate file.",
    )
    group.add_argument(
        "--github",
        metavar="SLUG",
        help="Read an article from the GitHub document repository "
        "(github_documents in user.yaml): the folder SLUG, as it is at the head "
        "of the article's one open round (an open pull request from a branch "
        "round/SLUG/rN) unless --pr, --round or --github-ref says otherwise. "
        "Needs GITHUB_TOKEN or `gh auth login` for a private repository. Not "
        "combinable with --metadata or --publish.",
    )
    github_read = parser.add_mutually_exclusive_group()
    github_read.add_argument(
        "--pr",
        type=int,
        metavar="N",
        help="With --github: read pull request N, which must be from a branch "
        "round/SLUG/rN of the document repository. Use it when the article has "
        "more than one open round.",
    )
    github_read.add_argument(
        "--round",
        type=int,
        metavar="N",
        help="With --github: read round N: the open pull request from "
        "round/SLUG/rN if there is one, else the tag SLUG/rN. Only the open "
        "pull request can be written back to.",
    )
    github_read.add_argument(
        "--github-ref",
        metavar="REF",
        help="With --github: read a branch, tag or commit SHA as it is. Never "
        "written back: a usage error with --write-back.",
    )
    parser.add_argument(
        "--github-repo",
        metavar="OWNER/NAME",
        help="With --github: read from this repository instead of "
        "github_documents.repo, for this run only (a scratch repository, say).",
    )
    parser.add_argument(
        "--write-back",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="With --github: deliver the review to the round's pull request: "
        "one commit to its branch (review.md, and run.json, report.json and "
        "worklist.md under pipeline/), then one pull request review with the "
        "summary and a checklist of the Section 1 findings. --no-write-back "
        "overrides github_documents.write_back. Not combinable with --replay, "
        "--offline, --only-model, --only-domain or --no-timeout, which are not "
        "reviews to hand back, nor with --github-ref, which never writes back. "
        "If it fails the review is still saved locally; `ci-docs push-run` "
        "retries it.",
    )
    parser.add_argument(
        "--allow-stale",
        action="store_true",
        help="Run --write-back even when this checkout is behind origin/master. "
        "Without it a write-back from an out-of-date checkout is refused; any "
        "other run only warns.",
    )
    parser.add_argument(
        "--metadata",
        metavar="METADATA_PATH",
        help="Path to a metadata file (PRIMARY CLAIM, TARGET AUDIENCE, etc., no "
        "DRAFT section) to combine with --raw-draft. Only valid alongside "
        "--raw-draft.",
    )
    parser.add_argument(
        "--publication", required=True, help="Publication config name (without .yaml)"
    )
    parser.add_argument(
        "--publish-live",
        action="store_true",
        help="Publish to live (default: save as draft)",
    )
    parser.add_argument(
        "--config-dir", default="configs", help="Directory containing config files"
    )
    parser.add_argument(
        "--cost-preset",
        # From presets.yaml, not a list repeated here — see preset_names().
        # Retired names are still accepted, so a saved script or alias does not
        # break on a naming decision; they resolve (and warn) in
        # _apply_cost_preset. metavar keeps them out of --help, which should
        # advertise the tiers that exist rather than the ones that used to.
        choices=preset_names() + retired_preset_names(),
        metavar="{" + ",".join(preset_names()) + "}",
        help="Override cost_preset from user.yaml for this run only (useful for calibration sweeps)",
    )
    parser.add_argument(
        "--api-key",
        metavar="PROVIDER[.FIELD]=VALUE",
        action="append",
        help="Override one credential field for this run only — the highest "
        "tier of this project's credential precedence (CLI > publication "
        "config file > user.yaml/.env > OS environment variable). Repeatable. "
        "PROVIDER=VALUE is shorthand for the common case (api_key) — openai, "
        "gemini, mistral, grok, perplexity, claude. Multi-field credentials "
        "need the explicit field: languagetool.username, languagetool.api_key, "
        "archive_org.access_key, archive_org.secret_key.",
    )
    parser.add_argument(
        "--keep-image-metadata",
        action="store_true",
        help="Upload each local image exactly as it is (--publish mode). By "
        "default a JPEG, PNG or WebP is uploaded as a scrubbed copy: EXIF "
        "(including the GPS position a phone writes), XMP, IPTC and any comment "
        "removed, the EXIF orientation applied to the pixels, the ICC colour "
        "profile kept. A media-library file is public the moment it is "
        "uploaded, so this publishes whatever the camera recorded.",
    )
    parser.add_argument(
        "--wp-user",
        metavar="USERNAME",
        help="Override the WordPress username for this run only (--publish "
        "mode). Same precedence idea as --api-key, applied to "
        "publication.wordpress instead of api_keys.",
    )
    parser.add_argument(
        "--wp-password",
        metavar="APPLICATION_PASSWORD",
        help="Override the WordPress application password for this run only "
        "(--publish mode).",
    )
    parser.add_argument(
        "--no-seo-suggestions",
        action="store_true",
        help="Skip the SEO suggestion pass (one cheap model call proposing focus "
        "keyword candidates, a meta description, and an OG title) for this run. "
        "Set seo_rules.suggestions: false in the publication config to disable it "
        "permanently.",
    )
    parser.add_argument(
        "--no-timeout",
        action="store_true",
        help="Calibration: disable timeout truncation, and lift claude's and "
        "mistral's output-token ceilings to the model's own limit, so true "
        "completion times and lengths are measured",
    )
    parser.add_argument(
        "--only-model",
        metavar="PROVIDER",
        help="Calibration: run only this provider (e.g. openai) instead of the full ensemble",
    )
    parser.add_argument(
        "--expand",
        action="store_true",
        help="Add the expansion pass: propose additional sources, topics, angles "
        "and data that fit the draft's existing claim, instead of only reviewing "
        "what is already there. Off by default — it costs extra model calls, and "
        "it earns them early in a draft rather than on a final revision",
    )
    parser.add_argument(
        "--only-domain",
        metavar="DOMAIN",
        help="Calibration: run only this domain (e.g. fact_check, voice_style, completeness, "
        "argument_integrity, red_team)",
    )
    parser.add_argument(
        "--replay",
        metavar="RESULTS_JSON",
        help="Replay a captured ensemble instead of calling any models. Every run "
        "writes a run_N_<ts>_results.json beside its report; point at one to "
        "re-run consolidation, citations and reporting over it for free.",
    )
    parser.add_argument(
        "--retry-failed",
        metavar="RESULTS_JSON",
        help="Fill in the gaps from a prior run: make model calls only for the "
        "(model, domain) pairs marked failed in a run_N_<ts>_results.json, "
        "merging the new attempts onto everything that already succeeded. "
        "Requires the same draft-loading flags (--draft/--url/--raw-draft/--github) as "
        "the original run, so the same runners and prompts can be rebuilt. "
        "Mutually exclusive with --replay, which makes no model calls at all.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip every pass that reaches the network (LanguageTool grammar, link "
        "validation, Wayback, citation resolution, the SEO model calls). Combine "
        "with --replay for a run that makes no network calls at all.",
    )
    parser.add_argument(
        "--archive-only",
        action="store_true",
        help="Submit/verify Wayback Machine snapshots for every URL in the draft's "
        "own citation block ('## Sources' / '## Citations' / etc.), then exit. "
        "Makes zero model-provider calls — only HTTP to archive.org, the same "
        "check-then-submit-if-missing-or-stale machinery Pass 3 uses for a full "
        "review, just run directly against the draft's URLs instead of behind "
        "fact-check claim resolution. Costs nothing in provider terms. Requires "
        "--draft, --raw-draft or --github; mutually exclusive with --offline. "
        "With --github it commits pipeline/archive.md and pipeline/archive.json "
        "(the status of every cited URL) to the round's branch, unless "
        "--no-write-back or --github-ref.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="Enable DEBUG logging"
    )
    return parser


#: The flags that make a run something other than a review of the article, and
#: the words the messages use for them.
_NOT_A_REVIEW = (
    ("replay", "--replay"),
    ("offline", "--offline"),
    ("only_model", "--only-model"),
    ("only_domain", "--only-domain"),
    ("no_timeout", "--no-timeout"),
)


def _write_back_conflicts(args):
    return [flag for attr, flag in _NOT_A_REVIEW if getattr(args, attr)]


def _decide_write_back(args, settings):
    """Whether this run commits its review back: the flag, else the config.

    A replay, an offline run or a calibration run is not a review to hand back,
    so config's ``write_back: true`` is set aside for those, with one INFO line;
    asking for it with the flag was already a usage error.
    """
    if args.write_back is not None:
        return args.write_back
    if settings["write_back"] is not True:
        return False
    if args.github_ref is not None:
        log.info(
            "github_documents.write_back is set but not used: --github-ref reads "
            "a ref as it is and never writes back."
        )
        return False
    conflicts = _write_back_conflicts(args)
    if conflicts:
        log.info(
            "github_documents.write_back is set but not used: %s makes this run "
            "something other than a review of the article, so nothing is "
            "written back.",
            ", ".join(conflicts),
        )
        return False
    return True


def _read_github_handoff(args, settings, write_back=False):
    """Build the handoff for ``--github`` before any model call.

    Imported here, and not at the top, so a run without ``--github`` never
    imports the GitHub client or looks for a token. With ``write_back`` the
    read also runs the write-back pre-flight.
    """
    from . import github_documents

    return github_documents.load_handoff(
        args.github,
        settings=settings,
        repo=args.github_repo,
        ref=args.github_ref,
        round_number=args.round,
        pull_request=args.pr,
        write_back=write_back,
    )


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.publish_live and args.draft:
        print(
            "WARNING: --publish-live has no effect in --draft mode and will be ignored."
        )

    if args.metadata and not args.raw_draft:
        parser.error("--metadata requires --raw-draft")

    for flag, value in (
        ("--pr", args.pr),
        ("--round", args.round),
        ("--github-ref", args.github_ref),
        ("--github-repo", args.github_repo),
    ):
        if value is not None and not args.github:
            parser.error(f"{flag} requires --github")
    if args.round is not None and args.round < 1:
        parser.error("--round must be 1 or more")
    if args.pr is not None and args.pr < 1:
        parser.error("--pr must be 1 or more")
    if args.github and args.metadata:
        parser.error(
            "--github does not combine with --metadata — a round's "
            "metadata.md is read from the repository"
        )
    if args.write_back is not None and not args.github:
        parser.error(
            ("--write-back" if args.write_back else "--no-write-back")
            + " requires --github"
        )
    if args.write_back and args.github_ref is not None:
        parser.error(
            "--write-back does not combine with --github-ref — a ref is read as "
            "it is and never written back; review the round's pull request "
            "(--pr N, --round N or no flag) to write the review to it"
        )
    if args.write_back:
        for flag in _write_back_conflicts(args):
            parser.error(
                f"--write-back does not combine with {flag} — that is not a "
                "review of the article to hand back"
            )

    if not checkout_freshness.enforce(
        refuse=bool(args.write_back),
        allow_stale=args.allow_stale,
        err=lambda m: print(m, file=sys.stderr),
    ):
        sys.exit(2)

    if args.retry_failed and args.replay:
        parser.error(
            "--retry-failed and --replay are mutually exclusive — --replay "
            "makes no model calls at all, --retry-failed makes calls for the "
            "still-failed subset."
        )
    if args.retry_failed and args.publish:
        parser.error("--retry-failed only applies to draft review runs, not --publish")

    if args.archive_only and not (args.draft or args.raw_draft or args.github):
        parser.error("--archive-only requires --draft, --raw-draft or --github")
    if args.archive_only and args.offline:
        parser.error(
            "--archive-only and --offline are mutually exclusive — archive-only's "
            "entire job is the archive.org network calls --offline turns off."
        )

    try:
        api_key_overrides = parse_api_key_overrides(args.api_key)
    except ValueError as e:
        parser.error(str(e))

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Also write all log output to a persistent file so warnings aren't lost on scroll.
    # Daily rotation: one file per UTC day; same-day runs append to the same file.
    _log_dir = Path(_history_root())
    _log_dir.mkdir(parents=True, exist_ok=True)
    _log_date = datetime.now(timezone.utc).strftime("%Y%m%d")
    _file_handler = logging.FileHandler(
        _log_dir / f"pipeline_{_log_date}.log", encoding="utf-8"
    )
    _file_handler.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    _file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    logging.getLogger().addHandler(_file_handler)
    if _log_dir != Path(HISTORY_ROOT):
        log.info("History root: %s (from $CI_HISTORY_ROOT)", _log_dir)

    try:
        validate_publication_name(args.publication)
    except ValueError as e:
        log.error(str(e))
        sys.exit(1)

    try:
        if args.archive_only and args.github:
            # Writes the archive status back unless told not to, or reading a
            # ref, which is never written to. Not github_documents.write_back:
            # that setting is about reviews, and a status file the pass does
            # not write is the gap this mode exists to close.
            write_back = args.write_back is not False and args.github_ref is None
            settings = normalize_github_documents(
                load_user_config(args.config_dir).get("github_documents")
            )
            handoff = _read_github_handoff(args, settings, write_back)
            run_archive_only(
                None,
                args.publication,
                config_dir=args.config_dir,
                api_key_overrides=api_key_overrides,
                handoff=handoff,
                write_back=write_back,
            )
        elif args.archive_only:
            run_archive_only(
                args.draft or args.raw_draft,
                args.publication,
                config_dir=args.config_dir,
                api_key_overrides=api_key_overrides,
            )
        elif args.draft:
            run_draft_pipeline(
                args.draft,
                args.publication,
                config_dir=args.config_dir,
                cost_preset=args.cost_preset,
                no_timeout=args.no_timeout,
                only_model=args.only_model,
                only_domain=args.only_domain,
                expand=args.expand,
                seo_suggestions=False if args.no_seo_suggestions else None,
                replay_results=args.replay,
                retry_failed_results=args.retry_failed,
                offline=args.offline,
                api_key_overrides=api_key_overrides,
            )
        elif args.url:
            handoff = build_handoff_from_url(args.url)
            run_draft_pipeline(
                None,
                args.publication,
                config_dir=args.config_dir,
                cost_preset=args.cost_preset,
                no_timeout=args.no_timeout,
                only_model=args.only_model,
                only_domain=args.only_domain,
                expand=args.expand,
                seo_suggestions=False if args.no_seo_suggestions else None,
                replay_results=args.replay,
                retry_failed_results=args.retry_failed,
                offline=args.offline,
                handoff=handoff,
                api_key_overrides=api_key_overrides,
            )
        elif args.raw_draft:
            raw_text = _read_handoff_file(args.raw_draft)
            if args.metadata:
                metadata_text = _read_handoff_file(args.metadata)
                handoff = build_handoff_from_raw_draft_and_metadata(
                    raw_text, metadata_text, source_name=Path(args.raw_draft).stem
                )
            else:
                handoff = build_handoff_from_raw_text(
                    raw_text, source_name=Path(args.raw_draft).stem
                )
            run_draft_pipeline(
                None,
                args.publication,
                config_dir=args.config_dir,
                cost_preset=args.cost_preset,
                no_timeout=args.no_timeout,
                only_model=args.only_model,
                only_domain=args.only_domain,
                expand=args.expand,
                seo_suggestions=False if args.no_seo_suggestions else None,
                replay_results=args.replay,
                retry_failed_results=args.retry_failed,
                offline=args.offline,
                handoff=handoff,
                api_key_overrides=api_key_overrides,
            )
        elif args.github:
            settings = normalize_github_documents(
                load_user_config(args.config_dir).get("github_documents")
            )
            write_back = _decide_write_back(args, settings)
            handoff = _read_github_handoff(args, settings, write_back)
            run_draft_pipeline(
                None,
                args.publication,
                config_dir=args.config_dir,
                cost_preset=args.cost_preset,
                no_timeout=args.no_timeout,
                only_model=args.only_model,
                only_domain=args.only_domain,
                expand=args.expand,
                seo_suggestions=False if args.no_seo_suggestions else None,
                replay_results=args.replay,
                retry_failed_results=args.retry_failed,
                offline=args.offline,
                handoff=handoff,
                api_key_overrides=api_key_overrides,
                write_back=write_back,
            )
        elif args.publish:
            run_publish_pipeline(
                args.publish,
                args.publication,
                publish_live=args.publish_live,
                config_dir=args.config_dir,
                seo_suggestions=False if args.no_seo_suggestions else None,
                api_key_overrides=api_key_overrides,
                wp_user=args.wp_user,
                wp_password=args.wp_password,
                strip_image_metadata=not args.keep_image_metadata,
            )
    except (FileNotFoundError, ValueError) as e:
        log.error(str(e))
        sys.exit(1)
    except requests.exceptions.RequestException as e:
        log.error(f"Failed to fetch URL: {e}")
        sys.exit(1)


def cli():
    """Console-script entry point: run, then leave without waiting.

    The hard exit lives here and not at the end of ``main`` because
    ``os._exit`` takes the whole process with it, and ``main`` is called
    in-process by the test suite. Putting it inside ``main`` killed pytest
    itself 36% of the way through a run — and since ``os._exit(0)`` sets a
    success code, the truncated run reported green. A suite that stops early
    while claiming to pass is a worse defect than the hang this exists to fix.

    Every output file is written and closed before this runs. What is left is
    leaving, and leaving is the part that failed: litellm schedules its
    post-call logging onto its own ThreadPoolExecutor, whose non-daemon workers
    ``threading._shutdown()`` then waits for. With one wedged in a syscall that
    never returns, the run finishes and the process does not — measured
    2026-09-03 at 19 threads and 0% CPU minutes after "REVIEW COMPLETE", and
    previously at two days. See ci_core.concurrency for why nothing gentler
    reaches it.

    ``SystemExit`` is caught rather than left to propagate, so a run ending in
    ``sys.exit(1)`` — a bad config, a missing handoff — takes the same exit
    path as a successful one and cannot hang either.
    """
    # A native crash (exit 139 / 0xC0000005) kills the process without a Python
    # traceback. faulthandler writes the Python stack of every thread to stderr
    # when that happens, so the next one says where it died.
    import faulthandler

    faulthandler.enable(all_threads=True)
    code = 0
    try:
        main()
    except SystemExit as exc:
        if isinstance(exc.code, int):
            code = exc.code
        elif exc.code is not None:
            print(exc.code, file=sys.stderr)
            code = 1
    exit_without_waiting_for_foreign_threads(code)


if __name__ == "__main__":
    cli()
