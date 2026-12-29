"""Supervise one bounded, isolated worker for the controller mount namespace.

Only host-approved path pairs reach the child. No enrollment state, application
credentials, browser input, environment or inherited descriptors are forwarded.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from utils import infinidysk_migration_admission as admission
from utils.external_admin import InvalidEdit
from utils.external_credentials import AccessDenied
from utils.storage_paths import CONTROLLER, root_for
from utils.security_diagnostics import storage_probe

_BUSY = threading.Lock()
_UNREAPED = None
_TIMEOUT = 6


class ProbeUnavailable(RuntimeError):
    """No observation is trusted; temporary marker cleanup may be incomplete."""


def _start(uid, gid):
    permissions = {}
    if os.geteuid() == 0:
        permissions = {"user": uid, "group": gid, "extra_groups": []}
    elif uid != os.geteuid() or gid != os.getegid() or set(os.getgroups()) - {gid}:
        raise ProbeUnavailable
    worker = Path(__file__).with_name("external_storage_worker.py").resolve()
    return subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", str(worker)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        env={"LANG": "C.UTF-8"},
        start_new_session=True,
        bufsize=0,
        umask=0o077,
        **permissions,
    )


def _retain(token, child):
    global _UNREAPED
    # Transfer responsibility to the next caller while still owning the slot.
    _UNREAPED = token, child
    _BUSY.release()


def _release(token, child=None):
    if child is not None:
        try:
            child.wait()
        except OSError:
            _retain(token, child)
            return
    admission.release_infinidysk_external_mutation(token)
    _BUSY.release()


def _run(uid, gid, request):
    global _UNREAPED
    if not _BUSY.acquire(blocking=False):
        raise ProbeUnavailable
    token = child = None
    try:
        if _UNREAPED is not None:
            held, prior = _UNREAPED
            if prior.poll() is None:
                raise ProbeUnavailable
            admission.release_infinidysk_external_mutation(held)
            _UNREAPED = None
        # The middleware's reservation ends with the request. This one belongs
        # to the worker, which may outlive a timeout on a stalled filesystem.
        token = admission.reserve_infinidysk_external_mutation("API storage diagnostic")
        child = _start(uid, gid)
        try:
            with storage_probe(child, uid, gid, _TIMEOUT):
                output, _ = child.communicate(request, timeout=_TIMEOUT)
            if child.returncode != 0 or len(output) > 4096:
                raise ProbeUnavailable
            return json.loads(output)
        finally:
            try:
                if child.poll() is None:
                    child.kill()
                    try:
                        child.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                for stream in (child.stdin, child.stdout):
                    stream.close()
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        admission.InfiniDyskMigrationAdmissionError,
    ):
        pass
    finally:
        if child is not None and child.poll() is None:
            # One reaper at most. Neither admission nor the probe slot is
            # released until wait() confirms that the worker exited.
            try:
                threading.Thread(
                    target=_release,
                    args=(token, child),
                    daemon=True,
                    name="storage-probe-reaper",
                ).start()
            except RuntimeError:
                _retain(token, child)
                raise ProbeUnavailable from None
        else:
            _release(token)
    raise ProbeUnavailable


def _checked(result):
    statuses = {"verified", "unknown", "missing", "blocked", "unsupported"}
    if not isinstance(result, dict) or set(result) != {
        "source",
        "destination",
        "same_device",
        "same_mount",
        "hardlink",
        "symlink",
        "cleanup_complete",
    }:
        raise ProbeUnavailable
    for key in ("source", "destination"):
        fields = result[key]
        if (
            not isinstance(fields, dict)
            or set(fields) != {"directory", "write", "readback"}
            or not all(isinstance(v, str) and v in statuses for v in fields.values())
        ):
            raise ProbeUnavailable
    if (
        not all(
            isinstance(result[k], str) and result[k] in statuses
            for k in ("hardlink", "symlink")
        )
        or not all(
            result[k] is None or type(result[k]) is bool
            for k in ("same_mount", "same_device")
        )
        or type(result["cleanup_complete"]) is not bool
    ):
        raise ProbeUnavailable
    return {"scope": "controller_namespace", **result}


def diagnose(snapshot, source, destination, *, consent, allow_write):
    rules = snapshot.rules
    if not rules["allow_probes"] or (allow_write and not rules["allow_write_probes"]):
        raise AccessDenied("Storage diagnostics not enabled.")
    if consent is not True or type(allow_write) is not bool or source == destination:
        raise InvalidEdit
    try:
        paths = [
            root_for(snapshot.inventory, key, CONTROLLER)
            for key in (source, destination)
        ]
    except ValueError:
        raise InvalidEdit from None
    if not all(path in rules["roots"] for path in paths):
        raise InvalidEdit
    request = json.dumps([paths, allow_write], ensure_ascii=False).encode()
    return _checked(_run(rules["probe_uid"], rules["probe_gid"], request))
