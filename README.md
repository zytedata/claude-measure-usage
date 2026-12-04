# claude-measure-usage

A read-only debugger over the [Claude
Code](https://docs.anthropic.com/en/docs/claude-code) session transcripts
in `~/.claude/projects/`. It answers the question *"where did all those
tokens go?"* — across projects, across sessions within a project, across
turns within a session, and down into every spawned subagent, recursively.

It has three front-ends over one analysis engine:

- a **Python library**, for scripting your own analysis;
- an **interactive terminal UI**, built with
  [Textual](https://textual.textualize.io/);
- a **`/measure-usage` slash command**, for checking usage from inside a
  live Claude Code session.

Requires Python 3.10+.

## Install

```bash
pip install claude-measure-usage
```

That gets you both the library and the `claude-measure-usage` command
that launches the TUI. If the TUI is all you want, an isolated tool
install keeps it out of your project's dependencies:

```bash
uv tool install claude-measure-usage
```

The slash command installs separately, [as a
plugin](#the-measure-usage-slash-command).

> To track unreleased changes, install from a git checkout instead:
> `uv tool install git+https://github.com/zytedata/claude-measure-usage`,
> or `uv tool install --editable /path/to/claude-measure-usage` for
> development.

## The library

```python
from claude_measure_usage import (
    compute_metrics,
    find_transcript_path,
    format_metrics,
)

path = find_transcript_path("e75ec368-…", cwd="/path/to/project")
metrics = compute_metrics(path, start_ts=0)  # 0 = the whole session

print(metrics["total_tokens"])  # raw count, subagents included
print(format_metrics(metrics))  # the same summary the slash command prints
```

`parse_transcript` and `build_agent_tree` give you the raw per-turn rows and
the subagent tree if you want to compute something `compute_metrics` doesn't.

## The TUI

![Session detail screen: per-turn cost table with subagent rows](docs/session-detail.svg)

This is the **session detail** screen — the heart of the app: one row
per assistant turn, with a cost decomposition per turn. The dimmed `↳`
rows under turn 1 are subagents — here, two parallel Explore agents
that ran on a different model than the main session; `↵` on one drills
into its own per-turn table. The columns right of `what` hold the raw
transcript counts (`model`, `in`, `out`, `cache_r`, `cache_w`) —
exactly what the API reported, unnormalized. One exception: on rows
marked `≈`, the transcript never recorded the turn's final usage, so
`out` is estimated from content length. `model` shows the model's
version (`opus5.5`), followed by `fast`, `US` or `>100K` when the turn
was billed at [other rates](#sonnet-input-equivalent). On narrow
terminals the table scrolls horizontally with `←`/`→`.

Three kinds of rows share the table:

- **Turn rows** — one per assistant turn. `↵` opens the turn detail
  modal: full text preview, tool calls with their inputs, raw token
  counts, and the rigorous `own = self + subagents` breakdown.
- **Subagent rows** — dimmed `↳id` footnotes under the turn that
  spawned them, one row per subagent regardless of its internal size.
  `↵` drills into a full session-detail screen for that subagent;
  nesting can go arbitrarily deep, `esc` always pops one level.
- **Non-turn rows** — user messages, attachments, slash commands,
  compact boundaries, permission-mode changes. `↵` opens a payload
  modal with the full, untruncated content. Records Claude Code keeps
  for itself, such as its log of each API request and the account ids,
  are hidden. So are the mode, permission mode, session title and PR
  link when Claude Code writes them again unchanged, as it does on
  every turn: they show only when they change. `h` shows the hidden
  rows, in dim italics, and `↵` on one shows its full record. An API
  request that got no response reads `[api-request] <model> · no
  response`.

Two picker screens lead here — the whole app is a stack (projects →
sessions → session detail → modals) where `↵` drills in and `esc`
always backs out one level:

**Projects** — every project directory under `~/.claude/projects/`, with
session count and last activity. The cursor starts on the project matching
your current working directory.

**Sessions** — every transcript in the selected project: start time, turn
count, token usage (subagents included), peak context, model, and a
first-user-message summary.
Transcripts parse in a background worker with a progress bar, so big
projects stay responsive while loading.

### Keys

| Key | Action |
|---|---|
| `↵` | Open detail modal; on a `↳` subagent row, drill into it |
| `esc` | Back one level (modal → table → sessions → projects) |
| `s` | Cycle sort (natural → took → cost → own → carry → caused); clicking a column header also sorts |
| `/` | Filter rows by substring on the `what` column |
| `h` | Show or hide the rows the timeline hides |
| `i` | Session summary overlay (totals, per-tool cost, agent tree) |
| `r` | Reload from disk |
| `q` | Quit |
| `?` | Help with the current screen's bindings |

Sort is *glued*: subagent footnotes always stay attached below their
spawning turn, and non-turn rows keep their natural transcript position.
Filtering never orphans context — a matching subagent brings its parent
turn along, and vice versa.

## Reading the numbers

### Sonnet input-equivalent

Raw token counts are hard to compare: on Opus 5.5 an output token
costs 100x as much as a cache-read token, and an input token costs 80x
as much on Fable 5.2 as on Haiku 5.5. All cost columns in the TUI use
**Sonnet input-equivalent**: the cost expressed as a number of input
tokens on the latest Sonnet, Sonnet 5.5 ($2 per million). It accounts
for both token type and model, so everything can be compared and summed
directly, and multiplying by $2 / 1M gives dollars at API list prices.

Token type multipliers, relative to the same model's input price:

| Type | Multiplier |
|------|-----------|
| Cache read | 0.1x; 0.05x on Opus 5.5 and Sonnet 5.5; 0.025x on Fable / Mythos 5.1 and 5.2 |
| Input | 1x |
| Cache write (5m) | 1.25x |
| Cache write (1h) | 2x |
| Output | 5x |

Model scaling (each model's input price relative to Sonnet 5.5's $2/M):

| Model | Scale | Input price |
|-------|-------|-------------|
| Haiku 5.5, prompt up to 100K | 0.05x | $0.10/M |
| Haiku 5.5, prompt over 100K | 0.25x | $0.50/M |
| Haiku 4.5 | 0.5x | $1/M |
| Sonnet 5.5, Sonnet 5 | 1x | $2/M |
| Sonnet 4.6 and earlier | 1.5x | $3/M |
| Opus 5.5 | 2x | $4/M |
| Opus 4.5 to Opus 5 | 2.5x | $5/M |
| Fable / Mythos 5.2 | 4x | $8/M |
| Fable / Mythos 5 and 5.1 | 5x | $10/M |

So 1000 output tokens on Opus 5.5 = 1000 × 5 × 2 = 10,000 Sonnet
input-equivalent tokens, and 1M cache-read tokens on Fable 5.2 =
1,000,000 × 0.025 × 4 = 100,000. Legacy models keep their original
prices (Opus 4.1 and earlier $15/M, Haiku 3.5 $0.80/M, Haiku 3
$0.25/M).

A Claude model with no price here yet is priced like the latest model of
its family (a `claude-sonnet-6` like Sonnet 5.5), and anything else like
Sonnet 5.5. Either way its costs are a guess: the summary, the session
screen and the per-turn report say so and name the model, its
per-turn `model` cells end in `?`, and so does the session list's usage
for a session that used it. `compute_metrics` lists such models under
`unpriced_models`.

Each request is priced on its own:

- **Haiku 5.5 long prompts.** A request whose prompt (input, cache
  reads and cache writes) is over 100K tokens pays the higher rates on
  everything, output included; shorter requests in the same session
  keep the lower rates.
- **Fast mode.** A request the transcript records as
  `usage.speed: "fast"` pays double on every token type: $16/M input on
  Fable / Mythos 5.2, $8/M on Opus 5.5, $10/M on Opus 5. The pricing
  page lists no other model with fast mode, so fast requests on any
  other model are also priced at double.
- **US-only inference.** A request the transcript records as
  `usage.inference_geo: "us"` pays 1.1x on every token type, on Claude
  4.6 and later models. The default, `"global"`, pays the standard
  rates.

These rates combine (a fast US-only request pays 2.2x), and the
requests show up as separate entries in per-model breakdowns, such as
`haiku-5-5 (prompt >100K)` or `opus-5-5 (fast)`. Prices are from
[Anthropic's pricing page](https://platform.claude.com/docs/en/about-claude/pricing)
as of December 2026.

### Dollars, and Claude Code's own count

The summary overlay (`i`) gives the session's total in dollars at API
list prices: `API price: $4.21`. Next to it, when the transcript has
one, is Claude Code's own count, from the cost totals it writes into
the transcript as a run of Claude Code ends: `(Claude Code's own count:
$4.36)`. It covers the subagents, as the total does, and also requests
no transcript records, such as calls to Haiku, so it usually comes out
a few percent higher. A run that is still going, or that ended without
writing a record, isn't in it; when turns come after the last record,
the line says which turn the count goes through. A span
(`/measure-usage start`) shows no count, since each record totals a
whole run.

`Requests with no response` counts the API requests Claude Code logged
that no response in the transcript answers. Usually another request
follows straight away, a retry; otherwise the user's next prompt or an
interrupt. The transcript records no usage for them, so the totals
leave them out, and whether they were billed is not known.

### `cost = own + carry`, and `caused`

Each turn's cost decomposes into parts you can act on differently:

- **own** — what this turn *produced*: model output, tool results it
  wrote to the cache, plus the rollup of any subagents it spawned. This
  is the part you can shrink by making the turn leaner.
- **carry** — what this turn *paid to read* inherited context
  (`cache_r × cache-read multiplier × model_scale`). Determined mostly
  by earlier turns — shrink it by trimming upstream bloat.
- **caused** — a projection, not a cost already paid: what subsequent
  turns in the same compaction epoch will collectively pay to re-read
  this turn's cache contribution, each at its own model's rates.
  Always rendered with a leading `+`.

The first turn of each session is tagged `(startup)`: its numbers
include session bootstrap overhead (system prompt, tool schemas,
CLAUDE.md, initial skill loads) that isn't purely developer-actionable.

### Subagent accounting

A parent turn's `cost` and `own` **include** the subtree rollup of the
subagents it spawned — so sorting by cost bubbles up turns that were
expensive *because of* their subagents. The dimmed `↳` footnote rows
show each subagent's individual contribution for visual accounting, but
that amount is already counted in the parent; the totals row sums turn
rows only, so the table total reconciles with the session total.

The line above the table shows the session's total cost, subagents
included, with the part they add in parentheses: the same total as the
summary overlay (`i`) and the session list.

Parent-child links come from the transcripts. An Agent or Skill call's
result names the agent it started, and a Workflow call's result names
the run whose agents it spawned. Older transcripts without these links
fall back to timing: an Agent or Skill call followed within a small
time window by a new subagent transcript starting is linked as parent
and child. A subagent matched to no call gets no row in the table, but
it still counts in the session totals.

### Tool cost estimates

The summary overlay (`i`) includes a per-tool cost table. These are
estimates computed from text length (~4 chars per token), not exact
measurements:

- **invoke** — one-time cost of the call:
  `(output_tokens × 5 + input_tokens) × model_scale`.
- **carry** — the result sitting in context for every later turn until
  the session ends or a `/compact` boundary replaces it: each of those
  turns re-reads `input_tokens` at its own cache-read rate
  (`input_tokens × cache-read multiplier × model_scale`).

Use them for relative comparisons (which tools are expensive?) rather
than absolute numbers.

## The `/measure-usage` slash command

The same analysis engine also ships as a Claude Code plugin, so you can
check usage from inside a live session without leaving it:

```bash
claude plugin marketplace add zytedata/claude-measure-usage
claude plugin install measure-usage
```

Then, in a session:

- `/measure-usage` — full session stats (duration, token breakdown,
  peak context, per-tool costs, agent tree). Same output as the TUI's
  `i` summary overlay.
- `/measure-usage turns` — per-turn tables in text form: the TUI's
  session-detail view, flattened, with one table per subagent.
- `/measure-usage start` / `stats` / `stop` — track a specific span of
  the session instead of the whole thing.

For development, load the plugin directly so changes take effect
immediately:

```bash
claude --plugin-dir /path/to/claude-measure-usage/plugins/measure-usage
```

## Running the tests

One command runs the suite on every supported Python (3.10–3.14);
[tox-uv](https://github.com/tox-dev/tox-uv) provisions the
environments through uv, fetching any missing interpreter:

```bash
uvx --with tox-uv tox
```

For quick iteration on a single Python:

```bash
uv run --extra dev pytest
```

CI runs the same tox environments on every pull request.
