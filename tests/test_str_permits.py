import sqlite3

from ingest.str_permits import COLUMNS, load, match, parse_address, scrub


def test_parse_address():
    assert parse_address("2000 Burgundy St Unit 301") == ("2000", "BURGUNDYST", "301")
    assert parse_address("301 St Charles Ave Apt 206") == ("301", "STCHARLESAV", "206")
    assert parse_address("641 S Salcedo St.") == ("641", "SSALCEDOST", "")
    assert parse_address("4117 Saint Peter St") == ("4117", "STPETERST", "")
    assert parse_address("1808 Hastings Pl A") == ("1808", "HASTINGSPL", "A")
    assert parse_address("Canal St") is None


def test_match_order():
    ids = {"1-AST", "1-ASTB", "1-BST"}
    assert match("1 A St B", [], ids) == ("1-ASTB", "address_unit")
    assert match("1 A St C", [], ids) == ("1-AST", "address")
    assert match("1 Bee St", ["1-BST", "3-BST"], ids) == ("1-BST", "location_house_number")
    assert match("2425 B St", ["2423-BST"], ids) == ("2423-BST", "location_neighbor_number")
    assert parse_address("1737 Third St") == ("1737", "3RDST", "")
    assert match("5 Z St", ["1-BST"], ids) == ("1-BST", "location_only")
    assert match("5 Z St", ["1-AST", "1-BST"], ids) == (None, None)


def test_str_parcels_column_types():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE parcels (parcel_id TEXT)")
    conn.execute("CREATE TABLE properties (parcel_id TEXT)")
    conn.execute("INSERT INTO parcels VALUES ('1-AST')")
    row = dict.fromkeys(COLUMNS)
    row.update(reference_code="X", address="1 A St", is_active=1)
    load(conn, [row], {})
    assert conn.execute(
        "SELECT typeof(active_permits), has_active_str FROM str_parcels").fetchone() == ("integer", 1)


def test_scrub_contact_details():
    assert scrub("Jane Doe jane.doe@example.com") == "Jane Doe"
    assert scrub("504-555-0100") is None
    assert scrub("(504) 555.0100") is None
    assert scrub("Jane Doe 5045550100") == "Jane Doe"
    assert scrub("23-OSTR-19687") == "23-OSTR-19687"
    assert scrub("1808 Hastings Pl A") == "1808 Hastings Pl A"
