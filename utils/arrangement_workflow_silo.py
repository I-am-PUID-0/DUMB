"""Silo workflow provenance across native paths and compatibility playback.

The reviewed Silo compatibility API reports virtual /silo/{file_id} paths.
Native administrator catalog reads establish the actual imported file identity;
only that exact compatibility media source may be used for playback.
"""

from __future__ import annotations

import copy
import re
from urllib.parse import quote

from utils.arrangement_app_media import AppMediaInputError, _target, _identity
from utils.arrangement_http import ApiError
from utils.arrangement_media import UnsupportedMediaVersion
from utils.arrangement_workflow import ProbeError, _get, _request

_ID = re.compile(r"[1-9][0-9]*")
_VIRTUAL_FILE = re.compile(r"/silo/([1-9][0-9]*)(?:\.[^/]+)?")


class SiloWorkflowMedia:
    def __init__(self, source, config, payload, options, factory):
        self.options = options
        selected = copy.deepcopy(payload)
        selected.setdefault("arrangement", {}).setdefault("values", {})[
            source + "::media_server"
        ] = "silo"
        try:
            target = _target({"source": source}, config, selected, factory)
            self.compatibility_id = _identity(target)[0]
        except (AppMediaInputError, UnsupportedMediaVersion) as error:
            raise ProbeError(str(error)) from None
        except ApiError as error:
            if error.status_code in {401, 403}:
                raise ProbeError(
                    "Silo rejected its administrator application key; authorize native catalog and compatibility access before testing."
                ) from None
            raise
        self.client = target["client"]
        self.native = target["native_client"]
        identity = _get(self.native, "/api/v2/system/identity")
        self.server_id = (
            identity.get("server_id") if isinstance(identity, dict) else None
        )
        if not isinstance(self.server_id, str) or not self.server_id:
            raise ProbeError("Silo did not return its native server identity.")
        capabilities = _get(self.native, "/api/v2/admin/catalog/capabilities")
        if not isinstance(capabilities, dict) or any(
            capabilities.get(field) is not True
            for field in ("item_listing", "item_file_paths")
        ):
            raise ProbeError(
                "Silo must expose administrator catalog listing and file-path access before an exact-file workflow test."
            )

    def _collection(self, path, *, params=None):
        query = {"limit": 200, **(params or {})}
        rows, cursors = [], set()
        for _ in range(10):
            document = _get(self.native, path, params=query)
            items = document.get("items") if isinstance(document, dict) else None
            if (
                not isinstance(items, list)
                or len(items) > 200
                or not all(isinstance(item, dict) for item in items)
            ):
                raise ProbeError(
                    "Silo returned an unsupported native catalog collection."
                )
            rows.extend(items)
            page = document.get("page")
            if page is None and path == "/api/v2/libraries":
                return rows
            if not isinstance(page, dict) or type(page.get("has_more")) is not bool:
                raise ProbeError("Silo did not provide complete catalog pagination.")
            cursor = page.get("next_cursor")
            if not page["has_more"]:
                if cursor:
                    raise ProbeError("Silo returned inconsistent catalog pagination.")
                return rows
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ProbeError("Silo's native catalog pagination did not advance.")
            cursors.add(cursor)
            query["cursor"] = cursor
        raise ProbeError(
            "Silo's selected library exceeds the workflow test's bounded catalog inventory; use a smaller dedicated test library."
        )

    def scope(self, path):
        libraries = self._collection("/api/v2/libraries")
        matches = []
        for library in libraries:
            paths = library.get("paths")
            identifier = str(library.get("id") or "")
            if (
                not _ID.fullmatch(identifier)
                or not isinstance(paths, list)
                or not paths
                or not all(
                    isinstance(root, str) and root.startswith("/") for root in paths
                )
            ):
                raise ProbeError(
                    "Silo returned invalid native library roots or identities."
                )
            if any(
                path == root.rstrip("/") or path.startswith(root.rstrip("/") + "/")
                for root in paths
            ):
                matches.append({"id": identifier, "paths": paths})
        if len(matches) != 1:
            raise ProbeError(
                "Choose exactly one Silo library containing the imported test path."
            )
        # A path notification and an optional root notification both resolve to
        # this one library. Silo has no global /Library/Refresh endpoint.
        return {"library_count": 1, "libraries": matches, "scope": "containing_library"}

    def _reviewed_scope(self, path, record):
        scope = self.scope(path)
        if scope != record.get("baseline", {}).get("scan_scope"):
            raise ProbeError(
                "Silo's containing library changed after preview; review its exact roots again."
            )
        return scope

    def refresh(self, record, *, removed=False):
        path = record["imported"]["path"]
        scope = self._reviewed_scope(path, record)
        paths = [path]
        if self.options.get("authorize_library_scan") is True:
            roots = [
                root
                for root in scope["libraries"][0]["paths"]
                if path.startswith(root.rstrip("/") + "/")
            ]
            if not roots:
                raise ProbeError(
                    "The Silo containing-library scan root is unavailable."
                )
            paths.append(max(roots, key=len))
        for selected in paths:
            _request(
                self.client,
                "POST",
                "/Library/Media/Updated",
                json={
                    "Updates": [
                        {
                            "Path": selected,
                            "UpdateType": (
                                "Deleted" if removed and selected == path else "Created"
                            ),
                        }
                    ]
                },
            )

    def inventory(self, scope, family):
        return self._collection(
            "/api/v2/admin/catalog/items",
            params={
                "include_file_paths": "true",
                "library_id": scope["libraries"][0]["id"],
                "type": "episode" if family == "sonarr" else "movie",
            },
        )

    def playback_endpoint(self, record, family):
        imported = record["imported"]
        scope = self._reviewed_scope(imported["path"], record)
        rows = self.inventory(scope, family)
        files = [
            (item, version)
            for item in rows
            for version in item.get("versions") or []
            if isinstance(version, dict)
            and version.get("file_path") == imported["path"]
        ]
        if len(files) > 1:
            raise ProbeError(
                "Silo reports ambiguous native ownership for the imported file."
            )
        if not files or files[0][1].get("file_size") != imported["size"]:
            return None
        item, version = files[0]
        identifier = str(version.get("file_id") or "")
        if not _ID.fullmatch(identifier):
            raise ProbeError("Silo returned an invalid native file identity.")
        title = item.get("title")
        if not isinstance(title, str) or not title:
            raise ProbeError("Silo did not return the imported item's native title.")
        # Match by immutable native file ID, never a title or Silo's virtual
        # Path alone. Pin the selected source so a different edition cannot play.
        for index in range(10):
            result = _get(
                self.client,
                "/Items",
                params={
                    "Recursive": "true",
                    "SearchTerm": title,
                    "Fields": "Path,MediaSources",
                    "Limit": 100,
                    "StartIndex": index * 100,
                },
            )
            items = result.get("Items") if isinstance(result, dict) else None
            if not isinstance(items, list) or len(items) > 100:
                raise ProbeError(
                    "Silo returned an unsupported compatibility item collection."
                )
            matches = []
            for row in items:
                if not isinstance(row, dict):
                    raise ProbeError("Silo returned an invalid compatibility item.")
                for source in row.get("MediaSources") or []:
                    match = (
                        _VIRTUAL_FILE.fullmatch(str(source.get("Path") or ""))
                        if isinstance(source, dict)
                        else None
                    )
                    if match and match[1] == identifier:
                        matches.append((row.get("Id"), source.get("Id")))
            if matches:
                if len(matches) != 1 or any(
                    not isinstance(value, str) or not value for value in matches[0]
                ):
                    raise ProbeError(
                        "Silo did not identify one exact compatibility playback source."
                    )
                item_id, source_id = matches[0]
                return f"/Videos/{quote(item_id, safe='')}/stream", {
                    "static": "true",
                    "MediaSourceId": source_id,
                }
            total = result.get("TotalRecordCount")
            if type(total) is not int or total < index * 100 + len(items):
                raise ProbeError("Silo returned invalid compatibility pagination.")
            if total == index * 100 + len(items):
                return None
            if len(items) != 100:
                raise ProbeError(
                    "Silo's compatibility inventory did not advance completely."
                )
        raise ProbeError(
            "Silo's matching compatibility items exceed this workflow test's bounded inventory."
        )
