"""Authenticated operator surface for explicitly paired remote agents.

Node names select an entry in a controller-owned policy. The HTTP client
cannot supply a destination, command, runtime identifier or filesystem path.
"""

from __future__ import annotations

import hashlib
from contextlib import ExitStack, contextmanager
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from api.routers.external_connections import PrivateRoute, _authorized, _principal
from utils import agent_protocol as protocol
from utils import external_connection_policy as policy
from utils.remote_agent import AgentError, RemoteAgent

node_router = APIRouter(route_class=PrivateRoute)
_admission = Lock()
_exchanges: list[tuple[str, str]] = []
_ACTIONS = protocol.READ | protocol.CHANGE
_ERRORS = {
    "unauthorized": (403, "Check the paired identity and action grants."),
    "conflict": (409, "Review this target again before applying changes."),
    "incompatible": (409, "The remote protocol is not supported."),
    "offline": (502, "Agent not reachable."),
    "invalid": (422, "Check the selected node, target and action."),
    "uncertain": (503, "Outcome uncertain. Check the target before retrying."),
}


def _caller(credentials=Depends(HTTPBearer(auto_error=False))):
    return _principal(credentials), credentials


def _grants(entries):
    protocol.require(isinstance(entries, list) and len(entries) <= 128)
    for name in entries:
        protocol.require(
            isinstance(name, str)
            and name.startswith(("local:", "oidc:"))
            and name.partition(":")[2].strip()
            and name.isprintable()
            and "*" not in name
        )
    return set(entries)


def _nodes(directory, access, principal):
    try:
        raw, stamp = protocol.load(directory, "nodes.json")
    except FileNotFoundError:
        return {}
    data = protocol.decode(raw)
    protocol.check_version(data)
    protocol.require(
        set(data) == {"version", "nodes"}
        and isinstance(data["nodes"], list)
        and len(data["nodes"]) <= 32
    )
    result = {}
    seen = set()
    for row in data["nodes"]:
        protocol.require(
            isinstance(row, dict) and set(row) == {"id", "inspect", "manage", "targets"}
        )
        name = row["id"]
        protocol.require(protocol.matches(protocol.NAME, name) and name not in seen)
        seen.add(name)
        managers = _grants(row["manage"])
        readers = _grants(row["inspect"]) | managers
        manage = access.manage and principal in managers
        targets = row["targets"]
        protocol.require(isinstance(targets, list) and len(targets) <= 32)
        allowed = {}
        for item in targets:
            target = protocol.target(item)
            protocol.require(target["id"] not in allowed)
            allowed[target["id"]] = set(target["actions"]) & (
                _ACTIONS if manage else protocol.READ
            )
        if principal in readers:
            result[name] = (manage, allowed, stamp)
    return result


@contextmanager
def _translate():
    try:
        yield
    except AgentError as error:
        code, detail = _ERRORS.get(
            error.code, (503, "Agent is unavailable. Check the node configuration.")
        )
        raise HTTPException(code, detail) from None


@contextmanager
def _binding(node, principal, target, action):
    with _authorized(principal, write=False) as (access, generation, directory):
        nodes = _nodes(directory, access, principal)
        selected = next((name for name in nodes if node == name), None)
        if selected is None:
            raise HTTPException(403, "Node access is not granted.")
        _, allowed, stamp = nodes[selected]
        if action is not None and action not in allowed.get(target, ()):
            raise HTTPException(403, "Action is not granted for this target.")
        # Bound the actor independently of account length. The transport
        # authenticates this opaque binding with its process-local key.
        actor = hashlib.sha256(
            protocol.encode([principal, generation[0], stamp])
        ).hexdigest()
        yield selected, actor, allowed


@contextmanager
def _exchange_slot(node, principal):
    # Keep the process-wide bound, but reserve room for other peers and
    # operators. Never wait for network I/O while holding the admission lock.
    slot = (node, principal)
    with _admission:
        if (
            len(_exchanges) >= 6
            or sum(peer == node for peer, _ in _exchanges) >= 2
            or sum(actor == principal for _, actor in _exchanges) >= 4
        ):
            raise HTTPException(429, "Remote work is busy.")
        _exchanges.append(slot)
    try:
        yield
    finally:
        with _admission:
            _exchanges.remove(slot)


@contextmanager
def _session(node, caller, *, target=None, action=None, applying=False):
    principal, credentials = caller
    with _translate():
        # Release the configuration lease before a bounded remote wait. One
        # offline peer cannot hold up local management or other services.
        with _binding(node, principal, target, action) as binding:
            selected, actor, allowed = binding

        @contextmanager
        def recheck():
            # Fence the final pairing check and bounded send, not the TLS
            # handshake or remote response. Only local contention is a 409.
            with ExitStack() as lease:
                try:
                    if _principal(credentials) != principal:
                        raise AgentError("conflict")
                    current = lease.enter_context(
                        _binding(node, principal, target, action)
                    )
                    if current != binding:
                        raise AgentError("conflict")
                except BlockingIOError:
                    raise AgentError("conflict") from None
                yield

        agent = RemoteAgent(
            policy.ROOT / "nodes" / selected,
            expected_node=selected,
            before_send=recheck,
        )
        with _exchange_slot(selected, principal):
            yield agent, actor, allowed
            # Withhold stale results if the operator changed access in flight.
            # An accepted mutation cannot safely be described as a denial.
            try:
                with recheck():
                    pass
            except Exception:
                if applying:
                    raise AgentError("uncertain") from None
                raise


class ActionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    target: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    action: str = Field(pattern=r"^[a-z]{1,32}$")


class ApplyInput(ActionInput):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmation: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    consent: bool


@node_router.get("")
def list_nodes(caller=Depends(_caller)):
    principal, _ = caller
    with _translate(), _authorized(principal, write=False) as (access, _, directory):
        nodes = _nodes(directory, access, principal)
        return {
            "nodes": [
                {"id": node, "can_manage": details[0]}
                for node, details in nodes.items()
            ]
        }


@node_router.get("/{node}")
def discover(node: str, caller=Depends(_caller)):
    with _session(node, caller) as (agent, _, allowed):
        data = agent.inventory()
        targets = []
        for target in data["targets"]:
            actions = [
                action
                for action in target["actions"]
                if action in allowed.get(target["id"], ())
            ]
            if actions:
                targets.append({**target, "actions": actions})
        return {**data, "targets": targets}


@node_router.post("/{node}/read")
def read(node: str, body: ActionInput, caller=Depends(_caller)):
    if body.action not in protocol.READ:
        raise HTTPException(422, "Choose an observation.")
    with _session(node, caller, target=body.target, action=body.action) as (
        agent,
        _,
        _,
    ):
        return agent.read(body.target, body.action)


def _update_options(body, allowed):
    # Host policy must independently grant rollback. Older clients never
    # receive the optional keyword; the browser cannot supply it.
    if (
        body.action == "update"
        and "rollback" in allowed.get(body.target, ())
        and getattr(protocol, "SUPPORTS_CONDITIONAL_ROLLBACK", False) is True
    ):
        return {"allow_rollback": True}
    return {}


@node_router.post("/{node}/preview")
def preview(node: str, body: ActionInput, caller=Depends(_caller)):
    if body.action not in protocol.CHANGE:
        raise HTTPException(422, "Choose a supported operation.")
    with _session(node, caller, target=body.target, action=body.action) as (
        agent,
        actor,
        allowed,
    ):
        return agent.preview(
            body.target, body.action, actor, **_update_options(body, allowed)
        )


@node_router.post("/{node}/apply")
def apply(node: str, body: ApplyInput, caller=Depends(_caller)):
    if body.action not in protocol.CHANGE or body.consent is not True:
        raise HTTPException(422, "Explicit confirmation is required.")
    with _session(
        node, caller, target=body.target, action=body.action, applying=True
    ) as (
        agent,
        actor,
        allowed,
    ):
        return agent.apply(
            body.target,
            body.action,
            actor,
            body.revision,
            body.confirmation,
            consent=True,
            **_update_options(body, allowed),
        )
