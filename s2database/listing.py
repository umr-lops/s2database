"""
Read the daily Sentinel-2 parquet files and write download listings.

The listing is a CSV with the columns ``id,safename,S3Path`` read by the
cdsodatacli S3 downloader (``downloadMultiThreadMultiUserS3 --listing``).

Usage:
    s2db-listing --dbdir ./s2db --start-date 2024-11-01 --stop-date 2024-11-03 \\
        --product-types S2MSI1C --bbox -10 40 10 55 --min-sea-percent 50 \\
        --output listing.csv
"""

import argparse
import datetime
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

import geopandas as gpd
import pandas as pd
import shapely

from s2database.daily_metadata import parquet_path

logger = logging.getLogger(__name__)


def read_daily(
    dbdir,
    start: datetime.date,
    stop: datetime.date,
    columns: Sequence[str] | None = None,
    bbox: Sequence[float] | None = None,
) -> gpd.GeoDataFrame:
    """
    Concatenate the daily files of [start, stop] (inclusive; missing days are logged).

    Args:
        dbdir: Directory of the daily files.
        start: First day.
        stop: Last day.
        columns: Columns to read (geometry is always read).
        bbox: (lon_min, lat_min, lon_max, lat_max) prefilter on the footprints.

    Returns:
        gpd.GeoDataFrame: Products of the period, in EPSG:4326.
    """
    frames, missing = [], []
    day = start
    while day <= stop:
        path = parquet_path(day, Path(dbdir))
        if path.exists():
            cols = (
                None if columns is None else list(dict.fromkeys([*columns, "geometry"]))
            )
            frames.append(gpd.read_parquet(path, columns=cols, bbox=bbox))
        else:
            missing.append(day)
        day += datetime.timedelta(days=1)
    if missing:
        logger.warning(
            "%d days without a daily file, e.g. %s", len(missing), missing[0]
        )
    if not frames:
        return gpd.GeoDataFrame(
            columns=list(columns or []) + ["geometry"], crs="EPSG:4326"
        )
    return gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs="EPSG:4326")


def select_products(
    gdf: gpd.GeoDataFrame,
    product_types: Sequence[str] | None = None,
    platforms: Sequence[str] | None = None,
    tiles: Sequence[str] | None = None,
    bbox: Sequence[float] | None = None,
    max_cloud_cover: float | None = None,
    min_sea_percent: float | None = None,
) -> gpd.GeoDataFrame:
    """Filter products; every criterion left to None is ignored."""
    mask = pd.Series(True, index=gdf.index)
    if product_types:
        mask &= gdf["product_type"].isin(product_types)
    if platforms:
        mask &= gdf["platform"].isin(platforms)
    if tiles:
        mask &= gdf["tile_id"].isin([t.lstrip("T") for t in tiles])
    if bbox is not None:
        mask &= gdf.intersects(shapely.box(*bbox))
    if max_cloud_cover is not None:
        mask &= gdf["cloud_cover"] <= max_cloud_cover
    if min_sea_percent is not None:
        mask &= gdf["sea_percent"] >= min_sea_percent
    return gdf[mask.fillna(False).astype(bool)]


def to_download_listing(gdf: pd.DataFrame) -> pd.DataFrame:
    """
    Listing for the cdsodatacli downloader: id, safename, S3Path (without /eodata/).

    Examples:
        >>> df = pd.DataFrame(
        ...     {
        ...         "id": ["x"],
        ...         "name": ["S2A_a.SAFE"],
        ...         "s3_path": ["/eodata/Sentinel-2/a"],
        ...     }
        ... )
        >>> to_download_listing(df).iloc[0].tolist()
        ['x', 'S2A_a.SAFE', 'Sentinel-2/a']
    """
    return pd.DataFrame(
        {
            "id": gdf["id"].astype(str).values,
            "safename": gdf["name"].astype(str).values,
            "S3Path": gdf["s3_path"]
            .astype(str)
            .str.replace(r"^/eodata/", "", regex=True)
            .values,
        }
    ).drop_duplicates("safename")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Select products in the S2 daily parquet files and write a download listing.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--dbdir", required=True, help="Directory of the daily files")
    parser.add_argument("--start-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--stop-date", required=True, help="YYYY-MM-DD (inclusive)")
    parser.add_argument("--output", required=True, help="Listing CSV to write")
    parser.add_argument("--product-types", nargs="+", default=None, help="e.g. S2MSI1C")
    parser.add_argument("--platforms", nargs="+", default=None, help="e.g. S2A S2C")
    parser.add_argument(
        "--tiles", nargs="+", default=None, help="MGRS tiles, e.g. 30UVU"
    )
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=None,
        metavar=("LON_MIN", "LAT_MIN", "LON_MAX", "LAT_MAX"),
    )
    parser.add_argument("--max-cloud-cover", type=float, default=None)
    parser.add_argument("--min-sea-percent", type=float, default=None)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True)
    gdf = read_daily(
        args.dbdir,
        datetime.date.fromisoformat(args.start_date),
        datetime.date.fromisoformat(args.stop_date),
        bbox=args.bbox,
    )
    selected = select_products(
        gdf,
        product_types=args.product_types,
        platforms=args.platforms,
        tiles=args.tiles,
        bbox=args.bbox,
        max_cloud_cover=args.max_cloud_cover,
        min_sea_percent=args.min_sea_percent,
    )
    listing = to_download_listing(selected)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    listing.to_csv(args.output, index=False)
    logger.info(
        "%d products selected out of %d -> %s", len(listing), len(gdf), args.output
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
