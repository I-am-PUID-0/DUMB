"""Create-only Chaptarr v1 book roots and native Audiobookshelf connections.

The two formats have independent profiles and mappings, even for a shared path.
Setup never updates a root, enables monitoring, scans a library or replaces a
notification. A successful connector test alone does not establish a mapping.
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from utils.arrangement_connections import (
    InputNeeded,
    UnsupportedContract,
    _failure,
    _list,
)
from utils.arrangement_http import ApiClient, ApiError
from utils.chaptarr_connections import native_test_passed
from utils.arrangement_media import _state
from utils.managed_config_files import _directory, _mount_id, _publish_new
from utils.shared_storage import validate_root

_FORMATS = {"audiobook": 1, "ebook": 2}
_ABS_KEY = "chaptarr::audiobookshelf_api_key"
_NAME = "DUMB Audiobookshelf"


def schema_fields(resource, cfg):
    from utils.chaptarr_connections import selected_core

    if resource["service_key"] != "chaptarr" or not selected_core(cfg):
        return []

    def field(name, label, description, kind="string"):
        return {
            "key": f"{resource['id']}::{name}",
            "resource_id": resource["id"],
            "service_key": "chaptarr",
            "label": label,
            "type": kind,
            "required": False,
            "description": description,
        }

    fields = [
        field(
            f"{media}_{kind}_profile",
            f"{media.title()} {kind} profile",
            "Native profile ID or exact name for a new root. Leave blank only when "
            "one profile or native default matches. Existing settings are preserved.",
        )
        for media in _FORMATS
        if cfg.get(f"{media}_root")
        or not (cfg.get("audiobook_root") or cfg.get("ebook_root"))
        for kind in ("quality", "metadata")
    ]
    if cfg.get("use_audiobookshelf") is True:
        fields.append(
            field(
                "audiobookshelf_api_key",
                "Audiobookshelf integration API key",
                "Optional administrator-linked key for the managed server. Otherwise "
                "reuse its protected setup key. Chaptarr saves the key for imports.",
                "password",
            )
        )
    return fields


def _get(client, path):
    response = client.get(path)
    response.raise_for_status()
    return response.json()


def _post(client, path, body):
    response = client.post(path, json=body)
    response.raise_for_status()
    return response.json() if response.content else None


def _overlap(a, b):
    return a.is_relative_to(b) or b.is_relative_to(a)


def _requested(cfg, config):
    from utils.chaptarr_connections import managed_book_root

    default = managed_book_root(config, cfg)
    if not default:
        raise InputNeeded("Choose a supported Chaptarr core service first.")
    mixed = not (cfg.get("audiobook_root") or cfg.get("ebook_root"))
    grouped = {}
    protected = [
        Path(cfg.get("config_dir") or "/chaptarr/config").resolve(),
        Path(cfg.get("runtime_dir") or "/opt/chaptarr").resolve(),
    ]
    for media in _FORMATS:
        raw = default if mixed else cfg.get(f"{media}_root")
        if not raw:
            continue
        try:
            path = Path(validate_root(raw.rstrip("/") if isinstance(raw, str) else raw))
            if any(_overlap(path, other) for other in protected):
                raise ValueError
        except (ValueError, OSError, RuntimeError):
            raise InputNeeded(
                "Choose an existing absolute media directory outside application "
                "state. Use the real path, not a symlink."
            ) from None
        if any(path != other and _overlap(path, other) for other in grouped):
            raise InputNeeded(
                "Use separate non-overlapping roots or one shared book root."
            )
        grouped.setdefault(path, []).append(media)
    return grouped, Path(default)


def _new_directory(parent, name, owner, check):
    """Publish a freshly owned directory without ever adopting a raced target."""
    temporary = ".dumb-books-" + secrets.token_hex(16)
    check()
    os.mkdir(temporary, 0o700, dir_fd=parent)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(temporary, flags, dir_fd=parent)
    created = None
    try:
        original = os.fstat(fd)
        if (
            original.st_uid != os.geteuid()
            or original.st_mode & 0o077
            or _mount_id(fd) != _mount_id(parent)
            or not os.path.samestat(
                original, os.stat(temporary, dir_fd=parent, follow_symlinks=False)
            )
        ):
            raise OSError("Unexpected new directory.")
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise OSError("New directory is not empty.")
        created = original
        check()
        os.fchmod(fd, 0o755)
        if (original.st_uid, original.st_gid) != owner:
            check()
            os.fchown(fd, *owner)
        after = os.fstat(fd)
        if (after.st_uid, after.st_gid) != owner or not os.path.samestat(
            original, os.stat(temporary, dir_fd=parent, follow_symlinks=False)
        ):
            raise OSError("New book directory changed.")
        check()
        _publish_new(parent, temporary, name)
        created = None
        if not os.path.samestat(
            original, os.stat(name, dir_fd=parent, follow_symlinks=False)
        ):
            raise OSError("Book directory changed during publication.")
    finally:
        try:
            if created is not None and os.path.samestat(
                created, os.stat(temporary, dir_fd=parent, follow_symlinks=False)
            ):
                os.rmdir(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
        finally:
            os.close(fd)


def _check_binding(path, descriptor):
    with _directory(path, data_root=False) as check:
        if not os.path.samestat(os.fstat(descriptor), os.fstat(check)) or _mount_id(
            descriptor
        ) != _mount_id(check):
            raise OSError("Book storage changed.")


def _storage(path, managed, config, *, create=False, check=lambda: None):
    """Never manufacture the debrid mount or a custom library directory."""
    try:
        if not path.is_relative_to(managed):
            with _directory(path, data_root=False):
                return True
        owner = (config.get("puid", os.geteuid()), config.get("pgid", os.getegid()))
        if any(type(value) is not int or not 0 <= value < 2**32 - 1 for value in owner):
            raise InputNeeded("Verify the configured service PUID and PGID.")
        anchor = managed.parent.parent
        # Open all parents no-follow. A dedicated /mnt/debrid mount is optional
        # on native installs; its existing directory is the mandatory boundary.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        with _directory(anchor, data_root=False) as base:
            parent = os.dup(base)
            parent_path = anchor
            try:
                for name in path.relative_to(anchor).parts:
                    try:
                        child = os.open(name, flags, dir_fd=parent)
                    except FileNotFoundError:
                        if not create:
                            return False
                        _check_binding(parent_path, parent)
                        _new_directory(parent, name, owner, check)
                        child = os.open(name, flags, dir_fd=parent)
                    os.close(parent)
                    parent = child
                    parent_path /= name
                _check_binding(path, parent)
                return True
            finally:
                os.close(parent)
    except OSError:
        raise InputNeeded(
            "Check the existing debrid storage, service access and book directories. "
            "Only the selected provider's Chaptarr subtree can be created; custom paths "
            "must already exist. Symlinks are not followed."
        ) from None


def _positive(value):
    return type(value) is int and value > 0


def _roots(client, requested):
    rows = _list(_get(client, "/rootfolder"))
    found = {}
    for row in rows:
        raw = row.get("path")
        if (
            not isinstance(raw, str)
            or not raw.startswith("/")
            or not _positive(row.get("id"))
        ):
            raise UnsupportedContract("Chaptarr returned an invalid library root.")
        path = Path(raw)
        if not any(_overlap(path, target) for target in requested):
            continue
        kind = row.get("folderType")
        if (
            path not in requested
            or path in found
            or type(kind) is not int
            or any(kind not in (0, _FORMATS[media]) for media in requested[path])
        ):
            raise InputNeeded(
                "An existing Chaptarr root overlaps or has a different format. "
                "Choose another directory or review the root in Chaptarr."
            )
        # Free-space and inventory fields can change between reads.
        found[path] = {
            key: row.get(key) for key in ("id", "folderType", *requested[path])
        }
    if len({row["id"] for row in found.values()}) != len(found):
        raise UnsupportedContract("Chaptarr returned ambiguous root identities.")
    return found


def _profile(client, values, media, kind):
    key = f"chaptarr::{media}_{kind}_profile"
    choice = str(values.get(key, "")).strip()
    rows = _list(_get(client, f"/{kind}profile?mediaType={media}"))
    # Quality uses a string enum; metadata uses numeric format IDs. Do not
    # silently select an unrelated or generic profile from an unfiltered API.
    expected = media if kind == "quality" else _FORMATS[media]
    matches = [
        row
        for row in rows
        if _positive(row.get("id"))
        and type(row.get("profileType")) is type(expected)
        and row["profileType"] == expected
        and (not choice or choice in (str(row["id"]), row.get("name")))
    ]
    if not choice and len(matches) > 1:
        matches = [row for row in matches if row.get("isDefault") is True]
    if len(matches) != 1:
        raise InputNeeded(
            f"Choose one matching {media} {kind} profile by ID or exact name in Chaptarr.",
            [key],
        )
    return matches[0]["id"]


def _new_root(client, values, path, formats):
    body = {
        "name": "Books" if len(formats) == 2 else formats[0].title() + "s",
        "path": str(path),
        "folderType": 0 if len(formats) == 2 else _FORMATS[formats[0]],
        "defaultSyncMonitoredAcrossFormats": False,
    }
    for media in formats:
        body[media] = {
            "qualityProfileId": _profile(client, values, media, "quality"),
            "metadataProfileId": _profile(client, values, media, "metadata"),
            "monitored": False,
            "monitorExistingMode": "none",
            "monitorNewItems": "none",
            "writeAudioBookShelfMetadataJson": False,
            "writeAudioBookShelfCover": False,
        }
    return body


def reconcile_roots(client, cfg, values, *, read_only, config=None, check=lambda: None):
    """Preflight both formats before creating any missing root."""
    try:
        config = config or {}
        requested, managed = _requested(cfg, config)
        missing = [path for path in requested if not _storage(path, managed, config)]
        current = _roots(client, requested)
        additions = {
            path: _new_root(client, values, path, formats)
            for path, formats in requested.items()
            if path not in current
        }
        if (additions or missing) and read_only:
            return _state(
                "planned",
                "Apply to register the selected book roots without monitoring.",
            )
        if missing:
            if _roots(client, requested) != current:
                raise InputNeeded(
                    "Chaptarr roots changed. Recheck before creating directories."
                )
            for path in missing:
                _storage(path, managed, config, create=True, check=check)
        for path, body in additions.items():
            if _roots(client, requested) != current:
                raise InputNeeded(
                    "Chaptarr roots changed during setup. Recheck before applying."
                )
            if not _storage(path, managed, config):
                raise InputNeeded(
                    "The book directory disappeared. Check storage before retrying."
                )
            check()
            _post(client, "/rootfolder", body)
            refreshed = _roots(client, requested)
            if set(refreshed) != set(current) | {path} or any(
                refreshed[other] != original for other, original in current.items()
            ):
                raise InputNeeded(
                    "Book roots changed during setup. Review the saved roots before retrying."
                )
            current = refreshed
            saved = current[path]
            if saved.get("folderType") != body["folderType"] or any(
                not isinstance(saved.get(media), dict)
                or any(saved[media].get(k) != v for k, v in body[media].items())
                for media in requested[path]
            ):
                return _state(
                    "failed",
                    "Chaptarr did not confirm the new root, profiles and monitoring settings. "
                    "Review the saved root before retrying.",
                    verification="failed",
                )
        return _state(
            "applied" if additions or missing else "already_present",
            "Book root paths and formats verified. Existing root policies were preserved.",
            verification="passed",
            evidence={
                "roots": len(current),
                "created": len(additions),
                "directories_created": len(missing),
            },
        )
    except (InputNeeded, ApiError, OSError, ValueError, RuntimeError) as exc:
        return _failure(exc)


def _library_mappings(abs_client, requested, roots):
    user = _get(abs_client, "/api/me")
    if (
        not isinstance(user, dict)
        or user.get("type") not in ("root", "admin")
        or user.get("isActive") is False
    ):
        raise InputNeeded(
            "Use an active administrator-linked Audiobookshelf API key.", [_ABS_KEY]
        )
    result = _get(abs_client, "/api/libraries")
    libraries = _list(result.get("libraries") if isinstance(result, dict) else None)
    mappings = []
    for path, formats in requested.items():
        matches = [
            (library, folder)
            for library in libraries
            if library.get("mediaType") == "book"
            for folder in _list(library.get("folders"))
            if folder.get("fullPath") == str(path)
        ]
        if len(matches) != 1:
            raise InputNeeded(
                "Create or select exactly one Audiobookshelf book-library folder "
                "matching each chosen Chaptarr root path."
            )
        library, folder = matches[0]
        if not all(
            isinstance(row.get("id"), str) and row["id"].strip()
            for row in (library, folder)
        ):
            raise UnsupportedContract(
                "Audiobookshelf did not expose stable library and folder IDs."
            )
        settings = library.get("settings") or {}
        if not isinstance(settings, dict) or (
            "ebook" in formats and settings.get("audiobooksOnly")
        ):
            raise InputNeeded(
                "Choose an Audiobookshelf library that supports the selected formats."
            )
        for media in formats:
            mappings.append(
                {
                    "rootFolderId": roots[path]["id"],
                    "mediaType": media,
                    "libraryId": library["id"],
                    "libraryFolderId": folder["id"],
                    "libraryFolderPath": str(path),
                }
            )
    return mappings


def _notifications(client):
    return [
        item
        for item in _list(_get(client, "/notification"))
        if item.get("implementation") == "AudioBookShelf" or item.get("name") == _NAME
    ]


def _fields(row):
    if (
        row.get("implementation") != "AudioBookShelf"
        or row.get("configContract") != "AudioBookShelfSettings"
    ):
        raise UnsupportedContract(
            "Review the existing Audiobookshelf connector in Chaptarr."
        )
    fields = _list(row.get("fields"))
    named = {item["name"]: item for item in fields if isinstance(item.get("name"), str)}
    if (
        len(named) != len(fields)
        or not {"host", "port", "useSsl", "urlBase", "apiKey", "libraryMappingsJson"}
        <= named.keys()
    ):
        raise UnsupportedContract(
            "Chaptarr did not expose the expected Audiobookshelf settings."
        )
    return named


def _matches(rows, endpoint, mappings, token):
    if len(rows) != 1:
        return False
    row = rows[0]
    fields = _fields(row)
    saved = row.get("audioBookShelfLibraryMappings")
    return (
        _positive(row.get("id"))
        and row.get("enable") is True
        and row.get("onReleaseImport") is True
        and row.get("audioBookShelfLibraryMappingsConfigured") is True
        and fields["apiKey"].get("value") in (token, "********")
        and all(
            type(fields[key].get("value")) is type(value)
            and fields[key]["value"] == value
            for key, value in endpoint.items()
        )
        and isinstance(saved, list)
        and len(saved) == len(mappings)
        and all(
            any(
                isinstance(item, dict)
                and all(
                    type(item.get(k)) is type(v) and item[k] == v
                    for k, v in mapping.items()
                )
                for item in saved
            )
            for mapping in mappings
        )
    )


def _saved_binding(row):
    # Keep all native policy and credential fields, but compare the effective
    # mappings, not their redundant serialized display or API ordering.
    fields = _fields(row)
    fields.pop("libraryMappingsJson")
    return {
        **row,
        "fields": fields,
        "audioBookShelfLibraryMappings": sorted(
            row["audioBookShelfLibraryMappings"], key=lambda item: item["mediaType"]
        ),
    }


def _connector(client, endpoint, token, mappings):
    schemas = [
        item
        for item in _list(_get(client, "/notification/schema"))
        if item.get("implementation") == "AudioBookShelf"
    ]
    if len(schemas) != 1 or schemas[0].get("supportsOnReleaseImport") is not True:
        raise UnsupportedContract(
            "Chaptarr's native Audiobookshelf import notification is unavailable."
        )
    row = schemas[0]
    fields = _fields(row)
    for key, value in {
        **endpoint,
        "apiKey": token,
        "libraryMappingsJson": json.dumps(mappings),
    }.items():
        fields[key]["value"] = value
    for flag in row:
        if flag.startswith("on") and type(row[flag]) is bool:
            row[flag] = False
    row.pop("id", None)
    row.update(
        name=_NAME,
        tags=[],
        enable=True,
        onReleaseImport=True,
        audioBookShelfLibraryMappings=mappings,
        audioBookShelfLibraryMappingsConfigured=True,
    )
    return row


def reconcile_audiobookshelf(
    client, cfg, config, values, *, read_only, check=lambda: None
):
    """Map each chosen format to an exact local book folder, never request scans."""
    try:
        if cfg.get("use_audiobookshelf") is not True:
            raise InputNeeded("Enable the optional Audiobookshelf connection first.")
        requested, managed = _requested(cfg, config)
        if not all(_storage(path, managed, config) for path in requested):
            return _state(
                "waiting_dependency", "Configure the selected Chaptarr roots first."
            )
        server = config.get("audiobookshelf") or {}
        if server.get("enabled") is not True:
            return _state(
                "waiting_dependency", "Enable the managed Audiobookshelf server first."
            )
        port = server.get("port", 13378)
        if not _positive(port) or port > 65535:
            raise InputNeeded("Review the managed Audiobookshelf port.")
        token = values.get(_ABS_KEY) or values.get("audiobookshelf::api_key")
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not token.isprintable()
            or len(token) > 8192
            or not token.strip()
            or " " in token
        ):
            raise InputNeeded("Provide a dedicated Audiobookshelf API key.", [_ABS_KEY])
        roots = _roots(client, requested)
        if len(roots) != len(requested):
            return _state(
                "waiting_dependency", "Configure the selected Chaptarr roots first."
            )
        abs_client = ApiClient(
            f"http://127.0.0.1:{port}/audiobookshelf",
            headers={"Authorization": f"Bearer {token}"},
            managed=True,
        )
        mappings = _library_mappings(abs_client, requested, roots)
        endpoint = {
            "host": "127.0.0.1",
            "port": port,
            "useSsl": False,
            "urlBase": "/audiobookshelf",
        }

        def revalidate():
            # A native test or save can outlive a concurrent root or library
            # edit. Read both endpoints again before accepting its result.
            check()
            latest = _notifications(client)
            if (
                _roots(client, requested) != roots
                or _library_mappings(abs_client, requested, roots) != mappings
                or not all(_storage(path, managed, config) for path in requested)
            ):
                raise InputNeeded(
                    "Book roots or Audiobookshelf folders changed. Recheck the selected mappings."
                )
            check()
            return latest

        rows = _notifications(client)
        if rows:
            if not _matches(rows, endpoint, mappings, token):
                raise InputNeeded(
                    "An existing or ambiguous Audiobookshelf notification was preserved. "
                    "Review its endpoint, import trigger and mappings in Chaptarr."
                )
            masked = _fields(rows[0])["apiKey"].get("value") == "********"
            if masked and not read_only:
                check()
                if not native_test_passed(
                    _post(client, "/notification/test", rows[0]), rows[0]
                ):
                    raise InputNeeded(
                        "The saved Audiobookshelf notification did not pass its native test."
                    )
            latest = revalidate()
            if not _matches(latest, endpoint, mappings, token) or _saved_binding(
                latest[0]
            ) != _saved_binding(rows[0]):
                raise InputNeeded(
                    "The saved notification changed. Recheck its settings."
                )
            if masked and read_only:
                return _state(
                    "already_present",
                    "Mappings match. Apply to test the saved Audiobookshelf credential.",
                    verification="not_checked",
                )
        else:
            body = _connector(client, endpoint, token, mappings)
            if read_only:
                return _state(
                    "planned",
                    "Apply to test and create the Audiobookshelf import notification.",
                )
            check()
            test = _post(client, "/notification/test", body)
            if not native_test_passed(test, body):
                raise InputNeeded(
                    "The native Audiobookshelf notification test did not pass."
                )
            if revalidate():
                raise InputNeeded(
                    "The native configuration changed. Recheck before applying."
                )
            saved = _post(client, "/notification", body)
            latest = revalidate()
            if not _matches(latest, endpoint, mappings, token) or (
                isinstance(saved, dict)
                and "id" in saved
                and (not _positive(saved["id"]) or latest[0]["id"] != saved["id"])
            ):
                return _state(
                    "failed",
                    "Chaptarr did not retain the expected Audiobookshelf mappings. Review Connect settings.",
                    verification="failed",
                )
        return _state(
            "already_present" if rows else "applied",
            "Verified the saved import notification and library mappings. Verify actual "
            "item discovery after an import; setup did not request a scan.",
            verification="passed",
            evidence={"mappings": len(mappings)},
            _clear_inputs=(
                [_ABS_KEY]
                if not read_only
                and values.get(_ABS_KEY) == values.get("audiobookshelf::api_key")
                else []
            ),
        )
    except (InputNeeded, ApiError, OSError, ValueError, RuntimeError) as exc:
        return _failure(exc)
