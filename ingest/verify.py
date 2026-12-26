"""Checks parsed records against the totals printed at the end of each roll."""
from __future__ import annotations


def reconcile(records, grand_total: dict | None, tolerance: float = 1.0) -> list[str]:
    """Returns a description of every column whose parsed sum differs from the
    printed Grand Total. Totals printed as asterisks (too wide) are skipped."""
    if grand_total is None:
        return ["no Grand Total line found - cannot verify this file"]
    problems = []
    for column, printed in grand_total.items():
        if printed is None:
            continue
        parsed = sum(getattr(r, column) or 0 for r in records)
        if abs(parsed - printed) > tolerance:
            problems.append(f"{column}: parsed {parsed:,.2f} but roll says {printed:,.2f}")
    return problems
