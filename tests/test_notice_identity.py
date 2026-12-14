import unittest

from utils.notice_identity import update_notice_preference_key


class NoticeIdentityTests(unittest.TestCase):
    def test_repeated_poll_and_display_changes_do_not_resurrect_a_release(self):
        status = {
            "process_name": "DUMB API",
            "status": "update_available",
            "available_version": "2.27.0",
            "current_version": "2.26.0",
            "checked_at": 10,
        }
        service = {"config_key": "dumb.api_service"}
        key = update_notice_preference_key(status, service)
        self.assertRegex(key, r"^update:v1:[a-f0-9]{64}$")
        changed = {
            **status,
            "process_name": "Example API",
            "checked_at": 999,
            "last_check_error": "Temporary failure",
        }
        self.assertEqual(key, update_notice_preference_key(changed, service))
        self.assertNotIn("Example", key)

    def test_new_release_build_service_or_actionable_state_is_distinct(self):
        status = {
            "process_name": "DUMB API",
            "status": "update_available",
            "available_version": "dev-aaaaaaaa",
        }
        key = update_notice_preference_key(status)
        for changes in (
            {"available_version": "dev-bbbbbbbb"},
            {"process_name": "DUMB Frontend"},
            {"status": "blocked"},
        ):
            with self.subTest(changes=changes):
                self.assertNotEqual(
                    key, update_notice_preference_key({**status, **changes})
                )

    def test_applied_and_information_events_keep_their_persisted_identity(self):
        for kind in ("applied", "info"):
            with self.subTest(kind=kind):
                event = {
                    "id": "event-123",
                    "type": kind,
                    "process_name": "DUMB API",
                    "checked_at": 1,
                }
                key = update_notice_preference_key(event)
                self.assertEqual(
                    key,
                    update_notice_preference_key(
                        {**event, "process_name": "Renamed API", "checked_at": 999}
                    ),
                )
                self.assertNotEqual(
                    key, update_notice_preference_key({**event, "id": "event-456"})
                )

    def test_legacy_applied_event_time_is_not_a_poll_timestamp(self):
        status = {
            "type": "applied",
            "process_name": "DUMB API",
            "current_version": "2.26.0",
            "applied_at": 10,
        }
        key = update_notice_preference_key(status)
        self.assertEqual(
            key, update_notice_preference_key({**status, "checked_at": 999})
        )
        self.assertNotEqual(
            key, update_notice_preference_key({**status, "applied_at": 11})
        )

    def test_dev_build_dismissal_does_not_cover_a_later_dev_target(self):
        status = {
            "process_name": "DUMB API",
            "status": "update_available",
            "available_version": "2.27.0-dev.7",
        }
        first = update_notice_preference_key(status)
        self.assertEqual(
            first, update_notice_preference_key({**status, "checked_at": 999})
        )
        self.assertNotEqual(
            first,
            update_notice_preference_key(
                {**status, "available_version": "2.27.0-dev.8"}
            ),
        )

    def test_unknown_targets_do_not_use_poll_time_as_durable_identity(self):
        for target in (None, "", "unknown", "latest", "dev", True):
            with self.subTest(target=target):
                self.assertIsNone(
                    update_notice_preference_key(
                        {
                            "process_name": "DUMB API",
                            "status": "update_available",
                            "available_version": target,
                            "checked_at": 123,
                        }
                    )
                )
        self.assertIsNone(update_notice_preference_key(None))


if __name__ == "__main__":
    unittest.main()
