"""Keep burst detection generic; enrich only verified managed samples."""

from collections import Counter, defaultdict
import ipaddress
from pathlib import Path
import subprocess

from utils import security_sabnzbd
from utils.security_pool import compare_answers, failure_context, run_reader


def _pool(config, owner):
    service = config["infinidysk"]
    uid, gid = config["puid"], config["pgid"]
    if (
        service.get("enabled") is not True
        or str(service.get("runtime_generation")) != "2"
        or owner["port"] != service["frontend_port"]
        or any(type(n) is not int or not 0 < n < 2**32 - 1 for n in (uid, gid))
    ):
        raise ValueError
    request = dict(
        pid=owner["pid"],
        ticks=owner["start_ticks"],
        port=owner["port"],
        image=str(
            Path(service.get("v2_runtime_dir") or "/opt/infinidysk-v2") / "infinidysk"
        ),
        data=service.get("v2_data_dir")
        or str(Path(config.get("data_root") or "/data") / "infinidysk-v2"),
    )
    request["resolve"] = config.get("_security_provider_dns") is True
    return run_reader(config, request)


def _explain(config, rows, public, complete):
    owner = public[0]
    service = owner["service"]
    generation = owner["pid"], owner["start_ticks"]
    if any(
        not row.get("infinidysk_native")
        or (row.get("pid"), row.get("start_ticks")) != generation
        or row.get("direction") != "outbound"
        or row.get("protocol") not in {"TCP", "TCP6"}
        or row.get("state") != "ESTABLISHED"
        for row in public
    ):
        return (
            False,
            "Not all public sockets belong to the same native outbound TCP pool.",
        )
    port = config["infinidysk"]["frontend_port"]
    listeners = [
        r for r in rows if r.get("direction") == "listener" and r.get("port") == port
    ]
    if len(listeners) != 1:
        return False, "The managed InfiniDysk listener is missing or ambiguous."
    listener = listeners[0]
    if (
        not listener.get("infinidysk_native")
        or listener["service"] != service
        or (listener["pid"], listener["start_ticks"]) != generation
        or listener["protocol"] != "TCP"
        or listener["endpoint"] not in {"0.0.0.0", "127.0.0.1"}
    ):
        raise PermissionError
    if not complete:
        return False, "Incomplete socket sample; InfiniDysk pool not verified."
    pools = _pool(config, listener)
    actual = Counter(
        (str(ipaddress.ip_address(r["endpoint"])), r["port"]) for r in public
    )
    capacity = sum(pool[2] for pool in pools)
    reported = sum(pool[3] for pool in pools)
    context = f"InfiniDysk reports {reported} live provider connections, {capacity} configured limit."
    if len(public) > capacity:
        return False, context + " Observed socket count exceeds capacity."
    if any(isinstance(ip, list) for ip, _, _, _ in pools):
        return False, context + " " + compare_answers(pools, actual, exact=True)
    expected = Counter()
    for ip, remote_port, _, count in pools:
        if count:
            expected[ip, remote_port] += count
    if any(ip is None for ip, _ in expected):
        return (
            False,
            context
            + " Provider hostnames were not checked. DNS requires opt-in and a fresh scheduled sample.",
        )
    if not expected or actual != expected:
        return False, context + " Destination or connection counts do not match."
    return True, context + " Numeric endpoints and live counts match."


def burst_events(config, previous, rows, complete):
    """Only scheduled bursts need contextual evidence. Never exempt by port or label."""

    def subject(row):
        return row["service"], row.get("guest_process")

    prior = Counter(subject(r) for r in previous if r.get("scope") == "public")
    previously_present = {subject(r) for r in previous}
    current = defaultdict(list)
    for row in rows:
        if row.get("scope") == "public":
            current[subject(row)].append(row)
    events = []
    for (service, guest), public in current.items():
        before = prior[service, guest]
        count = len(public)
        if (service, guest) not in previously_present or count < max(50, before * 5):
            continue
        event = dict(
            service=service,
            key=guest or service,
            rule="connection-burst",
            severity="medium",
            summary=f"Public sockets increased from {before} to {count} between samples.",
            remediation="Compare with downloads and current stream activity.",
        )
        if guest:
            event["guest_process"] = guest
        elif any(
            row.get("infinidysk_native") or row.get("sabnzbd_native") for row in public
        ):
            sab = any(row.get("sabnzbd_native") for row in public)
            provider, explain = (
                ("SABnzbd", security_sabnzbd.explain)
                if sab
                else ("InfiniDysk", _explain)
            )
            try:
                matched, context = explain(config, rows, public, complete)
            except (
                OSError,
                ValueError,
                TypeError,
                LookupError,
                AttributeError,
                OverflowError,
                subprocess.SubprocessError,
            ) as error:
                matched, context = False, f"{provider}: {failure_context(error)}"
            event["context"] = context
            if matched:
                event.update(
                    rule="provider-pool",
                    severity="info",
                    summary=f"{provider} provider pool grew from {before} to {count} public sockets.",
                )
                del event["remediation"]
        events.append(event)
    return events
