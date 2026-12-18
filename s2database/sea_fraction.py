"""Sea percentage of product footprints, from the Natural Earth land polygons."""

import functools
import logging
import os
from pathlib import Path

import geopandas as gpd
import numpy as np
import shapely

logger = logging.getLogger(__name__)

# Natural Earth land is cut into cells of this size (degrees) so that each
# footprint is intersected with small polygons only (the Eurasia polygon alone
# has hundreds of thousands of vertices at 10m).
LAND_CELL_DEGREES = 1.0


def cache_dir() -> Path:
    """Cache directory: $S2DATABASE_CACHE, else $XDG_CACHE_HOME/s2database."""
    if os.environ.get("S2DATABASE_CACHE"):
        return Path(os.environ["S2DATABASE_CACHE"])
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "s2database"


@functools.lru_cache(maxsize=2)
def land_cells(resolution: str = "10m") -> shapely.STRtree:
    """
    Natural Earth land polygons cut into a regular lon/lat grid, in an STRtree.

    The pieces are cached as a parquet file in :func:`cache_dir` (the cut takes
    about 2 minutes at 10m).

    Args:
        resolution: Natural Earth resolution: 10m, 50m or 110m.

    Returns:
        shapely.STRtree: Tree whose geometries are the land pieces.
    """
    cache = cache_dir() / f"land_cells_{resolution}_{LAND_CELL_DEGREES:g}deg.parquet"
    if cache.exists():
        return shapely.STRtree(gpd.read_parquet(cache).geometry.values)
    pieces = _cut_land(resolution)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(f".{os.getpid()}.tmp")
    gpd.GeoDataFrame(geometry=pieces, crs="EPSG:4326").to_parquet(tmp)
    tmp.replace(cache)
    return shapely.STRtree(pieces)


def _cut_land(resolution: str) -> np.ndarray:
    from cartopy.io import shapereader

    path = shapereader.natural_earth(resolution, "physical", "land")
    land = gpd.read_file(path).geometry.make_valid().explode(index_parts=False)
    land = land[land.geom_type == "Polygon"]
    tree = shapely.STRtree(land.values)
    step = LAND_CELL_DEGREES
    lons = np.arange(-180, 180, step)
    lats = np.arange(-90, 90, step)
    lon0, lat0 = np.meshgrid(lons, lats)
    cells = shapely.box(
        lon0.ravel(), lat0.ravel(), lon0.ravel() + step, lat0.ravel() + step
    )
    cell_idx, land_idx = tree.query(cells, predicate="intersects")
    pieces = shapely.intersection(cells[cell_idx], land.values[land_idx])
    pieces = pieces[~shapely.is_empty(pieces)]
    pieces = shapely.get_parts(pieces)
    pieces = pieces[shapely.get_type_id(pieces) == 3]  # polygons only
    logger.info("Natural Earth %s land cut into %d pieces", resolution, len(pieces))
    return pieces


def sea_percent(geometries, resolution: str = "10m") -> np.ndarray:
    """
    Percentage of each footprint that is not land (lon/lat area ratio).

    Args:
        geometries: Footprints (EPSG:4326), array-like of shapely geometries.
        resolution: Natural Earth land resolution.

    Returns:
        np.ndarray: Sea percentage in [0, 100], NaN for empty or missing geometries.
    """
    geoms = np.asarray(geometries, dtype=object)
    result = np.full(len(geoms), np.nan)
    valid = ~(shapely.is_missing(geoms) | shapely.is_empty(geoms))
    if not valid.any():
        return result
    geoms_valid = shapely.make_valid(geoms[valid])
    area = shapely.area(geoms_valid)
    tree = land_cells(resolution)
    foot_idx, piece_idx = tree.query(geoms_valid, predicate="intersects")
    land_area = np.zeros(len(geoms_valid))
    if len(foot_idx):
        inter = shapely.area(
            shapely.intersection(geoms_valid[foot_idx], tree.geometries[piece_idx])
        )
        np.add.at(land_area, foot_idx, inter)
    with np.errstate(invalid="ignore", divide="ignore"):
        pct = 100.0 * (1.0 - land_area / area)
    result[valid] = np.clip(pct, 0.0, 100.0)
    return result
