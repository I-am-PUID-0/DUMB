"""SABnzbd pool evidence, never proof of provider identity or TLS."""

from collections import Counter
import ipaddress
import os
from pathlib import Path
import re
import stat

from utils.security_inventory import service_label
from utils.security_pool import compare_answers, run_reader
from utils.security_listeners import valid_port
from utils.security_targets import _excluded_mounts, mapping_for, verified_target

_MAX_INI = 512 * 1024
_FIELDS = {"enable", "host", "ssl", "port", "connections"}


def _scalar(value):
    """Accept one ConfigObj scalar. Never cut a quoted value at an embedded hash."""
    value = value.strip()
    if value.startswith(('"', "'")):
        quote = value[0]
        content, closing, tail = value[1:].partition(quote)
        if not closing or (tail.strip() and not tail.lstrip().startswith("#")):
            raise ValueError
        return content.strip()
    content = value.partition("#")[0].strip()
    if any(c in content for c in ('"', "'", ",")):
        raise ValueError
    return content


def _servers(raw):
    """Project only the native ConfigObj server fields needed for comparison."""
    inside = seen = False
    sections = {}
    current = None
    for line in raw.decode("utf-8").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # A multiline string could contain what looks like a server definition.
        if len(line) > 8192 or '"""' in line or "'''" in line:
            raise ValueError
        if line.startswith("["):
            header = line.partition("#")[0].strip()
            if header.startswith("[["):
                if not re.fullmatch(r"\[\[[^\[\]]+\]\]", header):
                    raise ValueError
                if not inside:
                    continue
                name = header[2:-2].strip()
                if (
                    not name
                    or '"' in name
                    or "'" in name
                    or name in sections
                    or len(sections) >= 64
                ):
                    raise ValueError
                current = sections[name] = {}
            else:
                if not re.fullmatch(r"\[[^\[\]]+\]", header):
                    raise ValueError
                name = header[1:-1].strip()
                if not name or '"' in name or "'" in name:
                    raise ValueError
                if name.lower() == "servers" and name != "servers":
                    raise ValueError
                inside = name == "servers"
                if inside and seen:
                    raise ValueError
                seen |= inside
                current = None
            continue
        if not inside:
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or current is None or not re.fullmatch(r"[A-Za-z0-9_]+", key):
            raise ValueError
        if key.lower() in _FIELDS and key not in _FIELDS:
            raise ValueError
        if key in _FIELDS:
            if key in current:
                raise ValueError
            current[key] = _scalar(value)

    capacity = {}
    unresolved = []
    for item in sections.values():
        if item["enable"] == "0":
            continue
        if item["enable"] != "1" or item["ssl"] != "1":
            raise ValueError
        host = item["host"]
        if not all(
            re.fullmatch(r"[0-9]{1,5}", item[k]) for k in ("port", "connections")
        ):
            raise ValueError
        port, limit = int(item["port"]), int(item["connections"])
        if not valid_port(port) or not 1 <= limit <= 65535 or not host or "%" in host:
            raise ValueError
        try:
            peer = str(ipaddress.ip_address(host)), port
        except ValueError:
            # Include limits as context, never turn a hostname into an exemption.
            unresolved.append((host, port, limit))
            continue
        if peer in capacity:
            raise ValueError
        capacity[peer] = limit
    if not capacity and not unresolved:
        raise ValueError
    return capacity, unresolved


def _limits(config, app):
    path = Path(app["config_file"])
    uid = config["puid"]
    if path.parent != Path(app["config_dir"]) or path.suffix != ".ini":
        raise ValueError
    mapping = mapping_for(config, "sabnzbd", app)
    with verified_target(path, _excluded_mounts(), mapping, None) as (
        directory,
        binding,
        _,
    ):
        info = binding.info
        parent = os.fstat(directory)
        if (
            not info
            or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != uid
            or info.st_mode & 0o7000
            or not info.st_mode & stat.S_IRUSR
            or info.st_size > _MAX_INI
        ):
            raise ValueError
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path.name, flags, dir_fd=directory), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise ValueError
            raw = stream.read(_MAX_INI + 1)
            if len(raw) != info.st_size:
                raise ValueError
        capacity, unresolved = _servers(raw)
        # Never reduce a finding based on settings replaceable by other users.
        if (
            parent.st_uid not in {0, uid}
            or parent.st_ctime_ns != os.fstat(directory).st_ctime_ns
        ):
            refusal = "The settings directory changed or has an unexpected owner."
        elif (info.st_mode | parent.st_mode) & 0o022:
            writable = " and ".join(
                name
                for name, entry in (
                    ("settings file", info),
                    ("parent directory", parent),
                )
                if entry.st_mode & 0o022
            )
            refusal = f"Review group or other write permissions on the {writable}."
        else:
            refusal = None
    return capacity, unresolved, refusal


def explain(config, rows, public, complete):
    """Require one verified managed generation, including the configured listener."""
    app = config["sabnzbd"]
    port = app["port"]
    uid = config["puid"]
    if (
        app.get("enabled") is not True
        or not valid_port(port)
        or type(uid) is not int
        or uid <= 0
    ):
        raise ValueError
    if not complete:
        return False, "Incomplete socket sample; SABnzbd pool not verified."
    owner = public[0]
    if (
        not isinstance(app.get("process_name"), str)
        or owner["service"] != service_label(app["process_name"])
        or any(
            type(owner.get(k)) is not int or owner[k] <= 0
            for k in ("pid", "start_ticks")
        )
    ):
        raise ValueError
    listeners = [
        r for r in rows if r.get("direction") == "listener" and r.get("port") == port
    ]
    if len(listeners) != 1:
        return False, "The managed SABnzbd listener is missing or ambiguous."
    listener = listeners[0]
    if (
        listener["state"] != "LISTEN"
        or listener["endpoint"] not in {"127.0.0.1", "0.0.0.0", "::1", "::"}
        or listener["service"] != owner["service"]
        or any(
            row.get("sabnzbd_native") is not True
            or row.get("managed_socket") is not True
            or row.get("user") != uid
            or row.get("rule")
            or (row["pid"], row["start_ticks"]) != (owner["pid"], owner["start_ticks"])
            or row["protocol"] not in {"TCP", "TCP6"}
            for row in [listener, *public]
        )
        or any(
            row["direction"] != "outbound" or row["state"] != "ESTABLISHED"
            for row in public
        )
    ):
        return False, "Not all public sockets match the managed SABnzbd outbound pool."
    try:
        limits, unresolved, refusal = _limits(config, app)
    except (OSError, ValueError, TypeError, LookupError):
        return (
            False,
            "SABnzbd settings could not be verified. Check the managed configuration path, owner and enabled TLS servers.",
        )
    total = sum(limits.values()) + sum(limit for _, _, limit in unresolved)
    context = f"SABnzbd: {len(public)} observed sockets; {total} configured TLS connections maximum."
    actual = Counter(
        (str(ipaddress.ip_address(r["endpoint"])), r["port"]) for r in public
    )
    if refusal:
        return False, f"{context} {refusal} No DNS lookup was made."
    if unresolved:
        if config.get("_security_provider_dns") is True:
            answers = run_reader(config, {"names": [name for name, _, _ in unresolved]})
            pools = [(ip, port, limit, None) for (ip, port), limit in limits.items()]
            pools.extend(
                (addresses, port, limit, None)
                for addresses, (_, port, limit) in zip(answers, unresolved, strict=True)
            )
            return False, context + " " + compare_answers(pools, actual, exact=False)
        if len(actual) == 1 and any(
            (owner["port"], len(public)) == (port, limit)
            for _, port, limit in unresolved
        ):
            context += " The count equals one server limit on this port."
        return (
            False,
            context
            + " Provider hostnames were not checked. DNS requires opt-in and a fresh scheduled sample.",
        )
    if any(count > limits.get(peer, 0) for peer, count in actual.items()):
        return False, context + " Destination or per-server limit mismatch."
    return (
        True,
        context
        + " Numeric destinations fit configured limits; TLS not independently verified.",
    )
