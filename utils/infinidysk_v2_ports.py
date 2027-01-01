"""Keep the optional native compatibility listener distinct from a shared port."""

from utils.infinidysk_v2_topology import is_v2


def listener_fields(service):
    """Only an explicit, valid v2 port pair may represent a single listener."""
    frontend = service.get("frontend_port")
    backend = service.get("backend_port")
    if (
        is_v2(service)
        and type(frontend) is int
        and type(backend) is int
        and 0 < frontend <= 65535
        and frontend == backend
    ):
        return ("frontend_port",)
    return ("frontend_port", "backend_port")


def reserve_listener_ports(service, allocate):
    """Resolve the original topology once; publish a shifted pair together."""
    fields = listener_fields(service)
    updates = {}
    for field in fields:
        desired = service.get(field)
        chosen = allocate(field, desired)
        if chosen is not None and chosen != desired:
            updates[field] = chosen
    if not updates:
        return False
    if len(fields) == 1:
        updates["backend_port"] = updates["frontend_port"]
    service.update(updates)
    return True
