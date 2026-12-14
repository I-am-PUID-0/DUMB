"""Actual native-release archive paths retain accepted versions on recreation."""

from contextlib import nullcontext
import hashlib
import io
from pathlib import Path
import shutil
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import arr, download
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState


class ArrRuntimeCacheTests(unittest.TestCase):
    def test_native_probe_uses_actual_servarr_question_mark_help_flag(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apphost = root / "Sonarr"
            apphost.write_text(
                '#!/bin/sh\n[ "$1" = "-nobrowser" ] || exit 10\n[ "$3" = "-?" ] || exit 11\n[ "$2" = "-data=$HOME" ] || exit 12\n[ "$TMPDIR" = "$HOME" ] || exit 13\nexit 0\n'
            )
            apphost.chmod(0o755)
            installer = arr.ArrInstaller("sonarr", install_dir=str(root))
            installer._native_help_probe(root, apphost)

    def test_official_arr_archives_recreate_offline_at_exact_accepted_version(self):
        for key in ("sonarr", "radarr", "lidarr", "prowlarr", "readarr"):
            with self.subTest(service=key), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                program = root / "program"
                cache = InstallCache(root=root / "cache")
                state = RuntimeInstallState(
                    root / "controller.json", persistence_work=lambda: nullcontext()
                )
                version = "4.1.2.3456"
                app = key.capitalize()
                content = io.BytesIO()
                with tarfile.open(fileobj=content, mode="w:gz") as archive:
                    for name, value in (
                        (f"{app}/{app}", b"native fixture"),
                        (
                            f"{app}/{app}.Core.dll",
                            f"{app}.Common, Version={version}\0".encode(),
                        ),
                    ):
                        member = tarfile.TarInfo(name)
                        member.size = len(value)
                        member.mode = 0o755 if name.endswith("/" + app) else 0o644
                        archive.addfile(member, io.BytesIO(value))
                payload = content.getvalue()
                client = download.Downloader()
                response = SimpleNamespace(
                    status_code=200,
                    url=f"https://{key}.servarr.com/package.tar.gz",
                    headers={
                        "Content-Disposition": f'attachment; filename="{app}.{version}.tar.gz"'
                    },
                    content=payload,
                )
                client.fetch_with_retries = Mock(return_value=response)
                installer = arr.ArrInstaller(
                    key,
                    install_dir=str(program),
                    install_state=state,
                    cache=cache,
                    compatibility={
                        "system": "Linux",
                        "machine": "fixture",
                        "builder": "prebuilt-artifact-v1",
                    },
                )
                with (
                    patch.object(arr, "Downloader", return_value=client),
                    patch.object(
                        installer, "get_latest_version", return_value=(version, None)
                    ) as latest,
                    patch.object(installer, "_native_help_probe") as native,
                    patch.object(download, "INSTALL_CACHE", cache),
                    patch(
                        "utils.transactional_install.install_cache_root",
                        return_value=cache.root,
                    ),
                ):
                    success, error = installer.install()
                    self.assertTrue(success, error)
                    first = state.read(key, program / app)
                    self.assertEqual(
                        hashlib.sha256(payload).hexdigest(), first["package_sha256"]
                    )
                    self.assertEqual(version, first["identity"]["version"])
                    self.assertIn(
                        "version=" + version, first["identity"]["package_url"]
                    )
                    self.assertEqual(
                        (200,),
                        client.fetch_with_retries.call_args.kwargs["accepted_statuses"],
                    )
                    native.assert_called_once()
                    shutil.rmtree(program)
                    latest.side_effect = AssertionError(
                        "recreation must not resolve latest"
                    )
                    client.fetch_with_retries.side_effect = AssertionError(
                        "offline recreation must not download"
                    )
                    success, error = installer.install()
                    self.assertTrue(success, error)
                    self.assertEqual(
                        first["artifact_manifest_sha256"],
                        state.read(key, program / app)["artifact_manifest_sha256"],
                    )
                    self.assertEqual(
                        b"native fixture", (program / app / app).read_bytes()
                    )

    def test_native_probe_failure_never_stops_or_creates_accepted_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = RuntimeInstallState(
                root / "controller.json", persistence_work=lambda: nullcontext()
            )
            installer = arr.ArrInstaller(
                "sonarr",
                install_dir=str(root / "program"),
                install_state=state,
                cache=InstallCache(root=root / "cache"),
                compatibility={
                    "system": "Linux",
                    "machine": "fixture",
                    "builder": "prebuilt-artifact-v1",
                },
            )

            def downloaded(candidate, identity, expected, report):
                target = candidate / "Sonarr"
                target.mkdir()
                (target / "Sonarr").write_text("native fixture")
                (target / "Sonarr").chmod(0o755)
                (target / "Sonarr.Core.dll").write_bytes(
                    b"Sonarr.Common, Version=4.1.2.3456\0"
                )
                report("f" * 64)

            callback = Mock()
            with (
                patch.object(
                    installer, "get_latest_version", return_value=("4.1.2.3456", None)
                ),
                patch.object(
                    installer, "_download_runtime_release", side_effect=downloaded
                ),
                patch.object(
                    installer,
                    "_native_help_probe",
                    side_effect=RuntimeError("native failed"),
                ),
                patch(
                    "utils.transactional_install.install_cache_root",
                    return_value=root / "cache",
                ),
            ):
                success, error = installer.install(before_activate=callback)
            self.assertFalse(success)
            self.assertIn("native failed", error)
            callback.assert_not_called()
            self.assertFalse((root / "program").exists())
            self.assertIsNone(state.read("sonarr", root / "program"))


if __name__ == "__main__":
    unittest.main()
