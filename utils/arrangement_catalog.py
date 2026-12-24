"""Backend-owned setup roles and human tasks, independent of process startup."""

from __future__ import annotations


def silo_protection_fields(resource):
    return [
        {
            "key": f"{resource['id']}::{key}",
            "resource_id": resource["id"],
            "service_key": "silo",
            "label": label,
            "type": "boolean",
            "required": False,
            "default": False,
            "transient_consent": True,
            "description": description,
        }
        for key, label, description in (
            (
                "disable_empty_trash",
                "Agree to disable empty trash after scan",
                "Allow this Apply to disable automatic removal of missing library catalog entries. This API-only setting does not delete media files. Restart Silo through its service controls when playback is finished, then Recheck.",
            ),
            (
                "disable_autoscan",
                "Agree to disable Autoscan",
                "Allow this Apply to disable Autoscan while preserving polling intervals, debounce, connections and sources. Avoid concurrent edits to Autoscan settings. This does not cancel scans, restart Silo or enable a DUMB protection policy.",
            ),
        )
    ]


ROLES = {
    "access-security": (
        "Access and security",
        ("authelia", "cloudflared", "traefik", "traefik_proxy_admin"),
    ),
    "databases-administration": (
        "Databases and administration",
        ("postgres", "pgadmin", "phalanx_db"),
    ),
    "download-workflows": (
        "Download workflows",
        (
            "decypharr",
            "infinidysk",
            "altmount",
            "riven_backend",
            "cli_debrid",
            "cli_battery",
            "sabnzbd",
            "rclone",
            "zurg",
        ),
    ),
    "library-automation": (
        "Library automation",
        (
            "radarr",
            "sonarr",
            "sportarr",
            "lidarr",
            "chaptarr",
            "whisparr",
            "neutarr",
            "cleanuparr",
            "profilarr",
            "bazarr",
            "maintainerr",
            "kometa",
            "unpackerr",
        ),
    ),
    "media-playback": (
        "Media servers and playback",
        (
            "plex",
            "jellyfin",
            "emby",
            "silo",
            "audiobookshelf",
            "navidrome",
            "kavita",
            "mediastorm",
            "aiostreams",
        ),
    ),
    "requests-discovery": (
        "Requests and discovery",
        ("seerr", "pulsarr", "prowlarr", "zilean"),
    ),
    "utilities-interfaces": (
        "Utilities and interfaces",
        ("riven_frontend", "tautulli"),
    ),
}

CORE_KEYS = frozenset(
    (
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
        "neutarr",
        "cleanuparr",
        "profilarr",
    )
)
OPTIONAL_KEYS = frozenset(
    (
        "zilean",
        "pgadmin",
        "postgres",
        "riven_frontend",
        "tautulli",
        "bazarr",
        "pulsarr",
        "maintainerr",
        "kometa",
        "unpackerr",
        "navidrome",
        "kavita",
        "aiostreams",
        "audiobookshelf",
        "chaptarr",
        "sabnzbd",
        "mediastorm",
        "traefik_proxy_admin",
        "authelia",
        "cloudflared",
    )
)
ARR_KEYS = frozenset(("radarr", "sonarr", "lidarr", "whisparr"))
MEDIA_KEYS = frozenset(("plex", "jellyfin", "emby", "audiobookshelf", "silo"))
PROVIDER_KEYS = frozenset(("decypharr", "infinidysk", "altmount"))
SERVICE_NAMES = {
    "navidrome": "Navidrome",
    "kavita": "Kavita",
    "kometa": "Kometa",
    "aiostreams": "AIOStreams",
    "altmount": "AltMount",
    "audiobookshelf": "Audiobookshelf",
    "sabnzbd": "SABnzbd",
    "authelia": "Authelia",
    "bazarr": "Bazarr",
    "cli_battery": "CLI Battery",
    "cli_debrid": "Clyde",
    "cloudflared": "Cloudflared",
    "decypharr": "Decypharr",
    "emby": "Emby",
    "infinidysk": "InfiniDysk",
    "jellyfin": "Jellyfin",
    "silo": "Silo Server",
    "sportarr": "Sportarr",
    "lidarr": "Lidarr",
    "chaptarr": "Chaptarr",
    "maintainerr": "Maintainerr",
    "mediastorm": "mediastorm",
    "neutarr": "NeutArr",
    "cleanuparr": "Cleanuparr",
    "pgadmin": "pgAdmin",
    "phalanx_db": "PhalanxDB",
    "plex": "Plex",
    "postgres": "PostgreSQL",
    "profilarr": "Profilarr",
    "prowlarr": "Prowlarr",
    "pulsarr": "Pulsarr",
    "radarr": "Radarr",
    "rclone": "rclone",
    "riven_backend": "Riven Backend",
    "riven_frontend": "Riven Frontend",
    "seerr": "Seerr",
    "sonarr": "Sonarr",
    "tautulli": "Tautulli",
    "traefik": "Traefik",
    "traefik_proxy_admin": "Traefik Proxy Admin",
    "whisparr": "Whisparr",
    "zilean": "Zilean",
    "unpackerr": "Unpackerr",
    "zurg": "Zurg",
}

# These are actual user tasks. A process becoming ready never completes them.
# (id, label, actionable instructions, required)
MANUAL_TASKS = {
    "sportarr": (
        (
            "account",
            "Set up Sportarr authentication",
            "Open Sportarr and secure the native account. DUMB sign-in does not protect a directly exposed port.",
            True,
        ),
        (
            "sports_library",
            "Test one sports replay",
            "Verify the indexers, choose a league and a sports root, then check one authorized import, its link target and playback in the media server.",
            True,
        ),
    ),
    "chaptarr": (
        (
            "account",
            "Configure Chaptarr authentication",
            "Open Chaptarr and configure its native authentication. DUMB does not reset an existing account.",
            True,
        ),
        (
            "library",
            "Choose audiobook and ebook libraries",
            "Create dedicated library roots and choose quality, metadata, monitoring and import policy in Chaptarr. Keep media outside its settings directory.",
            True,
        ),
        (
            "indexers",
            "Connect your indexers and download clients",
            "Configure owned indexers and download clients in Chaptarr, then test paths and categories. DUMB does not change existing streaming or Prowlarr connections.",
            True,
        ),
        (
            "audiobookshelf",
            "Connect Audiobookshelf when wanted",
            "In Chaptarr Connect settings, choose the Audiobookshelf endpoint and /audiobookshelf URL base, an administrator API token, and explicit library-folder mappings. Verify the imported item appears; a connection test alone does not prove scan permissions.",
            False,
        ),
    ),
    "sabnzbd": (
        (
            "server",
            "Configure your Usenet server",
            "Open SABnzbd and enter your provider server, credentials, TLS and connection settings. DUMB does not configure provider accounts.",
            True,
        ),
        (
            "storage",
            "Choose download storage",
            "Configure incomplete and completed folders in SABnzbd on persistent storage. Check free space and service-user permissions before downloading.",
            True,
        ),
        (
            "clients",
            "Connect download clients manually",
            "Configure categories and add SABnzbd only to the Arr instances you choose. DUMB does not create or change download clients, root folders or existing streaming connections.",
            False,
        ),
    ),
    "plex": (
        (
            "account",
            "Authorize Plex",
            "Claim this server with your Plex account. An existing claimed server is reused; request a fresh claim only when required.",
            True,
        ),
        (
            "sharing",
            "Review Plex sharing and playback",
            "Choose users, sharing, transcoding and remote access in Plex. Enabling Plex does not authorize public access.",
            False,
        ),
    ),
    "jellyfin": (
        (
            "account",
            "Create the Jellyfin administrator",
            "Complete the initial administrator setup in Jellyfin, or provide authorized setup credentials below for a fresh server.",
            True,
        ),
        (
            "protection",
            "Connect Jellyfin library protection",
            "Authorize the dedicated API key for DUMB Library Protection and recheck authenticated session/library access. Account setup alone does not prove outage protection.",
            True,
        ),
        (
            "devices",
            "Choose playback and hardware acceleration",
            "Review playback settings. Host GPU devices and Docker device mappings must be supplied by the operator.",
            False,
        ),
    ),
    "emby": (
        (
            "account",
            "Complete Emby first setup",
            "Open Emby and create the first administrator. DUMB never initializes an existing server again.",
            True,
        ),
        (
            "protection",
            "Connect Emby library protection",
            "Create a dedicated Emby API key and save it in the DUMB Library Protection panel. Recheck the authenticated connection.",
            True,
        ),
    ),
    "silo": (
        (
            "account",
            "Create the first Silo administrator",
            "Complete Silo's first administrator setup or authorize its native fresh-server setup below. Existing accounts are never reset.",
            True,
        ),
        (
            "protection",
            "Prepare Silo library protection",
            "Review the current empty-trash and Autoscan settings. Agree separately to needed changes, then Apply. When playback has finished, restart Silo through its service controls and Recheck. Protected mounts and DUMB policy enablement remain separate choices.",
            True,
        ),
    ),
    "audiobookshelf": (
        (
            "account",
            "Create the Audiobookshelf root account",
            "Open Audiobookshelf and create its first root account, or use the fresh-server setup action below.",
            True,
        ),
    ),
    "infinidysk": (
        (
            "indexers",
            "Configure your Usenet indexers",
            "Add the indexers you own to the selected Prowlarr instance, or configure them in your Arr applications. Provider accounts and indexer accounts are separate.",
            True,
        ),
    ),
    "decypharr": (
        (
            "indexers",
            "Use the existing Prowlarr and Arr indexers",
            "Decypharr has no direct Prowlarr/indexer settings in the managed setup. Keep indexer accounts in Prowlarr and use the connected Arr apps; do not duplicate them in Decypharr.",
            False,
        ),
    ),
    "altmount": (
        (
            "account",
            "Authorize the AltMount administrator",
            "Authorize an existing administrator or explicitly create the first account on a recognized fresh server. Secure WebDAV access in its separate checklist task.",
            True,
        ),
        (
            "import",
            "Choose AltMount import strategy",
            "Choose direct mount, symlink or STRM behavior; configure the import directory and matching Arr/media-library roots. External rclone mode requires a separately provided mount.",
            True,
        ),
    ),
    "cli_debrid": (
        (
            "native_setup",
            "Complete Clyde setup",
            "Open Clyde (formerly CLI Debrid) and select content sources, collection mode, mount/library paths and scraper choices. Current sources integrate metadata Battery; older pinned sources may need its standalone companion. Existing settings are preserved.",
            True,
        ),
    ),
    "riven_backend": (
        (
            "content",
            "Select a Riven content source",
            "Select at least one content source and the required scrapers in Riven. Review ranking and library policy for the selected release/source mode.",
            True,
        ),
    ),
    "riven_frontend": (
        (
            "origin",
            "Confirm the Riven browser origin",
            "Use the browser-facing origin you intend to access. Backend API credentials and connection configuration are checked separately.",
            True,
        ),
    ),
    "prowlarr": (
        (
            "indexers",
            "Add your indexer accounts",
            "Add and test the indexers you own. Select their tags/categories and application synchronization policy for this arrangement.",
            True,
        ),
    ),
    "profilarr": (
        (
            "profiles",
            "Choose and apply Profilarr profiles",
            "Choose a profile database and desired profiles/custom formats. Preview naming and quality changes and run the selected sync. Connections alone do not install the desired profiles.",
            True,
        ),
    ),
    "neutarr": (
        (
            "policy",
            "Review NeutArr searches",
            "Choose backlog-search schedules, limits and upgrade policy before enabling unattended searches.",
            True,
        ),
    ),
    "cleanuparr": (
        (
            "policy",
            "Review Cleanuparr cleanup and search policies",
            "Managed connections are tested automatically. Fresh opt-in setup enables conservative Seeker searches only; all cleanup jobs remain disabled. Review native cleanup rules before enabling deletion. Existing native policy is preserved, and NeutArr transitions use a separate explicit preview and cutover.",
            False,
        ),
    ),
    "bazarr": (
        (
            "languages",
            "Choose subtitle languages and providers",
            "Choose languages/profiles and configure subtitle-provider credentials in Bazarr. Arr connections are tracked separately.",
            True,
        ),
    ),
    "maintainerr": (
        (
            "rules",
            "Review Maintainerr rules",
            "Preview collections and rules. Enabling connections never enables deletion, unmonitoring or retention actions on your behalf.",
            True,
        ),
    ),
    "seerr": (
        (
            "account",
            "Sign in to Seerr",
            "Authorize the selected media server and administrator in Seerr. Select libraries and request approval/user policy. Arr routing is tracked separately.",
            True,
        ),
    ),
    "pulsarr": (
        (
            "account",
            "Create the Pulsarr administrator",
            "Open Pulsarr and complete its administrator setup. Plex/watchlist authorization can require separate account permissions.",
            True,
        ),
        (
            "metadata",
            "Configure Pulsarr metadata access",
            "For versions using tmdbApiKey, supply your TMDB API Read Access Token in Pulsarr environment settings. This enables metadata features; it is not a generic startup prerequisite.",
            True,
        ),
        (
            "watchlists",
            "Review and activate Pulsarr watchlists",
            "Choose friend visibility, profile/root/default routing and notifications, then explicitly start the workflow or enable autostart.",
            True,
        ),
    ),
    "navidrome": (
        (
            "music_setup",
            "Set up Navidrome",
            "Create or sign in as the administrator, check the mounted music folder and verify that an album scans and plays.",
            True,
        ),
    ),
    "kavita": (
        (
            "reader_setup",
            "Set up Kavita",
            "Sign in as administrator, create a library using the mounted books or comics folder, and open a title. The application data directory is not the library.",
            True,
        ),
    ),
    "kometa": (
        (
            "metadata_setup",
            "Configure Kometa before its scheduled run",
            "In Service Config, review the YAML, configure Plex and TMDb credentials and scope rules to a test library. Check the logs and verify the result in Plex. Kometa has no web UI.",
            True,
        ),
    ),
    "unpackerr": (
        (
            "extraction_source",
            "Configure an explicit Unpackerr extraction source",
            "Edit `/config/unpackerr/unpackerr.conf` and add only the Arr endpoint or absolute folder you intend to extract. Keep the web server disabled or bind it to loopback with a strong password. DUMB does not copy API keys or download paths automatically.",
            True,
        ),
    ),
    "tautulli": (
        (
            "account",
            "Complete Tautulli first setup",
            "Complete the Tautulli administrator wizard. The Plex connection action preserves existing nonempty settings.",
            True,
        ),
        (
            "notifications",
            "Choose Tautulli notifications",
            "Select the events and recipients you want; no notification recipients are assumed.",
            False,
        ),
    ),
    "mediastorm": (
        (
            "account",
            "Secure the mediastorm administrator",
            "Open mediastorm and replace its initial password during first sign-in. The service page retains compatible bootstrap guidance.",
            True,
        ),
        (
            "providers",
            "Configure mediastorm metadata and providers",
            "Add your metadata credentials and selected Debrid, torrent or Usenet providers in mediastorm.",
            True,
        ),
    ),
    "aiostreams": (
        (
            "addons",
            "Configure addons and install in Stremio",
            "Choose your addons/provider preferences. Use the final public HTTPS origin, create its route, then install the addon in Stremio. An embedded UI address is not the public addon origin.",
            True,
        ),
    ),
    "authelia": (
        (
            "bootstrap",
            "Complete managed Authelia setup",
            "Open the Authelia service page: set the public URL/domain, administrator and notifier, then bootstrap. Its pre-bootstrap stopped state is expected.",
            True,
        ),
        (
            "enrollment",
            "Enroll the first authenticator",
            "Open the real Authelia portal and complete identity verification and factor enrollment. Then explicitly choose OIDC/ForwardAuth integrations.",
            True,
        ),
    ),
    "traefik_proxy_admin": (
        (
            "account",
            "Create the TPA administrator",
            "Create the first TPA administrator, then choose the domains/routes and protection policy you want.",
            True,
        ),
    ),
    "cloudflared": (
        (
            "public_route",
            "Configure and check Cloudflare routes",
            "Create the tunnel/domain/DNS and published application route in Cloudflare. A connector token does not grant DNS/account provisioning. Match the chosen HTTPS origin and TPA route.",
            True,
        ),
    ),
    "pgadmin": (
        (
            "login",
            "Connect pgAdmin to PostgreSQL",
            "Sign in with your configured pgAdmin account and enter the PostgreSQL connection password on first connection. Choose backup/retention separately.",
            True,
        ),
    ),
    "zilean": (
        (
            "population",
            "Wait for initial Zilean index population",
            "API readiness does not establish searchable content. Review upstream ingestion progress; initial population can take a long time.",
            True,
        ),
    ),
    "zurg": (
        (
            "scan",
            "Choose Zurg library-update behavior",
            "The copied Plex update script is not an enabled hook. Configure and test a supported scan/webhook only if desired.",
            False,
        ),
    ),
    "rclone": (
        (
            "host_mount",
            "Confirm mount access and deployment",
            "Supply host FUSE/device permissions and verify the mount from each consumer's path namespace. DUMB cannot add Docker device/bind mappings to its own running container.",
            True,
        ),
    ),
    "postgres": (
        (
            "backups",
            "Choose database backup policy",
            "Back up the PostgreSQL databases and test restore. Selecting PostgreSQL for an established app requires its separate guarded migration workflow.",
            False,
        ),
    ),
}


def service_roles(key: str) -> list[dict]:
    return [
        {"key": role, "title": title}
        for role, (title, services) in ROLES.items()
        if key in services
    ]


def docs_url(key: str) -> str:
    if key == "unpackerr":
        return "https://unpackerr.zip/docs/install/configuration/"
    if key in {"navidrome", "kavita", "kometa"}:
        return f"https://dumbarr.com/services/optional/#{key}"
    if key == "plex":
        return "https://dumbarr.com/services/core/plex-media-server/"
    if key == "postgres":
        return "https://dumbarr.com/services/dependent/postgres/"
    if key == "traefik":
        return "https://dumbarr.com/features/embedded-ui/"
    group = (
        "core"
        if key in CORE_KEYS
        else "optional" if key in OPTIONAL_KEYS else "dependent"
    )
    return f"https://dumbarr.com/services/{group}/{key.replace('_', '-')}/"


def service_metadata(key: str) -> dict:
    return {
        "roles": service_roles(key),
        "setup_tasks": [
            {"key": task, "label": label, "instructions": text, "required": required}
            for task, label, text, required in MANUAL_TASKS.get(key, ())
        ],
    }
