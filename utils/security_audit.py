"""Narrow annotations on already authenticated actions; never inspect request bodies."""

from contextvars import ContextVar
import re
from uuid import uuid4
from asyncio import to_thread

_context = ContextVar("security_audit", default=None)


def annotate(**fields):
    context = _context.get()
    if context is not None:
        context.update(fields)


def _identity(value, *, obscure=False):
    # Do not store email addresses, raw identity-provider subjects or free-form
    # inputs as operator names. A short digest still distinguishes those actors.
    from hashlib import sha256

    value = str(value)
    if not obscure and re.fullmatch(r"[a-zA-Z0-9 _.-]{1,64}", value):
        return value
    return "identity-" + sha256(value.encode(errors="replace")).hexdigest()[:12]


def audit_row(
    operation,
    outcome,
    actor="system",
    provider="system",
    target="DUMB",
    fields=(),
    source="controller",
):
    target = _identity(target)
    names = sorted(
        str(k) for k in fields if re.fullmatch(r"[a-zA-Z0-9_]{1,48}", str(k))
    )[:24]
    return dict(
        key=(correlation_id := uuid4().hex),
        correlation_id=correlation_id,
        operation=operation,
        outcome=outcome,
        actor=_identity(
            actor,
            obscure=provider == "oidc"
            or (provider == "unknown" and actor != "unverified"),
        ),
        provider=provider if provider in {"system", "local", "oidc"} else "unknown",
        target=target,
        service=target,
        severity="info",
        source=source,
        fields=", ".join(names),
        summary=f"{operation.replace('_',' ')}: {outcome}",
    )


async def audit_request(request, call_next):
    manager = getattr(request.app.state, "security", None)
    path = request.url.path
    if (
        not manager
        or not manager.auditing
        or (
            request.method not in {"POST", "PUT", "PATCH", "DELETE"}
            and path != "/auth/oidc/callback"
        )
        or not path.startswith(
            ("/auth/", "/process/", "/config", "/notifications/", "/integrations/")
        )
        or path in ("/auth/refresh", "/auth/verify")
    ):
        return await call_next(request)
    context = {"actor": "unverified", "provider": "unknown", "source": "API"}
    token = _context.set(context)
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        _context.reset(token)
        route = request.scope.get("route")
        code = getattr(response, "status_code", 500)
        if not route and code == 409:
            # An admission fence can reject a request before routing or auth.
            # A raw URL can contain private parameters; use a fixed label.
            await to_thread(
                manager.enqueue, audit_row("admission", "rejected", **context)
            )
        elif route and hasattr(route, "name"):
            outcome = "accepted" if code < 400 else "rejected"
            if path == "/auth/oidc/callback" and response is not None:
                outcome = (
                    "rejected"
                    if "oidc_error=" in response.headers.get("location", "")
                    else "redirected"
                )
            operation = context.pop("operation", route.name)
            row = audit_row(operation, outcome, **context)
            if route.name == "disable_auth" and outcome == "accepted":
                await to_thread(manager.record_suspension, row)
            else:
                await to_thread(manager.enqueue, row)
