import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import mock_open, patch

from utils import zilean_runtime_layout as layout
from utils.zilean_runtime_layout import (
    is_zilean_webroot_alias,
    main,
    prepare_zilean_webroot,
)


class ZileanRuntimeLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.runtime = self.root / "runtime"
        self.target = self.runtime / "app" / "wwwroot"
        self.target.mkdir(parents=True)
        (self.target / "index.html").write_text("static program content")
        self.alias = self.runtime / "wwwroot"

    def test_missing_alias_is_relative_and_survives_program_relocation(self):
        self.assertTrue(prepare_zilean_webroot(self.runtime))
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")
        moved = self.root / "relocated-runtime"
        self.runtime.rename(moved)
        self.assertEqual(
            (moved / "wwwroot" / "index.html").read_text(), "static program content"
        )
        self.assertEqual((moved / "wwwroot").resolve(), moved / "app" / "wwwroot")

    def test_missing_runtime_app_or_target_never_creates_dangling_alias(self):
        for missing in (self.target, self.runtime / "app", self.runtime):
            with self.subTest(missing=missing.name):
                if missing.exists():
                    shutil.rmtree(missing)
                self.assertFalse(prepare_zilean_webroot(self.runtime))
                self.assertFalse(os.path.lexists(self.alias))

    def test_existing_directory_file_and_links_remain_byte_and_inode_identical(self):
        for kind in ("directory", "file", "relative", "absolute", "dangling"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    self.alias.mkdir()
                    (self.alias / "custom.txt").write_text("preserve custom directory")
                elif kind == "file":
                    self.alias.write_text("preserve custom file")
                elif kind == "relative":
                    self.alias.symlink_to("app/wwwroot", target_is_directory=True)
                elif kind == "absolute":
                    self.alias.symlink_to(self.target, target_is_directory=True)
                else:
                    self.alias.symlink_to(
                        "missing-custom-target", target_is_directory=True
                    )
                before = self.alias.lstat()
                link = os.readlink(self.alias) if self.alias.is_symlink() else None
                self.assertFalse(prepare_zilean_webroot(self.runtime))
                after = self.alias.lstat()
                self.assertEqual(
                    (before.st_dev, before.st_ino, before.st_mode, before.st_mtime_ns),
                    (after.st_dev, after.st_ino, after.st_mode, after.st_mtime_ns),
                )
                if link is not None:
                    self.assertEqual(os.readlink(self.alias), link)
                    self.alias.unlink()
                elif kind == "file":
                    self.assertEqual(self.alias.read_text(), "preserve custom file")
                    self.alias.unlink()
                else:
                    self.assertEqual(
                        (self.alias / "custom.txt").read_text(),
                        "preserve custom directory",
                    )
                    shutil.rmtree(self.alias)

    def test_existing_alias_is_preserved_before_unsafe_target_inspection(self):
        shutil.rmtree(self.target)
        outside = self.root / "private-state"
        outside.mkdir()
        (outside / "settings.json").write_text("private state must remain opaque")
        self.target.symlink_to(outside, target_is_directory=True)
        self.alias.symlink_to("existing-custom-alias", target_is_directory=True)
        before = self.alias.lstat()
        self.assertFalse(prepare_zilean_webroot(self.runtime))
        self.assertEqual(self.alias.lstat().st_ino, before.st_ino)
        self.assertEqual(os.readlink(self.alias), "existing-custom-alias")
        self.assertEqual(
            (outside / "settings.json").read_text(), "private state must remain opaque"
        )

    def test_target_links_to_private_external_or_program_directories_are_refused(self):
        shutil.rmtree(self.target)
        private = self.runtime / "app" / "data"
        private.mkdir()
        (private / "settings.json").write_text("preserve private state")
        outside = self.root / "outside"
        outside.mkdir()
        inside = self.runtime / "other-program-directory"
        inside.mkdir()
        for target in (private, outside, inside, self.root / "absent"):
            with self.subTest(target=target.name):
                self.target.symlink_to(target, target_is_directory=True)
                before = self.target.lstat()
                with self.assertRaisesRegex(ValueError, "real program directory"):
                    prepare_zilean_webroot(self.runtime)
                self.assertFalse(os.path.lexists(self.alias))
                self.assertEqual(self.target.lstat().st_ino, before.st_ino)
                self.assertEqual(os.readlink(self.target), str(target))
                self.target.unlink()
        self.assertEqual(
            (private / "settings.json").read_text(), "preserve private state"
        )

    def test_symlinked_app_parent_cannot_supply_a_webroot(self):
        shutil.rmtree(self.runtime / "app")
        outside = self.root / "outside-app"
        (outside / "wwwroot").mkdir(parents=True)
        (outside / "wwwroot" / "index.html").write_text("leave outside program alone")
        (self.runtime / "app").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "real program directory"):
            prepare_zilean_webroot(self.runtime)
        self.assertFalse(os.path.lexists(self.alias))
        self.assertEqual(
            (outside / "wwwroot" / "index.html").read_text(),
            "leave outside program alone",
        )

    def test_regular_file_app_or_target_is_refused_without_changes(self):
        shutil.rmtree(self.target)
        self.target.write_text("leave target file alone")
        with self.assertRaisesRegex(ValueError, "real program directory"):
            prepare_zilean_webroot(self.runtime)
        self.assertFalse(os.path.lexists(self.alias))
        self.assertEqual(self.target.read_text(), "leave target file alone")
        shutil.rmtree(self.runtime / "app")
        (self.runtime / "app").write_text("leave app file alone")
        with self.assertRaisesRegex(ValueError, "real program directory"):
            prepare_zilean_webroot(self.runtime)
        self.assertFalse(os.path.lexists(self.alias))
        self.assertEqual((self.runtime / "app").read_text(), "leave app file alone")

    def test_configured_runtime_symlink_preserves_its_topology(self):
        configured = self.root / "configured-runtime"
        configured.symlink_to(self.runtime, target_is_directory=True)
        before = configured.lstat()
        self.assertTrue(prepare_zilean_webroot(configured))
        self.assertEqual(configured.lstat().st_ino, before.st_ino)
        self.assertEqual(os.readlink(configured), str(self.runtime))
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_concurrent_alias_creation_is_not_replaced(self):
        original = os.symlink

        def create_existing_then_attempt(source, destination, **kwargs):
            original("operator-created-target", destination, **kwargs)
            return original(source, destination, **kwargs)

        with patch(
            "utils.zilean_runtime_layout.os.symlink",
            side_effect=create_existing_then_attempt,
        ):
            self.assertFalse(prepare_zilean_webroot(self.runtime))
        self.assertEqual(os.readlink(self.alias), "operator-created-target")

    def test_cli_uses_the_same_idempotent_layout_preparation(self):
        self.assertEqual(main([str(self.runtime)]), 0)
        before = self.alias.lstat()
        self.assertEqual(main([str(self.runtime)]), 0)
        self.assertEqual(self.alias.lstat().st_ino, before.st_ino)
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_accepts_only_the_root_relative_program_alias_without_changes(
        self,
    ):
        prepare_zilean_webroot(self.runtime)
        before = self.alias.lstat()
        self.assertTrue(is_zilean_webroot_alias(self.runtime))
        self.assertTrue(is_zilean_webroot_alias(self.runtime, Path("wwwroot")))
        self.assertTrue(is_zilean_webroot_alias(self.runtime, trusted_uid=os.geteuid()))
        for relative in (
            "./wwwroot",
            "app/wwwroot",
            "/wwwroot",
            "../wwwroot",
            "wwwroot/",
        ):
            with self.subTest(relative=relative):
                self.assertFalse(is_zilean_webroot_alias(self.runtime, relative))
        after = self.alias.lstat()
        self.assertEqual(
            (before.st_dev, before.st_ino, before.st_mode, before.st_mtime_ns),
            (after.st_dev, after.st_ino, after.st_mode, after.st_mtime_ns),
        )
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_requires_explicit_legacy_absolute_admission_and_exact_target(
        self,
    ):
        self.alias.symlink_to(self.target, target_is_directory=True)
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertTrue(
            is_zilean_webroot_alias(self.runtime, allow_legacy_absolute=True)
        )
        self.alias.unlink()
        self.alias.symlink_to(
            str(self.runtime / "app") + "/./wwwroot", target_is_directory=True
        )
        self.assertFalse(
            is_zilean_webroot_alias(self.runtime, allow_legacy_absolute=True)
        )
        self.alias.unlink()
        self.alias.symlink_to(
            self.runtime / "other-program-directory", target_is_directory=True
        )
        self.assertFalse(
            is_zilean_webroot_alias(self.runtime, allow_legacy_absolute=True)
        )

    def test_validator_rejects_missing_or_nonlink_aliases_without_mutations(self):
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.alias.mkdir()
        before = self.alias.lstat()
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(self.alias.lstat().st_ino, before.st_ino)
        self.alias.rmdir()
        self.alias.write_text("custom root file")
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(self.alias.read_text(), "custom root file")
        self.assertFalse(is_zilean_webroot_alias(self.root / "absent"))

    def test_validator_rejects_aliases_with_multiple_links(self):
        prepare_zilean_webroot(self.runtime)
        duplicate = self.runtime / "second-alias"
        os.link(self.alias, duplicate, follow_symlinks=False)
        self.assertEqual(self.alias.lstat().st_nlink, 2)
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertTrue(duplicate.is_symlink())
        self.assertEqual(os.readlink(duplicate), "app/wwwroot")

    def test_validator_rejects_an_unexpected_alias_owner_without_reclaiming_it(self):
        prepare_zilean_webroot(self.runtime)
        original_stat = os.stat

        def foreign_alias(path, *args, **kwargs):
            info = original_stat(path, *args, **kwargs)
            if (
                path == "wwwroot"
                and kwargs.get("dir_fd") is not None
                and stat.S_ISLNK(info.st_mode)
            ):
                fields = list(info)
                fields[4] = os.geteuid() + 1
                return os.stat_result(fields)
            return info

        with (
            patch("utils.zilean_runtime_layout.os.stat", side_effect=foreign_alias),
            patch("utils.zilean_runtime_layout.os.chown") as named_owner,
            patch("utils.zilean_runtime_layout.os.fchown") as descriptor_owner,
            patch("utils.zilean_runtime_layout.os.chmod") as named_mode,
            patch("utils.zilean_runtime_layout.os.fchmod") as descriptor_mode,
        ):
            self.assertFalse(is_zilean_webroot_alias(self.runtime))
        named_owner.assert_not_called()
        descriptor_owner.assert_not_called()
        named_mode.assert_not_called()
        descriptor_mode.assert_not_called()
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_rejects_untrusted_directory_ownership_and_writable_modes(self):
        prepare_zilean_webroot(self.runtime)
        self.assertFalse(
            is_zilean_webroot_alias(self.runtime, trusted_uid=os.geteuid() + 1)
        )
        for directory in (self.runtime, self.runtime / "app", self.target):
            with self.subTest(directory=directory.name):
                before = stat.S_IMODE(directory.stat().st_mode)
                directory.chmod(0o775)
                self.assertFalse(is_zilean_webroot_alias(self.runtime))
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o775)
                directory.chmod(before)
        self.assertTrue(is_zilean_webroot_alias(self.runtime))

    def test_validator_refuses_canonical_alias_with_symlinked_private_or_external_target(
        self,
    ):
        prepare_zilean_webroot(self.runtime)
        shutil.rmtree(self.target)
        private = self.runtime / "app" / "data"
        private.mkdir()
        (private / "settings.json").write_text("private state must not be adopted")
        outside = self.root / "outside"
        outside.mkdir()
        for target in (private, outside, self.root / "absent"):
            with self.subTest(target=target.name):
                self.target.symlink_to(target, target_is_directory=True)
                self.assertFalse(is_zilean_webroot_alias(self.runtime))
                self.assertEqual(os.readlink(self.target), str(target))
                self.target.unlink()
        self.assertEqual(
            (private / "settings.json").read_text(), "private state must not be adopted"
        )

    def test_validator_refuses_canonical_alias_with_symlinked_app_parent(self):
        prepare_zilean_webroot(self.runtime)
        shutil.rmtree(self.runtime / "app")
        outside = self.root / "outside-app"
        (outside / "wwwroot").mkdir(parents=True)
        (self.runtime / "app").symlink_to(outside, target_is_directory=True)
        self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_rejects_an_alias_replaced_during_inspection(self):
        prepare_zilean_webroot(self.runtime)
        original_readlink = os.readlink
        changed = []

        def replace_alias(path, *args, **kwargs):
            target = original_readlink(path, *args, **kwargs)
            if path == "wwwroot" and kwargs.get("dir_fd") is not None and not changed:
                changed.append(True)
                os.unlink("wwwroot", dir_fd=kwargs["dir_fd"])
                os.symlink("app/data", "wwwroot", dir_fd=kwargs["dir_fd"])
            return target

        with patch(
            "utils.zilean_runtime_layout.os.readlink", side_effect=replace_alias
        ):
            self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(os.readlink(self.alias), "app/data")

    def test_validator_returns_false_on_read_errors_and_does_not_create_entries(self):
        prepare_zilean_webroot(self.runtime)
        before = self.alias.lstat()
        with patch(
            "utils.zilean_runtime_layout.os.open", side_effect=PermissionError("denied")
        ):
            self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(self.alias.lstat().st_ino, before.st_ino)
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_refuses_exact_and_nested_webroot_mounts_on_the_same_device(self):
        prepare_zilean_webroot(self.runtime)
        mounts = (
            self.runtime,
            self.runtime / "app",
            self.alias,
            self.target,
            self.target / "mounted-assets",
            self.target / "index.html",
            self.alias / "mounted-assets",
        )
        for mounted in mounts:
            with self.subTest(mounted=mounted):
                with patch.object(
                    layout, "_webroot_mounts", return_value=(Path("/"), mounted)
                ):
                    self.assertFalse(is_zilean_webroot_alias(self.runtime))
        self.assertEqual(self.runtime.stat().st_dev, self.target.stat().st_dev)
        self.assertEqual(os.readlink(self.alias), "app/wwwroot")

    def test_validator_allows_unrelated_private_state_mounts(self):
        prepare_zilean_webroot(self.runtime)
        with patch.object(
            layout,
            "_webroot_mounts",
            return_value=(
                Path("/"),
                self.runtime / "app" / "data",
                self.runtime / "app" / "src",
            ),
        ):
            self.assertTrue(is_zilean_webroot_alias(self.runtime))

    def test_validator_rechecks_mount_inventory_before_admission(self):
        prepare_zilean_webroot(self.runtime)
        with patch.object(
            layout,
            "_webroot_mounts",
            side_effect=((Path("/"),), (Path("/"), self.target / "late-bind")),
        ):
            self.assertFalse(is_zilean_webroot_alias(self.runtime))

    def test_validator_rejects_unreadable_missing_or_empty_mount_inventory(self):
        prepare_zilean_webroot(self.runtime)
        for error in (FileNotFoundError("absent"), PermissionError("denied")):
            with self.subTest(error=type(error).__name__):
                with patch.object(layout, "_webroot_mounts", side_effect=error):
                    self.assertFalse(is_zilean_webroot_alias(self.runtime))
        for raw in ("", "malformed\n", "1 0 0:1 / relative rw - tmpfs tmpfs rw\n"):
            with self.subTest(raw=raw):
                with patch(
                    "utils.zilean_runtime_layout.open",
                    mock_open(read_data=raw),
                    create=True,
                ):
                    self.assertFalse(is_zilean_webroot_alias(self.runtime))

    def test_mount_inventory_decodes_kernel_escapes_without_double_decoding(self):
        raw = (
            r"1 0 0:1 / /runtime\040space\011tab\012line\134slash rw - tmpfs tmpfs rw"
            "\n"
            r"2 1 0:1 / /runtime\134040 rw - tmpfs tmpfs rw"
            "\n"
        )
        with patch(
            "utils.zilean_runtime_layout.open", mock_open(read_data=raw), create=True
        ):
            self.assertEqual(
                layout._webroot_mounts(),
                (Path("/runtime space\ttab\nline\\slash"), Path(r"/runtime\040")),
            )

    def test_validator_rejects_escaped_nested_mount_paths(self):
        runtime = self.root / "runtime with space"
        target = runtime / "app" / "wwwroot"
        target.mkdir(parents=True)
        prepare_zilean_webroot(runtime)
        mounted = str(target / "mounted assets").replace(" ", r"\040")
        raw = f"1 0 0:1 / / rw - overlay overlay rw\n2 1 0:1 / {mounted} rw - tmpfs tmpfs rw\n"
        with patch(
            "utils.zilean_runtime_layout.open", mock_open(read_data=raw), create=True
        ):
            self.assertFalse(is_zilean_webroot_alias(runtime))
        self.assertEqual(os.readlink(runtime / "wwwroot"), "app/wwwroot")

    def test_mount_inventory_read_is_bounded(self):
        reader = mock_open(read_data="x" * (4 * 1024 * 1024 + 1))
        with patch("utils.zilean_runtime_layout.open", reader, create=True):
            with self.assertRaisesRegex(ValueError, "exceeds its bound"):
                layout._webroot_mounts()
        reader().read.assert_called_once_with(4 * 1024 * 1024 + 1)
