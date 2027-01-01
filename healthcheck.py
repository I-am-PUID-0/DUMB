import json
import math
import psutil
import socket
import sys
import time

from utils.security_healthcheck import mark
from utils.startup_readiness import (
    CURRENT_READINESS_MAX_AGE_SECONDS,
    startup_failure_fingerprint,
    has_roster_proof,
    roster_proof_matches,
    valid_expected_services,
)

# Keep the optional marker live through configuration loading and readiness.
_HEALTHCHECK_MARKER = mark(__file__) if __name__ == "__main__" else None

try:
    from utils.config_loader import CONFIG_MANAGER
except Exception:
    CONFIG_MANAGER = None


def load_running_processes(file_path="/healthcheck/running_processes.json"):
    try:
        with open(file_path, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"Error: Running processes file not found: {file_path}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError:
        print(f"Error: Failed to decode JSON in {file_path}", file=sys.stderr)
        sys.exit(1)


def load_startup_state(file_path="/healthcheck/startup_state.json"):
    try:
        with open(file_path, encoding="utf-8") as handle:
            value = json.load(handle)
            return value if isinstance(value, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _collect_config_ports(config):
    ports = set()
    for key in ("port", "frontend_port", "backend_port", "webdav_port"):
        value = config.get(key)
        if isinstance(value, int):
            ports.add(value)
    env = config.get("env", {})
    for key in ("PORT", "FRONTEND_PORT", "BACKEND_PORT", "WEBDAV_PORT"):
        value = env.get(key)
        if isinstance(value, str) and value.isdigit():
            ports.add(int(value))
    return sorted(ports)


def _normalize_host(host):
    if not host or host in {"0.0.0.0", "::"}:
        return "127.0.0.1"
    return host


def _is_port_open(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _get_process_config(process_name):
    if not CONFIG_MANAGER:
        return None
    key, instance_name = CONFIG_MANAGER.find_key_for_process(process_name)
    if not key and not instance_name:
        return None
    return CONFIG_MANAGER.get_instance(instance_name, key)


def verify_processes(running_processes):
    error_messages = []
    for process_name, pid in running_processes.items():
        if process_name.lower() in {"plex dbrepair", "dbrepair"}:
            continue
        if not psutil.pid_exists(pid):
            error_messages.append(
                f"The process {process_name} (PID: {pid}) is not running."
            )
            continue

        try:
            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                error_messages.append(
                    f"The process {process_name} (PID: {pid}) is not healthy."
                )
                continue
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            error_messages.append(
                f"The process {process_name} (PID: {pid}) could not be inspected."
            )
            continue

        config = _get_process_config(process_name)
        if not config:
            continue

        host = _normalize_host(config.get("host"))
        ports = _collect_config_ports(config)
        for port in ports:
            if not _is_port_open(host, port):
                error_messages.append(
                    f"The process {process_name} (PID: {pid}) is not responding on {host}:{port}."
                )
    return error_messages


def _finite_number(value):
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (OverflowError, ValueError):
        return None


def verify_recovered_startup(startup_state, running_processes):
    """Accept retained startup failures only with a fresh, process-bound proof.

    Application-native probes belong to the controller's bounded readiness
    collector, not this short-lived Docker probe. Its proof never substitutes
    for the live process and port checks in ``verify_processes``.
    """
    expected = startup_state.get("expected_services")
    snapshot = startup_state.get("current_readiness")
    modern = has_roster_proof(startup_state) or has_roster_proof(snapshot)
    verified_roster = modern and roster_proof_matches(snapshot, startup_state)
    if not valid_expected_services(expected, allow_empty=verified_roster):
        return ["Current startup readiness has no complete expected-service list."]
    if modern and not verified_roster:
        return ["Current service selection has not been verified."]

    failures = startup_state.get("failures")
    if not isinstance(failures, dict) or any(
        not isinstance(name, str) or not isinstance(reason, str)
        for name, reason in failures.items()
    ):
        return ["Startup failure history could not be verified."]
    known = set(expected)
    if verified_roster:
        known.update(startup_state["boot_expected_services"])
    unresolved = sorted(set(failures) - known)
    if unresolved:
        return ["Unresolved startup failure: " + ", ".join(unresolved)]

    missing = set(expected) - set(running_processes)
    if missing:
        return [
            "Expected startup service is not running: " + name
            for name in sorted(missing)
        ]

    startup_id = startup_state.get("startup_id")
    if (
        not isinstance(startup_id, str)
        or len(startup_id) != 64
        or any(character not in "0123456789abcdef" for character in startup_id)
    ):
        return ["Current startup readiness has no verified startup identity."]
    if not isinstance(snapshot, dict):
        return ["Current startup readiness has not been verified yet."]
    if (
        type(snapshot.get("protocol")) is not int
        or snapshot["protocol"] != 1
        or snapshot.get("startup_id") != startup_id
        or snapshot.get("phase") != startup_state.get("phase")
        or snapshot.get("expected_services") != expected
        or snapshot.get("history_sha256") != startup_failure_fingerprint(failures)
    ):
        return ["Current startup readiness does not match this startup state."]

    checked_at = _finite_number(snapshot.get("checked_at"))
    if checked_at is None:
        return ["Current startup readiness has no valid check time."]
    age = time.time() - checked_at
    if age < -1 or age > CURRENT_READINESS_MAX_AGE_SECONDS:
        return ["Current startup readiness is stale or has an invalid check time."]

    services = snapshot.get("services")
    if not isinstance(services, dict) or set(services) != set(expected):
        return ["Current startup readiness has incomplete service results."]
    if snapshot.get("state") != "ready":
        return ["Current startup readiness has not verified all expected services."]
    for name in expected:
        details = services[name]
        if not isinstance(details, dict) or details.get("state") != "ready":
            return ["Current startup service is not ready: " + name]
        pid = details.get("pid")
        created_at = _finite_number(details.get("process_created_at"))
        if (
            type(pid) is not int
            or pid <= 0
            or type(running_processes[name]) is not int
            or pid != running_processes[name]
            or created_at is None
            or created_at <= 0
        ):
            return ["Current startup process identity is unavailable: " + name]
        try:
            actual_created_at = psutil.Process(pid).create_time()
        except (psutil.Error, OSError):
            return ["Current startup process identity could not be inspected: " + name]
        if created_at != actual_created_at:
            return ["Current startup process identity changed: " + name]
    return []


def main():
    file_path = "/healthcheck/running_processes.json"
    startup_state = load_startup_state()
    phase = startup_state.get("phase")
    if phase in {"initializing", "preinstalling", "starting_services", "stabilizing"}:
        print(f"DUMB startup is in progress ({phase}).")
        sys.exit(0)

    running_processes = load_running_processes(file_path)
    if phase == "recovery_required":
        expected = set(startup_state.get("expected_services") or [])
        missing = expected - set(running_processes)
        errors = [
            "Recovery control process is not running: " + name
            for name in sorted(missing)
        ]
        errors.extend(
            verify_processes(
                {
                    name: pid
                    for name, pid in running_processes.items()
                    if name in expected
                }
            )
        )
        failures = startup_state.get("failures") or {}
        errors.extend(
            str(reason)
            for name, reason in failures.items()
            if name != "Installation recovery"
        )
        if not expected:
            errors.append(
                "The configured installation recovery control plane is unavailable."
            )
    else:
        errors = verify_processes(running_processes)
    if phase == "degraded" or (
        phase == "ready"
        and (
            has_roster_proof(startup_state)
            or has_roster_proof(startup_state.get("current_readiness"))
        )
    ):
        errors.extend(verify_recovered_startup(startup_state, running_processes))
    elif phase == "shutting_down":
        errors.append("DUMB is shutting down.")

    if errors:
        print(" | ".join(errors), file=sys.stderr)
        sys.exit(1)
    else:
        print(
            "Installation recovery control plane is healthy; normal services await recovery and restart."
            if phase == "recovery_required"
            else "All processes are healthy."
        )
        sys.exit(0)


if __name__ == "__main__":
    main()
