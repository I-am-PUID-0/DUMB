"""Accepted executable targets stay private, durable and fail closed."""

import importlib.util
from contextlib import contextmanager, nullcontext
import errno
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import runtime_install_state as authority


class RuntimeInstallStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.config = self.parent / "controller.json"
        self.config.write_text("{}")
        self.root = self.parent / authority.ROOT_NAME
        self.runtime = self.parent / "absent-runtime"
        self.store = self.new_store()

    def new_store(self, **kwargs):
        return authority.RuntimeInstallState(
            self.config,
            persistence_work=lambda: nullcontext(),
            clock=lambda: 1000,
            **kwargs,
        )

    def options(self, **overrides):
        result = {
            "selector": "commit:" + "a" * 40,
            "identity": {"source_kind": "commit", "commit_sha": "a" * 40},
            "compatibility": {
                "system": "linux",
                "machine": "aarch64",
                "compatibility_patch": 1,
                "go_version": "go1.27.1",
                "source_modified": "true",
            },
            "cache_key": "b" * 64,
            "artifact_manifest_sha256": "c" * 64,
        }
        result.update(overrides)
        return result

    def write(self, **overrides):
        return self.store.write("silo", self.runtime, **self.options(**overrides))

    @property
    def record(self):
        return self.root / self.store._name("silo", self.runtime)

    def rejected(self, operation):
        with self.assertRaises(authority.RuntimeInstallStateError):
            operation()

    def test_missing_reads_never_create_state_or_runtime(self):
        before = self.config.stat()
        for store in (self.store, self.new_store()):
            self.assertIsNone(store.read("silo", self.runtime))
            store.validate_root()
        self.assertFalse(self.root.exists())
        self.assertFalse(self.runtime.exists())
        self.assertEqual(before.st_mtime_ns, self.config.stat().st_mtime_ns)

    def test_release_target_preflight_binds_repository_and_rejects_credentials(self):
        identity = {
            "source_kind": "release",
            "version": "v1.2.3",
            "repo_owner": "example",
            "repo_name": "project",
            "package_url": "https://github.com/example/project/releases/download/v1.2.3/program.tar.gz",
        }
        for service in authority.RELEASE_SERVICES:
            authority.RuntimeInstallState.validate_target(
                service, "latest", identity, {"system": "Linux"}
            )
        for url in (
            "https://user:password@github.com/example/project/releases/download/v1.2.3/program",
            "https://github.com/other/project/releases/download/v1.2.3/program",
            "https://github.com/example/project/releases/download/v1.2.3/program?token=dummy",
            "http://github.com/example/project/releases/download/v1.2.3/program",
        ):
            with self.subTest(url=url):
                self.rejected(
                    lambda: authority.RuntimeInstallState.validate_target(
                        "authelia",
                        "latest",
                        {**identity, "package_url": url},
                        {"system": "Linux"},
                    )
                )
        self.assertFalse(self.root.exists())

    def test_signed_package_set_survives_prune_without_changing_old_record_shape(self):
        packages = [
            {
                "name": "jellyfin-server",
                "version": "1:10.11.0+deb13",
                "architecture": "arm64",
                "url": "https://repo.jellyfin.org/files/server.deb",
                "sha256": "d" * 64,
            },
            {
                "name": "libexample1",
                "version": "1.2-3",
                "architecture": "arm64",
                "url": "http://deb.debian.org/debian/pool/main/e/example/libexample1.deb",
                "sha256": "e" * 64,
            },
        ]
        saved = self.store.write(
            "jellyfin",
            self.runtime,
            selector="stable",
            identity={
                "source_kind": "package",
                "version": "1:10.11.0+deb13",
                "architecture": "arm64",
            },
            compatibility={"system": "Linux"},
            packages=packages,
        )
        self.assertEqual(
            packages, self.new_store().read("jellyfin", self.runtime)["packages"]
        )
        self.assertFalse(self.runtime.exists())
        old = self.write()
        self.assertNotIn("packages", old)
        self.assertEqual(old, self.new_store().read("silo", self.runtime))
        self.assertEqual(saved, self.new_store().read("jellyfin", self.runtime))

    def test_bad_package_sets_cannot_replace_accepted_authority(self):
        package = {
            "name": "jellyfin-server",
            "version": "10.11.0",
            "architecture": "arm64",
            "url": "https://repo.jellyfin.org/files/server.deb",
            "sha256": "d" * 64,
        }
        base = {
            "selector": "stable",
            "identity": {"source_kind": "package", "version": "10.11.0"},
            "compatibility": {"system": "Linux"},
        }
        saved = self.store.write("jellyfin", self.runtime, **base, packages=[package])
        for invalid in (
            [package, package],
            [{**package, "sha256": "bad"}],
            [{**package, "url": "https://evil.example/server.deb"}],
            [{**package, "url": "https://repo.jellyfin.org/server.deb?token=dummy"}],
            [{**package, "version": "$(bad)"}],
            [],
        ):
            with self.subTest(packages=invalid):
                self.rejected(
                    lambda: self.store.write(
                        "jellyfin", self.runtime, **base, packages=invalid
                    )
                )
                self.assertEqual(saved, self.new_store().read("jellyfin", self.runtime))

    def test_receipt_survives_new_controller_without_runtime_or_cache(self):
        saved = self.write()
        self.assertEqual(saved, self.new_store().read("silo", self.runtime))
        self.assertEqual(1000, saved["updated_at"])
        self.assertFalse(self.runtime.exists())
        self.assertEqual(0o700, stat.S_IMODE(self.root.stat().st_mode))
        for path in (self.record, self.root / authority.LOCK_NAME):
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            self.assertEqual(
                (os.geteuid(), os.getegid()), (path.stat().st_uid, path.stat().st_gid)
            )
        saved["identity"]["commit_sha"] = "d" * 40
        self.assertEqual(
            "a" * 40, self.store.read("silo", self.runtime)["identity"]["commit_sha"]
        )

    def test_plex_accepts_target_without_claiming_package_installed(self):
        version = "1.43.0.10409-abc123"
        selector = {
            "pinned_version": "",
            "channel": 16,
            "distro": "debian",
            "authenticated": True,
        }
        saved = self.store.write(
            "plex",
            self.runtime,
            selector=selector,
            identity={
                "source_kind": "package",
                "version": version,
                "architecture": "linux-aarch64",
                "package_url": f"https://downloads.plex.tv/plex-media-server-new/{version}/debian/plexmediaserver_{version}_arm64.deb",
            },
            compatibility={
                "system": "linux",
                "machine": "aarch64",
                "package_architecture": "arm64",
            },
            package_sha256="e" * 64,
        )
        self.assertEqual(saved, self.new_store().read("plex", self.runtime))
        self.assertNotIn("installed", saved)
        self.assertNotIn("healthy", saved)
        self.assertFalse(self.runtime.exists())

    def test_service_and_runtime_bindings_are_distinct(self):
        original = self.write()
        other = self.parent / "other-runtime"
        self.assertIsNone(self.store.read("silo", other))
        self.assertIsNone(self.store.read("plex", self.runtime))
        self.store.write(
            "silo",
            other,
            **self.options(identity={"source_kind": "commit", "commit_sha": "d" * 40}),
        )
        self.assertEqual(original, self.store.read("silo", self.runtime))
        self.assertEqual(
            "d" * 40, self.store.read("silo", other)["identity"]["commit_sha"]
        )

    def test_source_release_receipts_survive_recreation_without_rebinding_silo(self):
        original = self.write()
        for service in ("chaptarr", "audiobookshelf"):
            with self.subTest(service=service):
                identity = {
                    "source_kind": "release",
                    "release_tag": "v1.2.3",
                    "version": "1.2.3",
                    "commit_sha": "d" * 40,
                }
                saved = self.store.write(
                    service,
                    self.runtime,
                    **self.options(
                        selector="latest",
                        identity=identity,
                        compatibility={
                            "system": "Linux",
                            "node_major": 24,
                            "node_abi": 137,
                            "napi": 10,
                            "npm_version": "11.0.0",
                            "dotnet_major": 10,
                        },
                        package_sha256="e" * 64,
                    ),
                )
                self.assertEqual(saved, self.new_store().read(service, self.runtime))
                self.assertEqual(original, self.new_store().read("silo", self.runtime))
                self.assertNotIn("healthy", saved)
                self.assertFalse(self.runtime.exists())
                # A later accepted branch has no release tag, while retaining
                # its own exact commit and source package version.
                branch = {
                    **identity,
                    "source_kind": "branch",
                    "branch": "feature/example",
                    "release_tag": "",
                }
                saved = self.store.write(
                    service,
                    self.runtime,
                    **self.options(selector="branch:feature/example", identity=branch),
                )
                self.assertEqual(saved, self.new_store().read(service, self.runtime))

    def test_source_release_authority_rejects_incomplete_or_contradictory_shapes(self):
        valid = {
            "source_kind": "release",
            "release_tag": "v1.2.3",
            "version": "1.2.3",
            "commit_sha": "d" * 40,
        }
        for service in ("chaptarr", "audiobookshelf"):
            invalid = (
                {**valid, "release_tag": ""},
                {**valid, "version": ""},
                {**valid, "commit_sha": "short"},
                {**valid, "branch": "main"},
                {**valid, "source_kind": "commit"},
                {**valid, "source_kind": "branch", "branch": "main"},
            )
            for identity in invalid:
                with self.subTest(service=service, identity=identity):
                    self.rejected(
                        lambda: self.store.write(
                            service,
                            self.runtime,
                            **self.options(selector="latest", identity=identity),
                        )
                    )
                    self.assertFalse(self.root.exists())
        self.rejected(
            lambda: self.store.write(
                "silo", self.runtime, **self.options(selector="latest", identity=valid)
            )
        )
        self.assertFalse(self.root.exists())

    def test_existing_silo_git_branch_names_remain_supported(self):
        branch = "_feature/版本/" + "a" * 200 + "+candidate"
        saved = self.write(
            selector="branch:" + branch,
            identity={
                "source_kind": "branch",
                "branch": branch,
                "commit_sha": "a" * 40,
            },
        )
        self.assertEqual(branch, saved["identity"]["branch"])
        self.assertEqual(saved, self.store.read("silo", self.runtime))

    def test_invalid_incoming_metadata_never_creates_files(self):
        invalid = [
            {
                "identity": {
                    "source_kind": "commit",
                    "commit_sha": "a" * 40,
                    "token": "not-a-field",
                }
            },
            {"identity": {"source_kind": "commit", "commit_sha": "short"}},
            {
                "identity": {
                    "source_kind": "branch",
                    "commit_sha": "a" * 40,
                    "branch": "main/../other",
                }
            },
            {"identity": {"source_kind": "commit", "commit_sha": ["a" * 40]}},
            {"compatibility": {"system": "linux", "credentials": "not-a-field"}},
            {"compatibility": {"system": {"nested": "not-allowed"}}},
            {"compatibility": {"compatibility_patch": True}},
            {"cache_key": "x" * 64},
            {"artifact_manifest_sha256": "a" * 63},
            {"selector": "not\nprintable"},
        ]
        for options in invalid:
            with self.subTest(options=options):
                self.rejected(lambda: self.write(**options))
                self.assertFalse(self.root.exists())
        for runtime in ("relative", "/opt/../silo", "/", "/opt//silo"):
            self.rejected(lambda: self.store.write("silo", runtime, **self.options()))
        self.rejected(
            lambda: self.store.write("unknown", self.runtime, **self.options())
        )

    def test_credential_or_nonofficial_package_urls_are_rejected(self):
        urls = [
            "http://downloads.plex.tv/plex-media-server-new/test.deb",
            "https://evil.example/plex-media-server-new/test.deb",
            "https://user:password@downloads.plex.tv/plex-media-server-new/test.deb",
            "https://downloads.plex.tv/plex-media-server-new/test.deb?X-Plex-Token=secret",
            "https://downloads.plex.tv/plex-media-server-new/test.deb#secret",
            "https://downloads.plex.tv/plex-media-server-new/../test.deb",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.rejected(
                    lambda: self.store.write(
                        "plex",
                        self.runtime,
                        selector={
                            "pinned_version": "",
                            "channel": 16,
                            "distro": "debian",
                            "authenticated": False,
                        },
                        identity={
                            "source_kind": "package",
                            "version": "1.0.0",
                            "package_url": url,
                        },
                        compatibility={"system": "linux"},
                    )
                )
                self.assertFalse(self.root.exists())

    def test_corrupt_existing_authority_is_not_missing_or_overwritten(self):
        saved = self.write()
        bad_records = [
            "",
            "{",
            "[]",
            json.dumps({**saved, "extra": True}),
            self.record.read_text().replace('"format":1', '"format":1,"format":1'),
        ]
        for raw in bad_records:
            with self.subTest(raw=raw):
                self.record.write_text(raw)
                self.rejected(lambda: self.store.read("silo", self.runtime))
                self.rejected(self.write)
                self.assertEqual(raw, self.record.read_text())
        self.assertEqual(0o600, stat.S_IMODE(self.record.stat().st_mode))

    def test_record_name_cannot_rebind_another_runtime(self):
        self.write()
        saved = json.loads(self.record.read_text())
        saved["runtime_dir"] = str(self.parent / "different-runtime")
        raw = json.dumps(saved)
        self.record.write_text(raw)
        self.rejected(lambda: self.store.read("silo", self.runtime))
        self.rejected(self.write)
        self.assertEqual(raw, self.record.read_text())

    def test_symlinks_hardlinks_and_special_records_fail_closed(self):
        for kind in ("symlink", "hardlink", "fifo"):
            with self.subTest(kind=kind):
                self.write()
                payload = self.record.read_bytes()
                self.record.unlink()
                outside = self.parent / "outside"
                outside.write_bytes(payload)
                outside.chmod(0o600)
                if kind == "symlink":
                    self.record.symlink_to(outside)
                elif kind == "hardlink":
                    os.link(outside, self.record)
                else:
                    os.mkfifo(self.record, 0o600)
                self.rejected(lambda: self.store.read("silo", self.runtime))
                self.rejected(self.write)
                self.assertEqual(payload, outside.read_bytes())
                self.record.unlink()

    def test_shared_modes_never_get_repaired_as_authority(self):
        self.write()
        for path, mode in (
            (self.record, 0o640),
            (self.root / authority.LOCK_NAME, 0o644),
            (self.root, 0o750),
        ):
            with self.subTest(path=path):
                original = stat.S_IMODE(path.stat().st_mode)
                path.chmod(mode)
                self.rejected(lambda: self.store.read("silo", self.runtime))
                self.rejected(self.write)
                self.assertEqual(mode, stat.S_IMODE(path.stat().st_mode))
                path.chmod(original)

    def test_empty_existing_root_read_does_not_create_lock(self):
        self.root.mkdir(mode=0o700)
        self.assertIsNone(self.store.read("silo", self.runtime))
        self.assertEqual([], list(self.root.iterdir()))

    def test_unknown_entries_are_preserved_and_refused(self):
        self.write()
        unknown = self.root / "unexpected.json"
        unknown.write_text("{}")
        unknown.chmod(0o600)
        self.rejected(lambda: self.store.read("silo", self.runtime))
        self.rejected(self.write)
        self.assertEqual("{}", unknown.read_text())

    def test_mount_boundaries_for_root_and_receipt_are_refused(self):
        self.write()
        for path in (self.root, self.record):
            with self.subTest(path=path):
                inode = path.stat().st_ino
                with patch.object(
                    authority,
                    "_mount_id",
                    side_effect=lambda fd: 2 if os.fstat(fd).st_ino == inode else 1,
                ):
                    self.rejected(lambda: self.store.read("silo", self.runtime))
                    self.rejected(self.write)

    def test_parent_alias_is_not_followed(self):
        alias = self.parent / "alias"
        alias.symlink_to(self.parent, target_is_directory=True)
        store = authority.RuntimeInstallState(
            alias / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.rejected(lambda: store.read("silo", self.runtime))
        self.rejected(lambda: store.write("silo", self.runtime, **self.options()))
        self.assertFalse(self.root.exists())

    def test_failed_publication_preserves_old_receipt_and_cleans_own_temp(self):
        self.write()
        before = self.record.read_bytes()
        with patch.object(
            authority.os,
            "replace",
            side_effect=OSError(errno.EIO, "fixture publication failure"),
        ):
            self.rejected(
                lambda: self.write(
                    identity={"source_kind": "commit", "commit_sha": "d" * 40}
                )
            )
        self.assertEqual(before, self.record.read_bytes())
        self.assertFalse(
            any(path.name.startswith(".receipt-") for path in self.root.iterdir())
        )

    def test_root_replacement_before_publication_does_not_write_new_root(self):
        self.write()
        before = self.record.read_bytes()
        retained = self.parent / "retained-root"
        real_fsync = os.fsync
        replaced = False

        def exchange(descriptor):
            nonlocal replaced
            if not replaced:
                replaced = True
                self.root.rename(retained)
                self.root.mkdir(mode=0o700)
            return real_fsync(descriptor)

        with patch.object(authority.os, "fsync", side_effect=exchange):
            self.rejected(self.write)
        self.assertEqual([], list(self.root.iterdir()))
        self.assertEqual(before, (retained / self.record.name).read_bytes())

    def test_lock_replacement_before_publication_is_refused(self):
        self.write()
        before = self.record.read_bytes()
        real_fsync = os.fsync
        replaced = False

        def exchange(descriptor):
            nonlocal replaced
            if not replaced:
                replaced = True
                lock = self.root / authority.LOCK_NAME
                lock.unlink()
                lock.touch(mode=0o600)
            return real_fsync(descriptor)

        with patch.object(authority.os, "fsync", side_effect=exchange):
            self.rejected(self.write)
        self.assertEqual(before, self.record.read_bytes())

    def test_change_during_record_parsing_is_detected(self):
        self.write()
        real_loads = json.loads
        changed = False

        def exchange(*args, **kwargs):
            nonlocal changed
            result = real_loads(*args, **kwargs)
            if not changed:
                changed = True
                self.record.write_text(json.dumps(result) + " ")
            return result

        with patch.object(authority.json, "loads", side_effect=exchange):
            self.rejected(lambda: self.store.read("silo", self.runtime))

    def test_receipt_disappearance_during_read_is_not_a_missing_result(self):
        self.write()
        original = self.store._lock

        @contextmanager
        def vanished(root, create):
            with original(root, create) as lock:
                self.record.unlink()
                yield lock

        with patch.object(self.store, "_lock", side_effect=vanished):
            self.rejected(lambda: self.store.read("silo", self.runtime))

    def test_oversized_existing_record_is_preserved_and_rejected(self):
        self.write()
        raw = b" " * (authority.MAX_FILE_BYTES + 1)
        self.record.write_bytes(raw)
        self.rejected(lambda: self.store.read("silo", self.runtime))
        self.rejected(self.write)
        self.assertEqual(raw, self.record.read_bytes())

    def test_installation_hold_blocks_first_write_without_creating_state(self):
        @contextmanager
        def held(unused):
            yield False

        module = SimpleNamespace(installation_persistence_work=held)
        store = authority.RuntimeInstallState(self.config)
        with patch.dict(sys.modules, {"utils.installation_backup": module}):
            self.rejected(lambda: store.write("silo", self.runtime, **self.options()))
        self.assertFalse(self.root.exists())

    def test_concurrent_writes_are_complete_and_preserve_other_receipts(self):
        self.write()
        errors = []

        def write(index):
            try:
                runtime = self.parent / f"runtime-{index}"
                for unused in range(3):
                    self.new_store().write("silo", runtime, **self.options())
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)
        for index in range(4):
            self.assertIsNotNone(
                self.store.read("silo", self.parent / f"runtime-{index}")
            )
        self.assertIsNotNone(self.store.read("silo", self.runtime))

    @unittest.skipUnless(
        os.geteuid() == 0, "Requires root to create service-owned receipt fixtures"
    )
    def test_service_owned_root_or_receipt_is_never_adopted(self):
        self.write()
        for path in (self.record, self.root):
            with self.subTest(path=path):
                os.chown(path, 1001, 1001)
                with patch.object(authority.os, "fchown", wraps=os.fchown) as adopt:
                    self.rejected(lambda: self.store.read("silo", self.runtime))
                    self.rejected(self.write)
                    self.assertEqual(
                        (False, str(authority._unavailable())),
                        authority.validate_runtime_installations(
                            self.parent, os.geteuid(), os.getegid()
                        ),
                    )
                    adopt.assert_not_called()
                self.assertEqual(1001, path.stat().st_uid)
                os.chown(path, os.geteuid(), os.getegid())

    def test_startup_dispatch_protects_strict_entry_without_legacy_repair(self):
        source = Path(__file__).resolve().parents[1] / "utils/user_management.py"
        specification = importlib.util.spec_from_file_location(
            "runtime_install_user_management_fixture", source
        )
        managed = importlib.util.module_from_spec(specification)
        config = SimpleNamespace(get=lambda key, default=None: default)
        with patch.dict(
            sys.modules,
            {
                "utils.config_loader": SimpleNamespace(CONFIG_MANAGER=config),
                "utils.global_logger": SimpleNamespace(logger=Mock()),
            },
        ):
            specification.loader.exec_module(managed)
        self.assertIn(authority.ROOT_NAME, managed.STRICT_CONTROLLER_CONFIG_ENTRIES)
        self.assertNotIn(authority.ROOT_NAME, managed.PRIVATE_CONTROLLER_CONFIG_ENTRIES)
        self.write()
        original = self.record.read_bytes()
        with (
            patch.object(managed, "chown_single", return_value=(True, None)),
            patch.object(
                managed, "chown_recursive", return_value=(True, None)
            ) as service,
            patch.object(
                managed, "_repair_private_controller_tree", return_value=(True, None)
            ) as legacy,
            patch.object(
                managed, "_repair_controller_owned_tree", return_value=(True, None)
            ) as generic,
        ):
            success, error = managed.chown_startup_directory(
                self.parent,
                os.geteuid(),
                os.getegid(),
                controller_owned_entries=managed.CONTROLLER_OWNED_CONFIG_ENTRIES,
            )
        self.assertTrue(success, error)
        self.assertEqual(original, self.record.read_bytes())
        legacy.assert_not_called()
        generic.assert_not_called()
        service.assert_not_called()


if __name__ == "__main__":
    unittest.main()
