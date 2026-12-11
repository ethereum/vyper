#!/usr/bin/env python3
"""Compare gas usage between base and head and generate markdown report."""

import json
import sys

LEGACY_OPTS = ["O2", "Os"]
VENOM_OPTS = ["O2", "O3", "Os"]

# GitHub rejects comments over 65536 characters
MAX_TABLE_CHARS = 50000

SUMMARY_ROWS = [
    ("regression", "Regressions (gas up)"),
    ("improvement", "Improvements (gas down)"),
    ("new", "New tests"),
    ("deleted", "Deleted tests"),
    ("broke", "Newly failing"),
    ("fixed", "Newly passing"),
]


def fmt_percent(delta, base_gas):
    if base_gas == 0:
        return "-"
    return f"{delta / base_gas:+.2%}"


def fmt_delta(base_entry, head_entry):
    # returns (display_cell, delta, pct_for_sorting, kind) where kind in
    # {"new", "deleted", "broke", "fixed", "regression", "improvement", "unchanged"}
    base_gas = base_entry.get("gas") if base_entry else None
    head_gas = head_entry.get("gas") if head_entry else None
    base_status = base_entry.get("status") if base_entry else None
    head_status = head_entry.get("status") if head_entry else None

    if base_entry is None and head_entry is None:
        return "-", 0, 0, "unchanged"
    # a brand-new test that fails on head must surface as a failure, not a benign add,
    # otherwise the "Newly failing" summary count under-reports regressions
    if base_entry is None and head_entry is not None:
        if head_status != "Success":
            return "💥", 0, 0, "broke"
        return f"➕ **{head_gas}**", 0, 0, "new"
    if base_entry is not None and head_entry is None:
        return "🗑️", 0, 0, "deleted"
    # status flips: forge marks suite-level breakage at the test level too
    if base_status == "Success" and head_status != "Success":
        return "💥", 0, 0, "broke"
    if base_status != "Success" and head_status == "Success":
        return f"🔧 **{head_gas}**", 0, 0, "fixed"
    if base_status != "Success":
        return "❌", 0, 0, "unchanged"
    if base_gas is None or head_gas is None:
        return "-", 0, 0, "unchanged"
    if base_gas == head_gas:
        return f"**{head_gas}**", 0, 0, "unchanged"
    delta = head_gas - base_gas
    pct = 0 if base_gas == 0 else delta / base_gas
    sign = "+" if delta > 0 else ""
    icon = "🔴" if delta > 0 else "🟢"
    return (
        f"**{head_gas}** ({icon}{sign}{delta}, {fmt_percent(delta, base_gas)})",
        delta,
        pct,
        ("regression" if delta > 0 else "improvement"),
    )


def generate_report(base_path, head_path):
    with open(base_path) as f:
        base = json.load(f)["tests"]
    with open(head_path) as f:
        head = json.load(f)["tests"]

    levels = [("legacy", opt) for opt in LEGACY_OPTS] + [("venom", opt) for opt in VENOM_OPTS]
    hdrs = [f"legacy-{opt}" for opt in LEGACY_OPTS] + [f"-{opt}" for opt in VENOM_OPTS]

    all_tests = sorted(set(base.keys()) | set(head.keys()))
    rows = []
    # per kind, the (test, delta, pct) changes at each level
    changes = {kind: [[] for _ in levels] for kind, _ in SUMMARY_ROWS}

    for test in all_tests:
        cells = []
        max_pct = 0
        has_change = False
        for i, (pipeline, opt) in enumerate(levels):
            b = base.get(test, {}).get(pipeline, {}).get(opt)
            h = head.get(test, {}).get(pipeline, {}).get(opt)
            cell, delta, pct, kind = fmt_delta(b, h)
            cells.append(cell)
            if kind == "unchanged":
                continue
            has_change = True
            if kind in ("regression", "improvement"):
                max_pct = max(max_pct, abs(pct))
            else:
                # status changes sort to top
                max_pct = float("inf")
            changes[kind][i].append((test, delta, pct))
        if has_change:
            rows.append((f"| {' | '.join(cells)} | {test} |", max_pct))

    rows.sort(key=lambda r: r[1], reverse=True)

    shown = []
    table_chars = 0
    for row, _ in rows:
        table_chars += len(row) + 1
        if table_chars > MAX_TABLE_CHARS:
            break
        shown.append(row)

    header = "| " + " | ".join(hdrs) + " | Test |"
    sep = "|" + "---|" * (len(hdrs) + 1)

    if rows:
        body = "## Gas Changes\n\n" + header + "\n" + sep + "\n" + "\n".join(shown)
    else:
        body = "## Gas Changes\n\nNo changes detected."
    if len(shown) < len(rows):
        body += f"\n\n{len(rows) - len(shown)} more changed tests not shown."

    total = len(set(base.keys()) | set(head.keys()))
    changed = len(rows)

    body += "\n\n## Summary\n\n"
    body += "| | " + " | ".join(hdrs) + " |\n" + sep + "\n"
    for kind, label in SUMMARY_ROWS:
        body += f"| {label} | {' | '.join(str(len(c)) for c in changes[kind])} |\n"
    body += f"\n- Total tests measured: {total}\n"
    body += f"- Changed: {changed}\n"
    for hdr, regressions, improvements in zip(
        hdrs, changes["regression"], changes["improvement"], strict=True
    ):
        if len(regressions) > 0:
            top_reg = max(regressions, key=lambda r: r[2])
            body += f"- Top regression ({hdr}): `{top_reg[0]}` (+{top_reg[1]}, {top_reg[2]:+.2%})\n"
        if len(improvements) > 0:
            top_imp = min(improvements, key=lambda r: r[2])
            body += f"- Top improvement ({hdr}): `{top_imp[0]}` ({top_imp[1]}, {top_imp[2]:+.2%})\n"

    return body


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <base.json> <head.json>", file=sys.stderr)
        sys.exit(1)
    print(generate_report(sys.argv[1], sys.argv[2]))
