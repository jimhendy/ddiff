"""ddiff: see what changed between two data files."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ddiff-tui")
except PackageNotFoundError:  # running from a source tree that isn't installed
    __version__ = "0.0.0"
