"""Native Silo v2 setup; its Jellyfin listener is not the administrator API."""

from __future__ import annotations

from utils.arrangement_http import ApiClient
from utils.arrangement_media import (
    MediaInputError,
    UnsupportedMediaVersion,
    _library_specs,
    _match,
    _resource,
    _state,
    _values,
)

PREFIX = "/api/v2"


def schema_fields(resource, config, payload=None):
    del config, payload
    if resource["service_key"] != "silo":
        return []
    return [
        {
            "key": f"{resource['id']}::{key}",
            "resource_id": resource["id"],
            "service_key": "silo",
            "label": label,
            "type": kind,
            "required": False,
            "description": "Used only for an explicitly fresh Silo server; existing accounts are preserved.",
        }
        for key, label, kind in (
            ("admin_username", "Initial Silo administrator name", "string"),
            ("admin_email", "Initial Silo administrator email", "string"),
            ("admin_password", "Initial Silo administrator password", "password"),
        )
    ]


def _client(source, config, payload, factory, token=None):
    cfg = _resource(config, source)
    values = _values(payload)
    if token is None:
        token = values.get(f"{source}::api_key") or cfg.get("api_key")
        if not token:
            policies = ((config.get("dumb") or {}).get("media_protection") or {}).get(
                "services"
            ) or []
            token = next(
                (
                    entry.get("api_key")
                    for entry in policies
                    if entry.get("process_name") == cfg.get("process_name")
                ),
                "",
            )
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return factory(
        f"http://127.0.0.1:{int(cfg.get('port') or 8070)}",
        headers=headers,
        managed=True,
        timeout=10,
    )


def _request(client, method, path, **kwargs):
    response = client.request(method, PREFIX + path, **kwargs)
    response.raise_for_status()
    return response.json() if response.content else None


def _libraries_read(client):
    value = _request(client, "GET", "/libraries")
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        raise UnsupportedMediaVersion("Silo's native library response is unavailable.")
    # This operation is explicitly a bounded complete collection in this native
    # contract. A newly paginated contract must not silently hide libraries.
    if (value.get("page") or {}).get("has_more") is True:
        raise UnsupportedMediaVersion("The Silo library response is incomplete.")
    rows = []
    for row in value["items"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("paths"), list)
            or not row.get("id")
        ):
            raise UnsupportedMediaVersion("Invalid native Silo library identity.")
        rows.append(
            {
                "id": str(row["id"]),
                "name": row.get("name"),
                "type": row.get("type"),
                "paths": row["paths"],
            }
        )
    return rows


def _account(action, config, payload, apply, factory):
    source = action["source"]
    client = _client(source, config, payload, factory)
    status = _request(client, "GET", "/system/setup")
    fresh = status.get("needs_setup") if isinstance(status, dict) else None
    if fresh is False:
        _libraries_read(client)
        return _state(
            "already_present",
            "Silo administrator access was verified and existing accounts were preserved. Apply the separate library task to create or reuse your selected libraries.",
            verification="passed",
            evidence={"account": "passed", "libraries_created": 0},
        )
    if fresh is not True:
        raise UnsupportedMediaVersion(
            "Silo did not report an explicit first-account state."
        )
    values = _values(payload)
    required = [
        f"{source}::{name}"
        for name in ("admin_username", "admin_email", "admin_password")
    ]
    missing = [
        key
        for key in required
        if not isinstance(values.get(key), str) or not values[key].strip()
    ]
    if missing:
        return _state(
            "waiting_input",
            "Provide the first Silo administrator's name, email and password, or complete initial setup in Silo.",
            missing_inputs=missing,
        )
    if not apply:
        return _state(
            "planned",
            "Silo explicitly reports a fresh server. Apply this setup action to create its first administrator.",
        )
    # Re-read immediately before the non-replayable mutation. Silo also holds a
    # database-wide first-account lock and refuses a concurrent initialization.
    latest = _request(client, "GET", "/system/setup")
    if not isinstance(latest, dict) or latest.get("needs_setup") is not True:
        raise MediaInputError(
            "Silo initialization changed. Recheck before creating any account."
        )
    created = _request(
        client,
        "POST",
        "/auth/setup",
        json={
            "username": values[required[0]].strip(),
            "email": values[required[1]].strip(),
            "password": values[required[2]],
            "create_default_profile": True,
        },
    )
    token = created.get("access_token") if isinstance(created, dict) else None
    if not isinstance(token, str) or not token:
        raise MediaInputError(
            "The Silo account was created but application authorization could not be verified. Complete authorization in Silo; existing accounts will not be reset."
        )
    authenticated = _client(source, config, payload, factory, token)
    dedicated = _request(
        authenticated,
        "POST",
        "/admin/api-keys",
        json={"label": "DUMB Setup", "scopes": []},
    )
    key = dedicated.get("key") if isinstance(dedicated, dict) else None
    if not isinstance(key, str) or not key:
        raise MediaInputError(
            "Create a dedicated Silo administrator application key in Silo and provide it to DUMB."
        )
    _libraries_read(_client(source, config, payload, factory, key))
    return _state(
        "applied",
        "The first Silo administrator and dedicated application key were verified. Library setup and mount protection are separate tasks.",
        verification="passed",
        evidence={"account": "passed", "libraries_created": 0},
        _private_values={f"{source}::api_key": key},
        _clear_inputs=[f"{source}::admin_password"],
    )


def _libraries(action, config, payload, apply, factory):
    source = action["source"]
    specs = _library_specs(payload, source, "silo")
    if not specs:
        return _state(
            "waiting_input",
            "Select Silo movie or TV libraries and their existing mounted media paths.",
            missing_inputs=[f"{source}::libraries"],
        )
    if any(spec["media_type"] not in {"movie", "show"} for spec in specs):
        raise MediaInputError(
            "DUMB's Silo library setup currently supports movies and TV shows."
        )
    client = _client(source, config, payload, factory)
    existing = _libraries_read(client)
    missing, selected = [], []
    for spec in specs:
        # Reuse the conservative name/path matcher, with Silo's native types.
        native = {
            **spec,
            "media_type": "movies" if spec["media_type"] == "movie" else "series",
        }
        selected.append(native)
        if _match(native, existing, "audiobookshelf") is None:
            missing.append((spec, native))
    if not missing:
        return _state(
            "already_present",
            "The selected native Silo libraries match their types and source paths.",
            verification="passed",
            evidence={
                "libraries": len(specs),
                "configuration": "passed",
                "playback_tested": False,
                "initial_scans_requested": 0,
            },
        )
    creation_missing = sum(not spec["create"] for spec, _ in missing)
    scan_missing = sum(not spec["scan_on_create"] for spec, _ in missing)
    if creation_missing or scan_missing:
        approvals = []
        for count, label in (
            (creation_missing, "Library-creation approval"),
            (scan_missing, "Initial-scan approval"),
        ):
            if count:
                approvals.append(
                    f"{label} is missing for {count} selected "
                    + ("library." if count == 1 else "libraries.")
                )
        return _state(
            "waiting_input",
            " ".join(approvals)
            + " Silo always starts an initial scan when creating a library. No libraries were created.",
            missing_inputs=[f"{source}::libraries"],
            evidence={
                "libraries_missing": len(missing),
                "creation_approvals_missing": creation_missing,
                "scan_approvals_missing": scan_missing,
                "libraries_created": 0,
                "initial_scans_requested": 0,
            },
        )
    if not apply:
        return _state(
            "planned",
            "Apply the reviewed native Silo library creation and initial scans.",
        )
    created = 0
    for spec, native in missing:
        # Repeat discovery per mutation; never overwrite an existing library's
        # roots, remove another library or trust a stale preview for a retry.
        current = _libraries_read(client)
        if _match(native, current, "audiobookshelf") is not None:
            continue
        body = {
            "name": spec["name"],
            "type": native["media_type"],
            "paths": spec["paths"],
        }
        if spec.get("language"):
            body["metadata_language"] = spec["language"]
        _request(client, "POST", "/libraries", json=body)
        created += 1
        if _match(native, _libraries_read(client), "audiobookshelf") is None:
            raise MediaInputError(
                "Silo library creation was not confirmed. Recheck its current native libraries before retrying."
            )
    verified = _libraries_read(client)
    if any(_match(native, verified, "audiobookshelf") is None for native in selected):
        raise MediaInputError(
            "Not all selected Silo libraries could be verified. Recheck the current native libraries before retrying; existing libraries were preserved."
        )
    return _state(
        "applied" if created else "already_present",
        "Native Silo libraries and source paths were verified. Initial scans were explicitly authorized; successful playback remains a separate check.",
        verification="passed",
        evidence={
            "libraries": len(specs),
            "configuration": "passed",
            "playback_tested": False,
            "libraries_created": created,
            "initial_scans_requested": created,
        },
    )


def _protection(action, config, payload, factory):
    client = _client(action["source"], config, payload, factory)
    _libraries_read(client)
    sessions = _request(client, "GET", "/admin/sessions")
    if not isinstance(sessions, dict) or not isinstance(sessions.get("items"), list):
        raise UnsupportedMediaVersion(
            "Silo native session access could not be verified."
        )
    settings = _request(client, "GET", "/admin/settings/effective")
    restart = _request(client, "GET", "/admin/server/status")
    autoscan = _request(client, "GET", "/admin/autoscan/settings")
    if (
        not isinstance(settings, dict)
        or not isinstance(restart, dict)
        or not isinstance(autoscan, dict)
    ):
        raise UnsupportedMediaVersion(
            "Silo protection prerequisites could not be verified."
        )
    if (
        settings.get("scanner.empty_trash_after_scan") != "false"
        or restart.get("restart_required") is not False
    ):
        return _state(
            "waiting_input",
            "Disable Silo's empty-trash-after-scan setting and restart Silo after playback has finished; then recheck library protection.",
        )
    if autoscan.get("enabled") is not False:
        return _state(
            "waiting_input",
            "Disable Silo autoscan before enabling DUMB's online scan guard; this native version cannot acknowledge a guarded autoscan change.",
        )
    return _state(
        "already_present",
        "Silo accepted native session/library access and its online protection prerequisites. Choose protected mounts and enable the policy explicitly.",
        verification="passed",
        evidence={
            "session_access": "passed",
            "library_access": "passed",
            "outage_simulated": False,
        },
    )


def dispatch(action, config, payload, *, apply, client_factory=ApiClient):
    if action.get("service_key") != "silo" or action.get("action") not in {
        "account",
        "libraries",
        "protection",
    }:
        return None
    if action["action"] == "account":
        return _account(action, config, payload, apply, client_factory)
    if action["action"] == "libraries":
        return _libraries(action, config, payload, apply, client_factory)
    return _protection(action, config, payload, client_factory)
