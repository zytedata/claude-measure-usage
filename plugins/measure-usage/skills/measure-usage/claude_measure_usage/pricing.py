"""Claude API prices, used to express every token count in one cost unit.

Usage is grouped by *price key*: the model ID, plus a suffix for each way
the request was billed above the model's standard rates (fast mode,
US-only inference, a Haiku 5.5 prompt over 100K tokens). Each request has
one price key, so tokens summed under it all cost the same.
"""

import re
from functools import lru_cache

# Per-model prices from https://platform.claude.com/docs/en/about-claude/pricing
# (checked 2026-12-04): (family, (major, minor)) → (input $/MTok, cache-read
# multiplier). On every model, output costs 5x the input price, a 5-minute
# cache write 1.25x and a 1-hour cache write 2x. Cache reads differ: 0.1x on
# most models, 0.05x on Opus 5.5 and Sonnet 5.5, 0.025x on Fable / Mythos 5.1
# and 5.2. A model ID without a minor version (claude-opus-4-20250514) is
# version x.0.
_MODEL_PRICES = {
    ("fable", (5, 2)): (8.0, 0.025),
    ("fable", (5, 1)): (10.0, 0.025),
    ("fable", (5, 0)): (10.0, 0.1),
    ("opus", (5, 5)): (4.0, 0.05),
    ("opus", (5, 0)): (5.0, 0.1),
    ("opus", (4, 8)): (5.0, 0.1),
    ("opus", (4, 7)): (5.0, 0.1),
    ("opus", (4, 6)): (5.0, 0.1),
    ("opus", (4, 5)): (5.0, 0.1),
    ("opus", (4, 1)): (15.0, 0.1),
    ("opus", (4, 0)): (15.0, 0.1),
    ("opus", (3, 0)): (15.0, 0.1),
    ("sonnet", (5, 5)): (2.0, 0.05),
    ("sonnet", (5, 0)): (2.0, 0.1),
    ("sonnet", (4, 6)): (3.0, 0.1),
    ("sonnet", (4, 5)): (3.0, 0.1),
    ("sonnet", (4, 0)): (3.0, 0.1),
    ("sonnet", (3, 7)): (3.0, 0.1),
    ("sonnet", (3, 5)): (3.0, 0.1),
    ("sonnet", (3, 0)): (3.0, 0.1),
    ("haiku", (5, 5)): (0.10, 0.1),  # prompts up to 100K tokens; see below
    ("haiku", (4, 5)): (1.0, 0.1),
    ("haiku", (3, 5)): (0.80, 0.1),
    ("haiku", (3, 0)): (0.25, 0.1),
}

# Mythos is the same model as Fable, at the same prices.
_PRICE_FAMILY = {"mythos": "fable"}

# The cost unit ("Sonnet input-equivalent"): the input price of the latest
# Sonnet, Sonnet 5.5, $2 per million tokens. An unknown model is priced like
# it.
_UNIT_MODEL = ("sonnet", (5, 5))
_UNIT_INPUT_PRICE = _MODEL_PRICES[_UNIT_MODEL][0]

# Haiku 5.5 bills a request whose prompt (input + cache reads + cache
# writes) is over 100K tokens at higher rates: $0.50/MTok input, the same
# multipliers. Each request is priced on its own; earlier, shorter requests
# keep the lower rates.
_LONG_PROMPT_THRESHOLD = 100_000
_LONG_PROMPT_PRICES = {("haiku", (5, 5)): 0.50}
_LONG_PROMPT_SUFFIX = " (prompt >100K)"

# Fast mode doubles every rate: $16 / $80 per MTok on Fable / Mythos 5.2,
# $8 / $40 on Opus 5.5, $10 / $50 on Opus 5, with the caching multipliers on
# top. The pricing page lists no other model, so a fast request on any other
# model is priced at 2x too. A response that ran fast reports
# ``usage.speed == "fast"``.
_FAST_MULTIPLIER = 2.0
_FAST_SUFFIX = " (fast)"

# US-only inference (``usage.inference_geo == "us"``) costs 1.1x on every
# token type on Claude 4.6 and later models, on top of the other rates.
# Earlier models can't run it. The default, "global", costs the standard
# rates.
_US_ONLY_MULTIPLIER = 1.1
_US_ONLY_SUFFIX = " (US only)"
_US_ONLY_FROM_VERSION = (4, 6)

_SUFFIXES = (_FAST_SUFFIX, _US_ONLY_SUFFIX, _LONG_PROMPT_SUFFIX)

_FAMILIES = "fable|mythos|opus|sonnet|haiku"
# claude-opus-4-1-20250805, claude-fable-5-2, and the same names with a
# platform's prefix or suffix (us.anthropic.claude-opus-4-1-20250805-v1:0,
# claude-opus-4-1@20250805). A version number has at most two digits, so the
# date after a model without a minor version (claude-fable-5-20260301) isn't
# read as one.
_NEW_STYLE_ID = re.compile(rf"\b({_FAMILIES})-(\d{{1,2}})(?:-(\d{{1,2}}))?(?![0-9])")
# claude-3-5-haiku-20241022, claude-3-opus-20240229
_OLD_STYLE_ID = re.compile(rf"\bclaude-(\d{{1,2}})(?:-(\d{{1,2}}))?-({_FAMILIES})\b")
_FAMILY_ONLY = re.compile(rf"\b({_FAMILIES})\b")

# Claude Code's placeholder for messages it writes itself (an API error, an
# interrupted request). They carry no usage, so their price doesn't matter.
_SYNTHETIC = "<synthetic>"

_FAMILY_TAGS = {
    "fable": "fabl",
    "mythos": "myth",
    "opus": "opus",
    "sonnet": "sonn",
    "haiku": "haik",
}
_MODIFIER_TAGS = {
    _FAST_SUFFIX: "fast",
    _US_ONLY_SUFFIX: "US",
    _LONG_PROMPT_SUFFIX: ">100K",
}


@lru_cache(maxsize=None)
def _parse_model(model):
    """``(family, major, minor)`` from a model ID; parts it lacks are None.

    ``minor`` is None when the ID has no minor version; ``major`` is None
    when it names a family but no version (claude-mythos-preview), and
    ``family`` is None when it isn't a Claude model ID at all.
    """
    name = (model or "").lower()
    m = _NEW_STYLE_ID.search(name)
    if m:
        return m.group(1), int(m.group(2)), _int_or_none(m.group(3))
    m = _OLD_STYLE_ID.search(name)
    if m:
        return m.group(3), int(m.group(1)), _int_or_none(m.group(2))
    m = _FAMILY_ONLY.search(name)
    if m:
        return m.group(1), None, None
    return None, None, None


def _int_or_none(text):
    return int(text) if text is not None else None


@lru_cache(maxsize=None)
def _priced_as(model):
    """The ``_MODEL_PRICES`` key a model is priced by, and whether it's exact.

    A Claude model whose version has no price yet is priced like its
    family's latest model, and anything else like the unit; neither is
    exact.
    """
    family, major, minor = _parse_model(model)
    if family is None:
        return _UNIT_MODEL, model == _SYNTHETIC
    price_family = _PRICE_FAMILY.get(family, family)
    if major is not None:
        entry = (price_family, (major, minor or 0))
        if entry in _MODEL_PRICES:
            return entry, True
    latest = max(v for f, v in _MODEL_PRICES if f == price_family)
    return (price_family, latest), False


def _split_price_key(key):
    """``(model ID, suffixes)`` of a price key."""
    suffixes = set()
    stripped = True
    while stripped:
        stripped = False
        for suffix in _SUFFIXES:
            if key.endswith(suffix):
                key = key[: -len(suffix)]
                suffixes.add(suffix)
                stripped = True
    return key, suffixes


def _prompt_tokens(usage):
    """A request's prompt length: input, cache reads and cache writes."""
    return (
        (usage.get("input_tokens", 0) or 0)
        + (usage.get("cache_read_input_tokens", 0) or 0)
        + (usage.get("cache_creation_input_tokens", 0) or 0)
    )


def _price_key(model, speed=None, prompt_length=0, inference_geo=None):
    """The key a request's usage is grouped and priced under."""
    entry, _ = _priced_as(model)
    key = model
    if speed == "fast":
        key += _FAST_SUFFIX
    # A model that isn't Claude is priced like Sonnet 5.5, but has no
    # US-only rate.
    is_claude = _parse_model(model)[0] is not None
    if inference_geo == "us" and is_claude and entry[1] >= _US_ONLY_FROM_VERSION:
        key += _US_ONLY_SUFFIX
    if prompt_length > _LONG_PROMPT_THRESHOLD and entry in _LONG_PROMPT_PRICES:
        key += _LONG_PROMPT_SUFFIX
    return key


def _base_model(key):
    """The model ID of a price key."""
    return _split_price_key(key)[0]


def _model_price(key):
    """``(input $/MTok, cache-read multiplier)`` for a model ID or price key."""
    model, suffixes = _split_price_key(key)
    entry, _ = _priced_as(model)
    input_price, cache_read_rate = _MODEL_PRICES[entry]
    if _LONG_PROMPT_SUFFIX in suffixes:
        input_price = _LONG_PROMPT_PRICES.get(entry, input_price)
    if _FAST_SUFFIX in suffixes:
        input_price *= _FAST_MULTIPLIER
    if _US_ONLY_SUFFIX in suffixes:
        input_price *= _US_ONLY_MULTIPLIER
    return input_price, cache_read_rate


def _model_cost_scale(key):
    """The input price as a multiple of the unit ($2/MTok)."""
    return _model_price(key)[0] / _UNIT_INPUT_PRICE


def _usd(seq):
    """Dollars for an amount in the cost unit (Sonnet input-equivalent)."""
    return seq * _UNIT_INPUT_PRICE / 1_000_000


def _model_cache_read_rate(key):
    """The cache-read price as a multiple of the input price."""
    return _model_price(key)[1]


def _price_is_known(key):
    """Whether the model's prices are known, rather than guessed."""
    return _priced_as(_base_model(key))[1]


def _entry_name(entry):
    family, (major, minor) = entry
    return f"{family}-{major}-{minor}" if minor else f"{family}-{major}"


def _price_warning(model):
    """Why a model's cost is a guess, or None when its prices are known."""
    model = _base_model(model)
    entry, known = _priced_as(model)
    if known:
        return None
    price = f"{_entry_name(entry)} (${_MODEL_PRICES[entry][0]:g}/M input)"
    if _parse_model(model)[0] is None:
        return f"not a known Claude model, priced like {price}"
    return f"no known price, priced like {price}"


def _unpriced_models(tokens_by_model):
    """Model IDs in ``tokens_by_model`` whose cost is a guess.

    Only models that used tokens count, so Claude Code's ``<synthetic>``
    placeholder messages don't.
    """
    models = {
        _base_model(key)
        for key, counts in tokens_by_model.items()
        if any(counts.values()) and not _price_is_known(key)
    }
    return sorted(models)


def _dominant_model(tokens_by_model):
    """The model ID that accounts for the most raw tokens, or ``""``.

    Ranks by total raw tokens (in + out + cache_r + cache_w) rather than
    cost, because the model column is informational: "the model you used
    most", not "the model that cost the most". A session that used Haiku
    for thousands of turns and Opus for one shouldn't be labeled as Opus.
    Usage at a model's other rates (fast, long prompt) counts toward the
    model.
    """
    totals = {}
    for key, counts in tokens_by_model.items():
        model = _base_model(key)
        totals[model] = totals.get(model, 0) + sum(counts.values())
    return max(totals, key=totals.get, default="")


def _model_label(key):
    """A model's name for per-model breakdowns: ``opus-5-5 (fast)``.

    The version is kept, since versions of one family cost different
    amounts. ``?`` marks a model whose prices are guessed.
    """
    model, _ = _split_price_key(key)
    family, major, minor = _parse_model(model)
    if major is None:
        name = model.removeprefix("claude-")
    else:
        name = f"{family}-{major}" + (f"-{minor}" if minor is not None else "")
    if not _price_is_known(model):
        name += "?"
    return name + key[len(model) :]


def _model_tag(key):
    """A short model name for per-turn tables: ``opus5.5``, ``opus5.5 fast``.

    The version follows a four-letter family tag; other rates follow as
    words (``fast``, ``US``, ``>100K``), and ``?`` marks guessed prices.
    """
    if not key:
        return ""
    model, suffixes = _split_price_key(key)
    family, major, minor = _parse_model(model)
    if model == _SYNTHETIC:
        tag = "synth"
    elif major is None:
        tag = model.removeprefix("claude-")[:8]
    else:
        tag = _FAMILY_TAGS[family] + str(major)
        if minor is not None:
            tag += f".{minor}"
    if not _price_is_known(model):
        tag += "?"
    for suffix in _SUFFIXES:
        if suffix in suffixes:
            tag += " " + _MODIFIER_TAGS[suffix]
    return tag


def _rates_note(key):
    """What a price key adds to its model's standard rates, or ``""``."""
    model, suffixes = _split_price_key(key)
    entry, _ = _priced_as(model)
    notes = []
    if _FAST_SUFFIX in suffixes:
        notes.append(f"fast mode, {_FAST_MULTIPLIER:g}x")
    if _US_ONLY_SUFFIX in suffixes:
        notes.append(f"US-only inference, {_US_ONLY_MULTIPLIER:g}x")
    if _LONG_PROMPT_SUFFIX in suffixes and entry in _LONG_PROMPT_PRICES:
        ratio = _LONG_PROMPT_PRICES[entry] / _MODEL_PRICES[entry][0]
        notes.append(
            f"prompt over {_LONG_PROMPT_THRESHOLD // 1000}K tokens, {ratio:g}x"
        )
    return ", ".join(notes)
