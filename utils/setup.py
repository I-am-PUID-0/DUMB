from utils.major_updates import (
    is_semver_release,
    retain_installed_major,
    reviewed_release,
)
from utils.service_lifecycle import (
    ServiceLifecycleBusy,
    service_start_admission,
)
from utils.whisparr_settings import (
    WhisparrConfigurationError,
    resolve_whisparr_version,
    validate_whisparr_runtime,
    whisparr_branch,
    whisparr_repository,
    whisparr_release_selector,
)
from utils.frontend_source import canonical_frontend_repository
from utils import postgres
from utils.tautulli_update import tautulli_persistent_excludes
from utils.config_loader import CONFIG_MANAGER
from utils.cli_debrid_runtime import (
    cli_default_launch_is_managed,
    prepare_cli_debrid_runtime,
)
from utils.cli_source_capabilities import cli_source_supports_builtin
from utils.global_logger import logger
from utils.download import Downloader, archive_overlay_recovery_paths
from utils.infinidysk_release_line import (
    infinidysk_commit_on_v1,
    is_infinidysk_repository,
    validate_infinidysk_release,
    validate_infinidysk_source,
)
from utils import infinidysk_v2_runtime
from utils.infinidysk_v2_topology import (
    suppress_rclone,
    validate_native_mount_target,
    validate_selected_owners,
)
from utils.versions import Versions
from utils.plex import PlexInstaller
from utils.traefik_setup import get_traefik_proxy_url, setup_traefik
from utils.user_management import chown_recursive, chown_single
from utils.resource_limits import pnpm_concurrency
from utils.bun_runtime import ensure_bun_runtime
from utils.artifact_verification import (
    ArtifactVerificationError,
    verify_publisher_signature,
)
from utils.apt_lock import run_locked
from utils.port_probe import is_port_available as _is_port_available
from utils.private_files import atomic_write_private_text
from utils.managed_config_files import read_config, write_config, restrict_config
from utils.logger import redact_sensitive_log_data
from utils.install_cache import INSTALL_CACHE, shared_cache_path
from utils.transactional_install import DeferredClearTransaction
from utils.arr_postgres import apply_arr_postgres_config
from utils.authelia_settings import (
    AutheliaSetupError,
    authelia_environment,
    install_release as install_authelia_release,
    managed_tpa_sso_allow_hosts,
    render_configuration as render_authelia_configuration,
)
from utils.service_postgres import (
    apply_service_postgres_config,
    infinidysk_postgres_runtime_floor,
    service_postgres_database_name,
    service_postgres_enabled,
    validate_infinidysk_postgres_fresh_install,
    validate_infinidysk_postgres_installed_version,
    validate_infinidysk_postgres_release_version,
    validate_infinidysk_postgres_source_selection,
)
from utils.zilean_dotnet import prepare_zilean_for_net10
from utils.zilean_runtime_layout import prepare_zilean_webroot
from utils.zurg_config import read_zurg_port, update_zurg_config
from utils.mediastorm_installer import (
    MEDIASTORM_OCI_REFERENCE,
    MediaStormInstallError,
    install_mediastorm_runtime,
    mediastorm_app_version_text,
    mediastorm_install_selector,
    mediastorm_runtime_ready,
    mediastorm_runtime_matches_selection,
)
from utils.silo_installer import (
    SiloInstallError,
    silo_install_selector,
    silo_runtime_matches_selection,
    silo_runtime_ready,
    install_silo_runtime,
    remember_silo_runtime,
)
from utils.silo_settings import (
    SiloConfigurationError,
    silo_launch_config,
    prepare_silo_configuration,
)
from utils.silo_lifecycle import SiloRecoveryRequired, assert_silo_launch_allowed
from utils.audiobookshelf_installer import (
    AudiobookshelfInstallError,
    audiobookshelf_install_selector,
    audiobookshelf_runtime_matches_selection,
    audiobookshelf_runtime_ready,
    install_audiobookshelf_runtime,
    validate_audiobookshelf_node_runtime,
)
from utils.chaptarr_installer import (
    ChaptarrInstallError,
    chaptarr_install_selector,
    chaptarr_runtime_matches_selection,
    chaptarr_runtime_ready,
    install_chaptarr_runtime,
    remember_chaptarr_runtime,
    validate_chaptarr_dotnet_runtime,
)
from utils.audiobookshelf_settings import (
    AudiobookshelfConfigurationError,
    audiobookshelf_launch_config,
)
from utils.navidrome_installer import (
    NavidromeInstallError,
    install_navidrome_runtime,
    navidrome_install_selector,
    navidrome_runtime_matches_selection,
    navidrome_runtime_ready,
)
from utils.navidrome_settings import (
    NavidromeConfigurationError,
    ensure_navidrome_password_key,
    navidrome_database_path,
    navidrome_launch_config,
    remove_public_navidrome_key,
    validate_navidrome_storage_paths,
)
from utils.kavita_installer import (
    KavitaInstallError,
    install_kavita_runtime,
    kavita_install_selector,
    kavita_runtime_matches_selection,
    kavita_runtime_ready,
)
from utils.kavita_settings import (
    KavitaConfigurationError,
    ensure_private_kavita_data_dir,
    kavita_launch_config,
    sync_kavita_appsettings,
)
from utils.chaptarr_postgres import ChaptarrPostgresError, chaptarr_postgres_environment
from utils.chaptarr_settings import (
    ChaptarrConfigurationError,
    chaptarr_launch_config,
    prepare_chaptarr_configuration,
)
from utils.sabnzbd_installer import (
    SABNZBD_INSTALL_LOCK,
    SABnzbdInstallError,
    install_sabnzbd_runtime,
    sabnzbd_install_selector,
    sabnzbd_runtime_matches_selection,
    sabnzbd_runtime_ready,
    validate_sabnzbd_dependencies,
)
from utils.sabnzbd_settings import (
    SABnzbdConfigurationError,
    configure_sabnzbd,
    sabnzbd_launch_config,
)
from utils.aiostreams_installer import (
    AIOSTREAMS_OCI_REPOSITORY,
    AIOStreamsInstallError,
    aiostreams_install_selector,
    aiostreams_runtime_matches_selection,
    aiostreams_runtime_ready,
    install_aiostreams_runtime,
)
from pathlib import Path
import ast
import signal
import defusedxml.ElementTree as ET
import symtable
import yaml
import os, shutil, random, subprocess, re, glob, secrets, shlex, time, urllib.parse, base64, threading, sys, hashlib, json, requests, copy, platform, tempfile, zipfile, contextvars, stat

user_id = CONFIG_MANAGER.get("puid")
group_id = CONFIG_MANAGER.get("pgid")
downloader = Downloader()
versions = Versions()
_BRANCH_STATE_DIR = "/config/.dumb_branch_state"
_INSTALL_LOCKS = {}
_INSTALL_CLEAR_SCOPE = contextvars.ContextVar("dumb_install_clear_scope", default=None)
_MEDIASTORM_RUNTIME_LINK_DIR = "/"
_MEDIASTORM_PYTHON_LINK = "/.venv"
_MEDIASTORM_LOG_DIR = "/log"
_NZBDAV_PREBUILT_MARKER = ".dumb_infinidysk_prebuilt.json"
_NZBDAV_LEGACY_PREBUILT_MARKER = ".dumb_nzbdav_prebuilt.json"
_NZBDAV_PREBUILT_FORMAT = 1
_NZBDAV_SOURCE_BUILD_MARKER = ".dumb_infinidysk_source_build"
_NZBDAV_LEGACY_SOURCE_BUILD_MARKER = ".dumb_nzbdav_source_build"
_NZBDAV_SOURCE_BUILD_FORMAT = 3
_NZBDAV_INSTALL_STATE = ".dumb_infinidysk_install.json"
_NZBDAV_LEGACY_INSTALL_STATE = ".dumb_nzbdav_install.json"
_NZBDAV_INSTALL_STATE_FORMAT = 1
_NZBDAV_APPLICATION_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_SQLITE_FILE_RE = re.compile(r"(?i).+\.(?:db|sqlite|sqlite3)(?:-(?:wal|shm|journal))?$")
_CLI_DEBRID_IMPORT_MODULE = "database.database_reading"
_CLI_DEBRID_SOURCE_SCAN_LIMIT = 5000
_CLI_DEBRID_SOURCE_FILE_LIMIT = 4 * 1024 * 1024
_CLI_DEBRID_SOURCE_SKIP_DIRS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        "__pycache__",
        "data",
        "node_modules",
        "venv",
    }
)


def _validate_infinidysk_postgres_source(config):
    minimum_commit = infinidysk_postgres_runtime_floor(config)
    if not minimum_commit:
        return validate_infinidysk_postgres_source_selection(config)
    return validate_infinidysk_postgres_source_selection(
        config,
        minimum_commit=minimum_commit,
        downloader=downloader,
    )


def _validate_infinidysk_postgres_resolved_release(config, release):
    if infinidysk_postgres_runtime_floor(config):
        return _validate_infinidysk_postgres_source(config)
    return validate_infinidysk_postgres_release_version(release)


def _validate_infinidysk_postgres_runtime(config, config_dir):
    minimum_commit = infinidysk_postgres_runtime_floor(config)
    if not minimum_commit:
        return validate_infinidysk_postgres_installed_version(config_dir)
    return validate_infinidysk_postgres_installed_version(
        config_dir,
        minimum_commit=minimum_commit,
        downloader=downloader,
    )


_PERSISTENT_INFERENCE_SOURCE_DIRS = {
    "cli_debrid": frozenset({"database"}),
}
_NZBDAV_SERVICE_PROVIDER = json.dumps(
    {
        "name": "DUMB",
        "url": "https://dumbarr.com",
        "disabledFeatures": [],
    },
    separators=(",", ":"),
)
# These services resolve and install sources in their dedicated setup functions.
# Shared setup and explicit manual installs must agree on this ownership boundary.
SERVICE_MANAGED_SOURCE_KEYS = frozenset(
    {
        "cleanuparr",
        "bazarr",
        "emby",
        "profilarr",
        "aiostreams",
        "audiobookshelf",
        "navidrome",
        "kavita",
        "chaptarr",
        "sabnzbd",
        "silo",
        "sonarr",
        "radarr",
        "sportarr",
        "lidarr",
        "prowlarr",
        "readarr",
        "whisparr",
    }
)
COMMIT_PIN_SERVICE_KEYS = frozenset(
    {
        "cleanuparr",
        "dumb_frontend",
        "traefik_proxy_admin",
        "cli_debrid",
        "decypharr",
        "infinidysk",
        "phalanx_db",
        "tautulli",
        "pulsarr",
        "maintainerr",
        "kometa",
        "audiobookshelf",
        "chaptarr",
        "sabnzbd",
        "silo",
        "neutarr",
        "profilarr",
        "seerr",
        "riven_backend",
        "riven_frontend",
        "zilean",
    }
)


def _get_install_lock(key: str) -> threading.Lock:
    lock = _INSTALL_LOCKS.get(key)
    if lock is None:
        lock = threading.Lock()
        _INSTALL_LOCKS[key] = lock
    return lock


def _prepare_whisparr_profile_config(config, process_name):
    from utils.whisparr_profiles import prepare_whisparr_profile

    user_id = CONFIG_MANAGER.get("puid")
    group_id = CONFIG_MANAGER.get("pgid")
    prepared = prepare_whisparr_profile(
        config,
        owner_ids=(
            os.geteuid() if user_id is None else user_id,
            os.getegid() if group_id is None else group_id,
        ),
    )
    if prepared != config:
        previous = dict(config)
        config.clear()
        config.update(prepared)
        try:
            CONFIG_MANAGER.save_config(process_name)
        except Exception:
            config.clear()
            config.update(previous)
            raise


def _resolve_arr_install_dir(
    key: str, instance_name: str, instance: dict
) -> tuple[str, bool]:
    if key in {"whisparr", "whisparr-v3"}:
        resolve_whisparr_version(instance)
        instance_slug = instance_name.lower().replace(" ", "_")
        configured_instances = (CONFIG_MANAGER.get("whisparr") or {}).get(
            "instances"
        ) or {}
        for configured_name in configured_instances:
            if (
                configured_name != instance_name
                and configured_name.lower().replace(" ", "_") == instance_slug
            ):
                raise WhisparrConfigurationError(
                    "Whisparr instance names map to the same managed runtime directory "
                    "after case and space normalization. Rename one instance to a distinct "
                    "name before installing; disabled instances may still own that runtime."
                )
        if (
            instance_slug in {"", ".", ".."}
            or "/" in instance_slug
            or "\\" in instance_slug
        ):
            raise WhisparrConfigurationError(
                "Whisparr instance name cannot form a safe installation directory."
            )
        install_dir = os.path.join("/opt/whisparr", "instances", instance_slug)
        profiles = instance.get("whisparr_profiles") or {}
        if any(
            isinstance(profile, dict) and profile.get("initialized")
            for profile in profiles.values()
        ):
            install_dir = os.path.join(install_dir, resolve_whisparr_version(instance))
        return install_dir, True
    shared_dir = f"/opt/{key}"
    instance_slug = instance_name.lower().replace(" ", "_")
    instance_dir = os.path.join(shared_dir, "instances", instance_slug)

    # Use instance-specific directory when using GitHub-based installation
    # This prevents conflicts when instances use different repos/versions/branches
    use_github = (
        instance.get("repo_owner")
        and instance.get("repo_name")
        and (instance.get("release_version_enabled") or instance.get("branch_enabled"))
    )
    if use_github:
        return instance_dir, True

    # Use instance-specific directory when pinned_version differs from shared
    pinned_version = (instance.get("pinned_version") or "").strip()
    if not pinned_version:
        return shared_dir, False

    shared_version, _ = versions.read_arr_version_from_dir(key, shared_dir)
    if shared_version and shared_version == pinned_version:
        return shared_dir, False

    return instance_dir, True


def _chown_recursive_if_needed(
    path: str, user_id: int, group_id: int, *, force: bool = False
) -> None:
    try:
        stat_info = os.stat(path)
    except Exception as e:
        logger.debug("Failed stat for %s: %s", path, e)
        stat_info = None
    chown_single(path, user_id, group_id)
    if (
        not force
        and stat_info
        and stat_info.st_uid == user_id
        and stat_info.st_gid == group_id
    ):
        logger.debug(
            "Skipping recursive chown for %s; owner matches %s:%s",
            path,
            user_id,
            group_id,
        )
        return
    _chown_recursive_or_raise(path, user_id, group_id)


def _chown_recursive_or_raise(path: str, user_id: int, group_id: int) -> None:
    """Stop setup when the managed account cannot own required runtime state."""
    success, error = chown_recursive(path, user_id, group_id)
    if not success:
        raise RuntimeError(
            error or f"Could not ensure ownership of {path} for {user_id}:{group_id}"
        )


def _prepare_shared_build_cache(path: str) -> str:
    """Keep build caches writable only by the DUMB controller.

    Dependency installation processes deliberately run without the managed
    service-user preexec hook. Giving that service user write access to a
    cache later consumed by a privileged installer both disables pip's cache
    safety check and permits a compromised runtime to poison future builds.
    Existing cache trees are repaired once when their top-level ownership does
    not match the controller; correctly owned trees avoid a recursive walk.
    """

    os.makedirs(path, exist_ok=True)
    controller_uid = os.geteuid()
    controller_gid = os.getegid()
    _chown_recursive_if_needed(path, controller_uid, controller_gid)
    try:
        os.chmod(path, 0o755)
    except OSError as error:
        logger.debug("Failed to set shared build cache mode for %s: %s", path, error)
    return path


def _update_npmrc_settings(path: str, settings: dict[str, object]) -> None:
    """Update DUMB-managed pnpm settings without discarding upstream options."""
    managed_keys = set(settings)
    retained = []
    descriptor = -1
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("npmrc path is not a regular file")
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            descriptor = -1
            for line in handle.read().splitlines():
                key, separator, _value = line.partition("=")
                if separator and key.strip() in managed_keys:
                    continue
                retained.append(line)
    except OSError:
        pass
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    retained.extend(f"{key}={value}" for key, value in settings.items())
    atomic_write_private_text(path, "\n".join(retained) + "\n")


def _normalize_decypharr_runtime_ownership(
    config_dir: str, user_id: int, group_id: int
) -> tuple[bool, str | None]:
    """Repair Decypharr state that must be writable by the managed user.

    Release extraction runs as the DUMB controller and can leave nested state
    owned by root even when the data directory itself already has the expected
    owner. Decypharr v2.4 reports those write failures as a recovered panic and
    exits with status 0, so setup must verify the writable tree explicitly.
    """

    if not config_dir or not os.path.isdir(config_dir):
        return False, f"Decypharr config directory is missing: {config_dir}"

    mutable_directories = ("cache", "db", "logs", "rclone")
    managed_files = (
        "auth.json",
        "config.json",
        "config_old.json",
        "decypharr",
        "version.txt",
    )

    for filename in managed_files:
        path = os.path.join(config_dir, filename)
        if os.path.exists(path) and not os.path.islink(path):
            chown_single(path, user_id, group_id)

    for dirname in mutable_directories:
        path = os.path.join(config_dir, dirname)
        if not os.path.isdir(path) or os.path.islink(path):
            continue

        force = False
        try:
            candidates = [path]
            with os.scandir(path) as entries:
                candidates.extend(
                    entry.path for entry in entries if not entry.is_symlink()
                )
            force = any(
                (stat_info := os.stat(candidate)).st_uid != user_id
                or stat_info.st_gid != group_id
                for candidate in candidates
            )
        except OSError as exc:
            return False, f"Could not inspect Decypharr state at {path}: {exc}"

        _chown_recursive_if_needed(path, user_id, group_id, force=force)

    required_paths = [
        os.path.join(config_dir, name)
        for name in (*mutable_directories, *managed_files)
    ]
    mismatched = []
    for path in required_paths:
        if not os.path.exists(path) or os.path.islink(path):
            continue
        try:
            stat_info = os.stat(path)
        except OSError as exc:
            return False, f"Could not verify Decypharr state at {path}: {exc}"
        if stat_info.st_uid != user_id or stat_info.st_gid != group_id:
            mismatched.append(path)

    if mismatched:
        return (
            False,
            "Decypharr runtime ownership repair did not converge for: "
            + ", ".join(mismatched),
        )
    return True, None


def _update_zilean_connection_string(
    conn: str,
    postgres_host: str,
    postgres_port: int,
    postgres_user: str,
    postgres_password: str,
) -> str:
    if not isinstance(conn, str) or not conn:
        return conn
    postgres_user = _sanitize_credential(str(postgres_user))
    postgres_password = _sanitize_credential(str(postgres_password))

    trailing_semicolon = conn.endswith(";")
    parts = []
    for segment in conn.split(";"):
        if not segment:
            continue
        if "=" in segment:
            key, value = segment.split("=", 1)
            parts.append([key, value])
        else:
            parts.append([segment, ""])

    values = {key.strip().lower(): value for key, value in parts}
    current_db = values.get("database")
    if current_db and current_db.lower() != "zilean":
        return conn

    updated = False
    for pair in parts:
        key = pair[0].strip().lower()
        if key == "host" and pair[1] != postgres_host:
            pair[1] = postgres_host
            updated = True
        elif key == "port" and pair[1] != str(postgres_port):
            pair[1] = str(postgres_port)
            updated = True
        elif key == "username" and pair[1] != postgres_user:
            pair[1] = postgres_user
            updated = True
        elif key == "password" and pair[1] != postgres_password:
            pair[1] = postgres_password
            updated = True

    if not updated:
        return conn

    rebuilt = ";".join(f"{k}={v}" if v != "" else k for k, v in parts)
    if trailing_semicolon:
        rebuilt += ";"
    return rebuilt


def _prepare_zilean_runtime_data(config: dict) -> tuple[bool, str | None]:
    config_dir = config.get("config_dir") or "/zilean"
    config_file = config.get("config_file") or os.path.join(
        config_dir, "app", "data", "settings.json"
    )
    data_dir = os.path.dirname(config_file)
    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError as error:
        return False, f"Failed to create Zilean runtime data directory: {error}"
    success, error = chown_recursive(data_dir, user_id, group_id)
    if not success:
        return False, error
    return True, None


def _sanitize_credential(value: str) -> str:
    if not isinstance(value, str):
        return value
    normalized = value.strip()
    decoded = urllib.parse.unquote(normalized)
    if len(decoded) >= 2 and decoded[0] == decoded[-1] and decoded[0] in {"'", '"'}:
        return decoded[1:-1]
    return decoded


def _update_postgres_url(
    conn: str,
    postgres_host: str,
    postgres_port: int,
    postgres_user: str,
    postgres_password: str,
) -> str:
    if not isinstance(conn, str) or not conn:
        return conn

    try:
        parsed = urllib.parse.urlparse(conn)
    except Exception:
        return conn

    if parsed.scheme not in ("postgres", "postgresql", "postgresql+psycopg2"):
        return conn

    postgres_user = _sanitize_credential(str(postgres_user))
    postgres_password = _sanitize_credential(str(postgres_password))
    netloc = f"{postgres_user}:{postgres_password}@{postgres_host}:{postgres_port}"
    updated = parsed._replace(netloc=netloc)
    return urllib.parse.urlunparse(updated)


def _prepare_nzbdav_source_tree(target_dir: str) -> tuple[bool, str | None]:
    # Prevent stale source files from mixed branch/release extracts. Keep the
    # live app output until a clean publish candidate has passed validation.
    cleanup_targets = [
        "backend",
        "frontend",
    ]
    try:
        for entry in cleanup_targets:
            path = os.path.join(target_dir, entry)
            if os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        return True, None
    except Exception as e:
        return False, f"Failed preparing InfiniDysk source tree at {target_dir}: {e}"


def _prepare_decypharr_source_tree(target_dir: str) -> tuple[bool, str | None]:
    """
    Remove Decypharr source/build artifacts before extracting new branch/release
    content so deleted upstream files do not linger and break Go builds.
    Keep runtime state (config/auth/logs/downloads) intact.
    """
    cleanup_targets = [
        "cmd",
        "docs",
        "internal",
        "pkg",
        "scripts",
        "testdata",
        "node_modules",
        "go.mod",
        "go.sum",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "tailwind.config.js",
        "Dockerfile",
        "README.md",
        "LICENSE",
        ".dumb_frontend_build_fingerprint",
    ]
    try:
        if not os.path.exists(target_dir):
            return True, None
        # Upstream can remove or rename any root Go file. Leaving downgrade.go
        # after its storage implementation was removed mixes two revisions and
        # fails with undefined: storage.Downgrade.
        with os.scandir(target_dir) as entries:
            cleanup_targets.extend(
                entry.name
                for entry in entries
                if entry.name.endswith(".go")
                and (entry.is_file(follow_symlinks=False) or entry.is_symlink())
            )
        for entry in cleanup_targets:
            path = os.path.join(target_dir, entry)
            if os.path.islink(path):
                os.remove(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)
            elif os.path.isfile(path):
                os.remove(path)
        return True, None
    except Exception as e:
        return False, f"Failed preparing Decypharr source tree at {target_dir}: {e}"


def _fetch_github_branch_head_sha(
    repo_owner: str, repo_name: str, branch: str
) -> tuple[str | None, str | None]:
    return downloader.get_ref_commit_sha(repo_owner, repo_name, branch)


def _normalize_commit_sha(value) -> tuple[str | None, str | None]:
    commit_sha = str(value or "").strip().lower()
    if not commit_sha:
        return None, None
    if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        return None, "commit_sha must be a full 40-character hexadecimal value."
    return commit_sha, None


def _commit_version_marker_matches(
    target_dir: str, commit_sha: str, config_file: str | None = None
) -> bool:
    expected = f"commit-{commit_sha[:12]}"
    version_path = Versions.version_marker_path(target_dir, config_file)
    try:
        with open(version_path, "r", encoding="utf-8") as handle:
            return handle.read().strip() == expected
    except OSError:
        return False


def _source_build_enabled(config: dict) -> bool:
    return bool(str(config.get("commit_sha") or "").strip()) or bool(
        config.get("branch_enabled")
    )


def _kometa_runtime_artifacts_ready(target_dir: str) -> bool:
    if not isinstance(target_dir, str) or not target_dir:
        return False
    root = Path(target_dir)
    try:
        if not stat.S_ISDIR(root.lstat().st_mode):
            return False
        entrypoint = root / "kometa.py"
        interpreter = root / "venv" / "bin" / "python"
        if not stat.S_ISREG(entrypoint.lstat().st_mode):
            return False
        # A POSIX venv may intentionally link its interpreter to the system
        # Python, so follow that one symlink while rejecting missing/non-file
        # runtime targets. Kometa's entrypoint itself must remain an archive
        # regular file within the managed runtime.
        return stat.S_ISREG(interpreter.stat().st_mode)
    except OSError:
        return False


def _nzbdav_source_build_is_current(config_dir: str) -> bool:
    for marker_name in (
        _NZBDAV_SOURCE_BUILD_MARKER,
        _NZBDAV_LEGACY_SOURCE_BUILD_MARKER,
    ):
        try:
            marker = Path(config_dir, marker_name).read_text(encoding="utf-8")
        except OSError:
            continue
        return marker.strip() == str(_NZBDAV_SOURCE_BUILD_FORMAT)
    return False


def _write_nzbdav_source_build_marker(config_dir: str) -> None:
    marker_path = os.path.join(config_dir, _NZBDAV_SOURCE_BUILD_MARKER)
    atomic_write_private_text(marker_path, f"{_NZBDAV_SOURCE_BUILD_FORMAT}\n")


def _normalize_nzbdav_application_version(value) -> str | None:
    version = str(value or "").strip()
    if not version or not _NZBDAV_APPLICATION_VERSION_RE.fullmatch(version):
        return None
    return version


def _read_nzbdav_packaged_version(config_dir: str) -> str | None:
    version_path = Path(config_dir, "version.txt")
    try:
        if (
            version_path.is_symlink()
            or not version_path.is_file()
            or version_path.stat().st_size > 256
        ):
            return None
        return _normalize_nzbdav_application_version(
            version_path.read_text(encoding="utf-8")
        )
    except OSError:
        return None


def _nzbdav_dev_application_version(timestamp: int | float | None = None) -> str:
    try:
        built_at = float(timestamp if timestamp is not None else time.time())
        build_time = time.gmtime(built_at)
    except (OSError, OverflowError, TypeError, ValueError):
        build_time = time.gmtime()
    return time.strftime("dev-%y%m%d.%H%M", build_time)


def _nzbdav_release_application_version(
    release_tag: str,
    *,
    release_info: dict | None = None,
    packaged_version: str | None = None,
) -> str:
    """Resolve InfiniDysk's application label separately from DUMB's SHA marker."""

    release = _normalize_nzbdav_application_version(release_tag) or "unknown"
    packaged = _normalize_nzbdav_application_version(packaged_version)
    release_lower = release.lower()
    metadata = release_info if isinstance(release_info, dict) else {}

    if release_lower == "dev":
        for candidate in (
            metadata.get("name"),
            metadata.get("body"),
            packaged,
        ):
            match = re.search(
                r"(?<![A-Za-z0-9._+-])(dev-\d{6}\.\d{4})(?![A-Za-z0-9._+-])",
                str(candidate or "")[:4096],
                re.IGNORECASE,
            )
            if match:
                return match.group(1)
        # A DUMB source fallback is itself a new build. Persist its build time
        # instead of presenting DUMB's internal commit marker to InfiniDysk.
        return _nzbdav_dev_application_version()

    rc_pattern = re.compile(r"v?\d+(?:\.\d+){2,3}-rc\.\d+", re.IGNORECASE)
    if release_lower == "rc":
        for candidate in (packaged, metadata.get("name"), metadata.get("body")):
            match = rc_pattern.search(str(candidate or "")[:4096])
            if match:
                return match.group(0).removeprefix("v")
        return "rc"

    if rc_pattern.fullmatch(release):
        return release.removeprefix("v")

    # Stable releases intentionally retain their tag spelling (including a
    # leading v), matching the existing DUMB/InfiniDysk display contract.
    if re.fullmatch(r"v?\d+(?:\.\d+){1,3}", release):
        return release
    return packaged or release


def _nzbdav_configured_application_version(
    config_dir: str,
    installed_marker: str,
    existing_value: str | None = None,
) -> str:
    install_info = read_nzbdav_install_info(config_dir) or {}
    recorded = _normalize_nzbdav_application_version(
        install_info.get("application_version")
    )
    if recorded:
        return recorded

    marker = str(installed_marker or "").strip()
    existing = _normalize_nzbdav_application_version(existing_value)
    if re.fullmatch(r"dev-[0-9a-fA-F]{8}", marker):
        if existing and re.fullmatch(r"dev-\d{6}\.\d{4}", existing, re.IGNORECASE):
            return existing
        installed_at = install_info.get("installed_at")
        if isinstance(installed_at, int) and installed_at > 0:
            return _nzbdav_dev_application_version(installed_at)
        version_path = Path(config_dir, "version.txt")
        try:
            if not version_path.is_symlink():
                marker_mtime = version_path.stat().st_mtime
                if marker_mtime > 0:
                    return _nzbdav_dev_application_version(marker_mtime)
        except OSError:
            pass
        return "dev"

    rc_match = re.fullmatch(
        r"(?P<release>v?\d+(?:\.\d+){2,3}-rc\.\d+)-[0-9a-fA-F]{8}",
        marker,
        re.IGNORECASE,
    )
    if rc_match:
        return rc_match.group("release").removeprefix("v")

    return versions.display_version("infinidysk", marker) or marker


def _write_nzbdav_install_info(config_dir: str, **values) -> None:
    def bounded(value):
        text = redact_sensitive_log_data(str(value or "")).strip()
        return text[:1000] or None

    payload = {
        "format": _NZBDAV_INSTALL_STATE_FORMAT,
        "method": bounded(values.get("method")),
        "requested_selector": bounded(values.get("requested_selector")),
        "resolved_release": bounded(values.get("resolved_release")),
        "source_commit": bounded(values.get("source_commit")),
        "asset_name": bounded(values.get("asset_name")),
        "fallback_reason": bounded(values.get("fallback_reason")),
        "application_version": bounded(values.get("application_version")),
        "installed_at": int(values.get("installed_at") or time.time()),
    }
    state_path = os.path.join(config_dir, _NZBDAV_INSTALL_STATE)
    atomic_write_private_text(
        state_path, json.dumps(payload, sort_keys=True, separators=(",", ":"))
    )
    chown_single(state_path, user_id, group_id)


def read_nzbdav_install_info(config_dir: str | None) -> dict | None:
    """Return bounded, non-sensitive install provenance for API/UI display."""

    if not config_dir:
        return None
    for state_name in (_NZBDAV_INSTALL_STATE, _NZBDAV_LEGACY_INSTALL_STATE):
        path = Path(config_dir, state_name)
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 16_384:
                raise ValueError("install state is not a bounded regular file")
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("format") != _NZBDAV_INSTALL_STATE_FORMAT:
                raise ValueError("unsupported install-state format")
            method = str(payload.get("method") or "").strip().lower()
            if method not in {"prebuilt", "source"}:
                raise ValueError("unsupported install method")
            result = {"method": method}
            for key in (
                "requested_selector",
                "resolved_release",
                "source_commit",
                "asset_name",
                "fallback_reason",
                "application_version",
            ):
                value = redact_sensitive_log_data(str(payload.get(key) or "")).strip()
                if value:
                    result[key] = value[:1000]
            installed_at = payload.get("installed_at")
            if isinstance(installed_at, int) and installed_at > 0:
                result["installed_at"] = installed_at
            return result
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            continue

    # Upgrade compatibility: older installs only have a method marker.
    if any(
        Path(config_dir, name).is_file()
        for name in (_NZBDAV_PREBUILT_MARKER, _NZBDAV_LEGACY_PREBUILT_MARKER)
    ):
        return {"method": "prebuilt"}
    if any(
        Path(config_dir, name).is_file()
        for name in (_NZBDAV_SOURCE_BUILD_MARKER, _NZBDAV_LEGACY_SOURCE_BUILD_MARKER)
    ):
        return {"method": "source"}
    return None


def _record_nzbdav_source_install(
    config_dir: str,
    *,
    requested_selector: str,
    source_commit: str | None,
    resolved_release: str | None = None,
    fallback_reason: str | None = None,
    application_version: str | None = None,
) -> None:
    _write_nzbdav_source_build_marker(config_dir)
    for marker_name in (_NZBDAV_PREBUILT_MARKER, _NZBDAV_LEGACY_PREBUILT_MARKER):
        try:
            os.remove(os.path.join(config_dir, marker_name))
        except FileNotFoundError:
            pass
    _write_nzbdav_install_info(
        config_dir,
        method="source",
        requested_selector=requested_selector,
        resolved_release=resolved_release,
        source_commit=source_commit,
        fallback_reason=fallback_reason,
        application_version=application_version,
    )


def _validate_cli_debrid_source(source_root: str) -> tuple[bool, str | None]:
    """Validate CLI Debrid's source-only import contract without executing it."""

    root = Path(source_root)
    required_paths = (
        root / "main.py",
        root / "database" / "__init__.py",
        root / "database" / "database_reading.py",
    )
    missing_paths = [
        str(path.relative_to(root)) for path in required_paths if not path.is_file()
    ]
    if missing_paths:
        return (
            False,
            "CLI Debrid source validation failed: missing required file(s): "
            + ", ".join(sorted(missing_paths)),
        )

    parsed_sources: list[tuple[Path, ast.AST]] = []
    database_source = None
    database_path = root / "database" / "database_reading.py"
    scanned = 0
    try:
        for current_root, directories, filenames in os.walk(
            root, topdown=True, followlinks=False
        ):
            directories[:] = sorted(
                directory
                for directory in directories
                if directory not in _CLI_DEBRID_SOURCE_SKIP_DIRS
            )
            for filename in sorted(filenames):
                if not filename.endswith(".py"):
                    continue
                scanned += 1
                if scanned > _CLI_DEBRID_SOURCE_SCAN_LIMIT:
                    return (
                        False,
                        "CLI Debrid source validation failed: source file limit exceeded.",
                    )
                path = Path(current_root, filename)
                if path.stat().st_size > _CLI_DEBRID_SOURCE_FILE_LIMIT:
                    return (
                        False,
                        "CLI Debrid source validation failed: Python source file is too "
                        f"large: {path.relative_to(root)}.",
                    )
                source = path.read_text(encoding="utf-8-sig")
                try:
                    tree = ast.parse(source, filename=str(path))
                except SyntaxError as error:
                    location = f" line {error.lineno}" if error.lineno else ""
                    return (
                        False,
                        "CLI Debrid source validation failed: invalid Python syntax in "
                        f"{path.relative_to(root)}{location}: {error.msg}.",
                    )
                parsed_sources.append((path, tree))
                if path == database_path:
                    database_source = source
    except OSError as error:
        return (
            False,
            f"CLI Debrid source validation failed while reading source: {error}",
        )

    if database_source is None:
        return (
            False,
            "CLI Debrid source validation failed: database module was not scanned.",
        )

    try:
        table = symtable.symtable(database_source, str(database_path), "exec")
    except (SyntaxError, ValueError) as error:
        return False, f"CLI Debrid source validation failed: {error}"
    exported_names = {
        symbol.get_name()
        for symbol in table.get_symbols()
        if symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()
    }

    unresolved: list[tuple[str, str]] = []
    for path, tree in parsed_sources:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if node.level or node.module != _CLI_DEBRID_IMPORT_MODULE:
                continue
            for alias in node.names:
                if alias.name != "*" and alias.name not in exported_names:
                    unresolved.append((str(path.relative_to(root)), alias.name))

    if unresolved:
        locations = ", ".join(
            f"{path} -> {name}" for path, name in sorted(set(unresolved))
        )
        return (
            False,
            "CLI Debrid source validation failed: unresolved imports from "
            f"{_CLI_DEBRID_IMPORT_MODULE}: {locations}.",
        )

    return True, None


def _update_persistent_excludes(
    config: dict, target_dir: str, extra_paths=None, *, service_key: str | None = None
) -> list[str]:
    """Return update exclusions with service-owned persistent state guarded."""

    target = (
        Path(target_dir).resolve(strict=False)
        if service_key == "kometa"
        else Path(os.path.abspath(target_dir))
    )
    protected: set[str] = set()

    def protect(value) -> None:
        text = str(value or "").strip()
        if not text:
            return
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = target / candidate
        candidate = Path(os.path.abspath(candidate))
        try:
            candidate.relative_to(target)
        except ValueError:
            return
        if candidate != target:
            protected.add(str(candidate))

    kometa_config_dir = None
    if service_key == "kometa":
        config_file = _kometa_config_file(config, str(target))
        kometa_config_dir = config_file.parent
        protect(kometa_config_dir)

    for path in config.get("exclude_dirs") or []:
        protect(path)
    for path in extra_paths or []:
        protect(path)

    for field in (
        "config_file",
        "config_path",
        "data_dir",
        "data_path",
        "db_dir",
        "db_path",
        "database_dir",
        "database_path",
    ):
        protect(config.get(field))

    env = config.get("env") or {}
    if isinstance(env, dict):
        for field in (
            "CONFIG_PATH",
            "CONFIG_DIR",
            "DATA_PATH",
            "DATA_DIR",
            "DB_PATH",
            "DB_DIR",
            "DATABASE_PATH",
            "DATABASE_DIR",
        ):
            protect(env.get(field))

    # These directory names conventionally contain application-owned state,
    # not replaceable source/runtime output. Existing service defaults still
    # provide more specific exclusions where their layout requires them.
    inferred_source_dirs = _PERSISTENT_INFERENCE_SOURCE_DIRS.get(
        str(service_key or "").lower(), frozenset()
    )
    for directory_name in ("data", "db", "database", "databases"):
        if directory_name in inferred_source_dirs:
            continue
        candidate = target / directory_name
        if candidate.exists() or candidate.is_symlink():
            protect(candidate)

    # Preserve SQLite databases and their active sidecars even when an older
    # service config omitted them from exclude_dirs. Keep the scan bounded to
    # the install root; nested database trees belong under protected dirs or
    # explicit config paths.
    try:
        for entry in target.iterdir():
            if entry.is_file() and _SQLITE_FILE_RE.fullmatch(entry.name):
                protect(entry)
    except OSError:
        pass

    # InfiniDysk (and legacy NzbDAV installs) stores these databases directly in
    # CONFIG_PATH, which defaults to the mixed source/runtime root. Add absent paths so the
    # extraction boundary cannot introduce or overwrite them during updates.
    process_name = str(config.get("process_name") or "").lower()
    repo_name = str(config.get("repo_name") or "").lower()
    if any(name in process_name for name in {"infinidysk", "nzbdav"}) or repo_name in {
        "infinidysk",
        "nzbdav",
    }:
        for filename in (
            "db.sqlite",
            "metrics.sqlite",
            "warden.db",
            "usenet-migration.db",
        ):
            database = target / filename
            protect(database)
            for suffix in ("-wal", "-shm", "-journal"):
                protect(f"{database}{suffix}")
        protect(target / "session.key")

    if service_key == "tautulli" or repo_name == "tautulli":
        return tautulli_persistent_excludes(target_dir, protected)
    return sorted(protected)


def _kometa_config_file(config: dict, target_dir: str) -> Path:
    from utils.kometa_settings import (
        resolve_kometa_config_path,
        resolve_kometa_runtime_root,
    )

    # Resolve relative custom files against the runtime root and canonicalize
    # existing symlink components before any update cleanup or template staging.
    runtime = resolve_kometa_runtime_root(target_dir)
    return resolve_kometa_config_path(
        {**config, "config_dir": str(runtime)}, runtime_dir=runtime
    )


def _kometa_download_excludes(
    config: dict, target_dir: str, exclude_dirs: list[str]
) -> tuple[list[str] | None, str | None]:
    """Keep operator config contents while allowing only Kometa's bundled template."""
    try:
        config_file = _kometa_config_file(config, target_dir)
        config_dir = config_file.parent
        template_path = config_file.with_name(f"{config_file.name}.template")
        target = Path(os.path.abspath(target_dir))
        # The release archive always ships this canonical source template,
        # even when an operator selects a different destination filename.
        archive_template = target / "config" / "config.yml.template"
        result = []
        for excluded in exclude_dirs:
            path = Path(str(excluded))
            if not path.is_absolute():
                path = target / path
            if Path(os.path.abspath(path)) != config_dir:
                result.append(str(excluded))

        def preserve_existing(path: Path) -> None:
            if path in {template_path, archive_template}:
                return
            try:
                archive_template.relative_to(path)
            except ValueError:
                pass
            else:
                # When the selected config file lives at the runtime root,
                # keep other existing config files but do not exclude the
                # canonical template's parent directory from release updates.
                if path.is_dir() and not path.is_symlink():
                    for child in path.iterdir():
                        preserve_existing(Path(os.path.abspath(child)))
                    return
            result.append(str(path))

        if config_dir.exists():
            for entry in config_dir.iterdir():
                preserve_existing(Path(os.path.abspath(entry)))
        return sorted(set(result)), None
    except OSError:
        return (
            None,
            "Kometa's config directory could not be inspected safely; its files were retained.",
        )
    except ValueError as error:
        return None, str(error)


def _stage_kometa_config_template(
    config: dict, target_dir: str, staging_dir: str
) -> tuple[bool, str | None]:
    """Copy the bundled template from archive staging into its protected directory."""
    from utils.kometa_settings import MAX_KOMETA_CONFIG_BYTES

    source = Path(staging_dir) / "config" / "config.yml.template"
    try:
        metadata = source.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_size > MAX_KOMETA_CONFIG_BYTES
        ):
            return False, "Kometa's bundled config template is unsafe or oversized."
        content = source.read_text(encoding="utf-8")
        if not content.strip():
            return False, "Kometa's bundled config template is empty."
        config_file = _kometa_config_file(config, target_dir)
        template = config_file.with_name(f"{config_file.name}.template")
        atomic_write_private_text(template, content)
        return True, None
    except FileNotFoundError:
        return (
            False,
            "Kometa's bundled config template is missing from the source archive.",
        )
    except (OSError, UnicodeError, ValueError):
        return False, "Kometa's bundled config template could not be staged safely."


def _kometa_template_validator(config: dict, target_dir: str):
    def validate_template(staging_dir: str) -> tuple[bool, str | None]:
        return _stage_kometa_config_template(config, target_dir, staging_dir)

    return validate_template


def _nzbdav_prebuilt_architecture() -> str | None:
    machine = platform.machine().strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    return None


def _nzbdav_prebuilt_critical_paths(
    backend_relative: str = "app", frontend_relative: str = "frontend"
) -> tuple[str, ...]:
    return (
        f"{backend_relative}/NzbWebDAV",
        f"{backend_relative}/NzbWebDAV.dll",
        f"{backend_relative}/NzbWebDAV.deps.json",
        f"{backend_relative}/NzbWebDAV.runtimeconfig.json",
        f"{backend_relative}/librapidyenc.so",
        f"{backend_relative}/libe_sqlite3.so",
        f"{frontend_relative}/package.json",
        f"{frontend_relative}/dist-node/server.js",
        f"{frontend_relative}/build/server/index.js",
        f"{frontend_relative}/node_modules/express/package.json",
    )


def _nzbdav_prebuilt_file_manifest(root: str, relative_paths) -> list[dict]:
    entries = []
    for relative in relative_paths:
        candidate = Path(root, relative)
        if not candidate.is_file() or candidate.is_symlink():
            raise OSError(f"InfiniDysk prebuilt runtime file is missing: {relative}")
        entries.append(
            {
                "path": str(relative),
                "size": candidate.stat().st_size,
                "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
            }
        )
    return entries


def _validate_nzbdav_runtimeconfig(runtimeconfig_path: str) -> tuple[bool, str | None]:
    try:
        with open(runtimeconfig_path, encoding="utf-8") as handle:
            runtimeconfig = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return False, f"InfiniDysk prebuilt runtimeconfig is invalid: {error}"
    options = runtimeconfig.get("runtimeOptions") or {}
    frameworks = options.get("frameworks") or []
    if not any(
        str(item.get("name") or "") == "Microsoft.AspNetCore.App"
        and str(item.get("version") or "").startswith("10.")
        for item in frameworks
        if isinstance(item, dict)
    ):
        return False, "InfiniDysk prebuilt archive does not target ASP.NET Core 10."
    return True, None


def _validate_nzbdav_prebuilt_candidate(candidate_dir: str) -> tuple[bool, str | None]:
    backend_dir = os.path.join(candidate_dir, "backend")
    frontend_dir = os.path.join(candidate_dir, "frontend")
    try:
        _nzbdav_prebuilt_file_manifest(
            candidate_dir,
            _nzbdav_prebuilt_critical_paths("backend", "frontend"),
        )
    except OSError as error:
        return False, str(error)
    frontend_ready, frontend_error = _validate_nzbdav_frontend_runtime(frontend_dir)
    if not frontend_ready:
        return False, frontend_error
    runtime_ready, runtime_error = _validate_nzbdav_runtimeconfig(
        os.path.join(backend_dir, "NzbWebDAV.runtimeconfig.json")
    )
    if not runtime_ready:
        return False, runtime_error
    version_path = os.path.join(candidate_dir, "version.txt")
    try:
        if not Path(version_path).read_text(encoding="utf-8").strip():
            return False, "InfiniDysk prebuilt archive has an empty version marker."
    except OSError as error:
        return False, f"InfiniDysk prebuilt archive version is unavailable: {error}"
    return True, None


def _write_nzbdav_prebuilt_marker(config_dir: str, metadata: dict) -> None:
    marker_path = next(
        (
            os.path.join(config_dir, name)
            for name in (_NZBDAV_PREBUILT_MARKER, _NZBDAV_LEGACY_PREBUILT_MARKER)
            if os.path.isfile(os.path.join(config_dir, name))
        ),
        os.path.join(config_dir, _NZBDAV_PREBUILT_MARKER),
    )
    payload = {
        "format": _NZBDAV_PREBUILT_FORMAT,
        **metadata,
        "critical_files": _nzbdav_prebuilt_file_manifest(
            config_dir, _nzbdav_prebuilt_critical_paths()
        ),
    }
    temporary = f"{marker_path}.{secrets.token_hex(4)}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, marker_path)
    chown_single(marker_path, user_id, group_id)


def _nzbdav_prebuilt_runtime_ready(
    config_dir: str, backend_output_dir: str | None = None
) -> tuple[bool, str | None]:
    marker_path = next(
        (
            os.path.join(config_dir, name)
            for name in (_NZBDAV_PREBUILT_MARKER, _NZBDAV_LEGACY_PREBUILT_MARKER)
            if os.path.isfile(os.path.join(config_dir, name))
        ),
        os.path.join(config_dir, _NZBDAV_PREBUILT_MARKER),
    )
    try:
        with open(marker_path, encoding="utf-8") as handle:
            marker = json.load(handle)
        if marker.get("format") != _NZBDAV_PREBUILT_FORMAT:
            raise ValueError("unsupported marker format")
        entries = marker.get("critical_files")
        if not isinstance(entries, list) or not entries:
            raise ValueError("critical-file manifest is missing")
        for entry in entries:
            relative = Path(str((entry or {}).get("path") or ""))
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("critical-file path is unsafe")
            candidate = Path(config_dir, relative)
            if not candidate.is_file() or candidate.is_symlink():
                raise ValueError(f"critical file is missing: {relative}")
            if candidate.stat().st_size != int(entry.get("size", -1)):
                raise ValueError(f"critical file size changed: {relative}")
            if hashlib.sha256(candidate.read_bytes()).hexdigest() != entry.get(
                "sha256"
            ):
                raise ValueError(f"critical file digest changed: {relative}")
        configured_output = backend_output_dir or os.path.join(config_dir, "app")
        runtime_ready, runtime_error = _validate_nzbdav_runtimeconfig(
            os.path.join(configured_output, "NzbWebDAV.runtimeconfig.json")
        )
        if not runtime_ready:
            raise ValueError(runtime_error)
        frontend_ready, frontend_error = _validate_nzbdav_frontend_runtime(
            os.path.join(config_dir, "frontend")
        )
        if not frontend_ready:
            raise ValueError(frontend_error)
        return True, None
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        return False, f"InfiniDysk prebuilt runtime is not reusable: {error}"


def _nzbdav_installed_runtime_ready(config: dict) -> tuple[bool, str | None]:
    """Validate an installed InfiniDysk runtime without requiring its build marker."""

    config_dir = str(config.get("config_dir") or "/infinidysk")
    backend_output_dir = config.get("backend_output_dir") or os.path.join(
        config_dir, "app"
    )
    runtime_ready, runtime_error = _validate_nzbdav_runtimeconfig(
        os.path.join(backend_output_dir, "NzbWebDAV.runtimeconfig.json")
    )
    if not runtime_ready:
        return False, runtime_error
    backend_command, backend_error = _nzbdav_build_command(
        backend_output_dir,
        dotnet_dir=config_dir,
        prefer_native=True,
    )
    if not backend_command:
        return False, backend_error
    frontend_dir = _find_nzbdav_frontend_dir(config_dir, config)
    return _validate_nzbdav_frontend_runtime(frontend_dir)


def _nzbdav_named_release_channel(config: dict) -> bool:
    if not config.get("release_version_enabled"):
        return False
    release = str(config.get("release_version") or "").strip().lower()
    if not release or release in {"latest", "nightly", "prerelease"}:
        return False
    return not any(character.isdigit() for character in release)


def _validate_nzbdav_release_commit(config, release, commit):
    if not is_infinidysk_repository(config.get("repo_owner"), config.get("repo_name")):
        return True, None
    return validate_infinidysk_release(release, downloader, resolved_commit=commit)


def _resolve_nzbdav_release_selector(
    config: dict, requested_release: str | None
) -> tuple[str | None, str | None]:
    release_tag = str(requested_release or "latest").strip() or "latest"
    release_lower = release_tag.lower()
    official = is_infinidysk_repository(
        config.get("repo_owner"), config.get("repo_name")
    )
    if release_lower not in {"latest", "prerelease"}:
        if official:
            supported, error = validate_infinidysk_release(release_tag, downloader)
            if not supported:
                return None, error
        return release_tag, None

    if release_lower == "prerelease" and official:
        rc_sha, _ = downloader.get_ref_commit_sha(
            config.get("repo_owner"), config.get("repo_name"), "rc"
        )
        if rc_sha:
            on_v1, reason = infinidysk_commit_on_v1(rc_sha, downloader)
            if on_v1:
                return "rc", None
            if on_v1 is None:
                return None, f"infinidysk rc check failed: {reason}"

    resolved_tag, error = downloader.get_latest_release(
        config.get("repo_owner"),
        config.get("repo_name"),
        prerelease=release_lower == "prerelease",
    )
    if resolved_tag:
        return resolved_tag, None
    channel = "prerelease" if release_lower == "prerelease" else "stable release"
    return None, error or f"latest InfiniDysk {channel} could not be resolved"


def _select_nzbdav_prebuilt_asset(
    release_info: dict,
    architecture: str,
    repo_name: str | None,
    release_tag: str | None = None,
) -> tuple[dict | None, str | None]:
    expected_suffix = f"-linux-{architecture}.tar.gz"
    supported_prefixes = ("infinidysk-", "nzbdav-")
    matching_assets = [
        asset
        for asset in release_info.get("assets", [])
        if str(asset.get("name") or "").lower().startswith(supported_prefixes)
        and str(asset.get("name") or "").lower().endswith(expected_suffix)
    ]
    if not matching_assets:
        return None, (
            "release does not provide an InfiniDysk/NzbDAV "
            f"linux-{architecture} archive"
        )

    configured_prefix = f"{str(repo_name or '').strip().lower()}-"
    preferred_prefixes = []
    for prefix in (configured_prefix, "infinidysk-", "nzbdav-"):
        if prefix in supported_prefixes and prefix not in preferred_prefixes:
            preferred_prefixes.append(prefix)
    for prefix in preferred_prefixes:
        preferred = [
            asset
            for asset in matching_assets
            if str(asset.get("name") or "").lower().startswith(prefix)
        ]
        normalized_tag = (
            str(release_tag or release_info.get("tag_name") or "").strip().lower()
        )
        if normalized_tag:
            exact_name = f"{prefix}{normalized_tag}{expected_suffix}"
            exact = [
                asset
                for asset in preferred
                if str(asset.get("name") or "").lower() == exact_name
            ]
            if len(exact) == 1:
                return exact[0], None
        if len(preferred) == 1:
            return preferred[0], None
        if len(preferred) > 1:
            return None, (
                f"release provides multiple {prefix.rstrip('-')} "
                f"linux-{architecture} archives"
            )
    return None, f"release provides ambiguous linux-{architecture} archives"


def _nzbdav_prebuilt_archive_roots(asset_name: str, release_tag: str) -> list[str]:
    """Return bounded accepted roots for an official prebuilt archive."""

    stem = asset_name.removesuffix(".tar.gz")
    roots = [stem]
    match = re.fullmatch(
        r"(?:infinidysk|nzbdav)-.+-linux-(x64|arm64)", stem, re.IGNORECASE
    )
    if match:
        architecture = match.group(1).lower()
        # A rolling release asset (notably ``rc``) is a renamed byte-for-byte
        # copy whose archive root retains the concrete semantic version.
        roots.extend(
            [
                f"infinidysk-*-linux-{architecture}",
                f"nzbdav-*-linux-{architecture}",
            ]
        )
    return roots


def _install_nzbdav_prebuilt_release(
    config: dict,
    process_name: str,
    requested_release: str,
    target_dir: str,
    *,
    original_selector: str | None = None,
) -> tuple[dict | None, str | None]:
    architecture = _nzbdav_prebuilt_architecture()
    if not architecture:
        return (
            None,
            f"no InfiniDysk prebuilt archive is supported for {platform.machine()}",
        )

    release_tag, error = _resolve_nzbdav_release_selector(config, requested_release)
    if not release_tag:
        return None, error
    if service_postgres_enabled(config) or str(
        (config.get("env") or {}).get("DATABASE_PROVIDER") or ""
    ).strip().lower() in {"postgres", "postgresql"}:
        release_safe, release_error = _validate_infinidysk_postgres_resolved_release(
            config, release_tag
        )
        if not release_safe:
            return None, release_error

    release_info, release_error = downloader.fetch_github_release_info(
        config.get("repo_owner"), config.get("repo_name"), release_tag
    )
    if not release_info:
        return None, release_error or f"release {release_tag} has no GitHub release"
    asset, asset_error = _select_nzbdav_prebuilt_asset(
        release_info, architecture, config.get("repo_name"), release_tag
    )
    if not asset:
        return None, f"release {release_tag} {asset_error}"
    asset_name = str(asset.get("name") or "")
    published_digest = str(asset.get("digest") or "").strip().lower()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", published_digest):
        return (
            None,
            f"release asset {asset.get('name')} has no published SHA-256 digest",
        )
    asset_url = str(asset.get("browser_download_url") or "").strip()
    if not asset_url:
        return None, f"release asset {asset.get('name')} has no download URL"
    release_sha, sha_error = downloader.get_ref_commit_sha(
        config.get("repo_owner"), config.get("repo_name"), release_tag
    )
    if not release_sha:
        return (
            None,
            sha_error or f"release tag {release_tag} commit could not be resolved",
        )
    release_target = str(release_info.get("target_commitish") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{40}", release_target) and release_target != release_sha:
        return (
            None,
            f"release {release_tag} archives target {release_target[:8]}, but the "
            f"tag now points to {release_sha[:8]}",
        )

    source_safe, source_error = _validate_nzbdav_release_commit(
        config, release_tag, release_sha
    )
    if not source_safe:
        return None, source_error

    staging_parent = _same_filesystem_staging_parent(target_dir)
    os.makedirs(staging_parent, exist_ok=True)
    candidate_dir = tempfile.mkdtemp(
        prefix=".infinidysk-prebuilt-candidate-", dir=staging_parent
    )
    try:
        success, error = downloader.download_and_extract(
            asset_url,
            candidate_dir,
            zip_folder_name=_nzbdav_prebuilt_archive_roots(asset_name, release_tag),
            expected_sha256=published_digest,
        )
        if not success:
            return None, error
        candidate_ready, candidate_error = _validate_nzbdav_prebuilt_candidate(
            candidate_dir
        )
        if not candidate_ready:
            INSTALL_CACHE.invalidate_download(asset_url, "invalid-infinidysk-prebuilt")
            return None, candidate_error

        backend_output_dir = config.get("backend_output_dir") or os.path.join(
            target_dir, "app"
        )
        frontend_dir = os.path.join(target_dir, "frontend")
        candidate_app_dir = os.path.join(candidate_dir, "app")
        os.replace(os.path.join(candidate_dir, "backend"), candidate_app_dir)
        marker = f"{release_tag}-{release_sha[:8]}"
        application_version = _nzbdav_release_application_version(
            release_tag,
            release_info=release_info,
            packaged_version=_read_nzbdav_packaged_version(candidate_dir),
        )
        marker_metadata = {
            "release_tag": release_tag,
            "source_commit": release_sha,
            "asset_name": asset.get("name"),
            "asset_sha256": published_digest.removeprefix("sha256:"),
            "version_marker": marker,
            "installed_at": int(time.time()),
        }
        _write_nzbdav_prebuilt_marker(candidate_dir, marker_metadata)
        _write_nzbdav_install_info(
            candidate_dir,
            method="prebuilt",
            requested_selector=original_selector or requested_release,
            resolved_release=release_tag,
            source_commit=release_sha,
            asset_name=asset_name,
            installed_at=marker_metadata["installed_at"],
            application_version=application_version,
        )
        for candidate_path in (
            candidate_app_dir,
            os.path.join(candidate_dir, "frontend"),
        ):
            owned, ownership_error = chown_recursive(candidate_path, user_id, group_id)
            if not owned:
                return None, f"prebuilt ownership validation failed: {ownership_error}"
        activated, activation_error = _activate_nzbdav_build_artifact(
            [
                (candidate_app_dir, backend_output_dir),
                (os.path.join(candidate_dir, "frontend"), frontend_dir),
                (
                    os.path.join(candidate_dir, _NZBDAV_PREBUILT_MARKER),
                    os.path.join(target_dir, _NZBDAV_PREBUILT_MARKER),
                ),
                (
                    os.path.join(candidate_dir, _NZBDAV_INSTALL_STATE),
                    os.path.join(target_dir, _NZBDAV_INSTALL_STATE),
                ),
            ]
        )
        if not activated:
            return None, f"prebuilt activation failed safely: {activation_error}"
        try:
            os.remove(os.path.join(target_dir, _NZBDAV_SOURCE_BUILD_MARKER))
        except FileNotFoundError:
            pass
        logger.info(
            "Installed verified InfiniDysk prebuilt archive %s (%s).",
            asset.get("name"),
            published_digest,
        )
        return {
            "release_tag": release_tag,
            "source_commit": release_sha,
            "asset_name": asset.get("name"),
            "asset_sha256": published_digest.removeprefix("sha256:"),
            "version_marker": marker,
            "application_version": application_version,
        }, None
    except (OSError, TypeError, ValueError) as error:
        return None, str(error)
    finally:
        shutil.rmtree(candidate_dir, ignore_errors=True)


def setup_release_version(
    process_handler, config, process_name, key, *, resolved_release=None
):
    """Install a checked tag without detaching guards from live configuration."""
    release_version = resolved_release or str(config.get("release_version") or "latest")
    if key in {"dumb_frontend", "cli_debrid", "zilean"}:
        from utils.image_runtime_overrides import (
            ImageRuntimeOverrideError,
            ensure_image_runtime_override,
        )

        try:
            with _get_install_lock(key):
                result = ensure_image_runtime_override(key, config, force=True)
            if result is not None:
                return True, None
        except ImageRuntimeOverrideError as error:
            return False, str(error)
    if key == "bazarr":
        from utils.bazarr_runtime import BazarrRuntimeError, install_bazarr_runtime

        try:
            with _get_install_lock("bazarr"):
                install_bazarr_runtime(config, force=True)
            return True, None
        except BazarrRuntimeError as error:
            return False, str(error)
    if key in {"phalanx_db", "riven_frontend", "riven_backend"}:
        from utils.node_program_runtime import install_node_program

        try:
            install_node_program(
                key,
                config,
                force=True,
                downloader=downloader,
                resolved_release=resolved_release,
            )
            return True, None
        except (RuntimeError, OSError, ValueError) as error:
            return False, str(error)
    if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
        return infinidysk_v2_runtime.ensure_active_v2_runtime(
            process_handler, process_name, config
        )
    # Standalone releases replace only executable bytes, never state.
    if key == "zurg" or key == "decypharr" and not _source_build_enabled(config):
        from utils.standalone_runtime import install_named_native_release

        try:
            install_named_native_release(
                key,
                config,
                selector=None if resolved_release else release_version,
                resolved_release=resolved_release,
                force=True,
                downloader=downloader,
            )
        except (RuntimeError, OSError, ValueError) as error:
            return False, str(error)
        return additional_setup(process_handler, process_name, config, key)
    logger.info(f"Using release version {release_version} for {process_name}")

    if key in {"sonarr", "radarr", "lidarr", "sportarr", "prowlarr", "readarr"}:
        from utils.arr import ArrInstaller

        target = config.get("install_dir") or f"/opt/{key}"
        installer = ArrInstaller(
            key,
            install_dir=target,
            branch=config.get("branch"),
            repo_owner=config.get("repo_owner"),
            repo_name=config.get("repo_name"),
            release_selector=release_version,
            application_config=config,
        )
        with _get_install_lock(key):
            return installer.install(force=True)

    if key in {"whisparr", "whisparr-v3"}:
        try:
            resolve_whisparr_version(config)
            whisparr_release_selector(config)
        except WhisparrConfigurationError as error:
            return False, str(error)
    if key == "infinidysk":
        source_safe, source_error = _validate_infinidysk_postgres_source(config)
        if not source_safe:
            return False, source_error

    if key == "authelia":
        try:
            installed = install_authelia_release(
                config.get("install_dir") or "/authelia",
                release_version,
                force=True,
                process_name=process_name,
                configuration_guard=_authelia_source_guard(config),
            )
            versions.version_write(
                process_name,
                key,
                version_path=os.path.join(
                    config.get("install_dir") or "/authelia", "version.txt"
                ),
                version=installed,
            )
        except (AutheliaSetupError, requests.RequestException) as exc:
            return False, str(exc)
        return additional_setup(process_handler, process_name, config, key)

    if key == "mediastorm":
        try:
            requested_version = mediastorm_install_selector(config)
            result = install_mediastorm_runtime(config, requested_version)
        except MediaStormInstallError as exc:
            return False, str(exc)
        success, error = chown_recursive(result["runtime_dir"], user_id, group_id)
        if not success:
            return False, error
        logger.info(
            "Installed mediastorm %s from OCI image %s:%s@%s.",
            result["version"],
            "godver3/mediastorm",
            result["oci_reference"],
            result["image_digest"],
        )
        return True, None

    if key == "cloudflared":
        success, error = _download_cloudflared_binary(
            config,
            os.path.join(config.get("config_dir") or "/cloudflared", "cloudflared"),
            resolved_release=release_version,
            force=True,
        )
        if not success:
            return False, error
        return additional_setup(process_handler, process_name, config, key)

    if key == "cleanuparr":
        from utils.cleanuparr_installer import install_cleanuparr_runtime

        try:
            with _get_install_lock(f"cleanuparr:{config.get('runtime_dir')}"):
                install_cleanuparr_runtime(config, force=True)
        except (OSError, ValueError, RuntimeError) as error:
            return False, str(error)
        return True, None

    if key == "silo":
        try:
            with _get_install_lock("silo"):
                install_silo_runtime(config, force=True)
        except SiloInstallError as error:
            return False, str(error)
        return True, None

    if key == "audiobookshelf":
        try:
            with _get_install_lock("audiobookshelf"):
                install_audiobookshelf_runtime(config, force=True)
        except AudiobookshelfInstallError as error:
            return False, str(error)
        return True, None

    if key == "navidrome":
        try:
            with _get_install_lock("navidrome"):
                install_navidrome_runtime(config, force=True)
        except NavidromeInstallError as error:
            return False, str(error)
        return True, None

    if key == "kavita":
        try:
            with _get_install_lock("kavita"):
                install_kavita_runtime(
                    config,
                    force=True,
                    service_uid=CONFIG_MANAGER.get("puid"),
                    service_gid=CONFIG_MANAGER.get("pgid"),
                )
        except (KavitaInstallError, KavitaConfigurationError) as error:
            return False, str(error)
        return True, None

    if key == "chaptarr":
        try:
            with _get_install_lock("chaptarr"):
                install_chaptarr_runtime(config, force=True)
        except ChaptarrInstallError as error:
            return False, str(error)
        return True, None

    if key == "sabnzbd":
        try:
            with SABNZBD_INSTALL_LOCK:
                install_sabnzbd_runtime(config, force=True)
        except SABnzbdInstallError as error:
            return False, str(error)
        return True, None

    if key == "aiostreams":
        try:
            result = install_aiostreams_runtime(config)
        except AIOStreamsInstallError as exc:
            return False, str(exc)
        success, error = chown_recursive(result["runtime_dir"], user_id, group_id)
        if not success:
            return False, error
        logger.info(
            "Installed AIOStreams %s from OCI image %s:%s@%s.",
            result["version"],
            AIOSTREAMS_OCI_REPOSITORY,
            result["oci_reference"],
            result["image_digest"],
        )
        return True, None

    if key in [
        "bazarr",
        "sonarr",
        "radarr",
        "sportarr",
        "lidarr",
        "prowlarr",
        "readarr",
    ]:
        target_dir = os.path.join(f"/opt/{key.lower()}")
    else:
        target_dir = config["config_dir"]

    if key == "kometa":
        try:
            from utils.kometa_settings import resolve_kometa_runtime_root

            target_dir = str(resolve_kometa_runtime_root(target_dir))
            _kometa_config_file(config, target_dir)
        except (OSError, ValueError) as error:
            return False, str(error)

    if key != "infinidysk":
        os.makedirs(target_dir, exist_ok=True)

    if key == "altmount":
        from utils.altmount_settings import download_altmount_binary

        altmount_bin = os.path.join(target_dir, "altmount")
        success, error = download_altmount_binary(
            config, altmount_bin, force=True, resolved_release=release_version
        )
        if not success:
            return False, f"Failed to download release: {error}"
        return additional_setup(process_handler, process_name, config, key)

    nzbdav_release_marker = None
    nzbdav_prebuilt_error = None
    nzbdav_requested_release = None
    nzbdav_resolved_release = None
    nzbdav_release_sha = None
    download_release_version = release_version
    if key == "infinidysk":
        requested_release = str(
            resolved_release or config.get("release_version") or ""
        ).strip()
        resolved_release, resolve_error = _resolve_nzbdav_release_selector(
            config, requested_release
        )
        if not resolved_release:
            return False, resolve_error
        if service_postgres_enabled(config) or str(
            (config.get("env") or {}).get("DATABASE_PROVIDER") or ""
        ).strip().lower() in {"postgres", "postgresql"}:
            release_safe, release_error = (
                _validate_infinidysk_postgres_resolved_release(config, resolved_release)
            )
            if not release_safe:
                return False, release_error
        release_sha, release_sha_error = downloader.get_ref_commit_sha(
            config.get("repo_owner"),
            config.get("repo_name"),
            resolved_release,
        )
        if not release_sha:
            return False, release_sha_error
        source_safe, source_error = _validate_nzbdav_release_commit(
            config, resolved_release, release_sha
        )
        if not source_safe:
            return False, source_error
        os.makedirs(target_dir, exist_ok=True)
        nzbdav_release_marker = f"{resolved_release}-{release_sha[:8]}"
        nzbdav_requested_release = requested_release
        nzbdav_resolved_release = resolved_release
        nzbdav_release_sha = release_sha
        download_release_version = release_sha

        prebuilt, prebuilt_error = _install_nzbdav_prebuilt_release(
            config,
            process_name,
            resolved_release,
            target_dir,
            original_selector=requested_release,
        )
        if prebuilt:
            versions.version_write(
                process_name,
                key,
                version_path=os.path.join(target_dir, "version.txt"),
                version=prebuilt["version_marker"],
            )
            return True, None
        logger.warning(
            "Verified InfiniDysk prebuilt archive was unavailable or invalid (%s); "
            "falling back to the existing source-build path.",
            prebuilt_error or "unknown archive error",
        )
        nzbdav_prebuilt_error = prebuilt_error or "unknown archive error"

    exclude_dirs = _update_persistent_excludes(config, target_dir, service_key=key)
    if config.get("clear_on_update"):
        success, error = clear_directory(target_dir, exclude_dirs)
        if not success:
            return False, f"Failed to clear directory: {error}"

    if key == "infinidysk":
        success, error = _prepare_nzbdav_source_tree(target_dir)
        if not success:
            return False, error
    elif key == "decypharr":
        success, error = _prepare_decypharr_source_tree(target_dir)
        if not success:
            return False, error

    download_excludes = exclude_dirs
    staging_validator = None
    if key == "kometa":
        download_excludes, error = _kometa_download_excludes(
            config, target_dir, exclude_dirs
        )
        if error:
            return False, error
        staging_validator = _kometa_template_validator(config, target_dir)

    success, error = downloader.download_release_version(
        process_name=process_name,
        key=key,
        repo_owner=config["repo_owner"],
        repo_name=config["repo_name"],
        release_version=download_release_version,
        target_dir=target_dir,
        zip_folder_name=None,
        exclude_dirs=download_excludes,
        staging_validator=(
            _validate_cli_debrid_source if key == "cli_debrid" else staging_validator
        ),
    )
    if not success:
        return False, f"Failed to download release: {error}"

    if key == "zurg":
        downloader.set_permissions(config["command"], 0o755)
        if not os.path.exists(os.path.join(config["config_dir"], "logs")):
            os.makedirs(os.path.join(config["config_dir"], "logs"), exist_ok=True)
            _chown_recursive_or_raise(
                config["config_dir"],
                CONFIG_MANAGER.get("puid"),
                CONFIG_MANAGER.get("pgid"),
            )

    if key == "zilean":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )

    elif key == "decypharr":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )
    elif key == "tautulli":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )
    elif key == "seerr":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )
    elif key == "pulsarr":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )
    elif key == "maintainerr":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )
    elif key in {"traefik_proxy_admin", "cloudflared", "neutarr"}:
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=release_version,
        )

    success, error = additional_setup(process_handler, process_name, config, key)
    if not success:
        return False, error

    if key == "infinidysk":
        versions.version_write(
            process_name,
            key,
            version_path=os.path.join(config["config_dir"], "version.txt"),
            version=nzbdav_release_marker,
        )
        _record_nzbdav_source_install(
            config["config_dir"],
            requested_selector=nzbdav_requested_release or config["release_version"],
            resolved_release=nzbdav_resolved_release,
            source_commit=nzbdav_release_sha,
            fallback_reason=nzbdav_prebuilt_error,
            application_version=_nzbdav_release_application_version(
                nzbdav_resolved_release
            ),
        )

    return True, None


def setup_branch_version(process_handler, config, process_name, key):
    """Install an exact commit pin or a configured branch source archive."""
    if key in {"dumb_frontend", "cli_debrid", "zilean"}:
        from utils.image_runtime_overrides import (
            ImageRuntimeOverrideError,
            ensure_image_runtime_override,
        )

        try:
            with _get_install_lock(key):
                result = ensure_image_runtime_override(key, config, force=True)
            if result is not None:
                return True, None
        except ImageRuntimeOverrideError as error:
            return False, str(error)
    if key in {"phalanx_db", "riven_frontend", "riven_backend"}:
        from utils.node_program_runtime import install_node_program

        try:
            install_node_program(key, config, force=True, downloader=downloader)
            return True, None
        except (RuntimeError, OSError, ValueError) as error:
            return False, str(error)
    # Environment overrides can reintroduce the old owner after config migration.
    # Use the canonical pair for native downloads, state checks and state writes
    # without rewriting the operator's environment or shared configuration.
    if key == "dumb_frontend":
        config = dict(config)
        repository = f"{config['repo_owner']}/{config['repo_name']}"
        config["repo_owner"], config["repo_name"] = canonical_frontend_repository(
            repository
        ).split("/", 1)
    if key == "sabnzbd":
        try:
            with SABNZBD_INSTALL_LOCK:
                install_sabnzbd_runtime(config, force=True)
        except SABnzbdInstallError as error:
            return False, str(error)
        return True, None

    def _branch_state_path(target_dir: str, service_key: str) -> str:
        process_slug = re.sub(
            r"[^a-z0-9]+", "-", str(process_name or service_key).lower()
        ).strip("-")
        target_hash = hashlib.sha256(
            os.path.realpath(target_dir).encode("utf-8")
        ).hexdigest()[:8]
        return os.path.join(
            _BRANCH_STATE_DIR,
            f"{service_key}-{process_slug or service_key}-{target_hash}.json",
        )

    def _legacy_branch_state_path(target_dir: str) -> str:
        return os.path.join(target_dir, ".dumb_branch_state.json")

    def _read_branch_state(target_dir: str, service_key: str) -> dict:
        for state_path in (
            _branch_state_path(target_dir, service_key),
            os.path.join(_BRANCH_STATE_DIR, f"{service_key}.json"),
            _legacy_branch_state_path(target_dir),
        ):
            if not os.path.isfile(state_path):
                continue
            try:
                with open(state_path, "r") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception as e:
                logger.debug("Failed reading branch state at %s: %s", state_path, e)
        return {}

    def _write_branch_state(target_dir: str, service_key: str, state: dict):
        state_path = _branch_state_path(target_dir, service_key)
        try:
            os.makedirs(os.path.dirname(state_path), exist_ok=True)
            with open(state_path, "w") as f:
                json.dump(state, f, indent=2)
            chown_single(os.path.dirname(state_path), user_id, group_id)
            chown_single(state_path, user_id, group_id)
        except Exception as e:
            logger.debug("Failed writing branch state at %s: %s", state_path, e)

    def _fetch_branch_head_sha(repo_owner: str, repo_name: str, branch: str):
        return downloader.get_ref_commit_sha(repo_owner, repo_name, branch)

    def _has_branch_runtime_artifacts(target_dir: str, service_key: str) -> bool:
        if service_key == "riven_backend":
            return os.path.isfile(
                os.path.join(target_dir, "pyproject.toml")
            ) and os.path.isfile(os.path.join(target_dir, "venv", "bin", "python"))
        if service_key == "riven_frontend":
            return _riven_frontend_runtime_ready(target_dir)
        if service_key == "decypharr":
            return os.path.isfile(
                os.path.join(target_dir, "decypharr")
            ) and os.path.isfile(os.path.join(target_dir, "version.txt"))
        if service_key == "infinidysk":
            backend_output_dir = config.get("backend_output_dir") or os.path.join(
                target_dir, "app"
            )
            has_output = False
            try:
                if os.path.isdir(backend_output_dir):
                    has_output = any(os.scandir(backend_output_dir))
            except Exception:
                has_output = False
            return (
                has_output
                and os.path.isfile(os.path.join(target_dir, "version.txt"))
                and _nzbdav_source_build_is_current(target_dir)
            )
        if service_key == "maintainerr":
            return _maintainerr_runtime_ready(target_dir) and os.path.isfile(
                os.path.join(target_dir, "version.txt")
            )
        if service_key == "kometa":
            return _kometa_runtime_artifacts_ready(target_dir)
        if service_key == "dumb_frontend":
            return os.path.isfile(
                os.path.join(target_dir, ".output", "server", "index.mjs")
            )
        if service_key == "traefik_proxy_admin":
            return os.path.isfile(
                os.path.join(target_dir, "package.json")
            ) and os.path.isfile(os.path.join(target_dir, ".next", "BUILD_ID"))
        if service_key == "cli_debrid":
            valid, _ = _validate_cli_debrid_source(target_dir)
            return valid
        if service_key == "phalanx_db":
            return os.path.isfile(os.path.join(target_dir, "package.json"))
        if service_key == "tautulli":
            return os.path.isfile(os.path.join(target_dir, "Tautulli.py"))
        if service_key == "pulsarr":
            return os.path.isfile(os.path.join(target_dir, "dist", "server.js"))
        if service_key == "profilarr":
            from utils.profilarr_settings import profilarr_runtime_ready

            return profilarr_runtime_ready(target_dir)
        if service_key == "seerr":
            return os.path.isfile(os.path.join(target_dir, "dist", "index.js"))
        if service_key == "zilean":
            return bool(
                glob.glob(os.path.join(target_dir, "app", "*.runtimeconfig.json"))
            )
        return False

    infinidysk_v1_verified = False
    if key == "infinidysk":
        if infinidysk_v2_runtime.is_v2(config):
            return False, "InfiniDysk 2.x does not support branch or commit installs"
        source_safe, source_error = _validate_infinidysk_postgres_source(config)
        if not source_safe:
            return False, source_error
        pinned_commit = str(config.get("commit_sha") or "").strip().lower()
        pinned_state = (
            _read_branch_state(config["config_dir"], key) if pinned_commit else {}
        )
        # Was checked when installed; starting it downloads nothing new.
        pinned_commit_installed = (
            bool(pinned_commit)
            and pinned_state.get("infinidysk_v1_verified") is True
            and pinned_state.get("source_kind") == "commit"
            and pinned_state.get("commit_sha") == pinned_commit
            and pinned_state.get("repo_owner") == config.get("repo_owner")
            and pinned_state.get("repo_name") == config.get("repo_name")
            and _has_branch_runtime_artifacts(config["config_dir"], key)
            and _commit_version_marker_matches(config["config_dir"], pinned_commit)
        )
        if not pinned_commit_installed:
            source_safe, source_error = validate_infinidysk_source(config, downloader)
            if not source_safe:
                return False, source_error
        infinidysk_v1_verified = True

    if key in [
        "bazarr",
        "sonarr",
        "radarr",
        "sportarr",
        "lidarr",
        "prowlarr",
        "readarr",
    ]:
        target_dir = os.path.join(f"/opt/{key.lower()}")
    else:
        target_dir = config["config_dir"]
    if key == "kometa":
        try:
            from utils.kometa_settings import resolve_kometa_runtime_root

            target_dir = str(resolve_kometa_runtime_root(target_dir))
            _kometa_config_file(config, target_dir)
        except (OSError, ValueError) as error:
            return False, str(error)
    commit_sha, commit_error = _normalize_commit_sha(config.get("commit_sha"))
    if commit_error:
        return False, commit_error
    if commit_sha and key not in COMMIT_PIN_SERVICE_KEYS:
        return False, f"Commit pinning is not supported for {process_name}."

    if key == "zurg":
        return False, "Source branch and commit installs are not supported for Zurg."
    else:
        immutable_infinidysk_branch = (
            key == "infinidysk"
            and not commit_sha
            and is_infinidysk_repository(
                config.get("repo_owner"), config.get("repo_name")
            )
        )
        if not immutable_infinidysk_branch:
            os.makedirs(target_dir, exist_ok=True)
        if commit_sha:
            source_kind = "commit"
            source_ref = commit_sha
            current_sha = commit_sha
            logger.info("Using commit %s for %s", commit_sha, process_name)
            source_url, zip_folder_name = downloader.get_commit(
                config["repo_owner"], config["repo_name"], commit_sha
            )
            if not source_url:
                return False, f"Failed to fetch commit {commit_sha}"
        else:
            source_kind = "branch"
            source_ref = (config.get("branch") or "main").strip() or "main"
            logger.info("Using branch %s for %s", source_ref, process_name)
            if immutable_infinidysk_branch:
                current_sha, sha_error = _fetch_branch_head_sha(
                    config["repo_owner"], config["repo_name"], source_ref
                )
                if not current_sha:
                    return False, sha_error or f"Failed to resolve branch {source_ref}"
                source_safe, source_error = validate_infinidysk_source(
                    {**config, "commit_sha": current_sha}, downloader
                )
                if not source_safe:
                    return False, source_error
                source_url, zip_folder_name = downloader.get_commit(
                    config["repo_owner"], config["repo_name"], current_sha
                )
            else:
                source_url, zip_folder_name = downloader.get_branch(
                    config["repo_owner"], config["repo_name"], source_ref
                )
                if not source_url:
                    return False, f"Failed to fetch branch {source_ref}"
                current_sha, sha_error = _fetch_branch_head_sha(
                    config["repo_owner"], config["repo_name"], source_ref
                )
            if not source_url:
                return False, f"Failed to fetch branch {source_ref}"
            if immutable_infinidysk_branch:
                os.makedirs(target_dir, exist_ok=True)
            if not current_sha and sha_error:
                logger.debug(
                    "Branch head SHA lookup failed for %s: %s. Continuing with install.",
                    process_name,
                    sha_error,
                )

        if key in COMMIT_PIN_SERVICE_KEYS:
            if current_sha:
                previous_state = _read_branch_state(target_dir, key)
                previous_kind = previous_state.get("source_kind") or "branch"
                previous_ref = previous_state.get("source_ref") or previous_state.get(
                    "branch"
                )
                previous_repo = (
                    previous_state.get("repo_owner"),
                    previous_state.get("repo_name"),
                )
                if key == "dumb_frontend" and all(
                    isinstance(part, str) for part in previous_repo
                ):
                    previous_repo = tuple(
                        canonical_frontend_repository("/".join(previous_repo)).split(
                            "/", 1
                        )
                    )
                state_matches = (
                    previous_repo == (config["repo_owner"], config["repo_name"])
                    and previous_kind == source_kind
                    and previous_ref == source_ref
                    and previous_state.get("commit_sha") == current_sha
                    and _has_branch_runtime_artifacts(target_dir, key)
                )
                marker_matches = not commit_sha or _commit_version_marker_matches(
                    target_dir,
                    commit_sha,
                    config.get("config_file") if key == "kometa" else None,
                )
                if state_matches and marker_matches:
                    if (
                        key == "infinidysk"
                        and not Path(target_dir, _NZBDAV_INSTALL_STATE).is_file()
                    ):
                        _record_nzbdav_source_install(
                            target_dir,
                            requested_selector=source_ref,
                            source_commit=current_sha,
                        )
                    if infinidysk_v1_verified and not previous_state.get(
                        "infinidysk_v1_verified"
                    ):
                        _write_branch_state(
                            target_dir,
                            key,
                            {**previous_state, "infinidysk_v1_verified": True},
                        )
                    logger.info(
                        "%s '%s' unchanged for %s (%s); skipping reinstall/setup.",
                        source_kind.capitalize(),
                        source_ref,
                        process_name,
                        current_sha[:8],
                    )
                    return True, None
                if state_matches and commit_sha and not marker_matches:
                    logger.info(
                        "Cached commit state for %s matches %s, but the installed "
                        "version marker does not; reinstalling the configured commit.",
                        process_name,
                        commit_sha[:12],
                    )

        additional_preserve_paths = []
        if config.get("clear_on_update"):
            if key == "decypharr":
                additional_preserve_paths = [
                    os.path.join(target_dir, "pkg", "server", "assets", "build"),
                    os.path.join(target_dir, ".dumb_frontend_build_fingerprint"),
                ]
        exclude_dirs = _update_persistent_excludes(
            config,
            target_dir,
            additional_preserve_paths,
            service_key=key,
        )
        if config.get("clear_on_update"):
            success, error = clear_directory(target_dir, exclude_dirs)
            if not success:
                return False, f"Failed to clear directory: {error}"

        if key == "infinidysk":
            success, error = _prepare_nzbdav_source_tree(target_dir)
            if not success:
                return False, error
        elif key == "decypharr":
            success, error = _prepare_decypharr_source_tree(target_dir)
            if not success:
                return False, error

        download_excludes = exclude_dirs
        staging_validator = None
        if key == "kometa":
            download_excludes, error = _kometa_download_excludes(
                config, target_dir, exclude_dirs
            )
            if error:
                return False, error
            staging_validator = _kometa_template_validator(config, target_dir)

        success, error = downloader.download_and_extract(
            source_url,
            target_dir,
            zip_folder_name=zip_folder_name,
            exclude_dirs=download_excludes,
            staging_validator=(
                _validate_cli_debrid_source
                if key == "cli_debrid"
                else staging_validator
            ),
        )
        if not success:
            return False, f"Failed to download source archive: {error}"

        if not commit_sha and key in {
            "infinidysk",
            "neutarr",
            "pulsarr",
            "maintainerr",
        }:
            branch_name = (config.get("branch") or "main").strip() or "main"
            if immutable_infinidysk_branch:
                branch_sha, branch_sha_error = current_sha, None
            else:
                branch_sha, branch_sha_error = _fetch_branch_head_sha(
                    config["repo_owner"], config["repo_name"], branch_name
                )
            if branch_sha:
                branch_version = f"{branch_name}-{branch_sha[:8]}"
            else:
                if branch_sha_error:
                    logger.debug(
                        "Failed to resolve branch SHA for %s: %s",
                        process_name,
                        branch_sha_error,
                    )
                branch_version = f"branch-{branch_name}"

            versions.version_write(
                process_name=config.get("process_name") or process_name,
                key=key,
                version_path=os.path.join(target_dir, "version.txt"),
                version=branch_version,
            )

        success, error = additional_setup(process_handler, process_name, config, key)
        if not success:
            return False, error

        if key in COMMIT_PIN_SERVICE_KEYS:
            if commit_sha:
                versions.version_write(
                    process_name=config.get("process_name") or process_name,
                    key=key,
                    version_path=os.path.join(target_dir, "version.txt"),
                    version=f"commit-{commit_sha[:12]}",
                )
            elif key == "dumb_frontend":
                frontend_branch_version = (
                    f"{source_ref}-{current_sha[:8]}"
                    if current_sha
                    else f"branch-{source_ref}"
                )
                marker_written, marker_error = versions.version_write(
                    process_name=config.get("process_name") or process_name,
                    key=key,
                    version_path=os.path.join(target_dir, "version.txt"),
                    version=frontend_branch_version,
                )
                if not marker_written:
                    return (
                        False,
                        "Failed to record the installed frontend branch revision: "
                        f"{marker_error}",
                    )
            if source_kind == "branch" and not immutable_infinidysk_branch:
                current_sha, _ = _fetch_branch_head_sha(
                    config["repo_owner"], config["repo_name"], source_ref
                )
            if current_sha:
                _write_branch_state(
                    target_dir,
                    key,
                    {
                        "repo_owner": config["repo_owner"],
                        "repo_name": config["repo_name"],
                        "source_kind": source_kind,
                        "source_ref": source_ref,
                        "branch": source_ref if source_kind == "branch" else None,
                        "commit_sha": current_sha,
                        "updated_at": int(time.time()),
                        **(
                            {"infinidysk_v1_verified": True}
                            if infinidysk_v1_verified
                            else {}
                        ),
                    },
                )
        if key == "infinidysk":
            _record_nzbdav_source_install(
                target_dir,
                requested_selector=source_ref,
                source_commit=current_sha or commit_sha,
            )

    return True, None


def additional_setup(process_handler, process_name, config, key):
    if key == "cli_debrid":
        success, error = _validate_cli_debrid_source(config["config_dir"])
        if not success:
            return False, error

    if key == "riven_frontend":
        success, error = vite_modifications(config["config_dir"])
        if not success:
            return False, f"Failed to make vite modifications: {error}"

    if key == "infinidysk":
        success, error = setup_nzbdav_build(process_handler, config)
        if not success:
            return False, error

    if config.get("platforms") and key != "infinidysk":
        success, error = setup_environment(
            process_handler, key, config["platforms"], config["config_dir"]
        )
        if not success:
            return (
                False,
                f"Failed to set up environment for {process_name}: {error}",
            )

    if key == "cli_debrid":
        success, error = prepare_cli_debrid_runtime(
            config, CONFIG_MANAGER.get("data_root", "/data"), user_id, group_id
        )
        if not success:
            return False, error

    if key == "decypharr" and _source_build_enabled(config):
        success, error = build_decypharr_dev(process_handler, config)
        if not success:
            return False, f"Failed to build Decypharr development environment: {error}"

    if key == "kometa":
        from utils.kometa_settings import prepare_kometa_config

        success, error = prepare_kometa_config(config, owner=(user_id, group_id))
        if not success:
            return False, error

    return True, None


def _program_repair_release(
    config, directory, key, instance_name=None, *, requested=None
):
    """Bind a missing program to its previous release before any directory clear."""
    from utils.standalone_runtime import read_program_version_marker

    if requested is None and config.get("release_version_enabled", True):
        requested = config.get("release_version")
    requested = str(requested or "latest").strip() or "latest"
    name = config.get("process_name")
    if str(config.get("commit_sha") or "").strip():
        return None, f"Repair the configured {name or key} commit before starting."
    if config.get("branch_enabled"):
        return requested, None
    reviewed = reviewed_release(name) if name else None
    if reviewed:
        return reviewed, None
    if requested.lower() not in {"latest", "nightly", "prerelease"}:
        return requested, None
    marker = Versions.version_marker_path(
        directory, config.get("config_file") if key == "kometa" else None
    )
    installed = None
    if os.path.lexists(marker):
        installed = read_program_version_marker(marker)
        if installed is None:
            return None, (
                f"Cannot verify the previous {name or key} release. Preserve its data "
                "and select the matching release before repairing the program."
            )
    elif key == "neutarr" and os.path.isfile(os.path.join(directory, "pyproject.toml")):
        # Older NeutArr deployments recorded only the package version.
        installed, _ = versions.version_check(name, instance_name, key)
    if is_semver_release(installed):
        return installed, None
    return requested, None


def _needs_riven_bootstrap(key, config_dir):
    if not config_dir:
        return False
    if key == "kometa":
        return not _kometa_runtime_artifacts_ready(config_dir)
    if key == "dumb_frontend":
        return not os.path.isfile(
            os.path.join(config_dir, ".output", "server", "index.mjs")
        )
    if key == "maintainerr":
        return not os.path.isfile(os.path.join(config_dir, "package.json"))
    if key == "riven_backend":
        return not os.path.isfile(os.path.join(config_dir, "pyproject.toml"))
    if key == "riven_frontend":
        return not _riven_frontend_runtime_ready(config_dir)
    return False


def _riven_frontend_runtime_ready(config_dir: str) -> bool:
    """Return whether Riven has both source metadata and a runnable build."""
    if not config_dir or not os.path.isfile(os.path.join(config_dir, "package.json")):
        return False

    build_path = os.path.join(config_dir, "build")
    if os.path.isfile(build_path):
        try:
            return os.path.getsize(build_path) > 0
        except OSError:
            return False
    return os.path.isfile(os.path.join(build_path, "index.js"))


def _maybe_patch_riven_plexapi_dependency(
    process_handler, key, config_dir, poetry_executable, env
):
    if key != "riven_backend":
        return True, None
    pyproject_path = os.path.join(config_dir, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        logger.warning("Riven pyproject.toml not found at %s", pyproject_path)
        return True, None

    with open(pyproject_path, "r") as file:
        lines = file.readlines()

    version_match = None
    for line in lines:
        if re.match(r'^\s*version\s*=\s*"', line):
            version_match = re.search(r'"\s*([^"]+)\s*"', line)
            break
    if not version_match:
        logger.debug(
            "Riven version not found in %s; skipping plexapi patch", pyproject_path
        )
        return True, None

    release_version = version_match.group(1).strip().lower()

    start_idx = None
    end_idx = None
    brace_balance = 0
    indent = ""
    for i, line in enumerate(lines):
        if start_idx is None and re.search(r"^\s*plexapi\s*=\s*\{", line):
            start_idx = i
            indent_match = re.match(r"^(\s*)", line)
            indent = indent_match.group(1) if indent_match else ""
        if start_idx is not None:
            brace_balance += line.count("{") - line.count("}")
            if brace_balance <= 0:
                end_idx = i
                break

    if start_idx is None:
        logger.info("Riven plexapi dependency not found in %s", pyproject_path)
        return True, None

    dependency_text = "".join(lines[start_idx : end_idx + 1])
    if not (
        "simonc56/python-plexapi.git" in dependency_text
        and "bef199e4e1ce27569091a3ebc35e49c2777e2a9c" in dependency_text
    ):
        return True, None

    replacement_line = f'{indent}plexapi = "4.17.0"\n'
    if lines[start_idx : end_idx + 1] == [replacement_line]:
        return True, None

    lines[start_idx : end_idx + 1] = [replacement_line]
    with open(pyproject_path, "w") as file:
        file.writelines(lines)

    logger.info("Pinned Riven plexapi to 4.17.0 for release %s", release_version)
    success, error = process_handler.start_process(
        "poetry_update_plexapi",
        config_dir,
        [poetry_executable, "update", "plexapi"],
        env=env,
    )
    if not success:
        return False, error or "Failed to start the Riven plexapi lock refresh."
    process_handler.wait("poetry_update_plexapi")
    if process_handler.returncode != 0:
        return False, f"Error updating plexapi dependency: {process_handler.stderr}"

    return True, None


def install_project(process_handler, process_name):
    return _run_setup_admitted(
        process_handler,
        process_name,
        lambda: _setup_project(
            process_handler, process_name, install_phase=True, configure_phase=False
        ),
    )


def configure_project(process_handler, process_name):
    return _run_setup_admitted(
        process_handler,
        process_name,
        lambda: _setup_project(
            process_handler, process_name, install_phase=False, configure_phase=True
        ),
    )


def setup_project(process_handler, process_name, preinstall: bool = False):
    return _run_setup_admitted(
        process_handler,
        process_name,
        lambda: _setup_project_admitted(process_handler, process_name, preinstall),
    )


def _run_setup_admitted(process_handler, process_name, operation):
    try:
        with service_start_admission(process_handler, process_name):
            return operation()
    except ServiceLifecycleBusy as error:
        return False, str(error)


def _setup_project_admitted(process_handler, process_name, preinstall: bool = False):
    if preinstall:
        return install_project(process_handler, process_name)
    install_cache = (CONFIG_MANAGER.get("dumb") or {}).get("install_cache") or {}
    if not install_cache.get("enabled", True):
        success, error = install_project(process_handler, process_name)
        if not success:
            return False, error
        return configure_project(process_handler, process_name)
    transactions = []
    token = _INSTALL_CLEAR_SCOPE.set(transactions)
    try:
        success, error = _setup_project_inner(
            process_handler, process_name, True, False
        )
        if success:
            success, error = _setup_project_inner(
                process_handler, process_name, False, True
            )
        result = (success, error)
    except Exception as error:
        result = (False, f"Error during setup of {process_name}: {error}")
    finally:
        _INSTALL_CLEAR_SCOPE.reset(token)
    return _finish_deferred_clears(result, transactions)


def _finish_deferred_clears(result, transactions):
    """Commit or restore every destructive clear captured by one setup run."""
    if result[0]:
        for transaction in transactions:
            transaction.commit()
        return result
    restored = all(transaction.rollback() for transaction in reversed(transactions))
    if transactions:
        if restored:
            return False, f"{result[1]} Cleared runtime files restored."
        return False, f"{result[1]} Automatic runtime restore also failed."
    return result


def _setup_project(
    process_handler,
    process_name,
    install_phase: bool,
    configure_phase: bool,
):
    """Commit directory clears only after the install phase succeeds."""
    if not install_phase:
        return _setup_project_inner(
            process_handler, process_name, install_phase, configure_phase
        )
    install_cache = (CONFIG_MANAGER.get("dumb") or {}).get("install_cache") or {}
    if not install_cache.get("enabled", True):
        return _setup_project_inner(
            process_handler, process_name, install_phase, configure_phase
        )
    if _INSTALL_CLEAR_SCOPE.get() is not None:
        return _setup_project_inner(
            process_handler, process_name, install_phase, configure_phase
        )
    transactions = []
    token = _INSTALL_CLEAR_SCOPE.set(transactions)
    try:
        try:
            result = _setup_project_inner(
                process_handler, process_name, install_phase, configure_phase
            )
        except Exception as error:
            result = (False, f"Error during setup of {process_name}: {error}")
    finally:
        _INSTALL_CLEAR_SCOPE.reset(token)
    return _finish_deferred_clears(result, transactions)


def _setup_project_inner(
    process_handler,
    process_name,
    install_phase: bool,
    configure_phase: bool,
):
    key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
    if not key:
        raise ValueError(f"Key for {process_name} not found in the configuration.")

    config = CONFIG_MANAGER.get_instance(instance_name, key)
    if not config:
        raise ValueError(f"Configuration for {process_name} not found.")

    if key == "kometa" and instance_name:
        from utils.kometa_settings import validate_kometa_instances

        validate_kometa_instances(CONFIG_MANAGER.config["kometa"]["instances"])
    if key in {"phalanx_db", "riven_frontend", "riven_backend"} and install_phase:
        from utils.node_program_runtime import install_node_program

        try:
            install_node_program(key, config, downloader=downloader)
        except (RuntimeError, OSError, ValueError) as error:
            return False, str(error)
        if not configure_phase:
            return True, None
        install_phase = False

    if key == "infinidysk" and infinidysk_v2_runtime.is_v2(config):
        if install_phase:
            success, error = infinidysk_v2_runtime.ensure_active_v2_runtime(
                process_handler, process_name, config
            )
            if not success:
                return False, error
        if configure_phase:
            success, error = infinidysk_v2_runtime.configure_v2_runtime(
                process_handler, process_name, config
            )
            if not success:
                return False, error
            CONFIG_MANAGER.save_config(process_name)
            with process_handler.setup_tracker_lock:
                process_handler.setup_tracker.add(process_name)
        return True, None

    if key in {"whisparr", "whisparr-v3"}:
        try:
            _prepare_whisparr_profile_config(config, process_name)
            resolve_whisparr_version(config)
            whisparr_release_selector(config)
            _resolve_arr_install_dir(key, instance_name or "Default", config)
        except WhisparrConfigurationError as error:
            return False, str(error)
    if key == "infinidysk":
        source_safe, source_error = _validate_infinidysk_postgres_source(config)
        if not source_safe:
            return False, source_error
        postgres_selected = service_postgres_enabled(config) or str(
            (config.get("env") or {}).get("DATABASE_PROVIDER") or ""
        ).strip().lower() in {"postgres", "postgresql"}
        if postgres_selected and configure_phase and not install_phase:
            runtime_safe, runtime_error = _validate_infinidysk_postgres_runtime(
                config, config.get("config_dir") or "/infinidysk"
            )
            if not runtime_safe:
                return False, runtime_error

    with process_handler.setup_tracker_lock:
        already_setup = process_name in process_handler.setup_tracker
    if configure_phase and already_setup and not key == "infinidysk":
        process_handler.logger.info(
            f"{process_name} is already set up. Skipping setup."
        )
        return True, None

    if install_phase and not configure_phase:
        logger.info(f"Installing {process_name} artifacts...")
    elif configure_phase and not install_phase:
        logger.info(f"Configuring {process_name}...")
    else:
        logger.info(f"Setting up {process_name}...")
    try:
        bootstrap_installed = False
        preserve_installed_nzbdav_runtime = False
        image_override_handled = False
        if install_phase:
            if key in {"dumb_frontend", "cli_debrid", "cli_battery", "zilean"}:
                from utils.image_runtime_overrides import ensure_image_runtime_override

                shared_key = "cli_debrid" if key == "cli_battery" else key
                source_config = (
                    (CONFIG_MANAGER.get("cli_debrid") or {})
                    if key == "cli_battery"
                    else config
                )
                with _get_install_lock(shared_key):
                    image_override_handled = (
                        ensure_image_runtime_override(shared_key, source_config)
                        is not None
                    )
            cli_debrid_source_valid = True
            cli_debrid_source_error = None
            if key == "cli_debrid" and not image_override_handled:
                cli_debrid_source_valid, cli_debrid_source_error = (
                    _validate_cli_debrid_source(config.get("config_dir", "/cli_debrid"))
                )
                if not cli_debrid_source_valid:
                    logger.warning(
                        "The installed CLI Debrid source is incomplete or internally "
                        "inconsistent (%s); forcing a clean configured-source reinstall.",
                        cli_debrid_source_error,
                    )

            if (
                not config.get("release_version_enabled")
                and not config.get("branch_enabled")
                and not str(config.get("commit_sha") or "").strip()
                and _needs_riven_bootstrap(key, config.get("config_dir"))
            ):
                repair_release, error = _program_repair_release(
                    config, config["config_dir"], key, instance_name, requested="latest"
                )
                if error:
                    return False, error
                logger.info(
                    "%s runtime not found at %s; bootstrapping release %s",
                    process_name,
                    config.get("config_dir"),
                    repair_release,
                )
                success, error = setup_release_version(
                    process_handler,
                    config,
                    process_name,
                    key,
                    resolved_release=repair_release,
                )
                if not success:
                    return False, error
                bootstrap_installed = True

            commit_sha, commit_error = _normalize_commit_sha(config.get("commit_sha"))
            if commit_error:
                return False, commit_error

            if (
                key == "cli_debrid"
                and not cli_debrid_source_valid
                and not commit_sha
                and not config.get("release_version_enabled")
                and not config.get("branch_enabled")
            ):
                current_version, _ = versions.version_check(
                    process_name, instance_name, key
                )
                current_version = str(current_version or "").strip()
                if re.fullmatch(
                    r"v?\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.-]+)?", current_version
                ):
                    repair_release = (
                        current_version
                        if current_version.lower().startswith("v")
                        else f"v{current_version}"
                    )
                else:
                    repair_release = "latest"
                original_release_version = config.get("release_version")
                config["release_version"] = repair_release
                logger.warning(
                    "Repairing CLI Debrid from release %s while retaining the saved "
                    "source-selection settings.",
                    repair_release,
                )
                try:
                    success, error = setup_release_version(
                        process_handler, config, process_name, key
                    )
                finally:
                    if original_release_version is None:
                        config.pop("release_version", None)
                    else:
                        config["release_version"] = original_release_version
                if not success:
                    return False, error
                bootstrap_installed = True

            requested_version = config.get("release_version")
            requested_lower = (requested_version or "").lower()
            allow_release_with_auto_update = (
                requested_lower in {"latest", "prerelease"}
                or "nightly" in requested_lower
            )
            if (
                key == "infinidysk"
                and not config.get("auto_update")
                and _nzbdav_named_release_channel(config)
            ):
                runtime_ready, runtime_error = _nzbdav_installed_runtime_ready(config)
                if runtime_ready:
                    preserve_installed_nzbdav_runtime = True
                    logger.info(
                        "Keeping verified installed %s runtime because moving release "
                        "channel %s has automatic updates disabled. Use a manual update "
                        "to install the channel's current commit.",
                        process_name,
                        requested_version,
                    )
                else:
                    logger.warning(
                        "The installed %s runtime is not reusable (%s); attempting the "
                        "configured moving release channel despite automatic updates "
                        "being disabled.",
                        process_name,
                        runtime_error or "runtime validation failed",
                    )
            source_managed_by_service_setup = (
                key in SERVICE_MANAGED_SOURCE_KEYS or image_override_handled
            )
            if (
                not bootstrap_installed
                and not source_managed_by_service_setup
                and commit_sha
            ):
                success, error = setup_branch_version(
                    process_handler, config, process_name, key
                )
                if not success:
                    return False, error
            elif (
                not bootstrap_installed
                and not preserve_installed_nzbdav_runtime
                and not source_managed_by_service_setup
                and config.get("release_version_enabled")
                and (
                    not config.get("auto_update")
                    or allow_release_with_auto_update
                    or (key == "cli_debrid" and not cli_debrid_source_valid)
                )
            ):
                repo_owner = config.get("repo_owner")
                repo_name = config.get("repo_name")
                if not requested_version:
                    logger.warning(
                        f"Release version enabled for {process_name} but no version provided."
                    )
                else:
                    is_latest = requested_lower == "latest"
                    nightly = "nightly" in requested_lower
                    prerelease = requested_lower == "prerelease"
                    if (is_latest or nightly or prerelease) and reviewed_release(
                        process_name
                    ):
                        # The updater already installed the exact release (or
                        # bound it for dedicated setup). A second lookup here
                        # could install a different patch after review.
                        logger.info(
                            "Keeping the reviewed release for %s during setup.",
                            process_name,
                        )
                    elif is_latest or nightly or prerelease:
                        update_needed, update_info = versions.compare_versions(
                            process_name,
                            repo_owner,
                            repo_name,
                            instance_name,
                            key,
                            nightly=nightly,
                            prerelease=prerelease,
                            # This branch selected a release, not a branch
                            # marker such as main-1234abcd.
                            source_config={**config, "branch_enabled": False},
                        )

                        if not isinstance(update_info, dict):
                            comparison_error = str(
                                update_info or "unknown version comparison error"
                            )
                            current_version, _ = versions.version_check(
                                process_name, instance_name, key
                            )
                            if current_version and cli_debrid_source_valid:
                                logger.warning(
                                    "Could not check the configured %s channel for %s "
                                    "(%s). Keeping the installed runtime %s.",
                                    requested_version,
                                    process_name,
                                    comparison_error,
                                    current_version,
                                )
                            else:
                                logger.warning(
                                    "Could not compare the configured %s channel for %s "
                                    "(%s). No reusable installed runtime was found; "
                                    "attempting the configured install directly.",
                                    requested_version,
                                    process_name,
                                    comparison_error,
                                )
                                success, error = setup_release_version(
                                    process_handler, config, process_name, key
                                )
                                if not success:
                                    return False, error
                        elif update_needed and retain_installed_major(
                            process_name,
                            update_info.get("current_version"),
                            update_info.get("latest_version"),
                        ):
                            if not cli_debrid_source_valid:
                                return (
                                    False,
                                    "Repair the current CLI Debrid release before upgrading.",
                                )
                        elif update_needed or not cli_debrid_source_valid:
                            if update_needed:
                                logger.info(
                                    f"Update needed for {process_name}: {update_info['latest_version']}, but using the requested version: {requested_version}"
                                )
                            else:
                                logger.warning(
                                    "Reinstalling the current %s channel for %s because "
                                    "the installed source failed validation.",
                                    requested_version,
                                    process_name,
                                )
                            # Bind the download to the release we just compared,
                            # without turning the moving selector into a saved pin.
                            resolved = update_info.get("latest_version")
                            success, error = setup_release_version(
                                process_handler,
                                config,
                                process_name,
                                key,
                                resolved_release=(
                                    resolved if key != "infinidysk" else None
                                ),
                            )
                            if not success:
                                return False, error
                        else:
                            logger.info(
                                f"No update needed for {process_name}: current version is {update_info['current_version']}, and requested version is: {requested_version}"
                            )
                    else:
                        current_version, error = versions.version_check(
                            process_name, instance_name, key
                        )
                        if not current_version:
                            logger.warning(
                                "Failed to read current version for %s: %s",
                                process_name,
                                error,
                            )
                            current_version = "0.0.0"
                        release_matches = current_version == requested_version
                        if key == "cli_debrid" and not cli_debrid_source_valid:
                            release_matches = False
                        if key == "mediastorm":
                            try:
                                selector = mediastorm_install_selector(config)
                                runtime_dir = os.path.join(
                                    config.get("config_dir", "/mediastorm"),
                                    "runtime",
                                )
                                release_matches = mediastorm_runtime_matches_selection(
                                    runtime_dir, selector
                                )
                            except MediaStormInstallError:
                                release_matches = False
                        if not release_matches:
                            logger.info(
                                f"Installing requested version for {process_name}: {requested_version} (current: {current_version})"
                            )
                            success, error = setup_release_version(
                                process_handler, config, process_name, key
                            )
                            if not success:
                                return False, error
                        else:
                            logger.info(
                                f"No update needed for {process_name}: current version matches requested version {requested_version}"
                            )

            elif (
                not bootstrap_installed
                and not source_managed_by_service_setup
                and config.get("branch_enabled")
            ):
                success, error = setup_branch_version(
                    process_handler, config, process_name, key
                )
                if not success:
                    return False, error

        if configure_phase and config.get("env_copy"):
            src, dest = config["env_copy"]["source"], config["env_copy"]["destination"]
            if os.path.exists(src):
                shutil.copy(src, dest)
                logger.info(f"Copied .env from {src} to {dest}")

        if configure_phase and key == "infinidysk":
            original_env = (config.get("env") or {}).copy()
            original_webdav_password = config.get("webdav_password")
            webdav_password = (config.get("webdav_password") or "").strip()
            if not webdav_password:
                webdav_password = secrets.token_urlsafe(24)
                config["webdav_password"] = webdav_password
                logger.info("Generated InfiniDysk WebDAV password.")

            backend_port = str(config.get("backend_port", 8080))
            default_env = {
                "LOG_LEVEL": config.get("log_level", "INFO").upper(),
                "WEBDAV_PASSWORD": webdav_password,
                "ASPNETCORE_URLS": f"http://+:{backend_port}",
                "CONFIG_PATH": config.get("config_dir") or "/infinidysk",
                "PORT": str(config.get("frontend_port", 3000)),
                "NODE_ENV": "production",
                "BACKEND_URL": f"http://127.0.0.1:{backend_port}",
                "FRONTEND_BACKEND_API_KEY": (
                    str(original_env.get("FRONTEND_BACKEND_API_KEY") or "").strip()
                    or secrets.token_hex(32)
                ),
                "SERVICE_PROVIDER": _NZBDAV_SERVICE_PROVIDER,
            }
            env = default_env.copy()
            for env_key, value in (config.get("env") or {}).items():
                if env_key not in default_env:
                    env[env_key] = value
            version_path = os.path.join(
                config.get("config_dir", "/infinidysk"), "version.txt"
            )
            if os.path.exists(version_path):
                try:
                    with open(version_path, "r") as f:
                        version_value = f.read().strip()
                        if version_value:
                            # Keep DUMB's commit-aware update marker private.
                            # InfiniDysk receives the native application label
                            # persisted with the installed runtime instead.
                            env["NZBDAV_VERSION"] = (
                                _nzbdav_configured_application_version(
                                    config.get("config_dir", "/infinidysk"),
                                    version_value,
                                    env.get("NZBDAV_VERSION"),
                                )
                            )
                        else:
                            env.pop("NZBDAV_VERSION", None)
                except OSError:
                    logger.warning(
                        "Failed to read InfiniDysk version file at %s", version_path
                    )
            config["env"] = env
            infinidysk_config_changed = (
                original_env != env
                or original_webdav_password != config.get("webdav_password")
            )

        if configure_phase and key == "cli_debrid":
            from utils.arrangement_discovery import sync_cli_phalanx_environment

            previous_cli_env = copy.deepcopy(config.get("env"))
            environment_had_key = "env" in config
            phalanx_sync = sync_cli_phalanx_environment(
                config, CONFIG_MANAGER.get("phalanx_db") or {}
            )
            if phalanx_sync["changed"]:
                try:
                    CONFIG_MANAGER.save_config(
                        config.get("process_name") or "CLI Debrid"
                    )
                except Exception:
                    if environment_had_key:
                        config["env"] = previous_cli_env
                    else:
                        config.pop("env", None)
                    raise
            battery_cfg = CONFIG_MANAGER.get("cli_battery") or {}
            if config.get("battery_mode", "auto") == "standalone" or (
                config.get("battery_mode", "auto") == "auto"
                and battery_cfg.get("enabled")
            ):
                # The parent consumes this port too. Dependencies may have been
                # assigned a different port during onboarding collision checks.
                battery_port = str(battery_cfg.get("port", 5001))
                if (
                    config.setdefault("env", {}).get("CLI_DEBRID_BATTERY_PORT")
                    != battery_port
                ):
                    config["env"]["CLI_DEBRID_BATTERY_PORT"] = battery_port
                    CONFIG_MANAGER.save_config()

        if configure_phase and config.get("env"):
            env_changed = key == "infinidysk" and infinidysk_config_changed
            for env_key, value in config["env"].items():
                if not isinstance(value, str):
                    continue

                updated_value = value
                if key == "zilean" and env_key == "ASPNETCORE_URLS":
                    port = str(config.get("port", 8182))
                    if updated_value.startswith("http://+:"):
                        updated_value = f"http://+:{port}"
                if key == "cli_debrid" and env_key == "CLI_DEBRID_PORT":
                    updated_value = str(config.get("port", 5000))
                if key == "cli_battery" and env_key == "CLI_DEBRID_BATTERY_PORT":
                    updated_value = str(config.get("port", 5001))
                if key == "zilean" and env_key == "Zilean__Database__ConnectionString":
                    postgres_host = CONFIG_MANAGER.get("postgres").get(
                        "host", "127.0.0.1"
                    )
                    postgres_port = CONFIG_MANAGER.get("postgres").get("port", 5432)
                    postgres_user = _sanitize_credential(
                        str(CONFIG_MANAGER.get("postgres").get("user", "DUMB"))
                    )
                    postgres_password = _sanitize_credential(
                        str(CONFIG_MANAGER.get("postgres").get("password", "postgres"))
                    )
                    updated_value = _update_zilean_connection_string(
                        updated_value,
                        postgres_host,
                        postgres_port,
                        postgres_user,
                        postgres_password,
                    )
                elif key == "riven_backend" and env_key in (
                    "RIVEN_DATABASE_URL",
                    "RIVEN_DATABASE_HOST",
                ):
                    postgres_host = CONFIG_MANAGER.get("postgres").get(
                        "host", "127.0.0.1"
                    )
                    postgres_port = CONFIG_MANAGER.get("postgres").get("port", 5432)
                    postgres_user = _sanitize_credential(
                        str(CONFIG_MANAGER.get("postgres").get("user", "DUMB"))
                    )
                    postgres_password = _sanitize_credential(
                        str(CONFIG_MANAGER.get("postgres").get("password", "postgres"))
                    )
                    updated_value = _update_postgres_url(
                        updated_value,
                        postgres_host,
                        postgres_port,
                        postgres_user,
                        postgres_password,
                    )

                if (
                    "{" in updated_value
                    and "}" in updated_value
                    and "$" not in updated_value
                ):
                    if key == "zilean":
                        postgres_host = CONFIG_MANAGER.get("postgres").get(
                            "host", "127.0.0.1"
                        )
                        postgres_port = CONFIG_MANAGER.get("postgres").get("port", 5432)
                        postgres_user = _sanitize_credential(
                            str(CONFIG_MANAGER.get("postgres").get("user", "DUMB"))
                        )
                        postgres_password = _sanitize_credential(
                            str(
                                CONFIG_MANAGER.get("postgres").get(
                                    "password", "postgres"
                                )
                            )
                        )
                        updated_value = (
                            updated_value.replace("{postgres_host}", postgres_host)
                            .replace("{postgres_port}", str(postgres_port))
                            .replace("{postgres_user}", postgres_user)
                            .replace("{postgres_password}", postgres_password)
                        )

                    for placeholder in config.keys():
                        placeholder_pattern = f"{{{placeholder}}}"
                        if placeholder_pattern in updated_value:
                            updated_value = updated_value.replace(
                                placeholder_pattern, str(config[placeholder])
                            )

                if config["env"].get(env_key) != updated_value:
                    env_changed = True
                    config["env"][env_key] = updated_value
            if env_changed:
                CONFIG_MANAGER.save_config(process_name)

        if configure_phase and key == "dumb_frontend":
            success, error = dumb_frontend_setup()
            if not success:
                return False, error
            CONFIG_MANAGER.save_config(process_name)

        if configure_phase and key == "riven_frontend":
            copy_server_config(
                "/config/server.json",
                os.path.join(config["config_dir"], "config/server.json"),
                owner=(user_id, group_id),
            )

            frontend_host = config.get("host") or "0.0.0.0"
            frontend_port = config.get("port") or 3000
            origin = config.get("origin") or "http://localhost:3000"

            logger.debug(
                f"Setting up Riven Frontend with host: {frontend_host}, port: {frontend_port}, origin: {origin}"
            )

            existing_env = config.get("env", {}).copy()
            existing_env.update(
                {
                    "ORIGIN": origin,
                    "HOST": frontend_host,
                    "PORT": str(frontend_port),
                }
            )
            config["env"] = existing_env
        if configure_phase and key == "riven_backend":
            success, error = fuse_config()
            if not success:
                return False, f"Failed to configure FUSE for Riven Backend: {error}"

            riven_data_dir = os.path.join(config["config_dir"], "data")
            os.makedirs(riven_data_dir, exist_ok=True)
            _chown_recursive_if_needed(
                riven_data_dir,
                user_id,
                group_id,
                force=True,
            )

            port = str(config.get("port", 8080))
            command = config.get("command", [])
            if not isinstance(command, list):
                raise ValueError(f"Unexpected type for command: {type(command)}")

            for i, arg in enumerate(command):
                if arg in ("-p", "--port") and i + 1 < len(command):
                    if command[i + 1] != "{port}":
                        command[i + 1] = "{port}"
                    break
            else:
                command.extend(["-p", "{port}"])

            formatted_command = [
                arg.format(port=port) if "{port}" in arg else arg for arg in command
            ]

            config["command"] = formatted_command

            symlink_library_path = config.get("symlink_library_path")
            if symlink_library_path and not os.path.exists(symlink_library_path):
                os.makedirs(symlink_library_path, exist_ok=True)
                os.chown(symlink_library_path, user_id, group_id)

        if key == "zurg":
            success, error = zurg_setup(
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if configure_phase and key == "zilean":
            success, error = _prepare_zilean_runtime_data(config)
            if not success:
                return False, error
            prepare_zilean_webroot(config["config_dir"])
            try:
                from utils.prowlarr_settings import ensure_custom_indexers

                prowlarr_cfg = CONFIG_MANAGER.get("prowlarr") or {}
                instances = (prowlarr_cfg.get("instances") or {}) or {}
                for _, inst in instances.items():
                    if not isinstance(inst, dict) or not inst.get("enabled"):
                        continue
                    config_dir = inst.get("config_dir")
                    if config_dir:
                        ensure_custom_indexers(
                            config_dir, int(config.get("port", 8182))
                        )
            except Exception as exc:
                logger.warning(
                    "Failed to sync Prowlarr custom indexers after Zilean update: %s",
                    exc,
                )

        if configure_phase and key == "rclone":
            success, error = rclone_setup()
            if not success:
                return False, error

        if configure_phase and key == "postgres":
            success, error = postgres.postgres_setup(process_handler)
            if not success:
                return False, error

        if key == "plex":
            success, error = setup_plex(
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "tautulli":
            success, error = setup_tautulli(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "cleanuparr":
            success, error = setup_cleanuparr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
                target_instance_name=instance_name,
            )
            if not success:
                return False, error

        if key == "neutarr":
            success, error = setup_neutarr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
                target_instance_name=instance_name,
            )
            if not success:
                return False, error
        if key == "seerr":
            success, error = setup_seerr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "pulsarr":
            success, error = setup_pulsarr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "maintainerr":
            success, error = setup_maintainerr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "mediastorm":
            success, error = setup_mediastorm(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "silo":
            success, error = setup_silo(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "audiobookshelf":
            success, error = setup_audiobookshelf(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "navidrome":
            success, error = setup_navidrome(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "kavita":
            success, error = setup_kavita(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "chaptarr":
            success, error = setup_chaptarr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "sabnzbd":
            success, error = setup_sabnzbd(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "aiostreams":
            success, error = setup_aiostreams(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "altmount":
            success, error = setup_altmount(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "traefik_proxy_admin":
            success, error = setup_traefik_proxy_admin(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "authelia":
            success, error = setup_authelia(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "cloudflared":
            success, error = setup_cloudflared(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error
        if key == "profilarr":
            success, error = setup_profilarr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "jellyfin":
            success, error = setup_jellyfin(
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "emby":
            success, error = setup_emby(
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if configure_phase and key == "pgadmin":
            success, error = postgres.pgadmin_setup(process_handler)
            if not success:
                return False, error

        if key == "phalanx_db":
            success, error = phalanx_setup(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "decypharr":
            success, error = setup_decypharr(
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "infinidysk":
            if (
                install_phase
                and not configure_phase
                and preserve_installed_nzbdav_runtime
            ):
                logger.info(
                    "InfiniDysk install phase retained the verified installed runtime."
                )
            else:
                success, error = setup_nzbdav(
                    process_handler,
                    install_only=install_phase and not configure_phase,
                    configure_only=configure_phase and not install_phase,
                )
                if not success:
                    return False, error

        if key == "cli_debrid":
            success, error = prepare_cli_debrid_runtime(
                config, CONFIG_MANAGER.get("data_root", "/data"), user_id, group_id
            )
            if not success:
                return False, error

        if key == "bazarr":
            success, error = setup_bazarr(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key == "traefik":
            success, error = setup_traefik(
                process_handler,
                install_only=install_phase and not configure_phase,
                configure_only=configure_phase and not install_phase,
            )
            if not success:
                return False, error

        if key in [
            "sonarr",
            "radarr",
            "sportarr",
            "lidarr",
            "prowlarr",
            "readarr",
            "whisparr",
            "whisparr-v3",
        ]:
            if install_phase and not configure_phase:
                success, error = install_arr_instances(
                    key, process_handler=process_handler
                )
                if not success:
                    return False, error
            elif configure_phase:
                if instance_name:
                    instance = CONFIG_MANAGER.get_instance(instance_name, key)
                    if instance and instance.get("enabled"):
                        logger.debug(
                            "Setting up %s with instance name %s for instance %s...",
                            process_name,
                            instance_name,
                            instance,
                        )
                        success, error = setup_arr_instance(
                            key,
                            instance_name,
                            instance,
                            process_name,
                            configure_only=True,
                            process_handler=process_handler,
                        )
                        if not success:
                            return False, error
                else:
                    for instance_name, instance in (
                        CONFIG_MANAGER.get(key, {}).get("instances", {}).items()
                    ):
                        if not instance.get("enabled"):
                            continue
                        process_name = instance["process_name"]
                        logger.debug(
                            "Setting up %s with instance name %s for instance %s...",
                            process_name,
                            instance_name,
                            instance,
                        )
                        success, error = setup_arr_instance(
                            key,
                            instance_name,
                            instance,
                            process_name,
                            configure_only=True,
                            process_handler=process_handler,
                        )
                        if not success:
                            return False, error

        if configure_phase and key == "cli_debrid":
            success, error = _validate_cli_debrid_source(
                config.get("config_dir", "/cli_debrid")
            )
            if not success:
                return False, error

        if configure_phase:
            with process_handler.setup_tracker_lock:
                process_handler.setup_tracker.add(process_name)
                tracker_snapshot = set(process_handler.setup_tracker)
            logger.debug(f"Post Setup tracker: {tracker_snapshot}")
            logger.info(f"{process_name} setup complete")
        elif install_phase:
            logger.info(f"{process_name} install phase complete")
        return True, None

    except Exception as e:
        return False, f"Error during setup of {process_name}: {e}"


def ensure_arr_config(
    app_name: str, config_file: str, port: int, loglevel: str
) -> None:
    import xml.etree.ElementTree as XML

    owner = (user_id, group_id)
    try:
        raw = read_config(config_file)
    except FileNotFoundError:
        root = XML.Element("Config")
        for name, value in (
            ("Port", port),
            ("LogLevel", loglevel),
            ("InstanceName", app_name),
        ):
            XML.SubElement(root, name).text = str(value)
        XML.indent(root)
        write_config(
            config_file,
            XML.tostring(root, encoding="utf-8", xml_declaration=True),
            owner=owner,
            create_parent=True,
            exclusive=True,
        )
        logger.info(f"[{app_name}] Created new config.xml at {config_file}")
        return
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ValueError(
            "Invalid Arr configuration XML; the existing file was not changed."
        ) from None
    changed = False
    for name, value in (
        ("Port", port),
        ("LogLevel", loglevel),
        ("InstanceName", app_name),
    ):
        element = root.find(name)
        if element is not None and element.text != str(value):
            element.text = str(value)
            changed = True
    if changed:
        write_config(config_file, XML.tostring(root), owner=owner)
    else:
        restrict_config(config_file, owner=owner, managed_owner=True)


def _build_arr_from_source(process_handler, key, source_dir, binary_path):
    """
    Build an arr service from source code using dotnet.

    Args:
        process_handler: Process handler for running dotnet commands
        key: Service key (sonarr, radarr, etc.)
        source_dir: Directory containing the source code
        binary_path: Expected path to the final binary

    Returns:
        tuple: (success: bool, error: str or None)
    """
    try:
        import glob as glob_module
        import json

        app_name = key.capitalize()
        logger.info(f"Building {app_name} from source in {source_dir}...")

        # Step 1: Handle global.json - remove SDK version pinning to allow any installed SDK
        global_json_path = os.path.join(source_dir, "global.json")
        if os.path.exists(global_json_path):
            try:
                with open(global_json_path, "r") as f:
                    global_config = json.load(f)

                # Check if there's an SDK version requirement
                sdk_version = global_config.get("sdk", {}).get("version")
                if sdk_version:
                    logger.info(
                        f"{app_name} requires SDK {sdk_version}, modifying global.json to allow rollForward..."
                    )
                    # Modify to allow rolling forward to newer SDKs
                    global_config["sdk"]["rollForward"] = "latestMajor"
                    global_config["sdk"]["allowPrerelease"] = True
                    with open(global_json_path, "w") as f:
                        json.dump(global_config, f, indent=2)
            except Exception as e:
                logger.warning(f"Failed to modify global.json: {e}")
                # Try removing it entirely as fallback
                try:
                    os.rename(global_json_path, global_json_path + ".bak")
                    logger.info("Renamed global.json to global.json.bak")
                except Exception:
                    pass

        # Step 2: Find the solution file
        # Strip any git metadata to avoid Microsoft.Build.Tasks.Git repo format errors.
        removed_git = False
        for root, dirs, files in os.walk(source_dir):
            if ".git" in dirs:
                git_path = os.path.join(root, ".git")
                try:
                    shutil.rmtree(git_path)
                    removed_git = True
                except Exception as e:
                    logger.warning("Failed to remove %s: %s", git_path, e)
                dirs.remove(".git")
            if ".git" in files:
                git_file = os.path.join(root, ".git")
                try:
                    os.remove(git_file)
                    removed_git = True
                except Exception as e:
                    logger.warning("Failed to remove %s: %s", git_file, e)
        if removed_git:
            logger.info(
                "Removed git metadata from source to avoid build metadata errors."
            )

        sln_patterns = [
            os.path.join(source_dir, "src", f"{app_name}.sln"),
            os.path.join(source_dir, "src", "*.sln"),
            os.path.join(source_dir, f"{app_name}.sln"),
            os.path.join(source_dir, "*.sln"),
        ]

        sln_file = None
        for pattern in sln_patterns:
            matches = glob_module.glob(pattern)
            if matches:
                sln_file = matches[0]
                break

        if not sln_file:
            return False, f"Could not find solution file (.sln) in {source_dir}"

        logger.info(f"Found solution file: {sln_file}")
        sln_dir = os.path.dirname(sln_file)

        # Step 3: Determine the main host project
        # Arr services typically have their main project in src/NzbDrone.Host or src/{App}.Host
        host_project_patterns = [
            os.path.join(sln_dir, "NzbDrone.Host", "*.csproj"),
            os.path.join(sln_dir, f"{app_name}.Host", "*.csproj"),
            os.path.join(sln_dir, "Servarr.Host", "*.csproj"),
        ]

        host_project = None
        for pattern in host_project_patterns:
            matches = glob_module.glob(pattern)
            if matches:
                host_project = matches[0]
                break

        # Step 4: Set up environment
        env = os.environ.copy()

        # Use /tmp for dotnet CLI home to avoid permission issues
        dotnet_home = os.path.join("/tmp", f"dotnet-{key}")
        os.makedirs(dotnet_home, exist_ok=True)

        # Pre-create dotnet CLI cache dirs to avoid first-run permission errors
        dotnet_cli_dir = os.path.join(dotnet_home, ".dotnet")
        os.makedirs(dotnet_cli_dir, exist_ok=True)

        nuget_packages = os.path.join(dotnet_home, "nuget", "packages")
        os.makedirs(nuget_packages, exist_ok=True)

        # Ensure runtime user can write to dotnet caches
        if user_id is not None and group_id is not None:
            try:
                os.chmod(dotnet_home, 0o775)
                os.chmod(dotnet_cli_dir, 0o775)
                os.chmod(os.path.dirname(nuget_packages), 0o775)
            except Exception as e:
                logger.debug("Failed to chmod dotnet cache dirs: %s", e)
            _chown_recursive_if_needed(dotnet_home, user_id, group_id)

        env["DOTNET_CLI_HOME"] = dotnet_home
        env.setdefault("NUGET_PACKAGES", nuget_packages)
        env["HOME"] = dotnet_home  # Some dotnet tools check HOME
        env["DOTNET_NOLOGO"] = "1"
        env["DOTNET_SKIP_FIRST_TIME_EXPERIENCE"] = "1"
        # Avoid audit warnings failing restore on branches
        env["NUGET_DISABLE_AUDIT"] = "1"

        # Ensure writable temp/cache locations
        temp_dir = os.path.join(source_dir, "_temp")
        os.makedirs(temp_dir, exist_ok=True)
        if user_id is not None and group_id is not None:
            try:
                os.chmod(temp_dir, 0o775)
            except Exception as e:
                logger.debug("Failed to chmod %s: %s", temp_dir, e)
            _chown_recursive_if_needed(temp_dir, user_id, group_id)

        tmp_root = os.path.join(dotnet_home, "tmp")
        os.makedirs(tmp_root, exist_ok=True)
        env["TMPDIR"] = tmp_root
        env["TEMP"] = tmp_root
        env["TMP"] = tmp_root

        # Step 5: Run dotnet restore
        logger.info(f"Running dotnet restore on {sln_file}...")
        process_handler.start_process(
            "dotnet_arr_restore",
            sln_dir,
            [
                "dotnet",
                "restore",
                sln_file,
                "/nodeReuse:false",
                "/p:TreatWarningsAsErrors=false",
            ],
            env=env,
        )
        process_handler.wait("dotnet_arr_restore")
        if process_handler.returncode != 0:
            return False, f"dotnet restore failed for {app_name}"

        # Step 6: Run dotnet publish
        output_dir = os.path.join(source_dir, "_output", app_name)
        os.makedirs(output_dir, exist_ok=True)

        publish_target = host_project or sln_file
        logger.info(f"Running dotnet publish on {publish_target}...")

        # Try to detect target framework from project to avoid NETSDK1129
        target_framework = None
        if publish_target and publish_target.endswith(".csproj"):
            try:
                with open(publish_target, "r") as f:
                    project_text = f.read()
                tf_match = re.search(
                    r"<TargetFramework>([^<]+)</TargetFramework>", project_text
                )
                tfs_match = re.search(
                    r"<TargetFrameworks>([^<]+)</TargetFrameworks>", project_text
                )
                if tf_match:
                    target_framework = tf_match.group(1).strip()
                elif tfs_match:
                    target_framework = tfs_match.group(1).split(";")[0].strip()
            except Exception as e:
                logger.debug(
                    "Failed to detect TargetFramework from %s: %s", publish_target, e
                )

        publish_cmd = [
            "dotnet",
            "publish",
            publish_target,
            "-c",
            "Release",
            "--no-restore",
            "-o",
            output_dir,
            "/nodeReuse:false",
            "/p:UseSharedCompilation=false",
            "/p:UseSourceLink=false",
            "/p:SourceLinkCreate=false",
            "/p:EnableSourceLink=false",
            "/p:RepositoryType=none",
            "/p:RepositoryUrl=",
            "/p:RepositoryCommit=",
            "/p:SourceRevisionId=unknown",
        ]
        if target_framework:
            publish_cmd.extend(["-f", target_framework])

        process_handler.start_process(
            "dotnet_arr_publish",
            sln_dir,
            publish_cmd,
            env=env,
        )
        process_handler.wait("dotnet_arr_publish")
        if process_handler.returncode != 0:
            return False, f"dotnet publish failed for {app_name}"

        # Step 7: Move built files to expected location
        expected_bin_dir = os.path.dirname(binary_path)
        if output_dir != expected_bin_dir:
            os.makedirs(expected_bin_dir, exist_ok=True)
            # Copy all files from output to expected location
            for item in os.listdir(output_dir):
                src = os.path.join(output_dir, item)
                dst = os.path.join(expected_bin_dir, item)
                if os.path.isdir(src):
                    if os.path.exists(dst):
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
            logger.info(f"Copied built files to {expected_bin_dir}")

        # Step 8: Verify binary exists
        if not os.path.exists(binary_path):
            # Try to find the binary with different name patterns
            possible_names = [
                os.path.join(expected_bin_dir, app_name),
                os.path.join(expected_bin_dir, f"{app_name}.dll"),
                os.path.join(expected_bin_dir, "NzbDrone"),
                os.path.join(expected_bin_dir, "NzbDrone.dll"),
            ]
            found = False
            for name in possible_names:
                if os.path.exists(name):
                    if name != binary_path and name.endswith(app_name):
                        # Create symlink or copy
                        shutil.copy2(name, binary_path)
                    found = True
                    break

            if not found:
                return False, f"Build completed but binary not found at {binary_path}"

        logger.info(f"{app_name} built successfully from source!")
        return True, None

    except Exception as e:
        return False, f"Error building {key} from source: {e}"


def _find_arr_binary(install_dir: str, key: str) -> str | None:
    app_name = key.capitalize()
    candidates = [
        os.path.join(install_dir, app_name, app_name),
        os.path.join(install_dir, key, key),
        os.path.join(install_dir, key, app_name),
        os.path.join(install_dir, app_name),
        os.path.join(install_dir, key),
        os.path.join(install_dir, app_name, f"{app_name}.dll"),
        os.path.join(install_dir, key, f"{key}.dll"),
        os.path.join(install_dir, key, f"{app_name}.dll"),
        os.path.join(install_dir, f"{app_name}.dll"),
        os.path.join(install_dir, f"{key}.dll"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path

    # Some official Arr archives are flattened into the instance directory.
    # Always prefer the native apphost over its adjacent managed DLL regardless
    # of archive member ordering; executing the DLL directly fails with ENOEXEC.
    native_names = {app_name, key}
    for root, _, files in os.walk(install_dir):
        for name in files:
            if name in native_names:
                return os.path.join(root, name)
    managed_names = {f"{app_name}.dll", f"{key}.dll"}
    for root, _, files in os.walk(install_dir):
        for name in files:
            if name in managed_names:
                return os.path.join(root, name)
    return None


def _binary_interpreter_exists(binary_path: str) -> bool:
    try:
        result = subprocess.run(
            ["readelf", "-l", binary_path], capture_output=True, text=True
        )
        if result.returncode != 0:
            return True
        for line in result.stdout.splitlines():
            if "Requesting program interpreter" in line:
                interpreter = line.split(":", 1)[-1].strip().strip("[]")
                return os.path.exists(interpreter)
    except Exception:
        return True
    return True


def _install_arr_binary(
    key, instance_name, instance, process_name, process_handler=None
):
    try:
        install_dir, is_instance_dir = _resolve_arr_install_dir(
            key, instance_name, instance
        )
    except WhisparrConfigurationError as error:
        return False, str(error), instance.get("install_dir"), None, True
    if key in {"whisparr", "whisparr-v3"}:
        from utils.arr import ArrInstaller

        binary_path = os.path.join(install_dir, "Whisparr", "Whisparr")
        try:
            whisparr_release_selector(instance)
            installer = ArrInstaller(
                "whisparr", install_dir=install_dir, whisparr_config=instance
            )
            with _get_install_lock("whisparr"):
                existing_binary = _find_arr_binary(install_dir, "whisparr")
                force_reinstall = bool(
                    existing_binary and not _binary_interpreter_exists(existing_binary)
                )
                success, error = installer.install(force=force_reinstall)
            if not success:
                return False, error, install_dir, binary_path, True
            resolved = _find_arr_binary(install_dir, "whisparr")
            if not resolved:
                return (
                    False,
                    "Whisparr binary missing after installation.",
                    install_dir,
                    binary_path,
                    True,
                )
            validate_whisparr_runtime(instance, resolved)
            return True, None, install_dir, resolved, True
        except WhisparrConfigurationError as error:
            return False, str(error), install_dir, binary_path, True
    from utils.arr import ArrInstaller

    pinned = str(instance.get("pinned_version") or "").strip()
    release = None
    if (
        instance.get("release_version_enabled")
        and instance.get("repo_owner")
        and instance.get("repo_name")
    ):
        release = str(instance.get("release_version") or "latest")
    if instance.get("branch_enabled"):
        logger.warning(
            "%s source branch compilation is disabled; retaining its native release channel.",
            process_name,
        )
    with _get_install_lock(key):
        installer = ArrInstaller(
            key,
            version=pinned or "4",
            install_dir=install_dir,
            branch=instance.get("branch"),
            repo_owner=instance.get("repo_owner"),
            repo_name=instance.get("repo_name"),
            release_selector=release,
            application_config=instance,
        )
        existing = _find_arr_binary(install_dir, key)
        force = bool(existing and not _binary_interpreter_exists(existing))
        success, error = installer.install(force=force)
        if not success:
            return False, error, install_dir, None, is_instance_dir
        binary_path = _find_arr_binary(install_dir, key)
        if not binary_path:
            return (
                False,
                f"{key.capitalize()} native apphost is missing after installation.",
                install_dir,
                None,
                is_instance_dir,
            )
        if binary_path.endswith(".dll"):
            return (
                False,
                f"{key.capitalize()} release is missing its native apphost.",
                install_dir,
                None,
                is_instance_dir,
            )
        for executable in (
            binary_path,
            os.path.join(os.path.dirname(binary_path), "ffprobe"),
        ):
            if os.path.isfile(executable) and not os.access(executable, os.X_OK):
                os.chmod(executable, 0o755)
    return True, None, install_dir, binary_path, is_instance_dir


def setup_arr_instance(
    key,
    instance_name,
    instance,
    process_name,
    install_only=False,
    configure_only=False,
    process_handler=None,
):
    if install_only and configure_only:
        return False, "Invalid arr setup phase."
    if key in {"whisparr", "whisparr-v3"}:
        try:
            _prepare_whisparr_profile_config(instance, process_name)
            resolve_whisparr_version(instance)
            whisparr_release_selector(instance)
        except WhisparrConfigurationError as error:
            return False, str(error)
    if configure_only:
        try:
            install_dir, _ = _resolve_arr_install_dir(key, instance_name, instance)
        except WhisparrConfigurationError as error:
            return False, str(error)
        binary_key = "whisparr" if key in {"whisparr", "whisparr-v3"} else key
        binary_path = os.path.join(
            install_dir, binary_key.capitalize(), binary_key.capitalize()
        )
        if not os.path.exists(binary_path):
            resolved = _find_arr_binary(install_dir, binary_key)
            if resolved:
                binary_path = resolved
                logger.info("Resolved %s binary to %s", key.capitalize(), binary_path)
            else:
                return False, f"{key.capitalize()} binary missing in {install_dir}."
    else:
        success, error, install_dir, binary_path, _ = _install_arr_binary(
            key, instance_name, instance, process_name, process_handler=process_handler
        )
        if not success:
            return False, error

    if key in {"whisparr", "whisparr-v3"}:
        try:
            validate_whisparr_runtime(instance, binary_path)
        except WhisparrConfigurationError as error:
            return False, str(error)
    if (
        not install_only
        and key not in {"whisparr", "whisparr-v3"}
        and instance.get("install_dir") != install_dir
    ):
        instance["install_dir"] = install_dir
        CONFIG_MANAGER.save_config(process_name)
    config_dir = instance["config_dir"]
    os.makedirs(config_dir, exist_ok=True)
    if configure_only:
        chown_single(config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
    else:
        _chown_recursive_if_needed(
            config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

    if install_only:
        return True, None

    logger.info(f"Setting up {process_name} environment...")
    config_file = instance["config_file"]
    port = instance.get("port", 8989)
    loglevel = instance.get("log_level", "INFO").upper()
    ensure_arr_config(process_name, config_file, port, loglevel)
    if key == "sportarr":
        from utils.sportarr_settings import prepare_config

        prepare_config(config_file)
    if key in {"whisparr", "whisparr-v3"}:
        try:
            root = ET.fromstring(read_config(config_file))
            owner, repo = whisparr_repository(instance)
            for name, value in (
                ("Branch", whisparr_branch(instance)),
                ("GithubOwnerRepo", f"{owner}/{repo}"),
            ):
                element = root.find(name)
                if element is None:
                    element = root.makeelement(name, {})
                    root.append(element)
                element.text = value
            write_config(config_file, ET.tostring(root), owner=(user_id, group_id))
        except (WhisparrConfigurationError, OSError, ET.ParseError) as error:
            return False, f"Failed configuring Whisparr update identity: {error}"
    try:
        apply_arr_postgres_config(
            key,
            instance_name,
            instance,
            config_file,
            CONFIG_MANAGER.get("postgres", {}) or {},
        )
        restrict_config(config_file, owner=(user_id, group_id), managed_owner=True)
    except Exception as exc:
        return False, f"Failed configuring {process_name} PostgreSQL settings: {exc}"
    instance["command"] = [
        binary_path,
        "--nobrowser",
        f"--data={config_dir}",
    ]
    if key in {"whisparr", "whisparr-v3"}:
        instance["install_dir"] = install_dir
        if any(
            profile.get("initialized")
            for profile in (instance.get("whisparr_profiles") or {}).values()
        ):
            from utils.whisparr_profiles import plan_whisparr_profile

            remembered = plan_whisparr_profile(
                instance, instance, instance_name=instance_name
            )
            instance["whisparr_profiles"] = remembered["whisparr_profiles"]
        CONFIG_MANAGER.save_config(process_name)
    if key == "prowlarr":
        try:
            from utils.prowlarr_settings import ensure_custom_indexers

            zilean_cfg = CONFIG_MANAGER.get("zilean", {}) or {}
            zilean_port = int(zilean_cfg.get("port", 8182))
            ensure_custom_indexers(config_dir, zilean_port)
        except Exception as exc:
            logger.warning("Prowlarr custom indexer sync skipped: %s", exc)

    return True, None


def install_arr_instances(key, process_handler=None):
    instances = CONFIG_MANAGER.get(key, {}).get("instances", {}) or {}
    if key in {"whisparr", "whisparr-v3"}:
        try:
            for instance_name, instance in instances.items():
                if instance.get("enabled"):
                    resolve_whisparr_version(instance)
                    whisparr_release_selector(instance)
                    _resolve_arr_install_dir(key, instance_name, instance)
        except WhisparrConfigurationError as error:
            return False, str(error)
    for instance_name, instance in instances.items():
        if not instance.get("enabled"):
            continue
        process_name = instance.get("process_name") or instance_name
        success, error = setup_arr_instance(
            key,
            instance_name,
            instance,
            process_name,
            install_only=True,
            process_handler=process_handler,
        )
        if not success:
            return False, error
    return True, None


def _ensure_bazarr_postgres_driver(process_handler, install_path: str):
    """Install Bazarr's optional PostgreSQL driver when it is not bundled."""
    python_executable = os.path.join(install_path, "venv", "bin", "python")
    requirements_file = os.path.join(install_path, "postgres-requirements.txt")
    if not os.path.isfile(python_executable):
        return False, f"Bazarr Python runtime was not found at {python_executable}."
    check = subprocess.run(
        [python_executable, "-c", "import psycopg2"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if check.returncode == 0:
        return True, None
    if not os.path.isfile(requirements_file):
        return False, (
            f"Bazarr's PostgreSQL requirements file is missing at {requirements_file}."
        )
    if process_handler is None:
        return (
            False,
            "A process handler is required to install Bazarr's PostgreSQL driver.",
        )

    logger.info("Installing Bazarr PostgreSQL driver requirements.")
    result = process_handler.start_process(
        "install_requirements",
        install_path,
        [
            python_executable,
            "-m",
            "pip",
            "install",
            "-r",
            requirements_file,
        ],
    )
    if isinstance(result, tuple):
        success, error = result
    else:
        success, error = result, None
    if not success:
        return False, error or "Failed to start Bazarr PostgreSQL driver install."
    process_handler.wait("install_requirements")
    if process_handler.returncode != 0:
        detail = process_handler.stderr or process_handler.stdout or "pip failed"
        return False, f"Failed to install Bazarr PostgreSQL driver: {detail}"
    return True, None


def _patch_bazarr_postgres_job_cleanup(
    install_path: str,
) -> tuple[bool, str | None]:
    """Release Bazarr's thread-scoped PostgreSQL session after every queued job."""
    source = Path(install_path) / "bazarr" / "app" / "jobs_queue.py"
    try:
        content = source.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"Failed reading Bazarr job queue at {source}: {exc}"

    marker = "# DUMB: release the job thread's scoped database session."
    if marker in content:
        return True, None
    if "database.remove()" in content or "database.close()" in content:
        return True, None

    needle = (
        "        finally:\n"
        "            try:\n"
        "                # Send a complete event payload with status and progress_value\n"
    )
    replacement = (
        "        finally:\n"
        "            try:\n"
        "                # DUMB: release the job thread's scoped database session.\n"
        "                from app.database import database\n"
        "                database.remove()\n"
        "            except Exception as e:\n"
        '                logging.exception(f"Exception raised while closing the job database session: {e}")\n'
        "            try:\n"
        "                # Send a complete event payload with status and progress_value\n"
    )
    if needle not in content:
        return False, (
            "Bazarr's job queue layout is not recognized and no per-job database "
            "session cleanup was found."
        )

    temporary = source.with_name(f".{source.name}.dumb-{os.getpid()}.tmp")
    try:
        file_stat = source.stat()
        temporary.write_text(content.replace(needle, replacement, 1), encoding="utf-8")
        os.chmod(temporary, stat.S_IMODE(file_stat.st_mode))
        temporary_stat = temporary.stat()
        if (temporary_stat.st_uid, temporary_stat.st_gid) != (
            file_stat.st_uid,
            file_stat.st_gid,
        ):
            os.chown(temporary, file_stat.st_uid, file_stat.st_gid)
        os.replace(temporary, source)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"Failed patching Bazarr PostgreSQL job cleanup: {exc}"

    logger.info("Applied Bazarr PostgreSQL job-session cleanup patch.")
    return True, None


def _sync_bazarr_port(config_file: str, port: int) -> tuple[bool, str | None]:
    """Keep Bazarr's persisted port aligned with DUMB's managed port."""
    if not config_file or not os.path.isfile(config_file):
        logger.debug(
            "Bazarr configuration is not available yet; port synchronization deferred."
        )
        return False, None

    try:
        desired_port = int(port)
    except (TypeError, ValueError):
        return False, f"Invalid Bazarr port: {port!r}."
    if not 1 <= desired_port <= 65535:
        return False, f"Invalid Bazarr port: {desired_port}."

    try:
        config_data = yaml.safe_load(read_config(config_file))
    except Exception as exc:
        return False, f"Failed to read Bazarr configuration at {config_file}: {exc}"

    if not isinstance(config_data, dict):
        return False, f"Bazarr configuration at {config_file} is not a mapping."
    general = config_data.get("general")
    if not isinstance(general, dict):
        return False, (
            f"Bazarr configuration at {config_file} is missing its general section."
        )

    previous_port = general.get("port")
    try:
        if int(previous_port) == desired_port:
            restrict_config(config_file)
            return False, None
    except (TypeError, ValueError):
        pass

    general["port"] = desired_port
    try:
        write_config(
            config_file,
            yaml.safe_dump(
                config_data, allow_unicode=True, explicit_start=True, sort_keys=False
            ),
        )
    except Exception as exc:
        return False, f"Failed to update Bazarr port in {config_file}: {exc}"

    logger.info(
        "Synchronized Bazarr application port from %s to %s.",
        previous_port,
        desired_port,
    )
    return True, None


def setup_bazarr(
    process_handler=None, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("bazarr", {})
    if not config:
        return False, "Bazarr configuration not found."
    try:
        if install_only and configure_only:
            return False, "Invalid Bazarr setup phase."
        if not config.get("enabled"):
            logger.debug("Skipping disabled Bazarr service.")
            return True, None

        install_path = config.get("config_dir", "/opt/bazarr")
        from utils.bazarr_paths import bazarr_data_directory

        data_dir = bazarr_data_directory(config)
        bazarr_py_path = os.path.join(install_path, "bazarr.py")

        if not configure_only:
            from utils.bazarr_runtime import install_bazarr_runtime

            with _get_install_lock("bazarr"):
                install_bazarr_runtime(config)

        if not os.path.isfile(bazarr_py_path):
            if configure_only:
                return False, f"Bazarr is not installed at {bazarr_py_path}."
            logger.warning(
                "Bazarr is not installed. Downloading the configured release."
            )
            success, error = setup_release_version(
                process_handler,
                config,
                config.get("process_name", "Bazarr"),
                "bazarr",
            )
            if not success:
                return False, f"Failed to install Bazarr: {error}"

        if not os.path.isfile(bazarr_py_path):
            return False, f"Bazarr install did not create {bazarr_py_path}."

        # Bazarr downloads its architecture-specific archive helper on first
        # start. Keep the application tree root-owned, but make that narrow
        # runtime directory writable by DUMB's configured service user.
        runtime_bin_dir = os.path.join(install_path, "bin")
        os.makedirs(runtime_bin_dir, exist_ok=True)
        success, error = chown_recursive(runtime_bin_dir, user_id, group_id)
        if not success:
            return False, error

        if install_only:
            return True, None

        os.makedirs(data_dir, exist_ok=True)
        success, error = chown_recursive(data_dir, user_id, group_id)
        if not success:
            return False, error

        bazarr_config_file = config.get("config_file") or os.path.join(
            data_dir, "config", "config.yaml"
        )
        _, error = _sync_bazarr_port(bazarr_config_file, config.get("port", 6767))
        if error:
            return False, error

        config["command"] = [
            os.path.join(install_path, "venv", "bin", "python"),
            bazarr_py_path,
            "--config",
            data_dir,
            "--port",
            str(config.get("port", 6767)),
        ]
        config["env"] = {**(config.get("env") or {}), "NO_UPDATE": "true"}
        bazarr_database = service_postgres_database_name("bazarr", None, config)
        apply_service_postgres_config(
            "bazarr",
            config,
            CONFIG_MANAGER.get("postgres", {}) or {},
            bazarr_database,
            enabled=service_postgres_enabled(config),
        )
        logger.info("Bazarr setup complete.")
        return True, None
    except Exception as e:
        return False, f"Error during Bazarr setup: {e}"


def setup_decypharr(install_only: bool = False, configure_only: bool = False):
    config = CONFIG_MANAGER.get("decypharr")
    if not config:
        return False, "Configuration for Decypharr not found."

    logger.info("Starting Decypharr setup...")

    try:

        def _decypharr_provider_label(raw_name: str) -> str:
            normalized = str(raw_name or "").strip().replace("_", " ").replace("-", " ")
            if not normalized:
                return ""
            label_map = {
                "realdebrid": "Realdebrid",
                "alldebrid": "Alldebrid",
                "debridlink": "Debrid Link",
                "debrid link": "Debrid Link",
                "torbox": "Torbox",
                "premiumize": "Premiumize",
                "usenet": "Usenet",
            }
            key = normalized.lower()
            return label_map.get(key, normalized.title())

        def _reconcile_external_rclone_instances() -> None:
            rclone_cfg = CONFIG_MANAGER.get("rclone", {}) or {}
            instances = rclone_cfg.get("instances")
            if not isinstance(instances, dict):
                if decypharr_mount_type == "external_rclone":
                    logger.warning(
                        "Decypharr external_rclone requested but rclone instances config is missing."
                    )
                return

            updated = False
            provider_keys = []
            api_keys_map = config.get("api_keys") or {}
            if isinstance(api_keys_map, dict):
                for provider_name, api_key in api_keys_map.items():
                    if str(api_key or "").strip():
                        provider_keys.append(str(provider_name).strip())

            consolidated_instance_key = "Decypharr"
            if decypharr_mount_type != "external_rclone":
                for name, instance in instances.items():
                    if (
                        isinstance(instance, dict)
                        and instance.get("decypharr_enabled")
                        and instance.get("enabled")
                    ):
                        instance["enabled"] = False
                        updated = True
                if updated:
                    CONFIG_MANAGER.save_config()
                    logger.info(
                        "Disabled DUMB-managed Decypharr rclone instances because mount_type=%s.",
                        decypharr_mount_type or "default",
                    )
                return

            if not provider_keys:
                logger.info(
                    "Decypharr external_rclone selected but no Decypharr api_keys are configured yet; skipping rclone instance reconciliation."
                )
                return

            template = instances.get("RealDebrid")
            if not isinstance(template, dict):
                template = next(
                    (inst for inst in instances.values() if isinstance(inst, dict)),
                    {},
                )

            for name, instance in instances.items():
                if (
                    name != consolidated_instance_key
                    and isinstance(instance, dict)
                    and instance.get("decypharr_enabled")
                    and instance.get("enabled")
                ):
                    instance["enabled"] = False
                    updated = True

            instance = instances.get(consolidated_instance_key)
            if not isinstance(instance, dict):
                instance = copy.deepcopy(template) if isinstance(template, dict) else {}
                instances[consolidated_instance_key] = instance
                updated = True

            desired_values = {
                "enabled": True,
                "core_service": "decypharr",
                "process_name": "Rclone w/ Decypharr",
                "key_type": "decypharr",
                "mount_dir": "/mnt/debrid",
                "mount_name": "decypharr",
                "log_file": "/log/rclone_w_decypharr.log",
                "zurg_enabled": False,
                "decypharr_enabled": True,
                "zurg_config_file": "",
                "api_key": "",
            }
            for key, value in desired_values.items():
                if instance.get(key) != value:
                    instance[key] = value
                    updated = True

            if updated:
                CONFIG_MANAGER.save_config()
                logger.info(
                    "Reconciled Decypharr external_rclone dependencies in rclone config."
                )

        def _collect_decypharr_mounts(config_path: str) -> list[str]:
            if not config_path or not os.path.exists(config_path):
                return []
            try:
                import json

                with open(config_path, "r") as handle:
                    data = json.load(handle)
            except Exception as e:
                logger.debug("Failed to read Decypharr config for mounts: %s", e)
                return []

            mounts = set()
            mount_cfg = data.get("mount") or {}
            mount_type = (mount_cfg.get("type") or "").strip().lower()
            if mount_type == "dfs":
                mount_path = mount_cfg.get("mount_path")
                if isinstance(mount_path, str) and mount_path.strip():
                    mounts.add(mount_path.strip())
                    return sorted(mounts)

            rclone_cfg = data.get("rclone") or {}
            mount_base = rclone_cfg.get("mount_path") or "/mnt/debrid/decypharr"
            if not isinstance(mount_base, str) or not mount_base.strip():
                mount_base = "/mnt/debrid/decypharr"

            for debrid in data.get("debrids") or []:
                if not isinstance(debrid, dict):
                    continue
                name = debrid.get("name")
                if not name:
                    continue
                mounts.add(os.path.join(mount_base, str(name)))
            return sorted(mounts)

        def _unmount_decypharr_mounts(config_path: str) -> tuple[bool, str | None]:
            mount_paths = _collect_decypharr_mounts(config_path)
            if not mount_paths:
                return True, None
            for mount_path in mount_paths:
                if not is_mount_point(mount_path):
                    continue
                logger.info(
                    "Unmounting Decypharr rclone mount at %s before startup...",
                    mount_path,
                )
                umount = subprocess.run(
                    ["umount", mount_path], capture_output=True, text=True
                )
                if umount.returncode == 0:
                    logger.info("Successfully unmounted %s.", mount_path)
                else:
                    error_msg = umount.stderr.strip() or "unknown error"
                    logger.error("Failed to unmount %s: %s", mount_path, error_msg)
            return True, None

        def _decypharr_config_mount_out_of_sync(config_path: str) -> bool:
            if not config_path or not os.path.exists(config_path):
                return False
            try:
                with open(config_path, "r") as handle:
                    data = json.load(handle)
            except Exception as e:
                logger.debug(
                    "Failed to read Decypharr config for mount sync check: %s", e
                )
                return False

            expected_mount_path = (
                config.get("mount_path") or "/mnt/debrid/decypharr"
            ).strip()
            mount_block = (
                data.get("mount") if isinstance(data.get("mount"), dict) else {}
            )
            actual_mount_type = str(mount_block.get("type") or "").strip().lower()
            actual_mount_path = str(mount_block.get("mount_path") or "").strip()

            if decypharr_mount_type == "external_rclone":
                external_rc = (
                    mount_block.get("external_rclone")
                    if isinstance(mount_block.get("external_rclone"), dict)
                    else {}
                )
                return (
                    actual_mount_type != "external_rclone"
                    or actual_mount_path != expected_mount_path
                    or not str(external_rc.get("rc_url") or "").strip()
                )

            if decypharr_mount_type in {"rclone", "dfs"}:
                return (
                    actual_mount_type != decypharr_mount_type
                    or actual_mount_path != expected_mount_path
                )

            return False

        def _ensure_decypharr_dfs_cache_dir(config_path: str) -> None:
            cache_dir = None
            if config_path and os.path.exists(config_path):
                try:
                    with open(config_path, "r") as handle:
                        data = json.load(handle)
                    mount_block = (
                        data.get("mount") if isinstance(data.get("mount"), dict) else {}
                    )
                    dfs_block = (
                        mount_block.get("dfs")
                        if isinstance(mount_block.get("dfs"), dict)
                        else {}
                    )
                    cache_dir = str(dfs_block.get("cache_dir") or "").strip() or None
                except Exception as e:
                    logger.debug("Failed to read Decypharr DFS cache_dir: %s", e)
            cache_dir = cache_dir or "/cache"
            try:
                os.makedirs(cache_dir, exist_ok=True)
                if user_id is not None and group_id is not None:
                    os.chown(cache_dir, int(user_id), int(group_id))
                logger.debug("Ensured Decypharr DFS cache dir at %s", cache_dir)
            except OSError as e:
                if getattr(e, "errno", None) in (1, 30, 95):
                    logger.debug(
                        "Skipping Decypharr DFS cache dir ownership for %s: %s",
                        cache_dir,
                        e,
                    )
                    return
                raise

        if install_only and configure_only:
            return False, "Invalid Decypharr setup phase."
        decypharr_config_dir = config.get("config_dir")
        decypharr_config_file = config.get("config_file")
        decypharr_binary_file = "decypharr"
        binary_path = os.path.join(decypharr_config_dir, decypharr_binary_file)
        decypharr_mount_type = (config.get("mount_type") or "").strip().lower()
        if not decypharr_mount_type:
            if (config.get("branch") or "").strip().lower() == "beta":
                decypharr_mount_type = "dfs"
            else:
                decypharr_mount_type = "rclone"
        decypharr_embedded_rclone = decypharr_mount_type == "rclone"
        if not os.path.exists(decypharr_config_dir):
            logger.debug(
                f"Creating Decypharr config directory at {decypharr_config_dir}"
            )
            os.makedirs(decypharr_config_dir, exist_ok=True)
        chown_single(decypharr_config_dir, user_id, group_id)
        _reconcile_external_rclone_instances()

        if (
            decypharr_embedded_rclone or decypharr_mount_type == "dfs"
        ) and decypharr_config_file:
            _unmount_decypharr_mounts(decypharr_config_file)

        force_release_install = False
        if not _source_build_enabled(config):
            version_path = os.path.join(decypharr_config_dir, "version.txt")
            marker_path = os.path.join(decypharr_config_dir, ".dumb_branch_build")
            if os.path.exists(marker_path):
                force_release_install = True
                logger.info(
                    "Decypharr branch build marker detected but branch is disabled; reinstalling release."
                )
            elif os.path.exists(version_path):
                try:
                    with open(version_path, "r") as handle:
                        installed_version = (handle.read() or "").strip()
                    is_branch_marker = bool(
                        re.match(
                            r"^[A-Za-z0-9._/-]+-[0-9a-fA-F]{7,}$", installed_version
                        )
                    )
                    if installed_version.startswith("3.0.0") or is_branch_marker:
                        force_release_install = True
                        logger.info(
                            "Decypharr branch build detected (%s) but branch is disabled; reinstalling release.",
                            installed_version,
                        )
                except Exception as e:
                    logger.debug("Failed to read Decypharr version.txt: %s", e)

        if not configure_only and not _source_build_enabled(config):
            from utils.standalone_runtime import install_named_native_release

            install_named_native_release(
                "decypharr", config, force=force_release_install, downloader=downloader
            )
        if os.path.isfile(binary_path):
            os.chmod(binary_path, 0o755)
            logger.debug(f"Marked {binary_path} as executable")
        elif configure_only:
            return False, f"Decypharr binary missing at {binary_path}."
        if decypharr_embedded_rclone or decypharr_mount_type == "dfs":
            success, error = fuse_config()
            if not success:
                return False, error
        if decypharr_mount_type == "dfs":
            _ensure_decypharr_dfs_cache_dir(decypharr_config_file)
        if install_only:
            logger.info("Decypharr install phase: skipping runtime config patch.")
        elif decypharr_config_file and (
            configure_only
            or not os.path.exists(decypharr_config_file)
            or _decypharr_config_mount_out_of_sync(decypharr_config_file)
        ):
            from utils.decypharr_settings import patch_decypharr_config

            patched, error = patch_decypharr_config(
                create_if_missing=True,
                configure_integrations=False,
            )
            if error:
                return (
                    False,
                    f"Failed to prepare Decypharr config before startup: {error}",
                )
            elif patched:
                logger.info(
                    "Prepared Decypharr config before startup to match DUMB onboarding settings."
                )

        ownership_ok, ownership_error = _normalize_decypharr_runtime_ownership(
            decypharr_config_dir, user_id, group_id
        )
        if not ownership_ok:
            return False, ownership_error

        return True, None
    except Exception as e:
        return False, f"Error during Decypharr setup: {e}"


def _normalize_nzbdav_writable_ownership(
    config_path: str, owner_uid: int, owner_gid: int
) -> tuple[bool, str | None]:
    """Repair bounded InfiniDysk state without walking its blob store."""

    root = os.path.realpath(config_path)
    if not os.path.isdir(root):
        return False, f"InfiniDysk configuration directory is unavailable: {root}"

    recursive_state_dirs = {"db", "database", "databases", "data-protection", "logs"}
    writable_file_names = {
        "session.key",
        "version.txt",
        "initial_admin_password",
        "initial_admin_password.txt",
        _NZBDAV_PREBUILT_MARKER,
        _NZBDAV_LEGACY_PREBUILT_MARKER,
        _NZBDAV_SOURCE_BUILD_MARKER,
        _NZBDAV_LEGACY_SOURCE_BUILD_MARKER,
        _NZBDAV_INSTALL_STATE,
        _NZBDAV_LEGACY_INSTALL_STATE,
    }

    try:
        chown_single(root, owner_uid, owner_gid)
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_symlink():
                    continue
                name = entry.name
                lower_name = name.lower()
                if entry.is_file(follow_symlinks=False) and (
                    name in writable_file_names
                    or _SQLITE_FILE_RE.fullmatch(name)
                    or lower_name.endswith(".maintenance.lock")
                    or lower_name.endswith((".json", ".yaml", ".yml", ".xml"))
                ):
                    chown_single(entry.path, owner_uid, owner_gid)
                elif (
                    entry.is_dir(follow_symlinks=False)
                    and lower_name in recursive_state_dirs
                ):
                    owned, error = chown_recursive(entry.path, owner_uid, owner_gid)
                    if not owned:
                        return (
                            False,
                            f"InfiniDysk cannot access {entry.path}: {error}",
                        )
        return True, None
    except OSError as error:
        return False, f"InfiniDysk ownership preflight failed for {root}: {error}"


def _validate_infinidysk_postgres_fresh_install(
    config_path: str,
    enabled: bool,
    *,
    service: dict | None = None,
    postgres_config: dict | None = None,
    allow_offline_authorization: bool = False,
) -> tuple[bool, str | None]:
    return validate_infinidysk_postgres_fresh_install(
        config_path,
        enabled,
        service=service,
        postgres_config=postgres_config,
        allow_offline_authorization=allow_offline_authorization,
    )


def setup_nzbdav(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("infinidysk")
    if not config:
        return False, "Configuration for InfiniDysk not found."

    if infinidysk_v2_runtime.is_v2(config):
        if install_only and configure_only:
            return False, "Invalid InfiniDysk setup phase."
        if not configure_only:
            success, error = infinidysk_v2_runtime.ensure_active_v2_runtime(
                process_handler, config.get("process_name", "InfiniDysk"), config
            )
            if not success:
                return False, error
        if not install_only:
            return infinidysk_v2_runtime.configure_v2_runtime(
                process_handler, config.get("process_name", "InfiniDysk"), config
            )
        return True, None

    logger.info("Starting InfiniDysk setup...")

    try:
        source_fallback_info = None
        if install_only and configure_only:
            return False, "Invalid InfiniDysk setup phase."
        nzbdav_config_dir = config.get("config_dir", "/infinidysk")
        nzbdav_config_file = config.get("config_file")
        backend_output_dir = config.get("backend_output_dir") or os.path.join(
            nzbdav_config_dir, "app"
        )
        backend_wwwroot = config.get("backend_wwwroot") or os.path.join(
            backend_output_dir, "wwwroot"
        )
        config_path = config.get("env", {}).get("CONFIG_PATH") or nzbdav_config_dir
        postgres_enabled = service_postgres_enabled(config)
        postgres_selected = postgres_enabled or str(
            (config.get("env") or {}).get("DATABASE_PROVIDER") or ""
        ).strip().lower() in {"postgres", "postgresql"}
        source_safe, source_error = _validate_infinidysk_postgres_source(config)
        if not source_safe:
            return False, source_error
        installed_runtime_ready, installed_runtime_error = (
            _nzbdav_installed_runtime_ready(config)
        )
        if configure_only and not installed_runtime_ready:
            return False, (
                "InfiniDysk installed runtime is incomplete and requires the install "
                "phase before configuration: "
                f"{installed_runtime_error or 'runtime validation failed'}"
            )
        if postgres_selected:
            if configure_only or installed_runtime_ready:
                runtime_safe, runtime_error = _validate_infinidysk_postgres_runtime(
                    config, nzbdav_config_dir
                )
                if not runtime_safe:
                    return False, runtime_error
        if not os.path.exists(nzbdav_config_dir):
            logger.debug(f"Creating InfiniDysk config directory at {nzbdav_config_dir}")
            os.makedirs(nzbdav_config_dir, exist_ok=True)
        chown_single(nzbdav_config_dir, user_id, group_id)
        os.makedirs(config_path, exist_ok=True)
        _chown_recursive_if_needed(config_path, user_id, group_id)

        postgres_safe, postgres_error = _validate_infinidysk_postgres_fresh_install(
            config_path,
            postgres_enabled,
            service=config,
            postgres_config=CONFIG_MANAGER.get("postgres", {}) or {},
            allow_offline_authorization=install_only,
        )
        if not postgres_safe:
            return False, postgres_error

        postgres_database = service_postgres_database_name("infinidysk", None, config)
        postgres_changed = apply_service_postgres_config(
            "infinidysk",
            config,
            CONFIG_MANAGER.get("postgres", {}) or {},
            postgres_database,
            enabled=postgres_enabled,
        )
        if postgres_changed and not install_only:
            CONFIG_MANAGER.save_config(config.get("process_name") or "InfiniDysk")

        prebuilt_ready, prebuilt_runtime_error = _nzbdav_prebuilt_runtime_ready(
            nzbdav_config_dir, backend_output_dir
        )
        backend_project_path, _ = _find_nzbdav_backend_project(
            nzbdav_config_dir, config
        )
        if not prebuilt_ready and (
            not installed_runtime_ready and not _source_build_enabled(config)
        ):
            logger.warning(
                "The installed InfiniDysk runtime is incomplete (%s); repairing it "
                "from the configured official release.",
                installed_runtime_error
                or prebuilt_runtime_error
                or "validation failed",
            )
        if not prebuilt_ready and (
            (not installed_runtime_ready and not _source_build_enabled(config))
            or not backend_project_path
            or not os.path.exists(backend_project_path)
        ):
            if configure_only:
                return False, (
                    installed_runtime_error
                    or prebuilt_runtime_error
                    or "InfiniDysk source project and prebuilt runtime are not installed."
                )
            logger.warning(
                "InfiniDysk source project and reusable prebuilt runtime were not found "
                "at %s. Downloading...",
                nzbdav_config_dir,
            )
            if not _source_build_enabled(config):
                release = (
                    config.get("release_version")
                    if config.get("release_version_enabled")
                    else "latest"
                )
                resolved_release, resolve_error = _resolve_nzbdav_release_selector(
                    config, release
                )
                if not resolved_release:
                    return False, resolve_error
                if postgres_selected:
                    release_safe, release_error = (
                        _validate_infinidysk_postgres_resolved_release(
                            config, resolved_release
                        )
                    )
                    if not release_safe:
                        return False, release_error
                prebuilt, prebuilt_error = _install_nzbdav_prebuilt_release(
                    config,
                    config.get("process_name") or "InfiniDysk",
                    resolved_release,
                    nzbdav_config_dir,
                    original_selector=str(release or "latest"),
                )
                if prebuilt:
                    versions.version_write(
                        process_name=config.get("process_name"),
                        key="infinidysk",
                        version_path=os.path.join(nzbdav_config_dir, "version.txt"),
                        version=prebuilt["version_marker"],
                    )
                    prebuilt_ready = True
                    installed_runtime_ready = True
                else:
                    logger.warning(
                        "Verified InfiniDysk prebuilt archive was unavailable or "
                        "invalid (%s); falling back to the existing source-build path.",
                        prebuilt_error or "unknown archive error",
                    )
                    source_sha, source_sha_error = downloader.get_ref_commit_sha(
                        config.get("repo_owner"),
                        config.get("repo_name"),
                        resolved_release,
                    )
                    if not source_sha:
                        return False, source_sha_error
                    source_safe, source_error = _validate_nzbdav_release_commit(
                        config, resolved_release, source_sha
                    )
                    if not source_safe:
                        return False, source_error
                    version_to_write = f"{resolved_release}-{source_sha[:8]}"
                    source_fallback_info = {
                        "requested_selector": str(release or "latest"),
                        "resolved_release": resolved_release,
                        "source_commit": source_sha,
                        "fallback_reason": prebuilt_error or "unknown archive error",
                    }

                    exclude_dirs = _update_persistent_excludes(
                        config, nzbdav_config_dir
                    )
                    if config.get("clear_on_update"):
                        success, error = clear_directory(
                            nzbdav_config_dir, exclude_dirs
                        )
                        if not success:
                            return False, f"Failed to clear directory: {error}"
                    success, error = _prepare_nzbdav_source_tree(nzbdav_config_dir)
                    if not success:
                        return False, error
                    success, error = downloader.download_release_version(
                        process_name=config.get("process_name"),
                        key="infinidysk",
                        repo_owner=config.get("repo_owner"),
                        repo_name=config.get("repo_name"),
                        release_version=source_sha,
                        target_dir=nzbdav_config_dir,
                        exclude_dirs=exclude_dirs,
                    )
                    if not success:
                        return False, f"Failed to download InfiniDysk: {error}"
                    versions.version_write(
                        process_name=config.get("process_name"),
                        key="infinidysk",
                        version_path=os.path.join(nzbdav_config_dir, "version.txt"),
                        version=version_to_write,
                    )

            if not prebuilt_ready:
                backend_project_path, error = _find_nzbdav_backend_project(
                    nzbdav_config_dir, config
                )
                if not backend_project_path or not os.path.exists(backend_project_path):
                    return (
                        False,
                        error or "InfiniDysk backend project not found after download.",
                    )

        build_needed = not prebuilt_ready and not installed_runtime_ready
        if not prebuilt_ready:
            needs_patch = _nzbdav_resource_patch_needed(backend_project_path)
            uses_internal_nzb_models = _nzbdav_uses_internal_nzb_models(
                backend_project_path
            )
            needs_namespace_patch = (
                uses_internal_nzb_models
                and _nzbdav_namespace_patch_needed(backend_project_path)
            )
            needs_main_api_patch = (
                uses_internal_nzb_models
                and _nzbdav_main_api_patch_needed(backend_project_path)
            )
            needs_hashing_reference_patch = (
                _nzbdav_system_io_hashing_reference_patch_needed(backend_project_path)
            )
            build_needed = (
                build_needed
                or needs_patch
                or needs_namespace_patch
                or needs_main_api_patch
                or needs_hashing_reference_patch
            )
            backend_command, _ = _nzbdav_build_command(
                backend_output_dir,
                dotnet_dir=(
                    os.path.dirname(backend_project_path)
                    if backend_project_path
                    else nzbdav_config_dir
                ),
            )
            if not backend_command or not os.path.isdir(backend_output_dir):
                build_needed = True
            else:
                frontend_dir = _find_nzbdav_frontend_dir(nzbdav_config_dir, config)
                if frontend_dir and not os.path.isdir(backend_wwwroot):
                    build_needed = True

        if build_needed and not configure_only:
            success, error = setup_nzbdav_build(process_handler, config)
            if not success:
                return False, error
            if source_fallback_info:
                source_fallback_info["application_version"] = (
                    _nzbdav_release_application_version(
                        source_fallback_info["resolved_release"]
                    )
                )
                _record_nzbdav_source_install(nzbdav_config_dir, **source_fallback_info)
        elif build_needed and configure_only:
            return False, "InfiniDysk build output missing during configure phase."

        if not install_only:
            backend_command, error = _nzbdav_build_command(
                backend_output_dir,
                dotnet_dir=(
                    os.path.dirname(backend_project_path)
                    if backend_project_path
                    else nzbdav_config_dir
                ),
                prefer_native=prebuilt_ready,
            )
            if not backend_command:
                return False, error
            frontend_dir = _find_nzbdav_frontend_dir(nzbdav_config_dir, config)
            script_path = _write_nzbdav_start_script(
                nzbdav_config_dir,
                backend_command,
                frontend_dir,
                int(config.get("backend_port", 8080)),
            )
            config["command"] = ["/bin/sh", script_path]

        if nzbdav_config_file and os.path.exists(nzbdav_config_file):
            chown_single(nzbdav_config_file, user_id, group_id)

        ownership_ok, ownership_error = _normalize_nzbdav_writable_ownership(
            config_path, user_id, group_id
        )
        if not ownership_ok:
            return False, ownership_error

        if install_only:
            logger.info("InfiniDysk install phase: skipping runtime config patch.")
        elif configure_only:
            try:
                from utils.nzbdav_settings import patch_nzbdav_config

                patched, err = patch_nzbdav_config()
                if not patched and err:
                    logger.warning("InfiniDysk post-setup config patch failed: %s", err)
            except Exception as e:
                logger.warning("InfiniDysk post-setup config patch skipped: %s", e)

        return True, None
    except Exception as e:
        return False, f"Error during InfiniDysk setup: {e}"


def _same_filesystem_staging_parent(target_dir: str) -> str:
    """Return a staging parent on the filesystem backing ``target_dir``."""

    resolved_target = os.path.realpath(target_dir)
    return os.path.dirname(resolved_target.rstrip(os.sep)) or os.sep


def _validate_nzbdav_frontend_runtime(frontend_dir):
    if not frontend_dir:
        return False, "InfiniDysk frontend directory was not found."
    required_files = (
        os.path.join(frontend_dir, "dist-node", "server.js"),
        os.path.join(frontend_dir, "build", "server", "index.js"),
    )
    for required_file in required_files:
        if not os.path.isfile(required_file):
            return False, f"InfiniDysk frontend build output missing: {required_file}"
    client_dir = os.path.join(frontend_dir, "build", "client")
    if not os.path.isdir(client_dir):
        return False, f"InfiniDysk frontend client build missing: {client_dir}"
    return True, None


def _activate_nzbdav_build_artifact(activation_paths):
    """Activate a verified InfiniDysk backend/frontend artifact as one rollback unit."""

    paths = [(str(restored), str(live)) for restored, live in activation_paths]
    for restored, _live in paths:
        if not os.path.lexists(restored):
            return False, f"Restored artifact path is missing: {restored}"

    suffix = secrets.token_hex(4)
    records = []

    def remove_path(path):
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)

    try:
        for restored, live in paths:
            backup = f"{live}.dumb-artifact-previous-{suffix}"
            remove_path(backup)
            os.makedirs(os.path.dirname(live), exist_ok=True)
            existed = os.path.lexists(live)
            if existed:
                os.replace(live, backup)
            records.append((live, backup, existed))
            os.replace(restored, live)
    except OSError as error:
        for live, backup, existed in reversed(records):
            try:
                remove_path(live)
                if existed and os.path.lexists(backup):
                    os.replace(backup, live)
            except OSError:
                pass
        return False, str(error)

    for _live, backup, _existed in records:
        try:
            remove_path(backup)
        except OSError:
            pass
    return True, None


def setup_nzbdav_build(process_handler, config):
    nzbdav_config_dir = config.get("config_dir", "/infinidysk")
    backend_output_dir = config.get("backend_output_dir") or os.path.join(
        nzbdav_config_dir, "app"
    )
    backend_wwwroot = config.get("backend_wwwroot") or os.path.join(
        backend_output_dir, "wwwroot"
    )

    backend_project_path, error = _find_nzbdav_backend_project(
        nzbdav_config_dir, config
    )
    if not backend_project_path:
        return False, error

    frontend_dir = _find_nzbdav_frontend_dir(nzbdav_config_dir, config)
    backend_project_dir = os.path.dirname(backend_project_path)
    _chown_recursive_or_raise(backend_project_dir, user_id, group_id)
    hashing_patched, hashing_patch_error = _patch_nzbdav_system_io_hashing_reference(
        backend_project_path
    )
    if not hashing_patched:
        return False, hashing_patch_error
    patched, patch_error = _patch_nzbdav_embedded_resource_util(backend_project_path)
    if not patched and patch_error:
        logger.warning("InfiniDysk resource patch skipped: %s", patch_error)
    uses_internal_nzb_models = _nzbdav_uses_internal_nzb_models(backend_project_path)
    if uses_internal_nzb_models and _nzbdav_namespace_patch_needed(
        backend_project_path
    ):
        namespace_patched, namespace_patch_error = _patch_nzbdav_namespace_imports(
            backend_project_path
        )
        if not namespace_patched and namespace_patch_error:
            logger.warning(
                "InfiniDysk namespace patch skipped: %s", namespace_patch_error
            )
    if uses_internal_nzb_models and _nzbdav_main_api_patch_needed(backend_project_path):
        api_patched, api_patch_error = _patch_nzbdav_main_api_compat(
            backend_project_path
        )
        if not api_patched and api_patch_error:
            logger.warning("InfiniDysk main API patch skipped: %s", api_patch_error)

    version_marker = os.path.join(nzbdav_config_dir, "version.txt")
    try:
        source_identity = Path(version_marker).read_text(encoding="utf-8").strip()
    except OSError:
        source_identity = "unknown-source"
    artifact_inputs = [backend_project_dir, __file__]
    if frontend_dir:
        artifact_inputs.append(frontend_dir)
    artifact_key = INSTALL_CACHE.build_key(
        "infinidysk",
        source_identity,
        inputs=artifact_inputs,
        toolchain={
            "dotnet_target": _required_dotnet_sdk_major(
                [backend_project_path], backend_project_path
            ),
            "artifact_format": _NZBDAV_SOURCE_BUILD_FORMAT,
        },
    )
    artifact_restore_dir = tempfile.mkdtemp(
        prefix=".infinidysk-artifact-restore-",
        dir=_same_filesystem_staging_parent(nzbdav_config_dir),
    )
    artifact_hit, artifact_error = INSTALL_CACHE.restore_artifact(
        "infinidysk", artifact_key, artifact_restore_dir
    )
    if artifact_hit:
        output_relative = os.path.relpath(backend_output_dir, nzbdav_config_dir)
        restored_output = os.path.join(artifact_restore_dir, output_relative)
        restored_command, _ = _nzbdav_build_command(
            restored_output, dotnet_dir=os.path.dirname(backend_project_path)
        )
        restored_wwwroot = os.path.join(
            restored_output, os.path.relpath(backend_wwwroot, backend_output_dir)
        )
        restored_frontend_dir = (
            os.path.join(
                artifact_restore_dir,
                os.path.relpath(frontend_dir, nzbdav_config_dir),
            )
            if frontend_dir
            else None
        )
        restored_frontend, frontend_artifact_error = (
            _validate_nzbdav_frontend_runtime(restored_frontend_dir)
            if restored_frontend_dir
            else (True, None)
        )
        restored_frontend = restored_frontend and (
            not frontend_dir or os.path.isdir(restored_wwwroot)
        )
        if restored_command and restored_frontend:
            dependencies_ready = True
            dependency_error = None
            if frontend_dir:
                dependencies_ready, dependency_error = setup_pnpm_environment(
                    process_handler, frontend_dir, skip_build=True
                )
            if dependencies_ready:
                activation_paths = [(restored_output, backend_output_dir)]
                if frontend_dir:
                    activation_paths.extend(
                        (
                            (
                                os.path.join(restored_frontend_dir, runtime_name),
                                os.path.join(frontend_dir, runtime_name),
                            )
                            for runtime_name in ("build", "dist-node")
                        )
                    )
                activated, activation_error = _activate_nzbdav_build_artifact(
                    activation_paths
                )
                if activated:
                    shutil.rmtree(artifact_restore_dir, ignore_errors=True)
                    _chown_recursive_or_raise(backend_output_dir, user_id, group_id)
                    _chown_recursive_or_raise(
                        os.path.join(frontend_dir, "build"), user_id, group_id
                    )
                    _chown_recursive_or_raise(
                        os.path.join(frontend_dir, "dist-node"), user_id, group_id
                    )
                    _write_nzbdav_source_build_marker(nzbdav_config_dir)
                    logger.info(
                        "Restored verified InfiniDysk backend and frontend build outputs from cache."
                    )
                    return True, None
                logger.warning(
                    "InfiniDysk build artifact activation failed safely: %s",
                    activation_error,
                )
            else:
                logger.warning(
                    "InfiniDysk cached frontend dependencies could not be restored: %s",
                    dependency_error,
                )
        else:
            logger.warning(
                "Ignoring incomplete InfiniDysk build artifact after restore%s.",
                f": {frontend_artifact_error}" if frontend_artifact_error else "",
            )
    elif artifact_error not in {None, "artifact not found"}:
        logger.warning("InfiniDysk build artifact was not reusable: %s", artifact_error)
    shutil.rmtree(artifact_restore_dir, ignore_errors=True)

    platforms = ["dotnet"]
    if frontend_dir:
        platforms.insert(0, "pnpm")

    logger.info("Setting up InfiniDysk build environment...")
    dotnet_home = os.path.join(nzbdav_config_dir, ".dotnet")
    nuget_dir = os.path.join(nzbdav_config_dir, ".nuget", "packages")
    os.makedirs(dotnet_home, exist_ok=True)
    os.makedirs(os.path.dirname(nuget_dir), exist_ok=True)
    _chown_recursive_or_raise(dotnet_home, user_id, group_id)
    _chown_recursive_or_raise(os.path.dirname(nuget_dir), user_id, group_id)
    dotnet_env = {
        "HOME": nzbdav_config_dir,
        "DOTNET_CLI_HOME": dotnet_home,
        "NUGET_PACKAGES": nuget_dir,
    }
    with tempfile.TemporaryDirectory(
        prefix=".infinidysk-publish-candidate-",
        dir=_same_filesystem_staging_parent(backend_output_dir),
    ) as publish_staging:
        candidate_output_dir = os.path.join(publish_staging, "app")
        candidate_wwwroot = os.path.join(
            candidate_output_dir,
            os.path.relpath(backend_wwwroot, backend_output_dir),
        )
        success, error = setup_environment(
            process_handler,
            "infinidysk",
            platforms,
            nzbdav_config_dir,
            dotnet_options={
                "project_paths": [backend_project_path],
                "output_dir": candidate_output_dir,
                "restore_project_path": backend_project_path,
                "env": dotnet_env,
            },
        )
        if not success:
            return False, error

        static_files_src = os.path.join(backend_project_dir, "WebDav", "StaticFiles")
        static_files_dst = os.path.join(candidate_output_dir, "WebDav", "StaticFiles")
        if os.path.isdir(static_files_src):
            os.makedirs(os.path.dirname(static_files_dst), exist_ok=True)
            shutil.copytree(static_files_src, static_files_dst)
            logger.info("Copied InfiniDysk WebDav static files into publish candidate.")

        config_template_path = os.path.join(
            backend_project_dir,
            "Api",
            "SabControllers",
            "GetConfig",
            "config_template.json",
        )
        if os.path.isfile(config_template_path):
            shutil.copy2(
                config_template_path,
                os.path.join(candidate_output_dir, "config_template.json"),
            )

        if frontend_dir:
            success, error = _run_pnpm_script(
                process_handler, frontend_dir, "build:server", "pnpm_build_server"
            )
            if not success:
                return False, error

            frontend_ready, frontend_error = _validate_nzbdav_frontend_runtime(
                frontend_dir
            )
            if not frontend_ready:
                return False, frontend_error

            frontend_build_dir = _find_nzbdav_frontend_build_dir(frontend_dir, config)
            if frontend_build_dir:
                shutil.copytree(frontend_build_dir, candidate_wwwroot)
                logger.info("Copied InfiniDysk frontend build into publish candidate.")
            else:
                logger.warning(
                    "Frontend build output not found. Skipping wwwroot copy."
                )

        candidate_command, candidate_error = _nzbdav_build_command(
            candidate_output_dir, dotnet_dir=backend_project_dir
        )
        if not candidate_command:
            return False, candidate_error
        runtime_ready, runtime_error = _validate_nzbdav_runtimeconfig(
            os.path.join(candidate_output_dir, "NzbWebDAV.runtimeconfig.json")
        )
        if not runtime_ready:
            return False, runtime_error

        activated, activation_error = _activate_nzbdav_build_artifact(
            [(candidate_output_dir, backend_output_dir)]
        )
        if not activated:
            return (
                False,
                "InfiniDysk publish candidate activation failed safely: "
                f"{activation_error}",
            )

    _chown_recursive_or_raise(backend_output_dir, user_id, group_id)
    _write_nzbdav_source_build_marker(nzbdav_config_dir)

    try:
        artifact_staging = tempfile.mkdtemp(
            prefix=".infinidysk-artifact-", dir=os.path.dirname(nzbdav_config_dir)
        )
        shutil.copytree(
            backend_output_dir,
            os.path.join(
                artifact_staging,
                os.path.relpath(backend_output_dir, nzbdav_config_dir),
            ),
            symlinks=True,
        )
        if frontend_dir:
            staged_frontend = os.path.join(
                artifact_staging,
                os.path.relpath(frontend_dir, nzbdav_config_dir),
            )
            os.makedirs(staged_frontend, exist_ok=True)
            for runtime_name in ("build", "dist-node"):
                shutil.copytree(
                    os.path.join(frontend_dir, runtime_name),
                    os.path.join(staged_frontend, runtime_name),
                    symlinks=True,
                )
        INSTALL_CACHE.store_artifact("infinidysk", artifact_key, artifact_staging)
    except (OSError, ValueError) as artifact_error:
        logger.warning(
            "InfiniDysk build artifact cache write failed safely: %s", artifact_error
        )
    finally:
        if "artifact_staging" in locals():
            shutil.rmtree(artifact_staging, ignore_errors=True)

    return True, None


def _run_pnpm_script(process_handler, config_dir, script_name, process_name):
    package_json_path = os.path.join(config_dir, "package.json")
    if not os.path.isfile(package_json_path):
        return True, None

    try:
        import json

        with open(package_json_path, "r") as f:
            package_data = json.load(f)
        scripts = package_data.get("scripts", {})
        if script_name not in scripts:
            return True, None
    except Exception as e:
        return False, f"Failed to read package.json: {e}"

    if script_name == "build:server":
        dist_node = os.path.join(config_dir, "dist-node")
        os.makedirs(dist_node, exist_ok=True)
        _chown_recursive_or_raise(dist_node, user_id, group_id)

    env = os.environ.copy()
    env["HOME"] = config_dir
    env["npm_config_userconfig"] = os.path.join(config_dir, ".npmrc")

    process_handler.start_process(
        process_name, config_dir, ["pnpm", "run", script_name], env=env
    )
    process_handler.wait(process_name)
    if process_handler.returncode != 0:
        return False, f"Error running pnpm {script_name}: {process_handler.stderr}"
    return True, None


def _nzbdav_system_io_hashing_reference_patch_needed(backend_project_path):
    try:
        project_contents = Path(backend_project_path).read_text(encoding="utf-8-sig")
    except OSError:
        return False

    if 'PackageReference Include="System.IO.Hashing"' in project_contents:
        return False

    backend_dir = Path(backend_project_path).parent
    source_paths = (
        backend_dir / "Par2Recovery" / "Par2TestEncoder.cs",
        backend_dir / "Par2Recovery" / "ReedSolomon" / "Par2Reconstructor.cs",
    )
    for source_path in source_paths:
        try:
            if "using System.IO.Hashing;" in source_path.read_text(
                encoding="utf-8", errors="ignore"
            ):
                return True
        except OSError:
            continue
    return False


def _patch_nzbdav_system_io_hashing_reference(backend_project_path):
    if not _nzbdav_system_io_hashing_reference_patch_needed(backend_project_path):
        return True, None

    project_path = Path(backend_project_path)
    packages_path = project_path.parent.parent / "Directory.Packages.props"
    try:
        packages_contents = packages_path.read_text(encoding="utf-8-sig")
    except OSError as error:
        return False, f"Failed to read {packages_path}: {error}"
    if 'PackageVersion Include="System.IO.Hashing"' not in packages_contents:
        return False, (
            "InfiniDysk uses System.IO.Hashing but its central package catalog "
            "does not declare a version; refusing to guess a dependency version."
        )

    try:
        project_bytes = project_path.read_bytes()
        has_bom = project_bytes.startswith(b"\xef\xbb\xbf")
        project_contents = project_bytes.decode("utf-8-sig")
    except (OSError, UnicodeError) as error:
        return False, f"Failed to read {project_path}: {error}"

    anchor = '      <PackageReference Include="MemoryPack" />'
    if anchor not in project_contents:
        return False, (
            "InfiniDysk backend project package group did not match the expected "
            "template; refusing to rewrite the project file."
        )
    replacement = '      <PackageReference Include="System.IO.Hashing" />\n' + anchor
    patched_contents = project_contents.replace(anchor, replacement, 1)
    encoded = patched_contents.encode("utf-8")
    if has_bom:
        encoded = b"\xef\xbb\xbf" + encoded

    temporary_path = project_path.with_name(f".{project_path.name}.dumb-hashing.tmp")
    try:
        original_mode = project_path.stat().st_mode & 0o7777
        temporary_path.write_bytes(encoded)
        os.chmod(temporary_path, original_mode)
        os.replace(temporary_path, project_path)
    except OSError as error:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"Failed to patch {project_path}: {error}"

    logger.info(
        "Added the missing System.IO.Hashing package reference required by "
        "InfiniDysk PAR2 recovery sources."
    )
    return True, None


def _patch_nzbdav_embedded_resource_util(backend_project_path):
    util_path = os.path.join(
        os.path.dirname(backend_project_path), "Utils", "EmbeddedResourceUtil.cs"
    )
    if not os.path.isfile(util_path):
        return False, f"EmbeddedResourceUtil.cs not found at {util_path}"

    try:
        with open(util_path, "r") as f:
            contents = f.read()
    except OSError as e:
        return False, f"Failed to read {util_path}: {e}"

    if "AppContext.BaseDirectory" in contents and "GetExecutingAssembly" in contents:
        return True, None

    if "using System.IO;" not in contents:
        if "using System.Diagnostics;" in contents:
            contents = contents.replace(
                "using System.Diagnostics;",
                "using System.Diagnostics;\nusing System.IO;",
            )
        else:
            contents = "using System.IO;\n" + contents

    old = (
        "    public static Stream GetStream(string resourcePath)\n"
        "    {\n"
        "        var assembly = Assembly.GetCallingAssembly();\n"
        "        var fullResourcePath = GetFullResourcePath(resourcePath);\n"
        "        return assembly.GetManifestResourceStream(fullResourcePath)!;\n"
        "    }\n"
    )
    new = (
        "    public static Stream GetStream(string resourcePath)\n"
        "    {\n"
        "        var fullResourcePath = GetFullResourcePath(resourcePath);\n"
        "        var assembly = Assembly.GetExecutingAssembly();\n"
        "        var stream = assembly.GetManifestResourceStream(fullResourcePath);\n"
        "        if (stream != null)\n"
        "            return stream;\n"
        "\n"
        "        assembly = Assembly.GetCallingAssembly();\n"
        "        stream = assembly.GetManifestResourceStream(fullResourcePath);\n"
        "        if (stream != null)\n"
        "            return stream;\n"
        "\n"
        "        var fallbackPath = Path.Combine(AppContext.BaseDirectory, resourcePath);\n"
        "        if (File.Exists(fallbackPath))\n"
        "            return File.OpenRead(fallbackPath);\n"
        "\n"
        "        var lastDot = resourcePath.LastIndexOf('.');\n"
        "        if (lastDot > 0)\n"
        "        {\n"
        "            var pathPart = resourcePath.Substring(0, lastDot).Replace('.', Path.DirectorySeparatorChar);\n"
        "            var extPart = resourcePath.Substring(lastDot + 1);\n"
        '            var dottedPath = $"{pathPart}.{extPart}";\n'
        "            var dottedFallback = Path.Combine(AppContext.BaseDirectory, dottedPath);\n"
        "            if (File.Exists(dottedFallback))\n"
        "                return File.OpenRead(dottedFallback);\n"
        "\n"
        '            var webDavFallback = Path.Combine(AppContext.BaseDirectory, "WebDav", dottedPath);\n'
        "            if (File.Exists(webDavFallback))\n"
        "                return File.OpenRead(webDavFallback);\n"
        "        }\n"
        "\n"
        '        throw new FileNotFoundException($"Embedded resource not found: {fullResourcePath}");\n'
        "    }\n"
    )

    if old not in contents:
        return (
            False,
            "EmbeddedResourceUtil.cs signature did not match expected template.",
        )

    contents = contents.replace(old, new)
    try:
        with open(util_path, "w") as f:
            f.write(contents)
    except OSError as e:
        return False, f"Failed to write {util_path}: {e}"

    return True, None


def _patch_nzbdav_namespace_imports(backend_project_path):
    backend_dir = os.path.dirname(backend_project_path)
    replacements = [
        os.path.join(backend_dir, "Extensions", "NzbDocumentExtensions.cs"),
        os.path.join(backend_dir, "Extensions", "NzbFileExtensions.cs"),
    ]

    for file_path in replacements:
        if not os.path.isfile(file_path):
            continue
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                contents = f.read()
        except OSError as e:
            return False, f"Failed to read {file_path}: {e}"

        if "using Usenet.Nzb;" not in contents:
            continue

        contents = contents.replace("using Usenet.Nzb;", "using NzbWebDAV.Models.Nzb;")
        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(contents)
        except OSError as e:
            return False, f"Failed to write {file_path}: {e}"

    return True, None


def _patch_nzbdav_main_api_compat(backend_project_path):
    backend_dir = os.path.dirname(backend_project_path)
    doc_ext_path = os.path.join(backend_dir, "Extensions", "NzbDocumentExtensions.cs")
    file_ext_path = os.path.join(backend_dir, "Extensions", "NzbFileExtensions.cs")
    blacklist_path = os.path.join(
        backend_dir, "Queue", "PostProcessors", "BlacklistedExtensionPostProcessor.cs"
    )

    if os.path.isfile(doc_ext_path):
        doc_ext_contents = """using NzbWebDAV.Models.Nzb;

namespace NzbWebDAV.Extensions;

public static class NzbDocumentExtensions
{
    public static string? GetMetadataName(this NzbDocument nzbDocument)
    {
        return nzbDocument.Metadata.TryGetValue("name", out var name)
            ? name
            : null;
    }

    public static string GetShortCode(this NzbDocument nzbDocument)
    {
        return nzbDocument.GetHashCode().ToString("x8");
    }
}
"""
        try:
            with open(doc_ext_path, "w", encoding="utf-8") as f:
                f.write(doc_ext_contents)
        except OSError as e:
            return False, f"Failed to write {doc_ext_path}: {e}"

    if os.path.isfile(file_ext_path):
        file_ext_contents = """using System.Text.RegularExpressions;
using NzbWebDAV.Models.Nzb;

namespace NzbWebDAV.Extensions;

public static class NzbFileExtensions
{
    public static string[] GetSegmentIds(this NzbFile file)
    {
        return file.Segments
            .Select(x => x.MessageId)
            .ToArray();
    }

    public static string[] GetOrderedSegmentIds(this NzbFile file)
    {
        // NzbSegment no longer exposes an explicit sequence number.
        return file.Segments
            .Select(x => x.MessageId)
            .ToArray();
    }

    public static long GetTotalYencodedSize(this NzbFile file)
    {
        return file.Segments
            .Select(x => x.Bytes)
            .Sum();
    }

    public static string GetSubjectFileName(this NzbFile file)
    {
        return GetFirstValidNonEmptyFilename(
            () => TryParseSubjectFilename1(file),
            () => TryParseSubjectFilename2(file)
        );
    }

    private static string TryParseSubjectFilename1(this NzbFile file)
    {
        // The most common format is when filename appears in double quotes
        // example: `[1/8] - "file.mkv" yEnc 12345 (1/54321)`
        var match = Regex.Match(file.Subject, "\\\"(.*)\\\"");
        return match.Success ? match.Groups[1].Value : "";
    }

    private static string TryParseSubjectFilename2(this NzbFile file)
    {
        // Otherwise, use sabnzbd's regex
        // https://github.com/sabnzbd/sabnzbd/blob/b6b0d10367fd4960bad73edd1d3812cafa7fc002/sabnzbd/nzbstuff.py#L106
        var match = Regex.Match(file.Subject,
            @"\\b([\\w\\-+()' .,]+(?:\\[[\\w\\-\\/+()' .,]*][\\w\\-+()' .,]*)*\\.[A-Za-z0-9]{2,4})\\b");
        return match.Success ? match.Groups[1].Value : "";
    }

    private static string GetFirstValidNonEmptyFilename(params Func<string>[] funcs)
    {
        return funcs
            .Select(x => x.Invoke())
            .Where(x => x == Path.GetFileName(x))
            .FirstOrDefault(x => x != "") ?? "";
    }
}
"""
        try:
            with open(file_ext_path, "w", encoding="utf-8") as f:
                f.write(file_ext_contents)
        except OSError as e:
            return False, f"Failed to write {file_ext_path}: {e}"

    if os.path.isfile(blacklist_path):
        try:
            with open(blacklist_path, "r", encoding="utf-8", errors="ignore") as f:
                blacklist_contents = f.read()
        except OSError as e:
            return False, f"Failed to read {blacklist_path}: {e}"

        blacklist_contents = blacklist_contents.replace(
            "var blacklistedExtensions = configManager.GetBlacklistedExtensions();",
            """var blacklistedExtensions = configManager.GetBlocklistedFiles()
            .Select(x => x.Trim().ToLower())
            .Select(x => x.StartsWith("*.") ? x[1..] : x)
            .Where(x => x.StartsWith("."))
            .ToHashSet();""",
        )
        try:
            with open(blacklist_path, "w", encoding="utf-8") as f:
                f.write(blacklist_contents)
        except OSError as e:
            return False, f"Failed to write {blacklist_path}: {e}"

    return True, None


def _nzbdav_resource_patch_needed(backend_project_path):
    util_path = os.path.join(
        os.path.dirname(backend_project_path), "Utils", "EmbeddedResourceUtil.cs"
    )
    if not os.path.isfile(util_path):
        return False

    try:
        with open(util_path, "r") as f:
            contents = f.read()
    except OSError:
        return False

    return (
        "AppContext.BaseDirectory" not in contents
        or "GetExecutingAssembly" not in contents
    )


def _nzbdav_uses_internal_nzb_models(backend_project_path):
    backend_dir = os.path.dirname(backend_project_path)
    model_dir = os.path.join(backend_dir, "Models", "Nzb")
    required_files = (
        "NzbDocument.cs",
        "NzbFile.cs",
        "NzbSegment.cs",
    )
    return all(os.path.isfile(os.path.join(model_dir, name)) for name in required_files)


def _nzbdav_namespace_patch_needed(backend_project_path):
    backend_dir = os.path.dirname(backend_project_path)
    candidates = [
        os.path.join(backend_dir, "Extensions", "NzbDocumentExtensions.cs"),
        os.path.join(backend_dir, "Extensions", "NzbFileExtensions.cs"),
    ]
    for file_path in candidates:
        if not os.path.isfile(file_path):
            continue
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                contents = f.read()
        except OSError:
            continue
        if "using Usenet.Nzb;" in contents:
            return True
    return False


def _nzbdav_main_api_patch_needed(backend_project_path):
    backend_dir = os.path.dirname(backend_project_path)
    checks = [
        (
            os.path.join(backend_dir, "Extensions", "NzbDocumentExtensions.cs"),
            ["MetaData"],
        ),
        (
            os.path.join(backend_dir, "Extensions", "NzbFileExtensions.cs"),
            ["MessageId.Value", ".Number", ".Size"],
        ),
        (
            os.path.join(
                backend_dir,
                "Queue",
                "PostProcessors",
                "BlacklistedExtensionPostProcessor.cs",
            ),
            ["GetBlacklistedExtensions("],
        ),
    ]
    for file_path, needles in checks:
        if not os.path.isfile(file_path):
            continue
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                contents = f.read()
        except OSError:
            continue
        if any(needle in contents for needle in needles):
            return True
    return False


def _write_nzbdav_start_script(config_dir, backend_command, frontend_dir, backend_port):
    script_name = (
        "nzbdav_start.sh"
        if os.path.basename(os.path.normpath(config_dir)).lower() == "nzbdav"
        else "infinidysk_start.sh"
    )
    script_path = os.path.join(config_dir, script_name)
    backend_cmd = " ".join(shlex.quote(part) for part in backend_command)
    script_lines = [
        "#!/bin/sh",
        "set -e",
        'BACKEND_PID=""',
        'FRONTEND_PID=""',
        f'BACKEND_PORT="${{BACKEND_PORT:-{backend_port}}}"',
        'BACKEND_URL="${BACKEND_URL:-http://127.0.0.1:$BACKEND_PORT}"',
        "export BACKEND_URL",
        "terminate() {",
        '  if [ -n "$BACKEND_PID" ]; then kill "$BACKEND_PID" 2>/dev/null || true; fi',
        '  if [ -n "$FRONTEND_PID" ]; then kill "$FRONTEND_PID" 2>/dev/null || true; fi',
        "  wait || true",
        "}",
        "trap terminate TERM INT",
    ]
    if frontend_dir:
        script_lines.extend(
            [
                f"cd {shlex.quote(frontend_dir)}",
                "node dist-node/server.js &",
                "FRONTEND_PID=$!",
            ]
        )
    script_lines.extend(
        [
            "set +e",
            f"{backend_cmd} --db-migration",
            "MIGRATION_EXIT_CODE=$?",
            "set -e",
            'if [ "$MIGRATION_EXIT_CODE" -ne 0 ]; then',
        ]
    )
    if frontend_dir:
        script_lines.extend(
            [
                '  kill "$FRONTEND_PID" 2>/dev/null || true',
                '  wait "$FRONTEND_PID" 2>/dev/null || true',
            ]
        )
    script_lines.extend(
        [
            '  exit "$MIGRATION_EXIT_CODE"',
            "fi",
            f"{backend_cmd} &",
            "BACKEND_PID=$!",
            "set +e",
            'wait "$BACKEND_PID"',
            "EXIT_CODE=$?",
            "set -e",
        ]
    )
    if frontend_dir:
        script_lines.extend(
            [
                'kill "$FRONTEND_PID" 2>/dev/null || true',
                'wait "$FRONTEND_PID" 2>/dev/null || true',
            ]
        )
    script_lines.append('exit "$EXIT_CODE"')

    with open(script_path, "w") as f:
        f.write("\n".join(script_lines) + "\n")
    os.chmod(script_path, 0o755)
    chown_single(script_path, user_id, group_id)
    return script_path


_NZBDAV_DISCOVERY_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".pnpm-store",
        ".venv",
        "__pycache__",
        "bin",
        "node_modules",
        "obj",
    }
)

_NZBDAV_TOP_LEVEL_RUNTIME_DIRS = frozenset(
    {
        ".cache",
        ".cursor",
        ".dotnet",
        ".dotnet-sdk",
        ".local",
        ".nuget",
        "app",
        "backups",
        "blobs",
        "data",
        "data-protection",
        "logs",
    }
)


def _walk_nzbdav_source_tree(config_dir):
    config_root = os.path.abspath(config_dir)
    for root, dirs, files in os.walk(config_root):
        excluded_dirs = _NZBDAV_DISCOVERY_EXCLUDED_DIRS
        if root == config_root:
            excluded_dirs = excluded_dirs | _NZBDAV_TOP_LEVEL_RUNTIME_DIRS
        dirs[:] = [d for d in dirs if d.lower() not in excluded_dirs]
        yield root, files


def _find_nzbdav_backend_project(config_dir, config):
    known_project = os.path.join(config_dir, "backend", "NzbWebDAV.csproj")
    if os.path.isfile(known_project):
        return known_project, None

    candidates = []
    for root, files in _walk_nzbdav_source_tree(config_dir):
        for file in files:
            if not file.endswith(".csproj"):
                continue
            path = os.path.join(root, file)
            relative_parts = Path(os.path.relpath(path, config_dir)).parts
            part_tokens = {
                token
                for part in relative_parts
                for token in re.split(r"[^a-z0-9]+", part.lower())
                if token
            }
            if part_tokens.intersection(
                {
                    "bench",
                    "benchmark",
                    "benchmarks",
                    "example",
                    "examples",
                    "lib",
                    "libs",
                    "sample",
                    "samples",
                    "test",
                    "tests",
                }
            ):
                continue
            candidates.append(path)

    if not candidates:
        return None, "No application .csproj files found for InfiniDysk backend."

    scored = []
    for path in candidates:
        lower = path.lower()
        score = 0
        if any(token in lower for token in ("api", "server", "backend", "web")):
            score += 2
        if "infinidysk" in lower or "nzbdav" in lower:
            score += 1
        scored.append((score, len(path), path))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][2], None


def _find_nzbdav_frontend_dir(config_dir, config):
    known_frontend = os.path.join(config_dir, "frontend")
    if os.path.isfile(os.path.join(known_frontend, "package.json")):
        return known_frontend

    candidates = []
    for root, files in _walk_nzbdav_source_tree(config_dir):
        if "package.json" in files:
            candidates.append(root)

    if not candidates:
        return None

    scored = []
    for path in candidates:
        lower = path.lower()
        score = 0
        if any(token in lower for token in ("frontend", "client", "web", "ui")):
            score += 2
        scored.append((score, len(path), path))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return scored[0][2]


def _find_nzbdav_frontend_build_dir(frontend_dir, config):
    for candidate in ("build/client", "dist", "build", "wwwroot"):
        path = os.path.join(frontend_dir, *candidate.split("/"))
        if os.path.exists(path):
            return path
    return None


def _nzbdav_build_command(backend_output_dir, dotnet_dir=None, *, prefer_native=False):
    if not os.path.isdir(backend_output_dir):
        return None, f"InfiniDysk output directory not found: {backend_output_dir}"

    binaries = []
    dlls = []
    preferred_dll = None
    runtimeconfig_dll = None
    for entry in os.listdir(backend_output_dir):
        path = os.path.join(backend_output_dir, entry)
        if not os.path.isfile(path):
            continue
        if entry.endswith(".dll"):
            dlls.append(path)
            base_name = os.path.splitext(entry)[0]
            if base_name.lower() == "nzbwebdav":
                preferred_dll = path
            runtimeconfig_path = os.path.join(
                backend_output_dir, f"{base_name}.runtimeconfig.json"
            )
            if runtimeconfig_dll is None and os.path.isfile(runtimeconfig_path):
                runtimeconfig_dll = path
        elif os.access(path, os.X_OK) and "." not in entry:
            binaries.append(path)

    dotnet_candidates = []
    if dotnet_dir:
        dotnet_candidates.extend(
            [
                os.path.join(dotnet_dir, ".dotnet-sdk", "dotnet"),
                os.path.join(dotnet_dir, ".dotnet", "dotnet"),
            ]
        )
    dotnet_candidates.extend(
        [
            os.path.join(
                os.path.dirname(backend_output_dir), "backend", ".dotnet-sdk", "dotnet"
            ),
            os.path.join(os.path.dirname(backend_output_dir), ".dotnet-sdk", "dotnet"),
            os.path.join(os.path.dirname(backend_output_dir), ".dotnet", "dotnet"),
        ]
    )
    local_dotnet_cmd = next(
        (candidate for candidate in dotnet_candidates if os.path.isfile(candidate)),
        None,
    )

    selected_dll = preferred_dll or runtimeconfig_dll or (dlls[0] if dlls else None)

    binaries.sort(
        key=lambda path: (
            os.path.basename(path).lower() != "nzbwebdav",
            os.path.basename(path).lower(),
        )
    )

    # Verified release archives ship a framework-dependent native apphost.
    # Prefer it even when a local SDK remains from an earlier source build.
    if prefer_native and binaries:
        return [binaries[0]], None

    # Source builds prefer the managed SDK plus application DLL so their
    # target framework does not bind to an older system runtime.
    if selected_dll and local_dotnet_cmd:
        return [local_dotnet_cmd, selected_dll], None
    if binaries:
        return [binaries[0]], None
    if selected_dll:
        return ["dotnet", selected_dll], None

    return None, "InfiniDysk publish output did not include an executable or DLL."


def build_decypharr_dev(process_handler, config):
    if not config:
        return False, "Configuration for Decypharr not found."
    config_dir = config.get("config_dir", "/decypharr")
    logger.info("Building Decypharr development environment...")
    try:
        success, error = setup_pnpm_environment(process_handler, config_dir)
        if not success:
            return False, f"Failed to set up pnpm environment: {error}"
        commit_sha, commit_error = _normalize_commit_sha(config.get("commit_sha"))
        if commit_error:
            return False, commit_error
        branch = (config.get("branch") or "").strip() or "beta"
        version = "3.0.0"  # Runtime semantic version for beta branch builds
        branch_sha = commit_sha
        if (
            not branch_sha
            and config.get("repo_owner")
            and config.get("repo_name")
            and branch
        ):
            branch_sha, sha_error = _fetch_github_branch_head_sha(
                config.get("repo_owner"),
                config.get("repo_name"),
                branch,
            )
            if sha_error:
                logger.debug("Decypharr branch SHA lookup failed: %s", sha_error)
        channel = (
            f"commit-{commit_sha[:12]}"
            if commit_sha
            else (f"{branch}-{branch_sha[:8]}" if branch_sha else branch)
        )
        command = [
            "go",
            "build",
            "-ldflags",
            f"-X github.com/sirrobot01/decypharr/pkg/version.Version={version} -X github.com/sirrobot01/decypharr/pkg/version.Channel={channel}",
            "-o",
            "decypharr",
            ".",
        ]
        go_env = os.environ.copy()
        go_env["GOMODCACHE"] = _prepare_shared_build_cache(
            shared_cache_path("go", platform.machine(), "modules")
        )
        go_env["GOCACHE"] = _prepare_shared_build_cache(
            shared_cache_path("go", platform.machine(), "build")
        )
        go_build_error = ""
        go_build_success = False
        for attempt in range(3):
            started, start_error = process_handler.start_process(
                "go_build", config_dir, command, env=go_env
            )
            if not started:
                go_build_error = (
                    (process_handler.stderr or "").strip()
                    or (process_handler.stdout or "").strip()
                    or str(start_error or "go build failed to start")
                )
                logger.warning(f"Decypharr build failed (attempt {attempt + 1}/3)")
                continue
            process_handler.wait("go_build")
            if process_handler.returncode == 0:
                go_build_success = True
                break
            go_build_error = (process_handler.stderr or "").strip() or (
                process_handler.stdout or ""
            ).strip()
            logger.warning(f"Decypharr build failed (attempt {attempt + 1}/3)")

        if not go_build_success:
            return (
                False,
                f"Failed to build Decypharr binary after 3 attempts: {go_build_error}",
            )

        version_path = os.path.join(config_dir, "version.txt")
        marker_path = os.path.join(config_dir, ".dumb_branch_build")
        branch_version = channel
        try:
            with open(version_path, "w") as handle:
                handle.write(branch_version)
            with open(marker_path, "w") as handle:
                handle.write(branch_version)
        except Exception as e:
            logger.debug("Failed to write Decypharr branch markers: %s", e)

        logger.info("Decypharr development environment built successfully.")
        return True, None
    except Exception as e:
        return False, f"Error during Decypharr development environment setup: {e}"


def dumb_frontend_setup():
    dumb_config = CONFIG_MANAGER.get("dumb")
    config = dumb_config.get("frontend")
    if not config:
        return False, "Configuration for DUMB Frontend not found."
    api_config = dumb_config.get("api_service", {})
    if not api_config:
        return False, "Configuration for API Service not found."
    frontend_host = config.get("host", "127.0.0.1")
    frontend_port = str(config.get("port", 3005))
    api_host = api_config.get("host", "127.0.0.1")
    api_port = str(api_config.get("port", 8000))
    api_url = f"http://{api_host}:{api_port}"
    traefik_config = CONFIG_MANAGER.get("traefik") or {}
    traefik_url = get_traefik_proxy_url(traefik_config)
    env_vars = {
        **config.get("env", {}),
        "HOST": frontend_host,
        "PORT": frontend_port,
        "DUMB_API_URL": api_url,
        # dmbdb accepts both names and gives DMB_TRAEFIK_URL precedence. Keep
        # them synchronized so an older persisted alias cannot retain a stale
        # port after DUMB reallocates Traefik's paired listeners.
        "DMB_TRAEFIK_URL": traefik_url,
        "DUMB_TRAEFIK_URL": traefik_url,
    }
    config["env"] = env_vars
    return True, None


def phalanx_setup(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("phalanx_db")
    if not config:
        return False, "Configuration for Phalanx not found."

    logger.info("Starting Phalanx setup...")

    try:
        if install_only and configure_only:
            return False, "Invalid Phalanx setup phase."
        phalanx_config_dir = config.get("config_dir")
        phalanx_data_dir = os.path.join(phalanx_config_dir, "data")
        if not configure_only:
            from utils.node_program_runtime import install_node_program

            install_node_program("phalanx_db", config, downloader=downloader)
        if not os.path.isfile(os.path.join(phalanx_config_dir, "package.json")):
            return False, "Phalanx DB is not installed; run its installation phase."

        if install_only:
            return True, None

        for subdir in ["db_data", "p2p-db-storage", "logs", "autobase_storage_v4"]:
            target_path = os.path.join(phalanx_data_dir, subdir)
            symlink_path = os.path.join(phalanx_config_dir, subdir)

            os.makedirs(target_path, exist_ok=True)

            if os.path.islink(symlink_path):
                if not os.path.exists(os.readlink(symlink_path)):
                    logger.warning(
                        f"Broken symlink detected at {symlink_path}. Recreating..."
                    )
                    os.remove(symlink_path)
                    os.symlink(target_path, symlink_path)
            elif os.path.exists(symlink_path):
                logger.warning(
                    f"Expected symlink at {symlink_path}, but found real file/dir. Skipping."
                )
            else:
                os.symlink(target_path, symlink_path)

        logs_dir = os.path.join(phalanx_data_dir, "logs")
        os.makedirs(logs_dir, exist_ok=True)

        autobase_storage_dir = os.path.join(
            phalanx_config_dir, "autobase_storage_v4", "db"
        )
        if not os.path.exists(autobase_storage_dir):
            logger.debug(
                f"Creating autobase storage directory at {autobase_storage_dir}"
            )
            os.makedirs(autobase_storage_dir, exist_ok=True)

        _chown_recursive_or_raise(
            phalanx_data_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

        port = str(config.get("port", 8888))
        debug = (
            "true" if config.get("log_level", "debug").lower() == "debug" else "false"
        )
        env_vars = {
            **config.get("env", {}),
            "PORT": port,
            "DEBUG": debug,
        }
        config["env"] = env_vars

        js_files = glob.glob(os.path.join(phalanx_config_dir, "phalanx_db_rest_v*.js"))

        def extract_version(path):
            match = re.search(r"v(\d+)", os.path.basename(path))
            return int(match.group(1)) if match else -1

        if js_files:
            js_files.sort(key=extract_version, reverse=True)
            latest_file = os.path.basename(js_files[0])
            config["command"] = ["node", latest_file]
            logger.debug(f"Resolved Phalanx command to: {config['command']}")
        else:
            logger.warning(
                "No versioned phalanx_db_rest_v*.js found. Leaving command as-is."
            )

        logger.info("Phalanx setup complete.")
        return True, None

    except Exception as e:
        return False, f"Error during Phalanx setup: {e}"


def _ensure_plex_config_ownership(config_dir, puid, pgid):
    application_support_dir = os.path.join(config_dir, "Plex Media Server")
    os.makedirs(config_dir, exist_ok=True)
    managed_owner = (puid, pgid)
    for writable_dir in (config_dir, application_support_dir):
        if not os.path.exists(writable_dir):
            continue
        stat_info = os.stat(writable_dir)
        if (stat_info.st_uid, stat_info.st_gid) == managed_owner:
            continue
        success, error = chown_recursive(writable_dir, *managed_owner)
        if not success:
            return False, error
    return True, None


def setup_plex(install_only: bool = False, configure_only: bool = False):
    config = CONFIG_MANAGER.get("plex")

    if not config or not config.get("enabled"):
        logger.info("Plex is disabled. Skipping setup.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid Plex setup phase."

    plex_media_server_dir = config.get(
        "plex_media_server_dir", "/usr/lib/plexmediaserver"
    )
    installer = PlexInstaller(runtime_dir=plex_media_server_dir)
    if configure_only:
        current_version = installer.installed_version()
        pinned_version = installer.normalize_version(config.get("pinned_version"))
        if not current_version or (
            pinned_version and current_version != pinned_version
        ):
            return (
                False,
                "Plex package is not verified for configuration; run its installation phase while stopped.",
            )
    success, error = installer.ensure_installed(allow_install=not configure_only)
    if not success:
        logger.error("Plex package preparation failed: %s", error)
        return False, error

    if install_only:
        return True, None

    config_dir = config["config_dir"]
    managed_owner = (CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
    success, error = _ensure_plex_config_ownership(config_dir, *managed_owner)
    if not success:
        return False, error
    if configure_only and not os.path.exists(plex_media_server_dir):
        return False, f"Plex not installed at {plex_media_server_dir}."
    pid_path = os.path.join(config_dir, "Plex Media Server", "plexmediaserver.pid")
    if os.path.exists(pid_path):
        try:
            os.remove(pid_path)
            logger.info("Removed stale Plex PID file at %s", pid_path)
        except Exception as e:
            logger.warning("Failed to remove Plex PID file at %s: %s", pid_path, e)
    dbrepair_cfg = config.get("dbrepair", {}) or {}
    dbrepair_dir = dbrepair_cfg.get("install_dir", "/data/dbrepair")
    ownership_ok, ownership_error = True, None
    try:
        os.makedirs(dbrepair_dir, exist_ok=True)
        dbrepair_stat = os.stat(dbrepair_dir)
        if (dbrepair_stat.st_uid, dbrepair_stat.st_gid) != (
            CONFIG_MANAGER.get("puid"),
            CONFIG_MANAGER.get("pgid"),
        ):
            ownership_ok, ownership_error = chown_recursive(
                dbrepair_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
            )
    except Exception as e:
        return False, f"Failed to prepare DBRepair dir {dbrepair_dir}: {e}"
    if not ownership_ok:
        return False, ownership_error or f"Failed to own DBRepair dir {dbrepair_dir}"
    logger.info("Setting up Plex Media Server environment...")
    env_vars = {
        "PLEX_MEDIA_SERVER_APPLICATION_SUPPORT_DIR": config["config_dir"],
        "PLEX_MEDIA_SERVER_HOME": "/usr/lib/plexmediaserver",
        "PLEX_MEDIA_SERVER_INFO_VENDOR": "Docker",
        "PLEX_MEDIA_SERVER_INFO_MODEL": "Linux",
        "PLEX_MEDIA_SERVER_INFO_PLATFORM": "Docker",
        "LD_LIBRARY_PATH": "/usr/lib/plexmediaserver",
        "TMPDIR": "/tmp",
    }
    config["env"] = env_vars
    plex_claim = config.get("plex_claim", "")
    preferences_path = config.get("config_file")
    if plex_claim and not os.path.exists(preferences_path):
        from utils.plex import perform_plex_claim

        success, error = perform_plex_claim(plex_claim, preferences_path, logger)
        if not success:
            return False, f"Failed to claim Plex server: {error}"
        ownership_ok, ownership_error = chown_recursive(config_dir, *managed_owner)
        if not ownership_ok:
            return False, ownership_error
    elif plex_claim and os.path.exists(preferences_path):
        with open(preferences_path) as f:
            if "plexOnlineToken" in f.read():
                logger.info(f"Plex server already claimed. Skipping PLEX_CLAIM.")
            else:
                from utils.plex import perform_plex_claim

                logger.debug("Claiming Plex server with provided PLEX_CLAIM token...")
                success, error = perform_plex_claim(
                    plex_claim, preferences_path, logger
                )
                if not success:
                    return False, f"Failed to claim Plex server: {error}"
                config_stat = os.stat(config_dir)
                if (config_stat.st_uid, config_stat.st_gid) != managed_owner:
                    ownership_ok, ownership_error = chown_recursive(
                        config_dir, *managed_owner
                    )
                    if not ownership_ok:
                        return False, ownership_error
    dbrepair_cfg = config.get("dbrepair", {}) or {}
    if dbrepair_cfg.get("enabled") and dbrepair_cfg.get("run_before_start"):
        from utils.plex_dbrepair import run_dbrepair_once

        if not run_dbrepair_once(run_before_start=True):
            logger.warning("DBRepair pre-start run skipped or failed.")
    command = ["/usr/lib/plexmediaserver/Plex Media Server"]
    config["command"] = command
    return True, None


def _configure_tautulli_plex(config_file):
    plex_config = CONFIG_MANAGER.get("plex", {})
    if not plex_config.get("enabled"):
        return False, None
    logger.info("Configuring Tautulli with Plex settings...")
    plex_address = CONFIG_MANAGER.get("dumb", {}).get("plex_address") or ""
    plex_token = CONFIG_MANAGER.get("dumb", {}).get("plex_token") or ""
    plex_identifier = ""
    plex_port = str(plex_config.get("port", 32400))
    plex_name = plex_config.get("friendly_name") or plex_config.get(
        "process_name", "Plex Media Server"
    )
    plex_prefs_path = plex_config.get(
        "config_file", "/plex/Plex Media Server/Preferences.xml"
    )
    if os.path.exists(plex_prefs_path):
        try:
            tree = ET.parse(plex_prefs_path)
            root = tree.getroot()
            plex_identifier = (
                root.attrib.get("MachineIdentifier")
                or root.attrib.get("ProcessedMachineIdentifier")
                or ""
            )
            if not plex_token:
                plex_token = root.attrib.get("PlexOnlineToken") or plex_token
        except Exception as e:
            logger.warning("Failed to read Plex preferences for Tautulli: %s", e)

    if plex_address:
        parsed = urllib.parse.urlparse(plex_address)
        plex_scheme = parsed.scheme or "http"
        plex_host = parsed.hostname or parsed.path or "127.0.0.1"
        plex_port = str(parsed.port or plex_port)
        plex_url = f"{plex_scheme}://{plex_host}:{plex_port}"
    else:
        plex_host = "127.0.0.1"
        plex_url = f"http://{plex_host}:{plex_port}"

    if not os.path.exists(config_file):
        return False, None

    desired = {
        "pms_token": plex_token,
        "pms_url": plex_url,
        "pms_url_manual": "1" if plex_url else "",
        "pms_name": plex_name,
        "pms_ip": plex_host,
        "pms_port": plex_port,
        "pms_identifier": plex_identifier,
    }

    lines = read_config(config_file).decode("utf-8").splitlines(keepends=True)

    pms_start = None
    pms_end = None
    section_re = re.compile(r"^\s*\[[^\]]+\]\s*$")
    for idx, line in enumerate(lines):
        if line.strip().lower() == "[pms]":
            pms_start = idx
            continue
        if pms_start is not None and idx > pms_start and section_re.match(line):
            pms_end = idx
            break

    if pms_start is None:
        pms_start = len(lines)
        pms_end = len(lines)
        lines.append("\n" if lines and not lines[-1].endswith("\n") else "")
        lines.append("[PMS]\n")
        pms_start = len(lines) - 1
        pms_end = len(lines)

    if pms_end is None:
        pms_end = len(lines)

    key_line_index = {}
    for idx in range(pms_start + 1, pms_end):
        line = lines[idx]
        if "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key:
            key_line_index[key] = idx

    changed = False
    insert_lines = []

    def _is_blank(value: str) -> bool:
        stripped = value.strip()
        return stripped == "" or stripped in ('""', "''")

    for key, value in desired.items():
        if not value:
            continue
        if key in key_line_index:
            idx = key_line_index[key]
            current = lines[idx].split("=", 1)[1].strip()
            if _is_blank(current):
                lines[idx] = f"{key} = {value}\n"
                changed = True
        else:
            insert_lines.append(f"{key} = {value}\n")
            changed = True

    if insert_lines:
        lines[pms_end:pms_end] = insert_lines

    if not changed:
        logger.info("Tautulli Plex settings are already up to date.")
        return False, None

    write_config(config_file, "".join(lines))
    logger.info("Tautulli Plex settings updated.")
    return True, None


def setup_tautulli(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("tautulli")

    if not config or not config.get("enabled"):
        logger.info("Tautulli is disabled. Skipping setup.")
        return True, None

    config_dir = config.get("config_dir", "/tautulli")
    config_file = config.get("config_file", "/tautulli/data/config.ini")
    data_dir = os.path.dirname(config_file)
    log_file = config.get("log_file", "/tautulli/data/logs/tautulli.log")
    log_dir = os.path.dirname(log_file)
    tautulli_py_path = os.path.join(config_dir, "Tautulli.py")

    for path in [config_dir, data_dir, log_dir]:
        os.makedirs(path, exist_ok=True)
        _chown_recursive_if_needed(
            path, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

    if install_only and configure_only:
        return False, "Invalid Tautulli setup phase."

    needs_download = not os.path.isfile(tautulli_py_path)
    if needs_download and configure_only:
        return False, f"Tautulli not installed at {tautulli_py_path}."

    if needs_download:
        logger.warning("Tautulli not found at %s. Downloading...", tautulli_py_path)
        release_version, error = _program_repair_release(config, config_dir, "tautulli")
        if error:
            return False, error
        exclude_dirs = _update_persistent_excludes(
            config, config_dir, service_key="tautulli"
        )
        if config.get("clear_on_update"):
            success, error = clear_directory(config_dir, exclude_dirs)
            if not success:
                return False, f"Failed to clear directory: {error}"

        if config.get("branch_enabled"):
            branch = config.get("branch", "master")
            branch_url, zip_folder_name = downloader.get_branch(
                config.get("repo_owner"),
                config.get("repo_name"),
                branch,
            )
            if not branch_url:
                return False, f"Failed to fetch branch {branch}"
            success, error = downloader.download_and_extract(
                branch_url,
                config_dir,
                zip_folder_name=zip_folder_name,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Tautulli branch: {error}"
        else:
            version_to_write = release_version
            if release_version.lower() == "latest":
                latest_version, latest_error = downloader.get_latest_release(
                    config.get("repo_owner"),
                    config.get("repo_name"),
                    nightly=False,
                )
                if latest_version:
                    version_to_write = latest_version
                else:
                    logger.warning(
                        "Failed to resolve latest Tautulli version: %s", latest_error
                    )
            success, error = downloader.download_release_version(
                process_name=config.get("process_name"),
                key="tautulli",
                repo_owner=config.get("repo_owner"),
                repo_name=config.get("repo_name"),
                release_version=version_to_write,
                target_dir=config_dir,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Tautulli release: {error}"
            versions.version_write(
                config.get("process_name"),
                key="tautulli",
                version_path=os.path.join(config_dir, "version.txt"),
                version=version_to_write,
            )

    if config.get("platforms") and not configure_only:
        venv_path = os.path.join(config_dir, "venv")
        if not os.path.isdir(venv_path):
            success, error = setup_environment(
                process_handler,
                "tautulli",
                config.get("platforms"),
                config_dir,
            )
            if not success:
                return False, f"Failed to set up environment for Tautulli: {error}"

    if install_only:
        return True, None
    # updated, error = _configure_tautulli_plex(config_file)
    # if error:
    #    return False, error
    # if updated:
    #    logger.info("Configured Tautulli Plex settings from Plex config.")

    command = config.get("command", [])
    port = str(config.get("port", 8181))
    if isinstance(command, list):
        for i, arg in enumerate(command):
            if arg in ("-p", "--port") and i + 1 < len(command):
                if command[i + 1] != "{port}":
                    command[i + 1] = "{port}"
                break
        command = [
            arg.replace("{port}", port) if "{port}" in arg else arg for arg in command
        ]
        config["command"] = command

    logger.info("Tautulli setup complete.")
    return True, None


def setup_seerr(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("seerr", {})
    if not config:
        return False, "Seerr configuration not found."

    instances = config.get("instances", {})
    if not instances:
        logger.info("No Seerr instances configured.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid Seerr setup phase."

    for instance_name, instance in instances.items():
        if not instance.get("enabled", False):
            logger.debug("Skipping disabled Seerr instance: %s", instance_name)
            continue

        instance_config_dir = (
            instance.get("config_dir") or f"/seerr/{instance_name.lower()}"
        )
        instance["config_dir"] = instance_config_dir
        path_changed = False

        def _rewrite_seerr_path(value):
            if isinstance(value, str) and value.startswith("/seerr/default"):
                return value.replace("/seerr/default", instance_config_dir, 1)
            return value

        exclude_dirs = instance.get("exclude_dirs", [])
        if exclude_dirs:
            rewritten = []
            for path in exclude_dirs:
                rewritten.append(_rewrite_seerr_path(path))
            if rewritten != exclude_dirs:
                instance["exclude_dirs"] = rewritten
                path_changed = True

        config_file = instance.get("config_file")
        new_config_file = _rewrite_seerr_path(config_file)
        if new_config_file != config_file:
            instance["config_file"] = new_config_file
            path_changed = True

        log_file = instance.get("log_file")
        new_log_file = _rewrite_seerr_path(log_file)
        if new_log_file != log_file:
            instance["log_file"] = new_log_file
            path_changed = True
        instance_env = instance.get("env", {}) or {}
        env_changed = False
        new_port = str(instance.get("port", 5055))
        if instance_env.get("PORT") != new_port:
            instance_env["PORT"] = new_port
            env_changed = True
        if "NODE_ENV" not in instance_env:
            instance_env["NODE_ENV"] = "production"
            env_changed = True
        instance["env"] = instance_env
        seerr_database = service_postgres_database_name(
            "seerr", instance_name, instance
        )
        if apply_service_postgres_config(
            "seerr",
            instance,
            CONFIG_MANAGER.get("postgres", {}) or {},
            seerr_database,
            enabled=service_postgres_enabled(instance),
        ):
            env_changed = True
        entry_path = os.path.join(instance_config_dir, "dist", "index.js")
        repo_marker = os.path.join(instance_config_dir, "package.json")
        if not install_only and (env_changed or path_changed):
            CONFIG_MANAGER.save_config(instance.get("process_name"))

        os.makedirs(instance_config_dir, exist_ok=True)
        _chown_recursive_if_needed(
            instance_config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        real_config_dir = os.path.realpath(instance_config_dir)
        if real_config_dir != instance_config_dir:
            _chown_recursive_if_needed(
                real_config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
            )

        needs_download = not os.path.isfile(repo_marker)
        if needs_download and configure_only:
            return False, f"Seerr instance {instance_name} not installed."
        if needs_download:
            logger.warning(
                "Seerr instance %s not found at %s. Downloading...",
                instance_name,
                repo_marker,
            )
            release_version, error = _program_repair_release(
                instance, instance_config_dir, "seerr", instance_name
            )
            if error:
                return False, error
            exclude_dirs = _update_persistent_excludes(instance, instance_config_dir)
            if instance.get("clear_on_update"):
                success, error = clear_directory(instance_config_dir, exclude_dirs)
                if not success:
                    return False, f"Failed to clear directory: {error}"

            if instance.get("branch_enabled"):
                branch = instance.get("branch", "main")
                branch_url, zip_folder_name = downloader.get_branch(
                    instance.get("repo_owner"),
                    instance.get("repo_name"),
                    branch,
                )
                if not branch_url:
                    return False, f"Failed to fetch branch {branch}"
                success, error = downloader.download_and_extract(
                    branch_url,
                    instance_config_dir,
                    zip_folder_name=zip_folder_name,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download Seerr branch: {error}"
            else:
                version_to_write = release_version
                if release_version.lower() == "latest":
                    latest_version, latest_error = downloader.get_latest_release(
                        instance.get("repo_owner"),
                        instance.get("repo_name"),
                        nightly=False,
                    )
                    if latest_version:
                        version_to_write = latest_version
                    else:
                        logger.warning(
                            "Failed to resolve latest Seerr version: %s", latest_error
                        )
                success, error = downloader.download_release_version(
                    process_name=instance.get("process_name"),
                    key="seerr",
                    repo_owner=instance.get("repo_owner"),
                    repo_name=instance.get("repo_name"),
                    release_version=version_to_write,
                    target_dir=instance_config_dir,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download Seerr release: {error}"
                versions.version_write(
                    instance.get("process_name"),
                    key="seerr",
                    version_path=os.path.join(instance_config_dir, "version.txt"),
                    version=version_to_write,
                )

            _chown_recursive_if_needed(
                instance_config_dir,
                CONFIG_MANAGER.get("puid"),
                CONFIG_MANAGER.get("pgid"),
            )

        if instance.get("platforms") and not configure_only:
            node_modules_path = os.path.join(instance_config_dir, "node_modules")
            if (
                needs_download
                or not os.path.isdir(node_modules_path)
                or not os.path.isfile(entry_path)
            ):
                success, error = setup_environment(
                    process_handler,
                    "seerr",
                    instance.get("platforms"),
                    instance_config_dir,
                )
                if not success:
                    return (
                        False,
                        f"Failed to set up environment for Seerr instance {instance_name}: {error}",
                    )
        next_dir = os.path.join(real_config_dir, ".next")
        if os.path.isdir(next_dir):
            _chown_recursive_if_needed(
                next_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
            )

        if install_only:
            continue
        # Seerr creates its own document. Never seed one or change unrelated
        # custom paths. Reconcile only the configured, managed instance file.
        settings = Path(instance_config_dir) / "config" / "settings.json"
        if new_config_file and settings == Path(new_config_file):
            restrict_config(
                settings, owner=(CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
            )

    logger.info("Seerr setup complete.")
    return True, None


def _ensure_traefik_enabled(process_handler=None) -> bool:
    traefik_config = CONFIG_MANAGER.get("traefik") or {}
    process_name = traefik_config.get("process_name", "Traefik")
    if traefik_config.get("enabled"):
        return False
    traefik_config["enabled"] = True
    CONFIG_MANAGER.config["traefik"] = traefik_config
    CONFIG_MANAGER.save_config(process_name)
    return True


def _ensure_postgres_enabled() -> bool:
    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    process_name = postgres_config.get("process_name", "PostgreSQL")
    if postgres_config.get("enabled"):
        return False
    postgres_config["enabled"] = True
    CONFIG_MANAGER.config["postgres"] = postgres_config
    CONFIG_MANAGER.save_config(process_name)
    return True


def _ensure_postgres_database_config(database_name: str) -> bool:
    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    databases = postgres_config.setdefault("databases", [])
    if any(db.get("name") == database_name for db in databases if isinstance(db, dict)):
        return False
    databases.append({"name": database_name, "enabled": True})
    CONFIG_MANAGER.config["postgres"] = postgres_config
    CONFIG_MANAGER.save_config(postgres_config.get("process_name", "PostgreSQL"))
    return True


def ensure_managed_postgres_database(database_name: str) -> bool:
    """Register a DUMB-managed database for setup/start orchestration."""
    return _ensure_postgres_database_config(database_name)


def _initialize_postgres_databases_if_running() -> tuple[bool, str | None]:
    """Apply newly registered databases without restarting a live PostgreSQL."""
    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    host = postgres_config.get("host", "127.0.0.1")
    port = int(postgres_config.get("port", 5432) or 5432)
    user = postgres_config.get("user", "DUMB")
    try:
        readiness = subprocess.run(
            [
                "pg_isready",
                "-U",
                str(user),
                "-d",
                "postgres",
                "-h",
                str(host),
                "-p",
                str(port),
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug(
            "Unable to probe PostgreSQL before database reconciliation: %s", exc
        )
        return True, None

    if readiness.returncode != 0:
        logger.debug(
            "PostgreSQL is not accepting connections; registered databases will be "
            "created when PostgreSQL starts."
        )
        return True, None

    return postgres.initialize_postgres_databases(
        host,
        port,
        user,
        postgres_config.get("password", "postgres"),
        postgres_config.get("databases", []),
    )


def _postgres_database_url(database_name: str) -> str:
    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    host = postgres_config.get("host", "127.0.0.1")
    port = postgres_config.get("port", 5432)
    user = _sanitize_credential(str(postgres_config.get("user", "DUMB")))
    password = _sanitize_credential(str(postgres_config.get("password", "postgres")))
    encoded_user = urllib.parse.quote(user, safe="")
    encoded_password = urllib.parse.quote(password, safe="")
    return (
        f"postgresql://{encoded_user}:{encoded_password}@{host}:{port}/{database_name}"
    )


def _patch_traefik_proxy_admin_for_dumb(config_dir: str) -> bool:
    """Patch known TPA release issues until the bundled release includes them."""
    patched = False

    instrumentation_path = os.path.join(config_dir, "src", "instrumentation.ts")
    try:
        with open(instrumentation_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    if content:
        updated = content
        updated = updated.replace(
            'import { dbCredentials, migrationsFolder } from "../drizzle.config";\nimport postgres from "postgres";',
            'import { dbCredentials, migrationsFolder as configuredMigrationsFolder } from "../drizzle.config";\n'
            'import postgres from "postgres";',
        )
        marker = "const LATEST_MIGRATION_CREATED_AT = 1779414000000;\n\n"
        helper = (
            "const LATEST_MIGRATION_CREATED_AT = 1779414000000;\n\n"
            "function isBuildPhase() {\n"
            "  return (\n"
            '    process.env.NEXT_PHASE === "phase-production-build" ||\n'
            '    process.env.npm_lifecycle_event === "build"\n'
            "  );\n"
            "}\n\n"
            "function resolveMigrationsFolder() {\n"
            "  // Keep Node-only modules behind runtime require calls so Next/Turbopack does\n"
            "  // not try to bundle this helper for the Edge instrumentation path.\n"
            "  // eslint-disable-next-line @typescript-eslint/no-require-imports\n"
            '  const fs = require("fs") as typeof import("fs");\n'
            "  // eslint-disable-next-line @typescript-eslint/no-require-imports\n"
            '  const path = require("path") as typeof import("path");\n\n'
            '  const configured = configuredMigrationsFolder || "./drizzle/migrations";\n'
            '  const workingDirectory = process.env.PWD || ".";\n'
            "  const candidates = [\n"
            "    path.isAbsolute(configured) ? configured : path.resolve(workingDirectory, configured),\n"
            '    path.resolve(workingDirectory, "drizzle/migrations"),\n'
            '    path.resolve(workingDirectory, ".next/standalone/drizzle/migrations"),\n'
            '    path.resolve(workingDirectory, "../drizzle/migrations"),\n'
            '    path.join(__dirname, "../drizzle/migrations"),\n'
            '    path.join(__dirname, "../../drizzle/migrations"),\n'
            '    path.join(__dirname, "../../../drizzle/migrations"),\n'
            "  ];\n\n"
            "  const found = candidates.find((candidate) =>\n"
            '    fs.existsSync(path.join(candidate, "meta", "_journal.json")),\n'
            "  );\n\n"
            "  return found ?? candidates[0];\n"
            "}\n\n"
        )
        if "function resolveMigrationsFolder()" not in updated:
            updated = updated.replace(marker, helper)
        updated = updated.replace(
            "await migrate(db, { migrationsFolder: migrationsFolder });",
            "await migrate(db, { migrationsFolder: resolveMigrationsFolder() });",
        )
        updated = updated.replace(
            '  if (process.env.NEXT_RUNTIME !== "nodejs") {\n'
            "    return;\n"
            "  }\n"
            '  process.env["BUILD_ID"] = getBuildId();',
            '  if (process.env.NEXT_RUNTIME !== "nodejs") {\n'
            "    return;\n"
            "  }\n"
            "  if (isBuildPhase()) {\n"
            "    return;\n"
            "  }\n"
            '  process.env["BUILD_ID"] = getBuildId();',
        )
        if updated != content:
            with open(instrumentation_path, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info("Applied Traefik Proxy Admin DUMB startup compatibility patch.")
            patched = True

    startup_path = os.path.join(config_dir, "src", "lib", "startup.ts")
    try:
        with open(startup_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    if content:
        updated = content
        if "function isBuildPhase()" not in updated:
            updated = updated.replace(
                "let isInitialized = false;\n",
                "let isInitialized = false;\n\n"
                "function isBuildPhase() {\n"
                "  return (\n"
                '    process.env.NEXT_PHASE === "phase-production-build" ||\n'
                '    process.env.npm_lifecycle_event === "build"\n'
                "  );\n"
                "}\n",
            )
        updated = updated.replace(
            'if (typeof window === "undefined") { // Server-side only\n  initializeServices();\n}',
            'if (typeof window === "undefined" && !isBuildPhase()) { // Server-side runtime only\n  initializeServices();\n}',
        )
        if updated != content:
            with open(startup_path, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info("Applied Traefik Proxy Admin build-time scheduler guard patch.")
            patched = True

    route_path = os.path.join(
        config_dir, "src", "app", "api", "traefik", "config", "route.ts"
    )
    try:
        with open(route_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    if (
        content
        and 'const traefikConfig = "http" in config ? config : { http: config };'
        not in content
    ):
        updated = content.replace(
            "    const config = await generateTraefikConfig();\n    return NextResponse.json(config);",
            "    const config = await generateTraefikConfig();\n"
            '    const traefikConfig = "http" in config ? config : { http: config };\n'
            "    return NextResponse.json(traefikConfig);",
        )
        if updated != content:
            with open(route_path, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info(
                "Applied Traefik Proxy Admin provider response compatibility patch."
            )
            patched = True

    admin_auth_path = os.path.join(config_dir, "src", "lib", "admin-auth.ts")
    try:
        with open(admin_auth_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    if content and "function adminCookieSecure()" not in content:
        updated = content.replace(
            "export function adminCookieOptions(maxAgeSeconds?: number) {\n"
            "  return {\n"
            "    httpOnly: true,\n"
            '    secure: process.env.NODE_ENV === "production",',
            "function adminCookieSecure() {\n"
            "  const override = process.env.ADMIN_COOKIE_SECURE?.trim().toLowerCase();\n"
            '  if (override === "true") return true;\n'
            '  if (override === "false") return false;\n'
            '  return process.env.NODE_ENV === "production";\n'
            "}\n\n"
            "export function adminCookieOptions(maxAgeSeconds?: number) {\n"
            "  return {\n"
            "    httpOnly: true,\n"
            "    secure: adminCookieSecure(),",
        )
        if updated != content:
            with open(admin_auth_path, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info(
                "Applied Traefik Proxy Admin admin cookie secure compatibility patch."
            )
            patched = True

    next_config_path = os.path.join(config_dir, "next.config.ts")
    try:
        with open(next_config_path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except OSError:
        content = ""

    if content and "./drizzle/migrations/**/*" not in content:
        updated = content.replace(
            '"/*": ["./docs/**/*"],',
            '"/*": ["./docs/**/*", "./drizzle/migrations/**/*"],',
        )
        if updated != content:
            with open(next_config_path, "w", encoding="utf-8") as handle:
                handle.write(updated)
            logger.info(
                "Included Traefik Proxy Admin migrations in standalone tracing."
            )
            patched = True

    return patched


def _read_traefik_proxy_admin_package_version(config_dir: str):
    package_path = os.path.join(config_dir, "package.json")
    try:
        with open(package_path, "r", encoding="utf-8") as handle:
            package_data = json.load(handle)
        package_version = str((package_data or {}).get("version") or "").strip()
        if not package_version:
            return None
        return (
            package_version
            if package_version.startswith("v")
            else f"v{package_version}"
        )
    except Exception as e:
        logger.debug("Failed to read Traefik Proxy Admin package version: %s", e)
        return None


def _resolve_traefik_proxy_admin_version_marker(config: dict, config_dir: str):
    commit_sha, _ = _normalize_commit_sha(config.get("commit_sha"))
    if commit_sha:
        return f"commit-{commit_sha[:12]}"
    if config.get("branch_enabled"):
        branch = (config.get("branch") or "main").strip() or "main"
        branch_sha, branch_error = _fetch_github_branch_head_sha(
            config.get("repo_owner"), config.get("repo_name"), branch
        )
        if branch_sha:
            return f"{branch}-{branch_sha[:8]}"
        if branch_error:
            logger.debug(
                "Failed to resolve Traefik Proxy Admin branch SHA for version marker: %s",
                branch_error,
            )
        return f"branch:{branch}"

    release_version = str(config.get("release_version") or "latest").strip() or "latest"
    if release_version.lower() != "latest":
        return release_version

    latest_version, latest_error = downloader.get_latest_release(
        config.get("repo_owner"), config.get("repo_name"), nightly=False
    )
    if latest_version:
        return latest_version
    if latest_error:
        logger.debug(
            "Failed to resolve latest Traefik Proxy Admin version for marker: %s",
            latest_error,
        )
    return _read_traefik_proxy_admin_package_version(config_dir) or release_version


def _sync_traefik_proxy_admin_standalone_assets(config_dir: str) -> bool:
    from utils.tpa_assets import sync_assets

    return sync_assets(
        config_dir,
        CONFIG_MANAGER.get("puid"),
        CONFIG_MANAGER.get("pgid"),
        CONFIG_MANAGER.get("data_root") or "/data",
        _chown_recursive_or_raise,
    )


def setup_traefik_proxy_admin(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("traefik_proxy_admin")
    if not config:
        return False, "Traefik Proxy Admin configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled Traefik Proxy Admin service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid Traefik Proxy Admin setup phase."

    config_dir = config.get("config_dir") or "/traefik-proxy-admin"
    config["config_dir"] = config_dir
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs("/log", exist_ok=True)

    changed = False
    if _ensure_traefik_enabled(process_handler):
        changed = True
    if _ensure_postgres_enabled():
        changed = True
    if _ensure_postgres_database_config("traefik_proxy_admin"):
        changed = True
    success, error = _initialize_postgres_databases_if_running()
    if not success:
        return False, error

    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    postgres_host = postgres_config.get("host", "127.0.0.1")
    postgres_port = int(postgres_config.get("port", 5432) or 5432)
    expected_wait_for_tcp = [
        {
            "name": "PostgreSQL",
            "host": postgres_host,
            "port": postgres_port,
            "timeout": 2,
        }
    ]
    if config.get("wait_for_tcp") != expected_wait_for_tcp:
        config["wait_for_tcp"] = expected_wait_for_tcp
        changed = True

    port_value = str(config.get("port", 3004))
    traefik_cfg = CONFIG_MANAGER.get("traefik") or {}
    entrypoints = traefik_cfg.get("entrypoints") or {}
    web_address = entrypoints.get("web", {}).get("address", ":18080")
    match = re.search(r":(\d+)$", str(web_address).strip())
    web_port = int(match.group(1)) if match else 18080

    env = config.get("env", {}) or {}
    pnpm_runtime_root = os.path.join(
        "/config", ".pnpm-store", "traefik-proxy-admin-runtime"
    )
    pnpm_home = os.path.join(pnpm_runtime_root, "pnpm-home")
    pnpm_store = os.path.join(pnpm_runtime_root, "store")
    pnpm_cache = os.path.join(pnpm_runtime_root, "npm-cache")
    xdg_data_home = os.path.join(pnpm_runtime_root, "xdg-data")
    xdg_cache_home = os.path.join(pnpm_runtime_root, "xdg-cache")
    for runtime_dir in (
        pnpm_home,
        pnpm_store,
        pnpm_cache,
        xdg_data_home,
        xdg_cache_home,
    ):
        os.makedirs(runtime_dir, exist_ok=True)
        _chown_recursive_if_needed(
            runtime_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
    npmrc_path = os.path.join(config_dir, ".npmrc")
    pnpm_children, pnpm_network = pnpm_concurrency()
    logger.info(
        "Using pnpm concurrency child=%s network=%s for Traefik Proxy Admin.",
        pnpm_children,
        pnpm_network,
    )
    _update_npmrc_settings(
        npmrc_path,
        {
            "store-dir": pnpm_store,
            "package-import-method": "copy",
            "child-concurrency": pnpm_children,
            "network-concurrency": pnpm_network,
        },
    )
    if not env.get("ADMIN_AUTH_SECRET"):
        env["ADMIN_AUTH_SECRET"] = secrets.token_urlsafe(48)
        changed = True
    if not env.get("DUMB_INTEGRATION_TOKEN"):
        env["DUMB_INTEGRATION_TOKEN"] = secrets.token_urlsafe(48)
        changed = True
    authelia_config = CONFIG_MANAGER.get("authelia") or {}
    managed_sso_hosts = managed_tpa_sso_allow_hosts(authelia_config)
    if managed_sso_hosts:
        allowed_sso_hosts = {
            item.strip().lower()
            for item in str(env.get("SSO_ENDPOINT_ALLOW_HOSTS") or "").split(",")
            if item.strip()
        }
        merged_sso_hosts = allowed_sso_hosts | managed_sso_hosts
        merged_sso_value = ",".join(sorted(merged_sso_hosts))
        if env.get("SSO_ENDPOINT_ALLOW_HOSTS") != merged_sso_value:
            env["SSO_ENDPOINT_ALLOW_HOSTS"] = merged_sso_value
            changed = True
    existing_path = env.get("PATH") or os.environ.get("PATH", "")
    default_target_test_cidrs = "10.0.0.0/16,172.20.0.0/16,192.168.0.0/16,127.0.0.0/8"
    legacy_target_test_cidrs = {
        "10.0.0.0/24,172.20.0.0/16,127.0.0.0/8",
        "10.0.0.0/24,172.20.0.0/16,192.168.0.0/16,127.0.0.0/8",
    }
    if (
        not env.get("TARGET_TEST_ALLOW_CIDRS")
        or env.get("TARGET_TEST_ALLOW_CIDRS") in legacy_target_test_cidrs
    ):
        env["TARGET_TEST_ALLOW_CIDRS"] = default_target_test_cidrs
        changed = True
    expected_env = {
        "NODE_ENV": "production",
        "PORT": port_value,
        "HOSTNAME": "0.0.0.0",
        "HOME": config_dir,
        "PNPM_HOME": pnpm_home,
        "XDG_DATA_HOME": xdg_data_home,
        "XDG_CACHE_HOME": xdg_cache_home,
        "npm_config_userconfig": npmrc_path,
        "npm_config_cache": pnpm_cache,
        "npm_config_store_dir": pnpm_store,
        "PATH": f"{pnpm_home}:{existing_path}",
        "ADMIN_AUTH_ENABLED": env.get("ADMIN_AUTH_ENABLED", "true"),
        "ADMIN_AUTH_PROVIDER": env.get("ADMIN_AUTH_PROVIDER", "local"),
        "ADMIN_COOKIE_SECURE": env.get("ADMIN_COOKIE_SECURE", "false"),
        "DATABASE_URL": env.get("DATABASE_URL")
        or _postgres_database_url("traefik_proxy_admin"),
        "TRAEFIK_API_URL": f"http://127.0.0.1:{web_port + 1}",
        "TRAEFIK_ACCESS_LOG_PATH": config.get("traefik_access_log_path")
        or "/log/traefik_access.log",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    for key_name, value in expected_env.items():
        if env.get(key_name) != value:
            env[key_name] = value
            changed = True
    config["env"] = env

    command = config.get("command")
    legacy_commands = [
        ["/bin/bash", "-lc", 'exec pnpm start -- -H 0.0.0.0 -p "$PORT"'],
        ["/bin/bash", "-c", 'exec pnpm start -- -H 0.0.0.0 -p "$PORT"'],
        ["/bin/bash", "-c", 'exec pnpm exec next start -H 0.0.0.0 -p "$PORT"'],
    ]
    expected_command = [
        "/bin/bash",
        "-c",
        'if [ -f .next/standalone/server.js ]; then exec node .next/standalone/server.js; else exec pnpm exec next start -H 0.0.0.0 -p "$PORT"; fi',
    ]
    if not command or command in legacy_commands:
        config["command"] = expected_command
        changed = True

    # The preinstall/update path can be the only phase that runs when TPA is
    # already present in the setup tracker. Persist generated runtime secrets
    # and normalized environment values here so a newly installed TPA revision
    # does not start without its DUMB integration token.
    if changed:
        CONFIG_MANAGER.save_config(config.get("process_name", "Traefik Proxy Admin"))

    _chown_recursive_if_needed(
        config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )

    package_marker = os.path.join(config_dir, "package.json")
    build_marker = os.path.join(config_dir, ".next", "BUILD_ID")
    version_marker = os.path.join(config_dir, "version.txt")
    version_value = None
    needs_download = not os.path.isfile(package_marker)
    if needs_download and configure_only:
        return False, "Traefik Proxy Admin is not installed."

    if needs_download:
        logger.warning(
            "Traefik Proxy Admin not found at %s. Downloading...", package_marker
        )
        release_version, error = _program_repair_release(
            config, config_dir, "traefik_proxy_admin"
        )
        if error:
            return False, error
        exclude_dirs = _update_persistent_excludes(config, config_dir)
        if config.get("clear_on_update"):
            success, error = clear_directory(config_dir, exclude_dirs)
            if not success:
                return False, f"Failed to clear Traefik Proxy Admin directory: {error}"

        if config.get("branch_enabled"):
            branch = config.get("branch", "main")
            branch_url, zip_folder_name = downloader.get_branch(
                config.get("repo_owner"), config.get("repo_name"), branch
            )
            if not branch_url:
                return False, f"Failed to fetch Traefik Proxy Admin branch {branch}"
            success, error = downloader.download_and_extract(
                branch_url,
                config_dir,
                zip_folder_name=zip_folder_name,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Traefik Proxy Admin branch: {error}"
            branch_sha, _ = _fetch_github_branch_head_sha(
                config.get("repo_owner"), config.get("repo_name"), branch
            )
            version_value = (
                f"{branch}-{branch_sha[:8]}" if branch_sha else f"branch:{branch}"
            )
        else:
            version_value = release_version
            if str(release_version).lower() == "latest":
                latest_version, latest_error = downloader.get_latest_release(
                    config.get("repo_owner"), config.get("repo_name"), nightly=False
                )
                if latest_version:
                    version_value = latest_version
                else:
                    logger.warning(
                        "Failed to resolve latest Traefik Proxy Admin version: %s",
                        latest_error,
                    )
            success, error = downloader.download_release_version(
                process_name=config.get("process_name"),
                key="traefik_proxy_admin",
                repo_owner=config.get("repo_owner"),
                repo_name=config.get("repo_name"),
                release_version=version_value,
                target_dir=config_dir,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Traefik Proxy Admin release: {error}"
        versions.version_write(
            config.get("process_name"),
            key="traefik_proxy_admin",
            version_path=version_marker,
            version=version_value,
        )
        _chown_recursive_or_raise(
            config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

    if not os.path.isfile(version_marker):
        version_value = version_value or _resolve_traefik_proxy_admin_version_marker(
            config, config_dir
        )
        if version_value:
            success, error = versions.version_write(
                config.get("process_name"),
                key="traefik_proxy_admin",
                version_path=version_marker,
                version=version_value,
            )
            if success:
                chown_single(
                    version_marker,
                    CONFIG_MANAGER.get("puid"),
                    CONFIG_MANAGER.get("pgid"),
                )
                logger.info(
                    "Backfilled Traefik Proxy Admin version marker: %s", version_value
                )
            else:
                logger.warning(
                    "Failed to backfill Traefik Proxy Admin version marker: %s", error
                )

    patched_tpa = _patch_traefik_proxy_admin_for_dumb(config_dir)

    if patched_tpa:
        _chown_recursive_or_raise(
            config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

    if config.get("platforms") and not configure_only:
        if needs_download or patched_tpa or not os.path.isfile(build_marker):
            success, error = setup_environment(
                process_handler,
                "traefik_proxy_admin",
                config.get("platforms"),
                config_dir,
            )
            if not success:
                return (
                    False,
                    f"Failed to set up Traefik Proxy Admin environment: {error}",
                )

    try:
        if _sync_traefik_proxy_admin_standalone_assets(config_dir):
            logger.info("Synced Traefik Proxy Admin standalone static assets.")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return False, (
            "Traefik Proxy Admin web assets are unavailable. Check the generated "
            "build permissions and storage ACLs for the configured PUID/PGID "
            f"({type(error).__name__})."
        )

    if install_only:
        return True, None

    logger.info("Traefik Proxy Admin setup complete.")
    return True, None


def _authelia_source_guard(config):
    def selection():
        return (
            config.get("release_version_enabled"),
            config.get("release_version"),
            config.get("branch_enabled"),
            config.get("commit_sha"),
            os.path.realpath(config.get("install_dir") or "/authelia"),
            os.path.realpath(config.get("config_dir") or "/config/authelia"),
        )

    captured = selection()

    def guard():
        if selection() != captured:
            raise AutheliaSetupError(
                "Authelia source or installation path changed during preparation."
            )

    return guard


def setup_authelia(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("authelia")
    if not config:
        return False, "Authelia configuration not found."
    if not config.get("enabled", False):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Authelia setup phase."

    config_dir = config.get("config_dir") or "/config/authelia"
    install_dir = config.get("install_dir") or "/authelia"
    config["config_dir"] = config_dir
    config["install_dir"] = install_dir
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs(install_dir, exist_ok=True)
    os.makedirs("/log", exist_ok=True)

    changed = False
    if _ensure_traefik_enabled(process_handler):
        changed = True
    if _ensure_postgres_enabled():
        changed = True
    if _ensure_postgres_database_config("authelia"):
        changed = True
    success, error = _initialize_postgres_databases_if_running()
    if not success:
        return False, error

    binary = os.path.join(install_dir, "authelia")
    version_marker = os.path.join(install_dir, "version.txt")
    if configure_only and not os.path.isfile(binary):
        return False, "Authelia is not installed."
    if not configure_only:
        name = config.get("process_name") or "Authelia"
        requested = str(config.get("release_version") or "latest")
        selected = reviewed_release(name) or requested
        try:
            installed = install_authelia_release(
                install_dir,
                selected,
                configuration_guard=_authelia_source_guard(config),
                process_name=name,
            )
        except (AutheliaSetupError, requests.RequestException) as exc:
            return False, str(exc)
        # Installed identity belongs in the native marker, not the source
        # selector. Rewriting it here would defeat temporary override cleanup.
        if installed:
            from utils.standalone_runtime import write_native_marker

            write_native_marker(version_marker, installed)

    if (
        not str(config.get("public_url") or "").strip()
        or not str(config.get("cookie_domain") or "").strip()
    ):
        if changed:
            CONFIG_MANAGER.save_config(config.get("process_name", "Authelia"))
        if install_only:
            return True, None
        return (
            False,
            "Complete the DUMB-managed Authelia bootstrap wizard before starting it.",
        )

    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    try:
        configuration_path = render_authelia_configuration(config, postgres_config)
    except AutheliaSetupError as exc:
        return False, str(exc)

    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    for name, value in authelia_environment(config).items():
        if env.get(name) != value:
            env[name] = value
            changed = True
    config["env"] = env
    expected_command = [binary, "--config", configuration_path]
    if config.get("command") != expected_command:
        config["command"] = expected_command
        changed = True

    expected_wait = [
        {
            "name": "PostgreSQL",
            "host": postgres_config.get("host", "127.0.0.1"),
            "port": int(postgres_config.get("port", 5432)),
            "timeout": 2,
        }
    ]
    if config.get("wait_for_tcp") != expected_wait:
        config["wait_for_tcp"] = expected_wait
        changed = True

    validation_env = os.environ.copy()
    validation_env.update({key: str(value) for key, value in env.items()})
    validation_env["HOME"] = config_dir
    puid, pgid = int(CONFIG_MANAGER.get("puid")), int(CONFIG_MANAGER.get("pgid"))
    owned, ownership_error = chown_recursive(config_dir, puid, pgid)
    if not owned:
        return (
            False,
            f"Unable to prepare Authelia validation ownership: {ownership_error}",
        )
    validation_identity = {}
    if os.geteuid() == 0:
        validation_identity = {"user": puid, "group": pgid, "extra_groups": []}
    elif (os.geteuid(), os.getegid()) != (puid, pgid):
        return (
            False,
            "Authelia configuration validation requires its configured managed identity.",
        )
    try:
        result = subprocess.run(
            [binary, "config", "validate", "--config", configuration_path],
            cwd=config_dir,
            env=validation_env,
            capture_output=True,
            text=True,
            timeout=30,
            **validation_identity,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Unable to validate Authelia configuration: {exc}"
    if result.returncode != 0:
        # Authelia writes the actionable validation findings to stdout and the
        # generic Cobra usage wrapper to stderr. Prefer stdout so the API tells
        # the operator which setting actually failed validation.
        detail = (result.stdout or result.stderr or "validation failed").strip()
        return False, f"Authelia configuration validation failed: {detail[:1200]}"

    if changed and not install_only:
        CONFIG_MANAGER.save_config(config.get("process_name", "Authelia"))
    if install_only:
        return True, None
    logger.info("Authelia setup complete.")
    return True, None


def setup_altmount(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    from utils.altmount_settings import (
        download_altmount_binary,
        prepare_altmount_mount_path,
        sync_altmount_managed_config,
        write_altmount_default_config,
    )

    config = CONFIG_MANAGER.get("altmount")
    if not config:
        return False, "AltMount configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled AltMount service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid AltMount setup phase."

    config_dir = config.get("config_dir") or "/altmount"
    config_file = config.get("config_file") or os.path.join(config_dir, "config.yaml")
    metadata_dir = config.get("metadata_dir") or os.path.join(config_dir, "metadata")
    logs_dir = os.path.dirname(
        config.get("log_file") or os.path.join(config_dir, "logs", "altmount.log")
    )
    rclone_dir = os.path.join(config_dir, "rclone")
    mount_path = config.get("mount_path") or "/mnt/debrid/altmount"
    mount_type = str(config.get("mount_type") or "").strip().lower()
    if mount_type not in {"dfs", "rclone", "external_rclone", "none"}:
        mount_type = "rclone"
    port_value = str(config.get("port") or 8088)
    changed = False

    config["config_dir"] = config_dir
    config["config_file"] = config_file
    config["metadata_dir"] = metadata_dir
    config["mount_path"] = mount_path
    if config.get("mount_type") != mount_type:
        config["mount_type"] = mount_type
        changed = True
    for path_to_create in (config_dir, metadata_dir, logs_dir, rclone_dir):
        os.makedirs(path_to_create, exist_ok=True)
    success, error = prepare_altmount_mount_path(
        mount_path,
        mount_type,
        cleanup_internal_mount=install_only,
    )
    if not success:
        return False, error

    env = config.get("env", {}) or {}
    if not env.get("JWT_SECRET"):
        env["JWT_SECRET"] = secrets.token_urlsafe(48)
        changed = True
    if not str(env.get("ALTMOUNT_API_KEY") or "").strip():
        env["ALTMOUNT_API_KEY"] = secrets.token_urlsafe(32)[:33]
        changed = True
    expected_env = {
        "PUID": str(CONFIG_MANAGER.get("puid")),
        "PGID": str(CONFIG_MANAGER.get("pgid")),
        "PORT": port_value,
        "COOKIE_DOMAIN": env.get("COOKIE_DOMAIN") or "localhost",
    }
    for key_name, value in expected_env.items():
        if env.get(key_name) != value:
            env[key_name] = value
            changed = True
    config["env"] = env

    expected_command = [
        os.path.join(config_dir, "altmount"),
        "serve",
        "--config",
        config_file,
    ]
    if config.get("command") != expected_command:
        config["command"] = expected_command
        changed = True

    if config.pop("wait_for_url", None) is not None:
        changed = True

    altmount_bin = os.path.join(config_dir, "altmount")
    target_version = versions.normalize_release_version(config.get("pinned_version"))
    current_version = versions.read_version_marker(config_dir)
    needs_download = not os.path.isfile(altmount_bin) or not os.access(
        altmount_bin, os.X_OK
    )
    if target_version != "latest" and current_version != target_version:
        needs_download = True
    if needs_download and configure_only:
        return False, f"AltMount binary not found at {altmount_bin}."
    if needs_download or not configure_only:
        success, error = download_altmount_binary(config, altmount_bin)
        if not success:
            return False, error

    write_altmount_default_config(config)
    sync_altmount_managed_config(config)
    altmount_database = service_postgres_database_name("altmount", None, config)
    apply_service_postgres_config(
        "altmount",
        config,
        CONFIG_MANAGER.get("postgres", {}) or {},
        altmount_database,
        enabled=service_postgres_enabled(config),
    )
    # AltMount's config contains generated credentials and intentionally stays
    # mode 0600. On first creation the atomic writer has no prior service owner
    # to retain, so explicitly hand the private file to the managed account.
    chown_single(config_file, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
    _chown_recursive_if_needed(
        config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )
    for managed_path in (metadata_dir, logs_dir, mount_path):
        _chown_recursive_if_needed(
            managed_path, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
    # Nested rclone files can retain ownership from an older setup run even when
    # the top-level directory already has the expected owner.
    _chown_recursive_or_raise(
        rclone_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )
    if changed and not install_only:
        CONFIG_MANAGER.save_config(config.get("process_name", "AltMount"))

    if install_only:
        return True, None

    logger.info("AltMount setup complete.")
    return True, None


def _read_secret_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _resolve_cloudflared_tunnel_token(config: dict | None = None) -> str:
    config = config or {}
    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    for value in (
        config.get("tunnel_token"),
        env.get("TUNNEL_TOKEN"),
        env.get("CLOUDFLARED_TUNNEL_TOKEN"),
        env.get("CF_TUNNEL_TOKEN"),
    ):
        if value and str(value).strip():
            return str(value).strip()
    for env_name in (
        "CLOUDFLARED_TUNNEL_TOKEN",
        "CF_TUNNEL_TOKEN",
        "TUNNEL_TOKEN",
    ):
        value = os.environ.get(env_name)
        if value and value.strip():
            return value.strip()
    for secret_path in (
        "/run/secrets/cloudflared_tunnel_token",
        "/run/secrets/CLOUDFLARED_TUNNEL_TOKEN",
        "/run/secrets/cf_tunnel_token",
        "/run/secrets/TUNNEL_TOKEN",
    ):
        value = _read_secret_file(secret_path)
        if value:
            return value
    return ""


def _normalize_cloudflared_version(value: str | None) -> str:
    value = str(value or "latest").strip()
    if not value or value.lower() == "latest":
        return "latest"
    # Cloudflare publishes numeric release tags without the common v prefix.
    # Accept either operator spelling without changing the upstream target.
    if value[:1].lower() == "v" and value[1:2].isdigit():
        return value[1:]
    return value


def _cloudflared_version_file(config_dir: str) -> str:
    return os.path.join(config_dir, "version.txt")


def _read_cloudflared_version(config_dir: str) -> str | None:
    try:
        with open(
            _cloudflared_version_file(config_dir), "r", encoding="utf-8"
        ) as handle:
            return handle.read().strip() or None
    except OSError:
        return None


def _download_cloudflared_binary(
    config: dict,
    target_bin: str,
    *,
    force=False,
    resolved_release=None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> tuple[bool, str | None]:
    from utils.standalone_runtime import (
        NativeReleaseUnavailable,
        StandaloneRuntimeError,
        _identity,
        install_native_release,
        read_native_marker,
    )

    requested = _normalize_cloudflared_version(
        resolved_release or config.get("pinned_version")
    )
    arch = downloader.get_architecture()
    expected_asset = f"cloudflared-{arch}"

    def selection():
        return (
            _normalize_cloudflared_version(config.get("pinned_version")),
            config.get("release_version_enabled"),
            config.get("release_version"),
            os.path.realpath(config.get("config_dir") or os.path.dirname(target_bin)),
        )

    captured = selection()

    def guard():
        if selection() != captured:
            raise StandaloneRuntimeError(
                "Cloudflared source or runtime path changed during preparation."
            )

    def package_url(tag):
        return f"https://github.com/cloudflare/cloudflared/releases/download/{tag}/{expected_asset}"

    def resolve():
        tag = requested
        if tag == "latest":
            tag, error = downloader.get_latest_release(
                "cloudflare", "cloudflared", nightly=False
            )
            if not tag:
                raise NativeReleaseUnavailable(
                    error or "Failed to resolve latest cloudflared release."
                )
        release, error = downloader.fetch_github_release_info(
            "cloudflare", "cloudflared", tag
        )
        if release is None:
            raise NativeReleaseUnavailable(
                error or "Failed to fetch cloudflared release information."
            )
        if error or not release:
            raise StandaloneRuntimeError(
                error or "Failed to fetch cloudflared release information."
            )
        assets = [
            asset
            for asset in release.get("assets", [])
            if asset.get("name") == expected_asset
        ]
        if len(assets) != 1:
            raise StandaloneRuntimeError(
                f"No unambiguous cloudflared asset found for {arch}."
            )
        return _identity(
            "cloudflared",
            release.get("tag_name") or tag,
            arch,
            assets[0].get("browser_download_url"),
            owner="cloudflare",
        )

    def legacy(_binary):
        return read_native_marker(
            target_bin,
            service="cloudflared",
            selector=requested,
            architecture=arch,
            owner="cloudflare",
            package_url=package_url,
        )

    try:
        record = install_native_release(
            "cloudflared",
            target_bin,
            selector=requested,
            resolve=resolve,
            filename="cloudflared",
            process_name=config.get("process_name") or "Cloudflared",
            allowed_names=lambda name: name in {"cloudflared", expected_asset},
            arguments=("--version",),
            legacy_identity=legacy,
            configuration_guard=guard,
            force=force,
            install_state=install_state,
            cache=cache,
            compatibility=compatibility,
            downloader=downloader,
        )
        if record.get("identity"):
            from utils.standalone_runtime import write_native_marker

            write_native_marker(
                _cloudflared_version_file(os.path.dirname(target_bin)),
                record["identity"]["version"],
            )
        return True, None
    except (RuntimeError, OSError, ValueError) as error:
        return False, str(error)


def setup_cloudflared(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("cloudflared")
    if not config:
        return False, "Cloudflared configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled Cloudflared service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid Cloudflared setup phase."

    _ensure_traefik_enabled(process_handler)

    config_dir = config.get("config_dir") or "/cloudflared"
    config["config_dir"] = config_dir
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs("/log", exist_ok=True)
    cloudflared_bin = os.path.join(config_dir, "cloudflared")

    env = config.get("env", {}) or {}
    if env.get("HOME") != config_dir:
        env["HOME"] = config_dir
    token = _resolve_cloudflared_tunnel_token(config)
    if token:
        env["TUNNEL_TOKEN"] = token
        if not str(config.get("tunnel_token") or "").strip():
            config["tunnel_token"] = token
    config["env"] = env
    if not token:
        return False, "Cloudflared requires tunnel_token or env.TUNNEL_TOKEN."

    command = config.get("command")
    legacy_cloudflared_command = [
        "/bin/bash",
        "-lc",
        'exec /cloudflared/cloudflared tunnel --no-autoupdate run --token "$TUNNEL_TOKEN"',
    ]
    expected_cloudflared_command = [
        "/bin/bash",
        "-c",
        'exec /cloudflared/cloudflared tunnel --no-autoupdate run --token "$TUNNEL_TOKEN"',
    ]
    if not command or command == legacy_cloudflared_command:
        config["command"] = expected_cloudflared_command

    target_version = _normalize_cloudflared_version(config.get("pinned_version"))
    current_version = _read_cloudflared_version(config_dir)
    needs_download = not os.path.isfile(cloudflared_bin) or not os.access(
        cloudflared_bin, os.X_OK
    )
    if target_version != "latest" and current_version != target_version:
        needs_download = True
    if needs_download and configure_only:
        return False, f"cloudflared binary not found at {cloudflared_bin}."
    if not configure_only:
        success, error = _download_cloudflared_binary(config, cloudflared_bin)
        if not success:
            return False, error

    chown_single(config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
    CONFIG_MANAGER.save_config(config.get("process_name", "Cloudflared"))

    if install_only:
        return True, None

    logger.info("Cloudflared setup complete.")
    return True, None


def _maintainerr_runtime_ready(config_dir: str) -> bool:
    return os.path.isfile(os.path.join(config_dir, "package.json")) and os.path.isfile(
        os.path.join(config_dir, "apps", "server", "dist", "main.js")
    )


def _maintainerr_package_version(config_dir: str) -> str | None:
    for package_path in (
        os.path.join(config_dir, "apps", "server", "package.json"),
        os.path.join(config_dir, "package.json"),
    ):
        if not os.path.isfile(package_path):
            continue
        try:
            with open(package_path, "r", encoding="utf-8") as handle:
                version = str((json.load(handle) or {}).get("version") or "").strip()
            if version:
                return version
        except (OSError, ValueError, TypeError) as exc:
            logger.debug(
                "Failed reading Maintainerr version from %s: %s", package_path, exc
            )
    return None


def _relocate_maintainerr_runtime_paths(
    config_dir: str, server_dist: str
) -> tuple[bool, str | None]:
    replacements = (
        (
            b"/opt/app/apps/server/dist/database/migrations",
            os.path.join(server_dist, "database", "migrations").encode("utf-8"),
        ),
        (b"/opt/data", os.path.join(config_dir, "data").encode("utf-8")),
    )
    for root, _, filenames in os.walk(server_dist):
        for filename in filenames:
            if not filename.endswith((".js", ".cjs", ".mjs")):
                continue
            asset_path = os.path.join(root, filename)
            try:
                with open(asset_path, "rb") as handle:
                    content = handle.read()
                relocated = content
                for upstream_path, installed_path in replacements:
                    relocated = relocated.replace(upstream_path, installed_path)
                if relocated == content:
                    continue
                with open(asset_path, "wb") as handle:
                    handle.write(relocated)
            except OSError as exc:
                return (
                    False,
                    f"Failed relocating Maintainerr runtime path in {asset_path}: {exc}",
                )
    return True, None


def _run_maintainerr_yarn_command(
    process_handler, config_dir: str, process_key: str, args: list[str], env: dict
) -> tuple[bool, str | None]:
    yarn_releases = sorted(
        glob.glob(os.path.join(config_dir, ".yarn", "releases", "yarn-*.cjs"))
    )
    if not yarn_releases:
        return False, "Maintainerr's pinned Yarn runtime was not found."

    command = [shutil.which("node") or "node", yarn_releases[-1], *args]
    started, start_error = process_handler.start_process(
        process_key, config_dir, command, env=env
    )
    if not started:
        return False, start_error or f"Failed to start {' '.join(args)}"
    process_handler.wait(process_key)
    if process_handler.returncode != 0:
        detail = (
            process_handler.stderr
            or process_handler.stdout
            or f"exit code {process_handler.returncode}"
        )
        return False, str(detail).strip()
    return True, None


def _build_maintainerr(process_handler, config_dir: str) -> tuple[bool, str | None]:
    package_json = os.path.join(config_dir, "package.json")
    if not os.path.isfile(package_json):
        return False, f"Maintainerr source was not found at {package_json}."

    ui_dir = os.path.join(config_dir, "apps", "ui")
    server_dir = os.path.join(config_dir, "apps", "server")
    if not os.path.isdir(ui_dir) or not os.path.isdir(server_dir):
        return False, "Maintainerr apps/ui or apps/server source directory is missing."

    ui_env_path = os.path.join(ui_dir, ".env")
    env_lines = []
    if os.path.isfile(ui_env_path):
        with open(ui_env_path, "r", encoding="utf-8") as handle:
            env_lines = [
                line
                for line in handle.read().splitlines()
                if not line.startswith("VITE_BASE_PATH=")
            ]
    env_lines.append("VITE_BASE_PATH=/__PATH_PREFIX__")
    with open(ui_env_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(env_lines) + "\n")

    yarn_cache_root = os.getenv("DUMB_YARN_CACHE_ROOT")
    yarn_cache_dir = (
        os.path.join(yarn_cache_root, "maintainerr")
        if yarn_cache_root
        else shared_cache_path("yarn", platform.machine(), "maintainerr")
    )
    _prepare_shared_build_cache(yarn_cache_dir)
    ownership_ok, ownership_error = chown_recursive(config_dir, user_id, group_id)
    if not ownership_ok:
        return False, ownership_error

    env = os.environ.copy()
    env.update(
        {
            "HOME": config_dir,
            "YARN_ENABLE_GLOBAL_CACHE": "true",
            "YARN_ENABLE_TELEMETRY": "0",
            "YARN_GLOBAL_FOLDER": yarn_cache_dir,
        }
    )
    commands = (
        ("maintainerr_yarn_install", ["install", "--immutable"]),
        ("maintainerr_yarn_build", ["run", "build"]),
        (
            "maintainerr_yarn_focus",
            ["workspaces", "focus", "--all", "--production"],
        ),
        ("maintainerr_yarn_rebuild_canvas", ["rebuild", "canvas"]),
    )
    for process_key, args in commands:
        command_env = env
        if process_key == "maintainerr_yarn_rebuild_canvas":
            command_env = env.copy()
            command_env["npm_config_build_from_source"] = "true"
        success, error = _run_maintainerr_yarn_command(
            process_handler, config_dir, process_key, args, command_env
        )
        if not success:
            return False, f"Maintainerr {' '.join(args)} failed: {error}"

    ui_dist = os.path.join(ui_dir, "dist")
    server_dist = os.path.join(server_dir, "dist")
    if not os.path.isdir(ui_dist) or not os.path.isfile(
        os.path.join(server_dist, "main.js")
    ):
        return (
            False,
            "Maintainerr build completed without the expected UI/server output.",
        )

    server_ui = os.path.join(server_dist, "ui")
    if os.path.isdir(server_ui):
        shutil.rmtree(server_ui)
    shutil.copytree(ui_dist, server_ui)

    server_assets = os.path.join(server_dir, "assets")
    dist_assets = os.path.join(server_dist, "assets")
    if os.path.isdir(server_assets):
        if os.path.isdir(dist_assets):
            shutil.rmtree(dist_assets)
        shutil.copytree(server_assets, dist_assets)

    placeholder = b"/__PATH_PREFIX__"
    for root, _, filenames in os.walk(server_ui):
        for filename in filenames:
            asset_path = os.path.join(root, filename)
            try:
                with open(asset_path, "rb") as handle:
                    content = handle.read()
                if placeholder not in content:
                    continue
                with open(asset_path, "wb") as handle:
                    handle.write(content.replace(placeholder, b""))
            except OSError as exc:
                return (
                    False,
                    f"Failed preparing Maintainerr UI asset {asset_path}: {exc}",
                )

    success, error = _relocate_maintainerr_runtime_paths(config_dir, server_dist)
    if not success:
        return False, error

    _chown_recursive_if_needed(config_dir, user_id, group_id)
    return True, None


def setup_maintainerr(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("maintainerr")
    if not config:
        return False, "Maintainerr configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled Maintainerr service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid Maintainerr setup phase."

    config_dir = config.get("config_dir") or "/maintainerr"
    data_dir = os.path.join(config_dir, "data")
    logs_dir = os.path.join(data_dir, "logs")
    config["config_dir"] = config_dir
    os.makedirs(logs_dir, exist_ok=True)
    _chown_recursive_if_needed(config_dir, user_id, group_id)

    changed = False
    expected_exclude = os.path.join(config_dir, "data")
    exclude_dirs = config.get("exclude_dirs") or []
    rewritten_excludes = [
        (
            value.replace("/maintainerr", config_dir, 1)
            if isinstance(value, str) and value.startswith("/maintainerr")
            else value
        )
        for value in exclude_dirs
    ]
    if expected_exclude not in rewritten_excludes:
        rewritten_excludes.append(expected_exclude)
    if rewritten_excludes != exclude_dirs:
        config["exclude_dirs"] = rewritten_excludes
        changed = True

    expected_log_file = os.path.join(logs_dir, "maintainerr.log")
    if config.get("log_file") != expected_log_file:
        config["log_file"] = expected_log_file
        changed = True

    expected_command = ["node", "apps/server/dist/main.js"]
    if config.get("command") != expected_command:
        config["command"] = expected_command
        changed = True

    env = config.get("env") or {}
    expected_env = {
        "NODE_ENV": "production",
        "UI_HOSTNAME": "0.0.0.0",
        "UI_PORT": str(config.get("port", 6246)),
        "DATA_DIR": data_dir,
        "BASE_PATH": "",
        "VERSION_TAG": "development" if _source_build_enabled(config) else "stable",
        "UV_USE_IO_URING": "0",
    }
    for env_key, value in expected_env.items():
        if env.get(env_key) != value:
            env[env_key] = value
            changed = True
    package_version = _maintainerr_package_version(config_dir)
    if package_version and env.get("npm_package_version") != package_version:
        env["npm_package_version"] = package_version
        changed = True
    config["env"] = env

    if not _maintainerr_runtime_ready(config_dir):
        if configure_only:
            return False, "Maintainerr runtime build is missing."
        logger.info("Building Maintainerr from source in %s.", config_dir)
        success, error = _build_maintainerr(process_handler, config_dir)
        if not success:
            return False, error
        package_version = _maintainerr_package_version(config_dir)
        if package_version:
            config["env"]["npm_package_version"] = package_version
            changed = True

    server_dist = os.path.join(config_dir, "apps", "server", "dist")
    success, error = _relocate_maintainerr_runtime_paths(config_dir, server_dist)
    if not success:
        return False, error

    if package_version and not _source_build_enabled(config):
        release_marker = (
            package_version
            if package_version.startswith("v")
            else f"v{package_version}"
        )
        versions.version_write(
            config.get("process_name", "Maintainerr"),
            key="maintainerr",
            version_path=os.path.join(config_dir, "version.txt"),
            version=release_marker,
        )

    if changed and not install_only:
        CONFIG_MANAGER.save_config(config.get("process_name", "Maintainerr"))

    logger.info("Maintainerr setup complete.")
    return True, None


def _ensure_mediastorm_runtime_link(
    source: str, target: str, *, replace_file: bool = False
) -> tuple[bool, str | None]:
    if not os.path.exists(source):
        return False, f"Bundled mediastorm runtime asset not found: {source}"
    if os.path.islink(target):
        if os.readlink(target) == source:
            return True, None
        os.unlink(target)
    elif os.path.exists(target):
        if replace_file and os.path.isfile(target):
            os.unlink(target)
        else:
            return (
                False,
                f"Cannot install mediastorm runtime link over existing path: {target}",
            )
    os.symlink(source, target)
    return True, None


def _ensure_mediastorm_app_version(
    runtime_dir: str, config_dir: str
) -> tuple[bool, str | None]:
    source = os.path.join(runtime_dir, "app-version.txt")
    if not os.path.isfile(source):
        marker = os.path.join(runtime_dir, "version.txt")
        temporary = f"{source}.tmp-{os.getpid()}"
        try:
            with open(marker, "r", encoding="utf-8") as handle:
                app_version = mediastorm_app_version_text(handle.read())
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(app_version)
            os.chmod(temporary, 0o644)
            os.replace(temporary, source)
        except OSError as exc:
            if os.path.exists(temporary):
                os.unlink(temporary)
            return False, f"Failed preparing mediastorm app version metadata: {exc}"

    return _ensure_mediastorm_runtime_link(
        source,
        os.path.join(config_dir, "version.txt"),
        replace_file=True,
    )


def _normalize_aiostreams_base_url(value: str, port: int) -> str:
    raw_value = str(value or "").strip()
    if not raw_value:
        raw_value = f"http://localhost:{port}"
    try:
        parsed = urllib.parse.urlsplit(raw_value)
        parsed.port
    except ValueError as exc:
        raise AIOStreamsInstallError("AIOStreams base_url is not a valid URL.") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise AIOStreamsInstallError(
            "AIOStreams base_url must be an HTTP(S) URL without credentials, "
            "a query string, or a fragment."
        )

    normalized_host = parsed.hostname.casefold()
    local_host = normalized_host in {"localhost", "127.0.0.1", "::1"} or (
        normalized_host.endswith(".localhost")
    )
    if parsed.scheme != "https" and not local_host:
        raise AIOStreamsInstallError(
            "AIOStreams base_url must use HTTPS unless it points to localhost."
        )
    local_root = parsed.path in {"", "/"}
    if local_host and local_root:
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{parsed.scheme}://{host}:{port}"
    return raw_value.rstrip("/")


def _validate_aiostreams_database_uri(value: str) -> str:
    database_uri = str(value or "").strip()
    if not database_uri:
        database_uri = "sqlite://./data/db.sqlite"
    if not re.match(r"^(?:sqlite|postgres|postgresql)://", database_uri, re.I):
        raise AIOStreamsInstallError(
            "AIOStreams database_uri must use sqlite://, postgres://, or "
            "postgresql://."
        )
    return database_uri


def _validate_aiostreams_auth(config: dict) -> tuple[str | None, str | None]:
    env = config.get("env") if isinstance(config.get("env"), dict) else {}
    existing_auth = str(env.get("AIOSTREAMS_AUTH") or "").strip()
    username = str(config.get("auth_username") or "").strip()
    password = str(config.get("auth_password") or "")

    # Preserve advanced multi-user configurations that operators manage directly
    # in env. The guided top-level fields become authoritative once a password is
    # supplied.
    if not password and existing_auth:
        return None, None
    if not username or not password:
        raise AIOStreamsInstallError(
            "AIOStreams auth_username and auth_password are required for dashboard login."
        )
    if len(username) > 128 or any(char in username for char in ",:=|\r\n"):
        raise AIOStreamsInstallError(
            "AIOStreams auth_username must be 1-128 characters and cannot contain "
            "commas, colons, equals signs, pipes, or line breaks."
        )
    if password != password.strip():
        raise AIOStreamsInstallError(
            "AIOStreams auth_password cannot begin or end with whitespace."
        )
    if len(password) < 12 or len(password) > 256:
        raise AIOStreamsInstallError(
            "AIOStreams auth_password must be between 12 and 256 characters."
        )
    if "," in password or "\r" in password or "\n" in password:
        raise AIOStreamsInstallError(
            "AIOStreams auth_password cannot contain commas or line breaks."
        )
    return username, password


def _audiobookshelf_launch_configuration(config):
    from utils.user_management import _filesystem_type

    launch = audiobookshelf_launch_config(config)
    filesystem = _filesystem_type(launch["config_dir"])
    if filesystem in {"nfs", "nfs4", "cifs", "smb3", "smbfs"}:
        raise AudiobookshelfConfigurationError(
            "Audiobookshelf config_dir must use a local filesystem for SQLite; "
            "select a local config directory instead of NFS or SMB."
        )
    validate_audiobookshelf_node_runtime()
    return launch


def _chaptarr_launch_configuration(config):
    from utils.user_management import _filesystem_type

    launch = chaptarr_launch_config(config)
    filesystem = str(_filesystem_type(launch["config_dir"]) or "").lower()
    if (
        not filesystem
        or filesystem
        in {
            "9p",
            "ceph",
            "cifs",
            "davfs",
            "davfs2",
            "glusterfs",
            "lustre",
            "nfs",
            "nfs4",
            "smb3",
            "smbfs",
            "sshfs",
        }
        or filesystem.startswith("fuse")
    ):
        raise ChaptarrConfigurationError(
            "Chaptarr config_dir must use a local filesystem for SQLite; "
            "select a local config directory instead of NFS or SMB."
        )
    launch["env"] = chaptarr_postgres_environment(
        {**config, "env": launch["env"]}, CONFIG_MANAGER.get("postgres") or {}
    )
    return launch


def setup_silo(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    del process_handler
    config = CONFIG_MANAGER.get("silo")
    if not config:
        return False, "Silo Server configuration not found."
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Silo Server setup phase."
    try:
        assert_silo_launch_allowed(config)
        launch = silo_launch_config(config)
        selector = silo_install_selector(config)
        runtime = launch["runtime_dir"]
        matches = silo_runtime_ready(runtime) and (
            silo_runtime_matches_selection(runtime, selector)
        )
        if matches:
            with _get_install_lock("silo"):
                matches = bool(remember_silo_runtime(config))
        if not matches:
            if configure_only:
                return False, (
                    "Silo Server runtime is missing or does not match the selected "
                    "source; run the install phase before configuration."
                )
            with _get_install_lock("silo"):
                install_silo_runtime(config)
        if install_only:
            return True, None
        launch = prepare_silo_configuration(config, CONFIG_MANAGER.config)
        previous = copy.deepcopy(config)
        saved_launch = copy.deepcopy(launch)
        # Discovered binaries are launch state, not operator overrides. Keep the
        # original choice so a later image's packaged FFmpeg can be selected.
        configured_env = config.get("env") or {}
        if "SILO_FFMPEG_PATH" in configured_env:
            saved_launch["env"]["SILO_FFMPEG_PATH"] = configured_env["SILO_FFMPEG_PATH"]
        else:
            saved_launch["env"].pop("SILO_FFMPEG_PATH", None)
        config.update(saved_launch)
        if config != previous:
            try:
                CONFIG_MANAGER.save_config(config.get("process_name") or "Silo Server")
            except Exception:
                config.clear()
                config.update(previous)
                raise
    except (
        SiloConfigurationError,
        SiloInstallError,
        SiloRecoveryRequired,
        OSError,
    ) as error:
        return False, str(error)
    logger.info("Silo Server setup complete.")
    return True, None


def setup_audiobookshelf(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    from utils.audiobookshelf_installer import remember_audiobookshelf_runtime

    del process_handler
    config = CONFIG_MANAGER.get("audiobookshelf")
    if not config:
        return False, "Audiobookshelf configuration not found."
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Audiobookshelf setup phase."
    try:
        launch = _audiobookshelf_launch_configuration(config)
        selector = audiobookshelf_install_selector(config)
        runtime = launch["runtime_dir"]
        matches = audiobookshelf_runtime_ready(runtime) and (
            audiobookshelf_runtime_matches_selection(runtime, selector)
        )
        if matches:
            with _get_install_lock("audiobookshelf"):
                matches = bool(remember_audiobookshelf_runtime(config))
        if not matches:
            if configure_only:
                return False, (
                    "Audiobookshelf runtime is missing or does not match the selected "
                    "source; run the install phase before configuration."
                )
            with _get_install_lock("audiobookshelf"):
                install_audiobookshelf_runtime(config)
        if install_only:
            return True, None
        # Either installation or journal recovery can change the active client.
        launch = audiobookshelf_launch_config(config)
        for field in ("config_dir", "metadata_dir"):
            directory = launch[field]
            os.makedirs(directory, exist_ok=True)
            _chown_recursive_if_needed(
                directory, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
            )
        previous = copy.deepcopy(config)
        config.update(launch)
        if config != previous:
            try:
                CONFIG_MANAGER.save_config(
                    config.get("process_name") or "Audiobookshelf"
                )
            except Exception:
                config.clear()
                config.update(previous)
                raise
    except (
        AudiobookshelfConfigurationError,
        AudiobookshelfInstallError,
        OSError,
    ) as error:
        return False, str(error)
    logger.info("Audiobookshelf setup complete.")
    return True, None


def setup_cleanuparr(
    process_handler,
    install_only: bool = False,
    configure_only: bool = False,
    target_instance_name: str | None = None,
):
    """Install each native instance without touching sibling state or processes."""
    del process_handler
    from utils.cleanuparr_installer import (
        install_cleanuparr_runtime,
        remember_cleanuparr_runtime,
    )
    from utils.cleanuparr_runtime import prepare_cleanuparr_configuration
    from utils.cleanuparr_postgres import configure_cleanuparr_postgres_runtime
    from utils.cleanuparr_postgres import cleanuparr_database_selection

    instances = (CONFIG_MANAGER.get("cleanuparr") or {}).get("instances") or {}
    if install_only and configure_only:
        return False, "Invalid Cleanuparr setup phase."
    if target_instance_name is not None and target_instance_name not in instances:
        return False, "Cleanuparr instance was not found."
    try:
        if not install_only:
            configure_cleanuparr_postgres_runtime(
                CONFIG_MANAGER, target_instance_name=target_instance_name
            )
        for name, instance in instances.items():
            if target_instance_name is not None and name != target_instance_name:
                continue
            if not isinstance(instance, dict) or not instance.get("enabled"):
                continue
            with _get_install_lock(f"cleanuparr:{instance.get('runtime_dir')}"):
                if not remember_cleanuparr_runtime(instance):
                    if configure_only:
                        return (
                            False,
                            "Cleanuparr runtime is missing or does not match its selected source; run installation first.",
                        )
                    install_cleanuparr_runtime(instance)
            if install_only:
                continue
            selection = cleanuparr_database_selection(
                {**instance, "instance_name": name},
                CONFIG_MANAGER.get("postgres") or {},
            )
            if selection["managed"]:
                ensure_managed_postgres_database(selection["database"])
                initialized, error = _initialize_postgres_databases_if_running()
                if not initialized:
                    return (
                        False,
                        error
                        or "Cleanuparr PostgreSQL database initialization failed.",
                    )
            launch = prepare_cleanuparr_configuration(
                {**instance, "instance_name": name}, CONFIG_MANAGER.config
            )
            previous = copy.deepcopy(instance)
            instance.update(launch)
            if instance != previous:
                try:
                    CONFIG_MANAGER.save_config(
                        instance.get("process_name") or "Cleanuparr"
                    )
                except Exception:
                    instance.clear()
                    instance.update(previous)
                    raise
    except (OSError, ValueError, RuntimeError) as error:
        return False, str(error)
    logger.info("Cleanuparr native instances are ready.")
    return True, None


def setup_chaptarr(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    del process_handler
    config = CONFIG_MANAGER.get("chaptarr")
    if not config:
        return False, "Chaptarr configuration not found."
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Chaptarr setup phase."
    try:
        launch = _chaptarr_launch_configuration(config)
        selector = chaptarr_install_selector(config)
        runtime = launch["runtime_dir"]
        matches = chaptarr_runtime_ready(runtime) and (
            chaptarr_runtime_matches_selection(runtime, selector)
        )
        if matches:
            with _get_install_lock("chaptarr"):
                matches = bool(remember_chaptarr_runtime(config))
        if not matches:
            if configure_only:
                return False, (
                    "Chaptarr runtime is missing or does not match the selected "
                    "source; run the install phase before configuration."
                )
            with _get_install_lock("chaptarr"):
                install_chaptarr_runtime(config)
        validate_chaptarr_dotnet_runtime(runtime)
        if install_only:
            return True, None
        launch = prepare_chaptarr_configuration(config, CONFIG_MANAGER.config)
        launch["env"] = chaptarr_postgres_environment(
            {**config, "env": launch["env"]}, CONFIG_MANAGER.get("postgres") or {}
        )
        previous = copy.deepcopy(config)
        config.update(launch)
        if config != previous:
            try:
                CONFIG_MANAGER.save_config(config.get("process_name") or "Chaptarr")
            except Exception:
                config.clear()
                config.update(previous)
                raise
    except (
        ChaptarrConfigurationError,
        ChaptarrPostgresError,
        ChaptarrInstallError,
        OSError,
    ) as error:
        return False, str(error)
    logger.info("Chaptarr setup complete.")
    return True, None


def setup_sabnzbd(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    """Manage the application; provider, folder and Arr configuration stay manual."""
    del process_handler
    config = CONFIG_MANAGER.get("sabnzbd")
    if not config:
        return False, "SABnzbd configuration not found."
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid SABnzbd setup phase."
    try:
        with SABNZBD_INSTALL_LOCK:
            launch = sabnzbd_launch_config(config)
            validate_sabnzbd_dependencies()
            selector = sabnzbd_install_selector(config)
            runtime = launch["runtime_dir"]
            matches = sabnzbd_runtime_ready(runtime) and (
                sabnzbd_runtime_matches_selection(runtime, selector)
            )
            if not matches:
                if configure_only:
                    return False, (
                        "SABnzbd runtime is missing or does not match the selected "
                        "source; run the install phase before configuration."
                    )
                install_sabnzbd_runtime(config)
            if install_only:
                return True, None
            os.makedirs(launch["config_dir"], exist_ok=True)
            # Native download trees can be large and user-managed. Never
            # recursively traverse them merely to prepare the launcher.
            owner = (CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid"))
            os.chown(launch["config_dir"], *owner)
            launch = configure_sabnzbd(config)
            os.chown(launch["config_file"], *owner)
            previous = copy.deepcopy(config)
            config.update(launch)
            if config != previous:
                try:
                    CONFIG_MANAGER.save_config(config.get("process_name") or "SABnzbd")
                except Exception:
                    config.clear()
                    config.update(previous)
                    raise
    except (SABnzbdConfigurationError, SABnzbdInstallError, OSError) as error:
        return False, str(error)
    logger.info("SABnzbd service ready; native configuration remains manual.")
    return True, None


def setup_aiostreams(
    process_handler,
    install_only: bool = False,
    configure_only: bool = False,
):
    del process_handler
    config = CONFIG_MANAGER.get("aiostreams")
    if not config:
        return False, "AIOStreams configuration not found."
    if not config.get("enabled"):
        logger.debug("Skipping disabled AIOStreams service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid AIOStreams setup phase."

    config_dir = config.get("config_dir") or "/aiostreams"
    runtime_dir = os.path.join(config_dir, "runtime")
    try:
        selector = aiostreams_install_selector(config)
    except AIOStreamsInstallError as exc:
        return False, str(exc)

    runtime_matches = aiostreams_runtime_matches_selection(runtime_dir, selector)
    if install_only:
        if not aiostreams_runtime_ready(runtime_dir) or not runtime_matches:
            try:
                result = install_aiostreams_runtime(config)
            except AIOStreamsInstallError as exc:
                return False, str(exc)
            success, error = chown_recursive(result["runtime_dir"], user_id, group_id)
            if not success:
                return False, error
            logger.info(
                "Installed AIOStreams %s from OCI image %s:%s@%s.",
                result["version"],
                AIOSTREAMS_OCI_REPOSITORY,
                result["oci_reference"],
                result["image_digest"],
            )
        else:
            logger.info(
                "AIOStreams runtime already matches configured OCI selector %s.",
                selector,
            )
        return True, None

    if not aiostreams_runtime_ready(runtime_dir) or not runtime_matches:
        return (
            False,
            "AIOStreams runtime is missing or does not match the selected release; "
            "run the install phase before configuration.",
        )

    try:
        port = int(config.get("port") or 3006)
        if port < 1 or port > 65535:
            raise ValueError
    except (TypeError, ValueError):
        return False, "AIOStreams port must be between 1 and 65535."

    secret_key = str(config.get("secret_key") or "").strip()
    generated_secret = False
    if not secret_key:
        secret_key = secrets.token_hex(32)
        config["secret_key"] = secret_key
        generated_secret = True
    elif not re.fullmatch(r"[A-Fa-f0-9]{64}", secret_key):
        return (
            False,
            "AIOStreams secret_key must be exactly 64 hexadecimal characters. "
            "Do not rotate it after configurations have been saved.",
        )

    try:
        base_url = _normalize_aiostreams_base_url(config.get("base_url"), port)
        database_uri = _validate_aiostreams_database_uri(config.get("database_uri"))
        auth_username, auth_password = _validate_aiostreams_auth(config)
    except AIOStreamsInstallError as exc:
        return False, str(exc)

    persisted_changed = generated_secret
    if config.get("base_url") != base_url:
        config["base_url"] = base_url
        persisted_changed = True
    if config.get("database_uri") != database_uri:
        config["database_uri"] = database_uri
        persisted_changed = True
    if auth_username is not None and config.get("auth_username") != auth_username:
        config["auth_username"] = auth_username
        persisted_changed = True
    if persisted_changed:
        try:
            CONFIG_MANAGER.save_config(config.get("process_name") or "AIOStreams")
        except Exception as exc:
            return False, f"Failed to persist AIOStreams bootstrap settings: {exc}"
        if generated_secret:
            logger.info("Generated and persisted the AIOStreams encryption key.")

    data_dir = os.path.join(config_dir, "data")
    cache_dir = os.path.join(data_dir, "cache")
    try:
        os.makedirs(cache_dir, exist_ok=True)
    except OSError as exc:
        return False, f"Failed to create AIOStreams data directories: {exc}"
    chown_single(config_dir, user_id, group_id)
    success, error = chown_recursive(data_dir, user_id, group_id)
    if not success:
        return False, error

    env = config.setdefault("env", {})
    env.update(
        {
            "NODE_ENV": "production",
            "PORT": str(port),
            "BASE_URL": base_url,
            "INTERNAL_URL": f"http://127.0.0.1:{port}",
            "SECRET_KEY": secret_key,
            "DATABASE_URI": database_uri,
            "HOME": data_dir,
            "XDG_CACHE_HOME": cache_dir,
            "DISK_CACHE_DIR": cache_dir,
            "LD_PRELOAD": os.path.join(runtime_dir, "lib", "libmimalloc.so.2"),
            "SYSTEM_LIFECYCLE_ENABLED": "false",
        }
    )
    if auth_username is not None and auth_password is not None:
        env["AIOSTREAMS_AUTH"] = f"{auth_username}:{auth_password}"
        env["AIOSTREAMS_AUTH_PERMISSIONS"] = f"{auth_username}=admin"
    config["command"] = [
        "node",
        os.path.join(runtime_dir, "packages", "server", "dist", "server.js"),
    ]
    logger.info("AIOStreams setup complete.")
    return True, None


def setup_mediastorm(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    del process_handler
    config = CONFIG_MANAGER.get("mediastorm")
    if not config:
        return False, "mediastorm configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled mediastorm service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid mediastorm setup phase."

    config_dir = config.get("config_dir") or "/mediastorm"
    runtime_dir = os.path.join(config_dir, "runtime")
    binary_path = os.path.join(runtime_dir, "mediastorm")
    web_dir = os.path.join(runtime_dir, "web")
    iroh_dir = os.path.join(runtime_dir, "iroh")
    python_venv = os.path.join(runtime_dir, "python-venv")
    config["config_dir"] = config_dir
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs(_MEDIASTORM_LOG_DIR, exist_ok=True)

    try:
        install_selector = mediastorm_install_selector(config)
    except MediaStormInstallError as exc:
        return False, str(exc)
    runtime_matches_selection = mediastorm_runtime_matches_selection(
        runtime_dir, install_selector
    )
    if not mediastorm_runtime_ready(runtime_dir) or not runtime_matches_selection:
        if configure_only:
            return (
                False,
                "mediastorm runtime is missing or does not match the selected version; "
                "run the install phase.",
            )
        requested_version = str(config.get("release_version") or "latest")
        if install_selector == MEDIASTORM_OCI_REFERENCE:
            requested_version = install_selector
        try:
            result = install_mediastorm_runtime(config, requested_version)
        except MediaStormInstallError as exc:
            return False, str(exc)
        success, error = chown_recursive(result["runtime_dir"], user_id, group_id)
        if not success:
            return False, error
        logger.info(
            "Installed mediastorm %s from OCI image %s:%s@%s.",
            result["version"],
            "godver3/mediastorm",
            result["oci_reference"],
            result["image_digest"],
        )

    _chown_recursive_if_needed(config_dir, user_id, group_id)

    success, error = _ensure_mediastorm_app_version(runtime_dir, config_dir)
    if not success:
        return False, error

    for script_name in (
        "parse_title.py",
        "parse_title_batch.py",
        "search_subtitles.py",
        "download_subtitle.py",
        "detect_credits.py",
    ):
        success, error = _ensure_mediastorm_runtime_link(
            os.path.join(runtime_dir, "scripts", script_name),
            os.path.join(_MEDIASTORM_RUNTIME_LINK_DIR, script_name),
        )
        if not success:
            return False, error
    success, error = _ensure_mediastorm_runtime_link(
        python_venv, _MEDIASTORM_PYTHON_LINK
    )
    if not success:
        return False, error

    changed = False
    if _ensure_postgres_enabled():
        changed = True
    if _ensure_postgres_database_config("mediastorm"):
        changed = True
    success, error = _initialize_postgres_databases_if_running()
    if not success:
        return False, error

    postgres_config = CONFIG_MANAGER.get("postgres") or {}
    postgres_host = postgres_config.get("host", "127.0.0.1")
    postgres_port = int(postgres_config.get("port", 5432) or 5432)
    expected_wait_for_tcp = [
        {
            "name": "PostgreSQL",
            "host": postgres_host,
            "port": postgres_port,
            "timeout": 2,
        }
    ]
    if config.get("wait_for_tcp") != expected_wait_for_tcp:
        config["wait_for_tcp"] = expected_wait_for_tcp
        changed = True

    expected_command = [binary_path, "--port", str(config.get("port", 7777))]
    if config.get("command") != expected_command:
        config["command"] = expected_command
        changed = True

    env = config.get("env") or {}
    inherited_path = os.environ.get("PATH", "")
    expected_env = {
        "STRMR_CONFIG": os.path.join(config_dir, "settings.json"),
        "STRMR_WEB_APP_DIR": web_dir,
        "MEDIASTORM_IROH_DIRECT_DIR": iroh_dir,
        "DATABASE_URL": _postgres_database_url("mediastorm"),
        "PATH": f"{python_venv}/bin:{runtime_dir}/bin:{inherited_path}",
        "LIBGL_ALWAYS_SOFTWARE": "1",
        "VK_ICD_FILENAMES": "/usr/share/vulkan/icd.d/lavapipe_icd.json",
    }
    for env_key, value in expected_env.items():
        if env.get(env_key) != value:
            env[env_key] = value
            changed = True
    config["env"] = env

    expected_log_file = os.path.join(_MEDIASTORM_LOG_DIR, "mediastorm.log")
    if config.get("log_file") != expected_log_file:
        config["log_file"] = expected_log_file
        changed = True

    if changed and not install_only:
        CONFIG_MANAGER.save_config(config.get("process_name", "mediastorm"))

    logger.info("mediastorm setup complete.")
    return True, None


def setup_pulsarr(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    config = CONFIG_MANAGER.get("pulsarr")
    if not config:
        return False, "Pulsarr configuration not found."
    if not config.get("enabled", False):
        logger.debug("Skipping disabled Pulsarr service.")
        return True, None
    if install_only and configure_only:
        return False, "Invalid Pulsarr setup phase."

    config_dir = config.get("config_dir") or "/pulsarr"
    config["config_dir"] = config_dir
    data_dir = os.path.join(config_dir, "data")
    db_dir = os.path.join(data_dir, "db")
    logs_dir = os.path.join(data_dir, "logs")
    port_value = str(config.get("port", 3003))
    path_changed = False

    def _rewrite_pulsarr_path(value):
        if isinstance(value, str) and value.startswith("/pulsarr"):
            return value.replace("/pulsarr", config_dir, 1)
        return value

    exclude_dirs = config.get("exclude_dirs", [])
    if exclude_dirs:
        rewritten = [_rewrite_pulsarr_path(path) for path in exclude_dirs]
        if rewritten != exclude_dirs:
            config["exclude_dirs"] = rewritten
            path_changed = True

    if "config_file" in config:
        # Pulsarr stores app state in SQLite; do not expose that DB as editable service config.
        config.pop("config_file", None)
        path_changed = True

    log_file = config.get("log_file")
    new_log_file = _rewrite_pulsarr_path(log_file)
    if new_log_file != log_file:
        config["log_file"] = new_log_file
        path_changed = True

    env = config.get("env", {}) or {}
    env_changed = False
    expected_env = {
        "NODE_ENV": "production",
        "listenPort": port_value,
        "dbPath": os.path.join(db_dir, "pulsarr.db"),
        "allowIframes": "true",
    }
    for key, value in expected_env.items():
        if env.get(key) != value:
            env[key] = value
            env_changed = True
    config["env"] = env
    pulsarr_database = service_postgres_database_name("pulsarr", None, config)
    if apply_service_postgres_config(
        "pulsarr",
        config,
        CONFIG_MANAGER.get("postgres", {}) or {},
        pulsarr_database,
        enabled=service_postgres_enabled(config),
    ):
        env_changed = True

    bun_bin = os.path.join(os.getenv("BUN_INSTALL", "/config/.bun"), "bin", "bun")
    command = config.get("command", [])
    if isinstance(command, list) and command:
        if command[0] in {"bun", "/root/.bun/bin/bun"} or command[0].endswith(
            "/.bun/bin/bun"
        ):
            if command[0] != bun_bin:
                command[0] = bun_bin
                config["command"] = command
                path_changed = True
    elif not command:
        config["command"] = [bun_bin, "run", "--bun", "dist/server.js"]
        path_changed = True

    if not install_only and (env_changed or path_changed):
        CONFIG_MANAGER.save_config(config.get("process_name"))

    for path_to_create in (config_dir, data_dir, db_dir, logs_dir):
        os.makedirs(path_to_create, exist_ok=True)
    _chown_recursive_if_needed(
        config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )

    repo_marker = os.path.join(config_dir, "package.json")
    entry_path = os.path.join(config_dir, "dist", "server.js")
    needs_download = not os.path.isfile(repo_marker)
    if needs_download and configure_only:
        return False, "Pulsarr is not installed."

    if needs_download:
        logger.warning("Pulsarr not found at %s. Downloading...", repo_marker)
        release_version, error = _program_repair_release(config, config_dir, "pulsarr")
        if error:
            return False, error
        exclude_dirs = _update_persistent_excludes(config, config_dir)
        if config.get("clear_on_update"):
            success, error = clear_directory(config_dir, exclude_dirs)
            if not success:
                return False, f"Failed to clear Pulsarr directory: {error}"

        if config.get("branch_enabled"):
            branch = config.get("branch", "master")
            branch_url, zip_folder_name = downloader.get_branch(
                config.get("repo_owner"), config.get("repo_name"), branch
            )
            if not branch_url:
                return False, f"Failed to fetch Pulsarr branch {branch}"
            success, error = downloader.download_and_extract(
                branch_url,
                config_dir,
                zip_folder_name=zip_folder_name,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Pulsarr branch: {error}"
            versions.version_write(
                config.get("process_name"),
                key="pulsarr",
                version_path=os.path.join(config_dir, "version.txt"),
                version=f"branch:{branch}",
            )
        else:
            version_to_write = release_version
            if str(release_version).lower() == "latest":
                latest_version, latest_error = downloader.get_latest_release(
                    config.get("repo_owner"), config.get("repo_name"), nightly=False
                )
                if latest_version:
                    version_to_write = latest_version
                else:
                    logger.warning(
                        "Failed to resolve latest Pulsarr version: %s", latest_error
                    )
            success, error = downloader.download_release_version(
                process_name=config.get("process_name"),
                key="pulsarr",
                repo_owner=config.get("repo_owner"),
                repo_name=config.get("repo_name"),
                release_version=version_to_write,
                target_dir=config_dir,
                exclude_dirs=exclude_dirs,
            )
            if not success:
                return False, f"Failed to download Pulsarr release: {error}"
            versions.version_write(
                config.get("process_name"),
                key="pulsarr",
                version_path=os.path.join(config_dir, "version.txt"),
                version=version_to_write,
            )
        _chown_recursive_or_raise(
            config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

    if config.get("platforms") and not configure_only:
        node_modules_path = os.path.join(config_dir, "node_modules")
        if (
            needs_download
            or not os.path.isdir(node_modules_path)
            or not os.path.isfile(entry_path)
        ):
            success, error = setup_environment(
                process_handler, "pulsarr", config.get("platforms"), config_dir
            )
            if not success:
                return False, f"Failed to set up Pulsarr environment: {error}"

    if install_only:
        return True, None

    migration_script = os.path.join(config_dir, "migrations", "migrate.ts")
    if not os.path.isfile(migration_script):
        return False, f"Pulsarr migration script not found at {migration_script}."

    migration_env = os.environ.copy()
    migration_env.update(config.get("env", {}) or {})
    migration_env["BUN_INSTALL"] = os.getenv("BUN_INSTALL", "/config/.bun")
    migration_env["PATH"] = (
        f"{os.path.dirname(bun_bin)}:{migration_env.get('PATH', '')}"
    )
    logger.info("Running Pulsarr database migrations before startup.")
    started, start_error = process_handler.start_process(
        "bun_migrate",
        config_dir,
        [bun_bin, "run", "--bun", "migrations/migrate.ts"],
        env=migration_env,
    )
    if not started:
        migration_error = (
            start_error
            or process_handler.stderr
            or process_handler.stdout
            or "unknown error"
        )
        return False, f"Pulsarr database migration failed: {migration_error}"
    process_handler.wait("bun_migrate")
    if process_handler.returncode != 0:
        migration_error = (
            process_handler.stderr or process_handler.stdout or "unknown error"
        )
        return False, f"Pulsarr database migration failed: {migration_error}"
    # The migration helper runs under the controller account and can create or
    # replace SQLite/log files beneath an already-correctly-owned data root.
    # A top-level ownership shortcut is therefore insufficient here: normalize
    # the migration-owned descendants before Pulsarr is started as PUID/PGID.
    _chown_recursive_or_raise(
        data_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )

    logger.info("Pulsarr setup complete.")
    return True, None


def _ensure_profilarr_config_override(config_path: str) -> None:
    try:
        with open(config_path, "r") as file:
            content = file.read()
    except OSError:
        return

    if "PROFILARR_CONFIG_DIR" in content:
        return

    updated = content.replace(
        "CONFIG_DIR = '/config'",
        "CONFIG_DIR = os.getenv('PROFILARR_CONFIG_DIR', '/config')",
    )

    if updated == content:
        return

    try:
        with open(config_path, "w") as file:
            file.write(updated)
        logger.info("Patched Profilarr config to support PROFILARR_CONFIG_DIR.")
    except OSError:
        return


def _sync_profilarr_static(
    frontend_dir: str, backend_dir: str
) -> tuple[bool, str | None]:
    dist_dir = os.path.join(frontend_dir, "dist")
    static_dir = os.path.join(backend_dir, "app", "static")
    if not os.path.isdir(dist_dir):
        return False, f"Profilarr frontend build output not found at {dist_dir}"
    try:
        if os.path.isdir(static_dir):
            shutil.rmtree(static_dir)
        shutil.copytree(dist_dir, static_dir)
        return True, None
    except Exception as exc:
        return False, f"Failed to sync Profilarr static assets: {exc}"


def _patch_profilarr_requirements(backend_dir: str) -> None:
    req_path = os.path.join(backend_dir, "requirements.txt")
    if not os.path.isfile(req_path):
        return

    # Profilarr pins PyYAML==5.4.1, which fails to build on Python 3.11+.
    if sys.version_info < (3, 11):
        return

    try:
        with open(req_path, "r") as file:
            content = file.read()
    except OSError:
        return

    if "PyYAML==5.4.1" not in content:
        return

    updated = content.replace("PyYAML==5.4.1", "PyYAML==6.0.1")
    if updated == content:
        return

    try:
        with open(req_path, "w") as file:
            file.write(updated)
        logger.info("Patched Profilarr requirements.txt to use PyYAML==6.0.1.")
    except OSError:
        return


def _ensure_profilarr_deno(config_dir: str) -> tuple[str | None, str | None]:
    from utils.profilarr_settings import profilarr_deno_version

    try:
        deno_version = profilarr_deno_version(config_dir)
    except RuntimeError as exc:
        return None, str(exc)

    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        deno_arch = "x86_64-unknown-linux-gnu"
    elif machine in {"aarch64", "arm64"}:
        deno_arch = "aarch64-unknown-linux-gnu"
    else:
        return None, f"Profilarr v2 is not supported on architecture {machine}."

    runtime_dir = os.path.join("/config/.deno", deno_version, deno_arch)
    deno_bin = os.path.join(runtime_dir, "deno")
    if os.path.isfile(deno_bin):
        try:
            result = subprocess.run(
                [deno_bin, "--version"], capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0 and result.stdout.startswith(
                f"deno {deno_version}"
            ):
                return deno_bin, None
        except (OSError, subprocess.SubprocessError):
            pass

    download_url = (
        "https://github.com/denoland/deno/releases/download/"
        f"v{deno_version}/deno-{deno_arch}.zip"
    )
    logger.info("Downloading Deno %s for Profilarr v2.", deno_version)
    try:
        response = requests.get(download_url, timeout=120)
        response.raise_for_status()
        with tempfile.TemporaryDirectory(prefix="profilarr-deno-") as temp_dir:
            archive_path = os.path.join(temp_dir, "deno.zip")
            with open(archive_path, "wb") as handle:
                handle.write(response.content)
            with zipfile.ZipFile(archive_path) as archive:
                member = archive.getinfo("deno")
                extracted = archive.extract(member, temp_dir)
            os.makedirs(runtime_dir, exist_ok=True)
            staged_bin = f"{deno_bin}.tmp"
            shutil.copy2(extracted, staged_bin)
            os.chmod(staged_bin, 0o755)
            os.replace(staged_bin, deno_bin)
    except (OSError, requests.RequestException, zipfile.BadZipFile, KeyError) as exc:
        return None, f"Failed to install Deno {deno_version}: {exc}"

    return deno_bin, None


def _run_profilarr_build_step(
    process_handler, name: str, config_dir: str, command: list[str], env: dict
) -> tuple[bool, str | None]:
    success, error = process_handler.start_process(name, config_dir, command, env=env)
    if not success:
        return False, error or f"{name} failed to start"
    process_handler.wait(name)
    if process_handler.returncode != 0:
        detail = process_handler.stderr or process_handler.stdout or "unknown error"
        return False, f"{name} failed: {detail}"
    return True, None


def _write_profilarr_v2_build_info(
    config_dir: str, version_marker: str, commit_sha: str | None, channel: str
) -> tuple[bool, str | None]:
    build_path = os.path.join(config_dir, "src", "lib", "shared", "build.ts")
    version = str(version_marker or "dev").removeprefix("v")
    commit = commit_sha[:7] if commit_sha else None
    built_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    content = (
        "// Generated by DUMB during the Profilarr v2 build.\n"
        "export type Channel = 'stable' | 'develop' | 'dev';\n\n"
        "export interface BuildInfo {\n"
        "\treadonly version: string;\n"
        "\treadonly channel: Channel;\n"
        "\treadonly commit: string | null;\n"
        "\treadonly builtAt: string | null;\n"
        "}\n\n"
        "export const build: BuildInfo = {\n"
        f"\tversion: {json.dumps(version)},\n"
        f"\tchannel: {json.dumps(channel)},\n"
        f"\tcommit: {json.dumps(commit)},\n"
        f"\tbuiltAt: {json.dumps(built_at)}\n"
        "};\n"
    )
    try:
        with open(build_path, "w", encoding="utf-8") as handle:
            handle.write(content)
    except OSError as exc:
        return False, f"Failed to stamp Profilarr v2 build metadata: {exc}"
    return True, None


def _build_profilarr_v2(
    process_handler,
    config_dir: str,
    version_marker: str,
    commit_sha: str | None,
    channel: str,
) -> tuple[bool, str | None]:
    deno_bin, error = _ensure_profilarr_deno(config_dir)
    if not deno_bin:
        return False, error

    success, error = _write_profilarr_v2_build_info(
        config_dir, version_marker, commit_sha, channel
    )
    if not success:
        return False, error

    machine = platform.machine().lower()
    deno_target = (
        "aarch64-unknown-linux-gnu"
        if machine in {"aarch64", "arm64"}
        else "x86_64-unknown-linux-gnu"
    )
    build_dir = os.path.join(config_dir, "dist", "build")
    runtime_dir = os.path.join(config_dir, "runtime")
    deno_cache = shared_cache_path("deno", platform.machine(), "cache")
    _prepare_shared_build_cache(deno_cache)
    env = os.environ.copy()
    env.update(
        {
            "APP_BASE_PATH": build_dir,
            "DENO_DIR": deno_cache,
            "DENO_NO_UPDATE_CHECK": "1",
            "HOME": config_dir,
            "VITE_PLATFORM": (
                "docker-arm64" if deno_target.startswith("aarch64") else "docker-amd64"
            ),
            "VITE_CHANNEL": channel,
        }
    )

    uses_jsonc_manifest = os.path.isfile(os.path.join(config_dir, "deno.jsonc"))
    install_command = (
        [deno_bin, "ci"]
        if uses_jsonc_manifest
        else [deno_bin, "install", "--node-modules-dir"]
    )
    vite_specifier = "vite" if uses_jsonc_manifest else "npm:vite"

    success, error = _run_profilarr_build_step(
        process_handler,
        "profilarr_deno_install",
        config_dir,
        install_command,
        env,
    )
    if not success:
        return False, error
    success, error = _run_profilarr_build_step(
        process_handler,
        "profilarr_v2_build",
        config_dir,
        [deno_bin, "run", "-A", vite_specifier, "build"],
        env,
    )
    if not success:
        return False, error

    compiled_bin = os.path.join(build_dir, "profilarr")
    success, error = _run_profilarr_build_step(
        process_handler,
        "profilarr_v2_compile",
        config_dir,
        [
            deno_bin,
            "compile",
            "--no-check",
            "--allow-net",
            "--allow-read",
            "--allow-write",
            "--allow-env",
            "--allow-ffi",
            "--allow-run",
            "--allow-sys",
            "--target",
            deno_target,
            "--output",
            compiled_bin,
            os.path.join(build_dir, "mod.ts"),
        ],
        env,
    )
    if not success:
        return False, error

    try:
        if os.path.isdir(runtime_dir):
            shutil.rmtree(runtime_dir)
        os.makedirs(runtime_dir, exist_ok=True)
        shutil.copy2(compiled_bin, os.path.join(runtime_dir, "profilarr"))
        shutil.copy2(
            os.path.join(build_dir, "server.js"),
            os.path.join(runtime_dir, "server.js"),
        )
        shutil.copytree(
            os.path.join(build_dir, "static"), os.path.join(runtime_dir, "static")
        )
        os.chmod(os.path.join(runtime_dir, "profilarr"), 0o755)
    except OSError as exc:
        return False, f"Failed to stage Profilarr v2 runtime: {exc}"
    return True, None


def _profilarr_sqlite_library_path() -> str | None:
    machine = platform.machine().lower()
    arch = None
    if machine in {"x86_64", "amd64"}:
        arch = "x86_64"
    elif machine in {"aarch64", "arm64"}:
        arch = "aarch64"
    if not arch:
        return None
    candidate = f"/usr/lib/{arch}-linux-gnu/libsqlite3.so.0"
    return candidate if os.path.exists(candidate) else None


def _navidrome_launch_configuration(config):
    from utils.user_management import NETWORK_FILESYSTEM_TYPES, _filesystem_type

    launch = navidrome_launch_config(config)
    database_path = navidrome_database_path(launch)
    paths = [launch["data_dir"]]
    if database_path is not None:
        try:
            resolved_database_path = database_path.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            raise NavidromeConfigurationError(
                "Cannot safely resolve Navidrome's SQLite database location."
            ) from error
        for field in ("runtime_dir", "music_folder"):
            protected_directory = Path(launch[field]).resolve(strict=False)
            if (
                resolved_database_path == protected_directory
                or resolved_database_path.is_relative_to(protected_directory)
                or protected_directory.is_relative_to(resolved_database_path)
            ):
                raise NavidromeConfigurationError(
                    "Navidrome's SQLite database must be separate from its application runtime and music library."
                )
        paths.append(str(resolved_database_path.parent))
    for path in paths:
        filesystem = _filesystem_type(path)
        if (
            filesystem in NETWORK_FILESYSTEM_TYPES
            or filesystem == "smbfs"
            or (filesystem or "").startswith("fuse.")
        ):
            raise NavidromeConfigurationError(
                "Navidrome SQLite storage must use a local filesystem; select a local data directory and database path instead of network storage."
            )
    return launch


def setup_navidrome(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    del process_handler
    config = CONFIG_MANAGER.get("navidrome")
    if not config:
        return False, "Navidrome configuration not found."
    if remove_public_navidrome_key(config):
        try:
            CONFIG_MANAGER.save_config(config.get("process_name") or "Navidrome")
        except Exception as error:
            return (
                False,
                f"Could not remove PasswordEncryptionKey from public service config: {error}",
            )
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Navidrome setup phase."
    try:
        launch = _navidrome_launch_configuration(config)
        selector = navidrome_install_selector(config)
        runtime = launch["runtime_dir"]
        matches = navidrome_runtime_ready(runtime) and (
            navidrome_runtime_matches_selection(runtime, selector)
        )
        if configure_only and not matches:
            return False, (
                "Navidrome runtime is missing or does not match the selected release; "
                "run the install phase before configuration."
            )
        if not install_only:
            if not os.path.isdir(launch["music_folder"]):
                return False, (
                    f"Navidrome MusicFolder {launch['music_folder']} does not exist. "
                    "Create or mount the music directory, or choose another MusicFolder."
                )
            validate_navidrome_storage_paths(launch)
            os.makedirs(launch["config_dir"], exist_ok=True)
            os.makedirs(launch["data_dir"], exist_ok=True)
            launch_env = dict(launch["env"])
            ensure_navidrome_password_key(
                launch["config_dir"],
                launch["data_dir"],
                env=launch_env,
                uid=CONFIG_MANAGER.get("puid"),
                gid=CONFIG_MANAGER.get("pgid"),
                runtime_dir=launch["runtime_dir"],
                music_folder=launch["music_folder"],
            )
            _chown_recursive_if_needed(
                launch["data_dir"],
                CONFIG_MANAGER.get("puid"),
                CONFIG_MANAGER.get("pgid"),
            )
        if not matches:
            with _get_install_lock("navidrome"):
                install_navidrome_runtime(config)
        if install_only:
            return True, None

        previous = copy.deepcopy(config)
        ensure_navidrome_password_key(
            launch["config_dir"],
            launch["data_dir"],
            env=launch_env,
            uid=CONFIG_MANAGER.get("puid"),
            gid=CONFIG_MANAGER.get("pgid"),
            runtime_dir=launch["runtime_dir"],
            music_folder=launch["music_folder"],
        )
        launch["env"] = launch_env
        config.update(launch)
        try:
            CONFIG_MANAGER.save_config(config.get("process_name") or "Navidrome")
        except Exception:
            config.clear()
            config.update(previous)
            env = config.get("env")
            if isinstance(env, dict):
                env.pop("ND_PASSWORDENCRYPTIONKEY", None)
            raise
    except (NavidromeConfigurationError, NavidromeInstallError, OSError) as error:
        return False, str(error)
    logger.info("Navidrome setup complete.")
    return True, None


def setup_kavita(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    del process_handler
    config = CONFIG_MANAGER.get("kavita")
    if not config:
        return False, "Kavita configuration not found."
    if not config.get("enabled"):
        return True, None
    if install_only and configure_only:
        return False, "Invalid Kavita setup phase."

    try:
        launch = _kavita_launch_configuration(config)
        selector = kavita_install_selector(config)
        runtime = launch["runtime_dir"]
        data_dir = launch["data_dir"]
        try:
            service_uid = int(CONFIG_MANAGER.get("puid"))
            service_gid = int(CONFIG_MANAGER.get("pgid"))
        except (TypeError, ValueError):
            service_uid = service_gid = None
        matches = kavita_runtime_ready(
            runtime,
            data_dir,
            service_uid=service_uid,
            service_gid=service_gid,
        ) and (
            kavita_runtime_matches_selection(
                runtime,
                selector,
                data_dir,
                service_uid=service_uid,
                service_gid=service_gid,
            )
        )
        if configure_only and not matches:
            return False, (
                "Kavita runtime is missing or does not match the selected release; "
                "run the install phase before configuration."
            )
        if not install_only:
            ensure_private_kavita_data_dir(launch)
        if not matches:
            with _get_install_lock("kavita"):
                install_kavita_runtime(
                    config, service_uid=service_uid, service_gid=service_gid
                )
        if install_only:
            return True, None

        sync_kavita_appsettings(data_dir, launch["port"], runtime)
        _chown_recursive_if_needed(
            data_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

        previous = copy.deepcopy(config)
        config.update(launch)
        try:
            CONFIG_MANAGER.save_config(config.get("process_name") or "Kavita")
        except Exception:
            config.clear()
            config.update(previous)
            raise
    except (KavitaConfigurationError, KavitaInstallError, OSError) as error:
        return False, str(error)
    logger.info("Kavita setup complete.")
    return True, None


def _kavita_launch_configuration(config):
    from utils.user_management import _filesystem_type

    launch = kavita_launch_config(config)
    filesystem = _filesystem_type(launch["data_dir"])
    if filesystem in {"nfs", "nfs4", "cifs", "smb3", "smbfs"}:
        raise KavitaConfigurationError(
            "Kavita SQLite data_dir must use a local filesystem; "
            "select a local state directory instead of NFS or SMB."
        )
    return launch


def setup_profilarr(
    process_handler, install_only: bool = False, configure_only: bool = False
):
    from utils.profilarr_settings import (
        detect_profilarr_layout,
        profilarr_v2_runtime_environment,
        profilarr_runtime_ready,
        validate_profilarr_layout,
    )

    config = CONFIG_MANAGER.get("profilarr", {})
    if not config:
        return False, "Profilarr configuration not found."

    instances = config.get("instances", {})
    if not instances:
        logger.info("No Profilarr instances configured.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid Profilarr setup phase."

    for instance_name, instance in instances.items():
        if not instance.get("enabled", False):
            logger.debug("Skipping disabled Profilarr instance: %s", instance_name)
            continue

        instance_config_dir = (
            instance.get("config_dir") or f"/profilarr/{instance_name.lower()}"
        )
        instance["config_dir"] = instance_config_dir
        config_changed = False

        def _rewrite_profilarr_path(value):
            if isinstance(value, str) and value.startswith("/profilarr/default"):
                return value.replace("/profilarr/default", instance_config_dir, 1)
            return value

        exclude_dirs = instance.get("exclude_dirs", [])
        if exclude_dirs:
            rewritten = [_rewrite_profilarr_path(path) for path in exclude_dirs]
            if rewritten != exclude_dirs:
                instance["exclude_dirs"] = rewritten
                config_changed = True

        log_file = instance.get("log_file")
        new_log_file = _rewrite_profilarr_path(log_file)
        if new_log_file != log_file:
            instance["log_file"] = new_log_file
            config_changed = True

        backend_dir = os.path.join(instance_config_dir, "backend")
        frontend_dir = os.path.join(instance_config_dir, "frontend")
        config_root = os.path.join(instance_config_dir, "config")

        os.makedirs(instance_config_dir, exist_ok=True)
        os.makedirs(config_root, exist_ok=True)
        log_dir = os.path.join(config_root, "log")
        os.makedirs(log_dir, exist_ok=True)
        _chown_recursive_if_needed(
            instance_config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        _chown_recursive_if_needed(
            config_root, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        _chown_recursive_if_needed(
            log_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

        installed_layout = detect_profilarr_layout(instance_config_dir)
        installed_marker = versions.read_version_marker(instance_config_dir)
        desired_marker = installed_marker
        source_commit = None
        source_kind = "release"
        download_details = None

        if not configure_only:
            commit_sha, commit_error = _normalize_commit_sha(instance.get("commit_sha"))
            if commit_error:
                return False, commit_error
            if commit_sha:
                source_kind = "commit"
                source_commit = commit_sha
                desired_marker = f"commit-{commit_sha[:12]}"
                source_url, zip_folder_name = downloader.get_commit(
                    instance.get("repo_owner"), instance.get("repo_name"), commit_sha
                )
                if not source_url:
                    return False, zip_folder_name
                download_details = ("archive", source_url, zip_folder_name)
            elif instance.get("branch_enabled"):
                source_kind = "branch"
                branch = str(instance.get("branch") or "main").strip() or "main"
                source_url, zip_folder_name = downloader.get_branch(
                    instance.get("repo_owner"), instance.get("repo_name"), branch
                )
                if not source_url:
                    return False, zip_folder_name
                source_commit, sha_error = downloader.get_ref_commit_sha(
                    instance.get("repo_owner"), instance.get("repo_name"), branch
                )
                if not source_commit and sha_error:
                    logger.warning(
                        "Unable to resolve Profilarr branch head for %s: %s",
                        branch,
                        sha_error,
                    )
                desired_marker = (
                    f"{branch}-{source_commit[:8]}"
                    if source_commit
                    else f"branch:{branch}"
                )
                download_details = ("archive", source_url, zip_folder_name)
            else:
                checked = reviewed_release(instance.get("process_name"))
                if checked:
                    release_version = desired_marker = checked
                else:
                    release_version, desired_marker = (
                        versions.resolve_profilarr_release_version(instance)
                    )
                if release_version.lower() == "latest":
                    return False, "Failed to resolve the latest Profilarr release."
                requested = str(instance.get("release_version") or "latest").strip()
                if requested.lower() == "latest" and retain_installed_major(
                    instance.get("process_name"), installed_marker, desired_marker
                ):
                    release_version = desired_marker = installed_marker
                source_commit, _ = downloader.get_ref_commit_sha(
                    instance.get("repo_owner"),
                    instance.get("repo_name"),
                    release_version,
                )
                download_details = ("release", release_version, None)

        needs_download = installed_layout is None or (
            not configure_only and installed_marker != desired_marker
        )
        if needs_download and configure_only:
            return False, f"Profilarr instance {instance_name} not installed."

        if needs_download:
            logger.warning(
                "Installing Profilarr instance %s into %s.",
                instance_name,
                instance_config_dir,
            )
            exclude_dirs = _update_persistent_excludes(instance, instance_config_dir)
            if instance.get("clear_on_update"):
                success, error = clear_directory(instance_config_dir, exclude_dirs)
                if not success:
                    return False, f"Failed to clear directory: {error}"

            download_kind, source_ref, zip_folder_name = download_details
            if download_kind == "archive":
                success, error = downloader.download_and_extract(
                    source_ref,
                    instance_config_dir,
                    zip_folder_name=zip_folder_name,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download Profilarr source: {error}"
            else:
                success, error = downloader.download_release_version(
                    process_name=instance.get("process_name"),
                    key="profilarr",
                    repo_owner=instance.get("repo_owner"),
                    repo_name=instance.get("repo_name"),
                    release_version=source_ref,
                    target_dir=instance_config_dir,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download Profilarr release: {error}"

            versions.version_write(
                instance.get("process_name"),
                key="profilarr",
                version_path=os.path.join(instance_config_dir, "version.txt"),
                version=desired_marker,
            )

            _chown_recursive_if_needed(
                instance_config_dir,
                CONFIG_MANAGER.get("puid"),
                CONFIG_MANAGER.get("pgid"),
            )

        layout, error = validate_profilarr_layout(instance_name, instance_config_dir)
        if not layout:
            return False, error

        port_value = str(instance.get("port", 6868))
        instance_env = dict(instance.get("env") or {})
        if layout == "v1":
            config_py = os.path.join(backend_dir, "app", "config", "config.py")
            _ensure_profilarr_config_override(config_py)
            _patch_profilarr_requirements(backend_dir)
            expected_command = [
                os.path.join(backend_dir, "venv", "bin", "gunicorn"),
                "--chdir",
                backend_dir,
                "--bind",
                f"0.0.0.0:{port_value}",
                "--timeout",
                "600",
                "app.main:create_app()",
            ]
            if instance.get("command") != expected_command:
                instance["command"] = expected_command
                config_changed = True
            for env_key in (
                "APP_BASE_PATH",
                "PORT",
                "HOST",
                "DENO_SQLITE_PATH",
                "HOME",
                "XDG_CACHE_HOME",
                "DENO_DIR",
                "DENO_NO_UPDATE_CHECK",
            ):
                if env_key in instance_env:
                    instance_env.pop(env_key)
                    config_changed = True
            legacy_env = {
                "PROFILARR_CONFIG_DIR": config_root,
                "PYTHONPATH": backend_dir,
                "FLASK_ENV": "production",
            }
            for env_key, value in legacy_env.items():
                if instance_env.get(env_key) != value:
                    instance_env[env_key] = value
                    config_changed = True

            if not configure_only and (
                needs_download or not profilarr_runtime_ready(instance_config_dir)
            ):
                success, error = setup_environment(
                    process_handler,
                    "profilarr",
                    instance.get("platforms") or ["python", "pnpm"],
                    instance_config_dir,
                    platform_dirs={"python": backend_dir, "pnpm": frontend_dir},
                )
                if not success:
                    return (
                        False,
                        f"Failed to set up Profilarr v1 instance {instance_name}: {error}",
                    )
                success, error = _sync_profilarr_static(frontend_dir, backend_dir)
                if not success:
                    return False, error
                _chown_recursive_if_needed(
                    backend_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
                )
        else:
            runtime_bin = os.path.join(instance_config_dir, "runtime", "profilarr")
            expected_command = [runtime_bin]
            if instance.get("command") != expected_command:
                instance["command"] = expected_command
                config_changed = True
            for env_key in ("PROFILARR_CONFIG_DIR", "PYTHONPATH", "FLASK_ENV"):
                if env_key in instance_env:
                    instance_env.pop(env_key)
                    config_changed = True
            sqlite_library = _profilarr_sqlite_library_path()
            v2_env = profilarr_v2_runtime_environment(
                config_root, port_value, sqlite_library
            )
            for env_key in (
                "APP_BASE_PATH",
                "PORT",
                "HOST",
                "DENO_SQLITE_PATH",
                "HOME",
                "XDG_CACHE_HOME",
                "DENO_DIR",
                "DENO_NO_UPDATE_CHECK",
            ):
                if env_key not in v2_env and env_key in instance_env:
                    instance_env.pop(env_key)
                    config_changed = True
            for env_key, value in v2_env.items():
                if instance_env.get(env_key) != value:
                    instance_env[env_key] = value
                    config_changed = True
            for directory in (
                "data",
                "logs",
                "backups",
                "databases",
                ".cache",
                ".deno",
            ):
                directory_path = os.path.join(config_root, directory)
                os.makedirs(directory_path, exist_ok=True)
                _chown_recursive_if_needed(
                    directory_path,
                    CONFIG_MANAGER.get("puid"),
                    CONFIG_MANAGER.get("pgid"),
                )

            if not configure_only and (
                needs_download or not profilarr_runtime_ready(instance_config_dir)
            ):
                channel = "stable" if source_kind == "release" else "develop"
                success, error = _build_profilarr_v2(
                    process_handler,
                    instance_config_dir,
                    desired_marker or installed_marker or "dev",
                    source_commit,
                    channel,
                )
                if not success:
                    return False, f"Failed to build Profilarr v2: {error}"
                _chown_recursive_if_needed(
                    os.path.join(instance_config_dir, "runtime"),
                    CONFIG_MANAGER.get("puid"),
                    CONFIG_MANAGER.get("pgid"),
                )

        instance["env"] = instance_env
        if config_changed:
            CONFIG_MANAGER.save_config(instance.get("process_name"))

        if install_only:
            continue

        try:
            from utils.profilarr_settings import sync_profilarr_arr_configs

            success, error = sync_profilarr_arr_configs(instance)
            if not success and error:
                logger.warning(
                    "Profilarr auto-link failed for %s: %s",
                    instance_name,
                    error,
                )
        except Exception as exc:
            logger.warning(
                "Profilarr auto-link raised an exception for %s: %s",
                instance_name,
                exc,
            )

    logger.info("Profilarr setup complete.")
    return True, None


def _patch_neutarr_settings_manager(instance_config_dir: str) -> None:
    """Patch NeutArr's settings_manager.py to respect NEUTARR_CONFIG_DIR env var.

    Older NeutArr releases (and the current published release) have a hardcoded
    ``SETTINGS_DIR = pathlib.Path("/config")`` line.  DUMB injects
    ``NEUTARR_CONFIG_DIR`` into the subprocess env so that each NeutArr instance
    gets its own config directory.  This patch makes the running code honour that
    env var, idempotently.
    """
    sm_path = os.path.join(instance_config_dir, "src", "primary", "settings_manager.py")
    if not os.path.isfile(sm_path):
        return
    try:
        with open(sm_path, "r") as fh:
            content = fh.read()

        old_line = 'SETTINGS_DIR = pathlib.Path("/config")'
        new_line = 'SETTINGS_DIR = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config"))'

        if old_line not in content:
            return  # Already patched or different version

        content = content.replace(old_line, new_line, 1)
        with open(sm_path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr settings_manager.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr settings_manager.py: %s", exc)


def _patch_neutarr_stats_manager(instance_config_dir: str) -> None:
    """Patch NeutArr's stats_manager.py to store tally data under NEUTARR_CONFIG_DIR.

    Older releases have ``"/config/tally"`` hardcoded as the first candidate in
    ``STATS_DIRS``.  This patch replaces it with an os.environ.get() call so the
    tally directory follows the instance's config root, idempotently.
    """
    sm_path = os.path.join(instance_config_dir, "src", "primary", "stats_manager.py")
    if not os.path.isfile(sm_path):
        return
    try:
        with open(sm_path, "r") as fh:
            content = fh.read()

        old_line = '    "/config/tally",  # Docker default'
        new_line = '    os.path.join(os.environ.get("NEUTARR_CONFIG_DIR", "/config"), "tally"),  # Env-controlled or Docker default'

        if old_line not in content:
            return  # Already patched or different version

        content = content.replace(old_line, new_line, 1)
        with open(sm_path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr stats_manager.py to use NEUTARR_CONFIG_DIR for tally."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr stats_manager.py: %s", exc)


def _patch_neutarr_keys_manager(instance_config_dir: str) -> None:
    """Patch NeutArr's keys_manager.py to respect NEUTARR_CONFIG_DIR env var."""
    km_path = os.path.join(instance_config_dir, "src", "primary", "keys_manager.py")
    if not os.path.isfile(km_path):
        return
    try:
        with open(km_path, "r") as fh:
            content = fh.read()

        old_line = 'SETTINGS_DIR = pathlib.Path("/config")'
        new_line = 'SETTINGS_DIR = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config"))'

        if old_line not in content:
            return  # Already patched or different version

        content = content.replace(old_line, new_line, 1)
        with open(km_path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr keys_manager.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr keys_manager.py: %s", exc)


def _patch_neutarr_auth(instance_config_dir: str) -> None:
    """Patch NeutArr's auth.py USERS_FILE to respect NEUTARR_CONFIG_DIR env var."""
    auth_path = os.path.join(instance_config_dir, "src", "primary", "auth.py")
    if not os.path.isfile(auth_path):
        return
    try:
        with open(auth_path, "r") as fh:
            content = fh.read()

        old_line = 'USERS_FILE = Path("/config/users.json")'
        new_line = 'USERS_FILE = Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config")) / "users.json"'

        if old_line not in content:
            return  # Already patched or different version

        content = content.replace(old_line, new_line, 1)
        with open(auth_path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr auth.py to use NEUTARR_CONFIG_DIR for users.json.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr auth.py: %s", exc)


def _patch_neutarr_history_manager(instance_config_dir: str) -> None:
    """Patch NeutArr's history_manager.py to respect NEUTARR_CONFIG_DIR env var."""
    hm_path = os.path.join(instance_config_dir, "src", "primary", "history_manager.py")
    if not os.path.isfile(hm_path):
        return
    try:
        with open(hm_path, "r") as fh:
            content = fh.read()

        changed = False

        old1 = 'HISTORY_BASE_PATH = pathlib.Path("/config/history")'
        new1 = 'HISTORY_BASE_PATH = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config")) / "history"'
        if old1 in content:
            content = content.replace(old1, new1, 1)
            changed = True

        old2 = '            instances_dir = pathlib.Path("/config") / app_type'
        new2 = '            instances_dir = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config")) / app_type'
        if old2 in content:
            content = content.replace(old2, new2, 1)
            changed = True

        if not changed:
            return  # Already patched or different version

        with open(hm_path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr history_manager.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr history_manager.py: %s", exc)


def _patch_neutarr_state(instance_config_dir: str) -> None:
    """Patch NeutArr's state.py to use NEUTARR_CONFIG_DIR instead of CONFIG_DIR env var."""
    path = os.path.join(instance_config_dir, "src", "primary", "state.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = 'CONFIG_DIR = os.environ.get("CONFIG_DIR", "/config")'
        new = 'CONFIG_DIR = os.environ.get("NEUTARR_CONFIG_DIR", "/config")'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr state.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr state.py: %s", exc)


def _patch_neutarr_logger(instance_config_dir: str) -> None:
    """Patch NeutArr's utils/logger.py LOG_DIR to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(instance_config_dir, "src", "primary", "utils", "logger.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = 'LOG_DIR = pathlib.Path("/config/logs")  # Changed path'
        new = 'LOG_DIR = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config")) / "logs"'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr utils/logger.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr utils/logger.py: %s", exc)


def _patch_neutarr_scheduler_engine(instance_config_dir: str) -> None:
    """Patch NeutArr's scheduler_engine.py to use NEUTARR_CONFIG_DIR env var throughout."""
    path = os.path.join(instance_config_dir, "src", "primary", "scheduler_engine.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()

        changed = False

        # Fix SCHEDULE_DIR constant and inject _CONFIG_DIR helper
        old_sched = 'SCHEDULE_DIR = "/config/scheduler"'
        new_sched = (
            'SCHEDULE_DIR = os.path.join(os.environ.get("NEUTARR_CONFIG_DIR", "/config"), "scheduler")\n'
            '_CONFIG_DIR = os.environ.get("NEUTARR_CONFIG_DIR", "/config")'
        )
        if old_sched in content:
            content = content.replace(old_sched, new_sched, 1)
            changed = True

        # Fix per-app config file references: f"/config/{app}.json"
        old_app = 'f"/config/{app}.json"'
        new_app = 'f"{_CONFIG_DIR}/{app}.json"'
        if old_app in content:
            content = content.replace(old_app, new_app)
            changed = True

        # Fix per-app_type config file references: f"/config/{app_type}.json"
        old_app_type = 'f"/config/{app_type}.json"'
        new_app_type = 'f"{_CONFIG_DIR}/{app_type}.json"'
        if old_app_type in content:
            content = content.replace(old_app_type, new_app_type)
            changed = True

        if not changed:
            return
        with open(path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr scheduler_engine.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr scheduler_engine.py: %s", exc)


def _patch_neutarr_scheduler_routes(instance_config_dir: str) -> None:
    """Patch NeutArr's routes/scheduler_routes.py CONFIG_DIR to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(
        instance_config_dir, "src", "primary", "routes", "scheduler_routes.py"
    )
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = 'CONFIG_DIR = "/config/scheduler"'
        new = 'CONFIG_DIR = os.path.join(os.environ.get("NEUTARR_CONFIG_DIR", "/config"), "scheduler")'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr routes/scheduler_routes.py to use NEUTARR_CONFIG_DIR."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr routes/scheduler_routes.py: %s", exc)


def _patch_neutarr_swaparr(instance_config_dir: str) -> None:
    """Patch NeutArr's swaparr files to use NEUTARR_CONFIG_DIR instead of CONFIG_DIR env var."""
    targets = [
        os.path.join(instance_config_dir, "src", "primary", "apps", "swaparr.py"),
        os.path.join(
            instance_config_dir, "src", "primary", "apps", "swaparr_routes.py"
        ),
        os.path.join(
            instance_config_dir, "src", "primary", "apps", "swaparr", "handler.py"
        ),
    ]
    old = 'os.getenv("CONFIG_DIR", "/config")'
    new = 'os.getenv("NEUTARR_CONFIG_DIR", "/config")'
    for path in targets:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r") as fh:
                content = fh.read()
            if old not in content:
                continue
            content = content.replace(old, new)
            with open(path, "w") as fh:
                fh.write(content)
            logger.info("Patched %s to use NEUTARR_CONFIG_DIR.", os.path.basename(path))
        except Exception as exc:
            logger.warning("Failed to patch %s: %s", os.path.basename(path), exc)


def _patch_neutarr_instance_list_generator(instance_config_dir: str) -> None:
    """Patch NeutArr's instance_list_generator.py config_dir to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(
        instance_config_dir, "src", "primary", "utils", "instance_list_generator.py"
    )
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = '    config_dir = Path("/config")'
        new = '    config_dir = Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config"))'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr instance_list_generator.py to use NEUTARR_CONFIG_DIR."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr instance_list_generator.py: %s", exc)


def _patch_neutarr_app(instance_config_dir: str) -> None:
    """Patch NeutArr's app.py migrate_settings() to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(instance_config_dir, "src", "primary", "app.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()

        changed = False

        # Ensure `import os` is present
        if "import os\n" not in content and "\nimport os\n" not in content:
            content = content.replace(
                "import logging\n", "import logging\nimport os\n", 1
            )
            changed = True

        old = '    SETTINGS_DIR = pathlib.Path("/config")'
        new = '    SETTINGS_DIR = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config"))'
        if old in content:
            content = content.replace(old, new, 1)
            changed = True

        if not changed:
            return
        with open(path, "w") as fh:
            fh.write(content)
        logger.info("Patched NeutArr app.py to use NEUTARR_CONFIG_DIR.")
    except Exception as exc:
        logger.warning("Failed to patch NeutArr app.py: %s", exc)


def _patch_neutarr_background(instance_config_dir: str) -> None:
    """Patch NeutArr's background.py reset file paths to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(instance_config_dir, "src", "primary", "background.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = 'f"/config/reset/{app_type}.reset"'
        new = 'os.path.join(os.environ.get("NEUTARR_CONFIG_DIR", "/config"), "reset", f"{app_type}.reset")'
        if old not in content:
            return
        content = content.replace(old, new)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr background.py to use NEUTARR_CONFIG_DIR for reset files."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr background.py: %s", exc)


def _patch_neutarr_web_server(instance_config_dir: str) -> None:
    """Patch NeutArr's web_server.py reset_dir to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(instance_config_dir, "src", "primary", "web_server.py")
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = '        reset_dir = "/config/reset"\n        import os\n'
        new = '        import os\n        reset_dir = os.path.join(os.environ.get("NEUTARR_CONFIG_DIR", "/config"), "reset")\n'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr web_server.py to use NEUTARR_CONFIG_DIR for reset_dir."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr web_server.py: %s", exc)


def _patch_neutarr_migrate_settings(instance_config_dir: str) -> None:
    """Patch NeutArr's utils/migrate_settings.py to use NEUTARR_CONFIG_DIR env var."""
    path = os.path.join(
        instance_config_dir, "src", "primary", "utils", "migrate_settings.py"
    )
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r") as fh:
            content = fh.read()
        old = 'SETTINGS_DIR = pathlib.Path("/config")'
        new = 'SETTINGS_DIR = pathlib.Path(os.environ.get("NEUTARR_CONFIG_DIR", "/config"))'
        if old not in content:
            return
        content = content.replace(old, new, 1)
        with open(path, "w") as fh:
            fh.write(content)
        logger.info(
            "Patched NeutArr utils/migrate_settings.py to use NEUTARR_CONFIG_DIR."
        )
    except Exception as exc:
        logger.warning("Failed to patch NeutArr utils/migrate_settings.py: %s", exc)


def setup_neutarr(
    process_handler,
    install_only: bool = False,
    configure_only: bool = False,
    target_instance_name: str | None = None,
):
    config = CONFIG_MANAGER.get("neutarr", {})
    if not config:
        return False, "NeutArr configuration not found."

    instances = config.get("instances", {})
    if not instances:
        logger.info("No NeutArr instances configured.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid NeutArr setup phase."

    for instance_name, instance in instances.items():
        if target_instance_name and instance_name != target_instance_name:
            continue

        if not instance.get("enabled", False):
            logger.debug("Skipping disabled NeutArr instance: %s", instance_name)
            continue

        instance_config_dir = (
            instance.get("config_dir") or f"/neutarr/{instance_name.lower()}"
        )
        instance["config_dir"] = instance_config_dir
        version_marker_path = os.path.join(instance_config_dir, "version.txt")
        path_changed = False

        def _write_neutarr_version_marker(force_refresh: bool = False) -> None:
            if not force_refresh and os.path.isfile(version_marker_path):
                return

            if instance.get("branch_enabled"):
                branch_name = (instance.get("branch") or "main").strip() or "main"
                branch_sha = None
                try:
                    headers = downloader.get_headers()
                    branch_ref = urllib.parse.quote(branch_name, safe="")
                    api_url = f"https://api.github.com/repos/{instance.get('repo_owner')}/{instance.get('repo_name')}/commits/{branch_ref}"
                    response = downloader.fetch_with_retries(api_url, headers)
                    if response and response.status_code == 200:
                        data = response.json() if hasattr(response, "json") else {}
                        branch_sha = (data or {}).get("sha")
                except Exception as exc:
                    logger.debug(
                        "Failed to resolve NeutArr branch SHA for %s: %s",
                        instance_name,
                        exc,
                    )

                version_value = (
                    f"{branch_name}-{branch_sha[:8]}"
                    if branch_sha
                    else f"branch-{branch_name}"
                )
            else:
                release_version = instance.get("release_version", "latest")
                version_value = release_version
                if str(release_version).lower() == "latest":
                    try:
                        latest_version, latest_error = downloader.get_latest_release(
                            instance.get("repo_owner"),
                            instance.get("repo_name"),
                            nightly=False,
                        )
                        if latest_version:
                            version_value = latest_version
                        elif latest_error:
                            logger.debug(
                                "Failed to resolve latest NeutArr release for %s: %s",
                                instance_name,
                                latest_error,
                            )
                    except Exception as exc:
                        logger.debug(
                            "Failed to resolve latest NeutArr release for %s: %s",
                            instance_name,
                            exc,
                        )

            versions.version_write(
                instance.get("process_name"),
                key="neutarr",
                version_path=version_marker_path,
                version=version_value,
            )

        def _rewrite_neutarr_path(value):
            if isinstance(value, str) and value.startswith("/neutarr/default"):
                return value.replace("/neutarr/default", instance_config_dir, 1)
            return value

        exclude_dirs = instance.get("exclude_dirs", [])
        if exclude_dirs:
            rewritten = [_rewrite_neutarr_path(path) for path in exclude_dirs]
            if rewritten != exclude_dirs:
                instance["exclude_dirs"] = rewritten
                path_changed = True

        config_file = instance.get("config_file")
        new_config_file = _rewrite_neutarr_path(config_file)
        if new_config_file != config_file:
            instance["config_file"] = new_config_file
            path_changed = True

        log_file = instance.get("log_file")
        new_log_file = _rewrite_neutarr_path(log_file)
        if new_log_file != log_file:
            instance["log_file"] = new_log_file
            path_changed = True

        command = instance.get("command", [])
        if isinstance(command, list):
            updated_command = [_rewrite_neutarr_path(arg) for arg in command]
            if updated_command != command:
                instance["command"] = updated_command
                path_changed = True

        instance_env = instance.get("env", {}) or {}
        env_changed = False
        new_port = str(instance.get("port", 9705))
        if instance_env.get("PORT") != new_port:
            instance_env["PORT"] = new_port
            env_changed = True

        if instance_env.get("NEUTARR_PORT") != new_port:
            instance_env["NEUTARR_PORT"] = new_port
            env_changed = True

        config_root = os.path.join(instance_config_dir, "config")
        if instance_env.get("NEUTARR_CONFIG_DIR") != config_root:
            instance_env["NEUTARR_CONFIG_DIR"] = config_root
            env_changed = True

        stateful_dir = os.path.join(config_root, "stateful")
        if instance_env.get("STATEFUL_DIR") != stateful_dir:
            instance_env["STATEFUL_DIR"] = stateful_dir
            env_changed = True

        instance["env"] = instance_env
        if not install_only and (env_changed or path_changed):
            CONFIG_MANAGER.save_config(instance.get("process_name"))

        os.makedirs(instance_config_dir, exist_ok=True)
        os.makedirs(config_root, exist_ok=True)
        log_dir = os.path.join(instance_config_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        backup_dir = os.path.join(config_root, "backups")
        os.makedirs(backup_dir, exist_ok=True)
        _chown_recursive_if_needed(
            instance_config_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        _chown_recursive_if_needed(
            config_root, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        _chown_recursive_if_needed(
            log_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
        _chown_recursive_if_needed(
            backup_dir, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )

        repo_marker = os.path.join(instance_config_dir, "main.py")
        needs_download = not os.path.isfile(repo_marker)
        if needs_download and configure_only:
            return False, f"NeutArr instance {instance_name} not installed."
        if needs_download:
            logger.warning(
                "NeutArr instance %s not found at %s. Downloading...",
                instance_name,
                repo_marker,
            )
            release_version, error = _program_repair_release(
                instance, instance_config_dir, "neutarr", instance_name
            )
            if error:
                return False, error
            exclude_dirs = _update_persistent_excludes(instance, instance_config_dir)
            if instance.get("clear_on_update"):
                success, error = clear_directory(instance_config_dir, exclude_dirs)
                if not success:
                    return False, f"Failed to clear directory: {error}"

            if instance.get("branch_enabled"):
                branch = instance.get("branch", "main")
                branch_url, zip_folder_name = downloader.get_branch(
                    instance.get("repo_owner"),
                    instance.get("repo_name"),
                    branch,
                )
                if not branch_url:
                    return False, f"Failed to fetch branch {branch}"
                success, error = downloader.download_and_extract(
                    branch_url,
                    instance_config_dir,
                    zip_folder_name=zip_folder_name,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download NeutArr branch: {error}"
                _write_neutarr_version_marker(force_refresh=True)
            else:
                version_to_write = release_version
                if release_version.lower() == "latest":
                    latest_version, latest_error = downloader.get_latest_release(
                        instance.get("repo_owner"),
                        instance.get("repo_name"),
                        nightly=False,
                    )
                    if latest_version:
                        version_to_write = latest_version
                    else:
                        logger.warning(
                            "Failed to resolve latest NeutArr version: %s",
                            latest_error,
                        )
                success, error = downloader.download_release_version(
                    process_name=instance.get("process_name"),
                    key="neutarr",
                    repo_owner=instance.get("repo_owner"),
                    repo_name=instance.get("repo_name"),
                    release_version=version_to_write,
                    target_dir=instance_config_dir,
                    exclude_dirs=exclude_dirs,
                )
                if not success:
                    return False, f"Failed to download NeutArr release: {error}"
                versions.version_write(
                    instance.get("process_name"),
                    key="neutarr",
                    version_path=version_marker_path,
                    version=version_to_write,
                )

            _chown_recursive_if_needed(
                instance_config_dir,
                CONFIG_MANAGER.get("puid"),
                CONFIG_MANAGER.get("pgid"),
            )

        _patch_neutarr_settings_manager(instance_config_dir)
        _patch_neutarr_stats_manager(instance_config_dir)
        _patch_neutarr_keys_manager(instance_config_dir)
        _patch_neutarr_auth(instance_config_dir)
        _patch_neutarr_history_manager(instance_config_dir)
        _patch_neutarr_state(instance_config_dir)
        _patch_neutarr_logger(instance_config_dir)
        _patch_neutarr_scheduler_engine(instance_config_dir)
        _patch_neutarr_scheduler_routes(instance_config_dir)
        _patch_neutarr_swaparr(instance_config_dir)
        _patch_neutarr_instance_list_generator(instance_config_dir)
        _patch_neutarr_app(instance_config_dir)
        _patch_neutarr_background(instance_config_dir)
        _patch_neutarr_web_server(instance_config_dir)
        _patch_neutarr_migrate_settings(instance_config_dir)

        if instance.get("platforms") and not configure_only:
            venv_marker = os.path.join(instance_config_dir, "venv", "bin", "python")
            poetry_marker = os.path.join(instance_config_dir, "venv", "bin", "poetry")
            if (
                needs_download
                or not os.path.isfile(venv_marker)
                or not os.path.isfile(poetry_marker)
            ):
                success, error = setup_environment(
                    process_handler,
                    "neutarr",
                    instance.get("platforms"),
                    instance_config_dir,
                )
                if not success:
                    return (
                        False,
                        f"Failed to set up environment for NeutArr instance {instance_name}: {error}",
                    )

        if not install_only and not instance.get("command"):
            instance["command"] = [
                os.path.join(instance_config_dir, "venv", "bin", "python"),
                "main.py",
            ]
            CONFIG_MANAGER.save_config(instance.get("process_name"))

        _write_neutarr_version_marker(force_refresh=False)

    if target_instance_name and target_instance_name not in instances:
        return False, f"NeutArr instance {target_instance_name} not found."

    if not install_only:
        try:
            from utils.neutarr_settings import patch_neutarr_config

            ok, err = patch_neutarr_config()
            if not ok and err:
                logger.warning("NeutArr config sync failed: %s", err)
        except Exception as exc:
            logger.warning("NeutArr config sync skipped: %s", exc)

    logger.info("NeutArr setup complete.")
    return True, None


def setup_jellyfin(install_only: bool = False, configure_only: bool = False):
    config = CONFIG_MANAGER.get("jellyfin")

    if not config or not config.get("enabled"):
        logger.info("Jellyfin is disabled. Skipping setup.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid Jellyfin setup phase."

    from utils.jellyfin import JellyfinInstaller

    installer = JellyfinInstaller()
    success, error = installer.ensure_installed(allow_install=not configure_only)
    if not success:
        return False, error
    if install_only:
        return True, None

    os.makedirs(config["config_dir"], exist_ok=True)
    _chown_recursive_or_raise(
        config["config_dir"], CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
    )
    sub_directories = [
        "data",
        "config",
        "cache",
        "log",
    ]
    for sub_dir in sub_directories:
        dir_path = os.path.join(config["config_dir"], sub_dir)
        if not os.path.exists(dir_path):
            os.makedirs(dir_path, exist_ok=True)
        _chown_recursive_or_raise(
            dir_path, CONFIG_MANAGER.get("puid"), CONFIG_MANAGER.get("pgid")
        )
    logger.info("Setting up Jellyfin Media Server environment...")
    command = [
        "/usr/lib/jellyfin/bin/jellyfin",
        "--datadir",
        os.path.join(config["config_dir"], "data"),
        "--configdir",
        os.path.join(config["config_dir"], "config"),
        "--cachedir",
        os.path.join(config["config_dir"], "cache"),
        "--logdir",
        os.path.join(config["config_dir"], "log"),
    ]
    from utils.jellyfin_settings import configure_jellyfin_runtime

    configure_jellyfin_runtime(config, command)
    try:
        from utils.jellyfin_settings import patch_jellyfin_config

        patch_jellyfin_config(config.get("port"))
    except Exception as e:
        logger.warning(f"Failed to patch Jellyfin system.xml port: {e}")
    ownership_ok, ownership_error = chown_recursive(
        os.path.join(config["config_dir"], "config"),
        CONFIG_MANAGER.get("puid"),
        CONFIG_MANAGER.get("pgid"),
    )
    if not ownership_ok:
        return False, ownership_error
    return True, None


def setup_emby(install_only: bool = False, configure_only: bool = False):
    config = CONFIG_MANAGER.get("emby")
    if not config:
        return False, "Configuration for Emby not found."

    try:
        if install_only and configure_only:
            return False, "Invalid Emby setup phase."
        from utils.emby import EmbyInstaller

        installer = EmbyInstaller()
        success, error = installer.ensure_installed(allow_install=not configure_only)
        if not success:
            return False, error
        emby_bin = installer.binary_path()
        if not emby_bin:
            return False, "Emby package is verified but its entrypoint is unavailable."
        if install_only:
            return True, None

        emby_config_dir = config.get("config_dir") or "/emby"
        if not os.path.exists(emby_config_dir):
            os.makedirs(emby_config_dir, exist_ok=True)
        chown_single(emby_config_dir, user_id, group_id)
        # Kept for older version-display consumers only; this appdata sidecar
        # never authorizes package selection or proves installation health.
        current_version = installer.installed_version()
        if current_version:
            versions.version_write(
                config.get("process_name", "Emby Media Server"),
                "emby",
                version_path=os.path.join(emby_config_dir, "version.txt"),
                version=current_version,
            )

        if emby_bin.endswith(".dll"):
            cmd = ["dotnet", emby_bin]
        else:
            cmd = [emby_bin]
        logger.info("Setting up Emby Server runtime...")
        use_system_ffmpeg = config.get("use_system_ffmpeg", True)
        if use_system_ffmpeg:

            def relink_binary(link_path, target_path, label):
                if not os.path.exists(target_path):
                    logger.warning(
                        f"System {label} not found at {target_path}; skipping relink."
                    )
                    return
                if os.path.islink(link_path) and os.readlink(link_path) == target_path:
                    logger.debug(f"Emby {label} already linked to system {label}.")
                    return
                if os.path.lexists(link_path):
                    backup_path = f"{link_path}.bak"
                    if os.path.exists(backup_path):
                        os.remove(backup_path)
                    shutil.move(link_path, backup_path)
                os.makedirs(os.path.dirname(link_path), exist_ok=True)
                os.symlink(target_path, link_path)
                logger.debug(f"Linked Emby {label} to system {label}.")

            relink_binary(
                "/opt/emby-server/bin/emby-ffmpeg", "/usr/bin/ffmpeg", "ffmpeg"
            )
            relink_binary("/opt/emby-server/bin/ffprobe", "/usr/bin/ffprobe", "ffprobe")
        config["command"] = cmd + [
            "-programdata",
            emby_config_dir,
            "-ffdetect",
            "/opt/emby-server/bin/emby-ffdetect",
            "-ffmpeg",
            "/opt/emby-server/bin/emby-ffmpeg",
            "-ffprobe",
            "/opt/emby-server/bin/ffprobe",
        ]
        logger.debug(f"Emby command set to: {config['command']}")
        config["env"] = config.get("env") or {}
        # The official package wrapper reads EMBY_DATA before processing the
        # appended command-line override and otherwise defaults to
        # /var/lib/emby, which is not writable by DUMB's managed service user.
        config["env"]["EMBY_DATA"] = emby_config_dir
        try:
            from utils.emby_settings import patch_emby_config

            patch_emby_config(config.get("port"))
        except Exception as e:
            logger.warning(f"Failed to patch Emby system.xml port: {e}")

        return True, None

    except Exception as e:
        return False, f"Error during Emby setup: {e}"


def zurg_setup(install_only: bool = False, configure_only: bool = False):
    config = CONFIG_MANAGER.get("zurg")
    if not config:
        return False, "Configuration for Zurg not found."

    logger.info("Starting Zurg setup...")

    try:
        if install_only and configure_only:
            return False, "Invalid Zurg setup phase."

        def setup_zurg_instance(instance, key_type):
            try:
                instance_config_dir = instance["config_dir"]
                if not os.path.exists(instance_config_dir):
                    logger.debug(
                        f"Creating Zurg instance {key_type} directory: {instance_config_dir}"
                    )
                    # Image layouts keep /zurg/<provider> as a symlink into
                    # persistent /data. On a fresh install that symlink is
                    # intentionally dangling until its data target is created.
                    directory_to_create = (
                        os.path.realpath(instance_config_dir)
                        if os.path.islink(instance_config_dir)
                        else instance_config_dir
                    )
                    os.makedirs(directory_to_create, exist_ok=True)
                    _chown_recursive_or_raise(
                        instance_config_dir,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )
                instance_zurg_binaries = os.path.join(instance_config_dir, "zurg")
                instance_config_file = os.path.join(instance_config_dir, "config.yml")
                instance_plex_update_file = os.path.join(
                    instance_config_dir, "plex_update.sh"
                )
                if install_only:
                    if not os.path.exists("/config/zurg"):
                        from utils.standalone_runtime import (
                            install_named_native_release,
                        )

                        install_named_native_release(
                            "zurg", instance, downloader=downloader
                        )
                    return True, None

                if os.path.exists("/config/zurg"):
                    logger.debug(
                        f"Copying Zurg binary from override to {instance_zurg_binaries}"
                    )
                    shutil.copy("/config/zurg", instance_zurg_binaries)
                    _chown_recursive_or_raise(
                        instance_zurg_binaries,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )

                if os.path.exists("/config/config.yml"):
                    logger.debug(
                        f"Copying config.yml from override to {instance_config_file}"
                    )
                    shutil.copy("/config/config.yml", instance_config_file)
                    _chown_recursive_or_raise(
                        instance_config_file,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )

                elif not os.path.exists(instance_config_file):
                    logger.debug(
                        f"Copying config.yml from base to {instance_config_file}"
                    )
                    shutil.copy("/zurg/config.yml", instance_config_file)
                    _chown_recursive_or_raise(
                        instance_config_file,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )

                if not os.path.exists(instance_plex_update_file):
                    shutil.copy("/zurg/plex_update.sh", instance_plex_update_file)
                    _chown_recursive_or_raise(
                        instance_plex_update_file,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )
                config_dir_stat = os.stat(instance_config_dir)
                if config_dir_stat.st_uid != CONFIG_MANAGER.get(
                    "puid"
                ) or config_dir_stat.st_gid != CONFIG_MANAGER.get("pgid"):
                    logger.debug(
                        f"Changing ownership of {instance_config_dir} to {CONFIG_MANAGER.get('puid')}:{CONFIG_MANAGER.get('pgid')}"
                    )
                    os.chown(
                        instance_config_dir,
                        CONFIG_MANAGER.get("puid"),
                        CONFIG_MANAGER.get("pgid"),
                    )

                instance_user = instance["user"]
                instance_password = instance["password"]
                instance_port = instance["port"]
                logger.debug(f"Initial port from config: {instance_port}")
                if not instance_port:
                    instance_port = random.randint(9001, 9999)
                    logger.debug(f"Assigned random port: {instance_port}")
                    instance["port"] = instance_port

                update_port(instance_config_file, instance_port)

                token = instance["api_key"]
                if token:
                    update_token(instance_config_file, token)
                else:
                    return False, f"API key not found for Zurg instance {key_type}"

                update_creds(instance_config_file, instance_user, instance_password)

                logger.info(
                    f"Zurg instance '{key_type}' configured with port {instance_port}."
                )
                if configure_only and not os.path.exists(instance_zurg_binaries):
                    return False, f"Zurg binary missing for {key_type}."
                if not configure_only and not os.path.exists("/config/zurg"):
                    from utils.standalone_runtime import install_named_native_release

                    install_named_native_release(
                        "zurg", instance, downloader=downloader
                    )
                logger.info(f"Zurg instance '{key_type}' setup complete.")
                return True, None

            except Exception as e:
                return False, f"Error setting up Zurg instance for {key_type}: {e}"

        for key_type, instance in config.get("instances", {}).items():
            if instance.get("enabled"):
                if not install_only and not instance.get("api_key"):
                    logger.error(f"API key not found for Zurg instance {key_type}")
                    raise ValueError(f"API key not found for Zurg instance {key_type}")
                logger.info(f"Setting up enabled instance: {key_type}")
                success, error = setup_zurg_instance(instance, key_type)
                if not success:
                    return False, error

        logger.info("All enabled Zurg instances have been set up.")
        return True, None

    except Exception as e:
        return False, f"Error during Zurg setup: {e}"


def update_port(config_file_path, instance_port):
    logger.debug(f"Updating port in {config_file_path} to {instance_port}")
    update_zurg_config(config_file_path, {"port": instance_port})


def update_token(config_file_path, api_key_value):
    logger.debug(f"Updating token in {config_file_path}")
    update_zurg_config(config_file_path, {"token": api_key_value})


def update_creds(config_file_path, username, password):
    if username and password:
        logger.debug(f"Updating credentials in {config_file_path}")
        update_zurg_config(
            config_file_path, {"username": username, "password": password}
        )
    else:
        logger.debug(f"Removing credentials in {config_file_path}")
        update_zurg_config(config_file_path, remove=("username", "password"))


def get_port_from_config(config_file_path):
    try:
        return read_zurg_port(config_file_path)
    except Exception as e:
        logger.error(f"Error reading port from config file: {e}")
    return "9999"


def obscure_password(password):
    try:
        result = subprocess.run(
            ["rclone", "obscure", password], check=True, stdout=subprocess.PIPE
        )
        return result.stdout.decode().strip()
    except subprocess.CalledProcessError as e:
        logger.error(f"Error obscuring password: {e}")
        return None


def looks_like_dotnet_password_hash(value: str) -> bool:
    if value.startswith("$2"):
        return True
    if value.startswith("AQAAAA"):
        return True
    try:
        decoded = base64.b64decode(value, validate=True)
    except Exception:
        return False
    return bool(decoded) and decoded[0] == 0x01


def is_mount_point(path):
    with open("/proc/mounts", "r") as mounts:
        for line in mounts:
            if path in line.split():
                return True
    return False


def ensure_directory(mount_dir, mount_name):
    full_path = os.path.join(mount_dir, mount_name)
    logger.debug(
        "Ensuring directory %s exists (mount_dir=%r mount_name=%r)",
        full_path,
        mount_dir,
        mount_name,
    )

    try:
        os.makedirs(mount_dir, exist_ok=True)
    except OSError as e:
        return False, f"Failed to create mount base directory {mount_dir}: {e}"

    if is_mount_point(full_path):
        logger.info(f"{full_path} is a mount point. Attempting to unmount...")
        try:
            subprocess.run(["umount", full_path], check=True)
            logger.info(f"Successfully unmounted {full_path}.")
            return full_path, None
        except subprocess.CalledProcessError as e:
            return False, f"Failed to unmount {full_path}: {e.stderr}"

    if os.path.exists(full_path) and not os.path.isdir(full_path):
        return False, f"{full_path} exists but is not a directory."

    try:
        os.makedirs(full_path, exist_ok=True)
    except OSError as e:
        parent = os.path.dirname(full_path)
        return (
            False,
            "Failed to create mount directory {}: {} (parent_exists={}, parent_isdir={})".format(
                full_path, e, os.path.exists(parent), os.path.isdir(parent)
            ),
        )
    logger.info(f"Directory {full_path} is ready.")
    return full_path, None


def fuse_config():
    fuse_conf_path = "/etc/fuse.conf"
    user_allow_other_line = "user_allow_other"
    logger.info("Starting Rclone setup...")

    try:
        with open(fuse_conf_path, "r") as f:
            fuse_conf_content = f.readlines()

        updated_content = []
        line_found = False
        for line in fuse_conf_content:
            stripped_line = line.strip()
            if stripped_line == f"#{user_allow_other_line}":
                updated_content.append(f"{user_allow_other_line}\n")
                line_found = True
                logger.debug(
                    f"Uncommented '{user_allow_other_line}' in {fuse_conf_path}"
                )
            elif stripped_line == user_allow_other_line:
                line_found = True
                updated_content.append(line)
            else:
                updated_content.append(line)

        if not line_found:
            updated_content.append(f"{user_allow_other_line}\n")
            logger.debug(f"Added '{user_allow_other_line}' to {fuse_conf_path}")

        with open(fuse_conf_path, "w") as f:
            f.writelines(updated_content)
            return True, None
    except FileNotFoundError:
        with open(fuse_conf_path, "w") as f:
            f.write(f"{user_allow_other_line}\n")
        logger.debug(f"Created {fuse_conf_path} and added '{user_allow_other_line}'")
        return True, None
    except PermissionError:
        return False, "Permission denied while accessing /etc/fuse.conf."


def _extract_rclone_rc_port(command):
    if isinstance(command, str):
        command = shlex.split(command)
    if not isinstance(command, list):
        return None

    for index, token in enumerate(command):
        if not isinstance(token, str):
            continue
        address = None
        if token == "--rc-addr" and index + 1 < len(command):
            address = command[index + 1]
        elif token.startswith("--rc-addr="):
            address = token.split("=", 1)[1]
        if not isinstance(address, str):
            continue
        port_text = address.rsplit(":", 1)[-1]
        if port_text.isdigit() and 0 < int(port_text) <= 65535:
            return int(port_text)
    return None


def _is_rclone_rc_port_available(port):
    return _is_port_available(port)


def _select_rclone_rc_port(
    instance, all_instances, altmount_config=None, port_available=None
):
    reserved_ports = set()
    for other in (all_instances or {}).values():
        if other is instance or not isinstance(other, dict):
            continue
        port = _extract_rclone_rc_port(other.get("command", []))
        if port:
            reserved_ports.add(port)

    altmount_config = altmount_config or {}
    if altmount_config.get("enabled") and altmount_config.get(
        "mount_type", "rclone"
    ) in {"rclone", "external_rclone"}:
        try:
            reserved_ports.add(int(altmount_config.get("rclone_rc_port") or 5573))
        except (TypeError, ValueError):
            reserved_ports.add(5573)

    port_available = port_available or _is_rclone_rc_port_available
    candidate = _extract_rclone_rc_port(instance.get("command", [])) or 5572
    while candidate <= 65535:
        if candidate not in reserved_ports and port_available(candidate):
            return candidate
        candidate += 1
    raise RuntimeError("No available rclone RC port could be allocated.")


def rclone_setup():
    config = CONFIG_MANAGER.get("rclone")
    if not config:
        return False, "Configuration for Rclone not found."

    success, error = fuse_config()
    if not success:
        return False, error

    def load_existing_config(config_file):
        config_data = {}
        if os.path.exists(config_file):
            with open(config_file, "r") as f:
                lines = f.readlines()
            section = None
            for line in lines:
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1]
                    config_data[section] = []
                elif section and line:
                    config_data[section].append(line)
        return config_data

    def write_config(config_file, config_data):
        rendered = "".join(
            f"[{section}]\n" + "\n".join(lines) + "\n"
            for section, lines in config_data.items()
        )
        atomic_write_private_text(config_file, rendered)

    def scrub_rclone_log_file_flag(instance):
        existing = instance.get("command", [])
        if isinstance(existing, str):
            existing = shlex.split(existing)
        if not isinstance(existing, list):
            return False

        filtered = []
        skip_next = False
        for item in existing:
            if skip_next:
                skip_next = False
                continue
            if item == "--log-file":
                skip_next = True
                continue
            if isinstance(item, str) and item.startswith("--log-file="):
                continue
            filtered.append(item)

        if filtered != existing:
            instance["command"] = filtered
            return True
        return False

    def get_required_rclone_values(instance_name, instance, provider, *fields):
        values = []
        missing = []
        for field in fields:
            value = instance.get(field)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(field)
            else:
                values.append(value)

        if missing:
            missing_fields = ", ".join(missing)
            return None, (
                f"Rclone instance '{instance_name}' with key_type '{provider}' "
                f"requires the following config field(s): {missing_fields}."
            )
        return values, None

    try:

        def setup_rclone_instance(instance_name, instance):
            if not instance.get("enabled", False):
                logger.debug(f"Skipping disabled Rclone instance: {instance_name}")
                return True, None

            if suppress_rclone((CONFIG_MANAGER.get("infinidysk") or {}), instance):
                return True, None

            process_name = instance.get("process_name")
            from utils.dependencies import get_api_state

            api_state = get_api_state()
            if scrub_rclone_log_file_flag(instance):
                try:
                    CONFIG_MANAGER.save_config(process_name)
                except Exception as e:
                    logger.warning(
                        "Failed to persist rclone log-file cleanup for %s: %s",
                        process_name,
                        e,
                    )
            if api_state.get_status(process_name) == "running":
                logger.info(f"{process_name} is already running. Skipping setup.")
                return True, None

            config_file = instance["config_file"]
            config_dir = instance["config_dir"]
            mount_name = instance["mount_name"]
            mount_dir = instance["mount_dir"]
            native = CONFIG_MANAGER.get("infinidysk") or {}
            if infinidysk_v2_runtime.is_v2(native):
                safe, error = validate_selected_owners(
                    native, (CONFIG_MANAGER.get("rclone") or {}).get("instances", {})
                )
                if not safe:
                    return False, error
                if instance.get("key_type", "").lower() == "infinidysk":
                    safe, error = validate_native_mount_target(
                        os.path.join(mount_dir, mount_name)
                    )
                    if not safe:
                        return False, error
            os.makedirs(config_dir, exist_ok=True)
            logger.info(f"Setting up Rclone instance: {instance_name}")

            config_data = load_existing_config(config_file)

            if instance.get("zurg_enabled") and instance.get("decypharr_enabled"):
                return (
                    False,
                    "Both Zurg and Decypharr cannot be enabled at the same time for Rclone.",
                )

            if instance.get("zurg_enabled") and not instance.get("decypharr_enabled"):
                zurg_instance = (
                    CONFIG_MANAGER.get("zurg", {})
                    .get("instances", {})
                    .get(instance_name, {})
                )
                zurg_user = zurg_instance.get("user", "")
                zurg_password = zurg_instance.get("password", "")
                zurg_config_file = instance["zurg_config_file"]
                url = f"http://localhost:{get_port_from_config(zurg_config_file)}/dav/"

                config_data[mount_name] = [
                    "type = webdav",
                    f"url = {url}",
                    "vendor = other",
                    "pacer_min_sleep = 0",
                ]

                if zurg_user and zurg_password:
                    obscured_password = obscure_password(zurg_password)
                    if obscured_password:
                        config_data[mount_name].extend(
                            [
                                f"user = {zurg_user}",
                                f"pass = {obscured_password}",
                            ]
                        )
                    auth = {"user": zurg_user, "password": zurg_password}
                    instance["wait_for_url"] = [{"url": url, "auth": auth}]
                else:
                    instance["wait_for_url"] = [{"url": url}]

            elif instance.get("decypharr_enabled") and not instance.get("zurg_enabled"):
                decypharr_config = CONFIG_MANAGER.get("decypharr", {})
                key_type = instance.get("key_type", "").lower()
                if key_type in {"decypharr", ""} or mount_name == "decypharr":
                    url = (
                        f"http://localhost:{decypharr_config.get('port', 8282)}/webdav"
                    )
                elif key_type == "realdebrid":
                    url = f"http://localhost:{decypharr_config.get('port', 8282)}/webdav/realdebrid"
                elif key_type == "alldebrid":
                    url = f"http://localhost:{decypharr_config.get('port', 8282)}/webdav/alldebrid"
                elif key_type == "debrid link":
                    url = f"http://localhost:{decypharr_config.get('port', 8282)}/webdav/debridlink"
                elif key_type == "torbox":
                    url = f"http://localhost:{decypharr_config.get('port', 8282)}/webdav/torbox"
                elif key_type == "usenet":
                    url = f"http://localhost:{decypharr_config.get('port', 8282)}/webdav/usenet"
                else:
                    url = key_type

                config_data[mount_name] = [
                    "type = webdav",
                    f"url = {url}",
                    "vendor = other",
                    "pacer_min_sleep = 0",
                ]
                instance["wait_for_url"] = [{"url": url}]

            else:
                key_type = instance.get("key_type", "").lower()
                if key_type == "realdebrid":
                    credentials, error = get_required_rclone_values(
                        instance_name, instance, "RealDebrid", "username", "password"
                    )
                    if error:
                        return False, error
                    username, password = credentials
                    obscured_password = obscure_password(password)
                    config_data[mount_name] = [
                        "type = webdav",
                        "url = https://dav.real-debrid.com/",
                        "vendor = other",
                        f"user = {username}",
                        f"pass = {obscured_password}",
                    ]
                elif key_type == "alldebrid":
                    credentials, error = get_required_rclone_values(
                        instance_name, instance, "AllDebrid", "api_key"
                    )
                    if error:
                        return False, error
                    (api_key,) = credentials
                    obscured_password = obscure_password("eeeee")
                    config_data[mount_name] = [
                        "type = webdav",
                        "url = https://webdav.debrid.it/",
                        "vendor = other",
                        f"user = {api_key}",
                        f"pass = {obscured_password}",
                    ]
                elif key_type == "premiumize":
                    credentials, error = get_required_rclone_values(
                        instance_name, instance, "Premiumize", "customer_id", "api_key"
                    )
                    if error:
                        return False, error
                    customer_id, api_key = credentials
                    obscured_password = obscure_password(api_key)
                    config_data[mount_name] = [
                        "type = webdav",
                        "url = davs://webdav.premiumize.me",
                        "vendor = other",
                        f"user = {customer_id}",
                        f"pass = {obscured_password}",
                    ]
                elif key_type == "torbox":
                    credentials, error = get_required_rclone_values(
                        instance_name, instance, "TorBox", "username", "password"
                    )
                    if error:
                        return False, error
                    username, password = credentials
                    obscured_password = obscure_password(password)
                    config_data[mount_name] = [
                        "type = webdav",
                        "url = https://webdav.torbox.app",
                        "vendor = rclone",
                        f"user = {username}",
                        f"pass = {obscured_password}",
                        "pacer_min_sleep = 15s",
                    ]
                elif key_type == "torbox-ftp":
                    credentials, error = get_required_rclone_values(
                        instance_name, instance, "TorBox FTP", "username", "password"
                    )
                    if error:
                        return False, error
                    username, password = credentials
                    obscured_password = obscure_password(password)
                    config_data[mount_name] = [
                        "type = ftp",
                        "host = ftp.torbox.app",
                        f"user = {username}",
                        f"pass = {obscured_password}",
                    ]
                elif key_type == "infinidysk" and infinidysk_v2_runtime.is_v2(
                    (CONFIG_MANAGER.get("infinidysk") or {})
                ):
                    native_config = CONFIG_MANAGER.get("infinidysk") or {}
                    try:
                        config_data[mount_name] = infinidysk_v2_runtime.rclone_remote(
                            native_config,
                            config_data.get(mount_name),
                            obscure_password,
                            (CONFIG_MANAGER.get("data_root") or "/data"),
                        )
                    except (OSError, ValueError):
                        return (
                            False,
                            "Cannot configure native WebDAV rclone credentials; retain the existing remote or set WEBDAV_PASSWORD",
                        )
                    instance["wait_for_url"] = [
                        {
                            "url": f"http://127.0.0.1:{int(native_config.get('frontend_port') or 3000)}/healthz"
                        }
                    ]
                elif key_type == "infinidysk":
                    from utils import nzbdav_db
                    from utils.nzbdav_settings import _read_nzbdav_config_values

                    nzbdav_cfg = CONFIG_MANAGER.get("infinidysk") or {}
                    nzbdav_env = (
                        nzbdav_cfg.get("env", {})
                        if isinstance(nzbdav_cfg, dict)
                        else {}
                    )
                    backend_port = nzbdav_cfg.get("backend_port", 8080)
                    url = f"http://127.0.0.1:{backend_port}/"
                    instance["zurg_enabled"] = False
                    instance["decypharr_enabled"] = False
                    instance["zurg_config_file"] = ""
                    webdav_user = "admin"
                    webdav_pass = ""
                    env_webdav_user = nzbdav_env.get("WEBDAV_USER") or os.getenv(
                        "WEBDAV_USER"
                    )
                    env_webdav_pass = nzbdav_env.get("WEBDAV_PASSWORD") or os.getenv(
                        "WEBDAV_PASSWORD"
                    )
                    if service_postgres_enabled(nzbdav_cfg):
                        config_values, config_error = _read_nzbdav_config_values(
                            ("webdav.user",), nzbdav_cfg
                        )
                        if config_values is None:
                            return (
                                False,
                                "InfiniDysk PostgreSQL WebDAV configuration "
                                f"could not be read: {config_error or 'unknown error'}",
                            )
                        configured_user = str(
                            config_values.get("webdav.user") or ""
                        ).strip()
                        if configured_user:
                            webdav_user = configured_user
                        else:
                            logger.debug(
                                "InfiniDysk PostgreSQL configuration omits "
                                "webdav.user; using the application default user."
                            )
                    else:
                        try:
                            value = nzbdav_db.get_config_value("webdav.user")
                            if value:
                                webdav_user = value
                            value = nzbdav_db.get_config_value("webdav.pass")
                            if value:
                                webdav_pass = value
                        except FileNotFoundError as e:
                            logger.warning(
                                "InfiniDysk db not found for rclone setup: %s", e
                            )

                    if env_webdav_user:
                        webdav_user = env_webdav_user

                    config_data[mount_name] = [
                        "type = webdav",
                        f"url = {url}",
                        "vendor = other",
                        "pacer_min_sleep = 0",
                        f"user = {webdav_user}",
                    ]
                    if env_webdav_pass:
                        webdav_pass = env_webdav_pass
                    if webdav_pass:
                        if looks_like_dotnet_password_hash(webdav_pass):
                            logger.warning(
                                "InfiniDysk webdav.pass is a hashed value; set WEBDAV_PASSWORD to configure rclone."
                            )
                        else:
                            obscured_password = obscure_password(webdav_pass)
                            if obscured_password:
                                config_data[mount_name].append(
                                    f"pass = {obscured_password}"
                                )
                    auth = (
                        {"user": webdav_user, "password": webdav_pass}
                        if webdav_pass
                        else None
                    )
                    wait_entry = {"url": url}
                    if auth:
                        wait_entry["auth"] = auth
                    instance["wait_for_url"] = [wait_entry]

            write_config(config_file, config_data)
            chown_single(config_file, user_id, group_id)

            if instance.get(
                "key_type", ""
            ).lower() == "infinidysk" and infinidysk_v2_runtime.is_v2(
                (CONFIG_MANAGER.get("infinidysk") or {})
            ):
                full_path = os.path.join(mount_dir, mount_name)
                safe, error = validate_native_mount_target(full_path)
                if not safe:
                    return False, error
                os.makedirs(full_path, exist_ok=True)
            else:
                full_path, error = ensure_directory(mount_dir, mount_name)
            if error:
                return False, f"Failed to ensure mount directory: {error}"
            if os.path.exists(full_path):
                stat_info = os.stat(full_path)
                if stat_info.st_uid != user_id or stat_info.st_gid != group_id:
                    logger.debug(
                        f"Changing ownership of {full_path} to {user_id}:{group_id}"
                    )
                    os.chown(full_path, user_id, group_id)
                else:
                    logger.debug(f"Ownership of {full_path} is already correct.")
            os.makedirs(instance["cache_dir"], exist_ok=True)
            _chown_recursive_or_raise(instance["cache_dir"], user_id, group_id)

            def update_or_generate_command(instance):
                mount_name = instance["mount_name"]
                mount_dir = instance["mount_dir"]
                config_file = instance["config_file"]
                cache_dir = os.path.abspath(instance["cache_dir"])
                log_level = instance.get("log_level", "INFO").upper()

                base_cmd = [
                    "rclone",
                    "mount",
                    f"{mount_name}:",
                    f"{mount_dir}/{mount_name}",
                ]
                required_flags = {
                    "--config": config_file,
                    "--uid": str(user_id),
                    "--gid": str(group_id),
                    "--allow-other": None,
                    "--poll-interval": "0",
                    "--allow-non-empty": None,
                    "--cache-dir": cache_dir,
                    "--log-level": log_level,
                }
                default_flags = {"--dir-cache-time": "10s"}
                existing = instance.get("command", [])
                parsed_flags = {}
                i = 0
                while i < len(existing):
                    item = existing[i]
                    if item.startswith("--"):
                        if "=" in item:
                            flag, val = item.split("=", 1)
                            parsed_flags[flag] = val
                        elif i + 1 < len(existing) and not existing[i + 1].startswith(
                            "--"
                        ):
                            parsed_flags[item] = existing[i + 1]
                            i += 1
                        else:
                            parsed_flags[item] = None
                    i += 1
                if instance.get("key_type", "").lower() == "infinidysk":
                    default_flags.update(
                        {
                            "--vfs-cache-mode": "full",
                            "--buffer-size": "1024M",
                            "--dir-cache-time": "1w",
                            "--vfs-cache-max-size": "5G",
                            "--vfs-cache-max-age": "1w",
                            "--links": None,
                            "--use-cookies": None,
                        }
                    )
                    if infinidysk_v2_runtime.is_v2(
                        (CONFIG_MANAGER.get("infinidysk") or {})
                    ):
                        required_flags.update(
                            {"--dir-cache-time": "20s", "--links": None}
                        )
                rc_port = None
                previous_rc_port = _extract_rclone_rc_port(existing)
                is_nzbdav = instance.get("key_type", "").lower() == "infinidysk"
                if instance.get("decypharr_enabled") or is_nzbdav:
                    all_instances = CONFIG_MANAGER.get("rclone", {}).get(
                        "instances", {}
                    )
                    rc_port = _select_rclone_rc_port(
                        instance,
                        all_instances,
                        CONFIG_MANAGER.get("altmount", {}),
                    )

                    required_flags.update(
                        {
                            "--rc": None,
                            "--rc-addr": (
                                f"127.0.0.1:{rc_port}" if is_nzbdav else f":{rc_port}"
                            ),
                        }
                    )
                    if (
                        "--rc-user" not in parsed_flags
                        and "--rc-pass" not in parsed_flags
                    ):
                        required_flags["--rc-no-auth"] = None
                    else:
                        parsed_flags.pop("--rc-no-auth", None)
                for key, value in required_flags.items():
                    parsed_flags[key] = value
                for key, value in default_flags.items():
                    if key not in parsed_flags:
                        parsed_flags[key] = value

                final_cmd = base_cmd
                for key, value in parsed_flags.items():
                    if value is None:
                        final_cmd.append(key)
                    elif key in {"--rc-addr"}:
                        final_cmd.extend([key, value])
                    else:
                        final_cmd.append(f"{key}={value}")

                instance["command"] = final_cmd
                logger.debug(
                    f"Final rclone command for {instance['mount_name']}: {final_cmd}"
                )

                if (
                    is_nzbdav
                    and rc_port
                    and not infinidysk_v2_runtime.is_v2(
                        (CONFIG_MANAGER.get("infinidysk") or {})
                    )
                ):
                    from utils.nzbdav_settings import sync_nzbdav_rclone_rc

                    previous_host = (
                        f"http://127.0.0.1:{previous_rc_port}"
                        if previous_rc_port
                        else None
                    )
                    ok, sync_error = sync_nzbdav_rclone_rc(
                        f"http://127.0.0.1:{rc_port}",
                        previous_managed_host=previous_host,
                        user=parsed_flags.get("--rc-user"),
                        password=parsed_flags.get("--rc-pass"),
                    )
                    if not ok and sync_error:
                        logger.warning(
                            "Failed to configure InfiniDysk rclone RC settings: %s",
                            sync_error,
                        )

            update_or_generate_command(instance)
            from utils.riven_settings import parse_config_keys

            try:
                parse_config_keys(CONFIG_MANAGER.config)
            except Exception as e:
                logger.warning(
                    "Failed to update riven config keys during rclone setup: %s", e
                )
            logger.info(f"Rclone instance '{instance_name}' has been set up.")
            return True, None

        for instance_name, instance in config.get("instances", {}).items():
            success, error = setup_rclone_instance(instance_name, instance)
            if not success:
                logger.error("Rclone setup failed for %s: %s", instance_name, error)
                return False, error

        logger.info("All Rclone instances have been set up.")
        return True, None

    except Exception as e:
        logger.exception("Error during Rclone setup")
        return False, f"Error during Rclone setup: {e}"


def setup_environment(
    process_handler,
    key,
    platforms,
    config_dir,
    platform_dirs=None,
    dotnet_options=None,
):
    try:
        platform_dirs = platform_dirs or {}
        dotnet_options = dotnet_options or {}
        use_list_dirs = isinstance(config_dir, (list, tuple, set))

        def resolve_platform_dirs(platform):
            if platform in platform_dirs:
                dirs = platform_dirs.get(platform)
                return list(dirs) if isinstance(dirs, (list, tuple, set)) else [dirs]
            if use_list_dirs:
                return list(config_dir)
            if isinstance(config_dir, str):
                frontend = os.path.join(config_dir, "frontend")
                backend = os.path.join(config_dir, "backend")
                if "pnpm" in platforms and "dotnet" in platforms:
                    if platform == "pnpm" and os.path.isdir(frontend):
                        return [frontend]
                    if platform == "dotnet" and os.path.isdir(backend):
                        return [backend]
                if platform == "pnpm" and os.path.isdir(frontend):
                    return [frontend]
                if platform == "dotnet" and os.path.isdir(backend):
                    return [backend]
            return [config_dir]

        for platform in platforms:
            config_dirs = resolve_platform_dirs(platform)

            for env_dir in config_dirs:
                logger.info(
                    f"Setting up environment for {key} in {env_dir} with {platforms}"
                )

                if platform == "python":
                    success, error = setup_python_environment(
                        process_handler, key, env_dir
                    )
                    if not success:
                        return False, error

                if platform == "pnpm":
                    success, error = setup_pnpm_environment(
                        process_handler,
                        env_dir,
                        allow_unsupported_node=key == "seerr",
                    )
                    if not success:
                        return False, error

                if platform == "bun":
                    success, error = setup_bun_environment(process_handler, env_dir)
                    if not success:
                        return False, error

                if platform == "dotnet":
                    success, error = setup_dotnet_environment(
                        process_handler,
                        key,
                        env_dir,
                        project_paths=dotnet_options.get("project_paths"),
                        output_dir=dotnet_options.get("output_dir"),
                        restore_project_path=dotnet_options.get("restore_project_path"),
                        env=dotnet_options.get("env"),
                    )
                    if not success:
                        return False, error

        logger.info("Environment setup complete")
        return True, None
    except Exception as e:
        return False, f"Environment setup failed: {e}"


def clear_directory(directory_path, exclude_dirs=None, retries=3, delay=2):
    try:
        recovery_paths = archive_overlay_recovery_paths(directory_path)
    except OSError as error:
        return (
            False,
            f"Cannot inspect archive recovery state in {directory_path}: {error}",
        )
    if recovery_paths:
        return (
            False,
            f"Cannot clear {directory_path}: archive recovery workspace exists at "
            f"{recovery_paths[0]}; preserve and recover it before retrying.",
        )

    if exclude_dirs is None:
        exclude_dirs = []

    venv_path = os.path.abspath(os.path.join(directory_path, "venv"))
    if os.path.exists(venv_path) and not any(
        os.path.abspath(ex) == venv_path for ex in exclude_dirs
    ):
        logger.debug(f"Adding venv path to exclude_dirs: {venv_path}")
        exclude_dirs.append(venv_path)

    dotnet_sdk_path = os.path.abspath(os.path.join(directory_path, ".dotnet-sdk"))
    if os.path.exists(dotnet_sdk_path) and not any(
        os.path.abspath(ex) == dotnet_sdk_path for ex in exclude_dirs
    ):
        logger.debug(f"Adding local .NET SDK path to exclude_dirs: {dotnet_sdk_path}")
        exclude_dirs.append(dotnet_sdk_path)

    exclude_dirs = {os.path.abspath(exclude_dir) for exclude_dir in exclude_dirs}
    directory_path = os.path.abspath(directory_path)
    logger.debug(f"Excluding directories: {exclude_dirs}")

    install_scope = _INSTALL_CLEAR_SCOPE.get()
    if install_scope is not None:
        transaction = DeferredClearTransaction(directory_path, sorted(exclude_dirs))
        try:
            transaction.capture()
            install_scope.append(transaction)
            logger.debug(
                "Deferred destructive clear for %s until install verification.",
                directory_path,
            )
            return True, None
        except OSError as error:
            transaction.rollback()
            return False, f"Failed to stage directory clear {directory_path}: {error}"

    def should_exclude(path):
        path = os.path.abspath(path)
        return any(
            path == exclude or path.startswith(f"{exclude}{os.sep}")
            for exclude in exclude_dirs
        )

    def clear_contents(path):
        for item in os.listdir(path):
            item_path = os.path.abspath(os.path.join(path, item))
            if should_exclude(item_path):
                logger.debug(f"Skipping excluded path: {item_path}")
                continue
            try:
                if os.path.isfile(item_path) or os.path.islink(item_path):
                    os.unlink(item_path)
                elif os.path.isdir(item_path):
                    clear_contents(item_path)
                    os.rmdir(item_path)
            except OSError as e:
                raise

    if not os.path.exists(directory_path):
        return False, f"Directory {directory_path} does not exist"

    try:
        logger.debug(f"Clearing directory: {directory_path}")
        clear_contents(directory_path)
        return True, None
    except OSError as e:
        if e.errno == 39:
            return True, None
        else:
            return False, f"Failed to clear directory {directory_path}: {e}"


def copy_server_config(source, destination, *, owner=None):
    try:
        if not os.path.exists(source):
            logger.debug(f"server.json not found at {source}, skipping copy.")
            return

        os.makedirs(os.path.dirname(destination), exist_ok=True)
        if os.path.islink(source) or os.path.islink(destination):
            raise ValueError("Server configuration must use regular files.")
        with open(source, encoding="utf-8") as handle:
            content = handle.read(2 * 1024 * 1024 + 1)
        if len(content) > 2 * 1024 * 1024:
            raise ValueError("Server configuration exceeds its size limit.")
        # Validate the document before replacing a working configuration. The
        # copied file contains the backend key and must always remain private.
        json.loads(content)
        atomic_write_private_text(destination, content, owner=owner)
        logger.info(f"Copied server configuration to {destination}")
    except Exception as e:
        logger.error(f"Error copying server configuration: {e}")


def setup_python_environment(process_handler, key, config_dir):
    try:

        def _is_riven_branch_mode():
            if key != "riven_backend":
                return False
            riven_cfg = CONFIG_MANAGER.get("riven_backend") or {}
            return _source_build_enabled(riven_cfg)

        def _format_process_error(prefix):
            details = []
            if process_handler.stderr:
                details.append(process_handler.stderr.strip())
            if process_handler.stdout:
                details.append(process_handler.stdout.strip())
            if details:
                return f"{prefix}: {' | '.join([d for d in details if d])}"
            return prefix

        def _run_setup_process(name, command, env=None, suppress_logging=False):
            success, error = process_handler.start_process(
                name,
                config_dir,
                command,
                None,
                suppress_logging,
                env=env,
            )
            if not success:
                return False, _format_process_error(error or f"{name} failed")

            process_handler.wait(name)
            if process_handler.returncode != 0:
                return False, _format_process_error(
                    f"{name} failed with return code {process_handler.returncode}"
                )

            return True, None

        def _bootstrap_venv_pip(python_exec: str):
            pip_check = subprocess.run(
                [python_exec, "-m", "pip", "--version"],
                check=False,
                capture_output=True,
                text=True,
            )
            if pip_check.returncode == 0:
                return True, None

            ensurepip_result = subprocess.run(
                [python_exec, "-m", "ensurepip", "--upgrade", "--default-pip"],
                check=False,
                capture_output=True,
                text=True,
            )
            if ensurepip_result.returncode == 0:
                pip_check = subprocess.run(
                    [python_exec, "-m", "pip", "--version"],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if pip_check.returncode == 0:
                    return True, None

            get_pip_url = "https://bootstrap.pypa.io/get-pip.py"
            get_pip_script = f"/tmp/get-pip-{os.getpid()}.py"
            try:
                response = requests.get(get_pip_url, timeout=30)
                if response.status_code != 200:
                    return (
                        False,
                        f"Failed downloading get-pip.py (status {response.status_code}).",
                    )
                with open(get_pip_script, "wb") as handle:
                    handle.write(response.content)
                run_result = subprocess.run(
                    [python_exec, get_pip_script],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if run_result.returncode != 0:
                    details = (
                        (run_result.stderr or "").strip()
                        or (run_result.stdout or "").strip()
                        or "unknown error"
                    )
                    return False, f"get-pip bootstrap failed: {details}"
            except Exception as e:
                return False, f"Failed to bootstrap pip in venv: {e}"
            finally:
                try:
                    if os.path.exists(get_pip_script):
                        os.remove(get_pip_script)
                except Exception:
                    pass

            pip_check = subprocess.run(
                [python_exec, "-m", "pip", "--version"],
                check=False,
                capture_output=True,
                text=True,
            )
            if pip_check.returncode != 0:
                return False, "pip is still unavailable after bootstrap."
            return True, None

        def _ensure_riven_branch_system_dependencies():
            if not _is_riven_branch_mode():
                return True, None

            has_pkg_config = bool(shutil.which("pkg-config"))
            has_fuse3_pc = False
            if has_pkg_config:
                try:
                    has_fuse3_pc = (
                        subprocess.run(
                            ["pkg-config", "--exists", "fuse3"],
                            check=False,
                            capture_output=True,
                        ).returncode
                        == 0
                    )
                except Exception:
                    has_fuse3_pc = False
            has_compiler = bool(shutil.which("gcc"))

            if has_pkg_config and has_fuse3_pc and has_compiler:
                return True, None

            logger.info(
                "Riven Backend branch install requires FUSE3 build deps; attempting to install system packages."
            )
            apt_prefix = ["apt"] if os.geteuid() == 0 else ["sudo", "apt"]
            packages = [
                "pkg-config",
                "libfuse3-dev",
                "build-essential",
                "python3.13-dev",
            ]
            try:
                run_locked(
                    apt_prefix + ["update"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                run_locked(
                    apt_prefix + ["install", "-y"] + packages,
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError as exc:
                return (
                    False,
                    f"Unable to install Riven system dependencies automatically ({exc}). Install: {' '.join(packages)}",
                )
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                stdout = (exc.stdout or "").strip()
                details = stderr or stdout or str(exc)
                return (
                    False,
                    f"Failed to install Riven system dependencies ({' '.join(packages)}): {details}",
                )

            if not shutil.which("pkg-config"):
                return False, "pkg-config not found after dependency install."
            try:
                fuse_ok = (
                    subprocess.run(
                        ["pkg-config", "--exists", "fuse3"],
                        check=False,
                        capture_output=True,
                    ).returncode
                    == 0
                )
            except Exception:
                fuse_ok = False
            if not fuse_ok:
                return (
                    False,
                    "fuse3 pkg-config metadata not found after dependency install.",
                )

            return True, None

        def _resolve_python_venv_command():
            if key not in ("riven_backend", "neutarr", "kometa"):
                return ["python", "-m", "venv", "--clear", "venv"], None

            if key in ("neutarr", "kometa"):
                runtime_name = "NeutArr" if key == "neutarr" else "Kometa"
                preferred_python = "python3.12"
                if shutil.which(preferred_python):
                    # python3.12-venv is a separate package on Debian/Ubuntu;
                    # ensure it is present before attempting venv creation.
                    apt_prefix = ["apt"] if os.geteuid() == 0 else ["sudo", "apt"]
                    try:
                        run_locked(
                            apt_prefix + ["update"],
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                        run_locked(
                            apt_prefix + ["install", "-y", "python3.12-venv"],
                            check=True,
                            capture_output=True,
                            text=True,
                        )
                    except Exception:
                        pass  # Best-effort; venv creation will surface the error if needed

                    existing_venv_python = os.path.join(
                        config_dir, "venv", "bin", "python"
                    )
                    if os.path.exists(existing_venv_python):
                        existing_ver = ""
                        try:
                            existing_ver = subprocess.check_output(
                                [
                                    existing_venv_python,
                                    "-c",
                                    "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
                                ],
                                text=True,
                            ).strip()
                        except Exception:
                            existing_ver = ""

                        if existing_ver != "3.12":
                            logger.info(
                                "Existing %s venv uses Python %s; recreating with python3.12.",
                                runtime_name,
                                existing_ver or "unknown",
                            )
                            return [
                                preferred_python,
                                "-m",
                                "venv",
                                "--clear",
                                "venv",
                            ], None

                    return [
                        preferred_python,
                        "-m",
                        "venv",
                        "--clear",
                        "venv",
                    ], None

                logger.info(
                    "%s requires Python 3.12; attempting to install python3.12.",
                    runtime_name,
                )
                apt_prefix = ["apt"] if os.geteuid() == 0 else ["sudo", "apt"]
                try:
                    run_locked(
                        apt_prefix + ["update"],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    run_locked(
                        apt_prefix + ["install", "-y", "python3.12", "python3.12-venv"],
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                except FileNotFoundError as exc:
                    return (
                        None,
                        f"Unable to install python3.12 automatically ({exc}). Install python3.12/python3.12-venv and retry.",
                    )
                except subprocess.CalledProcessError as exc:
                    stderr = (exc.stderr or "").strip()
                    stdout = (exc.stdout or "").strip()
                    details = stderr or stdout or str(exc)
                    return (
                        None,
                        f"Failed to install python3.12 for {runtime_name} setup: {details}",
                    )

                if not shutil.which(preferred_python):
                    return (
                        None,
                        "python3.12 installation completed but executable was not found in PATH.",
                    )

                return [preferred_python, "-m", "venv", "--clear", "venv"], None

            if not _is_riven_branch_mode():
                return ["python", "-m", "venv", "--clear", "venv"], None

            preferred_python = "python3.13"
            if shutil.which(preferred_python):
                existing_venv_python = os.path.join(config_dir, "venv", "bin", "python")
                if os.path.exists(existing_venv_python):
                    existing_ver = ""
                    try:
                        existing_ver = subprocess.check_output(
                            [
                                existing_venv_python,
                                "-c",
                                "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')",
                            ],
                            text=True,
                        ).strip()
                    except Exception:
                        existing_ver = ""

                    if existing_ver != "3.13":
                        logger.info(
                            "Existing Riven Backend venv uses Python %s; recreating with python3.13.",
                            existing_ver or "unknown",
                        )
                        return [preferred_python, "-m", "venv", "--clear", "venv"], None

                return [preferred_python, "-m", "venv", "--clear", "venv"], None

            logger.info(
                "Riven Backend branch install requires Python ~=3.13.0; attempting to install python3.13."
            )
            apt_prefix = ["apt"] if os.geteuid() == 0 else ["sudo", "apt"]
            try:
                run_locked(
                    apt_prefix + ["update"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                run_locked(
                    apt_prefix + ["install", "-y", "python3.13", "python3.13-venv"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError as exc:
                return (
                    None,
                    f"Unable to install python3.13 automatically ({exc}). Install python3.13/python3.13-venv and retry.",
                )
            except subprocess.CalledProcessError as exc:
                stderr = (exc.stderr or "").strip()
                stdout = (exc.stdout or "").strip()
                details = stderr or stdout or str(exc)
                return (
                    None,
                    f"Failed to install python3.13 for Riven Backend branch setup: {details}",
                )

            if not shutil.which(preferred_python):
                return (
                    None,
                    "python3.13 installation completed but executable was not found in PATH.",
                )

            return [preferred_python, "-m", "venv", "--clear", "venv"], None

        requirements_file = (
            os.path.join(config_dir, "requirements.txt")
            if os.path.exists(os.path.join(config_dir, "requirements.txt"))
            else None
        )

        if key == "cli_debrid":
            requirements_file = (
                os.path.join(config_dir, "requirements-linux.txt")
                if os.path.exists(os.path.join(config_dir, "requirements-linux.txt"))
                else None
            )

        poetry_install = key in ("riven_backend", "neutarr")

        logger.info(f"Setting up Python environment in {config_dir}")

        venv_path = os.path.join(config_dir, "venv")
        python_cache_segment = (
            f"py{sys.version_info.major}.{sys.version_info.minor}-{platform.machine()}"
        )
        cache_root = shared_cache_path("python", python_cache_segment)
        pip_cache = os.path.join(cache_root, "pip")
        poetry_cache = os.path.join(cache_root, "pypoetry")
        os.makedirs(pip_cache, exist_ok=True)
        os.makedirs(poetry_cache, exist_ok=True)
        _prepare_shared_build_cache(cache_root)

        success, error = _ensure_riven_branch_system_dependencies()
        if not success:
            return False, error

        venv_setup_cmd, venv_setup_error = _resolve_python_venv_command()
        if venv_setup_error:
            return False, venv_setup_error

        venv_bootstrapped_without_pip = False
        success, error = _run_setup_process("python_env_setup", venv_setup_cmd)
        if (
            not success
            and (key == "neutarr" or _is_riven_branch_mode())
            and isinstance(error, str)
            and (
                "ensurepip" in error.lower()
                or "returned non-zero exit status 1" in error.lower()
            )
        ):
            logger.warning(
                "python_env_setup failed during ensurepip; retrying venv creation without pip."
            )
            python_binary = (
                venv_setup_cmd[0]
                if isinstance(venv_setup_cmd, list) and venv_setup_cmd
                else ("python3.12" if key == "neutarr" else "python3.13")
            )
            retry_cmd = [
                python_binary,
                "-m",
                "venv",
                "--clear",
                "--without-pip",
                "venv",
            ]
            success, error = _run_setup_process("python_env_setup", retry_cmd)
            if success:
                venv_bootstrapped_without_pip = True

        if not success:
            return False, f"Error creating Python virtual environment: {error}"

        logger.debug(f"venv_path: {venv_path} for {key}")
        python_executable = os.path.abspath(f"{venv_path}/bin/python")
        poetry_executable = os.path.abspath(f"{venv_path}/bin/poetry")
        pip_executable = os.path.abspath(f"{venv_path}/bin/pip")
        base_env = os.environ.copy()
        base_env["PIP_CACHE_DIR"] = pip_cache

        if venv_bootstrapped_without_pip:
            success, error = _bootstrap_venv_pip(python_executable)
            if not success:
                return False, f"Error bootstrapping pip for Python venv: {error}"

        if requirements_file is not None:
            install_cmd = f"{pip_executable} install -r {requirements_file}"
            logger.debug(f"Installing requirements from {requirements_file} for {key}")
            success, error = _run_setup_process(
                "install_requirements",
                ["/bin/bash", "-c", install_cmd],
                env=base_env,
            )
            if not success:
                return False, f"Error installing requirements: {error}"

            logger.info(f"Installed requirements from {requirements_file}")

        if poetry_install is True:
            logger.debug(f"Installing Poetry for {key}")
            # Poetry must not run from the application venv that it is about to
            # synchronize. ``poetry install --sync`` legitimately removes tools
            # that are not declared by the application, which previously removed
            # Poetry itself mid-command for Riven. Keep a controller-owned,
            # service-scoped tool environment in the verified dependency cache.
            poetry_tool_dir = shared_cache_path(
                "python",
                python_cache_segment,
                "poetry-tool",
                key,
            )
            _prepare_shared_build_cache(poetry_tool_dir)
            poetry_tool_python = os.path.join(poetry_tool_dir, "bin", "python")
            poetry_executable = os.path.join(poetry_tool_dir, "bin", "poetry")
            if not os.path.isfile(poetry_tool_python):
                success, error = _run_setup_process(
                    "poetry_env_setup",
                    [sys.executable, "-m", "venv", "--clear", poetry_tool_dir],
                    env=base_env,
                )
                if not success:
                    return False, f"Error creating Poetry tool environment: {error}"

            env = base_env.copy()
            env["PATH"] = f"{venv_path}/bin:" + env["PATH"]
            env["POETRY_VIRTUALENVS_CREATE"] = "false"
            env["VIRTUAL_ENV"] = venv_path
            env["POETRY_CACHE_DIR"] = poetry_cache
            env["POETRY_CONFIG_DIR"] = os.path.join(cache_root, "pypoetry", "config")
            env["POETRY_VIRTUALENVS_PATH"] = os.path.join(
                cache_root, "pypoetry", "virtualenvs"
            )

            success, error = _run_setup_process(
                "install_poetry",
                [poetry_tool_python, "-m", "pip", "install", "poetry"],
                suppress_logging=False,
                env=base_env,
            )
            if not success:
                return False, f"Error installing Poetry: {error}"

            success, error = _maybe_patch_riven_plexapi_dependency(
                process_handler, key, config_dir, poetry_executable, env
            )
            if not success:
                return False, error

            success, error = _run_setup_process(
                "poetry_install",
                [
                    poetry_executable,
                    "install",
                    "--no-root",
                    "--without",
                    "dev",
                    "--sync",
                ],
                suppress_logging=False,
                env=env,
            )
            if not success:
                if (
                    key == "riven_backend"
                    and process_handler.stderr
                    and "Current Python version" in process_handler.stderr
                    and "is not allowed by the project" in process_handler.stderr
                ):
                    return (
                        False,
                        f"Riven Backend requires a newer Python runtime for this branch. {error}",
                    )
                return False, f"Error installing dependencies with Poetry: {error}"

            logger.info(f"Poetry environment setup complete at {venv_path}")

        cli_config = (
            dict(CONFIG_MANAGER.get("cli_debrid") or {}) if key == "cli_debrid" else {}
        )
        cli_config["config_dir"] = config_dir
        if (
            key == "cli_debrid"
            and cli_default_launch_is_managed(cli_config)
            and cli_source_supports_builtin(cli_config, installed=True)
        ):
            # Clyde's upstream requirements still pin Supervisor 4.2.5, which
            # imports removed pkg_resources on modern setuptools. Repair only
            # this application's environment, never DUMB's controller venv.
            success, error = _run_setup_process(
                "clyde_supervisor_setup",
                [
                    python_executable,
                    "-m",
                    "pip",
                    "install",
                    "--upgrade",
                    "supervisor==4.3.0",
                ],
                env=base_env,
            )
            if not success:
                return False, f"Clyde process supervisor setup failed: {error}"
            # Match the image's existing CVE-2026-41066 workaround rather than
            # downgrading back to lxml 5 on a source update. Only the audited
            # NyaaPy 0.7 cap is widened, followed by the normal pip check.
            success, error = _run_setup_process(
                "clyde_dependency_repair",
                [
                    python_executable,
                    str(Path(__file__).with_name("clyde_dependencies.py")),
                ],
                env=base_env,
            )
            if not success:
                return False, f"Clyde dependency compatibility repair failed: {error}"
            success, error = _run_setup_process(
                "clyde_lxml_setup",
                [
                    python_executable,
                    "-m",
                    "pip",
                    "install",
                    "--upgrade",
                    "--no-deps",
                    "lxml>=6.1.0,<7.0.0",
                ],
                env=base_env,
            )
            if not success:
                return False, f"Clyde lxml dependency setup failed: {error}"
            engine_root = Path(config_dir) / "engine"
            if (engine_root / "go.mod").is_file():
                engine_bin = Path(config_dir) / "bin" / "clid-engine"
                engine_bin.parent.mkdir(parents=True, exist_ok=True)
                build_env = {**base_env, "CGO_ENABLED": "1"}
                success, error = _run_setup_process(
                    "clyde_engine_build",
                    [
                        "/bin/bash",
                        str(Path(__file__).with_name("build_mount_helper.sh")),
                        "clyde",
                        str(engine_root),
                        "-o",
                        str(engine_bin),
                        "./cmd/clid-engine",
                    ],
                    env=build_env,
                )
                if not success:
                    return False, f"Clyde built-in mount engine build failed: {error}"

        success, error = _run_setup_process(
            "python_dependency_check",
            [python_executable, "-m", "pip", "check"],
            env=base_env,
        )
        if not success:
            return False, f"Python dependency verification failed: {error}"

        logger.info(f"Python environment setup complete")
        return True, None

    except Exception as e:
        return False, f"Error during Python environment setup: {e}"


def _extract_target_frameworks(project_file_path):
    frameworks = []
    if not project_file_path or not os.path.isfile(project_file_path):
        return frameworks
    try:
        with open(project_file_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except Exception as e:
        logger.debug("Failed reading project file %s: %s", project_file_path, e)
        return frameworks

    single_matches = re.findall(r"<TargetFramework>([^<]+)</TargetFramework>", content)
    multi_matches = re.findall(r"<TargetFrameworks>([^<]+)</TargetFrameworks>", content)
    frameworks.extend(single_matches)
    for raw in multi_matches:
        frameworks.extend(raw.split(";"))
    return [fw.strip() for fw in frameworks if fw and fw.strip()]


def _target_framework_major(target_framework):
    if not target_framework:
        return None
    tf = str(target_framework).strip().lower()
    match = re.match(r"net(\d+)(?:\.\d+)?", tf)
    if not match:
        return None
    try:
        return int(match.group(1))
    except Exception:
        return None


def _required_dotnet_sdk_major(project_paths=None, restore_project_path=None):
    project_paths = project_paths or []
    project_files = []

    for path in project_paths:
        if not path:
            continue
        if os.path.isfile(path) and path.endswith(".csproj"):
            project_files.append(path)
        elif os.path.isdir(path):
            for root, _dirs, files in os.walk(path):
                for file_name in files:
                    if file_name.endswith(".csproj"):
                        project_files.append(os.path.join(root, file_name))
                break

    if (
        restore_project_path
        and os.path.isfile(restore_project_path)
        and restore_project_path.endswith(".csproj")
    ):
        project_files.append(restore_project_path)

    required_major = None
    for project_file in project_files:
        for framework in _extract_target_frameworks(project_file):
            major = _target_framework_major(framework)
            if major is None:
                continue
            required_major = (
                major if required_major is None else max(required_major, major)
            )
    return required_major


def _dotnet_sdk_major(dotnet_cmd, env):
    try:
        result = subprocess.run(
            [dotnet_cmd, "--version"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )
        version = (result.stdout or "").strip()
        if result.returncode != 0 or not version:
            return None
        match = re.match(r"(\d+)\.", version)
        if not match:
            return None
        return int(match.group(1))
    except Exception as e:
        logger.debug("Failed to query dotnet version from %s: %s", dotnet_cmd, e)
        return None


def _ensure_local_dotnet_sdk(
    config_dir, env, required_major, force_reinstall: bool = False
):
    install_root = Path(config_dir, ".dotnet-sdk")
    with _get_install_lock(f"dotnet-sdk:{install_root.resolve()}"):
        return _provision_local_dotnet_sdk(
            config_dir, env, required_major, force_reinstall
        )


def _run_dotnet_bootstrap(command, env, timeout):
    """Bound a bootstrap command and terminate its descendants on failure."""
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _dotnet_sdk_release_archive(script_path, env, required_major):
    """Resolve a signed installer's selected SDK to Microsoft's SHA-512 metadata."""
    command = [
        "/bin/bash",
        str(script_path),
        "--channel",
        f"{required_major}.0",
        "--dry-run",
        "--no-path",
    ]
    process = _run_dotnet_bootstrap(command, env=env, timeout=180)
    if process.returncode != 0:
        process = _run_dotnet_bootstrap(
            command + ["--quality", "preview"], env=env, timeout=180
        )
    if process.returncode != 0:
        error = (process.stderr or "").strip().splitlines()[-1:] or [""]
        raise ValueError(f"SDK {required_major} resolution failed: {' '.join(error)}")

    urls = re.findall(
        r"^dotnet-install: URL #\d+ - [^:]+: (https://\S+)$",
        process.stdout or "",
        re.MULTILINE,
    )
    if not urls:
        raise ArtifactVerificationError("Installer did not resolve an SDK archive.")
    selected_url = urls[0]
    parsed_url = urllib.parse.urlsplit(selected_url)
    archive_name = Path(parsed_url.path).name
    version_match = re.fullmatch(
        r"dotnet-sdk-(\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?)-(linux(?:-musl)?-[A-Za-z0-9]+)\.tar\.gz",
        archive_name,
    )
    if (
        parsed_url.hostname
        not in {"builds.dotnet.microsoft.com", "download.visualstudio.microsoft.com"}
        or parsed_url.username is not None
        or parsed_url.password is not None
        or parsed_url.port not in {None, 443}
        or parsed_url.query
        or parsed_url.fragment
        or version_match is None
        or int(version_match.group(1).split(".")[0]) != required_major
    ):
        raise ArtifactVerificationError(
            "Installer resolved an unsupported SDK archive."
        )

    sdk_version = version_match.group(1)
    response = requests.get(
        "https://builds.dotnet.microsoft.com/dotnet/release-metadata/"
        f"{required_major}.0/releases.json",
        timeout=30,
    )
    response.raise_for_status()
    metadata = response.json()
    hashes = set()
    for release in metadata.get("releases", []):
        sdks = [release.get("sdk", {})] + release.get("sdks", [])
        for sdk in sdks:
            if sdk.get("version") != sdk_version:
                continue
            for archive in sdk.get("files", []):
                if archive.get("url") == selected_url:
                    hashes.add(str(archive.get("hash") or "").lower())
    if len(hashes) != 1 or not re.fullmatch(r"[0-9a-f]{128}", next(iter(hashes), "")):
        raise ArtifactVerificationError(
            "Selected SDK archive has no unambiguous published SHA-512 checksum."
        )
    return selected_url, sdk_version, hashes.pop()


def _download_verified_dotnet_sdk(url, archive_path, expected_sha512):
    """Hash the complete SDK before any extraction or executable probe."""
    response = requests.get(url, stream=True, timeout=(15, 300))
    try:
        response.raise_for_status()
        digest = hashlib.sha512()
        downloaded = 0
        limit = downloader._archive_limits()["download_bytes"]
        with archive_path.open("wb") as archive:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                downloaded += len(chunk)
                if downloaded > limit:
                    raise ArtifactVerificationError(
                        "SDK exceeds the download size limit."
                    )
                digest.update(chunk)
                archive.write(chunk)
        if digest.hexdigest() != expected_sha512:
            raise ArtifactVerificationError(
                "SDK archive failed its published SHA-512 verification."
            )
    finally:
        response.close()


def _provision_local_dotnet_sdk(config_dir, env, required_major, force_reinstall):
    install_root = Path(config_dir, ".dotnet-sdk")
    dotnet_cmd = str(install_root / "dotnet")
    selected_env = dict(env)
    selected_env["DOTNET_ROOT"] = str(install_root)
    selected_env["PATH"] = f"{install_root}:{env.get('PATH', '')}"
    selected_env["DUMB_DOTNET_BIN"] = dotnet_cmd
    if not force_reinstall and install_root.joinpath("dotnet").is_file():
        existing_major = _dotnet_sdk_major(dotnet_cmd, selected_env)
        if existing_major is not None and existing_major >= required_major:
            env.update(selected_env)
            return True, None, dotnet_cmd

    trust_root = stage_name = None
    config_fd = stage_fd = candidate_fd = None
    retain_backup = False
    stage_trusted = False
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        if install_root.is_symlink() or (
            install_root.exists() and not install_root.is_dir()
        ):
            raise ValueError("Managed SDK installation is not a real directory.")
        tmp_stat = os.stat("/tmp", follow_symlinks=False)
        if (
            not stat.S_ISDIR(tmp_stat.st_mode)
            or tmp_stat.st_uid != 0
            or (tmp_stat.st_mode & 0o022 and not tmp_stat.st_mode & stat.S_ISVTX)
        ):
            raise ArtifactVerificationError("No protected /tmp verification directory.")
        # Extraction resolves real paths, so this stage must have a parent that
        # a managed service cannot rename or substitute.
        trust_root = Path(tempfile.mkdtemp(prefix="dumb-dotnet-verify-", dir="/tmp"))
        bootstrap_env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": str(trust_root),
            "DOTNET_CLI_HOME": str(trust_root / "cli"),
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_SKIP_FIRST_TIME_EXPERIENCE": "1",
            "LANG": "C.UTF-8",
        }
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
            if name in env:
                bootstrap_env[name] = env[name]
        script_path = trust_root / "dotnet-install.sh"
        signature_path = trust_root / "dotnet-install.sig"
        for name, destination in (
            ("dotnet-install.sh", script_path),
            ("dotnet-install.sig", signature_path),
        ):
            response = requests.get(f"https://dot.net/v1/{name}", timeout=30)
            try:
                response.raise_for_status()
                destination.write_bytes(response.content)
            finally:
                response.close()
        verify_publisher_signature(script_path, signature_path, "dotnet")
        sdk_url, sdk_version, sdk_sha512 = _dotnet_sdk_release_archive(
            script_path, bootstrap_env, required_major
        )
        archive_path = trust_root / "sdk.tar.gz"
        _download_verified_dotnet_sdk(sdk_url, archive_path, sdk_sha512)
        verified_root = trust_root / "candidate"
        verified_root.mkdir()
        with archive_path.open("rb") as archive:
            downloader._extract_tarfile(archive, str(verified_root))
        candidate_env = dict(bootstrap_env)
        candidate_env["DOTNET_ROOT"] = str(verified_root)
        candidate_cmd = str(verified_root / "dotnet")
        process = _run_dotnet_bootstrap(
            [candidate_cmd, "--version"], env=candidate_env, timeout=30
        )
        if process.returncode != 0 or (process.stdout or "").strip() != sdk_version:
            raise ArtifactVerificationError(
                "Verified SDK archive does not expose its selected SDK version."
            )

        config_fd = os.open(os.path.realpath(config_dir), directory_flags)
        config_path = Path(f"/proc/{os.getpid()}/fd/{config_fd}")
        stage_name = Path(
            tempfile.mkdtemp(prefix=".dumb-dotnet-sdk-", dir=str(config_path))
        )
        stage_fd = os.open(stage_name, directory_flags)
        stage_stat = os.fstat(stage_fd)
        if not stat.S_ISDIR(stage_stat.st_mode) or stage_stat.st_uid != os.geteuid():
            raise ArtifactVerificationError(
                "SDK activation directory is not controller-owned "
                f"(owner UID {stage_stat.st_uid}, expected {os.geteuid()})."
            )
        if os.listdir(stage_fd):
            raise ArtifactVerificationError(
                "SDK activation directory is not empty; existing contents preserved."
            )
        # NAS ACL inheritance may override mkdir's requested mode. Harden only
        # this new, empty, controller-owned directory through its held descriptor.
        os.fchmod(stage_fd, 0o700)
        stage_stat = os.fstat(stage_fd)
        if (
            stage_stat.st_uid != os.geteuid()
            or stat.S_IMODE(stage_stat.st_mode) != 0o700
        ):
            raise ArtifactVerificationError(
                "SDK activation directory is not private "
                f"(owner UID {stage_stat.st_uid}, expected {os.geteuid()}, "
                f"mode {stat.S_IMODE(stage_stat.st_mode):04o}, expected 0700)."
            )
        if os.listdir(stage_fd):
            raise ArtifactVerificationError(
                "SDK activation directory changed during hardening; contents preserved."
            )
        stage_trusted = True
        stage_root = Path(f"/proc/{os.getpid()}/fd/{stage_fd}")
        # copytree preserves these supplied FD paths; it does not resolve them
        # back through the mutable service directory.
        candidate_root = stage_root / "candidate"
        shutil.copytree(verified_root, candidate_root, symlinks=True)
        candidate_fd = os.open(candidate_root, directory_flags)
        os.chmod(candidate_root, 0o755)
        success, error = chown_recursive(str(candidate_root), user_id, group_id)
        if not success:
            raise OSError(error)
        try:
            previous_stat = os.stat(
                ".dotnet-sdk", dir_fd=config_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            previous_stat = None
        if previous_stat is not None and not stat.S_ISDIR(previous_stat.st_mode):
            raise ValueError("Managed SDK installation changed to an unsafe entry.")
        if previous_stat is not None:
            os.replace(
                ".dotnet-sdk", "previous", src_dir_fd=config_fd, dst_dir_fd=stage_fd
            )
        try:
            os.replace(
                "candidate", ".dotnet-sdk", src_dir_fd=stage_fd, dst_dir_fd=config_fd
            )
        except OSError as activation_error:
            try:
                if previous_stat is not None:
                    os.replace(
                        "previous",
                        ".dotnet-sdk",
                        src_dir_fd=stage_fd,
                        dst_dir_fd=config_fd,
                    )
            except OSError as rollback_error:
                retain_backup = previous_stat is not None
                raise OSError(
                    f"SDK activation failed ({activation_error}); restore failed "
                    f"({rollback_error}). Previous SDK retained at "
                    f"{Path(config_dir) / stage_name.name / 'previous'}."
                ) from rollback_error
            raise
        env.update(selected_env)
        return True, None, dotnet_cmd
    except Exception as e:
        return (
            False,
            f"Failed provisioning verified .NET SDK {required_major}: {e}",
            None,
        )
    finally:
        if trust_root is not None:
            shutil.rmtree(trust_root, ignore_errors=True)
        if stage_fd is not None and stage_trusted and not retain_backup:
            with os.scandir(stage_fd) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.name, dir_fd=stage_fd, ignore_errors=True)
                    else:
                        os.unlink(entry.name, dir_fd=stage_fd)
            pinned_stat = os.fstat(stage_fd)
            with os.scandir(config_fd) as entries:
                for entry in entries:
                    if entry.inode() != pinned_stat.st_ino:
                        continue
                    try:
                        named_stat = entry.stat(follow_symlinks=False)
                        if (named_stat.st_dev, named_stat.st_ino) == (
                            pinned_stat.st_dev,
                            pinned_stat.st_ino,
                        ):
                            os.rmdir(entry.name, dir_fd=config_fd)
                            break
                    except FileNotFoundError:
                        continue
        for descriptor in (candidate_fd, stage_fd, config_fd):
            if descriptor is not None:
                os.close(descriptor)


def setup_dotnet_environment(
    process_handler,
    key,
    config_dir,
    project_paths=None,
    output_dir=None,
    restore_project_path=None,
    env=None,
):
    try:
        logger.info(f"Setting up .NET environment in {config_dir}")
        process_env = os.environ.copy()
        process_env.update(env or {})
        env = process_env
        dotnet_cmd = env.get("DUMB_DOTNET_BIN") or "dotnet"
        if key == "zilean":
            try:
                changed_files = prepare_zilean_for_net10(config_dir)
                if changed_files:
                    logger.info(
                        "Prepared %s Zilean source file(s) for .NET 10.",
                        len(changed_files),
                    )
                else:
                    logger.info("Zilean source already targets .NET 10.")
            except ValueError as e:
                return False, f"Unable to prepare Zilean for .NET 10: {e}"
            if project_paths is None:
                project_paths = [
                    os.path.join(config_dir, "src/Zilean.ApiService"),
                    os.path.join(config_dir, "src/Zilean.Scraper"),
                ]
        nuget_packages = shared_cache_path("nuget", platform.machine(), "packages")
        _prepare_shared_build_cache(nuget_packages)
        env["NUGET_PACKAGES"] = nuget_packages
        restore_target = restore_project_path or config_dir
        required_major = (
            10
            if key == "zilean"
            else _required_dotnet_sdk_major(project_paths, restore_target)
        )
        current_major = _dotnet_sdk_major(dotnet_cmd, env)
        if required_major is not None and (
            current_major is None or current_major < required_major
        ):
            logger.info(
                "Detected target framework requiring .NET SDK %s (current SDK: %s). Installing local SDK.",
                required_major,
                current_major if current_major is not None else "unknown",
            )
            success, error, local_dotnet_cmd = _ensure_local_dotnet_sdk(
                config_dir, env, required_major
            )
            if not success:
                return False, error
            dotnet_cmd = local_dotnet_cmd

        selected_major = _dotnet_sdk_major(dotnet_cmd, env)
        if required_major is not None and (
            selected_major is None or selected_major < required_major
        ):
            return (
                False,
                f"Selected dotnet executable {dotnet_cmd} does not expose the required .NET SDK {required_major}.",
            )
        logger.info(
            "Using .NET SDK %s from %s for %s restore.",
            selected_major if selected_major is not None else "unknown",
            dotnet_cmd,
            key,
        )

        def _restore_with(selected_dotnet_cmd):
            restore_command = [
                selected_dotnet_cmd,
                "restore",
                restore_target,
                "/nodeReuse:false",
            ]
            lock_candidates = []
            if os.path.isdir(restore_target):
                lock_candidates.append(
                    os.path.join(restore_target, "packages.lock.json")
                )
            else:
                lock_candidates.append(
                    os.path.join(os.path.dirname(restore_target), "packages.lock.json")
                )
            if any(os.path.isfile(path) for path in lock_candidates):
                restore_command.append("--locked-mode")
            success, start_error = process_handler.start_process(
                "dotnet_env_restore",
                config_dir,
                restore_command,
                env=env,
            )
            if not success:
                details = (
                    process_handler.stderr
                    or process_handler.stdout
                    or start_error
                    or "dotnet restore failed before producing output"
                )
                return False, details, process_handler.returncode
            process_handler.wait("dotnet_env_restore")
            if process_handler.returncode != 0:
                details = (
                    process_handler.stderr
                    or process_handler.stdout
                    or f"dotnet restore exited with code {process_handler.returncode}"
                )
                return False, details, process_handler.returncode
            return True, None, process_handler.returncode

        isolated_nuget = None
        restore_success, restore_error, restore_returncode = _restore_with(dotnet_cmd)
        restore_text = str(restore_error or "").lower()
        nuget_cache_error = any(
            marker in restore_text
            for marker in (
                "hash mismatch",
                "integrity",
                "central directory corrupt",
                "invalid package",
                "unexpected end of file",
            )
        )
        cache_settings = (CONFIG_MANAGER.get("dumb") or {}).get("install_cache") or {}
        if (
            not restore_success
            and nuget_cache_error
            and cache_settings.get("clean_retry", True)
        ):
            isolated_nuget = tempfile.mkdtemp(prefix="dumb-nuget-clean-")
            env["NUGET_PACKAGES"] = isolated_nuget
            logger.warning(
                "NuGet reported possible shared-cache corruption; retrying once with an isolated clean package directory."
            )
            restore_success, restore_error, restore_returncode = _restore_with(
                dotnet_cmd
            )
        if (
            not restore_success
            and required_major is not None
            and (
                restore_returncode == 145
                or "no .net sdks were found" in str(restore_error).lower()
                or "application 'restore' does not exist" in str(restore_error).lower()
            )
        ):
            logger.warning(
                ".NET restore could not find an SDK through %s. Reinstalling the managed local SDK %s and retrying once.",
                dotnet_cmd,
                required_major,
            )
            success, error, repaired_dotnet_cmd = _ensure_local_dotnet_sdk(
                config_dir,
                env,
                required_major,
                force_reinstall=True,
            )
            if not success:
                return False, error
            repaired_major = _dotnet_sdk_major(repaired_dotnet_cmd, env)
            if repaired_major is None or repaired_major < required_major:
                return (
                    False,
                    f"Repaired dotnet executable {repaired_dotnet_cmd} does not expose the required .NET SDK {required_major}.",
                )
            dotnet_cmd = repaired_dotnet_cmd
            logger.info(
                "Retrying %s restore with repaired .NET SDK %s from %s.",
                key,
                repaired_major,
                dotnet_cmd,
            )
            restore_success, restore_error, restore_returncode = _restore_with(
                dotnet_cmd
            )

        if not restore_success:
            return False, f"Error running dotnet restore: {restore_error}"
        if project_paths is None:
            project_paths = []
        for project_path in project_paths:
            if os.path.exists(project_path):
                logger.info(f"Publishing .NET project {project_path}")
                output_path = output_dir or os.path.join(config_dir, "app")
                publish_properties = []
                if key == "infinidysk":
                    # InfiniDysk main vendors third-party projects whose .NET code
                    # quality analyzers are promoted to errors by the upstream
                    # branch configuration. Official archives contain the same
                    # compiled code. Disable analyzer execution for DUMB's runtime
                    # source publish while retaining compiler and MSBuild failures.
                    publish_properties = [
                        "/p:RunAnalyzers=false",
                        "/p:EnableNETAnalyzers=false",
                    ]
                process_handler.start_process(
                    "dotnet_publish",
                    config_dir,
                    [
                        dotnet_cmd,
                        "publish",
                        project_path,
                        "-c",
                        "Release",
                        "--no-restore",
                        "-o",
                        output_path,
                        "/nodeReuse:false",
                        "/p:UseSharedCompilation=false",
                        *publish_properties,
                    ],
                    env=env,
                )
                process_handler.wait("dotnet_publish")
                if process_handler.returncode != 0:
                    return (
                        False,
                        f"Error publishing .NET project {project_path}: {process_handler.stderr}",
                    )

        if key == "zilean":
            zilean_output = output_dir or os.path.join(config_dir, "app")
            for runtime_config in (
                "zilean-api.runtimeconfig.json",
                "scraper.runtimeconfig.json",
            ):
                runtime_config_path = os.path.join(zilean_output, runtime_config)
                try:
                    with open(runtime_config_path, "r", encoding="utf-8") as f:
                        runtime_data = json.load(f)
                    target_framework = runtime_data["runtimeOptions"]["tfm"]
                except (OSError, KeyError, TypeError, json.JSONDecodeError) as e:
                    return False, f"Unable to verify {runtime_config}: {e}"
                if target_framework != "net10.0":
                    return (
                        False,
                        f"{runtime_config} targets {target_framework}, expected net10.0",
                    )

        if isolated_nuget:
            shutil.rmtree(isolated_nuget, ignore_errors=True)
        logger.info(f".NET environment setup complete")
        return True, None

    except Exception as e:
        return False, f"Error during .NET environment setup: {e}"


def vite_modifications(config_dir):
    try:
        vite_config_path = os.path.join(config_dir, "vite.config.ts")
        if os.path.isfile(vite_config_path):
            with open(vite_config_path, "r") as file:
                lines = file.readlines()
            build_section_exists = any("build:" in line for line in lines)
            if not build_section_exists:
                for i, line in enumerate(lines):
                    if line.strip().startswith("export default defineConfig({"):
                        lines.insert(
                            i + 1, "    build: {\n        minify: false\n    },\n"
                        )
                        break
            with open(vite_config_path, "w") as file:
                file.writelines(lines)
            logger.debug("vite.config.ts modified to disable minification")
        else:
            logger.info(
                "vite.config.ts not found at %s; skipping vite minify patch.",
                vite_config_path,
            )

        about_page_path = os.path.join(
            config_dir, "src", "routes", "settings", "about", "+page.server.ts"
        )
        if os.path.isfile(about_page_path):
            with open(about_page_path, "r") as file:
                about_page_lines = file.readlines()
            modified_version_path = False
            for i, line in enumerate(about_page_lines):
                if "versionFilePath: string = '/riven/version.txt';" in line:
                    about_page_lines[i] = line.replace(
                        "/riven/version.txt", "/riven/frontend/version.txt"
                    )
                    modified_version_path = True
                    logger.debug(
                        "Modified versionFilePath in +page.server.ts to point to /riven/frontend/version.txt"
                    )
                    break
            if modified_version_path:
                with open(about_page_path, "w") as file:
                    file.writelines(about_page_lines)
            else:
                logger.debug(
                    "No versionFilePath override needed in %s; leaving file unchanged.",
                    about_page_path,
                )
        else:
            logger.info(
                "Riven about page server file not found at %s; skipping versionFilePath patch.",
                about_page_path,
            )
        return True, None

    except Exception as e:
        return False, f"Error modifying vite.config.ts: {e}"


def setup_bun_environment(process_handler, config_dir):
    try:
        _chown_recursive_or_raise(config_dir, user_id, group_id)
        bun_install = os.getenv("BUN_INSTALL", "/config/.bun")
        bun_bin = os.path.join(bun_install, "bin", "bun")
        bun_runtime_cache = os.getenv(
            "DUMB_BUN_CACHE_ROOT", shared_cache_path("bun", platform.machine())
        )
        os.makedirs(bun_install, exist_ok=True)
        _prepare_shared_build_cache(bun_runtime_cache)
        _chown_recursive_or_raise(bun_install, user_id, group_id)

        env = os.environ.copy()
        env["BUN_INSTALL"] = bun_install
        env["BUN_INSTALL_CACHE_DIR"] = bun_runtime_cache
        env["HOME"] = config_dir
        env["PATH"] = f"{os.path.join(bun_install, 'bin')}:{env.get('PATH', '')}"
        env.setdefault("CI", "1")
        env.setdefault("HUSKY", "0")
        env.setdefault("npm_config_fund", "false")
        env.setdefault("npm_config_audit", "false")

        success, error = ensure_bun_runtime(
            process_handler, config_dir, env, user_id, group_id
        )
        if not success:
            return False, error

        _prepare_shared_build_cache(bun_runtime_cache)
        bun_install_command = [bun_bin, "install"]
        if os.path.isfile(os.path.join(config_dir, "bun.lock")) or os.path.isfile(
            os.path.join(config_dir, "bun.lockb")
        ):
            bun_install_command.append("--frozen-lockfile")
        process_handler.start_process(
            "bun_install", config_dir, bun_install_command, env=env
        )
        process_handler.wait("bun_install")
        if process_handler.returncode != 0:
            return False, f"Error during bun install: {process_handler.stderr}"

        package_json_path = os.path.join(config_dir, "package.json")
        scripts = {}
        if os.path.isfile(package_json_path):
            with open(package_json_path, "r") as f:
                package_data = json.load(f)
                scripts = package_data.get("scripts", {}) or {}

        if scripts.get("build"):
            process_handler.start_process(
                "bun_build", config_dir, [bun_bin, "run", "build"], env=env
            )
            process_handler.wait("bun_build")
            if process_handler.returncode != 0:
                return False, f"Error during bun build: {process_handler.stderr}"

        if scripts.get("migrate"):
            process_handler.start_process(
                "bun_migrate", config_dir, [bun_bin, "run", "migrate"], env=env
            )
            process_handler.wait("bun_migrate")
            if process_handler.returncode != 0:
                return False, f"Error during bun migrate: {process_handler.stderr}"

        _chown_recursive_or_raise(config_dir, user_id, group_id)
        _prepare_shared_build_cache(bun_runtime_cache)
        logger.info("Bun environment setup complete")
        return True, None
    except Exception as e:
        return False, f"Error during Bun setup: {e}"


def setup_pnpm_environment(
    process_handler,
    config_dir,
    *,
    skip_build=False,
    allow_unsupported_node=False,
):
    try:
        _chown_recursive_if_needed(config_dir, user_id, group_id)

        def _parse_required_pnpm_major():
            package_json_path = os.path.join(config_dir, "package.json")
            if not os.path.isfile(package_json_path):
                return None
            try:
                with open(package_json_path, "r") as f:
                    package_data = json.load(f)
                package_manager = str(package_data.get("packageManager") or "")
                package_match = re.search(r"pnpm@(\d+)", package_manager)
                if package_match:
                    return package_match.group(1)
                pnpm_req = (package_data.get("engines", {}) or {}).get("pnpm")
                match = re.search(r"(\d+)", str(pnpm_req or ""))
                return match.group(1) if match else None
            except Exception as e:
                logger.debug("Failed to parse pnpm engine requirement: %s", e)
                return None

        required_major = _parse_required_pnpm_major()
        pnpm_runtime_dir = os.getenv(
            "DUMB_PNPM_STORE_ROOT",
            shared_cache_path("pnpm", f"v{required_major or 'default'}"),
        )
        pnpm_store_dir = os.path.join(pnpm_runtime_dir, "store")
        npm_cache_dir = os.path.join(pnpm_runtime_dir, "npm-cache")
        os.makedirs(pnpm_store_dir, exist_ok=True)
        os.makedirs(npm_cache_dir, exist_ok=True)
        _prepare_shared_build_cache(pnpm_runtime_dir)

        pnpm_children, pnpm_network = pnpm_concurrency()
        logger.info(
            "Using pnpm concurrency child=%s network=%s for %s.",
            pnpm_children,
            pnpm_network,
            config_dir,
        )

        npmrc_path = os.path.join(config_dir, ".npmrc")
        npmrc_settings = {
            "store-dir": pnpm_store_dir,
            "child-concurrency": pnpm_children,
            "network-concurrency": pnpm_network,
            "fetch-retries": 10,
            "fetch-retry-factor": 3,
            "fetch-retry-mintimeout": 15000,
            "package-import-method": "copy",
            "verify-store-integrity": "true",
        }
        if allow_unsupported_node:
            npmrc_settings["engine-strict"] = "false"
            logger.warning(
                "Disabling pnpm engine-strict for %s; DUMB uses its validated shared Node runtime.",
                config_dir,
            )
        _update_npmrc_settings(npmrc_path, npmrc_settings)

        logger.info(
            "Setting up pnpm environment in %s using store %s",
            config_dir,
            pnpm_store_dir,
        )
        env = os.environ.copy()
        env["HOME"] = config_dir
        env["npm_config_userconfig"] = npmrc_path
        env["npm_config_cache"] = npm_cache_dir
        env.setdefault("XDG_CACHE_HOME", os.path.join(pnpm_runtime_dir, "xdg-cache"))
        env["PNPM_NETWORK_CONCURRENCY"] = str(pnpm_network)
        env["PNPM_CHILD_CONCURRENCY"] = str(pnpm_children)
        env.setdefault("PNPM_FETCH_RETRIES", "10")

        def _pnpm_major_from_version(version):
            if not version:
                return None
            match = re.match(r"(\d+)", version.strip())
            return match.group(1) if match else None

        def _ensure_pnpm_version(required_major):
            if not required_major:
                return True, None
            current_version = None
            try:
                result = subprocess.run(
                    ["pnpm", "-v"], capture_output=True, text=True, env=env
                )
                if result.returncode == 0:
                    current_version = result.stdout.strip()
            except FileNotFoundError:
                current_version = None

            current_major = _pnpm_major_from_version(current_version)
            if current_major == required_major:
                return True, None

            logger.warning(
                "pnpm version mismatch (required %s.x, found %s). Attempting to switch.",
                required_major,
                current_version or "missing",
            )

            if shutil.which("corepack"):
                success, error = process_handler.start_process(
                    "corepack_prepare",
                    config_dir,
                    ["corepack", "prepare", f"pnpm@{required_major}", "--activate"],
                    env=env,
                )
                if not success:
                    return False, error or "corepack prepare failed to start"
                process_handler.wait("corepack_prepare")
                if process_handler.returncode != 0:
                    details = process_handler.stderr or process_handler.stdout
                    return False, details or "corepack prepare failed"
            else:
                logger.warning(
                    "corepack not available; pnpm version may remain incompatible."
                )
            return True, None

        success, error = _ensure_pnpm_version(required_major)
        if not success:
            return False, f"Unable to activate the required pnpm version: {error}"
        use_corepack_pnpm = required_major is not None

        def cleanup_pnpm_tmp():
            pnpm_root = os.path.join(config_dir, "node_modules", ".pnpm")
            if not os.path.isdir(pnpm_root):
                return
            for entry in os.listdir(pnpm_root):
                if "_tmp_" not in entry and entry != "_tmp":
                    continue
                path = os.path.join(pnpm_root, entry)
                try:
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                except OSError as e:
                    logger.debug("Failed to remove pnpm tmp path %s: %s", path, e)

        lockfile_exists = os.path.isfile(os.path.join(config_dir, "pnpm-lock.yaml"))
        allow_lockfile_fallback = False
        isolated_store = None
        for attempt in range(5):
            frozen_argument = (
                "--no-frozen-lockfile"
                if allow_lockfile_fallback
                else "--frozen-lockfile"
            )
            pnpm_cmd = ["pnpm", "install", frozen_argument, "--prefer-offline"]
            if use_corepack_pnpm:
                pnpm_cmd = [
                    "corepack",
                    "pnpm",
                    "install",
                    frozen_argument,
                    "--prefer-offline",
                ]
            if not lockfile_exists:
                pnpm_cmd = [item for item in pnpm_cmd if item != "--frozen-lockfile"]
                pnpm_cmd.append("--no-frozen-lockfile")
            if isolated_store:
                pnpm_cmd.extend(["--store-dir", isolated_store])
            env = env or {}
            env.setdefault("PNPM_YES", "1")
            env.setdefault("CI", "1")
            process_handler.start_process("pnpm_install", config_dir, pnpm_cmd, env=env)
            process_handler.wait("pnpm_install")
            if process_handler.returncode == 0:
                break
            combined_output = (process_handler.stdout or "") + (
                process_handler.stderr or ""
            )
            normalized_output = combined_output.lower()
            lockfile_errors = (
                "frozen-lockfile" in normalized_output
                or "outdated lockfile" in normalized_output
                or "broken lockfile" in normalized_output
                or 'cannot install with "frozen-lockfile"' in normalized_output
            )
            if lockfile_exists and not allow_lockfile_fallback and lockfile_errors:
                logger.warning(
                    "pnpm lockfile is incompatible with DUMB's required source patches; retrying once with lockfile updates enabled."
                )
                allow_lockfile_fallback = True
                continue
            cache_errors = (
                "integrity" in normalized_output
                or "checksum" in normalized_output
                or "unexpected end" in normalized_output
                or "corrupt" in normalized_output
                or ("enoent" in normalized_output and "store" in normalized_output)
            )
            cache_settings = (CONFIG_MANAGER.get("dumb") or {}).get(
                "install_cache"
            ) or {}
            if (
                cache_errors
                and not isolated_store
                and cache_settings.get("clean_retry", True)
            ):
                isolated_store = tempfile.mkdtemp(prefix="dumb-pnpm-clean-")
                logger.warning(
                    "pnpm reported possible shared-cache corruption; retrying once with an isolated clean store."
                )
                continue
            if "eagain" not in combined_output.lower():
                return False, f"Error during pnpm install: {process_handler.stderr}"
            logger.warning(
                "pnpm install hit EAGAIN. Cleaning temp files and retrying..."
            )
            cleanup_pnpm_tmp()
            time.sleep(2**attempt)
        else:
            return False, f"Error during pnpm install: {process_handler.stderr}"

        package_json_path = os.path.join(config_dir, "package.json")
        build_script = None
        scripts = {}
        if os.path.isfile(package_json_path):
            with open(package_json_path, "r") as f:
                package_data = json.load(f)
                scripts = package_data.get("scripts", {}) or {}
                build_script = scripts.get("build")

        def _hash_file(path: str) -> str:
            if not os.path.isfile(path):
                return ""
            digest = hashlib.sha256()
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            return digest.hexdigest()

        def _hash_tree(root: str, ignore_dirs=None) -> str:
            if not os.path.isdir(root):
                return ""
            ignore_dirs = set(ignore_dirs or [])
            digest = hashlib.sha256()
            for current_root, dirs, files in os.walk(root):
                dirs[:] = sorted(
                    d for d in dirs if d not in ignore_dirs and not d.startswith(".")
                )
                rel_root = os.path.relpath(current_root, root)
                digest.update(rel_root.encode("utf-8", errors="ignore"))
                for filename in sorted(files):
                    file_path = os.path.join(current_root, filename)
                    rel_path = os.path.relpath(file_path, root)
                    digest.update(rel_path.encode("utf-8", errors="ignore"))
                    digest.update(
                        _hash_file(file_path).encode("utf-8", errors="ignore")
                    )
            return digest.hexdigest()

        def _frontend_outputs_exist() -> bool:
            css_output = os.path.join(
                config_dir, "pkg", "server", "assets", "build", "css", "styles.css"
            )
            js_output_dir = os.path.join(
                config_dir, "pkg", "server", "assets", "build", "js"
            )
            if not os.path.isfile(css_output):
                return False
            if not os.path.isdir(js_output_dir):
                return False
            return any(name.endswith(".js") for name in os.listdir(js_output_dir))

        def _frontend_fingerprint() -> str:
            package_json = os.path.join(config_dir, "package.json")
            lockfile = os.path.join(config_dir, "pnpm-lock.yaml")
            assets_dir = os.path.join(config_dir, "pkg", "server", "assets")
            minify_script = os.path.join(config_dir, "scripts", "minify-js.js")
            if not os.path.isfile(package_json):
                return ""
            digest = hashlib.sha256()
            digest.update(_hash_file(package_json).encode("utf-8", errors="ignore"))
            digest.update(_hash_file(lockfile).encode("utf-8", errors="ignore"))
            digest.update(
                _hash_tree(assets_dir, ignore_dirs={"build"}).encode(
                    "utf-8", errors="ignore"
                )
            )
            digest.update(_hash_file(minify_script).encode("utf-8", errors="ignore"))
            return digest.hexdigest()

        build_fingerprint_path = os.path.join(
            config_dir, ".dumb_frontend_build_fingerprint"
        )
        current_fingerprint = _frontend_fingerprint()
        should_skip_build = False
        build_skip_reason = "fingerprint_unavailable"
        outputs_exist = _frontend_outputs_exist()
        if not current_fingerprint:
            build_skip_reason = "fingerprint_unavailable"
        elif not outputs_exist:
            build_skip_reason = "outputs_missing"
        elif current_fingerprint and outputs_exist:
            try:
                if os.path.isfile(build_fingerprint_path):
                    with open(build_fingerprint_path, "r") as handle:
                        previous_fingerprint = (handle.read() or "").strip()
                    if previous_fingerprint == current_fingerprint:
                        should_skip_build = True
                        build_skip_reason = "inputs_unchanged"
                    else:
                        build_skip_reason = "fingerprint_changed"
                else:
                    build_skip_reason = "fingerprint_missing"
            except Exception as e:
                logger.debug("Failed reading frontend build fingerprint: %s", e)
                build_skip_reason = "fingerprint_read_error"

        if skip_build and build_script:
            should_skip_build = True
            build_skip_reason = "verified_artifact_restore"

        if build_script:
            logger.info(
                "Frontend build decision: skip=%s reason=%s",
                should_skip_build,
                build_skip_reason,
            )

        if build_script and not should_skip_build:
            logger.info("Build script found. Running pnpm build...")
            if use_corepack_pnpm and "pnpm " in build_script:
                script_names = []
                for match in re.findall(r"pnpm(?:\s+run)?\s+([^\s&|;]+)", build_script):
                    if match not in script_names:
                        script_names.append(match)
                if not script_names and scripts:
                    for candidate in ("build:next", "build:server"):
                        if candidate in scripts:
                            script_names.append(candidate)
                if script_names:
                    for script_name in script_names:
                        logger.info("Running pnpm %s via corepack...", script_name)
                        process_handler.start_process(
                            "pnpm_build",
                            config_dir,
                            ["corepack", "pnpm", "run", script_name],
                            env=env,
                        )
                        process_handler.wait("pnpm_build")
                        if process_handler.returncode != 0:
                            return (
                                False,
                                f"Error during pnpm {script_name}: {process_handler.stderr}",
                            )
                else:
                    logger.warning(
                        "Build script references pnpm but no sub-scripts found; using pnpm run build."
                    )
                    process_handler.start_process(
                        "pnpm_build",
                        config_dir,
                        ["corepack", "pnpm", "run", "build"],
                        env=env,
                    )
                    process_handler.wait("pnpm_build")
                    if process_handler.returncode != 0:
                        return (
                            False,
                            f"Error during pnpm build: {process_handler.stderr}",
                        )
            else:
                pnpm_build_cmd = ["pnpm", "run", "build"]
                if use_corepack_pnpm:
                    pnpm_build_cmd = ["corepack", "pnpm", "run", "build"]
                process_handler.start_process(
                    "pnpm_build", config_dir, pnpm_build_cmd, env=env
                )
                process_handler.wait("pnpm_build")
                if process_handler.returncode != 0:
                    return False, f"Error during pnpm build: {process_handler.stderr}"
            if current_fingerprint:
                try:
                    with open(build_fingerprint_path, "w") as handle:
                        handle.write(current_fingerprint)
                except Exception as e:
                    logger.debug("Failed writing frontend build fingerprint: %s", e)
        elif build_script and should_skip_build:
            logger.info("Build script found. pnpm build skipped by fingerprint guard.")
        else:
            logger.info(f"No build script found. Skipping pnpm build step.")

        if isolated_store:
            shutil.rmtree(isolated_store, ignore_errors=True)
        logger.info(f"pnpm environment setup complete")
        return True, None

    except Exception as e:
        return False, f"Error during pnpm setup: {e}"
