"""Controller-only FUSE tuning for one exact registered native child.

Fresh starts enqueue a cancellable daemon; replacement/stop hooks fence and
reap only its privileged helper. Native/settings admission and normal helper
I/O run in the fresh worker, without holding global admission across I/O.
No native credentials cross the helper boundary.
"""

from copy import deepcopy
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

_FIRST_DELAY = 1
_RETRY_DELAY = 30
_PERIOD = 60
_WARNING_INTERVAL = 300
_HELPER_TIMEOUT = 20
_OUTPUT_LIMIT = 4096
_COORDINATOR_LOCK = threading.Lock()


class FuseTuningError(ValueError):
    """A static failure; helper output must never become a controller log."""


class FuseTuningCleanupError(FuseTuningError):
    """A helper writer may still exist; retain its native/admission lease."""


_READBACK = {"read_ahead_kb", "max_background", "congestion_threshold"}


def _result(raw):
    if not isinstance(raw, bytes) or len(raw) > _OUTPUT_LIMIT:
        raise FuseTuningError("The FUSE tuning helper response is invalid.")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise FuseTuningError("The FUSE tuning helper response is invalid.") from None
    if not isinstance(value, dict) or not isinstance(value.get("status"), str):
        raise FuseTuningError("The FUSE tuning helper response is invalid.")
    if value["status"] == "skipped" and "reason" in value:
        # The shipped helper has a static diagnostic; never log or retain it.
        value.pop("reason")
    if not {"status"} <= set(value) <= {"status", "values"} or value["status"] not in {
        "applied",
        "unchanged",
        "skipped",
    }:
        raise FuseTuningError("The FUSE tuning helper response is invalid.")
    numbers = value.get("values")
    if (value["status"] == "applied" or numbers is not None) and (
        not isinstance(numbers, dict)
        or set(numbers) != _READBACK
        or any(
            type(number) is not int or not 0 <= number <= 2**64 - 1
            for number in numbers.values()
        )
    ):
        raise FuseTuningError("The FUSE tuning helper response is invalid.")
    return value


class _HelperWriter:
    """Short launch fence plus a helper handle that stop can drain without G."""

    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.stopped = False

    def launch(self, factory, cancelled):
        with self.lock:
            if self.stopped or cancelled():
                return None
            process = factory()
            self.process = process
            return process

    def finish(self, process):
        with self.lock:
            if process.poll() is None:
                return False
            if self.process is process:
                self.process = None
            return True

    def cancel_and_drain(self):
        if not self.lock.acquire(timeout=2):
            return False
        try:
            self.stopped = True
            process = self.process
        finally:
            self.lock.release()
        if process is None:
            return True
        try:
            _kill_helper_group(process)
            # wait() is synchronized by Popen; the worker owns pipe draining.
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired, FuseTuningCleanupError):
            return False
        return self.finish(process)


def _kill_helper_group(process):
    # communicate()/wait()/poll() all use this Popen lock. While it is held an
    # unreaped leader pins its PID/PGID, even if it exits before killpg(). The
    # controller reaper only visits ProcessHandler-tracked children; this helper
    # deliberately remains owned by this Popen instead of that registry.
    wait_lock = getattr(process, "_waitpid_lock", None)
    if wait_lock is None or not wait_lock.acquire(timeout=2):
        raise FuseTuningCleanupError("The FUSE tuning helper could not be fenced.")
    try:
        if process.returncode is not None:
            return False
        try:
            pid, status = os.waitpid(process.pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            raise FuseTuningCleanupError(
                "The FUSE tuning helper identity is unavailable."
            ) from None
        if pid:
            process.returncode = os.waitstatus_to_exitcode(status)
            return False
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            raise FuseTuningCleanupError(
                "The FUSE tuning helper did not terminate."
            ) from None
        return True
    finally:
        wait_lock.release()


def _terminate_helper(process):
    # start_new_session binds this group to the helper, never the native PID.
    _kill_helper_group(process)
    try:
        process.communicate(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        raise FuseTuningCleanupError(
            "The FUSE tuning helper did not terminate."
        ) from None
    if process.poll() is None:
        raise FuseTuningCleanupError("The FUSE tuning helper did not terminate.")


def run_helper(
    specification, cancelled, *, writer=None, helper_path=None, timeout=_HELPER_TIMEOUT
):
    """Run only the controller-shipped helper, bounding its lifetime and output."""
    from utils.runtime_paths import project_path

    if cancelled():
        return {"status": "skipped"}
    path = helper_path or project_path("scripts", "infinidysk_fuse_tuning.py")
    payload = json.dumps(specification, allow_nan=False).encode()
    writer = writer or _HelperWriter()
    process = writer.launch(
        lambda: subprocess.Popen(
            [sys.executable, "-I", str(path), "--apply"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
        ),
        cancelled,
    )
    if process is None:
        return {"status": "skipped"}
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancelled() or time.monotonic() >= deadline:
                _terminate_helper(process)
                return {"status": "skipped"}
            try:
                output, _stderr = process.communicate(input=payload, timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                payload = None
        if process.returncode != 0:
            raise FuseTuningError(
                "The FUSE tuning helper could not apply its settings."
            )
        return _result(output)
    except FuseTuningCleanupError:
        raise
    except BaseException:
        if process.poll() is None:
            _terminate_helper(process)
        raise
    finally:
        writer.finish(process)


def _eligible(service):
    return bool(
        isinstance(service, dict)
        and service.get("enabled") is True
        and str(service.get("runtime_generation")) == "2"
        and service.get("mount_backend", "rclone") == "fuse"
    )


def _blocked():
    from utils.infinidysk_migration_admission import (
        infinidysk_external_mutation_active,
        infinidysk_major_recovery_pending,
        infinidysk_namespace_migration_active,
        infinidysk_namespace_recovery_pending,
        infinidysk_postgres_migration_active,
        infinidysk_postgres_recovery_pending,
        infinidysk_v2_jobs_active,
        infinidysk_v2_recovery_pending,
    )
    from utils.arr_postgres_migration import POSTGRES_MIGRATION_MANAGER

    return bool(
        infinidysk_external_mutation_active()
        or infinidysk_namespace_migration_active()
        or infinidysk_namespace_recovery_pending()
        or infinidysk_postgres_migration_active()
        or infinidysk_postgres_recovery_pending()
        or infinidysk_v2_jobs_active()
        or infinidysk_v2_recovery_pending()
        or infinidysk_major_recovery_pending()
        or POSTGRES_MIGRATION_MANAGER.has_namespace_conflicting_job()
    )


class FuseTuning:
    """One cancellable daemon for each exact tracked native process generation."""

    def __init__(self, handler, configuration, *, executor=run_helper, root_check=None):
        self.handler = handler
        self.configuration = configuration
        self.executor = executor
        self.root_check = root_check or (lambda: os.geteuid() == 0)
        self.lock = threading.Lock()
        self.record = None
        self.pending_schedule = None
        self.generation = 0

    def _install_record_locked(self, internal_name, process_name, process):
        record = {
            "internal_name": internal_name,
            "process_name": process_name,
            "process": process,
            "pid": process.pid,
            "cancel": threading.Event(),
            "writer": _HelperWriter(),
            "last_warning": float("-inf"),
            "applied_logged": False,
        }
        self.record = record
        thread = threading.Thread(
            target=self._run,
            args=(record,),
            name="infinidysk-fuse-tuning",
            daemon=True,
        )
        record["thread"] = thread
        try:
            thread.start()
        except Exception:
            record["cancel"].set()
            raise
        return True

    def schedule(self, internal_name, process_name, process):
        pending = None
        with self.lock:
            previous = self.record
            if (
                previous is not None
                and previous["process"] is process
                and not previous["cancel"].is_set()
            ):
                return False
            self.generation += 1
            generation = self.generation
            if previous is not None:
                previous["cancel"].set()
                pending = {
                    "internal_name": internal_name,
                    "process_name": process_name,
                    "process": process,
                    "previous": previous,
                }
                self.pending_schedule = pending
            elif not self.handler.shutting_down:
                # Publish the first record before releasing the lock so an
                # identity-scoped stop cannot miss an in-flight schedule.
                return self._install_record_locked(internal_name, process_name, process)
            else:
                return False
        if previous is not None and not previous["writer"].cancel_and_drain():
            self.handler.logger.error(
                "FUSE tuning helper could not be reaped; no replacement tuning worker was started."
            )
            return False
        with self.lock:
            if generation != self.generation or self.handler.shutting_down:
                if self.pending_schedule is pending:
                    self.pending_schedule = None
                return False
            if self.pending_schedule is pending:
                self.pending_schedule = None
            return self._install_record_locked(internal_name, process_name, process)

    def cancel(self, name=None, *, expected_process=None):
        record_to_drain = None
        pending_to_clear = None
        with self.lock:
            record = self.record
            pending = self.pending_schedule
            record_matches = bool(
                record is not None
                and name in {None, record["internal_name"], record["process_name"]}
                and (expected_process is None or record["process"] is expected_process)
            )
            pending_matches = bool(
                pending is not None
                and name in {None, pending["internal_name"], pending["process_name"]}
                and (expected_process is None or pending["process"] is expected_process)
            )
            if pending_matches:
                self.generation += 1
                pending_to_clear = pending
                record_to_drain = pending["previous"]
                record_to_drain["cancel"].set()
            elif record_matches:
                if pending is None:
                    self.generation += 1
                record_to_drain = record
                record_to_drain["cancel"].set()
            else:
                return True
        # Do not join the worker: it may be releasing a reservation while the
        # lifecycle caller owns G. Its privileged writer is independently reaped.
        drained = record_to_drain["writer"].cancel_and_drain()
        if drained and pending_to_clear is not None:
            with self.lock:
                if self.pending_schedule is pending_to_clear:
                    self.pending_schedule = None
        return drained

    def _current(self, record):
        return bool(
            not record["cancel"].is_set()
            and not self.handler.shutting_down
            and self.record is record
            and self.handler.process_names.get(record["internal_name"])
            is record["process"]
            and record["process"].pid == record["pid"]
            and record["process"].poll() is None
        )

    def _specification(self, record):
        from utils.infinidysk_v2_runtime import resolve_v2_data_dir, runtime_dir

        config = self.configuration.config
        service = deepcopy(config.get("infinidysk") or {})
        if (
            not _eligible(service)
            or service.get("process_name") != record["process_name"]
        ):
            return None
        uid, gid = config.get("puid"), config.get("pgid")
        port = service.get("frontend_port") or 3000
        if (
            type(uid) is not int
            or uid <= 0
            or type(gid) is not int
            or gid <= 0
            or type(port) is not int
            or not 1 <= port <= 65535
        ):
            return None
        return {
            "native_pid": record["pid"],
            "controller_pid": os.getpid(),
            "uid": uid,
            "gid": gid,
            "runtime_binary": str(runtime_dir(service) / "infinidysk"),
            "data_dir": str(
                resolve_v2_data_dir(service, config.get("data_root") or "/data")
            ),
            "mount_path": service.get("mount_path") or "/mnt/debrid/infinidysk",
            "port": port,
        }

    def _attempt(self, record):
        from utils.infinidysk_migration_admission import (
            INFINIDYSK_MIGRATION_ADMISSION_LOCK,
            INFINIDYSK_NATIVE_SETTINGS_LOCK,
            assert_infinidysk_external_mutation_reserved,
            release_infinidysk_external_mutation,
            reserve_infinidysk_external_mutation,
        )
        from utils.infinidysk_v2_update import native_update_state

        if not self.root_check() or not self._current(record):
            return "deferred"
        if not INFINIDYSK_NATIVE_SETTINGS_LOCK.acquire(blocking=False):
            return "deferred"
        token = None
        retained = False
        try:
            if not INFINIDYSK_MIGRATION_ADMISSION_LOCK.acquire(blocking=False):
                return "deferred"
            try:
                if not self._current(record) or _blocked():
                    return "deferred"
                specification = self._specification(record)
                config_file = getattr(self.configuration, "file_path", None)
                if specification is None or not isinstance(config_file, (str, Path)):
                    return "deferred"
                config_file = Path(config_file)
                if not config_file.is_absolute():
                    return "deferred"
                state = native_update_state(
                    self.configuration.config.get("infinidysk") or {},
                    config_file.parent / "updates" / "infinidysk-v2",
                )
                if state and state.get("recovery_required"):
                    return "deferred"
                token = reserve_infinidysk_external_mutation(
                    "InfiniDysk native FUSE tuning"
                )
                assert_infinidysk_external_mutation_reserved(token)
            finally:
                INFINIDYSK_MIGRATION_ADMISSION_LOCK.release()
            if not self._current(record):
                return "deferred"
            result = self.executor(
                specification,
                lambda: not self._current(record)
                or self._specification(record) != specification,
                writer=record["writer"],
            )
            result = _result(json.dumps(result, allow_nan=False).encode())
            record["last_result"] = result
            return result["status"]
        except FuseTuningCleanupError:
            retained = True
            record["unsafe_helper"] = True
            raise
        finally:
            # No native lock is held while waiting to release the short admission
            # reservation. A stop hook never joins this worker under admission.
            if not retained:
                INFINIDYSK_NATIVE_SETTINGS_LOCK.release()
                release_infinidysk_external_mutation(token)

    def _warn(self, record):
        now = time.monotonic()
        if self._current(record) and now - record["last_warning"] >= _WARNING_INTERVAL:
            record["last_warning"] = now
            self.handler.logger.warning(
                "InfiniDysk native FUSE tuning is unavailable or not ready; "
                "the service continues and DUMB will retry."
            )

    def _run(self, record):
        if record["cancel"].wait(_FIRST_DELAY):
            return
        while self._current(record):
            try:
                status = self._attempt(record)
                if status == "applied" and not record["applied_logged"]:
                    values = record["last_result"]["values"]
                    self.handler.logger.info(
                        "InfiniDysk native FUSE tuning applied: read_ahead_kb=%s max_background=%s congestion_threshold=%s",
                        values["read_ahead_kb"],
                        values["max_background"],
                        values["congestion_threshold"],
                    )
                    record["applied_logged"] = True
                elif status == "skipped":
                    self._warn(record)
            except FuseTuningCleanupError:
                self.handler.logger.error(
                    "FUSE tuning helper termination could not be verified; "
                    "native settings and runtime updates remain held for review. "
                    "The native service was not signalled."
                )
                record["cancel"].set()
                return
            except Exception:
                status = "skipped"
                self._warn(record)
            if record["cancel"].wait(
                _RETRY_DELAY if status in {"deferred", "skipped"} else _PERIOD
            ):
                return


def schedule_fuse_tuning(handler, key, service, process, internal_name, configuration):
    """Enqueue fresh starts; fence/reap a prior writer before replacing it."""
    if (
        key != "infinidysk"
        or not _eligible(service)
        or os.geteuid() != 0
        or getattr(handler, "shutting_down", False)
    ):
        return False
    try:
        with _COORDINATOR_LOCK:
            coordinator = getattr(handler, "_native_fuse_tuning", None)
            if coordinator is None:
                coordinator = FuseTuning(handler, configuration)
                handler._native_fuse_tuning = coordinator
        return coordinator.schedule(internal_name, service.get("process_name"), process)
    except Exception:
        handler.logger.warning(
            "InfiniDysk native FUSE tuning could not be scheduled; the service continues."
        )
        return False


def cancel_fuse_tuning(handler, name=None, *, expected_process=None):
    """Drain the privileged writer without joining an admission-owning worker."""
    coordinator = getattr(handler, "_native_fuse_tuning", None)
    if coordinator is not None:
        if expected_process is None:
            return coordinator.cancel(name)
        return coordinator.cancel(name, expected_process=expected_process)
    return True
