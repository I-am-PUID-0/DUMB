from utils.config_loader import CONFIG_MANAGER
from utils.download import Downloader
from utils.global_logger import logger
from utils.versions import Versions
from utils.standalone_runtime import (
    StandaloneRuntimeError,
    _identity,
    install_native_release,
    install_uncached_native,
    read_native_marker,
    read_native_version_marker,
    write_native_marker,
)
from typing import Any, Dict, List, Optional, Tuple
from pathlib import Path
import copy, os, re, shlex, shutil, tempfile, threading, yaml
import hashlib
import json
from urllib.parse import urlparse
from ruamel.yaml import YAML

UI_SERVICE_DEFS = [
    {
        "name": "dumb_api_service",
        "config_key": "dumb",
        "subkey": "api_service",
        "path": "/scalar",
    },
    {"name": "cli_debrid", "config_key": "cli_debrid"},
    {"name": "cli_battery", "config_key": "cli_battery"},
    {"name": "decypharr", "config_key": "decypharr"},
    {"name": "infinidysk", "config_key": "infinidysk"},
    {
        "name": "emby",
        "config_key": "emby",
        "path": "/web/index.html",
        "path_prefix": "/web",
    },
    {
        "name": "jellyfin",
        "config_key": "jellyfin",
        "path": "/web/index.html",
        "path_prefix": "/web",
    },
    {"name": "silo", "config_key": "silo"},
    {"name": "sportarr", "config_key": "sportarr"},
    {"name": "lidarr", "config_key": "lidarr"},
    {"name": "plex", "config_key": "plex", "path": "/web/index.html"},
    {"name": "tautulli", "config_key": "tautulli"},
    {"name": "bazarr", "config_key": "bazarr"},
    {"name": "neutarr", "config_key": "neutarr"},
    {
        "name": "cleanuparr",
        "config_key": "cleanuparr",
        "path": "/cleanuparr/",
        "path_prefix": "/cleanuparr",
    },
    {"name": "seerr", "config_key": "seerr"},
    {"name": "profilarr", "config_key": "profilarr"},
    {"name": "pulsarr", "config_key": "pulsarr"},
    {"name": "maintainerr", "config_key": "maintainerr"},
    {"name": "aiostreams", "config_key": "aiostreams"},
    {
        "name": "audiobookshelf",
        "config_key": "audiobookshelf",
        "path": "/audiobookshelf/",
    },
    {
        "name": "navidrome",
        "config_key": "navidrome",
        "path_prefix": "/navidrome",
    },
    {
        "name": "kavita",
        "config_key": "kavita",
        "path_prefix": "/kavita",
    },
    {"name": "chaptarr", "config_key": "chaptarr", "path": "/chaptarr/"},
    {"name": "sabnzbd", "config_key": "sabnzbd", "path": "/sabnzbd/"},
    {"name": "mediastorm", "config_key": "mediastorm", "path": "/admin"},
    {"name": "authelia", "config_key": "authelia"},
    {"name": "altmount", "config_key": "altmount"},
    {"name": "pgadmin4", "config_key": "pgadmin"},
    {"name": "prowlarr", "config_key": "prowlarr"},
    {"name": "riven_backend", "config_key": "riven_backend", "path": "/scalar"},
    {"name": "riven_frontend", "config_key": "riven_frontend"},
    {"name": "radarr", "config_key": "radarr"},
    {"name": "sonarr", "config_key": "sonarr"},
    {"name": "whisparr", "config_key": "whisparr"},
    {"name": "zilean", "config_key": "zilean"},
    {"name": "zurg", "config_key": "zurg"},
    {
        "name": "traefik",
        "config_key": "traefik",
        "path": "/dashboard/",
        "path_prefix": "/dashboard",
        "internal_service": "api@internal",
    },
    {"name": "traefik_proxy_admin", "config_key": "traefik_proxy_admin"},
]

_downloader = Downloader()
_versions = Versions()
_TRAEFIK_SETUP_LOCK = threading.RLock()


def _get_traefik_config() -> Dict[str, Any]:
    return CONFIG_MANAGER.get("traefik") or {}


def get_traefik_config_dir() -> Path:
    config = _get_traefik_config()
    config_dir = config.get("config_dir")
    if config_dir:
        return Path(config_dir)
    config_file = config.get("config_file")
    if config_file:
        return Path(config_file).parent
    raise RuntimeError("Traefik config_dir/config_file is not configured.")


def get_traefik_bin() -> str:
    config = _get_traefik_config()
    command = config.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    if isinstance(command, list) and command:
        return command[0]
    raise RuntimeError("Traefik command is not configured.")


def get_traefik_config_file() -> Path:
    config = _get_traefik_config()
    config_file = config.get("config_file")
    if config_file:
        return Path(config_file)
    return get_traefik_config_dir() / "traefik.yml"


def get_traefik_dynamic_config_dir() -> Path:
    return get_traefik_config_dir() / "dynamic"


def _get_traefik_version_stamps() -> Tuple[str, str]:
    traefik_bin = get_traefik_bin()
    config_dir = get_traefik_config_dir()
    bin_stamp = os.path.join(os.path.dirname(traefik_bin), "VERSION")
    config_stamp = os.path.join(str(config_dir), "traefik.version")
    return bin_stamp, config_stamp


def _normalize_version(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    value = str(value).strip()
    if not value:
        return None
    value = value.lower()
    if not value.startswith("v"):
        value = f"v{value}"
    return value


def _parse_entrypoint_port(address: str, fallback: int) -> int:
    match = re.search(r":(\d+)$", str(address).strip())
    if not match:
        return fallback
    try:
        return int(match.group(1))
    except ValueError:
        return fallback


def _entrypoint_address_with_port(address: object, port: int) -> str:
    value = str(address or "").strip()
    match = re.search(r":\d+$", value)
    if match:
        return f"{value[: match.start()]}:{port}"
    return f":{port}"


def synchronize_traefik_web_port(config: dict) -> tuple[int, bool]:
    """Keep the generic service port and Traefik web entrypoint aligned."""
    entrypoints = config.get("entrypoints")
    if not isinstance(entrypoints, dict):
        entrypoints = {}
        config["entrypoints"] = entrypoints
    web = entrypoints.get("web")
    if not isinstance(web, dict):
        web = {}
        entrypoints["web"] = web

    configured_port = config.get("port")
    if not isinstance(configured_port, int) or configured_port <= 0:
        configured_port = _parse_entrypoint_port(web.get("address", ":18080"), 18080)

    expected_address = _entrypoint_address_with_port(
        web.get("address", ":18080"), configured_port
    )
    changed = (
        config.get("port") != configured_port or web.get("address") != expected_address
    )
    config["port"] = configured_port
    web["address"] = expected_address
    return configured_port, changed


def get_traefik_proxy_url(config: dict) -> str:
    """Return the in-container URL consumers should use for Traefik's web entrypoint."""
    port, _ = synchronize_traefik_web_port(config)
    address = str(
        config.get("entrypoints", {}).get("web", {}).get("address", "")
    ).strip()
    host = address.rsplit(":", 1)[0].strip("[]") if ":" in address else ""
    if host.casefold() in {"", "*", "0.0.0.0", "::"}:
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}"


def _prepare_entrypoints(configured: object) -> Dict[str, Any]:
    """Return static entrypoints with the minimum Nuxt/Vite path compatibility."""
    entrypoints = (
        copy.deepcopy(configured)
        if isinstance(configured, dict)
        else {"web": {"address": ":18080"}}
    )
    web = entrypoints.setdefault("web", {"address": ":18080"})
    if not isinstance(web, dict):
        web = {"address": ":18080"}
        entrypoints["web"] = web
    http = web.setdefault("http", {})
    if not isinstance(http, dict):
        http = {}
        web["http"] = http
    encoded_characters = http.setdefault("encodedCharacters", {})
    if not isinstance(encoded_characters, dict):
        encoded_characters = {}
        http["encodedCharacters"] = encoded_characters
    encoded_characters.setdefault("allowEncodedSlash", True)
    return entrypoints


def ensure_traefik_config() -> None:
    """Ensure the Traefik config directories exist."""
    get_traefik_config_dir().mkdir(parents=True, exist_ok=True)
    get_traefik_dynamic_config_dir().mkdir(parents=True, exist_ok=True)


def _ensure_traefik_tree_accessible(*paths: str) -> None:
    uid = CONFIG_MANAGER.get("puid")
    gid = CONFIG_MANAGER.get("pgid")
    if uid is None or gid is None:
        return
    for raw_path in paths:
        if not raw_path:
            continue
        root = Path(raw_path)
        if not root.exists():
            continue
        try:
            os.chown(root, uid, gid)
            if root.is_dir():
                root.chmod(root.stat().st_mode | 0o700)
        except OSError as exc:
            logger.debug("Skipping ownership update for %s: %s", root, exc)
        if not root.is_dir():
            continue
        for current_root, dirs, files in os.walk(root):
            current = Path(current_root)
            try:
                os.chown(current, uid, gid)
                current.chmod(current.stat().st_mode | 0o700)
            except OSError as exc:
                logger.debug("Skipping ownership update for %s: %s", current, exc)
            for name in dirs + files:
                item = current / name
                try:
                    os.chown(item, uid, gid)
                    if item.is_dir():
                        item.chmod(item.stat().st_mode | 0o700)
                    else:
                        item.chmod(item.stat().st_mode | 0o644)
                except OSError as exc:
                    logger.debug("Skipping ownership update for %s: %s", item, exc)


def _resolve_ui_service(service_def: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Resolve service definition to actual services. Returns a list to support multiple instances."""
    config_key = service_def["config_key"]
    subkey = service_def.get("subkey")
    config = CONFIG_MANAGER.config
    internal_service = service_def.get("internal_service")

    if config_key == "traefik":
        traefik_cfg = config.get("traefik", {})
        entrypoints = traefik_cfg.get("entrypoints", {})
        web_address = entrypoints.get("web", {}).get("address", ":18080")
        configured_port = traefik_cfg.get("port")
        fallback = configured_port if isinstance(configured_port, int) else 18080
        web_port = (
            configured_port
            if isinstance(configured_port, int) and configured_port > 0
            else _parse_entrypoint_port(web_address, fallback=fallback)
        )
        return [
            {
                "name": service_def["name"],
                "process_name": "Traefik",
                "config_key": config_key,
                "host": "127.0.0.1",
                "port": web_port + 1,
                "path": service_def.get("path", ""),
                "path_prefix": service_def.get("path_prefix", ""),
                "internal_service": internal_service,
            }
        ]

    if config_key == "dumb" and subkey:
        cfg = config.get("dumb", {}).get(subkey, {})
        if not cfg.get("enabled"):
            return []
        host = cfg.get("host", "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return [
            {
                "name": service_def["name"],
                "process_name": cfg.get("process_name", service_def["name"]),
                "config_key": config_key,
                "host": host,
                "port": cfg.get("port"),
                "path": service_def.get("path", ""),
                "path_prefix": service_def.get("path_prefix", ""),
                "internal_service": internal_service,
            }
        ]

    cfg = config.get(config_key, {})
    if not isinstance(cfg, dict):
        return []

    # Handle multiple instances
    if "instances" in cfg and isinstance(cfg["instances"], dict):
        services = []
        for instance_cfg in cfg["instances"].values():
            if instance_cfg.get("enabled") and "port" in instance_cfg:
                host = instance_cfg.get("host", cfg.get("host", "127.0.0.1"))
                if host in ("0.0.0.0", "::"):
                    host = "127.0.0.1"
                # Use process_name from instance config, which includes instance name
                process_name = instance_cfg.get("process_name", service_def["name"])
                services.append(
                    {
                        "name": process_name,  # Use full process name (e.g., "Sonarr InfiniDysk")
                        "process_name": process_name,
                        "config_key": config_key,  # This is the service type (e.g., "sonarr")
                        "host": host,
                        "port": instance_cfg.get("port"),
                        "path": service_def.get("path", ""),
                        "path_prefix": service_def.get("path_prefix", ""),
                        "internal_service": internal_service,
                    }
                )
        return services

    # Handle single instance (no instances key)
    if not cfg.get("enabled"):
        return []

    host = cfg.get("host", "127.0.0.1")
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    if config_key == "infinidysk":
        port = cfg.get("frontend_port")
        if not port:
            return []
    else:
        port = cfg.get("port")
        if not port:
            return []
    service = {
        "name": service_def["name"],
        "process_name": cfg.get("process_name", service_def["name"]),
        "config_key": config_key,
        "host": host,
        "port": port,
        "path": service_def.get("path", ""),
        "path_prefix": service_def.get("path_prefix", ""),
        "internal_service": internal_service,
    }
    if config_key == "authelia":
        service["public_url"] = str(cfg.get("public_url") or "").strip()
    if config_key == "infinidysk":
        service["runtime_generation"] = str(cfg.get("runtime_generation") or "1")
        if service["runtime_generation"] == "2":
            service["embedded_ui_protocol"] = 1
        direct_url_template = cfg.get("direct_url")
        if direct_url_template:
            service["direct_url"] = direct_url_template.format_map(
                {"frontend_port": port, "port": port}
            )
            service["direct_url_locked"] = True
        else:
            service["direct_url"] = f"http://{host}:{port}/"
    return [service]


def build_ui_services() -> List[Dict[str, Any]]:
    services = []
    for service_def in UI_SERVICE_DEFS:
        resolved_services = _resolve_ui_service(service_def)
        for resolved in resolved_services:
            if resolved.get("port"):
                services.append(resolved)
    return services


def _sanitize_service_name(name: str) -> str:
    """Sanitize service name for use in URLs and routing.

    Replaces spaces and forward slashes with underscores, then lowercases.
    This ensures the name is URL-safe and consistent across all uses.
    """
    return name.replace(" ", "_").replace("/", "_").lower()


def generate_traefik_config(services: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Generate a Traefik dynamic configuration for detected services."""
    traefik_config = {"http": {"routers": {}, "services": {}, "middlewares": {}}}

    traefik_config["http"]["middlewares"]["ui_frame_headers"] = {
        "headers": {
            "customResponseHeaders": {
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "frame-ancestors 'self'",
            }
        }
    }

    for service in services:
        service_name = _sanitize_service_name(service["name"])
        host = service["host"]
        port = service["port"]
        path = service.get("path", "")
        path_prefix = service.get("path_prefix", "")
        internal_service = service.get("internal_service")

        router_name = f"{service_name}_router"
        service_entry = f"{service_name}_service"
        strip_middleware = f"{service_name}_strip"

        if not internal_service:
            traefik_config["http"]["services"][service_entry] = {
                "loadBalancer": {"servers": [{"url": f"http://{host}:{port}"}]}
            }

        root_path = f"/service/ui/{service_name}"

        traefik_config["http"]["middlewares"][strip_middleware] = {
            "stripPrefix": {"prefixes": [root_path]}
        }

        middlewares = [strip_middleware]
        add_prefix_middleware = None

        if service_name == "authelia":
            public_url = str(service.get("public_url") or "").strip()
            parsed_public_url = urlparse(public_url)
            public_host = parsed_public_url.hostname
            if parsed_public_url.scheme == "https" and public_host:
                origin_middleware = f"{service_name}_public_origin"
                traefik_config["http"]["middlewares"][origin_middleware] = {
                    "headers": {
                        "customRequestHeaders": {
                            "X-Forwarded-Host": public_host,
                            "X-Forwarded-Proto": "https",
                            "X-Forwarded-Ssl": "on",
                        }
                    }
                }
                middlewares.append(origin_middleware)

        # Add the root path replacement first (before prefix middleware)
        # This ensures /$ gets replaced with /web/index.html before the prefix middleware runs
        if path:
            replace_middleware = f"{service_name}_replace"
            traefik_config["http"]["middlewares"][replace_middleware] = {
                "replacePathRegex": {"regex": r"^/?$", "replacement": path}
            }
            middlewares.append(replace_middleware)

        # For Emby/Jellyfin, add middleware to handle various paths
        if service_name in ("emby", "jellyfin") and path_prefix:
            # Handle /index.html -> /web/index.html
            index_redirect = f"{service_name}_index_redirect"
            traefik_config["http"]["middlewares"][index_redirect] = {
                "replacePathRegex": {
                    "regex": r"^/index\.html",
                    "replacement": f"{path_prefix}/index.html",
                }
            }
            middlewares.append(index_redirect)

            # Catch-all: prepend /web/ to any path that doesn't already start with /web/, /emby/, or /jellyfin/
            # We can't use negative lookahead (?!...) because Go regex doesn't support it
            # Instead, we'll use multiple middlewares to handle specific patterns

            # First, handle paths starting with /wizard/, /strings/, /scripts/, /lib/, /assets/, /fonts/, /images/, /css/, /js/
            # These are common Emby/Jellyfin directories that need /web/ prepended
            web_dirs = f"{service_name}_web_dirs"
            traefik_config["http"]["middlewares"][web_dirs] = {
                "replacePathRegex": {
                    "regex": r"^/(wizard|strings|scripts|lib|assets|fonts|images|css|js|sw\.js)(.*)",
                    "replacement": f"{path_prefix}/$1$2",
                }
            }
            middlewares.append(web_dirs)

        if path_prefix:
            replace_all_middleware = f"{service_name}_prefix"
            prefix_clean = path_prefix.strip("/")
            # Skip prefix middleware for services where path already handles routing
            # Emby/Jellyfin use path_prefix="/web" but path="/web/index.html" handles root
            # The negative lookahead regex isn't supported by Go regex engine
            if service.get("config_key") in {"cleanuparr", "navidrome", "kavita"}:
                # Normalize an already-prefixed path before adding the native
                # base exactly once. Both rules use Go/RE2-compatible syntax.
                normalize_base = f"{service_name}_native_base"
                traefik_config["http"]["middlewares"][normalize_base] = {
                    "replacePathRegex": {
                        "regex": rf"^/{re.escape(prefix_clean)}(/|$)",
                        "replacement": "/",
                    }
                }
                traefik_config["http"]["middlewares"][replace_all_middleware] = {
                    "addPrefix": {"prefix": f"/{prefix_clean}"}
                }
                middlewares.extend([normalize_base, replace_all_middleware])
            elif service_name in ("traefik", "emby", "jellyfin"):
                add_prefix_middleware = None
            else:
                regex = rf"^/(?!{prefix_clean}(?:/|$))(.*)"
                replacement = f"/{prefix_clean}/$1"
                traefik_config["http"]["middlewares"][replace_all_middleware] = {
                    "replacePathRegex": {"regex": regex, "replacement": replacement}
                }
                middlewares.append(replace_all_middleware)

        # The native adapter preserves and narrowly adjusts InfiniDysk's own
        # CSP. Do not replace its script/form policy at the internal proxy.
        if not (
            service.get("config_key") == "infinidysk"
            and service.get("runtime_generation") == "2"
        ):
            middlewares.append("ui_frame_headers")

        if service_name == "traefik":
            traefik_config["http"]["routers"][router_name] = {
                "entryPoints": ["web"],
                "rule": f"Path(`{root_path}`) || PathPrefix(`{root_path}/`)",
                "service": internal_service or service_entry,
                "middlewares": middlewares,
                "priority": 1,
            }

            api_router = f"{service_name}_api_router"
            dashboard_router = f"{service_name}_dashboard_router"
            base_middlewares = [strip_middleware, "ui_frame_headers"]
            if path:
                base_middlewares.append(replace_middleware)

            traefik_config["http"]["routers"][api_router] = {
                "entryPoints": ["web"],
                "rule": f"PathPrefix(`{root_path}/api`)",
                "service": internal_service or service_entry,
                "middlewares": base_middlewares,
                "priority": 1000,
            }
            traefik_config["http"]["routers"][dashboard_router] = {
                "entryPoints": ["web"],
                "rule": f"PathPrefix(`{root_path}/dashboard`)",
                "service": internal_service or service_entry,
                "middlewares": base_middlewares,
                "priority": 900,
            }

            assets_router = f"{service_name}_assets_router"
            assets_rewrite = f"{service_name}_assets_rewrite"
            traefik_config["http"]["middlewares"][assets_rewrite] = {
                "replacePathRegex": {
                    "regex": r"^/assets/(.*)",
                    "replacement": r"/dashboard/assets/$1",
                }
            }
            traefik_config["http"]["routers"][assets_router] = {
                "entryPoints": ["web"],
                "rule": f"PathPrefix(`{root_path}/assets/`)",
                "priority": 1000,
                "service": internal_service or service_entry,
                "middlewares": [strip_middleware, assets_rewrite, "ui_frame_headers"],
            }
        else:
            traefik_config["http"]["routers"][router_name] = {
                "entryPoints": ["web"],
                "rule": f"Path(`{root_path}`) || PathPrefix(`{root_path}/`)",
                "service": internal_service or service_entry,
                "middlewares": middlewares,
            }
            if service_name == "infinidysk":
                referer_router = f"{service_name}_referer_router"
                traefik_config["http"]["routers"][referer_router] = {
                    "entryPoints": ["web"],
                    "rule": (
                        # Use HeaderRegexp (not HeadersRegexp) - correct Traefik v2+ syntax
                        # Match requests with Referer containing the InfiniDysk UI path.
                        # And PathPrefix to catch root-relative requests from InfiniDysk UI
                        f"HeaderRegexp(`Referer`, `.*\\/ui\\/{service_name}.*`) && "
                        "PathPrefix(`/`)"
                    ),
                    "priority": 2000,
                    "service": internal_service or service_entry,
                    "middlewares": middlewares,
                }

    return traefik_config


def write_traefik_config(path: Path, config: Dict[str, Any]) -> None:
    """Write Traefik config atomically to avoid empty/partial reads."""
    path.parent.mkdir(parents=True, exist_ok=True)
    yaml_safe = YAML(typ="safe")
    yaml_safe.default_flow_style = False
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent), text=True
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w") as file:
            yaml_safe.dump(config, file)
            file.flush()
            os.fsync(file.fileno())
        uid = CONFIG_MANAGER.get("puid")
        gid = CONFIG_MANAGER.get("pgid")
        if uid is not None and gid is not None:
            os.chown(temp_path, uid, gid)
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, path)
        if uid is not None and gid is not None:
            os.chown(path, uid, gid)
        os.chmod(path, 0o644)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def ensure_ui_services_config(config_dir: str) -> List[Dict[str, Any]]:
    ensure_traefik_config()
    services = build_ui_services()
    base_dir = Path(config_dir)
    dynamic_dir = get_traefik_dynamic_config_dir()
    for legacy_name in ("services.json", "services.yaml"):
        legacy_path = base_dir / legacy_name
        if legacy_path.exists() and legacy_path.parent != dynamic_dir:
            legacy_path.unlink()
    traefik_config_path = dynamic_dir / "services.yaml"
    write_traefik_config(traefik_config_path, generate_traefik_config(services))
    return services


def _read_traefik_version_stamp() -> Optional[str]:
    for path in _get_traefik_version_stamps():
        if os.path.exists(path):
            try:
                data = read_native_version_marker(path)
                if data:
                    return data
            except Exception:
                continue
    return None


def _write_traefik_version_stamp(version: Optional[str]) -> None:
    if not version:
        return
    for path in _get_traefik_version_stamps():
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write_native_marker(path, version)
        except Exception:
            logger.debug("Failed to write Traefik version stamp to %s.", path)


def _current_traefik_version() -> Optional[str]:
    # Legacy stamps are selection hints, never controller executable authority.
    return _read_traefik_version_stamp()


def _traefik_version_matches(version: Optional[str]) -> bool:
    if not version:
        return True
    normalized_target = _normalize_version(version)
    current = _current_traefik_version()
    if not current:
        return False
    return _normalize_version(current) == normalized_target


def _find_traefik_binary(root_dir: str) -> Optional[str]:
    for dirpath, _, filenames in os.walk(root_dir):
        if "traefik" in filenames:
            return os.path.join(dirpath, "traefik")
    return None


def _select_traefik_asset(
    assets: List[Dict[str, Any]], arch_tag: Optional[str]
) -> Optional[Dict[str, Any]]:
    if not arch_tag:
        return None
    matching = [
        asset
        for asset in assets
        if re.fullmatch(
            r"traefik_v[0-9][A-Za-z0-9.+_-]*_" + re.escape(arch_tag) + r"\.tar\.gz",
            str(asset.get("name") or "").lower(),
        )
    ]
    return matching[0] if len(matching) == 1 else None


def _download_traefik_from_url(download_url: str, version: Optional[str]) -> None:
    ensure_traefik_binary(version=version, force=True, download_url=download_url)


def _download_traefik_release(version: str) -> None:
    ensure_traefik_binary(version=version, force=True)


def ensure_traefik_binary(
    version: Optional[str] = None,
    *,
    force=False,
    download_url=None,
    install_state=None,
    cache=None,
    compatibility=None,
) -> None:
    """Ensure the Traefik binary exists at the configured path."""
    normalized_version = _normalize_version(
        version or os.environ.get("TRAEFIK_VERSION", "v2.11.4")
    )
    normalized_version = (
        "latest" if normalized_version == "vlatest" else normalized_version
    )
    if not normalized_version:
        raise RuntimeError("Traefik version not specified for download.")
    traefik_bin = get_traefik_bin()
    architecture = _downloader.get_architecture()
    override_url = download_url or os.environ.get("TRAEFIK_DOWNLOAD_URL")
    source_selector = json.dumps(
        {
            "version": normalized_version,
            "download_url_sha256": (
                hashlib.sha256(override_url.encode()).hexdigest()
                if override_url
                else None
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    captured = (
        os.path.realpath(traefik_bin),
        override_url,
        str(
            _get_traefik_config().get("pinned_version")
            or _get_traefik_config().get("version")
            or ""
        ),
    )

    def guard():
        current = (
            os.path.realpath(get_traefik_bin()),
            download_url or os.environ.get("TRAEFIK_DOWNLOAD_URL"),
            str(
                _get_traefik_config().get("pinned_version")
                or _get_traefik_config().get("version")
                or ""
            ),
        )
        if current != captured:
            raise StandaloneRuntimeError(
                "Traefik source or runtime path changed during preparation."
            )

    def package_url(tag):
        return (
            override_url
            or f"https://github.com/traefik/traefik/releases/download/{tag}/traefik_{tag}_{architecture.replace('-', '_')}.tar.gz"
        )

    if override_url:
        parsed = urlparse(override_url)
        if parsed.username or parsed.password or parsed.query:
            current = _read_traefik_version_stamp()
            if (
                force
                or not os.path.isfile(traefik_bin)
                or (current and _normalize_version(current) != normalized_version)
            ):
                install_uncached_native(
                    traefik_bin,
                    url=override_url,
                    version=normalized_version,
                    filename="traefik",
                    arguments=("version",),
                    configuration_guard=guard,
                )
                _write_traefik_version_stamp(normalized_version)
            return

    def resolve():
        tag = normalized_version
        if tag == "latest":
            tag, error = _downloader.get_latest_release(
                "traefik", "traefik", nightly=False
            )
            if not tag:
                raise StandaloneRuntimeError(
                    error or "Failed to resolve the Traefik release."
                )
        url = override_url
        if not url:
            release, error = _downloader.fetch_github_release_info(
                "traefik", "traefik", tag
            )
            if error or not release:
                raise StandaloneRuntimeError(
                    error or "Failed to fetch Traefik release info."
                )
            asset = _select_traefik_asset(
                release.get("assets", []), architecture.replace("-", "_")
            )
            if not asset:
                raise StandaloneRuntimeError(
                    "No unambiguous Traefik release asset matched this platform."
                )
            tag, url = release.get("tag_name") or tag, asset.get("browser_download_url")
        identity = _identity("traefik", tag, architecture, url)
        if override_url:
            # The configured URL is selected by its opaque hash, not copied
            # into controller receipts. Cache misses enforce accepted bytes.
            identity.pop("package_url")
        return identity

    def legacy(_binary):
        mismatch = False
        for marker in _get_traefik_version_stamps():
            identity = read_native_marker(
                traefik_bin,
                service="traefik",
                selector=normalized_version,
                architecture=architecture,
                package_url=package_url,
                marker=marker,
            )
            if identity:
                return identity
            mismatch = mismatch or identity is False
        return False if mismatch else None

    record = install_native_release(
        "traefik",
        traefik_bin,
        selector=source_selector,
        resolve=resolve,
        filename="traefik",
        allowed_names=lambda name: name == "traefik",
        arguments=("version",),
        legacy_identity=legacy,
        configuration_guard=guard,
        force=force,
        install_state=install_state,
        cache=cache,
        compatibility=compatibility,
        downloader=_downloader,
        source_url=override_url,
    )
    if record.get("identity"):
        _write_traefik_version_stamp(record["identity"]["version"])


def setup_traefik(
    process_handler, install_only: bool = False, configure_only: bool = False
) -> Optional[tuple]:
    """Configures and starts Traefik using ProcessHandler."""
    with _TRAEFIK_SETUP_LOCK:
        return _setup_traefik_locked(process_handler, install_only, configure_only)


def _setup_traefik_locked(
    process_handler, install_only: bool = False, configure_only: bool = False
) -> Optional[tuple]:
    traefik_config = _get_traefik_config()
    if not traefik_config or not traefik_config.get("enabled"):
        logger.info("Traefik is disabled. Skipping setup.")
        return True, None

    if install_only and configure_only:
        return False, "Invalid Traefik setup phase."

    pinned_version = traefik_config.get("pinned_version") or traefik_config.get(
        "version"
    )
    if not _traefik_version_matches(pinned_version):
        process_name = traefik_config.get("process_name", "Traefik")
        if process_name in process_handler.process_names:
            stop_result = process_handler.stop_process(process_name)
            if stop_result is False or (
                isinstance(stop_result, tuple)
                and bool(stop_result)
                and stop_result[0] is False
            ):
                reason = (
                    stop_result[1]
                    if isinstance(stop_result, tuple) and len(stop_result) > 1
                    else None
                )
                detail = f"Could not stop {process_name}; its binary was not replaced."
                if reason:
                    detail = f"{detail} {reason}"
                return False, detail
    if configure_only:
        traefik_bin = get_traefik_bin()
        if not os.path.exists(traefik_bin):
            return False, f"Traefik binary not found at {traefik_bin}."
    else:
        ensure_traefik_binary(version=pinned_version)

    if install_only:
        return True, None

    config_dir = str(get_traefik_config_dir())
    dynamic_config_dir = str(get_traefik_dynamic_config_dir())
    os.makedirs(config_dir, exist_ok=True)
    os.makedirs(dynamic_config_dir, exist_ok=True)
    _ensure_traefik_tree_accessible(config_dir, dynamic_config_dir)

    logger.info("Setting up Traefik configuration in %s", config_dir)

    web_port, port_config_changed = synchronize_traefik_web_port(traefik_config)
    if port_config_changed:
        CONFIG_MANAGER.save_config(traefik_config.get("process_name", "Traefik"))
    entrypoints = _prepare_entrypoints(traefik_config.get("entrypoints"))
    web_address = entrypoints.get("web", {}).get("address", ":18080")
    web_port = _parse_entrypoint_port(web_address, fallback=web_port)
    entrypoints["traefik"] = {"address": f":{web_port + 1}"}

    log_dir = "/log"
    os.makedirs(log_dir, exist_ok=True)
    log_level = (traefik_config.get("log_level") or "DEBUG").upper()
    log_file = traefik_config.get("log_file")
    access_log_file = traefik_config.get("access_log_file")
    log_config = {"level": log_level}
    if not log_file:
        # Keep Traefik writing to a file unless we manage rotation via subprocess logging.
        log_config["filePath"] = os.path.join(log_dir, "traefik.log")
    static_config = {
        "global": {"checkNewVersion": False},
        "entryPoints": entrypoints,
        "api": {"dashboard": True, "insecure": True},
        "log": log_config,
        "accessLog": {
            "format": "json",
            "fields": {
                "names": {
                    "RouterName": "keep",
                    "ServiceName": "keep",
                    "EntryPointName": "keep",
                }
            },
        },
        "providers": {
            "file": {
                "directory": dynamic_config_dir,
                "watch": True,
            }
        },
    }
    tpa_config = CONFIG_MANAGER.get("traefik_proxy_admin") or {}
    if tpa_config.get("enabled"):
        tpa_port = tpa_config.get("port", 3004)
        tpa_provider_endpoint = (
            f"http://127.0.0.1:{tpa_port}/api/traefik/config?dumb_provider=traefik"
        )
        static_config["providers"]["http"] = {
            "endpoint": tpa_provider_endpoint,
            "pollInterval": "10s",
        }
        expected_wait_for_url = [
            {
                "url": tpa_provider_endpoint,
                "expected_json_path": "http",
            }
        ]
        if traefik_config.get("wait_for_url") != expected_wait_for_url:
            traefik_config["wait_for_url"] = expected_wait_for_url
            CONFIG_MANAGER.save_config(traefik_config.get("process_name", "Traefik"))
    elif traefik_config.get("wait_for_url"):
        filtered_waits = [
            entry
            for entry in traefik_config.get("wait_for_url", [])
            if not (
                isinstance(entry, dict)
                and "/api/traefik/config" in str(entry.get("url", ""))
            )
        ]
        if filtered_waits != traefik_config.get("wait_for_url"):
            if filtered_waits:
                traefik_config["wait_for_url"] = filtered_waits
            else:
                traefik_config.pop("wait_for_url", None)
            CONFIG_MANAGER.save_config(traefik_config.get("process_name", "Traefik"))
    if not access_log_file:
        # Keep Traefik writing to a file unless we manage rotation via subprocess logging.
        static_config["accessLog"]["filePath"] = os.path.join(
            log_dir, "traefik_access.log"
        )

    static_config_path = str(get_traefik_config_file())
    with open(static_config_path, "w") as file:
        yaml.dump(static_config, file, default_flow_style=False)

    logger.info("Generated Traefik static config: %s", static_config_path)

    dynamic_config = {"http": {"routers": {}, "services": {}, "middlewares": {}}}
    has_dynamic = False

    if "middlewares" in traefik_config and traefik_config["middlewares"]:
        dynamic_config["http"]["middlewares"] = traefik_config["middlewares"]
        has_dynamic = True

    for service_name, service_info in traefik_config.get("services", {}).items():
        router_name = f"{service_name}_router"
        service_url = service_info.get("url")
        middlewares = service_info.get("middlewares", [])

        if not service_url:
            logger.warning("Skipping %s, no URL defined", service_name)
            continue

        dynamic_config["http"]["services"][service_name] = {
            "loadBalancer": {"servers": [{"url": service_url}]}
        }

        dynamic_config["http"]["routers"][router_name] = {
            "rule": f"PathPrefix(`/{service_name}`)",
            "service": service_name,
            "entryPoints": ["web"],
            "middlewares": middlewares,
        }
        has_dynamic = True

    legacy_dynamic_config_path = os.path.join(config_dir, "dynamic_config.yml")
    if os.path.exists(legacy_dynamic_config_path):
        os.remove(legacy_dynamic_config_path)
    dynamic_config_path = os.path.join(dynamic_config_dir, "dynamic_config.yml")
    if has_dynamic:
        with open(dynamic_config_path, "w") as file:
            yaml.dump(dynamic_config, file, default_flow_style=False)
        logger.info("Generated Traefik dynamic config: %s", dynamic_config_path)
    elif os.path.exists(dynamic_config_path):
        os.remove(dynamic_config_path)

    ensure_ui_services_config(config_dir)
    _ensure_traefik_tree_accessible(config_dir, dynamic_config_dir)

    return True, None
