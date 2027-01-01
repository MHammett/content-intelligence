# Configuration Reference

Configuration lives in several files:

- `configs/user.yaml` — your API keys, model selection, and pipeline behavior (gitignored, never committed)
- `configs/your_publication_name.yaml` — per-publication settings: voice profile, audience, WordPress credentials
- `configs/presets.yaml` — cost preset model assignments; edit to update model names without touching code

Three more are provider/model reference data rather than review settings, so they live in `ci-core` next to the shared LLM layer that reads them (`packages/ci-core/src/ci_core/configs/`):

- `pricing.yaml` — per-million-token prices, plus the per-search fees grounded calls pay on top of tokens (`search_fees`), for cost estimation; update when providers change prices
- `model_registry.yaml` — model deprecation tracking; edit to add superseded entries and bump the date
- `timeouts.yaml` — sliding-scale timeout model (size × model × effort multipliers)

The first two are gitignored and have example templates you copy (`user.example.yaml`, `publication.example.yaml`, plus worked examples in `examples/`). Those templates ship inside the package, under `packages/ci-article-review/src/ci_article_review/configs/` — a checkout has no `configs/` at all until `uv run ci-setup` creates one. The rest are committed defaults — they ship with the repo and *are* their own reference; edit them in place, no copy step.

---

## Step 1: Run setup

The fastest way to scaffold configs is the built-in setup command, which also verifies dependencies:

```powershell
uv run ci-setup --publication your_publication_name
```

This creates `configs/`, copies both example templates, and prints exactly what to fill in.

**Manual copy** (if you prefer to do it yourself):

```powershell
# PowerShell
New-Item -ItemType Directory -Force configs
copy packages\ci-article-review\src\ci_article_review\configs\user.example.yaml configs\user.yaml
copy packages\ci-article-review\src\ci_article_review\configs\publication.example.yaml configs\your_publication_name.yaml
```

```bash
# macOS / Linux / Git Bash
mkdir -p configs
cp packages/ci-article-review/src/ci_article_review/configs/user.example.yaml configs/user.yaml
cp packages/ci-article-review/src/ci_article_review/configs/publication.example.yaml configs/your_publication_name.yaml
```

The `.gitignore` excludes the whole `configs/` directory — everything in it, at any depth, not just the `*.yaml` at its top level. Nothing under it is tracked, so your keys will not be committed, and neither will a backup copy you leave beside them.

---

## user.yaml

### API keys

```yaml
api_keys:
  openai:
    api_key: sk-...

  gemini:
    api_key: AI...        # omit when using provider: vertex_ai

  mistral:
    api_key: your_mistral_key

  # Optional
  perplexity:
    api_key: your_perplexity_key

  grok:
    api_key: your_grok_key

  claude:
    api_key: your_claude_key

  languagetool:
    username: your_email@example.com
    api_key: your_languagetool_key

  # Optional — authenticates Wayback Machine "Save Page Now" submissions for
  # resolved citations that aren't archived yet
  archive_org:
    access_key: your_access_key_here
    secret_key: your_secret_key_here
```

**`archive_org`** is optional. The pipeline submits unarchived citation URLs to archive.org either way; credentials switch it from the unauthenticated capture endpoint to the authenticated SPN2 endpoint, which has higher rate limits, returns a job id, and — the part that matters for the report — lets the pipeline ask `/save/status/<job_id>` how a capture actually went. That endpoint is credential-only, so without a key pair a queued capture can never be followed up. Get a key pair at <https://archive.org/account/s3.php>. See [CITATIONS.md](CITATIONS.md#wayback-machine-behavior) for what the submission actually does.

Note that the `mistral` key does double duty: besides its review passes, it powers the citation relevance check that gates the "verified" confidence tier. Without it, citations are fetched and checksummed but not relevance-confirmed — see [CITATIONS.md](CITATIONS.md#confidence-tiers).

Instead of putting keys directly in the YAML, you can use environment variables:

```yaml
api_keys:
  openai:
    api_key: ${OPENAI_API_KEY}
```

Copy `.env.example` to `.env`, fill in the values. The pipeline loads `.env` automatically.

---

### API key precedence

Four tiers, most to least specific — a value at a higher tier overrides the same provider's value at every lower one:

1. **`--api-key` on the CLI** (`ci-review` and `ci-check`, repeatable). Highest precedence, scoped to that one invocation — nothing is written to disk. `PROVIDER=VALUE` is shorthand for the common case, the provider's `api_key` field: `openai`, `gemini`, `mistral`, `grok`, `perplexity`, `claude`. A credential with more than one field needs the explicit `PROVIDER.FIELD=VALUE` form: `languagetool.username`, `languagetool.api_key`, `archive_org.access_key`, `archive_org.secret_key`.
   ```powershell
   uv run ci-review --draft handoff.md --publication mypub --api-key openai=sk-proj-...
   uv run ci-review --draft handoff.md --publication mypub --api-key languagetool.username=me@example.com
   ```
   WordPress credentials aren't under `api_keys` (they live in `publication.wordpress`), so they get their own flags instead: `--wp-user` / `--wp-password`, valid with `--publish`.
2. **A publication config's own `api_keys` section.** Same shape as `user.yaml`'s, and it only has to name the providers/fields it overrides — anything it doesn't mention falls through to `user.yaml`. Useful when one publication bills to a different OpenAI project, say. (WordPress credentials don't have a separate override tier here — a publication config's own `wordpress.*` fields already *are* this tier, which is what `--wp-user`/`--wp-password` sit above.)
   ```yaml
   # configs/mypub.yaml
   api_keys:
     openai:
       api_key: ${MYPUB_OPENAI_API_KEY}
   ```
3. **`user.yaml`'s `api_keys` section**, `${VAR}`-resolved against `.env` (see below). The shared fallback every publication sits on top of.
4. **A bare OS environment variable**, when nothing above defines it — the pipeline still runs, it just isn't pinned to a specific `.env` entry or config.

Within tier 3, `.env` always wins over a same-named OS environment variable — not the reverse. If both define `OPENAI_API_KEY` with different values, the `.env` value is what gets used, so editing `.env` always takes effect regardless of what's already set in your shell or user profile. `ci-check --publication <name> --show-keys` prints exactly which value each provider resolved to and, if `.env` and the OS disagree, an unprompted `NOTE` names the variable — informational, since the outcome is no longer ambiguous, but worth confirming the winner is the one you meant.

This precedence isn't unique to `ci-review`/`ci-check` — `ci-discover` and `ci-style-profile` (package `ci-style-profile`) read the same `configs/user.yaml` and `.env`, and resolve `${VAR}` the same `.env`-wins way (tiers 3–4; they don't have a publication-config or `--api-key` concept of their own, so tiers 1–2 don't apply there).

This replaced an earlier design where a pre-existing OS-level variable silently beat `.env` with no override available short of unsetting the shell variable — the exact shape of a real incident where a stale `OPENAI_API_KEY` billed the wrong project for days before anyone noticed. `--api-key` and per-publication `api_keys` exist so an intentional override now has a place to go instead.

---

### Model configuration

Two forms are accepted. Mix and match — each model can use either form independently.

**Simple form:** model name as a string, uses the provider's public API.

```yaml
models:
  openai: gpt-5.6-terra       # gpt-5.6-sol for max quality, gpt-5.6-luna for economy
  gemini: gemini-3.5-flash    # what every preset runs; the 2.5 models retire on Vertex AI 2026-10-20 (PROVIDERS.md)
  mistral: mistral-large-latest
  perplexity: perplexity/sonar      # Perplexity's Agent API; what every preset runs (PROVIDERS.md)
  grok: grok-4.3              # what `wide` runs; grok-4.6 adds reasoning_effort (low to xhigh)
  claude: claude-sonnet-5     # claude-opus-5 for more depth, claude-haiku-4-5-20251001 for least cost
```

**Extended form:** dict with `model`, optional `provider`, and provider-specific fields.

```yaml
models:
  gemini:
    provider: vertex_ai
    model: gemini-3.5-flash
    project: your-gcp-project-id
    location: us                 # the US multi-region; see "Vertex AI (Gemini)" below
    # credentials_file: C:\Users\you\keys\my-project.json   # omit = ADC
```

#### Disabling a model

Use `enabled: false` to skip a model without removing its key — useful when comparing runs:

```yaml
models:
  grok:
    enabled: false
    model: grok-4.3
```

#### Restricting which prompts a model runs

Use `prompts:` to override the thoroughness preset for a specific model. This model will only run the listed domains regardless of the thoroughness setting:

```yaml
models:
  perplexity:
    model: perplexity/sonar
    prompts: [fact_check]   # only run fact-check; skip voice, argument, etc.
```

Valid domain names: `fact_check`, `voice_style`, `completeness`, `argument_integrity`, `red_team`

The `prompts:` list is an **infrastructure key** — it survives `cost_preset` overrides. If you set `prompts:` in `models:` for a provider, the preset will not clear it even when it overrides the model ID and reasoning flags.

Claude used to be the standard example here, kept off `fact_check` because it could not search. It can now: it searches wherever `web_search` covers the domain — the key works as in [OpenAI web search](#openai-web-search) — and the `maximum` preset sets `web_search: [fact_check]` for it. A `prompts:` list that still drops `fact_check` from Claude keeps it off that domain under every preset, so the `maximum` preset's search never runs.

#### Narrowing a whole run to a subset of domains

`prompts:` is also the way to run an entire review on fewer than five domains —
set it on *every* model, in a copy of `configs/`, and point `--config-dir` at
the copy. Measured 2026-09-10 on an About page: 23 calls across four domains
instead of 29 across five.

Reach for that rather than repeated `--only-domain`. That flag is single-valued,
so N domains means N invocations — the *same* total call count, no saving — and
it sets `backfill=False` (see "Backfill" below), so each domain also loses its
top-up when a model is unavailable. You get N reports and N history entries
under one key. It exists to price one cell, not to select domains.

Both backfill and the empty-domain substitution pass re-check `prompts:`, so an
excluded domain stays excluded even when another model fails. The report says so
rather than leaving a silent hole: a "Domains not reviewed" banner, plus a
per-section line reading "empty because nothing ran, not because the draft is
clean."

`.env` is found by `find_dotenv()` walking up from the working directory, not
from `--config-dir`, so a config directory copied to a scratch path still
resolves the real credentials as long as you run from the checkout.

#### Checking a run's shape before paying for it

There is no dry run that makes model calls free, but the two things most likely
to be wrong are both answerable offline by importing the code:

```python
# Does the handoff parse? Prints every field; look for empty strings.
from ci_article_review.handoff_parser import parse_metadata_only
print(parse_metadata_only(open("metadata.md", encoding="utf-8").read()))

# Which calls will actually be made?
from ci_article_review.pipeline import _build_assignments
print(_build_assignments(thoroughness, models, api_keys, drafting_model="claude"))
```

The first is the only way to catch the silent-drop failure in the handoff
parser, which does not error on a malformed header — it returns an empty
section and the review runs against it. The second prints the exact
`(model, domain)` pairs, so a narrowed config can be diffed against the
baseline before either one is paid for.

#### The three timeout layers (streaming)

The review adapters stream responses (Server-Sent Events). That splits "the timeout" into three layers with distinct jobs — knowing which is which is the key to tuning:

| Layer | What it bounds | Typical size | Set by |
|---|---|---|---|
| **First-byte allowance** | How long to wait for the stream to *start* (the socket read timeout) | generous and per-model — 120s default; 160s for grounded Gemini/Perplexity (search runs before the first token); 200s, 260s or 500s where a preset overrides it | `stream_read_timeout` per model, else the `thorough`/`maximum` preset's override, else the provider default |
| **Inter-chunk stall detector** | Max silence *between* chunks once the stream has started | tight and constant — **60s for every provider** | `stream_gap_timeout` per model, else the 60s default |
| **Per-task wall-clock backstop** | Total time one model+domain call may run before the pipeline thread kills it | the sliding-scale computed value (below) | `timeout_seconds` per model, else computed |
| **Global batch ceiling** | Outer bound on the whole parallel batch | slowest backstop + retry + slack | derived (`_global_ceiling()`) |

**Why streaming matters:** before streaming, a model that buffered its entire 16–30k-token reasoning+output and sent nothing until done forced the *socket* read timeout to cover the full compute time (gpt-5.5 xhigh needed an ~819s per-call timeout). With streaming, tokens arrive incrementally, so the socket timeout becomes the **gap between tokens** — small and constant regardless of total length, and a hang/stall is caught in ~120s instead of after the whole giant budget elapses.

Streaming does **not** make a long generation finish faster — that gpt-5.5 xhigh call still emits tokens for ~800s. So the **wall-clock backstop still must cover the genuine total generation time**; it just no longer has to absorb "model sent nothing for 800s, is it hung?" — the read-gap layer answers that.

**Why the first two layers are separate knobs.** They were one value until 2026-08-15, and that single value had to be large enough to survive a grounded model's search phase — which is how Perplexity's reached 500s, in four bumps (160 → 280 → 350 → 500), each one chasing a slow-but-alive call. (It stood until 2026-09-28, when the presets moved to Perplexity's Agent API, which reports each step of its search and runs on the 160s default.) The side effect was that a genuinely *dead* Sonar connection also took over eight minutes to notice, which removes the one thing a stall detector is for. Splitting them lets the first-byte allowance stay generous per model while the stall detector goes back to a tight 60s for everyone: once a stream has started emitting, a healthy provider keeps emitting (the worst gap ever observed here is ~8s, from gpt-5.5's xhigh reasoning-summary deltas), so a minute of silence means dead, not slow.

The stall detector is enforced outside the socket, because iterating a stream blocks *inside* a socket read and cannot be interrupted by a clock check in the consuming loop. If you raise `stream_read_timeout` for a slow-starting model, you do **not** need to touch `stream_gap_timeout` — that is the whole point of them being separate.

**Measuring them.** Every `[CALIBRATION]` log line ends with `first_byte=` and `max_gap=`: the longest the call went without receiving anything before real output began, and after — the numbers `stream_read_timeout` and `stream_gap_timeout` have to exceed. Both budgets restart on every chunk, so every chunk ends a silence, but only real output (the stall detector's own test) moves a stream from the first phase to the second. There is one value per stream, oldest first, so a call whose first attempt stalled shows two. A stream cut short in a phase can only give a lower bound for it, written `>120.02s`; `-` means the phase never began. The report's `api_call_log` has the same values under `stream_timing`, with the budgets in force and `first_output_s` (request to first real output). Do not size either knob from a single-call run: stalls track concurrency, and an isolated call reproduces the healthy case by construction — see the CONCURRENCY note in `presets.yaml`.

**Caveat found in production:** the 120s default read gap assumed only *grounded* (search) calls have a long silent period before the first token. In practice, `high`/`xhigh` reasoning effort also produces a long silent stretch — the model "thinks" with zero bytes on the wire, not even a keep-alive — before it starts streaming visible output. Observed directly: `gpt-5.5` at `xhigh` failed 5/5 calls at ~121s with 0 output tokens against the 120s default. The presets ship a `stream_read_timeout` override wherever a model has needed one: 200s for Mistral at `high` (`thorough` and `maximum`), 260s for Gemini at `maximum`, where grounding and extended thinking stack (below), and 500s for Grok at `thorough` and `maximum`, where 28 measured streams put nine silences past the 120s default — worst 354.1s — every one of which then completed. OpenAI needs none, because its Responses API streams reasoning summaries through the silent phase, and Perplexity's Agent API reports each step of its search, so it runs on the grounded 160s default (the notes in `presets.yaml` have the measurements). If you define a custom preset or override `reasoning_effort` to `high`/`xhigh` on a provider the built-in presets don't cover, set `stream_read_timeout` yourself — don't rely on the 120s default.

The two silent-period causes **stack** when a model does both at once. The `maximum` preset's Gemini entry used to be gemini-2.5-pro with `thinking_budget: 16000`, on top of the model's default 160s grounded read gap; a live Vertex AI run timed out at 205.78s (search + extended thinking, both silent, ahead of the 160s default). The entry carried its own `stream_read_timeout: 260` for this reason, and the gemini-3.5-flash entry that replaced it (`thinking_level: high`) keeps it. On a 9,456-character draft its worst first byte was 24s and its longest call 135s, so 260 has room there; a long draft is unmeasured. Grounding and reasoning-effort overrides aren't mutually exclusive, so check whether both apply when tuning a custom config.

#### Wall-clock backstop is automatic (sliding scale)

You normally don't set timeouts at all. After pre-analysis, the pipeline sizes each model's **wall-clock backstop** from the draft's **character count**, the **model**, and the **reasoning effort**, using the multiplier tables in [`ci-core`'s `timeouts.yaml`](../packages/ci-core/src/ci_core/configs/timeouts.yaml):

```
effective = clamp( base × size_mult × model_mult × effort_mult × variance_margin,  floor,  task_timeout_seconds − 15 )
```

So a short economy run gets a small backstop and a 10k-word `maximum` run gives gpt-5.5 xhigh its full budget (~1020s) — no hand-tuning. `pipeline.task_timeout_seconds` is the absolute ceiling the formula clamps to. Edit `timeouts.yaml` to retune (the model/effort values are calibrated; the size buckets are anchored to one ~74k-char document and are reasoned estimates elsewhere).

**`variance_margin`** is a single global safety buffer (default `1.25`) multiplied onto every computed backstop. The multipliers target *typical* completion time; this margin covers run-to-run variance in **total** time (reasoning output volume swings widely). Under streaming it no longer has to cover *stall* uncertainty — the read-gap layer catches stalls directly — so it can be tuned lower than under buffered POSTs. Raise it for more headroom (longer worst-case waits), lower it to fail faster. The trade is purely worst-case wait, not typical run time — calls return the instant they finish.

To **override the read gap** for a specific model, set `stream_read_timeout` (seconds) on it — useful for a grounded model whose live search delays the first token. To **override the wall-clock backstop**, set `timeout_seconds` explicitly — that value wins and skips the formula:

#### Per-model timeout overrides

Set `timeout_seconds` per model to override the sliding-scale **wall-clock backstop**; set `stream_read_timeout` to override the **inter-token read gap**:

```yaml
models:
  gemini:
    provider: vertex_ai
    model: gemini-2.5-flash
    timeout_seconds: 540        # wall-clock backstop for live-search fact-check
    stream_read_timeout: 200    # allow a longer first-token gap while it searches

  mistral:
    model: mistral-medium-3-5
    reasoning_effort: high
    timeout_seconds: 240        # total-time headroom for reasoning on long articles

  claude:
    model: claude-opus-5
    timeout_seconds: 900        # only if the computed budget keeps cutting it off
```

Under streaming the adapter passes `timeout=(connect, read_gap)` to the HTTP request, where `read_gap` is the **inter-token** allowance (constant, from `stream_read_timeout` or the adapter default) — **not** `timeout_seconds`. The big `timeout_seconds` value is enforced separately as the pipeline's per-task thread wall-clock backstop. Set `pipeline.task_timeout_seconds` high enough to accommodate your slowest model's genuine total generation time (streaming detects stalls quickly but does not shorten a legitimately long generation).

`timeout_seconds` is an **infrastructure key** — it survives `cost_preset` overrides. If you set it in `models:` for a provider, the preset will not clear it. So do `stream_read_timeout` and `stream_gap_timeout`, and where the preset sets one of them as well — Mistral's 200 and Grok's 500 at `thorough` and `maximum`, Gemini's 260 at `maximum` — yours is what runs. Config load warns when yours is the lower of the two, because each of those preset values was raised after real calls ran past a lower one; remove the key to run the preset's value, or raise it. An empty value (`stream_read_timeout:` with nothing after it) is warned about too: the client reads it as unset, so the provider default runs rather than the preset's value.

#### Output-token ceiling is automatic too

Claude and Mistral are the two providers whose requests carry an output-token ceiling (`max_tokens`); the other four run to the model's own limit (checked 2026-10-24: gpt-6.x 128,000, gemini-3.5-flash 65,536, grok-4.x "no text output limit", sonar undocumented). The pipeline sizes that ceiling per call for every Claude and Mistral pass, from [`ci-core`'s `output_tokens.yaml`](../packages/ci-core/src/ci_core/configs/output_tokens.yaml):

```
max_tokens = reasoning_tokens[effort]
           + max(answer_tokens[domain] × size_mult, answer_tokens_per_char[domain] × chars, answer_floor_tokens)
```

clamped to the model's output limit and to what its context window leaves after the prompt. `size_mult` is the wall-clock formula's own size table, so the two scale together. The ceiling counts **thinking**: every truncated pass on record up to 2026-09 ran out while reasoning, including on drafts under 5,000 characters, which is why reasoning is a flat term (0 on a pass that does not reason — `effort` / `reasoning_effort` unset or `none`, on a model that does not think by default; see [below](#claude--adaptive-vs-extended-thinking)). The answer term scales with the draft two ways, and the larger wins: the size table, which shapes small and medium drafts, and for `fact_check` a straight line of 0.35 tokens per character (0.25 until 2026-11-10), which takes over from about 40,000 characters — on a 190,170-character draft at `maximum`, `mistral:fact_check` wrote 154 `confirmed` entries and hit the table's 50,000 before any other bucket (2026-10-23); the line now gives that pass 98,560 (79,543 at 0.25). The rate is the largest that keeps a 62,000-character `maximum` pass inside `task_timeout_seconds` at the slowest rate on record; see the measurement in `output_tokens.yaml` (issue #476). A capped model's wall-clock backstop is raised, if it has to be, to the time a healthy call needs to reach its ceiling — otherwise a longer ceiling just turns truncations into timeouts. Past roughly 64,000 characters at `maximum` that time exceeds `task_timeout_seconds` (1100) at the slowest healthy rate on record, and the task ceiling, not the token ceiling, is what bounds the pass; raise `task_timeout_seconds` for drafts that size if a `fact_check` keeps timing out.

The call log records `finish_reason` beside `max_tokens` and `truncated`, so a capture says whether the provider stopped on its own (`stop`), at the ceiling (`length`), or otherwise.

A truncated pass is reported as **PARTIAL**: the complete findings it wrote are kept, and the report names which of its output buckets never arrived — in the header, and above the section it feeds.

To set a ceiling yourself, put `max_tokens` on the model. Like `timeout_seconds`, it is an infrastructure key that survives `cost_preset`. `--no-timeout` lifts the ceiling to the model's own limit as well as the backstop, so a calibration run measures a call's real length instead of the ceiling.

---

### Reasoning controls

Each provider exposes reasoning differently. All can be set in the extended model config.

#### OpenAI — `reasoning_effort`

Valid for `gpt-5.x` models. Controls the depth of the model's chain-of-thought before output.

```yaml
models:
  openai:
    model: gpt-5.6-terra
    reasoning_effort: medium    # none | low | medium | high | xhigh
    timeout_seconds: 300
```

`gpt-5.6-sol`, `gpt-5.6-terra` and `gpt-5.6-luna` all default to `medium` if you omit the parameter (OpenAI's model pages, checked 2026-09-19), and the pipeline sends nothing when it is unset. So the `economy` and `wide` presets, whose `gpt-5.6-luna` entry sets no effort, reason at `medium`; it is `none` that turns reasoning off. `xhigh` is slow: `gpt-5.6-sol` calls at `xhigh` in saved runs took a median of about 370s (140–800s over 23 calls), against about 25s for `gpt-5.6-luna` with no effort set.

#### Claude — adaptive vs extended thinking

**Critical distinction:** the mode depends on the model. Using the wrong mode causes a 400 error.

| Model | Thinking mode | With no `effort` set | How to configure |
|---|---|---|---|
| claude-opus-5, claude-sonnet-5 | Adaptive | **Thinks, at `high`** | `effort: low/medium/high` — controls depth |
| claude-fable-5 | Adaptive (always on, cannot be turned off) | Thinks, at `high` | `effort:` controls depth |
| claude-opus-4-8, claude-sonnet-4-6 | Adaptive | Does not think | `effort: low/medium/high` — turns it on and controls depth |
| claude-haiku-4-5-20251001 | Extended (opt-in) | Does not think | `thinking_budget: N` — token ceiling |

Leaving `effort` unset is not "no reasoning" on Opus 5 or Sonnet 5: Anthropic's API thinks by default on those models, at its default effort of `high`, so the run is the same as `effort: high`, and the pipeline sizes its output ceiling and wall-clock budget the same way. Set `effort: low` or `medium` to spend less. (Per-model defaults: Anthropic's [thinking troubleshooting](https://platform.claude.com/docs/en/build-with-claude/thinking-troubleshooting) page.)

**Do not** set `thinking_budget` on Opus 5, Sonnet 5, Opus 4.8, or Fable 5. It asks for extended thinking, which Claude 4.7 and later models reject with a 400 (`"thinking.type.enabled" is not supported for this model`); Sonnet 4.6 still accepts it, but Anthropic has deprecated it there. Use `effort:` instead. Haiku 4.5 is the model `thinking_budget` is for: extended thinking is its only mode.

```yaml
# Opus 5 or Sonnet 5 — adaptive thinking, control effort level
models:
  claude:
    model: claude-sonnet-5
    effort: medium          # "low" | "medium" | "high" — unset runs at "high"

# Haiku 4.5 — extended thinking with token budget
models:
  claude:
    model: claude-haiku-4-5-20251001
    thinking_budget: 5000   # allocates up to 5K reasoning tokens
    timeout_seconds: 240
```

#### Gemini — `thinking_level` and `thinking_budget`

```yaml
models:
  gemini:
    model: gemini-3.5-flash
    thinking_level: medium   # minimal, low, medium or high; omit = Google's default for the model
```

The two generations take different controls, and the client sends the one the model takes:

- **Gemini 3 and later** (`gemini-3.5-flash`, `gemini-3.5-flash-lite`, ...) think by `thinking_level`: `minimal`, `low`, `medium` or `high` (3.7 and 3.8 Flash take no `minimal`). Google's defaults, from its Vertex AI [thinking guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/thinking), are `medium` for 3.5 Flash and `minimal` for 3.5 Flash-Lite and 3.1 Flash-Lite. The client hands the level to litellm as `reasoning_effort`, which turns it into `thinkingConfig {thinkingLevel, includeThoughts}`. **State one:** `includeThoughts` is what streams the model's thought summaries while it thinks, and a request with no level sends no `thinkingConfig` at all, so the model thinks silently and the connection sits idle.
- **A `thinking_budget` does nothing on a 3.x model.** litellm discards the number and sends `includeThoughts: true` alone, so the model runs at its default level while the config reads as a budget (checked on the wire against litellm 1.96.2 on 2026-09-19; the source reads the same through 1.103-dev). Config load warns. Google's guide says a 3.x request that sets both a level and a budget returns an error.
- **Gemini 2.5** thinks by `thinking_budget`: 2.5 Flash takes 1–24,576 tokens, 2.5 Flash-Lite 512–24,576 and 2.5 Pro 128–32,768; unset, each thinks dynamically, up to 8,192. `0` turns thinking off on 2.5 Flash and Flash-Lite. **Thinking cannot be turned off on 2.5 Pro.** A `thinking_level` on a 2.5 model is not sent (Google rejects it), and config load warns.

**The level also decides how much the model searches.** Every Gemini call carries the Google Search tool, and 3.5 Flash searched 20 times in one fact_check at `low`, 82 at `medium` and 77 at `high`; 3.5 Flash-Lite searched 0 times at `low` and 8 at `medium` (measured 2026-09-27, one 9,456-character draft; the figures are in `presets.yaml`). Each query is billed after the first 5,000 a month, which is why the presets use `low` below `thorough`.

**Temperature.** The client sends 0.2 to Gemini 2.5 and none to Gemini 3 and later, because Google says to leave theirs at the default, 1.0. To send one, put `temperature: 0.2` on gemini under `models:` — it survives a cost preset, like the other per-model settings above — or under `pipeline.preset_overrides.gemini`.

#### Grok — `reasoning_effort`

Grok reasoning used to be chosen by model name. grok-4.5 and grok-4.6 now take a
real `reasoning_effort` (xAI's [reasoning guide](https://docs.x.ai/docs/guides/reasoning)
lists `low`, `medium`, `high` and `xhigh`, default `high`; `xhigh` is 4.6-only, and
4.5 treats it as `high`). Which form applies depends entirely on the model:

```yaml
models:
  grok:
    model: grok-4.6
    reasoning_effort: low     # low | medium | high | xhigh
```

**Unset is not off.** It resolves to the provider default, which for grok-4.6 is
`high` — so omitting the flag buys the most expensive setting. Every preset that
runs grok-4.6 now states what it wants for that reason.

Verified live 2026-09-05: litellm forwards the parameter to xAI with no
client-side rejection and none of the `allowed_openai_params` escape hatch
Mistral needs, and Grok honours it — ~380 completion tokens at `low` against
~1060 at `high` on the same prompt, a 3x difference in both tokens and latency.

xAI's guide lists no other Grok model as taking `reasoning_effort`, so no preset
sends it to grok-4.3 (which `wide` runs) or to the 4.20 variants, where reasoning
is chosen by picking the `-reasoning` or `-non-reasoning` model. Sending it to a
model that does not take it risks a 400 for no gain.

#### Mistral — `reasoning_effort`

Mistral reasoning runs on `mistral-medium-3-5` (not on standard models like `mistral-large-latest`). Two critical constraints:

1. **Model ID:** The reasoning model is `mistral-medium-3-5` — the `-latest` suffix variant does not exist and returns a 400 error.
2. **Accepted values:** Only `"high"` and `"none"` are accepted. `"low"` and `"medium"` return a 400 error.

Standard Mistral models (`mistral-large-latest`, `mistral-small-latest`) do not support `reasoning_effort` at all and will return a 400 error if you add it.

```yaml
# Reasoning model (replaces deprecated magistral-medium-latest)
models:
  mistral:
    model: mistral-medium-3-5
    reasoning_effort: high    # only "high" or "none" accepted on this model
    timeout_seconds: 240

# Standard model (no reasoning)
models:
  mistral:
    model: mistral-large-latest
    timeout_seconds: 240
```

The `balanced` cost preset uses `mistral-medium-3-5` without a `reasoning_effort` flag (no `"low"` tier available). `thorough` and `maximum` use `reasoning_effort: "high"`.

---

### OpenAI web search

GPT-5.x can run through the OpenAI Responses API with live web search enabled. Restrict it to the domains that can use it:

```yaml
models:
  openai:
    model: gpt-5.6-terra
    web_search: [fact_check]    # only fact_check searches
```

`web_search: true` is still accepted and means every domain, which is what you almost never want. Search bills per search on top of tokens, and among the always-on domains only `fact_check` has any use for it — there it replaces training recall with a live-fetched `source`. `voice_style` matches the draft against a voice profile, and `completeness`, `argument_integrity` and `red_team` all reason about the draft in front of them. At `maximum` thoroughness, where OpenAI runs all five domains, the list form is the difference between one paid search context per run and five.

**`expansion` is the second domain worth listing**, on the runs where you use it. It is the opt-in pass behind `--expand`, and the bucket carrying most of its value is `sources` — a model without search is reaching into training recall for URLs, which is exactly the condition that produces invented ones. If you run `--expand` with a non-grounded model, add it:

```yaml
    web_search: [fact_check, expansion]
```

Perplexity needs nothing here: its `web_search` tool is attached to every call, and the model decides whether to use it. Gemini and OpenAI do. The pipeline fetches every URL the pass returns either way and reports how many resolved, so you can see directly what search bought you.

If the Responses API is unavailable it falls back to standard chat completions silently.

One tradeoff to weigh before enabling it: Gemini and Perplexity are already search-grounded fact-checkers. Consensus scoring treats agreement between models as evidence, and three search-grounded checkers agreeing is weaker evidence than three independent ones agreeing, because they may be reading the same page. Enabling it trades an independent recall-based check for a third correlated live one.

Note also that annotations come back structurally empty under this pipeline's JSON-only prompts. Search runs and the `source` field improves; the annotation list does not populate.

---

### Vertex AI (Gemini)

Switch Gemini from AI Studio to a reserved capacity pool:

```yaml
models:
  gemini:
    provider: vertex_ai
    model: gemini-3.5-flash
    project: your-gcp-project-id       # GCP project ID (not display name)
    location: us                       # optional; see below
    # credentials_file: path\to\key.json  # omit to use Application Default Credentials
```

`provider` takes `ai_studio`, the default, or `vertex_ai`. Any other value is refused when the config loads.

`location` is optional and depends on the model, because Vertex serves the Gemini 3.x models at `global` and the `us` and `eu` multi-regions and at no regional endpoint (`us-central1` included), and the 2.5 models the other way about. Not set, it is **`us` for a 3.x model** (the US multi-region, which keeps processing in the United States) and litellm's `us-central1` for a 2.5 model. `global` is available at 10% less, without a say in where the processing happens. A US region such as `us-central1` on a 3.x model is sent to `us`, with a warning, so a config written for 2.5 keeps working. The full table is in [PROVIDERS.md](PROVIDERS.md#option-b--vertex-ai-reserved-capacity-no-503s), which also has the setup walkthrough.

---

### Azure OpenAI

```yaml
api_keys:
  openai:
    api_key: your-azure-resource-key   # NOT an OpenAI key

models:
  openai:
    provider: azure
    model: gpt-5.6-terra               # the model the deployment serves
    endpoint: https://my-resource.openai.azure.com
    deployment: my-gpt5-deployment
    # api_version: 2025-04-01-preview  # optional; defaults to preview
```

`provider` takes `openai`, the default, or `azure`. Any other value is refused when the config loads, and so is an Azure block without an `endpoint` and a `deployment`.

Requests go to the Responses API on your resource, `<endpoint>/openai/v1/responses`, with the deployment as the model and the key in an `api-key` header. The endpoint is the resource URL; the OpenAI SDK base URL from Microsoft's samples, which ends in `/openai/v1/`, works too.

- **`deployment` decides what runs.** `model` names what it serves: it prices the call and names it in the report, and no cost preset changes it. Without one, the call is named after the deployment, which Azure names after its model unless told otherwise.
- **`api_version`** defaults to `preview`, Azure's v1 API. A dated version must be `2025-03-01-preview` or later, when Azure added the Responses API; an older one is refused when the config loads. This page used to show `2024-02-01`, from when this route used Chat Completions.
- **No fallback model.** A fallback is a model id, and Azure takes only your deployments. Provisioned throughput deployments do not 503 anyway.
- **Pricing** uses OpenAI's rates from `pricing.yaml`. Azure's can differ, and provisioned throughput bills by the hour, not the token.
- **Live search** (`web_search`) uses Azure's own web search tool, which runs on Grounding with Bing and may need enabling for your resource. Data sent to it leaves your Azure compliance boundary ([Microsoft](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/web-search)).
- **Wire-verified only.** This route has been checked against the requests litellm builds, never against a live Azure resource. Run `ci-check` first: its Azure check makes the pipeline's own call.

---

### Azure AI (Mistral)

```yaml
api_keys:
  mistral:
    api_key: your-azure-endpoint-key

models:
  mistral:
    provider: azure
    model: mistral-large-latest        # the name the endpoint is called with
    endpoint: https://Mistral-Large-abc.eastus2.inference.ai.azure.com
    # api_version: 2024-05-01-preview  # a Foundry endpoint needs one
```

`provider` takes `mistral`, the default, or `azure`, and an Azure block needs an `endpoint`.

- A **serverless endpoint** serves one model and takes the key as a Bearer token. Requests go to `<endpoint>/chat/completions`.
- A **Foundry endpoint**, `https://<resource>.services.ai.azure.com/models`, takes `model` as the deployment name, the key in an `api-key` header, and needs `api_version`.
- As for Azure OpenAI: no cost preset changes `model`, there is no fallback model, calls are priced at Mistral's rates, and the route is wire-verified only.

---

### Pipeline behavior

```yaml
pipeline:
  grammar_pass: true            # false = skip LanguageTool entirely
  parallel_review_calls: true
  retry_on_failure: true
  retry_delay_seconds: 10
  recovery_passes: 1            # additional passes after the main batch, retrying only calls still marked failed
  recovery_delay_seconds: 30    # pause before each recovery pass — deliberately coarser than retry_delay_seconds
  abort_if_all_provider_calls_fail: false
  task_timeout_seconds: 1100    # absolute ceiling for the sliding-scale timeout model; formula clamps to this − 15
  cost_preset: wide             # economy | wide | balanced | thorough | maximum

  link_validation: true         # check HTTP status of every URL in the draft
  wayback_link_check: true      # also query the Wayback Machine for each URL
  wayback_snapshot_stale_days: 180  # snapshots older than this are flagged [STALE]
  wayback_lookup_cache: true    # remember archive.org answers between runs
  wayback_shared_rate_limit: true  # one archive.org clock for every run on this machine
  archive_all_sources: true     # archive every Sources-list URL, not only resolved claims
  archive_followup: true        # capture and compare after the review, slowly, in the background
  page_store: true              # keep fetched citation pages; reuse only on a 304

  drafting_model: claude        # excluded from voice_style — see below
  prompt_cache_layout: false    # see "Prompt cache layout"
```

**`recovery_passes`/`recovery_delay_seconds`** re-attempt only the (model, domain) calls still marked failed after the main ensemble batch — a run that comes back 28/30 calls otherwise costs the same as a clean one, and the only way to fill the gap was a full re-run. A call whose error text looks permanent (bad key, archived account, quota exhausted) is skipped rather than retried every pass: it will fail the same way each time and only spends money to learn that again. Set `recovery_passes: 0` to disable. Not run for `--replay`, which makes no model calls at all.

**An empty `fact_check` answer is retried once too**, whatever `recovery_passes` is above zero, when another model in that domain found items. `fact_check` files every claim it reviews into one of its seven buckets, so an all-empty answer says no claim was reviewed; in the saved runs it was always a short answer (167 to 1,080 completion tokens, against 3,870 to 27,567 for the full ones) from one model while the others found 9 to 61 items. The earlier answer is kept if the retry is empty again or fails, and both attempts are billed (the earlier one under `discarded_attempts` with reason `EmptyResult`). Nothing is retried when every model in the domain is empty or the model is alone in it, because then nothing says the answer is wrong, and the flag domains (`voice_style`, `red_team` and the rest) are left alone, because "no flags" is a normal answer there and a retry would spend money on every clean draft. The log says `Empty-result retry: N of M returned items on the second ask`.

**`--retry-failed RESULTS_JSON`** is the manual counterpart to `recovery_passes`, for when the gap surfaces after the fact — the automatic passes exhausted their budget, or a run predates them. It loads a prior run's `run_N_results.json`, makes model calls only for the entries marked failed in it, and merges the new attempts onto everything that already succeeded, then continues through consolidation/citations/report as normal — a new, distinct `run_N` is written, nothing is overwritten in place. Its cost is what it bought: the results it carried over are marked `replayed` in the report's `api_call_log`, so `cost_summary.incurred_usd` and the printed `Estimated cost:` cover only the calls this run made, while `replayed_usd` is what the capture's own run already paid for the rest. The report names the capture in `retry_failed_from`. Requires the same draft-loading flags (`--draft`/`--url`/`--raw-draft`) as the original run, so the same runners and prompts can be rebuilt; mutually exclusive with `--replay`, which makes no model calls at all.

```powershell
uv run ci-review --draft handoff.md --publication mypub --retry-failed pipeline_history/<article>/run_16_20260815_140635_results.json
```

**`wayback_snapshot_stale_days`** controls when a Wayback Machine snapshot is considered stale. At 180 days (default), a snapshot from more than six months ago triggers a `[STALE]` flag and a manual re-archive recommendation. Lower this for publications with high source-freshness standards (e.g., 90 days for breaking-news adjacent pieces). It applies to both draft link validation and resolved citation URLs.

**`page_store`** (default `true`) keeps each citation page Section 9 and the quote check fetch in `page_store.sqlite` under the history root, and on the next run asks the origin whether it changed (`If-None-Match` / `If-Modified-Since`). Only a `304 Not Modified` reuses the stored body; a page that changed is downloaded again, and a page that sends no `ETag` or `Last-Modified` is never stored and is fetched in full every run, so the content-drift check always reads what the origin serves today. Only `200` responses up to 32 MB are kept, entries older than 14 days are dropped when a run starts, and every redirect hop still passes the SSRF guard. Link validation's HEAD checks and the TLS-impersonation retry do not use it. Measured live on 40 citation pages of one article, 2026-10-28: the second fetch got 11 answers of 304, did not download 20.9 MB, and took 52 s instead of 69 s, with every page reading the same. The log line `Page store:` and `report.json`'s `page_store` count the 304s and the bytes saved. `false` turns it off; delete the file to start over.

**`wayback_lookup_cache`** (default `true`) keeps archive.org's answers in `wayback_lookups.sqlite` under the history root, so a URL looked up in an earlier run is not asked about again for 7 days if a snapshot exists and 1 day if none does. Within a run the link pass and Section 9 always share one lookup per URL, whatever this is set to; `false` only stops the file. A lookup that did not complete is never remembered, and submitting a URL for capture forgets it. The run's log line `Wayback lookups:` and `report.json`'s `wayback_lookups` say how many lookups went to archive.org, and how many the circuit breaker kept back (`skipped`). Delete the file to start over. See [CITATIONS.md](CITATIONS.md#wayback-machine-behavior).

**`wayback_shared_rate_limit`** (default `true`) puts every run on this machine on one archive.org clock. archive.org limits by IP address, and without this each run paces itself as if it had the whole budget: N runs at once ask N times as often, and each has to collect its own refusals before it stops. With it they take turns at the usual 3 seconds apart, a 429 or a refused connection in one run backs all of them off, and the breaker one run trips stops the others (five minutes after 429s, an hour after refused connections). The state is one SQLite file in your user cache directory (`%LOCALAPPDATA%\spn-client\rate-limit.sqlite` on Windows, `~/.cache/spn-client/` elsewhere), shared with any other project that uses spn-client; set `SPN_CLIENT_SHARED_STATE` to a path to use a different file. The snapshot reads this pipeline makes itself (the archive fallback, the archive-match comparison) wait on the same clock. So does the fetch of any `archive.org` URL a draft cites directly. Each run logs how many requests it sent archive.org and how many the whole machine has sent today (UTC), and a review records both as `archive_org_requests` in `report.json`: requests by endpoint, retries included, not URLs.

**`archive_all_sources`** (default `true`) runs, after Pass 3, the same archive pass `--archive-only` makes over every URL in the draft's Sources list, skipping the ones Pass 3 already submitted. Without it a review archives only claim citations that resolved, which left 30 of 87 cited URLs unarchived on one article (2026-11-10). The result is `source_archive` in `report.json`, and `pipeline/archive.md` on a review written back to GitHub. It makes no model calls; it costs archive.org requests and minutes, paced as every other submission is. `--offline` skips it.

**`archive_followup`** (default `true`) moves a review's capture requests and snapshot comparisons out of the review (issue #497). The review still looks each URL up and still reads a snapshot when a live page fails, because resolution needs both; everything else is written to `run_N_<ts>_archive_work.json` beside the report, and a detached process (`python -m ci_article_review.archive_followup <work file>`) does it after `ci-review` exits. That process puts the work in the archiving queue and, unless an archiver is already running, becomes it: one at a time holds `archive_followup.lock` under the history root, waits while archive.org's machine-wide breaker is open, sends one request every 20 seconds, works four URLs at a time in priority order, and adds each result to `run_N_<ts>_archive_done.json`. Its log is `run_N_<ts>_archive.log`. `ci-archive status` shows what it is doing. The next review needs neither file: a finished capture and a comparison are kept in the lookup store, which that review reads first. A lookup archive.org refused for its rate limit, which every uncached lookup is when a review starts with the breaker open, is handed on too: the process looks it up first, then captures a citation it finds missing and compares one it finds archived; a URL only the link check cited is looked up and cached, never captured. The report carries `archive_followup` (URLs, captures, comparisons and lookups handed on), a deferred capture reads `not_attempted` with the reason, and a deferred lookup stays `archived: null` with `lookup_deferred: true`. Why: on 2026-11-15 archive.org refused this machine mid-review twice, after 176 requests and then after only 76, so fewer requests inside a review was not enough. `false` does the work inline, as before. Whatever does not finish is saved in the archiving queue and retried; see [CITATIONS.md](CITATIONS.md#wayback-machine-behavior). With `false`, URLs are still saved but no background process is started.

**`archive_notify`** (default `true`) shows a Windows notification when archiving finishes, waits on archive.org, or leaves sources that need you. `false` only logs it.

Archiving is not check-only: resolved citation URLs that aren't archived yet are submitted to archive.org's Save Page Now, and a fetch the origin refused (401/403/429), that never reached it (timeout, DNS failure), or that stopped at a certificate which failed verification falls back to reading an archived snapshot. Both are covered in [CITATIONS.md](CITATIONS.md#wayback-machine-behavior).

---

### Drafting model

If you draft with a model, name it — that model is then excluded from `voice_style`:

```yaml
pipeline:
  drafting_model: claude
```

`voice_style` runs `ai_speak.txt`, which asks the reviewer to flag hedging, throat-clearing, vague significance gesturing and the problem→cause→solution skeleton. Those are AI defaults. A model asked to find them in its own output is being asked to notice its own habits, and it under-reports them. Every other model still reviews voice normally.

For a single article, declare it in the handoff instead — this wins over the config, because the drafting tool can change between pieces while the config does not:

```
Drafted with: claude
```

Accepted names are the model keys: `claude`, `openai`, `gemini`, `mistral`, `grok`, `perplexity`. An unrecognised name logs a warning and excludes nothing, so a typo costs a dropped review pass rather than the run.

Only `voice_style` is affected. A model re-reading its own reasoning in `argument_integrity` has a similar conflict but a much weaker one — that prompt asks whether the logic holds, not whether the prose carries the model's fingerprints — and widening the exclusion costs real review coverage.

Watch for one edge case: at `standard` thoroughness `voice_style` is a single model, so declaring that model as the drafter leaves the domain with no reviewer. Drafting with `openai` at `standard` is the only preset/drafter combination that does this — at `thorough` or `maximum` there are always other models covering it.

Three things happen when it does, because an empty voice section otherwise reads exactly like a clean one:

1. **A warning at assignment time**, before any call is made, naming the domain and the drafter — the only signal that arrives while the run can still be stopped.
2. **A substitute provider runs the domain**, via the same pass that covers a domain whose models all failed (see *Substituting a provider for an empty domain* below). This is the normal outcome: any other configured, credentialed model can take `voice_style`.
3. **The report says the domain was not reviewed** — a *Domains not reviewed* block in the header and a note above the section itself — for when substitution cannot help: `substitute_failed_domains: false`, a replay (which makes no calls), or no other model available to take the domain.

---

### Prompt cache layout

```yaml
pipeline:
  prompt_cache_layout: true
```

Providers cache on an exact *leading* prefix. The per-domain instruction normally sits ahead of the article, and it differs for every domain, so a provider's five calls in one run share a long article and not one cacheable byte — measured 0 cached tokens on every call. This setting moves the domain instruction to the end of the user message, leaving a constant stub plus the article as a shared prefix, so calls 2+ hit the cache. Measured 1792/2368 tokens cached (76%), worth roughly $0.56/run at a 50% cached-token discount and ~$1.01 at 90%.

**Off by default — verified, not merely unproven.** Four full live runs of the same unedited article, two with the layout off and two on, found no detectable effect on review quality: voice findings were 31, 34 (off) vs. 23, 39 (on) — the two conditions differ by 1.5 findings on average, while a single condition varies by 16 on its own. Every other section showed the same pattern (citations ranged 147–217 regardless of the setting). Two earlier concerns raised during that test — a "26% drop" in voice findings and weak consensus overlap between arms — were both retracted once a second same-condition run showed identical spread with nothing changed.

**Why it stays off anyway, for this project:** the same four runs surfaced something bigger than the caching question — only 18 of 259 distinct findings reproduced across 3 or more of the 4 runs, meaning a single run here is roughly 75% non-reproducible regardless of this setting. Against that, a $0.55 saving on a ~$8 run (≈7%) optimizes the cost of a measurement this pipeline's own output doesn't yet make trustworthy in one copy — and the setting is a second prompt-assembly path to keep working. That's a judgment call about this pipeline's priorities, not a defect in the feature: **if your use case runs the pipeline at high volume, or already aggregates multiple runs into one result (where the saving scales with run count instead of being swamped by per-run noise), this is a legitimate setting to turn on.** The code, tests, and this section exist so that decision is cheap to make.

**Re-examine this now that aggregation has landed (2026-09-05).** The clause above names a condition — "already aggregates multiple runs into one result" — that the pipeline now meets part of the way by itself: every run is scored against earlier runs of the same draft (see [Reproducibility context](#reproducibility-context) below). That does not flip the decision on its own, and the default stays `false`. What changed is the incentive underneath it. Re-running an unchanged draft used to buy nothing but a different random sample; it now measurably improves the report, because each repeat run enlarges the denominator every finding is scored against. **If you start deliberately running a draft two or three times before revising it, you are the use case this setting was left open for, and the per-run saving multiplies by the number of runs you make.** If you keep running each draft once, nothing here has changed and it should stay off.

**The golden report cannot verify this.** `test_pipeline_end_to_end.py` stubs `_run_domain`, and that is exactly where this setting is applied, so flipping the flag produces an empty golden diff by construction. An empty diff there is evidence the code never ran, not evidence the findings held. Verifying it means a live run compared against a prior live run of the same article — and, per the finding above, at least two runs per condition, since a single run's findings are not a stable baseline to diff against.

---

### Substituting a provider for an empty domain

```yaml
pipeline:
  substitute_failed_domains: true   # default; false disables the pass
```

When every model assigned to a domain fails, one different provider is tried for
that domain. It runs after the recovery pass, adds nothing to a clean run, and
tries exactly one substitute — a provider having an outage should not buy call
after call.

**Why recovery is not enough.** `recovery_passes` retries the model that failed,
which is right for a flake and useless for an outage. Measured 2026-09-05 on
`dc-environment-v26` at `--cost-preset standard`: `gemini:fact_check` returned
"stream stalled before the first chunk: nothing received for 160.0s", recovery
retried the same model and it stalled identically, and the run exited 0 having
spent $0.64.

**Why `fact_check` in particular.** At `standard` thoroughness it is a single
model *and* the only source of claims, so losing it empties Section 2, leaves
nothing for citation resolution, and empties Section 9 as well. Losing one of
two models in another domain costs coverage; losing this one costs both sections
that justify the run.

Substitutes are drawn from the `maximum` preset's list for the domain, minus
whatever was already tried, and honour the same credential checks, `prompts:`
overrides and drafting-model exclusion as a normal assignment. For `fact_check`
the search-grounded models are preferred first — grounding is the reason gemini
is in that ensemble at all — falling back to an ungrounded model only because an
ungrounded fact-check pass is still worth more than an empty section. The
original failure is kept in the results either way, so the report still says
which model failed.

**A domain that was never assigned a model is repaired too.** The set of domains
checked for emptiness comes from the thoroughness preset, not from the results.
Results only exist for domains that were *attempted*, so a domain whose every
candidate was excluded — no credentials, `enabled: false`, a `prompts:` override,
or drafting with the one model assigned to it — produces no result to be found
empty, and used to be the one case this pass could not see. That is the total
loss, not a partial one.

---

### Continuing a pass cut off at its output ceiling

```yaml
pipeline:
  continue_truncated_passes: true   # default; false disables the pass
```

A pass that hits its output-token ceiling keeps the findings it finished and
loses every bucket it had not reached. When that loses whole buckets, the
pipeline makes **one** follow-up call to the same model: the same prompt, draft
and ceiling, told which buckets the first call delivered and how many entries
each held, and asked for only the missing ones under a schema that contains
nothing else — so a provider that enforces the schema cannot spend the second
ceiling re-writing `confirmed`. The answer's buckets are merged under the
original's. It runs after recovery and substitution, so a recovered or substitute
call that was cut off is covered too, and adds nothing to a run with no cut.

**Why.** On 2026-10-23 a `maximum` run on a 169,940-character draft cut
`mistral:fact_check` at its 50,000-token ceiling after 154 `confirmed` entries,
and it never wrote `contradicted`, `outdated`, `unverifiable`,
`primary_source_needed`, `out_of_scope` or `additional_observations`. The run
reported the loss and did nothing about it: recovery retries failed calls, and a
truncated pass succeeded. The same change moved `confirmed` to second-last in
fact_check's bucket order, so a cut now costs confirmations rather than the
verdicts that ask for a change.

**What it cannot repair.** The bucket the first call was cut *inside* is not asked
for again — asking would re-send every entry already delivered — so it may be
short, and the report says so ("cut off partway through `confirmed` after 154
entries; a follow-up call delivered …; `confirmed` may be incomplete"). A
follow-up that is cut off too keeps only the buckets it finished, and one that
fails keeps the original; either way the report names what never arrived. It is
never recursive.

**What it costs.** One more call per cut pass, reading the whole prompt again.
Each follow-up is recorded under the pass in `continuations` and priced as a call
of its own in `cost_summary` (`continuation_calls`, `continuation_usd`); one that
reported no usage is counted in `uncosted_calls` and makes the total a floor, as a
stalled retry does.

**On a saved run.** `--retry-failed` gives each truncated pass in the capture a
continuation instead of a re-run, billed as that run's spend while the first call
stays the capture's. A replay never makes one: replayed results are history.

---

### Ensemble width, and backfilling a narrowed domain

```yaml
pipeline:
  backfill_narrowed_domains: true   # default; false keeps the preset's literal lists
```

A cost preset buys fewer models, and that is the point of it. Two things make
the trade worse than it needs to be, and both are addressed here.

**The report now states the width.** Every report carries an *Ensemble Width*
section in its header giving, for the preset actually used: how many domains ran
on a single model, how many distinct models ran at all, a per-domain table of
which models ran where, and what that does to Section 1. Previously the only
record was the API call table, which reads as width only if you already know
`_THOROUGHNESS_PRESETS` by heart and subtract the models the preset disabled.

Consensus is the part whose meaning changes. Section 1 needs
`consensus_min_models` (default 2) *distinct* sources on a passage, so:

- Where every domain runs one model, no passage can reach the minimum from
  inside a single domain — it takes two different domains flagging the same
  passage. The section says so rather than leaving a thin Section 1 to read as a
  clean draft.
- Where the whole voter pool is below the minimum, Section 1 **cannot flag
  anything at all**, and the report says that in those words. LanguageTool
  counts toward the pool, since it is an independent source.

`consensus_min_models` is deliberately *not* lowered automatically at thin
presets. Lowering it would trade the one guarantee Section 1 makes — that
something more than a single model agreed — for a fuller-looking section, and
the backfill below recovers the width more honestly. Set it yourself if you want
the weaker bar; the report prints the value in force.

**Backfill.** A domain left narrower than its own preset entry asked for is
topped back up from the models still available. Measured 2026-09-05 at
`economy`, which disables grok and claude: the `standard` map pairs mistral with
claude in `argument_integrity` and with grok in `red_team`, so disabling those
two costs *two* domains their second model — and perplexity, which `economy`
configures as a cheap grounded model, that map never assigns at all. The result
was five domains on three distinct models, with the cheapest available second
opinion sitting idle. With backfill it is seven calls across four distinct
models, and three single-model domains.

The rules are deliberately tight:

- A domain is topped up **only to two models**, and never past what its own
  preset entry asked for. Two is what corroboration costs — one model flagging
  a passage is a finding, two is agreement, and `consensus_min_models` will not
  promote anything to Section 1 below it. Going further buys a third voter for
  a passage that already had a second: measured at +30% cost on `thorough` with
  one key missing, for no change in how many domains were left uncorroborated.
- A run with every configured model available is **untouched** — nothing is
  short, so nothing is added.
- Candidates are ordered by which model is carrying the fewest domains already,
  so the width bought is distinct-model coverage rather than a third and fourth
  domain piled onto whichever model sorts first.
- On `fact_check`, a search-grounded candidate comes first whatever it already
  carries: gemini and perplexity, plus any model whose `web_search` covers
  `fact_check`. Before 2026-09-28 grounding only broke ties, so with perplexity
  unavailable at `wide`, `balanced` or `thorough` the seat went to grok, which
  cannot search, even where openai was configured to. Load decides only when no
  grounded candidate is left.
- Credential checks, `enabled: false`, `prompts:` overrides and the
  drafting-model exclusion all apply exactly as in a normal assignment.

Every backfilled assignment is logged (`Backfilled: ...`) and listed in the
report's *Ensemble Width* section, naming the preset entry it stands in for.
Set `backfill_narrowed_domains: false` to keep the preset's literal lists.

**What it costs, per tier.** Measured 2026-09-05 against the real presets and
`pricing.yaml`, for a ~1,400-word draft. With every provider credentialled only
`economy` changes at all — the tier that was losing the most, and the only one
whose preset disables models:

| Preset | Calls | Distinct models | Single-model domains | Review-call cost |
| --- | --- | --- | --- | --- |
| `economy` | 5 → 7 | 3 → 4 | 5 → 3 | $0.019 → $0.034 (+81%) |
| `standard` (since retired) | 7 → 7 | 5 → 5 | 3 → 3 | unchanged |
| `balanced` / `thorough` / `maximum` | unchanged | unchanged | unchanged | unchanged |

The `standard` row is that preset as it was when this was measured, on the day it
was retired; it now runs as `wide`, which this table does not cover.

`economy`'s +81% is the largest relative increase and the smallest absolute one:
about 1.5 cents. A live run measured $0.0645 all-in, on a real draft whose size
was not recorded.

When a key is missing rather than a preset disabling a model, the two-model cap
is what keeps the thick tiers cheap: `thorough` without a claude key is 9 → 10
calls (+9%), where topping up to full preset width would have been 12 (+30%) for
the same number of uncorroborated domains.

Turn it off with `backfill_narrowed_domains: false` if the preset's literal call
count is the budget you are holding to. It is also off automatically under
`--only-model` / `--only-domain`, which exist to price one cell.

**Why not rebalance the preset lists instead?** Splitting the mistral pairing
would fix `economy` specifically and nothing else. Backfill fixes whichever
models a given run is actually missing, including combinations nobody
anticipated — a key that expired, a provider having an outage, a `prompts:`
override — so the fixed lists stay a statement of intent rather than a table
that has to encode every degraded configuration.

---

### Citation re-ask

```yaml
pipeline:
  citation_reask: true          # default; false disables the pass entirely
  citation_reask_limit: 12      # default; refutations re-asked per run
```

When a citation is fetched, read, and found not to support the claim it was
cited for, the claim is handed back to the model that asserted it. The model is
shown its own claim, the URL, the verdict, and the sentence the relevance check
relied on, and answers with one of four actions: correct the claim, propose a
different source, withdraw it, or stand by it. The answer is rendered under the
refutation in Section 9.

**Why it is worth a call.** In the run this was built against, 2 of 49
refutations came back `contradicts`, and both were repairable rather than wrong:
a claim of "17 billion gallons" against a page reading "66 billion liters" —
which is ≈17.4 billion gallons — and a compound claim whose page supported one
half. In both the correct figure was already on the page the pipeline had
fetched, and the report said only that the citation failed.

**What it cannot do.** The model being asked is the one whose assertion just
failed, and the question invites it to defend itself. So a re-ask never changes
`verification`: a refuted citation stays refuted, and the answer is advisory
text beside it. A proposed alternative URL is not reported as a source either —
it goes back through the same fetch, checksum, relevance check and
grounded-quote requirement as any other citation, and what the report shows is
what that check found. A model answering with a plausible-looking URL gets it
checked, not printed.

`stand` is a first-class answer for the same reason: a model with no way to
disagree picks the nearest available action instead, and a fabricated
`different_source` costs a fetch to disprove.

**Cost.** One call per refutation, bounded by `citation_reask_limit`; live web
search is disabled for these calls, including gemini's `googleSearch` grounding,
which `web_search` alone never turned off (issue #330; the re-ask sets the internal
`grounding: false`). Refutations past the limit are logged rather
than dropped silently. The pass does not run with `--offline`. A claim traced to
the draft's own citation block was asserted by the author rather than by a
model, so there is nobody to hand it back to and it is skipped.

---

### Quote check

```yaml
pipeline:
  quote_check: true             # default; false skips the page reads
```

A fact-check verdict (`confirmed`, `outdated`, `contradicted`) has to carry a
`source_url` and a `supporting_quote` "copied verbatim from that page". Before
consolidation, every distinct cited page is fetched once (eight at a time) and
each verdict's quote is looked for on it. A verdict whose quote was **not on a
page that was read** moves to `unverifiable`, with the page kept in
`sources_checked` so Section 9 reads it against the claim, `demoted_from` naming
the bucket it left, and `quote_check: "not_found"` on the entry. Section 2 says
how many moved and, separately, the tally: quotes found, not found, unchecked.

**What counts as a miss.** Only a page that was fetched, was readable text, and
did not contain the quote. A 404, a refusal, a timeout, a bot wall, a near-empty
page, a PDF the extractor stopped short of (`PDF_MAX_SECONDS` in `ci_core/extract.py`), or a run over 200 distinct URLs is *unchecked*, and
an unchecked quote leaves its verdict where it was.

**How loosely it matches.** On letters and digits only, after Unicode NFKC and
case folding, so curly quotes, dashes, non-breaking spaces, markdown, table
pipes and PDF hyphenation breaks do not make a real quote a miss. An ellipsis
(`...`, the character, `[...]`) or a line break splits a quote into passages that
must each be on the page, in any order and not necessarily adjacent: models
stitch non-adjacent paragraphs onto separate lines. The page is searched in two
views, the extracted article text and every visible text node (sidebars and
tables included). The resolver's own `_quote_is_grounded` stays strict
(whitespace and case only), because it guards a verdict a hostile page wants to
steer; this check has the opposite cost, a correct verdict demoted on the
strength of an extraction miss.

**Measured, 2026-10-06,** on one saved capture (16 verdict quotes, 8 pages): 12
found, 4 not found, each of the four read by hand. Two were paraphrases of an
about page, one was a list of ten post titles whose last item is not on the
first page of the homepage listing (the pagination gap, issue #339), and one was
a GitHub profile rendering the model saw and the page source does not hold. A
fifth, two real paragraphs of an about page quoted on separate lines with text
between them left out, was a miss under contiguous matching and is why a line
break splits a quote.

**Where a Gemini citation led.** Gemini cites `vertexaisearch.cloud.google.com/
grounding-api-redirect/<token>` wrappers, a different token for every citation,
so the fetch records the page each one landed on (`final_url` on the check). The
scope vote that lets sourced verdicts outvote a lone model scope call
(`fact_check_scope.min_sources_to_overrule`) counts pages by that address, so a
wrapper and another model's real URL for the same page are one source, not two.
A wrapper that was not followed (`--offline`, a fetch that failed before
redirecting, an expired wrapper) still counts as a page of its own, which can
only keep a claim in verification.

**Cost.** Fetches, no model calls. Section 9 reads the same pages for its own
purposes, and the two share one per-run page cache (issue #356): a page that was
fetched successfully is fetched once, however many claims cite it, and the log
ends the citation pass with `Page cache: N page fetch(es) made, M more
request(s) served`. Only successes are kept, so a refused or rate-limited page is
asked for again and Section 9's 403 retry and archive.org fallback still decide
`verified_via`. The cache lives for one run: nothing is saved with a capture or a
report, and a replay starts empty. Between runs, `page_store` (above) lets an
unchanged page cost its host a `304` instead of the whole body. Not run with `--offline`, so a replay with
`--offline` keeps every verdict where the capture had it.

---

### Provider rate limits (rate_limits)

A provider limits what one key may do in a minute: tokens, and requests. Both have cost a review findings. On 2026-10-05 a review of a 135,514-character draft spent an estimated 140,000 Mistral tokens in the ensemble before its citation relevance checks began, so five of those checks were refused with HTTP 429 and lost (issue #361). On 2026-10-24 the same checks, three at a time at about 1.1 s each, ran at about 160 requests a minute against `mistral-small`'s 100 and were refused with the token window nearly empty (issue #389). A cap on how many calls run at once fixes neither: the budgets are per minute, and whatever ran in the last minute has spent them.

```yaml
rate_limits:
  mistral/mistral-small-latest:   # one model: wins over the provider's entry
    tokens_per_minute: 100000
    requests_per_minute: 100
  mistral:                        # every other Mistral model
    tokens_per_minute: 400000
```

A key names a provider or one model as `provider/model`; the model's entry wins over the provider's. Mistral and OpenAI enforce their limits per model, so a single provider-wide figure either holds the large model to the small one's budget or lets the small one through; name the model that is actually tight.

With a limit set, each call it governs reserves an estimate of its prompt (characters divided by three, so a little high) and counts one request before it is sent, and waits until the last minute's usage leaves room under 90% of each limit. When the call ends, the token reservation is replaced with the real prompt and completion counts. A call refused with a 429 gives its token reservation back (the request stays counted, since the provider saw it) and marks the window as full, so the calls behind it wait out a minute instead of walking into the same refusal; that is how it copes with an estimate that is off, or with another review using the same key. One that failed some other way keeps its reservation, because the provider may have counted it. No call waits more than 70 seconds, and a call larger than the whole token budget goes once the window is empty. A provider you leave out is not metered.

**What happens with nothing configured.** The meter waits for nothing, but every 429 is still counted. At the end of the run, a provider that refused calls with no `rate_limits` entry is named in a warning, with the key to set and where the figure comes from, and `rate_limit_refusals` on the report records the count per provider. A run that shows that warning is a run that lost retries, and possibly findings, to a limit a config line would have respected.

The figures are your account's, which this code cannot see, and they move with cumulative spend. Read them from the console: Mistral at admin.mistral.ai › API › Limits (per model; the docs publish no numbers), OpenAI at Settings › Organization › Limits, Anthropic at Usage › Rate limits, Perplexity at Pricing › Usage tiers, xAI at the team's Models page. On the account measured 2026-10-24, `mistral-small-latest` allowed 100,000 tokens and 100 requests a minute, `mistral-medium-latest` 500,000 and 1,000, and `mistral-large-2512` 400,000 tokens but only 15 requests a minute. A limit is shared with anything else using the same key at the same time, such as another review running in another window, so set it a little under what the console says if you run several at once.

Mistral does send `x-ratelimit-remaining-tokens-minute` and `x-ratelimit-remaining-req-minute`, but only on a non-streamed call; litellm drops the response headers of a streamed Mistral call, which is how every call here is made, so the meter counts from the usage each call reports instead. Whether Mistral counts a streamed call's tokens when it starts or when it ends is not documented; the 90% headroom is there to absorb the difference.

### Reproducibility context

Every run compares itself against earlier runs of the same draft and reports what
it finds. There is no setting: it is always on, it costs nothing, and it makes no
model calls.

**The problem it addresses.** A review report used to present one run's findings
as a definitive list — counts, weights, and a ranked Section 1 that feeds the
revision prompt. It is not one. As measured above, only 18 of 259 distinct
findings reproduced across 3 or more of 4 runs of the same unedited article. A
reader — including the person who wrote the draft — reasonably takes "4 consensus
flags" as a property of their article. It is substantially a property of that
run. Reports now say so, at the top, in a **Reading this report** block that
frames the sections rather than footnoting them.

**Where the comparison comes from.** `pipeline_history/` already holds a full
report for every run ever made, including the draft text each one reviewed. So
the Nth run of a draft can be scored against the N-1 that preceded it using work
already paid for. Nothing is re-run, and no run costs more than it did before.
This directly answers the objection that reproducibility can only be bought by
paying N times per draft: for the second and later runs of a draft, it is free.

**What counts as comparable.** Two runs are compared only when they reviewed the
same draft *and* ran the same ensemble configuration. Both halves matter, and
the second is easy to get wrong. This project's own
`pipeline_history/dc-environment` holds 47 runs over 8 distinct drafts, and its
largest same-draft cluster — 23 runs — mixes single-pass probes with full 25-pass
`maximum` runs. Grouping on the draft alone would report a finding as "absent
from 11 runs" that never ran the domain capable of producing it. Runs that do not
match are listed in the report as skipped, with the reason, so a small
denominator never looks like a thin history.

The key covers more than the pass list, because `model:domain` names a
*provider*: `openai:fact_check` is the same string whether the run used
`gpt-5.6-luna` or `gpt-5.6-sol`. So the distinct model identities are folded in from
the run's call log, together with `consensus_threshold` and
`consensus_min_models` — the two settings that decide what reaches Section 1 at
all. Change a preset or retune either gate and later runs stop being scored
against the old ones, which is correct: they are measuring a different pipeline.

Every part of that key was chosen by measuring what it costs against the 47-run
`dc-environment` history, counting runs that still find a comparable
predecessor: pass list alone 25, plus the two consensus gates 25 (free), plus
model identities 20. Two further candidates were rejected for what they cost —
splitting on the `[grounded]` suffix (14) and on per-call reasoning effort (11).
The grounding suffix in particular marks a *call*, not a configuration: the same
model appears with and without it inside a single run.

Whitespace-only differences do not count as a different draft. `prompt_cache_layout`
is deliberately *not* part of the comparability key: the four-run test above found
its two conditions indistinguishable within run-to-run noise, and it is the pairing
of those two conditions that produced the 18-of-259 figure in the first place.

**Partial failures.** A run whose `voice_style` passes all failed had no
opportunity to raise a voice finding, and scoring it as "did not reproduce" would
understate every voice finding in the report. Denominators are therefore per
section: a prior run counts toward a section only if at least one pass feeding
that section succeeded. This matters more than it sounds — of the 12 comparable
25-pass runs of one draft in this repo, exactly **one** finished with no failed
passes, so discarding degraded runs would have discarded the history. The
correction is partial by construction (a run that lost one of five voice passes
still counts as a whole unit), so reproduction counts are a floor rather than a
point estimate, and the report says that whenever any comparable run was degraded.

**What the report shows.**

- A **Reading this report** block at the top: how many comparable runs were
  found, how many of this run's findings recurred in at least half of them, and
  a per-section table. With no comparable history it says so plainly and quotes
  the 18-of-259 calibration figure instead of implying a measurement it did not
  take.
- **Section 1 in bands, not ranked.** The old strict ordering by `weight_sum`
  was misleading: in one measured run of this repo's own history, the
  top-ranked finding (weight 2.5) appeared in *none* of the 4 comparable prior
  runs, while the finding ranked third appeared in all 4. Findings are now
  grouped into `Reproduced in earlier runs` / `Partly reproduced` / `New in
  this run`, and order within a band carries no meaning. They say
  "reproduced", not "corroborated": this report uses corroboration for a
  different axis — several models agreeing *within one run*, in Section 8's
  ranking and in the Ensemble Width block — and a finding can be one without
  the other. Without comparable
  history the bands fall back to how many passes flagged each finding, which is
  a count of evidence rather than a weighted score.
- **Weights to one decimal, labelled "run weight".** Two decimals implied a
  precision the process does not have: the same finding on the same draft scored
  anywhere from 2.0 to 7.4 across repeat runs.
- **Per-finding notes** in Sections 1 through 5, reading `[also in 3 of 4
  comparable prior runs]` or `[new — in none of 4 ...]`.

A finding raised only once is not thereby wrong. Most findings are single-run,
and single-run findings include real ones. It means the evidence for it is one
sample, which is what the report now says.

**What this run may have missed.** Everything above annotates findings that are
*present*. The reverse — what earlier runs caught and this one did not — is
invisible by construction, and on measured history it is the larger set: a run
of the dc-environment draft reproduced 3 of 26 completeness findings, so each
run also misses many its predecessors found. The report now lists them, under
that heading, above the worklist.

Ordinarily "present last time, absent now" would be ambiguous — it might have
been fixed. Here it cannot be. Comparability already pins the draft to the same
text, so nothing in that list was resolved between runs; each entry is either
noise in the earlier runs or a miss in this one, and the report says it cannot
tell you which.

Two thresholds keep it readable, both set by counting what they would actually
print on the same cluster with each run in turn treated as the current one:

| prior runs (N) | 1 | 2 | 3 | 4 |
|---|---:|---:|---:|---:|
| raised by >=1 prior run | 130 | 239 | 329 | 424 |
| raised by >=half | 130 | 239 | 35 | 54 |
| raised by **all** | 130 | **15** | **4** | **4** |

So a finding is listed only when **every** comparable prior run raised it, and
only when there are **at least two** of them — at N=1 every rule degenerates to
"everything the other run found". The list caps at ten with the remainder
counted, and the full set is in the report JSON. A `fact-check / confirmed`
entry means a claim earlier runs verified went unchecked this time: a gap in
coverage rather than a problem missed.

**In the report JSON**, findings carry `reproduced_in` / `reproduced_of`, and a
`reproducibility` block records the fingerprint, the comparable runs, the skipped
ones with reasons, per-section totals, and `dropped` (the block above). When
nothing comparable was found the per-finding fields are **absent rather than
zero** — a measurement that was never taken must not read as a measurement that
came back empty.

**To get the measurement**, run the same draft twice before revising it. The
second run reports against the first at no extra cost. Editing the draft resets
it, which is correct: findings about the old text are not evidence about the new.

---

### Cost presets

The `cost_preset` setting is the easiest way to control quality vs cost. It sets model variants, reasoning flags, and thoroughness level as a bundle. You set one value instead of configuring six providers separately.

Preset model assignments live in [`configs/presets.yaml`](../packages/ci-article-review/src/ci_article_review/configs/presets.yaml). When providers release new models, edit that file to update the model names — no code change needed.

**When `cost_preset` is set:**
- It overrides model names and reasoning flags for all configured providers, except the model name on Azure, where the deployment decides it
- Provider infrastructure settings (vertex_ai, azure, credentials_file) are preserved
- So is the per-model tuning you set under `models:`: `prompts`, `web_search`, the Perplexity search controls and Claude's `search_max_uses`, `timeout_seconds`, `max_tokens`, `stream_read_timeout`, `stream_gap_timeout` and a gemini `temperature`. Where the preset sets one of these too, yours wins (a lower stream budget is warned about at load)
- Providers you haven't configured (no API key) are skipped
- Setting `enabled: false` on a provider still takes precedence
- Set `thoroughness:` separately to override just that part of the preset

**The presets**, cheapest first. `wide` is the default in `user.example.yaml`.

| Preset | Thoroughness | Models used | Reasoning |
|---|---|---|---|
| `economy` | standard | gpt-5.6-luna, gemini-3.5-flash (low), mistral-small-latest, perplexity/sonar | not set (each provider's default applies) |
| `wide` | thorough | gpt-5.6-luna, gemini-3.5-flash (low), mistral-small-latest, perplexity/sonar, grok-4.3, claude-haiku-4-5 | not set (each provider's default applies) |
| `balanced` | thorough | gpt-5.6-terra (low), gemini-3.5-flash (low), mistral-medium-3-5, perplexity/sonar, grok-4.6 (low), claude-sonnet-5 (effort medium) | light |
| `thorough` | thorough | gpt-5.6-terra (high), gemini-3.5-flash (medium), mistral-medium-3-5 (high), perplexity/sonar, grok-4.6 (high), claude-sonnet-5 (effort high) | deep |
| `maximum` | maximum | gpt-5.6-sol (xhigh), gemini-3.5-flash (high), mistral-medium-3-5 (high), perplexity/sonar, grok-4.6 (high), claude-opus-5 (effort high, searches on fact_check) | max |

`standard` was a sixth preset until 2026-09-05. `wide` beat it on every axis measured over three isolated runs each — 33% more strongly corroborated consensus flags, 74% more fact-check claims, and findings that survived a rerun 67% of the time against 50% — so it was retired rather than kept as a tier that costs more for less. An existing `cost_preset: standard` still works: it runs as `wide` and warns on every run, because the change is real (six models over twelve calls where `standard` ran five over seven), not a rename.

**Two retirements, both handled.** Perplexity supported its Sonar chat-completions API until 2026-09-27; every preset moved from `sonar` and `sonar-reasoning-pro` to `perplexity/sonar` on its Agent API on 2026-09-28, the same Sonar model, which found more when measured; it costs less than `sonar-reasoning-pro` did and more than `sonar`. Google Cloud lists the Gemini 2.5 models for retirement on Vertex AI on 2026-10-20, and the presets moved off them to `gemini-3.5-flash` on 2026-09-27. Dates and sources are under [Perplexity](PROVIDERS.md#perplexity-ai-optional--recommended) and [Gemini](PROVIDERS.md#google-gemini-required) in PROVIDERS.md.

**Gemini's search fees now show in the estimate, and they run ahead of the bill.** `gemini-3.5-flash` searches far more than `gemini-2.5-pro` did (103 queries over the five `maximum` domains on a 9,456-character draft, against 16), and the report prices each query at Google's list rate, $14 per 1,000. The first 5,000 queries a month are free and a run cannot see the month's count, so until the allowance is spent the estimate includes fees the bill does not: most of a `wide` run's total and $1.44 at `maximum` on that draft. **Re-measured 2026-10-04, Gemini's query count on `wide` had roughly doubled** on the same preset and the same draft — 33–56 search units against 16–22 a week earlier, so $0.44–$0.76 of a run rather than $0.18–$0.25, and 84–92% of its total. `low` keeps the ensemble's own count down, but the citation re-ask path is not bounded by it: 8–24 queries a run, one re-ask alone costing $0.279 (issue #285); see [Gemini — `thinking_level`](#gemini--thinking_level-and-thinking_budget).

**What a run costs.** Cost depends on the draft, so each figure below is tied to the draft it was measured on. Read each as a floor rather than a quote: a retried attempt that the provider billed but reported no usage for is priced at $0.00 (the report's `cost_summary` counts these as `uncosted_calls`; an attempt the provider refused before generating, an HTTP 429 or 5xx, billed nothing and is counted as `refused_calls` instead, #331). Every figure except `wide`'s at ~1,400 words is a token cost only, measured before the report priced search fees (2026-09-19) and before every preset moved to `gemini-3.5-flash` (PR #252, merged 2026-09-28), so search and request fees, Gemini's above all, come on top of those.

| Preset | ~1,400 words (9,456 chars) | ~2,900 words (18,167 chars) | ~19,500 words (135,514 chars) |
|---|---|---|---|
| `economy` | — | — | — |
| `wide` | $0.63–$0.94, $0.44–$0.76 of it search fees (4 runs, 2026-09-30 and 10-04) | — | $0.38 (mean of 3) |
| `balanced` | — | — | $1.28 (mean of 3) |
| `thorough` | — | $1.33 (1 run) | $1.74 (mean of 3) |
| `maximum` | — | $6.15 (1 run) | ≈$9.6 (1 run) |

A dash means no run at that size is on record. `economy` has none at any recorded size: it runs seven calls on four of `wide`'s six models where `wide` runs twelve, so on the same draft it costs less than `wide`. A `wide` run at ~1,400 words makes 30–44 calls: 12 for the review, the rest to verify and re-ask citations, 2 for SEO. Its four GPT-6-era captures span $0.63–$0.94 for one unchanged command, because Gemini's query count — which is most of the bill — varies that much run to run; quote the range, not a single run. With `--offline`, which makes only the 12 ensemble calls, two runs came to $0.38 each, but that was 2026-09-28 and has not been re-measured since either GPT-6 or the query-count rise. Before search was priced and before the move to `gemini-3.5-flash`, four runs came to $0.10–$0.15, tokens only. The three-run means are from the 2026-09-08 study behind the `thorough` change. `maximum`'s three-run mean in that study was $10.27, priced at a `gpt-5.6-sol` rate that has since been corrected; a later single run on the same draft, re-priced at current rates, gives $9.60. Cost grows far more slowly than the draft does: at `maximum`, 7.5× the characters cost about 1.6× the money.

**Every `maximum` figure here also predates `search_max_uses` (#444), when `claude:fact_check` could search at most five times.** A search costs about $0.10 all-in on opus-5, mostly the input its results add (issue #465), so at today's cap of 20 a long draft that uses it costs about $1.5 more than these figures. Measured on a ~10,700-word draft: $8.37 at five searches. A run at a cap of 40 reported $19.80, but most of that was a retry and a pricing error since fixed; its searches alone added about $3.

**Every figure in that table predates GPT-6 (PR #286, 2026-09-30), and the move is close to cost-neutral rather than the saving the price list suggests.** Re-pricing the surviving `maximum` capture of the ~19,500-word draft call by call under today's line-up drops its tokens from $9.60 to **$7.79**, but the same week moved Gemini from $35 per 1,000 grounded prompts to $14 per 1,000 search *queries* on a model that searches far more, which returns most or all of it: roughly **$10.09 all-in before against $9.3–10.6 after**. At `thorough` the same re-price gives $1.84 of tokens. Both are derived from real captures, not measured — no GPT-6 run of that draft exists at either tier, and the reproducibility figures behind the `thorough` change were measured on a line-up where three of six models have since moved. Re-measuring is [issue #287](https://github.com/MHammett/content-intelligence/issues/287); `PLAN.md` §5.6.1 carries the derivation and the prices of the runs it would take.

**Guidance:**
- `wide` is the default and the place to start: twelve review calls over six models, about $0.40 on a ~1,400-word draft as the report prices it (2026-09-28), more than half of that search fees at list price, mostly Gemini's.
- `economy` is for volume workflows where speed and cost matter more than depth.
- `balanced` is no longer the recommended default (it was, until 2026-09-08). On the ~19,500-word draft its cross-run reproducibility, 6.4%, was indistinguishable from `wide`'s 6.8% at 3.4× the cost ($1.28 against $0.38). Configs that name it are unchanged.
- `thorough` is the sensible step up. Moving its Claude model from `claude-opus-5` to `claude-sonnet-5` captured 84% of `maximum`'s overall reproducibility and 75% of its fact-check reproducibility for under a fifth of the cost; the note above `maximum:` in `presets.yaml` has the study.
- `maximum` is for high-stakes pieces where you want every model running every domain at maximum reasoning. On the long draft it costs about 25× `wide`; what that buys is the last stretch of fact-check reliability, 29.6% cross-run reproducibility against `thorough`'s 22.1%.

---

### Preset detail — exact model and reasoning flags per platform

The tables below show exactly what settings each preset applies to each provider, as `presets.yaml` sets them. Every preset names a model for every provider it runs, so none of them uses the model from your own `models:` entry. **Not set** means the preset sends no such parameter, so the provider's own default applies — which is not the same as off.

#### economy preset — standard thoroughness

| Provider | Model | Reasoning | Notes |
|---|---|---|---|
| openai | `gpt-5.6-luna` | not set (OpenAI's default: `medium`) | Cheapest gpt-5.6 tier |
| gemini | `gemini-3.5-flash` | `thinking_level` `"low"` | The only fact-checker at this tier, so `low`, which still searches (about 20 queries), rather than a Flash-Lite, which did not |
| mistral | `mistral-small-latest` | none | Small variant; does not support `reasoning_effort` |
| perplexity | `perplexity/sonar` | — | Searches when it judges a claim needs it: on every fact_check call measured, on no other domain's. Was `sonar` until 2026-09-28 |
| grok | **disabled** | — | Excluded at this cost tier |
| claude | **disabled** | — | Excluded at this cost tier |

#### wide preset — thorough thoroughness *(default)*

| Provider | Model | Reasoning | Notes |
|---|---|---|---|
| openai | `gpt-5.6-luna` | not set (OpenAI's default: `medium`) | Same model as `economy` |
| gemini | `gemini-3.5-flash` | `thinking_level` `"low"` | Costs about what `gemini-2.5-flash` did per call, since it thinks a quarter as much |
| mistral | `mistral-small-latest` | none | |
| perplexity | `perplexity/sonar` | — | Searches when it judges a claim needs it: on every fact_check call measured, on no other domain's. Was `sonar` until 2026-09-28 |
| grok | `grok-4.3` | not set | Left unset on purpose: grok-4.3 predates `reasoning_effort` |
| claude | `claude-haiku-4-5-20251001` | none | Does not think unless `thinking_budget` is set |

#### standard preset — retired 2026-09-05

Runs as `wide`, with a warning. See [Cost presets](#cost-presets) above.

#### balanced preset — thorough thoroughness

Measured no more reproducible than `wide` at 3.4× the cost, so it is no longer the default; see the guidance above.

| Provider | Model | Reasoning | Param | Notes |
|---|---|---|---|---|
| openai | `gpt-5.6-terra` | `reasoning_effort` | `"low"` | Light CoT, modest latency increase |
| gemini | `gemini-3.5-flash` | `thinking_level` | `"low"` | Light thinking; still searches |
| mistral | `mistral-medium-3-5` | — | — | Reasoning model; `low`/`medium` not accepted — preset omits effort flag |
| perplexity | `perplexity/sonar` | — | — | Same model as `wide`. Was `sonar-reasoning-pro` until 2026-09-28, which it beat on sources and confirmed claims at a half to a third of the cost |
| grok | `grok-4.6` | `reasoning_effort` | `"low"` | Light CoT. Unset would mean `high` |
| claude | `claude-sonnet-5` | `effort` | `"medium"` | Adaptive thinking, on by default; `medium` spends less than the `high` default |

#### thorough preset — thorough thoroughness

| Provider | Model | Reasoning | Param | Notes |
|---|---|---|---|---|
| openai | `gpt-5.6-terra` | `reasoning_effort` | `"high"` | Deep CoT. No `stream_read_timeout` override: the Responses API streams reasoning summaries through the silent phase |
| gemini | `gemini-3.5-flash` | `thinking_level` | `"medium"` | Google's default for it, stated so the thought summaries stream. About 80 searches a call |
| mistral | `mistral-medium-3-5` | `reasoning_effort` | `"high"` | Deep CoT; only `"high"` or `"none"` accepted on this model. `stream_read_timeout: 200` |
| perplexity | `perplexity/sonar` | — | — | Same model as `wide`. No `stream_read_timeout` override: the Agent API reports each step of its search, so the 160s default holds where `sonar-reasoning-pro` needed 500 |
| grok | `grok-4.6` | `reasoning_effort` | `"high"` | What unset already resolves to, stated so the tier says what it does. `xhigh` exists, unmeasured. `stream_read_timeout: 500`: 354.1s of silence measured before its first output, and the call then completed |
| claude | `claude-sonnet-5` | `effort` | `"high"` | Adaptive thinking; `high` is also the API default. Was `claude-opus-5` until 2026-09-08 — see the note above `maximum:` in `presets.yaml` |

#### maximum preset — maximum thoroughness

| Provider | Model | Reasoning | Param | Notes |
|---|---|---|---|---|
| openai | `gpt-5.6-sol` | `reasoning_effort` | `"xhigh"` | Highest reasoning depth. Slow: a median of about 370s per call over 23 saved calls |
| gemini | `gemini-3.5-flash` | `thinking_level` | `"high"` | The deepest level. About 80 searches per call. `stream_read_timeout: 260`, carried over from the 2.5 Pro setting and not re-measured; the thought summaries a level turns on should feed the socket during thinking |
| mistral | `mistral-medium-3-5` | `reasoning_effort` | `"high"` | Deep CoT; only `"high"` or `"none"` accepted. `stream_read_timeout: 200` |
| perplexity | `perplexity/sonar` | — | — | Same model as every other tier; see `thorough` |
| grok | `grok-4.6` | `reasoning_effort` | `"high"` | Full CoT depth. `xhigh` exists, unmeasured. `stream_read_timeout: 500`, same measurement as at `thorough` |
| claude | `claude-opus-5` | `effort` | `"high"` | Adaptive thinking; `high` is also the API default. Also sets `web_search: [fact_check]`, so it searches on that domain only, and `search_max_uses: 20`, the most searches one call may run, at about $0.10 each all-in (without it litellm caps a call at 5; see [Claude in PROVIDERS.md](PROVIDERS.md#anthropic-claude-optional)) |

**Notes on the preset tables:**
- "Not set" means the preset leaves the parameter out and the provider's own default applies. For the gpt-5.6 models that default is `medium`. It is not off.
- Every preset states a `thinking_level` for gemini (`low`, `medium` or `high`, see the tables above). It is not one of the keys a preset preserves from `models:`, so to change it under a preset use `preset_overrides` (below). A `thinking_budget` does nothing on a 3.x model, and config load warns if one is set; the budget is the control for the 2.5 models, which no preset runs.
- `mistral-medium-3-5` is the reasoning-capable Mistral model (replaces the deprecated `magistral-medium-latest`). It only accepts `reasoning_effort: "high"` or `"none"` — not `"low"` or `"medium"`. The `-latest` suffix variant (`mistral-medium-3-5-latest`) does not exist and returns a 400 error.
- Claude Opus 5 and Sonnet 5 think by default, at effort `high`; the `effort:` parameter sets the depth, and both reject `thinking_budget:`. Other Claude models differ — see [Claude — adaptive vs extended thinking](#claude--adaptive-vs-extended-thinking).
- Provider infrastructure settings (Vertex AI, Azure, credentials) are always preserved regardless of preset, and so is the model name on Azure.
- If you haven't configured a provider (no API key), the preset silently skips it.

**Per-model cost reference**: list-price arithmetic for one call of 4,000 input and 2,000 output tokens (6,000 in all). Reasoning tokens bill as output, so a call that reasons costs more; the last column links to measured per-call costs where saved runs have them.

| Provider / model | $/call (list price) | Measured, and what moves it |
|---|---:|---|
| gemini-3.5-flash | $0.024 | [Measured](PROVIDERS.md#google-gemini-required) 2026-09-27: $0.03 at `low`, $0.13 at `medium`, $0.18 at `high` per fact_check call, and its searches bill on top |
| gemini-3.5-flash-lite | $0.006 | The client's default model and first fallback; no preset runs it |
| gemini-2.5-flash | $0.006 | Retires on Vertex AI 2026-10-20; no preset runs it |
| gemini-2.5-pro | $0.025 | Retires on Vertex AI 2026-10-20; no preset runs it |
| gpt-5.6-luna | $0.003 | [Measured](PROVIDERS.md#openai-required); reasons at `medium` unless an effort is set |
| gpt-5.6-terra | $0.032 | [Measured](PROVIDERS.md#openai-required) |
| gpt-5.6-sol | $0.080 | [Measured](PROVIDERS.md#openai-required), at the promotional rate that has since lapsed |
| grok-4.3 | $0.010 | [Measured](PROVIDERS.md#grok--xai-optional) |
| grok-4.6 | $0.020 | [Measured](PROVIDERS.md#grok--xai-optional); reasons at `high` unless an effort is set, and the reasoning tokens dominate the bill |
| mistral-small-latest | $0.002 | [Measured](PROVIDERS.md#mistral-ai-required) |
| mistral-medium-3-5 | $0.021 | [Measured](PROVIDERS.md#mistral-ai-required); reasoning at `high` multiplies it |
| mistral-large-latest | $0.005 | Not run by any preset |
| claude-haiku-4-5 | $0.014 | +$0.02+ (extended thinking) |
| claude-sonnet-5 | $0.028 | Thinks by default, at `high` — [measured per-call cost](PROVIDERS.md#anthropic-claude-optional) |
| claude-opus-5 | $0.070 | Thinks by default, at `high` — [measured per-call cost](PROVIDERS.md#anthropic-claude-optional) |
| perplexity/sonar | $0.006 | Plus $2.50 per 1,000 searches. [Measured](PROVIDERS.md#perplexity-ai-optional--recommended) 2026-09-28: about $0.04 per fact_check call on 31k- and 135k-character drafts, searches included; $0.004–0.014 on the other domains, which did not search |
| sonar, sonar-reasoning-pro | $0.006, $0.024 | The retired Sonar API, plus a request fee; no preset runs them since 2026-09-28 |
---

### Thoroughness

Controls how many models run each review domain per pipeline run.

| Level | Fact-check | Voice/style | Completeness | Argument | Red team | Approx. calls |
|---|---|---|---|---|---|---|
| `standard` | Gemini | OpenAI | OpenAI | Mistral + Claude* | Mistral + Grok* | 5–7 |
| `thorough` | Gemini + Perplexity* | OpenAI + Claude* | OpenAI + Mistral | Mistral + Claude* + OpenAI | Mistral + Grok* + Claude* | 10–15 |
| `maximum` | All configured | All configured | All configured | All configured | All configured | up to 30 |

\* = only included when that model's key is configured

**`standard`** (default) — current baseline behavior. One primary model per domain. Lowest cost, fastest.

**`thorough`** — two to three well-suited models per domain. Search-grounded models (Gemini + Perplexity) cover fact-check; argument integrity gets three independent perspectives. Recommended when you have Perplexity and Claude configured.

**`maximum`** — every configured model runs every domain. Domain weights sort signal from noise — a general-purpose model running red team at weight 1.0 contributes less than Grok at 1.2, so its findings are ranked lower but still present. Best coverage; ~3–5× the cost of standard.

Per-model `prompts:` overrides take precedence over the thoroughness preset for that model.

---

### Ensemble weighting

The consolidation pass uses a weighted scoring system to identify consensus findings (Section 1) and sort findings within each section (Sections 2–6).

**How it works:**

For each passage flagged by one or more models, the pipeline sums the weights of all models that flagged it. When the sum meets the `consensus_threshold`, the passage is promoted to Section 1 (Consensus). Findings within each section are sorted by source weight descending — higher-weight model findings appear first.

LanguageTool adds a partial vote (`lt_weight`) when it independently flagged the same passage.

**Built-in default weights:**

| Model | Default | fact_check | voice_style | completeness | argument_integrity | red_team |
|---|---|---|---|---|---|---|
| gemini | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 |
| perplexity | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 |
| openai | 1.0 | 1.0 | **1.2** | **1.2** | 1.0 | 1.0 |
| mistral | 1.0 | 1.0 | 1.0 | 1.0 | **1.2** | **1.1** |
| grok | 1.0 | 1.0 | 1.0 | 1.0 | 1.0 | **1.2** |
| claude | 1.0 | 1.0 | **1.1** | **1.1** | **1.3** | 1.0 |

Claude receives a 1.3× bonus for argument_integrity based on observed reasoning depth.

Gemini and Perplexity used to carry a flat **1.5×** for fact_check here. That was a guess about which models ground, standing in for whether they actually did — and on 2026-09-03 it was wrong in both directions at once: gemini took the bonus while reporting `grounding_available: False`, and openai ran a real search on the flat 1.0. The bonus is now applied by reading the result rather than the model name:

```yaml
ensemble:
  grounding_bonus: 1.5       # multiplier when a fact_check call actually consulted live sources
```

For Gemini, "consulted live sources" means Google listed sources **or** listed any search query. Google names sources only when it chooses to: on 2026-09-28 a `gemini-3.5-flash` fact-check on Vertex AI ran 21 searches, cited an article dated after the model's training, and came back with no source list at all, so it was reported as ungrounded until the flag followed the search.

**Measured 2026-09-05 — what these weights actually change.** Re-scoring 12 captured ensembles with the default table against a flat 1.0 for every model produced **identical Section 1 membership in all 12**, while changing the *order* in 10 of them. The same held for `grounding_bonus` at 1.5 versus 1.0: no membership change.

The reason is that `consensus_threshold: 2.0` sits below the point where weights discriminate. Two models at 1.0 already reach exactly 2.0, so any passage with two distinct voters clears the bar whatever the weights say, and a bonus can only move something already over the line further over it. Sweeping the threshold, output was identical at 1.0, 1.5 and 2.0, and only began to cut at 2.5.

So today the weights table is a **ranking** control, not a gate, and what actually decides Section 1 membership is `consensus_min_models`. If you want the weights to affect what surfaces rather than the order it surfaces in, raise `consensus_threshold` to 2.5 or above so a bare two-model agreement no longer clears it on its own.

**What reaches Section 1 (defaults: threshold 2.0, min_models 2):**

- One model, however heavily weighted → **not** consensus. `consensus_min_models` blocks it whatever the sum reaches, which is the point: a single model emitting two red_team sub-findings on one passage once totalled 2.2 and published itself as consensus.
- Two distinct models at 1.0 each → 2.0, meets the threshold → consensus.
- Anything weighted above 1.0 → also consensus, but it was already over the line at 1.0.

That third case is why the weights do not currently gate anything. LanguageTool counts as one of the distinct sources when it independently flagged the same passage.

**Configuring weights:**

```yaml
ensemble:
  consensus_min_models: 2    # distinct sources required — the actual gate
  consensus_threshold: 2.0   # weighted sum required alongside that count
  lt_weight: 0.5             # LanguageTool partial vote
  grounding_bonus: 1.5       # applied when a fact_check call really searched

  weights:
    # Override only what you want to change.
    # Omitted keys use built-in defaults.
    gemini:
      fact_check: 2.0        # trust Gemini fact-check findings more strongly
    openai:
      default: 0.8           # lower all OpenAI domain weights
      voice_style: 1.5       # but keep voice_style at 1.5
```

---

### Customizing a preset (preset_overrides)

`preset_overrides` lets you adjust individual fields of a cost preset without specifying the entire config from scratch. Think of it as: "use `balanced`, but change these specific things."

```yaml
pipeline:
  cost_preset: balanced
  preset_overrides:
    openai:
      reasoning_effort: high     # balanced uses "low"; bump to "high"
    claude:
      model: claude-opus-5       # balanced uses sonnet-5; use opus-5 instead
      effort: high               # balanced sets medium
    grok:
      enabled: false             # skip Grok for this run
```

**How it works:**
1. The preset is applied first (sets model + reasoning + thoroughness for all providers)
2. `preset_overrides` is then applied on top — only the keys you list are changed
3. Keys you don't mention keep the preset's value
4. Setting a key to `null` neutralizes it (adapters guard with `if value:`, so `null` disables it)
5. Only providers already configured in `models:` are affected — overrides for unconfigured providers are silently ignored

**What you can override per provider:**

| Key | Applies to | Values |
|---|---|---|
| `model` | all | any model ID string |
| `reasoning_effort` | openai | `none \| low \| medium \| high \| xhigh` |
| `reasoning_effort` | grok (`grok-4.6`, `grok-4.5`) | `low \| medium \| high \| xhigh` |
| `reasoning_effort` | mistral (`mistral-medium-3-5` only) | `"high"` or `"none"` only — `"low"`/`"medium"` return 400 |
| `thinking_budget` | gemini (2.5 only), claude-haiku | integer (tokens), or `null` to drop the key. On gemini, `0` turns thinking off for the 2.5 Flash models only; a 3.x model ignores it |
| `thinking_level` | gemini (3.x only) | `minimal`, `low`, `medium` or `high`, or `null` to drop the key |
| `temperature` | gemini | a number, `0` included. Gemini 3.x is sent none unless this is set; 2.5 is sent 0.2 |
| `effort` | claude (opus, sonnet, fable) | `low \| medium \| high` |
| `enabled` | all | `true \| false` |
| `timeout_seconds` | all | integer (seconds) |
| `prompts` | all | list of domain names |

**Common recipes:**

```yaml
# Use maximum, but run OpenAI on terra instead of sol:
pipeline:
  cost_preset: maximum
  preset_overrides:
    openai:
      model: gpt-5.6-terra      # maximum uses gpt-5.6-sol
      reasoning_effort: high    # and xhigh

# Use maximum preset but search less, by thinking less:
pipeline:
  cost_preset: maximum
  preset_overrides:
    gemini:
      thinking_level: low       # maximum uses high: about 20 searches a call instead of 80

# Use balanced but turn Mistral's reasoning on:
pipeline:
  cost_preset: balanced
  preset_overrides:
    mistral:
      reasoning_effort: high    # balanced sends no effort; "high" and "none" are the only values accepted

# Use wide but let Perplexity search again after reading its results:
pipeline:
  cost_preset: wide
  preset_overrides:
    perplexity:
      max_steps: 3              # the default is 1; measured once and no better (PROVIDERS.md)
```

---

### Live model discovery

Run model discovery any time you want to check whether newer models are available from any provider — without reading every provider's changelog yourself. It calls each provider's live models API using your existing API keys.

```powershell
uv run ci-discover
uv run ci-discover --provider openai
uv run ci-discover --provider gemini --provider claude
```

**Example output** — an excerpt from a real run on 2026-09-19 against a `maximum`-preset config. A full report lists every model each provider returns (85 for OpenAI that day), so rows are elided with `...`, and the GCP project ID is replaced by a placeholder:

```
Model Discovery Report — 2026-09-19
Built-in registry last updated: 2026-08-18 (32 days ago)
======================================================================

OpenAI  (configured: gpt-5.6-sol)
        gpt-5.6-terra  2026-06-23  (2mo ago)
    ✓  gpt-5.6-sol  2026-06-23  (2mo ago)  ← configured
    ⚠  gpt-5.5  2026-04-22  (5mo ago)  ⚠ superseded → gpt-5.6-sol
    ⚠  gpt-5.4  2026-03-05  (6mo ago)  ⚠ superseded → gpt-5.6-terra
        ...

Gemini (AI Studio)  (configured: gemini-2.5-pro)
  SKIP  Gemini is configured via Vertex AI (project=your-gcp-project-id location=us-central1).
       Model listing against Vertex AI requires the gcloud SDK and is not supported here.
       Check https://ai.google.dev/models for available Gemini models.
       Configured model: 'gemini-2.5-pro'

Mistral  (configured: mistral-medium-3-5)
    ⚠  magistral-medium-latest  2026-09-19  (today)  ⚠ superseded → mistral-medium-3-5
    ✓  mistral-medium-3-5  2026-09-19  (today)  ← configured
        ...

Anthropic / Claude  (configured: claude-opus-5)
   NEW  claude-fable-5-1  2026-08-28  (22d ago)  ← newer than configured
    ✓  claude-opus-5  2026-07-24  (1mo ago)  ← configured
        claude-sonnet-5  2026-06-29  (2mo ago)
        ...
    ⚠  claude-opus-4-8  2026-05-28  (3mo ago)  ⚠ superseded → claude-opus-5
        ...

Grok / xAI  (configured: grok-4.6)
    ✓  grok-4.6  2026-08-06  (1mo ago)  ← configured
        grok-4.5  2026-06-29  (2mo ago)
        ...
    ⚠  grok-4.20-0309-reasoning  2026-03-09  (6mo ago)  ⚠ superseded → grok-4.6
        ...

Perplexity  (configured: perplexity/sonar)
        anthropic/claude-haiku-4-5  (no date)
        ...
        openai/gpt-5.6-luna  (no date)
        ...
        perplexity/kimi-k3  (no date)
        perplexity/nemotron-3-ultra-550b-a55b  (no date)
    ✓  perplexity/sonar  (no date)  ← configured
        xai/grok-4.6  (no date)
        ...
```

**What each marker means:**
- `NEW` — model exists at the provider and has a creation date newer than your configured model
- `✓` — your currently configured model
- `⚠` — model ID appears in the built-in superseded registry
- (none) — available, not configured, not flagged

**Notes on Vertex AI:** Gemini via Vertex AI cannot be queried for model lists without the gcloud SDK. The script notes this and skips. Check [Google AI for Developers](https://ai.google.dev/models) for what exists, and Google Cloud's [Model versions and lifecycle](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/model-versions) page for what is being retired: the two disagree. On 2026-09-19 the Vertex AI page listed `gemini-2.5-pro`, `gemini-2.5-flash` and `gemini-2.5-flash-lite` for retirement on 2026-10-20, while the Gemini API's [deprecations](https://ai.google.dev/gemini-api/docs/deprecations) page listed no shutdown date for them.

**Notes on Perplexity:** the script reads the Agent API's live model list (`GET /v1/models`). It carries no creation dates, so nothing on it is ever marked `NEW`, and it lists only Agent API ids: the retired Sonar API's bare `sonar*` models are not on it. Ids with another company's prefix (`openai/`, `anthropic/`, `google/`, `xai/`) are that company's models, run through Perplexity's API; see [PROVIDERS.md](PROVIDERS.md#perplexity-ai-optional--recommended).

**After discovery, to update your configured model:**
1. Edit `models:` in `configs/user.yaml` (or update the `cost_preset` which sets models automatically)
2. Run `uv run ci-check --publication your_pub` to verify the new model responds
3. Optionally add the old model to `superseded:` in [`model_registry.yaml`](../packages/ci-core/src/ci_core/configs/model_registry.yaml)

---

### Model currency detection

Every pipeline run checks your configured model IDs against a built-in registry of known-current and superseded models. Results appear in the terminal summary and the saved report JSON.

**Three signal levels:**

| Signal | Condition | What it means |
|---|---|---|
| Superseded warning | Configured model ID is in the deprecated list | Model has a newer replacement; update user.yaml |
| Upgrade notice | Configured model has a newer variant available | Current model is fine; newer one exists if you want it |
| Registry staleness | Registry data is 60+ days old | Re-check provider docs for new releases |

**Example terminal output** — for a config that still names `gpt-4o`, as it printed on 2026-09-19:
```
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
MODEL CURRENCY: Outdated model(s) detected — update user.yaml
  openai: 'gpt-4o' → replace with 'gpt-5.6-terra' (GPT-5.6 family available (2026-07-09))
!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!

Model registry: current (last updated 2026-08-18, 32 days ago)
```

At 60 or more days the last line becomes a note, `Note: model registry last updated <date> (<N> days ago). Consider re-checking for newer models.`, and at 120 or more it becomes a boxed `MODEL REGISTRY is <N> days old` warning.

**Keeping the registry current:**

The registry lives in [`ci-core`'s `model_registry.yaml`](../packages/ci-core/src/ci_core/configs/model_registry.yaml). After any provider model audit:
1. Add entries to `superseded:` for models that have been replaced
2. Update `newer_available:` for current models that have newer variants
3. Bump `registry_date:` to today's date

The registry date drives the staleness notice — bumping it resets the 60-day clock even if you haven't changed any model entries. No code change is needed; the pipeline reloads the YAML at each run.

---

## Publication config

Open `configs/your_publication_name.yaml`. Key fields:

| Field | What to put there |
|---|---|
| `publication_description` | One paragraph: what you cover, who reads it, what makes a piece unpublishable |
| `audience.primary` | Who reads it, what they know, what makes them stop reading |
| `author_name` | Optional — who "I" refers to in your drafts, by name. Citation verification needs it to check first-person claims against a source page. The handoff's `Author:` line overrides it per article; this is the only source for `--raw-draft` and `--url`. |
| `style_profile` | Your characteristic style — see PLAYBOOK.md for how to develop this (the legacy key `voice_profile` is still accepted) |
| `style_rules.banned_words` | Words you never want in your published writing |
| `style_rules.banned_phrases` | Phrases you never want |
| `seo_rules.title_max_chars` | SEO title length ceiling (default 60) |
| `seo_rules.title_min_chars` | SEO title length floor (default 20) |
| `seo_rules.min_article_words` | Minimum word count before thin-content warning (default 300) |
| `seo_rules.meta_description_max_chars` | Meta description ceiling (default 155) |
| `seo_rules.meta_description_min_chars` | Meta description floor (default 70) |
| `seo_rules.suggestions` | Whether to run the SEO suggestion pass (default `true`) |
| `seo_rules.content_review` | Whether to run the SEO structure review (default `true`) |
| `wordpress.site_url` | `https://yoursite.com` |
| `wordpress.username` | Your WordPress login username |
| `wordpress.application_password` | The application password from your WordPress profile |
| `api_keys` | Optional — overrides specific providers' credentials from `user.yaml` for this publication only. See [API key precedence](#api-key-precedence). |

Any top-level key not in this table is an error. That is deliberate: a misspelled key used to read as an absent setting, so `authorname` silently cost the run its author and nothing anywhere said so. The error names the key, suggests the intended spelling when it is close, and lists what is valid.

If you need a key that is deliberately not this pipeline's -- a note to a colleague, or a value another tool reads out of the same file -- prefix it with `x_`. Anything under that prefix is passed over without validation, following the same idea as OpenAPI's `x-` specification extensions.

**`seo_rules`** is optional — omit it to use the defaults. Add it when your publication has different SEO standards from the defaults:

```yaml
seo_rules:
  title_max_chars: 55       # tighter ceiling for a publication with long-title history
  title_min_chars: 20
  min_article_words: 500    # longer minimum for long-form-only publication
```

---

### Links in the FINAL DRAFT

A link is ordinary Markdown, `[text](https://example.com/page)`, or a bare
`http://` or `https://` URL, which is linked as written. A Sources list with one
URL to a line publishes with every URL clickable. A full stop, comma, semicolon,
colon, `!` or `?` after a URL stays outside the link, and so does a `)` or `]`
that nothing in the URL opened: `(see https://example.com/a)` links
`https://example.com/a`, and a Wikipedia address that ends in `)` keeps it. Only
`http` and `https` are linked. `www.example.com`, `ftp://` and an email address
stay text.

A URL in backticks, in a code block, or already inside a link stays as written.
One is left unlinked on purpose: a URL that Markdown has cut with emphasis marks,
such as `https://example.com/_draft_/v1` or a path ending in `__init__.py`,
because the part before the cut would link to the wrong page. The publish says so
in its log. Write that URL as `<https://example.com/_draft_/v1>` and all of it is
linked.

### Images in the FINAL DRAFT

Write each image as ordinary Markdown, alone on its own line, with a blank line
above and below:

```markdown
![Grid load by county, August peak](images/grid-load.png "Figure 1: Grid load by county")
```

| Part | What it does |
|---|---|
| Alt text, in the square brackets | What a screen reader reads in place of the image. It is set on the image block **and** on the media-library item. An empty one is allowed (a purely decorative image), and is listed before the confirmation prompt so it is a choice rather than an oversight. |
| Source, in the parentheses | A path to a file on disk, or an `http(s)` URL. |
| Caption, the optional quoted text after the source | Shown under the image. Markdown calls it the title. Plain text only; leave it out for no caption. |

A **file on disk** is uploaded to the WordPress media library when you publish,
and the post gets a native Image block that points at the attachment, so the
block editor's replace, resize and alt-text controls work on it. The path is
relative to the directory of the handoff file you pass to `--publish`, wherever
you run the command from, or absolute. Use forward slashes on Windows
(`C:/photos/grid-load.png`): Markdown reads a backslash as an escape, so
`C:\photos\_grid.png` reaches the script as `C:\photos_grid.png`. A path with
spaces is written `<my photo.png>` or `my%20photo.png`. WordPress decides which
types it accepts (`.svg` needs a plugin); the script itself only checks that the
extension is an image type, so a PDF is refused before anything is uploaded.

An **`https://` URL** is for an image that is already hosted. The block points
at it and nothing is uploaded. It is not in this site's media library, so it has
no attachment, and its alt text lives on the block alone. Its reachability is
not checked.

**Metadata is stripped before upload.** A phone photo carries EXIF: the GPS
position it was taken at, the device make and model, the capture time. A
media-library file is public from the moment it is uploaded, so uploading the
original would publish all of that before anyone had chosen to publish the post.
A `.jpg`, `.jpeg`, `.png`, `.webp` or `.avif` therefore goes up as a scrubbed copy — EXIF,
XMP, IPTC and any embedded comment removed, the EXIF orientation applied to the
pixels so a rotated photo is not sideways, the ICC colour profile kept because it
describes colour and not a person. **The file on your disk is never modified.**

A JPEG is re-encoded with its own quantisation tables and chroma subsampling, so
it keeps the quality level it already had. A lossless WebP stays lossless; a lossy
one is re-saved at quality 95, which can make the file bigger, because nothing in
the format records what quality it was written at. PNG is lossless either way.

A lossy AVIF is re-saved at 95 like a lossy WebP, for the same reason: it has no
working lossless re-save either.

`.tif`, `.tiff`, `.gif`, `.bmp` and `.svg` are uploaded as they are, and so is an
animation (APNG, animated WebP), because re-encoding one would mean rebuilding
every frame's timing. When a file in that group records a location, the `IMAGES`
list says so before the checklist asks for a yes — a TIFF cannot be stripped, but
its EXIF can be *read*, so you choose with the facts in front of you.

**`.heic` and `.heif` are refused** while stripping is on, and the publish stops
before anything is sent. They are the one case where neither half works: nothing
here can open one, so what it carries cannot even be reported, and there is no
lossless way to re-save one — at a quality that does not visibly degrade the photo
the result is *larger than a JPEG of the same picture*, which is not a strip but a
bad conversion. Since this is also the format an iPhone writes by default, and the
one most likely to carry a GPS position, uploading it blind is exactly the failure
this section exists to prevent.

The fix the error names is to export a JPEG, which the photo needed regardless:
HEVC is patent-encumbered, so Safari displays a `.heic` and Chrome, Firefox and
Edge do not. `--keep-image-metadata` still uploads one as it is, with a warning
saying to assume it records where it was taken.

`--keep-image-metadata` turns the stripping off and uploads every file exactly as
it is. If a file of a stripped type cannot be opened as an image at all, the
publish stops and names it rather than sending the original: a scrubber that
quietly gives up is worse than none, because the publish still looks like it
worked.

None of this makes a photo anonymous. A photo *of a screen* can show a location in
plain text — a navigation unit's coordinates, a map, a dashboard, a hostname in a
terminal — and no metadata strip touches pixels. Look at each photo at full size
first.

**What stops a publish.** All of it is checked before the SEO suggestion call
is paid for and before the checklist asks for a yes, everything wrong is
reported at once, and each line names the image:

- a file that is missing, is a folder, is not an image type, is empty or cannot
  be read;
- a local image inside a sentence, list, quote, table or link, which cannot
  become an image block. Put it on a line of its own. (A URL image there is left
  as it always was, since it still renders);
- an image with no source, or one that is neither a path nor an `http(s)` URL
  (`data:`, `file:`);
- a local image in a draft whose HTML could not be parsed at all, which would
  otherwise publish its path as if it were a URL.

An upload WordPress refuses (credentials, file type, size) stops the publish
too, and the post is not created. The error names the image, the HTTP status
and WordPress's own reason, and says what to check.

**What it does not do.** Uploaded files are public from the moment they are
uploaded, even though the post stays a draft: WordPress serves media by URL.
Nothing is deleted if a later step fails, so an image already uploaded stays in
the media library, and the error lists which by ID. Nothing is remembered
between runs: publishing the same handoff twice uploads its images twice, and
WordPress names the second copy `grid-load-1.png`. Within one publish a file
used twice is uploaded once. The uploads are made before the post exists, so the
Media Library lists them as unattached; they are still the images the post uses. A linked image (`[![alt](x.png)](url)`), an
alignment or a width is not supported; an attribute list such as
`{: width=300 }` is dropped, with a warning.

**What you see.** Before the checklist, an `IMAGES` list: each image's
resolved path or link, its alt text and caption, what metadata the file carries
and what will happen to it, and any image with no alt text. After the push, next
to the post URL: how many were uploaded and how many linked, with the media IDs,
and a note on any whose metadata was not stripped.

---

### Slug, excerpt and featured image

Three lines under PUBLICATION PARAMETERS in the publication handoff, for the
things a post needs to look right once it is shared or listed. Slug and excerpt
are optional. **A post must have a featured image**; a page need not:

```text
Slug: grid-report-2026
Excerpt: Grid load peaked in August, and the counties that carried it were not the ones anyone expected.
Featured image: ![A lineworker on a pole at dusk](images/hero.jpg)
```

| Line | What it sets | Left out |
|---|---|---|
| `Slug:` | The last part of the post's URL, sent as `slug`. | WordPress makes one from the title when the post is published. |
| `Excerpt:` | One line of plain text for archive pages, search results and share cards, sent as `excerpt`. | WordPress uses the opening words of the post, which for most articles is a dek or a pull quote. |
| `Featured image:` | The picture that stands for the post: the share card (`og:image`), the archive thumbnail, the schema `image`. Uploaded, then set as the post's `featured_media`. | A post is refused; a page has none. |

A slug or excerpt line that is absent, blank or still on the template's bracketed
placeholder sends nothing. A featured image line in that state refuses a post:
`--publish` exits 1 before the SEO suggestion call and before the checklist, the
same point an unfilled category or tags line is refused, and the error says what
line to add. Every post needs one because it is the share card and the archive
thumbnail, and a post published without one goes out with neither. A page
(`Post type: page`) is exempt, as it is from category and tags. A handoff for a
post written before this rule needs the line added before it will publish.

**Slug.** WordPress cleans the slug it is sent (`sanitize_title`): it lowercases,
turns spaces into hyphens and drops punctuation, including the colon in a time,
which is how "Stuck at 0:00?" in a title comes out as `stuck-at-000` in the
slug when none is given. After the push the slug WordPress stored is printed next
to the post URL, and when it is not the one in the handoff both are shown.

A **draft's slug is not checked for uniqueness.** WordPress adds `-2` to a taken
slug only when the post is published, and a draft with no `Slug:` has no slug
at all until then. So the slug printed for a draft is what is stored now, and it
can still change when the draft is published in WordPress. With `--publish-live`
the check runs at once and the printed slug is final.

**Excerpt.** Written on one line: a line that wraps in the handoff is read up to
its first line break. The excerpt WordPress kept is printed after the push. A
**page** has no excerpt unless the site adds that support to pages, and
WordPress drops a field it has not registered without an error, so the answer to
the create is read, and a `WARNING` is printed next to the post URL when the
excerpt did not land.

**Featured image.** A path to an image file, relative to the directory of the
handoff or absolute, or the same path written as a Markdown image when it should
have alt text: `![Alt text](images/hero.jpg)`. A bare path is read as it stands,
so a space or a Windows backslash needs no escaping; with no alt text the
`IMAGES` list says so. It is a file that gets uploaded, so it is treated like an
image in the draft, and everything in [Images in the FINAL DRAFT](#images-in-the-final-draft)
about checking, stripping and what becomes public applies to it:

- It is checked before anything is sent, and before the SEO suggestion call and
  the checklist: a file that is missing, a folder, not an image type, empty or
  unreadable, or a `.heic`, stops the publish and names the `Featured image:`
  line.
- A photograph's EXIF, GPS position and device are stripped from the copy that is
  uploaded, the rotation is applied to the pixels, and `--keep-image-metadata`
  applies to it as it does to every other file.
- It is listed first in the `IMAGES` list before the checklist, and it is
  **public from the moment it is uploaded**, even though the post stays a draft.
- It is uploaded before the images in the draft, then set as the post's
  `featured_media`. A file the draft also uses is uploaded once. The alt text is
  set on the media-library item, which is where a theme reads the featured
  image's alt text from; the draft's own block keeps its own.
- After the push, `Featured:` gives the media ID. A theme without post-thumbnail
  support has no featured image to set, and WordPress drops the field without an
  error, so a `WARNING` names the uploaded media ID to set by hand.
- It cannot be a URL. WordPress sets a featured image by attachment ID, so the
  image has to be in this site's media library and there is no "already hosted"
  form to point at, as there is for an image in the draft. An `https://` URL is
  refused before anything is sent, and the fix is to save the image and give its
  path. (WordPress 7.1 can fetch a URL into the media library itself; this does
  not use that, because the fetch happens on the server where the metadata strip
  cannot see the file, and it needs a WordPress that has it.)
- A caption written with it is not used, and a warning says so.

**What it does not do.** It does not choose or generate the image, and it does not
update a post that already exists: publishing the same handoff twice creates a
second post and uploads the featured image a second time.

---

### Labels the handoff parser does not read

The parser reads exact, case-sensitive labels. A near miss (`Category:` for
`WordPress category:`, `WordPress slug:` for `Slug:`, `Open Graph title:` for
`OG title:`, `SEO title (Rank Math):` for `SEO title:`) does not fail: the field
reads as absent, so a post could go out uncategorised or without Rank Math's
title and Open Graph fields. So every `Label:`-shaped line (a capital, 3-41
characters, a colon) under PUBLICATION PARAMETERS or SEO METADATA that is not a
label the parser reads is logged as a WARNING naming the line and the nearest
known label, and `--publish` prints the same list under "HANDOFF LINES THAT WERE
NOT READ", before anything else, so it shows even when the run is then refused.
Lines inside a bracketed placeholder are skipped. This only warns: the accepted
format is unchanged, and the parser's result carries the list as `unread_labels`.

---

### SEO suggestions

The pre-analysis SEO pass reports what's missing. The suggestion pass proposes
values for it: the publication handoff's SEO METADATA fields that
`adapters/cms/wordpress.py` pushes to Rank Math (all but SEO title, which falls
back to the OG title), plus a schema type, which is advice only:

| Field | What you get | Pushed as |
|---|---|---|
| Focus keyword | **3–5 candidates**, strongest first, each with a one-line rationale — including whether the article actually uses the phrase | `rank_math_focus_keyword` |
| Meta description | A draft under `seo_rules.meta_description_max_chars` | `rank_math_description` |
| OG title | A shorter title, but only when the article title exceeds `seo_rules.title_max_chars` — otherwise the field reports that the article title is used as-is | `rank_math_facebook_title` and `rank_math_twitter_title` when `rank_math.auto_set_og_tags` is on; also `rank_math_title` when the handoff gives no SEO title |
| OG description | Social-card text, but only when a distinctly social framing beats reusing the meta description — otherwise the field reports that the meta description is used. Held to the same character limit | `rank_math_facebook_description` and `rank_math_twitter_description` when `rank_math.auto_set_og_tags` is on |
| Schema type | `Article`, `NewsArticle`, or `BlogPosting` with a one-line rationale, flagged when it differs from `rank_math.default_schema_type` | Not pushed, and the handoff has no field for it. Rank Math applies its default for the post type; set a different one in the post's Rank Math Schema tab. `AboutPage` and `ContactPage` are site-wide, under Rank Math SEO → Titles & Meta → Local SEO |

Every field reports an outcome. The two with defaults in the push (OG title, OG
description) name the default that would take effect rather than going silent,
so you can see the field was considered. A value over its character limit is
reported with its count and flagged — never truncated into a dangling clause,
and never dropped.

It runs during a `--draft` review, not at publish time, so the output feeds the
[revision round-trip](../packages/ci-article-review/src/ci_article_review/handoff_templates/revise_after_review_prompt.md)
and can be regenerated for free on every pass. Seeing the intended keyword this
early is also the point at which you can notice that the article never actually
uses the phrase it should rank for. It appears in three places: the console
summary under `SEO issues`, an `## SEO Suggestions` section at the end of
`run_N_<timestamp>_review.md`, and `pre_analysis.seo.suggestions` in the report
JSON.

At publish time it runs only as a backstop: if a publication handoff reaches
`--publish` with SEO METADATA still missing a focus keyword or meta description,
suggestions print before the WordPress confirmation prompt so you can cancel,
fill the handoff in, and re-run. A field counts as missing when it is blank,
still on the template's bracketed placeholder
(`[keyword or phrase | or: derive from primary claim]`), or one of the
template's alternatives written out bare (`derive from primary claim`). The
parser drops all three rather than send them to Rank Math. A value written
entirely inside brackets reads as a placeholder too, and is logged as dropped,
so write a real value without them. One that only begins with a bracketed tag,
such as `[Case Study] How We Cut Costs`, is kept.

**Nothing here is applied automatically** — not to a config, not to a handoff,
not to WordPress. Keyword choice is a strategic decision about what you want to
rank for, so the candidates are yours to pick from. (Older configs carried
`rank_math.derive_focus_keyword_if_missing` and
`derive_meta_description_if_missing`; no code ever read them, and they have
been removed rather than wired up to write values on your behalf.)

**Style rules.** The prompt carries the publication's writing rules, so what it proposes can be used as written: the
`style_profile` text (or the older `voice_profile`) and `style_rules.banned_words`, `banned_phrases` and
`positive_rules`, the same keys the voice review reads. A publication with none of them sends none. This asks the
model; it does not check its answer, and a rule written as free text in a profile (a punctuation ban, say) has no
list to check against.

**Cost and failure behavior.** One call to a small fast model
(`mistral-small-latest`, the same model the citation relevance verifier uses),
roughly $0.0002 per run, tracked in the report's `cost_summary` under the
`seo_suggestions` pass. It needs a Mistral API key; without one it is skipped
with that reason stated. A failed call is logged and the run continues — a
suggestion never fails a review.

**Turning it off:**

```yaml
seo_rules:
  suggestions: false        # no suggestion call on any run
```

Or for a single run, without editing the config:

```bash
uv run ci-review --draft handoff.md --publication your_publication_name --no-seo-suggestions
```

`--no-seo-suggestions` turns off **both** SEO model calls (suggestions and the
structure review below) — it's about not paying for the SEO extras, not about
one of the two. The config keys are independent if you want only one.

With the pass off, the `no_meta_description` finding still appears — it just
states where a meta description becomes due (the publication handoff's SEO
METADATA block) rather than offering a draft of one.

---

### On-page checks

These are deterministic — no model call, no cost, and a finding is either true
or it isn't. They run as part of the pre-analysis SEO pass and appear in the
same `SEO issues` list:

| Check | Fires when |
|---|---|
| `missing_image_alt` | An image (markdown or raw `<img>`) has no alt text — the only description a screen reader or image-search crawler gets. One finding for the batch, not one per image |
| `weak_anchor_text` | Link text is `click here`, `read more`, a bare URL, or similar — text that promises nothing about the destination |
| `no_internal_links` | The article links out but never to your own site. Requires `wordpress.site_url`; skipped entirely without it rather than guessed at |
| `title_h1_mismatch` | The handoff title and the article's H1 differ. Deliberate is fine — but it is just as often an edit applied to one and not the other |
| `meta_description_too_long` / `_too_short` | A **supplied** description falls outside the configured range. Only presence was checked before |

**Keyword usage** is reported alongside each suggested keyword candidate: does
the phrase appear in your title, your headings, your opening, and how many
times in the body. A candidate the article never uses is called out plainly —
that is the finding worth acting on, and it costs nothing to compute.

Matching is literal (casefolded, whitespace-collapsed) with no stemming, so
"interconnection queues" does not match a candidate of "interconnection queue".
That slightly overstates the problem, which beats a fuzzy match reporting a
phrase as present when a reader would not find it.

Deliberately **not** checked: keyword density. It has not been a ranking signal
for well over a decade, and writing to a density target makes prose worse.
Paragraph and sentence length are also absent here — `readability.py` already
reports both, including `longest_paragraph_words`.

---

### SEO structure review

A second cheap model call, judging the article the way someone who just
arrived from a search result sees it — and has not yet decided to stay. It
answers three questions only:

- **Headings** — does each one tell a scanning reader what is in the section
  below it, or could it sit above any section of any article?
- **Opening** — does it deliver what the title and keyword promise, or warm up
  first and bury the answer?
- **Title promise** — does the article deliver what the title claims?

Findings carry a concrete suggestion (an actual replacement heading, not "make
it more descriptive") and quote the passage they are about. **Zero findings is
the expected result on a sound article** and renders as such, rather than as
an empty section or a manufactured nit.

The prompt explicitly tells the model to leave missing information, weak
arguments, factual doubts, and tone alone — the `completeness`, `argument_integrity`,
`fact_check`, and `voice_style` ensemble domains already cover those, and
repeating them here would bury the structural findings. Findings that come
back outside the three categories are dropped rather than passed through.

It is given the same writing rules as the suggestion pass (see above) for the replacement headings and
openings it proposes. Those rules cover what it writes; they do not widen what it may flag.

Cost is tracked separately from the suggestion pass, under the
`seo_content_review` entry in `cost_summary`. To turn off only this one:

```yaml
seo_rules:
  content_review: false
```

---

You can use an environment variable for the application password:

```yaml
wordpress:
  application_password: ${WP_APPLICATION_PASSWORD}
```

See `packages/ci-article-review/src/ci_article_review/configs/examples/` for complete worked examples.

---

## Delta assessment

When a prior run's report exists, the pipeline compares the new draft against it and recommends whether to re-run. Controls:

```yaml
delta:
  word_change_threshold_pct: 15        # re-run if >15% of words changed vs prior run
  claim_change_triggers_rerun: true    # re-run if the handoff PRIMARY CLAIM changed
  structure_change_triggers_rerun: true # re-run if the heading outline changed
```

A re-run is recommended when **any** of these is true: word change exceeds the threshold; a new consensus flag appeared; the `PRIMARY CLAIM` differs from the prior run (when `claim_change_triggers_rerun`); or the markdown heading outline was added to, removed from, renamed, or reordered (when `structure_change_triggers_rerun`).

- **Claim comparison** is whitespace- and case-insensitive, and only fires when both runs supplied a claim — reports from before claim tracking won't trigger a spurious re-run.
- **Structure comparison** looks only at headings (`#`–`######`), so body-only edits don't count as a structural change.
- **Which run is "prior"** is decided by execution time, not by the handoff's `Pipeline run:` number. That number is author-declared, so running the same handoff twice writes two reports at the same run number; the delta always compares against the report from the execution that immediately preceded this one, whatever number it declared. The report it picked is recorded in the delta as `compared_against` and printed in the console summary and the markdown review as `Compared against: run_2_20260810_005452_report.json`.
- **Which directory it looks in** is the article's history key — see below. A revised title with no history key means the delta looks in a brand-new directory and finds nothing to compare against.

---

## History key

Every run is saved under `pipeline_history/<slug>/`, and that slug is what ties an article's runs together. By default it is slugged from the title, which makes the title the article's primary key — and titles get revised.

When that happens the history forks. One article titled "…They Have Eight of Them.", then "…Ten of Them.", then "…Twelve of Them." produced three directories. Nothing errors; the runs simply stop finding each other:

- **Delta comparison** looks for the prior run in the new directory, finds none, and reports a revised article as a first run.
- **`ci-voice-patterns`** counts distinct articles by directory to decide whether a phrasing habit recurs across your body of work. Its threshold is three articles, so one article split three ways can clear that bar on its own and promote a pattern that only ever appeared in one piece.

Pin it in the handoff:

```
Article: Data Centers Don't Have an Environmental Record. They Have Twelve of Them.
History key: dc-environment
```

Set it once, when you start the piece, and leave it alone however much the headline moves. Omit it and the title is used exactly as before, so existing handoffs keep working.

A run read with `--github SLUG` sets the key to the slug when the handoff has none, so the history directory and the document folder are one string; see [GitHub document source](#github-document-source).

---

## History location

Run history is written to `pipeline_history/` under the **working directory**, so each git checkout, and each worktree, has its own. Removing a worktree deletes its git-ignored files, and its runs go with it (issue #266).

Set `CI_HISTORY_ROOT` to point every checkout at one directory:

```powershell
# Windows, for your user (new shells pick it up)
setx CI_HISTORY_ROOT "C:\Users\you\ci-history"
```

```bash
# bash/zsh: put it in your profile
export CI_HISTORY_ROOT="$HOME/ci-history"
```

- **Unset or blank, nothing changes:** history stays in `pipeline_history/` under the working directory.
- **What it moves:** everything `pipeline_history/` holds, for `ci-review` (saved runs, the daily `pipeline_<date>.log`, the `_replay/` tree that `--replay` writes, the prior-run and archive lookups that a draft run and `--archive-only` make, the `wayback_lookups.sqlite` store of archive.org answers they share, and the `page_store.sqlite` store of fetched citation pages) and for the readers `ci-history-report` and `ci-voice-patterns`. A leading `~` is expanded; a relative path is relative to the working directory, as the default is. When it is set, the run's log starts with a `History root:` line saying where history went.
- **Readers keep their flag.** `--history-root DIR` on `ci-history-report` and `ci-voice-patterns` still wins over the variable. `ci-review` has no such flag; for a one-off, set the variable for the one command.
- **`--replay <capture>` and `--retry-failed <capture>` take a path you give them**, so they are not moved: pass the capture's real location, which is now under the shared directory.
- **Why a variable and not a `user.yaml` key:** `configs/` is git-ignored and per checkout too, so a key there would have to be copied into every new worktree, and `main()` opens the history directory (for its log file) before it loads any config. The variable is shared by every checkout and read first.
- **Moving history you already have:** copy each checkout's `pipeline_history/` into the new directory without overwriting, as described in [Replaying a run, and where run history lives](REPLAY-AND-HISTORY.md#where-a-runs-output-lives). `run_N` is per article key, and two worktrees can have written the same `run_N`.
- **Sharing has a cost:** the run number and the delta baseline are read from the shared directory, so two sessions reviewing the same article at the same moment can pick the same `run_N`. Nothing is overwritten (file names carry a timestamp), but the numbers are not guaranteed unique.

---

## GitHub document source

`--github SLUG` reads a draft from a separate GitHub repository. The command line, the file layout and the failure messages are in the README's [Reading a draft from GitHub](../README.md#reading-a-draft-from-github); the configuration is an optional top-level block in `user.yaml`:

```yaml
github_documents:
  repo: MHammett/mikehammett.net-articles   # OWNER/NAME; --github-repo overrides it
  branch: main            # the base branch rounds merge into; default: the repository's default branch
  path_prefix: articles   # the folder holding one folder per article
  write_back: false       # reserved: committing the review back (not built yet)
  include_capture: false  # reserved, with write_back
  allow_public_repo: false  # reserved, with write_back
```

- Every key has a default, so the block, and every key in it, is optional. A key left empty counts as unset; `repo: ""` is an error, raised when `--github` is used and not before.
- The block is carried through the config merge by its own line in `merge_configs` (as `rate_limits` is). A top-level key that merge does not name is dropped without a word, and a cost preset rewrites `models:` and `pipeline:`, so a test (`test_github_documents_wiring.py`) proves the block survives both.
- **No token key, and no `${VAR}`.** An unset `${VAR}` stops config loading for every run, and a token has no business in a config file. The token is `GITHUB_TOKEN`, then `gh auth token`.
- Nothing reads the block unless a run passes `--github`; a mistake in it does not stop a run that does not.

---

## URL input mode

Instead of a local handoff document, you can point the pipeline at an already
published web page:

```powershell
uv run ci-review --url https://example.com/some-post --publication your_publication_name
```

`--url` is mutually exclusive with `--draft` and `--publish`, and still requires
`--publication` (the publication config supplies the voice profile, audience,
and style rules the review prompts need).

### How a handoff is synthesized

A normal draft run reads a handoff document and parses many fields
(`PRIMARY CLAIM`, `PRE-DRAFT ANALYSIS SUMMARY`, `TARGET AUDIENCE`, etc.). The
pipeline body only *strictly* needs the article **title** and **draft body** —
everything else is optional. URL mode therefore builds an in-memory handoff with
just those two fields plus `run_number: 1`, then feeds it into the exact same
review path:

```python
{"title": "<page title>", "draft": "<extracted article text>", "run_number": 1}
```

### What it can and can't infer

| Field | URL mode |
|---|---|
| `title` | Page `<title>`, or the first `<h1>` if there's no title tag |
| `draft` | Extracted main-article markdown (headings preserved) |
| `primary_claim` | **Not inferred** — empty; the delta "claim changed" check won't fire |
| `pre_draft_analysis` | **Not inferred** — argument/completeness models get less context |
| `target_audience` / `additional_context` | **Not inferred** — comes only from the publication config |
| `seo` | **Not inferred** — there's no author-supplied SEO block |

If you want the richer author-intent context, use a `--draft` handoff instead.

### Fetching and extraction

- **SSRF guard.** Only public hosts are fetched. The same check used for link
  validation (`analysis/links.py`) rejects loopback, private, link-local, and
  cloud-metadata (`169.254.169.254`) addresses *before* any request is made.
- **Extraction.** [`trafilatura`](https://trafilatura.readthedocs.io/) is used
  for main-content extraction. It is a required dependency (`ci_core.extract`),
  shared with citation verification, which depends on extraction quality for
  correctness. If it is somehow unavailable, a built-in heuristic strips
  `<script>`/`<style>`/`<nav>`/`<header>`/`<footer>`/`<aside>`, prefers the
  `<article>` or `<main>` element, and keeps `<h1>`–`<h3>` as markdown headings
  (the SEO and structure checks key off heading markup). The fallback is
  markedly weaker on pages with no `<article>`/`<main>` region, where it can
  return navigation chrome instead of body text.
- **Thin-extraction warning.** If fewer than ~200 words are extracted, the run
  warns loudly — usually a paywall, a JavaScript-rendered page, or a bot-block —
  and proceeds on whatever content was recovered.
