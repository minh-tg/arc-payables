"""Evidence-gated AP payment workflow for Arc."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("arc-payables")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
