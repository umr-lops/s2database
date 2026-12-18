"""
Fetch the daily Sentinel-2 metadata from the CDSE OData catalogue into GeoParquet files.

One file per day, ``<outputdir>/s2_<YYYY-MM-DD>.parquet``, with one row per
product (MGRS tile) of the requested product types (default: L1C and L2A).
Products are selected on their sensing start (``ContentDate/Start``), which for
Sentinel-2 is the datatake sensing start written in the product name.

Usage:
    s2db-daily-metadata --start-date 2024-10-29 --stop-date 2024-12-19 --outputdir ./s2db
"""

import argparse
import datetime
import json
import logging
import sys
import time
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import geopandas as gpd
import pandas as pd
import requests
from cdsodatacli.query import (
    _GLOBAL_RATE_LIMITER,
    _fetch_with_retry,
    fetch_one_url_with_pagination,
    multy_to_poly,
    remove_duplicates,
)
from tqdm import tqdm

from s2database.naming import parse_s2_safe_name
from s2database.sea_fraction import sea_percent

logger = logging.getLogger(__name__)

CATALOGUE_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
COLLECTION = "SENTINEL-2"
DEFAULT_PRODUCT_TYPES = ("S2MSI1C", "S2MSI2A")
# CDSE stops paginating at $skip=10000: one hour holds ~1000 tiles per product type.
DEFAULT_SLICE_HOURS = 1
TOP = 1000
SCHEMA_VERSION = "1"

# OData attribute name -> (column name, pandas dtype)
ATTRIBUTE_COLUMNS = {
    "productType": ("product_type", "string"),
    "platformSerialIdentifier": ("platform_serial", "string"),
    "tileId": ("tile_id", "string"),
    "cloudCover": ("cloud_cover", "float64"),
    "orbitNumber": ("orbit_number", "Int64"),
    "relativeOrbitNumber": ("relative_orbit", "Int64"),
    "processorVersion": ("processor_version", "string"),
    "processingDate": ("processing_date", "datetime64[us, UTC]"),
    "datastripId": ("datastrip_id", "string"),
    "productGroupId": ("product_group_id", "string"),
    "operationalMode": ("operational_mode", "string"),
    "origin": ("origin", "string"),
    "granuleIdentifier": ("granule_id", "string"),
}
# Attributes that are redundant with other columns.
IGNORED_ATTRIBUTES = {
    "processingLevel",
    "platformShortName",
    "instrumentShortName",
    "beginningDateTime",
    "endingDateTime",
}


def parquet_path(day: datetime.date, outputdir: Path) -> Path:
    """Path of the daily parquet file of a given day."""
    return Path(outputdir) / f"s2_{day:%Y-%m-%d}.parquet"


def _odata_time(value: datetime.datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_filter(
    start: datetime.datetime, stop: datetime.datetime, product_type: str
) -> str:
    """
    OData $filter for one product type, sensing start in [start, stop).

    Examples:
        >>> f = build_filter(
        ...     datetime.datetime(2025, 1, 15),
        ...     datetime.datetime(2025, 1, 15, 1),
        ...     "S2MSI1C",
        ... )
        >>> "ContentDate/Start ge 2025-01-15T00:00:00.000000Z" in f
        True
        >>> "ContentDate/Start lt 2025-01-15T01:00:00.000000Z" in f
        True
    """
    return (
        f"Collection/Name eq '{COLLECTION}'"
        f" and ContentDate/Start ge {_odata_time(start)}"
        f" and ContentDate/Start lt {_odata_time(stop)}"
        " and Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'productType'"
        f" and att/OData.CSC.StringAttribute/Value eq '{product_type}')"
    )


def build_url(start, stop, product_type: str, top: int = TOP) -> str:
    """Full OData query URL (attributes expanded, stable order for pagination)."""
    return (
        f"{CATALOGUE_URL}?$filter={build_filter(start, stop, product_type)}"
        f"&$top={top}&$expand=Attributes&$orderby=Id"
    )


def count_products(start, stop, product_type: str) -> int:
    """Number of products the catalogue holds for one product type and time window."""
    url = f"{CATALOGUE_URL}?$filter={build_filter(start, stop, product_type)}&$count=true&$top=0"
    _GLOBAL_RATE_LIMITER.wait_if_needed()
    return int(_fetch_with_retry(url, None, 60)["@odata.count"])


def time_slices(day: datetime.date, slice_hours: int = DEFAULT_SLICE_HOURS):
    """
    Half-open UTC windows [start, stop) covering one day.

    Examples:
        >>> slices = time_slices(datetime.date(2025, 1, 15), 6)
        >>> len(slices), slices[-1][1]
        (4, datetime.datetime(2025, 1, 16, 0, 0))
    """
    start = datetime.datetime.combine(day, datetime.time.min)
    end_of_day = start + datetime.timedelta(days=1)
    step = datetime.timedelta(hours=slice_hours)
    out = []
    while start < end_of_day:
        out.append((start, min(start + step, end_of_day)))
        start += step
    return out


def _attributes_to_dict(attributes) -> dict:
    if isinstance(attributes, str):
        attributes = json.loads(attributes)
    if not isinstance(attributes, list):
        return {}
    return {
        attr["Name"]: attr.get("Value")
        for attr in attributes
        if isinstance(attr, dict) and "Name" in attr
    }


def _md5(checksums) -> str | None:
    if isinstance(checksums, list):
        for item in checksums:
            if isinstance(item, dict) and item.get("Algorithm") == "MD5":
                return item.get("Value")
    return None


def to_geodataframe(
    raw: pd.DataFrame, compute_sea_percent: bool = True
) -> gpd.GeoDataFrame:
    """
    Turn the raw OData rows into the typed table stored in the daily files.

    Args:
        raw: OData rows (columns Id, Name, Footprint, Attributes, ContentDate, ...).
        compute_sea_percent: Add the sea_percent column (Natural Earth 10m land).

    Returns:
        gpd.GeoDataFrame: One row per product, sorted by sensing time and name.
    """
    raw = remove_duplicates(raw.reset_index(drop=True))
    raw = multy_to_poly(collected_data=raw.reset_index(drop=True))
    attrs = raw["Attributes"].apply(_attributes_to_dict)

    out = pd.DataFrame(
        {
            "id": raw["Id"].astype("string").values,
            "name": raw["Name"].astype("string").values,
        }
    )
    parsed = raw["Name"].apply(parse_s2_safe_name)
    out["platform"] = pd.array([p["platform"] if p else None for p in parsed], "string")
    out["level"] = pd.array([p["level"] if p else None for p in parsed], "string")
    out["baseline"] = pd.array([p["baseline"] if p else None for p in parsed], "string")
    out["sensing_start"] = pd.to_datetime(
        raw["ContentDate"]
        .apply(lambda c: c.get("Start") if isinstance(c, dict) else None)
        .values,
        utc=True,
    )
    for attr_name, (column, dtype) in ATTRIBUTE_COLUMNS.items():
        values = attrs.apply(lambda a, n=attr_name: a.get(n)).values
        if dtype.startswith("datetime"):
            out[column] = pd.to_datetime(values, utc=True)
        else:
            out[column] = pd.Series(values).astype(dtype).values
    known = set(ATTRIBUTE_COLUMNS) | IGNORED_ATTRIBUTES
    extra = attrs.apply(lambda a: {k: v for k, v in a.items() if k not in known})
    out["extra_attributes"] = pd.array(
        [json.dumps(e, sort_keys=True) if e else None for e in extra], "string"
    )
    out["s3_path"] = raw["S3Path"].astype("string").values
    out["content_length"] = raw["ContentLength"].astype("Int64").values
    out["md5"] = pd.array(
        [_md5(c) for c in raw.get("Checksum", [None] * len(raw))], "string"
    )
    out["online"] = raw["Online"].astype("boolean").values
    for src, column in [
        ("OriginDate", "origin_date"),
        ("PublicationDate", "publication_date"),
        ("ModificationDate", "modification_date"),
    ]:
        out[column] = pd.to_datetime(raw[src].values, utc=True, format="ISO8601")
    gdf = gpd.GeoDataFrame(out, geometry=raw.geometry.values, crs="EPSG:4326")
    if compute_sea_percent:
        gdf["sea_percent"] = sea_percent(gdf.geometry.values)
    return gdf.sort_values(["sensing_start", "name"]).reset_index(drop=True)


def fetch_day(
    day: datetime.date,
    product_types: Sequence[str] = DEFAULT_PRODUCT_TYPES,
    slice_hours: int = DEFAULT_SLICE_HOURS,
    max_workers: int = 2,
) -> pd.DataFrame:
    """
    Fetch the raw OData rows of one day, checked against the catalogue counts.

    Raises:
        RuntimeError: If fewer products were fetched than the catalogue counts.
    """
    tasks = [
        (start, stop, ptype)
        for ptype in product_types
        for start, stop in time_slices(day, slice_hours)
    ]

    def run(task):
        start, stop, ptype = task
        cpt = defaultdict(int)
        _, df = fetch_one_url_with_pagination(
            build_url(start, stop, ptype),
            cpt,
            index=f"{ptype}_{start:%Y%m%dT%H}",
            top=TOP,
        )
        if cpt.get("urls_KO") or cpt.get("urls_timeout"):
            raise RuntimeError(f"OData query failed for {ptype} {start}: {dict(cpt)}")
        return df

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        frames = [df for df in pool.map(run, tasks) if df is not None and not df.empty]
    raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    start_day = datetime.datetime.combine(day, datetime.time.min)
    stop_day = start_day + datetime.timedelta(days=1)
    for ptype in product_types:
        expected = count_products(start_day, stop_day, ptype)
        got = (
            raw["Name"].drop_duplicates().str.contains(f"_MSIL{ptype[-2:]}_").sum()
            if not raw.empty
            else 0
        )
        if got < expected:
            raise RuntimeError(
                f"{day} {ptype}: fetched {got} products, catalogue counts {expected}"
            )
    return raw


def save_geoparquet(gdf: gpd.GeoDataFrame, path: Path) -> None:
    """Write a GeoParquet file atomically (temporary file then rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".parquet.tmp")
    gdf.to_parquet(
        tmp,
        index=False,
        compression="zstd",
        schema_version="1.1.0",
        write_covering_bbox=True,
    )
    tmp.replace(path)


def process_day(
    day: datetime.date,
    outputdir: Path,
    product_types: Sequence[str] = DEFAULT_PRODUCT_TYPES,
    overwrite: bool = False,
    slice_hours: int = DEFAULT_SLICE_HOURS,
    max_workers: int = 2,
    compute_sea_percent: bool = True,
) -> int:
    """
    Build the daily file of one day.

    Returns:
        int: Number of products written, -2 if skipped (file exists), -1 on error.
    """
    path = parquet_path(day, outputdir)
    if path.exists() and not overwrite:
        logger.info("%s exists, skipped", path)
        return -2
    try:
        raw = fetch_day(day, product_types, slice_hours, max_workers)
    except (RuntimeError, requests.RequestException) as e:
        logger.error("%s: %s", day, e)
        return -1
    if raw.empty:
        logger.warning("%s: no product", day)
        return 0
    gdf = to_geodataframe(raw, compute_sea_percent=compute_sea_percent)
    save_geoparquet(gdf, path)
    logger.info("%s: %d products -> %s", day, len(gdf), path)
    return len(gdf)


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch daily Sentinel-2 metadata from CDSE into GeoParquet files.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--stop-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument(
        "--outputdir", required=True, help="Directory of the daily files"
    )
    parser.add_argument(
        "--product-types",
        nargs="+",
        default=list(DEFAULT_PRODUCT_TYPES),
        help="CDSE productType values",
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="Rewrite existing days"
    )
    parser.add_argument(
        "--slice-hours",
        type=int,
        default=DEFAULT_SLICE_HOURS,
        help="Hours per OData query",
    )
    parser.add_argument(
        "--max-workers", type=int, default=2, help="Parallel OData queries"
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="Passes over the failed days (e.g. CDSE 429 rate limiting)",
    )
    parser.add_argument(
        "--retry-pause",
        type=float,
        default=300,
        help="Seconds to wait before each pass over the failed days",
    )
    parser.add_argument(
        "--no-sea-percent", action="store_true", help="Do not compute sea_percent"
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
        stream=sys.stdout,
        force=True,
    )
    for noisy in ("urllib3", "requests", "cdsodatacli"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    start = datetime.date.fromisoformat(args.start_date)
    stop = min(datetime.date.fromisoformat(args.stop_date), datetime.date.today())
    if start > stop:
        raise SystemExit("start-date must not be after stop-date")
    days = [start + datetime.timedelta(days=i) for i in range((stop - start).days + 1)]
    results = {}
    todo = days
    for attempt in range(args.retries + 1):
        if attempt:
            logger.warning(
                "pass %d over %d failed days in %.0f s",
                attempt,
                len(todo),
                args.retry_pause,
            )
            time.sleep(args.retry_pause)
        for day in tqdm(todo, unit="day"):
            results[day] = process_day(
                day,
                Path(args.outputdir),
                product_types=args.product_types,
                overwrite=args.overwrite,
                slice_hours=args.slice_hours,
                max_workers=args.max_workers,
                compute_sea_percent=not args.no_sea_percent,
            )
        todo = [d for d in todo if results[d] == -1]
        if not todo:
            break
    failed = [d for d, n in results.items() if n == -1]
    logger.info(
        "days: %d written, %d skipped, %d failed, %d products",
        sum(n >= 0 for n in results.values()),
        sum(n == -2 for n in results.values()),
        len(failed),
        sum(n for n in results.values() if n > 0),
    )
    if failed:
        logger.error("failed days: %s", ", ".join(f"{d}" for d in failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
