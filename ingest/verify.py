"""Checks parsed records against the totals printed at the end of each roll."""
from __future__ import annotations

from collections import Counter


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


# Rolls the city published with every bill listed twice. Their printed Grand
# Total is doubled as well, so reconcile() must run before the copy is removed.
DOUBLED_ROLLS = {"2020-TAXROLL-39WDIST-394.pdf"}


def drop_second_copy(district_file: str, records: list) -> list:
    """For a known doubled roll, keeps half of each set of identical bills, in
    the original order. Other files are returned unchanged."""
    if district_file not in DOUBLED_ROLLS:
        return records

    def key(r):
        return (r.mun_dist, r.asst_dist, r.book, r.key_no, r.line_no, r.parcel_id,
                r.land_value, r.improvement_value, r.gross_assessment,
                r.homestead_exemption_amount, r.total_tax, r.net_tax)

    keep = {k: (n + 1) // 2 for k, n in Counter(map(key, records)).items()}
    out = []
    for r in records:
        if keep[key(r)]:
            keep[key(r)] -= 1
            out.append(r)
    return out
