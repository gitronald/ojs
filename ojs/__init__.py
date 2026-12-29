"""Tools for working with the Open Journal Systems (OJS) API."""

import logging
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _metadata_version


def _read_version() -> str:
    """The installed version, or `0+unknown` when the package has no metadata."""
    try:
        return _metadata_version("ojs")
    except PackageNotFoundError:
        return "0+unknown"


__version__ = _read_version()

# Progress and warnings go to the `ojs` logger, never to print(): a library must
# not write to a caller's console uninvited. The NullHandler keeps the package
# silent by default; `ojs.cli` attaches a stdout handler so the commands print
# exactly what they always have, and an embedding caller opts in the same way.
logging.getLogger(__name__).addHandler(logging.NullHandler())
