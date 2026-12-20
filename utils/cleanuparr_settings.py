"""Native-API Cleanuparr bootstrap and non-destructive owned connection setup.

The controller never opens Cleanuparr's databases. Existing administrator accounts,
user connections, disabled links, schedules and cleanup policies remain native.
"""

from __future__ import annotations

import configparser
import copy
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import threading

import defusedxml.ElementTree as ET

from utils.setup_storage import setup_directory
from utils.arrangement_http import ApiClient, ApiError
from utils.config_loader import CONFIG_MANAGER
from utils.core_services import get_core_services
from utils.integration_ownership import fingerprint, read_ownership, write_ownership
from utils.integration_result import ActionResult, emit_action

ARR_TYPES = {
    "sonarr": ("sonarr", 3),
    "radarr": ("radarr", 3),
    "lidarr": ("lidarr", 1),
    "readarr": ("readarr", 1),
    "chaptarr": ("chaptarr", 1),
    "whisparr": ("whisparr", 2),
    "whisparr-v3": ("whisparr", 3),
}
_DIRECTORY = "/config/.dumb-setup/connections/cleanuparr"
_LOCK = threading.RLock()
NATIVE_SECRET_PLACEHOLDER = "\u2022" * 8


class CleanuparrSetupError(ValueError):
    """A credential-free, actionable setup refusal."""


class CleanuparrAssignmentError(CleanuparrSetupError):
    """An opted-in singleton needs an exact helper assignment."""


def _state_path(instance, *, directory=None, write=False):
    root = Path(directory or _DIRECTORY)
    setup_directory(root, create=write)
    if not root.exists():
        if root.is_symlink():
            raise CleanuparrSetupError(
                "Cleanuparr setup storage cannot be a symbolic link."
            )
        return root / (hashlib.sha256(str(instance).encode()).hexdigest() + ".json")
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or any(parent.is_symlink() for parent in root.parents)
    ):
        raise CleanuparrSetupError(
            "Cleanuparr setup storage must be private and controller-owned."
        )
    return root / (hashlib.sha256(str(instance).encode()).hexdigest() + ".json")


def _request(client, method, path, body=None):
    response = client.request(method, path, json=body)
    response.raise_for_status()
    if response.status_code == 204 or not response.text.strip():
        return None
    return response.json()


def _object(value):
    if not isinstance(value, dict):
        raise CleanuparrSetupError("Cleanuparr returned an unsupported API contract.")
    return value


def _rows(value):
    if (
        not isinstance(value, list)
        or len(value) > 1000
        or any(not isinstance(row, dict) for row in value)
    ):
        raise CleanuparrSetupError(
            "Cleanuparr returned an unsupported connection list."
        )
    return value


def instance_url(settings):
    try:
        port = int(settings.get("port") or 11011)
        if not 0 < port < 65536:
            raise ValueError
    except (TypeError, ValueError):
        raise CleanuparrSetupError("Set a valid Cleanuparr listener port.") from None
    base = str(
        settings.get("url_base")
        or (settings.get("env") or {}).get("BASE_PATH")
        or "/cleanuparr"
    ).strip("/")
    if any(character in base for character in "?#\\\r\n:"):
        raise CleanuparrSetupError("Cleanuparr's base path must be relative.")
    return f"http://127.0.0.1:{port}" + (f"/{base}" if base else "")


def authenticated_client(
    instance,
    settings,
    *,
    bootstrap=False,
    client_factory=ApiClient,
    directory=None,
):
    """Use an operator key or bootstrap a genuinely new native account once.

    Generate and persist credentials before account creation, never replace an
    existing account and never complete setup for an account we did not create.
    """
    state_path = _state_path(instance, directory=directory, write=bootstrap)
    state = read_ownership(state_path)
    links = state.get("connections", {})
    if not isinstance(links, dict) or any(
        not isinstance(value, dict) for value in links.values()
    ):
        raise CleanuparrSetupError(
            "Protected native connection ownership is malformed; existing settings were retained."
        )
    scope = fingerprint(
        {"url": instance_url(settings), "config": settings.get("config_dir")}
    )
    if state.get("scope") not in {None, scope}:
        raise CleanuparrSetupError(
            "Cleanuparr setup identity changed; review its protected credentials."
        )
    client = client_factory(instance_url(settings), managed=True)
    key = settings.get("api_key") or state.get("api_key")
    if key:
        if not isinstance(key, str) or len(key) > 8192 or any(c in key for c in "\r\n"):
            raise CleanuparrSetupError("Provide a valid Cleanuparr API key.")
        client.headers["X-Api-Key"] = key
        _object(_request(client, "GET", "/api/configuration/general"))
        if state.get("account_created") and not state.get("initialized"):
            initialize_safe_policy(client)
            state["initialized"] = True
            write_ownership(state_path, state)
        return client, state_path, state
    if not bootstrap:
        raise CleanuparrSetupError(
            "Waiting for Cleanuparr's native account and authorized API key."
        )
    status = _object(_request(client, "GET", "/api/auth/status"))
    if status.get("setupCompleted") and not state.get("account_created"):
        raise CleanuparrSetupError(
            "An existing Cleanuparr account was preserved. Supply its API key to authorize setup."
        )
    if not state.get("account_created"):
        state.update(
            scope=scope, username="dumb-admin", password=secrets.token_urlsafe(36)
        )
        write_ownership(state_path, state)
        response = client.request(
            "POST",
            "/api/auth/setup/account",
            json={"username": state["username"], "password": state["password"]},
        )
        if response.status_code == 409:
            raise CleanuparrSetupError(
                "An existing or interrupted native account needs operator authorization; it was not reset."
            )
        response.raise_for_status()
        state["account_created"] = True
        write_ownership(state_path, state)
    if not status.get("setupCompleted"):
        _request(client, "POST", "/api/auth/setup/complete")
    login = _object(
        _request(
            client,
            "POST",
            "/api/auth/login",
            {
                "username": state["username"],
                "password": state["password"],
            },
        )
    )
    token = _object(login.get("tokens")).get("accessToken")
    if login.get("requiresTwoFactor") or not isinstance(token, str) or not token:
        raise CleanuparrSetupError(
            "Native authentication changed; provide an authorized Cleanuparr API key."
        )
    client.headers["Authorization"] = "Bearer " + token
    key = _object(_request(client, "GET", "/api/account/api-key")).get("apiKey")
    if not isinstance(key, str) or not key:
        raise CleanuparrSetupError(
            "Cleanuparr did not return its native integration key."
        )
    client.headers.pop("Authorization", None)
    client.headers["X-Api-Key"] = key
    state["api_key"] = key
    write_ownership(state_path, state)
    if not state.get("initialized"):
        # Configure safe defaults only for the account created by this adapter.
        # Global dry-run alone does not guard native orphan auto-purge.
        initialize_safe_policy(client)
        state["initialized"] = True
        write_ownership(state_path, state)
    return client, state_path, state


def initialize_safe_policy(client):
    """Pause automation for a newly owned account or explicit migration target."""
    general = _object(_request(client, "GET", "/api/configuration/general"))
    general["dryRun"] = True
    _request(client, "PUT", "/api/configuration/general", general)
    for route in ("queue_cleaner", "download_cleaner", "malware_blocker"):
        document = _object(_request(client, "GET", f"/api/configuration/{route}"))
        document["enabled"] = False
        _request(client, "PUT", f"/api/configuration/{route}", document)
    seeker = _object(_request(client, "GET", "/api/configuration/seeker"))
    seeker.update(searchEnabled=False, proactiveSearchEnabled=False)
    _request(client, "PUT", "/api/configuration/seeker", seeker)


def _arr_instances(configuration):
    for family in ARR_TYPES:
        block = configuration.get(family) or {}
        entries = block.get("instances")
        if isinstance(entries, dict):
            for name, entry in entries.items():
                if isinstance(entry, dict):
                    yield f"{family}.{name}", family, name, entry
        elif block:
            yield family, family, None, block


def arr_connection(identifier, family, name, entry):
    try:
        root = ET.parse(entry["config_file"]).getroot()
        key = (root.findtext(".//ApiKey") or "").strip()
        base = (root.findtext(".//UrlBase") or "").strip().strip("/")
        port = int(entry.get("port") or entry.get("host_port"))
        if not key or not 0 < port < 65536 or any(c in base for c in "?#\\\r\n:"):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError, ET.ParseError):
        raise CleanuparrSetupError(
            "Waiting for the selected Arr's native API configuration."
        ) from None
    app, version = ARR_TYPES[family]
    return app, {
        "name": f"DUMB {identifier}",
        "enabled": True,
        "url": f"http://127.0.0.1:{port}" + (f"/{base}" if base else ""),
        "apiKey": key,
        "version": version,
        "externalUrl": None,
    }


def selected_arr_connections(configuration, settings):
    assignments = settings.get("arr_instances")
    if assignments is not None and (
        not isinstance(assignments, list)
        or len(assignments) > 50
        or any(not isinstance(value, str) for value in assignments)
    ):
        raise CleanuparrSetupError("Choose a bounded list of exact Arr assignments.")
    cores = set(get_core_services(settings))
    selected = []
    for identity, family, name, entry in _arr_instances(configuration):
        if not entry.get("enabled"):
            continue
        if assignments is not None:
            if identity not in assignments:
                continue
        elif name is None and not get_core_services(entry):
            if not entry.get("use_cleanuparr"):
                continue
            enabled_helpers = [
                helper
                for helper in (
                    (configuration.get("cleanuparr") or {}).get("instances") or {}
                ).values()
                if isinstance(helper, dict) and helper.get("enabled")
            ]
            if len(enabled_helpers) != 1:
                raise CleanuparrAssignmentError(
                    "An opted-in unscoped singleton Arr needs an explicit arr_instances assignment when multiple Cleanuparr instances are enabled. Existing connections were preserved."
                )
        elif (
            not entry.get("use_cleanuparr")
            or (cores and not cores.intersection(get_core_services(entry)))
            or (
                name is not None
                and settings.get("arr_instance_name")
                and name != settings["arr_instance_name"]
            )
        ):
            continue
        app, body = arr_connection(identity, family, name, entry)
        selected.append((identity, app, body))
    if assignments is not None and {
        value for value in assignments if not value.startswith("external_arr.")
    } - {item[0] for item in selected}:
        raise CleanuparrSetupError(
            "An assigned Arr is disabled, missing or not initialized."
        )
    return selected


def _connection_public(row, *, downloader=False, credential_digests=None):
    keys = (
        (
            "name",
            "host",
            "typeName",
            "urlBase",
            "username",
            "password",
            "apiKey",
            "httpAuthType",
            "httpAuthUsername",
            "httpAuthPassword",
            "downloadDirectorySource",
            "downloadDirectoryTarget",
        )
        if downloader
        else ("name", "url", "version", "externalUrl", "apiKey")
    )
    result = {key: row.get(key) for key in keys}
    for key in ("apiKey", "password", "httpAuthPassword"):
        if key not in result:
            continue
        value = result[key]
        if value in (None, ""):
            result[key] = None
        elif value == NATIVE_SECRET_PLACEHOLDER:
            result[key] = {
                "credential_digest": (credential_digests or {}).get(key, "unverified")
            }
        else:
            result[key] = {"credential_digest": fingerprint(value)}
    return result


def _credential_digests(row):
    return {
        key: fingerprint(row[key])
        for key in ("apiKey", "password", "httpAuthPassword")
        if row.get(key) not in (None, "")
    }


def reconcile_connection(
    client, state, identity, app, desired, *, downloader=False, apply=True
):
    route = (
        "/api/configuration/download_client"
        if downloader
        else f"/api/configuration/{app}"
    )
    value = _object(_request(client, "GET", route))
    rows = _rows(value.get("clients" if downloader else "instances"))
    links = state.setdefault("connections", {})
    owned = links.get(identity) or {}
    found = [row for row in rows if owned.get("id") and row.get("id") == owned["id"]]
    if not found:
        field = "host" if downloader else "url"
        found = [
            row
            for row in rows
            if str(row.get(field) or "").rstrip("/")
            == str(desired.get(field) or "").rstrip("/")
        ]
    if len(found) > 1:
        raise CleanuparrSetupError(
            "Matching native connections are ambiguous; existing connections were retained."
        )
    if found:
        current = found[0]
        if not owned or owned.get("id") != current.get("id"):
            if _connection_public(current, downloader=downloader) != _connection_public(
                desired, downloader=downloader
            ):
                raise CleanuparrSetupError(
                    "A matching user-managed connection exists; review it in Cleanuparr before adoption."
                )
            return current, False
        if fingerprint(
            _connection_public(
                current,
                downloader=downloader,
                credential_digests=owned.get("credential_digests"),
            )
        ) != owned.get("fingerprint"):
            raise CleanuparrSetupError(
                "An owned Cleanuparr connection was edited; native settings were preserved."
            )
        body = copy.deepcopy(desired)
        body["enabled"] = current.get("enabled", True)
        # Preserve intentional native opt-outs and client path/auth additions.
        if downloader:
            body = {**current, **body}
        if not apply and _connection_public(
            current,
            downloader=downloader,
            credential_digests=owned.get("credential_digests"),
        ) != _connection_public(body, downloader=downloader):
            raise CleanuparrSetupError(
                "The native connection differs from the selected fields; Apply is required before verification."
            )
        if not apply or _connection_public(
            current,
            downloader=downloader,
            credential_digests=owned.get("credential_digests"),
        ) == _connection_public(body, downloader=downloader):
            return current, False
        if downloader:
            result = _object(_request(client, "PUT", f"{route}/{current['id']}", body))
        else:
            result = _object(
                _request(client, "PUT", f"{route}/instances/{current['id']}", body)
            )
    else:
        if not apply:
            raise CleanuparrSetupError(
                "The selected native connection has not been configured."
            )
        endpoint = route if downloader else route + "/instances"
        result = _object(_request(client, "POST", endpoint, desired))
    if not result.get("id"):
        raise CleanuparrSetupError(
            "Cleanuparr did not acknowledge its native connection identity."
        )
    links[identity] = {
        "id": result["id"],
        "app": app,
        "downloader": downloader,
        "fingerprint": fingerprint(
            _connection_public(
                result,
                downloader=downloader,
                credential_digests=_credential_digests(desired),
            )
        ),
        "credential_digests": _credential_digests(desired),
    }
    return result, True


def retire_connections(client, state, selected, *, target_ids=None):
    """Disable only verified owned links removed from an explicit assignment."""
    for identity, owned in (state.get("connections") or {}).items():
        if (
            identity in selected
            or owned.get("downloader")
            or identity.startswith("neutarr:")
        ):
            continue
        if target_ids is not None and identity not in target_ids:
            continue
        app = owned.get("app")
        if app not in {item[0] for item in ARR_TYPES.values()}:
            raise CleanuparrSetupError(
                "Protected Cleanuparr connection ownership is invalid."
            )
        route = f"/api/configuration/{app}"
        rows = _rows(_object(_request(client, "GET", route)).get("instances"))
        row = next((item for item in rows if item.get("id") == owned.get("id")), None)
        if row is None:
            continue
        if fingerprint(
            _connection_public(row, credential_digests=owned.get("credential_digests"))
        ) != owned.get("fingerprint"):
            raise CleanuparrSetupError(
                "An unassigned native connection was edited and was not disabled."
            )
        if row.get("enabled"):
            _request(
                client,
                "PUT",
                f"{route}/instances/{row['id']}",
                {**row, "enabled": False},
            )


def managed_downloaders(configuration, settings):
    assignments = settings.get("downloader_instances")
    if assignments not in (None, [], ["sabnzbd"]):
        raise CleanuparrSetupError(
            "Only the managed SABnzbd client can be automatically assigned; configure other native clients in Cleanuparr."
        )
    entry = configuration.get("sabnzbd") or {}
    if assignments == [] or not entry.get("enabled"):
        return []
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(entry["config_file"], encoding="utf-8") as handle:
            parser.read_file(handle)
        key = parser.get("misc", "api_key").strip().strip('"')
        base = parser.get("misc", "url_base", fallback="").strip().strip('"')
        port = int(entry.get("port") or 8085)
        if (
            not key
            or not 0 < port < 65536
            or any(character in base for character in "?#\\\r\n:")
        ):
            raise ValueError
    except (OSError, KeyError, ValueError, configparser.Error):
        raise CleanuparrSetupError(
            "Waiting for managed SABnzbd's native API key."
        ) from None
    return [
        (
            "sabnzbd",
            "Sabnzbd",
            {
                "name": "DUMB SABnzbd",
                "enabled": True,
                "typeName": "Sabnzbd",
                "host": f"http://127.0.0.1:{port}",
                "apiKey": key,
                "urlBase": base or None,
                "username": None,
                "password": None,
                "httpAuthType": "Basic",
                "httpAuthUsername": None,
                "httpAuthPassword": None,
                "externalUrl": None,
                "downloadDirectorySource": None,
                "downloadDirectoryTarget": None,
            },
        )
    ]


def activate_fresh_searches(client, state, configuration, connections):
    """Start conservative searches once, only for a newly bootstrapped account.

    Existing native policies are never overwritten. Overlap with an enabled
    NeutArr is refused; the explicit transition is the route for that handover.
    """
    if not state.get("account_created") or state.get("search_initialized"):
        return
    desired = {
        identity for identity, _app, _body, downloader in connections if not downloader
    }
    if not desired:
        return
    overlapping = any(
        identity in desired and entry.get("use_neutarr")
        for identity, _family, _name, entry in _arr_instances(configuration)
    ) and any(
        isinstance(entry, dict) and entry.get("enabled")
        for entry in (
            (configuration.get("neutarr") or {}).get("instances") or {}
        ).values()
    )
    desired_urls = {
        body["url"].rstrip("/")
        for _identity, _app, body, downloader in connections
        if not downloader
    }
    for source in (
        (configuration.get("neutarr") or {}).get("instances") or {}
    ).values():
        if not isinstance(source, dict) or not source.get("enabled"):
            continue
        directory = Path(
            (source.get("env") or {}).get("NEUTARR_CONFIG_DIR")
            or str(Path(source.get("config_dir") or "/neutarr/default") / "config")
        )
        for app in ("sonarr", "radarr", "lidarr", "readarr", "whisparr", "eros"):
            path = directory / (app + ".json")
            if not path.exists():
                continue
            if path.is_symlink() or path.stat().st_size > 2 * 1024 * 1024:
                raise CleanuparrSetupError(
                    "NeutArr ownership cannot be safely inspected; use the explicit transition."
                )
            document = json.loads(path.read_text(encoding="utf-8"))
            overlapping |= any(
                row.get("enabled", True)
                and str(row.get("api_url") or row.get("address") or "").rstrip("/")
                in desired_urls
                for row in document.get("instances", [])
                if isinstance(row, dict)
            )
    if overlapping:
        raise CleanuparrSetupError(
            "NeutArr already owns selected automation. Use the explicit transition instead of starting duplicate searches."
        )
    for route in ("queue_cleaner", "download_cleaner", "malware_blocker"):
        if _object(_request(client, "GET", f"/api/configuration/{route}")).get(
            "enabled"
        ):
            raise CleanuparrSetupError(
                "Native cleanup policy changed before first search activation; review it in Cleanuparr."
            )
    seeker = _object(_request(client, "GET", "/api/configuration/seeker"))
    if seeker.get("searchEnabled") or seeker.get("proactiveSearchEnabled"):
        raise CleanuparrSetupError(
            "Native Seeker policy changed before managed activation; it was retained."
        )
    allowed_ids = {
        (state.get("connections", {}).get(identity) or {}).get("id")
        for identity in desired
    }
    if any(
        row.get("arrInstanceId") not in allowed_ids
        for row in seeker.get("instances", [])
    ):
        raise CleanuparrSetupError(
            "Other native connections exist; review global Seeker activation in Cleanuparr."
        )
    for row in seeker.get("instances", []):
        row["enabled"] = True
    seeker.update(
        searchEnabled=True, proactiveSearchEnabled=bool(seeker.get("instances"))
    )
    if not seeker["proactiveSearchEnabled"]:
        raise CleanuparrSetupError(
            "Waiting for Cleanuparr to expose the configured Seeker instances."
        )
    general = _object(_request(client, "GET", "/api/configuration/general"))
    general["dryRun"] = False
    _request(client, "PUT", "/api/configuration/general", general)
    _request(client, "PUT", "/api/configuration/seeker", seeker)
    actual = _object(_request(client, "GET", "/api/configuration/seeker"))
    if not actual.get("proactiveSearchEnabled"):
        raise CleanuparrSetupError("Native search activation could not be read back.")
    state["search_initialized"] = True


def patch_cleanuparr_config(
    result_collector=None,
    *,
    configuration=None,
    target_ids=None,
    client_factory=ApiClient,
):
    config = configuration if configuration is not None else CONFIG_MANAGER.config
    errors = []
    with _LOCK:
        for name, settings in (
            (config.get("cleanuparr") or {}).get("instances") or {}
        ).items():
            if not isinstance(settings, dict) or not settings.get("enabled"):
                continue
            try:
                if settings.get("auto_setup", True) is not True:
                    continue
                client, path, state = authenticated_client(
                    name, settings, bootstrap=True, client_factory=client_factory
                )
                connections = [
                    (identity, app, body, False)
                    for identity, app, body in selected_arr_connections(
                        config, settings
                    )
                ]
                if settings.get("arr_instances") is not None:
                    retire_connections(
                        client,
                        state,
                        set(settings["arr_instances"]),
                        target_ids=target_ids,
                    )
                if target_ids is None:
                    connections += [
                        (identity, app, body, True)
                        for identity, app, body in managed_downloaders(config, settings)
                    ]
                for identity, app, body, downloader in connections:
                    if target_ids is not None and identity not in target_ids:
                        continue
                    native, changed = reconcile_connection(
                        client, state, identity, app, body, downloader=downloader
                    )
                    write_ownership(path, state)
                    route = (
                        "/api/configuration/download_client/test"
                        if downloader
                        else f"/api/configuration/{app}/instances/test"
                    )
                    _request(
                        client,
                        "POST",
                        route,
                        {
                            **body,
                            "apiKey": NATIVE_SECRET_PLACEHOLDER,
                            "clientId" if downloader else "instanceId": native["id"],
                        },
                    )
                    emit_action(
                        ActionResult(
                            action_id=f"cleanuparr.link:{name}->{identity}",
                            service_key="cleanuparr",
                            action="arr_links",
                            instance_key=name,
                            execution="applied" if changed else "already_present",
                            verification="passed",
                            changed=changed,
                            detail="Native connection fields were read back and Cleanuparr's authenticated connection test passed. Native schedules, disabled links and cleanup policy were retained.",
                        ),
                        result_collector,
                    )
                if target_ids is None:
                    activate_fresh_searches(client, state, config, connections)
                    write_ownership(path, state)
            except CleanuparrAssignmentError as error:
                errors.append(
                    f"Cleanuparr {name}: explicit singleton assignment required"
                )
                emit_action(
                    ActionResult(
                        action_id=f"cleanuparr.setup:{name}",
                        service_key="cleanuparr",
                        action="arr_links",
                        instance_key=name,
                        execution="waiting_input",
                        retryable=False,
                        detail=str(error),
                    ),
                    result_collector,
                )
            except (ApiError, OSError, ValueError, TypeError):
                errors.append(
                    f"Cleanuparr {name}: native API/account, assignment or protected ownership needs review"
                )
                emit_action(
                    ActionResult(
                        action_id=f"cleanuparr.setup:{name}",
                        service_key="cleanuparr",
                        action="arr_links",
                        instance_key=name,
                        execution="waiting_dependency",
                        retryable=True,
                        detail="Waiting for Cleanuparr and selected applications' authenticated native APIs. Existing account, connections and policies were preserved; inspect the native account/key and assignment settings.",
                    ),
                    result_collector,
                )
    return not errors, "; ".join(errors) or None


def any_arr_uses_cleanuparr():
    return any(
        entry.get("enabled") and entry.get("use_cleanuparr")
        for _, _, _, entry in _arr_instances(CONFIG_MANAGER.config)
    )


def managed_native_credentials(configuration, instance):
    """Explicit operator reveal only; never return integration keys or metadata."""
    settings = ((configuration.get("cleanuparr") or {}).get("instances") or {}).get(
        instance
    )
    if not isinstance(settings, dict):
        raise CleanuparrSetupError("The configured Cleanuparr instance was not found.")
    state = read_ownership(_state_path(instance))
    expected = fingerprint(
        {"url": instance_url(settings), "config": settings.get("config_dir")}
    )
    if state.get("account_created") is not True or state.get("scope") != expected:
        raise CleanuparrSetupError(
            "DUMB did not create this native account; its login remains under operator control."
        )
    username, password = state.get("username"), state.get("password")
    if (
        not isinstance(username, str)
        or not 3 <= len(username) <= 50
        or not isinstance(password, str)
        or not 8 <= len(password) <= 128
    ):
        raise CleanuparrSetupError(
            "The protected native login is unavailable; existing authentication was not changed."
        )
    return {"instance": instance, "username": username, "password": password}
