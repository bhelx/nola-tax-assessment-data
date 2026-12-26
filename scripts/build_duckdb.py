"""
Builds data/db/nola_tax.duckdb from the SQLite database (unpacking the .xz
first if needed). Run from anywhere: `python scripts/build_duckdb.py`.

The first run downloads DuckDB's `sqlite` and `spatial` extensions.
"""
import lzma
import shutil
from pathlib import Path

import duckdb

DB_DIR = Path(__file__).resolve().parent.parent / "data" / "db"
SRC = DB_DIR / "nola_tax.sqlite"
DST = DB_DIR / "nola_tax.duckdb"


def main() -> None:
    if not SRC.exists():
        print(f"unpacking {SRC.name}.xz ...")
        part = SRC.with_suffix(".sqlite.part")
        with lzma.open(f"{SRC}.xz") as src, open(part, "wb") as dst:
            shutil.copyfileobj(src, dst)
        part.replace(SRC)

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
    con.close()
    tmp.replace(DST)
    print(f"wrote {DST}")


if __name__ == "__main__":
    main()
