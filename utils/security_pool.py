"""Bounded provider checks; resolver matches add context, never an exemption."""

from collections import Counter
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys

from utils.security_provider_probe import ProbeStatus


class ConsentLost(PermissionError):
    """The scheduled lookup is no longer authorized."""


_FAILURES = {
    ProbeStatus.SETTINGS: "Provider settings are unavailable, unsupported or inconsistent. Check the service configuration.",
    ProbeStatus.IDENTITY: "Reader or listener identity could not be verified. Check the service account and current process.",
    ProbeStatus.STALE: "Live provider evidence was stale or settings changed. Compare again after the service settles.",
    ProbeStatus.CONNECTING: "The provider pool is still connecting. Wait for it to settle before comparing counts.",
    ProbeStatus.DNS: "Provider DNS lookup failed or returned unusable answers. Check the system resolver.",
    ProbeStatus.TIMEOUT: "The provider check timed out. Check service and resolver responsiveness.",
    ProbeStatus.UNAVAILABLE: "Provider evidence is unavailable. Verify destinations independently.",
}


def failure_context(error):
    """Use fixed categories only, never the message, command or response."""
    if isinstance(error, ConsentLost):
        return "DNS checks stopped because consent, scope or sample freshness changed."
    if isinstance(error, subprocess.CalledProcessError):
        status = error.returncode
    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        status = ProbeStatus.TIMEOUT
    elif isinstance(error, PermissionError):
        status = ProbeStatus.IDENTITY
    elif isinstance(error, (ValueError, KeyError, TypeError)):
        status = ProbeStatus.SETTINGS
    else:
        status = ProbeStatus.UNAVAILABLE
    return _FAILURES.get(status, _FAILURES[ProbeStatus.UNAVAILABLE])


def run_reader(config, request):
    uid, gid = config["puid"], config["pgid"]
    if any(type(n) is not int or not 0 < n < 2**32 - 1 for n in (uid, gid)):
        raise ValueError
    identity = {}
    if os.geteuid() == 0:
        identity = dict(user=uid, group=gid, extra_groups=[])
    elif (os.geteuid(), os.getegid()) != (uid, gid) or os.getgroups():
        # A non-root controller cannot call setgroups(), even to clear it.
        raise PermissionError
    if "names" in request or request.get("resolve"):
        permitted = config.get("_dns_permitted")
        if not callable(permitted) or permitted() is not True:
            raise ConsentLost
    # Do not hold the monitor lock or a DB transaction across native I/O.
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-S",
            str(Path(__file__).with_name("security_provider_probe.py")),
        ],
        input=json.dumps(request).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env={},
        **identity,
        timeout=1.5,
        check=True,
    )
    return json.loads(proc.stdout)


def compare_answers(pools, actual, *, exact):
    """Account across a server's whole address set, never once per DNS answer."""
    destinations = {}
    used = Counter()
    for index, (addresses, port, limit, count) in enumerate(pools):
        if not addresses:
            return "Provider DNS evidence is incomplete; verify destinations."
        for address in addresses if isinstance(addresses, list) else [addresses]:
            key = str(ipaddress.ip_address(address)), port
            if key in destinations:
                return "Provider DNS answers overlap; cannot assign sockets to servers."
            destinations[key] = index
    for key, observed in actual.items():
        if key not in destinations:
            return "Destination or port differs from current provider DNS evidence."
        used[destinations[key]] += observed
    for index, (_, _, limit, count) in enumerate(pools):
        if used[index] > limit or (exact and used[index] != count):
            return "Provider DNS matches but per-server counts or limits differ."
    qualifier = "live counts" if exact else "configured limits"
    return (
        f"Observed sockets fit current provider DNS answers and {qualifier}. "
        "This does not verify provider identity or TLS."
    )
