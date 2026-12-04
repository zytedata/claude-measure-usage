"""Transcript parsing, token helpers, and agent tree building."""

import json
import os
from datetime import datetime
from pathlib import Path

from .output_estimation import OutputEstimator, output_content_chars
from .pricing import _price_key, _prompt_tokens

TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)

CACHE_TIER_KEYS = (
    "ephemeral_5m_input_tokens",
    "ephemeral_1h_input_tokens",
)

ALL_TOKEN_KEYS = TOKEN_KEYS + CACHE_TIER_KEYS

_CHARS_PER_TOKEN = 4
SUBAGENT_MATCH_TOLERANCE_S = 0.1  # 100ms

# Subagent-spawning tools tracked for tree building, mapped to the
# tool_use input key that carries the human-readable description.
_AGENT_CALL_DESC_KEYS = {"Agent": "description", "Skill": "skill", "Workflow": "name"}

# Non-turn entry types hidden from the per-turn timeline: Claude Code's
# own bookkeeping. Their rows are flagged ``hidden``, so they are in
# ``all_rows`` but not in ``rows``.
#   - file-history-snapshot, file-history-delta: /undo feature state
#   - queue-operation: input queue enqueue/dequeue (user pastes,
#     task notifications) — noisy and opaque
#   - api-request, api-request-blob, api-request-shape: the client's
#     record of each API request. An answered request is the turn row
#     whose entry carries its ``requestRef``; one with no response is
#     counted in ``unanswered_requests``.
#   - atis-latch, isolation-latch: internal client flags
#   - session-owner: account and organization ids
#   - tools-used: tool names the turn row already shows
#   - cost-state: the client's running cost totals, read into
#     ``claude_code_cost``
#   - last-prompt: a copy of the latest prompt, already a user row
# Types not listed here, including ones Claude Code adds later, stay
# visible.
_HIDDEN_TYPES = frozenset(
    {
        "file-history-snapshot",
        "file-history-delta",
        "queue-operation",
        "api-request",
        "api-request-blob",
        "api-request-shape",
        "atis-latch",
        "isolation-latch",
        "session-owner",
        "tools-used",
        "cost-state",
        "last-prompt",
    }
)

# Attachment types hidden from the per-turn timeline: client-side
# records that are not sent to the model.
#   - deferred_tools_record: the deferred tools' bookkeeping copy
#   - batching_reminder_sent: a note that a reminder went out
#   - credential_org: the organization id the session runs under
_HIDDEN_ATTACHMENTS = frozenset(
    {
        "deferred_tools_record",
        "batching_reminder_sent",
        "credential_org",
    }
)

# Entry types Claude Code writes again on every turn with the current
# value. A row is hidden when the value is the same as the previous
# one of the same type, so the timeline shows the initial state and
# each change.
_NONTURN_STATE_FIELDS = {
    "mode": ("mode",),
    "permission-mode": ("permissionMode",),
    "ai-title": ("aiTitle",),
    "custom-title": ("customTitle",),
    "agent-name": ("agentName",),
    "pr-link": ("prRepository", "prNumber"),
}

# (type, subtype) pairs hidden from the per-turn timeline:
#   - system/turn_duration: per-turn wallclock marker, redundant
#     with the t+ column.
#   - system/local_command: shell escape (`!cmd`) output, mirrors
#     the user-side <local-command-*> shims that are dropped.
_HIDDEN_SUBTYPES = frozenset(
    {
        ("system", "turn_duration"),
        ("system", "local_command"),
    }
)


def _estimate_tokens(text):
    """Rough token estimate from text length (~4 chars per token)."""
    if not text:
        return 0
    return max(1, len(str(text)) // _CHARS_PER_TOKEN)


def parse_ts(ts_str):
    """Parse an ISO timestamp string to a Unix timestamp."""
    return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()


# ---------------------------------------------------------------------------
# Token helpers
# ---------------------------------------------------------------------------


def merge_tokens_by_model(a, b):
    """Merge two tokens_by_model dicts, summing values."""
    merged = {}
    for model in set(list(a) + list(b)):
        merged[model] = {}
        for key in ALL_TOKEN_KEYS:
            val = a.get(model, {}).get(key, 0) + b.get(model, {}).get(key, 0)
            if val or key in TOKEN_KEYS:
                merged[model][key] = val
    return merged


def total_from_by_model(tokens_by_model):
    """Sum all models into a flat token dict."""
    totals = dict.fromkeys(ALL_TOKEN_KEYS, 0)
    for model_tokens in tokens_by_model.values():
        for key in ALL_TOKEN_KEYS:
            totals[key] += model_tokens.get(key, 0)
    return totals


# ---------------------------------------------------------------------------
# Transcript path resolution
# ---------------------------------------------------------------------------


def find_transcript_path(session_id, cwd=None):
    """Resolve transcript path from session ID and working directory.

    Claude Code stores transcripts at:
        ~/.claude/projects/{encoded-cwd}/{session_id}.jsonl

    where encoded-cwd replaces '/' with '-'.
    """
    if cwd is None:
        cwd = os.getcwd()
    claude_dir = Path.home() / ".claude" / "projects"
    project_key = cwd.replace("/", "-")
    transcript = claude_dir / project_key / f"{session_id}.jsonl"
    if transcript.exists():
        return str(transcript)
    for project_dir in claude_dir.iterdir():
        if not project_dir.is_dir():
            continue
        candidate = project_dir / f"{session_id}.jsonl"
        if candidate.exists():
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# Subagent discovery
# ---------------------------------------------------------------------------


def read_subagent_meta(jsonl_path):
    """Read .meta.json alongside a subagent JSONL file.

    Returns dict with agentType, description, etc. or {} if missing.
    """
    meta_path = Path(jsonl_path).with_suffix(".meta.json")
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def find_subagent_transcripts(transcript_path, start_ts):
    """Find subagent transcripts that started after start_ts.

    Regular subagents live directly in ``subagents/``; agents spawned
    by the Workflow tool are written one level deeper, under
    ``subagents/workflows/wf_*/``. Both are returned.

    Returns list of dicts with path, start_ts, and meta.
    """
    session_dir = Path(transcript_path).with_suffix("")
    subagents_dir = session_dir / "subagents"
    if not subagents_dir.exists():
        return []
    results = []
    candidates = sorted(
        list(subagents_dir.glob("agent-*.jsonl"))
        + list(subagents_dir.glob("workflows/*/agent-*.jsonl"))
    )
    for p in candidates:
        if "compact" in p.name:
            continue
        for entry in _iter_transcript(str(p)):
            ts = entry.get("timestamp")
            if ts:
                ts_float = parse_ts(ts)
                if ts_float >= start_ts:
                    results.append(
                        {
                            "path": str(p),
                            "start_ts": ts_float,
                            "meta": read_subagent_meta(str(p)),
                        }
                    )
                break
    return results


# ---------------------------------------------------------------------------
# JSONL iteration
# ---------------------------------------------------------------------------


def _iter_transcript(path):
    """Yield parsed JSON objects from a JSONL file, skipping bad lines."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------


def parse_transcript(transcript_path, start_ts=None):
    """Parse a JSONL transcript, optionally from start_ts onward.

    Returns a dict with:
        tokens_by_model, peak_context_tokens, turn_count, tool_uses,
        user_message_count, server_tool_use, tool_invocations, agent_calls,
        rows (the timeline: turn and non-turn rows), all_rows (the same
        with the hidden rows), unanswered_requests, claude_code_cost
    """
    parser = _TranscriptParser(start_ts)
    for entry in _iter_transcript(transcript_path):
        parser.process_entry(entry)
    return parser.result()


class _TranscriptParser:
    """Accumulates metrics from transcript entries.

    A single logical assistant turn is often split across multiple JSONL
    entries — Claude Code emits one entry per content block (thinking,
    text, tool_use), all sharing the same message id. Each entry carries
    the same ``usage`` payload. We dedupe by message id so turn_count
    and token totals reflect logical turns, not raw entry counts.
    """

    def __init__(self, start_ts=None):
        self.start_ts = start_ts
        self.tokens_by_model = {}
        self.peak_context = 0
        self.turn_count = 0
        self.tool_uses = {}
        self.user_message_count = 0
        self.first_entry_ts = None
        self.server_tool_use = {}
        self.model = "unknown"
        # Price key of the current turn: the model, plus a suffix for
        # each way the request was billed above the model's standard
        # rates (fast mode, US-only inference, long prompt). Usage is
        # grouped under it in tokens_by_model.
        self._cur_price_key = "unknown"
        self.entry_ts = None
        self.tool_invocations = []
        self.agent_calls = []
        self.turns = []
        # Turn and non-turn rows in transcript order, hidden ones
        # included; ``rows`` in the result leaves the hidden ones out.
        self.all_rows = []
        # Last value seen per _NONTURN_STATE_FIELDS type.
        self._nonturn_state = {}
        # api-request rows by request id, and the ids an assistant
        # entry answered (its ``requestRef``).
        self._request_rows = {}
        self._answered_requests = set()
        # Claude Code's cost-state records: startTime → (totalCostUSD,
        # main turns so far, hasUnknownModelCost). Each record totals
        # one run of Claude Code since its startTime, so a session
        # resumed in a new run has one entry per run.
        self._cost_states = {}
        self._tool_use_id_to_invoc = {}
        self._cur_turn = None
        self._cur_msg_id = None
        # Per-token-field maxima already accumulated for the current
        # turn (in the _cur_price_key bucket). Lets
        # _merge_continuation_usage add only the positive delta when a
        # later split entry carries a larger (complete) output_tokens.
        self._cur_counted = None
        # The current turn's model, which output estimation calibrates
        # by (the same for every price key of a model).
        self._cur_turn_model = "unknown"
        # Detection + repair of turns whose final usage never reached
        # the transcript. output_tokens is filled in incrementally
        # across a split turn's entries; when no entry of the group
        # carries a stop_reason, the final message_delta was never
        # written and even the max across the split is a stale partial
        # (observed only in subagent transcripts, where a long Write
        # can book output_tokens=2). Track whether the current group
        # saw a stop_reason and how many chars the model generated;
        # the estimator calibrates on this transcript's complete turns
        # and repairs the missing output at result() time. See
        # output_estimation.py for the estimation model.
        self._cur_stop_seen = False
        self._cur_out_text_chars = 0
        self._cur_out_tool_chars = 0
        self._output_estimator = OutputEstimator()
        self._finalized = False
        self.output_estimated = {"turn_count": 0, "added_tokens": 0}
        # Maps the spawned subagent's agentId (as written by
        # Claude Code in toolUseResult) to the tool_use_id of the
        # Agent/Skill call that spawned it. Lets build_agent_tree
        # match subagents to parents deterministically instead of
        # relying on start-timestamp proximity, which breaks when
        # subagent startup latency exceeds the tolerance window.
        self.agent_id_to_tool_use = {}

    def result(self):
        self._finalize()
        return {
            "tokens_by_model": self.tokens_by_model,
            "output_estimated": self.output_estimated,
            "peak_context_tokens": self.peak_context,
            "turn_count": self.turn_count,
            "tool_uses": self.tool_uses,
            "user_message_count": self.user_message_count,
            "first_entry_ts": self.first_entry_ts,
            "server_tool_use": self.server_tool_use,
            "tool_invocations": self.tool_invocations,
            "agent_calls": self.agent_calls,
            "turns": self.turns,
            "rows": [r for r in self.all_rows if not r.get("hidden")],
            "all_rows": self.all_rows,
            "agent_id_to_tool_use": self.agent_id_to_tool_use,
            "unanswered_requests": len(self._unanswered_request_ids()),
            "claude_code_cost": self._claude_code_cost(),
        }

    def process_entry(self, entry):
        ts_str = entry.get("timestamp")
        if ts_str:
            self.entry_ts = parse_ts(ts_str)
            if self.first_entry_ts is None:
                self.first_entry_ts = self.entry_ts

        if self.start_ts is not None:
            if ts_str and self.entry_ts < self.start_ts:
                return

        msg = entry.get("message", {}) or {}

        if self._is_user_text_message(entry, msg):
            self.user_message_count += 1

        usage = msg.get("usage")
        is_assistant = entry.get("type") == "assistant"
        if is_assistant and entry.get("requestRef"):
            self._answered_requests.add(entry["requestRef"])
        elif entry.get("type") == "cost-state":
            self._record_cost_state(entry)
        if usage:
            # Multiple JSONL entries can share a message id — one per
            # content block of a single logical turn, potentially with
            # unrelated system entries interleaved between them. Only
            # the first entry for a given id counts as a new turn.
            msg_id = msg.get("id")
            if msg_id and msg_id == self._cur_msg_id:
                # Continuation of the current turn: keep _cur_turn, don't
                # increment turn_count. These split entries repeat the
                # turn's input/cache usage, but output_tokens is written
                # incrementally — early blocks (thinking, text) carry a
                # partial count and only the final entry carries the
                # complete total. Raise each counted field to its max so
                # the turn reflects its full output instead of the first
                # (partial) entry; otherwise summed output under-reports
                # against the billed total while input/cache stay exact.
                # Also extend end_ts so the renderer can measure the
                # model's generation duration across split entries.
                self._merge_continuation_usage(usage)
                if self._cur_turn is not None and self.entry_ts is not None:
                    prior = self._cur_turn.get("end_ts") or 0
                    self._cur_turn["end_ts"] = max(prior, self.entry_ts)
                self._cur_stop_seen = (
                    self._cur_stop_seen or msg.get("stop_reason") is not None
                )
                text_chars, tool_chars = output_content_chars(msg.get("content"))
                self._cur_out_text_chars += text_chars
                self._cur_out_tool_chars += tool_chars
            else:
                self._close_turn()
                self.turn_count += 1
                self.model = msg.get("model", "unknown")
                self._cur_price_key = _price_key(
                    self.model,
                    speed=usage.get("speed"),
                    prompt_length=_prompt_tokens(usage),
                    inference_geo=usage.get("inference_geo"),
                )
                self._accumulate_usage(usage)
                self._cur_turn = self._start_turn_row(usage)
                self.turns.append(self._cur_turn)
                self.all_rows.append(self._cur_turn)
                self._cur_turn_model = self.model
                self._cur_counted = self._snapshot_counted(usage)
                self._cur_msg_id = msg_id
                self._cur_stop_seen = msg.get("stop_reason") is not None
                self._cur_out_text_chars, self._cur_out_tool_chars = (
                    output_content_chars(msg.get("content"))
                )
        elif not is_assistant:
            # Non-assistant transcript entries (user messages, system
            # events, permission mode changes, attachments, etc.) do
            # not carry usage but are surfaced as timeline rows so
            # users can see UX interactions inline with model turns.
            self._append_nonturn_row(entry, msg)

        # Only assistant-side blocks contribute to the current turn row;
        # tool_result blocks are processed regardless (they carry input
        # estimates for invocation cost accounting).
        content = msg.get("content", [])
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "tool_use" and is_assistant:
                    self._handle_tool_use(block)
                elif btype == "tool_result":
                    self._handle_tool_result(block)
                elif btype == "text" and is_assistant:
                    self._collect_turn_text(block)

        self._capture_agent_id_link(entry, content)

    def _capture_agent_id_link(self, entry, content):
        """Record agentId/runId → tool_use_id for spawned-agent results.

        Claude Code writes an ``agentId`` on the tool_result entry
        (``toolUseResult.agentId``) whenever a Skill/Agent tool
        spawned a subagent transcript at ``subagents/agent-<id>.jsonl``,
        and a ``runId`` on Workflow results whose agents land under
        ``subagents/workflows/<runId>/``. Pairing that id with the
        sibling tool_result's ``tool_use_id`` gives build_agent_tree
        a deterministic parent match that does not depend on
        timestamp proximity.
        """
        tur = entry.get("toolUseResult")
        if not isinstance(tur, dict):
            return
        link_id = tur.get("agentId") or tur.get("runId")
        if not link_id or not isinstance(content, list):
            return
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_use_id = block.get("tool_use_id")
                if tool_use_id:
                    self.agent_id_to_tool_use[link_id] = tool_use_id
                    self._backfill_workflow_name(tool_use_id, tur)
                break

    def _backfill_workflow_name(self, tool_use_id, tur):
        """Fill a Workflow call's description from the result's workflowName.

        Inline-script Workflow calls carry no ``name`` in their input
        (the name lives inside the script's meta block), so the call is
        recorded with an empty description; the result's ``workflowName``
        is authoritative for both inline and named invocations.
        """
        wf_name = tur.get("workflowName")
        if not wf_name:
            return
        for call in self.agent_calls:
            if call["tool_use_id"] == tool_use_id:
                if not call["description"]:
                    call["description"] = wf_name
                return

    @staticmethod
    def _is_user_text_message(entry, msg):
        """Check if entry is a genuine user text message (not tool result)."""
        if entry.get("type") != "user" or entry.get("isMeta"):
            return False
        content = msg.get("content", "")
        if isinstance(content, list):
            return not all(
                isinstance(b, dict) and b.get("type") == "tool_result"
                for b in content
                if isinstance(b, dict)
            )
        return True

    def _start_turn_row(self, usage):
        """Create a new per-turn row populated from the usage block.

        Raw token counts only; Sonnet-equivalent ("Seq") is computed
        lazily by the cost layer.
        """
        in_tokens = usage.get("input_tokens", 0)
        out_tokens = usage.get("output_tokens", 0)
        cache_r = usage.get("cache_read_input_tokens", 0)
        cache_w = usage.get("cache_creation_input_tokens", 0)
        cache_creation = usage.get("cache_creation") or {}
        cache_w_5m = cache_creation.get("ephemeral_5m_input_tokens", 0)
        cache_w_1h = cache_creation.get("ephemeral_1h_input_tokens", 0)
        return {
            "kind": "turn",
            "turn_num": self.turn_count,
            "ts": self.entry_ts,
            # Timestamp of the last JSONL entry sharing this turn's
            # message id. A single logical turn can be split across
            # multiple entries (thinking, text, tool_use) whose
            # timestamps are seconds apart, so tracking the max gives
            # us the model's generation end time. Updated in
            # process_entry on msg_id continuation.
            "end_ts": self.entry_ts,
            "model": self.model,
            "price_key": self._cur_price_key,
            "in_tokens": in_tokens,
            "out_tokens": out_tokens,
            "cache_r": cache_r,
            "cache_w": cache_w,
            # Per-tier cache_w split. Lets turn_own_seq price 1h cache
            # writes at 2.0x instead of the flat 1.25x fallback, so the
            # sum of per-turn costs reconciles with the session total
            # that cost_breakdown produces from the same tier data.
            "cache_w_5m": cache_w_5m,
            "cache_w_1h": cache_w_1h,
            "ctx": in_tokens + cache_r + cache_w,
            "text_preview": "",
            "tool_calls": [],
            # Max tool_result ts among tool results that came in AFTER
            # this turn fired its tool_use blocks and BEFORE the next
            # turn started. Filled in by _handle_tool_result.
            "last_tool_result_ts": None,
        }

    def _append_nonturn_row(self, entry, msg):
        """Append a non-turn timeline row for a transcript entry.

        Claude Code's own bookkeeping, and state it writes again
        unchanged, get a row flagged ``hidden`` (see ``_is_hidden``):
        ``all_rows`` keeps it for the TUI's hidden-rows view, and
        ``rows`` leaves it out, so its consumers don't have to
        re-filter.
        """
        hidden = self._is_hidden(entry)
        # Drop user entries whose content is entirely tool_result blocks.
        # The only useful datapoint — when the last tool finished — is
        # latched onto the spawning turn's ``last_tool_result_ts`` via
        # ``_handle_tool_result``, and surfaced as a "gap" column later.
        if self._is_tool_result_only_user_entry(entry, msg):
            return
        from .nonturn_rows import build_nonturn_label

        result = build_nonturn_label(entry, msg)
        if result is None:
            return
        kind, label = result
        row = {
            "kind": kind,
            "ts": self.entry_ts,
            "what": label,
            # Retain the raw transcript entry so interactive
            # consumers (the TUI's non-turn payload modal) can
            # render full contents — allowedTools lists, full
            # user messages, compact-boundary metadata, etc. —
            # without re-reading the transcript. The plain CLI
            # renderer doesn't touch this field, so it's pure
            # additive storage.
            "entry": entry,
        }
        # Preserve compact_boundary metadata so the metrics layer can
        # detect epoch boundaries when attributing cache_w caused cost.
        if kind == "system:compact_boundary":
            row["compact_meta"] = entry.get("compactMetadata") or {}
        if hidden:
            row["hidden"] = True
        if kind == "api-request" and entry.get("id"):
            self._request_rows[entry["id"]] = row
        self.all_rows.append(row)

    def _is_hidden(self, entry):
        """True if the entry's row is hidden from the timeline.

        Hidden: the types, subtypes and attachment types listed in
        ``_HIDDEN_TYPES``, ``_HIDDEN_SUBTYPES`` and
        ``_HIDDEN_ATTACHMENTS``, and a ``_NONTURN_STATE_FIELDS`` entry
        whose value is the same as the previous one of its type.
        """
        etype = entry.get("type")
        if etype in _HIDDEN_TYPES:
            return True
        if (etype, entry.get("subtype")) in _HIDDEN_SUBTYPES:
            return True
        if etype == "attachment":
            att_type = (entry.get("attachment") or {}).get("type")
            if att_type in _HIDDEN_ATTACHMENTS:
                return True
        state_fields = _NONTURN_STATE_FIELDS.get(etype)
        if state_fields:
            value = tuple(entry.get(f) for f in state_fields)
            if self._nonturn_state.get(etype) == value:
                return True
            self._nonturn_state[etype] = value
        return False

    def _record_cost_state(self, entry):
        """Keep a cost-state record's total, by the run it totals.

        A later record of the same run (same ``startTime``) replaces
        an earlier one. Skipped when parsing from ``start_ts``: the
        records total whole runs, which may have started before it.
        """
        if self.start_ts:
            return
        usd = entry.get("totalCostUSD")
        if not isinstance(usd, (int, float)):
            return
        self._cost_states[entry.get("startTime")] = (
            usd,
            self.turn_count,
            bool(entry.get("hasUnknownModelCost")),
        )

    def _claude_code_cost(self):
        """Claude Code's own dollar total for the session, or None.

        Sums the last cost-state record of each run. ``through_turn``
        is the number of turns of this transcript before the last
        record: Claude Code writes one when a run ends, so turns
        after it (a run still going, or one that ended without a
        record) aren't in ``usd``. ``unpriced`` is set when Claude
        Code had no price for some model, so ``usd`` leaves its
        tokens out.
        """
        if not self._cost_states:
            return None
        records = self._cost_states.values()
        return {
            "usd": sum(usd for usd, _, _ in records),
            "through_turn": max(turns for _, turns, _ in records),
            "unpriced": any(unknown for _, _, unknown in records),
        }

    def _unanswered_request_ids(self):
        """Ids of the api-request records no assistant entry answered."""
        return [rid for rid in self._request_rows if rid not in self._answered_requests]

    @staticmethod
    def _is_tool_result_only_user_entry(entry, msg):
        """True if entry is a ``user`` message whose content is nothing
        but ``tool_result`` blocks (the synthetic wrappers Claude Code
        writes after tool calls return)."""
        if entry.get("type") != "user":
            return False
        content = msg.get("content")
        if not isinstance(content, list) or not content:
            return False
        return all(
            isinstance(b, dict) and b.get("type") == "tool_result"
            for b in content
            if isinstance(b, dict)
        )

    def _collect_turn_text(self, block):
        """Capture the first text block's first line for the current turn."""
        if self._cur_turn is None or self._cur_turn["text_preview"]:
            return
        text = block.get("text", "") or ""
        first_line = text.strip().split("\n", 1)[0].strip()
        self._cur_turn["text_preview"] = first_line

    def _accumulate_usage(self, usage):
        """Accumulate token usage from an assistant turn."""
        model = self._cur_price_key
        if model not in self.tokens_by_model:
            self.tokens_by_model[model] = dict.fromkeys(TOKEN_KEYS, 0)
        for key in TOKEN_KEYS:
            self.tokens_by_model[model][key] += usage.get(key, 0)

        context = (
            usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
        )
        self.peak_context = max(self.peak_context, context)

        # Cache tiers
        cache_creation = usage.get("cache_creation", {})
        for tier_key in CACHE_TIER_KEYS:
            val = cache_creation.get(tier_key, 0)
            if val:
                self.tokens_by_model[model][tier_key] = (
                    self.tokens_by_model[model].get(tier_key, 0) + val
                )

        # Server-side tool use
        for key, val in usage.get("server_tool_use", {}).items():
            if isinstance(val, (int, float)):
                self.server_tool_use[key] = self.server_tool_use.get(key, 0) + val

    @staticmethod
    def _snapshot_counted(usage):
        """Capture the token-field values just booked for a new turn.

        Mirrors what _accumulate_usage added (TOKEN_KEYS plus the cache
        tiers nested under ``cache_creation``) so a later split entry
        sharing this turn's message id can be reconciled against it.
        """
        counted = {key: (usage.get(key, 0) or 0) for key in TOKEN_KEYS}
        cache_creation = usage.get("cache_creation", {}) or {}
        for tier_key in CACHE_TIER_KEYS:
            counted[tier_key] = cache_creation.get(tier_key, 0) or 0
        return counted

    def _merge_continuation_usage(self, usage):
        """Fold a same-message-id continuation entry into the current turn.

        Claude Code writes one JSONL entry per content block of a single
        assistant turn, all sharing a message id. They repeat the turn's
        input/cache usage verbatim, but ``output_tokens`` is filled in
        incrementally: early blocks carry a partial count and only the
        final entry carries the complete total. Booking just the first
        entry (the prior behaviour) therefore under-counts output while
        leaving input/cache exact. Raise each counted field to the max
        seen and add the positive delta to the running totals and the
        turn row, so the turn reflects its complete usage.
        """
        counted = self._cur_counted
        bucket = self.tokens_by_model.get(self._cur_price_key)
        if counted is None or bucket is None:
            return
        grew = False
        for key in TOKEN_KEYS:
            new = usage.get(key, 0) or 0
            if new > counted[key]:
                bucket[key] += new - counted[key]
                counted[key] = new
                grew = True
        cache_creation = usage.get("cache_creation", {}) or {}
        for tier_key in CACHE_TIER_KEYS:
            new = cache_creation.get(tier_key, 0) or 0
            if new > counted.get(tier_key, 0):
                bucket[tier_key] = bucket.get(tier_key, 0) + (new - counted[tier_key])
                counted[tier_key] = new
                grew = True
        if not grew or self._cur_turn is None:
            return
        row = self._cur_turn
        row["in_tokens"] = counted["input_tokens"]
        row["out_tokens"] = counted["output_tokens"]
        row["cache_r"] = counted["cache_read_input_tokens"]
        row["cache_w"] = counted["cache_creation_input_tokens"]
        row["cache_w_5m"] = counted["ephemeral_5m_input_tokens"]
        row["cache_w_1h"] = counted["ephemeral_1h_input_tokens"]
        row["ctx"] = row["in_tokens"] + row["cache_r"] + row["cache_w"]
        self.peak_context = max(self.peak_context, row["ctx"])

    def _close_turn(self):
        """Bank the finished turn group for output-estimation bookkeeping.

        Complete turns — some entry of the group carried a
        stop_reason, meaning the final message_delta usage was
        written — feed the chars-per-output-token calibration.
        Groups where no entry carried a stop_reason never received
        their final usage: the booked output is a stale partial
        (a true lower bound), so they're queued for estimation in
        _finalize(). Synthetic error placeholders never billed
        anything and are skipped.
        """
        row = self._cur_turn
        if row is None or self._cur_counted is None:
            return
        model = self._cur_turn_model
        text_chars = self._cur_out_text_chars
        tool_chars = self._cur_out_tool_chars
        if self._cur_stop_seen:
            self._output_estimator.add_complete_turn(
                model,
                text_chars,
                tool_chars,
                self._cur_counted.get("output_tokens", 0),
            )
        elif model != "<synthetic>":
            self._output_estimator.add_missing_turn(
                row,
                model,
                text_chars,
                tool_chars,
            )

    def _finalize(self):
        """Estimate output for turns whose final usage never landed.

        Delegates to the OutputEstimator (see output_estimation.py
        for the model): affected rows get ``out_estimated`` and a
        possibly-raised ``out_tokens``, the per-model buckets absorb
        the added output, and the summary counts land in
        ``self.output_estimated``.
        """
        if self._finalized:
            return
        self._finalized = True
        self._close_turn()
        self.output_estimated.update(self._output_estimator.apply(self.tokens_by_model))
        for request_id in self._unanswered_request_ids():
            self._request_rows[request_id]["what"] += " · no response"

    def _handle_tool_use(self, block):
        """Handle a tool_use content block."""
        name = block.get("name", "unknown")
        self.tool_uses[name] = self.tool_uses.get(name, 0) + 1
        inp = block.get("input", {}) or {}

        # Track Agent/Skill/Workflow calls for tree building
        desc_key = _AGENT_CALL_DESC_KEYS.get(name)
        if desc_key and self.entry_ts is not None:
            self.agent_calls.append(
                {
                    "ts": self.entry_ts,
                    "name": name,
                    "description": inp.get(desc_key, ""),
                    "turn_num": self.turn_count,
                    "tool_use_id": block.get("id", ""),
                }
            )

        # Attach tool call to the current turn for label rendering.
        if self._cur_turn is not None:
            self._cur_turn["tool_calls"].append(
                {
                    "name": name,
                    "input": inp,
                    "id": block.get("id", ""),
                }
            )

        invoc = {
            "name": name,
            "model": self.model,
            "price_key": self._cur_price_key,
            "output_est": _estimate_tokens(json.dumps(inp)),
            "input_est": 0,
            "result_turn": None,
            "call_ts": self.entry_ts,
            "result_ts": None,
        }
        self.tool_invocations.append(invoc)
        tool_id = block.get("id", "")
        if tool_id:
            self._tool_use_id_to_invoc[tool_id] = invoc

    def _handle_tool_result(self, block):
        """Handle a tool_result content block."""
        tool_id = block.get("tool_use_id", "")
        invoc = self._tool_use_id_to_invoc.get(tool_id)

        result_content = block.get("content", "")
        if isinstance(result_content, list):
            result_content = json.dumps(result_content)
        elif not isinstance(result_content, str):
            result_content = str(result_content)

        input_est = _estimate_tokens(result_content)
        if invoc is not None:
            invoc["input_est"] = input_est
            invoc["result_turn"] = self.turn_count
            invoc["result_ts"] = self.entry_ts

        # Latch the latest tool_result timestamp onto the preceding
        # turn so the renderer can show the "gap" between tools
        # finishing and the next turn starting. ``_cur_turn`` still
        # points at that turn here because new turns are only started
        # on assistant entries with usage, and tool_result user
        # entries come between turns.
        if self._cur_turn is not None and self.entry_ts is not None:
            prior = self._cur_turn.get("last_tool_result_ts") or 0
            self._cur_turn["last_tool_result_ts"] = max(prior, self.entry_ts)

        if invoc is None:
            self.tool_invocations.append(
                {
                    "name": "unknown",
                    "model": self.model,
                    "price_key": self._cur_price_key,
                    "output_est": 0,
                    "input_est": input_est,
                    "result_turn": self.turn_count,
                    "call_ts": None,
                    "result_ts": self.entry_ts,
                }
            )


# ---------------------------------------------------------------------------
# Agent tree building
# ---------------------------------------------------------------------------


def build_agent_tree(main_path, main_parsed, subagent_infos):
    """Build a tree of agent relationships from timestamp matching.

    Matches each subagent's start timestamp to the closest Agent/Skill
    tool_use call (within 100ms tolerance) to determine parent-child
    relationships. Subagents with no match become children of main.

    Args:
        main_path: Path to the main session JSONL
        main_parsed: Result of parse_transcript() for the main session
        subagent_infos: List of dicts from find_subagent_transcripts()

    Returns list of tree nodes (children of main).
    """
    if not subagent_infos:
        return []

    # Parse each subagent
    sub_parsed = {}
    for info in subagent_infos:
        sub_parsed[info["path"]] = parse_transcript(info["path"])

    # Collect all Agent/Skill calls tagged by caller path
    all_calls = _collect_agent_calls(main_path, main_parsed, subagent_infos, sub_parsed)

    # Build agentId/runId -> (caller_path, name, description, turn_num)
    # map from toolUseResult links observed in every caller's
    # transcript (main + nested subagents). This supersedes the
    # timestamp heuristic whenever Claude Code emitted the link.
    agent_id_to_call = _build_agent_id_index(
        main_path,
        main_parsed,
        subagent_infos,
        sub_parsed,
    )

    # Match each subagent to a parent
    children_map = _match_subagents_to_parents(
        main_path,
        subagent_infos,
        all_calls,
        agent_id_to_call,
    )

    # Build tree recursively
    def _build_children(parent_path):
        children = []
        for info, call_tool, call_desc, call_turn in children_map.get(parent_path, []):
            parsed = sub_parsed[info["path"]]
            sub_totals = total_from_by_model(parsed["tokens_by_model"])
            node = {
                "path": os.path.basename(info["path"]),
                "call_tool": call_tool,
                "call_description": call_desc,
                "call_turn": call_turn,
                "meta": info["meta"],
                "total_tokens": sum(sub_totals[k] for k in TOKEN_KEYS),
                "turn_count": parsed["turn_count"],
                "tokens_by_model": parsed["tokens_by_model"],
                "tool_uses": parsed["tool_uses"],
                "peak_context_tokens": parsed["peak_context_tokens"],
                "user_message_count": parsed["user_message_count"],
                "server_tool_use": parsed["server_tool_use"],
                "tool_invocations": parsed["tool_invocations"],
                "agent_calls": parsed["agent_calls"],
                "turns": parsed["turns"],
                "rows": parsed.get("rows", []),
                "all_rows": parsed.get("all_rows", []),
                "unanswered_requests": parsed.get("unanswered_requests", 0),
                "output_estimated": parsed.get("output_estimated") or {},
                "children": _build_children(info["path"]),
            }
            children.append(node)
        return children

    return _build_children(main_path)


def _collect_agent_calls(main_path, main_parsed, subagent_infos, sub_parsed):
    """Collect Agent/Skill calls from main + subagent transcripts.

    Workflow calls are excluded: workflow agents are matched by runId
    only (see _match_subagents_to_parents), never by timestamp, and
    keeping Workflow calls out of the pool stops regular subagents
    from ever timestamp-matching one.

    Returns list of (caller_path, call_ts, tool_name, description, call_turn).
    """
    sources = [(main_path, main_parsed)]
    sources += [(info["path"], sub_parsed[info["path"]]) for info in subagent_infos]
    all_calls = []
    for caller_path, parsed in sources:
        for call in parsed["agent_calls"]:
            if call["name"] == "Workflow":
                continue
            all_calls.append(
                (
                    caller_path,
                    call["ts"],
                    call["name"],
                    call["description"],
                    call.get("turn_num"),
                )
            )
    return all_calls


def _build_agent_id_index(main_path, main_parsed, subagent_infos, sub_parsed):
    """Index every agentId/runId link into (caller_path, name, description, turn_num).

    Walks each parsed transcript's ``agent_id_to_tool_use`` map and
    pairs the tool_use_id back to the originating Agent/Skill/Workflow
    call in that same transcript's ``agent_calls``. A nested subagent's
    links end up anchored to *its* transcript path, which is how the
    tree captures grandchildren without timestamp guesswork.
    """
    index = {}

    def add_links(caller_path, parsed):
        calls_by_id = {
            c.get("tool_use_id"): c
            for c in parsed.get("agent_calls", [])
            if c.get("tool_use_id")
        }
        for agent_id, tool_use_id in parsed.get("agent_id_to_tool_use", {}).items():
            call = calls_by_id.get(tool_use_id)
            if call is None:
                continue
            index[agent_id] = (
                caller_path,
                call["name"],
                call["description"],
                call.get("turn_num"),
            )

    add_links(main_path, main_parsed)
    for info in subagent_infos:
        add_links(info["path"], sub_parsed[info["path"]])
    return index


def _subagent_id_from_path(path):
    """Extract the agentId from a ``subagents/agent-<id>.jsonl`` path.

    Returns '' when the filename does not follow that shape (e.g. a
    compact-split transcript), in which case the caller falls back
    to timestamp matching.
    """
    name = os.path.basename(path)
    if not name.startswith("agent-") or not name.endswith(".jsonl"):
        return ""
    return name[len("agent-") : -len(".jsonl")]


def _workflow_run_id_from_path(path):
    """Extract the wf_* run id for a workflow-spawned agent transcript.

    Workflow agents live at ``subagents/workflows/<runId>/agent-*.jsonl``,
    where the directory name equals the ``runId`` written on the
    Workflow call's tool_result. Returns '' for regular subagent paths.
    """
    parent = Path(path).parent
    if parent.parent.name == "workflows":
        return parent.name
    return ""


def _match_subagents_to_parents(main_path, subagent_infos, all_calls, agent_id_to_call):
    """Match each subagent to a parent.

    Prefers the deterministic link emitted on the spawning call's
    tool_result: ``toolUseResult.agentId`` for Agent/Skill calls,
    ``toolUseResult.runId`` (equal to the agent's ``workflows/<runId>/``
    directory name) for Workflow calls. Falls back to nearest-
    preceding-call-by-timestamp only when no such link exists — this
    keeps older transcripts (pre-agentId) working while fixing the
    case where subagent startup latency exceeds the legacy 100 ms
    timestamp tolerance and the row would otherwise disappear from
    the timeline. Workflow agents never timestamp-match: they queue
    behind concurrency slots, so their start time is unrelated to any
    Agent/Skill call — an unlinked one goes straight to the
    child-of-main fallback.

    Returns dict: parent_path -> list of (info, call_tool, call_description, call_turn).
    """
    children_map = {}
    for info in subagent_infos:
        run_id = _workflow_run_id_from_path(info["path"])
        if run_id:
            best_match = agent_id_to_call.get(run_id)
        else:
            best_match = agent_id_to_call.get(_subagent_id_from_path(info["path"]))

            if best_match is None:
                best_delta = float("inf")
                for caller_path, call_ts, tool_name, desc, call_turn in all_calls:
                    delta = info["start_ts"] - call_ts
                    if 0 <= delta <= SUBAGENT_MATCH_TOLERANCE_S and delta < best_delta:
                        best_delta = delta
                        best_match = (caller_path, tool_name, desc, call_turn)

        if best_match:
            parent_path, call_tool, call_desc, call_turn = best_match
        else:
            parent_path = main_path
            call_tool = None
            call_desc = info["meta"].get("description", "")
            call_turn = None

        children_map.setdefault(parent_path, []).append(
            (info, call_tool, call_desc, call_turn)
        )
    return children_map


def flatten_tree(nodes):
    """Flatten tree nodes into a list (depth-first)."""
    result = []
    for node in nodes:
        result.append(node)
        result.extend(flatten_tree(node["children"]))
    return result
