"""
Shared conditional dependency map builder.

Used by:
  - main.py                -- startup ordering
  - api/routers/process.py -- /dependency-graph endpoint
"""

from __future__ import annotations

from typing import Callable

from utils.arr_postgres import (
    ARR_POSTGRES_KEYS,
    arr_postgres_config_file_enabled,
    arr_postgres_enabled,
)
from utils.core_services import has_core_service
from utils.chaptarr_postgres import ChaptarrPostgresError, chaptarr_database_selection
from utils.cli_debrid_runtime import cli_battery_is_embedded
from utils.service_postgres import SERVICE_POSTGRES_KEYS, service_postgres_enabled
from utils.infinidysk_v2_topology import is_v2, suppress_rclone
from utils.silo_settings import silo_uses_managed_postgres
from utils.aiostreams_database import managed_aiostreams_database_uri


def _service_has_enabled_instance(config_obj: dict) -> bool:
    """Return True if the service config has at least one enabled instance."""
    if not isinstance(config_obj, dict):
        return False
    if "instances" in config_obj and isinstance(config_obj["instances"], dict):
        return any(
            isinstance(inst, dict) and inst.get("enabled")
            for inst in config_obj["instances"].values()
        )
    return bool(config_obj.get("enabled"))


def _service_has_neutarr_instance(config_obj: dict) -> bool:
    """Return True if the service config has at least one instance with use_neutarr enabled."""
    if not isinstance(config_obj, dict):
        return False
    if "instances" not in config_obj or not isinstance(config_obj["instances"], dict):
        return False
    return any(
        isinstance(inst, dict) and inst.get("enabled") and inst.get("use_neutarr")
        for inst in config_obj["instances"].values()
    )


def build_conditional_dependency_map(
    config_getter: Callable[[str], dict],
) -> dict[str, set[str]]:
    """
    Build a config-aware conditional dependency map.

    Args:
        config_getter: Callable that accepts a service key and returns its
                       config dict.  For main.py this is
                       ``lambda key: config_manager.get(key, {})``.

    Returns:
        Dict mapping ``service_key -> set[dependency_key]``.
        Only includes conditional entries when the upstream service has at
        least one enabled instance.
    """
    deps: dict[str, set[str]] = {
        "riven_backend": {"postgres"},
        "riven_frontend": {"riven_backend"},
        "zilean": {"postgres"},
        "pgadmin": {"postgres"},
        "mediastorm": {"postgres"},
        "traefik_proxy_admin": {"postgres"},
        "authelia": {"postgres"},
        "cloudflared": {"traefik"},
    }

    aiostreams = config_getter("aiostreams") or {}
    if aiostreams.get("enabled") and managed_aiostreams_database_uri(
        aiostreams.get("database_uri"), config_getter("postgres") or {}
    ):
        deps["aiostreams"] = {"postgres"}

    silo = config_getter("silo") or {}
    if silo.get("enabled") and silo_uses_managed_postgres(silo):
        deps["silo"] = {"postgres"}

    # Stable CLI Debrid releases through v0.7.28 use the standalone CLI
    # Battery process and both may initialize shared state at startup. When an
    # operator enables both services, serialize Battery before CLI Debrid to
    # avoid concurrent first-run migrations. Newer prerelease topologies can
    # leave the standalone service disabled as documented.
    if _service_has_enabled_instance(
        config_getter("cli_battery")
    ) and not cli_battery_is_embedded(
        config_getter("cli_debrid"), config_getter("cli_battery")
    ):
        deps.setdefault("cli_debrid", set()).add("cli_battery")

    if _service_has_enabled_instance(config_getter("traefik_proxy_admin")):
        deps.setdefault("traefik", set()).add("traefik_proxy_admin")

    for arr_key in ARR_POSTGRES_KEYS:
        arr_config = config_getter(arr_key)
        instances = (
            arr_config.get("instances", {}) or {}
            if isinstance(arr_config, dict)
            else {}
        )
        if any(
            isinstance(instance, dict)
            and instance.get("enabled")
            and (
                arr_postgres_enabled(instance)
                or arr_postgres_config_file_enabled(instance)
            )
            for instance in instances.values()
        ):
            deps.setdefault(arr_key, set()).add("postgres")

    for service_key in SERVICE_POSTGRES_KEYS:
        service_config = config_getter(service_key)
        if service_key == "silo":
            continue
        if service_key == "infinidysk" and is_v2(service_config):
            from urllib.parse import urlsplit
            from utils.infinidysk_v2_runtime import native_database_dependency_urls

            try:
                postgres = config_getter("postgres") or {}
                for url in native_database_dependency_urls(
                    service_config, config_getter("data_root") or "/data"
                ):
                    selected = urlsplit(url)
                    if (
                        service_config.get("enabled")
                        and postgres.get("enabled")
                        and selected.scheme in {"postgres", "postgresql"}
                        and selected.hostname in {"127.0.0.1", "localhost", "::1"}
                        and (selected.port or 5432) == int(postgres.get("port") or 5432)
                    ):
                        deps.setdefault(service_key, set()).add("postgres")
            except (OSError, ValueError):
                # Launch validates malformed boot state; never fall back to the v1 checkbox.
                pass
            continue
        candidates = (
            (service_config.get("instances", {}) or {}).values()
            if isinstance(service_config, dict)
            and isinstance(service_config.get("instances"), dict)
            else [service_config]
        )
        if any(
            isinstance(service, dict)
            and service.get("enabled")
            and service_postgres_enabled(service)
            for service in candidates
        ):
            deps.setdefault(service_key, set()).add("postgres")

    chaptarr = config_getter("chaptarr") or {}
    if chaptarr.get("enabled") and chaptarr.get("postgres_enabled") is True:
        try:
            if chaptarr_database_selection(chaptarr, config_getter("postgres") or {})[
                "managed"
            ]:
                deps["chaptarr"] = {"postgres"}
        except ChaptarrPostgresError:
            # The selected-service setup reports the conflict; never invent a
            # managed dependency for preserved external/invalid native settings.
            pass

    # -- Media-server-conditional deps --
    if _service_has_enabled_instance(config_getter("plex")):
        deps["tautulli"] = {"plex"}
        deps.setdefault("seerr", set()).add("plex")
    if _service_has_enabled_instance(config_getter("jellyfin")):
        deps.setdefault("seerr", set()).add("jellyfin")
    if _service_has_enabled_instance(config_getter("emby")):
        deps.setdefault("seerr", set()).add("emby")
    if _service_has_enabled_instance(silo):
        deps.setdefault("seerr", set()).add("silo")

    # -- Prowlarr -> enabled arr services --
    prowlarr_deps: set[str] = set()
    for arr_key in ("sonarr", "radarr", "lidarr", "sportarr", "whisparr"):
        if _service_has_enabled_instance(config_getter(arr_key)):
            prowlarr_deps.add(arr_key)
    if prowlarr_deps:
        deps.setdefault("prowlarr", set()).update(prowlarr_deps)

    # Bazarr consumes Sonarr/Radarr libraries and their shared media paths.
    bazarr_deps: set[str] = set()
    for arr_key in ("sonarr", "radarr"):
        if _service_has_enabled_instance(config_getter(arr_key)):
            bazarr_deps.add(arr_key)
    if bazarr_deps:
        deps["bazarr"] = bazarr_deps

    # -- Profilarr -> enabled arr services --
    profilarr_deps: set[str] = set()
    for arr_key in ("sonarr", "radarr", "lidarr", "whisparr"):
        if _service_has_enabled_instance(config_getter(arr_key)):
            profilarr_deps.add(arr_key)
    if profilarr_deps:
        deps["profilarr"] = profilarr_deps

    # -- NeutArr -> arr services with use_neutarr flag --
    neutarr_deps: set[str] = set()
    for arr_key in ("sonarr", "radarr", "lidarr", "whisparr"):
        if _service_has_neutarr_instance(config_getter(arr_key)):
            neutarr_deps.add(arr_key)
    if neutarr_deps:
        deps["neutarr"] = neutarr_deps

    # Cleanuparr explicitly assigned Arr/download clients must be ready before setup.
    cleanuparr = config_getter("cleanuparr") or {}
    cleanuparr_deps = set()
    for instance in (cleanuparr.get("instances") or {}).values():
        if not isinstance(instance, dict) or not instance.get("enabled"):
            continue
        if instance.get("postgres_enabled") is True:
            cleanuparr_deps.add("postgres")
        selected = instance.get("arr_instances")
        if isinstance(selected, list):
            cleanuparr_deps.update(
                value.split(".", 1)[0] for value in selected if isinstance(value, str)
            )
        else:
            for arr_key in (
                "sonarr",
                "radarr",
                "lidarr",
                "readarr",
                "whisparr",
                "chaptarr",
            ):
                arr = config_getter(arr_key) or {}
                candidates = (
                    (arr.get("instances") or {}).values()
                    if "instances" in arr
                    else [arr]
                )
                if any(
                    isinstance(value, dict)
                    and value.get("enabled")
                    and value.get("use_cleanuparr")
                    for value in candidates
                ):
                    cleanuparr_deps.add(arr_key)
        selected_clients = instance.get("downloader_instances")
        if isinstance(selected_clients, list):
            cleanuparr_deps.update(
                value.split(".", 1)[0]
                for value in selected_clients
                if isinstance(value, str)
            )
        elif (config_getter("sabnzbd") or {}).get("enabled"):
            cleanuparr_deps.add("sabnzbd")
    if cleanuparr_deps:
        deps["cleanuparr"] = cleanuparr_deps

    # -- Rclone -> provider services based on instance flags --
    rclone_deps: set[str] = set()
    rclone_config = config_getter("rclone")
    rclone_instances = (
        rclone_config.get("instances", {}) or {}
        if isinstance(rclone_config, dict)
        else {}
    )
    for instance in rclone_instances.values():
        if not isinstance(instance, dict) or not instance.get("enabled"):
            continue
        if suppress_rclone(config_getter("infinidysk"), instance):
            continue
        if instance.get("zurg_enabled"):
            rclone_deps.add("zurg")
        if instance.get("decypharr_enabled"):
            rclone_deps.add("decypharr")
        key_type = (instance.get("key_type") or "").lower()
        if key_type == "infinidysk" or has_core_service(instance, "infinidysk"):
            rclone_deps.add("infinidysk")
    if rclone_deps:
        deps["rclone"] = rclone_deps

    return deps


def _get_rclone_instance_deps(instance_config: dict) -> set[str]:
    """Return the conditional provider deps for a single rclone instance config."""
    deps: set[str] = set()
    if not isinstance(instance_config, dict):
        return deps
    if instance_config.get("zurg_enabled"):
        deps.add("zurg")
    if instance_config.get("decypharr_enabled"):
        deps.add("decypharr")
    key_type = (instance_config.get("key_type") or "").lower()
    if key_type == "infinidysk" or has_core_service(instance_config, "infinidysk"):
        deps.add("infinidysk")
    return deps


def filter_conditional_deps_for_instance(
    aggregated_deps: dict[str, set[str]],
    instance_key: str,
    instance_config: dict,
) -> dict[str, set[str]]:
    """
    Filter an aggregated conditional dependency map to a single instance.

    For instance-scoped services (currently rclone), replaces the
    aggregated union of deps with only the deps relevant to the
    specific instance_config.  All other entries pass through unchanged.
    """
    if instance_key != "rclone":
        return aggregated_deps

    filtered = dict(aggregated_deps)
    instance_deps = _get_rclone_instance_deps(instance_config)
    if instance_deps:
        filtered["rclone"] = instance_deps
    else:
        filtered.pop("rclone", None)
    return filtered
