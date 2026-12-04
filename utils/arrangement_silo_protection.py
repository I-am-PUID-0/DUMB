"""One-shot, narrowly consented Silo settings with durable restart observation."""

import copy
from datetime import datetime
import re

from utils.arrangement_http import ApiError
from utils.arrangement_media import _state, _values
from utils.arrangement_silo import PREFIX, _client, _libraries_read

_TRASH = "scanner.empty_trash_after_scan"
_SCAN_KEYS = {"scan_libraries", "autoscan_poll", "autoscan_webhook_retry"}


def _request(client, method, path, **kwargs):
    response = client.request(method, PREFIX + path, **kwargs)
    response.raise_for_status()
    value = response.json() if response.content else None
    tag = next(
        (
            str(value)
            for name, value in response.headers.items()
            if name.lower() == "etag"
        ),
        "",
    )
    return value, tag


def _get(client, path, **kwargs):
    return _request(client, "GET", path, **kwargs)[0]


def _boot(value):
    if not isinstance(value, str) or len(value) > 128:
        return False
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _snapshot(client):
    settings, tag = _request(client, "GET", "/admin/settings/effective")
    autoscan = _get(client, "/admin/autoscan/settings")
    server = _get(client, "/admin/server/status")
    runtime = _get(client, "/admin/autoscan/status")
    tasks = _get(client, "/admin/tasks", params={"include_hidden": "true"})
    identity = _get(client, "/system/identity")
    if (
        not all(
            isinstance(value, dict)
            for value in (settings, autoscan, server, runtime, tasks, identity)
        )
        or settings.get(_TRASH) not in {"true", "false"}
        or type(autoscan.get("enabled")) is not bool
        or type(server.get("restart_required")) is not bool
        or type(runtime.get("enabled")) is not bool
        or not isinstance(runtime.get("running_polls"), list)
        or any(
            type(runtime.get(key)) is not int or runtime[key] < 0
            for key in ("active_scans", "accepted_scans", "running_scans")
        )
        or not isinstance(tasks.get("items"), list)
        or (tasks.get("page") or {}).get("has_more") is True
        or not isinstance(identity.get("server_id"), str)
        or not identity["server_id"]
    ):
        raise ValueError("Unsupported native Silo protection observations.")
    states = {}
    for task in tasks["items"]:
        if not isinstance(task, dict):
            raise ValueError("Unsupported Silo task observation.")
        if task.get("key") in _SCAN_KEYS:
            if task["key"] in states or task.get("state") not in {
                "idle",
                "running",
                "cancelling",
            }:
                raise ValueError("Unsupported Silo scan task state.")
            states[task["key"]] = task["state"]
    quiet = (
        runtime["enabled"] is False
        and not runtime["running_polls"]
        and all(
            runtime[key] == 0
            for key in ("active_scans", "accepted_scans", "running_scans")
        )
        and {"scan_libraries", "autoscan_poll"} <= states.keys()
        and all(state == "idle" for state in states.values())
    )
    return {
        "trash": settings[_TRASH] == "true",
        "settings_tag": tag,
        "autoscan": autoscan,
        "restart_required": server["restart_required"],
        "started_at": server.get("started_at"),
        "server_id": identity["server_id"],
        "quiet": quiet,
    }


def protection(action, config, payload, *, apply, factory):
    source = action["source"]
    client = _client(source, config, payload, factory)
    values = _values(payload)
    hold = copy.deepcopy(action.get("pending_protection_restart"))
    snapshot = None
    errors, changed = [], set()
    rows = [
        {
            "key": _TRASH,
            "label": "Empty trash after scan",
            "current": None,
            "requested": False,
            "state": "unconfirmed",
            "api_only": True,
        },
        {
            "key": "autoscan.enabled",
            "label": "Autoscan",
            "current": None,
            "requested": False,
            "state": "unconfirmed",
        },
    ]
    consents = ("disable_empty_trash", "disable_autoscan")

    def evidence():
        return {
            "setting_changes": copy.deepcopy(rows),
            "restart_required": bool(hold)
            or (snapshot["restart_required"] if snapshot else None),
            "runtime_verified": False,
            "outage_simulated": False,
        }

    def checkpoint():
        callback = action.get("_record_progress")
        if not callable(callback):
            raise ValueError("Durable setup progress is unavailable.")
        callback(
            {"pending_protection_restart": copy.deepcopy(hold), "evidence": evidence()}
        )

    def cancelled():
        callback = action.get("_cancel_requested")
        return callable(callback) and callback()

    def set_rows():
        for row, enabled in zip(
            rows, (snapshot["trash"], snapshot["autoscan"]["enabled"])
        ):
            row["current"] = enabled
            if (
                row["state"] not in {"changed", "failed", "unconfirmed"}
                or row["current"] is False
            ):
                row["state"] = (
                    "changed"
                    if row["key"] in changed
                    else ("not_requested" if enabled else "unchanged")
                )

    def result(reason, *, ready=False):
        data = evidence()
        data["runtime_verified"] = ready
        return _state(
            "already_present" if ready else "waiting_input",
            reason,
            verification=(
                "passed" if ready else ("partial" if changed else "not_checked")
            ),
            retryable=False,
            evidence=data,
            missing_inputs=[
                f"{source}::{key}"
                for key, row in zip(consents, rows)
                if row["current"] is True and values.get(f"{source}::{key}") is not True
            ],
            pending_protection_restart=copy.deepcopy(hold),
        )

    try:
        _libraries_read(client)
        sessions = _get(client, "/admin/sessions")
        if not isinstance(sessions, dict) or not isinstance(
            sessions.get("items"), list
        ):
            raise ValueError("Native Silo session access is unavailable.")
        snapshot = _snapshot(client)
        for row in rows:
            row["state"] = "not_requested"
        set_rows()
        if hold is not None:
            if (
                not isinstance(hold, dict)
                or hold.get("phase") not in {"write_unconfirmed", "awaiting_restart"}
                or not _boot(hold.get("started_at"))
                or hold.get("server_id") != snapshot["server_id"]
            ):
                return result(
                    "Silo restart evidence does not match the current server. Preserve the setup record and review its identity before changing protection settings."
                )
            if hold["phase"] == "write_unconfirmed":
                if not _boot(snapshot["started_at"]):
                    return result(
                        "A previous settings write is unconfirmed and Silo's current boot cannot be verified. Preserve the setup record and Recheck."
                    )
                hold.update(phase="awaiting_restart", started_at=snapshot["started_at"])
                checkpoint()
        if apply:
            for index, consent in enumerate(consents):
                row = rows[index]
                if (
                    row["current"] is not True
                    or values.get(f"{source}::{consent}") is not True
                ):
                    continue
                if cancelled():
                    errors.append(
                        "Setup was cancelled. No further settings request was issued; any earlier change and its restart evidence were preserved."
                    )
                    break
                if not _boot(snapshot["started_at"]):
                    errors.append(
                        "Silo's process boot identity is unavailable; no settings write was attempted."
                    )
                    break
                if index == 0:
                    tag = snapshot["settings_tag"]
                    if not re.fullmatch(r'"[^\x00-\x20"\\\x7f]+"', tag):
                        errors.append(
                            "Silo did not supply a strong settings revision. Recheck before agreeing to this change again."
                        )
                        break
                    path, body, headers = (
                        "/admin/settings",
                        {"values": {_TRASH: "false"}},
                        {"If-Match": tag},
                    )
                else:
                    current = _get(client, "/admin/autoscan/settings")
                    if current != snapshot["autoscan"]:
                        row["state"] = "failed"
                        errors.append(
                            "Autoscan settings changed during this attempt. Recheck and agree again; the newer polling choices were preserved."
                        )
                        break
                    if (
                        set(current)
                        != {
                            "enabled",
                            "default_poll_interval_seconds",
                            "debounce_seconds",
                        }
                        or type(current.get("default_poll_interval_seconds")) is not int
                        or not 1
                        <= current["default_poll_interval_seconds"]
                        <= 2147483647
                        or type(current.get("debounce_seconds")) is not int
                        or not 0 <= current["debounce_seconds"] <= 2147483647
                    ):
                        errors.append(
                            "Silo's Autoscan settings contract is unsupported; its polling choices were preserved."
                        )
                        break
                    # This pinned native PUT has no write revision precondition.
                    # Preserve all three fresh values; never invent an If-Match.
                    path, body, headers = (
                        "/admin/autoscan/settings",
                        {**current, "enabled": False},
                        {},
                    )
                previous = copy.deepcopy(hold)
                hold = {
                    "phase": "write_unconfirmed",
                    "started_at": snapshot["started_at"],
                    "server_id": snapshot["server_id"],
                }
                row["state"] = "unconfirmed"
                row["current"] = None
                checkpoint()  # Durable before the non-replayable native request.
                if cancelled():
                    hold = previous
                    row["state"] = "not_requested"
                    row["current"] = (
                        snapshot["trash"]
                        if index == 0
                        else snapshot["autoscan"]["enabled"]
                    )
                    checkpoint()
                    errors.append(
                        "Setup was cancelled before the next settings request. Earlier restart evidence was preserved."
                    )
                    break
                try:
                    _request(client, "PUT", path, headers=headers, json=body)
                except ApiError as error:
                    if error.status_code in {
                        400,
                        401,
                        403,
                        404,
                        405,
                        412,
                        422,
                        428,
                        429,
                    }:
                        hold = previous
                        row["state"] = "failed"
                        checkpoint()
                    errors.append(
                        "Silo did not confirm this settings request. Recheck its current values and agree again before another attempt."
                    )
                    break
                # A restart between preflight and PUT must not count as the
                # operator restart required after that PUT. Bind to the boot
                # observed after the response, and retain uncertainty on error.
                server = _get(client, "/admin/server/status")
                identity = _get(client, "/system/identity")
                if (
                    not isinstance(server, dict)
                    or not _boot(server.get("started_at"))
                    or not isinstance(identity, dict)
                    or identity.get("server_id") != hold["server_id"]
                ):
                    errors.append(
                        "The settings request returned, but its post-write process identity is unconfirmed. Recheck before restarting Silo."
                    )
                    break
                hold.update(phase="awaiting_restart", started_at=server["started_at"])
                checkpoint()
                observed = _snapshot(client)
                if observed["server_id"] != hold["server_id"]:
                    row["state"] = "unconfirmed"
                    row["current"] = None
                    errors.append(
                        "Silo's identity changed during settings readback. The original server's restart evidence was preserved; review the target before retrying."
                    )
                    break
                enabled = (
                    observed["trash"] if index == 0 else observed["autoscan"]["enabled"]
                )
                if enabled is not False or (
                    index == 1 and observed["autoscan"] != body
                ):
                    snapshot = observed
                    set_rows()
                    row["state"] = "unconfirmed"
                    errors.append(
                        "Silo did not confirm the requested values by readback. Recheck its native settings; no request was replayed."
                    )
                    break
                changed.add(row["key"])
                row["state"] = "changed"
                snapshot = observed
                set_rows()
        ready = (
            snapshot["trash"] is False
            and snapshot["autoscan"]["enabled"] is False
            and snapshot["quiet"]
            and snapshot["restart_required"] is False
        )
        if (
            hold
            and hold["phase"] == "awaiting_restart"
            and ready
            and snapshot["server_id"] == hold["server_id"]
            and _boot(snapshot["started_at"])
            and snapshot["started_at"] != hold["started_at"]
        ):
            hold = None
            checkpoint()
        ready = ready and hold is None and not errors
        if ready:
            return result(
                "Silo's saved settings and current process observations satisfy the protection prerequisites. Choose protected mounts and enable the DUMB policy separately.",
                ready=True,
            )
        if errors:
            return result(
                " ".join(errors)
                + (
                    " Restart Silo through its service controls when playback has finished, then Recheck; DUMB has not restarted or cancelled anything."
                    if hold
                    else ""
                )
            )
        if hold or snapshot["restart_required"]:
            return result(
                "The selected settings are saved. When playback has finished, restart Silo through its DUMB service controls, then Recheck. Native Autoscan may show no restart banner; this setup still requires a new process after a settings write."
            )
        if rows[0]["current"] or rows[1]["current"]:
            return result(
                "Review the current settings and agree separately to each needed change, then Apply. Empty trash removes missing library catalog entries, not media files. DUMB will not restart Silo or enable its protection policy."
            )
        return result(
            "The settings are disabled, but Silo still reports scan or poll work, or its task state is unconfirmed. Wait for it to become idle and Recheck; scans were not cancelled."
        )
    except (ApiError, OSError, ValueError, KeyError, TypeError):
        return result(
            "Silo's settings or runtime could not be confirmed. Recheck native authorization and readiness; uncertain requests are not replayed."
            + (
                " A settings attempt remains pending: restart through DUMB controls when idle, then Recheck."
                if hold
                else ""
            )
        )
