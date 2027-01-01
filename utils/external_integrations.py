"""One reviewed, additive remote-path mapping for an enrolled external Arr.

Selection is ephemeral: neither saved setup inputs nor local process names are
registrations. The controller owns one review window. No client, root folder,
existing mapping or provider policy is edited. Readback proves native settings
only, not storage access or automatic import. Never automatically retry a POST.
"""

from __future__ import annotations

import hmac
import json
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field

from utils.arrangement_arr_providers import _path
from utils.arrangement_http import ApiClient
from utils.external_credentials import CredentialError, CredentialStore, ExternalAccess
from utils.external_enrollment import EnrollmentReceipt
from utils.external_registry import ExternalRegistry
from utils.external_families import ARR_ACTIVITY


class MappingError(ValueError):
    """Safe operator-facing failure. Refresh the selection and review again."""


class MappingUncertain(MappingError):
    """Check native state before deciding whether another write is necessary."""


@dataclass(frozen=True, slots=True)
class MappingRequest:
    reference: EnrollmentReceipt
    client_id: int
    remote_path: str = field(repr=False)
    local_path: str = field(repr=False)
    expected_implementation: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True, slots=True)
class MappingPreview:
    change: MappingRequest
    action: str
    confirmation: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class MappingResult:
    outcome: str
    mapping_id: int
    storage_verified: bool = field(default=False, init=False)
    import_verified: bool = field(default=False, init=False)


def _absolute(value):
    try:
        path = _path(value)
    except ValueError:
        path = None
    if (
        not path
        or path == "/"
        or path.startswith("//")
        or not path.isprintable()
        or value not in (path, path + "/")
    ):
        raise MappingError("Use an unambiguous absolute directory below the root.")
    return path


def _native_id(value):
    return type(value) is int and 0 < value <= 2147483647


def _get(client, resource):
    response = client.get(
        "/api/v3/" + resource, response_limit=256 * 1024, json_node_limit=10000
    )
    if response.status_code != 200:
        raise MappingError("Cannot verify the external Arr configuration.")
    return response.json()


def _rows(client, resource):
    rows = _get(client, resource)
    if (
        not isinstance(rows, list)
        or not all(isinstance(row, dict) and _native_id(row.get("id")) for row in rows)
        or len({row["id"] for row in rows}) != len(rows)
    ):
        raise MappingError("Unsupported or ambiguous native records.")
    return sorted(rows, key=lambda row: row["id"])


def _host(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z0-9._-]{1,253}", value)
        or not value.strip(".")
    ):
        raise MappingError("Unsupported download client host.")
    return value.rstrip(".").lower()


def _client_host(row):
    fields = row.get("fields")
    if not isinstance(fields, list) or not all(isinstance(f, dict) for f in fields):
        raise MappingError("Unsupported native client fields.")
    hosts = [f.get("value") for f in fields if str(f.get("name")).lower() == "host"]
    if len(hosts) > 1:
        raise MappingError("Ambiguous native client host.")
    return hosts[0] if hosts else None


def _mapping_id(rows, desired):
    existing = None
    for row in rows:
        if _host(row.get("host")) != _host(desired["host"]):
            continue
        current = _absolute(row.get("remotePath"))
        remote = desired["remotePath"]
        if (
            current == remote
            and _absolute(row.get("localPath")) == desired["localPath"]
        ):
            if existing is not None:
                raise MappingError("Multiple matching remote path mappings.")
            existing = row["id"]
        else:
            left, right = current.casefold() + "/", remote.casefold() + "/"
            if left.startswith(right) or right.startswith(left):
                raise MappingError("Conflicting native mapping. Review it in the Arr.")
    return existing


def _observe(client, change, secret):
    status = _get(client, "system/status")
    if (
        not isinstance(status, dict)
        or not isinstance(status.get("appName"), str)
        or status["appName"].lower() != change.reference.service_key
        or not isinstance(status.get("version"), str)
        or not re.fullmatch(r"[1-9][0-9]{0,3}(?:\.[0-9]{1,10}){1,3}", status["version"])
    ):
        raise MappingError("Unexpected Arr identity.")
    clients = _rows(client, "downloadclient")
    target = next((row for row in clients if row["id"] == change.client_id), None)
    if (
        not target
        or target.get("enable") is not True
        or target.get("implementation") not in ("Sabnzbd", "QBittorrent")
        or (
            change.expected_implementation is not None
            and target.get("implementation") != change.expected_implementation
        )
    ):
        raise MappingError("Select an enabled and supported native client.")
    host = _client_host(target)
    normalized = _host(host)
    # Arr mappings target a host, not an individual client ID or port.
    for row in clients:
        if row is not target:
            other = _client_host(row)
            if other is not None and _host(other) == normalized:
                raise MappingError("More than one client uses this mapping host.")
    desired = {
        "host": host,
        "remotePath": _absolute(change.remote_path),
        "localPath": _absolute(change.local_path),
    }
    rows = _rows(client, "remotepathmapping")
    existing = _mapping_id(rows, desired)
    state = [status.get("instanceName"), status["version"], target, rows]
    digest = hmac.digest(secret, json.dumps(state, sort_keys=True).encode(), "sha256")
    return desired, existing, digest


class ExternalIntegrations:
    """Trusted adapter supplies current management grants and the authenticated actor."""

    def __init__(
        self,
        registry: ExternalRegistry,
        credentials: CredentialStore,
        *,
        clock=time.monotonic,
    ):
        self._registry = registry
        self._credentials = credentials
        self._clock = clock
        self._secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._pending = {}
        self._applying = set()

    def _selected(self, access: ExternalAccess, references):
        access.require_manage()
        if not isinstance(references, (list, tuple)) or not all(
            isinstance(ref, EnrollmentReceipt) and isinstance(ref.id, str)
            for ref in references
        ):
            raise MappingError("Select explicit enrolled service references.")
        if not references:
            return {}
        rows = {row.id: row for row in self._registry.list()}
        selected = {}
        for ref in references:
            row = rows.get(ref.id)
            if (
                not row
                or row.id in selected
                or row.service_key not in ARR_ACTIVITY
                or (row.revision, row.service_key) != (ref.revision, ref.service_key)
            ):
                raise MappingError("Missing, duplicate or changed registration.")
            selected[row.id] = row
        return selected

    def select(self, access, references) -> tuple[EnrollmentReceipt, ...]:
        """No retained selection. An empty list needs no registry work."""
        return tuple(
            EnrollmentReceipt(row.id, row.revision, row.service_key)
            for row in self._selected(access, references).values()
        )

    def _review(self, access, principal, selection, change):
        access.require_manage()
        if (
            not isinstance(principal, str)
            or not principal.strip()
            or not isinstance(change, MappingRequest)
            or not _native_id(change.client_id)
        ):
            raise MappingError("Invalid mapping request.")
        _absolute(change.remote_path)
        _absolute(change.local_path)
        references = self.select(access, selection)
        if change.reference not in references:
            raise MappingError("Choose a selected external registration.")
        binding = json.dumps(
            [principal, [asdict(ref) for ref in references], asdict(change)]
        )
        return references, hmac.digest(self._secret, binding.encode(), "sha256")

    def _execute(self, access, selection, change, review=None):
        ref = change.reference
        row = self._selected(access, selection)[ref.id]
        observation = None

        def client_for(key):
            return ApiClient(
                row.url,
                headers={"X-Api-Key": key},
                managed=False,
                allow_private=row.allow_private,
                verify_tls=row.verify_tls,
                timeout=5,
            )

        def inspect(key):
            nonlocal observation
            observation = _observe(client_for(key), change, self._secret)

        # Never acquire registry locks inside a credential lease. Re-resolve
        # after the reads, then acquire a fresh revision-bound lease to write.
        try:
            self._credentials.use(access, ref.id, ref.revision, inspect)
        except CredentialError:
            observation = None
        if observation is None:
            raise MappingError("Could not verify the selected connection and mapping.")
        desired, existing, digest = observation
        self._selected(access, selection)
        if review is None:
            return ("create" if existing is None else "already_present", digest)
        deadline, _, expected = review
        if self._clock() >= deadline or not hmac.compare_digest(expected, digest):
            raise MappingError("Mapping review expired or changed.")
        if existing is not None:
            return MappingResult("already_present", existing)
        submitted = False
        result = None

        def create(key):
            nonlocal submitted, result
            client = client_for(key)
            if self._clock() >= deadline:
                raise MappingError("Mapping review expired.")
            submitted = True
            response = client.post(
                "/api/v3/remotepathmapping",
                json=desired,
                response_limit=256 * 1024,
                json_node_limit=10000,
            )
            if response.status_code not in (200, 201):
                raise MappingUncertain
            saved = response.json()
            if not isinstance(saved, dict) or not _native_id(saved.get("id")):
                raise MappingUncertain
            actual = _mapping_id(_rows(client, "remotepathmapping"), desired)
            if actual != saved["id"]:
                raise MappingUncertain
            result = MappingResult("created", actual)

        try:
            self._credentials.use(access, ref.id, ref.revision, create)
            return result
        except CredentialError:
            # The credential boundary intentionally suppresses consumer errors.
            # Do not expose upstream details or assume a failed POST had no effect.
            pass
        if submitted:
            raise MappingUncertain(
                "Mapping write unverified. Check the Arr before retrying."
            )
        raise MappingError("Could not start the reviewed mapping change.")

    def preview(self, access, principal, selection, change) -> MappingPreview:
        references, binding = self._review(access, principal, selection, change)
        action, digest = self._execute(access, references, change)
        token = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._pending = {k: v for k, v in self._pending.items() if v[0] > now}
            if len(self._pending) >= 64:
                raise MappingError("Too many pending mapping reviews.")
            self._pending[token] = (now + 300, binding, digest)
        return MappingPreview(change, action, token)

    def apply(
        self, access, principal, selection, change, confirmation, *, consent=False
    ) -> MappingResult:
        access.require_manage()
        if consent is not True or not isinstance(confirmation, str):
            raise MappingError("Explicit mapping approval is required.")
        references, binding = self._review(access, principal, selection, change)
        identifier = change.reference.id
        with self._lock:
            review = self._pending.get(confirmation)
            if (
                not review
                or self._clock() >= review[0]
                or not hmac.compare_digest(binding, review[1])
            ):
                raise MappingError("Review the mapping again.")
            if identifier in self._applying:
                raise MappingError("Another mapping change is in progress.")
            del self._pending[confirmation]
            self._applying.add(identifier)
        try:
            return self._execute(access, references, change, review)
        finally:
            with self._lock:
                self._applying.remove(identifier)
