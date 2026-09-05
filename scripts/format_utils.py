"""Markdown output formatting utilities for Turtle Investment Framework.

All financial amounts are in millions RMB (raw yuan / 1e6).
"""

from __future__ import annotations

from typing import List, Optional

import pandas as pd

#: What every renderer prints for a value that has no data behind it.
DASH = "—"


def is_missing(value) -> bool:
    """True for ``None``, float NaN, ``pd.NA`` and ``NaT``.

    The three missing markers behave differently in a boolean context and that
    difference has bitten this project twice. ``None`` is falsy, NaN is *truthy*
    (so ``if value:`` silently accepts it), and ``bool(pd.NA)`` raises
    ``TypeError: boolean value of NA is ambiguous``. Since the fuyao adapters
    fill every column the API cannot supply with ``pd.NA``
    (``fuyao/convert.py::ensure_columns``), any cell in any rendered table may be
    NA, and the pre-migration idiom ``v is not None and v == v`` — which only
    ever handled NaN — raises on it.

    ``pd.isna`` returns a plain ``bool`` for scalars and an array for array-likes;
    only the scalar answer is meaningful here, so an array input is reported as
    *not* missing rather than raising.
    """
    if value is None:
        return True
    result = pd.isna(value)
    return result if isinstance(result, bool) else False


def format_number(value, divider: float = 1e6, decimals: int = 2) -> str:
    """Format a number: divide by divider, then comma-separate with decimals.

    Args:
        value: Raw number (e.g., 96886000000 yuan).
        divider: Divisor (default 1e6 to convert to millions).
        decimals: Decimal places (default 2).

    Returns:
        Formatted string, e.g., '96,886.00'.
        Returns '—' for None/NaN/pd.NA values.
    """
    if is_missing(value):
        return DASH
    try:
        num = float(value) / divider
    except (TypeError, ValueError):
        return DASH
    if num != num:  # NaN produced by the division itself (e.g. inf/inf)
        return DASH
    return f"{num:,.{decimals}f}"


def format_plain(value, decimals: int = 2, dash: str = DASH) -> str:
    """Format a ratio or percentage with no scaling and no thousands separator.

    The counterpart to ``format_number`` for values that are already in their
    display unit — margins, ROE, per-share figures. Exists so call sites stop
    writing ``f"{val:.2f}" if val is not None and val == val else "—"``, which
    raises on ``pd.NA``.
    """
    if is_missing(value):
        return dash
    try:
        num = float(value)
    except (TypeError, ValueError):
        return dash
    if num != num:
        return dash
    return f"{num:.{decimals}f}"


def format_text(value, dash: str = DASH) -> str:
    """Stringify a text cell, mapping missing to a dash instead of ``<NA>``.

    ``str(pd.NA)`` is the literal ``"<NA>"``, which reads as data. Columns with
    no fuyao source (``fullname``, ``area``, ``list_date``) go through here so the
    absence is legible.
    """
    if is_missing(value):
        return dash
    text = str(value)
    return text if text.strip() else dash


def format_table(headers: List[str], rows: List[List[str]],
                 alignments: Optional[List[str]] = None) -> str:
    """Generate a markdown table string.

    Args:
        headers: Column header strings.
        rows: List of rows, each a list of cell strings.
        alignments: Per-column alignment ('l', 'r', 'c'). Defaults to left.

    Returns:
        Markdown table string.
    """
    if not headers:
        return ""

    n_cols = len(headers)
    if alignments is None:
        alignments = ["l"] * n_cols

    # Build separator row
    sep_parts = []
    for a in alignments:
        if a == "r":
            sep_parts.append("---:")
        elif a == "c":
            sep_parts.append(":---:")
        else:
            sep_parts.append("---")

    lines = []
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| " + " | ".join(sep_parts) + " |")
    for row in rows:
        # Pad row to match header length
        padded = list(row) + [""] * (n_cols - len(row))
        # Last line of defence: a caller that forgets ``format_text`` would
        # otherwise print the literal "<NA>" into the data pack.
        lines.append("| " + " | ".join(
            DASH if is_missing(c) else str(c) for c in padded[:n_cols]) + " |")

    return "\n".join(lines)


def format_header(level: int, text: str) -> str:
    """Generate a markdown header.

    Args:
        level: Header level (1-6).
        text: Header text.

    Returns:
        Markdown header string, e.g., '## Section Title'.
    """
    level = max(1, min(6, level))
    return "#" * level + " " + text
