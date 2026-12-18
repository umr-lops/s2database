# s2database

Daily database of Sentinel-2 product metadata, built from the
[Copernicus Data Space Ecosystem](https://dataspace.copernicus.eu) OData catalogue
with [cdsodatacli](https://github.com/umr-lops/cdsodatacli).

One [GeoParquet](https://geoparquet.org) file per day, `s2_<YYYY-MM-DD>.parquet`,
with one row per product (MGRS tile), for L1C (`S2MSI1C`) and L2A (`S2MSI2A`) by default.
No CDSE account is needed for the metadata. Products can then be downloaded with
the cdsodatacli S3 downloader from a listing written by `s2db-listing`.

## Install

```bash
pip install git+https://github.com/umr-lops/s2database
```

## Build the daily files

```bash
s2db-daily-metadata --start-date 2024-10-29 --stop-date 2024-12-19 --outputdir ./s2db
```

- Existing days are skipped (`--overwrite` to rebuild them).
- Each day is queried per product type and per 1-hour window (CDSE stops paginating
  at 10 000 rows), then checked against the catalogue count (`$count`): a day with
  missing products is not written and is reported as failed, so a rerun completes it.
- About 22 000 to 25 000 products and 4.5 MB per day, 30 s per day.
- Failed days (e.g. CDSE `429 Too Many Requests`) are retried after a pause
  (`--retries`, `--retry-pause`); keep `--max-workers` low (default 2).

## Columns

| column                                                                                                                                                                                                                | content                                                                      |
| --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| `id`, `name`                                                                                                                                                                                                          | CDSE product Id (UUID) and SAFE name                                         |
| `platform`, `level`, `baseline`                                                                                                                                                                                       | from the name: S2A/S2B/S2C/S2D, L1C/L2A, processing baseline (e.g. 05.11)    |
| `sensing_start`                                                                                                                                                                                                       | `ContentDate/Start` (UTC): the **datatake** sensing start, not the tile time |
| `product_type`, `platform_serial`, `tile_id`, `cloud_cover`, `orbit_number`, `relative_orbit`, `processor_version`, `processing_date`, `datastrip_id`, `product_group_id`, `granule_id`, `operational_mode`, `origin` | OData attributes                                                             |
| `extra_attributes`                                                                                                                                                                                                    | JSON of the other OData attributes                                           |
| `s3_path`, `content_length`, `md5`, `online`                                                                                                                                                                          | access to the product                                                        |
| `origin_date`, `publication_date`, `modification_date`                                                                                                                                                                | catalogue dates                                                              |
| `geometry`                                                                                                                                                                                                            | footprint (EPSG:4326)                                                        |
| `sea_percent`                                                                                                                                                                                                         | share of the footprint outside Natural Earth 10m land (lon/lat area ratio)   |

Duplicated names are reduced to the most recently modified entry.

## Read and select

```python
import datetime
from s2database.listing import read_daily, select_products

gdf = read_daily("./s2db", datetime.date(2024, 11, 1), datetime.date(2024, 11, 3))
sea = select_products(gdf, product_types=["S2MSI1C"], min_sea_percent=50)
```

## Download

```bash
s2db-listing --dbdir ./s2db --start-date 2024-11-01 --stop-date 2024-11-03 \
    --product-types S2MSI1C --bbox -10 40 10 55 --min-sea-percent 50 --output listing.csv
downloadMultiThreadMultiUserS3 --listing listing.csv --outputdir ./products ...
```

The listing has the columns `id,safename,S3Path` expected by cdsodatacli.

## Sentinel-2 tandem periods

| pair      | period                   | note                                                   |
| --------- | ------------------------ | ------------------------------------------------------ |
| S2A + S2C | 2024-10-29 to 2024-12-19 | S2C commissioning; tandem data reprocessed and on CDSE |
| S2A + S2B | 2026-02-02 to 2026-02-22 | S2A extended campaign                                  |

S2C replaced S2A in the nominal constellation on 2025-01-21.

## Tests

```bash
pytest            # offline
pytest --network  # also queries the CDSE catalogue
```

The land cells used for `sea_percent` are cached in `$S2DATABASE_CACHE`
(default `$XDG_CACHE_HOME/s2database`).
