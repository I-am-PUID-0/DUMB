"""Explicit setup-only Chaptarr registration using Prowlarr's Readarr adapter."""

from __future__ import annotations

import copy
import os
import re
import secrets
import threading
from urllib.parse import urlsplit

from utils.arrangement_adoption import preview
from utils.arrangement_connections import (
    DependencyNeeded,
    InputNeeded,
    UnsupportedContract,
    _client,
    _ledger_path,
    _list,
    _native,
    _outcome,
    _request,
    _values,
)
from utils.arrangement_link_actions import selected_targets
from utils.integration_ownership import fingerprint, read_ownership, write_ownership

_LOCK = threading.Lock()
_ROUTE = "/api/v1/applications"
_NAME = "DUMB Chaptarr"
_BOOK_CATEGORIES = [3030, 7000, 7010, 7020, 7030, 7040, 7050, 7060]
_FIELDS = {"baseUrl", "apiKey", "prowlarrUrl", "syncCategories"}
_POLICIES = {"disabled", "addOnly", "fullSync"}


def eligible(config):
    """Selecting a download core alone never opts a book library into indexer sync."""
    settings = config.get("chaptarr") or {}
    if not isinstance(settings, dict) or settings.get("use_prowlarr") is not True:
        return False
    from utils.chaptarr_connections import selected_core

    try:
        return settings.get("enabled") is True and bool(selected_core(settings))
    except ValueError:
        return False


def _fields(row):
    fields = _list(row.get("fields"))
    named = {field.get("name"): field for field in fields}
    if len(named) != len(fields) or not _FIELDS.issubset(named):
        raise UnsupportedContract(
            "Prowlarr did not advertise the required Readarr fields."
        )
    return named


def _snapshot(row, api_key):
    fields = _fields(row)
    if fields["apiKey"].get("value") not in (api_key, "********"):
        raise InputNeeded("Review the changed Chaptarr application key in Prowlarr.")
    return {
        **{
            key: row.get(key)
            for key in ("name", "implementation", "configContract", "syncLevel", "tags")
        },
        **{name: fields[name].get("value") for name in _FIELDS - {"apiKey"}},
        "apiKey": "[configured]",
    }


def _persist(path, record):
    # The private writer fsyncs the file and renames atomically. Flush the
    # directory entry too: a lost response must still have a durable intent.
    write_ownership(path, record)
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if read_ownership(path) != record:
        raise OSError("Could not verify Prowlarr ownership storage.")


def _existing(client, url, key, record):
    pending = record.get("pending") or {}
    saved_id = record.get("id")
    if record and (
        not isinstance(pending, dict)
        or (saved_id is not None and (type(saved_id) is not int or saved_id <= 0))
        or (
            saved_id is None
            and not re.fullmatch(
                re.escape(_NAME) + r" [0-9a-f]{10}", str(pending.get("name", ""))
            )
        )
    ):
        raise InputNeeded(
            "Review the incomplete Chaptarr ownership record before retrying."
        )
    matches = []
    for row in _list(_request(client, "GET", _ROUTE)):
        # Detect a manually named application even when its URL uses localhost
        # or omitted the required /chaptarr base. Never repair it implicitly.
        endpoints = [
            urlsplit(str(field.get("value") or ""))
            for field in _list(row.get("fields", []))
            if str(field.get("name") or "").lower() == "baseurl"
        ]
        if (
            (saved_id is not None and row.get("id") == saved_id)
            or str(row.get("name") or "").lower() in {_NAME.lower(), "chaptarr"}
            or str(row.get("name") or "").lower().startswith(_NAME.lower() + " ")
            or any(
                endpoint.hostname in {"127.0.0.1", "localhost", "::1"}
                and endpoint.port == urlsplit(url).port
                for endpoint in endpoints
            )
        ):
            matches.append(row)
    if not matches and (not record or (pending and saved_id is None)):
        return None
    if len(matches) == 1 and record:
        row = matches[0]
        if type(row.get("id")) is int and row["id"] > 0:
            signature = fingerprint(_snapshot(row, key))
            if saved_id == row["id"] and signature == record.get("signature"):
                return row
            # An interrupted PUT must retain the exact saved ID. A POST
            # whose response was lost can only match our per-attempt label
            # *and* the complete expected projection, never the URL alone.
            if (
                pending
                and saved_id in (None, row["id"])
                and row.get("name") == pending["name"]
                and signature == pending["signature"]
            ):
                return row
    raise InputNeeded(
        "The Chaptarr application in Prowlarr is user-managed, missing, ambiguous or changed. Review it in Prowlarr; no existing link was adopted."
    )


def _test(client, row):
    if _request(client, "POST", _ROUTE + "/test", body=row) not in (
        None,
        [],
        {},
        "",
        "{}",
    ):
        raise InputNeeded(
            "Prowlarr reported findings when testing the Chaptarr connection."
        )


def apply_selected(
    action, config, payload, operation, *, client_factory, ownership_directory
):
    """Use one protected identity for ordinary, preview and explicit-policy setup."""
    with _LOCK:
        return _apply_selected(
            action, config, payload, operation, client_factory, ownership_directory
        )


def _apply_selected(
    action, config, payload, operation, client_factory, ownership_directory
):
    from utils.chaptarr_connections import chaptarr_endpoint

    source = action["source"]
    selected = selected_targets(source, config, payload)
    if not source.startswith("prowlarr.") or selected is None or not eligible(config):
        raise InputNeeded(
            "Opt Chaptarr into Prowlarr, choose a core and select its exact Prowlarr assignment."
        )
    retiring = "chaptarr" not in selected
    if retiring and not (
        action.get("retirement_pending") or action.get("retirement_required")
    ):
        raise InputNeeded("The Chaptarr connection is not selected.")
    values = _values(payload)
    expected_source = copy.deepcopy(_native(config, source))
    cfg, source_url, source_key = expected_source
    book = copy.deepcopy(config["chaptarr"])
    planned = (payload.get("optional_service_options") or {}).get("chaptarr") or {}
    if any(
        planned.get(k, book.get(k)) != book.get(k)
        for k in ("core_service", "use_prowlarr")
    ):
        raise InputNeeded(
            "Chaptarr setup choices changed. Review the current setup and create a fresh plan."
        )
    if cfg.get("arr_instances") is not None and cfg.get("arr_instances") != selected:
        raise InputNeeded(
            "Apply the current Prowlarr assignment before connecting Chaptarr."
        )
    if cfg.get("enabled") is not True:
        raise InputNeeded("Enable the selected Prowlarr instance first.")
    if not (values.get(source + "::api_key") or source_key):
        raise DependencyNeeded()
    try:
        target_url, key = chaptarr_endpoint(book)
    except ValueError:
        raise DependencyNeeded() from None

    def check():
        cancelled = action.get("_cancel_requested")
        try:
            unchanged = (
                not (cancelled and cancelled())
                and eligible(config)
                and config.get("chaptarr") == book
                and selected_targets(source, config, payload) == selected
                and _native(config, source) == expected_source
                and chaptarr_endpoint(book) == (target_url, key)
            )
        except (ValueError, OSError):
            unchanged = False
        if not unchanged:
            raise InputNeeded(
                "Prowlarr setup was cancelled or the selected connection changed. Review the current settings before retrying."
            )

    check()
    client, _ = _client(config, source, values, client_factory)
    identity = source + "::chaptarr"
    scope = fingerprint(
        [client._setup_ownership_scope, cfg.get("config_dir"), target_url, key]
    )
    ledger = _ledger_path(ownership_directory, identity)
    record = read_ownership(ledger)
    if record and record.get("scope") != scope:
        raise InputNeeded(
            "The managed Prowlarr or Chaptarr identity changed. Review the existing connection."
        )
    existing = _existing(client, target_url, key, record)
    if retiring and not existing:
        raise InputNeeded("No owned Chaptarr application was found to retire.")

    if existing:
        desired = copy.deepcopy(existing)
    else:
        schemas = [
            row
            for row in _list(_request(client, "GET", _ROUTE + "/schema"))
            if row.get("implementation") == "Readarr"
        ]
        if len(schemas) != 1 or schemas[0].get("configContract") != "ReadarrSettings":
            raise UnsupportedContract(
                "A unique Prowlarr Readarr application schema is required for Chaptarr."
            )
        desired = copy.deepcopy(schemas[0])
        desired.pop("id", None)
        name = (record.get("pending") or {}).get("name") or _NAME
        if name == _NAME and operation in {"apply", "retry"}:
            name += " " + secrets.token_hex(5)
        desired.update(name=name, tags=[], syncLevel="addOnly")
        fields = _fields(desired)
        fields["baseUrl"]["value"] = target_url
        fields["prowlarrUrl"]["value"] = source_url
        fields["apiKey"]["value"] = key
        fields["syncCategories"]["value"] = list(_BOOK_CATEGORIES)
    policy = (
        "disabled"
        if retiring
        else values.get(source + "::sync_level", desired["syncLevel"])
    )
    if policy not in _POLICIES:
        raise InputNeeded("Choose a supported Prowlarr synchronization policy.")
    desired["syncLevel"] = policy
    before = _snapshot(existing, key) if existing else {}
    after = _snapshot(desired, key)
    changed = before != after
    if operation in {"preview", "inspect"}:
        check()
        proposal = preview(
            _ledger_path(
                ownership_directory, identity + ".preview", write=operation == "preview"
            ),
            identity + scope,
            before,
            after,
            managed=True,
            operation=operation,
        )
        return _outcome(
            "waiting_input" if changed else "already_present",
            "The Chaptarr link was inspected without changing Prowlarr. New application names include a short unique suffix.",
            evidence=proposal,
        )
    if changed:
        if operation not in {"apply", "retry"}:
            raise InputNeeded(
                "Apply the selected Chaptarr connection before verification."
            )
        # No write until the installed Readarr adapter actually accepts Chaptarr.
        if not retiring:
            check()
            _test(client, desired)
        # The native test can take time. Never apply a stale selection or overwrite
        # a concurrent edit (including fields outside DUMB's managed projection).
        if _existing(client, target_url, key, record) != existing:
            raise InputNeeded(
                "The native Prowlarr application changed. Recheck before applying."
            )
        check()
        ledger = _ledger_path(ownership_directory, identity, write=True)
        intent = {
            "scope": scope,
            "id": existing["id"] if existing else None,
            "signature": fingerprint(before) if existing else None,
            "pending": {"signature": fingerprint(after), "name": desired["name"]},
        }
        _persist(ledger, intent)
        check()
        if existing:
            saved_id = existing["id"]
            _request(client, "PUT", f"{_ROUTE}/{saved_id}", body=desired)
        else:
            saved = _request(client, "POST", _ROUTE, body=desired)
            saved_id = saved.get("id") if isinstance(saved, dict) else None
            if type(saved_id) is not int or saved_id <= 0:
                raise InputNeeded(
                    "Prowlarr did not return an application identity. Review the saved connection."
                )
        expected = {"scope": scope, "id": saved_id, "signature": fingerprint(after)}
        existing = _existing(client, target_url, key, expected)
    active = policy != "disabled"
    check()
    if active:
        _test(client, existing)
        check()
    if record.get("pending") and operation not in {"apply", "retry"}:
        return _outcome(
            "waiting_input",
            "The last Prowlarr write was interrupted. Retry to confirm the saved connection and finish recording ownership.",
        )
    if operation in {"apply", "retry"} and (changed or record.get("pending")):
        # Finalization is retriable even when the prior API response or the
        # final ledger write failed. Inspection never promotes a pending link.
        _persist(
            ledger,
            {"scope": scope, "id": existing["id"], "signature": fingerprint(after)},
        )
    return _outcome(
        "applied" if changed else "already_present",
        (
            "Prowlarr's Chaptarr application was read back and tested. This does not verify indexer sync or imports."
            if active
            else "Prowlarr's Chaptarr application was read back with synchronization disabled."
        ),
        verification="passed" if active or retiring else "unavailable",
        evidence={
            "level": "connection_test" if active else "configuration_readback",
            "target": "chaptarr",
            "retired": retiring,
            "enabled": active,
        },
    )
