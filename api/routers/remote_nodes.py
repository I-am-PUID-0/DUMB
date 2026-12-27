"""Authenticated operator surface for explicitly paired remote agents.

Node names select an entry in a controller-owned policy. The HTTP client
cannot supply a destination, command, runtime identifier or filesystem path.
"""

from __future__ import annotations

from contextlib import contextmanager
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from api.routers.external_connections import PrivateRoute, _authorized, _principal
from utils import agent_protocol as protocol
from utils import external_connection_policy as policy
from utils.backup_storage import BackupStorageError
from utils.remote_agent import AgentError, RemoteAgent

node_router = APIRouter(route_class=PrivateRoute)
_slots = BoundedSemaphore(6)
_ACTIONS = protocol.READ | protocol.CHANGE
_ERRORS = {
    "unauthorized": (403, "Check the paired identity and action grants."),
    "conflict": (409, "Review this target again before applying changes."),
    "incompatible": (409, "The remote protocol is not supported."),
    "offline": (502, "Agent not reachable."),
    "invalid": (422, "Check the selected node, target and action."),
    "uncertain": (503, "Outcome uncertain. Check the target before retrying."),
}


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


def _binding(node, principal, target, action):
    with _authorized(principal, write=False) as (access, generation, directory):
        nodes = _nodes(directory, access, principal)
        selected = next((name for name in nodes if node == name), None)
        if selected is None:
            raise HTTPException(403, "Node access is not granted.")
        _, allowed, stamp = nodes[selected]
        if action is not None and action not in allowed.get(target, ()):
            raise HTTPException(403, "Action is not granted for this target.")
        actor = principal + ":" + str((generation[0], stamp))
        return selected, actor, allowed


@contextmanager
def _session(node, principal, *, target=None, action=None, applying=False):
    with _translate():
        # Release the configuration lease before a bounded remote wait. One
        # offline peer cannot hold up local management or other services.
        binding = _binding(node, principal, target, action)
        selected, actor, allowed = binding
        agent = RemoteAgent(policy.ROOT / "nodes" / selected, expected_node=selected)
        if not _slots.acquire(blocking=False):
            raise HTTPException(429, "Remote work is busy.")
        try:
            yield agent, actor, allowed
            # Withhold stale results if the operator changed access in flight.
            # An accepted mutation cannot safely be described as a denial.
            try:
                if binding != _binding(node, principal, target, action):
                    raise AgentError("conflict")
            except (HTTPException, AgentError, OSError, ValueError, BackupStorageError):
                if applying:
                    raise AgentError("uncertain") from None
                raise
        finally:
            _slots.release()


class ActionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    target: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    action: str = Field(pattern=r"^[a-z]{1,32}$")


class ApplyInput(ActionInput):
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmation: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    consent: bool


@node_router.get("")
def list_nodes(principal=Depends(_principal)):
    with _translate(), _authorized(principal, write=False) as (access, _, directory):
        nodes = _nodes(directory, access, principal)
        return {
            "nodes": [
                {"id": node, "can_manage": details[0]}
                for node, details in nodes.items()
            ]
        }


@node_router.get("/{node}")
def discover(node: str, principal=Depends(_principal)):
    with _session(node, principal) as (agent, _, allowed):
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
def read(node: str, body: ActionInput, principal=Depends(_principal)):
    if body.action not in protocol.READ:
        raise HTTPException(422, "Choose an observation.")
    with _session(node, principal, target=body.target, action=body.action) as (
        agent,
        _,
        _,
    ):
        return agent.read(body.target, body.action)


@node_router.post("/{node}/preview")
def preview(node: str, body: ActionInput, principal=Depends(_principal)):
    if body.action not in protocol.CHANGE:
        raise HTTPException(422, "Choose a supported operation.")
    with _session(node, principal, target=body.target, action=body.action) as (
        agent,
        actor,
        _,
    ):
        return agent.preview(body.target, body.action, actor)


@node_router.post("/{node}/apply")
def apply(node: str, body: ApplyInput, principal=Depends(_principal)):
    if body.action not in protocol.CHANGE or body.consent is not True:
        raise HTTPException(422, "Explicit confirmation is required.")
    with _session(
        node, principal, target=body.target, action=body.action, applying=True
    ) as (
        agent,
        actor,
        _,
    ):
        return agent.apply(
            body.target,
            body.action,
            actor,
            body.revision,
            body.confirmation,
            consent=True,
        )
