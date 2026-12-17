"""Account-bound native sign-in presentation, never credential authority."""

import hashlib
import json
import re

from utils.notice_preferences import (
    NoticePreferencesError,
    NoticePreferencesStore,
    validate_updates,
)

ROOT_NAME = "cleanuparr-native-signin-preferences"
KIND_LIMITS = {"cleanuparr_native_signin": 64}
_SUBJECT = re.compile(r"[a-f0-9]{64}\Z")
_ACTIONS = {"dismiss", "restore", "forget"}


def native_signin_notice_subject(instance_name):
    """Bind presentation to the exact configured key, not mutable app settings."""
    if not isinstance(instance_name, str) or not 1 <= len(instance_name) <= 4096:
        raise ValueError("A configured Cleanuparr instance key is required.")
    encoded = json.dumps(
        ["cleanuparr-native-signin-v1", instance_name], separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_native_signin_updates(updates):
    updates = validate_updates(updates, KIND_LIMITS)
    for update in updates:
        if (
            set(update) != {"kind", "subject", "action"}
            or not _SUBJECT.fullmatch(update["subject"])
            or update["action"] not in _ACTIONS
        ):
            raise NoticePreferencesError(
                "Choose a native sign-in panel and a supported visibility action."
            )
    return updates


class CleanuparrNativeSigninPreferencesStore(NoticePreferencesStore):
    root_name = ROOT_NAME
    kind_limits = KIND_LIMITS
    namespace = "cleanuparr-native-signin-preferences-v1"

    def _validate_updates(self, updates):
        return validate_native_signin_updates(updates)

    def _validate_state(self, value):
        super()._validate_state(value)
        for principal in value["principals"].values():
            for record in principal["records"]:
                if (
                    not _SUBJECT.fullmatch(record["subject"])
                    or record["dismissed"] is not True
                    or record["seen_at"] != 0
                    or record["snoozed_until"] != 0
                    or "snooze_duration_seconds" in record
                ):
                    raise ValueError("Invalid native sign-in presentation record.")
