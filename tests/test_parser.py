"""Parser tests on synthetic glyphs, so no PDFs are needed."""
import pytest

from ingest import db
from ingest.parse_tax_roll import COLUMNS, RollParser, parse_grand_total
from ingest.verify import drop_second_copy, reconcile

# Real column rules from each published layout.
LAYOUT_2020 = [22, 38, 54, 68, 87, 103, 174, 293, 338, 416, 482, 539, 615, 683, 737, 789]
LAYOUT_2021 = [22, 38, 54, 68, 87, 103, 159, 250, 300, 374, 443, 509, 583, 662, 733, 789]


def chars(edges, **cells):
    """One printed line: each value starts just inside its column."""
    out = []
    for name, text in cells.items():
        x = edges[COLUMNS.index(name)] + 1
        for ch in text:
            if ch == " ":
                x += 5
                continue
            out.append({"text": ch, "x0": x, "x1": x + 3.5})
            x += 3.5
    return sorted(out, key=lambda c: c["x0"])


AMOUNTS = dict(
    land_value="1,230", improvement_value="5,200", gross_assessment="6,430",
    homestead_exemption_amount="6,430", total_tax="1,047.32",
    homestead_tax_amount="963.92", net_tax="83.40",
)
HEAD = dict(mun_dist="6", asst_dist="14", book="1", key_no="204", line_no="15")


@pytest.mark.parametrize("edges", [LAYOUT_2020, LAYOUT_2021])
def test_record_spanning_two_pages(edges):
    parser = RollParser(2020, "roll.pdf")
    lines = [
        (1, chars(edges, **HEAD, parcel_id="920-", info="KELLEY FELTON", **AMOUNTS)),
        (1, chars(edges, parcel_id="LOUISIANAAV", info="919 FOUCHER ST")),
        # next page repeats the district and book numbers
        (2, chars(edges, mun_dist="6", asst_dist="14", book="1", info="NEW ORLEANS LA 70115")),
        (2, chars(edges, info="SQ 163 LOT 6")),
    ]
    out = [r for page, cs in lines for r in parser.feed(cs, edges, page)] + list(parser.flush())

    (rec,) = out
    assert (rec.book, rec.key_no, rec.line_no) == ("1", "204", "15")
    assert rec.parcel_id == "920-LOUISIANAAV"
    assert rec.owner_name == "KELLEY FELTON"
    assert rec.mailing_address == "919 FOUCHER ST NEW ORLEANS LA 70115"
    assert rec.legal_description == "SQ 163 LOT 6"
    assert rec.source_page == 1
    assert (rec.land_value, rec.net_tax, rec.fees) == (1230, 83.40, None)


def test_special_district_note_does_not_leak_into_fees():
    parser = RollParser(2021, "roll.pdf")
    line = chars(LAYOUT_2021, **HEAD, parcel_id="118-", **AMOUNTS, fees="Special Dis")
    list(parser.feed(line, LAYOUT_2021, 1))
    (rec,) = parser.flush()
    assert rec.fees is None and rec.net_tax == 83.40


def test_grand_total_ends_the_last_record_and_reconciles():
    parser = RollParser(2021, "roll.pdf")
    edges = LAYOUT_2021
    list(parser.feed(chars(edges, **HEAD, parcel_id="1-A", **AMOUNTS), edges, 1))
    total = chars(edges, mun_dist="Grand Total: 1,230 5,200 6,430 6,430 1,047.32 963.92 83.40 0")
    records = list(parser.feed(total, edges, 2))

    assert len(records) == 1
    assert reconcile(records, parser.grand_total) == []
    assert len(reconcile(records * 2, parser.grand_total)) == 7


def test_overflowing_totals_are_skipped():
    totals = parse_grand_total("Grand Total: ******** 5 5 17,284,450 1.00 **** 2.00 Sp")
    assert totals["land_value"] is None
    assert totals["homestead_exemption_amount"] == 17284450


def test_blank_and_overflowing_land_values():
    parser = RollParser(2025, "roll.pdf")
    edges = LAYOUT_2021
    blank = dict(AMOUNTS, land_value="")
    wide = dict(AMOUNTS, land_value="*************", gross_assessment="133,696,650",
                improvement_value="171,090")
    lines = [chars(edges, **HEAD, parcel_id="1-A", **blank), chars(edges, **HEAD, parcel_id="1-B", **wide)]
    records = [r for cs in lines for r in parser.feed(cs, edges, 1)] + list(parser.flush())
    assert [r.parcel_id for r in records] == ["1-A", "1-B"]
    assert [r.land_value for r in records] == [None, 133525560]


def test_grand_total_with_a_column_left_off():
    totals = parse_grand_total(
        "Grand Total: 93,615,670 311,766,170 405,381,840 46,835,897.58 6,892,723.86 39,943,173.72"
    )
    assert "homestead_exemption_amount" not in totals
    assert totals["total_tax"] == 46835897.58 and totals["net_tax"] == 39943173.72


@pytest.mark.parametrize("info, name, address, legal", [
    (["A B", "P O BOX 7242", "NEW ORLEANS LA 70115-", "0000 SQ 1"],
     "A B", "P O BOX 7242 NEW ORLEANS LA 70115-0000", "SQ 1"),
    (["X LLC", "#1 CLUBHOUSE DR", "NEW ORLEANS LA 70128", "SQ 2"],
     "X LLC", "#1 CLUBHOUSE DR NEW ORLEANS LA 70128", "SQ 2"),
    (["Y INC", "ONE CANAL PLACE", "NEW ORLEANS LA 70130", "SQ 3"],
     "Y INC", "ONE CANAL PLACE NEW ORLEANS LA 70130", "SQ 3"),
])
def test_name_address_legal_split(info, name, address, legal):
    parser = RollParser(2021, "roll.pdf")
    edges = LAYOUT_2021
    list(parser.feed(chars(edges, **HEAD, parcel_id="1-A", info=info[0], **AMOUNTS), edges, 1))
    for line in info[1:]:
        list(parser.feed(chars(edges, info=line), edges, 1))
    (rec,) = parser.flush()
    assert (rec.owner_name, rec.mailing_address, rec.legal_description) == (name, address, legal)


def test_reloading_a_file_replaces_its_rows():
    parser = RollParser(2021, "roll.pdf")
    list(parser.feed(chars(LAYOUT_2021, **HEAD, parcel_id="1-A", **AMOUNTS), LAYOUT_2021, 1))
    records = list(parser.flush())

    conn = db.sqlite3.connect(":memory:")
    cols = ", ".join(db.PROPERTY_COLUMNS)
    conn.execute(f"CREATE TABLE properties ({cols})")
    for _ in range(2):
        assert db.replace_properties(conn, 2021, "roll.pdf", records) == 1
    assert conn.execute("SELECT count(*) FROM properties").fetchone()[0] == 1


def test_redacted_owner_does_not_take_the_legal_description():
    parser = RollParser(2020, "roll.pdf")
    edges = LAYOUT_2020
    list(parser.feed(chars(edges, **HEAD, parcel_id="2128-", **AMOUNTS), edges, 1))
    parser.redaction()
    list(parser.feed(chars(edges, info="SQ 308 LOT 10"), edges, 1))
    (rec,) = parser.flush()
    assert rec.owner_name == "[REDACTED]"
    assert rec.mailing_address == ""
    assert rec.legal_description == "SQ 308 LOT 10"


class FakePage:
    """Just enough of a pdfplumber page: no table rules, no boxes."""

    def __init__(self, chars):
        self.chars, self.edges, self.rects, self.width = chars, [], [], 792


def test_grand_total_alone_on_the_last_page():
    line = chars(LAYOUT_2021, mun_dist="Grand Total: 1,230 5,200 6,430 6,430 1,047.32 963.92 83.40 0")
    for c in line:
        c["top"] = 90.7
    parser = RollParser(2024, "roll.pdf")
    assert list(parser.parse_page(FakePage(line), 2450)) == []
    assert parser.grand_total["land_value"] == 1230


def test_only_known_doubled_rolls_are_deduplicated():
    parser = RollParser(2020, "roll.pdf")
    edges = LAYOUT_2020
    records = []
    for parcel in ["1-A", "1-B", "1-A", "1-B"]:
        records += parser.feed(chars(edges, **HEAD, parcel_id=parcel, **AMOUNTS), edges, 1)
    records += parser.flush()

    kept = drop_second_copy("2020-TAXROLL-39WDIST-394.pdf", records)
    assert [r.parcel_id for r in kept] == ["1-A", "1-B"]
    assert drop_second_copy("2021-TAXROLL-39WDIST-394.pdf", records) == records
