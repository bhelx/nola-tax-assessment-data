"""
Loads short-term rental (STR) permit applications from data.nola.gov and links
them to parcels.

    python -m ingest.str_permits [--db data/db/nola_tax.sqlite]

Writes two tables, replacing them on every run:

  str_permits  one row per permit application, with `parcel_id` and `match_method`
  str_parcels  one row per parcel that has any application

Neither needs SpatiaLite to write. Parcel polygons are read with DuckDB's
spatial extension.

The city's dataset also has operator phone numbers and email addresses. They
are deliberately not stored, and are removed from the name fields where an
applicant typed them there.
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import sqlite3
from collections import defaultdict

import duckdb
import requests

from .open_data import USER_AGENT, _paged_get

log = logging.getLogger(__name__)

STR_DATASET = "en36-xvxg"  # "Short-Term Rental Permit Applications"

SUFFIXES = {
    "STREET": "ST", "ST": "ST", "AVENUE": "AV", "AVE": "AV", "AV": "AV",
    "BOULEVARD": "BL", "BLVD": "BL", "BL": "BL", "DRIVE": "DR", "DR": "DR",
    "ROAD": "RD", "RD": "RD", "PLACE": "PL", "PL": "PL", "COURT": "CT", "CT": "CT",
    "LANE": "LN", "LN": "LN", "HIGHWAY": "HW", "HWY": "HW", "PARKWAY": "PW",
    "PKWY": "PW", "PRKWY": "PW", "CIRCLE": "CR", "CIR": "CR", "WAY": "WY",
}
# The parcel data's abbreviations.
WORDS = {
    "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "SAINT": "ST",
    "GENERAL": "GEN", "GOVERNOR": "GOV", "FIRST": "1ST", "SECOND": "2ND", "THIRD": "3RD",
    "FOURTH": "4TH", "FIFTH": "5TH", "SIXTH": "6TH", "SEVENTH": "7TH", "EIGHTH": "8TH",
    "NINTH": "9TH",
}
UNIT_WORDS = {"UNIT", "APT", "APARTMENT", "STE", "SUITE", "#"}

COLUMNS = (
    "reference_code", "license_number", "license_type", "residential_subtype",
    "current_status", "expired", "application_date", "issue_date", "expiration_date",
    "bedroom_limit", "guest_occupancy_limit", "license_holder_name", "operator_name",
    "operator_permit_number", "address", "link", "lat", "lng", "is_active",
    "parcel_id", "match_method", "fetched_on",
)


# Applicants sometimes type contact details into the name or permit number fields.
EMAIL = re.compile(r"[\w.+-]+\s*@\s*[\w-]+(\.[\w-]+)*")
PHONE = re.compile(r"(\+?1[-. ]?)?(\(\d{3}\)|(?<!\d)\d{3})[-. ]*\d{3}[-. ]*\d{4}(?!\d)")


def scrub(text: str | None) -> str | None:
    """Removes email addresses and phone numbers. None if nothing else is left."""
    if text is None:
        return None
    cleaned = PHONE.sub("", EMAIL.sub("", text))
    if cleaned == text:
        return text
    cleaned = " ".join(cleaned.split()).strip(" ,;:/|-()")
    return cleaned or None


def parse_address(address: str):
    """'2000 N Burgundy St Unit 301' -> ('2000', 'NBURGUNDYST', '301').
    Returns None if there is no house number or street."""
    text = address.upper().replace("#", " # ")
    tokens = re.sub(r"[^A-Z0-9#\- ]", " ", text).split()
    if not tokens or not (m := re.match(r"\d+", tokens[0])):
        return None
    house, rest = m.group(), tokens[1:]
    # The suffix is the last suffix word, so that "St Charles Ave" keeps its "St".
    ends = [i for i, t in enumerate(rest) if t in SUFFIXES and i > 0]
    if ends:
        i = ends[-1]
        street, suffix, tail = rest[:i], SUFFIXES[rest[i]], rest[i + 1:]
    else:
        cut = next((i for i, t in enumerate(rest) if t in UNIT_WORDS), len(rest))
        street, suffix, tail = rest[:cut], "", rest[cut:]
    street = "".join(WORDS.get(t, t) for t in street).replace("-", "")
    street = street.replace("MARTINLUTHERKING", "MARTINLKING")
    if not street:
        return None
    unit = "".join(t for t in tail if t not in UNIT_WORDS).replace("-", "")
    return house, street + suffix, unit


def match(address: str, inside: list[str], parcel_ids: set[str]):
    """Returns (parcel_id, match_method). `inside` lists the parcels whose
    polygon contains the permit's map point."""
    parsed = parse_address(address)
    if parsed:
        house, street, unit = parsed
        base = f"{house}-{street}"
        if unit and base + unit in parcel_ids:
            return base + unit, "address_unit"
        if base in parcel_ids:
            return base, "address"
        # Spelled differently (or no such unit): trust the map point, but only
        # if the parcel there has the same house number.
        same_house = [p for p in inside if p.split("-")[0] == house]
        if len(same_house) == 1:
            return same_house[0], "location_house_number"
        # A double is one parcel with two house numbers (2423-25), filed under one.
        if len(inside) == 1:
            number, _, name = inside[0].partition("-")
            if number.isdigit() and abs(int(number) - int(house)) <= 8 and name.startswith(street):
                return inside[0], "location_neighbor_number"
    if len(inside) == 1:
        return inside[0], "location_only"
    return None, None


def fetch(session: requests.Session | None = None) -> list[dict]:
    session = session or requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    today = dt.date.today().isoformat()
    rows = []
    for r in _paged_get(STR_DATASET, session):
        if "STR" not in r.get("license_type", "") and "Short Term" not in r.get("license_type", ""):
            continue  # a couple of unrelated permits are filed in this dataset
        loc = r.get("location") or {}
        row = {c: r.get(c) for c in COLUMNS}
        row.update(
            operator_name=r.get("contact_name"),
            bedroom_limit=_int(r.get("bedroom_limit")),
            guest_occupancy_limit=_int(r.get("guest_occupancy_limit")),
            lat=_float(loc.get("latitude")),
            lng=_float(loc.get("longitude")),
            is_active=int(r.get("current_status") == "Issued" and r.get("expired") == "No"),
            fetched_on=today,
        )
        for c in ("license_holder_name", "operator_name", "operator_permit_number", "address"):
            row[c] = scrub(row[c])
        rows.append(row)
    return rows


def _int(v):
    return None if v in (None, "") else int(float(v))


def _float(v):
    return None if v in (None, "") else float(v)


def parcels_containing(db_path: str, rows: list[dict]) -> dict[str, list[str]]:
    """reference_code -> parcel_ids whose polygon contains the permit's point."""
    con = duckdb.connect()
    con.execute("INSTALL spatial; LOAD spatial")
    con.execute("CREATE TABLE pts (ref VARCHAR, lng DOUBLE, lat DOUBLE)")
    con.executemany(
        "INSERT INTO pts VALUES (?, ?, ?)",
        [(r["reference_code"], r["lng"], r["lat"]) for r in rows if r["lat"] is not None],
    )
    src = str(db_path).replace("'", "''")
    found = defaultdict(list)
    for ref, parcel_id in con.execute(
        "SELECT pts.ref, g.parcel_id FROM pts "
        f"JOIN ST_Read('{src}', layer='parcels') g "
        "ON ST_Contains(g.geom, ST_Point(pts.lng, pts.lat)) ORDER BY 1, 2"
    ).fetchall():
        found[ref].append(parcel_id)
    con.close()
    return found


def load(conn: sqlite3.Connection, rows: list[dict], inside: dict[str, list[str]]) -> None:
    parcel_ids = {p for (p,) in conn.execute(
        "SELECT parcel_id FROM parcels UNION SELECT parcel_id FROM properties")}
    for r in rows:
        r["parcel_id"], r["match_method"] = match(
            r["address"] or "", inside.get(r["reference_code"], []), parcel_ids)

    types = {"lat": "REAL", "lng": "REAL", "bedroom_limit": "INTEGER",
             "guest_occupancy_limit": "INTEGER", "is_active": "INTEGER"}
    conn.commit()  # so that BEGIN starts clean; DDL needs it to be atomic
    with conn:
        conn.execute("BEGIN")
        conn.execute("DROP TABLE IF EXISTS str_permits")
        conn.execute("DROP TABLE IF EXISTS str_parcels")
        conn.execute("CREATE TABLE str_permits (%s)" % ", ".join(
            f"{c} {types.get(c, 'TEXT')}{' PRIMARY KEY' if c == 'reference_code' else ''}"
            for c in COLUMNS))
        conn.executemany(
            f"INSERT INTO str_permits VALUES ({', '.join('?' * len(COLUMNS))})",
            [tuple(r[c] for c in COLUMNS) for r in rows])
        conn.execute("CREATE INDEX idx_str_permits_parcel ON str_permits(parcel_id)")
        conn.execute(
            """
            CREATE TABLE str_parcels (
                parcel_id TEXT PRIMARY KEY, applications INTEGER, active_permits INTEGER,
                has_active_str INTEGER, ever_issued INTEGER, active_types TEXT,
                latest_expiration TEXT)
            """)
        conn.execute(
            """
            INSERT INTO str_parcels
            SELECT parcel_id,
                   COUNT(*),
                   SUM(is_active),
                   MAX(is_active),
                   MAX(issue_date IS NOT NULL),
                   GROUP_CONCAT(DISTINCT CASE WHEN is_active = 1 THEN license_type END),
                   MAX(expiration_date)
            FROM str_permits
            WHERE parcel_id IS NOT NULL
            GROUP BY parcel_id
            """)


def run(db_path: str) -> None:
    log.info("fetching short-term rental permits from data.nola.gov ...")
    rows = fetch()
    if not rows:
        raise RuntimeError("the STR dataset came back empty; leaving the existing tables alone")
    log.info("fetched %d applications, matching to parcels ...", len(rows))
    inside = parcels_containing(db_path, rows)
    conn = sqlite3.connect(db_path)
    load(conn, rows, inside)
    conn.close()
    log.info("matched %d of %d", sum(r["parcel_id"] is not None for r in rows), len(rows))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="data/db/nola_tax.sqlite")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run(args.db)


if __name__ == "__main__":
    main()
