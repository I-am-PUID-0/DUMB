"""Fixed, read-only native Arr observations for the embedded connection view.

Never proxy remote pages, response headers, session state or media details.
Each read uses a new pinned client; no credential leaves its current lease.
"""

from collections import Counter
import re

from utils.arrangement_http import ApiClient
from utils.external_families import ARR_ACTIVITY
from utils.external_credentials import CredentialError


class ViewUnavailable(RuntimeError):
    """The requested view is not available for this registration."""


class StaleView(ViewUnavailable):
    """Refresh before requesting a different revision."""


def _read(row, key, resource, *, params=None):
    # In particular, ignore Set-Cookie from earlier API responses.
    client = ApiClient(
        row.url,
        headers={"X-Api-Key": key},
        managed=False,
        allow_private=row.allow_private,
        verify_tls=row.verify_tls,
        timeout=5,
    )
    response = client.get(
        "/api/v3/" + resource,
        params=params,
        response_limit=512 * 1024,
        json_node_limit=15000,
    )
    if response.status_code != 200:
        raise ViewUnavailable
    return response.json()


def _snapshot(row, key):
    identity = _read(row, key, "system/status")
    if (
        not isinstance(identity, dict)
        or not isinstance(identity.get("appName"), str)
        or identity["appName"].lower() != row.service_key
        or not isinstance(identity.get("version"), str)
        or not re.fullmatch(
            r"[1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3}", identity["version"]
        )
    ):
        raise ViewUnavailable
    roots = _read(row, key, "rootfolder")
    if not isinstance(roots, list) or not all(
        isinstance(root, dict) and isinstance(root.get("path"), str) and root["path"]
        for root in roots
    ):
        raise ViewUnavailable
    accessible = [root.get("accessible") for root in roots]
    queue = _read(row, key, "queue", params={"page": 1, "pageSize": 50})
    if not isinstance(queue, dict):
        raise ViewUnavailable
    total, records = queue.get("totalRecords"), queue.get("records")
    if (
        type(total) is not int
        or not 0 <= total <= 2**31 - 1
        or not isinstance(records, list)
        or len(records) > min(total, 50)
        or (total and not records)
        or not all(
            isinstance(r, dict) and isinstance(r.get("status"), str) for r in records
        )
    ):
        raise ViewUnavailable
    counts = Counter(r["status"].casefold() for r in records)
    known = {name: counts[name] for name in ("downloading", "paused", "queued")}
    return {
        "service_key": row.service_key,
        "library": {
            "roots": len(roots),
            "accessible": (
                sum(accessible) if all(type(v) is bool for v in accessible) else None
            ),
        },
        "queue": {
            "total": total,
            "sampled": len(records),
            **known,
            "other": len(records) - sum(known.values()),
        },
    }


def activity(access, registry, credentials, service_id, revision):
    """The caller must resolve the separate view grant on every request."""
    access.require_manage()
    if access.activity is not True:
        raise ViewUnavailable
    row = next((item for item in registry.list() if item.id == service_id), None)
    if row is None or row.revision != revision or row.service_key not in ARR_ACTIVITY:
        raise StaleView
    result = None

    def read(key):
        nonlocal result
        result = _snapshot(row, key)

    try:
        # Request values select a record but are never filesystem keys.
        credentials.use(access, row.id, row.revision, read)
        if result is not None and credentials.is_current(access, row.id, row.revision):
            return result
    except CredentialError:
        pass
    raise ViewUnavailable("External activity is unavailable.")
