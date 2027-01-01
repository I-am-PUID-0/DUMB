"""Create-only book download clients. Neither generic Arr imports nor queue cleanup."""

from __future__ import annotations

import copy
import re
from urllib.parse import urlsplit

from utils.arrangement_connections import (
    InputNeeded,
    UnsupportedContract,
    _list,
    _request,
    _outcome,
)
from utils.arrangement_external_provider import (
    _decypharr_protocol_fields,
    _items,
    _protocol_version,
    _sab_category_ready,
)
from utils.arrangement_http import ApiClient
from utils.arrangement_providers import _client, _read_config, _request as _settings
from utils.chaptarr_connections import (
    ChaptarrNotReady,
    categories,
    native_test_passed,
    selected_core,
)

_ROUTE = "/downloadclient"
_QBIT = "QBittorrent"
_SAB = "Sabnzbd"
_CONTRACT = "Chaptarr must expose native audiobook and ebook download categories."
_CONFLICT = "A book client already uses this name, route or category with different settings. Review it in Chaptarr; no existing client was replaced."


def _fields(row):
    fields = _list(row.get("fields"))
    result = {}
    for field in fields:
        name = field.get("name")
        if not isinstance(name, str) or not name or name in result:
            raise UnsupportedContract(_CONTRACT)
        result[name] = field.get("value")
    return result


def _desired(schemas, core, implementation, overrides):
    matches = [row for row in schemas if row.get("implementation") == implementation]
    if (
        len(matches) != 1
        or matches[0].get("configContract") != implementation + "Settings"
    ):
        raise UnsupportedContract(_CONTRACT)
    body = copy.deepcopy(matches[0])
    if not overrides.keys() <= _fields(body).keys():
        raise UnsupportedContract(_CONTRACT)
    for field in body["fields"]:
        name = field["name"]
        if name in overrides:
            field["value"] = overrides[name]
        elif name in {"username", "password", "apiKey", "musicCategory"}:
            field["value"] = ""
    body.pop("id", None)
    body.update(
        name="DUMB "
        + {
            "decypharr": "Decypharr",
            "infinidysk": "InfiniDysk",
            "altmount": "AltMount",
        }[core]
        + (" (torrent)" if implementation == _QBIT else " (Usenet)"),
        enable=True,
        removeCompletedDownloads=False,
        removeFailedDownloads=False,
        priority=1,
        tags=[],
    )
    return body


def _matching(rows, desired):
    expected = _fields(desired)
    impl = desired["implementation"]
    matches = []
    for row in rows:
        fields = _fields(row)
        same_name = str(row.get("name") or "").casefold() == desired["name"].casefold()
        same_endpoint = fields.get("host") in ("localhost", "127.0.0.1", "::1") and str(
            fields.get("port")
        ) == str(expected["port"])
        book_labels = {
            expected[k].casefold() for k in ("audiobookCategory", "ebookCategory")
        }
        uses_label = any(
            str(fields.get(k) or "").casefold() in book_labels
            for k in ("audiobookCategory", "ebookCategory", "musicCategory")
        )
        if not same_name and not (
            row.get("implementation") == impl and (same_endpoint or uses_label)
        ):
            continue
        if (
            matches
            or row.get("implementation") != impl
            or row.get("enable") is not True
            or type(row.get("id")) is not int
            or row["id"] < 1
            or not same_endpoint
            or fields.get("useSsl") is not False
            or (fields.get("urlBase") or "") != expected["urlBase"]
            or any(
                fields.get(key) != expected[key]
                for key in ("audiobookCategory", "ebookCategory")
            )
            or (impl == _QBIT and fields.get("username") != expected["username"])
        ):
            raise InputNeeded(_CONFLICT)
        matches.append(row)
    return matches[0] if matches else None


def _binding(row):
    if row is None:
        return None
    return (
        row["id"],
        row.get("name"),
        row.get("implementation"),
        row.get("configContract"),
        _fields(row),
    )


def _test(client, body):
    outcome = _request(client, "POST", _ROUTE + "/test", body=body)
    if not native_test_passed(outcome, body):
        raise InputNeeded(
            "The native Chaptarr download-client test failed. Check provider access and both categories."
        )


def _append_categories(current, names):
    if not isinstance(current, list) or any(
        not isinstance(value, str) for value in current
    ):
        raise UnsupportedContract("Unrecognized download category list.")
    result = list(current)
    for name in names:
        matches = [value for value in result if value.casefold() == name.casefold()]
        if matches and matches != [name]:
            raise InputNeeded(
                "Review duplicate or case-conflicting categories in the selected download service."
            )
        if not matches:
            result.append(name)
    return result


def _callbacks(document):
    # Decypharr serializes a case-sensitive name-keyed map in arbitrary order.
    # Only check case aliases against the two requested book categories.
    indexed = {}
    for row in _list(document.get("arrs", [])):
        name = row.get("name")
        if not isinstance(name, str) or not name.strip() or name in indexed:
            raise InputNeeded(
                "Review missing or duplicate Decypharr callback names before setup."
            )
        indexed[name] = row
    return indexed


def _register_decypharr(client, cfg, document, names, url, key, base, check):
    callbacks = _callbacks(document)
    rows = list(callbacks.values())
    current = document.get("categories", [])
    updated = _append_categories(current, names)

    def overlaps(row):
        host = urlsplit(str(row.get("host") or ""))
        return str(row.get("name") or "").casefold() in {
            name.casefold() for name in names
        } or (
            host.hostname in {"127.0.0.1", "localhost", "::1"}
            and host.port == urlsplit(url).port
        )

    # qBittorrent login can persist another callback for the ebook category.
    # Accept either or both only when each is the exact intended binding.
    desired = {name: {"name": name, "host": url, "token": key} for name in names}

    def verify_routes(indexed):
        if any(
            label not in desired
            or row.get("enabled") is False
            or any(row.get(k) != v for k, v in desired[label].items())
            for label, row in indexed.items()
            if overlaps(row)
        ):
            raise InputNeeded(
                "An existing Decypharr book registration needs review. It was not replaced."
            )

    def read_back():
        saved, _ = _read_config(client, "decypharr", cfg)
        persisted = _callbacks(saved)
        verify_routes(persisted)
        if (
            saved.get("categories", []) != updated
            or not desired.keys() <= persisted.keys()
            or any(
                persisted.get(label, {}).get(k) != v
                for label, row in callbacks.items()
                for k, v in row.items()
            )
        ):
            raise InputNeeded(
                "Verify Decypharr's book callbacks and categories before retrying."
            )

    verify_routes(callbacks)
    changes = {}
    if updated != current:
        changes["categories"] = updated
    missing = [row for label, row in desired.items() if label not in callbacks]
    if missing:
        if any(
            not row.get("token") or re.fullmatch(r"[*•]+", str(row["token"]))
            for row in rows
        ):
            raise InputNeeded(
                "Decypharr returned hidden callback credentials. Preserve its registrations and add the Chaptarr callback manually."
            )
        changes["arrs"] = [*rows, *missing]
    if changes:
        check()
        latest, _ = _read_config(client, "decypharr", cfg)
        if latest.get("categories", []) != current or _callbacks(latest) != callbacks:
            raise InputNeeded(
                "Decypharr routing changed. Recheck before adding book categories."
            )
        check()
        _settings(client, "POST", "/api/config", json=changes)
        read_back()
    protocol = ApiClient(f"http://127.0.0.1:{cfg['port']}{base}", managed=True)
    route = "/api/v2/torrents/categories"
    for name in names:
        check()
        response = protocol.post(
            "/api/v2/auth/login",
            data={"username": url, "password": key, "category": name},
        )
        response.raise_for_status()
        if response.text.strip() != "Ok.":
            raise InputNeeded("Decypharr rejected Chaptarr's download credentials.")
        if name not in _settings(protocol, "GET", route):
            check()
            protocol.post(
                "/api/v2/torrents/createCategory", data={"category": name}
            ).raise_for_status()
            if name not in _settings(protocol, "GET", route):
                raise InputNeeded("Check the active Decypharr torrent categories.")
    # Login can refresh the native registrations. Recheck both bindings
    # now and once more after Chaptarr itself logs in to test its clients.
    read_back()
    return read_back


def _altmount(client, cfg, document, names, check):
    sab = document.get("sabnzbd")
    if not isinstance(sab, dict) or sab.get("enabled") is not True:
        raise InputNeeded("Enable AltMount's SAB API before adding book downloads.")
    rows = _list(sab.get("categories"))
    current = [row.get("name") for row in rows]
    desired = _append_categories(current, names)
    if desired == current:
        return
    new = list(rows)
    for name in desired[len(rows) :]:
        new.append({"name": name, "order": len(new), "dir": name, "priority": 0})
    check()
    latest, _ = _read_config(client, "altmount", cfg)
    if latest.get("sabnzbd") != sab:
        raise InputNeeded("AltMount categories changed. Recheck before applying.")
    check()
    _settings(
        client, "PATCH", "/api/config/sabnzbd", json={"sabnzbd": {"categories": new}}
    )
    saved, _ = _read_config(client, "altmount", cfg)
    actual = _list(saved["sabnzbd"]["categories"])
    if actual[: len(rows)] != rows or [row.get("name") for row in actual] != desired:
        raise InputNeeded("Verify the saved AltMount book categories.")


def _legacy_categories(client, names, check):
    def read():
        return [
            s.strip()
            for s in _items(client, ["api.categories"])["api.categories"].split(",")
            if s.strip()
        ]

    current = read()
    desired = _append_categories(current, names)
    if current != desired:
        check()
        if read() != current:
            raise InputNeeded("InfiniDysk categories changed. Recheck before applying.")
        check()
        _settings(
            client,
            "POST",
            "/api/update-config",
            data={"api.categories": ",".join(desired)},
        )
        if set(read()) != set(desired):
            raise InputNeeded("Verify the saved InfiniDysk book categories.")


def _native_key(config, cfg):
    from utils.infinidysk_v2_arr_clients import (
        _effective_native_key,
        ArrClientReconciliationError,
    )
    from utils.infinidysk_v2_arr_sync import _admission_recovery_pending
    from utils.infinidysk_v2_sab import _managed_environment

    if _admission_recovery_pending():
        raise InputNeeded("Complete InfiniDysk recovery before connecting Chaptarr.")
    try:
        token = _effective_native_key(cfg, config.get("data_root") or "/data")
    except ArrClientReconciliationError:
        raise
    except (OSError, ValueError):
        # The native transport wraps an unavailable listener in ValueError.
        # A conflicting configured credential below is not a transient error.
        raise ChaptarrNotReady(
            "Waiting for the native InfiniDysk settings API."
        ) from None
    if not token:
        raise ChaptarrNotReady("Waiting for the native InfiniDysk SAB key.")
    # The authenticated running endpoint is authoritative for a file-backed
    # key. Validate the same alias/inline conflicts as native key adoption,
    # without reading the file or writing the generated environment.
    _managed_environment(cfg, token)
    return token


def reconcile_downloads(client, config, payload, endpoint, *, read_only, check):
    book = config["chaptarr"]
    core = selected_core(book)
    if not core:
        raise InputNeeded("Chaptarr connections are manual.")
    cfg = config.get(core) or {}
    if cfg.get("enabled") is not True:
        raise InputNeeded(
            "Enable the selected book download service before connecting it."
        )
    port = cfg.get("backend_port" if core == "infinidysk" else "port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise InputNeeded("Check the selected download service port.")
    url, key = endpoint
    names = categories(book)
    common = dict(
        host="127.0.0.1",
        port=port,
        useSsl=False,
        audiobookCategory=names[0],
        ebookCategory=names[1],
    )
    schemas = _list(_request(client, "GET", _ROUTE + "/schema"))
    desired = []
    sab = None
    native = core == "infinidysk" and str(cfg.get("runtime_generation") or "1") == "2"
    if core == "decypharr":
        base, token = _decypharr_protocol_fields(cfg)
        settings = _client(core, cfg, ApiClient)
        document, accounts = _read_config(settings, core, cfg)
        desired.append(
            _desired(
                schemas,
                core,
                _QBIT,
                dict(common, username=url, password=key, urlBase=base),
            )
        )
        if accounts:
            sab = dict(apiKey=token, urlBase=base + "/sabnzbd")
    elif core == "altmount":
        token = (cfg.get("env") or {}).get("ALTMOUNT_API_KEY") or cfg.get("api_key")
        sab = dict(apiKey=token, urlBase="/sabnzbd")
    else:
        if native:
            token = _native_key(config, cfg)
        else:
            from utils.nzbdav_settings import _infinidysk_api_key

            token = _infinidysk_api_key(cfg)
        sab = dict(apiKey=token, urlBase="")
    if sab:
        _protocol_version(ApiClient, cfg, core, sab)
        desired.append(_desired(schemas, core, _SAB, {**common, **sab}))

    def read_clients():
        return _list(_request(client, "GET", _ROUTE))

    rows = read_clients()
    existing = [_matching(rows, body) for body in desired]
    if read_only:
        return _outcome(
            "already_present" if all(existing) else "planned",
            "Compared both book categories and the selected endpoint. Apply runs native connection tests; no content is downloaded.",
            verification="not_checked",
            evidence={"level": "configuration_readback"},
        )
    check()
    if core == "decypharr":
        verify_callbacks = _register_decypharr(
            settings, cfg, document, names, url, key, base, check
        )
        if sab and not all(
            _sab_category_ready(ApiClient, cfg, sab, name) for name in names
        ):
            raise InputNeeded(
                "Decypharr retained the book categories. Restart it when idle to refresh the SAB cache, then retry."
            )
    elif core == "altmount":
        settings = _client(core, cfg, ApiClient, payload=payload, allow_login=True)
        document, _ = _read_config(settings, core, cfg)
        _altmount(settings, cfg, document, names, check)
    elif native:
        from utils.infinidysk_v2_arr_sync import _ensure_sab_category

        for name in names:
            _ensure_sab_category(
                config,
                {
                    "category": name,
                    "process_name": book.get("process_name", "Chaptarr"),
                },
                cfg,
                check,
            )
        if _native_key(config, cfg) != token:
            raise InputNeeded(
                "The native InfiniDysk key changed during book setup. Recheck."
            )
    else:
        settings = _client(
            core, {**cfg, "env": {"FRONTEND_BACKEND_API_KEY": token}}, ApiClient
        )
        _legacy_categories(settings, names, check)
    created = False
    tested = []
    for body, initial in zip(desired, existing, strict=True):
        check()
        saved = _matching(read_clients(), body)
        if _binding(saved) != _binding(initial):
            raise InputNeeded(
                "Chaptarr clients changed during provider setup. Recheck before applying."
            )
        check()
        if not saved:
            _test(client, body)
            check()
            if _matching(read_clients(), body):
                raise InputNeeded("Chaptarr clients changed. Recheck before applying.")
            check()
            result = _request(client, "POST", _ROUTE, body=body)
            created = True
            saved = _matching(read_clients(), body)
            if not saved or (
                isinstance(result, dict)
                and "id" in result
                and result["id"] != saved["id"]
            ):
                raise InputNeeded(
                    "The new book download client could not be verified. Review Chaptarr before retrying."
                )
        check()
        tested.append(_binding(saved))
        _test(client, saved)
        check()
    # A slow final Test can outlive a credential change or an edit to the
    # first client. Accept evidence only for the complete, still-selected set.
    if core == "infinidysk":
        active_key = _native_key(config, cfg) if native else _infinidysk_api_key(cfg)
        if active_key != token:
            raise InputNeeded("The InfiniDysk key changed during book setup. Recheck.")
    if core == "decypharr":
        if _decypharr_protocol_fields(cfg) != (base, token):
            raise InputNeeded("Decypharr settings changed during book setup. Recheck.")
        verify_callbacks()
    latest = read_clients()
    if [_binding(_matching(latest, body)) for body in desired] != tested:
        raise InputNeeded(
            "Book download clients changed during testing. Recheck the saved connections."
        )
    check()
    return _outcome(
        "applied" if created else "already_present",
        "Verified Chaptarr's saved download endpoints and both format categories. No download or import was started.",
        verification="passed",
        evidence={"level": "saved_client_test", "client_count": len(desired)},
    )
