"""Controlled preparation diagnostics; never publish native exception output."""

from utils.cleanuparr_settings import CleanuparrSetupError

_PHASES = frozenset(
    {
        "queued",
        "preparing",
        "installing_target",
        "native_setup",
        "native_connections",
        "native_connections_failed",
        "reserved",
        "configured",
        "installing",
        "awaiting_native_api",
        "native_ready",
    }
)
_MESSAGES = {
    "state_permissions": (
        "Cleanuparr could not prepare its private state directory because storage "
        "permissions do not match the managed service requirements. NeutArr was retained."
    ),
    "state_ownership": (
        "Cleanuparr state has incompatible ownership or private-directory permissions. "
        "Existing files and NeutArr were retained."
    ),
    "state_filesystem": (
        "Cleanuparr state requires local storage. Review the configured state location; "
        "existing files and NeutArr were retained."
    ),
    "state_alias": (
        "Cleanuparr's persistence alias does not match the configured data root. "
        "Existing files and NeutArr were retained."
    ),
    "state_path": (
        "Cleanuparr's state directory could not be prepared safely. "
        "Existing files and NeutArr were retained."
    ),
    "native_setup_failed": (
        "Cleanuparr installation or configuration did not complete. "
        "NeutArr was retained; inspect the replacement's retained preparation status."
    ),
    "preparation_error": (
        "Preparation could not be completed. NeutArr was retained; review the target "
        "and retained transition status before retrying."
    ),
}
_SETUP_REFUSALS = {
    "Cleanuparr state requires owned parents without shared writes.": "state_permissions",
    "Cleanuparr state must be controller/service-owned without shared writes.": "state_permissions",
    "Existing Cleanuparr state has different ownership; preserve it for explicit review.": "state_ownership",
    "Cleanuparr temporary state must be private and owned by its service identity.": "state_ownership",
    "Cleanuparr state requires local storage, including when PostgreSQL is selected.": "state_filesystem",
    "Cleanuparr persistence alias does not match the configured data root.": "state_alias",
    "Cannot safely prepare Cleanuparr state; existing files were retained.": "state_path",
}


def safe_phase(value):
    return value if isinstance(value, str) and value in _PHASES else "preparing"


class PreparationFailure(CleanuparrSetupError):
    def __init__(self, reason_code, *, failed_phase="native_setup"):
        self.reason_code = (
            reason_code
            if isinstance(reason_code, str) and reason_code in _MESSAGES
            else "preparation_error"
        )
        self.failed_phase = safe_phase(failed_phase)
        super().__init__(_MESSAGES[self.reason_code])


def failed_setup_result(error):
    # Only exact controller-authored refusals are eligible. Native HTTP bodies,
    # installer output and arbitrary exception strings may contain credentials.
    reason = (
        _SETUP_REFUSALS.get(error, "native_setup_failed")
        if isinstance(error, str)
        else "native_setup_failed"
    )
    return PreparationFailure(reason)


def failure_diagnostics(error, phase):
    known = isinstance(error, PreparationFailure)
    reason = error.reason_code if known else "preparation_error"
    if not isinstance(reason, str) or reason not in _MESSAGES:
        reason = "preparation_error"
    return {
        "reason_code": reason,
        "failed_phase": safe_phase(error.failed_phase if known else phase),
        "error": _MESSAGES[reason],
    }


def safe_failure_frames(error):
    """Code locations only: no exception string, source lines, args or locals."""
    result = []
    trace = getattr(error, "__traceback__", None)
    while trace is not None:
        code = trace.tb_frame.f_code
        filename = code.co_filename.replace("\\", "/")
        for prefix in ("utils/", "api/"):
            marker = "/" + prefix
            position = filename.rfind(marker)
            relative = filename[position + 1 :] if position >= 0 else filename
            if relative.startswith(prefix):
                result.append(
                    {
                        "file": relative,
                        "line": trace.tb_lineno,
                        "function": code.co_name,
                    }
                )
                break
        trace = trace.tb_next
    return result[-6:]
