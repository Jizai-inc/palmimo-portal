"""Install / update / delete job pipelines for the app tab (design doc 3.4).

Each pipeline function runs one whole job to completion, calling an
``on_step`` callback (default a no-op) before each step so a caller can
persist progress -- see :class:`~palmimo_portal.core.apps_job_runner.AppsJobRunner`,
which runs these on a background thread under
:meth:`~palmimo_portal.ports.StateStore.lock_apps`, held for the whole
pipeline. Installing is split into :func:`prepare_install_zip`/
:func:`prepare_install_git` (fetch the source and read its manifest -- the
only way to learn the app's declared ``name``) and :func:`commit_install`
(dependency sync -> swap -> register, the unbounded step): the runner executes
``prepare_*`` synchronously in the request, so ``GET /apps`` can show
``installing`` against the right name immediately, and backgrounds only
``commit_install``.

Only the truly OS/environment-dependent steps (subprocess ``git``, the
``palmimo-app-sync@`` job unit, ``statvfs``) go through injected ports
(:class:`~palmimo_portal.ports.GitPort`, :class:`~palmimo_portal.ports.SyncUnitPort`,
:class:`~palmimo_portal.ports.DiskPort`); dependency sync itself runs as
``palmimo-app`` inside that unit, never in this process (design doc 2.2b) --
renaming and removing directories *within* the app tree this module already
owns (``apps/<id>/``, ``.staging/``, ``.trash/``) is done directly with
``pathlib``/``shutil`` -- there is no meaningful fake for "rename a
directory", and every such call is exercised against a real ``tmp_path`` in
tests, not mocked.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import shutil
import stat
import time
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from palmimo_portal.core import apps as apps_core
from palmimo_portal.core.app_data import app_data_supported, remove_app_data
from palmimo_portal.core.app_translations import MAX_TRANSLATIONS_BYTES, parse_translation_file
from palmimo_portal.core.apps import (
    InvalidGitSourceError,
    app_namespace,
    host_owner_from_url,
    resolve_subdir,
    suggest_app_name,
    validate_git_subdir_shape,
)
from palmimo_portal.core.apps_assets import ASSETS_LOCK_TIMEOUT_SECONDS, prepare_display_assets
from palmimo_portal.core.apps_layout import LayoutPaths, resolve_layout
from palmimo_portal.core.apps_start_state import StartJobState
from palmimo_portal.core.apps_zip import UPLOAD_MAX_BYTES, extract_zip_to_staging
from palmimo_portal.core.legacy_official import is_retired_official
from palmimo_portal.core.manifest import (
    DEFAULT_MANIFEST_FILENAME,
    Manifest,
    ManifestValidationError,
    manifest_from_snapshot,
    manifest_snapshot,
    parse_manifest,
    validate_manifest_filename,
)
from palmimo_portal.core.os_group import apps_gid
from palmimo_portal.core.public_catalog import (
    PublicAppMismatchError,
    PublicCatalogCache,
    is_public_source,
    public_app_status,
)
from palmimo_portal.core.secrets import mask_authorization_lines
from palmimo_portal.ports import (
    DISPLAY_ASSET_SOURCE_MAX_BYTES,
    AppDataPort,
    AppEnvironmentPort,
    AppExistsError,
    AppJob,
    AppNotFoundError,
    AppRecord,
    AppRefKind,
    AppsDirUnavailableError,
    AppSource,
    AppsState,
    AppUnitPort,
    DiskFullError,
    DiskPort,
    DisplayAssetConverterPort,
    GitPort,
    InvalidAppDataRootError,
    InvalidManifestSourceError,
    JournalPort,
    PlatformPort,
    PublicCatalogApp,
    RunDirPort,
    SecretsStore,
    StateStore,
    SyncFailedError,
    SyncUnitPort,
    UvPort,
    purge_unit_name,
)
from palmimo_portal.settings import (
    BINDINGS_FILENAME,
    DEFAULT_APP_DATA_DIR,
    DEFAULT_APP_DATA_TRASH_DIR,
    DEFAULT_APPS_DIR,
    DEFAULT_RUN_DIR,
    DEFAULT_SECRETS_DIR,
)


if TYPE_CHECKING:
    from palmimo_portal.core.display_reconcile import DisplayReconciler


logger = logging.getLogger("palmimo_portal")


def _no_step(step: str) -> None:
    pass


def _no_record(record: AppRecord) -> None:
    pass


#: Reserved headroom beyond whatever a job is about to write, before a
#: precheck refuses with 507 `disk_full` (design doc 3.4).
INSTALL_DISK_RESERVE_BYTES = 500 * 1024 * 1024

#: Non-interactive, timeout-bounded git env (design doc 3.4): a stale or
#: revoked credential must fail fast, never hang on a prompt no one can answer.
_GIT_BASE_ENV: dict[str, str] = {"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true"}

_PYPROJECT_FILENAME = "pyproject.toml"
APP_PURGE_MIN_PLATFORM_VERSION = 15


@dataclass
class AppsJobContext:
    """Everything an install/update/delete job needs, gathered in one place."""

    apps_dir: Path
    uv_cache_dir: Path
    git: GitPort
    uv: UvPort
    sync_unit: SyncUnitPort
    journal: JournalPort
    disk: DiskPort
    secrets: SecretsStore
    now: Callable[[], float] = field(default=time.time)
    new_id: Callable[[], str] = field(default=apps_core.new_job_id)
    #: Only needed for :func:`_ensure_not_running_before_swap`'s update/delete TOCTOU recheck
    #: (design doc 3.5) -- ``None`` in tests that never exercise an update/delete swap skips
    #: the recheck rather than requiring every caller to wire a state store and app-unit port.
    app_unit: AppUnitPort | None = None
    state: StateStore | None = None
    #: Only needed by :func:`purge_app_files` to remove a deleted app's run directory --
    #: ``None`` in tests that never exercise delete skips that cleanup.
    run_dir: RunDirPort | None = None
    public_catalog_cache: PublicCatalogCache | None = None
    public_catalog_url: str | None = None
    app_environment: AppEnvironmentPort | None = None
    asset_converter: DisplayAssetConverterPort | None = None
    app_data_dir: Path = DEFAULT_APP_DATA_DIR
    app_data_trash_dir: Path = DEFAULT_APP_DATA_TRASH_DIR
    app_data: AppDataPort | None = None
    platform: PlatformPort | None = None
    bindings_path: Path = DEFAULT_SECRETS_DIR / BINDINGS_FILENAME
    run_dir_root: Path = DEFAULT_RUN_DIR
    app_data_roots_valid: bool = True
    display_reconcile: DisplayReconciler | None = None
    start_jobs: StartJobState = field(default_factory=StartJobState)

    @property
    def project_environment(self) -> AppEnvironmentPort:
        assert self.app_environment is not None
        return self.app_environment

    @property
    def app_data_port(self) -> AppDataPort:
        assert self.app_data is not None
        return self.app_data

    @property
    def staging_dir(self) -> Path:
        return self.apps_dir / ".staging"

    @property
    def trash_dir(self) -> Path:
        return self.apps_dir / ".trash"

    def app_dir(self, name: str) -> Path:
        return self.apps_dir / name


#: `TimeoutStartSec` on `palmimo-app-sync@.service` (design doc 2.2b) -- the wait budget matches.
SYNC_TIMEOUT_SECONDS = 1800.0

_SYNC_JOURNAL_TAIL_LINES = 20
_SYNC_UNIT_TEMPLATE = "palmimo-app-sync@{name}.service"


def sync_unit_name(instance: str) -> str:
    """Return the ``palmimo-app-sync@<instance>.service`` unit string for a staging instance."""
    return _SYNC_UNIT_TEMPLATE.format(name=instance)


def _prepare_staging_for_sync(staging_container: Path) -> None:
    """Set ``user:palmimo-apps`` group ownership and setgid ``2775`` so ``palmimo-app`` can write here.

    Skips silently when the ``palmimo-apps`` group does not resolve on this
    host (design doc 2.2b) -- a dev machine with no such group configured.
    """
    gid = apps_gid()
    if gid is not None:
        with contextlib.suppress(OSError):
            os.chown(staging_container, -1, gid)
    with contextlib.suppress(OSError):
        staging_container.chmod(stat.S_ISGID | 0o775)


def _lock_exists(project: Path, clone_root: Path) -> bool:
    """Whether ``project`` or an ancestor up to ``clone_root`` already has a ``uv.lock``.

    uv resolves a workspace member against the lock at the workspace root,
    which sits above ``project`` when ``clone_root`` turns out to be a
    workspace and ``project`` one of its members.
    """
    candidate = project.resolve()
    root = clone_root.resolve()
    while True:
        if (candidate / "uv.lock").is_file():
            return True
        if candidate == root:
            return False
        candidate = candidate.parent


def _sync_dependencies(
    ctx: AppsJobContext,
    instance: str,
    app_id: str,
    staging_container: Path,
    layout: LayoutPaths,
    clone_root: Path,
    requires_python: str | None,
) -> bool:
    """Sync ``layout.project``'s dependencies through the ``palmimo-app-sync@<instance>`` unit (design doc 2.2b).

    Runs as ``palmimo-app``, never the Portal's own uid -- an untrusted
    ``pyproject.toml``'s build backend or path dependencies must not run
    with the Portal's privileges. Returns whether no ``uv.lock`` existed
    yet (the helper then generates one).

    Swaps ``uv_cache_dir/<app_id>`` into the staging tree as ``.uv-cache``
    for the duration of the sync and back out afterward (design doc 3.10) --
    the cache is per app id so one app's sync can never read wheels another
    app's build backend placed there.

    Raises:
        SyncFailedError: the unit did not finish successfully.
    """
    if requires_python is not None and ctx.uv.find_system_python(requires_python) is None:
        ctx.uv.install_python(requires_python)

    persistent_cache = ctx.uv_cache_dir / app_id
    staged_cache = staging_container / ".uv-cache"
    if staged_cache.exists() or staged_cache.is_symlink():
        raise InvalidManifestSourceError(f"app source reserves internal cache path: {staged_cache}")
    ctx.uv_cache_dir.mkdir(parents=True, exist_ok=True)
    if persistent_cache.is_symlink():
        raise InvalidManifestSourceError(f"app uv cache is a symlink: {persistent_cache}")
    if persistent_cache.exists() and not persistent_cache.is_dir():
        raise InvalidManifestSourceError(f"app uv cache is not a directory: {persistent_cache}")
    persistent_cache.mkdir(parents=True, exist_ok=True)
    _prepare_cache_for_sync(persistent_cache)
    persistent_cache.rename(staged_cache)
    _prepare_cache_for_sync(staged_cache)
    try:
        result = _run_sync_dependencies(ctx, instance, staging_container, layout, clone_root)
    except SyncUnitContainmentError:
        # The unit may still be writing into the staged cache; it stays with the staging tree.
        raise
    except BaseException:
        # A raise here (e.g. from rename()) replaces a real SyncFailedError from the try block above.
        _restore_persistent_cache(staged_cache, persistent_cache)
        raise
    _restore_persistent_cache(staged_cache, persistent_cache)
    return result


def _restore_persistent_cache(staged_cache: Path, persistent_cache: Path) -> None:
    if not staged_cache.exists():
        persistent_cache.mkdir(parents=True, exist_ok=True)
        return
    if persistent_cache.exists():
        logger.warning("app uv cache reappeared during sync; discarding stale copy at %s", persistent_cache)
        shutil.rmtree(persistent_cache, ignore_errors=True)
    staged_cache.rename(persistent_cache)


def _prepare_cache_for_sync(path: Path) -> None:
    gid = apps_gid()
    if gid is not None:
        with contextlib.suppress(OSError):
            os.chown(path, -1, gid)
    with contextlib.suppress(OSError):
        path.chmod(stat.S_ISGID | 0o775)


def _write_reserved_json(path: Path, data: object) -> None:
    """Write ``data`` as JSON to ``path``, refusing to follow or replace anything already there.

    ``path`` sits inside a fetched (possibly untrusted) tree -- a repository
    could place its own file, or a symlink, exactly where Portal is about to
    write. ``O_EXCL`` refuses any existing entry outright; ``O_NOFOLLOW`` is
    defense in depth against a symlink swapped in between the check and the
    open.

    Raises:
        InvalidManifestSourceError: ``path`` already exists.
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    except OSError as error:
        raise InvalidManifestSourceError(f"app source reserves internal path: {path}") from error
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data))


class SyncUnitContainmentError(Exception):
    """Raised when a failed sync unit could not be confirmed inactive."""


def _contain_sync_unit(ctx: AppsJobContext, instance: str, cause: Exception) -> None:
    try:
        ctx.sync_unit.stop(instance)
        still_active = instance in ctx.sync_unit.list_active_instances()
    except Exception as error:
        _log_uncontained(instance, str(error))
        raise SyncUnitContainmentError(f"could not stop sync unit {instance}: {error}") from cause
    if still_active:
        _log_uncontained(instance, "still active after stop")
        raise SyncUnitContainmentError(f"sync unit {instance} is still active") from cause


def _log_uncontained(instance: str, reason: str) -> None:
    logger.error(
        "apps: sync unit instance=%s could not be confirmed stopped (%s); "
        "app jobs and app starts stay blocked until the Portal restarts",
        instance,
        reason,
    )


def _run_sync_dependencies(
    ctx: AppsJobContext,
    instance: str,
    staging_container: Path,
    layout: LayoutPaths,
    clone_root: Path,
) -> bool:
    """Run untrusted project dependency hooks inside the restricted sync unit.

    ``sync.json`` carries no ``requires-python`` -- the on-device ``app-sync``
    helper (palmimo-image) reads it straight from the project's own
    ``pyproject.toml`` rather than trusting a value from Portal. The
    interpreter search/install (design doc 3.10, shared Python) still
    happens here, before the unit starts, so the sync unit itself never
    needs the requirement passed to it.
    """
    _prepare_staging_for_sync(staging_container)
    lock_generated = not _lock_exists(layout.project, clone_root)
    sync_spec = {
        "project": str(layout.project),
        "frozen": not lock_generated,
        "relocatable": True,
    }
    _write_reserved_json(staging_container / "sync.json", sync_spec)
    ctx.sync_unit.start(instance)
    contained = False
    try:
        status = ctx.sync_unit.wait(instance, timeout_s=SYNC_TIMEOUT_SECONDS)
        contained = True
    except Exception as error:
        _contain_sync_unit(ctx, instance, error)
        contained = True
        raise
    finally:
        if contained:
            (staging_container / "sync.json").unlink(missing_ok=True)
    if status.result != "success" or status.exec_main_status != 0:
        raise SyncFailedError(instance, status.result, status.exec_main_status, _sync_journal_tail(ctx, instance))
    return lock_generated


def _sync_journal_tail(ctx: AppsJobContext, instance: str) -> str:
    page = ctx.journal.read(unit=sync_unit_name(instance), cursor=None, lines=_SYNC_JOURNAL_TAIL_LINES)
    return mask_authorization_lines("\n".join(entry.message for entry in page.entries))


def git_env(ctx: AppsJobContext, url: str) -> dict[str, str]:
    """Build the git subprocess env for ``url``, injecting a registered credential if one matches.

    Never puts the token in argv (design doc 4.2) -- ``GIT_CONFIG_VALUE_0``
    carries it as an ``Authorization`` header value instead, scoped to the
    URL's own host via ``GIT_CONFIG_KEY_0``.
    """
    env = dict(_GIT_BASE_ENV)
    host_owner = host_owner_from_url(url)
    if host_owner is None:
        return env
    token = ctx.secrets.get_git_credential(host_owner)
    if token is None:
        return env
    parsed = urlparse(url)
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = f"http.https://{parsed.netloc}/.extraheader"
    env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {encoded}"
    return env


def _check_disk_space(ctx: AppsJobContext, extra_bytes: int) -> None:
    required = extra_bytes + INSTALL_DISK_RESERVE_BYTES
    try:
        free = ctx.disk.free_bytes(ctx.apps_dir)
    except OSError as error:
        raise AppsDirUnavailableError(str(error)) from error
    if free < required:
        raise DiskFullError(f"{free} bytes free, need at least {required} bytes")


def _read_manifest(
    project_dir: Path,
    manifest_filename: str = DEFAULT_MANIFEST_FILENAME,
    *,
    app_environment: AppEnvironmentPort,
    source_root: Path | None = None,
) -> Manifest:
    root = project_dir if source_root is None else source_root
    content = _read_required_project_file(project_dir, manifest_filename, app_environment, root)

    def read_include(path: str) -> str:
        try:
            content = app_environment.read_project_asset(project_dir, path, 65_537, root=root)
            if len(content) > 65_536:
                raise ValueError("asset include exceeds 64 KiB")
            return content.decode("utf-8")
        except (OSError, ValueError) as error:
            raise ManifestValidationError([f"invalid asset include: {error}"]) from error

    manifest = parse_manifest(content.decode("utf-8"), read_include=read_include)
    for asset in manifest.assets.values():
        try:
            app_environment.read_project_asset(
                project_dir, asset.file, 0, root=root, max_size=DISPLAY_ASSET_SOURCE_MAX_BYTES
            )
        except OSError as error:
            raise ManifestValidationError([f"invalid asset source {asset.file!r}: {error}"]) from error
    return replace(manifest, translations=_read_translations(project_dir, manifest_filename, app_environment, root))


def _read_translations(
    project_dir: Path, manifest_filename: str, environment: AppEnvironmentPort, root: Path
) -> dict[str, dict[str, str]]:
    try:
        content = environment.read_project_file(
            project_dir / f"{manifest_filename}.i18n.json", root=root, limit=MAX_TRANSLATIONS_BYTES + 1
        )
        if len(content) > MAX_TRANSLATIONS_BYTES:
            return {}
        return parse_translation_file(content.decode("utf-8"))
    except (OSError, ValueError, ManifestValidationError):
        return {}


def _fetch_git_source(
    ctx: AppsJobContext,
    *,
    url: str,
    ref: str,
    ref_kind: AppRefKind,
    subdir: str | None,
    manifest: str | None,
    dest: Path,
) -> str:
    return ctx.git.clone_shallow(url, ref, ref_kind, dest, env=git_env(ctx, url))


def _manifest_filename_for(source: AppSource) -> str:
    return source.manifest or DEFAULT_MANIFEST_FILENAME


def _stored_manifest(resolved_manifest_filename: str) -> str | None:
    """The value an :class:`AppSource` stores for a resolved manifest filename -- ``None`` for the default."""
    return None if resolved_manifest_filename == DEFAULT_MANIFEST_FILENAME else resolved_manifest_filename


def _read_required_project_file(
    project_dir: Path, filename: str, environment: AppEnvironmentPort, root: Path, *, limit: int | None = None
) -> bytes:
    try:
        return environment.read_project_file(project_dir / filename, root=root, limit=limit)
    except (FileNotFoundError, NotADirectoryError) as error:
        raise InvalidManifestSourceError(f"{filename} not found in {project_dir}") from error


def _check_pyproject(ctx: AppsJobContext, project_dir: Path) -> None:
    _read_required_project_file(project_dir, _PYPROJECT_FILENAME, ctx.project_environment, ctx.staging_dir, limit=0)


def _read_requires_python(ctx: AppsJobContext, project_dir: Path) -> str | None:
    try:
        content = ctx.project_environment.read_project_file(project_dir / _PYPROJECT_FILENAME, root=ctx.staging_dir)
        data = tomllib.loads(content.decode("utf-8"))
    except (OSError, tomllib.TOMLDecodeError, ManifestValidationError):
        return None
    project = data.get("project")
    if not isinstance(project, dict):
        return None
    requirement = project.get("requires-python")
    return requirement if isinstance(requirement, str) else None


def _chmod_group_rwx(root: Path) -> None:
    """Set ``g+rwX`` (dirs also setgid, i.e. ``2775``) recursively on the Portal-owned fetched tree.

    Runs *before* the ``palmimo-app-sync@`` unit is started, never after
    (design doc 2.2b): sync writes files as ``palmimo-app``, and a chmod
    afterward would ``EPERM`` on anything it created. Setgid on every
    directory means a file the unit creates under ``root`` also lands in
    the ``palmimo-apps`` group without a separate recursive chown.
    Rejects any symlink the same way :mod:`~palmimo_portal.core.apps_zip`
    already rejects one in a zip upload: ``Path.chmod``'s default
    ``follow_symlinks=True`` would silently chmod whatever arbitrary path
    the symlink's target names, which a git checkout (unlike a validated
    zip) is under no obligation to keep inside the clone.

    Raises:
        InvalidManifestSourceError: ``root`` or any entry under it is a symlink.
    """
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            raise InvalidManifestSourceError(f"app source contains a symlink: {path}")
        mode = path.stat().st_mode
        extra = stat.S_IRGRP | stat.S_IWGRP
        if mode & stat.S_IXUSR or path.is_dir():
            extra |= stat.S_IXGRP
        if path.is_dir():
            extra |= stat.S_ISGID
        path.chmod(mode | extra, follow_symlinks=False)


class AppRunningAtSwapError(Exception):
    """Raised when a start slipped in between an update/delete job's own prechecks and its swap.

    :func:`~palmimo_portal.core.apps_start.start_app` refuses 409
    ``app_job_in_progress`` for *this* app while a job is recorded against
    it, but the job itself only learned that at the start of its own
    (possibly long) fetch/sync -- :func:`_ensure_not_running_before_swap`
    re-checks immediately before the rename that would touch a running
    app's files, under ``run.lock`` so a start cannot interleave between
    the check and the rename. ``str(error)`` is ``"app_running"``, the job
    ``error`` field a caller persists as-is.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__("app_running")


def _ensure_not_running_before_swap(ctx: AppsJobContext, name: str) -> AbstractContextManager[None]:
    """Acquire ``run.lock`` and confirm ``name``'s unit is not active, held through the caller's swap.

    A no-op (returns a null context manager) when ``ctx.app_unit``/``ctx.state``
    are unset. Raises :class:`AppRunningAtSwapError` if occupied, releasing
    the lock first.

    Raises:
        AppRunningAtSwapError: ``name``'s unit is active/activating/deactivating.
        RunLockTimeoutError: ``run.lock`` is already held (a start/stop/autostart in flight).
    """
    if ctx.app_unit is None or ctx.state is None:
        return contextlib.nullcontext()
    from palmimo_portal.core.apps_start import RUNNING_ACTIVE_STATES

    lock_cm = ctx.state.lock_run()
    lock_cm.__enter__()
    try:
        if ctx.app_unit.status(name).active_state in RUNNING_ACTIVE_STATES:
            raise AppRunningAtSwapError(name)
    except BaseException:
        lock_cm.__exit__(None, None, None)
        raise
    return lock_cm


_DIRECTORY_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _make_directory_writable(fd: int) -> None:
    with contextlib.suppress(OSError):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
            os.fchmod(fd, stat.S_IMODE(info.st_mode) | 0o700)


def _retry_remove(target: Path, failed: Path, function: Callable[..., object], error: OSError) -> None:
    parts = failed.relative_to(target.parent).parts
    # O_NOFOLLOW protects one component at a time.
    with contextlib.ExitStack() as directories:
        parent = os.open(target.parent, _DIRECTORY_OPEN_FLAGS)
        directories.callback(os.close, parent)
        for component in parts[:-1]:
            parent = os.open(component, _DIRECTORY_OPEN_FLAGS, dir_fd=parent)
            directories.callback(os.close, parent)
        if len(parts) > 1:
            _make_directory_writable(parent)
        name = parts[-1]
        with contextlib.suppress(OSError):
            directory = os.open(name, _DIRECTORY_OPEN_FLAGS, dir_fd=parent)
            directories.callback(os.close, directory)
            _make_directory_writable(directory)

        if function in (os.unlink, os.rmdir):
            function(name, dir_fd=parent)
        elif function in (os.open, os.scandir, os.lstat):
            # The walker cannot resume a subtree from the result of a retried open or scan.
            shutil.rmtree(name, dir_fd=parent)
        else:
            raise error


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        errors: list[OSError] = []

        def onerror(function: Callable[..., object], name: str, error: BaseException) -> None:
            if not isinstance(error, OSError):
                raise error
            try:
                _retry_remove(path, Path(name), function, error)
            except OSError as retry_error:
                errors.append(retry_error)

        shutil.rmtree(path, onexc=onerror)
        if path.exists() or path.is_symlink():
            raise errors[0] if errors else OSError(f"could not remove {path}")
    else:
        path.unlink()


def purge_path(ctx: AppsJobContext, path: Path) -> str | None:
    """Purge a direct child of ``.staging`` or ``.trash`` and return any leftover's current path.

    Raises ``ValueError`` for any other path. Rename such entries into trash before purging.
    """
    if path.parent not in (ctx.staging_dir, ctx.trash_dir):
        raise ValueError(f"refusing to purge a path outside .staging/.trash: {path}")
    if not path.exists() and not path.is_symlink():
        return None
    try:
        _remove(path)
        return None
    except OSError:
        pass

    installed = ctx.platform.read_installed() if ctx.platform is not None else None
    use_purge_unit = installed is not None and installed.version >= APP_PURGE_MIN_PLATFORM_VERSION
    if use_purge_unit and ctx.trash_dir != DEFAULT_APPS_DIR / ".trash":
        logger.warning("apps: purge left a leftover path=%s outside the purge unit's trash directory", path)
        return str(path)

    if use_purge_unit or path.parent == ctx.staging_dir:
        # Platform 14 grants app-sync write access to trash, so existing names need not be valid tokens.
        moved_path = ctx.trash_dir / ctx.new_id()
        try:
            ctx.trash_dir.mkdir(parents=True, exist_ok=True)
            path.rename(moved_path)
        except OSError as error:
            logger.warning("apps: could not move purge target into trash path=%s: %s", path, error)
            return str(path)
        path = moved_path

    if use_purge_unit:
        unit = purge_unit_name("app", path.name)
        try:
            ctx.sync_unit.purge_app(path.name)
        except Exception as error:
            logger.warning("apps: purge request failed path=%s unit=%s: %s", path, unit, error)
    else:
        unit = _purge_with_sync(ctx, path)

    if path.exists() or path.is_symlink():
        logger.warning("apps: purge left a leftover path=%s unit=%s", path, unit)
        return str(path)
    return None


def _purge_with_sync(ctx: AppsJobContext, path: Path) -> str:
    instance = f"purge-{ctx.new_id()}"
    staging_container = ctx.staging_dir / instance
    staging_container.mkdir(parents=True, exist_ok=True)
    _prepare_staging_for_sync(staging_container)
    contained = False
    try:
        _write_reserved_json(staging_container / "sync.json", {"purge": str(path)})
        ctx.sync_unit.start(instance)
        ctx.sync_unit.wait(instance, timeout_s=SYNC_TIMEOUT_SECONDS)
        contained = True
    except Exception as error:
        try:
            ctx.sync_unit.stop(instance)
        except Exception as stop_error:
            logger.warning("apps: could not stop failed purge unit instance=%s: %s", instance, stop_error)
        else:
            contained = True
        logger.warning("apps: purge request failed path=%s: %s", path, error)
    finally:
        if contained:
            shutil.rmtree(staging_container, ignore_errors=True)
    return sync_unit_name(instance)


def read_manifest_for_app(ctx: AppsJobContext, record: AppRecord) -> Manifest:
    """Return the validated manifest captured when this app was installed or updated."""
    tree = ctx.app_dir(record.id)
    manifest = manifest_from_snapshot(record.manifest) if record.manifest is not None else None
    try:
        subdir = validate_git_subdir_shape(record.source.subdir)
    except InvalidGitSourceError as error:
        if manifest is not None:
            return manifest
        raise InvalidManifestSourceError(str(error)) from error
    if manifest is not None:
        if ctx.app_environment is None:
            return manifest
        return replace(
            manifest,
            translations=_read_translations(
                tree / (subdir or ""), _manifest_filename_for(record.source), ctx.app_environment, ctx.apps_dir
            ),
        )
    # Persisted legacy ledgers are rejected by the state adapter.
    return _read_manifest(
        tree / (subdir or ""),
        _manifest_filename_for(record.source),
        app_environment=ctx.project_environment,
        source_root=ctx.apps_dir,
    )


def _upload_size(upload: bytes | Path) -> int:
    return len(upload) if isinstance(upload, bytes) else upload.stat().st_size


def preview_zip(ctx: AppsJobContext, upload: bytes | Path, manifest_filename: str | None = None) -> Manifest:
    """Fetch, extract, and validate a zip upload without installing it. Discards the staging tree.

    ``upload`` as a :class:`Path` (already streamed to disk by the API
    layer -- design doc 3.4) is read from there instead of held in memory.
    """
    if _upload_size(upload) > UPLOAD_MAX_BYTES:
        raise InvalidManifestSourceError(f"upload exceeds the {UPLOAD_MAX_BYTES // (1024 * 1024)} MB size cap")
    resolved_manifest = validate_manifest_filename(manifest_filename)
    staging_container = ctx.staging_dir / ctx.new_id()
    try:
        install_root = extract_zip_to_staging(upload, staging_container, manifest_filename=resolved_manifest)
        manifest = _read_manifest(
            install_root, resolved_manifest, app_environment=ctx.project_environment, source_root=ctx.staging_dir
        )
        _check_pyproject(ctx, install_root)
        return manifest
    finally:
        purge_path(ctx, staging_container)


def preview_git(
    ctx: AppsJobContext,
    *,
    url: str,
    ref: str,
    ref_kind: AppRefKind,
    subdir: str | None = None,
    manifest_filename: str | None = None,
) -> Manifest:
    """Shallow-clone, then validate, a git source without installing it. Discards the staging tree."""
    resolved_manifest = validate_manifest_filename(manifest_filename)
    staging_container = ctx.staging_dir / ctx.new_id()
    try:
        _fetch_git_source(
            ctx,
            url=url,
            ref=ref,
            ref_kind=ref_kind,
            subdir=subdir,
            manifest=_stored_manifest(resolved_manifest),
            dest=staging_container,
        )
        resolve_subdir(staging_container, subdir)
        project = staging_container / (subdir or "")
        manifest = _read_manifest(
            project,
            resolved_manifest,
            app_environment=ctx.project_environment,
            source_root=ctx.staging_dir,
        )
        _check_pyproject(ctx, project)
        return manifest
    finally:
        purge_path(ctx, staging_container)


@dataclass(frozen=True)
class PreparedInstall:
    """The fast, synchronous half of an install: a fetched source with its manifest already read.

    Returned by :func:`prepare_install_zip`/:func:`prepare_install_git` so a
    caller learns the app's declared ``name`` (and can reject an
    already-installed one, or show ``installing`` against the right name)
    before handing the slow half (:func:`commit_install`) to a background thread.
    """

    job_id: str
    manifest: Manifest
    install_root: Path
    project_dir: Path
    staging_container: Path
    source: AppSource
    commit: str | None
    requires_python: str | None = None
    app_id: str | None = None
    public_app: PublicCatalogApp | None = None


def prepare_install_zip(
    ctx: AppsJobContext, upload: bytes | Path, job_id: str | None = None, manifest_filename: str | None = None
) -> PreparedInstall:
    """Fetch, extract, and validate a zip upload -- the fast half of :func:`install_zip`.

    ``upload`` as a :class:`Path` (already streamed to disk by the API
    layer -- design doc 3.4) is read from there instead of held in memory.

    Raises:
        InvalidManifestSourceError: the upload is oversized or fails
            extraction/validation (see :mod:`palmimo_portal.core.apps_zip`).
        DiskFullError: not enough free space for the upload plus the reserve.
    """
    upload_size = _upload_size(upload)
    if upload_size > UPLOAD_MAX_BYTES:
        raise InvalidManifestSourceError(f"upload exceeds the {UPLOAD_MAX_BYTES // (1024 * 1024)} MB size cap")
    resolved_manifest = validate_manifest_filename(manifest_filename)
    _check_disk_space(ctx, upload_size)
    job_id = job_id or ctx.new_id()
    staging_container = ctx.staging_dir / job_id
    try:
        install_root = extract_zip_to_staging(upload, staging_container, manifest_filename=resolved_manifest)
        manifest = _read_manifest(
            install_root, resolved_manifest, app_environment=ctx.project_environment, source_root=ctx.staging_dir
        )
        _check_pyproject(ctx, install_root)
    except BaseException:
        purge_path(ctx, staging_container)
        raise
    return PreparedInstall(
        job_id=job_id,
        manifest=manifest,
        install_root=install_root,
        project_dir=install_root,
        staging_container=staging_container,
        source=AppSource(type="zip", manifest=_stored_manifest(resolved_manifest)),
        commit=None,
        requires_python=_read_requires_python(ctx, install_root),
    )


def prepare_install_git(
    ctx: AppsJobContext,
    *,
    url: str,
    ref: str,
    ref_kind: AppRefKind,
    subdir: str | None = None,
    job_id: str | None = None,
    manifest_filename: str | None = None,
) -> PreparedInstall:
    """Shallow-clone and validate a git source -- the fast half of :func:`install_git`.

    Raises:
        DiskFullError: not enough free space for the reserve.
        InvalidManifestSourceError / ManifestValidationError: the clone
            fails validation.
    """
    return _prepare_install_git_source(
        ctx,
        AppSource(
            type="git",
            url=url,
            ref=ref,
            ref_kind=ref_kind,
            subdir=subdir,
            manifest=_stored_manifest(validate_manifest_filename(manifest_filename)),
        ),
        job_id,
    )


def prepare_install_public(ctx: AppsJobContext, app: PublicCatalogApp) -> PreparedInstall:
    source = replace(app.source, public_app_id=app.public.app_id)
    prepared = _prepare_install_git_source(ctx, source, None)
    try:
        if set(prepared.manifest.devices) != set(app.devices) or {
            name: spec.required for name, spec in prepared.manifest.env.items()
        } != {name: spec.required for name, spec in app.env.items()}:
            raise PublicAppMismatchError("public_app_mismatch")
    except BaseException:
        purge_path(ctx, prepared.staging_container)
        raise
    return replace(prepared, public_app=app)


def _clone_app_source(ctx: AppsJobContext, source: AppSource, dest: Path) -> str:
    assert source.url is not None and source.ref is not None and source.ref_kind is not None
    if source.public_app_id:
        assert source.commit is not None
        return ctx.git.clone_commit_shallow(source.url, source.commit, dest)
    return _fetch_git_source(
        ctx,
        url=source.url,
        ref=source.ref,
        ref_kind=source.ref_kind,
        subdir=source.subdir,
        manifest=source.manifest,
        dest=dest,
    )


def _prepare_install_git_source(ctx: AppsJobContext, source: AppSource, job_id: str | None) -> PreparedInstall:
    resolved_manifest = _manifest_filename_for(source)
    _check_disk_space(ctx, 0)
    job_id = job_id or ctx.new_id()
    staging_container = ctx.staging_dir / job_id
    try:
        commit = _clone_app_source(ctx, source, staging_container)
        project_dir = resolve_subdir(staging_container, source.subdir)
        project = staging_container / (source.subdir or "")
        manifest = _read_manifest(
            project,
            resolved_manifest,
            app_environment=ctx.project_environment,
            source_root=ctx.staging_dir,
        )
        _check_pyproject(ctx, project)
    except BaseException:
        purge_path(ctx, staging_container)
        raise
    return PreparedInstall(
        job_id=job_id,
        manifest=manifest,
        install_root=staging_container,
        project_dir=project_dir,
        staging_container=staging_container,
        source=source,
        commit=commit,
        requires_python=_read_requires_python(ctx, project),
    )


def commit_install(
    ctx: AppsJobContext,
    state: AppsState,
    prepared: PreparedInstall,
    started: float,
    on_step: Callable[[str], None] = _no_step,
    *,
    on_registered: Callable[[AppRecord], None] = _no_record,
) -> tuple[AppsState, AppRecord]:
    """Sync, swap, and register a :class:`PreparedInstall` -- the slow half, safe to run in the background.

    Raises:
        AppExistsError: ``prepared.app_id`` is already installed.
    """
    app_id = prepared.app_id
    if app_id is None and prepared.public_app is not None:
        app_id = apps_core.app_id_from_public_catalog(prepared.public_app, state)
    if app_id is None:
        namespace = app_namespace(prepared.source.type, prepared.source.url)
        app_id = f"{namespace}.{suggest_app_name(namespace, prepared.manifest.name, state)}"
    if app_id in state.apps:
        raise AppExistsError(app_id)
    ctx.secrets.delete_bindings(app_id)
    if app_data_supported(ctx):
        remove_app_data(ctx, ctx.app_data_dir / app_id)
    leftover_cache = _purge_uv_cache(ctx, app_id)
    if leftover_cache is not None:
        raise OSError(f"could not remove stale uv cache: {leftover_cache}")
    on_step("sync")
    layout = resolve_layout(prepared.install_root, prepared.source.subdir)
    _chmod_group_rwx(prepared.project_dir)
    lock_generated = _sync_dependencies(
        ctx,
        prepared.job_id,
        app_id,
        prepared.staging_container,
        layout,
        prepared.install_root,
        prepared.requires_python,
    )
    with prepare_display_assets(
        ctx,
        prepared.manifest,
        prepared.install_root / (prepared.source.subdir or ""),
        had_assets=False,
        on_step=on_step,
        source_root=ctx.staging_dir,
    ) as (need, directory):
        on_step("swap")
        dest = ctx.app_dir(app_id)
        prepared.install_root.rename(dest)
        job = AppJob(
            id=prepared.job_id,
            kind="install",
            state="done",
            step="register",
            error=None,
            started_at=started,
            finished_at=ctx.now(),
            display_name=prepared.manifest.name,
            lock_generated=lock_generated,
        )
        record = AppRecord(
            name=prepared.manifest.name,
            source=replace(prepared.source, commit=prepared.commit),
            installed_at=ctx.now(),
            params={},
            autostart=False,
            last_job=job,
            manifest=manifest_snapshot(prepared.manifest),
            requires_python=prepared.requires_python,
            id=app_id,
            display_firmware=need,
        )
        try:
            ctx.disk.sync_directory(dest.parent)
            ctx.disk.sync_directory(prepared.install_root.parent)
            on_step("register")
            on_registered(record)
        except Exception:
            _reserve_display_reconcile(ctx, app_id)
            if not _job_record_was_written(ctx, app_id, prepared.job_id):
                dest.rename(prepared.install_root)
                ctx.disk.sync_directory(dest.parent)
                ctx.disk.sync_directory(prepared.install_root.parent)
            raise
        record = _finish_job_display_assets(ctx, record, directory, on_registered)
        return AppsState(apps={**state.apps, app_id: record}), record


def install_zip(
    ctx: AppsJobContext,
    state: AppsState,
    upload: bytes,
    manifest_filename: str | None = None,
    on_step: Callable[[str], None] = _no_step,
) -> tuple[AppsState, AppRecord]:
    """Install an app from a zip upload, synchronously: :func:`prepare_install_zip` then :func:`commit_install`."""
    started = ctx.now()
    on_step("fetch")
    prepared = prepare_install_zip(ctx, upload, manifest_filename=manifest_filename)
    try:
        on_step("validate")
        return commit_install(ctx, state, prepared, started, on_step)
    finally:
        purge_path(ctx, prepared.staging_container)


def install_git(
    ctx: AppsJobContext,
    state: AppsState,
    *,
    url: str,
    ref: str,
    ref_kind: AppRefKind,
    subdir: str | None = None,
    manifest_filename: str | None = None,
    on_step: Callable[[str], None] = _no_step,
) -> tuple[AppsState, AppRecord]:
    """Install an app from a git source, synchronously: :func:`prepare_install_git` then :func:`commit_install`."""
    started = ctx.now()
    on_step("fetch")
    prepared = prepare_install_git(
        ctx, url=url, ref=ref, ref_kind=ref_kind, subdir=subdir, manifest_filename=manifest_filename
    )
    try:
        on_step("validate")
        return commit_install(ctx, state, prepared, started, on_step)
    finally:
        # A no-op once `install_root.rename(dest)` has already moved this
        # path away -- `shutil.rmtree` on a missing path is not an error.
        purge_path(ctx, prepared.staging_container)


def update_git(
    ctx: AppsJobContext,
    state: AppsState,
    name: str,
    *,
    job_id: str | None = None,
    started: float | None = None,
    on_step: Callable[[str], None] = _no_step,
    on_registered: Callable[[AppRecord], None] = _no_record,
    prepared: PreparedInstall | None = None,
) -> tuple[AppsState, AppRecord]:
    """Stage the selected git version and swap it in after dependency sync.

    Sync runs on the staged clone, *before* the swap -- a failure here
    never touches the live tree (design doc 3.4: in-place update was
    rejected precisely because a failure mid-sync would leave the running
    ``.venv`` half-written).

    Raises:
        AppNotFoundError: no app named ``name`` is installed.
        InvalidManifestSourceError: ``name`` is not git-sourced.
        DiskFullError: not enough free space for the reserve.
    """
    record = state.apps.get(name)
    if record is None:
        raise AppNotFoundError(name)
    if record.source.type != "git":
        raise InvalidManifestSourceError(f"app {name!r} is not git-sourced; update is git-only")
    assert record.source.url is not None and record.source.ref is not None and record.source.ref_kind is not None

    _check_disk_space(ctx, 0)
    job_id = job_id or ctx.new_id()
    started = started if started is not None else ctx.now()
    staging_container = ctx.staging_dir / job_id
    retired = is_retired_official(record)
    if is_public_source(record) and not retired and prepared is None:
        raise ValueError("public updates require a confirmed prepared source")
    if prepared is not None:
        staging_container = prepared.staging_container
        target_source = prepared.source
    else:
        target_source = record.source
    uncontained = False
    swapped = False
    try:
        on_step("fetch")
        if prepared is not None:
            commit = prepared.commit
        elif retired:
            if target_source.commit is None:
                raise InvalidManifestSourceError(f"app {name!r} has no recorded commit")
            commit = ctx.git.clone_commit_shallow(record.source.url, target_source.commit, staging_container)
        else:
            commit = _clone_app_source(ctx, target_source, staging_container)
        on_step("validate")
        project_dir = resolve_subdir(staging_container, target_source.subdir)
        project = staging_container / (target_source.subdir or "")
        manifest = _read_manifest(
            project,
            _manifest_filename_for(target_source),
            app_environment=ctx.project_environment,
            source_root=ctx.staging_dir,
        )
        _check_pyproject(ctx, project)
        requires_python = _read_requires_python(ctx, project)
        _chmod_group_rwx(project_dir)
        on_step("sync")
        layout = resolve_layout(staging_container, target_source.subdir)
        lock_generated = _sync_dependencies(
            ctx, job_id, record.id, staging_container, layout, staging_container, requires_python
        )

        with prepare_display_assets(
            ctx,
            manifest,
            project,
            had_assets=bool(record.manifest and record.manifest.get("assets")),
            on_step=on_step,
            source_root=ctx.staging_dir,
        ) as (need, directory):
            dropped_bindings, dropped_params, kept_bindings = _reconcile_dropped(ctx, name, manifest, record.params)

            on_step("swap")
            swap_lock = _ensure_not_running_before_swap(ctx, name)
            try:
                dest = ctx.app_dir(name)
                trash = ctx.trash_dir / job_id
                ctx.trash_dir.mkdir(parents=True, exist_ok=True)
                had_tree = dest.exists()
                if had_tree:
                    dest.rename(trash)
                else:
                    # An empty backup keeps a restarted job from mistaking the new tree for the old one.
                    trash.mkdir()
                try:
                    ctx.disk.sync_directory(ctx.trash_dir)
                    ctx.disk.sync_directory(ctx.apps_dir)
                    staging_container.rename(dest)
                    swapped = True
                except Exception:
                    if not dest.exists():
                        try:
                            _restore_app_tree(ctx, trash, dest, had_tree=had_tree)
                        except OSError:
                            logger.warning("apps: old tree could not be restored app=%s", name)
                    raise
            finally:
                swap_lock.__exit__(None, None, None)
            job = AppJob(
                id=job_id,
                kind="update",
                state="done",
                step="register",
                error=None,
                started_at=started,
                finished_at=ctx.now(),
                lock_generated=lock_generated,
                dropped_bindings=dropped_bindings,
                dropped_params=dropped_params,
            )
            new_record = AppRecord(
                name=manifest.name,
                source=replace(target_source, commit=commit),
                installed_at=ctx.now(),
                params={key: value for key, value in record.params.items() if key not in dropped_params},
                autostart=record.autostart,
                last_job=job,
                manifest=manifest_snapshot(manifest),
                requires_python=requires_python,
                id=record.id,
                display_firmware=need,
            )
            try:
                ctx.disk.sync_directory(ctx.apps_dir)
                ctx.disk.sync_directory(staging_container.parent)
                on_step("register")
                on_registered(new_record)
            except Exception:
                if not _job_record_was_written(ctx, name, job_id):
                    dest.rename(staging_container)
                    _restore_app_tree(ctx, trash, dest, had_tree=had_tree)
                    ctx.disk.sync_directory(staging_container.parent)
                raise

            if dropped_bindings:
                ctx.secrets.write_bindings(name, kept_bindings)
                for request_name in dropped_bindings:
                    logger.info("apps: binding dropped app=%s req=%s", name, request_name)
            for param_name in dropped_params:
                logger.info("apps: param dropped app=%s name=%s", name, param_name)
            if manifest.name != record.name:
                logger.info("apps: app renamed id=%s old=%s new=%s", name, record.name, manifest.name)
            new_record = _finish_job_display_assets(ctx, new_record, directory, on_registered)
            leftover = purge_path(ctx, trash)
            if leftover is not None:
                new_record = _record_cleanup_warning(new_record, f"could not remove old app files at {leftover}")
                on_registered(new_record)
            return AppsState(apps={**state.apps, name: new_record}), new_record
    except SyncUnitContainmentError:
        # The unit may still be using the staging tree; the startup sweep removes it after
        # stopping the unit.
        uncontained = True
        raise
    except Exception:
        if swapped:
            _reserve_display_reconcile(ctx, name)
        raise
    finally:
        if not uncontained:
            purge_path(ctx, staging_container)


def _restore_app_tree(ctx: AppsJobContext, backup: Path, dest: Path, *, had_tree: bool) -> None:
    if had_tree:
        backup.rename(dest)
    else:
        backup.rmdir()
    ctx.disk.sync_directory(ctx.apps_dir)
    ctx.disk.sync_directory(ctx.trash_dir)


def _job_record_was_written(ctx: AppsJobContext, app_id: str, job_id: str) -> bool:
    if ctx.state is None:
        return False
    record = ctx.state.read_apps_state().apps.get(app_id)
    return record is not None and record.last_job is not None and record.last_job.id == job_id


def _reserve_display_reconcile(ctx: AppsJobContext, app_id: str) -> None:
    if ctx.display_reconcile is not None:
        ctx.display_reconcile.request({app_id})


def _record_cleanup_warning(record: AppRecord, warning: str) -> AppRecord:
    assert record.last_job is not None
    prior = record.last_job.error
    return replace(record, last_job=replace(record.last_job, error=f"{prior}. {warning}" if prior else warning))


def _finish_job_display_assets(
    ctx: AppsJobContext, record: AppRecord, directory: Path | None, on_registered: Callable[[AppRecord], None]
) -> AppRecord:
    app_id = record.id
    reconciler = ctx.display_reconcile
    ticket = reconciler.begin_change(app_id) if reconciler is not None else None
    assert directory is None or (ctx.platform is not None and ctx.state is not None)
    if ctx.platform is None or ctx.state is None:
        return record
    try:
        if directory is not None:
            with ctx.state.lock_run(timeout_s=ASSETS_LOCK_TIMEOUT_SECONDS):
                digest = ctx.platform.replace_display_assets(app_id, directory)
            if record.manifest and record.manifest.get("assets"):
                if not isinstance(digest, str) or not digest:
                    raise ValueError("invalid replacement digest")
                updated = replace(record, display_assets_digest=digest)
                on_registered(updated)
                record = updated
        elif reconciler is not None:
            if not ctx.platform.has_display_firmware_tool():
                return record
            with ctx.state.lock_run(timeout_s=ASSETS_LOCK_TIMEOUT_SECONDS):
                if app_id in ctx.platform.display_assets_status().apps:
                    ctx.platform.uninstall_display_assets(app_id)
    except Exception as error:
        logger.warning("apps: could not save display assets app=%s: %s", app_id, mask_authorization_lines(str(error)))
        record = _record_cleanup_warning(record, "Face assets have not been installed yet")
    else:
        if reconciler is not None and ticket is not None:
            reconciler.verified(app_id, ticket)
    return record


def _reconcile_dropped(
    ctx: AppsJobContext, name: str, manifest: Manifest, params: dict
) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, str]]:
    """Compute (never write) which bindings/params the new manifest no longer declares."""
    bindings = ctx.secrets.read_bindings(name)
    dropped_bindings = tuple(sorted(request_name for request_name in bindings if request_name not in manifest.env))
    kept_bindings = {key: value for key, value in bindings.items() if key not in dropped_bindings}
    dropped_params = tuple(sorted(param_name for param_name in params if param_name not in manifest.params))
    return dropped_bindings, dropped_params, kept_bindings


def delete_from_ledger(state: AppsState, name: str) -> tuple[AppsState, AppRecord]:
    """First step of delete (design doc 3.4): drop ``name`` from the ledger, before touching its files.

    Raises:
        AppNotFoundError: no app named ``name`` is installed.
    """
    record = state.apps.get(name)
    if record is None:
        raise AppNotFoundError(name)
    remaining = {key: value for key, value in state.apps.items() if key != name}
    return AppsState(apps=remaining), record


def _remove_app_display_assets(ctx: AppsJobContext, name: str, record: AppRecord | None) -> str | None:
    if ctx.platform is None or ctx.state is None:
        return None
    reconciler = ctx.display_reconcile
    ticket = reconciler.begin_change(name) if reconciler is not None else None
    has_assets = bool(record is not None and record.manifest and record.manifest.get("assets"))
    try:
        if not ctx.platform.has_display_firmware_tool():
            return None
        if not has_assets:
            with ctx.state.lock_run():
                has_assets = name in ctx.platform.display_assets_status().apps
        if has_assets:
            with ctx.state.lock_run(timeout_s=ASSETS_LOCK_TIMEOUT_SECONDS):
                ctx.platform.uninstall_display_assets(name)
    except Exception as error:
        logger.warning("apps: could not remove display assets app=%s: %s", name, mask_authorization_lines(str(error)))
        if has_assets:
            return f"display assets for {name}"
    else:
        if reconciler is not None and ticket is not None:
            reconciler.forget(name, ticket)
    return None


def purge_app_files(
    ctx: AppsJobContext, name: str, on_step: Callable[[str], None] = _no_step, *, record: AppRecord | None = None
) -> list[str]:
    """Only failures before the app directory is detached can undo ledger removal."""
    dest = ctx.app_dir(name)
    trash: Path | None = None
    if dest.exists() or dest.is_symlink():
        trash = ctx.trash_dir / ctx.new_id()
        on_step("trash")
        swap_lock = _ensure_not_running_before_swap(ctx, name)
        moved = False
        try:
            ctx.trash_dir.mkdir(parents=True, exist_ok=True)
            dest.rename(trash)
            moved = True
        finally:
            try:
                swap_lock.__exit__(None, None, None)
            except Exception:
                if not moved:
                    raise
                logger.exception("apps: could not release run lock after moving %s", dest)

    leftovers: list[str] = []
    display_leftover = _remove_app_display_assets(ctx, name, record)
    if display_leftover is not None:
        leftovers.append(display_leftover)

    def cleanup(path: Path, action: Callable[[], str | None]) -> None:
        try:
            leftover = action()
        except Exception as error:
            logger.warning("apps: cleanup failed path=%s: %s", path, error)
            leftover = str(error.root if isinstance(error, InvalidAppDataRootError) else path)
        if leftover is not None:
            leftovers.append(leftover)

    def cleanup_data() -> str | None:
        if app_data_supported(ctx):
            return remove_app_data(ctx, ctx.app_data_dir / name)
        return None

    cleanup(ctx.app_data_dir / name, cleanup_data)
    cleanup(ctx.bindings_path, lambda: ctx.secrets.delete_bindings(name))
    run_dir = ctx.run_dir
    if run_dir is not None:
        cleanup(ctx.run_dir_root / name, lambda: run_dir.remove(name, strict=True))
    if trash is not None:
        try:
            on_step("cleanup")
        except Exception:
            logger.exception("apps: could not report cleanup step for %s", name)
        cleanup(trash, lambda: purge_path(ctx, trash))
    cleanup(ctx.uv_cache_dir / name, lambda: _purge_uv_cache(ctx, name))
    return leftovers


def _purge_uv_cache(ctx: AppsJobContext, name: str) -> str | None:
    """Escalate a deleted app's uv cache through the same trash-then-purge contract as ``purge_path``.

    Cache contents are written by the sync unit's ``palmimo-app`` uid
    (design doc 3.10); a bare ``rmtree`` from Portal's own uid can EACCES,
    the same reason ``purge_path`` refuses anything not already staged in
    ``.trash/``.
    """
    cache = ctx.uv_cache_dir / name
    if not cache.exists() and not cache.is_symlink():
        return None
    trash = ctx.trash_dir / ctx.new_id()
    ctx.trash_dir.mkdir(parents=True, exist_ok=True)
    try:
        cache.rename(trash)
    except OSError as error:
        logger.warning("apps: could not move uv cache into .trash name=%s: %s", name, error)
        return str(cache)
    try:
        leftover = purge_path(ctx, trash)
    except Exception as error:
        logger.warning("apps: uv cache purge failed path=%s: %s", trash, error)
        return str(trash)
    if leftover is not None:
        logger.warning("apps: purge left a leftover uv cache name=%s", name)
    return leftover


def check_git_update(ctx: AppsJobContext, record: AppRecord) -> tuple[bool, str | None]:
    """Compare public catalog commits or check a branch with live git; other tags stay pinned."""
    if is_public_source(record):
        status = public_app_status(ctx.public_catalog_cache, record)
        return status.update_available is True, status.latest_commit
    if record.source.type != "git":
        return False, None
    if record.source.ref_kind != "branch":
        return False, None
    assert record.source.url is not None and record.source.ref is not None
    remote_commit = ctx.git.fetch_commit(
        record.source.url, record.source.ref, record.source.ref_kind, env=git_env(ctx, record.source.url)
    )
    return remote_commit != record.source.commit, remote_commit


def _project_dir_for(ctx: AppsJobContext, record: AppRecord) -> Path:
    return resolve_subdir(ctx.app_dir(record.id), record.source.subdir)


def read_asset_source_for_app(ctx: AppsJobContext, record: AppRecord, name: str) -> tuple[bytes, str] | None:
    try:
        manifest = read_manifest_for_app(ctx, record)
        asset = manifest.assets.get(name)
        if asset is None or ctx.app_environment is None:
            return None
        _project_dir_for(ctx, record)
        project_dir = ctx.app_dir(record.id) / (record.source.subdir or "")
        return ctx.app_environment.read_asset_source(project_dir, asset.file, root=ctx.apps_dir)
    except (ManifestValidationError, InvalidManifestSourceError):
        return None


def disk_state_checks(ctx: AppsJobContext, state: AppsState) -> tuple[Callable[[str], bool], Callable[[str], bool]]:
    """Build the ``manifest_exists``/``venv_exists`` callables :func:`~palmimo_portal.core.apps.finalize_apps_state` needs."""

    def manifest_exists(name: str) -> bool:
        record = state.apps.get(name)
        if record is None:
            return False
        return (_project_dir_for(ctx, record) / _manifest_filename_for(record.source)).is_file()

    def venv_exists(name: str) -> bool:
        record = state.apps.get(name)
        if record is None:
            return False
        try:
            layout = resolve_layout(ctx.app_dir(record.id), record.source.subdir)
        except InvalidManifestSourceError:
            return False
        return layout.venv_python.exists()

    return manifest_exists, venv_exists


def recover_interrupted_update_swap(ctx: AppsJobContext, state: AppsState) -> None:
    """The old tree is authoritative until the update's job ID is committed to its record."""
    job = state.current_job
    app_id = state.current_job_app
    if job is None or job.kind != "update" or app_id is None or job.step not in {"swap", "register"}:
        return
    record = state.apps.get(app_id)
    if record is None or (record.last_job is not None and record.last_job.id == job.id):
        return
    if not job.id or Path(job.id).name != job.id or job.id in {".", ".."}:
        return
    old_tree = ctx.trash_dir / job.id
    if not old_tree.is_dir() or old_tree.is_symlink():
        return
    had_tree = any(old_tree.iterdir())
    live = ctx.app_dir(app_id)
    if live.exists() or live.is_symlink():
        live.rename(ctx.trash_dir / ctx.new_id())
    _restore_app_tree(ctx, old_tree, live, had_tree=had_tree)


def prune_undeclared_app_bindings(secrets: SecretsStore, state: AppsState) -> None:
    for name, record in state.apps.items():
        if record.manifest is not None:
            manifest = manifest_from_snapshot(record.manifest)
            secrets.prune_bindings(name, manifest.env.keys())


def cleanup_staging_and_trash(ctx: AppsJobContext) -> list[str]:
    """Leave new staging requests available to any purge unit still reading them."""
    children = [child for base in (ctx.trash_dir, ctx.staging_dir) if base.is_dir() for child in base.iterdir()]
    return [leftover for child in children if (leftover := purge_path(ctx, child)) is not None]


def sweep_orphan_app_dirs(ctx: AppsJobContext, state: AppsState) -> None:
    """Trash any directory directly under ``apps_dir`` that the ledger does not name -- startup finalize.

    ``commit_install`` renames a staged tree to ``apps/<id>`` before its ledger
    record is written, and delete drops the ledger record before moving the
    directory to ``.trash`` -- a crash or restart in either window leaves a
    directory here that :func:`~palmimo_portal.core.apps.finalize_apps_state`
    (ledger-driven) never looks at, permanently blocking a reinstall of the same
    name. Safe to call every startup: a directory already in the ledger is left
    alone.
    """
    if not ctx.apps_dir.is_dir():
        return
    for child in ctx.apps_dir.iterdir():
        if child.name in (".staging", ".trash") or child.name in state.apps:
            continue
        logger.warning("apps: removing orphan app directory name=%s", child.name)
        ctx.trash_dir.mkdir(parents=True, exist_ok=True)
        trash = ctx.trash_dir / ctx.new_id()
        child.rename(trash)
        purge_path(ctx, trash)
