"""Operational socket hints must not conflate TCP states or process generations."""

import unittest

from utils.security_socket_health import onsets, report, sample


def row(inode, *, pid=2, ticks=3, state="ESTABLISHED", port=443, user=1000):
    return dict(
        service="Example",
        pid=pid,
        start_ticks=ticks,
        user=user,
        state=state,
        protocol="TCP",
        endpoint="192.0.2.1",
        port=port,
        local_address="127.0.0.1",
        local_port=20000,
        key=f"1:{pid}:{ticks}:TCP:{inode}",
    )


class SocketConditions(unittest.TestCase):
    def test_churn_needs_sustained_turnover_not_just_a_burst(self):
        def batch(offset):
            return [row(i + offset) for i in range(1, 21)]

        first = sample(None, batch(0), 0)
        second = sample(first, batch(20), 10)
        third = sample(second, batch(40), 20)
        self.assertFalse(third.signals)
        fourth = sample(third, batch(60), 30)
        [item] = report(fourth)["items"]
        self.assertEqual(
            (item["kind"], item["count"], item["seconds"]), ("connection_churn", 60, 30)
        )
        [event] = onsets(fourth, third)
        self.assertNotIn("count", event)
        self.assertEqual(event["socket_count"], 60)
        self.assertFalse(sample(fourth, batch(60), 65).signals)
        self.assertFalse(sample(first, [row(i + 1) for i in range(150)], 10).signals)
        self.assertFalse(
            sample(third, [row(i + 1, ticks=4) for i in range(100)], 30).signals
        )
        self.assertFalse(sample(third, batch(60), 100).signals)

    def test_continuity_requires_the_same_state_identity_and_endpoints(self):
        pending = row(10, state="CLOSE_WAIT")
        old = sample(None, [pending], 1)
        for patch in (
            dict(state="ESTABLISHED"),
            dict(user=1001),
            dict(port=81),
            dict(key="2:2:3:TCP:10"),
            dict(key="1:2:3:TCP:11"),
            dict(protocol="UDP"),
            dict(start_ticks=4),
            dict(pid=20),
        ):
            with self.subTest(change=patch):
                suspect = sample(old, [dict(pending, **patch)], 601)
                self.assertFalse(suspect.signals)
                self.assertFalse(sample(suspect, [pending], 605).signals)
        self.assertFalse(sample(old, [], 602).signals)
        self.assertFalse(sample(old, [pending], 0).signals)
        self.assertFalse(sample(sample(None, [row(10)], 1), [row(10)], 901).signals)

    def test_slow_polling_and_backoff_do_not_imply_turnover_coverage(self):
        current = None
        for stamp in (0, 30, 60, 90):
            current = sample(current, [row(1)], stamp)
            self.assertFalse(report(current)["churn_available"])
        for stamp in (110, 130, 150):
            current = sample(current, [row(1)], stamp)
        self.assertTrue(report(current)["churn_available"])
        current = sample(current, [row(1)], 181)
        self.assertFalse(report(current)["churn_available"])
        self.assertFalse(report(sample(None, [row(1)], 200))["churn_available"])

    def test_same_service_generations_are_distinguishable_live_and_in_history(self):
        rows = [
            dict(row(12, pid=pid, state="CLOSE_WAIT"), guest_process=f"guest-{pid}")
            for pid in (5, 6)
        ]
        previous = sample(None, rows, 0)
        current = sample(previous, rows, 600)
        for signals in (report(current)["items"], list(onsets(current, previous))):
            self.assertEqual(
                {
                    (
                        item["pid"],
                        item["start_ticks"],
                        item["user"],
                        item["guest_process"],
                    )
                    for item in signals
                },
                {(5, 3, 1000, "guest-5"), (6, 3, 1000, "guest-6")},
            )
            self.assertNotIn("192.0.2.", repr(signals))

    def test_many_processes_keep_the_preview_and_history_bounded(self):
        rows = [row(10, pid=pid, state="CLOSE_WAIT") for pid in range(1, 33)]
        previous = sample(None, rows, 0)
        current = sample(previous, rows, 600)
        self.assertEqual(report(current)["total"], 32)
        self.assertEqual(len(report(current)["items"]), 20)
        self.assertEqual(len(list(onsets(current, previous))), 20)
        self.assertFalse(list(onsets(sample(current, rows, 605), current)))
