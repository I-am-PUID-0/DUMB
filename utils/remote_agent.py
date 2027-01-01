"""Optional operator-paired agent: python -m utils.remote_agent DIRECTORY.

Neither the listener nor network activity is started by importing this module.
The caller authenticates the dashboard principal and authorizes each operation.
The agent independently checks its pinned controller and local action grants.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import os
import platform
import secrets
import socket
import socketserver
import ssl
import sys
import threading
import time
from contextlib import ExitStack, nullcontext
from dataclasses import asdict
from pathlib import Path

from utils.agent_protocol import (
    CHANGE,
    DIGEST,
    ERRORS,
    NAME,
    READ,
    AgentError,
    authenticate,
    check_version,
    decode,
    encode,
    inventory,
    load,
    matches,
    peer,
    private_directory,
    receive,
    require,
    result,
    send,
    target,
    tls,
)
from utils.shared_storage import StorageInventory
from utils.storage_diagnostics import ProbeRefused, measure, root_identities
from utils.storage_paths import CONTROLLER
from utils.agent_probes import ProbeWorkers, StorageProbe

_ACTOR_SECRET = secrets.token_bytes(32)


def _actor(principal):
    require(
        isinstance(principal, str) and 0 < len(principal) <= 512 and principal.strip(),
        "unauthorized",
    )
    # Bind confirmations without transmitting a username. Process restart
    # invalidates outstanding approvals rather than persisting login state.
    return hmac.digest(_ACTOR_SECRET, principal.encode(), "sha256").hex()


def _validate(request):
    check_version(request)
    operation = request.get("op")
    require(operation in ("inventory", "read", "preview", "apply"))
    fields = {"version", "op", "node"}
    require(matches(NAME, request.get("node")))
    if operation != "inventory":
        fields |= {"target", "action"}
        require(matches(NAME, request.get("target")))
        action = request.get("action")
        require(
            isinstance(action, str)
            and action in (READ if operation == "read" else CHANGE)
        )
    if operation in ("preview", "apply"):
        fields.add("actor")
        require(matches(DIGEST, request.get("actor")))
    if (
        operation in ("preview", "apply")
        and action == "update"
        and "allow_rollback" in request
    ):
        require(request["allow_rollback"] is True)
        fields.add("allow_rollback")
    if operation == "apply":
        fields |= {"revision", "confirmation"}
        require(
            all(
                matches(DIGEST, request.get(name))
                for name in ("revision", "confirmation")
            )
        )
    require(set(request) == fields)


def _response(request, response, node):
    check_version(response)
    if "error" in response:
        require(
            set(response) == {"version", "error"}
            and isinstance(response["error"], str)
            and response["error"] in ERRORS
        )
        raise AgentError(response["error"])
    require(set(response) == {"version", "result"})
    value = response["result"]
    if request["op"] == "inventory":
        inventory(value)
        require(value["node"] == node, "unauthorized")
    elif request["op"] == "preview":
        require(
            isinstance(value, dict)
            and set(value)
            == {"target", "action", "confirmation", "revision", "expires_in"}
        )
        require(all(value[key] == request[key] for key in ("target", "action")))
        require(
            all(matches(DIGEST, value[name]) for name in ("revision", "confirmation"))
        )
        require(type(value["expires_in"]) is int and value["expires_in"] == 120)
    else:
        result(request["action"], value)
    return value


def _rollback_option(action, enabled):
    require(type(enabled) is bool and (not enabled or action == "update"))
    return {"allow_rollback": True} if enabled else {}


class RemoteAgent:
    """Controller end. Use only a provisioned directory selected on the server."""

    def __init__(self, root, *, expected_node=None, before_send=None):
        self.root = Path(root)
        self.expected_node = expected_node
        self._before_send = nullcontext if before_send is None else before_send

    def inventory(self):
        return self._exchange(op="inventory")

    def read(self, target, action):
        return self._exchange(op="read", target=target, action=action)

    def preview(self, target, action, principal, *, allow_rollback=False):
        return self._exchange(
            op="preview",
            target=target,
            action=action,
            actor=_actor(principal),
            **_rollback_option(action, allow_rollback),
        )

    def apply(
        self,
        target,
        action,
        principal,
        revision,
        confirmation,
        *,
        consent=False,
        allow_rollback=False,
    ):
        require(consent is True, "unauthorized")
        return self._exchange(
            op="apply",
            target=target,
            action=action,
            actor=_actor(principal),
            revision=revision,
            confirmation=confirmation,
            **_rollback_option(action, allow_rollback),
        )

    def _open_pairing(self, stack):
        # Only local path and identity failures are denials. Never translate
        # network errors from the subsequent exchange into a pairing failure.
        try:
            directory = stack.enter_context(private_directory(self.root))
            info = os.fstat(directory)
            return directory, (info.st_dev, info.st_ino, peer(directory))
        except OSError:
            raise AgentError("unauthorized") from None

    def _check_pairing(self, expected):
        # Keep the original descriptor open, but resolve the path again in
        # case the operator has withdrawn or replaced the directory.
        with ExitStack() as stack:
            _, current = self._open_pairing(stack)
            require(current == expected, "unauthorized")

    def _exchange(self, **request):
        request["version"] = 1
        sent = False
        try:
            with ExitStack() as stack:
                directory, pairing = self._open_pairing(stack)
                record, identity = pairing[2]
                require(
                    self.expected_node is None or record["node"] == self.expected_node,
                    "unauthorized",
                )
                request["node"] = record["node"]
                _validate(request)
                if "actor" in request:
                    request["actor"] = hmac.digest(
                        _ACTOR_SECRET,
                        encode([request["actor"], record["node"], identity]),
                        "sha256",
                    ).hex()
                context = tls(directory, server=False)
                address = record["address"]
                with socket.create_connection(
                    (address, record["port"]), timeout=4
                ) as raw:
                    with context.wrap_socket(raw, server_hostname=address) as channel:
                        authenticate(channel, record)
                        with self._before_send():
                            self._check_pairing(pairing)
                            sent = request["op"] == "apply"
                            send(channel, request)
                        response = receive(channel, 90 if sent else 15)
                        # Do not release a result from a peer revoked in flight.
                        self._check_pairing(pairing)
        except AgentError:
            if not sent:
                raise
            code = "uncertain"
        except (ssl.SSLError, FileNotFoundError, PermissionError):
            code = "uncertain" if sent else "unauthorized"
        except (OSError, ValueError):
            code = "uncertain" if sent else "offline"
        else:
            try:
                return _response(request, response, record["node"])
            except AgentError as exc:
                if not sent or exc.code not in ("invalid", "incompatible"):
                    raise
                code = "uncertain"
        raise AgentError(code)


def _storage_worker():
    # Run in a disposable process so a stalled filesystem cannot consume the
    # listener. Only the local agent sends this internal, declarative input.
    command = decode(sys.stdin.buffer.read(2 * 1024 * 1024))
    if "identify" in command:
        sys.stdout.buffer.write(encode(root_identities(command["identify"])))
        return
    data = StorageInventory.loads(command["inventory"])
    try:
        observation = measure(
            data,
            CONTROLLER,
            command["source"],
            command["destination"],
            allow_write=command["write"],
            _scratch_token=command["token"],
            _approved_roots=command.get("identities"),
            _excluded_roots=command.get("excluded"),
        )
    except ProbeRefused:
        # An explicit acknowledgement is different from worker loss, malformed
        # data or an ambiguous failure after creating scratch.
        sys.stdout.buffer.write(encode({"refused_before_write": True}))
        return
    sys.stdout.buffer.write(encode(asdict(observation)))


class _Dispatcher:
    def __init__(self, root, docker=None):
        self.root = root
        self.docker = docker
        self.pending = {}
        self.workers = ProbeWorkers()
        self.lock = threading.Lock()

    def process(self, request, expected_peer):
        _validate(request)
        with private_directory(self.root) as directory:
            record, identity = peer(directory)
            require((record, identity) == expected_peer, "unauthorized")
            require(request["node"] == record["node"], "unauthorized")
            raw, stamp = load(directory, "grants.json", MAX_GRANTS)
            grants = decode(raw)
            check_version(grants)
            require(
                set(grants) == {"version", "targets"}
                and isinstance(grants["targets"], list)
                and len(grants["targets"]) <= 32
            )
            allowed = {}
            for row in grants["targets"]:
                target(row, policy=True)
                require(row["id"] not in allowed)
                if row["kind"] == "docker":
                    require(self.docker is not None, "unavailable")
                allowed[row["id"]] = row
            if request["op"] == "inventory":
                arch = {
                    "aarch64": "arm64",
                    "arm64": "arm64",
                    "x86_64": "amd64",
                    "amd64": "amd64",
                }.get(platform.machine(), "other")
                return inventory(
                    {
                        "version": 1,
                        "arch": arch,
                        "node": record["node"],
                        "targets": [
                            target(row, policy=True) for row in allowed.values()
                        ],
                    }
                )
            grant = allowed.get(request["target"])
            action = request["action"]
            require(grant and action in grant["actions"], "unauthorized")
            if action == "update":
                # Controller authority can only narrow the host's local grant.
                grant = {
                    **grant,
                    "allow_rollback": request.get("allow_rollback") is True
                    and "rollback" in grant["actions"],
                }
            # Serialize access to operator-managed targets. Never queue a
            # second approval behind slow host work or retain work offline.
            require(self.lock.acquire(blocking=False), "conflict")
            try:
                provider = (
                    StorageProbe(directory, grant, self.workers)
                    if grant["kind"] == "storage"
                    else self.docker(directory, grant)
                )
                if request["op"] == "read":
                    observation = result(action, provider.execute(action, None))
                    require(
                        peer(directory) == expected_peer
                        and load(directory, "grants.json", MAX_GRANTS)[1] == stamp,
                        "unauthorized",
                    )
                    return observation
                return self._change(directory, request, provider, identity, stamp)
            finally:
                self.lock.release()

    def _change(self, directory, request, provider, identity, stamp):
        action = request["action"]
        if request["op"] == "apply":
            item = self.pending.pop(request["confirmation"], None)
            require(
                item
                and time.monotonic() < item[0]
                and item[1]
                == (request["actor"], request["target"], action, request["revision"]),
                "conflict",
            )
        snapshot = provider.snapshot(action)
        revision = hashlib.sha256(
            encode([identity, stamp, snapshot, request.get("allow_rollback", False)])
        ).hexdigest()
        binding = (request["actor"], request["target"], action, revision)
        now = time.monotonic()
        self.pending = {
            key: item for key, item in self.pending.items() if now < item[0]
        }
        if request["op"] == "preview":
            # Reject only new previews. Keep accepted tickets intact, and
            # reserve capacity for other operators and unrelated targets.
            bindings = [item[1] for item in self.pending.values()]
            require(
                len(bindings) < 64
                and sum(b[0] == request["actor"] for b in bindings) < 8
                and sum(b[1] == request["target"] for b in bindings) < 16,
                "conflict",
            )
            ticket = secrets.token_hex(32)
            self.pending[ticket] = (now + 120, binding)
            return {
                "target": request["target"],
                "action": action,
                "confirmation": ticket,
                "revision": revision,
                "expires_in": 120,
            }
        require(item[1] == binding, "conflict")
        require(
            peer(directory)[1] == identity
            and load(directory, "grants.json", MAX_GRANTS)[1] == stamp
            and time.monotonic() < item[0],
            "conflict",
        )
        try:
            return result(action, provider.execute(action, snapshot))
        except AgentError as exc:
            if exc.code in ("conflict", "unauthorized"):
                raise
        except Exception:
            pass
        raise AgentError("uncertain")


MAX_GRANTS = 16384


class AgentServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """One private listener, at most four handshakes and one host action."""

    # Rebind the paired endpoint after a TLS session leaves TIME_WAIT
    # sockets. Do not enable SO_REUSEPORT: only one listener may own it.
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, root, *, docker=None):
        self.dispatcher = _Dispatcher(Path(root), docker)
        self.slots = threading.BoundedSemaphore(4)
        with private_directory(root) as directory:
            config, _ = peer(directory)
            tls(directory, server=True)
        self.endpoint = (config["address"], config["port"])
        self.address_family = (
            socket.AF_INET6
            if ipaddress.ip_address(config["address"]).version == 6
            else socket.AF_INET
        )
        super().__init__((config["address"], config["port"]), _Handler)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Never log a peer address, malformed frame or private host failure.
        pass


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        dispatcher = self.server.dispatcher
        with private_directory(dispatcher.root) as directory:
            configured = peer(directory)
            require(
                self.server.endpoint
                == (configured[0]["address"], configured[0]["port"]),
                "unauthorized",
            )
            context = tls(directory, server=True)
        self.request.settimeout(4)
        with context.wrap_socket(self.request, server_side=True) as channel:
            authenticate(channel, configured[0])
            try:
                request = receive(channel, 5)
                response = {
                    "version": 1,
                    "result": dispatcher.process(request, configured),
                }
            except AgentError as exc:
                response = {"version": 1, "error": exc.code}
            except Exception:
                response = {"version": 1, "error": "unavailable"}
            send(channel, response)


def main(docker=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        with AgentServer(args.directory, docker=docker) as server:
            server.serve_forever()
    except (AgentError, OSError, ValueError):
        raise SystemExit(
            "Check the private agent directory and listen address."
        ) from None


if __name__ == "__main__":
    if sys.argv[1:] == ["--storage-worker"]:
        _storage_worker()
    else:
        main()
