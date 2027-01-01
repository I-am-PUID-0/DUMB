"""Exercise the real store, scheduler, rules and admission without host sensors."""

from contextlib import nullcontext
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from utils.security_audit import audit_row
from utils.security_monitor import Monitor, SensorDisabled
from utils.security_policy import PRESETS, SensorEvent, parse_policy


def sample(key="listener", **changes):
    return dict(
        {
            "key": key,
            "service": "Example",
            "summary": "Test observation",
            "severity": "info",
        },
        **changes,
    )


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "private"
        self.data = {
            "processes": [
                sample("managed", ownership="managed", user=1000, image_id="test")
            ],
            "network": [
                sample(
                    direction="listener",
                    port=8000,
                    protocol="TCP",
                    endpoint="127.0.0.1",
                )
            ],
        }
        self.collector = Mock()
        self.collector.files_changed.return_value = False
        self.collector.collect.side_effect = lambda sections, *_: {
            **{s: deepcopy(self.data.get(s, [])) for s in sections},
            "coverage": {s: "Available" for s in sections},
        }
        self.notify = Mock()
        self.monitor = self.create()

    def create(self, threaded=False):
        monitor = Monitor(
            self.root,
            collector=self.collector,
            auth=lambda: True,
            inputs=lambda *_: ({}, {}),
            admission=nullcontext,
            notify=self.notify,
        )
        if not threaded:
            monitor._schedule = Mock()
        self.addCleanup(monitor.close)
        monitor.start()
        return monitor

    def configure(self, **changes):
        data = PRESETS["standard"].model_dump()
        data.update(profile="custom", **changes)
        self.monitor.configure(parse_policy(data), "operator")

    def scan(self):
        self.monitor.due.clear()
        self.monitor.tick()

    def test_guest_opt_in_is_separate_from_profile_and_revalidated(self):
        manager = self.monitor
        self.assertFalse(parse_policy({"profile": "standard"}).lxc_guest)
        policy = parse_policy({"profile": "standard", "lxc_guest": True})
        self.assertEqual(policy.network_sec, 10)
        self.assertTrue(policy.lxc_guest)
        for bad in (
            {"profile": "disabled", "lxc_guest": True},
            {"profile": "standard", "lxc_guest": 1},
            {"profile": "minimal", "lxc_guest": True, "network_sec": 12},
        ):
            with self.assertRaises(ValueError):
                parse_policy(bad)
        with patch("utils.security_monitor.lxc_guest_available", return_value=False):
            with self.assertRaises(ValueError):
                manager.configure(policy, "operator")
            self.assertFalse(self.root.exists())
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            manager.configure(policy, "operator")
            self.assertTrue(self.create().policy.lxc_guest)
            self.data["accounts"] = [sample("guest-user", user="example")]
            self.scan()
            self.assertTrue(manager.overview()["lxc_guest_available"])
            self.assertTrue(manager.overview()["inventory"]["accounts"])
            self.assertTrue(self.collector.collect.call_args.args[1]["_lxc_guest"])
        with patch("utils.security_monitor.lxc_guest_available", return_value=False):
            self.assertFalse(manager.overview()["inventory"])
            self.data["accounts"] = []
            manager.tick()
            self.assertFalse(self.collector.collect.call_args.args[1]["_lxc_guest"])
            self.assertFalse(manager.overview()["inventory"]["accounts"])
            self.assertIn("unavailable", manager.overview()["coverage"]["scope"])
            self.assertEqual(
                manager.history(section="accounts", status="last observed")["total"], 1
            )
            self.assertEqual(
                manager.history(section="accounts", status="observed")["total"], 0
            )
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.data["accounts"] = [sample("guest-user", user="example")]
            manager.tick()
            self.assertEqual(
                manager.history(section="accounts", status="observed")["total"], 1
            )
            self.assertEqual(
                manager.history(section="processes", status="observed")["total"], 1
            )
            self.assertEqual(
                manager.history(section="processes", status="last observed")["total"], 2
            )
            manager.configure(PRESETS["disabled"], "operator")
            self.assertFalse(manager.policy.lxc_guest)

    def test_transient_guest_loss_cannot_revive_the_old_snapshot(self):
        from utils.security_history import StorageChanged
        from utils.security_lxc import GuestScopeLost

        manager = self.monitor
        self.data["accounts"] = [sample("guest-user")]
        with patch(
            "utils.security_monitor.lxc_guest_available", return_value=True
        ) as available:
            self.configure(lxc_guest=True)
            for origin in ("overview", "scheduled", "manual", "before", "after"):
                with self.subTest(origin=origin):
                    manager.tick()
                    self.assertTrue(manager.overview()["inventory"]["accounts"])
                    manager.next_manual_scan = 0
                    if origin == "overview":
                        available.return_value = False
                        self.assertFalse(manager.overview()["inventory"])
                    elif origin == "before":
                        available.return_value = False
                        manager.action("scan_network", "operator")
                        self.assertFalse(
                            self.collector.collect.call_args.args[1]["_lxc_guest"]
                        )
                    elif origin == "after":
                        available.side_effect = [True, False]
                        with self.assertRaises(StorageChanged):
                            manager.action("scan_network", "operator")
                    else:
                        with (
                            patch.object(
                                self.collector, "collect", side_effect=GuestScopeLost
                            ),
                            self.assertRaises(GuestScopeLost),
                        ):
                            if origin == "manual":
                                manager.action("scan_network", "operator")
                            else:
                                self.scan()
                    available.side_effect = None
                    available.return_value = True
                    self.assertFalse(manager.overview()["inventory"])
                    self.assertEqual(manager.history(status="observed")["total"], 0)
                    self.assertFalse(manager.scan_lock.locked())
            manager.tick()
            self.assertEqual(
                manager.history(section="accounts", status="observed")["total"], 1
            )
            self.assertEqual(
                manager.history(section="accounts", status="last observed")["total"], 5
            )

    def test_busy_collector_does_not_invalidate_guest_scope(self):
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
            with self.monitor.scan_lock, self.assertRaises(BlockingIOError):
                self.monitor.action("scan_network", "operator")
            with (
                patch.object(self.collector, "collect", side_effect=BlockingIOError),
                self.assertRaises(BlockingIOError),
            ):
                self.scan()
            self.assertTrue(self.monitor.guest_active)
            self.assertTrue(self.monitor.overview()["inventory"]["processes"])
            with (
                self.monitor.scan_lock,
                patch("utils.security_monitor.lxc_guest_available", return_value=False),
            ):
                self.assertFalse(self.monitor.overview()["inventory"])
                with self.assertRaises(BlockingIOError):
                    self.monitor.tick()
            self.collector.close.reset_mock()
            self.monitor.tick()
            self.collector.close.assert_called_once()
            self.assertTrue(self.monitor.overview()["inventory"]["processes"])

    def test_failed_manual_scan_invalidates_before_unlocking_collector(self):
        from utils.security_lxc import GuestScopeLost

        m = self.monitor
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
            lock = m.scan_lock
            observed_at_unlock = []

            def release():
                observed_at_unlock.append((m.guest_active, bool(m.inventory)))
                lock.release()

            with (
                patch.object(m, "scan_lock", wraps=lock) as wrapped,
                patch.object(self.collector, "collect", side_effect=GuestScopeLost),
                self.assertRaises(GuestScopeLost),
            ):
                wrapped.release.side_effect = release
                m.action("scan_network", "operator")
            self.assertEqual(observed_at_unlock, [(False, False)])
            self.assertFalse(lock.locked())
            m.tick()
            self.assertTrue(m.guest_active)
            self.assertTrue(m.overview()["inventory"]["processes"])

    def test_history_revalidates_guest_and_settles_an_interrupted_retirement(self):
        m = self.monitor
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
        with patch("utils.security_monitor.lxc_guest_available", return_value=False):
            self.assertEqual(m.history(status="observed")["total"], 0)
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            m.tick()
            with (
                patch("utils.security_monitor.lxc_guest_available", return_value=False),
                patch.object(m, "admission", side_effect=BlockingIOError),
                self.assertRaises(BlockingIOError),
            ):
                m.tick()
            self.assertTrue(m.retirement_pending)
            self.assertEqual(m.history(status="observed")["total"], 0)
            self.assertFalse(m.retirement_pending)
            self.assertEqual(
                m.history(section="processes", status="last observed")["total"], 2
            )

    def test_guest_loss_before_commit_retires_history_and_discards_batch(self):
        manager = self.monitor
        self.data["accounts"] = [sample("guest-user")]
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
        self.data["accounts"] = [sample("uncommitted")]
        with patch(
            "utils.security_monitor.lxc_guest_available", side_effect=[True, False]
        ):
            self.scan()
        self.assertFalse(manager.inventory)
        self.assertFalse(manager.record_ids)
        self.assertEqual(manager.history(status="observed")["total"], 0)
        [account] = manager.history(section="accounts")["items"]
        self.assertEqual(
            (account["key"], account["status"]), ("guest-user", "last observed")
        )
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.data["accounts"] = [sample("guest-user")]
            manager.tick()
            self.assertEqual(
                manager.history(section="accounts", status="observed")["total"], 1
            )

    def test_guest_scope_retirement_retries_after_backup_hold(self):
        manager = self.monitor
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
        with (
            patch("utils.security_monitor.lxc_guest_available", return_value=False),
            patch.object(manager, "admission", side_effect=BlockingIOError),
            self.assertRaises(BlockingIOError),
        ):
            manager.tick()
        self.assertFalse(manager.inventory)
        self.assertFalse(manager.watch_guest)
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            manager.tick()
            for status in ("observed", "last observed"):
                self.assertEqual(
                    manager.history(section="processes", status=status)["total"], 1
                )

    def test_scope_consent_is_revision_bound_and_legacy_policy_remains_readable(self):
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
        self.assertTrue(self.create().policy.lxc_guest)
        with self.monitor.store.transaction() as db:
            saved = json.loads(
                db.execute("SELECT value FROM metadata WHERE key='policy'").fetchone()[
                    0
                ]
            )
            self.assertNotIn("lxc_guest", saved)
            # A pre-scope controller writes a fresh revision without knowing the
            # new metadata key. Consent must expire rather than follow the edit.
            db.execute(
                "UPDATE metadata SET value=? WHERE key='revision'", (str(uuid4()),)
            )
        self.assertFalse(self.create().policy.lxc_guest)

    def test_provider_dns_only_by_current_explicit_network_consent(self):
        for name in PRESETS:
            self.assertFalse(parse_policy({"profile": name}).provider_dns)
        for name in ("enhanced", "standard"):
            self.assertTrue(
                parse_policy({"profile": name, "provider_dns": True}).provider_dns
            )
        for name in ("disabled", "minimal", "custom"):
            with self.assertRaises(ValueError):
                parse_policy({"profile": name, "provider_dns": True})
        with self.assertRaises(ValueError):
            parse_policy({"profile": "standard", "provider_dns": 1})
        self.configure(provider_dns=True)
        self.assertTrue(self.create().policy.provider_dns)
        self.scan()
        with patch("utils.security_monitor.burst_events", return_value=[]) as explain:
            self.scan()
        self.assertTrue(explain.call_args.args[0]["_security_provider_dns"])
        with self.monitor.store.transaction() as db:
            saved = json.loads(
                db.execute("SELECT value FROM metadata WHERE key='policy'").fetchone()[
                    0
                ]
            )
            self.assertNotIn("provider_dns", saved)
            db.execute(
                "UPDATE metadata SET value=? WHERE key='revision'", (str(uuid4()),)
            )
        self.assertFalse(self.create().policy.provider_dns)

    def test_invalid_revisions_cannot_grant_optional_scope(self):
        self.configure()
        store = self.monitor.store
        for revision in (None, "", "not-a-revision", "initial"):
            with self.subTest(revision=revision):
                with store.transaction(loading=True) as db:
                    db.execute(
                        "UPDATE metadata SET value=? WHERE key='revision'", (revision,)
                    )
                    db.execute(
                        "DELETE FROM metadata WHERE key IN ('provider_dns_revision','lxc_guest_revision')"
                    )
                policy = self.create().policy
                self.assertFalse(policy.provider_dns or policy.lxc_guest)
                with store.transaction(loading=True) as db:
                    db.executemany(
                        "INSERT INTO metadata VALUES(?,?)",
                        [
                            (k, revision)
                            for k in ("lxc_guest_revision", "provider_dns_revision")
                        ],
                    )
                policy = self.create().policy
                self.assertFalse(policy.provider_dns or policy.lxc_guest)

    def test_revocation_between_two_readers_prevents_second_lookup(self):
        from utils import security_pool

        self.configure(provider_dns=True)
        self.scan()

        def check(config, *_):
            config = {**config, "puid": 1000, "pgid": 1000}
            with (
                patch.object(security_pool, "os", Mock(geteuid=Mock(return_value=0))),
                patch.object(
                    security_pool.subprocess, "run", return_value=Mock(stdout=b"[]")
                ) as reader,
            ):
                security_pool.run_reader(config, {"resolve": True})
                self.configure(provider_dns=False)
                with self.assertRaises(PermissionError):
                    security_pool.run_reader(config, {"names": ["news.example"]})
                reader.assert_called_once()
            return []

        with patch("utils.security_monitor.burst_events", side_effect=check) as run:
            self.scan()
        run.assert_called_once()

    def test_policy_revocation_during_collection_prevents_provider_lookup(self):
        self.configure(provider_dns=True)
        self.scan()

        def revoked(*args):
            self.configure(provider_dns=False)
            return {
                "network": self.data["network"],
                "coverage": {"network": "Available"},
                "_complete": {"network": True},
            }

        self.collector.collect.side_effect = revoked
        with patch("utils.security_monitor.burst_events") as explain:
            self.scan()
        explain.assert_not_called()
        self.assertFalse(self.monitor.policy.provider_dns)

    def test_disabled_and_presets(self):
        self.scan()
        self.assertFalse(self.root.exists())
        self.assertEqual(self.monitor.overview()["health"]["state"], "disabled")
        self.collector.collect.assert_not_called()
        for key, value in PRESETS.items():
            self.assertEqual(parse_policy({"profile": key}), value)
        for data in (
            {"profile": "standard", "audit": True},
            {"processes_sec": 1},
            {"sensor": True},
            {"audit": "false"},
            {"profile": "custom", "integrity_sec": 299},
        ):
            with self.assertRaises(ValueError):
                parse_policy(data)

    def test_no_viewer_required_and_shutdown(self):
        m = self.create(threaded=True)
        m.configure(PRESETS["minimal"], "operator")

        def wait(condition):
            end = time.monotonic() + 5
            while not condition() and time.monotonic() < end:
                time.sleep(0.01)
            self.assertTrue(condition())

        wait(lambda: bool(m.health["last_scan"]))
        self.assertEqual(m.history(section="network")["total"], 0)
        self.assertTrue(m.action("scan_network", "operator")["network"])
        m.auth = lambda: False
        m.wake.set()
        wait(lambda: m.health["state"] == "suspended")
        with m.lock:
            self.assertTrue(m.suspended)
            self.assertFalse(m.inventory)
        m.configure(PRESETS["disabled"], "operator")
        wait(lambda: m.worker is None)
        self.collector.close.assert_called()

    def test_history_counts_filters_and_restart(self):
        self.configure()
        self.scan()
        self.scan()
        self.assertEqual(
            self.monitor.history(section="network")["items"][0]["count"], 2
        )
        self.data["network"] = [
            sample(
                "new-inode",
                direction="listener",
                endpoint="0.0.0.0",
                port=8000,
                protocol="TCP",
            )
        ]
        self.scan()
        self.assertEqual(self.monitor.overview()["counts"]["high"], 1)
        self.assertEqual(self.monitor.history(rule="listener-widened")["total"], 1)
        self.assertEqual(
            self.monitor.history(section="network", service="Example", q="0.0.0.0")[
                "total"
            ],
            1,
        )
        self.assertEqual(self.monitor.history(q="' OR 1=1")["total"], 0)
        self.assertEqual(
            self.monitor.history(section="network", since=int(time.time()) + 100)[
                "total"
            ],
            0,
        )
        self.assertEqual(
            len(self.monitor.history(section="network", offset=1, limit=1)["items"]), 1
        )
        self.monitor.configure(PRESETS["disabled"], "operator")
        restarted = self.create()
        self.assertFalse(restarted.policy.enabled)
        self.assertEqual(restarted.history(section="network")["total"], 2)
        self.assertEqual(restarted.installation_id, self.monitor.installation_id)
        restarted.action("purge", "operator")
        self.assertEqual(restarted.history()["total"], 0)

    def startup_samples(self):
        stamp = int(time.time())
        config = dict(
            puid=1001, pgid=1001, app=dict(process_name="Example", enabled=True)
        )
        managed = {}
        self.monitor.inputs = lambda *_: (config, managed.copy())
        self.collector.collect.side_effect = lambda sections, *_: {
            **{s: deepcopy(self.data.get(s, [])) for s in sections},
            "coverage": {s: "Available" for s in sections},
            "_complete": {s: True for s in sections},
        }
        controller = sample(
            "1000:2:30", pid=2, start_ticks=30, ownership="controller", service="DUMB"
        )
        app = sample(
            "1000:3:40",
            pid=3,
            start_ticks=40,
            started=stamp - 1,
            ownership="unrecognized",
            service="Unrecognized",
            executable="example",
            image_id="a" * 16,
            user=1001,
            group=1001,
            capabilities="0000",
            parent=2,
            rule="unknown-process",
            severity="low",
            context="Initial owner unavailable.",
        )
        helper = dict(
            app,
            key="1000:4:50",
            pid=4,
            parent=3,
            start_ticks=50,
            executable="helper",
            image_id="b" * 16,
        )
        listener = sample(
            app["key"] + ":TCP:123",
            service="Unrecognized",
            pid=3,
            start_ticks=40,
            protocol="TCP",
            direction="listener",
            endpoint="0.0.0.0",
            port=8080,
            rule="unexpected-listener",
            severity="medium",
            user=1001,
        )
        peer = dict(
            listener,
            key=helper["key"] + ":TCP:789",
            pid=4,
            start_ticks=50,
            endpoint="192.0.2.1",
            port=443,
            direction="outbound",
            rule="unknown-public-peer",
        )
        self.data["processes"] = [controller, app, helper]
        self.data["network"] = [listener, peer]

        def register():
            managed[3] = dict(
                managed_service=True,
                process_obj=Mock(pid=3, returncode=None),
                start_time=stamp + 1,
                name="Example",
            )
            app.update(ownership="managed", service="Example", rule="", severity="info")
            helper.update(
                ownership="helper", service="Example", rule="", severity="info"
            )
            self.data["network"] = [
                dict(
                    listener,
                    service="Example",
                    severity="high",
                    rule="administrative-bind",
                )
            ]

        return stamp, register, managed, config

    def probe_sample(self, paired, *, complete=True, duplicate=False, **changes):
        listener = sample(
            key="100:30:50:TCP:701",
            direction="listener",
            protocol="TCP",
            state="LISTEN",
            endpoint="127.0.0.1",
            port=41000,
            local_address="127.0.0.1",
            local_port=41000,
            pid=30,
            start_ticks=50,
            user=1001,
            group=1001,
            image_id="native",
            managed_socket=True,
            infinidysk_native=True,
        )
        if paired:
            listener.update(ffprobe_match="same_sample", context="Direct probe")
        else:
            listener.update(
                rule="unexpected-listener", severity="medium", listener_unpaired=True
            )
        listener.update(changes)
        self.collector.collect.side_effect = lambda *_: {
            "network": [listener, listener] if duplicate else [listener],
            "_complete": {"network": complete},
        }
        self.scan()

    def test_adjacent_probe_context_never_suppresses_or_changes_review(self):
        self.configure(notify="medium", history_days=0)
        m = self.monitor
        stamp = int(time.time())
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.probe_sample(False)
            [original] = m.overview()["findings"]
            m.action("acknowledge", "operator", original["id"])
            clock.return_value += 2
            self.probe_sample(True)
            [linked] = m.history(section="findings")["items"]
            self.assertEqual(linked["ffprobe_match"], "next_sample")
            self.assertEqual(linked["ffprobe_at"], stamp + 2)
            self.assertEqual(linked["status"], "acknowledged")
            for field in (
                "id",
                "key",
                "rule",
                "severity",
                "count",
                "first_seen",
                "last_seen",
            ):
                self.assertEqual(linked[field], original[field])
            m.action("resolve", "operator", linked["id"])
            clock.return_value += 2
            self.probe_sample(False)
            [new] = m.overview()["findings"]
            self.assertNotEqual(new["id"], original["id"])
            self.assertEqual(new["ffprobe_match"], "previous_sample")
            self.assertEqual(new["ffprobe_at"], stamp + 2)
            self.assertEqual(new["rule"], "unexpected-listener")
            self.assertEqual(new["status"], "open")
            self.assertEqual(self.notify.call_count, 2)
            self.assertNotIn("ffprobe_match", m.inventory["network"][0])

    def test_probe_correlation_rejects_ambiguous_or_stale_identity(self):
        self.configure()
        stamp = int(time.time())
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            for variant in (
                dict(key="100:30:50:TCP:702"),
                dict(start_ticks=51),
                dict(pid=31),
                dict(port=41001, local_port=41001),
                dict(user=1010),
                dict(group=1030),
                dict(image_id="other"),
                dict(service="Other"),
                dict(managed_socket=False),
                dict(infinidysk_native=False),
                dict(duplicate=True),
                dict(complete=False),
                dict(local_address="0.0.0.0", endpoint="0.0.0.0"),
            ):
                with self.subTest(variant=variant):
                    self.probe_sample(False)
                    clock.return_value += 2
                    self.probe_sample(True, **variant)
                    [item] = self.monitor.overview()["findings"]
                    self.assertNotIn("ffprobe_match", item)
                    clock.return_value += 2
            self.probe_sample(False)
            clock.return_value += 13
            self.probe_sample(True)
            self.assertNotIn("ffprobe_match", self.monitor.overview()["findings"][0])
            self.monitor.samples["network"] = (
                clock.return_value,
                time.monotonic() - 1,
                True,
            )
            clock.return_value += 2
            self.probe_sample(False)
            self.assertNotIn("ffprobe_match", self.monitor.overview()["findings"][0])

    def test_probe_correlation_uses_only_committed_consecutive_samples(self):
        self.configure()
        m = self.monitor
        stamp = int(time.time())
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.probe_sample(False)
            clock.return_value += 2
            with (
                patch.object(m, "_expire", side_effect=sqlite3.OperationalError),
                self.assertRaises(sqlite3.OperationalError),
            ):
                self.probe_sample(True)
            self.assertNotIn("ffprobe_match", m.overview()["findings"][0])
            self.assertTrue(m.inventory["network"][0]["listener_unpaired"])
            self.probe_sample(True, complete=False)
            clock.return_value += 2
            self.probe_sample(False)
            clock.return_value += 2
            self.probe_sample(True, complete=False)
            self.assertNotIn("ffprobe_match", m.overview()["findings"][0])
            clock.return_value += 2
            self.probe_sample(True)
            m.configure(PRESETS["disabled"], "operator")
            self.configure()
            clock.return_value += 2
            self.probe_sample(False)
            self.assertNotIn("ffprobe_match", m.overview()["findings"][0])

    def test_partial_registration_requires_two_positive_socket_samples(self):
        for change in (
            "same",
            "peer",
            "user",
            "parent",
            "missing",
            "unverified",
            "reused",
            "late",
        ):
            with self.subTest(change=change):
                self.configure(history_days=0)
                self.monitor.action("purge", "operator")
                stamp, register, _, _ = self.startup_samples()
                listener = self.data["network"][0]
                listener.update(
                    local_address="0.0.0.0",
                    local_port=8080,
                    state="LISTEN",
                    verified_socket=True,
                )
                collect = self.collector.collect.side_effect

                def partial(*args):
                    result = collect(*args)
                    result["_complete"].update(processes=False, network=False)
                    return result

                self.collector.collect.side_effect = partial
                with patch(
                    "utils.security_monitor.time.time", return_value=stamp
                ) as clock:
                    self.scan()
                    register()
                    current = self.data["network"][0]
                    current["managed_socket"] = True
                    if change == "peer":
                        current["port"] += 1
                    if change == "user":
                        current["user"] = 0
                    if change == "parent":
                        self.data["processes"][1]["parent"] = 1
                    if change == "missing":
                        self.data["network"] = []
                    if change == "unverified":
                        current.pop("verified_socket")
                    if change == "reused":
                        current["key"] = "1000:3:40:TCP:789"
                    clock.return_value += 40 if change == "late" else 2
                    self.scan()
                    [item] = self.monitor.history(
                        rule="unexpected-listener", section="findings"
                    )["items"]
                    self.assertEqual(item["service"], "Unrecognized")
                    self.assertEqual(item["status"], "open")
                    if change == "same":
                        self.assertEqual(item["registration_service"], "Example")
                        self.assertEqual(item["registration_evidence"], "same_socket")
                    else:
                        self.assertNotIn("registration_service", item)

    def test_evidence_totals_do_not_extrapolate_from_the_preview(self):
        self.configure()
        m = self.monitor
        self.data["network"][0].update(rule="administrative-bind", severity="high")
        self.scan()
        with m.store.transaction() as db:
            for i in range(65):
                m.store.add(
                    db,
                    "findings",
                    sample(str(i), severity="medium", rule="connection-burst"),
                    int(time.time()),
                    "open",
                )
        view = m.overview()
        self.assertEqual(len(view["findings"]), 50)
        self.assertTrue(
            all(r["observation_state"] == "event" for r in view["findings"])
        )
        [current] = view["current_findings"]
        self.assertEqual(current["rule"], "administrative-bind")
        self.assertEqual(
            view["evidence_counts"],
            dict(
                current=1,
                historical=0,
                event=65,
                unknown=0,
                total=66,
                assessed=66,
                truncated=False,
            ),
        )
        m.action("acknowledge", "operator", current["id"])
        self.assertEqual(m.overview()["current_findings"][0]["status"], "acknowledged")
        self.data["network"] = []
        self.scan()
        view = m.overview()
        self.assertEqual(view["current_findings"], [])
        self.assertEqual(view["evidence_counts"]["historical"], 1)
        with m.store.transaction() as db:
            for i in range(1000):
                m.store.add(
                    db,
                    "findings",
                    sample(str(i), severity="medium", rule="other"),
                    int(time.time()),
                    "open",
                )
        counts = m.overview()["evidence_counts"]
        self.assertEqual(counts["total"], 1066)
        self.assertEqual(counts["assessed"], 1000)
        self.assertEqual(counts["unknown"], 1000)
        self.assertTrue(counts["truncated"])

    def test_registration_annotates_not_rewrites_or_clears_findings(self):
        self.configure(sensitivity="strict", notify="medium")
        m = self.monitor
        stamp, register, _, _ = self.startup_samples()
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            initial = m.history(section="findings", service="Unrecognized")["items"]
            self.assertEqual(len(initial), 4)
            m.action("acknowledge", "operator", initial[0]["id"])
            m.action("resolve", "operator", initial[1]["id"])
            self.notify.assert_called_once_with("medium")
            before = m.history(section="findings", service="Unrecognized")["items"]
            register()
            clock.return_value = stamp + 2
            self.scan()
            after = m.history(section="findings", service="Unrecognized")["items"]
            self.assertEqual(len(after), 4)
            for a, b in zip(before, after):
                for k in (
                    "id",
                    "key",
                    "rule",
                    "service",
                    "count",
                    "first_seen",
                    "last_seen",
                    "status",
                    "severity",
                    "evidence_key",
                ):
                    self.assertEqual(a[k], b[k], k)
                self.assertEqual(b["registration_service"], "Example")
                self.assertEqual(b["registration_at"], stamp + 2)
                self.assertEqual(
                    b["registration_ownership"],
                    "managed" if a["pid"] == 3 else "helper",
                )
                self.assertIn("Later matched", b["context"])
                self.assertEqual(b["observation_state"], "historical")
                if a["rule"] == "unknown-process":
                    self.assertIn("Initial owner unavailable", b["context"])
            [exposure] = m.history(section="findings", rule="administrative-bind")[
                "items"
            ]
            self.assertEqual(exposure["observation_state"], "current")
            self.assertNotIn("registration_service", exposure)
            self.assertEqual(self.notify.call_count, 2)
            self.notify.assert_called_with("high")
            self.assertEqual(
                m.history(section="findings", q="Later matched")["total"], 4
            )
            self.assertFalse(m.history(section="network", q="Later matched")["total"])
            self.assertFalse(m.history(section="processes", q="Later matched")["total"])
            self.assertEqual(
                self.create().history(section="findings", q="Later matched")["total"], 4
            )

    def test_registration_retains_ended_sockets_across_short_wait_without_activity(
        self,
    ):
        self.configure(history_days=0)
        stamp, register, _, _ = self.startup_samples()
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            self.data["network"] = []
            clock.return_value += 1
            self.scan()
            register()
            clock.return_value += 2
            self.scan()
            rows = self.monitor.history(section="findings", service="Unrecognized")[
                "items"
            ]
            self.assertEqual(len(rows), 2)
            self.assertTrue(
                all(row["registration_service"] == "Example" for row in rows)
            )
            self.assertEqual(self.monitor.history(section="network")["total"], 0)
            self.assertEqual(self.monitor.overview()["counts"]["medium"], 2)

    def test_registration_never_matches_changed_incomplete_or_ambiguous_evidence(self):
        m = self.monitor
        for case in (
            "reused pid",
            "different boot",
            "user",
            "group",
            "image",
            "parent",
            "missing image",
            "exited",
            "wrong pid",
            "helper launch",
            "old launch",
            "future launch",
            "disabled",
            "ambiguous",
            "late",
            "backwards",
            "partial before",
            "partial after",
            "partial network",
            "masked rule",
            "unscoped",
            "reset",
            "restart",
        ):
            with self.subTest(case=case):
                self.configure(history_days=0)
                m.action("purge", "operator")
                stamp, register, managed, config = self.startup_samples()
                parent, app, helper = self.data["processes"]
                if case == "missing image":
                    app.pop("image_id")
                if case == "unscoped":
                    app["guest_process"] = app["key"]
                collect = self.collector.collect.side_effect
                incomplete = {"processes"} if case == "partial before" else set()

                def inspect(sections, *args):
                    data = collect(sections, *args)
                    data["_complete"].update({k: False for k in incomplete})
                    return data

                self.collector.collect.side_effect = inspect
                with patch(
                    "utils.security_monitor.time.time", return_value=stamp
                ) as clock:
                    self.scan()
                    self.assertEqual(m.history(section="findings")["total"], 2)
                    register()
                    entry = managed[3]
                    if case == "reused pid":
                        app.update(key="1000:3:60", start_ticks=60)
                    if case == "different boot":
                        app["key"] = "2000:3:40"
                    if case == "user":
                        app["user"] = 0
                    if case == "group":
                        app["group"] = 1002
                    if case == "image":
                        app["image_id"] = "c" * 16
                    if case == "parent":
                        parent.update(key="1000:2:31", start_ticks=31)
                    if case == "exited":
                        entry["process_obj"].returncode = 0
                    if case == "wrong pid":
                        entry["process_obj"].pid = 99
                    if case == "helper launch":
                        entry["managed_service"] = False
                    if case == "old launch":
                        entry["start_time"] = stamp - 60
                    if case == "future launch":
                        entry["start_time"] = stamp + 60
                    if case == "disabled":
                        config["app"]["enabled"] = False
                    if case == "ambiguous":
                        config["other"] = config["app"].copy()
                    if case == "partial after":
                        incomplete.add("processes")
                    if case == "partial network":
                        incomplete.add("network")
                    if case == "masked rule":
                        app.update(rule="unexpected-identity", severity="high")
                    if case == "reset":
                        m.action("reset_baseline", "operator")
                    if case == "restart":
                        m = self.monitor = self.create()
                        m.inputs = lambda *_: (config, managed)
                    clock.return_value = stamp + (
                        {"late": 36, "backwards": -1}.get(case, 2)
                    )
                    self.scan()
                    rows = m.history(section="findings", service="Unrecognized")[
                        "items"
                    ]
                    self.assertEqual(len(rows), 2)
                    self.assertFalse(any("registration_at" in row for row in rows))

    def test_receipt_limit_preserves_all_findings_without_truncating_live_evidence(
        self,
    ):
        from utils import security_registration

        self.configure(history_days=0)
        m = self.monitor
        stamp, register, _, _ = self.startup_samples()
        with (
            patch("utils.security_monitor.time.time", return_value=stamp) as clock,
            patch.object(security_registration, "_LIMIT", 1),
        ):
            self.scan()
            self.assertEqual(len(m.registrations), 1)
            self.assertEqual(len(m.overview()["inventory"]["network"]), 2)
            register()
            clock.return_value += 2
            self.scan()
            self.assertEqual(
                m.history(section="findings", service="Unrecognized")["total"], 2
            )
            self.assertEqual(
                m.history(section="findings", q="Later matched")["total"], 1
            )

    def test_registration_reset_waits_for_database_commit(self):
        self.configure()
        m = self.monitor
        self.startup_samples()
        self.scan()
        before = (deepcopy(m.inventory), m.due.copy(), m.registrations.copy())
        self.assertTrue(before[2])
        m.wake.clear()
        act = m.store.act

        def refuse(db, *args):
            act(db, *args)
            db.set_authorizer(
                lambda op, name, *_: (
                    sqlite3.SQLITE_DENY
                    if op == sqlite3.SQLITE_TRANSACTION and name == "COMMIT"
                    else sqlite3.SQLITE_OK
                )
            )

        with (
            patch.object(m.store, "act", side_effect=refuse),
            self.assertRaises(sqlite3.DatabaseError),
        ):
            m.action("reset_baseline", "operator")
        self.assertEqual(m.registrations, before[2])
        self.assertEqual(m.inventory, before[0])
        self.assertEqual(m.due, before[1])
        self.assertFalse(m.wake.is_set())
        self.assertTrue(m.overview()["baseline"]["count"])
        m.action("reset_baseline", "operator")
        self.assertFalse(m.registrations)
        self.assertNotIn("network", m.inventory)
        self.assertFalse(m.due)
        self.assertTrue(m.wake.is_set())

    def network_tick(self):
        self.monitor.due["network"] = 0
        self.monitor.due["processes"] = time.monotonic() + 60
        self.monitor.tick()

    def test_registration_follows_unchanged_socket_on_network_only_ticks(self):
        self.configure(history_days=0)
        m = self.monitor
        stamp, register, _, _ = self.startup_samples()
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            clock.return_value += 1
            self.network_tick()
            self.assertNotIn("processes", self.collector.collect.call_args.args[0])
            self.data["network"].pop()
            clock.return_value += 1
            self.network_tick()
            register()
            clock.return_value += 2
            self.scan()
            rows = m.history(section="findings", service="Unrecognized")["items"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                sorted((r["count"], r["last_seen"]) for r in rows),
                [(2, stamp + 1), (3, stamp + 2)],
            )
            self.assertTrue(
                all(r.get("registration_service") == "Example" for r in rows)
            )

    def test_registration_network_only_rejects_changed_replaced_or_ambiguous_evidence(
        self,
    ):
        m = self.monitor
        for case in (
            "changed",
            "replaced",
            "duplicate",
            "incomplete",
            "returned",
            "expired",
            "rewound",
        ):
            with self.subTest(case=case):
                self.configure(history_days=0)
                m.action("purge", "operator")
                stamp, register, _, _ = self.startup_samples()
                self.data["network"] = self.data["network"][:1]
                with patch(
                    "utils.security_monitor.time.time", return_value=stamp
                ) as clock:
                    self.scan()
                    [initial] = m.history(section="findings")["items"]
                    if case == "changed":
                        self.data["network"][0]["port"] = 9090
                    if case == "replaced":
                        m.action("resolve", "operator", initial["id"])
                    if case == "duplicate":
                        self.data["network"] *= 2
                    if case == "incomplete":
                        collect = self.collector.collect.side_effect

                        def partial(sections, *args):
                            value = collect(sections, *args)
                            if "processes" not in sections:
                                value["_complete"]["network"] = False
                            return value

                        self.collector.collect.side_effect = partial
                    if case == "returned":
                        row = self.data["network"].pop()
                        clock.return_value += 1
                        self.network_tick()
                        self.data["network"].append(row)
                    clock.return_value = stamp + {"expired": 32, "rewound": -1}.get(
                        case, 2
                    )
                    self.network_tick()
                    register()
                    clock.return_value = stamp + (37 if case == "expired" else 4)
                    self.scan()
                    self.assertEqual(
                        m.history(section="findings", q="Later matched")["total"], 0
                    )

    def test_unflagged_peer_does_not_reuse_pending_registration(self):
        self.configure(history_days=0)
        stamp, register, _, _ = self.startup_samples()
        peer = self.data["network"][1]
        peer.update(key="1000:4:50:UDP:789", protocol="UDP", scope="public")
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            peer.update(endpoint="127.0.0.1", scope="host-local", severity="info")
            peer.pop("rule")
            clock.return_value += 1
            self.scan()
            clock.return_value += 1
            self.network_tick()
            self.assertNotIn(
                peer["key"],
                {p.evidence_key for p in self.monitor.registrations.values()},
            )
            register()
            clock.return_value += 1
            self.scan()
            [original] = self.monitor.history(
                section="findings", rule="unknown-public-peer"
            )["items"]
            self.assertNotIn("registration_service", original)
            self.assertEqual(original["last_seen"], stamp)

    def test_registration_network_renewal_requires_committed_scheduled_sample(self):
        self.configure(history_days=0)
        m = self.monitor
        stamp, register, _, _ = self.startup_samples()
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            original = m.registrations.copy()
            clock.return_value += 1
            m.action("scan_network", "operator")
            self.assertEqual(m.registrations, original)
            with (
                patch.object(m, "_expire", side_effect=sqlite3.OperationalError),
                self.assertRaises(sqlite3.OperationalError),
            ):
                self.network_tick()
            self.assertEqual(m.registrations, original)
            self.assertTrue(
                all(r["count"] == 1 for r in m.history(section="findings")["items"])
            )
            self.network_tick()
            self.assertNotEqual(m.registrations, original)
            register()
            clock.return_value += 2
            self.scan()
            self.assertEqual(
                m.history(section="findings", q="Later matched")["total"], 2
            )

    def test_failed_registration_commit_preserves_originals_and_retries(self):
        self.configure(history_days=0)
        m = self.monitor
        stamp, register, _, _ = self.startup_samples()
        with patch("utils.security_monitor.time.time", return_value=stamp) as clock:
            self.scan()
            register()
            clock.return_value += 2
            with (
                patch.object(m, "_expire", side_effect=sqlite3.OperationalError),
                self.assertRaises(sqlite3.OperationalError),
            ):
                self.scan()
            self.assertEqual(
                m.history(section="findings", q="Later matched")["total"], 0
            )
            self.scan()
            self.assertEqual(
                m.history(section="findings", q="Later matched")["total"], 2
            )

    def test_evidence_recency_is_independent_of_operator_review_and_history(self):
        m = self.monitor
        self.configure(history_days=0)
        self.data["network"][0].update(rule="unexpected-listener", severity="medium")
        self.scan()
        [finding] = m.overview()["findings"]
        self.assertEqual(finding["observation_state"], "current")
        self.assertGreater(finding["observation_at"], 0)
        self.assertEqual(m.history(section="network")["total"], 0)
        m.action("acknowledge", "operator", finding["id"])
        self.data["network"] = []
        self.scan()
        [old] = m.history(section="findings")["items"]
        self.assertEqual(
            (old["observation_state"], old["status"]), ("historical", "acknowledged")
        )
        self.assertEqual(m.overview()["findings"], [old])
        m.action("resolve", "operator", old["id"])
        self.assertFalse(m.overview()["findings"])
        self.assertEqual(
            m.history(section="findings")["items"][0]["observation_state"], "historical"
        )
        m = self.create()
        self.assertEqual(
            m.history(section="findings")["items"][0]["observation_state"], "unknown"
        )

    def test_absence_requires_fresh_comparable_coverage(self):
        self.configure()
        m = self.monitor
        row = self.data["network"][0]
        row.update(rule="unexpected-listener", severity="medium")
        self.scan()

        def state():
            return m.overview()["findings"][0]["observation_state"]

        self.assertEqual(state(), "current")
        with patch(
            "utils.security_monitor.time.monotonic", return_value=time.monotonic() + 600
        ):
            self.assertEqual(state(), "unknown")
        self.collector.collect.side_effect = None
        self.collector.collect.return_value = {
            "network": [],
            "coverage": {"network": "Partial: truncated"},
        }
        self.scan()
        self.assertEqual(state(), "unknown")
        self.collector.collect.return_value = {
            "network": [dict(row, service="Other", rule="")],
            "coverage": {"network": "Available"},
        }
        self.scan()
        self.assertEqual(state(), "historical")
        self.configure(network_sec=0)
        self.assertEqual(state(), "unknown")
        m.configure(PRESETS["disabled"], "operator")
        self.assertEqual(state(), "unknown")

    def _controller_mismatch(self, *, baseline_changed):
        return sample(
            "DUMB:main.py",
            service="DUMB",
            path="main.py",
            state="present",
            rule="controller-package-mismatch",
            severity="high",
            package_state="mismatch",
            baseline="a" * 64,
            fingerprint=("b" if baseline_changed else "a") * 64,
            baseline_changed=baseline_changed,
        )

    def test_controller_package_and_baseline_findings_have_separate_decisions(self):
        self.configure(notify="high")
        monitor = self.monitor
        self.data["integrity"] = [self._controller_mismatch(baseline_changed=True)]
        self.scan()
        package_rule = "controller-package-mismatch"
        saved_rule = "executable-integrity"

        def findings():
            results = monitor.history(section="findings")
            self.assertEqual(results["total"], 2)
            return {row["rule"]: row for row in results["items"]}

        both = findings()
        self.assertEqual(set(both), {package_rule, saved_rule})
        self.assertNotEqual(both[package_rule]["id"], both[saved_rule]["id"])
        self.assertEqual(monitor.history(section="integrity")["total"], 1)
        for row in both.values():
            self.assertEqual(row["evidence_key"], "DUMB:main.py")
            self.assertEqual(row["observation_state"], "current")
            self.assertEqual(row["severity"], "high")
        self.notify.assert_called_once_with("high")
        monitor.action("acknowledge", "operator", both[saved_rule]["id"])
        monitor.action(
            "suppress", "operator", both[saved_rule]["id"], "Reviewed baseline", 1
        )
        self.scan()
        after = findings()
        self.assertEqual(
            (after[saved_rule]["count"], after[saved_rule]["status"]),
            (1, "acknowledged"),
        )
        self.assertEqual(
            (after[package_rule]["count"], after[package_rule]["status"]), (2, "open")
        )
        monitor.action(
            "suppress", "operator", both[package_rule]["id"], "Reviewed package", 1
        )
        exceptions = monitor.history(section="exceptions")
        self.assertEqual(exceptions["total"], 2)
        self.assertEqual({row["rule"] for row in exceptions["items"]}, set(both))

    def test_excepted_package_does_not_mask_new_saved_baseline_warning(self):
        self.configure(history_days=0, notify="high")
        monitor = self.monitor
        self.data["integrity"] = [self._controller_mismatch(baseline_changed=False)]
        self.scan()
        [package] = monitor.history(section="findings")["items"]
        monitor.action("suppress", "operator", package["id"], "Reviewed package", 1)
        self.notify.reset_mock()
        self.data["integrity"] = [self._controller_mismatch(baseline_changed=True)]
        self.scan()
        [saved] = monitor.history(section="findings", rule="executable-integrity")[
            "items"
        ]
        self.assertEqual(saved["status"], "open")
        self.assertEqual(saved["severity"], "high")
        self.assertEqual(saved["observation_state"], "current")
        self.assertEqual(monitor.history(section="integrity")["total"], 0)
        self.notify.assert_called_once_with("high")

    def test_unavailable_target_is_not_a_cleared_condition(self):
        self.configure()
        m = self.monitor
        self.data["integrity"] = [
            sample("config", state="present", rule="unsafe-mode", severity="high")
        ]
        self.scan()
        self.data["integrity"] = [
            sample("config", state="present", rule="settings-changed", severity="low")
        ]
        self.scan()
        self.assertEqual(m.overview()["findings"][0]["observation_state"], "unknown")
        self.data["integrity"] = [sample("config", state="unavailable")]
        self.scan()
        self.assertEqual(m.overview()["findings"][0]["observation_state"], "unknown")
        self.data["integrity"] = [sample("config", state="present")]
        self.scan()
        self.assertEqual(m.overview()["findings"][0]["observation_state"], "historical")
        self.data["integrity"] = []
        self.scan()
        self.assertEqual(m.overview()["findings"][0]["observation_state"], "unknown")

    def test_guest_evidence_does_not_become_historical_on_narrowing(self):
        m = self.monitor
        self.data["network"] = [
            sample(
                service="LXC guest",
                guest_process="1:7:42",
                direction="listener",
                port=1234,
                endpoint="127.0.0.1",
                rule="unexpected-listener",
                severity="medium",
            )
        ]
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True)
            self.scan()
            self.assertEqual(
                m.overview()["findings"][0]["observation_state"], "current"
            )
            self.configure(lxc_guest=False)
            self.data["network"] = []
            self.scan()
            self.assertEqual(
                m.overview()["findings"][0]["observation_state"], "unknown"
            )

    def test_operational_conditions_follow_committed_network_samples_only(self):
        from utils.security_socket_health import CLOSE_WAIT_SECONDS

        self.configure(network_sec=10, notify="medium")
        m = self.monitor
        self.collector.collect.side_effect = None

        def tick(at, complete=True):
            self.collector.collect.return_value = {
                "network": [
                    sample(
                        "1:20:30:TCP:40",
                        start_ticks=30,
                        pid=20,
                        protocol="TCP",
                        user=1000,
                        local_address="127.0.0.1",
                        local_port=21000,
                        endpoint="192.0.2.10",
                        port=443,
                        state="CLOSE_WAIT",
                    )
                ],
                "coverage": {"network": "Available"},
                "_complete": {"network": complete},
            }
            with patch("time.monotonic", return_value=at):
                self.scan()
                return m.overview()["operational"]

        self.assertEqual(tick(0)["state"], "warming_up")
        for i in range(10, CLOSE_WAIT_SECONDS, 10):
            self.assertEqual(tick(i)["items"], [])
        with (
            patch.object(m.store, "prune", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            tick(600)
        self.assertFalse(m.socket_health.signals)
        self.assertEqual(m.history(rule="socket-health")["total"], 0)
        [hint] = tick(600)["items"]
        self.assertEqual(
            (hint["kind"], hint["seconds"], hint["count"]), ("close_wait", 600, 1)
        )
        self.assertNotIn("192.0.2.", repr(hint))
        self.assertEqual(tick(610)["items"][0]["seconds"], 610)
        history = m.history(section="network", rule="socket-health")
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["items"][0]["severity"], "info")
        self.assertFalse(m.overview()["findings"])
        self.notify.assert_not_called()
        with patch("time.monotonic", return_value=630):
            self.assertEqual(m.overview()["operational"]["state"], "unavailable")
        self.assertEqual(tick(630)["state"], "warming_up")
        self.assertEqual(tick(640, False)["state"], "unavailable")
        self.assertEqual(tick(650)["state"], "warming_up")
        m.configure(PRESETS["disabled"], "operator")
        self.assertEqual(
            m.overview()["operational"], {"state": "unavailable", "items": []}
        )

    def test_verified_wait_survives_unrelated_partial_coverage_and_a_late_wake(self):
        self.configure(network_sec=2)
        m = self.monitor
        socket = sample(
            "1:20:30:TCP:40",
            pid=20,
            start_ticks=30,
            user=1000,
            protocol="TCP",
            local_address="127.0.0.1",
            local_port=21000,
            endpoint="192.0.2.10",
            port=443,
            state="CLOSE_WAIT",
            verified_socket=True,
        )

        def scan(at, complete=True):
            self.collector.collect.side_effect = lambda *_: {
                "network": [socket],
                "_complete": {"network": complete},
            }
            with patch("time.monotonic", return_value=at):
                self.scan()
                return m.overview()["operational"]

        for t in range(0, 300, 2):
            self.assertFalse(scan(t, t % 60 != 0)["items"])
        # Miss the deadline by one second. Neither count the gap nor lose
        # the previously credited duration of this exact socket.
        self.assertFalse(scan(303)["items"])
        for t in range(305, 605, 2):
            self.assertFalse(scan(t, t % 60 != 5)["items"])
        result = scan(605, False)
        self.assertTrue(result["partial"])
        self.assertFalse(result["churn_available"])
        self.assertEqual(result["items"][0]["seconds"], 600)
        self.assertEqual(scan(607)["items"][0]["seconds"], 602)
        self.assertEqual(m.history(section="network", rule="socket-health")["total"], 1)
        socket["state"] = "ESTABLISHED"
        self.assertFalse(scan(609)["items"])
        socket["state"] = "CLOSE_WAIT"
        self.assertFalse(scan(611)["items"])

    def test_recovery_from_partial_network_is_not_a_burst_from_zero(self):
        self.configure(notify="medium")
        m = self.monitor
        listener = self.data["network"][0]
        full = [listener] + [
            sample(
                str(i),
                scope="public",
                direction="outbound",
                endpoint="192.0.2.1",
                port=443,
            )
            for i in range(50)
        ]

        def poll(rows, complete=True):
            self.collector.collect.side_effect = None
            self.collector.collect.return_value = {
                "network": rows,
                "coverage": {"network": "Partial: sampled owned sockets only"},
                "_complete": {"network": complete},
            }
            self.scan()

        poll(full)
        poll([listener], False)
        poll(full)
        self.assertEqual(m.history(rule="connection-burst")["total"], 0)
        self.notify.assert_not_called()
        poll([listener])
        poll(full)
        self.assertEqual(m.history(rule="connection-burst")["total"], 1)
        self.notify.assert_called_once_with("medium")

    def test_burst_activity_and_finding_review_follow_provider_evidence(self):
        from tests.test_security_providers import CONFIG, sample as sockets

        self.configure(notify="medium")
        m = self.monitor
        m.inputs = lambda *_: (dict(CONFIG), {})

        def capture(sections, *_):
            return {
                "network": [
                    sample(str(i), **row) for i, row in enumerate(self.data["network"])
                ],
                "coverage": {"network": "Available"},
                "_complete": {"network": True},
            }

        self.collector.collect.side_effect = capture
        self.data["network"] = sockets(10)
        self.scan()
        self.data["network"] = sockets(50)
        with patch(
            "utils.security_bursts._pool", return_value=[["192.0.2.1", 563, 60, 50]]
        ):
            self.scan()
        self.notify.assert_not_called()
        self.assertEqual(m.history(section="network", rule="provider-pool")["total"], 1)
        self.assertEqual(
            m.history(section="findings", rule="connection-burst")["total"], 0
        )
        self.assertEqual(len(m.overview()["inventory"]["network"]), 51)
        self.data["network"] = sockets(10)
        self.scan()
        self.data["network"] = sockets(50)
        with patch("utils.security_bursts._pool", return_value=[[None, 563, 60, 50]]):
            self.scan()
        self.notify.assert_called_once_with("medium")
        [event] = m.history(section="findings", rule="connection-burst")["items"]
        self.assertEqual(event["observation_state"], "event")
        self.assertNotIn("observation_at", event)
        self.assertIn("60", event["context"])
        self.assertNotIn("_complete", m.action("scan_network", "operator"))
        self.assertNotIn("observation_state", m.history(section="network")["items"][0])

    def test_finding_lifecycle_expiry_and_notification_threshold(self):
        self.configure(notify="high")
        self.data["posture"] = [sample(rule="unsafe", severity="high")]
        self.scan()
        self.scan()
        self.notify.assert_called_once_with("high")
        record = self.monitor.overview()["findings"][0]
        self.assertEqual(record["count"], 2)

        def action(name, **args):
            self.monitor.action(name, "operator", record["id"], **args)

        action("acknowledge")
        self.assertEqual(
            self.monitor.overview()["findings"][0]["status"], "acknowledged"
        )
        self.data["posture"][0]["severity"] = "critical"
        self.scan()
        self.notify.assert_called_with("critical")
        self.assertEqual(self.monitor.overview()["findings"][0]["status"], "open")
        action("resolve")
        self.assertFalse(self.monitor.overview()["findings"])
        action("reopen")
        with self.assertRaises(ValueError):
            action("suppress")
        action("suppress", reason="during maintenance", hours=1)
        self.data["posture"].append(
            sample("second", service="Other", rule="unsafe", severity="high")
        )
        self.scan()
        self.assertEqual(
            self.monitor.history(section="findings", service="Example")["items"][0][
                "count"
            ],
            3,
        )
        self.assertEqual(
            self.monitor.history(section="findings", service="Other")["total"], 1
        )
        with self.monitor.store.transaction() as db:
            self.monitor.store.prune(db, self.monitor.policy, int(time.time()) + 3602)
        self.assertEqual(self.monitor.history(section="exceptions")["total"], 0)

    def test_guest_process_generation_scopes_exceptions_and_listener_rules(self):
        self.configure(notify="medium")
        m = self.monitor

        def listener(generation, endpoint, inode):
            return sample(
                f"{generation}:TCP:{inode}",
                guest_process=generation,
                service="LXC guest",
                pid=21,
                start_ticks=int(generation.split(":")[-1]),
                direction="listener",
                protocol="TCP",
                port=1234,
                endpoint=endpoint,
                rule="unexpected-listener",
                severity="medium",
            )

        self.data["network"] = [listener("10:21:1", "127.0.0.1", 1)]
        self.scan()
        first = m.history(rule="unexpected-listener", section="findings")["items"][0]
        m.action("suppress", "operator", first["id"], reason="expected", hours=2)
        exception = m.history(section="exceptions")["items"][0]
        self.assertEqual(exception["guest_process"], "10:21:1")
        self.assertEqual(exception["pid"], 21)
        self.notify.reset_mock()
        self.scan()
        self.notify.assert_not_called()
        # Same label and recycled PID, but a different process generation.
        self.data["network"] = [listener("10:21:2", "0.0.0.0", 2)]
        self.scan()
        self.notify.assert_called_once_with("medium")
        self.assertEqual(m.history(rule="listener-widened")["total"], 0)
        self.assertEqual(
            m.history(section="findings", rule="unexpected-listener")["total"], 2
        )
        self.data["network"] = [listener("10:21:2", "127.0.0.1", 3)]
        self.scan()
        self.data["network"] = [listener("10:21:2", "0.0.0.0", 4)]
        self.scan()
        self.assertEqual(m.history(rule="listener-widened")["total"], 1)

    def test_hash_reference_outlives_behavior_reset_and_restart(self):
        self.configure()
        self.data["integrity"] = [sample("test", baseline="abc")]
        self.scan()
        self.assertGreater(self.monitor.overview()["baseline"]["count"], 0)
        self.monitor.action("reset_baseline", "operator")
        self.assertEqual(self.monitor.overview()["baseline"]["count"], 0)
        self.configure(history_days=0)
        restarted = self.create()
        restarted.tick()
        self.assertEqual(
            self.collector.collect.call_args.args[-1]["integrity"][0]["baseline"], "abc"
        )
        self.assertEqual(restarted.history(section="network")["total"], 0)

    def test_storage_retention_and_pressure_prioritize_findings(self):
        self.configure(max_mb=10)
        store = self.monitor.store
        now = int(time.time())
        with store.transaction() as db:
            store.add(db, "findings", sample(), now)
            store.add(db, "audit", sample(), now - 100 * 86400)
            for idx in range(1250):
                store.add(db, "network", sample(str(idx), summary="x" * 10000), now)
            store.prune(db, self.monitor.policy, now)
        self.assertLessEqual(store.path.stat().st_size, 10 * 1024 * 1024)
        self.assertGreater(store.evicted, 0)
        self.assertEqual(self.monitor.history(section="findings")["total"], 1)
        self.assertEqual(self.monitor.history(section="audit")["total"], 1)
        self.assertEqual(store.path.stat().st_mode & 0o077, 0)

    def test_unsafe_or_corrupt_storage_not_adopted(self):
        self.root.symlink_to(self.root.parent)
        with self.assertRaises(OSError):
            self.create()
        self.root.unlink()
        self.root.mkdir(mode=0o700)
        path = self.monitor.store.path
        path.write_text("not a database")
        path.chmod(0o600)
        with self.assertRaises(sqlite3.Error):
            self.create()
        self.assertEqual(path.read_text(), "not a database")

    def test_audit_failure_burst_and_bounded_queue(self):
        self.configure()
        for _ in range(520):
            self.monitor.enqueue(
                audit_row("login", "rejected", actor="invalid@example.invalid")
            )
        self.assertEqual(self.monitor.health["dropped"], 8)
        self.scan()
        self.assertNotIn("@", json.dumps(self.monitor.history()))
        self.assertEqual(
            self.monitor.history(section="findings", rule="repeated-signin-failure")[
                "total"
            ],
            1,
        )

    def test_external_sensor_scope_replay_and_offline(self):
        self.configure(sensors=True)
        self.scan()
        monitor = self.monitor
        self.assertIn("offline", monitor.overview()["health"]["sensor_state"])
        event = SensorEvent(
            installation_id=monitor.installation_id,
            event_id=str(uuid4()),
            timestamp=int(time.time()),
            kind="advisory",
            service="Example",
            severity="high",
            indicator="CVE-2026-12345",
        )
        for changes in (
            {"installation_id": str(uuid4())},
            {"service": "other"},
            {"timestamp": 0},
            {"indicator": "private data"},
        ):
            with self.assertRaises(ValueError):
                monitor.sensor(event.model_copy(update=changes))
        monitor.sensor(event)
        self.assertEqual(monitor.overview()["health"]["sensor_state"], "current")
        with self.assertRaises(ValueError):
            monitor.sensor(event)
        self.assertEqual(monitor.history(section="intelligence")["total"], 1)
        for _ in range(120):
            monitor.rate.append(time.monotonic())
        with self.assertRaises(BlockingIOError):
            monitor.sensor(event)
        self.configure(sensors=False)
        with self.assertRaises(SensorDisabled):
            monitor.sensor(event)

    def test_read_only_auth_and_sensor_dependencies(self):
        from utils.security_monitor import _auth_enabled

        missing = self.root.parent / "missing.json"
        with patch.dict(os.environ, DUMB_AUTH_CONFIG_PATH=str(missing)):
            self.assertFalse(_auth_enabled())
            self.assertFalse(missing.exists())
        with self.assertRaises(ValueError):
            parse_policy({"profile": "custom", "sensors": True})
        with self.assertRaises(ValueError):
            parse_policy({})

    def test_queued_disable_survives_writer_failure(self):
        self.configure()
        self.monitor.suspended = True
        with patch.object(
            self.monitor.store,
            "transaction",
            side_effect=sqlite3.OperationalError("locked"),
        ):
            self.monitor.record_suspension(audit_row("disable_auth", "accepted"))
        self.assertEqual(len(self.monitor.queue), 1)
        self.assertTrue(self.monitor.wake.is_set())
        self.monitor._drain()
        self.assertFalse(self.monitor.queue)
        self.assertEqual(
            self.monitor.history(section="audit", q="disable_auth")["total"], 1
        )

    def test_suspension_and_pending_admin_action(self):
        self.configure()
        self.monitor.enqueue(audit_row("restart_service", "accepted", actor="operator"))
        self.configure()
        self.monitor.suspended = True
        self.monitor.record_suspension(
            audit_row("disable_auth", "accepted", actor="operator")
        )
        operations = {
            r["operation"] for r in self.monitor.history(section="audit")["items"]
        }
        self.assertTrue({"restart_service", "disable_auth"} <= operations)

    def test_auth_suspension_retries_guest_retirement_without_audit_or_resume(self):
        manager = self.monitor
        with patch("utils.security_monitor.lxc_guest_available", return_value=True):
            self.configure(lxc_guest=True, audit=False)
            self.data["accounts"] = [sample("guest-user")]
            self.scan()
        manager.auth = lambda: False
        self.assertFalse(manager.queue)
        self.collector.collect.reset_mock()
        attempts = []

        def end_iteration(_seconds):
            attempts.append((manager.health["state"], manager.retirement_pending))
            if len(attempts) >= 3:
                manager.stop.set()

        with (
            patch.object(manager.wake, "wait", side_effect=end_iteration),
            patch.object(
                manager,
                "admission",
                side_effect=[BlockingIOError, nullcontext(), nullcontext()],
            ),
            patch.object(
                manager.store, "prune", side_effect=[sqlite3.OperationalError, None]
            ),
        ):
            manager._run()
        self.assertEqual(
            attempts, [("paused", True), ("degraded", True), ("suspended", False)]
        )
        self.assertTrue(manager.suspended)
        self.collector.collect.assert_not_called()
        self.assertFalse(manager.inventory)
        self.assertEqual(manager.history(status="observed")["total"], 0)
        self.assertEqual(
            manager.history(section="accounts", status="last observed")["total"], 1
        )

    def test_drain_at_shutdown_and_auth_suspension(self):
        self.configure()
        self.monitor.enqueue(audit_row("restart_service", "accepted", actor="operator"))
        self.monitor.close()
        self.assertEqual(
            self.monitor.history(section="audit", q="restart_service")["total"], 1
        )
        other = self.create()
        other.enqueue(audit_row("stop_service", "accepted", actor="operator"))
        other.auth = lambda: False
        Monitor._schedule(other)
        deadline = time.monotonic() + 5
        while other.health["state"] != "suspended" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(other.health["state"], "suspended")
        self.assertEqual(other.history(section="audit", q="stop_service")["total"], 1)

    def test_config_flush_notifies_only_after_commit(self):
        self.configure(notify="high")
        for _ in range(5):
            self.monitor.enqueue(audit_row("login", "rejected"))
        self.configure(notify="high", network_sec=12)
        self.notify.assert_called_once_with("high")
        self.assertEqual(self.monitor.history(section="audit", q="login")["total"], 5)
        for _ in range(5):
            self.monitor.enqueue(audit_row("login", "rejected"))
        self.configure(notify="off")
        self.notify.assert_called_once()

    def test_failed_scan_retries_watch_and_queued_audit(self):
        self.data["integrity"] = [sample("config", state="present", signature="known")]
        self.configure()
        self.scan()
        self.monitor.enqueue(audit_row("update_config", "accepted"))
        self.collector.files_changed.return_value = True
        self.monitor.next_watch_check = 0
        self.collector.committed.reset_mock()
        with patch.object(self.monitor, "admission", side_effect=BlockingIOError):
            with self.assertRaises(BlockingIOError):
                self.monitor.tick()
        self.collector.files_changed.return_value = False
        with patch.object(
            self.monitor.store, "prune", side_effect=sqlite3.OperationalError
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.monitor.tick()
        self.monitor.tick()
        self.assertIn("integrity", self.collector.collect.call_args.args[0])
        self.collector.committed.assert_called_once_with()
        self.assertFalse(self.monitor.watch_pending)
        self.assertEqual(
            self.monitor.history(section="audit", q="update_config")["total"], 1
        )

    def test_partial_inventory_does_not_replace_comparison_reference(self):
        self.configure()
        self.data["accounts"] = [sample("passwd:user"), sample("group:admin")]
        self.data["integrity"] = [sample("config", state="present", signature="known")]
        self.scan()
        self.collector.collect.side_effect = None
        self.collector.collect.return_value = {
            "accounts": [sample("passwd:user")],
            "integrity": [sample("config", state="unavailable")],
            "coverage": {
                "accounts": "Partial: group unavailable",
                "integrity": "Partial: some targets unavailable",
            },
        }
        self.scan()
        self.assertEqual(len(self.monitor.inventory["accounts"]), 1)
        self.assertEqual(self.monitor.inventory["integrity"][0]["state"], "unavailable")
        durable = self.create()
        for m in (durable, self.monitor):
            self.assertEqual(len(m.reference["accounts"]), 2)
            self.assertEqual(m.reference["integrity"][0]["signature"], "known")

    def test_stale_manager_cannot_mutate_replaced_storage(self):
        from utils.security_history import StorageChanged

        self.configure()
        stale = self.create()
        self.configure(network_sec=17)
        with self.assertRaises(StorageChanged):
            stale.configure(PRESETS["minimal"], "operator")
        old_id = self.monitor.installation_id
        self.root.rename(self.root.with_name("original"))
        replacement = self.create()
        replacement.configure(PRESETS["standard"], "operator")
        self.assertNotEqual(old_id, replacement.installation_id)
        with self.assertRaises(StorageChanged):
            self.monitor.action("purge", "operator", expected_installation_id=old_id)
        self.assertGreater(replacement.history()["total"], 0)

    def test_manual_scan_cannot_outlive_its_authorization(self):
        from utils.security_history import StorageChanged

        self.configure()
        for action in ("purge", "disable", "revoke"):
            self.monitor.auth = lambda: True
            self.configure()

            def during_scan(*args):
                if action == "purge":
                    self.monitor.action("purge", "operator")
                elif action == "disable":
                    self.monitor.configure(PRESETS["disabled"], "operator")
                else:
                    self.monitor.auth = lambda: False
                return {"network": [sample()]}

            self.collector.collect.side_effect = during_scan
            self.monitor.next_manual_scan = 0
            with self.assertRaises(StorageChanged):
                self.monitor.action("scan_network", "operator")

    def test_rejection_budget_and_aggregation_protect_admin_history(self):
        self.configure()
        m = self.monitor
        for _ in range(250):
            m.enqueue(
                audit_row("login", "rejected", actor="unverified", provider="unknown")
            )
        m.enqueue(
            audit_row("update_config", "accepted", actor="operator", provider="local")
        )
        self.scan()
        records = m.history(section="audit", status="unverified")
        self.assertEqual(sum(row["count"] for row in records["items"]), 128)
        self.assertLessEqual(records["total"], 2)
        self.assertEqual(m.health["dropped"], 122)
        now = int(time.time())
        with m.store.transaction() as db:
            for n in range(400):
                m.store.audit(
                    db,
                    audit_row("reject" + str(n), "rejected", provider="unknown"),
                    now,
                )
            m.store.prune(db, m.policy, now)
        self.assertEqual(m.history(section="audit", status="unverified")["total"], 256)
        self.assertEqual(m.history(section="audit", q="update_config")["total"], 1)

    def test_first_configuration_failure_is_retryable_without_reinitializing_foreign_data(
        self,
    ):
        from utils.security_history import StorageChanged

        store = self.monitor.store
        with patch.object(store, "prune", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.configure()
        self.assertFalse(self.root.exists())
        self.assertFalse(list(self.root.parent.glob(".security-init-*")))
        self.assertIsNone(self.monitor.installation_id)
        self.assertFalse(self.monitor.policy.enabled)
        self.configure()
        self.assertEqual(self.create().installation_id, self.monitor.installation_id)
        with store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
        with self.assertRaises(StorageChanged):
            with type(store)(self.root).transaction():
                self.fail("Never adopt existing state at first use")

    def test_abandoned_first_write_is_protected_but_not_an_active_installation(self):
        from threading import Event
        from utils import security_storage_marker as marker, user_management

        # Simulate process loss after SQLite commit and before publication.
        code = """import os,sys
from contextlib import nullcontext
from unittest.mock import patch
from utils.security_monitor import Monitor
from utils.security_policy import PRESETS
m=Monitor(sys.argv[1],admission=nullcontext)
with patch("utils.security_history.os.fsync",side_effect=lambda fd:os._exit(17)):
    m.configure(PRESETS["standard"],"operator")
"""
        import subprocess, sys

        result = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.root)], timeout=30, check=False
        )
        self.assertEqual(result.returncode, 17)
        (residue,) = self.root.parent.glob(".security-init-*")
        self.assertTrue((residue / marker.PENDING_MARKER).exists())
        with patch.object(marker, "_relocated", Event()):
            ok, error = user_management.chown_startup_directory(
                str(self.root.parent),
                os.geteuid(),
                os.getegid(),
                controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
            )
            self.assertTrue(ok, error)
            self.assertFalse(marker.relocated())
            restarted = self.create()
            self.assertFalse(restarted.policy.enabled)
            restarted.configure(PRESETS["standard"], "operator")
            self.assertTrue(restarted.installation_id)
        self.assertTrue((residue / "history.sqlite3").is_file())

    def test_parent_sync_failure_keeps_the_verified_published_policy(self):
        sync = os.fsync

        def fail_parent(fd):
            if os.path.samestat(os.fstat(fd), self.root.parent.stat()):
                raise OSError("parent sync unavailable")
            sync(fd)

        with patch("utils.security_history.os.fsync", side_effect=fail_parent):
            self.configure()
            snapshot = self.monitor.overview()
            self.assertTrue(snapshot["health"]["storage_sync_pending"])
            self.assertTrue(snapshot["settings"]["audit"])
        self.assertFalse(self.monitor.overview()["health"]["storage_sync_pending"])
        self.monitor.configure(
            PRESETS["minimal"],
            "operator",
            expected_installation_id=snapshot["installation_id"],
            expected_revision=snapshot["revision"],
        )
        self.assertEqual(self.create().policy.profile, "minimal")

    def test_pinned_identity_refuses_missing_and_different_stores(self):
        from utils.security_history import StorageChanged

        self.configure()
        with patch.dict(
            os.environ, DUMB_SECURITY_EXPECTED_INSTALLATION_ID=str(uuid4())
        ):
            with self.assertRaises(StorageChanged):
                self.create()
        with patch.dict(
            os.environ,
            DUMB_SECURITY_EXPECTED_INSTALLATION_ID=self.monitor.installation_id,
        ):
            self.assertEqual(
                self.create().installation_id, self.monitor.installation_id
            )
            self.root.rename(self.root.with_name("missing"))
            with self.assertRaises(StorageChanged):
                self.create()
            self.assertFalse(self.root.exists())

    def test_rejection_eviction_stops_at_the_hard_limit(self):
        self.configure(max_mb=10)
        store = self.monitor.store
        now = int(time.time())
        with store.transaction() as db:
            store.add(db, "findings", sample(), now)
            store.audit(db, audit_row("login", "rejected", provider="unknown"), now)
            with patch.object(
                store,
                "size",
                side_effect=lambda con: (
                    11
                    if con.execute(
                        "SELECT 1 FROM records WHERE status='unverified'"
                    ).fetchone()
                    else 9.8
                )
                * 1024
                * 1024,
            ):
                store.prune(db, self.monitor.policy, now)
        self.assertEqual(self.monitor.history(section="findings")["total"], 1)

    def test_initialization_never_overwrites_a_destination_created_during_commit(self):
        def replace(*_):
            self.root.mkdir()
            (self.root / "foreign").write_text("preserve")

        with patch.object(self.monitor.store, "prune", side_effect=replace):
            with self.assertRaises(OSError):
                self.configure()
        self.assertEqual((self.root / "foreign").read_text(), "preserve")
        self.assertFalse(list(self.root.parent.glob(".security-init-*")))
        self.assertFalse(self.monitor.policy.enabled)

    def test_relocated_enabled_store_is_preserved_before_controller_dispatch(self):
        from threading import Event
        from utils import security_storage_marker as marker, user_management
        from utils.security_history import StorageChanged

        self.configure()
        original = self.monitor.store.path.read_bytes()
        moved = self.root.with_name("notice-preferences")
        self.root.rename(moved)
        with patch.object(marker, "_relocated", Event()):
            ok, error = user_management.chown_startup_directory(
                str(self.root.parent),
                os.geteuid(),
                os.getegid(),
                controller_owned_entries=user_management.CONTROLLER_OWNED_CONFIG_ENTRIES,
            )
            self.assertTrue(ok, error)
            self.assertTrue(marker.relocated())
            with self.assertRaises(StorageChanged):
                self.monitor.store.load()
        self.assertEqual((moved / self.monitor.store.path.name).read_bytes(), original)
        self.assertFalse(self.root.exists())

    def test_missing_store_is_not_recreated_and_relocated_marker_blocks_boot(self):
        from utils.security_history import StorageChanged

        self.configure()
        self.root.rename(self.root.with_name("moved"))
        with self.assertRaises(StorageChanged):
            self.monitor.overview()
        self.assertFalse(self.root.exists())
        with patch("utils.security_history.relocated", return_value=True):
            with self.assertRaises(StorageChanged):
                self.create()
        self.assertFalse(self.root.exists())

    def test_failed_scope_backs_off_then_relinks_successful_integrity(self):
        self.data["integrity"] = [sample("target", state="present", signature="same")]
        self.configure()
        self.scan()
        m = self.monitor
        previous = m.history(section="integrity")["items"][0]
        normal = self.collector.collect.side_effect
        self.collector.collect.side_effect = lambda *_: {
            "integrity": [],
            "coverage": {"integrity": "Unavailable: local mount scope unknown"},
        }
        m.watch_pending = True
        m.tick()
        self.assertEqual(m.health["state"], "degraded")
        self.assertTrue(m.watch_pending)
        self.collector.collect.reset_mock()
        m.tick()
        self.collector.collect.assert_not_called()
        m.integrity_retry = time.monotonic() - 1
        self.collector.collect.side_effect = normal
        m.tick()
        self.assertEqual(m.health["state"], "monitoring")
        updated = m.history(section="integrity")
        self.assertEqual(updated["total"], 1)
        self.assertEqual(updated["items"][0]["id"], previous["id"])
        self.assertEqual(updated["items"][0]["count"], 2)

    def test_search_uses_displayed_values(self):
        self.configure()
        self.data["processes"] = [sample(summary='Café "A"')]
        self.scan()
        self.assertEqual(
            self.monitor.history(section="processes", q='Café "A"')["total"], 1
        )
        self.assertEqual(self.monitor.history(q=r"\u00e9")["total"], 0)

    def test_admission_and_config_audit_context(self):
        import asyncio
        from types import SimpleNamespace
        from utils.security_audit import audit_request
        from api.routers.config import handle_service_config, ServiceConfigRequest

        self.configure()
        request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(security=self.monitor)),
            url=SimpleNamespace(path="/config/service-config"),
            method="POST",
            scope={},
        )

        async def reject(*_):
            return SimpleNamespace(status_code=409)

        asyncio.run(audit_request(request, reject))
        request.scope["route"] = SimpleNamespace(name="handle_service_config")
        from fastapi import HTTPException

        for updates in ({}, {"updates": {"private": "not-recorded"}}):

            async def rejected_config(*_):
                with patch(
                    "api.routers.config.find_service_config", return_value=(None, None)
                ):
                    with self.assertRaises(HTTPException):
                        await handle_service_config(
                            ServiceConfigRequest(service_name="Example", **updates),
                            logger=Mock(),
                            current_user="operator",
                        )
                return SimpleNamespace(status_code=404)

            asyncio.run(audit_request(request, rejected_config))
        self.scan()
        rows = self.monitor.history(section="audit")
        self.assertNotIn("not-recorded", json.dumps(rows))
        self.assertTrue(
            {"admission", "read_service_config", "write_service_config"}
            <= {r["operation"] for r in rows["items"] if r["outcome"] == "rejected"}
        )

    def test_api_privacy(self):
        environment = patch.dict(
            os.environ, DUMB_AUTH_CONFIG_PATH=str(self.root.parent / "users.json")
        )
        environment.start()
        self.addCleanup(environment.stop)
        from fastapi import FastAPI
        from api.routers.security import security_router
        from tests.test_notice_preferences_api import AsgiClient
        from utils.auth_config import AuthConfigManager, User
        from utils.auth import create_access_token

        from utils.security_audit import audit_request
        from utils.dependencies import get_optional_current_user
        from fastapi import Depends

        app = FastAPI()
        app.state.security = self.monitor
        app.middleware("http")(audit_request)

        @app.post("/process/audit-proof")
        def audit_proof(user=Depends(get_optional_current_user)):
            return {"ok": bool(user)}

        app.include_router(security_router, prefix="/security")
        client = AsgiClient(app)
        root = "/security/"
        self.assertFalse(client.get(root + "status").json()["available"])
        self.assertEqual(client.get(root + "overview").status_code, 403)
        self.assertEqual(
            client.request(
                "PUT", root + "settings", json={"profile": "standard"}
            ).status_code,
            403,
        )
        auth = AuthConfigManager()
        auth.config.enabled = True
        auth.config.mode = "hybrid"
        auth.config.oidc = {"enabled": True, "allowed_groups": []}
        auth.config.users = [User(username="operator", password="unused-fixture-hash")]
        auth.save_config()
        self.assertEqual(client.get(root + "overview").status_code, 401)
        headers = {"Authorization": "Bearer " + create_access_token("operator")}
        oidc = {
            "Authorization": "Bearer "
            + create_access_token("operator", provider="oidc")
        }
        for h in (headers, oidc):
            response = client.get(root + "overview", headers=h)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("no-store", response.headers["cache-control"])
        invalid = client.request(
            "PUT",
            root + "settings",
            json={"untrusted": "private data"},
            headers=headers,
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("private data", invalid.text)
        self.assertEqual(
            client.request(
                "POST", root + "history", headers=headers, content="x" * 17000
            ).status_code,
            413,
        )
        self.assertEqual(
            client.request(
                "PUT",
                root + "settings",
                headers=headers,
                json={
                    "expected_installation_id": "",
                    "expected_revision": "initial",
                    "settings": {"profile": "standard"},
                },
            ).status_code,
            200,
        )
        snapshot = client.get(root + "overview", headers=headers).json()
        self.assertTrue(snapshot["installation_id"])
        self.assertNotEqual(snapshot["revision"], "initial")
        update = {
            "expected_installation_id": snapshot["installation_id"],
            "expected_revision": snapshot["revision"],
            "settings": {"profile": "standard"},
        }
        self.assertEqual(
            client.request(
                "PUT", root + "settings", headers=headers, json=update
            ).status_code,
            200,
        )
        self.assertEqual(
            client.request(
                "PUT", root + "settings", headers=headers, json=update
            ).status_code,
            409,
        )
        self.assertEqual(
            client.request(
                "POST", root + "action", headers=headers, json={"action": "purge"}
            ).status_code,
            422,
        )
        self.assertEqual(
            client.request(
                "POST",
                root + "action",
                headers=headers,
                json={"action": "purge", "expected_installation_id": str(uuid4())},
            ).status_code,
            409,
        )
        self.data["network"][0].update(rule="unexpected-listener", severity="medium")
        self.scan()
        overview = client.get(root + "overview", headers=headers).json()
        self.assertEqual(overview["findings"][0]["observation_state"], "current")
        self.assertNotIn("_complete", overview)
        self.data["network"] = []
        self.scan()
        history = client.request(
            "POST",
            root + "history",
            headers=oidc,
            json={
                "section": "findings",
                "rule": "unexpected-listener",
                "status": "open",
            },
        )
        self.assertEqual(history.status_code, 200)
        self.assertIn("no-store", history.headers["cache-control"])
        [prior] = history.json()["items"]
        self.assertEqual(prior["observation_state"], "historical")
        self.assertEqual(prior["status"], "open")
        self.assertEqual(prior["id"], overview["findings"][0]["id"])
        for h in (headers, oidc):
            self.assertEqual(
                client.request("POST", "/process/audit-proof", headers=h).status_code,
                200,
            )
        self.monitor.tick()
        actors = {
            (r["actor"], r["provider"])
            for r in self.monitor.history(section="audit", q="audit_proof")["items"]
        }
        self.assertIn(("operator", "local"), actors)
        masked = next(actor for actor, provider in actors if provider == "oidc")
        self.assertTrue(masked.startswith("identity-"))
        self.assertNotIn("operator", masked)
        event = dict(
            installation_id=self.monitor.installation_id,
            event_id=str(uuid4()),
            timestamp=int(time.time()),
            kind="heartbeat",
            service="Example",
            severity="info",
        )
        self.configure(sensors=True)
        self.scan()
        credential = uuid4().hex
        with patch("utils.security_monitor._SENSOR_TOKEN", credential):
            self.assertEqual(
                client.request(
                    "POST", root + "sensor", json=event, headers=headers
                ).status_code,
                401,
            )
            sensor = {"Authorization": "Bearer " + credential}
            self.assertEqual(
                client.get(root + "overview", headers=sensor).status_code, 401
            )
            self.assertEqual(
                client.request(
                    "POST", root + "sensor", json=event, headers=sensor
                ).status_code,
                200,
            )
            with patch.object(
                self.monitor.store, "transaction", side_effect=PermissionError
            ):
                self.assertEqual(
                    client.request(
                        "POST", root + "sensor", json=event, headers=sensor
                    ).status_code,
                    503,
                )
            self.configure(sensors=False)
            self.assertEqual(
                client.request(
                    "POST", root + "sensor", json=event, headers=sensor
                ).status_code,
                403,
            )
        auth.config.users[0].disabled = True
        auth.save_config()
        self.assertEqual(
            client.get(root + "overview", headers=headers).status_code, 401
        )
