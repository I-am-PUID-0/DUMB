"""Plex scheduled-recording detection used by media protection idle checks."""

import unittest
from unittest.mock import Mock

import defusedxml.ElementTree as ET
from plexapi.exceptions import BadRequest, NotFound, Unauthorized

from utils.plex_dbrepair import _has_scheduled_recordings


def _root(xml):
    return ET.fromstring(xml)


class ScheduledRecordingsTest(unittest.TestCase):
    def test_queries_server_schedule_instead_of_relative_dvr_key(self):
        plex = Mock()
        plex.query.return_value = _root('<MediaContainer size="0" />')

        self.assertFalse(_has_scheduled_recordings(plex))
        plex.query.assert_called_once_with("/media/subscriptions/scheduled")

    def test_scheduled_recording_is_active(self):
        plex = Mock()
        plex.query.return_value = _root(
            '<MediaContainer size="1"><MediaSubscription key="7" /></MediaContainer>'
        )

        self.assertTrue(_has_scheduled_recordings(plex))

    def test_missing_schedule_endpoint_is_idle(self):
        plex = Mock()
        plex.query.side_effect = NotFound("404 Not Found")

        self.assertFalse(_has_scheduled_recordings(plex))

    def test_permission_errors_are_unknown(self):
        for error in (BadRequest("bad request"), Unauthorized("401")):
            with self.subTest(error=error):
                plex = Mock()
                plex.query.side_effect = error

                self.assertIsNone(_has_scheduled_recordings(plex))

    def test_transport_errors_are_unknown(self):
        plex = Mock()
        plex.query.side_effect = ValueError(
            "Failed to parse: '127.0.0.1:324002' is not a valid host or port"
        )

        self.assertIsNone(_has_scheduled_recordings(plex))


if __name__ == "__main__":
    unittest.main()
