from utils.config_loader import CONFIG_MANAGER as config
from utils.global_logger import logger, websocket_manager
from utils import user_management
from api.api_service import start_fastapi_process
from api.connection_manager import ConnectionManager
from utils.infinidysk_v2_ports import listener_fields, reserve_listener_ports
from utils.project_metadata import get_project_version
from utils.processes import ProcessHandler
from utils.auto_update import Update
from utils.dependencies import initialize_dependencies
from utils.core_services import get_core_services, has_core_service
from utils.dependency_map import build_conditional_dependency_map
from utils.aiostreams_database import wait_for_managed_aiostreams_database
from utils.cli_debrid_runtime import cli_battery_is_embedded
from utils.startup import (
    frontend_entrypoint_exists,
    run_migration_aware_preinstall,
    start_control_plane_before_preinstall,
    sync_frontend_source_from_image,
)
from utils.notifications import notify_event
from utils.plex_dbrepair import start_plex_dbrepair_worker
from utils.ffprobe_monitor import start_ffprobe_monitor
from utils.setup import setup_project
from utils.seerr_sync import start_seerr_sync_service
from utils.arr_postgres import configure_arr_postgres_runtime
from utils.chaptarr_postgres import (
    ChaptarrPostgresError,
    configure_chaptarr_postgres_runtime,
)
from utils.cleanuparr_postgres import configure_cleanuparr_postgres_runtime
from utils.service_postgres import configure_service_postgres_runtime
from utils.postgres import stop_existing_postgres_for_data_directory
from utils.metrics_postgres import ensure_metrics_postgres_config
from utils.port_probe import is_port_available as _is_port_available
from utils.runtime_paths import healthcheck_script
from utils.traefik_setup import synchronize_traefik_web_port
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import subprocess, threading, time, os, json, urllib.parse, sys


def log_ascii_art():
    env_version = (os.environ.get("DUMB_VERSION") or "").strip()
    if env_version:
        version = env_version
    else:
        version = get_project_version()

    ascii_art = f"""
                                                                       
DDDDDDDDDDDDD       UUUUUUUU     UUUUUUUUMMMMMMMM               MMMMMMMMBBBBBBBBBBBBBBBBB   
D::::::::::::DDD    U::::::U     U::::::UM:::::::M             M:::::::MB::::::::::::::::B  
D:::::::::::::::DD  U::::::U     U::::::UM::::::::M           M::::::::MB::::::BBBBBB:::::B 
DDD:::::DDDDD:::::D UU:::::U     U:::::UUM:::::::::M         M:::::::::MBB:::::B     B:::::B
  D:::::D    D:::::D U:::::U     U:::::U M::::::::::M       M::::::::::M  B::::B     B:::::B
  D:::::D     D:::::DU:::::D     D:::::U M:::::::::::M     M:::::::::::M  B::::B     B:::::B
  D:::::D     D:::::DU:::::D     D:::::U M:::::::M::::M   M::::M:::::::M  B::::BBBBBB:::::B 
  D:::::D     D:::::DU:::::D     D:::::U M::::::M M::::M M::::M M::::::M  B:::::::::::::BB  
  D:::::D     D:::::DU:::::D     D:::::U M::::::M  M::::M::::M  M::::::M  B::::BBBBBB:::::B 
  D:::::D     D:::::DU:::::D     D:::::U M::::::M   M:::::::M   M::::::M  B::::B     B:::::B
  D:::::D     D:::::DU:::::D     D:::::U M::::::M    M:::::M    M::::::M  B::::B     B:::::B
  D:::::D    D:::::D U::::::U   U::::::U M::::::M     MMMMM     M::::::M  B::::B     B:::::B
DDD:::::DDDDD:::::D  U:::::::UUU:::::::U M::::::M               M::::::MBB:::::BBBBBB::::::B
D:::::::::::::::DD    UU:::::::::::::UU  M::::::M               M::::::MB:::::::::::::::::B 
D::::::::::::DDD        UU:::::::::UU    M::::::M               M::::::MB::::::::::::::::B  
DDDDDDDDDDDDD             UUUUUUUUU      MMMMMMMM               MMMMMMMMBBBBBBBBBBBBBBBBB   

                             Version: {version}                                    
"""
    logger.info(ascii_art + "\n")


def _find_free_port(start_port: int, used_ports: set[int]) -> int:
    port = start_port
    while port <= 65535:
        if port not in used_ports and _is_port_available(port):
            return port
        port += 1
    raise RuntimeError("No higher TCP port is available. Choose a lower port.")


def _reserve_port(
    used_ports: dict[int, str], desired: int, owner: str, label: str
) -> tuple[int | None, bool]:
    if not isinstance(desired, int) or desired <= 0:
        return None, False

    existing_owner = used_ports.get(desired)
    if existing_owner and existing_owner != owner:
        new_port = _find_free_port(desired + 1, set(used_ports.keys()))
        logger.info(
            "Port %s already in use by %s; assigning %s for %s.",
            desired,
            existing_owner,
            new_port,
            label,
        )
        used_ports[new_port] = owner
        return new_port, True
    if not _is_port_available(desired):
        new_port = _find_free_port(desired + 1, set(used_ports.keys()))
        logger.info(
            "Port %s already in use by another process; assigning %s for %s.",
            desired,
            new_port,
            label,
        )
        used_ports[new_port] = owner
        return new_port, True

    used_ports[desired] = owner
    return desired, False


def _reserve_config_port(
    cfg: dict,
    field: str,
    used_ports: dict[int, str],
    owner: str,
    label: str,
) -> bool:
    desired = cfg.get(field)
    chosen, changed = _reserve_port(used_ports, desired, owner, label)
    if chosen is None:
        return False
    if cfg.get(field) != chosen:
        cfg[field] = chosen
        return True
    return changed


def _reserve_traefik_ports(cfg: dict, used_ports: dict[int, str]) -> bool:
    desired, synchronized = synchronize_traefik_web_port(cfg)
    web_owner = "traefik:port"
    dashboard_owner = "traefik:dashboard"

    # The seed pass records the configured web port. Remove that self-claim so
    # the paired allocator can move both entrypoints together when either the
    # web or dashboard port is occupied.
    if used_ports.get(desired) == web_owner:
        used_ports.pop(desired, None)

    candidate = desired
    while candidate < 65535:
        dashboard = candidate + 1
        web_claim = used_ports.get(candidate)
        dashboard_claim = used_ports.get(dashboard)
        if (
            web_claim not in {None, web_owner}
            or dashboard_claim not in {None, dashboard_owner}
            or not _is_port_available(candidate)
            or not _is_port_available(dashboard)
        ):
            candidate += 1
            continue
        break
    else:
        raise RuntimeError("No consecutive ports are available for Traefik.")

    if candidate != desired:
        logger.info(
            "Traefik ports %s/%s are unavailable; assigning %s/%s.",
            desired,
            desired + 1,
            candidate,
            candidate + 1,
        )
        cfg["port"] = candidate
        _, synchronized_after_move = synchronize_traefik_web_port(cfg)
        synchronized |= synchronized_after_move

    used_ports[candidate] = web_owner
    used_ports[candidate + 1] = dashboard_owner
    return synchronized or candidate != desired


def _seed_used_ports(config_obj: dict, used_ports: dict[int, str]) -> None:
    if not isinstance(config_obj, dict):
        return

    def _add(port: int | None, owner: str) -> None:
        if not isinstance(port, int) or port <= 0:
            return
        if port in used_ports and used_ports[port] != owner:
            logger.warning(
                "Port %s already reserved by %s; %s may be auto-shifted.",
                port,
                used_ports[port],
                owner,
            )
            return
        used_ports[port] = owner

    for key, cfg in config_obj.items():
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


def _apply_global_port_reservations(config_manager) -> None:
    used_ports: dict[int, str] = {}
    _seed_used_ports(config_manager.config, used_ports)
    changed = False

    dumb_cfg = config_manager.get("dumb", {})
    for subkey in ("api_service", "frontend"):
        subcfg = dumb_cfg.get(subkey, {})
        if isinstance(subcfg, dict) and subcfg.get("enabled"):
            changed |= _reserve_config_port(
                subcfg,
                "port",
                used_ports,
                f"dumb_{subkey}:port",
                f"DUMB {subkey} port",
            )

    for key, cfg in config_manager.config.items():
        if key == "dumb" or not isinstance(cfg, dict):
            continue

        if "instances" in cfg and isinstance(cfg["instances"], dict):
            for inst_name, inst_cfg in cfg["instances"].items():
                if isinstance(inst_cfg, dict) and inst_cfg.get("enabled"):
                    changed |= _reserve_config_port(
                        inst_cfg,
                        "port",
                        used_ports,
                        f"{key}:{inst_name}",
                        f"{key} {inst_name} port",
                    )
            continue

        if cfg.get("enabled"):
            if key == "traefik":
                changed |= _reserve_traefik_ports(cfg, used_ports)
                continue
            if key == "infinidysk":
                changed |= reserve_listener_ports(
                    cfg,
                    lambda field, desired: _reserve_port(
                        used_ports,
                        desired,
                        f"infinidysk:{field}",
                        f"InfiniDysk {field.replace('_', ' ')}",
                    )[0],
                )
            if key == "silo":
                for field in ("jellyfin_port", "audiobookshelf_port"):
                    changed |= _reserve_config_port(
                        cfg, field, used_ports, f"silo:{field}", f"Silo {field}"
                    )
            changed |= _reserve_config_port(
                cfg,
                "port",
                used_ports,
                f"{key}:port",
                f"{key} port",
            )

    if changed:
        config_manager.save_config()


def start_configured_process(config_obj, updater, key_name, exit_on_error=True):
    if key_name == "cli_battery" and cli_battery_is_embedded(
        config.get("cli_debrid", {}), config_obj
    ):
        logger.info(
            "CLI Battery is embedded in the installed CLI Debrid; skipping its standalone process."
        )
        return True
    if key_name in {"infinidysk", "postgres", "rclone"}:
        from utils.infinidysk_v2_postgres import INFINIDYSK_V2_POSTGRES_MANAGER
        from utils.infinidysk_migration_admission import v2_migration_owner

        if INFINIDYSK_V2_POSTGRES_MANAGER.has_blocking_job():

            def resume_service(service):
                if not INFINIDYSK_V2_POSTGRES_MANAGER.resume_runtime_allowed(
                    key_name, service
                ):
                    return False
                name = service.get("process_name")
                from utils.service_lifecycle import (
                    ServiceLifecycleBusy,
                    service_start_admission,
                )

                try:
                    with service_start_admission(updater.process_handler, name):
                        with v2_migration_owner("postgres"):
                            from utils.infinidysk_migration_admission import (
                                infinidysk_v2_jobs_active,
                            )

                            if infinidysk_v2_jobs_active():
                                return False
                            from utils.setup import configure_project

                            valid, error = configure_project(
                                updater.process_handler, name
                            )
                            if valid:
                                valid, error = updater.process_handler.start_process(
                                    name
                                )
                except ServiceLifecycleBusy as error:
                    logger.warning(
                        "Native provider recovery startup for %s was refused during service reset: %s",
                        name,
                        error,
                    )
                    return False
                if not valid:
                    logger.error(
                        "Native provider recovery startup for %s failed: %s",
                        name,
                        error,
                    )
                return bool(valid)

            if isinstance(config_obj.get("instances"), dict):
                return all(
                    [
                        resume_service(service)
                        for service in config_obj["instances"].values()
                        if isinstance(service, dict) and service.get("enabled")
                    ]
                )
            return bool(config_obj.get("enabled") and resume_service(config_obj))

    all_started = True
    try:
        if "instances" in config_obj:
            any_enabled = False
            for name, instance in config_obj["instances"].items():
                if instance.get("enabled"):
                    from utils.infinidysk_v2_topology import suppress_rclone

                    if key_name == "rclone" and suppress_rclone(
                        config.get("infinidysk", {}), instance
                    ):
                        continue
                    process_name = instance.get("process_name", name)
                    auto = instance.get("auto_update", False)
                    success, error = updater.auto_update(process_name, auto)
                    if not success:
                        all_started = False
                        updater.process_handler.record_startup_failure(
                            process_name,
                            "The configured service failed to start; review its startup logs before retrying.",
                        )
                        if error:
                            logger.error(
                                "Startup for %s failed (instance %s): %s",
                                process_name,
                                name,
                                error,
                            )
                    any_enabled = True
            if key_name in {"profilarr", "sonarr", "radarr"}:
                _run_profilarr_sync_retries(key_name)
            if not any_enabled:
                logger.debug(f"No enabled instances found in {key_name}. Skipping.")
        elif config_obj.get("enabled"):
            process_name = config_obj.get("process_name", key_name)
            auto = config_obj.get("auto_update", False)
            success, error = updater.auto_update(process_name, auto)
            if not success:
                all_started = False
                updater.process_handler.record_startup_failure(
                    process_name,
                    "The configured service failed to start; review its startup logs before retrying.",
                )
                if error:
                    logger.error("Startup for %s failed: %s", process_name, error)
            if key_name in {"profilarr", "sonarr", "radarr"}:
                _run_profilarr_sync_retries(key_name)
        else:
            logger.debug(f"{key_name} is disabled. Skipping process start.")
    except Exception as e:
        logger.error(f"An error occurred in setup for {key_name}: {e}")
        if exit_on_error:
            raise
        return False
    return all_started


def _healthcheck_command():
    return [sys.executable, healthcheck_script()]


def _run_healthcheck_once():
    try:
        return subprocess.run(
            _healthcheck_command(), capture_output=True, text=True, timeout=8
        )
    except subprocess.TimeoutExpired:
        logger.error("healthcheck.py timed out")
        return None


def _service_has_enabled_instance(config_obj: dict) -> bool:
    if not isinstance(config_obj, dict):
        return False
    if "instances" in config_obj and isinstance(config_obj["instances"], dict):
        return any(
            isinstance(inst, dict) and inst.get("enabled")
            for inst in config_obj["instances"].values()
        )
    return bool(config_obj.get("enabled"))


def _migrate_huntarr_to_neutarr(config_manager) -> None:
    """One-time migration: rename 'huntarr' service key to 'neutarr' and update
    all associated paths, env vars, and use_huntarr flags in-place.  Persists
    to disk only when changes are detected."""
    changed = False
    cfg = config_manager.config

    # 1. Rename top-level service key
    if "huntarr" in cfg and "neutarr" not in cfg:
        cfg["neutarr"] = cfg.pop("huntarr")
        changed = True

    # 2. Update neutarr instance internals
    neutarr_cfg = cfg.get("neutarr")
    if isinstance(neutarr_cfg, dict):
        instances = neutarr_cfg.get("instances") or {}
        if isinstance(instances, dict):
            for inst in instances.values():
                if not isinstance(inst, dict):
                    continue
                if inst.get("process_name") == "Huntarr":
                    inst["process_name"] = "NeutArr"
                    changed = True
                if inst.get("repo_owner") == "plexguide":
                    inst["repo_owner"] = "I-am-PUID-0"
                    changed = True
                if inst.get("repo_name") == "Huntarr.io":
                    inst["repo_name"] = "NeutArr"
                    changed = True
                # Paths: /huntarr/ → /neutarr/
                for path_key in ("config_dir", "config_file", "log_file"):
                    val = inst.get(path_key)
                    if isinstance(val, str) and "/huntarr/" in val:
                        inst[path_key] = val.replace("/huntarr/", "/neutarr/")
                        changed = True
                if isinstance(val := inst.get("config_file"), str) and val.endswith(
                    "huntarr.db"
                ):
                    inst["config_file"] = val[: -len("huntarr.db")] + "general.json"
                    changed = True
                if isinstance(inst.get("command"), list):
                    new_cmd = [
                        c.replace("/huntarr/", "/neutarr/") if isinstance(c, str) else c
                        for c in inst["command"]
                    ]
                    if new_cmd != inst["command"]:
                        inst["command"] = new_cmd
                        changed = True
                if isinstance(inst.get("exclude_dirs"), list):
                    new_excl = [
                        d.replace("/huntarr/", "/neutarr/") if isinstance(d, str) else d
                        for d in inst["exclude_dirs"]
                    ]
                    if new_excl != inst["exclude_dirs"]:
                        inst["exclude_dirs"] = new_excl
                        changed = True
                # Env keys/values
                env = inst.get("env")
                if isinstance(env, dict):
                    if "HUNTARR_CONFIG_DIR" in env:
                        env["NEUTARR_CONFIG_DIR"] = env.pop(
                            "HUNTARR_CONFIG_DIR"
                        ).replace("/huntarr/", "/neutarr/")
                        changed = True
                    if "HUNTARR_PORT" in env:
                        env["NEUTARR_PORT"] = env.pop("HUNTARR_PORT")
                        changed = True
                    for k, v in list(env.items()):
                        if isinstance(v, str) and "/huntarr/" in v:
                            env[k] = v.replace("/huntarr/", "/neutarr/")
                            changed = True

    # 3. Migrate use_huntarr → use_neutarr on Arr service instances
    for svc_key in ("sonarr", "radarr", "lidarr", "whisparr", "eros"):
        svc_cfg = cfg.get(svc_key)
        if not isinstance(svc_cfg, dict):
            continue
        for inst in (svc_cfg.get("instances") or {}).values():
            if not isinstance(inst, dict):
                continue
            if "use_huntarr" in inst:
                inst["use_neutarr"] = inst.pop("use_huntarr")
                changed = True

    if changed:
        config_manager.save_config()
        logger.info("Migrated huntarr → neutarr config entries")


def _service_has_neutarr_instance(config_obj: dict) -> bool:
    if not isinstance(config_obj, dict):
        return False
    if "instances" not in config_obj or not isinstance(config_obj["instances"], dict):
        return False
    return any(
        isinstance(inst, dict) and inst.get("enabled") and inst.get("use_neutarr")
        for inst in config_obj["instances"].values()
    )


def _enable_neutarr_if_needed(config_manager) -> None:
    if not any(
        _service_has_neutarr_instance(config_manager.get(svc, {}))
        for svc in ("sonarr", "radarr", "lidarr", "whisparr")
    ):
        return

    neutarr_cfg = config_manager.get("neutarr", {})
    if not isinstance(neutarr_cfg, dict):
        return
    instances = neutarr_cfg.get("instances", {}) or {}
    if not isinstance(instances, dict) or not instances:
        return

    if any(
        isinstance(inst, dict) and inst.get("enabled") for inst in instances.values()
    ):
        return

    first = next(iter(instances.values()))
    if isinstance(first, dict):
        first["enabled"] = True
        config_manager.save_config()


def _run_profilarr_sync_retries(start_key: str) -> None:
    try:
        from utils.profilarr_settings import (
            any_arr_uses_profilarr,
            patch_profilarr_config,
        )

        if start_key != "profilarr" and not any_arr_uses_profilarr():
            return
        ok, err = patch_profilarr_config()
        if ok:
            return
        if err:
            logger.warning("Profilarr config sync failed: %s", err)
        if start_key in {"profilarr", "sonarr", "radarr"}:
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
        logger.warning("Profilarr config sync skipped: %s", exc)


def _read_decypharr_mount_path(decypharr_cfg: dict) -> str | None:
    mount_type = (decypharr_cfg.get("mount_type") or "").strip().lower()
    if mount_type not in {"rclone", "dfs"}:
        return None
    config_file = decypharr_cfg.get("config_file")
    if config_file and os.path.exists(config_file):
        try:
            with open(config_file, "r") as handle:
                data = json.load(handle)
            mount_path = (data.get("mount") or {}).get("mount_path")
            if not mount_path:
                mount_path = (data.get("rclone") or {}).get("mount_path")
            if isinstance(mount_path, str) and mount_path.strip():
                return mount_path
        except Exception as e:
            logger.debug("Failed to read Decypharr mount path: %s", e)
    return "/mnt/debrid/decypharr"


def _extract_decypharr_debrid_mount(
    folder_path: str, mount_base: str | None
) -> str | None:
    if not folder_path:
        return None
    norm_path = os.path.normpath(folder_path)
    candidates = []
    if mount_base:
        candidates.append(os.path.normpath(mount_base))
    candidates.append("/mnt/debrid/decypharr")
    for base in candidates:
        if norm_path.startswith(base + os.sep):
            rel = norm_path[len(base) + 1 :]
            parts = [p for p in rel.split(os.sep) if p]
            if parts:
                return os.path.join(base, parts[0])
    return None


def _collect_decypharr_mount_paths(decypharr_cfg: dict) -> list[str]:
    mount_type = (decypharr_cfg.get("mount_type") or "").strip().lower()
    if mount_type not in {"rclone", "dfs"}:
        return []
    branch_name = (decypharr_cfg.get("branch") or "").strip().lower()
    beta_branch_requested = (
        bool(decypharr_cfg.get("branch_enabled")) and branch_name == "beta"
    )
    config_file = decypharr_cfg.get("config_file")
    if not config_file or not os.path.exists(config_file):
        return []
    try:
        with open(config_file, "r") as handle:
            data = json.load(handle)
    except Exception as e:
        logger.debug("Failed to read Decypharr config: %s", e)
        return []

    mount_block = data.get("mount") if isinstance(data.get("mount"), dict) else {}
    debrids = data.get("debrids") or []
    mount_mode = (mount_block.get("type") or "").strip().lower()
    mount_base = mount_block.get("mount_path")
    if not mount_base:
        mount_base = (data.get("rclone") or {}).get("mount_path")
    if not isinstance(mount_base, str):
        mount_base = None
    if not mount_base:
        cfg_mount_base = decypharr_cfg.get("mount_path")
        if isinstance(cfg_mount_base, str) and cfg_mount_base.strip():
            mount_base = cfg_mount_base.strip()
        else:
            mount_base = "/mnt/debrid/decypharr"
    if beta_branch_requested:
        return [mount_base]
    # New consolidated config uses top-level "mount" with a single mount_path
    # for both DFS and rclone modes. Legacy/stable configs may still carry a
    # stale top-level mount block while provider-specific debrid folders are the
    # true source for mount waits, so only treat it as consolidated when those
    # folder paths are not present.
    has_legacy_debrid_folders = any(
        isinstance(debrid, dict)
        and isinstance(debrid.get("folder"), str)
        and debrid.get("folder").strip()
        for debrid in debrids
    )
    if mount_mode in {"dfs", "rclone"} and not has_legacy_debrid_folders:
        return [mount_base] if mount_base else []
    if mount_mode in {"external_rclone", "none"}:
        return []

    mounts = set()
    for debrid in debrids:
        if not isinstance(debrid, dict):
            continue
        folder = debrid.get("folder")
        mount_path = _extract_decypharr_debrid_mount(folder, mount_base)
        if mount_path:
            mounts.add(mount_path)
        elif mount_base:
            debrid_name = debrid.get("name") or debrid.get("provider")
            if debrid_name:
                mounts.add(os.path.join(mount_base, str(debrid_name)))

    # For legacy non-consolidated mounts, infer provider paths from api_keys if
    # debrids[] has not been materialized yet.
    if not mounts and mount_base:
        for provider_name in (decypharr_cfg.get("api_keys") or {}).keys():
            if provider_name:
                mounts.add(os.path.join(mount_base, str(provider_name)))
    return sorted(mounts)


def _collect_mount_paths(config_manager) -> list[str]:
    from utils.infinidysk_v2_topology import is_v2, selected_topology, suppress_rclone

    mount_paths = set()
    infinidysk = config_manager.get("infinidysk", {}) or {}
    rclone_instances = config_manager.get("rclone", {}).get("instances", {}) or {}
    for instance in rclone_instances.values():
        if not isinstance(instance, dict) or not instance.get("enabled"):
            continue
        if suppress_rclone(infinidysk, instance):
            continue
        mount_dir = instance.get("mount_dir")
        mount_name = instance.get("mount_name")
        if mount_dir and mount_name:
            mount_paths.add(os.path.join(mount_dir, mount_name))

    if infinidysk.get("enabled") and is_v2(infinidysk):
        mount_paths.update(
            item["path"] for item in selected_topology(infinidysk, rclone_instances)
        )

    decypharr_cfg = config_manager.get("decypharr", {}) or {}
    mount_type = (decypharr_cfg.get("mount_type") or "").strip().lower()
    if decypharr_cfg.get("enabled") and mount_type in {"rclone", "dfs"}:
        decypharr_mounts = _collect_decypharr_mount_paths(decypharr_cfg)
        if decypharr_mounts:
            mount_paths.update(decypharr_mounts)
        else:
            mount_path = _read_decypharr_mount_path(decypharr_cfg)
            if mount_path:
                mount_paths.add(mount_path)

    return sorted(mount_paths)


def _merge_wait_for_mounts(config_obj: dict, mount_paths: list[str]) -> None:
    existing = config_obj.get("wait_for_mounts") or []
    merged = sorted(set(existing) | set(mount_paths))
    if merged:
        config_obj["wait_for_mounts"] = merged


def _set_wait_for_urls(config_obj: dict, wait_entries: list[dict]) -> None:
    existing = []
    seen = set()
    for entry in wait_entries:
        url = entry.get("url")
        if url and url not in seen:
            existing.append(entry)
            seen.add(url)
    if existing:
        config_obj["wait_for_url"] = existing
    else:
        config_obj.pop("wait_for_url", None)


def _apply_mount_waits(config_manager, mount_paths: list[str]) -> None:
    if not mount_paths:
        return
    mount_wait_keys = {
        "plex",
        "jellyfin",
        "emby",
        "silo",
    }
    for key in mount_wait_keys:
        cfg = config_manager.get(key, {})
        if not isinstance(cfg, dict):
            continue
        if "instances" in cfg and isinstance(cfg["instances"], dict):
            for inst in cfg["instances"].values():
                if isinstance(inst, dict) and inst.get("enabled"):
                    _merge_wait_for_mounts(inst, mount_paths)
        elif cfg.get("enabled"):
            _merge_wait_for_mounts(cfg, mount_paths)


def _collect_arr_ping_waits(config_manager) -> list[dict]:
    wait_entries = []
    for service in ("sonarr", "radarr", "lidarr", "sportarr", "whisparr"):
        instances = config_manager.get(service, {}).get("instances", {}) or {}
        for instance in instances.values():
            if not isinstance(instance, dict) or not instance.get("enabled"):
                continue
            port = instance.get("port")
            if not port:
                continue
            host = instance.get("host") or "127.0.0.1"
            base_url = instance.get("base_url") or instance.get("url_base") or ""
            if isinstance(base_url, str):
                base_url = base_url.strip()
                if base_url in ("", "/"):
                    base_url = ""
                else:
                    base_url = "/" + base_url.lstrip("/")
            else:
                base_url = ""
            wait_entries.append({"url": f"http://{host}:{port}{base_url}/ping"})
    return wait_entries


def _apply_prowlarr_waits(config_manager, wait_entries: list[dict]) -> None:
    if not wait_entries:
        return
    cfg = config_manager.get("prowlarr", {})
    if not isinstance(cfg, dict):
        return
    wait_urls = [entry.get("url") for entry in wait_entries if entry.get("url")]
    has_enabled = _service_has_enabled_instance(cfg)
    if wait_urls and has_enabled:
        logger.info(
            "Prowlarr will wait for Arr services to be ready: %s",
            ", ".join(wait_urls),
        )
    if not has_enabled:
        return

    if "instances" in cfg and isinstance(cfg["instances"], dict):
        for inst in cfg["instances"].values():
            if isinstance(inst, dict) and inst.get("enabled"):
                _set_wait_for_urls(inst, wait_entries)
    elif cfg.get("enabled"):
        _set_wait_for_urls(cfg, wait_entries)


def _build_plex_wait_entries(config_manager) -> list[dict]:
    plex_cfg = config_manager.get("plex", {}) or {}
    if not _service_has_enabled_instance(plex_cfg):
        return []
    plex_address = (config_manager.get("dumb", {}) or {}).get("plex_address") or ""
    plex_port = plex_cfg.get("port", 32400)
    base_url = ""
    if plex_address:
        parsed = urllib.parse.urlparse(plex_address)
        if parsed.scheme and parsed.hostname:
            host = parsed.hostname
            if parsed.port:
                base_url = f"{parsed.scheme}://{host}:{parsed.port}"
            else:
                base_url = f"{parsed.scheme}://{host}"
    if not base_url:
        base_url = f"http://127.0.0.1:{plex_port}"
    return [{"url": f"{base_url}/identity", "core_service": "plex"}]


def _build_media_wait_entries(config_manager) -> list[dict]:
    wait_entries = []
    plex_entries = _build_plex_wait_entries(config_manager)
    wait_entries.extend(plex_entries)
    for key in ("jellyfin", "emby", "silo"):
        cfg = config_manager.get(key, {}) or {}
        if not _service_has_enabled_instance(cfg):
            continue
        port = cfg.get("port")
        if not port:
            continue
        path = "/api/v1/ready" if key == "silo" else "/System/Info/Public"
        wait_entries.append(
            {"url": f"http://127.0.0.1:{port}{path}", "core_service": key}
        )
    return wait_entries


def _apply_waits_to_service(config_manager, key: str, wait_entries: list[dict]) -> None:
    if not wait_entries:
        return
    cfg = config_manager.get(key, {})
    if not isinstance(cfg, dict):
        return
    core_key = key.strip().lower()
    if "instances" in cfg and isinstance(cfg["instances"], dict):
        for inst in cfg["instances"].values():
            if isinstance(inst, dict) and inst.get("enabled"):
                inst_entries = wait_entries
                if core_key == "seerr":
                    core_services = get_core_services(inst)
                    if core_services:
                        inst_entries = [
                            entry
                            for entry in wait_entries
                            if entry.get("core_service") in core_services
                        ]
                _set_wait_for_urls(inst, inst_entries)
    elif cfg.get("enabled"):
        inst_entries = wait_entries
        if core_key == "seerr":
            core_services = get_core_services(cfg)
            if core_services:
                inst_entries = [
                    entry
                    for entry in wait_entries
                    if entry.get("core_service") in core_services
                ]
        _set_wait_for_urls(cfg, inst_entries)


def _collect_preinstall_targets(config_manager) -> list[tuple[str, str]]:
    targets = []
    for key, cfg in config_manager.config.items():
        if not isinstance(cfg, dict):
            continue
        if key == "cli_battery" and cli_battery_is_embedded(
            config_manager.get("cli_debrid", {}), cfg
        ):
            continue
        if key == "dumb":
            continue
        if "instances" in cfg and isinstance(cfg["instances"], dict):
            for inst_cfg in cfg["instances"].values():
                if isinstance(inst_cfg, dict) and inst_cfg.get("enabled"):
                    from utils.infinidysk_v2_topology import suppress_rclone

                    if key == "rclone" and suppress_rclone(
                        config_manager.get("infinidysk"), inst_cfg
                    ):
                        continue
                    process_name = inst_cfg.get("process_name")
                    if process_name:
                        targets.append((key, process_name))
            continue
        if cfg.get("enabled"):
            process_name = cfg.get("process_name")
            if process_name:
                targets.append((key, process_name))
    return targets


def _preinstall_enabled_services(process_handler, config_manager) -> dict[str, str]:
    recovered = vars(process_handler).get("recovered_provider_processes", ())
    targets = [
        (key, name)
        for key, name in _collect_preinstall_targets(config_manager)
        if name not in recovered
    ]
    if not targets:
        process_handler.preinstall_failures = {}
        process_handler.preinstall_complete = True
        return {}
    logger.info("Pre-installing enabled services before startup.")

    def _run_preinstall(key: str, name: str) -> None:
        if process_handler.shutting_down:
            return
        with process_handler.process_context(name):
            if key in {"pgadmin", "postgres"}:
                logger.info(
                    "Preinstall skip for %s; requires running dependency.", name
                )
                return
            logger.info("Preinstall start: %s", name)
            success, error = setup_project(process_handler, name, preinstall=True)
            if not success:
                raise RuntimeError(error)
            process_handler.preinstalled_processes.add(name)
            logger.info("Preinstall done: %s", name)

    failures, skipped_reason = run_migration_aware_preinstall(targets, _run_preinstall)
    process_handler.preinstall_failures = dict(failures)
    if skipped_reason:
        logger.warning(skipped_reason)
    for name, error in failures.items():
        logger.error("Pre-install failed for %s: %s", name, error)

    process_handler.preinstall_complete = True
    if failures:
        logger.warning(
            "Pre-install phase completed with %s failure(s). DUMB API and Frontend remain available; failed services will retry during service startup: %s",
            len(failures),
            ", ".join(sorted(failures)),
        )
    else:
        logger.info("Pre-install phase complete.")
    return failures


def _start_control_plane_and_preinstall(
    process_handler, updater, config_manager
) -> None:
    dumb_config = config_manager.get("dumb", {})
    api_config = dumb_config.get("api_service", {})

    def _start_api() -> None:
        start_fastapi_process()
        api_name = api_config.get("process_name", "DUMB API")
        process_handler.register_external_process(api_name, os.getpid())
        updater.start_api_update_monitor(api_name)

    frontend_config = dumb_config.get("frontend", {})

    def _start_frontend():
        from utils.infinidysk_v2_postgres import INFINIDYSK_V2_POSTGRES_MANAGER

        if not INFINIDYSK_V2_POSTGRES_MANAGER.has_blocking_job():
            return start_configured_process(frontend_config, updater, "frontend")
        # The active provider job blocks ordinary install/update admission,
        # but the installed dashboard is needed to review a pending switch.
        if (
            not frontend_config.get("enabled")
            or not frontend_entrypoint_exists(frontend_config)
            or any(
                frontend_config.get(key)
                for key in (
                    "wait_for_dir",
                    "wait_for_mounts",
                    "wait_for_tcp",
                    "wait_for_url",
                )
            )
        ):
            return False
        name = frontend_config["process_name"]
        return process_handler.start_prepared_process(name)[0]

    start_control_plane_before_preinstall(
        api_enabled=bool(api_config.get("enabled")),
        start_api=_start_api,
        frontend_config=frontend_config,
        start_frontend=_start_frontend,
        preinstall_services=lambda: _preinstall_enabled_services(
            process_handler, config_manager
        ),
        frontend_deferred=lambda reason: logger.info(
            "%s Deferring startup until after preinstall.", reason
        ),
        frontend_starting_early=lambda: logger.info(
            "Starting the installed DUMB Frontend before service preinstall."
        ),
    )


def _build_dependency_map(config_manager) -> dict[str, set[str]]:
    return build_conditional_dependency_map(lambda key: config_manager.get(key, {}))


def _start_processes_with_dependencies(
    process_handler, updater, config_manager, keys: list[str], dependency_map
) -> dict[str, str]:
    enabled = {
        key: _service_has_enabled_instance(config_manager.get(key, {})) for key in keys
    }
    pending = {key for key in keys if enabled.get(key)}
    deps = {
        key: {d for d in dependency_map.get(key, set()) if enabled.get(d)}
        for key in pending
    }

    def _start_key(key: str) -> bool:
        cfg = config_manager.get(key, {})
        recovered = vars(process_handler).get("recovered_provider_processes", ())
        if recovered:
            if key == "rclone":
                cfg = {
                    **cfg,
                    "instances": {
                        name: item
                        for name, item in cfg["instances"].items()
                        if item.get("process_name") not in recovered
                    },
                }
            elif (
                key in {"postgres", "infinidysk"}
                and cfg.get("process_name") in recovered
            ):
                if key == "infinidysk" and cfg.get("auto_update"):
                    updater.reschedule_auto_update(cfg["process_name"])
                return True
        if key == "aiostreams":
            if "postgres" in deps.get(key, set()) and "postgres" in failures:
                success, error = False, (
                    "DUMB-managed PostgreSQL failed to start; AIOStreams was not launched."
                )
            else:
                startup = (config_manager.get("dumb", {}) or {}).get(
                    "startup", {}
                ) or {}
                success, error = wait_for_managed_aiostreams_database(
                    cfg,
                    config_manager.get("postgres", {}),
                    lambda: process_handler.shutting_down,
                    timeout_seconds=startup.get("readiness_timeout_seconds", 300),
                )
            if not success:
                logger.error("AIOStreams database readiness failed: %s", error)
                if not process_handler.shutting_down:
                    process_handler.record_startup_failure(
                        cfg.get("process_name") or "AIOStreams", error
                    )
                return False
        return start_configured_process(cfg, updater, key)

    in_progress = {}
    completed = set()
    failures = {}
    with ThreadPoolExecutor() as executor:
        while pending or in_progress:
            if process_handler.shutting_down:
                for future in list(in_progress):
                    future.cancel()
                return failures
            ready = [key for key in list(pending) if deps.get(key, set()) <= completed]
            for key in ready:
                if process_handler.shutting_down:
                    break
                pending.remove(key)
                in_progress[executor.submit(_start_key, key)] = key

            if not in_progress:
                raise RuntimeError(
                    f"Dependency resolution stalled. Remaining: {sorted(pending)}"
                )

            done, _ = wait(in_progress.keys(), return_when=FIRST_COMPLETED)
            for future in done:
                key = in_progress.pop(future)
                try:
                    if not future.result():
                        failures[key] = (
                            "One or more configured processes failed to start."
                        )
                except Exception as e:
                    logger.error("Failed while starting %s: %s", key, e)
                    failures[key] = str(e)
                completed.add(key)
    return failures


def _collect_expected_process_names(config_manager, keys):
    names = []
    dumb_cfg = config_manager.get("dumb", {}) or {}
    for subkey in ("api_service", "frontend"):
        cfg = dumb_cfg.get(subkey, {}) or {}
        if cfg.get("enabled") and cfg.get("process_name"):
            names.append(cfg["process_name"])
    for key in keys:
        cfg = config_manager.get(key, {}) or {}
        if key == "cli_battery" and cli_battery_is_embedded(
            config_manager.get("cli_debrid", {}), cfg
        ):
            continue
        if "instances" in cfg and isinstance(cfg.get("instances"), dict):
            for instance in cfg["instances"].values():
                if (
                    isinstance(instance, dict)
                    and instance.get("enabled")
                    and instance.get("process_name")
                ):
                    from utils.infinidysk_v2_topology import suppress_rclone

                    if key == "rclone" and suppress_rclone(
                        config_manager.get("infinidysk", {}), instance
                    ):
                        continue
                    names.append(instance["process_name"])
        elif cfg.get("enabled") and cfg.get("process_name"):
            names.append(cfg["process_name"])
    return names


def _repair_boot_controller_state(config_manager):
    """Repair only known private controller trees before any app migration."""
    config_path = getattr(config_manager, "file_path", "/config/dumb_config.json")
    config_root = os.path.dirname(os.path.abspath(config_path))
    managed_uid, managed_gid = config_manager.get("puid"), config_manager.get("pgid")
    if any(type(value) is not int or value < 0 for value in (managed_uid, managed_gid)):
        return "Private controller state requires valid configured service UID/GID before recovery can continue."
    # The recovery-only API starts without the ordinary service chown pass.
    # Protect controller settings before either branch starts managed apps.
    if config_root == "/config":
        user_management.controller_storage.prepare_controller_storage(
            managed_uid, managed_gid
        )
    # InfiniDysk recovery inspection precedes create_system_user(), so legacy
    # service-owned journals must be repaired here, not during ordinary chown.
    success, migration_error = user_management.repair_infinidysk_v2_state(
        config_root, os.geteuid(), os.getegid(), managed_uid, managed_gid
    )
    installation_error = None if success else migration_error
    for name in sorted(user_management.PRIVATE_CONTROLLER_CONFIG_ENTRIES):
        directory = os.path.join(config_root, name)
        if not os.path.lexists(directory):
            continue
        success, error = user_management._repair_private_controller_tree(
            directory, os.geteuid(), os.getegid(), managed_uid, managed_gid
        )
        if not success:
            reason = error or "Private controller state ownership requires review."
            if name == "installation-backups":
                # A retained lease may be unreadable. Only this controller tree
                # owns installation-wide recovery and must hold all consumers.
                installation_error = reason
            else:
                # Setup and storage-registry state have their own strict API
                # readers. Do not turn an unavailable optional tool into a
                # global recovery mode, and still inspect installation state.
                logger.error(
                    "Private optional controller state %s is unavailable: %s",
                    name,
                    reason,
                )
                if name == "backup-storage":
                    from utils.backup_storage import get_backup_storage

                    get_backup_storage(config_manager).boot_error = reason
    return installation_error


def _initialize_installation_recovery(config_manager, process_handler):
    """Decide the boot branch before normal initialization can change appdata."""
    from utils.installation_backup import (
        get_installation_backup_manager,
        installation_backup_blocker,
    )

    controller = get_installation_backup_manager(config_manager, process_handler)
    try:
        error = _repair_boot_controller_state(config_manager)
        if error:
            controller.boot_error = error
            logger.error("%s", error)
        else:
            controller.initialize_controller()
    except Exception as error:
        # Recovery details and configuration values must not escape through logs.
        controller.boot_error = (
            "Installation recovery state could not be initialized. Preserve private "
            "state, review controller permissions and DUMB logs, then restart."
        )
        logger.error(
            "Installation recovery initialization failed (error_type=%s).",
            type(error).__name__,
        )
    hold = installation_backup_blocker()
    if hold:
        # Completing a recovery API action must not silently enable normal
        # mutations in a process that never initialized the normal workers.
        controller.boot_error = (
            controller.boot_error
            or "This controller started in installation recovery mode."
        ) + " Complete recovery, then restart DUMB before normal services resume."
    return controller, hold


def _major_migration_recovery_reason():
    """Inspect major-job recovery before account/alias setup can touch appdata."""
    try:
        from utils.infinidysk_migration_admission import (
            infinidysk_major_recovery_pending,
        )

        if infinidysk_major_recovery_pending():
            from utils.infinidysk_v2_migration import INFINIDYSK_V2_MIGRATION_MANAGER

            if (
                INFINIDYSK_V2_MIGRATION_MANAGER.has_prepared_job() is True
                and INFINIDYSK_V2_MIGRATION_MANAGER.has_recovery_pending_job() is False
            ):
                return {
                    "maintenance_kind": "infinidysk_prepared",
                    "message": "InfiniDysk 2 is prepared and waiting for your decision. Open its migration panel to activate the prepared installation or restore v1. Applications stay paused until you choose.",
                }
            return (
                "An interrupted InfiniDysk major migration needs review. Preserve "
                "the retained data, archive and job state. Use the job's offered "
                "recovery controls; an exposed generation 2 target may contain "
                "new writes and must not be automatically replaced with v1."
            )
    except Exception as error:
        logger.error(
            "InfiniDysk major recovery state could not be inspected (error_type=%s).",
            type(error).__name__,
        )
        return "InfiniDysk major recovery state is unavailable; review private job ownership before normal startup."
    return None


def _start_recovery_control_plane(
    process_handler,
    config_manager,
    reason,
    *,
    label="Installation recovery",
    maintenance_kind=None,
):
    """Serve recovery using installed artifacts; never install or configure apps."""
    dumb_config = config_manager.get("dumb", {}) or {}
    api_config = dumb_config.get("api_service", {}) or {}
    frontend_config = dumb_config.get("frontend", {}) or {}
    expected = []
    failures = {} if maintenance_kind == "infinidysk_prepared" else {label: reason}
    if api_config.get("enabled"):
        api_name = api_config.get("process_name") or "DUMB API"
        expected.append(api_name)
        try:
            start_fastapi_process()
            process_handler.register_external_process(api_name, os.getpid())
        except Exception as error:
            failures[api_name] = "Recovery API could not start; review DUMB logs."
            logger.error(
                "Recovery API startup failed (error_type=%s).", type(error).__name__
            )
    else:
        failures["DUMB API"] = (
            "The recovery API is disabled in the saved configuration."
        )
    if frontend_config.get("enabled"):
        frontend_name = frontend_config.get("process_name") or "DUMB Frontend"
        expected.append(frontend_name)
        if not frontend_entrypoint_exists(frontend_config):
            failures[frontend_name] = (
                "Installed frontend artifacts are missing. Recovery does not install "
                "or rebuild applications; use the authenticated recovery API."
            )
        elif any(
            frontend_config.get(key)
            for key in (
                "wait_for_dir",
                "wait_for_mounts",
                "wait_for_tcp",
                "wait_for_url",
            )
        ):
            failures[frontend_name] = (
                "The installed frontend has consumer readiness dependencies. Recovery "
                "does not start those consumers; use the authenticated recovery API."
            )
        else:
            # start_process normally calls setup_project. Only this existing
            # frontend is marked prepared; saved update/source selectors stay intact.
            with process_handler.setup_tracker_lock:
                process_handler.setup_tracker.add(frontend_name)
            success, _error = process_handler.start_process(
                frontend_name,
                config_dir=frontend_config.get("config_dir"),
                command=frontend_config.get("command"),
                suppress_logging=frontend_config.get("suppress_logging", False),
                env=frontend_config.get("env"),
            )
            if not success:
                failures[frontend_name] = (
                    "Installed recovery frontend could not start; review DUMB logs."
                )
    else:
        failures["DUMB Frontend"] = (
            "The recovery frontend is disabled in the saved configuration."
        )
    process_handler.set_startup_expected_services(expected)
    if maintenance_kind == "infinidysk_prepared":
        process_handler.set_recovery_required(
            failures, maintenance_kind=maintenance_kind
        )
    else:
        process_handler.set_recovery_required(failures)
    logger.warning(
        "%s requires attention. The recovery API and installed frontend "
        "were requested. Complete recovery, then restart DUMB; normal "
        "service startup remains paused.",
        label,
    )


def main():
    log_ascii_art()

    process_handler = ProcessHandler(logger)
    updater = Update(process_handler)
    metrics_manager = ConnectionManager()
    status_manager = ConnectionManager()

    installation_backups, recovery_hold = _initialize_installation_recovery(
        config, process_handler
    )
    major_recovery = None if recovery_hold else _major_migration_recovery_reason()
    recovery_hold = recovery_hold or major_recovery
    if not recovery_hold:
        # Apply an explicit image-source sync only after installation/migration
        # recovery has been checked and before normal workers or services start.
        sync_frontend_source_from_image(config, logger=logger)
    initialize_dependencies(
        process_handler=process_handler,
        updater=updater,
        websocket_manager=websocket_manager,
        metrics_manager=metrics_manager,
        status_manager=status_manager,
        logger=logger,
        recovery_only=bool(recovery_hold),
    )
    if recovery_hold:
        if major_recovery:
            _start_recovery_control_plane(
                process_handler,
                config,
                (
                    major_recovery["message"]
                    if isinstance(major_recovery, dict)
                    else major_recovery
                ),
                label="InfiniDysk migration recovery",
                **(
                    {"maintenance_kind": major_recovery["maintenance_kind"]}
                    if isinstance(major_recovery, dict)
                    else {}
                ),
            )
        else:
            _start_recovery_control_plane(
                process_handler, config, installation_backups.boot_error
            )
        threading.Event().wait()
        return

    process_handler.start_auto_restart_monitor()
    process_handler.set_startup_phase("initializing")

    try:
        user_management.create_system_user()
    except Exception as e:
        logger.error(f"An error occurred while creating system user: {e}")
        process_handler.shutdown(exit_code=1)

    if ensure_metrics_postgres_config(config):
        config.save_config()
        logger.info("Enabled PostgreSQL and registered the metrics history database.")

    try:
        if configure_chaptarr_postgres_runtime(config):
            config.save_config()
    except ChaptarrPostgresError as error:
        logger.error("Chaptarr managed PostgreSQL preparation refused: %s", error)
    try:
        configure_cleanuparr_postgres_runtime(config)
    except (ValueError, OSError) as error:
        logger.error("Cleanuparr managed PostgreSQL preparation refused: %s", error)
    postgres_config = config.get("postgres", {}) or {}
    if postgres_config.get("enabled"):
        success, error = stop_existing_postgres_for_data_directory(
            postgres_config.get("config_dir", "/postgres_data"),
            postgres_config.get("user", "DUMB"),
        )
        if not success:
            logger.error("PostgreSQL startup safety check failed: %s", error)
            process_handler.shutdown(exit_code=1)

    _apply_global_port_reservations(config)
    mount_paths = _collect_mount_paths(config)
    _apply_mount_waits(config, mount_paths)
    _apply_prowlarr_waits(config, _collect_arr_ping_waits(config))
    _apply_waits_to_service(config, "tautulli", _build_plex_wait_entries(config))
    _apply_waits_to_service(config, "seerr", _build_media_wait_entries(config))
    if configure_arr_postgres_runtime(config):
        config.save_config()
    if configure_service_postgres_runtime(config, allow_offline_authorization=True):
        config.save_config()
    # An operator may have switched in InfiniDysk after the last copy poll.
    # Verify that chain before the frontend, ordinary
    # preinstall or independent consumer workers encounter the migration fence.
    from utils.infinidysk_v2_postgres_startup import resume_external_cutover

    try:
        process_handler.recovered_provider_processes = resume_external_cutover(
            process_handler, config
        )
    except Exception as error:
        logger.error(
            "Native PostgreSQL startup verification failed (error_type=%s).",
            type(error).__name__,
        )
        _start_recovery_control_plane(
            process_handler,
            config,
            "InfiniDysk database recovery could not be verified. Keep both databases "
            "and recovery files. Do not repeat the transfer or switch. Check the provider, "
            "database target and mount. After correcting a startup problem, restart DUMB "
            "once to retry verification. If still blocked, seek help before changing data.",
            label="InfiniDysk database recovery",
        )
        threading.Event().wait()
        return

    installation_backups.start_scheduler()
    try:
        process_handler.set_startup_phase("preinstalling")
        _start_control_plane_and_preinstall(process_handler, updater, config)
    except Exception:
        process_handler.shutdown(exit_code=1)

    def metrics_history_worker():
        def _get_metrics_cfg():
            cfg_root = config.config if hasattr(config, "config") else config
            return (cfg_root.get("dumb", {}) or {}).get("metrics", {})

        from utils.dependencies import (
            get_metrics_collector,
            get_metrics_history_manager,
        )

        from utils.installation_backup import installation_persistence_work

        collector = get_metrics_collector()
        history_manager = get_metrics_history_manager()
        while True:
            try:
                metrics_cfg = _get_metrics_cfg()
                enabled = metrics_cfg.get("history_enabled", True)
                interval = metrics_cfg.get("history_interval_sec", 5)

                try:
                    interval = float(interval)
                except (TypeError, ValueError):
                    interval = 5.0
                interval = max(0.5, interval)

                if enabled:
                    with installation_persistence_work(
                        "Metrics history persistence"
                    ) as admitted:
                        if admitted:
                            snapshot = collector.snapshot(
                                database_details=False, database_refresh=True
                            )
                            history_manager.write(snapshot)
            except Exception as e:
                logger.error(f"Metrics history worker error: {e}")
            time.sleep(interval)

    try:
        grouped_keys = [
            "traefik",
            "zurg",
            "radarr",
            "sonarr",
            "sportarr",
            "lidarr",
            "whisparr",
            "prowlarr",
            "neutarr",
            "cleanuparr",
            "profilarr",
            "decypharr",
            "infinidysk",
            "altmount",
            "rclone",
            "postgres",
            "authelia",
            "traefik_proxy_admin",
            "pgadmin",
            "zilean",
            "phalanx_db",
            "cli_debrid",
            "cli_battery",
            "riven_backend",
            "riven_frontend",
            "plex",
            "jellyfin",
            "emby",
            "silo",
            "tautulli",
            "seerr",
            "bazarr",
            "pulsarr",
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
        process_handler.set_startup_expected_services(
            _collect_expected_process_names(config, grouped_keys)
        )
        process_handler.set_startup_phase("starting_services")
        _migrate_huntarr_to_neutarr(config)
        _enable_neutarr_if_needed(config)
        dependency_map = _build_dependency_map(config)
        startup_errors = _start_processes_with_dependencies(
            process_handler, updater, config, grouped_keys, dependency_map
        )
        process_handler.set_startup_phase("stabilizing")
        startup_cfg = (config.get("dumb", {}) or {}).get("startup", {}) or {}
        readiness_failures = process_handler.wait_for_startup_readiness(
            timeout_seconds=startup_cfg.get("readiness_timeout_seconds", 300),
            poll_interval_seconds=startup_cfg.get("readiness_poll_interval_seconds", 5),
            stabilization_seconds=startup_cfg.get("stabilization_seconds", 15),
        )
        startup_failures = dict(readiness_failures)
        if startup_errors:
            logger.warning(
                "Service launch reported errors before readiness evaluation: %s",
                startup_errors,
            )
        startup_status = process_handler.complete_startup(startup_failures)
        from utils.chaptarr_connections import schedule_book_setup

        schedule_book_setup(config, process_handler, logger)
        if startup_failures:
            failed_services = sorted(startup_failures)
            logger.warning(
                "DUMB startup reached its readiness deadline with %s degraded service(s): %s",
                len(failed_services),
                ", ".join(failed_services),
            )
            notify_event(
                "dumb.startup.degraded",
                "critical",
                "DUMB startup completed with degraded services",
                "The control plane remains available. Review these services: "
                + ", ".join(failed_services),
                metadata={
                    "failed_services": failed_services,
                    "failures": startup_failures,
                },
            )
            for process_name, reason in startup_failures.items():
                process_handler._maybe_schedule_restart(
                    process_name, f"Startup readiness failed: {reason}"
                )
        else:
            # A migration requiring a controller restart keeps its fixed
            # preparation release until all startup readiness checks pass.
            try:
                updater.release_completed_native_migration()
            except Exception:
                logger.warning(
                    "Native InfiniDysk update selection still needs review after startup.",
                    exc_info=True,
                )
            logger.info(
                "DUMB startup is ready after %.1f seconds.",
                startup_status["completed_at"] - startup_status["started_at"],
            )
            notify_event(
                "dumb.startup.ready",
                "success",
                "DUMB startup is ready",
                "All enabled services passed startup readiness checks.",
            )

    except Exception as e:
        logger.error(e)
        process_handler.complete_startup({"DUMB": str(e)})
        notify_event(
            "dumb.startup.degraded",
            "critical",
            "DUMB startup completed with degraded services",
            "Startup orchestration failed. The control plane remains available; review DUMB logs.",
            metadata={"failed_services": ["DUMB"]},
        )

    process_handler.start_startup_readiness_monitor()
    start_ffprobe_monitor(process_handler, logger)

    def healthcheck():
        time.sleep(60)
        while True:
            time.sleep(10)
            try:
                result = _run_healthcheck_once()
                if not result:
                    continue
                if result.stderr:
                    logger.error(result.stderr.strip())
            except Exception as e:
                logger.error("Error running healthcheck.py: %s", e)
            time.sleep(50)

    thread = threading.Thread(target=healthcheck, daemon=True)
    thread.start()

    metrics_thread = threading.Thread(target=metrics_history_worker, daemon=True)
    metrics_thread.start()

    plex_cfg = config.get("plex", {}) or {}
    if plex_cfg.get("dbrepair", {}).get("enabled"):
        start_plex_dbrepair_worker()

    if config.get("seerr_sync", {}).get("enabled"):
        start_seerr_sync_service()

    threading.Event().wait()


if __name__ == "__main__":
    main()
