"""Account-bound presentation choices for one recovered startup event."""

import re

from utils.notice_preferences import (
    NoticePreferencesError,
    NoticePreferencesStore,
    validate_updates,
)

STARTUP_HISTORY_ROOT_NAME = "startup-notice-preferences"
STARTUP_HISTORY_KIND_LIMITS = {"startup_history": 1}
_SUBJECT = re.compile(r"[a-f0-9]{64}")


def validate_startup_history_updates(updates):
    updates = validate_updates(updates, STARTUP_HISTORY_KIND_LIMITS)
    dismissals = set()
    for update in updates:
        if (
            set(update) != {"kind", "subject", "action"}
            or _SUBJECT.fullmatch(update["subject"]) is None
            or update["action"] not in {"dismiss", "restore", "forget"}
        ):
            raise NoticePreferencesError(
                "Choose a startup history subject and supported presentation action."
            )
        if update["action"] == "dismiss":
            dismissals.add(update["subject"])
    if len(dismissals) > 1:
        raise NoticePreferencesError("Only one startup event can be dismissed at once.")
    return updates


def require_dismissible_startup_history(updates, status):
    """A saved presentation choice can never authorize or resolve recovery."""
    for update in updates:
        if update["action"] != "dismiss":
            continue
        if (
            not isinstance(status, dict)
            or status.get("startup_history_dismissible") is not True
            or status.get("startup_history_subject") != update["subject"]
        ):
            raise NoticePreferencesError(
                "Startup history changed or still needs attention. Refresh before dismissing it.",
                status_code=409,
                code="startup_history_not_dismissible",
            )


class StartupHistoryPreferencesStore(NoticePreferencesStore):
    """Reuse private storage safeguards without changing legacy notice state."""

    root_name = STARTUP_HISTORY_ROOT_NAME
    kind_limits = STARTUP_HISTORY_KIND_LIMITS
    namespace = "startup-history-preferences-v1"

    def _validate_updates(self, updates):
        return validate_startup_history_updates(updates)

    def _validate_state(self, value):
        super()._validate_state(value)
        for principal in value["principals"].values():
            for record in principal["records"]:
                if (
                    _SUBJECT.fullmatch(record["subject"]) is None
                    or record["dismissed"] is not True
                    or record["snoozed_until"] != 0
                    or record["seen_at"] != 0
                    or "snooze_duration_seconds" in record
                ):
                    raise ValueError("Invalid startup history presentation record.")

    def _prepare_records(self, records, updates):
        subjects = {
            update["subject"] for update in updates if update["action"] == "dismiss"
        }
        if subjects:
            # Obsolete events do not accumulate on every container boot. Only
            # this already-bound principal's startup records are replaced.
            return {
                identity: record
                for identity, record in records.items()
                if identity[1] in subjects
            }
        return records
