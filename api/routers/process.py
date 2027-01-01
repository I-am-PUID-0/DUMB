from utils.lifecycle_guard import reserve_action, refused
from dataclasses import dataclass
from functools import wraps
import json
from fastapi import APIRouter, HTTPException, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse
from typing import Optional, List, Dict, Any, Union
from utils.installation_backup_codec import zstd_available

from utils.dependencies import (
    get_process_handler,
    get_logger,
    get_api_state,
    get_updater,
    get_optional_current_user,
    get_media_protection_manager,
)
from utils.config_loader import CONFIG_MANAGER, find_service_config
from utils.config_write_lock import CONFIGURATION_WRITE_LOCK
from utils.ai_diagnostics import record_config_change, record_diagnostic_event
from utils.setup import (
    COMMIT_PIN_SERVICE_KEYS,
    ensure_managed_postgres_database,
    read_nzbdav_install_info,
    setup_project,
    _prepare_whisparr_profile_config,
)
from utils.core_services import has_core_service
from utils.cli_debrid_runtime import (
    cli_battery_is_embedded,
    cli_battery_is_managed,
    cli_battery_topology,
)
from utils.security_audit import annotate
from utils.cli_source_capabilities import cli_mount_backend, cli_source_capability
from utils.infinidysk_v2_support import versioned_capabilities, validate_candidate
from utils.infinidysk_v2_ports import listener_fields, reserve_listener_ports
from utils.project_metadata import get_project_version
from utils.notice_identity import update_notice_preference_key
from utils.cleanuparr_native_signin_preferences import native_signin_notice_subject
from utils.startup_readiness import startup_attempt_scope, valid_startup_id
from utils.runtime_paths import pyproject_file
from utils.arrangement_catalog import service_metadata
from utils.external_families import FAMILIES as EXTERNAL_CONNECTION_FAMILIES
from utils.external_arr_snapshot import snapshot_source_configured
from utils.dependency_map import (
    build_conditional_dependency_map,
    filter_conditional_deps_for_instance,
)
from utils.chaptarr_postgres import (
    ChaptarrPostgresError,
    chaptarr_database_selection,
    configure_chaptarr_postgres_runtime,
)
from utils.arr_postgres import (
    arr_postgres_enabled,
    configure_arr_postgres_runtime,
    ensure_arr_postgres_enabled_flag,
)
from utils.service_postgres import (
    SERVICE_POSTGRES_KEYS,
    configure_service_postgres_runtime,
    service_postgres_enabled,
)
from utils.postgres import initialize_postgres_databases
from utils.database_health import SUPPORTED_SERVICE_KEYS
from utils.mediastorm_credentials import (
    DEFAULT_INITIAL_ADMIN_PASSWORD,
    MediaStormCredentialError,
    read_initial_admin_password,
)
from utils.arr_postgres_migration import (
    SUPPORTED_SERVICES as POSTGRES_MIGRATION_SERVICES,
)
from utils.infinidysk_migration_admission import (
    INFINIDYSK_MIGRATION_ADMISSION_LOCK,
    InfiniDyskMigrationAdmissionError,
    assert_infinidysk_external_mutation_reserved,
    infinidysk_namespace_migration_active,
    infinidysk_postgres_migration_active,
    infinidysk_v2_jobs_active,
    release_infinidysk_external_mutation,
    reserve_infinidysk_external_mutation,
)
from utils.port_probe import is_port_available as _is_port_available
from utils.versions import Versions
from utils.install_cache import INSTALL_CACHE
from utils.backup_storage import (
    BackupStorageError,
    is_backup_reference,
    selected_backup_destination,
)
from utils.infinidysk_migration import (
    CLEANUP_CONFIRMATION,
    INFINIDYSK_MIGRATION_MANAGER,
    InfiniDyskMigrationError,
)
from utils.service_reset import (
    ServiceResetError,
    build_service_reset_preview,
    execute_service_reset,
    service_reset_preview_token_matches,
)
from utils.service_lifecycle import ServiceLifecycleBusy
from utils.auth import get_jwt_secret
from utils.runtime_logging import (
    get_runtime_log_level_state,
    set_runtime_debug_logging,
)
import json, copy, time, re, os, threading, fnmatch


class ServiceRequest(BaseModel):
    process_name: str
    protection_override: Optional[str] = None


class UpdateCheckRequest(BaseModel):
    process_name: str
    force: Optional[bool] = False


class UpdateInstallRequest(BaseModel):
    process_name: str
    allow_override: Optional[bool] = False
    target: Optional[str] = None
    protection_override: Optional[str] = None
    confirm_major_version: Optional[str] = Field(
        default=None, min_length=1, max_length=160
    )


class RescheduleAutoUpdateRequest(BaseModel):
    process_name: str


class RuntimeLogLevelRequest(BaseModel):
    debug_enabled: bool
    model_config = ConfigDict(extra="forbid")


class ServiceResetRequest(BaseModel):
    process_name: str
    action: str = "reset"
    confirmation: str
    preview_token: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class InstallCachePruneRequest(BaseModel):
    max_size_gib: Optional[float] = None
    model_config = ConfigDict(extra="forbid")


class InstallArtifactClearRequest(BaseModel):
    service_key: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class InstallCacheCleanupRequest(BaseModel):
    scopes: List[str] = Field(min_length=1, max_length=5)
    model_config = ConfigDict(extra="forbid")


class InfiniDyskMigrationReminderRequest(BaseModel):
    days: int = Field(default=7, ge=1, le=90)
    model_config = ConfigDict(extra="forbid")


class InfiniDyskMigrationApplyRequest(BaseModel):
    mode: str = "retain_legacy_namespace"
    rename_attached_services: bool = True
    confirmation: str
    preflight_token: Optional[str] = Field(default=None, max_length=200)
    acknowledge_downtime: bool = False
    acknowledge_library_scan: bool = False
    acknowledge_rollback_limits: bool = False
    acknowledge_external_backup: bool = False
    model_config = ConfigDict(extra="forbid")


class InfiniDyskMigrationPlaybackStopRequest(BaseModel):
    job_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    confirmation: str
    model_config = ConfigDict(extra="forbid")


class InfiniDyskMigrationCleanupRequest(BaseModel):
    preview_token: str = Field(
        min_length=131,
        max_length=160,
        pattern=r"^[0-9]{1,12}\.[0-9a-f]{64}\.[0-9a-f]{64}$",
    )
    confirmation: str = Field(max_length=100)
    acknowledge_validation: bool = Field(default=False, strict=True)
    acknowledge_rollback_loss: bool = Field(default=False, strict=True)
    model_config = ConfigDict(extra="forbid")


class RescheduleSymlinkBackupRequest(BaseModel):
    process_name: str


class PostgresMigrationStartRequest(BaseModel):
    process_name: str
    mode: str = "rehearsal"
    include_logs: bool = False
    confirmation: str
    acknowledge_unsupported: bool = False
    acknowledge_backup: bool = False
    acknowledge_target_reset: bool = False
    acknowledge_chaptarr_scope: bool = False
    acknowledge_cleanuparr_scope: bool = False
    model_config = ConfigDict(extra="forbid")


class PostgresMigrationRollbackRequest(BaseModel):
    job_id: str
    confirmation: str
    model_config = ConfigDict(extra="forbid")


class SymlinkRewriteRule(BaseModel):
    from_prefix: str
    to_prefix: str


class SymlinkRootMigration(BaseModel):
    from_root: str
    to_root: str


class SymlinkRepairRequest(BaseModel):
    process_name: Optional[str] = None
    roots: Optional[List[str]] = None
    rewrite_rules: Optional[List[SymlinkRewriteRule]] = None
    root_migrations: Optional[List[SymlinkRootMigration]] = None
    presets: Optional[List[str]] = None
    dry_run: Optional[bool] = True
    include_broken: Optional[bool] = True
    backup_path: Optional[str] = None
    overwrite_existing: Optional[bool] = False
    copy_instead_of_move: Optional[bool] = False


class SymlinkManifestBackupRequest(BaseModel):
    process_name: Optional[str] = None
    roots: Optional[List[str]] = None
    backup_path: Optional[str] = None
    backup_destination_id: Optional[str] = None
    include_broken: Optional[bool] = True


class SymlinkManifestRestoreRequest(BaseModel):
    process_name: Optional[str] = None
    backup_destination_id: Optional[str] = None
    manifest_path: str
    dry_run: Optional[bool] = True
    overwrite_existing: Optional[bool] = False
    restore_broken: Optional[bool] = True


class CoreServiceConfig(BaseModel):
    name: str
    instance_name: Optional[str] = None
    debrid_service: Optional[Union[str, List[str]]] = None
    debrid_key: Optional[Union[str, List[str]]] = None
    service_options: Optional[Dict[str, Any]] = {}
    model_config = ConfigDict(extra="forbid")


class UnifiedStartRequest(BaseModel):
    core_services: Union[List[CoreServiceConfig], CoreServiceConfig]
    optional_services: Optional[List[str]] = []
    optional_service_options: Optional[Dict[str, Dict[str, Any]]] = {}
    model_config = ConfigDict(extra="forbid")


process_router = APIRouter()
SERVICE_RESET_LOCK = threading.Lock()
ONBOARDING_CONFIGURATION_LOCK = threading.Lock()
versions = Versions()
SYMLINK_SNAPSHOT_ROOT = "/config/symlink-repair/snapshots"
STACKTRACE_MARKERS = (
    "Traceback (most recent call last)",
    'File "',
    "line ",
)


def _configuration_write(function):
    """Serialize short configuration mutations without covering service work."""

    @wraps(function)
    def write(*args, **kwargs):
        # Service options may re-enter admission while publishing configuration.
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK, CONFIGURATION_WRITE_LOCK:
            return function(*args, **kwargs)

    return write


DEPENDENCY_INSTANCE_SCOPED_KEYS = {"rclone", "zurg"}
DEPENDENCY_TRUTH_TABLE = [
    {
        "signal": "core_service_map",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Static core-service dependency map used by backend startup ordering.",
    },
    {
        "signal": "core_service_fields",
        "classification": "hard",
        "strength": "hard_configured",
        "description": "Instance-level linkage from core_service/core_services fields.",
    },
    {
        "signal": "wait_for_url",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Process start blocks until required URLs respond.",
    },
    {
        "signal": "wait_for_dir",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Process start blocks until required directory path exists.",
    },
    {
        "signal": "wait_for_mounts",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Process start blocks until required mount paths are mounted.",
    },
    {
        "signal": "rclone_provider_zurg",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Rclone instance is configured to use a Zurg WebDAV provider.",
    },
    {
        "signal": "rclone_provider_decypharr",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Rclone instance is configured to use Decypharr as provider.",
    },
    {
        "signal": "rclone_provider_nzbdav",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Rclone instance is configured to use InfiniDysk as provider.",
    },
    {
        "signal": "zilean_optional_integration",
        "classification": "linkage",
        "strength": "soft_linkage",
        "description": "Service can integrate with Zilean based on config/workflow, but startup is not hard-blocked.",
    },
    {
        "signal": "non_core_dependency_map",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Static dependency linkage for non-core services that still require ordered startup.",
    },
    {
        "signal": "conditional_startup_map",
        "classification": "hard",
        "strength": "hard_runtime",
        "description": "Config-conditional startup dependency (e.g., tautulli\u2192plex when plex is enabled, prowlarr\u2192sonarr when sonarr is enabled).",
    },
    {
        "signal": "documented_integration",
        "classification": "linkage",
        "strength": "soft_linkage",
        "description": "Documented service integration (e.g., Seerr routes requests to Sonarr/Radarr) that is not startup-blocking.",
    },
]
DEPENDENCY_SIGNAL_STRENGTH = {
    "core_service_map": "hard_runtime",
    "core_service_fields": "hard_configured",
    "wait_for_url": "hard_runtime",
    "wait_for_dir": "hard_runtime",
    "wait_for_mounts": "hard_runtime",
    "rclone_provider_zurg": "hard_runtime",
    "rclone_provider_decypharr": "hard_runtime",
    "rclone_provider_nzbdav": "hard_runtime",
    "zilean_optional_integration": "soft_linkage",
    "non_core_dependency_map": "hard_runtime",
    "conditional_startup_map": "hard_runtime",
    "documented_integration": "soft_linkage",
}
ZILEAN_OPTIONAL_LINK_KEYS = {
    "sonarr",
    "radarr",
    "sportarr",
    "lidarr",
    "whisparr",
    "prowlarr",
    "riven_backend",
    "cli_debrid",
}
NON_CORE_HARD_DEPENDENCIES = {
    "riven_frontend": ["riven_backend"],
    "zilean": ["postgres"],
    "pgadmin": ["postgres"],
    "mediastorm": ["postgres"],
    "traefik_proxy_admin": ["postgres"],
    "authelia": ["postgres"],
    "cloudflared": ["traefik"],
}
DOCUMENTED_INTEGRATION_LINKS = {
    "seerr": ["sonarr", "radarr"],
    "aiostreams": ["zilean", "prowlarr", "infinidysk", "altmount"],
}

STATIC_URLS_BY_KEY = {
    "rclone": "https://rclone.org",
    "pgadmin": "https://www.pgadmin.org",
    "postgres": "https://www.postgresql.org",
    "dumb_api_service": "https://github.com/I-am-PUID-0/DUMB",
    "cli_battery": "https://github.com/godver3/clyde/tree/v0.7.28/cli_battery",
    "plex": "https://www.plex.tv/",
    "jellyfin": "https://jellyfin.org",
    "silo": "https://github.com/Silo-Server/silo-server",
    "emby": "https://emby.media",
    "sonarr": "https://sonarr.tv/",
    "radarr": "https://radarr.video",
    "sportarr": "https://sportarr.net",
    "lidarr": "https://lidarr.audio",
    "bazarr": "https://www.bazarr.media",
    "prowlarr": "https://prowlarr.com",
    "readarr": "https://readarr.com",
    "whisparr": "https://whisparr.com",
    "whisparr-v3": "https://whisparr.com",
    "tautulli": "https://tautulli.com",
    "seerr": "https://github.com/seerr-team/seerr",
    "profilarr": "https://github.com/Dictionarry-Hub/profilarr",
    "pulsarr": "https://github.com/jamcalli/Pulsarr",
    "maintainerr": "https://github.com/Maintainerr/Maintainerr",
    "kometa": "https://github.com/Kometa-Team/Kometa",
    "aiostreams": "https://github.com/Viren070/AIOStreams",
    "audiobookshelf": "https://www.audiobookshelf.org",
    "navidrome": "https://www.navidrome.org",
    "kavita": "https://github.com/Kareadita/Kavita",
    "chaptarr": "https://github.com/Chaptarr/chaptarr",
    "mediastorm": "https://github.com/godver3/mediastorm",
    "altmount": "https://github.com/javi11/altmount",
    "traefik": "https://traefik.io/",
    "traefik_proxy_admin": "https://github.com/I-am-PUID-0/traefik-proxy-admin",
    "authelia": "https://github.com/authelia/authelia",
    "cloudflared": "https://github.com/cloudflare/cloudflared",
    "neutarr": "https://github.com/I-am-PUID-0/NeutArr",
    "cleanuparr": "https://github.com/Cleanuparr/Cleanuparr",
}

SPONSORSHIP_URLS_BY_KEY = {
    "kometa": "https://github.com/sponsors/meisnate12",
    "kavita": "https://opencollective.com/kavita",
    "navidrome": "https://opencollective.com/navidrome",
    "rclone": "https://rclone.org/sponsor/",
    "pgadmin": "https://www.pgadmin.org/donate/",
    "postgres": "https://www.postgresql.org/about/donate/",
    "dumb_api_service": "https://github.com/sponsors/I-am-PUID-0",
    "cleanuparr": "https://github.com/sponsors/Cleanuparr",
    "sabnzbd": "https://sabnzbd.org/donate/",
    "silo": "https://github.com/sponsors/Quick104",
    "chaptarr": "https://ko-fi.com/chaptarr",
    "audiobookshelf": "https://github.com/sponsors/advplyr",
    "altmount": "https://www.buymeacoffee.com/qbt52hh7sjd",
    "dumb_frontend": "https://github.com/sponsors/I-am-PUID-0",
    "cli_debrid": "https://github.com/sponsors/godver3",
    "cli_battery": "https://github.com/sponsors/godver3",
    "phalanx_db": "https://github.com/sponsors/godver3",
    "decypharr": "https://github.com/sponsors/sirrobot01",
    "plex": "https://www.plex.tv/plex-pass/",
    "jellyfin": "https://opencollective.com/jellyfin",
    "emby": "https://emby.media/premiere.html",
    "sonarr": "https://opencollective.com/sonarr",
    "radarr": "https://github.com/sponsors/Radarr",
    "riven_backend": "https://github.com/sponsors/dreulavelle/",
    "riven_frontend": "https://github.com/sponsors/AyushSehrawat",
    "sportarr": "https://opencollective.com/sportarr",
    "lidarr": "https://github.com/sponsors/Lidarr",
    "bazarr": "https://www.paypal.com/cgi-bin/webscr?cmd=_s-xclick&hosted_button_id=XHHRWXT9YB7WE&source=url",
    "prowlarr": "https://github.com/sponsors/Prowlarr",
    "readarr": "https://readarr.com/donate",
    "whisparr": "https://opencollective.com/whisparr",
    "whisparr-v3": "https://opencollective.com/whisparr",
    "zurg": "https://github.com/sponsors/debridmediamanager",
    "tautulli": "https://tautulli.com/#donate",
    "seerr": "https://opencollective.com/seerr",
    "profilarr": "https://github.com/sponsors/Dictionarry-Hub",
    "pulsarr": "https://ko-fi.com/jamcalli",
    "maintainerr": "https://opencollective.com/maintainerr",
    "aiostreams": "https://github.com/sponsors/Viren070",
    "mediastorm": "https://github.com/sponsors/godver3",
    "infinidysk": "https://buymeacoffee.com/hoivikaj",
    "traefik": "https://github.com/sponsors/traefik",
    "traefik_proxy_admin": "https://github.com/sponsors/I-am-PUID-0",
    "authelia": "https://opencollective.com/authelia-sponsors",
    "cloudflared": "https://github.com/sponsors/cloudflare",
    "neutarr": "https://github.com/sponsors/I-am-PUID-0",
    "zilean": "https://ko-fi.com/W7W616IBNG",
}


def _service_project_urls(
    config_key: str, config: dict
) -> tuple[str | None, str | None]:
    repo_owner = config.get("repo_owner")
    repo_name = config.get("repo_name")
    if repo_owner and repo_name:
        repo_url = f"https://github.com/{repo_owner}/{repo_name}"
    else:
        repo_url = STATIC_URLS_BY_KEY.get(config_key)
    return repo_url, SPONSORSHIP_URLS_BY_KEY.get(config_key)


DEFAULT_SERVICE_PORTS = {
    "radarr": 7878,
    "sonarr": 8989,
    "prowlarr": 9696,
    "sportarr": 1867,
    "lidarr": 8686,
    "whisparr": 6969,
    "bazarr": 6767,
    "jellyfin": 8096,
    "silo": 8070,
    "plex": 32400,
    "emby": 8096,
    "tautulli": 8181,
    "seerr": 5055,
    "neutarr": 9705,
    "cleanuparr": 11011,
    "profilarr": 6868,
    "pulsarr": 3003,
    "maintainerr": 6246,
    "aiostreams": 3006,
    "audiobookshelf": 13378,
    "navidrome": 4533,
    "kavita": 5000,
    "chaptarr": 8789,
    "sabnzbd": 8085,
    "mediastorm": 7777,
    "altmount": 8088,
    "traefik_proxy_admin": 3004,
    "authelia": 9091,
}
## Future support for restricting service port ranges
SERVICE_PORT_RANGES = {
    # "radarr": (7800, 7999),
    # "sonarr": (8900, 9099),
    # ...
}

CORE_SERVICE_DEPENDENCIES = {
    "riven_backend": ["zurg", "rclone", "postgres"],
    "cli_debrid": ["zurg", "rclone", "cli_battery", "phalanx_db"],
    "decypharr": ["rclone"],
    "infinidysk": ["rclone"],
    "plex": [],
    "jellyfin": [],
    "silo": [],
    "emby": [],
    "sonarr": [],
    "radarr": [],
    "sportarr": [],
    "lidarr": [],
    "prowlarr": [],
    "whisparr": [],
    "seerr": [],
    "neutarr": [],
    "cleanuparr": [],
    "profilarr": [],
    "pulsarr": [],
    "altmount": [],
}


def _effective_core_dependencies(
    core_key: str, config_obj: Optional[Dict[str, Any]] = None
) -> List[str]:
    deps = list(CORE_SERVICE_DEPENDENCIES.get(core_key, []))
    cfg = (
        config_obj
        if isinstance(config_obj, dict)
        else (CONFIG_MANAGER.config.get(core_key, {}) or {})
    )

    if core_key == "infinidysk" and str(cfg.get("runtime_generation") or "1") == "2":
        if cfg.get("mount_backend") == "fuse":
            deps = [dep for dep in deps if dep != "rclone"]

    if core_key == "silo":
        from utils.silo_settings import silo_uses_managed_postgres

        deps = ["postgres"] if silo_uses_managed_postgres(cfg) else []

    if core_key == "decypharr":
        mount_type = _normalize_dep_token(cfg.get("mount_type") or "")
        if not mount_type:
            mount_type = "rclone"
        if mount_type in {"rclone", "dfs", "none"}:
            deps = [dep for dep in deps if dep != "rclone"]

    if (
        core_key == "cli_debrid"
        and cfg.get("config_dir")
        and cli_battery_is_embedded(cfg, CONFIG_MANAGER.get("cli_battery", {}) or {})
    ):
        deps = [dep for dep in deps if dep != "cli_battery"]

    if core_key == "riven_backend" and bool(
        cfg.get("branch_enabled") or str(cfg.get("commit_sha") or "").strip()
    ):
        deps = [dep for dep in deps if dep not in {"zurg", "rclone"}]

    if core_key == "cli_debrid":
        installed_layout = cli_battery_topology(cfg)
        battery_config = CONFIG_MANAGER.get("cli_battery", {}) or {}
        custom_battery = battery_config.get("enabled") and not cli_battery_is_managed(
            cfg, battery_config
        )
        expected_embedded = installed_layout == "unknown" and (
            cli_source_capability(cfg)["battery_mode"] == "embedded"
            or cfg.get("battery_mode", "auto") == "embedded"
        )
        if not custom_battery and (
            cli_battery_is_embedded(cfg, battery_config) or expected_embedded
        ):
            deps = [dep for dep in deps if dep != "cli_battery"]
        if cli_mount_backend(cfg) != "zurg":
            deps = [dep for dep in deps if dep not in {"zurg", "rclone"}]
        if not cfg.get("use_phalanx_db", False):
            deps = [dep for dep in deps if dep != "phalanx_db"]

    return deps


def _native_infinidysk_rclone_owner(service, instances):
    """Preserve the native wizard's owner; onboarding never creates a replacement."""
    from utils.infinidysk_v2_topology import (
        is_v2,
        selected_topology,
        validate_rclone_topology,
        validate_selected_owners,
    )

    if not is_v2(service):
        return None
    if service.get("mount_backend", "rclone") == "fuse":
        valid, error = validate_selected_owners(service, instances)
        owner = None
    else:
        valid, error = validate_rclone_topology(service, instances)
        owner = selected_topology(service, instances)[0]["instance"] if valid else None
    if not valid:
        raise HTTPException(status_code=409, detail=error)
    return owner


def _onboarding_core_dependencies(
    core_key: str, config_obj: Optional[Dict[str, Any]] = None
) -> List[str]:
    deps = _effective_core_dependencies(core_key, config_obj)
    if core_key == "decypharr" and "rclone" not in deps:
        deps = list(
            dict.fromkeys(list(CORE_SERVICE_DEPENDENCIES.get(core_key, [])) + deps)
        )
    return deps


# Only these services are shown on the onboarding core-service page.
ONBOARDING_CORE_SERVICE_KEYS = {
    "plex",
    "jellyfin",
    "emby",
    "silo",
    "cli_debrid",
    "decypharr",
    "infinidysk",
    "altmount",
    "riven_backend",
    "radarr",
    "sonarr",
    "sportarr",
    "lidarr",
    "prowlarr",
    "whisparr",
    "seerr",
    "cleanuparr",
    "profilarr",
}
# Temporarily hide not-ready services from onboarding core selection.
ONBOARDING_HIDDEN_CORE_SERVICES = set()

CORE_SERVICE_NAMES = {
    "plex": "Plex Media Server",
    "jellyfin": "Jellyfin Media Server",
    "silo": "Silo Server",
    "emby": "Emby Media Server",
    "cli_debrid": "Clyde (formerly CLI Debrid)",
    "decypharr": "Decypharr",
    "infinidysk": "InfiniDysk",
    "altmount": "AltMount",
    "riven_backend": "Riven",
    "radarr": "Radarr",
    "sonarr": "Sonarr",
    "sportarr": "Sportarr",
    "lidarr": "Lidarr",
    "prowlarr": "Prowlarr",
    "whisparr": "Whisparr",
    "seerr": "Seerr",
    "neutarr": "NeutArr",
    "cleanuparr": "Cleanuparr",
    "profilarr": "Profilarr",
    "maintainerr": "Maintainerr",
    "kometa": "Kometa",
    "aiostreams": "AIOStreams",
    "audiobookshelf": "Audiobookshelf",
    "navidrome": "Navidrome",
    "kavita": "Kavita",
    "chaptarr": "Chaptarr",
    "sabnzbd": "SABnzbd",
    "mediastorm": "mediastorm",
    "bazarr": "Bazarr",
    "tautulli": "Tautulli",
    "pgadmin": "pgAdmin",
    "riven_frontend": "Riven Frontend",
    "zilean": "Zilean",
    "postgres": "PostgreSQL",
    "rclone": "rclone",
    "zurg": "Zurg",
    "traefik": "Traefik",
    "traefik_proxy_admin": "Traefik Proxy Admin",
    "authelia": "Authelia",
    "cloudflared": "Cloudflared",
    "dumb_api_service": "DUMB API",
    "dumb_frontend": "DUMB Frontend",
    "cli_battery": "CLI Battery",
    "phalanx_db": "Phalanx DB",
}

CORE_SERVICE_DESCRIPTIONS = {
    "riven_backend": """\
Riven Backend Service
- Automates media collection, symlink creation, and metadata updates.
- Integrates with Overseerr, Plex, Trakt, and various scraper plugins (e.g. Torrentio, Jackett).

Documentation: https://dumbarr.com/services/core/riven-backend""",
    "cli_debrid": """\
Clyde (formerly CLI Debrid)
- Automates collection, release selection and streaming libraries for debrid and Usenet.
- Integrates tightly with Real‑Debrid, Trakt, Plex, and various scraping services.
- Automates media collection, quality upgrades, and webhook‑driven triggers.
- Current Clyde sources include metadata Battery inside the application; older pinned CLI Debrid releases can still use standalone CLI Battery.
- Choose Clyde's built-in mount, the existing Zurg/rclone arrangement, or an existing external mount. Existing native settings and library paths are preserved. Phalanx DB remains optional.

Documentation: https://dumbarr.com/services/core/cli-debrid""",
    "decypharr": """\
Decypharr Service
- Debrid and Usenet workflow service with qBittorrent and Sabnzbd-compatible Arr APIs.
- Utilizes Sonarr, Radarr, Lidarr, and Whisparr for media requests and management.
- Provides WebDAV access plus DFS/rclone mount modes for media files.
- Supports native Usenet in Decypharr 2.0+ without requiring InfiniDysk or AltMount.

Documentation: https://dumbarr.com/services/core/decypharr""",
    "infinidysk": """\
InfiniDysk Service
- Implementation of QbitTorrent with Multiple NZB provider service support.
- Utilizes Sonarr and Radarr for media requests and management.
- Provides a WebDAV connection for easy access to media files.
- Integrates with Rclone for mounting of WebDAV content.

Documentation: https://dumbarr.com/services/core/infinidysk/""",
    "altmount": """\
AltMount Service
- Alternative Usenet-focused WebDAV and SABnzbd-compatible download workflow.
- Provides a web UI, API, metadata store, and optional rclone mount management.
- Integrates with Sonarr, Radarr, Lidarr, and Whisparr through AltMount's SABnzbd-compatible API.

Documentation: https://dumbarr.com/services/core/altmount/""",
    "profilarr": """\
Profilarr
- Profile and custom format management for Sonarr and Radarr.
- Syncs and version-controls quality profiles, custom formats, and media management settings.
- Useful for keeping multiple Arr stacks aligned across libraries or households.

Documentation: https://dumbarr.com/services/core/profilarr""",
    "plex": """\
Plex Media Server
- Official Plex server for organizing, streaming, and sharing your media library.
- Exposes a full‑featured web UI on port 32400 (by default).
- Works seamlessly with the other DUMB services via shared mount paths.
- By enabling Plex, you confirm that you have read and agree to the Plex Terms of Service: https://www.plex.tv/about/privacy-legal/plex-terms-of-service/

Recommended to run onboarding for Plex Media Server separately due to claim token timeout of 5 minutes.

Documentation: https://dumbarr.com/services/core/plex-media-server""",
    "silo": """\
Silo Server
- Media server with a native web UI and separate Jellyfin and Audiobookshelf compatibility listeners.
- Requires PostgreSQL 16 with pgvector; DUMB can provision its managed database.
- Builds an official source branch or full commit; source updates require manual installation.
- Configure the first administrator, libraries and providers in Silo's native setup.

Documentation: https://dumbarr.com/dev/services/core/silo/""",
    "jellyfin": """\
Jellyfin Media Server
- Open‑source media server software for organizing and streaming your media library.
- Provides a web interface for managing and accessing your media.
- Supports a wide range of media formats and devices.
- Can be used as an alternative to Plex for users who prefer open‑source solutions.

Documentation: https://dumbarr.com/services/core/jellyfin""",
    "emby": """\
Emby Media Server
- Media server software for organizing and streaming your media library.
- Provides a web interface for managing and accessing your media.
- Supports a wide range of media formats and devices.
- Can be used as an alternative to Plex and Jellyfin for users who prefer Emby.
- By enabling Emby, you confirm that you have read and agree to the Emby Terms of Service: https://emby.media/terms.html

Documentation: https://dumbarr.com/services/core/emby""",
    "sonarr": """\
Sonarr
- TV series management and automation tool.
- Monitors RSS feeds for new episodes and automatically downloads them.
- Integrates with various download clients and indexers.
- Organizes and renames downloaded episodes for easy access.
- Works seamlessly with Radarr, Lidarr, and other media management tools.
- Supports multiple instances for different user profiles or libraries.

Documentation: https://dumbarr.com/services/core/sonarr""",
    "radarr": """\
Radarr
- Movie management and automation tool.
- Monitors RSS feeds for new movie releases and automatically downloads them.
- Integrates with various download clients and indexers.
- Organizes and renames downloaded movies for easy access.
- Works seamlessly with Sonarr, Lidarr, and other media management tools.
- Supports multiple instances for different user profiles or libraries.

Documentation: https://dumbarr.com/services/core/radarr""",
    "sportarr": """Sportarr
- Track leagues, teams and sporting events, search for replays and organize a dedicated sports library.
- Connect Prowlarr, Decypharr and InfiniDysk. Choose leagues and quality profiles in Sportarr.

Documentation: https://dumbarr.com/services/core/sportarr""",
    "lidarr": """\
Lidarr
- Music management and automation tool.
- Monitors RSS feeds for new album releases and automatically downloads them.
- Integrates with various download clients and indexers.
- Organizes and renames downloaded music for easy access.
- Works seamlessly with Sonarr, Radarr, and other media management tools.
- Supports multiple instances for different user profiles or libraries.

Documentation: https://dumbarr.com/services/core/lidarr""",
    "prowlarr": """\
Prowlarr
- Indexer manager and proxy for Sonarr, Radarr, Lidarr, and other media management tools.
- Centralizes the management of indexers for easier configuration and maintenance.
- Supports both torrent and usenet indexers.
- Provides a unified interface for searching and managing indexers.
- Works seamlessly with Sonarr, Radarr, Lidarr, and other media management tools.
- Supports multiple instances for different user profiles or libraries.
- Can scrape from Zilean.

Documentation: https://dumbarr.com/services/core/prowlarr""",
    "whisparr": """\
Whisparr
- Adult content management and automation tool.
- Monitors RSS feeds for new adult content releases and automatically downloads them.
- Integrates with various download clients and indexers.
- Organizes and renames downloaded adult content for easy access.
- Works seamlessly with Sonarr, Radarr, Lidarr, and other media management tools.
- Supports multiple instances for different user profiles or libraries.

Documentation: https://dumbarr.com/services/core/whisparr""",
    "seerr": """\
Seerr
- Media request management tool for Plex, Jellyfin, and Emby.
- Provides a web UI for requesting, approving, and tracking content.
- Integrates with Sonarr and Radarr for automated downloads.

Documentation: https://dumbarr.com/services/core/seerr/""",
    "neutarr": """\
NeutArr
- Continuously scans Sonarr/Radarr/Lidarr/Whisparr libraries for missing items and upgrades.
- Automates backlog searches in gentle batches to avoid indexer abuse.
- Supports multiple instances and per-arr configuration.

Documentation: https://dumbarr.com/services/core/neutarr/""",
    "cleanuparr": """\
Cleanuparr
- Searches linked Arr libraries for missing media and quality upgrades.
- Provides opt-in failed-import and stalled-download cleanup for supported clients.
- Supports Chaptarr, multiple isolated instances and optional PostgreSQL.
- Existing NeutArr users can review and explicitly migrate without deleting their source state.

Documentation: https://dumbarr.com/dev/services/core/cleanuparr/""",
}

OPTIONAL_POST_CORE = [
    "riven_frontend",
    "bazarr",
    "maintainerr",
    "kometa",
    "aiostreams",
    "audiobookshelf",
    "navidrome",
    "kavita",
    "chaptarr",
    "sabnzbd",
    "mediastorm",
    "cloudflared",
]

OPTIONAL_SERVICES = {
    "zilean": "Zilean",
    "pgadmin": "PgAdmin",
    "postgres": "Postgres",
    "riven_frontend": "Riven Frontend",
    "tautulli": "Tautulli",
    "bazarr": "Bazarr",
    "pulsarr": "Pulsarr",
    "maintainerr": "Maintainerr",
    "kometa": "Kometa",
    "aiostreams": "AIOStreams",
    "audiobookshelf": "Audiobookshelf",
    "navidrome": "Navidrome",
    "kavita": "Kavita",
    "chaptarr": "Chaptarr",
    "sabnzbd": "SABnzbd",
    "mediastorm": "mediastorm",
    "traefik_proxy_admin": "Traefik Proxy Admin",
    "authelia": "Authelia",
    "cloudflared": "Cloudflared",
}

OPTIONAL_SERVICES_DESCRIPTIONS = {
    "chaptarr": """\
Chaptarr
- Optional audiobook and ebook library automation, complementing Audiobookshelf playback.
- Builds official release, branch or commit sources into a managed runtime.
- Leave the core service blank for manual setup, or select one for guided download, library, Prowlarr and Audiobookshelf connections. Configure authentication in Chaptarr.

Documentation: https://dumbarr.com/dev/services/optional/chaptarr""",
    "sabnzbd": """\
SABnzbd
- Optional local Usenet downloader with its own web interface.
- Configure your Usenet servers, folders, categories and Arr connections manually.
- DUMB manages installation, updates, service controls and UI access only; existing streaming connections are unchanged.

Documentation: https://dumbarr.com/services/optional/sabnzbd""",
    "zilean": """\
Zilean
- Torznab‑compatible indexer and content discovery service.
- Enables users to search for debrid‑sourced content and share it via DUMB’s network.
- Can scrape from running Zurg instances or other Zilean peers.
- Configurable as an indexer in clients like Sonarr/Radarr.

Documentation: https://dumbarr.com/services/optional/zilean""",
    "pgadmin": """\
pgAdmin 4
- Web‑based administration tool for PostgreSQL databases.
- Pre‑installed and auto‑configured in DUMB for easy inspection, queries, and backups.
- Supports extensions like system_stats and pgAgent for advanced maintenance.

Documentation: https://dumbarr.com/services/optional/pgadmin""",
    "postgres": """\
PostgreSQL
- Core database system for storing metadata and internal configuration.
- Pre‑installed and initialized on container startup (default port 5432).
- Manages databases for pgAdmin, Zilean, and Riven by default.

Documentation: https://dumbarr.com/services/dependent/postgres""",
    "riven_frontend": """\
Riven Frontend
- Web UI for Riven Backend, providing a user‑friendly interface to manage and monitor services.
- Displays real‑time status of connected services, media libraries, and debrid providers.
- Allows users to trigger actions like metadata updates, link creation, and more.

Documentation: https://dumbarr.com/services/optional/riven-frontend""",
    "tautulli": """\
Tautulli
- Plex monitoring and analytics tool.
- Tracks stream activity, history, and user stats.
- Provides alerts, newsletters, and watch history insights.

Documentation: https://github.com/Tautulli/Tautulli""",
    "bazarr": """\
Bazarr
- Downloads and manages subtitles for movies and TV episodes.
- Connects to Sonarr and Radarr and uses the same media paths inside DUMB.
- Supports automatic searches, subtitle upgrades, and many subtitle providers.

Documentation: https://dumbarr.com/services/optional/bazarr""",
    "pulsarr": """\
Pulsarr
- Monitors Plex watchlists and routes requested movies/shows to Radarr and Sonarr.
- Supports Plex-user permissions, approvals, quotas, and notification workflows.
- Designed for fast Plex-first request automation.

Documentation: https://dumbarr.com/services/optional/pulsarr""",
    "maintainerr": """\
Maintainerr
- Builds rules and media-server collections for content that is ready for review or removal.
- Integrates with Plex, Jellyfin, Emby, Sonarr, Radarr, Seerr, and Tautulli.
- Can unmonitor or delete Arr media, clear Seerr requests, and remove files after a configurable delay.

Documentation: https://dumbarr.com/services/optional/maintainerr""",
    "kometa": """\
Kometa
- Schedules metadata updates and builds Plex collections, overlays, playlists, artwork and labels.
- Can use Plex, TMDb, Sonarr, Radarr and other services configured in Kometa's YAML file.
- DUMB manages its isolated Python 3.12 runtime, persistent config and process controls; there is no web UI or service port.
- DUMB creates the YAML on first install. Edit it in Kometa's Service Config tab
  before its first scheduled run; the default daily run is at 05:00.

Documentation: https://kometa.wiki/en/latest/""",
    "aiostreams": """\
AIOStreams
- Self-hosted Stremio addon manager and stream aggregator for debrid and Usenet sources.
- Supports built-in Usenet plus InfiniDysk and AltMount service credentials.
- Integrates with Zilean and Prowlarr and can combine many Stremio addons.
- Requires a stable public HTTPS Base URL for installation on non-local Stremio clients.

Documentation: https://dumbarr.com/services/optional/aiostreams""",
    "audiobookshelf": """\
Audiobookshelf
- Self-hosted audiobook and podcast server with basic eBook support.
- Organizes and streams libraries from folders already available inside DUMB.
- Configure libraries and create the first administrator in Audiobookshelf's own UI.
- Keeps SQLite configuration and metadata separate from the managed program files.

Documentation: https://dumbarr.com/services/optional/audiobookshelf""",
    "navidrome": """\
Navidrome
- Self-hosted music streaming server with a Subsonic-compatible API.
- Reads the configured music library and keeps its SQLite data in persistent DUMB state.
- Uses official Linux releases and can serve its web UI behind DUMB's Traefik route.

Documentation: https://www.navidrome.org/docs/""",
    "kavita": """\
Kavita
- Self-hosted reader for comics, manga, ebooks, and PDFs, with per-user reading progress and OPDS.
- Uses an official stable Linux release and keeps persistent library and account state across updates.

Documentation: https://dumbarr.com/services/optional/#kavita""",
    "mediastorm": """\
mediastorm
- Fully self-hosted streaming server for Debrid, Torrent, and Usenet sources.
- Includes an admin UI and browser player plus native mobile and TV clients.
- Uses DUMB-managed PostgreSQL for accounts, watch history, and playback state.
- Current builds use `admin` / `admin` for first login and require a replacement password during
  that same sign-in before creating the first admin session.

Documentation: https://dumbarr.com/services/optional/mediastorm""",
    "traefik_proxy_admin": """\
Traefik Proxy Admin
- Optional DUMB-hosted admin panel for creating user-managed Traefik reverse proxy routes.
- Publishes dynamic config to the built-in Traefik service through Traefik's HTTP provider.
- Uses DUMB PostgreSQL for persistent domains, services, auth rules, and backup/restore data.

Documentation: https://dumbarr.com/services/optional/traefik-proxy-admin""",
    "authelia": """\
Authelia
- DUMB-managed identity provider and forward-auth portal for Traefik routes.
- Supports one-factor or two-factor access policies and OpenID Connect clients.
- Uses DUMB PostgreSQL and keeps generated secrets under /config/authelia.
- Onboarding installs Authelia but intentionally leaves it stopped until you
  complete the managed bootstrap from the Authelia service page.

Documentation: https://dumbarr.com/services/optional/authelia""",
    "cloudflared": """\
Cloudflared
- Runs a Cloudflare Tunnel client inside the DUMB container.
- Lets operators expose the built-in Traefik entrypoint through a Cloudflare-managed tunnel without opening router ports.
- Requires a Cloudflare tunnel token configured in service options before start.

Documentation: https://dumbarr.com/services/optional/cloudflared""",
}

### create a list of debrid providers that are supported by each core service, and if any core service uses zurg as a dependency, then it is limited to RealDebrid.
CORE_SERVICE_DEBRID_PROVIDERS = {
    "riven_backend": ["RealDebrid"],
    "cli_debrid": ["RealDebrid"],
    "decypharr": [
        "RealDebrid",
        "AllDebrid",
        "Debrid Link",
        "TorBox",
        "Premiumize",
    ],
}

SERVICE_OPTION_DESCRIPTIONS = {
    "battery_mode": "Metadata layout: current Clyde integrates Battery; older CLI Debrid sources may require the standalone companion. Auto verifies the installed source.",
    "use_phalanx_db": "Enable the optional PhalanxDB companion for this CLI arrangement.",
    "whisparr_profiles": "Managed saved Whisparr profiles; version selection remembers separate SQLite libraries and release settings.",
    "whisparr_version": "Whisparr version: v2 or v3 (Eros). Empty detects the existing version. DUMB remembers separate SQLite library profiles when switching; PostgreSQL requires separate instances.",
    "repo_owner": "GitHub username (owner) of the service repository.",
    "repo_name": "Name of the GitHub repository for the service.",
    "release_version_enabled": "Whether to pin to a specific release version.",
    "release_version": "The specific release tag or version to deploy.",
    "commit_sha": "Exact GitHub source commit to deploy. Use the full 40-character hexadecimal SHA; when set, it overrides release and branch selection.",
    "branch_enabled": "Whether to pin to a specific branch.",
    "branch": "The branch name to deploy.",
    "suppress_logging": "If true, silences all service log output.",
    "log_level": "Verbosity level for logs (e.g. DEBUG, INFO, WARN).",
    "port": "TCP port the service will listen on.",
    "jellyfin_port": "TCP port for Silo's Jellyfin compatibility listener (default 8071).",
    "audiobookshelf_port": "TCP port for Silo's Audiobookshelf compatibility listener (default 8072).",
    "frontend_port": "TCP port the InfiniDysk frontend will listen on.",
    "backend_port": "TCP port the InfiniDysk backend will listen on.",
    "auto_update": "Enable scheduled update checks.",
    "auto_update_mode": "Scheduled action: install available updates or only report them on the dashboard.",
    "auto_update_interval": "Hours between automatic update checks.",
    "auto_update_start_time": "24-hour start time for the auto-update schedule (HH:MM).",
    "symlink_backup_enabled": "Enable scheduled standalone symlink snapshot backups for this service.",
    "symlink_backup_interval": "Hours between scheduled symlink snapshot backups.",
    "symlink_backup_start_time": "24-hour start time for the symlink-backup schedule (HH:MM).",
    "symlink_backup_path": "Backup manifest destination template. Supports {timestamp}, {date}, {time}, {process_name}, {process_slug}.",
    "backup_destination_id": "Explicit registered backup destination for symlink snapshots. Empty preserves the configured path; @default uses the saved shared default.",
    "symlink_backup_include_broken": "Include symlink entries whose targets currently do not exist in scheduled backups.",
    "symlink_backup_roots": "Optional roots list (array or comma/newline text) to scope scheduled symlink backups.",
    "symlink_backup_retention_count": "Number of scheduled backup manifests to retain per service template (0 disables pruning).",
    "plex_claim": "Token used to claim the Plex Media Server. https://www.plex.tv/claim",
    "friendly_name": "A user-friendly name for the Plex Media Server.",
    "setup_email": "Email address pgAdmin4 login.",
    "setup_password": "Password for pgAdmin4 login.",
    "origin": "CORS origin for the service",
    "mount_type": "Mount type for services that expose files: dfs, rclone, external_rclone, or none. AltMount maps dfs to its native FUSE mode.",
    "mount_path": "Mount path used by services that expose or manage a filesystem mount.",
    "use_neutarr": "If true, auto-configures NeutArr for this Arr instance.",
    "use_cleanuparr": "If true, auto-configures a selected Cleanuparr connection for this Arr instance; cleanup policies remain explicit.",
    "use_profilarr": "If true, auto-configures Profilarr for this Arr instance.",
    "postgres_enabled": (
        "Use DUMB PostgreSQL for this service. Existing SQLite data must use the "
        "guided migration tool when one is offered; direct provider switching does "
        "not migrate data."
    ),
    "postgres_database": "Optional PostgreSQL database name. Leave blank for DUMB's service or per-instance default.",
    "postgres_main_db": "Optional PostgreSQL main database name. Leave blank for DUMB's per-instance default.",
    "postgres_log_db": "Optional PostgreSQL log database name. Leave blank for DUMB's per-instance default.",
    "postgres_cache_db": "Optional distinct Chaptarr PostgreSQL cache database. Empty uses its native/default name.",
    "core_service": "Specifies which core service(s) this service applies to; e.g., decypharr, infinidysk, altmount, combined values (decypharr,infinidysk), or none (blank). Legacy nzbdav values remain accepted.",
    "webdav_password": "Password for accessing the InfiniDysk WebDAV service. Leave blank to auto-generate.",
    "runtime_generation": "InfiniDysk runtime generation. Use the guided 2.x workflow for an existing installation.",
    "mount_backend": "InfiniDysk 2.x delivery through historical rclone or native FUSE. Choose during the guided transition.",
    "pinned_version": "The specific binary release version to deploy, or latest.",
    "tunnel_token": "Cloudflare Tunnel token used by cloudflared to connect this DUMB instance to Cloudflare.",
    "public_url": "Public HTTPS URL for the Authelia portal, such as https://auth.example.com.",
    "base_url": "Browser-facing AIOStreams URL. Use public HTTPS for remote Stremio clients; changing it requires reinstalling generated addon URLs.",
    "auth_username": "AIOStreams dashboard administrator username. DUMB grants this account the AIOStreams admin permission.",
    "auth_password": "AIOStreams dashboard administrator password. Use at least 12 characters; changing it requires an AIOStreams restart.",
    "cookie_domain": "Cookie domain Authelia protects, such as example.com.",
    "default_redirection_url": "Optional HTTPS destination used after visiting Authelia directly.",
    "authorization_policy": "Default Authelia policy for protected routes: one_factor or two_factor.",
    "runtime_dir": "DUMB-managed application program directory.",
    "config_dir": "Persistent private service configuration directory.",
    "data_dir": "Persistent local-filesystem directory for service data.",
    "music_folder": "Navidrome music-library path.",
}


SILO_OPTION_DESCRIPTIONS = dict(
    config_dir="Persistent local Silo directory for encryption keys, artwork, plugins, user state and native settings.",
    postgres_enabled="Provision DUMB's PostgreSQL database. Disable only when an external DATABASE_URL or DATABASE_URL_FILE is supplied in advanced environment settings.",
    branch_enabled="Build an official Silo source branch; updates require manual installation.",
    branch="Official Silo source branch, normally main. Clear commit_sha to use it.",
    commit_sha="Pin Silo to a full 40-character official source commit; overrides branch selection.",
)


BASIC_FIELDS = set(SERVICE_OPTION_DESCRIPTIONS) - {
    "runtime_dir",
    "config_dir",
    "data_dir",
    "music_folder",
}


def _basic_service_fields(
    service_key: str, config_block: Dict[str, Any]
) -> Dict[str, Any]:
    if not isinstance(config_block, dict):
        return {}
    hidden_fields = set()
    if service_key == "seerr":
        hidden_fields.add("core_service")
    return {
        key: value
        for key, value in config_block.items()
        if (
            key in BASIC_FIELDS
            or (
                service_key == "audiobookshelf"
                and key in {"config_dir", "metadata_dir"}
            )
            or (
                service_key == "navidrome"
                and key in {"runtime_dir", "config_dir", "data_dir", "music_folder"}
            )
            or (service_key == "kavita" and key in {"runtime_dir", "data_dir"})
            or (service_key in {"silo", "sabnzbd", "chaptarr"} and key == "config_dir")
            or (
                service_key == "chaptarr"
                and key
                in {
                    "core_service",
                    "audiobook_category",
                    "ebook_category",
                    "audiobook_root",
                    "ebook_root",
                    "use_audiobookshelf",
                    "use_prowlarr",
                }
            )
        )
        and key not in hidden_fields
    }


def _service_option_choices(service_key, config):
    if service_key == "chaptarr":
        return {
            "core_service": [
                {"value": "", "label": "Manual configuration"},
                {"value": "decypharr", "label": "Decypharr"},
                {"value": "infinidysk", "label": "InfiniDysk"},
                {"value": "altmount", "label": "AltMount"},
            ]
        }
    if service_key != "cli_debrid":
        return {}
    mode = cli_source_capability(config)["battery_mode"]
    layouts = (
        [mode] if mode in {"embedded", "standalone"} else ["embedded", "standalone"]
    )
    return {
        "battery_mode": [{"value": "auto", "label": "Automatic (recommended)"}]
        + [
            {
                "value": layout,
                "label": (
                    "Integrated metadata Battery"
                    if layout == "embedded"
                    else "Standalone CLI Battery (legacy)"
                ),
            }
            for layout in layouts
        ],
        "mount_backend": [
            {"value": "auto", "label": "Automatic: preserve native settings"},
            {"value": "builtin", "label": "Clyde built-in mount"},
            {"value": "zurg", "label": "Managed Zurg and rclone"},
            {"value": "external", "label": "Existing external mount"},
        ],
    }


ALIAS_TO_KEY = {v.lower(): k for k, v in CORE_SERVICE_NAMES.items()} | {
    v.lower(): k for k, v in OPTIONAL_SERVICES.items()
}
ALIAS_TO_KEY.update(
    {"clid": "cli_debrid", "cli debrid": "cli_debrid", "clyde": "cli_debrid"}
)


def _display_update_status(config_key: str | None, status):
    if not isinstance(status, dict):
        return status
    displayed = dict(status)
    for field in ("current_version", "available_version", "previous_version"):
        if field in displayed:
            displayed[field] = versions.display_version(config_key, displayed[field])
    return displayed


@process_router.get("/")
def fetch_process(
    process_name: str = Query(...),
    logger=Depends(get_logger),
    api_state=Depends(get_api_state),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        if not process_name:
            raise HTTPException(status_code=400, detail="process_name is required")

        config = find_service_config(CONFIG_MANAGER.config, process_name)
        if not config:
            raise HTTPException(status_code=404, detail="Process not found")

        config_key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        version, _ = versions.version_check(
            process_name=config.get("process_name"),
            instance_name=instance_name,
            key=config_key,
        )
        update_status = (
            _display_update_status(
                config_key, api_state.get_update_status(process_name)
            )
            if api_state
            else None
        )
        symlink_backup_status = (
            api_state.get_symlink_backup_status(process_name) if api_state else None
        )
        supports_manual_update = False
        if updater:
            supports_manual_update = updater.supports_manual_update(config_key, config)
        repo_url, sponsorship_url = _service_project_urls(config_key, config)
        install_info = (
            read_nzbdav_install_info(config.get("config_dir"))
            if config_key == "infinidysk"
            else None
        )

        return _safe_api_response(
            {
                "process_name": process_name,
                "config": config,
                "version": versions.display_version(config_key, version),
                "installed_source": (
                    versions.frontend_installed_source(config)
                    if config_key == "dumb_frontend"
                    else None
                ),
                "config_key": config_key,
                "instance_name": instance_name,
                "native_signin_notice_subject": (
                    native_signin_notice_subject(instance_name)
                    if config_key == "cleanuparr" and instance_name is not None
                    else None
                ),
                "update_status": update_status,
                "symlink_backup_status": symlink_backup_status,
                "supports_manual_update": supports_manual_update,
                "repo_url": repo_url,
                "sponsorship_url": sponsorship_url,
                "install_info": install_info,
            }
        )
    except HTTPException:
        raise


@process_router.get("/processes")
def fetch_processes(
    logger=Depends(get_logger),
    api_state=Depends(get_api_state),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        processes = _collect_process_entries()
        for process in processes:
            process_name = str(process.get("process_name") or "").strip()
            config_key = process.get("config_key")
            config = process.get("config")
            process["supports_manual_update"] = bool(
                updater and updater.supports_manual_update(config_key, config)
            )
            process["update_status"] = (
                _display_update_status(
                    config_key, api_state.get_update_status(process_name)
                )
                if api_state and process_name
                else None
            )
            if config_key == "infinidysk" and isinstance(config, dict):
                process["install_info"] = read_nzbdav_install_info(
                    config.get("config_dir")
                )
        return _safe_api_response({"processes": processes})
    except HTTPException:
        raise


@process_router.get("/dependency-graph")
def dependency_graph(
    process_name: str = Query(..., description="The process name to analyze"),
    scope: str = Query(
        "runtime",
        description="Graph detail scope: runtime (hard runtime + hard configured) or all (includes soft linkage).",
    ),
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    name = str(process_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="process_name is required")
    mode = _dependency_scope(scope)
    graph = _DependencyGraph(
        _collect_process_entries(include_versions=False), api_state
    )
    target = graph.by_process_name.get(_normalize_dep_token(name))
    if not target:
        raise HTTPException(status_code=404, detail="Process not found")
    return graph.resolve(target, mode)


def _dependency_scope(scope: str) -> str:
    mode = str(scope or "runtime").strip().lower()
    if mode not in {"runtime", "all"}:
        raise HTTPException(status_code=400, detail="scope must be 'runtime' or 'all'")
    return mode


AGGREGATE_GRAPH_MAX_PROCESSES = 128
AGGREGATE_GRAPH_MAX_EDGES = 4096
AGGREGATE_GRAPH_MAX_BYTES = 2 * 1024 * 1024


def _graph_limit():
    raise HTTPException(
        status_code=413, detail="Dependency graph exceeds the supported size"
    )


def _graph_strength(signals):
    strengths = {DEPENDENCY_SIGNAL_STRENGTH.get(s, "hard_configured") for s in signals}
    if "hard_runtime" in strengths:
        return "hard_runtime"
    if "hard_configured" in strengths:
        return "hard_configured"
    return "soft_linkage"


def _graph_display_text(value):
    # The built-in provider names include "w/ RealDebrid". Do not return
    # connection strings, filesystem paths or arbitrary nested values as labels.
    return (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and value == value.strip()
        and any(c.isalnum() for c in value)
        and not re.search(r"\w\.[A-Za-z]", value)
        and re.fullmatch(r"[\w .()+,'&\[\]-]+", value.replace(" w/ ", " ")) is not None
        and not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", value)
    )


def _graph_node(row):
    name = row["process_name"]
    label = row.get("label")
    key = row.get("key")
    state = row.get("state")
    return {
        "id": name,
        "process_name": name,
        "label": label if _graph_display_text(label) else name,
        "key": (
            key
            if isinstance(key, str) and re.fullmatch(r"[a-z0-9_-]{1,128}", key)
            else ""
        ),
        "state": (
            state
            if state
            in {
                "running",
                "idle",
                "stopped",
                "disabled",
                "starting",
                "unhealthy",
                "degraded",
            }
            else "unknown"
        ),
    }


@process_router.get("/dependency-graph/aggregate")
def aggregate_dependency_graph(
    scope: str = "runtime",
    include_disabled: str = "false",
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    """Return the bounded union of per-process links, not the detailed process records."""
    if not scope.strip():
        raise HTTPException(status_code=400, detail="scope must be 'runtime' or 'all'")
    mode = _dependency_scope(scope)
    # Keep invalid query values out of the default validation error body.
    disabled = str(include_disabled).lower()
    if disabled not in {"true", "false"}:
        raise HTTPException(
            status_code=422, detail="include_disabled must be true or false"
        )
    try:
        processes = _collect_process_entries(include_versions=False)
        # Even excluded services participate in reverse lookups. Check the whole
        # inventory before status reads, conditional discovery or graph expansion.
        if len(processes) > AGGREGATE_GRAPH_MAX_PROCESSES:
            _graph_limit()
        names = set()
        for entry in processes:
            name = entry.get("process_name")
            if not _graph_display_text(name) or name in names:
                raise HTTPException(
                    status_code=409, detail="Invalid or ambiguous process identity"
                )
            names.add(name)

        graph = _DependencyGraph(processes, api_state)
        nodes = {}
        signals_by_pair = {}
        results = []
        for target in processes:
            if disabled == "false" and str(target.get("enabled")).lower() != "true":
                continue
            name = target["process_name"]
            try:
                part = graph.resolve(target, mode, compact=True)
            except HTTPException:
                raise
            except Exception:
                # One target's resolution failure is not an empty graph. Never
                # include exception text, service configuration or wait values.
                results.append({"process_name": name, "status": "failed"})
                continue
            results.append({"process_name": name, "status": "ok"})
            for node in part["nodes"]:
                node_name = node["process_name"]
                if node_name in names and node_name not in nodes:
                    nodes[node_name] = _graph_node(node)
            for edge in part["edges"]:
                pair = edge["source"], edge["target"]
                if pair[0] == pair[1] or pair[0] not in names or pair[1] not in names:
                    continue
                signals = signals_by_pair.setdefault(pair, set())
                if len(signals_by_pair) > AGGREGATE_GRAPH_MAX_EDGES:
                    _graph_limit()
                signals.update(
                    s for s in edge["signals"] if s in DEPENDENCY_SIGNAL_STRENGTH
                )

        edges = []
        for (source, target_name), signals in sorted(signals_by_pair.items()):
            strength = _graph_strength(signals)
            edges.append(
                {
                    "source": source,
                    "target": target_name,
                    "signals": sorted(signals),
                    "strength": strength,
                    "classification": (
                        "linkage" if strength == "soft_linkage" else "hard"
                    ),
                }
            )
        response = JSONResponse(
            {
                "scope": mode,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "nodes": sorted(nodes.values(), key=lambda node: node["label"]),
                "edges": edges,
                "results": results,
            }
        )
        if len(response.body) > AGGREGATE_GRAPH_MAX_BYTES:
            _graph_limit()
        return response
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(
            status_code=500, detail="Dependency graph unavailable"
        ) from None


@dataclass
class _GraphReferences:
    core: dict[str, dict]
    wait_url: dict[str, dict]
    wait_dir: dict[str, dict]
    ports: set[int]
    mounts: set[str]
    wait_ports: list[int]
    wait_mounts: list[str] | None
    wait_dirs: list[str]
    providers: list[tuple[dict, str]]
    conditional: dict[str, set[str]]


class _DependencyGraph:
    """Request-local indexes shared by the detailed and aggregate graph reads."""

    def __init__(self, processes, api_state):
        self.processes = processes
        conditional_deps = build_conditional_dependency_map(
            lambda key: CONFIG_MANAGER.config.get(key, {})
        )
        by_process_name: dict[str, dict] = {}
        by_config_key: dict[str, list[dict]] = {}
        port_to_entries: dict[int, list[dict]] = {}
        mount_to_entries: dict[str, list[dict]] = {}
        status_by_process: dict[str, str] = {}
        ports = {}
        mounts = {}

        for entry in processes:
            proc_name = str(entry.get("process_name") or "").strip()
            if not proc_name:
                continue
            normalized_proc = _normalize_dep_token(proc_name)
            if normalized_proc:
                by_process_name[normalized_proc] = entry

            config_key = _normalize_dep_token(entry.get("config_key") or "")
            if config_key:
                by_config_key.setdefault(config_key, []).append(entry)

            status_by_process[proc_name] = str(
                api_state.get_status(proc_name) if api_state else "unknown"
            ).lower()
            ports[id(entry)] = set(_dep_process_ports(entry))
            mounts[id(entry)] = set(_dep_process_mount_points(entry))
            for port in sorted(ports[id(entry)]):
                port_to_entries.setdefault(port, []).append(entry)
            for mount_path in sorted(mounts[id(entry)]):
                mount_to_entries.setdefault(mount_path, []).append(entry)

        self.by_process_name = by_process_name
        self.by_config_key = by_config_key
        self.status_by_process = status_by_process
        self.conditional_deps = conditional_deps
        self.port_to_entries = port_to_entries
        self.mount_to_entries = mount_to_entries

        def resolve_ref_entries(
            refs: list[str], source_core_refs: list[str]
        ) -> dict[str, dict]:
            resolved = {}
            core_ref_set = {
                _normalize_dep_token(entry)
                for entry in (source_core_refs or [])
                if entry
            }

            def add_entry(entry: dict):
                proc_name = str(entry.get("process_name") or "")
                if proc_name:
                    resolved.setdefault(proc_name, entry)

            for ref in refs:
                normalized_ref = _normalize_dep_token(ref)
                if not normalized_ref:
                    continue
                if normalized_ref in by_process_name:
                    add_entry(by_process_name[normalized_ref])
                    continue
                group = by_config_key.get(normalized_ref, [])
                if normalized_ref in DEPENDENCY_INSTANCE_SCOPED_KEYS and core_ref_set:
                    group = [
                        entry
                        for entry in group
                        if any(
                            _normalize_dep_token(core_ref) in core_ref_set
                            for core_ref in _dep_extract_refs_from_config(
                                entry.get("config") or {}
                            )
                        )
                    ]
                for entry in group:
                    add_entry(entry)

            return resolved

        def resolve_rclone_provider_entries(
            process_entry: dict,
            process_config: dict,
            primary_core_key: str = "",
        ) -> list[tuple[dict, str]]:
            if _normalize_dep_token(process_entry.get("config_key") or "") != "rclone":
                return []

            results: list[tuple[dict, str]] = []
            seen: set[tuple[str, str]] = set()

            def add_by_key(dep_key: str, reason: str, scoped: bool = False):
                normalized_key = _normalize_dep_token(dep_key)
                if not normalized_key:
                    return
                entries = list(by_config_key.get(normalized_key, []))
                if scoped and primary_core_key:
                    entries = [
                        entry
                        for entry in entries
                        if has_core_service(entry.get("config") or {}, primary_core_key)
                    ]
                for entry in entries:
                    proc_name = str(entry.get("process_name") or "")
                    marker = (proc_name, reason)
                    if not proc_name or marker in seen:
                        continue
                    seen.add(marker)
                    results.append((entry, reason))

            if bool(process_config.get("zurg_enabled")):
                add_by_key("zurg", "rclone_provider_zurg", scoped=True)
            if bool(process_config.get("decypharr_enabled")):
                add_by_key("decypharr", "rclone_provider_decypharr")
            if (
                _normalize_dep_token(process_config.get("key_type") or "")
                == "infinidysk"
            ):
                add_by_key("infinidysk", "rclone_provider_nzbdav")

            return results

        # Resolve each candidate's input once. Both directions use these
        # same entries, but incoming links retain their original signal priority.
        # The legacy route permits repeated display names. Index the live
        # inventory records themselves, not their potentially ambiguous labels.
        self.references: dict[int, _GraphReferences] = {}
        for entry in processes:
            name = str(entry.get("process_name") or "").strip()
            if not name:
                continue
            config = (
                entry.get("config") if isinstance(entry.get("config"), dict) else {}
            )
            key = _normalize_dep_token(entry.get("config_key"))
            core_refs = _dep_extract_refs_from_config(config)
            refs = sorted(set(core_refs + [key]))

            self.references[id(entry)] = _GraphReferences(
                core=resolve_ref_entries(refs, refs),
                wait_url=resolve_ref_entries(
                    _dep_extract_wait_refs(config.get("wait_for_url")), refs
                ),
                wait_dir=resolve_ref_entries(
                    _dep_extract_wait_refs(config.get("wait_for_dir")), refs
                ),
                ports=ports[id(entry)],
                mounts=mounts[id(entry)],
                wait_ports=_dep_extract_wait_ports(config.get("wait_for_url")),
                wait_mounts=_dep_wait_mounts(config.get("wait_for_mounts")),
                wait_dirs=_dep_extract_wait_dirs(config.get("wait_for_dir")),
                providers=resolve_rclone_provider_entries(
                    entry, config, core_refs[0] if core_refs else ""
                ),
                conditional=filter_conditional_deps_for_instance(
                    conditional_deps, key, config
                ),
            )

    def resolve(self, target, scope_mode, *, compact=False):
        processes = self.processes
        by_config_key = self.by_config_key
        status_by_process = self.status_by_process
        conditional_deps = self.conditional_deps
        links = self.references[id(target)]
        if compact and links.wait_mounts is None:
            raise ValueError("Invalid mount dependencies")
        target_proc_name = str(target.get("process_name") or "")
        target_key = _normalize_dep_token(target.get("config_key") or "")
        target_config = (
            target.get("config") if isinstance(target.get("config"), dict) else {}
        )
        instance_conditional_deps = links.conditional
        core_entry = {
            "key": target_key,
            "name": CORE_SERVICE_NAMES.get(target_key)
            or target.get("name")
            or target_proc_name,
            "dependencies": _effective_core_dependencies(target_key, target_config),
        }

        outgoing_reasons: dict[str, set[str]] = {}
        incoming_reasons: dict[str, set[str]] = {}
        outgoing_map: dict[str, dict] = {}

        def add_outgoing(entry: dict, reason: str):
            proc_name = str(entry.get("process_name") or "")
            if not proc_name or proc_name == target_proc_name:
                return
            outgoing_reasons.setdefault(proc_name, set()).add(reason)
            outgoing_map[proc_name] = entry

        def add_incoming(entry: dict, reason: str):
            proc_name = str(entry.get("process_name") or "")
            if not proc_name or proc_name == target_proc_name:
                return
            incoming_reasons.setdefault(proc_name, set()).add(reason)
            incoming_map[proc_name] = entry

        for entry in links.core.values():
            add_outgoing(entry, "core_service_fields")
        for entry in links.wait_url.values():
            add_outgoing(entry, "wait_for_url")
        for entry in links.wait_dir.values():
            add_outgoing(entry, "wait_for_dir")
        for port in links.wait_ports:
            for candidate in self.port_to_entries.get(port, []):
                add_outgoing(candidate, "wait_for_url")

        for wait_mount in links.wait_mounts or ():
            if not wait_mount:
                continue
            for mount_path, candidates in self.mount_to_entries.items():
                if not mount_path:
                    continue
                if wait_mount == mount_path or wait_mount.startswith(mount_path + "/"):
                    for candidate in candidates:
                        add_outgoing(candidate, "wait_for_mounts")
                elif mount_path.startswith(wait_mount + "/"):
                    for candidate in candidates:
                        add_outgoing(candidate, "wait_for_mounts")
        for wait_dir in links.wait_dirs:
            for mount_path, candidates in self.mount_to_entries.items():
                if not mount_path:
                    continue
                if wait_dir == mount_path or wait_dir.startswith(mount_path + "/"):
                    for candidate in candidates:
                        add_outgoing(candidate, "wait_for_dir")
                elif mount_path.startswith(wait_dir + "/"):
                    for candidate in candidates:
                        add_outgoing(candidate, "wait_for_dir")
        for provider_entry, provider_reason in links.providers:
            add_outgoing(provider_entry, provider_reason)
        for dep_key in NON_CORE_HARD_DEPENDENCIES.get(target_key, []):
            for dep_entry in by_config_key.get(_normalize_dep_token(dep_key), []):
                add_outgoing(dep_entry, "non_core_dependency_map")
        for dep_key in instance_conditional_deps.get(target_key, set()):
            dep_norm = _normalize_dep_token(dep_key)
            for dep_entry in by_config_key.get(dep_norm, []):
                # For instance-scoped deps, only annotate entries already
                # detected by specific signals — conditional_startup_map is
                # service-level and cannot distinguish individual instances.
                if dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                    entry_name = str(dep_entry.get("process_name") or "")
                    if entry_name not in outgoing_map:
                        continue
                add_outgoing(dep_entry, "conditional_startup_map")

        target_ports = links.ports
        target_mounts = links.mounts
        incoming_map: dict[str, dict] = {}
        for candidate in processes:
            candidate_name = str(candidate.get("process_name") or "")
            if not candidate_name.strip() or candidate_name == target_proc_name:
                continue
            other = self.references[id(candidate)]
            if target_proc_name in other.core:
                add_incoming(candidate, "core_service_fields")
                continue
            if target_proc_name in other.wait_url:
                add_incoming(candidate, "wait_for_url")
                continue
            if target_proc_name in other.wait_dir:
                add_incoming(candidate, "wait_for_dir")
                continue
            if target_ports.intersection(other.wait_ports):
                add_incoming(candidate, "wait_for_url")
                continue
            for wait_mount in other.wait_mounts or ():
                if not wait_mount:
                    continue
                if any(
                    wait_mount == mount_path
                    or wait_mount.startswith(mount_path + "/")
                    or mount_path.startswith(wait_mount + "/")
                    for mount_path in target_mounts
                ):
                    add_incoming(candidate, "wait_for_mounts")
                    break
            wait_dirs = other.wait_dirs
            if wait_dirs and any(
                any(
                    wait_dir == mount_path
                    or wait_dir.startswith(mount_path + "/")
                    or mount_path.startswith(wait_dir + "/")
                    for mount_path in target_mounts
                )
                for wait_dir in wait_dirs
            ):
                add_incoming(candidate, "wait_for_dir")
                continue
            for provider_entry, provider_reason in other.providers:
                if str(provider_entry.get("process_name") or "") == target_proc_name:
                    add_incoming(candidate, provider_reason)
                    break
            candidate_key = _normalize_dep_token(candidate.get("config_key") or "")
            if target_key in [
                _normalize_dep_token(dep)
                for dep in NON_CORE_HARD_DEPENDENCIES.get(candidate_key, [])
            ]:
                add_incoming(candidate, "non_core_dependency_map")
                continue
            candidate_conditional_deps = other.conditional.get(candidate_key, set())
            if target_key in {
                _normalize_dep_token(dep) for dep in candidate_conditional_deps
            }:
                # For instance-scoped targets, only annotate candidates already
                # detected — conditional_startup_map cannot distinguish instances.
                if (
                    target_key not in DEPENDENCY_INSTANCE_SCOPED_KEYS
                    or candidate_name in incoming_map
                ):
                    add_incoming(candidate, "conditional_startup_map")
                continue

        def entry_to_row(entry: dict, reasons: set[str] | None = None) -> dict:
            proc_name = str(entry.get("process_name") or "")
            key = _normalize_dep_token(entry.get("config_key") or "")
            state = _dep_state_for_entries([entry], status_by_process)
            reason_list = sorted(list(reasons or []))
            row_strength = _graph_strength(reason_list)
            hard = row_strength in {"hard_runtime", "hard_configured"}
            return {
                "process_name": proc_name,
                "key": key,
                "label": entry.get("name") or proc_name or key,
                "state": state,
                "signals": reason_list,
                "classification": "hard" if hard else "linkage",
                "strength": row_strength,
            }

        has_core_deps = target_key in CORE_SERVICE_DEPENDENCIES
        has_non_core_deps = target_key in NON_CORE_HARD_DEPENDENCIES
        has_conditional_deps = target_key in instance_conditional_deps
        context_mode = (
            "core"
            if (has_core_deps or has_non_core_deps or has_conditional_deps)
            else "dependency"
        )
        static_dependencies = core_entry["dependencies"]

        dependency_rows = []
        for dep_key in static_dependencies:
            dep_norm = _normalize_dep_token(dep_key)
            dep_entries = list(by_config_key.get(dep_norm, []))
            if dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                dep_entries = [
                    entry
                    for entry in dep_entries
                    if has_core_service(entry.get("config") or {}, target_key)
                ]
            dep_entries = [entry for entry in dep_entries if isinstance(entry, dict)]
            state = _dep_state_for_entries(dep_entries, status_by_process)
            starter = None
            if dep_entries:
                sorted_entries = sorted(
                    dep_entries,
                    key=lambda entry: int(bool(entry.get("enabled"))),
                    reverse=True,
                )
                starter = sorted_entries[0]
            dependency_rows.append(
                {
                    "key": dep_norm,
                    "label": CORE_SERVICE_NAMES.get(dep_norm)
                    or (dep_entries[0].get("name") if dep_entries else dep_norm),
                    "state": state,
                    "process_count": len(dep_entries),
                    "scoped": dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS,
                    "starter_process_name": (
                        starter.get("process_name") if starter else None
                    ),
                    "signals": ["core_service_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )

        existing_dep_keys = {row["key"] for row in dependency_rows}
        for dep_key in sorted(instance_conditional_deps.get(target_key, set())):
            dep_norm = _normalize_dep_token(dep_key)
            if dep_norm in existing_dep_keys:
                continue
            dep_entries = [
                entry
                for entry in by_config_key.get(dep_norm, [])
                if isinstance(entry, dict)
            ]
            # For instance-scoped deps, narrow to entries that specific
            # signals already associated with this target instance.
            if dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                dep_entries = [
                    e
                    for e in dep_entries
                    if str(e.get("process_name") or "") in outgoing_map
                ]
                if not dep_entries:
                    continue
            state = _dep_state_for_entries(dep_entries, status_by_process)
            starter = None
            if dep_entries:
                sorted_entries = sorted(
                    dep_entries,
                    key=lambda entry: int(bool(entry.get("enabled"))),
                    reverse=True,
                )
                starter = sorted_entries[0]
            dependency_rows.append(
                {
                    "key": dep_norm,
                    "label": CORE_SERVICE_NAMES.get(dep_norm)
                    or (dep_entries[0].get("name") if dep_entries else dep_norm),
                    "state": state,
                    "process_count": len(dep_entries),
                    "scoped": dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS,
                    "starter_process_name": (
                        starter.get("process_name") if starter else None
                    ),
                    "signals": ["conditional_startup_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )
        for dep_key in NON_CORE_HARD_DEPENDENCIES.get(target_key, []):
            dep_norm = _normalize_dep_token(dep_key)
            if dep_norm in existing_dep_keys or dep_norm in {
                row["key"] for row in dependency_rows
            }:
                continue
            dep_entries = [
                entry
                for entry in by_config_key.get(dep_norm, [])
                if isinstance(entry, dict)
            ]
            state = _dep_state_for_entries(dep_entries, status_by_process)
            starter = None
            if dep_entries:
                sorted_entries = sorted(
                    dep_entries,
                    key=lambda entry: int(bool(entry.get("enabled"))),
                    reverse=True,
                )
                starter = sorted_entries[0]
            dependency_rows.append(
                {
                    "key": dep_norm,
                    "label": CORE_SERVICE_NAMES.get(dep_norm)
                    or (dep_entries[0].get("name") if dep_entries else dep_norm),
                    "state": state,
                    "process_count": len(dep_entries),
                    "scoped": dep_norm in DEPENDENCY_INSTANCE_SCOPED_KEYS,
                    "starter_process_name": (
                        starter.get("process_name") if starter else None
                    ),
                    "signals": ["non_core_dependency_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )

        linked_outgoing_rows = [
            entry_to_row(
                entry, outgoing_reasons.get(str(entry.get("process_name") or ""), set())
            )
            for entry in outgoing_map.values()
        ]
        linked_incoming_rows = [
            entry_to_row(
                entry, incoming_reasons.get(str(entry.get("process_name") or ""), set())
            )
            for entry in incoming_map.values()
        ]

        if scope_mode == "all":
            if target_key == "zilean":
                for candidate in processes:
                    candidate_key = _normalize_dep_token(
                        candidate.get("config_key") or ""
                    )
                    if candidate_key in ZILEAN_OPTIONAL_LINK_KEYS:
                        name = str(candidate.get("process_name") or "")
                        if not any(
                            row.get("process_name") == name
                            for row in linked_incoming_rows
                        ):
                            linked_incoming_rows.append(
                                {
                                    "process_name": name,
                                    "key": candidate_key,
                                    "label": candidate.get("name")
                                    or name
                                    or candidate_key,
                                    "state": _dep_state_for_entries(
                                        [candidate], status_by_process
                                    ),
                                    "signals": ["zilean_optional_integration"],
                                    "classification": "linkage",
                                    "strength": "soft_linkage",
                                }
                            )
            if target_key in ZILEAN_OPTIONAL_LINK_KEYS:
                zilean_entries = by_config_key.get("zilean", [])
                for entry in zilean_entries:
                    name = str(entry.get("process_name") or "")
                    if not any(
                        row.get("process_name") == name for row in linked_outgoing_rows
                    ):
                        linked_outgoing_rows.append(
                            {
                                "process_name": name,
                                "key": "zilean",
                                "label": entry.get("name") or name or "zilean",
                                "state": _dep_state_for_entries(
                                    [entry], status_by_process
                                ),
                                "signals": ["zilean_optional_integration"],
                                "classification": "linkage",
                                "strength": "soft_linkage",
                            }
                        )
            doc_links = DOCUMENTED_INTEGRATION_LINKS.get(target_key, [])
            for link_key in doc_links:
                link_norm = _normalize_dep_token(link_key)
                for entry in by_config_key.get(link_norm, []):
                    name = str(entry.get("process_name") or "")
                    if not any(
                        row.get("process_name") == name for row in linked_outgoing_rows
                    ):
                        linked_outgoing_rows.append(
                            {
                                "process_name": name,
                                "key": link_norm,
                                "label": entry.get("name") or name or link_key,
                                "state": _dep_state_for_entries(
                                    [entry], status_by_process
                                ),
                                "signals": ["documented_integration"],
                                "classification": "linkage",
                                "strength": "soft_linkage",
                            }
                        )
            for source_key, link_targets in DOCUMENTED_INTEGRATION_LINKS.items():
                if target_key not in [_normalize_dep_token(t) for t in link_targets]:
                    continue
                for entry in by_config_key.get(_normalize_dep_token(source_key), []):
                    name = str(entry.get("process_name") or "")
                    if not any(
                        row.get("process_name") == name for row in linked_incoming_rows
                    ):
                        linked_incoming_rows.append(
                            {
                                "process_name": name,
                                "key": _normalize_dep_token(source_key),
                                "label": entry.get("name") or name or source_key,
                                "state": _dep_state_for_entries(
                                    [entry], status_by_process
                                ),
                                "signals": ["documented_integration"],
                                "classification": "linkage",
                                "strength": "soft_linkage",
                            }
                        )

        nodes_map: dict[str, dict] = {}

        def ensure_node(
            process_name_value: str,
            key_value: str = "",
            label_value: str = "",
            state_value: str = "",
        ):
            process_label = str(process_name_value or "").strip()
            if not process_label:
                return
            if process_label in nodes_map:
                return
            normalized_key = _normalize_dep_token(key_value)
            display = (
                str(label_value).strip()
                or CORE_SERVICE_NAMES.get(normalized_key)
                or process_label
            )
            state = state_value or status_by_process.get(process_label) or "unknown"
            nodes_map[process_label] = {
                "id": process_label,
                "process_name": process_label,
                "key": normalized_key,
                "label": display,
                "state": _normalize_dep_token(state) or "unknown",
            }

        ensure_node(
            target_proc_name,
            target_key,
            target.get("name")
            or CORE_SERVICE_NAMES.get(target_key)
            or target_proc_name,
            status_by_process.get(target_proc_name) or "unknown",
        )
        linked_outgoing_keys = {
            _normalize_dep_token(row.get("key") or "")
            for row in linked_outgoing_rows
            if row.get("key")
        }
        for row in dependency_rows:
            starter_name = str(row.get("starter_process_name") or "")
            if not starter_name:
                continue
            dep_key = _normalize_dep_token(row.get("key") or "")
            if dep_key in linked_outgoing_keys:
                continue
            ensure_node(
                starter_name,
                row.get("key") or "",
                row.get("label") or starter_name,
                status_by_process.get(starter_name) or "unknown",
            )
        for row in linked_outgoing_rows + linked_incoming_rows:
            ensure_node(
                row.get("process_name") or "",
                row.get("key") or "",
                row.get("label") or "",
                row.get("state") or "",
            )

        edges = []

        def add_edge(source: str, target_name_value: str, signals: list[str]):
            source_name = str(source or "").strip()
            target_name_clean = str(target_name_value or "").strip()
            if not source_name or not target_name_clean:
                return
            strength = _graph_strength(signals)
            if scope_mode == "runtime" and strength == "soft_linkage":
                return
            edges.append(
                {
                    "source": source_name,
                    "target": target_name_clean,
                    "signals": sorted(set(signals)),
                    "strength": strength,
                    "classification": (
                        "hard"
                        if strength in {"hard_runtime", "hard_configured"}
                        else "linkage"
                    ),
                }
            )

        # Edge direction is dependency -> dependent.
        for row in linked_outgoing_rows:
            add_edge(
                row.get("process_name"), target_proc_name, row.get("signals") or []
            )
        for row in linked_incoming_rows:
            add_edge(
                target_proc_name, row.get("process_name"), row.get("signals") or []
            )
        for row in dependency_rows:
            starter_name = str(row.get("starter_process_name") or "")
            if not starter_name:
                continue
            dep_key = _normalize_dep_token(row.get("key") or "")
            if dep_key in linked_outgoing_keys:
                continue
            add_edge(
                starter_name,
                target_proc_name,
                row.get("signals") or ["core_service_map"],
            )

        if compact:
            return {"nodes": list(nodes_map.values()), "edges": edges}

        dependent_rows = []
        dependent_keys = [
            core_key
            for core_key in CORE_SERVICE_DEPENDENCIES.keys()
            if target_key
            in [
                _normalize_dep_token(dep)
                for dep in _effective_core_dependencies(
                    core_key, CONFIG_MANAGER.config.get(core_key, {}) or {}
                )
            ]
        ]
        if target_key in DEPENDENCY_INSTANCE_SCOPED_KEYS:
            attached_cores = {
                ref for ref in _dep_extract_refs_from_config(target_config) if ref
            }
            if attached_cores:
                dependent_keys = [
                    key for key in dependent_keys if key in attached_cores
                ]

        for core_key in sorted(set(dependent_keys)):
            core_entries = by_config_key.get(core_key, [])
            core_state = _dep_state_for_entries(core_entries, status_by_process)
            core_cfg = (
                core_entries[0].get("config")
                if core_entries and isinstance(core_entries[0].get("config"), dict)
                else (CONFIG_MANAGER.config.get(core_key, {}) or {})
            )
            core_deps = [
                _normalize_dep_token(dep)
                for dep in _effective_core_dependencies(core_key, core_cfg)
            ]
            missing = []
            for dep in core_deps:
                dep_entries = by_config_key.get(dep, [])
                if dep in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                    dep_entries = [
                        entry
                        for entry in dep_entries
                        if has_core_service(entry.get("config") or {}, core_key)
                    ]
                if _dep_state_for_entries(dep_entries, status_by_process) != "running":
                    missing.append(dep)
            dependent_rows.append(
                {
                    "key": core_key,
                    "label": CORE_SERVICE_NAMES.get(core_key, core_key),
                    "state": core_state,
                    "missing_deps": missing,
                    "signals": ["core_service_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )

        existing_dependent_keys = {row["key"] for row in dependent_rows}
        for svc_key, svc_deps in conditional_deps.items():
            if target_key not in {_normalize_dep_token(d) for d in svc_deps}:
                continue
            if svc_key in existing_dependent_keys:
                continue
            svc_entries = by_config_key.get(svc_key, [])
            # Instance-filter: for multi-instance services, only include
            # entries whose individual config actually depends on the target.
            if svc_key in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                svc_entries = [
                    entry
                    for entry in svc_entries
                    if target_key
                    in {
                        _normalize_dep_token(d)
                        for d in filter_conditional_deps_for_instance(
                            conditional_deps,
                            svc_key,
                            (
                                entry.get("config")
                                if isinstance(entry.get("config"), dict)
                                else {}
                            ),
                        ).get(svc_key, set())
                    }
                ]
                if not svc_entries:
                    continue
            # When the target is instance-scoped, further narrow to entries
            # that specific signals already associated with this instance.
            if target_key in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                svc_entries = [
                    entry
                    for entry in svc_entries
                    if str(entry.get("process_name") or "") in incoming_map
                ]
                if not svc_entries:
                    continue
            svc_state = _dep_state_for_entries(svc_entries, status_by_process)
            # For instance-scoped services, compute deps from filtered entries
            if svc_key in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                filtered_cond_deps: set[str] = set()
                for entry in svc_entries:
                    entry_cfg = (
                        entry.get("config")
                        if isinstance(entry.get("config"), dict)
                        else {}
                    )
                    filtered_cond_deps |= filter_conditional_deps_for_instance(
                        conditional_deps, svc_key, entry_cfg
                    ).get(svc_key, set())
            else:
                filtered_cond_deps = conditional_deps.get(svc_key, set())
            all_deps_for_svc = {
                _normalize_dep_token(d)
                for d in (
                    list(
                        _effective_core_dependencies(
                            svc_key, CONFIG_MANAGER.config.get(svc_key, {}) or {}
                        )
                    )
                    + list(filtered_cond_deps)
                    + list(NON_CORE_HARD_DEPENDENCIES.get(svc_key, []))
                )
            }
            missing = [
                dep
                for dep in sorted(all_deps_for_svc)
                if _dep_state_for_entries(by_config_key.get(dep, []), status_by_process)
                != "running"
            ]
            dependent_rows.append(
                {
                    "key": svc_key,
                    "label": CORE_SERVICE_NAMES.get(svc_key, svc_key),
                    "state": svc_state,
                    "missing_deps": missing,
                    "signals": ["conditional_startup_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )

        startup_order = []
        if context_mode == "core":
            seen_startup_keys = set()
            for dep in static_dependencies:
                dep_key = _normalize_dep_token(dep)
                if dep_key in seen_startup_keys:
                    continue
                seen_startup_keys.add(dep_key)
                dep_entries = by_config_key.get(dep_key, [])
                if dep_key in DEPENDENCY_INSTANCE_SCOPED_KEYS:
                    dep_entries = [
                        entry
                        for entry in dep_entries
                        if has_core_service(entry.get("config") or {}, target_key)
                    ]
                startup_order.append(
                    {
                        "key": dep_key,
                        "label": CORE_SERVICE_NAMES.get(dep_key, dep_key),
                        "state": _dep_state_for_entries(dep_entries, status_by_process),
                        "signals": ["core_service_map"],
                        "classification": "hard",
                        "strength": "hard_runtime",
                    }
                )
            for dep_key in sorted(instance_conditional_deps.get(target_key, set())):
                dep_norm = _normalize_dep_token(dep_key)
                if dep_norm in seen_startup_keys:
                    continue
                seen_startup_keys.add(dep_norm)
                dep_entries = by_config_key.get(dep_norm, [])
                startup_order.append(
                    {
                        "key": dep_norm,
                        "label": CORE_SERVICE_NAMES.get(dep_norm, dep_norm),
                        "state": _dep_state_for_entries(dep_entries, status_by_process),
                        "signals": ["conditional_startup_map"],
                        "classification": "hard",
                        "strength": "hard_runtime",
                    }
                )
            for dep_key in NON_CORE_HARD_DEPENDENCIES.get(target_key, []):
                dep_norm = _normalize_dep_token(dep_key)
                if dep_norm in seen_startup_keys:
                    continue
                seen_startup_keys.add(dep_norm)
                dep_entries = by_config_key.get(dep_norm, [])
                startup_order.append(
                    {
                        "key": dep_norm,
                        "label": CORE_SERVICE_NAMES.get(dep_norm, dep_norm),
                        "state": _dep_state_for_entries(dep_entries, status_by_process),
                        "signals": ["non_core_dependency_map"],
                        "classification": "hard",
                        "strength": "hard_runtime",
                    }
                )
            startup_order.append(
                {
                    "key": target_key,
                    "label": CORE_SERVICE_NAMES.get(target_key, target_proc_name),
                    "state": _dep_state_for_entries([target], status_by_process),
                    "signals": ["core_service_map"],
                    "classification": "hard",
                    "strength": "hard_runtime",
                }
            )
        elif context_mode == "dependency":
            startup_order.append(
                {
                    "key": target_key,
                    "label": target.get("name") or target_proc_name,
                    "state": _dep_state_for_entries([target], status_by_process),
                    "strength": "hard_configured",
                }
            )
            for row in dependent_rows:
                startup_order.append(
                    {
                        "key": row["key"],
                        "label": row["label"],
                        "state": row["state"],
                        "signals": ["core_service_map"],
                        "classification": "hard",
                        "strength": "hard_runtime",
                    }
                )

        parallel_groups = []
        pre_members = []
        core_members = [target_proc_name] if target_proc_name else []
        post_members = []

        pre_from_static = [
            str(row.get("starter_process_name") or "").strip()
            for row in dependency_rows
            if str(row.get("starter_process_name") or "").strip()
            and _normalize_dep_token(row.get("key") or "") not in linked_outgoing_keys
        ]
        pre_from_links = [
            str(row.get("process_name") or "").strip()
            for row in linked_outgoing_rows
            if str(row.get("strength") or "") in {"hard_runtime", "hard_configured"}
        ]
        pre_members = sorted(
            set(
                [
                    m
                    for m in pre_from_static + pre_from_links
                    if m and m != target_proc_name
                ]
            )
        )

        post_members = sorted(
            set(
                [
                    str(row.get("process_name") or "").strip()
                    for row in linked_incoming_rows
                    if str(row.get("process_name") or "").strip()
                ]
            )
        )

        if pre_members:
            parallel_groups.append(
                {
                    "id": "pre_core",
                    "label": "Parallel prerequisites",
                    "type": "parallel",
                    "members": pre_members,
                }
            )
        if core_members:
            parallel_groups.append(
                {
                    "id": "core_target",
                    "label": "Core target",
                    "type": "serial",
                    "members": core_members,
                }
            )
        if post_members:
            parallel_groups.append(
                {
                    "id": "post_core",
                    "label": "Dependents",
                    "type": "parallel",
                    "members": post_members,
                }
            )

        return _safe_api_response(
            {
                "process_name": target_proc_name,
                "config_key": target_key,
                "scope": scope_mode,
                "context": {
                    "mode": context_mode,
                    "key": target_key,
                    "core": core_entry,
                },
                "core_services": [
                    {
                        "name": CORE_SERVICE_NAMES.get(key, key),
                        "key": key,
                        "dependencies": _effective_core_dependencies(
                            key, CONFIG_MANAGER.config.get(key, {}) or {}
                        ),
                    }
                    for key in CORE_SERVICE_DEPENDENCIES.keys()
                ],
                "processes": processes,
                "statuses": status_by_process,
                "startup_order": startup_order,
                "dependency_rows": dependency_rows,
                "dependent_rows": dependent_rows,
                "linked_outgoing_rows": linked_outgoing_rows,
                "linked_incoming_rows": linked_incoming_rows,
                "nodes": sorted(
                    nodes_map.values(), key=lambda node: node.get("label") or ""
                ),
                "edges": edges,
                "parallel_groups": parallel_groups,
                "dependency_truth_table": DEPENDENCY_TRUTH_TABLE,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )


def _run_migration_lifecycle_admitted(
    process_name: str,
    action: str,
    callback,
):
    """Serialize mutable lifecycle actions against both InfiniDysk migrations."""

    with (
        reserve_action(process_name, HTTPException),
        INFINIDYSK_MIGRATION_ADMISSION_LOCK,
    ):
        try:
            service_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
        except Exception:
            service_key = None
        namespace_blocked = infinidysk_namespace_migration_active()
        postgres_blocked = (
            service_key in {"infinidysk", "postgres"}
            and infinidysk_postgres_migration_active()
        )
        if namespace_blocked or postgres_blocked:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot {action} {process_name} while an InfiniDysk database "
                    "or namespace migration is active or awaiting recovery."
                ),
            )
        return callback()


@process_router.post("/start-service")
async def start_service(
    request: ServiceRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    annotate(target=request.process_name)

    def start_admitted():
        process_name = request.process_name
        service_config = find_service_config(CONFIG_MANAGER.config, process_name)

        if not service_config:
            raise HTTPException(status_code=404, detail="Service not enabled or found")

        if process_name in process_handler.setup_tracker:
            process_handler.setup_tracker.remove(process_name)
            success, error = setup_project(process_handler, process_name)
            if not success:
                raise HTTPException(
                    status_code=500, detail=f"Failed to setup project: {error}"
                )

        service_config = _enable_service_config(service_config)
        command = service_config.get("command")
        if any("{" in c for c in command):
            success, error = setup_project(process_handler, process_name)
            if not success:
                raise HTTPException(
                    status_code=500, detail=f"Failed to setup project: {error}"
                )
            command = service_config.get("command")

        env = service_config.get("env")
        if env is not None and any("{" in c for c in env):
            success, error = setup_project(process_handler, process_name)
            if not success:
                raise HTTPException(
                    status_code=500, detail=f"Failed to setup project: {error}"
                )
            env = service_config.get("env")

        logger.info(f"Starting {process_name} with command: {command}")

        try:
            auto_update_enabled = service_config.get("auto_update", False)
            process, error = updater.auto_update(
                process_name,
                enable_update=auto_update_enabled,
                force_update_check=True,
            )
            if not process:
                raise Exception(f"Error starting {process_name}: {error}")
            logger.info(f"{process_name} started successfully.")
            record_diagnostic_event(
                "service_start",
                "Service started through the DUMB API",
                process_name=process_name,
                actor=current_user,
                logger=logger,
            )

            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            _reconcile_cleanuparr_connections(key, logger)
            if key in [
                "prowlarr",
                "sonarr",
                "radarr",
                "sportarr",
                "lidarr",
                "readarr",
                "whisparr",
                "whisparr-v3",
            ]:
                try:
                    from utils.prowlarr_settings import patch_prowlarr_apps

                    ok, err = patch_prowlarr_apps()
                    if not ok and err:
                        logger.warning("Prowlarr app sync failed: %s", err)
                except Exception as e:
                    logger.warning("Prowlarr app sync skipped: %s", e)
            if key in [
                "neutarr",
                "sonarr",
                "radarr",
                "lidarr",
                "whisparr",
            ]:
                try:
                    from utils.neutarr_settings import (
                        any_arr_uses_neutarr,
                        patch_neutarr_config,
                    )

                    if key == "neutarr" or any_arr_uses_neutarr():
                        ok, err = patch_neutarr_config()
                        if not ok and err:
                            logger.warning("NeutArr config sync failed: %s", err)
                except Exception as e:
                    logger.warning("NeutArr config sync skipped: %s", e)
            if key in [
                "profilarr",
                "sonarr",
                "radarr",
            ]:
                try:
                    from utils.profilarr_settings import (
                        any_arr_uses_profilarr,
                        patch_profilarr_config,
                    )

                    if key == "profilarr" or any_arr_uses_profilarr():
                        ok, err = patch_profilarr_config()
                        if not ok and err:
                            logger.warning("Profilarr config sync failed: %s", err)
                        if key in ["profilarr", "sonarr", "radarr"]:
                            for attempt in range(2):
                                time.sleep(10)
                                ok, err = patch_profilarr_config()
                                if ok:
                                    break
                                if err:
                                    logger.warning(
                                        "Profilarr config retry %s failed: %s",
                                        attempt + 1,
                                        err,
                                    )
                except Exception as e:
                    logger.warning("Profilarr config sync skipped: %s", e)
            return {
                "status": "Service started successfully",
                "process_name": process_name,
            }
        except Exception as e:
            detailed_error = f"Service '{process_name}' could not be started due to an internal error: {str(e)}"
            logger.error(detailed_error)
            raise HTTPException(
                status_code=500,
                detail=f"Unable to start the service '{process_name}'. Please check the logs for more details.",
            )

    def start():
        guard = getattr(type(process_handler), "service_start_guard", None)
        if not callable(guard):
            return start_admitted()
        try:
            with guard(process_handler, request.process_name):
                return start_admitted()
        except ServiceLifecycleBusy as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    return await run_in_threadpool(
        _run_migration_lifecycle_admitted,
        request.process_name,
        "start",
        start,
    )


def _stop_process_error(result):
    if result is False:
        return "The process handler refused to stop the service."
    if isinstance(result, tuple) and len(result) == 2 and result[0] is False:
        return result[1] or "The process handler refused to stop the service."
    return None


@process_router.post("/stop-service")
async def stop_service(
    request: ServiceRequest,
    process_handler=Depends(get_process_handler),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
    api_state=Depends(get_api_state),
    media_protection=Depends(get_media_protection_manager),
):
    annotate(target=request.process_name)

    def stop():
        process_name = request.process_name
        protection = None
        success = False
        logger.info(f"Received request to stop {process_name}")

        if process_name in api_state.shutdown_in_progress:
            return {
                "status": "Shutdown already in progress",
                "process_name": process_name,
            }

        try:
            api_state.shutdown_in_progress.add(process_name)
            logger.debug(f"Shutdown in progress: {api_state.shutdown_in_progress}")
            protection = media_protection.begin_planned(
                process_name, "stop", request.protection_override
            )
            if protection["status"] == "deferred":
                return {
                    "status": "protection_required",
                    "process_name": process_name,
                    "media_protection": protection["preflight"],
                }
            stop_error = _stop_process_error(
                process_handler.stop_process(process_name, readiness_intent=True)
            )
            if stop_error:
                raise HTTPException(
                    status_code=409,
                    detail=f"Failed to stop {process_name}: {stop_error}",
                )
            success = True
            logger.info(f"{process_name} stopped successfully.")
            record_diagnostic_event(
                "service_stop",
                "Service stopped through the DUMB API",
                process_name=process_name,
                actor=current_user,
                logger=logger,
            )
            return {
                "status": "Service stopped successfully",
                "process_name": process_name,
                "media_protection": protection,
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to stop {process_name}: {e}")
            raise HTTPException(
                status_code=500, detail=f"Failed to stop {process_name}: {str(e)}"
            )
        finally:
            if protection is not None:
                media_protection.complete_planned(
                    protection.get("token"), success=success
                )
            api_state.shutdown_in_progress.remove(process_name)

    return await run_in_threadpool(
        _run_migration_lifecycle_admitted,
        request.process_name,
        "stop",
        stop,
    )


@process_router.post("/restart-service")
async def restart_service(
    request: ServiceRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    logger=Depends(get_logger),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
    media_protection=Depends(get_media_protection_manager),
):
    annotate(target=request.process_name)

    def restart_admitted():
        process_name = request.process_name
        success = False
        logger.info(f"Received request to restart {process_name}")
        key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
        if key == "whisparr":
            from utils.whisparr_settings import (
                WhisparrConfigurationError,
                resolve_whisparr_version,
            )

            try:
                resolve_whisparr_version(
                    CONFIG_MANAGER.get_instance(instance_name, key)
                )
            except WhisparrConfigurationError as error:
                raise HTTPException(status_code=400, detail=str(error)) from None
        protection = media_protection.begin_planned(
            process_name, "restart", request.protection_override
        )
        if protection["status"] == "deferred":
            return {
                "status": "protection_required",
                "process_name": process_name,
                "media_protection": protection["preflight"],
            }

        if key == "whisparr":
            try:
                _prepare_whisparr_profile_config(
                    CONFIG_MANAGER.get_instance(instance_name, key), process_name
                )
            except Exception as error:
                media_protection.complete_planned(
                    protection.get("token"), success=False
                )
                detail = (
                    str(error)
                    if isinstance(error, WhisparrConfigurationError)
                    else "Could not persist the prepared Whisparr profile."
                )
                raise HTTPException(status_code=400, detail=detail) from None

        success = False
        try:
            with startup_attempt_scope(process_handler, process_name):
                stop_error = _stop_process_error(
                    process_handler.stop_process(process_name)
                )
                if stop_error:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Failed to stop {process_name}: {stop_error}",
                    )
                logger.info(f"{process_name} stopped successfully.")

                service_config = find_service_config(
                    CONFIG_MANAGER.config, process_name
                )
                if not service_config:
                    raise HTTPException(
                        status_code=404, detail="Service configuration not found."
                    )

                if process_name in process_handler.setup_tracker:
                    # Let updater.auto_update() own setup/start flow to avoid duplicate
                    # setup/install passes during restart.
                    process_handler.setup_tracker.remove(process_name)

                auto_update_enabled = service_config.get("auto_update", False)
                process, error = updater.auto_update(
                    process_name, enable_update=auto_update_enabled
                )
                if not process:
                    raise HTTPException(
                        status_code=500, detail=f"Failed to restart: {error}"
                    )

            logger.info(f"{process_name} started successfully.")

            key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
            _reconcile_cleanuparr_connections(key, logger)
            if key in [
                "prowlarr",
                "sonarr",
                "radarr",
                "sportarr",
                "lidarr",
                "readarr",
                "whisparr",
                "whisparr-v3",
            ]:
                try:
                    from utils.prowlarr_settings import patch_prowlarr_apps

                    ok, err = patch_prowlarr_apps()
                    if not ok and err:
                        logger.warning("Prowlarr app sync failed: %s", err)
                except Exception as e:
                    logger.warning("Prowlarr app sync skipped: %s", e)
            if key in [
                "neutarr",
                "sonarr",
                "radarr",
                "lidarr",
                "whisparr",
            ]:
                try:
                    from utils.neutarr_settings import (
                        any_arr_uses_neutarr,
                        patch_neutarr_config,
                    )

                    if key == "neutarr" or any_arr_uses_neutarr():
                        ok, err = patch_neutarr_config()
                        if not ok and err:
                            logger.warning("NeutArr config sync failed: %s", err)
                except Exception as e:
                    logger.warning("NeutArr config sync skipped: %s", e)
            if key in [
                "profilarr",
                "sonarr",
                "radarr",
            ]:
                try:
                    from utils.profilarr_settings import (
                        any_arr_uses_profilarr,
                        patch_profilarr_config,
                    )

                    if key == "profilarr" or any_arr_uses_profilarr():
                        ok, err = patch_profilarr_config()
                        if not ok and err:
                            logger.warning("Profilarr config sync failed: %s", err)
                        if key in ["profilarr", "sonarr", "radarr"]:
                            for attempt in range(2):
                                time.sleep(10)
                                ok, err = patch_profilarr_config()
                                if ok:
                                    break
                                if err:
                                    logger.warning(
                                        "Profilarr config retry %s failed: %s",
                                        attempt + 1,
                                        err,
                                    )
                except Exception as e:
                    logger.warning("Profilarr config sync skipped: %s", e)

            status = api_state.get_status(process_name)
            if status != "running":
                raise HTTPException(
                    status_code=500,
                    detail=f"Service did not restart successfully. Current status: {status}",
                )

            success = True
            record_diagnostic_event(
                "service_restart",
                "Service restarted through the DUMB API",
                process_name=process_name,
                actor=current_user,
                logger=logger,
            )
            return {
                "status": "Service restarted successfully",
                "process_name": process_name,
                "media_protection": protection,
            }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to restart {process_name}: {e}")
            raise HTTPException(
                status_code=500, detail=f"Failed to restart {process_name}: {str(e)}"
            )
        finally:
            media_protection.complete_planned(
                protection.get("token"),
                success=success,
            )

    def restart():
        guard = getattr(type(process_handler), "service_start_guard", None)
        if not callable(guard):
            return restart_admitted()
        try:
            with guard(process_handler, request.process_name):
                return restart_admitted()
        except ServiceLifecycleBusy as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    return await run_in_threadpool(
        _run_migration_lifecycle_admitted,
        request.process_name,
        "restart",
        restart,
    )


@process_router.get("/service-reset/preview")
async def preview_service_reset(
    process_name: str = Query(...),
    action: str = Query("reset"),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await run_in_threadpool(
            build_service_reset_preview,
            CONFIG_MANAGER,
            process_name,
            action,
            _token_secret=get_jwt_secret(),
        )
    except ServiceResetError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@process_router.post("/service-reset")
async def reset_or_remove_service(
    request: ServiceResetRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    before_config = None
    schedules_cancelled = False
    schedule_snapshot = None

    def cancel_service_schedules():
        nonlocal schedules_cancelled, schedule_snapshot
        if updater:
            # Mark first so a partial cancellation failure still triggers a
            # best-effort restore from the unchanged service configuration.
            schedules_cancelled = True
            schedule_snapshot = updater.cancel_service_schedules(request.process_name)

    def restore_service_schedules():
        nonlocal schedules_cancelled
        if not updater or not schedules_cancelled:
            return
        with CONFIGURATION_WRITE_LOCK:
            try:
                updater.reschedule_service_schedules(
                    request.process_name, schedule_snapshot
                )
                schedules_cancelled = False
            except Exception as error:
                logger.error(
                    "Could not restore schedules for %s after a failed reset: %s",
                    request.process_name,
                    error,
                )

    def run_reset():
        nonlocal before_config
        with SERVICE_RESET_LOCK, CONFIGURATION_WRITE_LOCK:
            before_config = copy.deepcopy(CONFIG_MANAGER.config)
            try:
                token_secret = get_jwt_secret()
                preview = build_service_reset_preview(
                    CONFIG_MANAGER,
                    request.process_name,
                    request.action,
                    _token_secret=token_secret,
                )
                if request.confirmation != preview["confirmation"]:
                    raise ServiceResetError(
                        "Confirmation must exactly match the process name."
                    )
                if (
                    request.preview_token is not None
                    and not service_reset_preview_token_matches(
                        preview, request.preview_token
                    )
                ):
                    raise ServiceResetError(
                        "The service configuration changed after preview. Refresh the preview before confirming."
                    )
                if (
                    preview["action"] in {"detach", "remove"}
                    and not request.preview_token
                ):
                    raise ServiceResetError(
                        "A current removal preview is required. Refresh the preview before confirming."
                    )
                return execute_service_reset(
                    CONFIG_MANAGER,
                    process_handler,
                    request.process_name,
                    request.action,
                    request.confirmation,
                    preview_token=request.preview_token,
                    before_stop=cancel_service_schedules,
                    _token_secret=token_secret,
                )
            except BaseException:
                # The config lock remains held until the old schedules are
                # restored, so an API/config write cannot be overwritten by
                # rollback to this reset's older schedule snapshot.
                restore_service_schedules()
                raise

    try:
        result = await run_in_threadpool(
            _run_migration_lifecycle_admitted,
            request.process_name,
            request.action,
            run_reset,
        )
    except HTTPException:
        raise
    except ServiceResetError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None
    except Exception:
        logger.error("Service reset/remove failed for %s.", request.process_name)
        raise HTTPException(
            status_code=500,
            detail=(
                "Service reset/remove failed. The service was left stopped; "
                "check DUMB logs and the private config backup directory."
            ),
        ) from None

    record_config_change(
        before_config or {},
        CONFIG_MANAGER.config,
        process_name=request.process_name,
        actor=current_user,
        source="service_reset",
        logger=logger,
    )
    record_diagnostic_event(
        (
            "service_removed"
            if result.get("action", request.action) in {"remove", "detach"}
            else "service_reset"
        ),
        (
            "Service files removed and DUMB configuration reset"
            if result.get("removed_paths")
            else (
                "Custom instance removed; application files retained"
                if result.get("config_action") == "remove_instance"
                else "DUMB service configuration reset"
            )
        ),
        process_name=request.process_name,
        actor=current_user,
        logger=logger,
    )
    try:
        from utils.traefik_setup import (
            ensure_ui_services_config,
            get_traefik_config_dir,
        )

        ensure_ui_services_config(str(get_traefik_config_dir()))
    except Exception as error:
        logger.warning(
            "Embedded UI routes were not refreshed after resetting %s: %s",
            request.process_name,
            error,
        )
    logger.info(
        "Completed %s for service %s; removed %s managed paths.",
        request.action,
        request.process_name,
        len(result.get("removed_paths") or []),
    )
    return _safe_api_response(result)


@process_router.get("/service-status")
def service_status(
    process_name: str = Query(..., description="The name of the process to check"),
    include_health: bool = Query(
        False, description="If true, include health checks for the process"
    ),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    details = api_state.get_status_details(process_name, include_health=include_health)
    response = {"process_name": process_name, **details}
    return response


@process_router.get("/startup-status")
def startup_status(
    process_handler=Depends(get_process_handler),
    current_user: str = Depends(get_optional_current_user),
):
    return JSONResponse(
        process_handler.get_startup_status(),
        headers={"Cache-Control": "no-store, private", "Vary": "Authorization, Cookie"},
    )


@process_router.post("/startup-status/recheck")
async def recheck_startup_status(
    request: Request,
    process_handler=Depends(get_process_handler),
    current_user: str = Depends(get_optional_current_user),
):
    headers = {"Cache-Control": "no-store, private", "Vary": "Authorization, Cookie"}
    chunks, length = [], 0
    async for chunk in request.stream():
        length += len(chunk)
        if length > 1024:
            return JSONResponse(
                {"detail": "The readiness request is too large."},
                status_code=413,
                headers=headers,
            )
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks))
    except (ValueError, TypeError, RecursionError):
        return JSONResponse(
            {"detail": "Refresh startup status before rechecking."},
            status_code=422,
            headers=headers,
        )
    if (
        not isinstance(body, dict)
        or set(body) != {"expected_startup_id"}
        or not valid_startup_id(body.get("expected_startup_id"))
    ):
        return JSONResponse(
            {"detail": "Refresh startup status before rechecking."},
            status_code=422,
            headers=headers,
        )
    try:
        result = await run_in_threadpool(
            process_handler.recheck_startup_readiness, body["expected_startup_id"]
        )
    except ValueError:
        return JSONResponse(
            {
                "detail": "Startup changed or checks are unavailable in this lifecycle state. Refresh before retrying."
            },
            status_code=409,
            headers=headers,
        )
    return JSONResponse(result, headers=headers)


@process_router.get("/runtime-log-level")
def runtime_log_level(
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    return get_runtime_log_level_state(logger)


@process_router.post("/runtime-log-level")
def update_runtime_log_level(
    request: RuntimeLogLevelRequest,
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    return set_runtime_debug_logging(request.debug_enabled, logger)


@process_router.get("/update-status")
def update_status(
    process_name: str = Query(..., description="The name of the process to check"),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    if not process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    config_key, _ = CONFIG_MANAGER.find_key_for_process(process_name)
    payload = (
        _display_update_status(config_key, api_state.get_update_status(process_name))
        if api_state
        else None
    )
    return {"process_name": process_name, "update_status": payload}


def _is_dev_version(version: str | None) -> bool:
    version = str(version or "").strip()
    return bool(re.match(r"^v?\d+(?:\.\d+){1,3}-dev\.\d+$", version))


def _is_release_version(version: str | None) -> bool:
    version = str(version or "").strip()
    return bool(
        version
        and not _is_dev_version(version)
        and re.match(r"^v?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9._-]+)?$", version)
    )


def _is_dumb_repo(repo_url: str | None) -> bool:
    normalized = str(repo_url or "").strip().rstrip("/").lower()
    return normalized.endswith("/i-am-puid-0/dumb")


def _branch_commit_marker(version: str | None) -> tuple[str | None, str | None]:
    version = str(version or "").strip()
    if not version:
        return None, None
    match = re.match(r"^(.+)-([0-9a-fA-F]{7,40})$", version)
    if not match:
        return None, None
    branch = match.group(1).strip()
    sha = match.group(2).strip()
    if branch.startswith("branch-"):
        branch = branch.removeprefix("branch-")
    return branch or None, sha.lower() or None


def _update_notes_target(
    repo_url: str | None,
    current_version: str | None,
    available_version: str | None,
) -> tuple[str | None, str]:
    repo_url = str(repo_url or "").strip().rstrip("/")
    if not repo_url:
        return None, "Release notes"

    current_branch, current_sha = _branch_commit_marker(current_version)
    available_branch, available_sha = _branch_commit_marker(available_version)
    if current_sha and available_sha:
        return f"{repo_url}/compare/{current_sha}...{available_sha}", "Compare commits"
    if available_sha:
        return f"{repo_url}/commit/{available_sha}", "View commit"
    if current_sha:
        return f"{repo_url}/commit/{current_sha}", "View commit"

    version = str(available_version or current_version or "").strip()
    if _is_dev_version(version) and _is_dumb_repo(repo_url):
        return f"{repo_url}/releases/tag/dev-build", "View dev build"
    if _is_release_version(version):
        return f"{repo_url}/releases/tag/{version}", "Release notes"
    if available_branch or current_branch:
        branch = available_branch or current_branch
        return f"{repo_url}/tree/{branch}", "View branch"
    return f"{repo_url}/releases", "Release notes"


def _build_update_notice_entry(status: dict, process_entry: dict | None = None) -> dict:
    status = status if isinstance(status, dict) else {}
    process_entry = process_entry if isinstance(process_entry, dict) else {}
    process_name = status.get("process_name") or process_entry.get("process_name")
    display_name = process_entry.get("name") or process_name
    available_version = status.get("available_version") or status.get("current_version")
    notice_version = status.get("major_update_version") or available_version
    release_tag = status.get("release_tag")
    if release_tag == f"v{notice_version}":
        notice_version = release_tag
    repo_url = process_entry.get("repo_url")
    notes_url, notes_label = _update_notes_target(
        repo_url,
        status.get("previous_version") or status.get("current_version"),
        notice_version,
    )
    dev_build_notice = notes_label == "View dev build"
    release_url = (
        notes_url if dev_build_notice else status.get("release_url") or notes_url
    )
    display_notes_label = (
        notes_label if dev_build_notice else status.get("notes_label") or notes_label
    )
    entry = {
        "id": status.get("id")
        or f"{process_name}:{status.get('status')}:{notice_version or status.get('checked_at')}",
        "preference_key": update_notice_preference_key(status, process_entry),
        "type": status.get("type")
        or (
            "available"
            if status.get("status") in {"update_available", "blocked"}
            else "status"
        ),
        "process_name": process_name,
        "display_name": display_name,
        "status": status.get("status"),
        "message": status.get("message"),
        "reason": status.get("reason"),
        "current_version": status.get("current_version"),
        "previous_version": status.get("previous_version"),
        "available_version": available_version,
        "major_update_available": bool(status.get("major_update_available")),
        "major_update_version": status.get("major_update_version"),
        "releases_behind": status.get("releases_behind"),
        "configured_target_kind": status.get("configured_target_kind"),
        "configured_target_installed": status.get("configured_target_installed"),
        "checked_at": status.get("checked_at"),
        "last_check_error": status.get("last_check_error"),
        "last_check_failed_at": status.get("last_check_failed_at"),
        "applied_at": status.get("applied_at"),
        "release_url": release_url,
        "notes_label": display_notes_label,
        "repo_url": repo_url,
    }
    return {key: value for key, value in entry.items() if value not in (None, "")}


@process_router.get("/update-notices")
def update_notices(
    scope: str = Query("project", description="Notice scope: project or all"),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    scope_mode = str(scope or "project").strip().lower()
    if scope_mode not in {"project", "all"}:
        raise HTTPException(status_code=400, detail="scope must be 'project' or 'all'")

    by_name = None

    def notice(status, name):
        nonlocal by_name
        if by_name is None:
            by_name = {
                str(row.get("process_name") or "").strip(): row
                for row in _collect_process_entries(include_versions=False)
            }
        return _build_update_notice_entry(status, by_name.get(name))

    def include_entry(process_name: str) -> bool:
        if scope_mode == "all":
            return True
        normalized = str(process_name or "").strip().lower()
        return normalized.startswith("dumb") or normalized.startswith("dmb")

    statuses = api_state.get_update_statuses() if api_state else []
    available = []
    for status in statuses:
        process_name = str(status.get("process_name") or "").strip()
        if not process_name or not include_entry(process_name):
            continue
        if status.get("status") not in {"update_available", "blocked"}:
            continue
        available.append(notice(status, process_name))

    persisted = (
        api_state.get_update_notices() if api_state else {"applied": [], "info": []}
    )
    info = []
    for status in persisted.get("info", []):
        process_name = str(status.get("process_name") or "").strip()
        if not process_name or not include_entry(process_name):
            continue
        info.append(notice(status, process_name))

    applied = []
    for status in persisted.get("applied", []):
        process_name = str(status.get("process_name") or "").strip()
        if not process_name or not include_entry(process_name):
            continue
        applied.append(notice(status, process_name))

    return _safe_api_response(
        {
            "scope": scope_mode,
            "available": available,
            "info": info[:10],
            "applied": applied[:10],
        }
    )


@process_router.post("/update-check")
async def update_check(
    request: UpdateCheckRequest,
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    if not request.process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    if not updater:
        raise HTTPException(status_code=500, detail="Updater not available")

    payload = await run_in_threadpool(
        updater.manual_update_check, request.process_name, bool(request.force)
    )
    return payload


@process_router.post("/update-install")
async def update_install(
    request: UpdateInstallRequest,
    updater=Depends(get_updater),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    if not request.process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    if not updater:
        raise HTTPException(status_code=500, detail="Updater not available")

    annotate(target=request.process_name)
    payload = await run_in_threadpool(
        _run_migration_lifecycle_admitted,
        request.process_name,
        "update",
        lambda: updater.manual_update_install(
            request.process_name,
            bool(request.allow_override),
            request.target,
            request.protection_override,
            **(
                {"confirm_major_version": request.confirm_major_version}
                if getattr(request, "confirm_major_version", None)
                else {}
            ),
        ),
    )
    if payload.get("reason") in {
        "major_update_confirmation_required",
        "major_update_target_changed",
    }:
        raise HTTPException(status_code=409, detail=payload)
    record_diagnostic_event(
        "update_install",
        "Manual update install completed through the DUMB API",
        process_name=request.process_name,
        actor=current_user,
        details={
            "target": request.target,
            "allow_override": bool(request.allow_override),
        },
        logger=logger,
    )
    return payload


@process_router.post("/auto-update/reschedule")
async def reschedule_auto_update(
    request: RescheduleAutoUpdateRequest,
    updater=Depends(get_updater),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    if not request.process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    if not updater:
        raise HTTPException(status_code=500, detail="Updater not available")

    def reschedule():
        with SERVICE_RESET_LOCK, CONFIGURATION_WRITE_LOCK:
            return updater.reschedule_auto_update(request.process_name)

    success, message = await run_in_threadpool(reschedule)
    payload = {
        "status": "ok" if success else "error",
        "message": message,
    }
    if api_state:
        api_state.set_update_status(request.process_name, payload)
    return payload


@process_router.get("/symlink-backup-status")
def symlink_backup_status(
    process_name: str = Query(..., description="The name of the process to check"),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    if not process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    payload = api_state.get_symlink_backup_status(process_name) if api_state else None
    return {"process_name": process_name, "symlink_backup_status": payload}


@process_router.get("/symlink-backup-manifests")
def symlink_backup_manifests(
    process_name: str = Query(..., description="The name of the process to check"),
    current_user: str = Depends(get_optional_current_user),
):
    if not process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    config = find_service_config(CONFIG_MANAGER.config, process_name)
    if not config:
        raise HTTPException(status_code=404, detail="Process not found")

    backup_destination_id = selected_backup_destination(config)
    if backup_destination_id:
        from utils.symlink_repair import list_symlink_backup_manifests

        try:
            result = list_symlink_backup_manifests(
                backup_destination_id, process_name, scheduled_only=True
            )
        except (BackupStorageError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        return {
            "process_name": process_name,
            "pattern": result["directory"] + "/*",
            "manifests": result["files"][:200],
            "count": result["count"],
        }

    template = str(config.get("symlink_backup_path") or "").strip()
    pattern = _snapshot_filename_glob(process_name, template)
    filename_pattern = os.path.basename(pattern)
    matches = []
    try:
        snapshot_names = os.listdir(SYMLINK_SNAPSHOT_ROOT)
    except FileNotFoundError:
        snapshot_names = []

    for name in snapshot_names:
        if not fnmatch.fnmatch(name, filename_pattern):
            continue
        if not re.match(r"^[A-Za-z0-9._-]+$", name):
            continue
        path = os.path.join(SYMLINK_SNAPSHOT_ROOT, name)
        resolved_path = os.path.realpath(path)
        if not _is_path_within(SYMLINK_SNAPSHOT_ROOT, resolved_path):
            continue
        if not os.path.isfile(resolved_path):
            continue
        try:
            stat = os.stat(resolved_path)
            matches.append(
                {
                    "path": resolved_path,
                    "size_bytes": int(stat.st_size),
                    "modified_at": int(stat.st_mtime),
                }
            )
        except OSError:
            continue

    matches.sort(key=lambda item: item.get("modified_at", 0), reverse=True)
    return {
        "process_name": process_name,
        "pattern": pattern,
        "manifests": matches[:200],
        "count": len(matches),
    }


@process_router.get("/symlink-manifest-files")
def symlink_manifest_files(
    manifest_path: Optional[str] = Query(
        "/config/symlink-repair/snapshots/latest.json",
        description="Manifest path used to resolve directory for listing",
    ),
    current_user: str = Depends(get_optional_current_user),
    backup_destination_id: Optional[str] = Query(None),
    process_name: Optional[str] = Query(None),
):
    if backup_destination_id or is_backup_reference(manifest_path or ""):
        from utils.symlink_repair import list_symlink_backup_manifests

        try:
            return list_symlink_backup_manifests(
                backup_destination_id,
                process_name,
                reference=(
                    manifest_path if is_backup_reference(manifest_path or "") else None
                ),
            )
        except (BackupStorageError, ValueError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    raw_path = _resolve_snapshot_manifest_path(manifest_path or "")
    directory = SYMLINK_SNAPSHOT_ROOT

    entries = []
    try:
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            resolved_path = os.path.realpath(path)
            if not _is_path_within(SYMLINK_SNAPSHOT_ROOT, resolved_path):
                continue
            if not os.path.isfile(resolved_path):
                continue
            try:
                stat = os.stat(resolved_path)
                entries.append(
                    {
                        "path": resolved_path,
                        "name": name,
                        "size_bytes": int(stat.st_size),
                        "modified_at": int(stat.st_mtime),
                    }
                )
            except OSError:
                continue
    except FileNotFoundError:
        return {
            "directory": directory,
            "manifest_path": raw_path,
            "files": [],
            "count": 0,
        }
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list manifest files in '{directory}': {e}",
        )

    entries.sort(key=lambda item: item.get("modified_at", 0), reverse=True)
    return {
        "directory": directory,
        "manifest_path": raw_path,
        "files": entries[:500],
        "count": len(entries),
    }


@process_router.post("/symlink-backup/reschedule")
async def reschedule_symlink_backup(
    request: RescheduleSymlinkBackupRequest,
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    if not request.process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    if not updater:
        raise HTTPException(status_code=500, detail="Updater not available")

    def reschedule():
        with SERVICE_RESET_LOCK, CONFIGURATION_WRITE_LOCK:
            return updater.reschedule_symlink_backup(request.process_name)

    success, message = await run_in_threadpool(reschedule)
    payload = {
        "status": "ok" if success else "error",
        "message": message,
    }
    return payload


@process_router.get("/postgres-migration/preflight")
@process_router.get("/arr-postgres-migration/preflight", include_in_schema=False)
async def postgres_migration_preflight(
    process_name: str = Query(..., description="Supported service process name"),
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.arr_postgres_migration import (
        PostgresMigrationError,
        build_postgres_preflight,
    )

    try:
        return await run_in_threadpool(
            build_postgres_preflight,
            CONFIG_MANAGER,
            process_name,
            api_state,
        )
    except PostgresMigrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        logger.error("PostgreSQL migration preflight failed for %s", process_name)
        raise HTTPException(
            status_code=500,
            detail="Migration preflight failed. Check DUMB and PostgreSQL logs.",
        ) from None


@process_router.post("/postgres-migration/start")
@process_router.post("/arr-postgres-migration/start", include_in_schema=False)
async def postgres_migration_start(
    request: PostgresMigrationStartRequest,
    process_handler=Depends(get_process_handler),
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.arr_postgres_migration import (
        POSTGRES_MIGRATION_MANAGER,
        PostgresMigrationError,
    )

    if not process_handler or not api_state:
        raise HTTPException(status_code=500, detail="Runtime state is unavailable.")
    try:
        finder = getattr(CONFIG_MANAGER, "find_key_for_process", None)
        resolved = finder(request.process_name) if callable(finder) else None
        if (
            isinstance(resolved, tuple)
            and resolved
            and resolved[0] == "cleanuparr"
            and request.acknowledge_cleanuparr_scope is not True
        ):
            raise PostgresMigrationError(
                "Cleanuparr migration includes data, events and users, native configuration and encryption keys. Update the dashboard or explicitly acknowledge_cleanuparr_scope through the documented API."
            )
        if (
            isinstance(resolved, tuple)
            and resolved
            and resolved[0] == "chaptarr"
            and request.acknowledge_chaptarr_scope is not True
        ):
            raise PostgresMigrationError(
                "Chaptarr migration requires review of main, cache, optional logs and retained local SQLite staging. Update the dashboard or explicitly acknowledge_chaptarr_scope through the documented API."
            )
        return await run_in_threadpool(
            POSTGRES_MIGRATION_MANAGER.create_job,
            CONFIG_MANAGER,
            process_handler,
            api_state,
            logger,
            request.process_name,
            request.mode,
            bool(request.include_logs),
            request.confirmation,
            bool(request.acknowledge_unsupported),
            bool(request.acknowledge_backup),
            bool(request.acknowledge_target_reset),
        )
    except PostgresMigrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        logger.error(
            "Failed to queue PostgreSQL migration for %s", request.process_name
        )
        raise HTTPException(
            status_code=500,
            detail="Failed to queue the migration. Check DUMB logs.",
        ) from None


@process_router.get("/postgres-migration/status")
@process_router.get("/arr-postgres-migration/status", include_in_schema=False)
def postgres_migration_status(
    job_id: str = Query(..., description="Migration job ID"),
    process_name: str | None = Query(None, description="Expected service process name"),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.arr_postgres_migration import POSTGRES_MIGRATION_MANAGER

    payload = POSTGRES_MIGRATION_MANAGER.get_job(job_id)
    if not payload:
        raise HTTPException(status_code=404, detail="Migration job not found.")
    if process_name and payload.get("process_name") != process_name:
        raise HTTPException(status_code=404, detail="Migration job not found.")
    return payload


@process_router.get("/postgres-migration/latest")
@process_router.get("/arr-postgres-migration/latest", include_in_schema=False)
def postgres_migration_latest(
    process_name: str = Query(..., description="Supported service process name"),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.arr_postgres_migration import POSTGRES_MIGRATION_MANAGER

    return {"job": POSTGRES_MIGRATION_MANAGER.latest_job(process_name)}


@process_router.post("/postgres-migration/rollback")
@process_router.post("/arr-postgres-migration/rollback", include_in_schema=False)
async def postgres_migration_rollback(
    request: PostgresMigrationRollbackRequest,
    process_handler=Depends(get_process_handler),
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.arr_postgres_migration import (
        POSTGRES_MIGRATION_MANAGER,
        PostgresMigrationError,
    )

    try:
        return await run_in_threadpool(
            POSTGRES_MIGRATION_MANAGER.rollback_job,
            request.job_id,
            request.confirmation,
            CONFIG_MANAGER,
            process_handler,
            api_state,
        )
    except PostgresMigrationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception:
        logger.error("PostgreSQL migration rollback failed")
        raise HTTPException(
            status_code=500,
            detail="Rollback failed. Check DUMB logs and the job backup directory.",
        ) from None


@process_router.post("/symlink-repair")
async def symlink_repair(
    request: SymlinkRepairRequest,
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import repair_symlinks

    rules_payload = (
        [rule.model_dump() for rule in request.rewrite_rules]
        if request.rewrite_rules
        else []
    )
    root_migrations_payload = (
        [migration.model_dump() for migration in request.root_migrations]
        if request.root_migrations
        else []
    )
    if not rules_payload and not request.presets and not root_migrations_payload:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one rewrite rule, root migration, or preset.",
        )

    mutation_token = None
    try:
        if not request.dry_run:
            mutation_token = reserve_infinidysk_external_mutation("symlink repair")
        report = await run_in_threadpool(
            repair_symlinks,
            request.roots,
            rules_payload,
            bool(request.dry_run),
            bool(request.include_broken),
            request.backup_path,
            request.presets,
            root_migrations_payload,
            bool(request.overwrite_existing),
            bool(request.copy_instead_of_move),
        )
        return report
    except InfiniDyskMigrationAdmissionError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Symlink repair failed: {e}")
    finally:
        release_infinidysk_external_mutation(mutation_token)


@process_router.post("/symlink-repair-async")
async def symlink_repair_async(
    request: SymlinkRepairRequest,
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import repair_symlinks

    if not api_state:
        raise HTTPException(status_code=500, detail="API state unavailable")

    rules_payload = (
        [rule.model_dump() for rule in request.rewrite_rules]
        if request.rewrite_rules
        else []
    )
    root_migrations_payload = (
        [migration.model_dump() for migration in request.root_migrations]
        if request.root_migrations
        else []
    )
    if not rules_payload and not request.presets and not root_migrations_payload:
        raise HTTPException(
            status_code=400,
            detail="Provide at least one rewrite rule, root migration, or preset.",
        )

    mutation_token = None
    try:
        if not request.dry_run:
            mutation_token = reserve_infinidysk_external_mutation(
                "asynchronous symlink repair"
            )
        process_name = str(request.process_name or "symlink-repair").strip()
        job_payload = api_state.create_symlink_job(
            process_name=process_name,
            operation="symlink_repair",
            metadata={
                "dry_run": bool(request.dry_run),
                "include_broken": bool(request.include_broken),
                "backup_path": request.backup_path,
                "presets": request.presets or [],
                "rewrite_rules": rules_payload,
                "root_migrations": root_migrations_payload,
                "overwrite_existing": bool(request.overwrite_existing),
                "copy_instead_of_move": bool(request.copy_instead_of_move),
                "roots": request.roots or [],
            },
        )
    except InfiniDyskMigrationAdmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except Exception:
        release_infinidysk_external_mutation(mutation_token)
        raise
    job_id = job_payload["job_id"]

    def run_job():
        api_state.update_symlink_job(
            job_id,
            {
                "status": "running",
                "started_at": int(time.time()),
                "progress": {
                    "stage": "collecting",
                    "processed_items": 0,
                    "total_items": None,
                    "changed": 0,
                    "moved": 0,
                    "copied": 0,
                    "errors": 0,
                },
            },
        )
        try:
            if mutation_token:
                assert_infinidysk_external_mutation_reserved(mutation_token)

            def progress_callback(payload):
                api_state.update_symlink_job(
                    job_id,
                    {
                        "progress": payload,
                    },
                )

            report = repair_symlinks(
                request.roots,
                rules_payload,
                bool(request.dry_run),
                bool(request.include_broken),
                request.backup_path,
                request.presets,
                root_migrations_payload,
                bool(request.overwrite_existing),
                bool(request.copy_instead_of_move),
                progress_callback,
            )
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "completed",
                    "finished_at": int(time.time()),
                    "result": report,
                    "error": None,
                },
            )
        except Exception as e:
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "error",
                    "finished_at": int(time.time()),
                    "error": {"message": str(e)},
                },
            )
        finally:
            release_infinidysk_external_mutation(mutation_token)

    thread = threading.Thread(target=run_job, daemon=True)
    thread.start()

    return {
        "status": "queued",
        "job_id": job_id,
        "operation": "symlink_repair",
    }


@process_router.post("/symlink-manifest/backup")
async def symlink_manifest_backup(
    request: SymlinkManifestBackupRequest,
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import backup_symlink_manifest

    if not request.backup_path and not request.backup_destination_id:
        raise HTTPException(
            status_code=400, detail="Select a backup path or destination."
        )
    backup_options = {}
    if request.backup_destination_id:
        backup_options = {
            "backup_destination_id": request.backup_destination_id,
            "process_name": request.process_name,
        }
    try:
        report = await run_in_threadpool(
            backup_symlink_manifest,
            request.roots,
            request.backup_path,
            bool(request.include_broken),
            **backup_options,
        )
        return report
    except BackupStorageError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Symlink manifest backup failed: {e}"
        )


@process_router.post("/symlink-manifest/backup-async")
async def symlink_manifest_backup_async(
    request: SymlinkManifestBackupRequest,
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import backup_symlink_manifest

    if not api_state:
        raise HTTPException(status_code=500, detail="API state unavailable")
    if not request.backup_path and not request.backup_destination_id:
        raise HTTPException(
            status_code=400, detail="Select a backup path or destination."
        )
    backup_options = {}
    if request.backup_destination_id:
        backup_options = {
            "backup_destination_id": request.backup_destination_id,
            "process_name": request.process_name,
        }

    process_name = str(request.process_name or "symlink-manifest").strip()
    job_payload = api_state.create_symlink_job(
        process_name=process_name,
        operation="symlink_manifest_backup",
        metadata={
            "backup_path": request.backup_path,
            "backup_destination_id": request.backup_destination_id,
            "include_broken": bool(request.include_broken),
            "roots": request.roots or [],
        },
    )
    job_id = job_payload["job_id"]

    def run_job():
        api_state.update_symlink_job(
            job_id,
            {
                "status": "running",
                "started_at": int(time.time()),
                "progress": {
                    "stage": "collecting",
                    "processed_symlinks": 0,
                    "total_symlinks": None,
                    "recorded_entries": 0,
                    "errors": 0,
                },
            },
        )
        try:

            def progress_callback(payload):
                api_state.update_symlink_job(
                    job_id,
                    {
                        "progress": payload,
                    },
                )

            report = backup_symlink_manifest(
                request.roots,
                request.backup_path,
                bool(request.include_broken),
                progress_callback,
                **backup_options,
            )
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "completed",
                    "finished_at": int(time.time()),
                    "result": report,
                    "error": None,
                },
            )
        except Exception as e:
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "error",
                    "finished_at": int(time.time()),
                    "error": {"message": str(e)},
                },
            )

    thread = threading.Thread(target=run_job, daemon=True)
    thread.start()

    return {
        "status": "queued",
        "job_id": job_id,
        "operation": "symlink_manifest_backup",
    }


@process_router.get("/symlink-job-status")
def symlink_job_status(
    job_id: str = Query(..., description="Symlink job ID"),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    if not job_id:
        raise HTTPException(status_code=400, detail="job_id is required")
    if not api_state:
        raise HTTPException(status_code=500, detail="API state unavailable")
    payload = api_state.get_symlink_job(job_id)
    if not payload:
        raise HTTPException(status_code=404, detail="Symlink job not found")
    return payload


@process_router.get("/symlink-job-latest")
def symlink_job_latest(
    process_name: str = Query(..., description="Service process name"),
    operation: Optional[str] = Query(
        "symlink_manifest_backup", description="Symlink job operation"
    ),
    active_only: bool = Query(
        True, description="If true, return only queued/running jobs"
    ),
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    if not process_name:
        raise HTTPException(status_code=400, detail="process_name is required")
    if not api_state:
        raise HTTPException(status_code=500, detail="API state unavailable")
    payload = api_state.get_latest_symlink_job(process_name, operation, active_only)
    return {"job": payload}


@process_router.post("/symlink-manifest/restore")
async def symlink_manifest_restore(
    request: SymlinkManifestRestoreRequest,
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import restore_symlink_manifest

    restore_options = _symlink_restore_options(
        request.process_name,
        request.backup_destination_id,
        request.manifest_path,
    )
    mutation_token = None
    try:
        if not request.dry_run:
            mutation_token = reserve_infinidysk_external_mutation(
                "symlink manifest restore"
            )
        report = await run_in_threadpool(
            restore_symlink_manifest,
            request.manifest_path,
            bool(request.dry_run),
            bool(request.overwrite_existing),
            bool(request.restore_broken),
            **restore_options,
        )
        return report
    except InfiniDyskMigrationAdmissionError as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except (BackupStorageError, ValueError) as error:
        if is_backup_reference(request.manifest_path):
            raise HTTPException(status_code=409, detail=str(error)) from None
        raise HTTPException(
            status_code=500, detail=f"Symlink manifest restore failed: {error}"
        ) from None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Symlink manifest restore failed: {e}"
        )
    finally:
        release_infinidysk_external_mutation(mutation_token)


@process_router.get("/symlink-manifest/compare")
async def symlink_manifest_compare(
    manifest_path: str = Query(..., description="Snapshot manifest path to compare"),
    overwrite_existing: bool = Query(
        False, description="If true, preview assumes existing paths can be overwritten"
    ),
    restore_broken: bool = Query(
        True, description="If false, preview skips entries with missing targets"
    ),
    sample_limit: int = Query(
        50, ge=0, le=200, description="Maximum sample entries to return"
    ),
    current_user: str = Depends(get_optional_current_user),
    process_name: Optional[str] = Query(None),
    backup_destination_id: Optional[str] = Query(None),
):
    from utils.symlink_repair import preview_symlink_manifest_restore

    restore_options = _symlink_restore_options(
        process_name, backup_destination_id, manifest_path
    )
    try:
        report = await run_in_threadpool(
            preview_symlink_manifest_restore,
            manifest_path,
            bool(overwrite_existing),
            bool(restore_broken),
            int(sample_limit),
            **restore_options,
        )
        return report
    except (BackupStorageError, ValueError) as error:
        if is_backup_reference(manifest_path):
            raise HTTPException(status_code=409, detail=str(error)) from None
        raise HTTPException(
            status_code=500, detail=f"Symlink manifest compare failed: {error}"
        ) from None
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Symlink manifest compare failed: {e}"
        )


@process_router.post("/symlink-manifest/restore-async")
async def symlink_manifest_restore_async(
    request: SymlinkManifestRestoreRequest,
    api_state=Depends(get_api_state),
    current_user: str = Depends(get_optional_current_user),
):
    from utils.symlink_repair import restore_symlink_manifest

    if not api_state:
        raise HTTPException(status_code=500, detail="API state unavailable")

    restore_options = _symlink_restore_options(
        request.process_name,
        request.backup_destination_id,
        request.manifest_path,
    )
    mutation_token = None
    try:
        if not request.dry_run:
            mutation_token = reserve_infinidysk_external_mutation(
                "asynchronous symlink manifest restore"
            )
        process_name = str(
            request.process_name or request.manifest_path or "symlink-manifest"
        ).strip()
        job_payload = api_state.create_symlink_job(
            process_name=process_name,
            operation="symlink_manifest_restore",
            metadata={
                "manifest_path": request.manifest_path,
                "dry_run": bool(request.dry_run),
                "overwrite_existing": bool(request.overwrite_existing),
                "restore_broken": bool(request.restore_broken),
            },
        )
    except InfiniDyskMigrationAdmissionError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    except Exception:
        release_infinidysk_external_mutation(mutation_token)
        raise
    job_id = job_payload["job_id"]

    def run_job():
        api_state.update_symlink_job(
            job_id,
            {
                "status": "running",
                "started_at": int(time.time()),
                "progress": {
                    "stage": "processing",
                    "processed_entries": 0,
                    "total_entries": None,
                    "restored": 0,
                    "errors": 0,
                },
            },
        )
        try:
            if mutation_token:
                assert_infinidysk_external_mutation_reserved(mutation_token)

            def progress_callback(payload):
                api_state.update_symlink_job(
                    job_id,
                    {
                        "progress": payload,
                    },
                )

            report = restore_symlink_manifest(
                request.manifest_path,
                bool(request.dry_run),
                bool(request.overwrite_existing),
                bool(request.restore_broken),
                progress_callback,
                **restore_options,
            )
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "completed",
                    "finished_at": int(time.time()),
                    "result": report,
                    "error": None,
                },
            )
        except Exception as e:
            api_state.update_symlink_job(
                job_id,
                {
                    "status": "error",
                    "finished_at": int(time.time()),
                    "error": {"message": str(e)},
                },
            )
        finally:
            release_infinidysk_external_mutation(mutation_token)

    thread = threading.Thread(target=run_job, daemon=True)
    thread.start()

    return {
        "status": "queued",
        "job_id": job_id,
        "operation": "symlink_manifest_restore",
    }


def wait_for_process_running(
    api_state, process_name: str, timeout: int = 15, interval: float = 0.5
):
    start = time.time()
    while time.time() - start < timeout:
        status = api_state.get_status(process_name)
        if status == "running":
            return True
        time.sleep(interval)
    return False


def _reconcile_cleanuparr_connections(service_key, logger):
    if service_key not in {
        "cleanuparr",
        "sonarr",
        "radarr",
        "lidarr",
        "readarr",
        "whisparr",
        "chaptarr",
        "sabnzbd",
    }:
        return
    try:
        from utils.cleanuparr_settings import (
            any_arr_uses_cleanuparr,
            patch_cleanuparr_config,
        )

        if service_key == "cleanuparr" or any_arr_uses_cleanuparr():
            ok, _ = patch_cleanuparr_config()
            if not ok:
                logger.warning(
                    "Cleanuparr connection setup remains incomplete; use the setup checklist."
                )
    except Exception:
        logger.warning(
            "Cleanuparr connection reconciliation is pending; existing connections were retained."
        )


@_configuration_write
def _prepare_arr_postgres_runtime(
    service_key: str, service_config: dict, logger
) -> bool | None:
    process_name = service_config.get("process_name")
    if process_name:
        live_config = find_service_config(CONFIG_MANAGER.config, process_name)
        if isinstance(live_config, dict):
            service_config = live_config
    arr_keys = {"sonarr", "radarr", "lidarr", "prowlarr", "whisparr"}
    if service_key == "cleanuparr":
        from utils.cleanuparr_postgres import (
            CleanuparrPostgresError,
            cleanuparr_database_selection,
            configure_cleanuparr_postgres_runtime,
        )

        try:
            selected = cleanuparr_database_selection(
                service_config, CONFIG_MANAGER.get("postgres") or {}
            )
            if not selected["managed"]:
                return None
            _, target_name = CONFIG_MANAGER.find_key_for_process(
                service_config.get("process_name")
            )
            if target_name is None:
                raise CleanuparrPostgresError(
                    "Choose an exact Cleanuparr instance before preparing its database dependency."
                )
            config_changed = configure_cleanuparr_postgres_runtime(
                CONFIG_MANAGER, target_instance_name=target_name
            )
        except CleanuparrPostgresError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
    elif service_key == "chaptarr":
        try:
            selected = chaptarr_database_selection(
                service_config, CONFIG_MANAGER.get("postgres") or {}
            )
            if not selected["managed"]:
                return None
            config_changed = configure_chaptarr_postgres_runtime(CONFIG_MANAGER)
        except ChaptarrPostgresError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
    else:
        if service_key == "silo":
            from utils.silo_settings import silo_uses_managed_postgres

            if not silo_uses_managed_postgres(service_config):
                return None
        if service_key not in arr_keys and service_key not in SERVICE_POSTGRES_KEYS:
            return None
        if service_key in arr_keys and not arr_postgres_enabled(service_config):
            if ensure_arr_postgres_enabled_flag(
                service_config.get("process_name") or service_key, service_config
            ):
                CONFIG_MANAGER.save_config()
                logger.info(
                    "Persisted postgres_enabled=true for %s PostgreSQL mode.",
                    service_config.get("process_name", service_key),
                )
            else:
                return None
        elif service_key in SERVICE_POSTGRES_KEYS and not service_postgres_enabled(
            service_config
        ):
            return None

        if service_key in arr_keys:
            config_changed = configure_arr_postgres_runtime(CONFIG_MANAGER)
        else:
            config_changed = configure_service_postgres_runtime(
                CONFIG_MANAGER,
                allow_offline_authorization=True,
            )
    if config_changed and service_key != "cleanuparr":
        # Targeted Cleanuparr preparation already persists its exact disk-derived
        # delta. A second whole-controller save would publish unrelated RAM edits.
        CONFIG_MANAGER.save_config()
    return config_changed


def ensure_arr_postgres_dependency_running(
    service_key: str, service_config: dict, updater, api_state, logger
) -> None:
    config_changed = _prepare_arr_postgres_runtime(service_key, service_config, logger)
    if config_changed is None:
        return

    postgres_config = CONFIG_MANAGER.config.get("postgres", {}) or {}
    postgres_name = postgres_config.get("process_name", "PostgreSQL")
    logger.info(
        "Ensuring '%s' is running for %s PostgreSQL mode...",
        postgres_name,
        service_config.get("process_name", service_key),
    )
    if not wait_for_process_running(api_state, postgres_name):
        proc, err = updater.auto_update(postgres_name, enable_update=False)
        if not proc or not wait_for_process_running(api_state, postgres_name):
            raise HTTPException(
                500,
                detail=(
                    f"{postgres_name} failed to start for "
                    f"{service_config.get('process_name', service_key)} PostgreSQL mode. "
                    f"{err or ''}"
                ).strip(),
            )

    success, error = initialize_postgres_databases(
        postgres_config.get("host", "127.0.0.1"),
        postgres_config.get("port", 5432),
        postgres_config.get("user", "DUMB"),
        postgres_config.get("password", "postgres"),
        postgres_config.get("databases", []),
    )
    if not success:
        raise HTTPException(
            500,
            detail=(
                f"Failed to initialize PostgreSQL databases for "
                f"{service_config.get('process_name', service_key)} PostgreSQL mode. "
                f"{error or ''}"
            ).strip(),
        )


def _validate_infinidysk_service_options(
    config_block: dict, options: dict, *, service_key: str
) -> None:
    """Validate an InfiniDysk onboarding candidate before mutating shared config."""

    if service_key != "infinidysk":
        return
    candidate = copy.deepcopy(config_block)
    candidate.update(
        {key: value for key, value in options.items() if value is not None}
    )
    safe, error = validate_candidate(
        config_block,
        candidate,
        data_root=CONFIG_MANAGER.config.get("data_root") or "/data",
    )
    if not safe:
        raise HTTPException(status_code=400, detail=error)
    from utils.service_postgres import validate_infinidysk_postgres_candidate_update

    postgres_config = CONFIG_MANAGER.config.get("postgres", {}) or {}
    safe, error = validate_infinidysk_postgres_candidate_update(
        config_block,
        candidate,
        postgres_config,
        postgres_config,
    )
    if not safe:
        raise HTTPException(status_code=400, detail=error)


def _validate_postgres_service_options(config_block: dict, options: dict) -> None:
    """Protect InfiniDysk's active/completed target binding from PG edits."""

    candidate = copy.deepcopy(config_block)
    candidate.update(
        {key: value for key, value in options.items() if value is not None}
    )
    from utils.service_postgres import validate_infinidysk_postgres_candidate_update

    infinidysk_config = CONFIG_MANAGER.config.get("infinidysk", {}) or {}
    if not isinstance(infinidysk_config, dict):
        return
    if str(infinidysk_config.get("runtime_generation") or "1") == "2":
        from utils.infinidysk_v2_runtime import native_database_url

        if any(
            config_block.get(key) != candidate.get(key)
            for key in ("host", "port", "user", "password", "config_dir")
        ):
            url = native_database_url(
                infinidysk_config, CONFIG_MANAGER.config.get("data_root") or "/data"
            )
            if str(url or "").startswith(("postgres:", "postgresql:")):
                raise HTTPException(
                    status_code=409,
                    detail="Native PostgreSQL connection changes need a coordinated provider maintenance operation.",
                )
        return
    safe, error = validate_infinidysk_postgres_candidate_update(
        infinidysk_config,
        infinidysk_config,
        config_block,
        candidate,
    )
    if not safe:
        raise HTTPException(status_code=400, detail=error)


@_configuration_write
def apply_service_options(
    config_block, options: dict, logger, *, service_key: str | None = None
):
    requested_config_block = config_block
    process_name = config_block.get("process_name")
    if process_name:
        live_config = find_service_config(CONFIG_MANAGER.config, process_name)
        if isinstance(live_config, dict):
            config_block = live_config
    if service_key == "chaptarr":
        from utils.chaptarr_connections import validate_options

        try:
            options = validate_options(config_block, options)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
    if service_key == "whisparr":
        from utils.whisparr_profiles import plan_whisparr_profile
        from utils.whisparr_settings import (
            WhisparrConfigurationError,
            resolve_whisparr_version,
        )

        candidate = copy.deepcopy(config_block)
        candidate.update(
            {key: value for key, value in options.items() if value is not None}
        )
        try:
            _, instance_name = CONFIG_MANAGER.find_key_for_process(
                config_block.get("process_name")
            )
            normalized = plan_whisparr_profile(
                config_block, candidate, instance_name=instance_name
            )
            resolve_whisparr_version(normalized)
            options = {
                **options,
                **{
                    key: value
                    for key, value in normalized.items()
                    if key not in candidate or value != candidate[key]
                },
            }
        except WhisparrConfigurationError as error:
            raise HTTPException(status_code=400, detail=str(error)) from None
    if service_key in {"infinidysk", "postgres"}:
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            if (
                infinidysk_postgres_migration_active()
                or infinidysk_namespace_migration_active()
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "InfiniDysk or PostgreSQL configuration cannot change while "
                        "a guarded database or namespace migration job is active."
                    ),
                )
            if service_key == "infinidysk":
                _validate_infinidysk_service_options(
                    config_block, options, service_key=service_key
                )
            else:
                _validate_postgres_service_options(config_block, options)
            updated = False
            for key, value in options.items():
                if value is None:
                    continue
                if config_block.get(key) != value:
                    logger.debug(
                        f"Updating field '{key}' for {config_block.get('process_name', 'Unknown Process')}"
                    )
                    config_block[key] = value
                    updated = True
            if updated:
                CONFIG_MANAGER.save_config()
            if isinstance(requested_config_block, dict) and (
                requested_config_block is not config_block
            ):
                requested_config_block.clear()
                requested_config_block.update(copy.deepcopy(config_block))
                return requested_config_block
            return config_block
    updated = False
    for key, value in options.items():
        if value is None:
            continue
        if config_block.get(key) != value:
            logger.debug(
                f"Updating field '{key}' for {config_block.get('process_name', 'Unknown Process')}"
            )
            config_block[key] = value
            updated = True
    if updated:
        CONFIG_MANAGER.save_config()
    if (
        isinstance(requested_config_block, dict)
        and requested_config_block is not config_block
    ):
        requested_config_block.clear()
        requested_config_block.update(copy.deepcopy(config_block))
        return requested_config_block
    return config_block


@_configuration_write
def _enable_service_config(config_block: dict) -> dict:
    """Enable a live service config and persist it as one serialized write."""
    requested_config_block = config_block
    process_name = config_block.get("process_name")
    if process_name:
        live_config = find_service_config(CONFIG_MANAGER.config, process_name)
        if isinstance(live_config, dict):
            config_block = live_config
    if not config_block.get("enabled"):
        config_block["enabled"] = True
        CONFIG_MANAGER.save_config()
    if (
        isinstance(requested_config_block, dict)
        and requested_config_block is not config_block
    ):
        requested_config_block.clear()
        requested_config_block.update(copy.deepcopy(config_block))
        return requested_config_block
    return config_block


def normalize_identifier(identifier: str) -> str:
    ident = identifier.strip().lower()
    return ALIAS_TO_KEY.get(ident, ident)


def _normalize_process_slug(value: str) -> str:
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(value or ""))
    slug = slug.strip("-")
    return slug or "service"


def _symlink_restore_options(process_name, backup_destination_id, manifest_path):
    if not is_backup_reference(manifest_path):
        return {}
    if not backup_destination_id and process_name:
        service = find_service_config(
            getattr(CONFIG_MANAGER, "config", {}) or {}, process_name
        )
        if service:
            backup_destination_id = selected_backup_destination(service)
    return {
        "process_name": process_name,
        "backup_destination_id": backup_destination_id,
    }


def _symlink_manifest_glob_pattern(process_name: str, template: str) -> str:
    pattern = str(template or "").strip()
    if not pattern:
        pattern = "/config/symlink-repair/snapshots/{process_slug}-{timestamp}.json"
    safe_process_name = _normalize_process_slug(process_name)
    replacements = {
        "{timestamp}": "*",
        "{date}": "*",
        "{time}": "*",
        "{process_name}": safe_process_name,
        "{process_slug}": safe_process_name,
    }
    for token, value in replacements.items():
        pattern = pattern.replace(token, value)
    return pattern


def _snapshot_filename_glob(process_name: str, template: str) -> str:
    raw_template = str(template or "").strip()
    if not raw_template:
        raw_template = "{process_slug}-{timestamp}.json"
    filename_template = (
        os.path.basename(raw_template) or "{process_slug}-{timestamp}.json"
    )
    filename_pattern = _symlink_manifest_glob_pattern(process_name, filename_template)
    safe_filename_pattern = os.path.basename(filename_pattern)
    return os.path.join(SYMLINK_SNAPSHOT_ROOT, safe_filename_pattern)


def _is_path_within(base_path: str, candidate_path: str) -> bool:
    try:
        base_real = os.path.realpath(base_path)
        candidate_real = os.path.realpath(candidate_path)
        return os.path.commonpath([base_real, candidate_real]) == base_real
    except Exception:
        return False


def _resolve_snapshot_manifest_path(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raw = os.path.join(SYMLINK_SNAPSHOT_ROOT, "latest.json")
    if not os.path.isabs(raw):
        raw = os.path.join(SYMLINK_SNAPSHOT_ROOT, raw)
    normalized = os.path.normpath(raw)
    if not _is_path_within(SYMLINK_SNAPSHOT_ROOT, normalized):
        raise HTTPException(
            status_code=400,
            detail=f"manifest_path must stay within {SYMLINK_SNAPSHOT_ROOT}",
        )
    return normalized


def _sanitize_stacktrace_payload(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_lc = str(key or "").lower()
            if key_lc in {"traceback", "stacktrace", "stack_trace", "stack"}:
                cleaned[key] = "Internal error"
                continue
            cleaned[key] = _sanitize_stacktrace_payload(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_stacktrace_payload(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_stacktrace_payload(item) for item in value)
    if isinstance(value, str):
        if any(marker in value for marker in STACKTRACE_MARKERS):
            return "Internal error"
    return value


def _safe_api_response(value: Any) -> Any:
    sanitized = _sanitize_stacktrace_payload(value)
    try:
        return json.loads(json.dumps(sanitized, default=str))
    except Exception:
        return sanitized


def normalize_instance_name(instance_name: str) -> tuple[str, str]:
    """
    Returns (cleaned_display, cleaned_path)
    - display: letters/numbers/space/_/- only; trimmed
    - path: lowercase, spaces->underscores, no special chars
    """
    cleaned_display = re.sub(r"[^A-Za-z0-9 _-]", "", instance_name or "").strip()
    cleaned_path = cleaned_display.lower().replace(" ", "_")
    return cleaned_display, cleaned_path


@_configuration_write
def _purge_template_placeholders(
    instances: dict, tmpl_instances: dict, keep: str | None = None
) -> bool:
    """
    Remove any template/default instance names present in current config.
    If `keep` matches one of them, that one is spared; all others are removed.
    Returns True if mutated the instances.
    """
    if not isinstance(instances, dict) or not isinstance(tmpl_instances, dict):
        return False
    process_name = next(
        (
            item.get("process_name")
            for item in instances.values()
            if isinstance(item, dict) and item.get("process_name")
        ),
        None,
    )
    find_key_for_process = getattr(CONFIG_MANAGER, "find_key_for_process", None)
    if process_name and callable(find_key_for_process):
        service_key, instance_name = find_key_for_process(process_name)
        live_service = (CONFIG_MANAGER.config or {}).get(service_key, {}) or {}
        live_instances = live_service.get("instances")
        if instance_name is not None and isinstance(live_instances, dict):
            instances = live_instances
    changed = False
    template_names = set(tmpl_instances.keys())
    for name in list(instances.keys()):
        # A disabled Default can be a retained migration source or rollback
        # target. Its name/enablement alone never authorize removing its row.
        candidate = instances[name]
        if (
            name not in template_names
            or name == keep
            or not isinstance(candidate, dict)
        ):
            continue
        if candidate.get("enabled") or candidate != tmpl_instances[name]:
            continue
        if any(
            isinstance(candidate.get(field), str) and os.path.lexists(candidate[field])
            for field in (
                "config_dir",
                "config_file",
                "runtime_dir",
                "log_file",
                "metadata_dir",
            )
        ):
            continue
        del instances[name]
        changed = True
    if changed:
        CONFIG_MANAGER.save_config()
    return changed


def _rewrite_paths_for_instance(cfg: dict, service_key: str, path_segment: str) -> None:
    """
    Rewrites common path fields to use '/{service_key}/{path_segment}' instead of '/{service_key}/default'.
    Also replaces '/default/' occurrences inside values for safety.
    """
    if not isinstance(cfg, dict):
        return

    def _rewrite(value: str) -> str:
        if not isinstance(value, str):
            return value
        base = f"/{service_key}/default"
        tgt = f"/{service_key}/{path_segment}"
        v = value.replace(base, tgt)
        v = v.replace("/default/", f"/{path_segment}/")
        return v

    for k in ("config_dir", "config_file", "log_file"):
        if k in cfg:
            cfg[k] = _rewrite(cfg[k])
    if service_key == "cleanuparr":
        old_runtime = "/opt/cleanuparr/default"
        new_runtime = f"/opt/cleanuparr/{path_segment}"
        if isinstance(cfg.get("runtime_dir"), str):
            cfg["runtime_dir"] = cfg["runtime_dir"].replace(old_runtime, new_runtime)
        cfg["command"] = [
            (
                _rewrite(value).replace(old_runtime, new_runtime)
                if isinstance(value, str)
                else value
            )
            for value in cfg.get("command", [])
        ]
        cfg["env"] = {
            key: _rewrite(value) if isinstance(value, str) else value
            for key, value in (cfg.get("env") or {}).items()
        }
        cfg["log_file"] = f"/log/cleanuparr-{path_segment}.log"


def _clone_from_template(
    tmpl_instances: dict,
    target_name: str | None,
    service_key: str,
    service_display_name: str,
) -> tuple[str, dict]:
    """
    Clone from the first template instance. Apply:
      - instance name normalization
      - process_name: '<ServiceDisplay> <CleanedDisplay>'
      - path rewrites: '/<service_key>/default' -> '/<service_key>/<cleaned_path>'
    Returns (instance_name_display, new_cfg)
    """
    if not tmpl_instances:
        raise HTTPException(500, detail="No template instances available.")

    base_name, base_cfg = next(iter(tmpl_instances.items()))
    new_cfg = copy.deepcopy(base_cfg)
    new_cfg["enabled"] = True
    requested = target_name if target_name else base_name
    cleaned_display, cleaned_path = normalize_instance_name(requested)
    inst_name = cleaned_display or "Instance"
    new_cfg["process_name"] = f"{service_display_name} {inst_name}"

    _rewrite_paths_for_instance(new_cfg, service_key, cleaned_path)

    return inst_name, new_cfg


def _template_default_port(template_cfg: dict, service_key: str) -> int | None:
    """
    Get the default port for a service from its template configuration.
    """
    svc = template_cfg.get(service_key)
    if not isinstance(svc, dict):
        return None
    if "instances" in svc and isinstance(svc["instances"], dict):
        first = next(iter(svc["instances"].values()), {})
        if isinstance(first, dict) and isinstance(first.get("port"), int):
            return first["port"]
    if isinstance(svc.get("port"), int):
        return svc["port"]
    return None


def _gather_used_ports(instances: dict, exclude_inst: str | None = None) -> set[int]:
    """
    Gather all ports used by the given instances, excluding `exclude_inst` if provided.
    """
    used = set()
    if not isinstance(instances, dict):
        return used
    for name, cfg in instances.items():
        if exclude_inst is not None and name == exclude_inst:
            continue
        if isinstance(cfg, dict):
            p = cfg.get("port")
            if isinstance(p, int):
                used.add(p)
    return used


def _find_free_port(start_port: int, used_ports: set[int], service_key: str) -> int:
    """
    Find a free port starting from `start_port`, avoiding `used_ports`.
    """
    low, high = None, None
    if service_key in SERVICE_PORT_RANGES:
        low, high = SERVICE_PORT_RANGES[service_key]
    port = max(start_port, low) if low is not None else start_port
    while port <= 65535:
        if (
            port not in used_ports
            and _is_port_available(port)
            and (high is None or port <= high)
        ):
            return port
        if high is not None and port > high:
            high = None
        port += 1
    raise HTTPException(409, "No higher TCP port is available. Choose a lower port.")


def _normalize_dep_token(value: Any) -> str:
    token = str(value or "").strip().lower()
    if not token:
        return ""
    return normalize_identifier(token)


def _dep_state_for_entries(
    entries: list[dict], status_by_process: dict[str, str]
) -> str:
    if not entries:
        return "missing"
    has_running = any(
        str(status_by_process.get(str(entry.get("process_name")), "")).lower()
        == "running"
        for entry in entries
    )
    if has_running:
        return "running"
    has_enabled = any(entry.get("enabled", False) for entry in entries)
    if has_enabled:
        return "stopped"
    return "disabled"


def _dep_process_ports(process_entry: dict) -> list[int]:
    config = process_entry.get("config") if isinstance(process_entry, dict) else {}
    if not isinstance(config, dict):
        return []
    ports = []
    for key in (
        "port",
        "frontend_port",
        "backend_port",
        "jellyfin_port",
        "audiobookshelf_port",
        "web_port",
        "ui_port",
        "http_port",
        "https_port",
        "external_port",
    ):
        value = config.get(key)
        if isinstance(value, int) and value > 0:
            ports.append(value)
    if isinstance(config.get("ports"), list):
        for value in config.get("ports", []):
            if isinstance(value, int) and value > 0:
                ports.append(value)
    return sorted(set(ports))


def _dep_is_local_host(host: str) -> bool:
    normalized = str(host or "").strip().lower()
    return normalized in {"127.0.0.1", "localhost", "0.0.0.0", "::1"}


def _dep_norm_path(path: str) -> str:
    value = os.path.normpath(str(path or "").strip())
    if value == ".":
        return ""
    return value.rstrip("/") or "/"


def _dep_wait_mounts(value: Any) -> list[str] | None:
    """None marks a malformed target; never turn invalid input into links."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(path, str) for path in value
    ):
        return None
    return [_dep_norm_path(path) for path in value]


def _dep_extract_refs_from_config(config: dict) -> list[str]:
    refs: list[str] = []

    def add_value(value: Any):
        if value is None:
            return
        if isinstance(value, str):
            parts = [_normalize_dep_token(entry) for entry in value.split(",")]
            refs.extend([entry for entry in parts if entry])
            return
        if isinstance(value, list):
            for item in value:
                add_value(item)

    if not isinstance(config, dict):
        return refs
    add_value(config.get("core_services"))
    add_value(config.get("core_service"))
    return sorted(set(refs))


def _dep_extract_wait_refs(wait_entries: Any) -> list[str]:
    refs: list[str] = []

    def add_value(value: Any):
        if value is None:
            return
        if isinstance(value, str):
            parts = [_normalize_dep_token(entry) for entry in value.split(",")]
            refs.extend([entry for entry in parts if entry])
            return
        if isinstance(value, list):
            for item in value:
                add_value(item)

    if not isinstance(wait_entries, list):
        return refs
    for entry in wait_entries:
        if not isinstance(entry, dict):
            continue
        add_value(entry.get("core_service"))
        add_value(entry.get("core_services"))
        add_value(entry.get("service"))
        add_value(entry.get("process_name"))
        raw_url = str(entry.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            parsed = re.match(r"^[a-zA-Z]+://", raw_url)
            if not parsed:
                continue
            from urllib.parse import urlparse, unquote

            parsed_url = urlparse(raw_url)
            host = str(parsed_url.hostname or "").strip().lower()
            if host and not _dep_is_local_host(host):
                add_value(host)
            path_match = re.match(r"^/ui/([^/]+)", parsed_url.path or "", re.I)
            if path_match:
                add_value(unquote(path_match.group(1)))
        except Exception:
            continue
    return sorted(set(refs))


def _dep_extract_wait_ports(wait_entries: Any) -> list[int]:
    ports: list[int] = []
    if not isinstance(wait_entries, list):
        return ports
    for entry in wait_entries:
        if not isinstance(entry, dict):
            continue
        raw_url = str(entry.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            from urllib.parse import urlparse

            parsed_url = urlparse(raw_url)
            if not _dep_is_local_host(parsed_url.hostname or ""):
                continue
            if parsed_url.port and int(parsed_url.port) > 0:
                ports.append(int(parsed_url.port))
        except Exception:
            continue
    return sorted(set(ports))


def _dep_extract_wait_dirs(wait_value: Any) -> list[str]:
    paths: list[str] = []

    def add_value(value: Any):
        if value is None:
            return
        if isinstance(value, str):
            normalized = _dep_norm_path(value)
            if normalized:
                paths.append(normalized)
            return
        if isinstance(value, list):
            for item in value:
                add_value(item)
            return
        if isinstance(value, dict):
            for key in ("path", "dir", "directory", "value"):
                if key in value:
                    add_value(value.get(key))

    add_value(wait_value)
    return sorted(set([path for path in paths if path]))


def _collect_process_entries(*, include_versions=True) -> list[dict]:
    processes: list[dict] = []
    config = CONFIG_MANAGER.config

    # Preserve first-match semantics for duplicate display names.
    identities = {}
    for key, service in config.items():
        if not isinstance(service, dict):
            continue
        if "process_name" in service:
            identities.setdefault(service["process_name"], (key, None))
        for instance, child in (service.get("instances") or {}).items():
            if isinstance(child, dict) and "process_name" in child:
                identities.setdefault(child["process_name"], (key, instance))
        if key == "dumb":
            for subkey, child in service.items():
                if isinstance(child, dict) and "process_name" in child:
                    identities.setdefault(
                        child["process_name"], (f"dumb_{subkey}", None)
                    )

    def find_processes(data, parent_key=""):
        if not isinstance(data, dict):
            return
        for key, value in data.items():
            if isinstance(value, dict) and "process_name" in value:
                process_name = value.get("process_name")
                enabled = value.get("enabled", False)
                display_name = f"{parent_key} {key}".strip()
                config_key, instance_name = identities.get(process_name, (None, None))
                version = None
                if include_versions:
                    installed, _ = versions.version_check(
                        process_name=process_name,
                        instance_name=instance_name,
                        key=config_key,
                    )
                    version = versions.display_version(config_key, installed)
                repo_url, sponsorship_url = _service_project_urls(config_key, value)
                processes.append(
                    {
                        "name": display_name,
                        "process_name": process_name,
                        "enabled": enabled,
                        "config": value,
                        "version": version,
                        "installed_source": (
                            versions.frontend_installed_source(value)
                            if include_versions and config_key == "dumb_frontend"
                            else None
                        ),
                        "key": key,
                        "config_key": config_key,
                        "instance_name": instance_name,
                        "native_signin_notice_subject": (
                            native_signin_notice_subject(instance_name)
                            if config_key == "cleanuparr" and instance_name is not None
                            else None
                        ),
                        "repo_url": repo_url,
                        "sponsorship_url": sponsorship_url,
                    }
                )
            elif isinstance(value, dict):
                find_processes(value, parent_key=f"{parent_key} {key}".strip())

    find_processes(config)
    return processes


def _dep_process_mount_points(process_entry: dict) -> list[str]:
    config = process_entry.get("config") if isinstance(process_entry, dict) else {}
    if not isinstance(config, dict):
        return []
    points: list[str] = []

    mount_path = _dep_norm_path(config.get("mount_path") or "")
    if mount_path:
        points.append(mount_path)

    mount_dir = _dep_norm_path(config.get("mount_dir") or "")
    mount_name = str(config.get("mount_name") or "").strip().strip("/")
    if mount_dir and mount_name:
        points.append(_dep_norm_path(os.path.join(mount_dir, mount_name)))

    return sorted(set([point for point in points if point]))


def _reserve_port(
    used_ports: dict[int, str],
    desired: int,
    service_key: str,
    owner: str,
    logger,
    label: str = "port",
    allow_in_use_for_owner: bool = False,
) -> int | None:
    """
    Reserve a port globally, auto-shifting if it's already used by another owner.
    """
    if not isinstance(desired, int) or desired <= 0:
        return None

    existing_owner = used_ports.get(desired)
    if existing_owner and existing_owner != owner:
        new_port = _find_free_port(desired + 1, set(used_ports.keys()), service_key)
        logger.info(
            f"[{service_key}] Port {desired} already in use; assigning {new_port} for {label}."
        )
        used_ports[new_port] = owner
        return new_port
    if existing_owner and existing_owner == owner and allow_in_use_for_owner:
        used_ports[desired] = owner
        return desired
    if not _is_port_available(desired):
        new_port = _find_free_port(desired + 1, set(used_ports.keys()), service_key)
        logger.info(
            f"[{service_key}] Port {desired} already in use by another process; "
            f"assigning {new_port} for {label}."
        )
        used_ports[new_port] = owner
        return new_port

    used_ports[desired] = owner
    return desired


@_configuration_write
def _reserve_config_port(
    service_key: str,
    cfg: dict,
    field: str,
    used_ports: dict[int, str],
    logger,
    owner_suffix: str | None = None,
    label: str | None = None,
    default: int | None = None,
    allow_in_use_for_owner: bool = False,
) -> None:
    """
    Reserve a global port for a config field, updating config if auto-shifted.
    """
    process_name = cfg.get("process_name")
    if process_name:
        live_config = find_service_config(CONFIG_MANAGER.config, process_name)
        if isinstance(live_config, dict):
            cfg = live_config
    desired = cfg.get(field, default)
    if not isinstance(desired, int) or desired <= 0:
        if isinstance(default, int) and default > 0:
            desired = default
        else:
            return

    owner = f"{service_key}:{owner_suffix or field}"
    chosen = _reserve_port(
        used_ports=used_ports,
        desired=desired,
        service_key=service_key,
        owner=owner,
        logger=logger,
        label=label or field,
        allow_in_use_for_owner=allow_in_use_for_owner,
    )
    if chosen is None:
        return
    if cfg.get(field) != chosen:
        cfg[field] = chosen
        CONFIG_MANAGER.save_config()


@_configuration_write
def _reserve_infinidysk_ports(used_ports, logger, is_running):
    # Resolve the live singleton under the same lock used for publication.
    service = CONFIG_MANAGER.config["infinidysk"]
    changed = reserve_listener_ports(
        service,
        lambda field, desired: _reserve_port(
            used_ports,
            desired,
            "infinidysk",
            f"infinidysk:{field}",
            logger,
            label=field.removesuffix("_port"),
            allow_in_use_for_owner=is_running,
        ),
    )
    if changed:
        CONFIG_MANAGER.save_config()


def _seed_used_ports(config: dict, used_ports: dict[int, str], logger=None) -> None:
    """
    Seed port ownership from enabled configs to avoid global collisions.
    """
    if not isinstance(config, dict):
        return

    def _add(port: int | None, owner: str) -> None:
        if not isinstance(port, int) or port <= 0:
            return
        if port in used_ports and used_ports[port] != owner:
            if logger:
                logger.warning(
                    "Port %s already reserved by %s; %s may be auto-shifted.",
                    port,
                    used_ports[port],
                    owner,
                )
            return
        used_ports[port] = owner

    for key, cfg in config.items():
        if not isinstance(cfg, dict):
            continue

        if key == "dumb":
            for subkey in ("api_service", "frontend"):
                subcfg = cfg.get(subkey, {})
                if isinstance(subcfg, dict) and subcfg.get("enabled"):
                    _add(subcfg.get("port"), f"dumb_{subkey}:port")
            continue

        if "instances" in cfg and isinstance(cfg["instances"], dict):
            for inst_name, inst_cfg in cfg["instances"].items():
                if isinstance(inst_cfg, dict) and inst_cfg.get("enabled"):
                    _add(inst_cfg.get("port"), f"{key}:{inst_name}")
            continue

        if cfg.get("enabled"):
            if key == "infinidysk":
                for field in listener_fields(cfg):
                    _add(cfg.get(field), f"infinidysk:{field}")
            if key == "silo":
                for field in ("jellyfin_port", "audiobookshelf_port"):
                    _add(cfg.get(field), f"silo:{field}")
            _add(cfg.get("port"), f"{key}:port")


@_configuration_write
def _ensure_unique_instance_port(
    service_key: str,
    inst_name: str,
    inst_cfg: dict,
    instances: dict,
    template_config: dict,
    logger,
) -> None:
    """
    Ensure inst_cfg['port'] is unique among this core's instances.
    Excludes `inst_name` itself when calculating collisions.
    """
    process_name = inst_cfg.get("process_name")
    if process_name:
        service_key, live_instance_name = CONFIG_MANAGER.find_key_for_process(
            process_name
        )
        live_service = (CONFIG_MANAGER.config or {}).get(service_key, {}) or {}
        live_instances = live_service.get("instances", {})
        if live_instance_name in live_instances and isinstance(
            live_instances[live_instance_name], dict
        ):
            inst_name = live_instance_name
            inst_cfg = live_instances[live_instance_name]
            instances = live_instances
    used = _gather_used_ports(instances, exclude_inst=inst_name)
    desired = inst_cfg.get("port")
    if not isinstance(desired, int) or desired <= 0:
        tmpl_default = _template_default_port(template_config, service_key)
        desired = tmpl_default or DEFAULT_SERVICE_PORTS.get(service_key, 7000)

    if desired in used:
        new_port = _find_free_port(desired + 1, used, service_key)
        logger.info(
            f"[{service_key}] Port {desired} already in use; assigning {new_port} "
            f"for instance '{inst_name}'."
        )
        inst_cfg["port"] = new_port
        CONFIG_MANAGER.save_config()
    else:
        final_port = desired
        if not _is_port_available(desired):
            final_port = _find_free_port(desired + 1, used, service_key)
            logger.info(
                f"[{service_key}] Port {desired} already in use by another process; "
                f"assigning {final_port} for instance '{inst_name}'."
            )
        inst_cfg["port"] = final_port
        if final_port != desired:
            CONFIG_MANAGER.save_config()
        logger.debug(
            f"[{service_key}] Using port {final_port} for instance '{inst_name}'."
        )


def _start_optional_service(
    opt_key: str,
    opt_cfg: dict,
    merged_options: dict,
    used_ports: dict[int, str],
    updater,
    api_state,
    logger,
    template_config: dict,
) -> None:
    if "instances" in opt_cfg and isinstance(opt_cfg["instances"], dict):
        instances = opt_cfg["instances"]
        selected = instances
        if opt_key == "kometa":
            # The reviewed selection was validated and published atomically
            # by _materialize_onboarding_resources before any service starts.
            rows = merged_options.get("instances", [{"instance_name": "Default"}])
            selected = {
                row["instance_name"]: instances[row["instance_name"]] for row in rows
            }
            # No second write: the plan already applied the shared settings.
            merged_options = {}
        for inst_name, inst_cfg in selected.items():
            if not isinstance(inst_cfg, dict):
                continue
            inst_cfg = _enable_service_config(inst_cfg)

            inst_cfg = apply_service_options(
                inst_cfg, merged_options, logger, service_key=opt_key
            )
            ensure_arr_postgres_dependency_running(
                opt_key, inst_cfg, updater, api_state, logger
            )
            proc = inst_cfg.get("process_name")
            if not proc:
                raise HTTPException(
                    500, detail=f"Process name not defined for '{opt_key}:{inst_name}'."
                )
            is_running = api_state.get_status(proc) == "running"
            if not is_running and opt_key != "kometa":
                _ensure_unique_instance_port(
                    service_key=opt_key,
                    inst_name=inst_name,
                    inst_cfg=inst_cfg,
                    instances=instances,
                    template_config=template_config,
                    logger=logger,
                )
            _reserve_config_port(
                opt_key,
                inst_cfg,
                "port",
                used_ports,
                logger,
                owner_suffix=inst_name,
                label=f"{inst_name} port",
                allow_in_use_for_owner=is_running,
            )
            logger.info(f"Starting optional service: {proc}")
            _ensure_optional_process_running(
                proc,
                inst_cfg.get("auto_update", False),
                updater,
                api_state,
            )
        return

    if opt_key == "infinidysk":
        infini_options = {**merged_options, "enabled": True}
        opt_cfg = apply_service_options(
            opt_cfg, infini_options, logger, service_key="infinidysk"
        )
    else:
        opt_cfg = _enable_service_config(opt_cfg)
        opt_cfg = apply_service_options(
            opt_cfg, merged_options, logger, service_key=opt_key
        )
    ensure_arr_postgres_dependency_running(opt_key, opt_cfg, updater, api_state, logger)
    proc = opt_cfg.get("process_name")
    is_running = api_state.get_status(proc) == "running" if proc else False
    _reserve_config_port(
        opt_key, opt_cfg, "port", used_ports, logger, allow_in_use_for_owner=is_running
    )
    if opt_key == "infinidysk":
        _reserve_infinidysk_ports(used_ports, logger, is_running)

    logger.info(f"Starting optional service: {proc}")
    _ensure_optional_process_running(
        proc,
        opt_cfg.get("auto_update", False),
        updater,
        api_state,
    )


def _ensure_optional_process_running(
    process_name: str,
    auto_update_enabled: bool,
    updater,
    api_state,
) -> None:
    if wait_for_process_running(api_state, process_name):
        return

    process, error = updater.auto_update(
        process_name,
        enable_update=auto_update_enabled,
    )
    if not process or not wait_for_process_running(api_state, process_name):
        detail = f"{process_name} failed to start. {error or ''}".strip()
        raise HTTPException(status_code=500, detail=detail)


@process_router.post("/start-core-service")
async def start_core_services(
    request: UnifiedStartRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    api_state=Depends(get_api_state),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    guard = getattr(type(process_handler), "service_start_guard", None)
    if not callable(guard):
        return await run_in_threadpool(
            _run_startup, request, updater, api_state, logger
        )
    try:
        # Onboarding performs setup and auto-update work before ProcessHandler
        # reaches start_process; hold admission across the complete startup flow.
        with guard(process_handler, "DUMB onboarding"):
            return await run_in_threadpool(
                _run_startup, request, updater, api_state, logger
            )
    except ServiceLifecycleBusy as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


_POSTGRES_REQUIRED_OPTIONALS = {
    "zilean",
    "pgadmin",
    "mediastorm",
    "traefik_proxy_admin",
    "authelia",
}


def _resolve_startup_service(name: str) -> tuple[str | None, str | None]:
    """Resolve canonical keys while preserving exact customized process names."""

    supplied = str(name or "").strip()
    identifier = normalize_identifier(supplied)
    config = CONFIG_MANAGER.config
    if identifier in config:
        return identifier, None
    for candidate in dict.fromkeys((supplied, identifier)):
        if not candidate:
            continue
        try:
            service_key, instance_name = CONFIG_MANAGER.find_key_for_process(candidate)
        except Exception:
            continue
        if service_key:
            return service_key, instance_name
    return None, None


def _startup_requires_migration_admission(request: UnifiedStartRequest) -> bool:
    """Resolve requests capable of mutating InfiniDysk or PostgreSQL."""

    from utils.silo_settings import silo_uses_managed_postgres

    def managed_silo(options):
        candidate = dict(CONFIG_MANAGER.config.get("silo") or {})
        candidate.update(
            {key: value for key, value in (options or {}).items() if value is not None}
        )
        return silo_uses_managed_postgres(candidate)

    raw_services = (
        [request.core_services]
        if isinstance(request.core_services, CoreServiceConfig)
        else (request.core_services or [])
    )
    for service in raw_services:
        identifier = normalize_identifier(service.name)
        if identifier in {"infinidysk", "postgres"}:
            return True
        service_key, _ = _resolve_startup_service(service.name)
        if service_key in ({"postgres"} | set(POSTGRES_MIGRATION_SERVICES)):
            return True
        if service_key == "silo" and managed_silo(
            (getattr(service, "service_options", None) or {}).get("silo")
        ):
            return True
    selected_optionals = {
        normalize_identifier(service).lower()
        for service in (request.optional_services or [])
    }
    return bool(
        selected_optionals
        & (
            {"postgres"}
            | set(POSTGRES_MIGRATION_SERVICES)
            | _POSTGRES_REQUIRED_OPTIONALS
        )
        or (
            "silo" in selected_optionals
            and managed_silo((request.optional_service_options or {}).get("silo"))
        )
    )


def _run_startup(request: UnifiedStartRequest, updater, api_state, logger):
    postgres_sensitive = _startup_requires_migration_admission(request)
    mutation_token = None
    with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
        namespace_blocked = infinidysk_namespace_migration_active()
        postgres_blocked = postgres_sensitive and infinidysk_postgres_migration_active()
        native_blocked = infinidysk_v2_jobs_active()
        if namespace_blocked or postgres_blocked or native_blocked:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Onboarding cannot change configuration while an InfiniDysk "
                    "namespace migration is active or awaiting recovery. InfiniDysk "
                    "and PostgreSQL onboarding is also frozen during its guarded "
                    "database migration. Native InfiniDysk migration or recovery "
                    "also owns its consumers until it is complete."
                ),
            )
        try:
            # Reserve startup atomically with preflight, then release the lock.
            # The reservation blocks competing migrations while onboarding can
            # safely wait for long installs, mounts, and health checks.
            mutation_token = reserve_infinidysk_external_mutation(
                "service onboarding startup"
            )
        except InfiniDyskMigrationAdmissionError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
    try:
        # Serialize complete onboarding flows against each other. The shared
        # configuration write lock is taken only while _materialize_onboarding_resources
        # re-reads and publishes the desired configuration, so ordinary config
        # API writes remain available during installs and service health checks.
        with ONBOARDING_CONFIGURATION_LOCK:
            return _run_startup_admitted(request, updater, api_state, logger)
    finally:
        release_infinidysk_external_mutation(mutation_token)


def _materialize_onboarding_resources(request: UnifiedStartRequest, logger):
    """Atomically publish desired instances against the latest live config."""
    from utils.arrangement_plan import project_configuration

    with CONFIGURATION_WRITE_LOCK:
        with open(CONFIG_MANAGER.default_config_path) as handle:
            defaults = json.load(handle)
        live_config = CONFIG_MANAGER.config
        payload = request.model_dump()
        entries = payload.get("core_services") or []
        entries = [entries] if isinstance(entries, dict) else entries
        for entry in entries:
            key, instance = _resolve_startup_service(entry["name"])
            if key:
                entry["name"] = key
                if instance and not entry.get("instance_name"):
                    entry["instance_name"] = instance
        payload["core_services"] = entries
        try:
            # project_configuration copies the live config, so this projection
            # cannot publish a stale snapshot over a concurrent API update.
            proposed, resources = project_configuration(payload, live_config, defaults)
        except ValueError as error:
            raise HTTPException(400, detail=str(error)) from None

        # Validate all cross-service contracts against this same live snapshot
        # before publishing any selected instance.
        for resource in resources:
            key, instance = resource["service_key"], resource.get("instance_key")
            candidate = (
                proposed[key]["instances"][instance] if instance else proposed[key]
            )
            if key == "kometa" and instance not in live_config.get(key, {}).get(
                "instances", {}
            ):
                if CONFIG_MANAGER.find_key_for_process(candidate["process_name"])[0]:
                    raise HTTPException(
                        409, detail="That process name is already configured."
                    )
            if key == "infinidysk":
                _validate_infinidysk_service_options(
                    live_config.get(key, {}), candidate, service_key=key
                )
            elif key == "postgres":
                _validate_postgres_service_options(live_config.get(key, {}), candidate)
            elif key == "whisparr":
                from utils.whisparr_profiles import plan_whisparr_profile
                from utils.whisparr_settings import (
                    WhisparrConfigurationError,
                    resolve_whisparr_version,
                )

                existing = (
                    live_config.get(key, {})
                    .get("instances", {})
                    .get(instance, candidate)
                )
                try:
                    candidate = plan_whisparr_profile(
                        existing, candidate, instance_name=instance
                    )
                    resolve_whisparr_version(candidate)
                except WhisparrConfigurationError as error:
                    raise HTTPException(400, detail=str(error)) from None
                proposed[key]["instances"][instance] = candidate

        publish_keys = list(
            dict.fromkeys(resource["service_key"] for resource in resources)
        )
        # Source-mode Riven credentials do not pass through legacy Zurg/rclone.
        for entry in entries:
            key = entry["name"]
            if key not in {"decypharr", "riven_backend"}:
                continue
            providers = entry.get("debrid_service") or []
            secrets = entry.get("debrid_key") or []
            providers = [providers] if isinstance(providers, str) else providers
            secrets = [secrets] if isinstance(secrets, str) else secrets
            for provider, secret in zip(providers, secrets):
                if provider and secret:
                    proposed[key].setdefault("api_keys", {})[
                        provider.strip().lower()
                    ] = secret
                    if key not in publish_keys:
                        publish_keys.append(key)

        previous = {
            key: copy.deepcopy(live_config[key]) if key in live_config else None
            for key in publish_keys
        }
        missing_keys = {key for key in publish_keys if key not in live_config}
        try:
            # One mapping update publishes the complete selected resource set.
            live_config.update({key: proposed[key] for key in publish_keys})
            CONFIG_MANAGER.save_config()
        except Exception:
            for key in publish_keys:
                if key in missing_keys:
                    live_config.pop(key, None)
                else:
                    live_config[key] = previous[key]
            raise
    logger.info("Prepared all selected service instances before startup.")


def _run_startup_admitted(request: UnifiedStartRequest, updater, api_state, logger):
    priority_services = []
    remaining_services = []
    for svc in (
        [request.core_services]
        if isinstance(request.core_services, CoreServiceConfig)
        else request.core_services
    ):
        ident = normalize_identifier(svc.name)
        if ident in ("plex", "jellyfin", "emby", "silo"):
            priority_services.append(svc)
        else:
            remaining_services.append(svc)
    core_services = remaining_services
    raw_optionals = request.optional_services or []
    optional_services = [normalize_identifier(svc).lower() for svc in raw_optionals]
    optional_service_options = request.optional_service_options or {}

    results = []
    errors = []

    # Work in-place on the “single source of truth”
    config = CONFIG_MANAGER.config
    with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
        if (
            infinidysk_postgres_migration_active()
            or infinidysk_namespace_migration_active()
        ) and (
            "infinidysk" in optional_services
            or any(
                _resolve_startup_service(service.name)[0] == "infinidysk"
                for service in priority_services + core_services
            )
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "InfiniDysk onboarding cannot change configuration while a "
                    "guarded database or namespace migration job is active."
                ),
            )
        for service in priority_services + core_services:
            service_key, instance_name = _resolve_startup_service(service.name)
            if service_key == "infinidysk":
                service_options = service.service_options or {}
                effective_options = dict(service_options.get(service_key, {}) or {})
                if instance_name:
                    effective_options.update(
                        service_options.get(instance_name, {}) or {}
                    )
                effective_options["enabled"] = True
                _validate_infinidysk_service_options(
                    config[service_key],
                    effective_options,
                    service_key=service_key,
                )
                _native_infinidysk_rclone_owner(
                    config[service_key], config.get("rclone", {}).get("instances", {})
                )
        if "infinidysk" in optional_services:
            effective_options = dict(
                optional_service_options.get("infinidysk", {}) or {}
            )
            effective_options["enabled"] = True
            _validate_infinidysk_service_options(
                config["infinidysk"],
                effective_options,
                service_key="infinidysk",
            )
    # Validate migration/database admission before publishing any desired state.
    # Materialize every selected instance before the first provider can start.
    _materialize_onboarding_resources(request, logger)
    used_ports: dict[int, str] = {}
    _seed_used_ports(config, used_ports, logger)

    # Load template for creating new instances if needed
    with open(CONFIG_MANAGER.default_config_path) as f:
        template_config = json.load(f)

    #
    # 1) Start any “priority” core services (Plex/Jellyfin)
    #
    for service in priority_services:
        try:
            ident = normalize_identifier(service.name)
            cfg = _enable_service_config(config[ident])
            cfg = apply_service_options(
                cfg,
                service.service_options.get(ident, {}),
                logger,
                service_key=ident,
            )
            ensure_arr_postgres_dependency_running(
                ident, cfg, updater, api_state, logger
            )
            proc_name = cfg["process_name"]
            is_running = api_state.get_status(proc_name) == "running"
            _reserve_config_port(
                ident,
                cfg,
                "port",
                used_ports,
                logger,
                allow_in_use_for_owner=is_running,
            )
            if ident == "silo":
                for field in ("jellyfin_port", "audiobookshelf_port"):
                    _reserve_config_port(
                        ident,
                        cfg,
                        field,
                        used_ports,
                        logger,
                        label=field,
                        allow_in_use_for_owner=is_running,
                    )
            logger.info(f"Starting core service setup: {proc_name}")
            auto_up = cfg.get("auto_update", False)
            if not wait_for_process_running(api_state, proc_name):
                p, err = updater.auto_update(proc_name, enable_update=auto_up)
                if not p or not wait_for_process_running(api_state, proc_name):
                    raise HTTPException(
                        500, detail=f"{proc_name} failed to start. {err or ''}"
                    )
            results.append({"service": service.name, "status": "started"})
        except Exception as e:
            errors.append({"service": service.name, "error": str(e)})
    #
    # 2) Pre-start “must-have” services (e.g. Postgres)
    #
    selected_postgres_optionals = set(optional_services) & _POSTGRES_REQUIRED_OPTIONALS
    if selected_postgres_optionals:
        # Priority services may have enabled and started PostgreSQL after the
        # initial port snapshot. Preserve ownership of its existing listener.
        _seed_used_ports(config, used_ports, logger)
        pg = _enable_service_config(config["postgres"])
        managed_databases = {
            "mediastorm": "mediastorm",
            "traefik_proxy_admin": "traefik_proxy_admin",
            "authelia": "authelia",
        }
        for service_key in sorted(selected_postgres_optionals):
            database_name = managed_databases.get(service_key)
            if database_name:
                ensure_managed_postgres_database(database_name)
        pg_name = pg["process_name"]
        is_running = api_state.get_status(pg_name) == "running"
        _reserve_config_port(
            "postgres",
            pg,
            "port",
            used_ports,
            logger,
            allow_in_use_for_owner=is_running,
        )
        logger.info(f"Ensuring '{pg_name}' is running for optional service(s)...")
        if not wait_for_process_running(api_state, pg_name):
            proc, err = updater.auto_update(pg_name, enable_update=False)
            if not proc or not wait_for_process_running(api_state, pg_name):
                raise HTTPException(
                    500,
                    detail=(
                        f"{pg_name} failed to start for optional service setup. "
                        f"{err or ''}"
                    ).strip(),
                )

        success, error = initialize_postgres_databases(
            pg.get("host", "127.0.0.1"),
            pg.get("port", 5432),
            pg.get("user", "DUMB"),
            pg.get("password", "postgres"),
            pg.get("databases", []),
        )
        if not success:
            raise HTTPException(
                500,
                detail=(
                    "Failed to initialize PostgreSQL databases for optional "
                    f"service setup. {error or ''}"
                ).strip(),
            )

    #
    # 3) Start any “optional pre-core” services (those NOT in OPTIONAL_POST_CORE)
    #
    for opt in optional_services:
        if opt in config and opt not in OPTIONAL_POST_CORE:
            opt_cfg = config[opt]

            # Merge all service_options across services (priority + normal)
            merged_options = {}
            for svc in priority_services + core_services:
                if svc.service_options and opt in svc.service_options:
                    merged_options.update(svc.service_options[opt])
            if opt in optional_service_options:
                merged_options.update(optional_service_options[opt])
            _start_optional_service(
                opt_key=opt,
                opt_cfg=opt_cfg,
                merged_options=merged_options,
                used_ports=used_ports,
                updater=updater,
                api_state=api_state,
                logger=logger,
                template_config=template_config,
            )

    #
    # 3.1) Start any “optional post-core” services when no cores are selected
    #
    if not core_services:
        for opt in optional_services:
            if opt in config and opt in OPTIONAL_POST_CORE:
                opt_cfg = config[opt]
                merged_options = {}
                if opt in optional_service_options:
                    merged_options.update(optional_service_options[opt])
                _start_optional_service(
                    opt_key=opt,
                    opt_cfg=opt_cfg,
                    merged_options=merged_options,
                    used_ports=used_ports,
                    updater=updater,
                    api_state=api_state,
                    logger=logger,
                    template_config=template_config,
                )
    #
    # 4) Now start each core service in turn, handling dependencies as needed
    #
    for core_service in core_services:
        try:
            # Resolve config_key
            supplied = core_service.name
            config_key, instance_name = _resolve_startup_service(supplied)
            if config_key is None:
                raise HTTPException(404, f"Process '{supplied}' not found")

            process_name = core_service.name
            debrid_services = (
                [core_service.debrid_service]
                if isinstance(core_service.debrid_service, str)
                else core_service.debrid_service or []
            )
            debrid_keys = (
                [core_service.debrid_key]
                if isinstance(core_service.debrid_key, str)
                else core_service.debrid_key or []
            )

            # Pad keys list if shorter
            if len(debrid_keys) < len(debrid_services):
                debrid_keys.extend([None] * (len(debrid_services) - len(debrid_keys)))

            logger.info(f"Starting core service setup: {process_name}")
            logger.debug(f"→ config_key='{config_key}', instance='{instance_name}'")

            # Validate core service
            if config_key not in CORE_SERVICE_DEPENDENCIES:
                raise HTTPException(400, detail=f"{process_name} is not a core service")
            # ---- Determine effective options for this core service BEFORE deps ----
            # don't mutate config here; just compute the effective value by peeking
            # at the request's service_options and falling back to current config.
            effective_opts = {}

            so = core_service.service_options or {}

            # Accept options under the service key (e.g., "decypharr": {...})
            if isinstance(so.get(config_key), dict):
                effective_opts.update(so[config_key])

            # Also accept options under the instance name key if one was resolved
            # (applies when you start specific instances of core services)
            if instance_name and isinstance(so.get(instance_name), dict):
                # instance-specific options should override service-level ones
                effective_opts.update(so[instance_name])

            # Fall back to persisted config if the flag isn't in service_options
            branch_name = (
                effective_opts.get(
                    "branch",
                    (config.get(config_key, {}) or {}).get("branch"),
                )
                or ""
            )
            mount_type = (
                effective_opts.get(
                    "mount_type",
                    (config.get(config_key, {}) or {}).get("mount_type"),
                )
                or ""
            )
            mount_type = str(mount_type).strip().lower()
            if not mount_type:
                mount_type = "rclone"

            effective_config = copy.deepcopy(config.get(config_key, {}) or {})
            effective_config.update(effective_opts)
            if config_key == "decypharr":
                effective_config["branch"] = branch_name
                effective_config["mount_type"] = mount_type

            dependencies = _effective_core_dependencies(config_key, effective_config)

            if config_key in {"decypharr", "riven_backend"}:
                # Persist provider API keys from onboarding/runtime requests so both
                # Decypharr config patching and external_rclone reconciliation can
                # build the correct provider set before startup.
                with CONFIGURATION_WRITE_LOCK:
                    service_config = CONFIG_MANAGER.config[config_key]
                    api_keys_map = service_config.setdefault("api_keys", {})
                    api_keys_updated = False
                    for svc_name, svc_key in zip(debrid_services, debrid_keys):
                        if not svc_name or not svc_key:
                            continue
                        svc_name_lc = svc_name.strip().lower()
                        if api_keys_map.get(svc_name_lc) != svc_key:
                            api_keys_map[svc_name_lc] = svc_key
                            api_keys_updated = True
                            logger.debug("Set provider credential for %s", config_key)
                    if api_keys_updated:
                        CONFIG_MANAGER.save_config()

            # Decypharr must start before any DUMB-managed rclone that points at its
            # WebDAV endpoint. Treat external_rclone as a post-core start instead of a
            # hard pre-core dependency to avoid a startup deadlock.
            if config_key == "decypharr" and mount_type in (
                "rclone",
                "dfs",
                "none",
                "",
                "external_rclone",
            ):
                if mount_type == "external_rclone":
                    logger.debug(
                        "Decypharr external_rclone uses a DUMB-managed rclone instance; delaying rclone startup until after Decypharr is running."
                    )
                else:
                    logger.debug(
                        "Decypharr does not require DUMB rclone; removing 'rclone' from dependencies."
                    )
                dependencies = [d for d in dependencies if d != "rclone"]
                if mount_type in ("rclone", "dfs", "none", ""):
                    for svc_name, svc_key in zip(debrid_services, debrid_keys):
                        if svc_name and svc_key:
                            logger.debug("Confirmed Decypharr provider credential.")

            logger.debug(f"Dependencies for '{config_key}': {dependencies}")
            post_core_rclone = config_key == "infinidysk" or (
                config_key == "decypharr" and mount_type == "external_rclone"
            )
            post_core_rclone_processes = []

            #
            # 4.1) Handle zurg/rclone dependencies for this core service (multi-instance support)
            #
            num_instances = max(len(debrid_services), 1)
            native_infinidysk = (
                config_key == "infinidysk"
                and str(effective_config.get("runtime_generation", "1")) == "2"
            )
            if config_key == "decypharr" or native_infinidysk:
                num_instances = 1
            for i in range(num_instances):
                for dep in dependencies:
                    if dep in ("zurg", "rclone"):
                        service_type = (
                            debrid_services[i]
                            if i < len(debrid_services)
                            else "realdebrid"
                        ).lower()
                        service_key = debrid_keys[i] if i < len(debrid_keys) else None

                        display = CORE_SERVICE_NAMES.get(
                            config_key, config_key.replace("_", " ").title()
                        )
                        if (
                            config_key == "infinidysk"
                            and "nzbdav"
                            in str(effective_config.get("process_name") or "").lower()
                        ):
                            display = "NzbDAV"
                        if config_key == "decypharr" and dep != "rclone":
                            display += f" ({service_type.title()})"
                        clean_display = (
                            display.lower()
                            .replace("(", "")
                            .replace(")", "")
                            .replace(" ", "_")
                        )
                        instance_key = display.strip()

                        instances = config[dep]["instances"]
                        if native_infinidysk and dep == "rclone":
                            instance_key = _native_infinidysk_rclone_owner(
                                effective_config, instances
                            )

                        # Check if instance already exists
                        inst = instance_key if instance_key in instances else None

                        if inst:
                            inst_cfg = _enable_service_config(instances[inst])
                            if not native_infinidysk:
                                inst_cfg = apply_service_options(
                                    inst_cfg,
                                    core_service.service_options.get(inst, {}),
                                    logger,
                                    service_key=dep,
                                )
                            if (
                                dep == "zurg"
                                and service_type == "realdebrid"
                                and service_key
                            ):
                                with CONFIGURATION_WRITE_LOCK:
                                    live_instance = find_service_config(
                                        CONFIG_MANAGER.config,
                                        inst_cfg.get("process_name"),
                                    )
                                    if live_instance is not None:
                                        inst_cfg = live_instance
                                    inst_cfg["api_key"] = service_key
                                    CONFIG_MANAGER.save_config()
                        else:
                            # no instance exists → clone from template, enable and override
                            base = template_config[dep]["instances"]["RealDebrid"]
                            new_cfg = copy.deepcopy(base)

                            # clean up any disabled “RealDebrid” placeholder
                            with CONFIGURATION_WRITE_LOCK:
                                instances = CONFIG_MANAGER.config[dep]["instances"]
                                placeholder = instances.get("RealDebrid")
                                if isinstance(
                                    placeholder, dict
                                ) and not placeholder.get("enabled"):
                                    del instances["RealDebrid"]
                                    CONFIG_MANAGER.save_config()

                            if dep == "zurg":
                                # allocate a free port
                                local_used_ports = {
                                    c["port"] for c in instances.values() if "port" in c
                                }
                                port = 9090
                                while port in local_used_ports or port in used_ports:
                                    port += 1
                                new_cfg.update(
                                    {
                                        "enabled": True,
                                        "core_service": config_key,
                                        "process_name": f"Zurg w/ {display}",
                                        "config_dir": f"/zurg/RD/{display}",
                                        "config_file": f"/zurg/RD/{display}/config.yml",
                                        "command": f"/zurg/RD/{display}/zurg",
                                    }
                                )
                                reserved = _reserve_port(
                                    used_ports=used_ports,
                                    desired=port,
                                    service_key="zurg",
                                    owner=f"zurg:{instance_key}",
                                    logger=logger,
                                    label="port",
                                )
                                if reserved is not None:
                                    new_cfg["port"] = reserved
                                if service_type == "realdebrid" and service_key:
                                    new_cfg["api_key"] = service_key

                            else:  # rclone
                                rclone_cfg = {
                                    "enabled": True,
                                    "core_service": config_key,
                                    "process_name": f"Rclone w/ {display}",
                                    "key_type": (
                                        "decypharr"
                                        if config_key == "decypharr"
                                        else (
                                            "infinidysk"
                                            if config_key == "infinidysk"
                                            else service_type
                                        )
                                    ),
                                    "mount_name": (
                                        "decypharr"
                                        if config_key == "decypharr"
                                        else clean_display
                                    ),
                                    "log_file": (
                                        "/log/rclone_w_decypharr.log"
                                        if config_key == "decypharr"
                                        else f"/log/rclone_w_{clean_display}.log"
                                    ),
                                }
                                if config_key == "infinidysk":
                                    rclone_cfg.update(
                                        {
                                            "zurg_enabled": False,
                                            "decypharr_enabled": False,
                                            "zurg_config_file": "",
                                        }
                                    )
                                if "zurg" in dependencies:
                                    rclone_cfg.update(
                                        {
                                            "zurg_enabled": True,
                                            "decypharr_enabled": False,
                                            "zurg_config_file": f"/zurg/RD/{display}/config.yml",
                                        }
                                    )
                                elif config_key == "decypharr":
                                    rclone_cfg.update(
                                        {
                                            "zurg_enabled": False,
                                            "decypharr_enabled": True,
                                            "zurg_config_file": "",
                                            "mount_dir": "/mnt/debrid",
                                            "api_key": "",
                                        }
                                    )
                                new_cfg.update(rclone_cfg)

                            with CONFIGURATION_WRITE_LOCK:
                                instances = CONFIG_MANAGER.config[dep]["instances"]
                                existing_instance = instances.get(instance_key)
                                if isinstance(existing_instance, dict):
                                    new_cfg = existing_instance
                                else:
                                    if config_key == "decypharr":
                                        for other_name, other_cfg in instances.items():
                                            if (
                                                other_name != instance_key
                                                and isinstance(other_cfg, dict)
                                                and other_cfg.get("decypharr_enabled")
                                            ):
                                                other_cfg["enabled"] = False
                                    instances[instance_key] = new_cfg
                                    CONFIG_MANAGER.save_config()
                            apply_service_options(
                                new_cfg,
                                core_service.service_options.get(dep, {}),
                                logger,
                                service_key=dep,
                            )

                        # start/update this instance
                        proc = config[dep]["instances"][instance_key]["process_name"]
                        ok = config[dep]["instances"][instance_key].get(
                            "auto_update", False
                        )
                        if post_core_rclone and dep == "rclone":
                            post_core_rclone_processes.append((proc, ok))
                        else:
                            proc_obj, err = updater.auto_update(proc, enable_update=ok)
                            if proc_obj and wait_for_process_running(api_state, proc):
                                logger.info(f"{proc} is running.")
                            else:
                                raise HTTPException(
                                    500,
                                    detail=f"{proc} failed to start. {err or ''}",
                                )
                    else:
                        # start any other dependencies that are not zurg/rclone
                        dep_cfg = config.get(dep, {})
                        dep_cfg = _enable_service_config(dep_cfg)
                        dep_cfg = apply_service_options(
                            dep_cfg,
                            core_service.service_options.get(dep, {}),
                            logger,
                            service_key=dep,
                        )
                        dep_proc = dep_cfg.get("process_name")
                        if not dep_proc:
                            raise HTTPException(
                                500, detail=f"Process name not defined for {dep}."
                            )
                        if not wait_for_process_running(api_state, dep_proc):
                            updater.auto_update(
                                dep_proc,
                                enable_update=dep_cfg.get("auto_update", False),
                            )
                            if not wait_for_process_running(api_state, dep_proc):
                                raise HTTPException(
                                    500,
                                    detail=f"{dep_proc} failed to start. Please check the logs.",
                                )

            logger.debug(f"All dependencies for '{config_key}' are running.")
            #
            # 4.2) Finally, start the core service itself
            #
            core_cfg = config[config_key]
            is_instance_core = isinstance(core_cfg, dict) and "instances" in core_cfg
            if not is_instance_core and config_key != "infinidysk":
                core_cfg = _enable_service_config(core_cfg)

            if isinstance(core_cfg, dict) and "instances" in core_cfg:
                with CONFIGURATION_WRITE_LOCK:
                    core_cfg = CONFIG_MANAGER.config[config_key]
                    instances = core_cfg.setdefault("instances", {})

                # Prefer explicit request value
                requested_inst = (
                    getattr(core_service, "instance_name", None) or instance_name
                )
                service_display = CORE_SERVICE_NAMES.get(
                    config_key, config_key.replace("_", " ").title()
                ).strip()

                tmpl_instances = template_config.get(config_key, {}).get(
                    "instances", {}
                )

                logger.debug(
                    f"[{config_key}] requested_inst resolved to: {requested_inst!r}"
                )

                targets = []

                if requested_inst:
                    # Normalize and always purge template placeholders (even if enabled)
                    display_name, _ = normalize_instance_name(requested_inst)
                    _purge_template_placeholders(instances, tmpl_instances, keep=None)

                    if display_name in instances:
                        targets = [display_name]
                    else:
                        if not tmpl_instances:
                            raise HTTPException(
                                500,
                                detail=f"No template instances defined for core service '{config_key}'.",
                            )
                        inst_name, new_cfg = _clone_from_template(
                            tmpl_instances,
                            display_name,
                            service_key=config_key,
                            service_display_name=service_display,
                        )
                        if inst_name in instances:
                            n = 2
                            base = inst_name
                            while f"{base} {n}" in instances:
                                n += 1
                            inst_name = f"{base} {n}"
                            new_cfg["process_name"] = f"{service_display} {inst_name}"

                        with CONFIGURATION_WRITE_LOCK:
                            live_core = CONFIG_MANAGER.config[config_key]
                            instances = live_core.setdefault("instances", {})
                            if inst_name not in instances:
                                instances[inst_name] = new_cfg
                                CONFIG_MANAGER.save_config()
                        targets = [inst_name]
                else:
                    # No explicit target:
                    # 1) Ignore template placeholders when auto-selecting
                    template_names = set(tmpl_instances.keys())
                    enabled_non_templates = [
                        k
                        for k, v in instances.items()
                        if isinstance(v, dict)
                        and v.get("enabled")
                        and k not in template_names
                    ]

                    if enabled_non_templates:
                        targets = enabled_non_templates
                    else:
                        # If only templates exist and are disabled → create one real instance
                        only_templates_exist = instances and all(
                            k in template_names for k in instances.keys()
                        )
                        if not instances or only_templates_exist:
                            if not tmpl_instances:
                                raise HTTPException(
                                    500,
                                    detail=f"No template instances defined for core service '{config_key}'.",
                                )
                            inst_name, new_cfg = _clone_from_template(
                                tmpl_instances,
                                None,
                                service_key=config_key,
                                service_display_name=service_display,
                            )
                            if inst_name in instances:
                                n = 2
                                base = inst_name
                                while f"{base} {n}" in instances:
                                    n += 1
                                final_name = f"{base} {n}"
                                new_cfg["process_name"] = (
                                    f"{service_display} {final_name}"
                                )
                                inst_name = final_name
                            # Wipe templates to avoid confusion
                            _purge_template_placeholders(
                                instances, tmpl_instances, keep=None
                            )
                            with CONFIGURATION_WRITE_LOCK:
                                live_core = CONFIG_MANAGER.config[config_key]
                                instances = live_core.setdefault("instances", {})
                                if inst_name not in instances:
                                    instances[inst_name] = new_cfg
                                    CONFIG_MANAGER.save_config()
                            targets = [inst_name]
                        else:
                            # There are instances but none enabled (or all are templates) — do nothing silently.
                            logger.info(
                                f"[{config_key}] No explicit instance requested and no non-template enabled instances; skipping."
                            )
                            targets = []

                # Start targets
                for inst_name in targets:
                    inst_cfg = instances.get(inst_name)
                    if not isinstance(inst_cfg, dict):
                        raise HTTPException(
                            500,
                            detail=f"Invalid instance config for '{config_key}:{inst_name}'",
                        )

                    inst_cfg = _enable_service_config(inst_cfg)

                    inst_opts = {}
                    if core_service.service_options:
                        if inst_name in core_service.service_options:
                            inst_opts.update(
                                core_service.service_options.get(inst_name, {})
                            )
                        if config_key in core_service.service_options:
                            for k, v in core_service.service_options[
                                config_key
                            ].items():
                                inst_opts.setdefault(k, v)

                    inst_cfg = apply_service_options(
                        inst_cfg, inst_opts, logger, service_key=config_key
                    )
                    ensure_arr_postgres_dependency_running(
                        config_key, inst_cfg, updater, api_state, logger
                    )

                    proc_name = inst_cfg.get("process_name")
                    if not proc_name:
                        raise HTTPException(
                            500,
                            detail=f"Process name not defined for '{config_key}:{inst_name}'",
                        )
                    is_running = api_state.get_status(proc_name) == "running"
                    if not is_running:
                        _ensure_unique_instance_port(
                            service_key=config_key,
                            inst_name=inst_name,
                            inst_cfg=inst_cfg,
                            instances=instances,
                            template_config=template_config,
                            logger=logger,
                        )
                    _reserve_config_port(
                        config_key,
                        inst_cfg,
                        "port",
                        used_ports,
                        logger,
                        owner_suffix=inst_name,
                        label=f"{inst_name} port",
                        allow_in_use_for_owner=is_running,
                    )

                    auto_up = inst_cfg.get("auto_update", False)
                    if not wait_for_process_running(api_state, proc_name):
                        p, err = updater.auto_update(proc_name, enable_update=auto_up)
                        if not p or not wait_for_process_running(api_state, proc_name):
                            raise HTTPException(
                                500, detail=f"{proc_name} failed to start. {err or ''}"
                            )

            else:
                # singleton case
                service_options = dict(
                    core_service.service_options.get(config_key, {}) or {}
                )
                if config_key == "infinidysk":
                    service_options["enabled"] = True
                apply_service_options(
                    core_cfg,
                    service_options,
                    logger,
                    service_key=config_key,
                )
                ensure_arr_postgres_dependency_running(
                    config_key, core_cfg, updater, api_state, logger
                )
                proc_name = core_cfg["process_name"]
                is_running = api_state.get_status(proc_name) == "running"
                _reserve_config_port(
                    config_key,
                    core_cfg,
                    "port",
                    used_ports,
                    logger,
                    allow_in_use_for_owner=is_running,
                )
                if config_key == "silo":
                    for field in ("jellyfin_port", "audiobookshelf_port"):
                        _reserve_config_port(
                            config_key,
                            core_cfg,
                            field,
                            used_ports,
                            logger,
                            label=field,
                            allow_in_use_for_owner=is_running,
                        )
                if config_key == "infinidysk":
                    _reserve_infinidysk_ports(used_ports, logger, is_running)
                auto_up = core_cfg.get("auto_update", False)
                if not wait_for_process_running(api_state, proc_name):
                    p, err = updater.auto_update(proc_name, enable_update=auto_up)
                    if not p or not wait_for_process_running(api_state, proc_name):
                        raise HTTPException(
                            500, detail=f"{proc_name} failed to start. {err or ''}"
                        )

            if config_key == "decypharr" and mount_type == "external_rclone":
                instances = config.get("rclone", {}).get("instances", {}) or {}
                post_core_rclone_processes.extend(
                    (
                        inst_cfg.get("process_name"),
                        inst_cfg.get("auto_update", False),
                    )
                    for inst_cfg in instances.values()
                    if isinstance(inst_cfg, dict)
                    and inst_cfg.get("decypharr_enabled")
                    and inst_cfg.get("process_name")
                )

            if post_core_rclone_processes:
                seen = set()
                post_core_rclone_processes = [
                    item
                    for item in post_core_rclone_processes
                    if item[0] and not (item[0] in seen or seen.add(item[0]))
                ]
                for proc_name, ok in post_core_rclone_processes:
                    if wait_for_process_running(api_state, proc_name):
                        continue
                    p, err = updater.auto_update(proc_name, enable_update=ok)
                    if not p or not wait_for_process_running(api_state, proc_name):
                        raise HTTPException(
                            500,
                            detail=f"{proc_name} failed to start. {err or ''}",
                        )
            #
            # 4.3) Start any “optional post-core” services
            #
            for opt in optional_services:
                if opt in config and opt in OPTIONAL_POST_CORE:
                    oc = config[opt]
                    merged_options = {}
                    if (
                        opt != "chaptarr"
                        and core_service.service_options
                        and opt in core_service.service_options
                    ):
                        merged_options.update(core_service.service_options[opt])
                    if opt in optional_service_options:
                        merged_options.update(optional_service_options[opt])
                    _start_optional_service(
                        opt_key=opt,
                        opt_cfg=oc,
                        merged_options=merged_options,
                        used_ports=used_ports,
                        updater=updater,
                        api_state=api_state,
                        logger=logger,
                        template_config=template_config,
                    )

            results.append({"service": core_service.name, "status": "started"})

        except HTTPException as e:
            errors.append({"service": core_service.name, "error": e.detail})

    integration_outcomes = []
    # Provider-first setup must reconcile against the complete, started Arr set.
    for provider in ("decypharr", "infinidysk"):
        if not config.get(provider, {}).get("enabled"):
            continue
        try:
            if provider == "decypharr":
                from utils.decypharr_settings import patch_decypharr_config

                patch_decypharr_config(result_collector=integration_outcomes)
            else:
                from utils.nzbdav_settings import patch_nzbdav_config

                patch_nzbdav_config(result_collector=integration_outcomes)
        except Exception:
            logger.warning(
                "Provider integration reconciliation is incomplete for %s.", provider
            )

    try:
        from utils.altmount_settings import patch_altmount_arr_integration

        if config.get("altmount", {}).get("enabled"):
            success, error = patch_altmount_arr_integration(
                result_collector=integration_outcomes
            )
            if not success and error:
                logger.warning("AltMount Arr automation did not complete: %s", error)
    except Exception as e:
        logger.warning("Failed to run AltMount Arr automation: %s", e)

    try:
        from utils.cleanuparr_settings import (
            any_arr_uses_cleanuparr,
            patch_cleanuparr_config,
        )

        if any_arr_uses_cleanuparr():
            cleanuparr_cfg = config.get("cleanuparr", {})
            instances = cleanuparr_cfg.get("instances", {}) or {}
            if instances and not any(
                isinstance(instance, dict) and instance.get("enabled")
                for instance in instances.values()
            ):
                # An explicit Arr opt-in selects the fresh helper template.
                first = next(iter(instances.values()))
                if isinstance(first, dict):
                    _enable_service_config(first)
            _start_optional_service(
                opt_key="cleanuparr",
                opt_cfg=cleanuparr_cfg,
                merged_options=optional_service_options.get("cleanuparr", {}),
                used_ports=used_ports,
                updater=updater,
                api_state=api_state,
                logger=logger,
                template_config=template_config,
            )
            ok, _ = patch_cleanuparr_config(result_collector=integration_outcomes)
            if not ok:
                logger.warning(
                    "Cleanuparr automatic setup remains incomplete; use the setup checklist."
                )
    except Exception:
        logger.warning(
            "Cleanuparr automatic setup is pending; existing settings are preserved."
        )

    try:
        from utils.neutarr_settings import any_arr_uses_neutarr, patch_neutarr_config

        if any_arr_uses_neutarr():
            neutarr_cfg = config.get("neutarr", {})
            if isinstance(neutarr_cfg, dict):
                instances = neutarr_cfg.get("instances", {}) or {}
                enabled_any = any(
                    isinstance(inst, dict) and inst.get("enabled")
                    for inst in instances.values()
                )
                if instances and not enabled_any:
                    first = next(iter(instances.values()))
                    if isinstance(first, dict):
                        _enable_service_config(first)

                merged_options = optional_service_options.get("neutarr", {})
                _start_optional_service(
                    opt_key="neutarr",
                    opt_cfg=neutarr_cfg,
                    merged_options=merged_options,
                    used_ports=used_ports,
                    updater=updater,
                    api_state=api_state,
                    logger=logger,
                    template_config=template_config,
                )

                ok, err = patch_neutarr_config()
                if not ok and err:
                    logger.warning("NeutArr config sync failed: %s", err)
    except Exception as exc:
        logger.warning("NeutArr auto-config skipped: %s", exc)

    try:
        from utils.profilarr_settings import (
            any_arr_uses_profilarr,
            patch_profilarr_config,
        )

        if any_arr_uses_profilarr():
            ok, err = patch_profilarr_config()
            if not ok and err:
                logger.warning("Profilarr config sync failed: %s", err)
            for attempt in range(2):
                time.sleep(10)
                ok, err = patch_profilarr_config()
                if ok:
                    break
                if err:
                    logger.warning(
                        "Profilarr config retry %s failed: %s", attempt + 1, err
                    )
    except Exception as exc:
        logger.warning("Profilarr auto-config skipped: %s", exc)

    # Final persist & reload to ensure in-memory matches on-disk
    with CONFIGURATION_WRITE_LOCK:
        CONFIG_MANAGER.save_config()
        CONFIG_MANAGER.reload()

    if errors:
        logger.error("Core service startup completed with errors: %s", errors)
        raise HTTPException(
            status_code=500,
            detail={
                "message": "One or more services failed to start during onboarding.",
                "results": results,
                "errors": errors,
            },
        )

    logger.info("Core services started successfully.")
    from dataclasses import asdict

    return {
        "results": results,
        "errors": errors,
        "integration_results": [asdict(item) for item in integration_outcomes],
    }


@process_router.get("/core-services")
async def get_core_services(
    logger=Depends(get_logger), current_user: str = Depends(get_optional_current_user)
):
    template_path = CONFIG_MANAGER.default_config_path
    if not os.path.isfile(template_path):
        logger.error("DUMB template config file is unavailable")
        raise HTTPException(status_code=500, detail="Template config file not found")
    with open(template_path) as f:
        default_conf = json.load(f)

    core_services = []
    for key, display_name in CORE_SERVICE_NAMES.items():
        if key not in ONBOARDING_CORE_SERVICE_KEYS:
            continue
        if key in ONBOARDING_HIDDEN_CORE_SERVICES:
            continue
        desc = CORE_SERVICE_DESCRIPTIONS.get(key, "No description available")
        providers = CORE_SERVICE_DEBRID_PROVIDERS.get(key, [])
        if providers:
            desc += "\n\nSupported debrid providers: " + ", ".join(providers)

        svc_opts: Dict[str, Dict[str, Any]] = {}
        instance_options: Dict[str, Dict[str, Any]] = {}

        core_block = default_conf.get(key, {}) or {}
        inst_tmpls = (
            core_block.get("instances") if isinstance(core_block, dict) else None
        )
        supports_instances = isinstance(inst_tmpls, dict) and len(inst_tmpls) > 0

        if supports_instances:
            # Use the first instance as the representative defaults for the core service block
            first_inst_name, first_inst_cfg = next(iter(inst_tmpls.items()))
            svc_opts[key] = _basic_service_fields(key, first_inst_cfg)
            # Also surface per-instance defaults so UI can present a selector
            for iname, icfg in inst_tmpls.items():
                instance_options[iname] = _basic_service_fields(key, icfg)
        else:
            # Singleton template
            svc_opts[key] = _basic_service_fields(key, core_block)

        # Dependencies (keep your current behavior)
        dependencies = _onboarding_core_dependencies(key, core_block)
        for dep in dependencies:
            if dep in ("zurg", "rclone"):
                instances = default_conf.get(dep, {}).get("instances", {})
                inst_cfg = next(
                    (cfg for cfg in instances.values() if has_core_service(cfg, key)),
                    None,
                ) or next(iter(instances.values()), None)
                if inst_cfg:
                    svc_opts[dep] = _basic_service_fields(dep, inst_cfg)
            else:
                dep_block = default_conf.get(dep, {})
                svc_opts[dep] = _basic_service_fields(dep, dep_block)

        # Field descriptions
        svc_opt_desc: Dict[str, Dict[str, str]] = {}
        for svc_key, opts in svc_opts.items():
            option_descriptions = {
                **SERVICE_OPTION_DESCRIPTIONS,
                **(SILO_OPTION_DESCRIPTIONS if svc_key == "silo" else {}),
            }
            svc_opt_desc[svc_key] = {
                field: option_descriptions[field] for field in opts.keys()
            }
            if svc_key == "cli_debrid" and "mount_backend" in opts:
                svc_opt_desc[svc_key][
                    "mount_backend"
                ] = "Auto preserves Clyde's existing native mount settings. Fresh supported Clyde sources use the built-in mount; Zurg uses DUMB's historical Zurg/rclone arrangement, and external uses your existing mount. Configure matching paths in Clyde before starting collection."
        # Instance option descriptions mirror BASIC_FIELDS
        instance_opt_desc: Dict[str, Dict[str, str]] = {}
        if supports_instances:
            for iname, opts in instance_options.items():
                instance_opt_desc[iname] = {
                    field: SERVICE_OPTION_DESCRIPTIONS[field] for field in opts.keys()
                }

        core_services.append(
            {
                **service_metadata(key),
                "name": display_name,
                "key": key,
                "dependencies": dependencies,
                "description": desc,
                "debrid_providers": providers,
                "debrid_provider_optional": key == "cli_debrid",
                "service_options": svc_opts,
                "service_option_descriptions": svc_opt_desc,
                "service_option_choices": {
                    svc_key: _service_option_choices(
                        svc_key, default_conf.get(svc_key, {})
                    )
                    for svc_key in svc_opts
                },
                "supports_instances": supports_instances,
                "instance_options": instance_options,  # only populated if supports_instances
                "instance_option_descriptions": instance_opt_desc,  # only populated if supports_instances
            }
        )

    return {"core_services": core_services}


def _read_secret_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _resolve_cloudflared_tunnel_token() -> str:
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


@process_router.get("/optional-services")
async def get_optional_services(
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
    core_service: Optional[str] = Query(
        None, description="Key of chosen core service (to hide its dependencies)"
    ),
    optional_services: List[str] = Query(
        [],
        description="Already‑selected optional service keys (so we can drop postgres)",
    ),
):
    logger.debug(
        f"Fetching optional services for core_service={core_service!r} "
        f"with already-selected={optional_services}"
    )

    core_deps = (
        set(
            _effective_core_dependencies(
                core_service, CONFIG_MANAGER.config.get(core_service, {}) or {}
            )
        )
        if core_service
        else set()
    )
    picked = set(optional_services)

    template_path = CONFIG_MANAGER.default_config_path
    if not os.path.isfile(template_path):
        logger.error("DUMB template config file is unavailable")
        raise HTTPException(status_code=500, detail="Template config file not found")
    with open(template_path) as f:
        default_conf = json.load(f)

    results = []
    for (
        key,
        display_name,
    ) in OPTIONAL_SERVICES.items():
        if key in core_deps:
            continue
        if key == "postgres" and picked & {
            "zilean",
            "pgadmin",
            "traefik_proxy_admin",
            "authelia",
        }:
            continue
        raw = default_conf.get(key, {})
        svc_opts = {}
        instance_options: Dict[str, Dict[str, Any]] = {}
        supports_instances = False
        if isinstance(raw, dict) and isinstance(raw.get("instances"), dict):
            tmpl_instances = raw.get("instances") or {}
            supports_instances = bool(tmpl_instances)
            if supports_instances:
                first_inst = next(iter(tmpl_instances.values()), {})
                if isinstance(first_inst, dict):
                    svc_opts = _basic_service_fields(key, first_inst)
                for iname, icfg in tmpl_instances.items():
                    if isinstance(icfg, dict):
                        instance_options[iname] = _basic_service_fields(key, icfg)
        if not svc_opts and isinstance(raw, dict):
            svc_opts = _basic_service_fields(key, raw)
        if key == "cloudflared" and not str(svc_opts.get("tunnel_token") or "").strip():
            resolved_token = _resolve_cloudflared_tunnel_token()
            if resolved_token:
                svc_opts["tunnel_token"] = resolved_token

        option_descriptions = dict(SERVICE_OPTION_DESCRIPTIONS)
        if key == "sabnzbd":
            option_descriptions.update(
                config_dir="Persistent local SABnzbd settings, queue and history directory. Default download folders also live here; configure storage manually in SABnzbd.",
                branch_enabled="Install an official SABnzbd branch; updates require manual installation.",
                branch="Official SABnzbd source branch, normally master.",
                commit_sha="Pin an official SABnzbd full source commit; overrides branch and release selection.",
            )
        if key == "chaptarr":
            option_descriptions.update(
                core_service="Choose one managed download service. Leave blank to keep Chaptarr manual, even when other services are enabled.",
                audiobook_category="Separate category for audiobooks. Use letters, numbers, hyphens or underscores.",
                ebook_category="Distinct download category for ebooks.",
                audiobook_root="Optional existing audiobook directory. Use the same path for both formats for a mixed library.",
                ebook_root="Optional existing ebook directory. Leave both roots blank with a core selected to create a shared book directory.",
                use_audiobookshelf="Offer a verified connection to matching Audiobookshelf book folders during setup.",
                use_prowlarr="Allow selecting Chaptarr in an exact Prowlarr assignment during setup.",
                postgres_enabled="Use DUMB-managed local PostgreSQL for Chaptarr main, log and cache stores. Existing SQLite libraries require guided migration. Native staging remains local SQLite; external PostgreSQL settings are preserved, not adopted.",
                postgres_main_db="Distinct managed Chaptarr main database; empty uses native/default chaptarr-main.",
                postgres_log_db="Distinct managed Chaptarr log database; empty uses native/default chaptarr-log.",
                postgres_cache_db="Distinct managed Chaptarr cache database, including persistent file tags; empty uses native/default chaptarr-cache.",
                config_dir="Persistent local Chaptarr SQLite database and settings directory; do not use NFS/SMB or store media libraries here.",
                release_version_enabled="Select an official Chaptarr release source instead of the latest stable release.",
                release_version="Official Chaptarr release tag, such as v0.9.1000, or latest.",
                branch_enabled="Build an official Chaptarr branch; use manual checks and Install configured branch to advance it.",
                branch="Official Chaptarr branch, normally develop or main.",
                commit_sha="Pin a full 40-character official Chaptarr source commit; overrides branch and release selection.",
            )
        if key == "audiobookshelf":
            option_descriptions.update(
                config_dir="Persistent local directory for Audiobookshelf's SQLite database and settings; NFS/SMB is unsupported.",
                metadata_dir="Persistent Audiobookshelf directory for covers, streams, downloads, backups and metadata.",
                release_version_enabled="Pin Audiobookshelf to an official published release instead of following latest.",
                release_version="Official Audiobookshelf release: latest or an exact tag such as v2.37.1.",
                branch_enabled="Build an official Audiobookshelf branch; use manual checks and Install configured branch to advance it.",
                branch="Official Audiobookshelf branch to build, such as master.",
                commit_sha="Pin Audiobookshelf to a full 40-character source commit from its official repository; overrides branch and release selection.",
            )
        if key == "navidrome":
            option_descriptions.update(
                release_version_enabled="Pin Navidrome to an official published release instead of following latest.",
                release_version="Official Navidrome release: latest or an exact tag such as v0.65.0.",
                runtime_dir="DUMB-managed Navidrome program directory.",
                config_dir="Persistent directory for Navidrome's private encryption key and custom configuration.",
                data_dir="Persistent local directory for Navidrome's SQLite database.",
                music_folder="Navidrome music-library path. Artwork uploads are restricted to administrator accounts.",
            )
        if key == "kavita":
            option_descriptions.update(
                release_version_enabled="Pin Kavita to an official stable release instead of following latest.",
                release_version="Official Kavita release: latest or an exact stable version such as v0.9.2.",
                runtime_dir="DUMB-managed Kavita program directory. Keep it separate from persistent application data.",
                data_dir="Private persistent Kavita database, settings, backups, logs, and reader state.",
            )
        svc_opt_desc = {field: option_descriptions[field] for field in svc_opts.keys()}
        if key == "mediastorm":
            if "release_version_enabled" in svc_opt_desc:
                svc_opt_desc["release_version_enabled"] = (
                    "Pin mediastorm to the OCI release_version instead of following latest."
                )
            if "release_version" in svc_opt_desc:
                svc_opt_desc["release_version"] = (
                    "mediastorm OCI version: latest, a release tag such as 1.5.0, "
                    "a GitHub release such as v1.5.0-20260711, a full commit SHA, "
                    "or a sha256 digest."
                )
        if key == "aiostreams":
            if "release_version_enabled" in svc_opt_desc:
                svc_opt_desc["release_version_enabled"] = (
                    "Pin AIOStreams to an official stable OCI release instead of following latest."
                )
            if "release_version" in svc_opt_desc:
                svc_opt_desc["release_version"] = (
                    "Official AIOStreams OCI target: latest or a stable tag such as v2.33.2."
                )
        instance_opt_desc: Dict[str, Dict[str, str]] = {}
        if supports_instances:
            for iname, opts in instance_options.items():
                instance_opt_desc[iname] = {
                    field: SERVICE_OPTION_DESCRIPTIONS[field] for field in opts.keys()
                }

        results.append(
            {
                **service_metadata(key),
                "name": display_name,
                "key": key,
                "description": OPTIONAL_SERVICES_DESCRIPTIONS.get(
                    key, "No description available"
                ),
                "service_options": svc_opts,
                "service_option_descriptions": svc_opt_desc,
                "service_option_choices": _service_option_choices(
                    key, default_conf.get(key, {})
                ),
                "supports_instances": supports_instances,
                "instance_options": instance_options,
                "instance_option_descriptions": instance_opt_desc,
            }
        )

    return {"optional_services": results}


@process_router.get("/install-cache/status")
async def get_install_cache_status(
    current_user: str = Depends(get_optional_current_user),
):
    return await run_in_threadpool(INSTALL_CACHE.status)


async def _run_install_cache_maintenance(
    callback,
    *args,
    process_handler,
    updater,
):
    startup = process_handler.get_startup_status() if process_handler else {}
    if startup.get("phase") not in {"ready", "degraded"}:
        raise HTTPException(
            status_code=409,
            detail="Install-cache maintenance is unavailable until DUMB startup completes.",
        )
    update_lock = getattr(updater, "updating", None)

    def guarded_maintenance():
        acquired = update_lock is None or update_lock.acquire(blocking=False)
        if not acquired:
            raise HTTPException(
                status_code=409,
                detail="Install-cache maintenance is unavailable while a service update is active.",
            )
        try:
            return callback(*args)
        finally:
            if update_lock is not None:
                update_lock.release()

    return await run_in_threadpool(guarded_maintenance)


@process_router.post("/install-cache/verify")
async def verify_install_cache(
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    return await _run_install_cache_maintenance(
        INSTALL_CACHE.verify,
        process_handler=process_handler,
        updater=updater,
    )


@process_router.post("/install-cache/prune")
async def prune_install_cache(
    request: InstallCachePruneRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    max_size_bytes = None
    if request.max_size_gib is not None:
        if request.max_size_gib < 0 or request.max_size_gib > 1024:
            raise HTTPException(
                status_code=400,
                detail="max_size_gib must be between 0 and 1024.",
            )
        max_size_bytes = int(request.max_size_gib * 1024 * 1024 * 1024)
    return await _run_install_cache_maintenance(
        INSTALL_CACHE.prune,
        max_size_bytes,
        process_handler=process_handler,
        updater=updater,
    )


@process_router.post("/install-cache/artifacts/clear")
async def clear_install_artifacts(
    request: InstallArtifactClearRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await _run_install_cache_maintenance(
            INSTALL_CACHE.clear_artifacts,
            request.service_key,
            process_handler=process_handler,
            updater=updater,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@process_router.post("/install-cache/cleanup")
async def cleanup_install_cache(
    request: InstallCacheCleanupRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await _run_install_cache_maintenance(
            INSTALL_CACHE.cleanup,
            request.scopes,
            process_handler=process_handler,
            updater=updater,
        )
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


class KometaInstanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    schedule: str = "05:00"


@process_router.post("/kometa/instances", status_code=201)
def create_kometa_instance(
    request: KometaInstanceRequest,
    current_user: str = Depends(get_optional_current_user),
):
    from os.path import lexists
    from utils.kometa_settings import new_kometa_instance, validate_kometa_instances

    with CONFIGURATION_WRITE_LOCK:
        with open(CONFIG_MANAGER.default_config_path) as handle:
            template = json.load(handle)["kometa"]["instances"]["Default"]
        instances = CONFIG_MANAGER.config["kometa"]["instances"]
        name = request.name.strip()
        try:
            candidate = new_kometa_instance(
                template, name, request.schedule, CONFIG_MANAGER.config.get("data_root")
            )
            if (
                any(k.casefold() == name.casefold() for k in instances)
                or CONFIG_MANAGER.find_key_for_process(candidate["process_name"])[0]
            ):
                raise HTTPException(409, detail="That Kometa instance already exists.")
            if lexists(candidate["config_dir"]):
                raise HTTPException(
                    409,
                    detail="A retained Kometa installation already uses this name. Choose another name to keep its files separate.",
                )
            validate_kometa_instances({**instances, name: candidate})
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from None
        instances[name] = candidate
        try:
            CONFIG_MANAGER.save_config()
        except Exception:
            instances.pop(name, None)
            raise
        return {
            "process_name": candidate["process_name"],
            "instance_name": name,
            "enabled": False,
        }


@process_router.get("/capabilities")
async def get_capabilities(
    request: Request, current_user: str = Depends(get_optional_current_user)
):
    return {
        **versioned_capabilities(get_project_version(pyproject_file())),
        "dependency_graph_aggregate": True,
        "dependency_graph_aggregate_protocol": 1,
        "external_connections": True,
        "external_connections_protocol": 1,
        "external_arr_status_snapshot": snapshot_source_configured(request.app),
        "external_connection_families": EXTERNAL_CONNECTION_FAMILIES,
        "external_connection_families_protocol": 1,
        "external_connection_activity": True,
        "external_connection_activity_protocol": 1,
        "external_connection_mappings": True,
        "external_connection_mappings_protocol": 1,
        "external_connection_admin": True,
        "external_connection_admin_protocol": 1,
        "security_monitoring": True,
        "security_monitoring_protocol": 1,
        "external_connection_edit": True,
        "external_connection_edit_protocol": 1,
        "notice_preferences": True,
        "notice_preferences_protocol": 1,
        "setup_arrangements": True,
        "setup_library_path_browser": True,
        "external_connection_transfer": True,
        "external_connection_transfer_protocol": 1,
        "setup_infinidysk_runtime_choices": True,
        "setup_infinidysk_runtime_protocol": 1,
        "optional_only_onboarding": True,
        "optional_service_options": True,
        "kometa_instances": True,
        "kometa_onboarding_instances": True,
        "remote_agents": True,
        "remote_agents_protocol": 1,
        "manual_update_check": True,
        "major_update_confirmation": True,
        "dashboard_bulk_updates": True,
        "update_timing_metrics": True,
        "transactional_service_installs": True,
        "install_cache_management": True,
        "install_cache_cleanup": True,
        "install_cache_limit_settings": True,
        "media_library_protection": True,
        "service_reset": True,
        "media_library_protection_service_keys": ["plex", "jellyfin", "emby", "silo"],
        "plex_library_settings": True,
        "configured_source_install": True,
        "commit_sha_pinning": True,
        "commit_sha_service_keys": sorted(COMMIT_PIN_SERVICE_KEYS),
        "seerr_sync": True,
        "auto_update_start_time": True,
        "auto_update_mode": True,
        "service_policies": True,
        "service_policies_protocol": 1,
        "symlink_repair": True,
        "symlink_repair_async": True,
        "symlink_manifest_backup": True,
        "symlink_manifest_backup_async": True,
        "symlink_job_status": True,
        "symlink_job_latest": True,
        "symlink_manifest_restore": True,
        "symlink_manifest_restore_async": True,
        "symlink_manifest_compare": True,
        "symlink_backup_schedule": True,
        "backup_storage_selection": True,
        "backup_storage_protocol": 1,
        "backup_storage_shared_permissions": True,
        "backup_storage_profile_management": True,
        "backup_storage_revalidation": True,
        "backup_storage_management_protocol": 1,
        "backup_storage_kinds": [
            "symlink_manifest",
            "infinidysk_v2_archive",
            "installation_backup",
        ],
        "installation_backup": True,
        "installation_backup_protocol": 1,
        "installation_backup_services": True,
        "installation_backup_services_protocol": 1,
        "installation_backup_preview_status": True,
        "installation_backup_cancellation": True,
        "installation_backup_direct_start": True,
        "installation_backup_phase_progress": True,
        "installation_backup_compression": True,
        "installation_backup_zstd": zstd_available(),
        "installation_backup_shared_permissions": True,
        "infinidysk_v2_migration_backup_storage": True,
        "infinidysk_v2_cleanup": True,
        "infinidysk_v2_cleanup_protocol": 1,
        "infinidysk_v2_embedded_ui_adapter": True,
        "infinidysk_v2_embedded_ui_protocol": 1,
        "infinidysk_v2_runtime_updates": True,
        "infinidysk_v2_runtime_updates_protocol": 1,
        "infinidysk_v2_consumer_recovery": True,
        "infinidysk_v2_consumer_recovery_protocol": 1,
        "infinidysk_v2_postgres_prepare_target": True,
        "infinidysk_v2_postgres_prepare_target_protocol": 1,
        "symlink_backup_manifest_list": True,
        "symlink_manifest_file_list": True,
        "arr_postgres_migration": True,
        "arr_postgres_migration_rehearsal": True,
        "arr_postgres_migration_rollback": True,
        "postgres_migration": True,
        "postgres_migration_rehearsal": True,
        "postgres_migration_rollback": True,
        "postgres_migration_service_keys": sorted(POSTGRES_MIGRATION_SERVICES),
        "chaptarr_postgres_migration_scope_review": True,
        "cleanuparr_managed_service": True,
        "cleanuparr_transition_options": True,
        "cleanuparr_transition_options_protocol": 2,
        "cleanuparr_transition_auto_target": True,
        "cleanuparr_transition_removed_target_recovery": True,
        "cleanuparr_transition_preferences": True,
        "cleanuparr_transition_preferences_protocol": 1,
        "cleanuparr_native_credentials": True,
        "cleanuparr_native_signin_preferences": True,
        "cleanuparr_native_signin_preferences_protocol": 1,
        "neutarr_cleanuparr_migration": True,
        "cleanuparr_neutarr_transition_v1": True,
        "neutarr_cleanuparr_migration_protocol": 1,
        "cleanuparr_postgres_migration_scope_review": True,
        "database_health_metrics": True,
        "metrics_history_storage": True,
        "metrics_history_hot_activation": True,
        "metrics_filesystem_selection": True,
        "metrics_network_interface_selection": True,
        "plex_status_metric": True,
        "mediastorm_initial_admin_password": True,
        "authelia_integration": True,
        "auth_oidc": True,
        "auth_hybrid": True,
        "database_health_service_keys": sorted(SUPPORTED_SERVICE_KEYS),
        "notifications": True,
        "startup_lifecycle": True,
        "startup_readiness_recheck": True,
        "startup_readiness_recheck_protocol": 1,
        "startup_history_preferences": True,
        "startup_history_preferences_protocol": 1,
        "infinidysk_migration": True,
        "infinidysk_full_namespace_migration": True,
        "infinidysk_migration_jobs": True,
        "infinidysk_migration_playback_override": True,
        "infinidysk_migration_cleanup": True,
        "rclone_optimizer": True,
        "rclone_optimizer_infinidysk": True,
        "rclone_optimizer_nzbdav": True,
        "ai_diagnostics": True,
        "ai_provider_profiles": True,
        "ai_diagnostic_evidence": True,
        "ai_deep_log_scan": True,
        "ai_diagnostic_sessions": True,
        "ai_native_diagnostics": True,
        "ai_change_history": True,
        "project_update_status_persistence": True,
        "project_update_release_distance": True,
        "api_update_check_always_on": True,
        "runtime_api_log_level": True,
        "infinidysk_install_info": True,
        "nzbdav_install_info": True,
    }


@process_router.get("/infinidysk-migration/status")
async def get_infinidysk_migration_status(
    current_user: str = Depends(get_optional_current_user),
):
    return await run_in_threadpool(INFINIDYSK_MIGRATION_MANAGER.status)


@process_router.get("/infinidysk-migration/cleanup-preview")
async def preview_infinidysk_migration_cleanup(
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await run_in_threadpool(INFINIDYSK_MIGRATION_MANAGER.cleanup_preview)
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@process_router.post("/infinidysk-migration/cleanup")
async def cleanup_infinidysk_migration(
    request: InfiniDyskMigrationCleanupRequest,
    current_user: str = Depends(get_optional_current_user),
):
    if request.confirmation != CLEANUP_CONFIRMATION:
        raise HTTPException(
            status_code=400,
            detail=f"Enter {CLEANUP_CONFIRMATION} to confirm cleanup.",
        )
    if request.acknowledge_validation is not True:
        raise HTTPException(
            status_code=400,
            detail="Confirm that service health, playback, seeking, and library results were validated after migration.",
        )
    if request.acknowledge_rollback_loss is not True:
        raise HTTPException(
            status_code=400,
            detail="Confirm the irreversible loss of DUMB migration history and rollback bundles.",
        )
    try:
        return await run_in_threadpool(
            INFINIDYSK_MIGRATION_MANAGER.cleanup,
            request.preview_token,
            request.confirmation,
            request.acknowledge_validation,
            request.acknowledge_rollback_loss,
        )
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@process_router.post("/infinidysk-migration/remind-later")
async def remind_infinidysk_migration_later(
    request: InfiniDyskMigrationReminderRequest,
    current_user: str = Depends(get_optional_current_user),
):
    try:
        return await run_in_threadpool(
            INFINIDYSK_MIGRATION_MANAGER.remind_later, request.days
        )
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from None


@process_router.post("/infinidysk-migration/preflight")
async def preflight_infinidysk_namespace_migration(
    process_handler=Depends(get_process_handler),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    startup = process_handler.get_startup_status() if process_handler else {}
    if startup.get("phase") not in {"ready", "degraded"}:
        raise HTTPException(
            status_code=409,
            detail="The InfiniDysk namespace preflight is unavailable until DUMB startup completes.",
        )
    try:
        return await run_in_threadpool(
            INFINIDYSK_MIGRATION_MANAGER.preflight, process_handler, logger
        )
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@process_router.get("/infinidysk-migration/job-status")
async def get_infinidysk_migration_job_status(
    job_id: Optional[str] = Query(default=None, pattern=r"^[0-9a-f]{32}$"),
    current_user: str = Depends(get_optional_current_user),
):
    job = await run_in_threadpool(INFINIDYSK_MIGRATION_MANAGER.get_job, job_id)
    if not isinstance(job, dict) or not job:
        job = None
    if job_id and not job:
        raise HTTPException(status_code=404, detail="Migration job not found.")
    return {"job": job}


@process_router.post("/infinidysk-migration/stop-playback")
async def stop_playback_for_infinidysk_migration(
    request: InfiniDyskMigrationPlaybackStopRequest,
    current_user: str = Depends(get_optional_current_user),
):
    if request.confirmation.strip() != "STOP ACTIVE PLAYBACK":
        raise HTTPException(
            status_code=400,
            detail="Enter STOP ACTIVE PLAYBACK to confirm that active streams may be terminated.",
        )
    try:
        job = await run_in_threadpool(
            INFINIDYSK_MIGRATION_MANAGER.request_playback_stop,
            request.job_id,
        )
        return {"job": job}
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@process_router.post("/infinidysk-migration/apply")
async def apply_infinidysk_migration(
    request: InfiniDyskMigrationApplyRequest,
    process_handler=Depends(get_process_handler),
    updater=Depends(get_updater),
    logger=Depends(get_logger),
    current_user: str = Depends(get_optional_current_user),
):
    if request.mode not in {"retain_legacy_namespace", "full_namespace"}:
        raise HTTPException(
            status_code=400,
            detail="Unknown InfiniDysk migration mode.",
        )
    if request.confirmation.strip() != "MIGRATE TO INFINIDYSK":
        raise HTTPException(
            status_code=400,
            detail="Enter MIGRATE TO INFINIDYSK to confirm the cutover.",
        )
    if not request.acknowledge_external_backup:
        raise HTTPException(
            status_code=400,
            detail="Confirm that you have a current, verified independent backup before applying the InfiniDysk migration.",
        )
    if request.mode == "full_namespace" and not all(
        (
            request.acknowledge_downtime,
            request.acknowledge_library_scan,
            request.acknowledge_rollback_limits,
        )
    ):
        raise HTTPException(
            status_code=400,
            detail="Acknowledge downtime, the post-migration library scan, and rollback limits before applying the full namespace migration.",
        )

    startup = process_handler.get_startup_status() if process_handler else {}
    if startup.get("phase") not in {"ready", "degraded"}:
        raise HTTPException(
            status_code=409,
            detail="The InfiniDysk migration is unavailable until DUMB startup completes.",
        )

    if request.mode == "full_namespace":
        try:
            job = await run_in_threadpool(
                INFINIDYSK_MIGRATION_MANAGER.start_full_namespace_job,
                request.preflight_token or "",
                request.rename_attached_services,
                process_handler,
                logger,
                updater,
            )
            return {"job": job}
        except InfiniDyskMigrationError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None

    def guarded_apply():
        with INFINIDYSK_MIGRATION_ADMISSION_LOCK:
            update_lock = getattr(updater, "updating", None)
            acquired = update_lock is None or update_lock.acquire(blocking=False)
            if not acquired:
                raise InfiniDyskMigrationError(
                    "A service update is already active. Retry the migration after it finishes."
                )
            try:
                return INFINIDYSK_MIGRATION_MANAGER.apply_brand_cutover(
                    request.rename_attached_services,
                    process_handler,
                )
            finally:
                if update_lock is not None:
                    update_lock.release()

    try:
        return await run_in_threadpool(guarded_apply)
    except InfiniDyskMigrationError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@process_router.get("/mediastorm-initial-admin-password")
async def get_mediastorm_initial_admin_password(
    current_user: str = Depends(get_optional_current_user),
):
    config = CONFIG_MANAGER.get("mediastorm") or {}
    config_dir = config.get("config_dir") or "/mediastorm"

    try:
        password = read_initial_admin_password(config_dir)
    except MediaStormCredentialError:
        raise HTTPException(
            status_code=500,
            detail="mediastorm's initial admin credential file is invalid or unreadable.",
        ) from None

    return JSONResponse(
        content={
            "available": password is not None,
            "username": "admin",
            "password": password,
            "credential_kind": (
                "default"
                if password == DEFAULT_INITIAL_ADMIN_PASSWORD
                else "installation_specific" if password is not None else None
            ),
        },
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
        },
    )
