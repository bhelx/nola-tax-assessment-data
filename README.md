# nola-tax-assessor-scraper

I took a look at reviving [my tax scraper](https://github.com/bhelx/nola-assessor-data) project to see if i could get some new numbers.
But it looks like the vendor has added new restrictions (and a cloudflare WAF) to prevent people
from scraping the data. Which feels insulting considering they still want to charge $50k
for the data, which is public domain.

So I found a workaround for the time being. The city releases all of their tax rolls every year,
but in a very [weird PDF format](https://nola.gov/tax-rolls/). It's quite annoying. Obviously they
need the raw data to generate these PDFs, so why can't they just give us the raw data? It's almost
like they want to make analyzing this data as hard as possible for some reason.

I had seen this before but went around this problem because parsing PDFs is a huge pain. Flash forward
to 2026 and coding agents have gotten quite good at this kind of thing. So this new approach
pulls all the PDFs and parses them into a sqlite file. This sqlite file has a geometries and lat lngs
as well so you can do analysis on it.

The data goes from 2020 to 2025 (the PDFs before 2020 appear to just be images...). Also note that this
has less data. We only have the properties and the tax assessment values. We don't have the sale data, etc,
like we do with the scraper. Maybe more can be amended here from some other data source.

For example, here is a query that can look at the relative change of taxes and group by neighborhood:


```sql
WITH tax_by_neighborhood_year AS (
    SELECT pc.neighborhood,
           p.tax_year,
           SUM(p.net_tax) AS total_net_tax
    FROM properties p
    JOIN parcels pc ON pc.parcel_id = p.parcel_id
    WHERE p.tax_year IN (2024, 2025)
      AND pc.neighborhood IS NOT NULL
      AND p.net_tax IS NOT NULL
    GROUP BY pc.neighborhood, p.tax_year
)
SELECT
    y2024.neighborhood,
    ROUND(y2024.total_net_tax, 2) AS tax_2024,
    ROUND(y2025.total_net_tax, 2) AS tax_2025,
    ROUND(100.0 * (y2025.total_net_tax - y2024.total_net_tax) / y2024.total_net_tax, 2) AS pct_change
FROM tax_by_neighborhood_year y2024
JOIN tax_by_neighborhood_year y2025
  ON y2024.neighborhood = y2025.neighborhood
 AND y2024.tax_year = 2024
 AND y2025.tax_year = 2025
ORDER BY pct_change DESC;
```


Highlights:

- Biggest increases: B. W. Cooper (+17.3%), St. Thomas Dev (+14.9%), Freret (+10.6%), Viavant-Venetian Isles (+3.9%), Hollygrove (+3.7%)
- Biggest decreases: Central Business District (−6.6%), West Lake Forest (−4.6%), Uptown (−2.3%), French Quarter (−2.3%), West Riverside (−2.2%)
- 65 of 72 neighborhoods are within ±3%

## Using the data

We recommend [DuckDB](https://duckdb.org/). On this database the query above took 0.2s
in DuckDB and 26s in SQLite.

```sh
pip install -r requirements.txt
python scripts/build_duckdb.py   # writes data/db/nola_tax.duckdb
```

The script downloads the data (about 50MB) and copies it, geometries included, into a DuckDB file.
The first run downloads DuckDB's `sqlite` and `spatial` extensions. Then query it from
Python, or with the [`duckdb` CLI](https://duckdb.org/docs/installation/):

```sh
duckdb -readonly data/db/nola_tax.duckdb
```

The source of truth is SQLite. It isn't kept in git: each version is published on the
[releases page](https://github.com/bhelx/nola-tax-assessment-data/releases) as
`nola_tax.sqlite.xz`. The script leaves an unpacked copy at `data/db/nola_tax.sqlite` if you'd
rather use sqlite3.

If you're not super familiar with SQL, i'd recommend just using a coding agent like claude or chatgpt and just ask it questions.
It will write good sql for you. [AGENTS.md](AGENTS.md) tells agents how the data is laid out and what to watch out for.


## Short-term rentals

`str_permits` holds the city's short-term rental permit applications
([data.nola.gov `en36-xvxg`](https://data.nola.gov/d/en36-xvxg)), and `str_parcels` summarises them by parcel.
The two sources share no ID, so permits are matched to parcels by address and map point; see `match_method`
and the caveats in [AGENTS.md](AGENTS.md).

## Note on quality

Every one of the 54 tax rolls (2020-2025) is checked against the Grand Total printed on its last
page, and all match. That is a strong check on amounts, with limits:

- Some 2020 totals are printed as `********` because they're too wide, so not every column of
  every 2020 roll can be verified.
- Totals say nothing about names, addresses or legal descriptions. A few dozen records have an
  address left inside `owner_name` because the source formats it unusually.
- The city's 2020 39th District roll lists every bill twice. The second copy is removed.
- Some names and addresses are blacked out by the city and appear as `[REDACTED]`.
- About 2-3% of tax bills don't match a parcel in the city's parcel dataset.
