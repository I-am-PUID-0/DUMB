"""Caller-bound migration invitations, never migration execution authority.

Use a separate presentation namespace: legacy dashboard versions reject unknown
kinds in their global notice snapshot. Snoozing this invitation must not break
their existing notices or change a retained transition's recovery state.
"""

import re

from utils.notice_preferences import (
    NoticePreferencesError,
    NoticePreferencesStore,
    validate_updates,
)

ROOT_NAME = "cleanuparr-notice-preferences"
KIND_LIMITS = {"cleanuparr_migration": 64}
_SUBJECT = re.compile(r"cleanuparr:[a-f0-9]{64}\Z")
_ACTIONS = {"dismiss", "snooze", "restore", "forget"}


def validate_cleanuparr_notice_updates(updates):
    updates = validate_updates(updates, KIND_LIMITS)
    for update in updates:
        if (
            not _SUBJECT.fullmatch(update["subject"])
            or update["action"] not in _ACTIONS
        ):
            raise NoticePreferencesError(
                "Choose a migration invitation and a supported visibility action."
            )
    return updates


class CleanuparrNoticePreferencesStore(NoticePreferencesStore):
    root_name = ROOT_NAME
    kind_limits = KIND_LIMITS
    namespace = "cleanuparr-migration-preferences-v1"

    def _validate_updates(self, updates):
        return validate_cleanuparr_notice_updates(updates)

    def _validate_state(self, value):
        super()._validate_state(value)
        for principal in value["principals"].values():
            for record in principal["records"]:
                if not _SUBJECT.fullmatch(record["subject"]) or record["seen_at"] != 0:
                    raise ValueError(
                        "Invalid Cleanuparr invitation presentation record."
                    )
