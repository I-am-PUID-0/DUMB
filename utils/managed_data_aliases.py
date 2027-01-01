"""DUMB's declared data mappings. Pure names, not proof of live ownership."""

import os
from pathlib import Path

# Preserve the migration order. Each tuple is service key, logical directory,
# and the single directory name immediately beneath the operator's data root.
MANAGED_DATA_ALIASES = (
    ("zurg", "/zurg/RD", "zurg_RD"),
    ("riven_backend", "/riven/backend/data", "riven"),
    ("postgres", "/postgres_data", "postgres"),
    ("pgadmin", "/pgadmin/data", "pgadmin"),
    ("zilean", "/zilean/app/data", "zilean"),
    ("phalanx_db", "/phalanx_db/data", "phalanx_db"),
    ("decypharr", "/decypharr", "decypharr"),
    ("plex", "/plex", "plex"),
    ("tautulli", "/tautulli", "tautulli"),
    ("bazarr", "/bazarr", "bazarr"),
    ("seerr", "/seerr", "seerr"),
    ("jellyfin", "/jellyfin", "jellyfin"),
    ("silo", "/silo", "silo"),
    ("emby", "/emby", "emby"),
    ("sonarr", "/sonarr", "sonarr"),
    ("radarr", "/radarr", "radarr"),
    ("sportarr", "/sportarr", "sportarr"),
    ("lidarr", "/lidarr", "lidarr"),
    ("prowlarr", "/prowlarr", "prowlarr"),
    ("readarr", "/readarr", "readarr"),
    ("whisparr", "/whisparr", "whisparr"),
    ("traefik", "/traefik", "traefik"),
    ("traefik_proxy_admin", "/traefik-proxy-admin", "traefik_proxy_admin"),
    ("cloudflared", "/cloudflared", "cloudflared"),
    ("neutarr", "/neutarr", "neutarr"),
    ("cleanuparr", "/cleanuparr", "cleanuparr"),
    ("profilarr", "/profilarr", "profilarr"),
    ("pulsarr", "/pulsarr", "pulsarr"),
    ("maintainerr", "/maintainerr", "maintainerr"),
    ("kometa", "/kometa", "kometa"),
    ("aiostreams", "/aiostreams", "aiostreams"),
    ("audiobookshelf", "/audiobookshelf", "audiobookshelf"),
    ("chaptarr", "/chaptarr", "chaptarr"),
    ("sabnzbd", "/sabnzbd", "sabnzbd"),
    ("mediastorm", "/mediastorm", "mediastorm"),
    ("altmount", "/altmount", "altmount"),
)


def managed_data_aliases(data_root):
    """Fixed startup mappings; conditional migration choices stay with startup."""
    return [
        (logical, os.path.join(data_root, child))
        for _, logical, child in MANAGED_DATA_ALIASES
    ]


def service_data_alias(service_key, profile, data_root):
    """Return a candidate mapping. Consumers must independently check the link."""
    root = Path(data_root)
    for key, logical, child in MANAGED_DATA_ALIASES:
        if key == service_key:
            return Path(logical), root / child

    # These aliases use dedicated launch or legacy migration paths, not the
    # unconditional startup list. Do not infer mappings for custom CLI roots.
    if (
        service_key in {"cli_debrid", "cli_battery"}
        and (profile.get("config_dir") or "/cli_debrid") == "/cli_debrid"
    ):
        return Path("/cli_debrid/data"), root / "cli_debrid"
    if (
        service_key in {"infinidysk", "nzbdav"}
        and str(profile.get("runtime_generation") or "1") == "1"
    ):
        selected = Path(profile.get("config_dir") or f"/{service_key}")
        for child in ("nzbdav", "infinidysk"):
            alias = Path("/") / child
            if selected.is_relative_to(alias):
                return alias, root / child
    return None
