"""
Builds data/db/nola_tax.duckdb. Run from anywhere: `python scripts/build_duckdb.py`.

The data is not kept in git. It is downloaded from a GitHub release, checked
against RELEASE_SHA256 and unpacked to data/db/nola_tax.sqlite. To publish new
data, upload the .xz to a new release and update RELEASE_TAG and RELEASE_SHA256.

A nola_tax.sqlite you built yourself with the pipeline (with no downloaded .xz
beside it) is used as it is.

The first run downloads DuckDB's `sqlite` and `spatial` extensions.
"""
import hashlib
import lzma
import shutil
import urllib.request
from pathlib import Path

import duckdb

DB_DIR = Path(__file__).resolve().parent.parent / "data" / "db"
SRC = DB_DIR / "nola_tax.sqlite"
DST = DB_DIR / "nola_tax.duckdb"
ARCHIVE = DB_DIR / "nola_tax.sqlite.xz"

RELEASE_TAG = "data-2026-12-26"
RELEASE_SHA256 = "134f2324916ae8d8866e2a157e62d12a446d0e2e4caa90e3092ec2c6308e54a2"
RELEASE_URL = (
    "https://github.com/bhelx/nola-tax-assessment-data/releases/download/"
    f"{RELEASE_TAG}/nola_tax.sqlite.xz"
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_data() -> None:
    """Makes sure SRC exists and isn't left over from an older release."""
    current = ARCHIVE.exists() and sha256(ARCHIVE) == RELEASE_SHA256
    if SRC.exists() and (current or not ARCHIVE.exists()):
        return
    DB_DIR.mkdir(parents=True, exist_ok=True)
    if not current:
        print(f"downloading {RELEASE_URL} ...")
        part = DB_DIR / "nola_tax.sqlite.xz.part"
        urllib.request.urlretrieve(RELEASE_URL, part)
        if sha256(part) != RELEASE_SHA256:
            part.unlink()
            raise SystemExit("downloaded file does not match RELEASE_SHA256")
        part.replace(ARCHIVE)
    print(f"unpacking {ARCHIVE.name} ...")
    part = DB_DIR / "nola_tax.sqlite.part"
    with lzma.open(ARCHIVE) as src, open(part, "wb") as dst:
        shutil.copyfileobj(src, dst)
    part.replace(SRC)


def main() -> None:
    fetch_data()

    tmp = DST.with_suffix(".duckdb.part")
    tmp.unlink(missing_ok=True)
    con = duckdb.connect(str(tmp))
    con.execute("INSTALL sqlite; LOAD sqlite; INSTALL spatial; LOAD spatial")
    src = str(SRC).replace("'", "''")
    con.execute(f"ATTACH '{src}' AS src (TYPE sqlite, READ_ONLY)")
    con.execute("CREATE TABLE properties AS SELECT * FROM src.properties")
    # Plain columns come from the SQLite scanner; geometry comes through GDAL,
    # which understands SpatiaLite's binary format.
    for table, key in [("parcels", "parcel_id"), ("neighborhoods", "id"), ("zoning_districts", "id")]:
        skip = "geom, centroid" if table == "parcels" else "geom"
        con.execute(
            f"CREATE TABLE {table} AS SELECT t.* EXCLUDE ({skip}), g.geom "
            f"FROM src.{table} t LEFT JOIN ST_Read('{src}', layer='{table}') g USING ({key})"
        )
    # Added by ingest.str_permits, so older releases don't have them.
    present = {r[0] for r in con.execute("SELECT name FROM sqlite_scan(?, 'sqlite_master')", [str(SRC)]).fetchall()}
    for table in ("str_permits", "str_parcels"):
        if table in present:
            con.execute(f"CREATE TABLE {table} AS SELECT * FROM src.{table}")
    con.close()
    tmp.replace(DST)
    print(f"wrote {DST}")


if __name__ == "__main__":
    main()
