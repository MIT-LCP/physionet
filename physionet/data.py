"""Fetch PhysioNet files into a local cache and load tables from them.

Files are stored at <cache>/<host>/<slug>/<version>/<path>, where <host> is
the server they came from (physionet.org by default), so servers never share
files. The cache folder is the cache_dir argument, or $PHYSIONET_CACHE, or
$XDG_CACHE_HOME/physionet, or ~/.cache/physionet.

A downloaded file is moved into the cache only after its SHA-256 checksum
matches the project's SHA256SUMS.txt. Cached files are not checked again
unless verify=True is passed. Published versions never change, so each
version's checksum list is cached as well. With an explicit version, a file
that is already cached is returned without any network request. Without a
version, the latest version is looked up online each time.

Files fetched with credentials are saved readable by their owner only.
Symbolic links below the cache folder are refused, so a link cannot redirect
a download. The cache should only be writable by people you trust.
"""

import os
import re
import stat
import uuid
from difflib import get_close_matches
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd
import requests

from physionet.api.client import PhysioNetClient
from physionet.api.exceptions import BadRequestError, ForbiddenError, NotFoundError
from physionet.api.models import PublishedProject
from physionet.auth import resolve_credentials
from physionet.download import (
    _configure_manifest_retries,
    _download_file,
    _download_file_s3,
    _get_file_manifest,
    _is_safe_path,
    _parse_manifest,
    _resolve_version,
    _select_source,
    _verify_checksum,
)

__all__ = ["fetch", "load", "get_cache_dir"]

DEFAULT_BASE_URL = "https://physionet.org"
MANIFEST_FOLDER = ".manifests"  # Starts with a dot, so it cannot clash with a project slug.
# Next to each cached checksum list: "open" or "restricted".
ACCESS_FILE = "ACCESS"

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _read_tsv(path, **kwargs):
    kwargs.setdefault("sep", "\t")
    return pd.read_csv(path, **kwargs)


# Checked in order, so a name without an extension prefers .csv.gz.
TABLE_READERS: Tuple[Tuple[str, Callable[..., pd.DataFrame]], ...] = (
    (".csv.gz", pd.read_csv),
    (".csv", pd.read_csv),
    (".parquet", pd.read_parquet),
    (".tsv.gz", _read_tsv),
    (".tsv", _read_tsv),
    (".xlsx", pd.read_excel),
)


def get_cache_dir(cache_dir: Optional[str] = None) -> Path:
    """Return the folder that fetch() and load() store files in."""
    if cache_dir:
        return Path(cache_dir).expanduser()
    if os.environ.get("PHYSIONET_CACHE"):
        return Path(os.environ["PHYSIONET_CACHE"]).expanduser()
    if os.environ.get("XDG_CACHE_HOME"):
        return Path(os.environ["XDG_CACHE_HOME"]).expanduser() / "physionet"
    return Path.home() / ".cache" / "physionet"


def fetch(
    slug: str,
    path: str,
    version: Optional[str] = None,
    *,
    cache_dir: Optional[str] = None,
    source: str = "auto",
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
    base_url: str = DEFAULT_BASE_URL,
    retries: int = 3,
    verify: bool = False,
    show_progress: bool = True,
) -> Path:
    """
    Download one file from a PhysioNet project into the cache, if needed.

    Args:
        slug: Project identifier (e.g., "mimic-iv-demo")
        path: File path within the project (e.g., "hosp/patients.csv.gz")
        version: Project version. Pin it for reproducible, offline-friendly
            use; leave it out to use the latest version.
        cache_dir: Cache folder (default: see get_cache_dir)
        source: Download source - "auto", "physionet", or "aws". "auto" uses the
            AWS open data mirror only when base_url is https://physionet.org.
        username: PhysioNet username (or use PHYSIONET_USERNAME env var)
        password: PhysioNet password (or use PHYSIONET_PASSWORD env var)
        token: PhysioNet access token (or use PHYSIONET_TOKEN env var).
            Without credentials, the sign-in saved by `physionet login` is used.
        base_url: PhysioNet base URL
        retries: Number of retries for transient download errors
        verify: Re-check the checksum of a file that is already cached, and
            download it again if it does not match. Slow for large files.
        show_progress: Show a progress bar while the file is downloaded
            (default True)

    Returns:
        Path to the file in the cache. Its checksum was checked when it was
        downloaded, and again now if verify=True.

    Raises:
        FileNotFoundError: If the project version has no such file
        NotFoundError: If the project or version is not found
        ForbiddenError: If your account cannot access the project
    """
    with _Remote(base_url, username, password, token) as remote:
        path = _clean_path(path)
        return _fetch(
            remote, slug, path, [path], version, cache_dir, source, retries, verify, show_progress=show_progress
        )


def load(
    slug: str,
    table: str,
    version: Optional[str] = None,
    *,
    cache_dir: Optional[str] = None,
    source: str = "auto",
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
    base_url: str = DEFAULT_BASE_URL,
    retries: int = 3,
    verify: bool = False,
    show_progress: bool = True,
    **read_kwargs,
) -> pd.DataFrame:
    """
    Load a table from a PhysioNet project as a pandas DataFrame.

    The file is fetched into the cache on first use. Supported formats are
    .csv, .csv.gz, .tsv, .tsv.gz, .parquet and .xlsx. The extension can be
    left out (e.g. "hosp/patients") when only one supported file has that name.

    Args:
        slug: Project identifier (e.g., "mimic-iv-demo")
        table: Table path within the project, with or without its extension
        version: Project version (default: latest)
        read_kwargs: Passed to the pandas reader (e.g. usecols, nrows, dtype)
        Other arguments are as for fetch().

    Returns:
        The table as a DataFrame

    Raises:
        FileNotFoundError: If the project version has no such table
        ValueError: If the file is not a supported table format, or the name
            without an extension matches more than one file
    """
    table = _clean_path(table)
    if _reader_for(table):
        candidates = [table]
    else:
        # The exact name comes last, so a file in another format is reported clearly.
        candidates = [table + extension for extension, _ in TABLE_READERS] + [table]

    with _Remote(base_url, username, password, token) as remote:
        file_path = _fetch(
            remote,
            slug,
            table,
            candidates,
            version,
            cache_dir,
            source,
            retries,
            verify,
            tables_only=True,
            show_progress=show_progress,
        )
    return _reader_for(file_path.name)(file_path, **read_kwargs)


def latest_version(
    slug: str,
    *,
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
    base_url: str = DEFAULT_BASE_URL,
) -> str:
    """
    Return the latest published version of a PhysioNet project.

    This is the version that download(), fetch() and load() use when no
    version is given. It is looked up online each time.

    Args:
        slug: Project identifier (e.g., "mimic-iv-demo")
        username: PhysioNet username (or use PHYSIONET_USERNAME env var)
        password: PhysioNet password (or use PHYSIONET_PASSWORD env var)
        token: PhysioNet access token (or use PHYSIONET_TOKEN env var).
            Without credentials, the sign-in saved by `physionet login` is used.
        base_url: PhysioNet base URL

    Returns:
        The version, e.g. "2.2"

    Raises:
        ValueError: If slug is not a valid project name
        NotFoundError: If the project does not exist or has no versions
        ConnectionError: If PhysioNet cannot be reached
    """
    _check_name(slug, "project")
    with _Remote(base_url, username, password, token) as remote:
        try:
            return _resolve_version(remote.client, slug, None)
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise ConnectionError(
                f"Could not reach PhysioNet to find the latest version of {slug}. ({type(exc).__name__})"
            ) from None


def list_projects(
    resource_type: Optional[str] = None,
    *,
    all_versions: bool = False,
    username: Optional[str] = None,
    password: Optional[str] = None,
    token: Optional[str] = None,
    base_url: str = DEFAULT_BASE_URL,
) -> List[PublishedProject]:
    """
    List the projects published on PhysioNet.

    The list includes projects that need credentials or a signed data use
    agreement to access. Each item has the project's slug, version, title,
    resource type, access policy, and other metadata. It is looked up online
    each time.

    Args:
        resource_type: Only list projects of this type, such as "database",
            "software", "challenge" or "model" (in any letter case). If None,
            projects of every type are listed.
        all_versions: List every published version of each project, instead of
            only the latest.
        username: PhysioNet username (or use PHYSIONET_USERNAME env var)
        password: PhysioNet password (or use PHYSIONET_PASSWORD env var)
        token: PhysioNet access token (or use PHYSIONET_TOKEN env var).
            Without credentials, the sign-in saved by `physionet login` is used.
        base_url: PhysioNet base URL

    Returns:
        PublishedProject objects, sorted by slug and then by publication date

    Raises:
        TypeError: If resource_type is not a string or None
        ValueError: If PhysioNet has no projects of resource_type
        ConnectionError: If PhysioNet cannot be reached
    """
    if resource_type is not None and not isinstance(resource_type, str):
        raise TypeError("resource_type must be a string or None")
    unknown_type = ValueError(f"PhysioNet has no resource type {resource_type!r}")
    with _Remote(base_url, username, password, token) as remote:
        try:
            if all_versions:
                projects = remote.client.projects.list_published()
            else:
                # An empty search lists the latest version of every project,
                # filtered by type on the server.
                try:
                    projects = remote.client.projects.search(
                        "", resource_type=None if resource_type is None else [resource_type]
                    )
                except BadRequestError:
                    raise unknown_type from None
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise ConnectionError(
                f"Could not reach PhysioNet to list its projects. ({type(exc).__name__})"
            ) from None

    if all_versions and resource_type is not None:
        wanted = resource_type.casefold()
        types = {(project.resource_type or "").casefold() for project in projects}
        if wanted not in types:
            raise unknown_type
        projects = [p for p in projects if (p.resource_type or "").casefold() == wanted]
    return sorted(projects, key=lambda project: (project.slug, project.publish_date))


class _Remote:
    """Connect to PhysioNet only when the cache cannot answer."""

    def __init__(self, base_url: str, username: Optional[str], password: Optional[str], token: Optional[str]):
        self.base_url = base_url
        self.username, self.password, self.token = resolve_credentials(username, password, token)
        self._client: Optional[PhysioNetClient] = None

    @property
    def has_credentials(self) -> bool:
        return self.client.auth_method is not None

    @property
    def client(self) -> PhysioNetClient:
        if self._client is None:
            self._client = PhysioNetClient(
                base_url=self.base_url, username=self.username, password=self.password, token=self.token
            )
        return self._client

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        if self._client is not None:
            self._client.close()


def _fetch(
    remote: _Remote,
    slug: str,
    requested: str,
    candidates: List[str],
    version: Optional[str],
    cache_dir: Optional[str],
    source: str,
    retries: int,
    verify: bool,
    tables_only: bool = False,
    show_progress: bool = True,
) -> Path:
    """Return the cached file for the one candidate path the project has."""
    _check_name(slug, "project")
    if version is None:
        version = _latest_version(remote, slug, retries=retries)
    _check_name(version, "version")

    cache = get_cache_dir(cache_dir)
    origin = _origin_folder(remote.base_url)
    manifest, restricted = _manifest(remote, cache, origin, slug, version, retries)
    name, expected_hash = _choose(manifest, requested, candidates, slug, version)
    if tables_only and _reader_for(name) is None:
        raise ValueError(
            f"{name} is not a supported table format. Use physionet.fetch() to get the file "
            f"and read it yourself. Supported: {', '.join(ext for ext, _ in TABLE_READERS)}"
        )

    target = cache / origin / slug / version / PurePosixPath(name)
    _refuse_symlinks(cache, target)
    if target.is_file() and (not verify or _verify_checksum(target, expected_hash)):
        return target

    # Download into a uniquely named folder, so parallel jobs fetching the same
    # file never write to one file; whichever finishes last replaces an
    # identical copy. The file keeps its own name, which the progress bar shows.
    target.parent.mkdir(parents=True, exist_ok=True)
    _refuse_symlinks(cache, target)
    staging = target.parent / f".download-{uuid.uuid4().hex}"
    staging.mkdir(mode=0o700)
    partial = staging / target.name
    try:
        try:
            source_type, source_base = _select_source(
                remote.client, slug, version, source, remote.username, verbose=False
            )
            if source_type == "s3":
                _download_file_s3(
                    source_base, f"{slug}/{version}/{name}", partial, expected_hash, show_progress=show_progress
                )
            else:
                _download_file(
                    f"{source_base}/{name}",
                    partial,
                    expected_hash,
                    remote.client.session,
                    retries=retries,
                    show_progress=show_progress,
                )
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise ConnectionError(
                f"Could not reach PhysioNet to download {name} from {slug} {version}, "
                f"and it is not cached at {target}. ({type(exc).__name__})"
            ) from None
        # Restricted data: only the owner may read it, even in a shared cache.
        # When it isn't known whether the project is open (a manifest cached by
        # an older version of this package), assume files fetched with
        # credentials are restricted.
        if restricted or (restricted is None and remote.has_credentials):
            os.chmod(partial, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(partial, target)
    finally:
        if partial.exists():
            partial.unlink()
        staging.rmdir()
    return target


def _latest_version(remote: _Remote, slug: str, retries: int = 3) -> str:
    try:
        return _resolve_version(remote.client, slug, None, retries=retries)
    except (requests.ConnectionError, requests.Timeout) as exc:
        raise ConnectionError(
            f"Could not reach PhysioNet to find the latest version of {slug}. "
            f"Pass version= to use files that are already cached. ({type(exc).__name__})"
        ) from None


def _download_manifest(
    remote: _Remote, slug: str, version: str, retries: int = 3
) -> Tuple[List[Tuple[str, str]], bool]:
    """
    Return the checksum list and whether the project is restricted.

    The list is first requested without credentials: if that works, the
    project is open. Only if it is refused are credentials used. Transient
    errors are retried as for downloads.
    """
    if remote.has_credentials:
        url = f"{remote.client.base_url}/files/{slug}/{version}/SHA256SUMS.txt"
        _configure_manifest_retries(remote.client, slug, version, retries)
        response = remote.client.session.get(url, timeout=remote.client.timeout, auth=_without_credentials)
        if response.status_code == 200:
            return _parse_manifest(response.text), False
        if response.status_code not in (401, 403):
            response.raise_for_status()
        return _get_file_manifest(remote.client, slug, version, retries), True
    return _get_file_manifest(remote.client, slug, version, retries), False


def _without_credentials(request):
    # Passing auth=None would fall back to the session's credentials.
    return request


def _manifest(
    remote: _Remote, cache: Path, origin: str, slug: str, version: str, retries: int = 3
) -> Tuple[Dict[str, str], Optional[bool]]:
    """
    Return {path: sha256} for a project version, caching the checksum list,
    and whether the project is restricted (None if not known).
    """
    cached = cache / origin / MANIFEST_FOLDER / slug / version / "SHA256SUMS.txt"
    access = cached.with_name(ACCESS_FILE)
    _refuse_symlinks(cache, cached)
    if cached.is_file():
        entries = _parse_cached_manifest(cached.read_text())
        _refuse_symlinks(cache, access)
        try:
            restricted = {"open": False, "restricted": True}.get(access.read_text().strip())
        except OSError:
            restricted = None
    else:
        try:
            entries, restricted = _download_manifest(remote, slug, version, retries)
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise ConnectionError(
                f"Could not reach PhysioNet to get the file list for {slug} {version}, and it is "
                f"not cached in {cache}. Load the file once while online, or check the cache folder. "
                f"({type(exc).__name__})"
            ) from None
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status == 404:
                raise NotFoundError(f"PhysioNet has no project {slug} version {version}") from exc
            if status in (401, 403):
                raise ForbiddenError(
                    f"Access to {slug} {version} was denied. Restricted datasets need a PhysioNet "
                    "account with access to the project: run `physionet login`, set PHYSIONET_TOKEN, "
                    "or pass username and password."
                ) from exc
            raise
        cached.parent.mkdir(parents=True, exist_ok=True)
        _refuse_symlinks(cache, cached)
        _refuse_symlinks(cache, access)
        for path, text in (
            (access, "restricted\n" if restricted else "open\n"),
            (cached, "".join(f"{checksum}  {name}\n" for name, checksum in entries)),
        ):
            partial = path.with_name(f".{path.name}.{uuid.uuid4().hex}.part")
            partial.write_text(text)
            os.replace(partial, path)
    # Skip any entry that could point outside the project folder.
    return {name: checksum for name, checksum in entries if _is_safe_path(name)}, restricted


def _parse_cached_manifest(text: str) -> List[Tuple[str, str]]:
    entries = []
    for line in text.splitlines():
        checksum, _, name = line.partition("  ")
        if checksum and name:
            entries.append((name, checksum))
    return entries


def _choose(
    manifest: Dict[str, str], requested: str, candidates: List[str], slug: str, version: str
) -> Tuple[str, str]:
    found = [name for name in candidates if name in manifest]
    if len(found) == 1:
        return found[0], manifest[found[0]]
    if len(found) > 1:
        raise ValueError(f"{requested} matches {', '.join(found)}; include the extension")

    message = f"{requested} is not a file in {slug} {version}."
    suggestions = get_close_matches(requested, list(manifest), n=3, cutoff=0.6)
    if suggestions:
        message += f" Did you mean: {', '.join(suggestions)}?"
    raise FileNotFoundError(message)


def _reader_for(name: str) -> Optional[Callable[..., pd.DataFrame]]:
    lower = name.lower()
    for extension, reader in TABLE_READERS:
        if lower.endswith(extension):
            return reader
    return None


def _clean_path(path: str) -> str:
    cleaned = str(path).strip().lstrip("/")
    if not _is_safe_path(cleaned):
        raise ValueError(f"{path!r} is not a valid path within a project")
    return cleaned


def _check_name(value: str, kind: str) -> None:
    if not isinstance(value, str) or not _NAME.match(value):
        raise ValueError(f"{value!r} is not a valid {kind} name")


def _origin_folder(base_url: str) -> str:
    """Name the cache folder for a server, e.g. physionet.org or http_localhost_8000."""
    parts = urlsplit(base_url)
    if not parts.hostname:
        raise ValueError(f"{base_url!r} is not a valid base URL")
    folder = parts.hostname.lower()
    if parts.port:
        folder += f"_{parts.port}"
    if parts.scheme.lower() != "https":
        folder = f"{parts.scheme.lower()}_{folder}"
    folder = re.sub(r"[^A-Za-z0-9.-]", "_", folder)
    return folder if _NAME.match(folder) else f"host_{folder}"


def _refuse_symlinks(cache: Path, path: Path) -> None:
    """Refuse a cache path if a symbolic link below the cache folder could redirect it."""
    current = cache
    for part in path.relative_to(cache).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing to use {current}: symbolic links are not allowed in the cache")
