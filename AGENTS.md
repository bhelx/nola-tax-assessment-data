# AGENTS.md

New Orleans property tax assessment data, parsed from the city's tax roll PDFs
(nola.gov/tax-rolls/) and joined to parcel, neighborhood and zoning geometry
from data.nola.gov.

## Querying the data (use DuckDB)

    pip install -r requirements.txt
    python scripts/build_duckdb.py        # writes data/db/nola_tax.duckdb

    python -c "import duckdb; duckdb.connect('data/db/nola_tax.duckdb', read_only=True).sql('SHOW TABLES').show()"

DuckDB is far faster than SQLite for the aggregations this data is used for.
Run `LOAD spatial` before using the `geom` columns. The SQLite database is the
source of truth. It is published as a GitHub release asset, which the script
downloads. Never commit database files.

## Tables

| table | one row per | notes |
|---|---|---|
| `properties` | tax bill per `tax_year` | owner, address, legal description, values, taxes |
| `parcels` | `parcel_id` | `lat`, `lng`, `neighborhood`, `zone_class`, `zone_desc`, `geom` |
| `neighborhoods` | neighborhood | `name`, `geom` |
| `zoning_districts` | zoning polygon | `zone_class`, `zone_desc`, `geom` |

| `str_permits` | short-term rental permit application | `current_status`, `license_type`, `is_active`, `parcel_id`, `match_method` |
| `str_parcels` | parcel with any application | `has_active_str`, `active_permits`, `ever_issued` |

The `str_*` tables are a snapshot of data.nola.gov dataset `en36-xvxg`
(`fetched_on`). Refresh with `python -m ingest.str_permits`, then rebuild DuckDB.

- Join `properties` to `parcels` on `parcel_id` (house number + street, e.g.
  `636-RACEST`). It is not a stable official identifier.
- A tax bill number is `mun_dist`, `asst_dist`, `book`, `key_no`, `line_no`.
- `net_tax` = `total_tax` - `homestead_tax_amount`.

## Things that will mislead you

- Inner joins to `parcels` silently drop unmatched bills. Report how many.
- A permit is an application, not proof of a rental. Use `is_active = 1` for
  current permits; expired, denied and pending ones are in the table too.
  Unpermitted rentals aren't in it at all.
- STR `parcel_id` is matched from the address, then the map point. Check
  `match_method`; `location_only` is the weakest. A parcel can hold several
  units, so a permit isn't necessarily for every bill on it.
- Several bills can share one `parcel_id` (condos, split lots), so count bills
  and parcels separately.
- `owner_name = '[REDACTED]'` means the city blacked the name out. Don't try to
  recover it from other years.
- `fees` is empty (NULL) on many rows, including all but one row of 2020.
- The data covers 2020-2025. Earlier rolls are scanned images.
- The data contains names and home addresses of private people. It is public
  record, but don't compile profiles of individuals.

## Working on the code

- `ingest/pipeline.py` runs everything; `ingest/parse_tax_roll.py` is the PDF
  parser; `ingest/db.py` needs the SpatiaLite extension (`mod_spatialite`).
- Tests: `pip install pytest && python -m pytest` (synthetic input, no PDFs).
- The layout differs between years. Column positions are read from the page
  rules; don't hardcode them.
- After any parser change, re-parse and check that the pipeline logs no
  reconciliation warnings: every roll prints a Grand Total to compare against.
- To publish new data: compress with `xz`, upload it to a new `data-YYYY-MM-DD`
  release, and update `RELEASE_TAG` and `RELEASE_SHA256` in
  `scripts/build_duckdb.py`.
