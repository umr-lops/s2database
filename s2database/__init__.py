"""Daily Sentinel-2 metadata database built on cdsodatacli."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("s2database")
except PackageNotFoundError:  # pragma: no cover
    __version__ = "unknown"
