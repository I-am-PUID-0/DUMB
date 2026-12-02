"""Owned temporary controls and deterministic native FUSE transactions."""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
import errno
import http.server
import json
import os
from pathlib import Path
import stat
import subprocess
import threading
import time
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import infinidysk_fuse_tuning as m


class TestPolicy:
    """A deterministic desired-value seam; production accepts native input only."""

    @classmethod
    def parse(cls, value):
        if value.get("source") == "native":
            return SimpleNamespace(source="native")
        desired = dict(
            zip(
                m.KEYS,
                (
                    value["read_ahead_kb"],
                    value["max_background"],
                    value["max_background"] * 3 // 4,
                ),
            )
        )
        return SimpleNamespace(source="fixed", desired=lambda: deepcopy(desired))


class Crash(BaseException):
    """A simulated abrupt process loss bypasses ordinary rollback handling."""


class MemoryJournal:
    def __init__(self):
        self.record = None
        self.saved = []
        self.locks = []
        self.fail = None

    @contextmanager
    def locked(self, writable):
        self.locks.append(writable)
        yield self

    def load(self):
        return deepcopy(self.record)

    def save(self, value):
        if self.fail and self.fail(value):
            self.fail = None
            raise Crash()
        self.record = deepcopy(value)
        self.saved.append(deepcopy(value))


class FakeControl:
    def __init__(self, backend, key):
        self.backend, self.key = backend, key
        self.pin = backend.generations[key]

    def recheck(self):
        m.require(
            self.pin == self.backend.generations[self.key],
            "Kernel control was replaced.",
        )

    def read(self):
        return self.backend.values[self.key]

    def write(self, value):
        self.recheck()
        self.backend.writes.append((self.key, value))
        callback = self.backend.before_write
        if callback:
            callback(self.key, value)
        self.backend.values[self.key] = value
        if self.backend.after_write:
            self.backend.after_write(self.key, value)


class FakeBackend:
    def __init__(self):
        self.identity = {
            "boot": "reserved-boot",
            "mount": 42,
            "native": 7,
            "namespace": 11,
        }
        self.values = dict(zip(m.KEYS, (128, 12, 9)))
        self.generations = dict.fromkeys(m.KEYS, 1)
        self.writes = []
        self.before_write = self.after_write = self.before_recheck = None
        self.missing = False
        self.source = None

    @contextmanager
    def observe(self, policy):
        if self.missing:
            raise m.Absent("Native process is absent.")
        captured = deepcopy(self.identity)

        def verify():
            if self.before_recheck:
                self.before_recheck()
            m.require(
                self.identity == captured, "Pinned process or mount identity changed."
            )

        yield m.Observation(
            captured,
            {key: FakeControl(self, key) for key in m.KEYS},
            verify,
            self.source,
        )


class FakeNativeSource:
    def __init__(self, readahead=5000, background=65):
        self.value = dict(
            fuse_max_readahead_kb=readahead,
            fuse_max_background=background,
            revision="11111111-1111-4111-8111-111111111111",
            restart_required=False,
        )
        self.calls = 0
        self.on_read = None

    def read(self):
        self.calls += 1
        if self.on_read:
            self.on_read(self.calls)
        return deepcopy(self.value)

    def verify(self, snapshot):
        m.require(self.read() == snapshot, "Native source changed.")


class TransactionTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.journal = MemoryJournal()
        self.policy = TestPolicy.parse(
            {
                "container_name": "media-stack",
                "read_ahead_kb": 4096,
                "max_background": 64,
            }
        )
        self.original = deepcopy(self.backend.values)

    def execute(self, action="apply"):
        return m.execute(action, self.policy, self.backend, self.journal)

    def test_check_is_read_only_and_absent_apply_creates_no_state(self):
        self.assertEqual(self.execute("check")["status"], "would_apply")
        self.assertEqual(self.journal.locks, [False])
        self.assertFalse(self.journal.saved)
        self.assertFalse(self.backend.writes)
        self.backend.missing = True
        self.journal.locks.clear()
        self.assertEqual(self.execute()["status"], "skipped")
        self.assertFalse(self.journal.locks)
        with self.assertRaises(m.Refused):
            self.execute("rollback")

    def test_all_originals_and_pins_are_saved_before_first_write(self):
        def before_write(key, value):
            self.assertEqual(self.journal.record["before"], self.original)
            self.assertEqual(self.journal.record["observation"], self.backend.identity)
            self.assertEqual(self.journal.record["pending"], key)

        self.backend.before_write = before_write
        self.assertEqual(self.execute()["status"], "applied")
        self.assertEqual(self.backend.values, self.policy.desired())
        writes = list(self.backend.writes)
        self.assertEqual(self.execute()["status"], "unchanged")
        self.assertEqual(self.backend.writes, writes)

    def test_intent_persistence_failure_prevents_all_writes(self):
        self.journal.fail = lambda value: True
        with self.assertRaises(Crash):
            self.execute()
        self.assertFalse(self.backend.writes)

    def test_operator_value_change_is_not_adopted_or_overwritten(self):
        self.execute()
        for value in (256, 128):
            with self.subTest(value=value):
                self.backend.values["read_ahead_kb"] = value
                count = len(self.backend.writes)
                with self.assertRaises(m.Refused):
                    self.execute()
                with self.assertRaises(m.Refused):
                    self.execute("rollback")
                self.assertEqual(len(self.backend.writes), count)

    def test_mount_identity_change_refuses_old_rollback_and_gets_a_new_baseline(self):
        self.execute()
        self.backend.identity["mount"] += 1
        self.backend.values = dict(zip(m.KEYS, (256, 16, 12)))
        count = len(self.backend.writes)
        with self.assertRaises(m.Refused):
            self.execute("rollback")
        self.assertEqual(len(self.backend.writes), count)
        self.execute()
        self.assertEqual(
            self.journal.record["before"], dict(zip(m.KEYS, (256, 16, 12)))
        )

    def test_policy_change_requires_rollback_before_retuning_same_mount(self):
        self.execute()
        self.policy = TestPolicy.parse(
            {
                "container_name": "media-stack",
                "read_ahead_kb": 8192,
                "max_background": 128,
            }
        )
        count = len(self.backend.writes)
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(len(self.backend.writes), count)
        self.execute("rollback")
        self.execute()
        self.assertEqual(self.backend.values, self.policy.desired())

    def test_replacement_or_process_drift_before_write_prevents_mutation(self):
        for kind in ("process", "control"):
            self.setUp()
            calls = [0]

            def drift():
                calls[0] += 1
                if calls[0] == 2:
                    if kind == "process":
                        self.backend.identity["native"] += 1
                    else:
                        self.backend.generations["read_ahead_kb"] += 1

            self.backend.before_recheck = drift
            with self.assertRaises(m.Refused):
                self.execute()
            self.assertFalse(self.backend.writes)

    def test_partial_failure_rolls_back_only_same_objects(self):
        def fail(key, value):
            if key == "max_background":
                raise OSError(errno.EIO, "reserved fixture failure")

        self.backend.before_write = fail
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(self.backend.values, self.original)
        self.assertEqual(self.journal.record["status"], "rolled_back")

    def test_replacement_after_first_write_never_writes_replacement_or_new_owner(self):
        def replace(key, value):
            self.backend.generations["read_ahead_kb"] += 1
            self.backend.identity["mount"] += 1

        self.backend.after_write = replace
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(self.backend.writes, [("read_ahead_kb", 4096)])
        self.assertEqual(self.journal.record["status"], "conflict")

    def test_interrupted_apply_resumes_only_recorded_before_or_desired(self):
        def crash(key, value):
            self.backend.after_write = None
            raise Crash()

        self.backend.after_write = crash
        with self.assertRaises(Crash):
            self.execute()
        self.assertEqual(self.journal.record["pending"], "read_ahead_kb")
        self.execute()
        self.assertEqual(self.backend.values, self.policy.desired())
        self.assertEqual(self.backend.writes.count(("read_ahead_kb", 4096)), 1)

    def test_interrupted_rollback_marker_survives_another_interruption(self):
        self.execute()

        def crash(key, value):
            if key == "max_background" and value == self.original[key]:
                self.backend.after_write = None
                raise Crash()

        self.backend.after_write = crash
        with self.assertRaises(Crash):
            self.execute("rollback")
        self.assertEqual(self.journal.record["rollback_pending"], "max_background")
        # The first reverse-order key already equals baseline; a second crash
        # while retiring that earlier key must retain the later pending proof.
        save = self.journal.save
        saves = [0]

        def interrupt_after_save(record):
            save(record)
            saves[0] += 1
            if saves[0] == 2:
                raise Crash()

        self.journal.save = interrupt_after_save
        try:
            with self.assertRaises(Crash):
                self.execute("rollback")
        finally:
            self.journal.save = save
        self.assertEqual(self.journal.record["rollback_pending"], "max_background")
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_lowering_background_orders_threshold_first_and_restores_reverse(self):
        self.backend.values = dict(zip(m.KEYS, (8192, 128, 96)))
        original = deepcopy(self.backend.values)
        self.execute()
        self.assertEqual(
            [key for key, _ in self.backend.writes],
            ["read_ahead_kb", "congestion_threshold", "max_background"],
        )
        self.execute("rollback")
        self.assertEqual(self.backend.values, original)

    def test_corrupted_receipt_cannot_select_arbitrary_leaf_or_unbounded_restore(self):
        self.execute()
        for field, value in [
            ("order", ["abort", "max_background", "read_ahead_kb"]),
            ("before", dict(zip(m.KEYS, (999999, 12, 9)))),
        ]:
            original = deepcopy(self.journal.record)
            self.journal.record[field] = value
            count = len(self.backend.writes)
            with self.assertRaises((m.Refused, KeyError)):
                self.execute("rollback")
            self.assertEqual(len(self.backend.writes), count)
            self.journal.record = original

    def native_policy(self):
        self.policy = TestPolicy.parse(
            {"container_name": "media-stack", "source": "native"}
        )
        self.backend.source = FakeNativeSource()
        return self.backend.source

    def test_native_source_retunes_same_mount_preserving_original_baseline(self):
        source = self.native_policy()
        with patch.object(m.os, "sysconf", return_value=65536):
            self.execute()
            first = deepcopy(self.backend.values)
            self.assertEqual(first, dict(zip(m.KEYS, (4928, 65, 48))))
            source.value.update(
                fuse_max_readahead_kb=8000,
                fuse_max_background=33,
                revision="22222222-2222-4222-8222-222222222222",
            )
            self.execute()
        self.assertEqual(self.journal.record["before"], self.original)
        self.assertEqual(self.journal.record["from"], first)
        self.assertEqual(self.backend.values["max_background"], 33)
        # Rollback must not need an API, readable auth or even a source object.
        self.backend.source = None
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_deployed_legacy_receipt_keeps_original_baseline_on_native_upgrade(self):
        self.execute()
        previous = deepcopy(self.backend.values)
        # The original deployed schema has neither retune progress field.
        self.journal.record.pop("from")
        self.journal.record.pop("rollback_completed")
        source = self.native_policy()
        source.value["fuse_max_background"] = 129
        self.execute()
        self.assertEqual(self.journal.record["before"], self.original)
        self.assertEqual(self.journal.record["from"], previous)
        self.backend.source = None
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_native_operator_change_blocks_retune_without_new_writes(self):
        source = self.native_policy()
        self.execute()
        self.backend.values["max_background"] += 1
        source.value["fuse_max_background"] = 128
        count = len(self.backend.writes)
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(len(self.backend.writes), count)
        self.assertEqual(self.journal.record["before"], self.original)

    def test_native_revision_change_before_first_write_never_applies_stale_values(self):
        source = self.native_policy()

        def change(call):
            if call == 2:
                source.value["revision"] = "22222222-2222-4222-8222-222222222222"

        source.on_read = change
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertFalse(self.backend.writes)
        self.assertEqual(self.backend.values, self.original)

    def test_native_refusal_preserves_exact_prior_applied_values_and_receipt(self):
        source = self.native_policy()
        self.execute()
        previous_values = deepcopy(self.backend.values)
        previous_receipt = deepcopy(self.journal.record)
        count = len(self.backend.writes)
        source.calls = 0
        source.value.update(
            fuse_max_readahead_kb=8000,
            fuse_max_background=129,
            revision="22222222-2222-4222-8222-222222222222",
        )

        def change(call):
            if call == 2:
                source.value["revision"] = "33333333-3333-4333-8333-333333333333"

        source.on_read = change
        with self.assertRaisesRegex(
            m.Refused, "prior applied values and receipt preserved"
        ):
            self.execute()
        self.assertEqual(self.backend.values, previous_values)
        self.assertEqual(self.journal.record, previous_receipt)
        self.assertEqual(len(self.backend.writes), count)

    def test_native_source_change_after_first_write_restores_original(self):
        source = self.native_policy()

        def change(_key, _value):
            source.value["fuse_max_background"] = 128

        self.backend.after_write = change
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(self.backend.values, self.original)
        self.assertEqual(self.journal.record["status"], "rolled_back")

    def test_interrupted_native_retune_resumes_from_previous_applied_values(self):
        source = self.native_policy()
        self.execute()
        first = deepcopy(self.backend.values)
        source.value.update(fuse_max_readahead_kb=8000, fuse_max_background=129)

        def crash(_key, _value):
            self.backend.after_write = None
            raise Crash()

        self.backend.after_write = crash
        with self.assertRaises(Crash):
            self.execute()
        self.assertEqual(self.journal.record["from"], first)
        self.assertEqual(self.journal.record["before"], self.original)
        self.execute()
        self.assertEqual(
            self.backend.values, m.normalize_native_projection(source.value)
        )
        self.backend.source = None
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_interrupted_retune_rejects_a_third_native_policy_without_writes(self):
        source = self.native_policy()
        self.execute()
        source.value["fuse_max_background"] = 129

        def crash(_key, _value):
            self.backend.after_write = None
            raise Crash()

        self.backend.after_write = crash
        with self.assertRaises(Crash):
            self.execute()
        source.value["fuse_max_background"] = 257
        count = len(self.backend.writes)
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(len(self.backend.writes), count)
        self.backend.source = None
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_dynamic_rollback_interruption_retains_original_not_previous_tuning(self):
        source = self.native_policy()
        self.execute()
        source.value["fuse_max_background"] = 129
        self.execute()

        def crash(_key, _value):
            self.backend.after_write = None
            raise Crash()

        self.backend.after_write = crash
        self.backend.source = None
        with self.assertRaises(Crash):
            self.execute("rollback")
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_native_source_failure_has_no_saved_numeric_fallback(self):
        source = self.native_policy()
        self.execute()
        count = len(self.backend.writes)

        def fail(_call):
            raise m.Refused("Native API unavailable.")

        source.on_read = fail
        with self.assertRaises(m.Refused):
            self.execute()
        self.assertEqual(len(self.backend.writes), count)
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)

    def test_native_full_supported_range_remains_rollback_safe(self):
        source = self.native_policy()
        source.value.update(fuse_max_readahead_kb=65536, fuse_max_background=1024)
        self.execute()
        self.assertGreater(self.backend.values["read_ahead_kb"], 16384)
        self.assertEqual(self.backend.values["congestion_threshold"], 768)
        source.value.update(fuse_max_readahead_kb=128, fuse_max_background=1)
        self.execute()
        self.assertEqual(self.backend.values["max_background"], 1)
        self.assertEqual(self.backend.values["congestion_threshold"], 0)
        self.backend.source = None
        self.execute("rollback")
        self.assertEqual(self.backend.values, self.original)


helper = m


class ControlPinTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fuse-control-pins-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.directory = self.root / "controls"
        self.directory.mkdir()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.parent = helper.open_tree(str(self.directory), self.stack)

    def control(self, data=b"11\n"):
        path = self.directory / "number"
        path.write_bytes(data)
        # The only ordinary fixture property substituted is its filesystem type.
        # Inodes, ownership, mount IDs, flags, reads and writes remain real.
        with patch.object(helper, "fs_magic", return_value=helper.MAGIC["sysfs"]):
            control = helper.Control(
                self.parent, path.name, self.stack, "sysfs", os.geteuid()
            )
        return path, control

    def assert_closed(self, descriptor):
        with self.assertRaises(OSError) as failure:
            os.fstat(descriptor)
        self.assertEqual(failure.exception.errno, errno.EBADF)

    def test_replaced_regular_leaf_is_refused_even_with_identical_contents(self):
        path, control = self.control()
        replacement = self.directory / "replacement"
        replacement.write_bytes(path.read_bytes())
        os.replace(replacement, path)
        with self.assertRaisesRegex(helper.Refused, "replaced"):
            control.recheck()
        self.assertNotEqual(control.object[1], path.lstat().st_ino)

    def test_pin_never_redirects_read_or_write_to_replacement(self):
        path, control = self.control()
        previous = self.directory / "previous"
        path.rename(previous)
        path.write_bytes(b"99\n")
        with self.assertRaises(helper.Refused):
            control.recheck()
        # This probes the low-level object binding only. Transaction code must
        # refuse after recheck fails; even a subsequent low-level open cannot
        # select the new pathname's inode.
        self.assertEqual(control.read(), 11)
        control.write(22)
        self.assertEqual(previous.read_bytes(), b"22\n")
        self.assertEqual(path.read_bytes(), b"99\n")

    def test_symlink_replacement_is_refused_and_cannot_redirect_the_pin(self):
        path, control = self.control()
        previous = self.directory / "previous"
        path.rename(previous)
        foreign = self.directory / "foreign"
        foreign.write_bytes(b"77\n")
        path.symlink_to(foreign)
        with self.assertRaises(helper.Refused):
            control.recheck()
        self.assertEqual(control.read(), 11)
        control.write(33)
        self.assertEqual(foreign.read_bytes(), b"77\n")
        self.assertEqual(previous.read_bytes(), b"33\n")

    def test_same_inode_on_changed_mount_id_is_refused(self):
        _path, control = self.control()
        with patch.object(helper, "fd_mount_id", return_value=control.mount_id + 1):
            with self.assertRaisesRegex(helper.Refused, "replaced"):
                control.recheck()

    def test_control_constructor_refuses_symlink_or_foreign_owner(self):
        target = self.directory / "target"
        target.write_bytes(b"44\n")
        link = self.directory / "link"
        link.symlink_to(target)
        with patch.object(helper, "fs_magic", return_value=helper.MAGIC["sysfs"]):
            with self.assertRaises(helper.Refused):
                helper.Control(
                    self.parent, link.name, self.stack, "sysfs", os.geteuid()
                )
            with self.assertRaises(helper.Refused):
                helper.Control(
                    self.parent, target.name, self.stack, "sysfs", os.geteuid() + 1
                )

    def test_control_constructor_refuses_wrong_filesystem(self):
        path = self.directory / "number"
        path.write_bytes(b"11\n")
        with patch.object(helper, "fs_magic", return_value=helper.MAGIC["fusectl"]):
            with self.assertRaises(helper.Refused):
                helper.Control(
                    self.parent, path.name, self.stack, "sysfs", os.geteuid()
                )

    def test_repeated_control_io_uses_fresh_descriptions_without_seek_or_dup(self):
        path, control = self.control()
        with (
            patch.object(
                helper.os, "lseek", side_effect=OSError(errno.ESPIPE, "nonseekable")
            ) as seek,
            patch.object(
                helper.os,
                "dup",
                side_effect=AssertionError("dup shares an open description"),
            ) as duplicate,
        ):
            self.assertEqual(control.read(), 11)
            self.assertEqual(control.read(), 11)
            control.write(22)
            control.write(33)
            self.assertEqual(control.read(), 33)
        seek.assert_not_called()
        duplicate.assert_not_called()
        self.assertEqual(path.read_bytes(), b"33\n")

    def test_kernel_reopen_offset_is_independent_of_an_already_read_pin(self):
        path = self.directory / "number"
        path.write_bytes(b"1234\n")
        pin = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        self.stack.callback(os.close, pin)
        self.assertEqual(os.read(pin, 2), b"12")
        with patch.object(
            helper.os, "lseek", side_effect=OSError(errno.ESPIPE, "nonseekable")
        ):
            fresh = helper.kernel_reopen(pin, os.O_RDONLY)
            try:
                self.assertEqual(os.read(fresh, 5), b"1234\n")
            finally:
                os.close(fresh)
        # A dup would have inherited and advanced this same offset.
        self.assertEqual(os.read(pin, 3), b"34\n")

    def test_kernel_reopen_rejects_wrong_real_object_and_closes_it(self):
        path, control = self.control()
        foreign = self.directory / "foreign"
        foreign.write_bytes(b"99\n")
        original_open = os.open
        reopened = []

        def redirected(name, flags, *args, **kwargs):
            if name == f"/proc/self/fd/{control.fd}":
                descriptor = original_open(foreign, flags)
                reopened.append(descriptor)
                return descriptor
            return original_open(name, flags, *args, **kwargs)

        with patch.object(helper.os, "open", side_effect=redirected):
            with self.assertRaisesRegex(helper.Refused, "different object"):
                helper.kernel_reopen(control.fd, os.O_RDONLY)
        self.assertEqual(len(reopened), 1)
        self.assert_closed(reopened[0])
        self.assertEqual(path.read_bytes(), b"11\n")
        self.assertEqual(foreign.read_bytes(), b"99\n")

    def test_kernel_reopen_closes_new_fd_on_mount_refusal_or_baseexception(self):
        _path, control = self.control()

        class Cancelled(BaseException):
            pass

        for failure in (helper.Refused("changed mount"), Cancelled()):
            opened = []
            original_open = os.open

            def capture(*args, **kwargs):
                descriptor = original_open(*args, **kwargs)
                opened.append(descriptor)
                return descriptor

            with self.subTest(failure=type(failure).__name__):
                with (
                    patch.object(helper.os, "open", side_effect=capture),
                    patch.object(helper, "fd_mount_id", side_effect=failure),
                ):
                    with self.assertRaises(type(failure)):
                        helper.kernel_reopen(control.fd, os.O_RDONLY)
                self.assertEqual(len(opened), 1)
                self.assert_closed(opened[0])
                self.assertEqual(helper.identity(control.fd), control.object)

    def test_malformed_numeric_reads_are_bounded_and_fresh_fd_is_closed(self):
        path, control = self.control()
        malformed = (
            b"",
            b"\n",
            b"-1\n",
            b"+1\n",
            b" 1\n",
            b"1\n2\n",
            b"1.0",
            b"1\x00",
            b"12345678901\n",
            b"9" * 1024 * 1024,
        )
        original_reopen = helper.kernel_reopen
        original_read = os.read
        for raw in malformed:
            with self.subTest(length=len(raw), prefix=raw[:12]):
                path.write_bytes(raw)
                opened, requests = [], []

                def reopen(*args, **kwargs):
                    descriptor = original_reopen(*args, **kwargs)
                    opened.append(descriptor)
                    return descriptor

                def read(descriptor, count):
                    requests.append(count)
                    return original_read(descriptor, count)

                with (
                    patch.object(helper, "kernel_reopen", side_effect=reopen),
                    patch.object(helper.os, "read", side_effect=read),
                ):
                    with self.assertRaisesRegex(helper.Refused, "Invalid numeric"):
                        control.read()
                self.assertEqual(requests, [65])
                self.assertEqual(len(opened), 1)
                self.assert_closed(opened[0])

    def test_valid_numeric_boundaries_and_optional_final_newline(self):
        path, control = self.control()
        for raw, expected in ((b"0", 0), (b"12\n", 12), (b"4294967295\n", 4294967295)):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.assertEqual(control.read(), expected)

    def test_open_tree_refuses_intermediate_and_final_symlink_components(self):
        nested = self.directory / "nested"
        nested.mkdir()
        link = self.root / "alias"
        link.symlink_to(self.directory, target_is_directory=True)
        for path in (link, link / nested.name):
            with self.subTest(path=path.name), ExitStack() as stack:
                with self.assertRaises(OSError):
                    helper.open_tree(str(path), stack)

    def test_open_tree_rejects_relative_and_parent_traversal(self):
        for path in ("relative", str(self.directory / ".." / "controls")):
            with self.subTest(path=path), ExitStack() as stack:
                with self.assertRaises(helper.Refused):
                    helper.open_tree(path, stack)

    def test_parent_pin_is_not_redirected_when_directory_path_is_replaced(self):
        (self.directory / "number").write_text("old")
        previous = self.root / "previous"
        self.directory.rename(previous)
        self.directory.mkdir()
        (self.directory / "number").write_text("new")
        self.assertEqual(helper.read_at(self.parent, "number"), "old")
        self.assertEqual((self.directory / "number").read_text(), "new")

    def test_read_at_refuses_symlink_leaf(self):
        target = self.directory / "target"
        target.write_text("private fixture")
        (self.directory / "link").symlink_to(target)
        with self.assertRaises(OSError) as failure:
            helper.read_at(self.parent, "link")
        self.assertEqual(failure.exception.errno, errno.ELOOP)

    def test_read_at_accepts_exact_bound_and_refuses_one_byte_more(self):
        path = self.directory / "text"
        path.write_text("x" * 64)
        self.assertEqual(helper.read_at(self.parent, path.name, 64), "x" * 64)
        path.write_text("x" * 65)
        with self.assertRaisesRegex(helper.Refused, "bound"):
            helper.read_at(self.parent, path.name, 64)

    def test_read_at_closes_fd_on_nonregular_or_invalid_utf8(self):
        bad_text = self.directory / "invalid"
        bad_text.write_bytes(b"\xff")
        for leaf, exception in (("invalid", UnicodeDecodeError), (".", helper.Refused)):
            opened = []
            original_open = os.open

            def capture(*args, **kwargs):
                descriptor = original_open(*args, **kwargs)
                opened.append(descriptor)
                return descriptor

            with (
                self.subTest(leaf=leaf),
                patch.object(helper.os, "open", side_effect=capture),
            ):
                with self.assertRaises(exception):
                    helper.read_at(self.parent, leaf)
            self.assertEqual(len(opened), 1)
            self.assert_closed(opened[0])


class FilesystemIdentityTests(unittest.TestCase):
    def library(self):
        state = {"uid": 0, "gid": 0}

        def switch(name, value):
            previous = state[name]
            if value != 0xFFFFFFFF:
                state[name] = value
            return previous

        return state, SimpleNamespace(
            setfsuid=Mock(side_effect=lambda value: switch("uid", value)),
            setfsgid=Mock(side_effect=lambda value: switch("gid", value)),
        )

    def test_actual_switch_is_checked_and_root_restored_after_body_error(self):
        state, libc = self.library()
        with (
            patch.object(m.os, "geteuid", return_value=0),
            patch.object(m.os, "listdir", return_value=["1"]),
            patch.object(m.ctypes, "CDLL", return_value=libc),
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture"):
                with m.native_fsids(99, 100):
                    self.assertEqual(state, {"uid": 99, "gid": 100})
                    raise RuntimeError("fixture body failed")
            self.assertEqual(state, {"uid": 0, "gid": 0})

    def test_failed_switch_and_multithread_context_refuse_before_body(self):
        _state, libc = self.library()
        libc.setfsuid.side_effect = lambda _value: 0
        entered = Mock()
        with (
            patch.object(m.os, "geteuid", return_value=0),
            patch.object(m.os, "listdir", return_value=["1"]),
            patch.object(m.ctypes, "CDLL", return_value=libc),
        ):
            with self.assertRaises(m.Refused):
                with m.native_fsids(99, 100):
                    entered()
        entered.assert_not_called()
        with (
            patch.object(m.os, "geteuid", return_value=0),
            patch.object(m.os, "listdir", return_value=["1", "2"]),
            patch.object(m.ctypes, "CDLL") as library,
        ):
            with self.assertRaises(m.Refused):
                with m.native_fsids(99, 100):
                    entered()
            library.assert_not_called()

    def test_root_write_guard_rejects_nonrestored_fsuid(self):
        state, libc = self.library()
        state["uid"] = 99
        with (
            patch.object(m.os, "geteuid", return_value=0),
            patch.object(m.ctypes, "CDLL", return_value=libc),
        ):
            with self.assertRaisesRegex(m.Refused, "restored root"):
                m.root_fsids()


class NativeObservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.proc = self.root / "native-proc"
        self.proc.mkdir()
        self.binary = self.root / "infinidysk"
        self.binary.write_text("fixture binary, never executed")
        self.uid, self.gid = os.geteuid(), os.getegid()
        self.request = m.Request.parse(
            {
                "native_pid": 12345,
                "controller_pid": 23456,
                "uid": self.uid,
                "gid": self.gid,
                "runtime_binary": str(self.binary),
                "data_dir": str(self.root / "native-data"),
                "mount_path": str(self.root / "delivery"),
                "port": 3456,
            }
        )
        fields = ["S", "23456"] + ["0"] * 18
        fields[19] = "4242"
        (self.proc / "stat").write_text("12345 (native fixture) " + " ".join(fields))
        (self.proc / "status").write_text(
            f"Uid:\t{self.uid} {self.uid} {self.uid} {self.uid}\nGid:\t{self.gid} {self.gid} {self.gid} {self.gid}\nGroups:\t{self.gid}\n"
            + "".join(
                f"{name}:\t00000000\n"
                for name in ("CapInh", "CapPrm", "CapEff", "CapAmb")
            )
        )
        (self.proc / "exe").symlink_to(self.binary)
        (self.proc / "root").symlink_to(self.root, target_is_directory=True)
        (self.proc / "ns").mkdir()
        for name in ("mnt", "net"):
            (self.proc / "ns" / name).symlink_to("/proc/self/ns/" + name)
        (self.proc / "net").mkdir()
        (self.proc / "net" / "tcp").write_text(
            "header\n0: 0100007F:0D80 00000000:0000 0A 0 0 0 0 0 7654\n"
        )
        (self.proc / "net" / "tcp6").write_text("header\n")
        (self.proc / "fd").mkdir()
        (self.proc / "fd" / "7").symlink_to("socket:[7654]")
        self.mountinfo(41)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.native = m.NativePin.__new__(m.NativePin)
        self.native.request = self.request
        self.native.pidfd, self.native.controller_pidfd = 100000, 100001
        self.native.proc = os.open(self.proc, os.O_RDONLY | os.O_DIRECTORY)
        self.stack.callback(os.close, self.native.proc)
        for field, path in (
            ("root_identity", self.root),
            ("exe_identity", self.binary),
            ("original_mnt_identity", "/proc/self/ns/mnt"),
            ("original_net_identity", "/proc/self/ns/net"),
        ):
            descriptor = os.open(path, os.O_PATH)
            self.stack.callback(os.close, descriptor)
            setattr(self.native, field, m.identity(descriptor))

    def mountinfo(self, mount_id):
        (self.proc / "mountinfo").write_text(
            f"{mount_id} 1 0:42 / {self.request.mount_path} rw - fuse infinidysk rw,user_id={self.uid},group_id={self.gid}\n"
        )

    @contextmanager
    def credential_guard(self):
        active = [False]

        @contextmanager
        def fsids(uid, gid):
            self.assertEqual((uid, gid), (self.uid, self.gid))
            self.assertFalse(active[0])
            active[0] = True
            try:
                yield
            finally:
                active[0] = False

        original_open, original_readlink, original_read = (
            os.open,
            os.readlink,
            m.read_at,
        )

        def observed_open(*args, **kwargs):
            self.assertTrue(active[0], "native proc open outside credential scope")
            return original_open(*args, **kwargs)

        def observed_link(*args, **kwargs):
            self.assertTrue(active[0], "native proc readlink outside credential scope")
            return original_readlink(*args, **kwargs)

        def observed_read(*args, **kwargs):
            self.assertTrue(active[0], "native proc read outside credential scope")
            return original_read(*args, **kwargs)

        with (
            patch.object(m, "native_fsids", fsids),
            patch.object(m.os, "open", side_effect=observed_open),
            patch.object(m.os, "readlink", side_effect=observed_link),
            patch.object(m, "read_at", side_effect=observed_read),
            patch.object(m.select, "select", return_value=([], [], [])),
        ):
            yield
        self.assertFalse(active[0])

    def test_every_fresh_native_proc_observation_is_inside_fsuid_scope(self):
        with self.credential_guard():
            self.native.observed = self.native.snapshot()
            self.native.recheck()
            self.native.listener()
            self.assertEqual(self.native.mount()[0]["id"], 41)

    def test_original_native_mountinfo_is_reobserved_after_helper_copy(self):
        with self.credential_guard():
            self.native.observed = self.native.snapshot()
            first = self.native.mount()[0]
            copied_helper_mount = deepcopy(first)
            self.mountinfo(42)
            current = self.native.mount()[0]
            self.assertEqual(current["id"], 42)
            self.assertEqual(copied_helper_mount["id"], 41)
            self.assertNotEqual(current, first)

    def test_listener_replacement_and_duplicate_port_are_refused(self):
        with self.credential_guard():
            (self.proc / "fd" / "7").unlink()
            with self.assertRaisesRegex(m.Refused, "own the API"):
                self.native.listener()
            (self.proc / "fd" / "7").symlink_to("socket:[7654]")
            with (self.proc / "net" / "tcp").open("a") as output:
                output.write("1: 00000000:0D80 00000000:0000 0A 0 0 0 0 0 7655\n")
            with self.assertRaisesRegex(m.Refused, "ambiguous"):
                self.native.listener()

    def busy_socket_table(self, name, tail):
        # Host networking exposes other containers' established sockets too.
        unrelated = "1: 0100007F:1F90 00000000:0000 01 0 0 0 0 0 0\n" * 7000
        self.assertGreater(len(unrelated), 262144)
        (self.proc / "net" / name).write_text("header\n" + unrelated + tail)

    def test_listener_beyond_256_kib_of_shared_network_traffic_is_verified(self):
        self.busy_socket_table(
            "tcp", "2: 0100007F:0D80 00000000:0000 0A 0 0 0 0 0 7654\n"
        )
        with self.credential_guard():
            self.native.listener()

    def test_large_socket_table_still_requires_native_listener_ownership(self):
        self.busy_socket_table(
            "tcp", "2: 0100007F:0D80 00000000:0000 0A 0 0 0 0 0 7654\n"
        )
        (self.proc / "fd" / "7").unlink()
        with self.credential_guard():
            with self.assertRaisesRegex(m.Refused, "own the API"):
                self.native.listener()

    def test_late_duplicate_listener_in_large_ipv4_or_ipv6_table_is_refused(self):
        for table, address in (
            ("tcp", "00000000"),
            ("tcp6", "00000000000000000000000000000000"),
        ):
            with self.subTest(table=table):
                (self.proc / "net" / "tcp").write_text(
                    "header\n0: 0100007F:0D80 00000000:0000 0A 0 0 0 0 0 7654\n"
                )
                (self.proc / "net" / "tcp6").write_text("header\n")
                duplicate = f"2: {address}:0D80 00000000:0000 0A 0 0 0 0 0 7655\n"
                if table == "tcp":
                    duplicate = (
                        "0: 0100007F:0D80 00000000:0000 0A 0 0 0 0 0 7654\n" + duplicate
                    )
                self.busy_socket_table(table, duplicate)
                with self.credential_guard():
                    with self.assertRaisesRegex(m.Refused, "ambiguous"):
                        self.native.listener()

    def test_socket_table_over_16_mib_is_refused_without_partial_acceptance(self):
        with (self.proc / "net" / "tcp").open("r+b") as table:
            table.truncate(16 * 1024 * 1024 + 1)
        with self.credential_guard():
            with self.assertRaisesRegex(m.Refused, "exceeds its bound"):
                self.native.listener()


class NativeCredentialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "custom-native-data"
        self.data.mkdir(mode=0o700)
        self.key = "reserved-controller-key-only-in-reader"
        self.auth = self.data / ".dumb-native-auth.json"
        self.auth.write_text(json.dumps({"api_key": self.key}))
        self.auth.chmod(0o600)
        self.request = m.Request.parse(
            {
                "native_pid": os.getpid(),
                "controller_pid": os.getppid(),
                "uid": os.geteuid(),
                "gid": os.getegid(),
                "runtime_binary": str(Path(sys.executable).resolve()),
                "data_dir": str(self.data),
                "mount_path": str(self.root / "delivery"),
                "port": 3001,
            }
        )

    def key_from(self, environment):
        self.request = m.Request(
            **self.request.wire(), reader_groups=tuple(sorted(os.getgroups()))
        )
        original = m.read_at

        def observation(parent, name, limit=65536):
            return environment if name == "environ" else original(parent, name, limit)

        with patch.object(m, "read_at", side_effect=observation):
            return m.reader_key(self.request)

    def test_private_auth_fallback_and_actual_direct_override_use_custom_data(self):
        self.assertEqual(self.key_from("UNRELATED=reserved-ignore\x00"), self.key)
        self.auth.unlink()
        self.assertEqual(
            self.key_from("INFINIDYSK__AUTH__API_KEY=reserved-direct\x00"),
            "reserved-direct",
        )

    def test_file_backed_authority_reads_as_service_without_private_fallback(self):
        key_file = self.root / "mounted-secret"
        key_file.write_text("reserved-file-key\n")
        key_file.chmod(0o600)
        alias = self.root / "secret-alias"
        alias.symlink_to(key_file)
        self.assertEqual(
            self.key_from(f"INFINIDYSK__AUTH__API_KEY_FILE={alias}\x00"),
            "reserved-file-key",
        )
        key_file.chmod(0)
        with self.assertRaises((m.Refused, OSError)):
            self.key_from(f"INFINIDYSK__AUTH__API_KEY_FILE={alias}\x00")

    def test_ambiguous_direct_file_case_alias_and_parent_overrides_refuse(self):
        for environment in (
            "INFINIDYSK__AUTH__API_KEY=x\x00INFINIDYSK__AUTH__API_KEY_FILE=/reserved\x00",
            "INFINIDYSK__AUTH__API_KEY=x\x00INFINIDYSK__auth__api_key=y\x00",
            "INFINIDYSK__AUTH={}\x00",
        ):
            with self.subTest(environment=environment), self.assertRaises(m.Refused):
                self.key_from(environment)

    def test_private_fallback_symlink_hardlink_or_shared_mode_is_refused(self):
        saved = self.data / "saved-private"
        self.auth.rename(saved)
        self.auth.symlink_to(saved)
        with self.assertRaises(OSError):
            self.key_from("")
        self.auth.unlink()
        self.auth.hardlink_to(saved)
        with self.assertRaises(m.Refused):
            self.key_from("")
        self.auth.unlink()
        saved.rename(self.auth)
        self.auth.chmod(0o644)
        with self.assertRaises(m.Refused):
            self.key_from("")


class NativeReaderProcessTests(unittest.TestCase):
    """Actual IPC/HTTP child; fixture drops are already the test's native UID."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.data = self.root / "custom-native-data"
        self.data.mkdir(mode=0o700)
        self.key = "reserved-fixture-controller-key"
        auth = self.data / ".dumb-native-auth.json"
        auth.write_text(json.dumps({"api_key": self.key}))
        auth.chmod(0o600)
        self.revision = "11111111-2222-4333-8444-555555555555"
        self.other_revision = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.requests = []
        self.after_revision = self.revision
        self.mode = "normal"
        self.stop_server = threading.Event()
        case = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                case.requests.append(self.path)
                if self.headers.get("X-Api-Key") != case.key:
                    self.send_error(401)
                    return
                if self.path == "/api/v1/settings":
                    revision = (
                        case.after_revision
                        if case.requests.count(self.path) > 1
                        else case.revision
                    )
                    body = {
                        "revision": revision,
                        "restart_required": False,
                        "settings": {"private": case.key},
                    }
                elif self.path == "/api/v1/performance?dir=.":
                    body = {
                        "effective": {
                            "fuse_max_readahead_kb": 5000,
                            "fuse_max_background": 65,
                        },
                        "private": case.key,
                    }
                else:
                    self.send_error(404)
                    return
                raw = json.dumps(body).encode()
                status = 200
                if case.mode == "unauthorized":
                    status, raw = 401, case.key.encode()
                if case.mode == "oversize":
                    raw = b"x" * 262145
                if case.mode == "trickle":
                    raw = b" " * 100 + raw
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    if case.mode == "trickle":
                        for byte in raw:
                            if case.stop_server.wait(0.1):
                                break
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                    else:
                        self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}
        )
        self.thread.start()
        self.addCleanup(self.close_server)
        self.request = m.Request.parse(
            {
                "native_pid": os.getpid(),
                "controller_pid": os.getppid(),
                "uid": os.geteuid(),
                "gid": os.getegid(),
                "runtime_binary": str(Path(sys.executable).resolve()),
                "data_dir": str(self.data),
                "mount_path": str(self.root / "delivery"),
                "port": self.server.server_port,
            }
        )

        @contextmanager
        def same_uid_scope(uid, gid):
            self.assertEqual((uid, gid), (os.geteuid(), os.getegid()))
            yield

        identity_scope = patch.object(m, "native_fsids", same_uid_scope)
        identity_scope.start()
        self.addCleanup(identity_scope.stop)
        self.launches = []
        original_popen = subprocess.Popen

        def unprivileged_launch(*args, **kwargs):
            self.launches.append((args, dict(kwargs)))
            # Source must request the exact drop. An already-unprivileged CI
            # process cannot call setgroups, so only that syscall configuration
            # is omitted in this fixture adapter, never in production code.
            self.assertEqual(
                (kwargs["user"], kwargs["group"], kwargs["extra_groups"]),
                (self.request.uid, self.request.gid, sorted(os.getgroups())),
            )
            kwargs = {
                key: value
                for key, value in kwargs.items()
                if key not in {"user", "group", "extra_groups"}
            }
            return original_popen(*args, **kwargs)

        self.launcher = patch.object(
            m.subprocess, "Popen", side_effect=unprivileged_launch
        )
        self.launcher.start()
        self.addCleanup(self.launcher.stop)

    def close_server(self):
        self.stop_server.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def test_actual_reader_custom_data_port_original_namespaces_and_no_control_fds(
        self,
    ):
        canary = self.root / "must-not-inherit-control"
        canary.write_text("reserved control fixture")
        descriptor = os.open(canary, os.O_RDONLY)
        self.addCleanup(os.close, descriptor)
        os.set_inheritable(descriptor, True)
        with m.NativeReader(self.request) as reader:
            child = reader.child
            value = reader.read()
            self.assertEqual(
                value,
                {
                    "fuse_max_readahead_kb": 5000,
                    "fuse_max_background": 65,
                    "revision": self.revision,
                    "restart_required": False,
                },
            )
            self.assertEqual(
                os.readlink(f"/proc/{child.pid}/ns/net"),
                os.readlink("/proc/self/ns/net"),
            )
            self.assertEqual(
                os.readlink(f"/proc/{child.pid}/ns/mnt"),
                os.readlink("/proc/self/ns/mnt"),
            )
            targets = []
            for name in os.listdir(f"/proc/{child.pid}/fd"):
                try:
                    targets.append(os.readlink(f"/proc/{child.pid}/fd/{name}"))
                except FileNotFoundError:
                    pass
            self.assertNotIn(str(canary), targets)
            self.assertNotIn(self.key, json.dumps(value))
        self.assertIsNotNone(child.poll())
        args, kwargs = self.launches[0]
        self.assertEqual(len(kwargs["pass_fds"]), 1)
        self.assertTrue(kwargs["close_fds"])
        self.assertNotIn("start_new_session", kwargs)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn(self.key, repr(args) + repr(kwargs))
        self.assertEqual(
            self.requests,
            ["/api/v1/settings", "/api/v1/performance?dir=.", "/api/v1/settings"],
        )

    def test_actual_reader_stable_revision_is_required_and_errors_exclude_secrets(self):
        self.after_revision = self.other_revision
        with m.NativeReader(self.request) as reader:
            child = reader.child
            with self.assertRaises((m.Refused, ValueError)) as error:
                reader.read()
            self.assertNotIn(self.key, str(error.exception))
        self.assertIsNotNone(child.poll())

    def test_actual_reader_http_error_and_oversize_have_no_saved_value_fallback(self):
        for mode in ("unauthorized", "oversize"):
            with self.subTest(mode=mode):
                self.mode = mode
                with m.NativeReader(self.request) as reader:
                    child = reader.child
                    with self.assertRaises((m.Refused, ValueError)) as error:
                        reader.read()
                    self.assertNotIn(self.key, str(error.exception))
                self.assertIsNotNone(child.poll())

    def test_actual_reader_whole_alarm_terminates_trickling_response(self):
        self.mode = "trickle"
        with m.NativeReader(self.request) as reader:
            child = reader.child
            started = time.monotonic()
            with self.assertRaises((m.Refused, ValueError, OSError)):
                reader.read()
            elapsed = time.monotonic() - started
            child.wait(timeout=1)
            self.assertEqual(child.returncode, -14)
            self.assertGreater(elapsed, 3)
            self.assertLess(elapsed, 5.5)
        self.assertIsNotNone(child.poll())


class SupplementaryGroupTests(unittest.TestCase):
    def test_group_observation_is_bounded_unique_and_nonroot(self):
        self.assertEqual(m.parse_groups({"Groups": "101 100"}), [100, 101])
        self.assertEqual(m.parse_groups({"Groups": ""}), [])
        for groups in (
            None,
            "0",
            "100 100",
            "-1",
            "2147483648",
            "one",
            " ".join(str(value) for value in range(1, 66)),
        ):
            with self.subTest(groups=groups), self.assertRaises(m.Refused):
                m.parse_groups({"Groups": groups})

    def test_reader_group_drift_refuses_before_secret_file_access(self):
        request = m.Request.parse(
            {
                "native_pid": os.getpid(),
                "controller_pid": os.getppid(),
                "uid": os.geteuid(),
                "gid": os.getegid(),
                "runtime_binary": str(Path(sys.executable).resolve()),
                "data_dir": "/reserved-native-data",
                "mount_path": "/reserved-native-mount",
                "port": 3000,
            }
        )
        request = m.Request(**request.wire(), reader_groups=(101,))
        with (
            patch.object(m.os, "getgroups", return_value=[102]),
            patch.object(m, "_stable_secret") as secret,
        ):
            with self.assertRaisesRegex(m.Refused, "groups changed"):
                m.reader_key(request)
            secret.assert_not_called()
