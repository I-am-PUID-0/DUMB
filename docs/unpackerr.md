# Unpackerr

Unpackerr is an optional archive extractor for explicitly configured Arr apps
and watched folders. DUMB manages its pinned Linux binary and process lifecycle.
It does not copy Arr API keys, download paths, or folder paths from other DUMB
services.

## Safe setup

Unpackerr is disabled by default. Its initial file is created at
`/config/unpackerr/unpackerr.conf`, inside DUMB's persistent `/config` volume.
The file is created with mode `0600`, and installation preserves an existing
file byte for byte. DUMB's generated file has no Arr entries, folder watchers,
or enabled web server, so it cannot begin extraction on first run.

The first attempt to start Unpackerr installs the pinned binary if needed, then
blocks until the configuration file is valid and contains at least one explicit
extraction source. Edit the file in the persistent config volume and start the
service again. The minimum valid TOML shape is:

```toml
[webserver]
metrics = false
pprof = false
listen_addr = ""
ui_password = ""

[sonarr.main]
url = "http://sonarr:8989"
api_key = "REPLACE_WITH_YOUR_SONARR_API_KEY"
```

Use a named `[sonarr.<name>]`, `[radarr.<name>]`, `[lidarr.<name>]`, or
`[readarr.<name>]` table with the URL and API key from that specific app.
Unpackerr treats Whisparr as a Radarr API, so configure it as
`[radarr.whisparr]`. A folder-only setup can instead add, for example:

```toml
[folder.downloads]
path = "/data/downloads"
```

The path above is an example, not a DUMB default. Choose a directory Unpackerr
can read and where it is safe to extract archives. Unpackerr can delete source
archives after import if configured to do so; review its upstream defaults and
settings before enabling deletion.

Set `listen_addr = ""` to keep Unpackerr's HTTP server disabled. If you enable
the server, bind it to an explicit loopback address such as
`127.0.0.1:5656` and set `ui_password` to `username:password` with a password of
at least 20 characters. DUMB rejects public listeners, port-only listeners,
`noauth`, empty or weak passwords, missing `webserver.listen_addr`, and configs
without an explicit Arr or folder source. The generated defaults keep metrics
and pprof off. No temporary first-run password is generated or written to logs.

The generic DMBDB service view exposes `config_file` in the process config but
does not return the TOML contents. The existing generic service-config route is
not used for Unpackerr because DUMB may run with authentication disabled and the
file contains Arr API keys. Until a dedicated authenticated editor is
available, edit the file through the persistent config volume or a local
container shell. The process start error names the file and missing requirement
without echoing its contents.

## Runtime and release contract

DUMB is pinned to Unpackerr `v1.1.1`. It selects only the matching official
Linux `386`, `amd64`, `arm64`, or `armv7` tarball and verifies the published
SHA-256 digest before extraction. `auto_update` is false; changing the pin and
digest requires a reviewed DUMB code change. Unsupported platforms and release
versions fail closed.

The service appears in `GET /api/process/processes` with
`config_key: "unpackerr"` and the non-secret `config.config_file` path. Starting
an incomplete configuration fails before a child process is created. DMBDB can
show this path and the start error; a future configuration panel should use a
dedicated authenticated API that validates the structured fields server-side
and never returns stored secrets unnecessarily.

Upstream references: [configuration](https://unpackerr.zip/docs/install/configuration/),
[web UI](https://unpackerr.zip/docs/install/web-ui/), and
[v1.1.1 release](https://github.com/Unpackerr/unpackerr/releases/tag/v1.1.1).
