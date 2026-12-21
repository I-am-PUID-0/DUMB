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
| [dmbdb](https://github.com/nicocapalbo/dmbdb) | [nicocapalbo](https://github.com/nicocapalbo) | [Issues](https://github.com/nicocapalbo/dmbdb/issues) | — |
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
- Optional Audiobookshelf audiobook, podcast, and eBook libraries managed alongside the media stack
- Optional Kavita comic, manga, ebook, and PDF libraries with an embedded reader
- Service installation, configuration, lifecycle management, logs, health checks,
  updates, and recovery automation
- Service logs retain native severity across common text, JSON, and logfmt formats;
  Jellyfin rotation and DUMB startup logs show the current records
- Embedded service UIs with optional Traefik and Cloudflare access tooling
- Optional DUMB-managed Authelia identity provider with DUMB and Traefik Proxy
  Admin OIDC linking plus reusable Traefik ForwardAuth protection
- Metrics, database-health diagnostics, alerts, notifications, and operator
  migration or repair utilities

This README intentionally keeps the overview brief. See the DUMB
[Features documentation](https://dumbarr.com/features/) for the comprehensive
capability, configuration, and settings reference.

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

The following table lists the required environment variables used by the container. The environment variables are set via the `-e` parameter or via the docker-compose file within the `environment:` section or with a .env file saved to the config directory. Value of this parameter is listed as `<VARIABLE_NAME>=<Value>`

Variables required by DUMB:

| Variable       | Default  | Description                                                       |
| -------------- | -------- | ------------------------------------------------------------------|
| `PUID`         | `1000`   | Managed-service user ID; must be greater than `0` |
| `PGID`         | `1000`   | Managed-service group ID; must be greater than `0` |
| `TZ`           | `(null)` | Your time zone listed as `Area/Location` |

DUMB verifies and repairs ownership of its managed paths at every startup,
including nested entries in `/config`. Startup stops with an error when it
cannot verify ownership of a required path. Keep `PUID` and `PGID` aligned with
an existing `DUMB` account. Changing them on an installed system requires a
controlled account and persistent-data ownership migration. Nested mounts
inside `/config` are managed on the host and are not traversed by DUMB. Host
mount rules can prevent ownership changes, including read-only mounts, network
filesystems with root squashing, and restrictive ACLs. In those cases, align
the host-side UID/GID or mount permissions with DUMB.

To keep startup work bounded, the ownership check examines at most 100,000
entries and skips branches deeper than 64 directory levels. DUMB logs a warning
when either limit is reached and leaves the unexamined entries unchanged.

See the [.env.example](https://github.com/I-am-PUID-0/DUMB/blob/master/.env.example)

## 🌐 Default Ports Used

> [!NOTE]
> The below examples are default and may be configurable with the use of additional environment variables.

The following table describes the ports used by the container. The mappings are set via the `-p` parameter or via the docker-compose file within the `ports:` section. Each mapping is specified with the following format: `<HOST_PORT>:<CONTAINER_PORT>[:PROTOCOL]`.

| Container port | Protocol | Description                                                                          |
| -------------- | -------- | ------------------------------------------------------------------------------------ |
| `3006`         | TCP      | AIOStreams - Web UI/API accessible at the assigned port                              |
| `8088`         | TCP      | AltMount - Web UI/API accessible at the assigned port                                |
| `13378`        | TCP      | Audiobookshelf - Web UI/API accessible at the assigned port                          |
| `8789`         | TCP      | Chaptarr - Optional audiobook/ebook automation, native UI at `/chaptarr/`               |
| `11011`        | TCP      | Cleanuparr - Internal loopback UI/API; access through DUMB's embedded interface       |
| `8085`         | TCP      | SABnzbd - Optional local downloader; server, storage and Arr setup are manual         |
| `9091`         | TCP      | Authelia - Identity portal/API accessible at the assigned port                       |
| `6767`         | TCP      | Bazarr - Web UI accessible at the assigned port                                      |
| `5001`         | TCP      | Standalone CLI Battery API for legacy CLI Debrid sources only                       |
| `5000`         | TCP      | Clyde (formerly CLI Debrid) web UI                                                  |
| `8282`         | TCP      | Decypharr -  Web UI accessible at the assigned port                                  |
| `8000`         | TCP      | DUMB API - The API is accessible at the assigned port                                |
| `4533`         | TCP      | Navidrome - Web UI/Subsonic API; host publication is not configured by default       |
| `5000`         | TCP      | Kavita - Web UI/API; host publication is not configured by default                   |
| `3005`         | TCP      | DUMB frontend -  Web UI accessible at the assigned port                              |
| `8096`         | TCP      | Emby Media Server - Web UI accessible at the assigned port (default HTTP)            |
| `8080`         | TCP      | InfiniDysk backend - The API is accessible at the assigned port                          |
| `3000`         | TCP      | InfiniDysk frontend - Web UI accessible at the assigned port                             |
| `8096`         | TCP      | Jellyfin Media Server - Web UI accessible at the assigned port (default HTTP)        |
| `8686`         | TCP      | Lidarr - Web UI accessible at the assigned port                                      |
| `6246`         | TCP      | Maintainerr - Web UI accessible at the assigned port                                  |
| `9705`         | TCP      | NeutArr - Web UI accessible at the assigned port                                     |
| `5050`         | TCP      | pgAdmin 4 -  Web UI accessible at the assigned port                                  |
| `8888`         | TCP      | Phalanx DB - The API is accessible at the assigned port                              |
| `32400`        | TCP      | Plex Media Server -  Web UI accessible at the assigned port                          |
| `5432`         | TCP      | PostgreSQL - The SQL server is accessible at the assigned port                       |
| `6868`         | TCP      | Profilarr - Web UI accessible at the assigned port                                   |
| `9696`         | TCP      | Prowlarr - Web UI accessible at the assigned port                                    |
| `3003`         | TCP      | Pulsarr - Web UI accessible at the assigned port                                     |
| `7878`         | TCP      | Radarr - Web UI accessible at the assigned port                                      |
| `8080`         | TCP      | Riven backend - The API is accessible at the assigned port                           |
| `3000`         | TCP      | Riven frontend -  Web UI accessible at the assigned port                             |
| `5055`         | TCP      | Seerr - Web UI accessible at the assigned port                                       |
| `8070`         | TCP      | Silo Server - Native web UI and API                                                  |
| `8071`         | TCP      | Silo Server - Jellyfin compatibility listener                                        |
| `8072`         | TCP      | Silo Server - Audiobookshelf compatibility listener                                  |
| `8989`         | TCP      | Sonarr - Web UI accessible at the assigned port                                      |
| `8181`         | TCP      | Tautulli - Web UI accessible at the assigned port                                    |
| `18080`        | TCP      | Traefik - Reverse proxy entrypoint for embedded UIs and TPA-managed routes           |
| `18081`        | TCP      | Traefik - Dashboard/API used by Traefik Proxy Admin diagnostics                      |
| `3004`         | TCP      | Traefik Proxy Admin - Web UI/API accessible at the assigned port                     |
| `6969`         | TCP      | Whisparr - Web UI accessible at the assigned port                                    |
| `8182`         | TCP      | Zilean - The API and Web UI (/swagger/index.html) is accessible at the assigned port |
| `9090`         | TCP      | Zurg -  Web UI accessible at the assigned port                                       |

Navidrome is disabled by default and port `4533` is not published by DUMB's Compose
configuration. If external Subsonic clients need direct access, add a manual
Compose mapping such as `4533:4533` (or `<HOST_PORT>:4533`) to the DUMB service;
this intentionally exposes Navidrome on that host port. The built-in Traefik UI
route remains available when Navidrome is enabled.

### Navidrome

Navidrome is optional and disabled by default. It follows the official latest
release or an exact pinned release, stores its database and settings under
`/config/navidrome`, and uses `/data/music` as its default library. DUMB restricts
artwork uploads to administrators, opts out of insights collection, and configures the app's base
path as `/navidrome`. FFmpeg must be available at `/usr/bin/ffmpeg` in the image.
The private `PasswordEncryptionKey` is stored at
`/config/navidrome/.dumb-secrets/PasswordEncryptionKey`; include that file in
backups. If a database exists but the key file is missing, Navidrome will not
start until the original key is restored. A custom relative `DbPath` also
requires the private key to be provisioned before first start because its
effective path depends on the service working directory.

### Kavita

Kavita is optional and disabled by default. DUMB installs an official stable
Linux release on amd64 or arm64, checks its published SHA-256 digest, and keeps
replaceable program files under `/opt/kavita` separate from persistent
configuration and library state under `/data/kavita`. DUMB configures the app's
base path as `/kavita/` and keeps that state through runtime updates and service
reset. Releases older than `v0.9.2` are blocked because of a known authorization
vulnerability. The embedded UI uses DUMB's service route; publish Kavita's
current listener port only when a direct OPDS client needs it.

`cloudflared` does not expose a local web UI port. It opens an outbound Cloudflare Tunnel connection and forwards public hostname traffic to DUMB Traefik.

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
