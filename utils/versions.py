from utils.global_logger import logger
from utils.download import Downloader
from utils.infinidysk_release_line import infinidysk_commit_on_v1
from utils.infinidysk_v2_runtime import is_v2, runtime_dir
from utils.config_loader import CONFIG_MANAGER
from utils.runtime_paths import pyproject_file
from utils.frontend_source import read_installed_frontend_source
import os, subprocess, json, re, requests, shlex, urllib.parse, ast

PROFILARR_LEGACY_RELEASE_VERSION = "v1.1.4"


def display_version(key: str | None, version: str | None) -> str | None:
    """Hide internal source identity only for ordinary InfiniDysk releases."""
    if key != "infinidysk" or not version:
        return version
    value = str(version).strip()
    match = re.fullmatch(
        r"(?P<release>v?\d+(?:\.\d+){1,3})-(?P<commit>[0-9a-fA-F]{8})",
        value,
    )
    if match:
        return match.group("release")
    return version


def _parse_python_literal_assignments(file_path):
    with open(file_path, "r") as handle:
        tree = ast.parse(handle.read(), filename=str(file_path))

    values = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            values[target.id] = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
    return values


class Versions:
    _latest_release_cache = {}

    def __init__(self):
        self.logger = logger
        self.downloader = Downloader()

    def _get_service_config_for_compare(self, key: str, instance_name: str | None):
        config = None
        if instance_name:
            try:
                config = CONFIG_MANAGER.get_instance(instance_name, key)
            except Exception:
                config = None
        if not isinstance(config, dict):
            fallback = CONFIG_MANAGER.get(key, {})
            config = fallback if isinstance(fallback, dict) else {}
        return config

    def _get_branch_head_marker(
        self, repo_owner: str, repo_name: str, branch_name: str
    ) -> tuple[str | None, str | None]:
        try:
            headers = self.downloader.get_headers()
            branch_ref = urllib.parse.quote(str(branch_name or "").strip(), safe="")
            api_url = f"https://api.github.com/repos/{repo_owner}/{repo_name}/commits/{branch_ref}"
            response = self.downloader.fetch_with_retries(api_url, headers)
            if response and response.status_code == 200:
                data = response.json() if hasattr(response, "json") else {}
                sha = (data or {}).get("sha")
                if sha:
                    return f"{branch_name}-{sha[:8]}", None
            status = response.status_code if response is not None else "no_response"
            return None, f"Unable to resolve branch head sha (status: {status})"
        except Exception as e:
            return None, f"Error resolving branch head sha: {e}"

    def _get_release_commit_marker(
        self, repo_owner: str, repo_name: str, release_tag: str
    ) -> tuple[str | None, str | None]:
        sha, error = self.downloader.get_ref_commit_sha(
            repo_owner, repo_name, release_tag
        )
        if not sha:
            return None, error or "Unable to resolve release tag commit SHA."
        return f"{release_tag}-{sha[:8]}", None

    @staticmethod
    def frontend_installed_source(config=None):
        """Image identity is supplementary; never change version/update policy."""
        root = (
            config.get("config_dir") if isinstance(config, dict) else None
        ) or "/dumb/frontend"
        return read_installed_frontend_source(root)

    @staticmethod
    def display_version(key: str | None, version: str | None) -> str | None:
        return display_version(key, version)

    @staticmethod
    def _normalize_arr_version(version: str | None) -> str | None:
        if not version:
            return version
        value = str(version).strip()
        if value.startswith("v"):
            value = value[1:]
        # Collapse non-digit separators into dots and remove empties
        parts = re.findall(r"\d+", value)
        return ".".join(parts) if parts else value

    @staticmethod
    def _parse_version_tuple(version: str | None) -> tuple | None:
        if not version:
            return None
        value = str(version).strip()
        if value.startswith("v"):
            value = value[1:]
        parts = re.findall(r"\d+", value)
        if not parts:
            return None
        return tuple(int(p) for p in parts)

    def is_latest_release_gt(self, repo_owner: str, repo_name: str, base_version: str):
        cache_key = f"{repo_owner}/{repo_name}"
        if cache_key in self._latest_release_cache:
            latest_tag = self._latest_release_cache[cache_key]
        else:
            latest_tag, error = self.downloader.get_latest_release(
                repo_owner, repo_name, nightly=False, prerelease=False
            )
            if not latest_tag:
                return False, None, error or "Failed to fetch latest release tag"
            self._latest_release_cache[cache_key] = latest_tag

        latest_tuple = self._parse_version_tuple(latest_tag)
        base_tuple = self._parse_version_tuple(base_version)
        if not latest_tuple or not base_tuple:
            return False, latest_tag, "Invalid version format for comparison"
        return latest_tuple >= base_tuple, latest_tag, None

    @staticmethod
    def version_marker_path(config_dir: str, config_file: str | None = None) -> str:
        marker = os.path.join(config_dir, "version.txt")
        if not config_file:
            return marker

        configured_file = os.path.abspath(os.path.expanduser(str(config_file)))
        marker_index = 0
        while True:
            candidate = (
                marker
                if marker_index == 0
                else os.path.join(config_dir, f".dumb-version-{marker_index}.txt")
            )
            marker_index += 1
            if os.path.normcase(os.path.abspath(candidate)) == os.path.normcase(
                configured_file
            ):
                continue
            try:
                if os.path.exists(candidate) and os.path.exists(configured_file):
                    if os.path.samefile(candidate, configured_file):
                        continue
            except OSError as error:
                # Avoid choosing a path whose identity cannot be distinguished
                # from the operator-owned configuration file.
                raise OSError(
                    "Could not safely select a version marker path."
                ) from error
            return candidate

    @staticmethod
    def read_version_marker(
        config_dir: str, config_file: str | None = None
    ) -> str | None:
        try:
            with open(
                Versions.version_marker_path(config_dir, config_file),
                "r",
                encoding="utf-8",
            ) as handle:
                return handle.read().strip() or None
        except OSError:
            return None

    @staticmethod
    def normalize_release_version(value: str | None) -> str:
        value = str(value or "latest").strip()
        if not value or value.lower() == "latest":
            return "latest"
        return value if value.startswith("v") else f"v{value}"

    def resolve_profilarr_release_version(self, instance: dict) -> tuple[str, str]:
        release_version = str(instance.get("release_version") or "latest").strip()
        if release_version.lower() != "latest":
            return release_version, release_version

        repo_owner = str(instance.get("repo_owner") or "Dictionarry-Hub").strip()
        repo_name = str(instance.get("repo_name") or "profilarr").strip()
        latest_version, error = self.downloader.get_latest_release(
            repo_owner, repo_name, nightly=False, prerelease=False
        )
        if latest_version:
            return latest_version, latest_version
        self.logger.warning(
            "Unable to resolve the latest Profilarr release: %s. The downloader "
            "will retry the latest selector during installation.",
            error or "unknown error",
        )

        return release_version, release_version

    def read_arr_version_from_dir(self, key: str, install_dir: str):
        if key == "sportarr":
            # Single-file .NET apphost embeds its versioned Sportarr.Data reference.
            import mmap
            from pathlib import Path

            for path in (
                Path(install_dir) / "Sportarr" / "Sportarr",
                Path(install_dir) / "Sportarr",
            ):
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    with (
                        path.open("rb") as source,
                        mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as image,
                    ):
                        match = re.search(
                            rb"Sportarr\.Data, Version=(\d+\.\d+\.\d+\.\d+), Culture=",
                            image,
                        )
                        if match:
                            return match[1].decode("ascii"), None
                except (OSError, ValueError):
                    pass
            return None, "Sportarr apphost version not found"
        dll_path = os.path.join(
            install_dir, key.capitalize(), f"{key.capitalize()}.Core.dll"
        )
        if not os.path.exists(dll_path):
            return None, f"{key.capitalize()}.Core.dll not found in {install_dir}"
        try:
            result = subprocess.run(
                ["strings", dll_path], capture_output=True, text=True
            )
        except Exception:
            return None, f"Failed to read {dll_path}"
        if result.returncode != 0:
            return None, f"strings failed for {dll_path}: {result.stderr.strip()}"
        grep_string = f"{key.capitalize()}.Common, Version="
        for line in result.stdout.splitlines():
            if grep_string in line:
                match = re.search(r"Version=([\d\.]+)", line)
                if match:
                    return match.group(1), None
                break
        return None, f"{key.capitalize()} version not found in Core.dll"

    def _resolve_arr_install_dir_for_version(self, key: str, instance_name: str | None):
        if not instance_name:
            return f"/opt/{key}"
        instance_slug = instance_name.lower().replace(" ", "_")
        instance_dir = os.path.join(f"/opt/{key}", "instances", instance_slug)
        config = (
            CONFIG_MANAGER.get_instance(instance_name, key) if instance_name else None
        )
        if config:
            if config.get("install_dir"):
                return config["install_dir"]
            if config.get("repo_owner") and config.get("repo_name"):
                if config.get("release_version_enabled") or config.get(
                    "branch_enabled"
                ):
                    return instance_dir
        return f"/opt/{key}"

    def version_check(
        self, process_name=None, instance_name=None, key=None, version_path=None
    ):
        try:
            try:
                config = (
                    CONFIG_MANAGER.get_instance(instance_name, key) if key else None
                )
            except Exception:
                config = None
            if key == "kometa" and isinstance(config, dict) and "instances" in config:
                _, instance = CONFIG_MANAGER.find_key_for_process(process_name)
                config = config["instances"][instance]
            is_file = True
            configured_source_marker = isinstance(config, dict) and (
                str(config.get("commit_sha") or "").strip()
                or config.get("branch_enabled")
            )
            if configured_source_marker and key != "sabnzbd":
                source_marker = self.read_version_marker(
                    config.get("config_dir") or "",
                    config.get("config_file") if key == "kometa" else None,
                )
                if source_marker:
                    return source_marker, None

            if key == "dumb_api_service":
                env_version = (os.environ.get("DUMB_VERSION") or "").strip()
                if env_version:
                    return env_version, None
                version_path = pyproject_file()
                is_file = True
            elif key == "dumb_frontend":
                version_path = "/dumb/frontend/package.json"
                is_file = True
            elif key == "decypharr":
                version_path = "/decypharr/version.txt"
                is_file = True
            elif key == "kometa":
                config = config or CONFIG_MANAGER.get("kometa") or {}
                version_path = self.version_marker_path(
                    config.get("config_dir") or "/kometa", config.get("config_file")
                )
                # Release archives ship VERSION, not DUMB's commit marker.
                # Never expose a custom configuration file as a version.
                if not configured_source_marker and not os.path.exists(version_path):
                    release_file = os.path.join(
                        os.path.dirname(version_path), "VERSION"
                    )
                    custom = config.get("config_file")
                    if (
                        os.path.isfile(release_file)
                        and not os.path.islink(release_file)
                        and not (
                            custom
                            and os.path.exists(custom)
                            and os.path.samefile(custom, release_file)
                        )
                    ):
                        with open(release_file, encoding="ascii") as handle:
                            value = handle.read(128).strip()
                        if re.fullmatch(r"v?\d+\.\d+\.\d+", value):
                            return "v" + value.lstrip("v"), None
                is_file = True
            elif key == "infinidysk":
                config = CONFIG_MANAGER.get("infinidysk") or {}
                if is_v2(config):
                    from utils.infinidysk_v2_runtime import installed_active_v2_version

                    current = installed_active_v2_version(config)
                    return current, (
                        None
                        if current
                        else "Native runtime provenance could not be verified."
                    )
                version_path = os.path.join(
                    (
                        str(runtime_dir(config))
                        if is_v2(config)
                        else config.get("config_dir") or "/infinidysk"
                    ),
                    "version.txt",
                )
                is_file = True
            elif key == "tautulli":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/tautulli"), "version.txt"
                )
                is_file = True
            elif key == "neutarr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                config_dir = config.get("config_dir", "/neutarr/default")
                version_txt = os.path.join(config_dir, "version.txt")
                if os.path.isfile(version_txt):
                    with open(version_txt, "r") as f:
                        version = f.read().strip()
                    if version:
                        return version, None
                version_path = os.path.join(config_dir, "pyproject.toml")
                is_file = True
            elif key == "seerr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/seerr/default"), "version.txt"
                )
                is_file = True
            elif key == "pulsarr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/pulsarr"), "version.txt"
                )
                is_file = True
            elif key == "maintainerr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/maintainerr"), "version.txt"
                )
                is_file = True
            elif key == "navidrome":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("runtime_dir") or "/opt/navidrome", "version.txt"
                )
                is_file = True
            elif key == "kavita":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("runtime_dir") or "/opt/kavita", "version.txt"
                )
                is_file = True
            elif key == "mediastorm":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/mediastorm"),
                    "runtime",
                    "version.txt",
                )
                is_file = True
            elif key in {"audiobookshelf", "chaptarr", "silo", "sabnzbd", "cleanuparr"}:
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("runtime_dir") or f"/opt/{key}", "version.txt"
                )
                is_file = True
            elif key == "aiostreams":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/aiostreams"),
                    "runtime",
                    "version.txt",
                )
                is_file = True
            elif key == "altmount":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/altmount"), "version.txt"
                )
                is_file = True
            elif key == "traefik_proxy_admin":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/traefik-proxy-admin"), "version.txt"
                )
                is_file = True
            elif key == "authelia":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("install_dir", "/authelia"), "version.txt"
                )
                is_file = True
            elif key == "cloudflared":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/cloudflared"), "version.txt"
                )
                is_file = True
            elif key == "profilarr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/profilarr/default"), "version.txt"
                )
                is_file = True
            elif key == "riven_frontend":
                version_path = "/riven/frontend/version.txt"
                is_file = True
            elif key == "cli_debrid":
                version_path = "/cli_debrid/version.txt"
                is_file = True
            elif key == "cli_battery":
                version_path = "/cli_debrid/cli_battery/version.txt"
                is_file = True
            elif key == "phalanx_db":
                version_path = "/phalanx_db/version.txt"
                is_file = True
            elif key == "riven_backend":
                version_path = "/riven/backend/pyproject.toml"
                is_file = True
            elif key == "zilean":
                version_path = "/zilean/version.txt"
                is_file = True
            elif key == "zurg":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = config.get("config_dir") + "/zurg"
                from utils.runtime_install_state import RuntimeInstallState
                from utils.standalone_runtime import read_native_version_marker

                if not os.path.isfile(version_path):
                    return None, "Zurg is not installed."
                controller_path = getattr(CONFIG_MANAGER, "file_path", None)
                receipt = (
                    RuntimeInstallState(controller_path).read("zurg", version_path)
                    if isinstance(controller_path, (str, os.PathLike))
                    else None
                )
                if receipt:
                    return receipt["identity"]["version"], None
                version = read_native_version_marker(
                    os.path.join(config["config_dir"], "version.txt")
                )
                return (
                    (version, None)
                    if version
                    else (
                        None,
                        "Zurg's legacy version is unknown; its installed executable was not run as the controller.",
                    )
                )
            elif key == "jellyfin":
                try:
                    config = CONFIG_MANAGER.get_instance(instance_name, key)
                    if not config:
                        raise ValueError(f"Configuration for {process_name} not found.")
                    result = subprocess.run(
                        ["dpkg-query", "-W", "-f=${Version}", "jellyfin"],
                        capture_output=True,
                        text=True,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        return result.stdout.strip(), None
                    port = config.get("port", 8096)
                    if not port:
                        raise ValueError("Jellyfin port not configured.")
                    url = f"http://localhost:{port}/System/Info/Public"
                    response = requests.get(url, timeout=3)
                    version = response.json().get("Version", None)
                    if version:
                        return version, None
                    else:
                        return None, "Jellyfin version not found in response"
                except Exception as e:
                    return None, f"Error fetching Jellyfin version: {e}"
            elif key == "emby":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = config.get("version_path", "/emby/version.txt")
                is_file = True
            elif key == "bazarr":
                config = CONFIG_MANAGER.get_instance(instance_name, key)
                if not config:
                    raise ValueError(f"Configuration for {process_name} not found.")
                version_path = os.path.join(
                    config.get("config_dir", "/opt/bazarr"), "VERSION"
                )
                is_file = True

            elif key in (
                "sonarr",
                "radarr",
                "prowlarr",
                "sportarr",
                "lidarr",
                "readarr",
                "whisparr",
                "whisparr-v3",
            ):
                try:
                    if not instance_name and process_name:
                        _, instance_name = CONFIG_MANAGER.find_key_for_process(
                            process_name
                        )
                    install_dir = self._resolve_arr_install_dir_for_version(
                        key, instance_name
                    )
                    return self.read_arr_version_from_dir(key, install_dir)
                except Exception:
                    return None, f"Error reading {key} version"
            elif key == "plex":
                try:
                    result = subprocess.run(
                        ["/usr/lib/plexmediaserver/Plex Media Server", "--version"],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        timeout=5,
                    )
                    if result.returncode == 0:
                        version = result.stdout.strip()
                        return version, None
                    return None, f"Failed to get version: {result.stderr.strip()}"
                except Exception as e:
                    return None, f"Error running Plex binary: {e}"
            elif key == "postgres":
                try:
                    result = subprocess.run(
                        ["psql", "--version"], capture_output=True, text=True
                    )
                    if result.returncode == 0:
                        version = result.stdout.strip().split()[-1]
                        return version, None
                    return None, "psql not found or failed"
                except FileNotFoundError:
                    return None, "psql binary not found"
            elif key == "pgadmin":
                try:
                    import glob

                    version_files = glob.glob(
                        "/pgadmin/venv/lib/python*/site-packages/pgadmin4/version.py"
                    )
                    if version_files:
                        version_values = _parse_python_literal_assignments(
                            version_files[0]
                        )
                        release = version_values.get("APP_RELEASE")
                        revision = version_values.get("APP_REVISION")
                        suffix = version_values.get("APP_SUFFIX", "")
                        if release is not None and revision is not None:
                            version = f"{release}.{revision}"
                            if suffix:
                                version += f"-{suffix}"
                            return version, None
                    return None, "pgAdmin version info not found"
                except Exception as e:
                    return None, f"Error extracting pgAdmin version: {e}"
            elif key == "rclone":
                try:
                    result = subprocess.run(
                        ["rclone", "--version"], capture_output=True, text=True
                    )
                    if result.returncode == 0:
                        version_line = result.stdout.strip().splitlines()[0]
                        version = version_line.split()[1]
                        return version, None
                    else:
                        return None, "rclone --version failed"
                except FileNotFoundError:
                    return None, "rclone binary not found"
                except Exception as e:
                    return None, f"Error reading rclone version: {e}"
            elif key == "traefik":
                try:
                    config = CONFIG_MANAGER.get("traefik", {})
                    command = config.get("command")
                    traefik_bin = "/traefik/traefik"
                    if isinstance(command, str):
                        command = shlex.split(command)
                    if isinstance(command, list) and command:
                        traefik_bin = command[0]
                    from utils.runtime_install_state import RuntimeInstallState
                    from utils.standalone_runtime import read_native_version_marker

                    if not os.path.isfile(traefik_bin):
                        return None, "Traefik is not installed."
                    controller_path = getattr(CONFIG_MANAGER, "file_path", None)
                    receipt = (
                        RuntimeInstallState(controller_path).read(
                            "traefik", traefik_bin
                        )
                        if isinstance(controller_path, (str, os.PathLike))
                        else None
                    )
                    if receipt:
                        return receipt["identity"]["version"], None
                    for marker in (
                        os.path.join(os.path.dirname(traefik_bin), "VERSION"),
                        os.path.join(
                            config.get("config_dir") or os.path.dirname(traefik_bin),
                            "traefik.version",
                        ),
                    ):
                        version = read_native_version_marker(marker)
                        if version:
                            return version, None
                    return (
                        None,
                        "Traefik's legacy version is unknown; its installed executable was not run as the controller.",
                    )
                except Exception as e:
                    return None, f"Error reading Traefik version: {e}"

            # Some services do not expose a local version marker.
            if not version_path:
                return None, None

            if is_file:
                try:
                    with open(version_path, "r") as f:
                        version = None
                        if key == "dumb_frontend":
                            try:
                                data = json.load(f)
                                version = f'v{data["version"]}'
                            except (json.JSONDecodeError, KeyError) as e:
                                version = None
                        elif (
                            key == "riven_frontend"
                            or key == "cli_debrid"
                            or key == "cli_battery"
                            or key == "phalanx_db"
                        ):
                            version = f"v{f.read().strip()}"
                        elif (
                            key == "riven_backend"
                            or key == "dumb_api_service"
                            or key == "neutarr"
                        ):
                            for line in f:
                                if line.startswith("version = "):
                                    version_raw = (
                                        line.split("=")[1].strip().strip('"').strip("'")
                                    )
                                    if key == "neutarr":
                                        version = version_raw
                                    else:
                                        match = re.search(r"v?\d+(\.\d+)*", version_raw)
                                        version = (
                                            match.group(0) if match else version_raw
                                        )
                                    if key == "riven_backend":
                                        version = f"v{version}"
                                    break
                            else:
                                version = None
                        elif (
                            key == "zilean"
                            or key == "decypharr"
                            or key == "infinidysk"
                            or key == "tautulli"
                            or key == "bazarr"
                            or key == "huntarr"
                            or key == "seerr"
                            or key == "pulsarr"
                            or key == "maintainerr"
                            or key == "mediastorm"
                            or key == "aiostreams"
                            or key == "audiobookshelf"
                            or key == "chaptarr"
                            or key == "cleanuparr"
                            or key == "sabnzbd"
                            or key == "silo"
                            or key == "altmount"
                            or key == "traefik_proxy_admin"
                            or key == "authelia"
                            or key == "cloudflared"
                            or key == "profilarr"
                            or key == "emby"
                            or key == "navidrome"
                            or key == "kometa"
                            or key == "kavita"
                        ):
                            version = f.read().strip()
                        if version:
                            return version, None
                        else:
                            return None, "Version not found"
                except FileNotFoundError:
                    return None, f"Version file not found: {version_path}"
            if not is_file:
                try:
                    result = subprocess.run(
                        [version_path, "version"], capture_output=True, text=True
                    )
                    if result.returncode == 0:
                        version_info = result.stdout.strip()
                        version = version_info.split("\n")[-1].split(": ")[-1]
                        return version, None
                    else:
                        return None, "Version not found"
                except FileNotFoundError:
                    return None, f"Version file not found: {version_path}"
        except Exception as e:
            self.logger.error(
                f"Error reading current version for {process_name} from {version_path}: {e}"
            )
            return None, str(e)

    def version_write(self, process_name, key=None, version_path=None, version=None):
        try:
            if key == "dumb_frontend":
                version_path = version_path or "/dumb/frontend/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "zilean":
                version_path = "/zilean/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "decypharr":
                version_path = "/decypharr/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "infinidysk":
                config = CONFIG_MANAGER.get("infinidysk") or {}
                if is_v2(config):
                    # Native markers are publisher provenance; never rewrite them.
                    return None
                version_path = version_path or os.path.join(
                    config.get("config_dir") or "/infinidysk", "version.txt"
                )
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "tautulli":
                version_path = version_path or "/tautulli/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "huntarr":
                version_path = version_path or "/huntarr/default/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "seerr":
                version_path = version_path or "/seerr/default/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "pulsarr":
                version_path = version_path or "/pulsarr/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "maintainerr":
                version_path = version_path or "/maintainerr/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "traefik_proxy_admin":
                version_path = version_path or "/traefik-proxy-admin/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "authelia":
                version_path = version_path or "/authelia/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "cloudflared":
                version_path = version_path or "/cloudflared/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "neutarr":
                version_path = version_path or "/neutarr/default/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "profilarr":
                version_path = version_path or "/profilarr/default/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "kometa":
                config = CONFIG_MANAGER.get("kometa") or {}
                if "instances" in config:
                    _, instance = CONFIG_MANAGER.find_key_for_process(process_name)
                    config = config["instances"][instance]
                if not config:
                    try:
                        config = CONFIG_MANAGER.get_instance(None, "kometa") or {}
                    except Exception:
                        config = {}
                marker_dir = (
                    os.path.dirname(version_path)
                    if version_path
                    else config.get("config_dir") or "/kometa"
                )
                version_path = self.version_marker_path(
                    marker_dir, config.get("config_file")
                )
                with open(version_path, "w") as f:
                    f.write(version)
            elif key == "emby":
                version_path = version_path or "/emby/version.txt"
                with open(version_path, "w") as f:
                    f.write(version)
            return True, None
        except FileNotFoundError:
            return False, f"Version file not found: {version_path}"
        except Exception as e:
            return False, str(e)

    def compare_versions(
        self,
        process_name,
        repo_owner,
        repo_name,
        instance_name,
        key,
        nightly=False,
        prerelease=False,
        *,
        source_config=None,
    ):
        try:
            # An override preview must compare the requested channel rather
            # than re-reading a saved branch from the configuration manager.
            config = (
                source_config
                if source_config is not None
                else self._get_service_config_for_compare(key, instance_name)
            )
            if key == "infinidysk" and is_v2(config):
                from utils.infinidysk_v2_runtime import (
                    compare_v2_releases,
                    installed_active_v2_version,
                    resolve_v2_release,
                    validate_active_v2_selection,
                )

                valid, error = validate_active_v2_selection(config)
                current = installed_active_v2_version(config)
                if not valid or not current:
                    return False, {
                        "message": error
                        or "Native runtime provenance could not be verified.",
                        "current_version": current,
                        "latest_version": None,
                    }
                plan = resolve_v2_release(config)
                order = compare_v2_releases(plan["release"], current)
                return order > 0, {
                    "message": (
                        "Native release update is available."
                        if order > 0
                        else (
                            "Native database downgrades are not supported."
                            if order < 0
                            else "No updates available."
                        )
                    ),
                    "current_version": current,
                    "latest_version": plan["release"],
                }
            if key in (
                "decypharr",
                "infinidysk",
                "neutarr",
                "maintainerr",
                "profilarr",
            ) and bool(config.get("branch_enabled")):
                branch_name = (config.get("branch") or "main").strip() or "main"
                latest_branch_version, error = self._get_branch_head_marker(
                    repo_owner, repo_name, branch_name
                )
                if not latest_branch_version:
                    self.logger.error(
                        "Failed to get the current branch head for %s: %s",
                        process_name,
                        error,
                    )
                    raise Exception(error)

                current_version, error = self.version_check(
                    process_name, instance_name, key
                )
                if not current_version:
                    self.logger.error(
                        "Failed to get the current version for %s: %s",
                        process_name,
                        error,
                    )
                    current_version = "0.0.0"
                    self.logger.error(
                        "Setting current version to 0.0.0 for %s", process_name
                    )

                if current_version == latest_branch_version:
                    return False, {
                        "message": "No branch updates available",
                        "current_version": current_version,
                        "latest_version": latest_branch_version,
                    }

                return True, {
                    "message": "Branch update available",
                    "current_version": current_version,
                    "latest_version": latest_branch_version,
                }

            latest_release_version = None
            error = None
            if (
                key == "infinidysk"
                and prerelease
                and str(repo_owner or "").strip().lower() == "infinidysk"
                and str(repo_name or "").strip().lower() == "infinidysk"
            ):
                rc_sha, _ = self.downloader.get_ref_commit_sha(
                    repo_owner, repo_name, "rc"
                )
                if rc_sha:
                    on_v1, reason = infinidysk_commit_on_v1(rc_sha, self.downloader)
                    if on_v1:
                        latest_release_version = "rc"
                    elif on_v1 is None:
                        error = f"infinidysk rc check failed: {reason}"
            if not latest_release_version and not error:
                latest_release_version, error = self.downloader.get_latest_release(
                    repo_owner, repo_name, nightly=nightly, prerelease=prerelease
                )
            if not latest_release_version:
                self.logger.error(
                    f"Failed to get the latest release for {process_name}: {error}"
                )
                raise Exception(error)
            current_version, error = self.version_check(
                process_name, instance_name, key
            )
            if not current_version:
                self.logger.error(
                    f"Failed to get the current version for {process_name}: {error}"
                )
                current_version = "0.0.0"
                self.logger.error(
                    f"Setting current version to 0.0.0 for {process_name}"
                )
                # raise Exception(error)
            if key in (
                "sonarr",
                "radarr",
                "prowlarr",
                "sportarr",
                "lidarr",
                "readarr",
                "whisparr",
                "whisparr-v3",
            ):
                normalized_current = self._normalize_arr_version(current_version)
                normalized_latest = self._normalize_arr_version(latest_release_version)
            else:
                normalized_current = current_version
                normalized_latest = latest_release_version
            if key == "dumb_frontend" and not (nightly or prerelease):
                # Image builds can contain the next frontend version before a
                # stable tag exists. Branch/commit and explicit release targets
                # are handled separately by the updater.
                current_semver = re.fullmatch(
                    r"v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?"
                    r"(?:\+[0-9A-Za-z.-]+)?",
                    str(current_version or "").strip(),
                )
                stable_semver = re.fullmatch(
                    r"v?(\d+)\.(\d+)\.(\d+)(?:\+[0-9A-Za-z.-]+)?",
                    str(latest_release_version or "").strip(),
                )
                if current_semver and stable_semver:
                    current_base = tuple(map(int, current_semver.group(1, 2, 3)))
                    latest_base = tuple(map(int, stable_semver.group(1, 2, 3)))
                    if current_base > latest_base or (
                        current_base == latest_base and not current_semver.group(4)
                    ):
                        return False, {
                            "message": "Installed frontend is current or ahead of the latest stable release",
                            "current_version": current_version,
                            "latest_version": latest_release_version,
                            "releases_behind": 0,
                        }
            if key == "dumb_api_service" and re.match(
                r"^v?\d+(?:\.\d+){1,3}-dev\.\d+$",
                str(current_version or "").strip(),
            ):
                dev_base = str(current_version).split("-dev.", 1)[0]
                dev_base_tuple = self._parse_version_tuple(dev_base)
                latest_tuple = self._parse_version_tuple(latest_release_version)
                if dev_base_tuple and latest_tuple and dev_base_tuple > latest_tuple:
                    return False, {
                        "message": "Development build is ahead of the latest stable release",
                        "current_version": current_version,
                        "latest_version": latest_release_version,
                    }
            if key == "infinidysk":
                # InfiniDysk release installs persist tag-shortSHA so DUMB can
                # detect a moved rolling/prerelease tag. Compare against the
                # same immutable marker instead of repeatedly comparing the
                # marker with GitHub's plain tag name.
                normalized_latest, marker_error = self._get_release_commit_marker(
                    repo_owner, repo_name, latest_release_version
                )
                if not normalized_latest:
                    raise Exception(marker_error)
            if nightly and key != "infinidysk":
                current_date = ".".join(str(normalized_current).split(".")[0:3])
                latest_date = ".".join(str(normalized_latest).split(".")[0:3])
                if current_date == latest_date:
                    return False, {
                        "message": "No updates available (same nightly date)",
                        "current_version": current_version,
                        "latest_version": latest_release_version,
                    }
            if normalized_current == normalized_latest:
                return False, {
                    "message": "No updates available",
                    "current_version": self.display_version(key, current_version),
                    "latest_version": latest_release_version,
                    **(
                        {"releases_behind": 0}
                        if key in {"dumb_api_service", "dumb_frontend"}
                        else {}
                    ),
                }
            else:
                update_info = {
                    "message": "Update available",
                    "current_version": self.display_version(key, current_version),
                    "latest_version": latest_release_version,
                }
                if key in {"dumb_api_service", "dumb_frontend"}:
                    releases_behind, distance_error = (
                        self.downloader.count_releases_behind(
                            repo_owner,
                            repo_name,
                            current_version,
                            latest_release_version,
                            prerelease=prerelease,
                            nightly=nightly,
                        )
                    )
                    if releases_behind is not None:
                        update_info["releases_behind"] = releases_behind
                    elif distance_error:
                        self.logger.debug(
                            "Could not determine release distance for %s: %s",
                            process_name,
                            distance_error,
                        )
                return True, update_info
        except Exception as e:
            self.logger.error(
                f"Exception during version comparison {process_name}: {e}"
            )
            return False, str(e)
