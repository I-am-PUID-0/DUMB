"""Real disposable Security stores with a deterministic clock and synthetic sockets."""

from contextlib import nullcontext
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from pydantic import ConfigDict, Field, ValidationError, create_model

from utils import security_storage as storage
from utils.security_monitor import Monitor
from utils.security_policy import PRESETS, Policy, parse_policy

MIB = 1024 * 1024


def socket_row(inode, **changes):
    return dict(
        {
            "key": f"1234:12:345:TCP:{inode}",
            "service": "Example",
            "managed_socket": True,
            "pid": 12,
            "start_ticks": 345,
            "user": 1000,
            "confidence": "inferred",
            "protocol": "TCP",
            "scope": "public",
            "state": "ESTABLISHED",
            "direction": "outbound",
            "endpoint": "192.0.2.1",
            "port": 443,
            "local_address": "192.0.2.2",
            "local_port": 40000 + inode,
            "summary": "Example connection",
            "severity": "info",
        },
        **changes,
    )


def dns_socket(inode, **changes):
    return socket_row(
        inode,
        **{
            "key": f"1234:12:345:UDP:{inode}",
            "dns_resolver_socket": True,
            "protocol": "UDP",
            "scope": "host-local",
            "state": "PEER",
            "direction": "unknown",
            "confidence": "unknown",
            "endpoint": "127.0.0.11",
            "port": 53,
            "local_address": "127.0.0.1",
            **changes,
        },
    )


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "private"
        self.now = int(time.time()) // 300 * 300 - 3600
        self.monitor = self.create()
        self.monitor.configure(PRESETS["enhanced"], "operator")
        self.store = self.monitor.store

    def create(self):
        m = Monitor(
            self.root,
            collector=Mock(),
            auth=lambda: True,
            inputs=lambda *_: ({}, {}),
            admission=nullcontext,
            notify=Mock(),
        )
        m._schedule = Mock()
        m.collector.files_changed.return_value = False
        self.addCleanup(m.close)
        m.start()
        return m

    def test_positive_whole_budget_across_presets_and_restarts(self):
        for profile in ("minimal", "standard", "enhanced"):
            for amount in (1, 4096, 2**53 - 1):
                policy = parse_policy(dict(profile=profile, max_mb=amount))
                self.assertEqual(
                    policy, PRESETS[profile].model_copy(update={"max_mb": amount})
                )
            self.assertEqual(parse_policy(dict(profile=profile)), PRESETS[profile])
        for bad in (0, -1, True, 1.5, 3.0, "123", None):
            with self.assertRaises(ValueError):
                parse_policy(dict(profile="enhanced", max_mb=bad))
        with self.assertRaises(ValueError):
            parse_policy(dict(profile="standard", max_mb=4096, network_sec=30))
        policy = parse_policy(
            dict(profile="custom", network_sec=10, history_days=28, max_mb=2**53 - 1)
        )
        self.monitor.configure(policy, "operator")
        self.assertEqual(self.create().policy, policy)
        self.monitor.configure(PRESETS["disabled"], "operator")
        self.assertEqual(self.create().policy.max_mb, policy.max_mb)
        self.assertEqual(
            self.monitor.overview()["health"]["storage"]["minimum_budget_mb"], 1
        )

    def test_legacy_budget_is_readable_without_losing_the_saved_target(self):
        # Freeze the v1 reader's field list, reusing only unchanged field types.
        legacy_fields = (
            "profile processes_sec network_sec accounts_sec posture_sec integrity_sec "
            "files_sec integrity_hour expanded audit baseline sensors sensitivity "
            "notify cooldown_min history_days audit_days findings_days"
        ).split()
        LegacyPolicy = create_model(
            "LegacyPolicy",
            __config__=ConfigDict(strict=True, extra="forbid"),
            max_mb=(int, Field(ge=10, le=1024)),
            **{
                name: (Policy.model_fields[name].rebuild_annotation(), ...)
                for name in legacy_fields
            },
        )
        for amount, fallback in ((1, 10), (4096, 1024), (10**320, 1024), (67, 67)):
            with self.subTest(amount=amount):
                self.monitor.configure(
                    parse_policy(dict(profile="enhanced", max_mb=amount)), "operator"
                )
                with self.store.transaction() as db:
                    meta = dict(db.execute("SELECT key,value FROM metadata"))
                saved = LegacyPolicy.model_validate_json(meta["policy"])
                self.assertEqual(saved.max_mb, fallback)
                if amount != fallback:
                    with self.assertRaises(ValidationError):
                        LegacyPolicy.model_validate_json(
                            json.dumps({**saved.model_dump(), "max_mb": amount})
                        )
                self.assertEqual("storage_budget" in meta, amount != fallback)
                self.assertEqual(self.create().policy.max_mb, amount)
                self.assertEqual(
                    self.monitor.overview()["health"]["storage"]["budget_bytes"],
                    amount * MIB,
                )

    def test_legacy_save_supersedes_extended_budget_and_failed_save_is_atomic(self):
        self.monitor.configure(
            parse_policy(dict(profile="standard", max_mb=4096)), "operator"
        )
        with self.assertRaises(RuntimeError), self.store.transaction() as db:
            self.store.save_policy(db, PRESETS["minimal"], str(uuid4()))
            raise RuntimeError("interrupted")
        self.assertEqual(self.create().policy.max_mb, 4096)
        with self.store.transaction() as db:
            # An older writer knows only the policy and revision.
            db.execute(
                "UPDATE metadata SET value=? WHERE key='revision'", (str(uuid4()),)
            )
            db.execute(
                "UPDATE metadata SET value=? WHERE key='policy'",
                (json.dumps({"profile": "custom", "max_mb": 225}),),
            )
        self.assertEqual(self.create().policy.max_mb, 225)

    def test_corrupt_active_budget_cannot_silently_truncate_history(self):
        self.monitor.configure(
            parse_policy(dict(profile="standard", max_mb=4096)), "operator"
        )
        with self.store.transaction() as db:
            db.execute(
                "UPDATE metadata SET value=? WHERE key='storage_budget'",
                (json.dumps({"revision": self.store.revision, "max_mb": False}),),
            )
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.load()

    def test_enormous_budgets_keep_estimates_finite_and_serializable(self):
        with self.store.transaction() as db:
            for i in range(13):
                storage.sample_usage(db, i * MIB, self.now + i * 300)
            for amount in (2**53 - 1, 10**320):
                policy = parse_policy(dict(profile="enhanced", max_mb=amount))
                self.store.prune(db, policy, self.now + 3600)
                rendered = storage.storage(db, policy, 12 * MIB, self.now + 3600)
                self.assertEqual(rendered["budget_bytes"], amount * MIB)
                self.assertEqual(rendered["estimated_days"], policy.history_days)
                self.assertIsNone(rendered["seconds_to_budget"])

    def test_budget_must_remain_json_serializable_after_conversion_to_bytes(self):
        digits = sys.get_int_max_str_digits()
        if not digits:
            self.skipTest("No integer serialization limit configured")
        # The request itself fits. Its byte count must not poison future reads.
        with self.assertRaises(ValueError):
            parse_policy(dict(profile="standard", max_mb=10 ** (digits - 1)))

    def test_compaction_lag_uses_unprocessed_rows_not_cursor_age(self):
        p = self.monitor.policy
        t = self.now + 1800
        with self.store.transaction() as db:

            def lag(stamp):
                return storage.storage(db, p, self.store.size(db), stamp)[
                    "compaction_lag_seconds"
                ]

            self.assertIsNone(lag(t))
            for i in range(700):
                self.store.add(db, "network", socket_row(i), self.now, "last observed")
            self.store.add(db, "network", socket_row(700), t - 2, "last observed")
            storage.compact(db, t)
            self.assertEqual(lag(t), 900)
            storage.compact(db, t + 1)
            self.assertEqual(lag(t + 1), 900)
            storage.compact(db, t + 12)
            self.assertEqual(lag(t + 12), 0)
            self.assertEqual(lag(t + 600), 0)
            self.assertIsNone(lag(t - 1))
            storage.reset(db)
            self.assertIsNone(lag(t + 12))

    def test_budget_shrink_is_bounded_resumable_and_protects_operator_evidence(self):
        p = parse_policy(dict(profile="standard", max_mb=1))
        with self.store.transaction() as db:
            self.store.add(
                db, "findings", socket_row(1, rule="alert"), self.now, "open"
            )
            self.store.add(db, "audit", socket_row(2), self.now - 60)
            before = db.execute(
                "SELECT count(*) FROM records WHERE section='audit'"
            ).fetchone()[0]
            for i in range(3500):
                self.store.add(
                    db,
                    "processes" if i % 2 else "network",
                    socket_row(i, summary="x" * 1500),
                    self.now + i,
                )
            self.store.prune(db, p, self.now + 4000)
            pressure = storage.storage(db, p, self.store.size(db), self.now + 4000)
            # An empty unverified-audit tier must not reduce the budget
            # below one full scheduled network page (2,000 rows).
            self.assertEqual(pressure["last_pressure"]["evicted"], 2048)
            self.assertEqual(
                db.execute(
                    "SELECT min(last_seen) FROM records WHERE section IN ('processes','network')"
                ).fetchone()[0],
                self.now + 2048,
            )
            self.assertGreater(pressure["used_bytes"], MIB)
            self.assertEqual(pressure["state"], "limited")
            self.store.prune(db, p, self.now + 4002)
            self.assertLessEqual(self.store.size(db), MIB)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM records WHERE section='audit'"
                ).fetchone()[0],
                before,
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM records WHERE section='findings'"
                ).fetchone()[0],
                1,
            )

    def test_scheduled_pressure_keeps_up_with_multiple_busy_collectors(self):
        m = self.monitor
        m.configure(
            parse_policy(
                dict(
                    profile="custom",
                    network_sec=2,
                    processes_sec=2,
                    history_days=7,
                    max_mb=1,
                )
            ),
            "operator",
        )
        with self.store.transaction() as db:
            self.store.add(
                db, "findings", socket_row(1, rule="alert"), self.now, "open"
            )
            self.store.add(db, "audit", socket_row(2), self.now)
            initial = db.execute("SELECT count(*) FROM records").fetchone()[0]

        # Both collections fit the per-section cap, but together exceed
        # the normal maintenance allowance on every scheduled scan.
        for tick in range(4):
            previous_evictions = self.store.evicted
            offset = 1600 * tick
            m.collector.collect.return_value = {
                "network": [
                    socket_row(offset + i + 1, scope="private") for i in range(1600)
                ],
                "processes": [
                    dict(
                        key=f"process-{offset + i}",
                        service="Example",
                        severity="info",
                        summary="process",
                    )
                    for i in range(1600)
                ],
            }
            m.due.clear()
            with patch(
                "utils.security_monitor.time.time", return_value=self.now + tick * 2
            ):
                m.tick()
            with self.store.transaction() as db:
                remaining = db.execute("SELECT count(*) FROM records").fetchone()[0]
                used = self.store.size(db)
                pressure = storage.storage(db, m.policy, used, self.now + tick * 2)[
                    "last_pressure"
                ]
                self.assertEqual(pressure["evicted"], initial + 3200 - remaining)
                self.assertLessEqual(pressure["evicted"], 3200 + 512)
                self.assertEqual(
                    self.store.evicted, previous_evictions + pressure["evicted"]
                )
                self.assertLessEqual(used, MIB)
                initial = remaining
        self.assertEqual(m.history(section="findings")["total"], 1)
        self.assertGreaterEqual(m.history(section="audit")["total"], 1)

    def test_repeated_observations_do_not_increase_the_cleanup_allowance(self):
        policy = parse_policy(dict(profile="standard", max_mb=1))
        with self.store.transaction() as db:
            for i in range(3000):
                self.store.add(
                    db, "network", socket_row(i, summary="x" * 1500), self.now
                )
            scan_start = self.store.record_sequence(db)
            db.execute("UPDATE records SET count=count+1 WHERE section='network'")
            self.store.prune(db, policy, self.now, scan_start)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM records WHERE section='network'"
                ).fetchone()[0],
                3000 - 2048,
            )
        self.assertEqual(self.store.evicted, 2048)

    def test_cadence_and_timing_follow_committed_network_samples(self):
        m = self.monitor
        m.configure(parse_policy(dict(profile="custom", network_sec=5)), "operator")
        m.collector.collect.side_effect = lambda *_: {
            "network": [],
            "coverage": {"network": "Available"},
        }
        with patch(
            "utils.security_monitor.time.monotonic", return_value=100.0
        ) as clock:
            m.tick()
            self.assertIsNone(m.health["network_gap_seconds"])
            clock.return_value = 104.5
            self.assertAlmostEqual(m._poll_delay(), 0.5)
            clock.return_value = 105.0
            with patch.object(m.store, "prune", side_effect=sqlite3.OperationalError):
                with self.assertRaises(sqlite3.OperationalError):
                    m.tick()
            self.assertIsNone(m.health["network_gap_seconds"])
            clock.return_value = 110.0
            m.tick()
            self.assertEqual(m.health["network_gap_seconds"], 10.0)
            self.assertEqual(
                (m.health["collection_ms"], m.health["storage_ms"]), (0, 0)
            )
            m._clear()
            self.assertIsNone(m.health["network_gap_seconds"])

    def test_regular_maintenance_seeks_past_unrelated_history(self):
        with self.store.transaction() as db:

            def seed(section, status):
                db.executemany(
                    """INSERT INTO records(section,key,first_seen,last_seen,status)
                       VALUES(?,?,?,?,?)""",
                    (
                        (section, str(i), self.now, self.now, status)
                        for i in range(12000)
                    ),
                )

            # Use an instruction budget, not a hardware-sensitive wall-clock test.
            seed("audit", "recorded")
            db.set_progress_handler(lambda: 1, 30000)
            try:
                self.store.prune(db, PRESETS["minimal"], self.now + 100)
            finally:
                db.set_progress_handler(None, 0)
            seed("network", "grouped")
            db.set_progress_handler(lambda: 1, 30000)
            try:
                storage.compact(db, self.now + 1800)
                self.assertEqual(
                    storage.storage(db, self.monitor.policy, 0, self.now + 1800)[
                        "compaction_lag_seconds"
                    ],
                    0,
                )
            finally:
                db.set_progress_handler(None, 0)
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM records WHERE status='grouped'"
                ).fetchone()[0],
                12000,
            )

    def test_slow_scan_preserves_backoff_and_reports_actual_phase_costs(self):
        m = self.monitor
        m.configure(parse_policy(dict(profile="custom", network_sec=5)), "operator")
        with patch(
            "utils.security_monitor.time.monotonic", return_value=100.0
        ) as clock:

            def collect(*_):
                clock.return_value += 3
                return {"network": [], "coverage": {"network": "Available"}}

            def prune(*_):
                clock.return_value += 0.25

            m.collector.collect.side_effect = collect
            with patch.object(self.store, "prune", side_effect=prune):
                m.tick()
            self.assertEqual(m.health["state"], "backoff")
            self.assertEqual(m.health["interval_multiplier"], 2)
            self.assertEqual(m.health["collection_ms"], 3000)
            self.assertEqual(m.health["storage_ms"], 250)
            self.assertEqual(m._poll_delay(), 4)
            clock.return_value = 109
            self.assertEqual(m._poll_delay(), 1)
            clock.return_value = 110
            m.collector.collect.side_effect = None
            m.collector.collect.return_value = {
                "network": [],
                "coverage": {"network": "Available"},
            }
            m.tick()
            self.assertEqual(m.health["interval_multiplier"], 1)
            self.assertEqual(m.health["network_gap_seconds"], 6.75)
            clock.return_value = 116
            self.assertEqual(m._poll_delay(), 2)

    def test_dns_socket_groups_keep_samples_and_do_not_infer_traffic(self):
        with self.store.transaction() as db:
            for i in range(1, 604):
                self.store.add(db, "network", dns_socket(i), self.now, "last observed")
            for i, status in enumerate(("changed", "first seen", "observed"), 1):
                self.store.add(db, "network", dns_socket(i), self.now, status)
            db.execute(
                "UPDATE records SET count=5,last_seen=last_seen+2 WHERE section='network' AND key=?",
                (dns_socket(4)["key"],),
            )
            for i in (605, 606):
                self.store.add(
                    db, "network", dns_socket(i), self.now + 300, "last observed"
                )
            storage.compact(db, self.now + 600)
            self.assertFalse(
                db.execute("SELECT 1 FROM records WHERE status='grouped'").fetchone()
            )
            for i in range(3):
                storage.compact(db, self.now + 1800 + 30 * i)
        groups = self.monitor.history(section="network", status="grouped")["items"]
        self.assertEqual(sorted(r["occurrences"] for r in groups), [2, 600])
        group = max(groups, key=lambda r: r["occurrences"])
        self.assertEqual(
            (group["count"], group["first_seen"], group["last_seen"]),
            (604, self.now, self.now + 2),
        )
        self.assertEqual(
            (group["protocol"], group["state"], group["port"]), ("UDP", "PEER", 53)
        )
        self.assertEqual(
            (group["direction"], group["confidence"]), ("unknown", "unknown")
        )
        self.assertTrue(group["dns_resolver_socket"])
        self.assertIn("resolver", group["summary"])
        self.assertNotIn("local_port", group)
        self.assertEqual(
            self.monitor.history(section="network", status="last observed")["total"], 3
        )
        self.assertEqual(
            self.create().history(section="network", status="grouped")["items"], groups
        )

    def test_keep_other_udp_and_uncertain_evidence_individual(self):
        changes = [
            {"dns_resolver_socket": False},
            {"managed_socket": False},
            {"dns_resolver_socket": 1},
            {"port": 54},
            {"endpoint": "192.0.2.1"},
            {"scope": "public"},
            {"local_address": "192.0.2.2"},
            {"local_port": 53},
            {"state": "BOUND"},
            {"direction": "outbound"},
            {"confidence": "inferred"},
            {"guest_process": "example"},
            {"context": "review"},
            {"rule": "incident"},
            {"severity": "high"},
            {"user": None},
            {"protocol": "UDP6"},
        ]
        with self.store.transaction() as db:
            for index, change in enumerate(changes):
                for i in (2 * index + 1, 2 * index + 2):
                    self.store.add(
                        db,
                        "network",
                        dns_socket(i, **change),
                        self.now,
                        "last observed",
                    )
            for index in (101, 102):
                legacy = dns_socket(index)
                del legacy["dns_resolver_socket"]
                self.store.add(db, "network", legacy, self.now, "last observed")
            storage.compact(db, self.now + 1800)
        self.assertEqual(
            self.monitor.history(section="network", status="last observed")["total"],
            len(changes) * 2 + 2,
        )

    def test_schedule_preserves_current_and_recent_details_across_restart(self):
        m = self.monitor

        def scan(stamp, rows):
            m.collector.collect.return_value = {
                "coverage": {"network": "Available"},
                "network": rows,
            }
            m.due.clear()
            with patch("utils.security_monitor.time.time", return_value=stamp):
                m.tick()

        scan(self.now, [socket_row(i) for i in range(10)])
        scan(self.now + 2, [socket_row(i) for i in range(10)])
        scan(self.now + 5, [socket_row(9)])
        scan(self.now + 600, [socket_row(9)])
        self.assertEqual(
            m.history(section="network", status="last observed")["total"], 9
        )
        scan(self.now + 1250, [socket_row(9)])
        [row] = m.history(section="network", status="grouped")["items"]
        self.assertEqual((row["occurrences"], row["count"]), (9, 18))
        self.assertEqual(
            (row["first_seen"], row["last_seen"]), (self.now, self.now + 2)
        )
        self.assertEqual((row["port"], row["pid"], row["start_ticks"]), (443, 12, 345))
        self.assertNotIn("local_port", row)
        self.assertEqual(m.overview()["inventory"]["network"][0]["local_port"], 40009)
        self.assertEqual(m.history(section="network", status="observed")["total"], 1)
        self.assertEqual(
            self.create().history(section="network", status="grouped")["items"], [row]
        )

    def test_active_first_seen_changed_unsafe_and_ambiguous_rows_preserved(self):
        with self.store.transaction() as db:
            for i in range(10):
                self.store.add(db, "network", socket_row(i), self.now, "last observed")
            for i, status in enumerate(("changed", "first seen", "observed")):
                self.store.add(db, "network", socket_row(i), self.now, status)
            for index, changes in enumerate(
                (
                    {"rule": "incident"},
                    {"severity": "high"},
                    {"direction": "listener"},
                    {"guest_process": "123"},
                    {"context": "review"},
                    {"managed_socket": False},
                    {"direction": "unknown"},
                    {"direction": "inbound"},
                    {"local_port": 80},
                )
            ):
                for i in (22 + 2 * index, 23 + 2 * index):
                    self.store.add(
                        db,
                        "network",
                        socket_row(i, **changes),
                        self.now,
                        "last observed",
                    )
            self.store.add(
                db, "findings", socket_row(0, rule="unsafe"), self.now, "open"
            )
            self.store.add(db, "audit", socket_row(0), self.now)
            storage.compact(db, self.now + 1800)
        m = self.monitor
        [row] = m.history(section="network", status="grouped")["items"]
        self.assertEqual(row["occurrences"], 7)
        self.assertEqual(
            m.history(section="network", status="last observed")["total"], 21
        )
        self.assertEqual(m.history(section="findings")["total"], 1)
        # Initial configuration was audited too.
        self.assertEqual(m.history(section="audit")["total"], 2)

    def test_multiple_pages_isolate_peer_owner_generation_and_bucket(self):
        with self.store.transaction() as db:
            for stamp, peer, pid in (
                (0, "192.0.2.1", 12),
                (0, "192.0.2.8", 12),
                (300, "192.0.2.1", 12),
                (300, "192.0.2.1", 13),
            ):
                for i in range(320):
                    row = socket_row(
                        i,
                        endpoint=peer,
                        pid=pid,
                        key=f"1234:{pid}:345:TCP:{i+stamp*100+int(peer[-1])*1000}",
                    )
                    self.store.add(
                        db, "network", row, self.now + stamp, "last observed"
                    )
            before = self.store.size(db)
            for i in range(4):
                storage.compact(db, self.now + 1500 + i * 30)
            self.assertLess(self.store.size(db), before // 2)
        groups = self.monitor.history(section="network", status="grouped")["items"]
        self.assertEqual(sorted(r["occurrences"] for r in groups), [320] * 4)
        self.assertEqual(
            self.monitor.history(section="network", status="last observed")["total"], 0
        )

    def test_inbound_local_traffic_keeps_fixed_port_and_client_ip(self):
        with self.store.transaction() as db:
            for i in range(3):
                row = socket_row(
                    i,
                    scope="installation",
                    direction="inbound",
                    local_port=3000,
                    port=40000 + i,
                )
                self.store.add(db, "network", row, self.now, "last observed")
            storage.compact(db, self.now + 2000)
        [row] = self.monitor.history(section="network", status="grouped")["items"]
        self.assertNotIn("port", row)
        self.assertEqual(
            (row["local_port"], row["endpoint"], row["occurrences"]),
            (3000, "192.0.2.1", 3),
        )

    def test_settled_local_pairs_keep_both_generations_and_unknown_direction(self):
        def pair(i, ticks=789, **changes):
            return socket_row(
                i,
                **{
                    "scope": "installation",
                    "direction": "unknown",
                    "confidence": "unknown",
                    "endpoint": "127.0.0.1",
                    "local_address": "127.0.0.1",
                    "port": 8989,
                    "local_peer": dict(
                        pid=90, start_ticks=ticks, service="TV", user=1000
                    ),
                    **changes,
                },
            )

        with self.store.transaction() as db:
            for i in range(4):
                self.store.add(
                    db, "network", pair(i + 1, 789 + i % 2), self.now, "last observed"
                )
            variants = [
                {"local_peer": None},
                {"local_peer": {"pid": 1}},
                {"local_peer": dict(pid=12, start_ticks=345, user=1000, service="TV")},
                {
                    "local_peer": dict(
                        pid=90, start_ticks=789, user=1000, service="TV", extra=True
                    )
                },
                {"protocol": []},
                {"managed_socket": False},
                {"confidence": "inferred"},
                {"scope": "host-local"},
                {"local_port": 123},
                {"local_address": "192.0.2.1"},
                {"endpoint": "192.0.2.2"},
                {"state": "CLOSE_WAIT"},
                {"protocol": "UDP"},
                {"context": "review"},
                {"port": 80},
                {"rule": "alert"},
                {"guest_process": "guest"},
            ]
            for index, changes in enumerate(variants, 10):
                for i in range(2):
                    self.store.add(
                        db,
                        "network",
                        pair(2 * index + i, **changes),
                        self.now,
                        "last observed",
                    )
            storage.compact(db, self.now + 1800)

        groups = self.monitor.history(section="network", status="grouped")["items"]
        self.assertEqual(len(groups), 2)
        self.assertEqual({r["local_peer"]["start_ticks"] for r in groups}, {789, 790})
        for row in groups:
            self.assertEqual(
                (row["pid"], row["start_ticks"], row["port"]), (12, 345, 8989)
            )
            self.assertEqual(
                (row["direction"], row["confidence"]), ("unknown", "unknown")
            )
            self.assertEqual((row["occurrences"], row["count"]), (2, 2))
            self.assertNotIn("local_port", row)
        self.assertEqual(
            self.monitor.history(section="network", status="last observed")["total"],
            2 * len(variants),
        )

    def test_headroom_forecast_and_age_expiry_are_not_budget_pressure(self):
        p = self.monitor.policy
        with self.store.transaction() as db:

            def read(used, seconds=3600):
                return storage.storage(db, p, used * MIB, self.now + seconds)

            for i in range(13):
                storage.sample_usage(db, (476 + i) * MIB, self.now + i * 300)
            current = read(488)
            self.assertEqual(current["seconds_to_budget"], 3600)
            self.assertEqual(read(494)["seconds_to_budget"], 1800)
            self.assertEqual(read(494)["estimated_days"], current["estimated_days"])
            self.assertIsNone(current["last_pressure"])
            for used, seconds in ((500, 3600), (488, 4201), (488, 3599)):
                self.assertIsNone(read(used, seconds)["seconds_to_budget"])
            self.store.add(
                db, "network", socket_row(22), self.now - 31 * 86400, "last observed"
            )
            self.store.prune(db, p, self.now + 3600)
            state = read(488)
            self.assertEqual(state["state"], "limited")
            self.assertIsNone(state["last_pressure"])
            self.assertIsNone(state["seconds_to_budget"])

    def test_storage_projections_require_sufficient_uninterrupted_evidence(self):
        policy = self.monitor.policy
        with self.store.transaction() as db:

            def measure(seconds):
                return storage.storage(
                    db, policy, self.store.size(db), self.now + seconds
                )

            for i in range(12):
                storage.sample_usage(db, i * MIB, self.now + i * 300)
            self.assertIsNone(measure(3300)["estimated_days"])
            storage.sample_usage(db, 12 * MIB, self.now + 3600)
            value = measure(3600)
            self.assertEqual(value["state"], "estimating")
            self.assertEqual(value["growth_bytes_per_day"], 288 * MIB)
            self.assertAlmostEqual(value["estimated_days"], 500 / 288, places=3)
            self.assertIsNone(measure(3599)["estimated_days"])
            self.assertIsNone(measure(5000)["estimated_days"])
            storage.sample_usage(db, 50 * MIB, self.now + 300)
            self.assertEqual(measure(300)["measured_seconds"], 0)
            for i in range(1, 13):
                storage.sample_usage(db, 50 * MIB, self.now + 300 + i * 300)
            self.assertEqual(measure(3900)["state"], "stable")
            self.assertIsNone(measure(3900)["estimated_days"])
            storage.note_limit(db, self.now + 3900)
            self.assertEqual(measure(3901)["state"], "limited")
            self.assertIsNone(measure(3901)["growth_bytes_per_day"])

    def test_measurements_survive_restart_but_not_policy_change_or_gap(self):
        m = self.monitor
        now = int(time.time())
        with self.store.transaction() as db:
            for i in range(13):
                storage.sample_usage(db, i * 32768, now - 3600 + i * 300)
        restarted = self.create()
        metrics = restarted.overview()["health"]["storage"]
        self.assertEqual(metrics["estimated_days"], 30)
        self.assertEqual(metrics["measured_seconds"], 3600)
        restarted.configure(PRESETS["standard"], "operator")
        self.assertIsNone(restarted.overview()["health"]["storage"]["estimated_days"])
        with restarted.store.transaction() as db:
            storage.sample_usage(db, MIB, self.now)
            storage.sample_usage(db, 5 * MIB, self.now + 3600)
            self.assertEqual(
                storage.storage(db, restarted.policy, 5 * MIB, self.now + 3600)[
                    "state"
                ],
                "measuring",
            )

    def test_store_pressure_reset_purge_and_disabled_policy(self):
        m = self.monitor
        m.configure(
            PRESETS["standard"].model_copy(update={"profile": "custom", "max_mb": 10}),
            "operator",
        )
        with self.store.transaction() as db:
            for i in range(1050):
                self.store.add(
                    db,
                    "network",
                    socket_row(i, summary="x" * 10000),
                    self.now,
                    "last observed",
                )
            self.store.add(
                db, "findings", socket_row(4, rule="fixture"), self.now, "open"
            )
            self.store.add(db, "audit", socket_row(4), self.now)
            before = self.store.size(db)
            initial = db.execute("SELECT count(*) FROM records").fetchone()[0]
            stamp = int(time.time())
            db.execute("SAVEPOINT pressure")
            self.store.prune(db, m.policy, stamp)
            db.execute("ROLLBACK TO pressure")
            db.execute("RELEASE pressure")
            self.assertIsNone(
                storage.storage(db, m.policy, before, stamp)["last_pressure"]
            )
            self.store.prune(db, m.policy, stamp)
            remaining = db.execute("SELECT count(*) FROM records").fetchone()[0]
            expected = dict(
                at=stamp,
                before_bytes=before,
                after_bytes=self.store.size(db),
                evicted=initial - remaining,
            )
        state = m.overview()["health"]["storage"]
        self.assertEqual(state["last_pressure"], expected)
        self.assertEqual(self.store.evicted, expected["evicted"])
        self.assertGreater(expected["evicted"], 0)
        self.assertGreater(expected["before_bytes"], 10 * MIB)
        self.assertLessEqual(expected["after_bytes"], 9 * MIB)
        self.assertIsNone(state["seconds_to_budget"])
        self.assertEqual(
            self.create().overview()["health"]["storage"]["last_pressure"], expected
        )
        self.assertLessEqual(state["used_bytes"], 10 * MIB)
        self.assertEqual(state["state"], "limited")
        self.assertEqual(state["oldest_activity"], self.now)
        self.assertEqual(m.history(section="findings")["total"], 1)
        self.assertGreaterEqual(m.history(section="audit")["total"], 1)
        self.assertEqual(
            self.create().overview()["health"]["storage"]["state"], "limited"
        )
        m.action("purge", "operator")
        self.assertIsNone(m.overview()["health"]["storage"]["last_pressure"])
        state = m.overview()["health"]["storage"]
        self.assertEqual(state["state"], "measuring")
        self.assertIsNone(state["oldest_activity"])
        m.configure(PRESETS["minimal"], "operator")
        self.assertEqual(m.overview()["health"]["storage"]["state"], "off")
        m.configure(PRESETS["disabled"], "operator")
        self.assertEqual(m.overview()["health"]["storage"]["state"], "off")

    def test_rollback_preserves_source_records_and_checkpoint(self):
        with self.store.transaction() as db:
            for i in range(8):
                self.store.add(db, "network", socket_row(i), self.now, "last observed")
        with (
            self.assertRaises(sqlite3.OperationalError),
            self.store.transaction() as db,
        ):
            storage.compact(db, self.now + 2000)
            raise sqlite3.OperationalError
        self.assertEqual(
            self.monitor.history(section="network", status="last observed")["total"], 8
        )
        with self.store.transaction() as db:
            storage.compact(db, self.now + 2001)
        self.assertEqual(
            self.monitor.history(section="network", status="grouped")["total"], 1
        )
