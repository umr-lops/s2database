import datetime
import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
import shapely

from s2database import daily_metadata as dm
from s2database.listing import read_daily, select_products, to_download_listing
from s2database.sea_fraction import sea_percent

DATA = Path(__file__).parent / "data" / "odata_sample.json"


@pytest.fixture
def raw():
    return pd.DataFrame(json.loads(DATA.read_text())["value"])


def test_time_slices_cover_the_day_without_gap():
    slices = dm.time_slices(datetime.date(2024, 11, 5), 5)
    assert slices[0][0] == datetime.datetime(2024, 11, 5)
    assert slices[-1][1] == datetime.datetime(2024, 11, 6)
    for (_, stop), (start, _) in zip(slices[:-1], slices[1:], strict=True):
        assert stop == start


def test_filter_is_half_open():
    flt = dm.build_filter(
        datetime.datetime(2024, 11, 5), datetime.datetime(2024, 11, 6), "S2MSI2A"
    )
    assert "ContentDate/Start ge 2024-11-05T00:00:00.000000Z" in flt
    assert "ContentDate/Start lt 2024-11-06T00:00:00.000000Z" in flt
    assert "'S2MSI2A'" in flt


def test_to_geodataframe(raw, monkeypatch):
    monkeypatch.setattr(dm, "sea_percent", lambda geoms: [42.0] * len(geoms))
    gdf = dm.to_geodataframe(raw)
    assert len(gdf) == 5  # the duplicate is removed
    assert gdf["name"].is_unique
    assert gdf.crs.to_epsg() == 4326
    row = gdf[gdf["name"].str.contains("T33UYS")].iloc[0]
    assert row["modification_date"].year > 2020  # most recent duplicate kept
    assert row["platform"] == "S2B"
    assert row["level"] == "L1C"
    assert row["product_type"] == "S2MSI1C"
    assert row["tile_id"] == "33UYS"
    assert row["relative_orbit"] == 122
    assert row["baseline"] == "05.11"
    assert row["granule_id"].startswith("S2B_OPER_MSI_L1C_TL_")
    assert row["s3_path"].startswith("/eodata/Sentinel-2/MSI/L1C/2024/11/05/")
    assert len(row["md5"]) == 32
    assert row["sensing_start"] == pd.Timestamp("2024-11-05T10:01:09.024", tz="UTC")
    assert 0 <= row["cloud_cover"] <= 100
    assert set(gdf["product_type"]) == {"S2MSI1C", "S2MSI2A"}
    assert (gdf["sea_percent"] == 42.0).all()


def test_process_day_roundtrip(raw, tmp_path, monkeypatch):
    monkeypatch.setattr(dm, "fetch_day", lambda *a, **k: raw)
    monkeypatch.setattr(dm, "sea_percent", lambda geoms: [100.0] * len(geoms))
    day = datetime.date(2024, 11, 5)
    assert dm.process_day(day, tmp_path) == 5
    assert dm.process_day(day, tmp_path) == -2  # existing file is skipped
    gdf = gpd.read_parquet(dm.parquet_path(day, tmp_path))
    assert len(gdf) == 5 and gdf.geometry.notna().all()

    back = read_daily(tmp_path, day, day + datetime.timedelta(days=1))
    assert len(back) == 5
    sel = select_products(back, product_types=["S2MSI1C"], tiles=["T33UYS", "34VDR"])
    assert sorted(sel["tile_id"]) == ["33UYS", "34VDR"]
    listing = to_download_listing(sel)
    assert list(listing.columns) == ["id", "safename", "S3Path"]
    assert listing["S3Path"].str.startswith("Sentinel-2/MSI/L1C/").all()


def test_process_day_reports_failure(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("fetched 0 products, catalogue counts 10")

    monkeypatch.setattr(dm, "fetch_day", boom)
    assert dm.process_day(datetime.date(2024, 11, 5), tmp_path) == -1
    assert not list(tmp_path.iterdir())


def test_sea_percent():
    pct = sea_percent(
        [
            shapely.box(-30, 40, -29, 41),  # open Atlantic
            shapely.box(2, 47, 3, 48),  # central France
            shapely.box(-5, 48, -4, 49),  # Brest, coast
            None,
        ],
        resolution="110m",
    )
    assert pct[0] == pytest.approx(100)
    assert pct[1] == pytest.approx(0)
    assert 20 < pct[2] < 90
    assert pct[3] != pct[3]  # NaN


@pytest.mark.network
def test_fetch_day_against_catalogue_count():
    raw = dm.fetch_day(
        datetime.date(2024, 11, 5), product_types=["S2MSI2A"], slice_hours=6
    )
    assert raw["Name"].nunique() == dm.count_products(
        datetime.datetime(2024, 11, 5), datetime.datetime(2024, 11, 6), "S2MSI2A"
    )


def test_main_retries_failed_days(tmp_path, monkeypatch):
    calls = []

    def fake_process_day(day, *a, **k):
        calls.append(day)
        return -1 if len(calls) == 1 else 7

    monkeypatch.setattr(dm, "process_day", fake_process_day)
    argv = ["--start-date", "2024-11-05", "--stop-date", "2024-11-05"]
    argv += ["--outputdir", str(tmp_path), "--retry-pause", "0"]
    assert dm.main(argv) == 0
    assert calls == [datetime.date(2024, 11, 5)] * 2

    calls.clear()
    monkeypatch.setattr(dm, "process_day", lambda *a, **k: calls.append(1) or -1)
    assert dm.main(argv + ["--retries", "1"]) == 1
    assert len(calls) == 2
