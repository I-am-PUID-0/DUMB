<div align="center" style="max-width: 100%; height: auto;">
  <h1>🎬 Distributed Unlimited Media Bridge 🎬</h1>
  <a href="https://dumbarr.com/#overview">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://dumbarr.com/assets/images/guides/showcase/preview/dark.webp">
      <img alt="Explore DUMB's dashboard, guided setup and service controls. Open the interface preview." src="https://dumbarr.com/assets/images/guides/showcase/preview/light.webp" width="1280" style="max-width: 100%; height: auto;">
    </picture>
  </a>
</div>
<div
  align="center"
  style="display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; margin-top: 1em;"
>
  <a href="https://github.com/I-am-PUID-0/DUMB/stargazers">
    <img
      alt="GitHub Repo stars"
      src="https://img.shields.io/github/stars/I-am-PUID-0/DUMB?style=for-the-badge"
    />
  </a>
  <a href="https://github.com/I-am-PUID-0/DUMB/issues">
    <img
      alt="Issues"
      src="https://img.shields.io/github/issues/I-am-PUID-0/DUMB?style=for-the-badge"
    />
  </a>
  <a href="https://github.com/I-am-PUID-0/DUMB/blob/master/LICENSE">
    <img
      alt="License"
      src="https://img.shields.io/github/license/I-am-PUID-0/DUMB?style=for-the-badge"
    />
  </a>
  <a href="https://github.com/I-am-PUID-0/DUMB/graphs/contributors">
    <img
      alt="Contributors"
      src="https://img.shields.io/github/contributors/I-am-PUID-0/DUMB?style=for-the-badge"
    />
  </a>
  <a href="https://github.com/sponsors/I-am-PUID-0">
    <img
      alt="Sponsors"
      src="https://img.shields.io/github/sponsors/I-am-PUID-0?style=for-the-badge&color=%23FF1493"
    />
  </a>  
  <a href="https://hub.docker.com/r/iampuid0/dumb">
    <img
      alt="Docker Pulls"
      src="https://img.shields.io/docker/pulls/iampuid0/dumb?style=for-the-badge&logo=docker&logoColor=white"
    />
  </a>
  <a href="https://github.com/I-am-PUID-0/DUMB/actions/workflows/docker-image.yml">
    <img
      alt="Build Status"
      src="https://img.shields.io/github/actions/workflow/status/I-am-PUID-0/DUMB/docker-image.yml?style=for-the-badge"
    />
  </a>  
  <a href="https://discord.gg/T6uZGy5XYb">
    <img
      alt="Join Discord"
      src="https://img.shields.io/badge/Join%20us%20on%20Discord-5865F2?style=for-the-badge&logo=discord&logoColor=white"
    />
  </a>
</div>

## 📜 Description

**Distributed Unlimited Media Bridge (DUMB)** is an All-In-One (AIO) platform for building and operating a complete automated media stack. It brings together Debrid and Usenet workflows, Arr automation, media servers, request/watchlist tools, service management, logs, metrics, notifications, updates, and embedded service UIs behind a guided setup experience. The maintained container image remains the normal deployment, while the Proxmox Community Scripts integration installs the same controller and managed services natively in an LXC.

DUMB is designed to reduce the glue work that usually comes with multi-service media deployments. You can choose the services that fit your workflow, let DUMB wire the required dependencies, manage them from the DUMB dashboard, and optionally expose selected UIs or public routes through the bundled Traefik access layer.

## 📦 Projects Included

> You are free to use whichever components you like. Not all are required, and some may provide overlapping functionality in different ways.

### Media servers and playback

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [Audiobookshelf](https://github.com/advplyr/audiobookshelf) | [advplyr](https://github.com/advplyr) | [Docs](https://www.audiobookshelf.org/docs/) • [Issues](https://github.com/advplyr/audiobookshelf/issues) | — |
| [Emby Media Server](https://emby.media) | [Emby, LLC](https://emby.media)                                     | [Support](https://emby.media/support/)                                                                                                              | [Donate](https://emby.media/premiere.html) (via Emby Premiere)                                           |
| [Jellyfin Media Server](https://jellyfin.org/)                    | [Jellyfin Team](https://github.com/jellyfin)                         | [Docs](https://jellyfin.org/docs/) • [Support](https://jellyfin.org/contact/)                                                                   | [Donate](https://opencollective.com/jellyfin)                                                     |
| [Kavita](https://github.com/Kareadita/Kavita) | [Kavita team](https://github.com/Kareadita) | [Docs](https://wiki.kavitareader.com/) • [Issues](https://github.com/Kareadita/Kavita/issues) | [Sponsor](https://opencollective.com/kavita) |
| [Navidrome](https://github.com/navidrome/navidrome) | [Navidrome contributors](https://github.com/navidrome/navidrome/graphs/contributors) | [Docs](https://www.navidrome.org/docs/) • [Issues](https://github.com/navidrome/navidrome/issues) | [Sponsor](https://opencollective.com/navidrome) |
| [Plex Media Server](https://www.plex.tv/media-server-downloads/) | [plexinc](https://www.plex.tv/)                                     | [Support](https://support.plex.tv/)                                                                                                              | [Donate](https://www.plex.tv/plex-pass/) (via Plex Pass)                                           |
| [Silo Server](https://github.com/Silo-Server/silo-server) | [Silo Server](https://github.com/Silo-Server) | [DUMB setup guide](https://dumbarr.com/dev/services/core/silo/) • [Issues](https://github.com/Silo-Server/silo-server/issues) | — |

### Library automation, management and monitoring

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [Bazarr](https://www.bazarr.media/)                              | [Bazarr Team](https://github.com/morpheus65535)                      | [Docs](https://wiki.bazarr.media/) • [Issues](https://github.com/morpheus65535/bazarr/issues)                                                   | [Donate](https://www.paypal.com/cgi-bin/webscr?cmd=_s-xclick&hosted_button_id=XHHRWXT9YB7WE&source=url) |
| [Chaptarr](https://github.com/Chaptarr/chaptarr) | [Chaptarr contributors](https://github.com/Chaptarr) | [Docs](https://dumbarr.com/dev/services/optional/chaptarr/) • [Issues](https://github.com/Chaptarr/chaptarr/issues) | — |
| [Cleanuparr](https://github.com/Cleanuparr/Cleanuparr) | [Flaminel](https://github.com/Flaminel) and [contributors](https://github.com/Cleanuparr/Cleanuparr/graphs/contributors) | [DUMB setup and migration guide](https://dumbarr.com/dev/services/core/cleanuparr/) • [Upstream docs](https://cleanuparr.github.io/Cleanuparr/) • [Issues](https://github.com/Cleanuparr/Cleanuparr/issues) | [Support](https://buymeacoffee.com/flaminel) |
| [Lidarr](https://lidarr.audio/)                                   | [Lidarr Team](https://github.com/Lidarr/Lidarr)                      | [Docs](https://wiki.servarr.com/) • [Discord](https://lidarr.audio/discord)                                                                       | [Sponsor](https://github.com/sponsors/Lidarr)                                                     |
| [Maintainerr](https://github.com/Maintainerr/Maintainerr)        | [Maintainerr Team](https://github.com/Maintainerr)                   | [Docs](https://docs.maintainerr.info/) • [Issues](https://github.com/Maintainerr/Maintainerr/issues)                                              | [Support](https://opencollective.com/maintainerr)                                                |
| [Kometa](https://github.com/Kometa-Team/Kometa) | [Kometa Team](https://github.com/Kometa-Team) | [Docs](https://kometa.wiki/en/latest/) • [Issues](https://github.com/Kometa-Team/Kometa/issues) | [Sponsor](https://github.com/sponsors/Kometa-Team) |
| [NeutArr](https://github.com/I-am-PUID-0/NeutArr)                | [I-am-PUID-0](https://github.com/I-am-PUID-0)                            | [Issues](https://github.com/I-am-PUID-0/NeutArr/issues)                                     | [Donate](https://github.com/sponsors/I-am-PUID-0)                                      |
| [Profilarr](https://github.com/Dictionarry-Hub/profilarr)         | [Dictionarry Hub](https://github.com/Dictionarry-Hub)                | [Docs](https://dictionarry.dev/profilarr-setup/installation) • [Issues](https://github.com/Dictionarry-Hub/profilarr/issues)                   | [Sponsor](https://github.com/sponsors/Dictionarry-Hub)                                            |
| [Radarr](https://radarr.video/)                                   | [Radarr Team](https://github.com/Radarr/Radarr)                      | [Docs](https://wiki.servarr.com/) • [Discord](https://radarr.video/discord)                                                                       | [Sponsor](https://github.com/sponsors/Radarr)                                                     |
| [Sonarr](https://sonarr.tv/)                                      | [Sonarr Team](https://github.com/Sonarr/Sonarr)                      | [Docs](https://wiki.servarr.com/) • [Discord](https://discord.gg/M6BvZn5)                                                                       | [Sponsor](https://opencollective.com/sonarr)                                                     |
| [Sportarr](https://github.com/Sportarr/Sportarr)                  | [Sportarr Team](https://sportarr.net/)                               | [Docs](https://wiki.sportarr.net/) • [Issues](https://github.com/Sportarr/Sportarr/issues)                                                      | [Donate](https://opencollective.com/sportarr)                                                    |
| [Tautulli](https://tautulli.com/)                                | [Tautulli](https://github.com/Tautulli)                             | [Docs](https://github.com/Tautulli/Tautulli/wiki) • [Issues](https://github.com/Tautulli/Tautulli/issues)                                       | [Donate](https://tautulli.com/#donate)                                                            |
| [Whisparr](https://github.com/Whisparr/Whisparr)                  | [Whisparr Team](https://github.com/Whisparr)                         | [Docs](https://wiki.servarr.com/) • [Discord](https://whisparr.com/discord)                                                                       | [Sponsor](https://opencollective.com/whisparr)                                                   |

### Requests and watchlists

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [Pulsarr](https://github.com/jamcalli/Pulsarr)                   | [jamcalli](https://github.com/jamcalli)                              | [Docs](https://jamcalli.github.io/Pulsarr/) • [Issues](https://github.com/jamcalli/Pulsarr/issues)                                               | [Support](https://ko-fi.com/jamcalli)                                                             |
| [Seerr](https://github.com/seerr-team/seerr)                     | [Seerr Team](https://github.com/seerr-team)                         | [Docs](https://github.com/seerr-team/seerr) • [Issues](https://github.com/seerr-team/seerr/issues)                                              | [Sponsor](https://opencollective.com/seerr)                                                                                                   |

### Downloads, debrid and streaming

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [AIOStreams](https://github.com/Viren070/AIOStreams)              | [Viren070](https://github.com/Viren070)                              | [Docs](https://aiostreams.viren070.me/) • [Issues](https://github.com/Viren070/AIOStreams/issues)                                               | [Sponsor](https://github.com/sponsors/Viren070)                                                    |
| [Clyde (formerly CLI Debrid)](https://github.com/godver3/clyde)  | [godver3](https://github.com/godver3)                                | [Discord](https://discord.gg/ynqnXGJ4hU)                                                                                                         | [Sponsor](https://github.com/sponsors/godver3)                                                    |
| [Decypharr](https://github.com/sirrobot01/decypharr)              | [Mukhtar Akere](https://github.com/sirrobot01)                       | [Docs](https://sirrobot01.github.io/decypharr/) • [Issues](https://github.com/sirrobot01/decypharr/issues)                                     | [Sponsor](https://github.com/sponsors/sirrobot01)                                                 |
| [InfiniDysk](https://github.com/infinidysk/infinidysk)  | [infinidysk](https://github.com/infinidysk)                                  | [Documentation](https://www.infinidysk.com/) • [Issues](https://github.com/infinidysk/infinidysk/issues) • [Migration guide](https://www.infinidysk.com/getting-started/migration/)              | [Support](https://buymeacoffee.com/hoivikaj)                                                        |
| [mediastorm](https://github.com/godver3/mediastorm)              | [godver3](https://github.com/godver3)                                | [README](https://github.com/godver3/mediastorm#readme) • [Issues](https://github.com/godver3/mediastorm/issues)                                  | [Sponsor](https://github.com/sponsors/godver3)                                                   |
| [Riven](https://github.com/rivenmedia/riven)                      | [Riven Media](https://github.com/rivenmedia)                         | [Discord](https://discord.gg/rivenmedia) • [Discussions](https://github.com/orgs/rivenmedia/discussions)                                       | [Sponsor](https://github.com/sponsors/dreulavelle/)                                               |
| [SABnzbd](https://github.com/sabnzbd/sabnzbd) | [SABnzbd Team](https://sabnzbd.org/) | [Docs](https://dumbarr.com/services/optional/sabnzbd/) • [Issues](https://github.com/sabnzbd/sabnzbd/issues) | [Donate](https://sabnzbd.org/donate) |

### Mounts and remote storage

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [AltMount](https://github.com/javi11/altmount)                    | [javi11](https://github.com/javi11)                                  | [Docs](https://altmount.kipsilabs.top/) • [Issues](https://github.com/javi11/altmount/issues)                                                   | —                                                                                                   |
| [rclone](https://github.com/rclone/rclone)                        | [Nick Craig-Wood](https://github.com/ncw)                            | [Docs](https://rclone.org/)                                                                                                                      | [Sponsor](https://rclone.org/sponsor/)                                                            |
| [Zurg](https://github.com/debridmediamanager/zurg-testing)        | [yowmamasita](https://github.com/yowmamasita)                        | [Wiki](https://github.com/debridmediamanager/zurg-testing/wiki)                                                                                 | [Sponsor](https://github.com/sponsors/debridmediamanager)                                         |

### Indexers and indexer management

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [Prowlarr](https://prowlarr.com/)                                 | [Prowlarr Team](https://github.com/Prowlarr/Prowlarr)                | [Docs](https://wiki.servarr.com/) • [Discord](https://prowlarr.com/discord)                                                                       | [Sponsor](https://github.com/sponsors/Prowlarr)                                                   |
| [Zilean](https://github.com/iPromKnight/zilean)                   | [iPromKnight](https://github.com/iPromKnight)                        | [Docs](https://ipromknight.github.io/zilean/) • [Issues](https://github.com/iPromKnight/zilean/issues)                                         | [Sponsor](https://ko-fi.com/W7W616IBNG)                                                                                                   |

### Databases and administration

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [pgAdmin 4](https://www.pgadmin.org/)                             | [pgAdmin Team](https://www.pgadmin.org/development/)                 | [Docs](https://www.pgadmin.org/docs/) • [Support](https://www.pgadmin.org/support/)                                                            | [Donate](https://www.pgadmin.org/donate/)                                                         |
| [phalanx_db](https://github.com/godver3/phalanx_db_hyperswarm)   | [godver3](https://github.com/godver3)                                | [Discord](https://discord.gg/jAmqZJCZJ4)                                                                                                         | [Sponsor](https://github.com/sponsors/godver3)                                                    |
| [PostgreSQL](https://www.postgresql.org/)                         | [Michael Stonebraker](https://en.wikipedia.org/wiki/Michael_Stonebraker) | [Docs](https://www.postgresql.org/docs/)                                                                                                         | [Donate](https://www.postgresql.org/about/#donate/)                                                |

### Dashboard, authentication and access

| Project | Author | Community / Docs / Support | 🍻 Support Dev |
| --- | --- | --- | --- |
| [Authelia](https://github.com/authelia/authelia)                  | [Authelia Team](https://github.com/authelia)                         | [Docs](https://www.authelia.com/) • [Issues](https://github.com/authelia/authelia/issues)                                                       | [Sponsor](https://github.com/sponsors/authelia)                                                           |
| [cloudflared](https://github.com/cloudflare/cloudflared)          | [Cloudflare](https://github.com/cloudflare)                         | [Docs](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) • [Issues](https://github.com/cloudflare/cloudflared/issues) | —                                                                                                   |
| [dmbdb](https://github.com/I-am-PUID-0/dmbdb) | [nicocapalbo](https://github.com/nicocapalbo) | [Issues](https://github.com/I-am-PUID-0/dmbdb/issues) | — |
| [Traefik](https://github.com/traefik/traefik)                    | [Traefik Labs](https://github.com/traefik)                          | [Docs](https://doc.traefik.io/traefik/) • [Issues](https://github.com/traefik/traefik/issues)                                                    | —                                                                                                   |
| [Traefik Proxy Admin](https://github.com/I-am-PUID-0/traefik-proxy-admin) | [I-am-PUID-0](https://github.com/I-am-PUID-0) | [Docs](https://github.com/I-am-PUID-0/traefik-proxy-admin/tree/main/docs) • [Issues](https://github.com/I-am-PUID-0/traefik-proxy-admin/issues) | [Sponsor](https://github.com/sponsors/I-am-PUID-0) |

## ⚖️ Licensing

DUMB is licensed under [GNU GPLv3](LICENSE). Copyright and license notices for
third-party components redistributed in the container image are collected in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Package-manager and runtime
license files are also retained in their standard locations inside the image.

## 🌟 Features

DUMB provides a guided, single-deployment control plane for configurable media
stacks, including:

- Debrid and Usenet workflows, Arr automation, media servers, and request tools
- Music, audiobooks, podcasts, comics and ebooks with Navidrome, Audiobookshelf and Kavita
- Service installation, configuration, lifecycle management, logs, health checks,
  updates, and recovery automation
- Service logs retain native severity across common text, JSON, and logfmt formats;
  Jellyfin rotation and DUMB startup logs show the current records
- Embedded service UIs with optional Traefik and Cloudflare access tooling
- Optional DUMB-managed Authelia identity provider with DUMB and Traefik Proxy
  Admin OIDC linking plus reusable Traefik ForwardAuth protection
- Optional, authenticated Security dashboard with scoped live activity, history,
  integrity checks, audit events and findings. Monitoring is off by default;
  sampling is not a complete record of access or network traffic.
- Metrics, database-health diagnostics, alerts, notifications, and operator
  migration or repair utilities

This README intentionally keeps the overview brief. See the DUMB
[Features documentation](https://dumbarr.com/features/) for the comprehensive
capability, configuration, and settings reference.

### Optional standalone agent

1. On each Linux peer, create a dedicated local directory owned by the running
   account (0700; files 0600). Provision a private CA's public `ca.pem` and a
   separate `cert.pem` and `key.pem` per peer. Use client and server certificates
   for their respective roles, with the agent's IP in the server certificate SAN.
2. In each directory, set `peer.json` fields `version` (1), `node` (same ID),
   `address` (agent bind IP or controller destination IP), `port` (1024–65535)
   and `peer_sha256` (the opposite leaf's DER SHA-256, lowercase hex).
3. On the agent, start with `grants.json` set to `{"version":1,"targets":[]}`.
   From the matching source checkout run `python -m utils.remote_agent DIRECTORY`.
   On the controller check pairing with
   `python -c 'from utils.remote_agent import RemoteAgent; print(RemoteAgent("DIRECTORY").inventory())'`.
   Replace each `DIRECTORY` with that peer's absolute path. DUMB does not start
   the listener automatically.

Use the [agent guide](https://dumbarr.com/dev/features/remote-agents/) for storage
grants and recovery. After an interrupted write, stop the agent, confirm that
workers have exited, and reconcile the exact private scratch names recorded in
`probe-*.json` on the original mounts. Never remove an unverified replacement.
Even if both locations look empty, confirm successful directory syncs on both
original storage parents before manually clearing the receipt, then sync the
agent directory. Never replace the private worker lock files. Four inherited
worker slots bound outstanding probes across listener restarts. Unreconciled
receipts and pending workers prevent new write probes; independent read-only
checks remain available. An unreadable receipt still blocks all write probes:
preserve it for manual reconciliation. A busy or replaced directory can
invalidate its review, including when its contents change. Verify the original
locations and review again rather than retrying a stale approval.

## 🏷️ Container images

The recommended prebuilt image is hosted on [GitHub Container Registry](https://github.com/I-am-PUID-0/DUMB/pkgs/container/dumb). Use `ghcr.io/i-am-puid-0/dumb:latest` for the stable channel or `ghcr.io/i-am-puid-0/dumb:dev` for development builds. Numbered release tags are also available.

The same images continue to be published to [Docker Hub](https://hub.docker.com/r/iampuid0/dumb) as an alternative registry. Existing Docker Hub image references remain supported.

## 🖥️ Proxmox LXC

The Community Scripts helper installs DUMB and its managed services directly in
a Debian LXC without Docker. See the
[Proxmox deployment guide](https://dumbarr.com/deployment/proxmox/) for the
recommended all-in-one topology, native paths, updates, backups, and the
additional considerations for Plex or Arr applications in other LXCs.

## 🐳 Docker-compose
>
> [!NOTE]
> The below "ports" section of the compose should be updated based on the service ports used when needing to be exposed.
> See the below [Default Ports Used](https://github.com/I-am-PUID-0/DUMB?tab=readme-ov-file#-defualt-ports-used) section for more details

```YAML
services:
  DUMB:
    container_name: DUMB
    image: ghcr.io/i-am-puid-0/dumb:latest
    stop_grace_period: 30s
    shm_size: 128mb
    stdin_open: true
    tty: true
    volumes:
      - /home/username/docker/DUMB/config:/config
      - /home/username/docker/DUMB/log:/log
      - /home/username/docker/DUMB/data:/data
      - /home/username/docker/DUMB/mnt/debrid:/mnt/debrid
    environment:
      - TZ=
      - PUID=
      - PGID=
    ports:
      - "3005:3005"
    devices:
      - /dev/fuse:/dev/fuse:rwm
      - /dev/dri:/dev/dri
    cap_add:
      - SYS_ADMIN
    security_opt:
      - apparmor:unconfined
```

## 🌐 Environment Variables

| Variable       | Default  | Description                                                       |
| -------------- | -------- | ------------------------------------------------------------------|
| `PUID`         | `1000`   | Managed-service user ID; must be greater than `0` |
| `PGID`         | `1000`   | Managed-service group ID; must be greater than `0` |
| `TZ`           | `(null)` | Your time zone listed as `Area/Location` |

See the [environment example](.env.example) and [Docker setup guide](https://dumbarr.com/dev/deployment/docker/).

## 🌐 Default Ports Used

The included Compose file publishes only **3005**. These are container defaults, not ports you need to open. Check the assigned port for each instance, especially when two services share a default. See the [port guide](https://dumbarr.com/dev/reference/ports/).

| Service | Default TCP port | Purpose / access |
| --- | ---: | --- |
| AIOStreams | `3006` | Stremio addon configuration and API |
| AltMount | `8088` | Web interface and API for mounted media |
| Audiobookshelf | `13378` | Audiobook and podcast playback, library management and WebSockets |
| Authelia | `9091` | Sign-in portal and authentication API |
| Bazarr | `6767` | Subtitle management for Radarr and Sonarr |
| Chaptarr | `8789` | Book and audiobook automation |
| Cleanuparr | `11011` | Loopback only; use the embedded UI for queue cleanup |
| CLI Battery API (legacy only) | `5001` | Standalone API for legacy CLI Debrid installations |
| cloudflared | — | Outbound Cloudflare Tunnel connector; no local web interface |
| Clyde (formerly CLI Debrid) | `5000` | Debrid library management |
| Decypharr | `8282` | Debrid download client and web interface |
| DUMB API | `8000` | Loopback only; includes the optional Prometheus metrics endpoint |
| DUMB frontend and API gateway | `3005` | Dashboard, REST API and WebSockets for the browser and embedded services |
| Emby Media Server | `8096` | Emby web player and client API |
| InfiniDysk backend | `8080` | API for the InfiniDysk frontend |
| InfiniDysk frontend | `3000` | InfiniDysk web interface |
| Jellyfin Media Server | `8096` | Jellyfin web player and client API |
| Kavita | `5000` | Web reader and OPDS catalog |
| Kometa | — | Scheduled Plex metadata and collection updates; no web interface |
| Lidarr | `8686` | Music library automation |
| Maintainerr | `6246` | Media retention rules and collection management |
| mediastorm | `7777` | Streaming administration at `/admin` |
| Navidrome | `4533` | Music streaming and Subsonic API |
| NeutArr | `9705` | Search automation for Arr services |
| pgAdmin 4 | `5050` | PostgreSQL administration |
| Phalanx DB | `8888` | Database API |
| Plex Media Server | `32400` | Plex web player and client API |
| PostgreSQL | `5432` | SQL connections, not a web interface |
| Profilarr | `6868` | Quality profile management |
| Prowlarr | `9696` | Indexer management and API |
| Pulsarr | `3003` | Plex watchlist automation |
| Radarr | `7878` | Movie library automation |
| rclone mounts | — | Remote storage mounts; no default web listener |
| Riven backend | `8080` | API for the Riven frontend |
| Riven frontend | `3000` | Riven web interface |
| SABnzbd | `8085` | Usenet download queue and API |
| Seerr | `5055` | Media requests and approvals |
| Silo Server | `8070` | Native web interface and API |
| Silo Server | `8071` | Jellyfin-compatible clients |
| Silo Server | `8072` | Audiobookshelf-compatible clients |
| Sonarr | `8989` | TV library automation |
| Sportarr | `1867` | Sports event and replay automation |
| Tautulli | `8181` | Plex activity and playback statistics |
| Traefik | `18081` | Internal dashboard and API for proxy diagnostics |
| Traefik | `18080` | Reverse proxy for embedded interfaces and configured routes |
| Traefik Proxy Admin | `3004` | Route management and diagnostics |
| Whisparr | `6969` | Adult media library automation |
| Zilean | `8182` | Search API and Swagger documentation |
| Zurg | `9090` | WebDAV and web interface |

## 📂 Data Volumes

The following table describes the data volumes used by the container. The mappings
are set via the `-v` parameter or via the docker-compose file within the `volumes:` section. Each mapping is specified with the following
format: `<HOST_DIR>:<CONTAINER_DIR>[:PERMISSIONS]`.

| Container path        | Permissions | Description                                                                          |
| --------------------- | ----------- | -------------------------------------------------------------------------------------|
| `/config`             | rw          | This is where the application stores the dumb_config.json and rclone.config          |
| `/log`                | rw          | This is where the application stores its log files                                   |
| `/data`               | rw          | This is where all services will store their data                                     |
| `/mnt/debrid`         | rw          | This is where the symlinks and rclone mounts will be stored                          |

## 📝 TODO

See the [DUMB roadmap](https://github.com/users/I-am-PUID-0/projects/7) for a list of planned features and enhancements.

## 🚀 Deployment

DUMB allows for the simultaneous or individual deployment of any of the services

For additional details on deployment, see the [DUMB Docs](https://dumbarr.com/services/)

## 🌍 Community

- For questions related to DUMB, see the GitHub [discussions](https://github.com/I-am-PUID-0/DUMB/discussions)
- or create a new [issue](https://github.com/I-am-PUID-0/DUMB/issues) if you find a bug or have an idea for an improvement.
- or join the DUMB [discord server](https://discord.gg/T6uZGy5XYb)
