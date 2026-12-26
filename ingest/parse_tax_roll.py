"""
Parses Orleans Parish "Real Estate Assessment Roll" PDFs (as published at
nola.gov/tax-rolls/) into structured property records.

These are COBOL-report-style tables with wrapped multi-line fields (owner
name / mailing address / legal description all share one text column,
distinguished only by content and order). We work at the *character* level
(not pdfplumber's word tokens) because the parcel-id column and the
name/address/legal column sit close enough together that pdfplumber's
word-join heuristic sometimes merges text across the boundary.

Column boundaries are read from each page's vertical ruling lines. They must
not be hardcoded: the 2020 rolls use a different layout from 2021 onwards.

A record often continues onto the next page, so parsing is stateful across a
whole document (see RollParser). Some names and addresses are blacked out by the city. There is no text under
those boxes; the affected owner_name is stored as "[REDACTED]".

Every roll ends with a "Grand Total" line, which is used to check that nothing was lost or double counted.
"""
from __future__ import annotations

import logging
import re
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import pdfplumber

log = logging.getLogger(__name__)

# Text columns, left to right, as delimited by the table's vertical rules.
COLUMNS = (
    "mun_dist", "asst_dist", "book", "key_no", "line_no", "parcel_id", "info",
    "land_value", "improvement_value", "gross_assessment", "homestead_exemption_amount",
    "total_tax", "homestead_tax_amount", "net_tax", "fees",
)
NUMERIC_COLUMNS = COLUMNS[7:]

NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d{1,2})?")

HEADER_BOTTOM = 178  # column headings end here; data rows start around y=185
LINE_CLUSTER_TOL = 3.0
WORD_GAP_THRESHOLD = 2.0  # x-gap between chars beyond which we insert a space

ADDR_START_RE = re.compile(r"^(\d|#\s*\d|P\.?\s*O\b\.?|C/O)", re.IGNORECASE)
ZIP_RE = re.compile(r"\b\d{5}(-\d{4})?\b")
REDACTED = "[REDACTED]"
STATE_ZIP_RE = re.compile(r"\b[A-Z]{2} \d{5}(-\d{0,4})?")
TOTALS_RE = re.compile(r"^\s*(Totals by|Grand Total)")


@dataclass
class TaxRollRecord:
    tax_year: int
    district_file: str
    source_page: int
    mun_dist: str
    asst_dist: str
    book: str
    key_no: str
    line_no: str
    parcel_id: str
    owner_name: str
    mailing_address: str
    legal_description: str
    land_value: int | None
    improvement_value: int | None
    gross_assessment: int | None
    homestead_exemption_amount: int | None
    total_tax: float | None
    homestead_tax_amount: float | None
    net_tax: float | None
    fees: int | None


def _group_lines(chars, tol: float = LINE_CLUSTER_TOL):
    """Clusters characters into visual rows by 'top', tolerant of the
    sub-point jitter pdfplumber reports for glyphs on the same printed line."""
    cs_sorted = sorted(chars, key=lambda c: c["top"])
    lines, cur, cur_tops = [], [], []
    for c in cs_sorted:
        if cur and abs(c["top"] - (sum(cur_tops) / len(cur_tops))) > tol:
            lines.append((sum(cur_tops) / len(cur_tops), sorted(cur, key=lambda x: x["x0"])))
            cur, cur_tops = [], []
        cur.append(c)
        cur_tops.append(c["top"])
    if cur:
        lines.append((sum(cur_tops) / len(cur_tops), sorted(cur, key=lambda x: x["x0"])))
    lines.sort(key=lambda l: l[0])
    return lines


def _zone_text(chars_sorted_by_x0, x_min: float, x_max: float, gap: float = WORD_GAP_THRESHOLD) -> str:
    """Reconstructs text for one column zone from characters, inserting a
    space wherever the horizontal gap between consecutive glyphs exceeds
    `gap` (i.e. an actual inter-word space, not just letter kerning)."""
    zone = [c for c in chars_sorted_by_x0 if x_min <= c["x0"] < x_max]
    if not zone:
        return ""
    out = [zone[0]["text"]]
    prev_x1 = zone[0]["x1"]
    for c in zone[1:]:
        if c["x0"] - prev_x1 > gap and out[-1] != " ":
            out.append(" ")
        out.append(c["text"])
        prev_x1 = c["x1"]
    return "".join(out).strip()


def column_edges(page) -> list[float]:
    """Returns the x positions of the table's vertical rules, left to right:
    len(COLUMNS) + 1 boundaries."""
    xs: list[float] = []
    # Only rules that reach into the column headings count: redaction boxes in
    # the body also have vertical edges.
    for x in sorted(
        e["x0"] for e in page.edges if e["orientation"] == "v" and e["top"] < HEADER_BOTTOM - 3
    ):
        if 5 < x < page.width - 1 and (not xs or x - xs[-1] > 2):
            xs.append(x)
    if len(xs) != len(COLUMNS) + 1:
        raise ValueError(f"expected {len(COLUMNS) + 1} column rules, found {len(xs)}: {xs}")
    return xs


def split_columns(chars_sorted_by_x0, edges: list[float]) -> dict[str, str]:
    """Splits one printed line into its column texts, assigning each glyph by
    its horizontal midpoint."""
    buckets: list[list] = [[] for _ in COLUMNS]
    for c in chars_sorted_by_x0:
        i = bisect_right(edges, (c["x0"] + c["x1"]) / 2) - 1
        i = min(max(i, 0), len(COLUMNS) - 1)
        buckets[i].append(c)
    return {name: _zone_text(b, float("-inf"), float("inf")) for name, b in zip(COLUMNS, buckets)}


def _number(s: str) -> str:
    """First number in a cell. A "Special District" annotation is sometimes
    printed in or against the FEES cell, so surrounding text is ignored."""
    m = NUM_RE.search(s)
    return m.group().replace(",", "") if m else ""


def _to_int(s: str) -> int | None:
    n = _number(s)
    return int(float(n)) if n else None


def _to_float(s: str) -> float | None:
    n = _number(s)
    return float(n) if n else None


class RollParser:
    """Accumulates records line by line. One instance per document, because a
    record can start on one page and finish on the next."""

    def __init__(self, tax_year: int, district_file: str):
        self.tax_year = tax_year
        self.district_file = district_file
        self.grand_total: dict[str, float | None] | None = None
        self._cur: dict | None = None
        self._stage = "name"

    def flush(self) -> Iterator[TaxRollRecord]:
        raw, self._cur = self._cur, None
        if raw is None:
            return
        cells = raw["cells"]
        values = {
            name: (_to_float if "tax" in name else _to_int)(cells[name]) for name in NUMERIC_COLUMNS
        }
        # A value too wide for its column is printed as asterisks. Land and
        # improvements can be recovered from the gross assessment.
        for name, other in (("land_value", "improvement_value"), ("improvement_value", "land_value")):
            if "*" in cells[name] and None not in (values["gross_assessment"], values[other]):
                values[name] = values["gross_assessment"] - values[other]
        yield TaxRollRecord(
            tax_year=self.tax_year,
            district_file=self.district_file,
            source_page=raw["page"],
            mun_dist=cells["mun_dist"],
            asst_dist=cells["asst_dist"],
            book=cells["book"],
            key_no=cells["key_no"],
            line_no=cells["line_no"],
            parcel_id=raw["parcel_id"],
            owner_name=" ".join(raw["name_parts"]).strip(),
            mailing_address=" ".join(raw["address_parts"]).strip(),
            legal_description=" ".join(raw["legal_parts"]).strip(),
            **values,
        )

    def feed(self, chars_sorted_by_x0, edges: list[float], page_no: int) -> Iterator[TaxRollRecord]:
        """Consumes one printed line, yielding the previous record when this
        line ends it."""
        text = _zone_text(chars_sorted_by_x0, float("-inf"), float("inf"))
        if TOTALS_RE.match(text):
            yield from self.flush()
            if text.lstrip().startswith("Grand Total"):
                self.grand_total = parse_grand_total(text)
            return

        cells = split_columns(chars_sorted_by_x0, edges)
        # Only the first line of a record has a key number and amounts. Any one
        # amount may be blank, and continuation lines can repeat the district
        # and book numbers.
        if cells["key_no"] and any(NUM_RE.search(cells[c]) for c in NUMERIC_COLUMNS[:-1]):
            yield from self.flush()
            self._cur = {
                "cells": cells,
                "page": page_no,
                "parcel_id": cells["parcel_id"],
                "name_parts": [cells["info"]] if cells["info"] else [],
                "address_parts": [],
                "legal_parts": [],
            }
            self._stage = "name"
            return

        cur = self._cur
        if cur is None:
            return
        cur["parcel_id"] += cells["parcel_id"]

        line = cells["info"]
        if not line:
            return
        if self._stage == "redacted":
            # Whatever is still visible is either the rest of the address or
            # the legal description.
            if ADDR_START_RE.match(line) or STATE_ZIP_RE.search(line):
                self._stage = "address"
            else:
                self._stage = "legal"
        if self._stage == "name":
            if ADDR_START_RE.match(line):
                self._stage = "address"
                cur["address_parts"].append(line)
                if STATE_ZIP_RE.search(line):
                    self._stage = "legal"
            elif STATE_ZIP_RE.search(line) and len(cur["name_parts"]) > 1:
                # An address whose street line doesn't look like one (e.g.
                # "ONE CANAL PLACE"): that line was taken for part of the name.
                cur["address_parts"] += [cur["name_parts"].pop(), line]
                self._stage = "legal"
            else:
                cur["name_parts"].append(line)
        elif self._stage == "address":
            cur["address_parts"].append(line)
            if ZIP_RE.search(line):
                self._stage = "legal"
        else:
            # "70115-" at the end of one line, "0000" on the next.
            plus4 = re.match(r"(\d{4})(?!\S)\s*(.*)", line)
            if not cur["legal_parts"] and plus4 and cur["address_parts"][-1:] and re.search(
                r"\d{5}-$", cur["address_parts"][-1]
            ):
                cur["address_parts"][-1] += plus4[1]
                line = plus4[2]
            if line:
                cur["legal_parts"].append(line)

    def redaction(self) -> None:
        """Notes a blacked-out line in the name/address/legal column."""
        cur = self._cur
        if cur is None or self._stage == "legal":
            return
        if not cur["name_parts"]:
            cur["name_parts"].append(REDACTED)
        self._stage = "redacted"

    def parse_page(self, page, page_no: int) -> Iterator[TaxRollRecord]:
        lines = []
        for top, cs in _group_lines([c for c in page.chars if c["text"].strip()]):
            text = _zone_text(cs, float("-inf"), float("inf"))
            # The Grand Total can sit alone on the last page, above where data
            # rows normally start.
            if top >= HEADER_BOTTOM or TOTALS_RE.match(text):
                lines.append((top, cs, bool(TOTALS_RE.match(text))))
        if not lines:
            return
        # A page holding only totals has no table rules to read.
        edges = [] if all(is_total for *_, is_total in lines) else column_edges(page)
        info = COLUMNS.index("info")
        boxes = [] if not edges else [
            r for r in page.rects
            if r["fill"] and r["non_stroking_color"] in (0, (0,), (0, 0, 0))
            and r["width"] > 10 and 5 < r["height"] < 20 and r["top"] >= HEADER_BOTTOM
            and edges[info] - 2 <= r["x0"] < edges[info + 1]
        ]
        # A box shares its baseline with the record's first line when the name is
        # blacked out, so order it just after any text at the same height.
        events = [(top, cs) for top, cs, _ in lines] + [(r["top"] + 2, None) for r in boxes]
        for _top, cs in sorted(events, key=lambda e: e[0]):
            if cs is None:
                self.redaction()
            else:
                yield from self.feed(cs, edges, page_no)


def parse_grand_total(text: str) -> dict[str, float | None]:
    """Parses the closing "Grand Total:" line. A total too wide for its column
    is printed as asterisks, and is returned as None.

    Some rolls leave a column off this line entirely. Then amounts are told
    apart by format: assessments are whole numbers, taxes have cents."""
    tokens = [t for t in text.split(":", 1)[1].split() if "*" in t or NUM_RE.fullmatch(t)]
    if tokens and tokens[-1] == "0":  # the FEES total
        tokens.pop()
    columns = NUMERIC_COLUMNS[:-1]
    if len(tokens) < len(columns) and not any("*" in t for t in tokens):
        whole = [t for t in tokens if "." not in t]
        cents = [t for t in tokens if "." in t]
        pairs = [*zip(columns[:4], whole), *zip(columns[4:], cents)]
    else:
        pairs = zip(columns, tokens)
    return {name: None if "*" in token else _to_float(token) for name, token in pairs}


def has_extractable_text(path: Path, sample_pages: int = 6, min_chars: int = 200) -> bool:
    """Some older tax roll years are scanned images with a corrupted/empty
    text layer (glyphs present in `page.chars` but with blank `text` and
    font 'unknown') - unusable without OCR. A single page can carry a
    handful of stray non-blank characters (scan noise, a stamp) even in an
    otherwise all-image file, so this samples several pages spread across
    the document and requires a real amount of text on at least one -
    cheap relative to committing to a full (very slow, thousands of pages)
    parse attempt that would yield nothing."""
    with pdfplumber.open(path) as pdf:
        n = len(pdf.pages)
        step = max(1, n // sample_pages)
        for i in range(0, n, step):
            nonblank = sum(1 for c in pdf.pages[i].chars if c["text"].strip())
            if nonblank >= min_chars:
                return True
    return False


def parse_pdf(path: Path, parser: RollParser) -> Iterator[TaxRollRecord]:
    """Yields every record in the document. Afterwards `parser.grand_total`
    holds the printed totals, if the document has them."""
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            yield from parser.parse_page(page, i + 1)
            page.close()  # otherwise memory grows with every page
    yield from parser.flush()


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("pdf", type=Path)
    cli.add_argument("--year", type=int, required=True)
    cli.add_argument("--limit", type=int, default=5)
    args = cli.parse_args()

    for n, rec in enumerate(parse_pdf(args.pdf, RollParser(args.year, args.pdf.name))):
        print(rec)
        if n + 1 >= args.limit:
            break
