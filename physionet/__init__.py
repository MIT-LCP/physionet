from physionet.api import PhysioNetClient
from physionet.citation import Citation, CitationBundle
from physionet.validate import validate_dataset, ValidationConfig, ValidationResult
from physionet.download import download
from physionet.data import fetch, latest_version, list_projects, load
from physionet.preview import head, tables
from physionet.auth import login, logout
from physionet.cache import clean_cache, list_cache
from physionet.verify import verify

try:
    from importlib.metadata import version
    __version__ = version("physionet")
except Exception:
    __version__ = "unknown"

__all__ = [
    "PhysioNetClient",
    "Citation",
    "CitationBundle",
    "validate_dataset",
    "ValidationConfig",
    "ValidationResult",
    "download",
    "fetch",
    "load",
    "latest_version",
    "list_projects",
    "head",
    "tables",
    "login",
    "logout",
    "list_cache",
    "clean_cache",
    "verify",
]
