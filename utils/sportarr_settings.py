"""Sportarr's writable API uses flat resources, not Servarr v3 field arrays."""

import secrets
import threading

import defusedxml.ElementTree as ET

from utils.integration_result import arr_action_result, request_failure
from utils.managed_config_files import read_config, write_config
from utils.infinidysk_v2_arr_clients import _request, ArrClientReconciliationError

_LOCK = threading.RLock()
# Sportarr.Data/Models/Download.cs: DownloadClientType and PostImportMode.
CLIENT_TYPES = {"decypharr": 7, "decypharr-usenet": 8, "infinidysk": 9, "altmount": 5}
SYMLINK = 3


def prepare_config(path):
    """Persist the generated key before Prowlarr and downloaders read it."""
    root = ET.fromstring(read_config(path))
    if root.tag != "Config":
        raise ValueError("Invalid Sportarr configuration")
    if (root.findtext("ApiKey") or "").strip():
        return
    node = root.find("ApiKey")
    if node is None:
        node = root.makeelement("ApiKey", {})
        root.append(node)
    node.text = secrets.token_hex(16)
    write_config(
        path, ET.tostring(root, encoding="utf-8", xml_declaration=True), private=True
    )


def provision(
    manager,
    host,
    token,
    provider,
    *,
    root=None,
    port=None,
    category=None,
    api_key=None,
    usenet=False,
    url_base="",
    before_write=None,
):
    action = "root_folder" if root else "download_client"

    def result(**fields):
        return arr_action_result(provider, action, host, manager, **fields)

    def call(path, payload=None):
        if payload is not None and before_write:
            before_write()
        return _request(
            host, token, "", path, "POST" if payload is not None else "GET", payload
        )

    def rows(path):
        items = call(path)
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            raise ValueError
        return items

    def verify(client):
        test = call("downloadclient/test", client)
        if not isinstance(test, dict) or test.get("success") is not True:
            raise ValueError

    changed = False
    if not token or not host:
        return result(
            execution="waiting_dependency",
            retryable=True,
            detail="Waiting for Sportarr's API key.",
        )
    try:
        with _LOCK:
            if root:

                def present():
                    return any(item.get("path") == root for item in rows("rootfolder"))

                if not present():
                    call("rootfolder", {"path": root})
                    changed = True
                    if not present():
                        raise ValueError
            else:
                names = [provider]
                if provider == "decypharr" and usenet:
                    names.append("decypharr-usenet")
                for name in names:
                    kind = CLIENT_TYPES[name]
                    desired = dict(
                        name=name,
                        type=kind,
                        host="127.0.0.1",
                        port=int(port),
                        category=category,
                        enabled=True,
                        postImportMode=SYMLINK,
                        removeCompletedDownloads=False,
                        removeFailedDownloads=False,
                    )
                    if provider == "decypharr":
                        desired.update(username=host, password=token)
                        base = url_base.rstrip("/")
                        if name == "decypharr-usenet":
                            if not api_key:
                                return result(
                                    execution="waiting_dependency",
                                    retryable=True,
                                    changed=changed,
                                    detail="Waiting for the Decypharr Usenet API token.",
                                )
                            base += "/sabnzbd"
                            desired["apiKey"] = api_key
                        if base:
                            desired["urlBase"] = base
                    else:
                        if not api_key:
                            raise ValueError
                        desired["apiKey"] = api_key
                        if provider == "altmount":
                            desired["urlBase"] = "/sabnzbd"
                    matches = [
                        item
                        for item in rows("downloadclient")
                        if str(item.get("name")).lower() == name
                        or (
                            item.get("type") == kind
                            and item.get("host") in {"localhost", "127.0.0.1", "::1"}
                            and item.get("port") == port
                        )
                    ]
                    if not matches:
                        verify(desired)
                        saved = call("downloadclient", desired)
                        if not isinstance(saved, dict) or not saved.get("id"):
                            raise ValueError
                        changed = True
                        matches = [
                            item
                            for item in rows("downloadclient")
                            if item.get("id") == saved["id"]
                        ]
                    if (
                        len(matches) != 1
                        or any(matches[0].get(k) != v for k, v in desired.items())
                        or matches[0].get("useSsl")
                        or (matches[0].get("urlBase") or "")
                        != desired.get("urlBase", "")
                    ):
                        return result(
                            execution="waiting_input",
                            changed=changed,
                            detail="Review the existing Sportarr download client, category and import policy. DUMB preserved the saved settings.",
                        )
                    verify(matches[0])
        return result(
            execution="applied" if changed else "already_present",
            changed=changed,
            verification="passed",
            detail="Sportarr configuration read back successfully.",
        )
    except ArrClientReconciliationError as exc:
        if exc.reason_code == "scope_changed":
            raise
        return result(changed=changed, **request_failure(exc))
    except (ValueError, TypeError, OSError) as exc:
        return result(changed=changed, **request_failure(exc))
