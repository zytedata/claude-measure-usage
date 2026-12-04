"""Formatting metrics for human-readable output."""

from functools import partial

from ..metrics import (
    _model_cache_read_rate,
    _model_cost_scale,
    cost_breakdown,
    model_aware_cost_breakdown,
)
from ..pricing import _model_label, _price_warning, _unpriced_models, _usd


def format_metrics(metrics):
    """Format metrics dict as a human-readable summary."""
    lines = []

    lines.append(f"Duration: {_fmt_duration(metrics['duration_s'])}")

    # Token breakdown (Sonnet input-equivalent, normalized across models)
    tokens_by_model = metrics.get("tokens_by_model", {})
    mac = model_aware_cost_breakdown(tokens_by_model)
    total = mac["total"]
    if total > 0:
        lines.append(f"Tokens: {_fmt_k(round(total))} (Sonnet input-equivalent)")
        cats = mac["categories"]

        cost_items = []
        if cats["cache_read"] > 0:
            cost_items.append((cats["cache_read"], "Cache read", None))

        cw5 = cats["cache_write_5m"]
        cw1 = cats["cache_write_1h"]
        cw_total = cw5 + cw1
        if cw_total > 0:
            if cw5 > 0 and cw1 > 0:
                label = f"Cache write: {_fmt_k(round(cw5))} (5m) + {_fmt_k(round(cw1))} (1h)"
                cost_items.append((cw_total, label, True))
            elif cw5 > 0:
                cost_items.append((cw5, "Cache write (5m)", None))
            else:
                cost_items.append((cw1, "Cache write (1h)", None))

        if cats["output"] > 0:
            cost_items.append((cats["output"], "Output", None))
        if cats["input"] > 0:
            cost_items.append((cats["input"], "Input", None))

        cost_items.sort(key=lambda x: -x[0])
        pct_strs = [_fmt_pct(v / total * 100) for v, _, _ in cost_items]
        max_pct_len = max(len(s) for s in pct_strs)
        for (val, label, is_composite), pct in zip(cost_items, pct_strs):
            if is_composite:
                lines.append(f"  {pct:>{max_pct_len}}  {label}")
            else:
                lines.append(f"  {pct:>{max_pct_len}}  {label}: {_fmt_k(round(val))}")

        est = metrics.get("output_estimated") or {}
        if est.get("turn_count"):
            n = est["turn_count"]
            lines.append(
                f"  note: {n} turn{'s' if n != 1 else ''} missing final usage"
                f" in transcript;"
                f" ≈{_fmt_k(est.get('added_tokens', 0))} output tokens added"
            )

        lines.append(_format_api_price(total, metrics))

        unpriced = _unpriced_models(tokens_by_model)
        if unpriced:
            lines.append(
                "Warning: prices are guessed for some models, so costs may be wrong:"
            )
            lines.extend(f"  {model}: {_price_warning(model)}" for model in unpriced)

    # Per-model breakdown (only if multiple models used tokens). A model
    # billed at other rates (fast mode, ...) gets a row per rate.
    used = {
        key: mtokens
        for key, mtokens in tokens_by_model.items()
        if any(mtokens.values())
    }
    if len(used) > 1:
        lines.append("By model:")
        model_rows = []
        for key, mtokens in sorted(used.items()):
            scale = _model_cost_scale(key)
            mc = cost_breakdown(mtokens, _model_cache_read_rate(key))
            scaled = round(mc["total"] * scale)
            pct = scaled / total * 100 if total > 0 else 0
            model_rows.append((pct, _model_label(key), scaled))
        model_rows.sort(key=lambda x: -x[0])
        pct_strs = [_fmt_pct(p) for p, _, _ in model_rows]
        max_mpct = max(len(s) for s in pct_strs)
        max_mval = max(len(_fmt_k(v)) for _, _, v in model_rows)
        for (pct, name, val), ps in zip(model_rows, pct_strs):
            lines.append(f"  {ps:>{max_mpct}}  {name}: {_fmt_k(val):>{max_mval}}")

    # Context
    if metrics.get("peak_context_tokens"):
        lines.append(f"Peak context: {_fmt_k(metrics['peak_context_tokens'])}")

    # Turns, user messages, subagents
    lines.append(f"Model turns: {metrics['turn_count']}")
    if metrics.get("unanswered_requests"):
        lines.append(
            f"Requests with no response: {metrics['unanswered_requests']}"
            " (no usage recorded, so not counted above)"
        )
    if metrics.get("user_message_count"):
        lines.append(f"User messages: {metrics['user_message_count']}")
    # Tool calls table
    _format_tool_table(lines, metrics)

    # Server-side tool use
    stu = metrics.get("server_tool_use", {})
    stu_nonzero = {k: v for k, v in stu.items() if v}
    if stu_nonzero:
        lines.append("Server tool use:")
        for key, val in sorted(stu_nonzero.items()):
            label = key.replace("_", " ").replace("requests", "").strip()
            lines.append(f"  {label}: {val}")

    # Hierarchical agent tree
    tree = metrics.get("tree", [])
    if tree:
        lines.extend(_format_tree(tree, metrics.get("main", {})))

    return "\n".join(lines)


def _format_api_price(total, metrics):
    """The total in dollars, with Claude Code's own count when it has one.

    Claude Code's count is partial when turns of the main transcript
    came after its last record.
    """
    line = f"API price: ${_usd(total):.2f}"
    own = metrics.get("claude_code_cost")
    if not own:
        return line
    details = [f"Claude Code's own count: ${own['usd']:.2f}"]
    main_turns = (metrics.get("main") or {}).get("turn_count", 0)
    if own["through_turn"] < main_turns:
        details.append(f"through turn {own['through_turn']} of {main_turns}")
    if own["unpriced"]:
        details.append("without the models it has no price for")
    return f"{line} ({', '.join(details)})"


def _format_tool_table(lines, metrics):
    """Append a formatted tool calls table to lines."""
    tool_uses = metrics.get("tool_uses", {})
    tool_costs = metrics.get("tool_costs", {})
    wall_times = metrics.get("tool_wall_times", {})
    if not tool_uses:
        return

    has_costs = bool(tool_costs)
    has_wall = bool(wall_times)

    sorted_tools = sorted(
        tool_uses.items(),
        key=lambda x: -(tool_costs.get(x[0], {}).get("total", 0) or 0),
    )

    # Build column data
    rows = []
    for tool, count in sorted_tools:
        tc = tool_costs.get(tool, {})
        row = {
            "name": tool,
            "total": _fmt_k(round(tc.get("total", 0))) if tc else "",
            "invoke": _fmt_k(round(tc.get("marginal", 0))) if tc else "",
            "carry": _fmt_k(round(tc.get("accumulated", 0))) if tc else "",
            "count": str(count),
            "wall": _fmt_duration(wall_times[tool]) if tool in wall_times else "",
        }
        rows.append(row)

    # Determine which columns to show
    cols = [("name", "")]
    if has_costs:
        cols.append(("total", "total"))
        cols.append(("invoke", "invoke"))
        cols.append(("carry", "carry"))
    cols.append(("count", "count"))
    if has_wall:
        cols.append(("wall", "wall"))

    # Compute column widths
    widths = {}
    for key, header in cols:
        w = len(header)
        for row in rows:
            w = max(w, len(row[key]))
        widths[key] = w

    # Format header and rows
    def fmt_row(row_data):
        parts = []
        for key, _ in cols:
            val = row_data[key]
            if key == "name":
                parts.append(f"{val:<{widths[key]}}")
            else:
                parts.append(f"{val:>{widths[key]}}")
        return "  " + "  ".join(parts)

    header_label = "Tool calls (cost est.):" if has_costs else "Tool calls:"
    lines.append(header_label)

    # Header row
    header_data = {key: header for key, header in cols}
    lines.append(fmt_row(header_data))

    for row in rows:
        lines.append(fmt_row(row))


def _fmt_pct(pct):
    """Format a percentage: '<1%' for small non-zero values, else '42%'."""
    if 0 < pct < 1:
        return "<1%"
    return f"{pct:.0f}%"


def _fmt_k(tokens, use_m=True):
    """Format a token count compactly: 150, 1.5K, 2.3M.

    Set use_m=False to keep everything in K (better for unsorted lists).
    """
    if use_m and tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1000:
        return f"{tokens / 1000:.1f}K"
    return str(tokens)


def _fmt_duration(duration_s):
    minutes = int(duration_s // 60)
    seconds = duration_s % 60
    if minutes > 0:
        return f"{minutes}m {seconds:.0f}s"
    return f"{seconds:.1f}s"


def _format_tree(nodes, main=None):
    """Format main + agent tree as a semi-table with header and aligned columns."""
    fmt = partial(_fmt_k, use_m=False)

    # Collect rows: (label, cost, turns, context)
    entries = []
    if main:
        main_mac = model_aware_cost_breakdown(main.get("tokens_by_model", {}))
        cost = fmt(round(main_mac["total"])) if main_mac["total"] > 0 else "0"
        ctx = main.get("peak_context_tokens", 0)
        entries.append(
            (
                "Main session",
                cost,
                str(main.get("turn_count", 0)),
                fmt(ctx) if ctx else "",
            )
        )
    entries.extend(_collect_tree_entries(nodes, "  "))

    if not entries:
        return []

    # Column widths (include headers)
    headers = ("", "tokens", "turns", "context")
    max_label = max(len(headers[0]), max(len(e[0]) for e in entries))
    max_cost = max(len(headers[1]), max(len(e[1]) for e in entries))
    max_turns = max(len(headers[2]), max(len(e[2]) for e in entries))
    max_ctx = max(len(headers[3]), max(len(e[3]) for e in entries))

    def fmt_row(label, cost, turns, ctx):
        return (
            f"{label:<{max_label}}  {cost:>{max_cost}}"
            f"  {turns:>{max_turns}}"
            f"  {ctx:>{max_ctx}}"
        )

    lines = ["Breakdown:"]
    lines.append(fmt_row(*headers))
    for entry in entries:
        lines.append(fmt_row(*entry))
    return lines


def _collect_tree_entries(nodes, prefix):
    """Collect (label, cost, turns, context) tuples from tree nodes."""
    fmt = partial(_fmt_k, use_m=False)
    entries = []
    for i, node in enumerate(nodes):
        is_last = i == len(nodes) - 1
        connector = "\u2514\u2500 " if is_last else "\u251c\u2500 "
        child_prefix = prefix + ("   " if is_last else "\u2502  ")

        call_tool = node.get("call_tool")
        call_desc = node.get("call_description", "")
        # Agent, Skill or Workflow: the call the agent was matched to.
        if call_tool:
            name = f"{call_tool} {call_desc}" if call_desc else call_tool
        else:
            name = node.get("path", "unknown")

        sub_mac = model_aware_cost_breakdown(node.get("tokens_by_model", {}))
        cost = fmt(round(sub_mac["total"])) if sub_mac["total"] > 0 else "0"
        ctx = node.get("peak_context_tokens", 0)

        entries.append(
            (
                f"{prefix}{connector}{name}",
                cost,
                str(node.get("turn_count", 0)),
                fmt(ctx) if ctx else "",
            )
        )

        children = node.get("children", [])
        if children:
            entries.extend(_collect_tree_entries(children, child_prefix))
    return entries
