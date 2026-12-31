"""Real archive bytes, controller receipts and mixed-state binary transactions."""

from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from utils import (
    altmount_settings,
    authelia_settings,
    setup,
    standalone_runtime,
    traefik_setup,
)
from utils import download as download_module
from utils.download import Downloader
from utils.install_cache import InstallCache
from utils.runtime_install_state import RuntimeInstallState


class StandaloneRuntimeCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.cache = InstallCache(root=self.root / "cache")
        self.compatibility = {
            "system": "Linux",
            "machine": "arm64",
            "abi": "fixture",
            "builder": "prebuilt-artifact-v1",
        }
        self.version = "v1.2.3"
        self.packages = {}
        self.calls, self.probed = [], []
        self.client = object.__new__(Downloader)
        self.client.logger = Mock()
        self.client.get_headers = Mock(return_value={})
        self.client.get_architecture = Mock(return_value="linux-arm64")
        self.client.get_latest_release = Mock(
            side_effect=lambda *_args, **_kwargs: (self.version, None)
        )
        self.client.fetch_github_release_info = Mock(side_effect=self.release)
        self.client.fetch_with_retries = Mock(side_effect=self.fetch)
        self.client._archive_limits = Mock(
            return_value={
                "download_bytes": 1024 * 1024,
                "entries": 100,
                "unpacked_bytes": 1024 * 1024,
            }
        )
        self.enterContext(
            patch.object(authelia_settings, "Downloader", return_value=self.client)
        )
        self.enterContext(
            patch.object(authelia_settings, "_architecture", return_value="arm64")
        )
        self.enterContext(patch.object(altmount_settings, "downloader", self.client))
        self.enterContext(patch.object(setup, "downloader", self.client))
        self.enterContext(patch.object(traefik_setup, "_downloader", self.client))
        self.enterContext(patch.object(download_module, "INSTALL_CACHE", self.cache))
        self.native_probe = standalone_runtime.probe_native_version
        self.enterContext(
            patch.object(
                standalone_runtime, "probe_native_version", side_effect=self.probe
            )
        )
        self.enterContext(
            patch("utils.prebuilt_runtime.install_cache_enabled", return_value=True)
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )
        self.configs = {}
        for service in ("authelia", "altmount", "cloudflared", "traefik"):
            directory = self.root / service
            directory.mkdir()
            (directory / "operator-secret.json").write_text(
                "must never enter executable cache"
            )
            self.configs[service] = {
                "config_dir": str(directory),
                "pinned_version": "latest",
                "command": [str(directory / service)],
            }
        self.enterContext(
            patch.object(
                traefik_setup,
                "_get_traefik_config",
                side_effect=lambda: self.configs["traefik"],
            )
        )

    def asset(self, service, version=None):
        version = version or self.version
        return {
            "authelia": f"authelia-{version}-linux-arm64.tar.gz",
            "altmount": f"altmount-cli_{version}_linux_arm64.tar.gz",
            "cloudflared": "cloudflared-linux-arm64",
            "traefik": f"traefik_{version}_linux_arm64.tar.gz",
            "decypharr": "decypharr-linux-arm64",
            "zurg": f"zurg-{version}-linux-arm64.tar.gz",
        }[service]

    def url(self, service, version=None):
        version = version or self.version
        owner = {
            "authelia": "authelia",
            "altmount": "javi11",
            "cloudflared": "cloudflare",
            "traefik": "traefik",
            "decypharr": "sirrobot01",
            "zurg": "debridmediamanager",
        }[service]
        repository = "zurg-testing" if service == "zurg" else service
        return f"https://github.com/{owner}/{repository}/releases/download/{version}/{self.asset(service, version)}"

    def archive(self, service, version=None):
        version = version or self.version
        key = service, version
        if key in self.packages:
            return self.packages[key]
        payload = f"qualified:{service}:{version}".encode()
        if service in {"cloudflared", "decypharr"}:
            return payload
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            member = tarfile.TarInfo(
                "altmount-cli-linux-arm64" if service == "altmount" else service
            )
            member.mode = 0o775
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        self.packages[key] = output.getvalue()
        return self.packages[key]

    def release(self, _owner, repository, version, **_kwargs):
        repository = "zurg" if repository == "zurg-testing" else repository
        return {
            "tag_name": self.version if version == "latest" else version,
            "assets": [
                {
                    "name": self.asset(repository, version),
                    "browser_download_url": self.url(repository, version),
                }
            ],
        }, None

    def fetch(self, url, _headers=None, **_kwargs):
        self.calls.append(url)
        version = url.split("/download/", 1)[1].split("/", 1)[0]
        service = url.split("github.com/", 1)[1].split("/", 2)[1]
        service = "zurg" if service == "zurg-testing" else service
        if url.endswith("checksums.sha256"):
            content = f"{hashlib.sha256(self.archive(service, version)).hexdigest()}  {self.asset(service, version)}\n".encode()
        else:
            content = self.archive(service, version)
        return SimpleNamespace(
            status_code=200,
            url=url,
            content=content,
            headers={
                "Content-Type": (
                    "application/octet-stream"
                    if service in {"cloudflared", "decypharr"}
                    else "application/gzip"
                )
            },
        )

    def probe(self, candidate, identity, *, filename, arguments, required_tokens=()):
        if filename == "decypharr":
            self.assertEqual(("-h",), arguments)
            self.assertEqual(("Usage", "-config"), required_tokens)
        elif filename == "altmount":
            self.assertEqual(("--help",), arguments)
            self.assertEqual(("AltMount", "serve"), required_tokens)
        self.assertEqual(
            f"qualified:{filename}:{identity['version']}".encode(),
            (Path(candidate) / filename).read_bytes(),
        )
        self.assertNotEqual(self.root / filename, Path(candidate))
        self.probed.append(filename)

    def binary(self, service):
        return Path(self.configs[service]["config_dir"]) / service

    def install(self, service, **kwargs):
        options = {
            "install_state": self.state,
            "cache": self.cache,
            "compatibility": self.compatibility,
            **kwargs,
        }
        config, binary = self.configs[service], self.binary(service)
        if service == "authelia":
            return authelia_settings.install_release(
                str(binary.parent), config.get("release_version", "latest"), **options
            )
        if service == "altmount":
            success, error = altmount_settings.download_altmount_binary(
                config, str(binary), **options
            )
        elif service == "cloudflared":
            success, error = setup._download_cloudflared_binary(
                config, str(binary), **options
            )
        else:
            return traefik_setup.ensure_traefik_binary(
                config.get("version", "latest"), **options
            )
        if not success:
            raise standalone_runtime.StandaloneRuntimeError(error)

    def test_unpin_and_recreate_offline_preserves_all_four_accepted_binaries(self):
        for service, config in self.configs.items():
            with self.subTest(service=service):
                config.update(
                    pinned_version=self.version,
                    release_version=self.version,
                    version=self.version,
                )
                self.install(service)
                binary = self.binary(service)
                accepted = binary.read_bytes()
                binary.unlink()
                config.update(
                    pinned_version="latest", release_version="latest", version="latest"
                )
                with (
                    patch.object(
                        self.client,
                        "get_latest_release",
                        return_value=(None, "offline"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_with_retries",
                        side_effect=AssertionError("no download"),
                    ),
                ):
                    self.install(service)
                self.assertEqual(accepted, binary.read_bytes())

    def test_all_four_recreate_offline_exact_binary_without_mixed_state(self):
        for service in self.configs:
            with self.subTest(service=service):
                self.install(service)
                receipt = self.state.read(service, self.binary(service))
                accepted = self.binary(service).read_bytes()
                self.assertEqual(
                    hashlib.sha256(self.archive(service)).hexdigest(),
                    receipt["package_sha256"],
                )
                artifact = (
                    self.cache.artifacts / service / receipt["cache_key"] / "files"
                )
                self.assertEqual(
                    [service], sorted(path.name for path in artifact.iterdir())
                )
                self.binary(service).unlink()
                self.calls.clear()
                with (
                    patch.object(
                        self.client,
                        "get_latest_release",
                        side_effect=AssertionError("must not resolve latest"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_github_release_info",
                        side_effect=AssertionError("no release lookup"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_with_retries",
                        side_effect=AssertionError("network disabled"),
                    ),
                ):
                    self.install(service)
                self.assertEqual([], self.calls)
                self.assertEqual(accepted, self.binary(service).read_bytes())
                self.assertEqual(
                    "must never enter executable cache",
                    (self.binary(service).parent / "operator-secret.json").read_text(),
                )

    def test_all_legacy_binaries_without_markers_remain_uncached_and_unexecuted(self):
        for service in self.configs:
            with self.subTest(service=service):
                self.binary(service).write_bytes(b"old service-owned executable")
                self.binary(service).chmod(0o755)
                self.install(service)
                self.assertIsNone(self.state.read(service, self.binary(service)))
                self.assertFalse((self.binary(service).parent / "version.txt").exists())
        self.assertEqual([], self.calls)
        self.assertEqual([], self.probed)

    def test_pruned_artifact_uses_exact_accepted_package_not_new_latest(self):
        for service in self.configs:
            self.install(service)
            self.binary(service).unlink()
        shutil.rmtree(self.cache.artifacts)
        self.version = "v9.9.9"
        for service in self.configs:
            with self.subTest(service=service):
                self.install(service)
                self.assertEqual(
                    "v1.2.3",
                    self.state.read(service, self.binary(service))["identity"][
                        "version"
                    ],
                )
                self.assertEqual(
                    b"qualified:" + service.encode() + b":v1.2.3",
                    self.binary(service).read_bytes(),
                )

    def test_compiled_artifact_poison_cannot_run_with_self_consistent_manifest(self):
        self.install("cloudflared")
        binary = self.binary("cloudflared")
        receipt = self.state.read("cloudflared", binary)
        artifact = self.cache.artifacts / "cloudflared" / receipt["cache_key"]
        (artifact / "files/cloudflared").write_bytes(b"poison")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        binary.unlink()
        self.probed.clear()
        with (
            patch.object(
                self.client, "download_and_extract", return_value=(False, "offline")
            ),
            self.assertRaises(standalone_runtime.StandaloneRuntimeError),
        ):
            self.install("cloudflared")
        self.assertEqual([], self.probed)
        self.assertFalse(binary.exists())
        self.assertEqual(receipt, self.state.read("cloudflared", binary))

    def test_force_resolves_new_target_and_failed_probe_preserves_program_and_receipt(
        self,
    ):
        self.install("altmount")
        binary = self.binary("altmount")
        before, receipt = binary.read_bytes(), self.state.read("altmount", binary)
        self.version = "v2.0.0"
        with (
            patch.object(
                standalone_runtime,
                "probe_native_version",
                side_effect=standalone_runtime.StandaloneRuntimeError("not qualified"),
            ),
            self.assertRaisesRegex(
                standalone_runtime.StandaloneRuntimeError, "not qualified"
            ),
        ):
            self.install("altmount", force=True)
        self.assertEqual(before, binary.read_bytes())
        self.assertEqual(receipt, self.state.read("altmount", binary))

    def test_authelia_bad_published_checksum_refuses_before_any_execution(self):
        original = self.fetch

        def bad_checksum(url, *args, **kwargs):
            result = original(url, *args, **kwargs)
            if url.endswith("checksums.sha256"):
                result.content = (
                    "0" * 64 + "  " + self.asset("authelia") + "\n"
                ).encode()
            return result

        with (
            patch.object(self.client, "fetch_with_retries", side_effect=bad_checksum),
            self.assertRaises(authelia_settings.AutheliaSetupError),
        ):
            self.install("authelia")
        self.assertEqual([], self.probed)
        self.assertFalse(self.binary("authelia").exists())

    def test_native_archive_ambiguity_or_unsafe_url_never_replaces_old_runtime(self):
        with (
            patch.object(
                self.client,
                "fetch_github_release_info",
                return_value=(
                    {
                        "tag_name": self.version,
                        "assets": [
                            {
                                "name": self.asset("altmount"),
                                "browser_download_url": "http://example.test/native.tar.gz",
                            }
                        ],
                    },
                    None,
                ),
            ),
            self.assertRaises(standalone_runtime.StandaloneRuntimeError),
        ):
            self.install("altmount")
        self.assertFalse(self.binary("altmount").exists())
        self.assertEqual([], self.probed)

    def test_explicit_pin_change_does_not_fall_back_to_old_legacy_executable(self):
        for service in self.configs:
            self.install(service)
        self.version = "v2.0.0"
        for service in self.configs:
            with self.subTest(service=service):
                self.configs[service].update(
                    pinned_version=self.version,
                    release_version=self.version,
                    version=self.version,
                )
                self.install(service)
                expected = (
                    self.version.lstrip("v")
                    if service == "cloudflared"
                    else self.version
                )
                self.assertEqual(
                    expected,
                    self.state.read(service, self.binary(service))["identity"][
                        "version"
                    ],
                )
                self.assertEqual(
                    f"qualified:{service}:{expected}".encode(),
                    self.binary(service).read_bytes(),
                )

    def test_altmount_selection_change_during_probe_cannot_save_receipt(self):
        def change(*args, **kwargs):
            self.probe(*args, **kwargs)
            self.configs["altmount"]["pinned_version"] = "v2.0.0"

        with (
            patch.object(
                standalone_runtime, "probe_native_version", side_effect=change
            ),
            self.assertRaisesRegex(
                standalone_runtime.StandaloneRuntimeError, "changed during preparation"
            ),
        ):
            self.install("altmount")
        self.assertIsNone(self.state.read("altmount", self.binary("altmount")))
        self.assertFalse(self.binary("altmount").exists())

    def test_clean_custom_traefik_url_is_opaque_in_receipt_and_restores_offline(self):
        url = "https://downloads.example.test/traefik.tar.gz"
        response = SimpleNamespace(
            status_code=200,
            url=url,
            content=self.archive("traefik"),
            headers={"Content-Type": "application/gzip"},
        )
        with (
            patch.dict(os.environ, {"TRAEFIK_DOWNLOAD_URL": url}),
            patch.object(self.client, "fetch_with_retries", return_value=response),
        ):
            self.install("traefik")
            receipt = self.state.read("traefik", self.binary("traefik"))
            self.assertNotIn("package_url", receipt["identity"])
            self.assertNotIn(url, json.dumps(receipt))
            self.binary("traefik").unlink()
            with patch.object(
                self.client, "fetch_with_retries", side_effect=AssertionError("offline")
            ):
                self.install("traefik")
            self.assertEqual(
                b"qualified:traefik:v1.2.3", self.binary("traefik").read_bytes()
            )

    def test_private_traefik_url_never_enters_cache_receipt_or_download_index(self):
        url = "https://operator:private-token@downloads.example.test/traefik.tar.gz?key=private-query"
        response = Mock(status_code=200, url=url)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.iter_content.return_value = [self.archive("traefik")]
        self.configs["traefik"]["version"] = self.version
        with (
            patch.dict(os.environ, {"TRAEFIK_DOWNLOAD_URL": url}),
            patch.object(standalone_runtime.requests, "get", return_value=response),
        ):
            self.install("traefik")
        self.assertEqual(
            b"qualified:traefik:v1.2.3", self.binary("traefik").read_bytes()
        )
        self.assertIsNone(self.state.read("traefik", self.binary("traefik")))
        self.assertFalse(self.cache.root.exists())
        self.assertEqual(
            "must never enter executable cache",
            (self.binary("traefik").parent / "operator-secret.json").read_text(),
        )

    def test_known_legacy_marker_pin_mismatch_prepares_requested_release(self):
        for service in self.configs:
            binary = self.binary(service)
            binary.write_bytes(b"old legacy executable")
            binary.chmod(0o755)
            (
                binary.parent / ("VERSION" if service == "traefik" else "version.txt")
            ).write_text("v0.1.0")
            self.configs[service].update(
                pinned_version=self.version,
                release_version=self.version,
                version=self.version,
            )
            with self.subTest(service=service):
                self.install(service)
                expected = (
                    self.version.lstrip("v")
                    if service == "cloudflared"
                    else self.version
                )
                self.assertEqual(
                    f"qualified:{service}:{expected}".encode(), binary.read_bytes()
                )
                self.assertEqual(
                    expected,
                    self.state.read(service, binary)["identity"]["version"],
                )

    def named(self, service, provider="default", **options):
        directory = self.root / service / provider
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "retained-secret").write_text("provider-private-state")
        config = {"config_dir": str(directory), **options.pop("config", {})}
        record = standalone_runtime.install_named_native_release(
            service,
            config,
            downloader=self.client,
            install_state=self.state,
            cache=self.cache,
            compatibility=self.compatibility,
            **options,
        )
        return directory / service, record

    def test_decypharr_and_zurg_recreate_exact_native_release_without_network(self):
        for service in ("decypharr", "zurg"):
            with self.subTest(service=service):
                binary, first = self.named(service)
                binary.unlink()
                with (
                    patch.object(
                        self.client,
                        "get_latest_release",
                        side_effect=AssertionError("no latest"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_github_release_info",
                        side_effect=AssertionError("no release"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_with_retries",
                        side_effect=AssertionError("offline"),
                    ),
                ):
                    _, restored = self.named(service)
                self.assertEqual("restored", restored["runtime_cache_status"])
                self.assertEqual(first["identity"], restored["identity"])
                self.assertEqual(
                    first["artifact_manifest_sha256"],
                    restored["artifact_manifest_sha256"],
                )
                self.assertEqual(
                    "provider-private-state",
                    (binary.parent / "retained-secret").read_text(),
                )
                artifact = self.cache.artifacts / service / first["cache_key"] / "files"
                self.assertEqual([service], [path.name for path in artifact.iterdir()])

    def test_bound_native_release_reuses_live_channel_on_followup_setup(self):
        for service in ("decypharr", "zurg"):
            with self.subTest(service=service):
                config = {"release_version_enabled": True, "release_version": "latest"}
                self.client.get_latest_release.side_effect = AssertionError(
                    "tag must not move"
                )
                binary, saved = self.named(
                    service, config=config, force=True, resolved_release=self.version
                )
                self.assertEqual(json.loads(saved["selector"])["release"], "latest")
                _, reused = self.named(service, config=config)
                self.assertEqual(reused["runtime_cache_status"], "reused")
                self.assertEqual(saved["identity"], reused["identity"])
                self.assertEqual(
                    binary.read_bytes(), f"qualified:{service}:{self.version}".encode()
                )

    def test_bound_release_keeps_activation_guard_on_the_live_config(self):
        for service in ("decypharr", "zurg", "altmount", "cloudflared", "authelia"):
            for field, value in (
                ("release_version", "v1.4.0"),
                ("config_dir", str(self.root / "later")),
            ):
                with self.subTest(service=service, field=field):
                    root = self.root / ("guard-" + service + "-" + field)
                    root.mkdir()
                    config = dict(
                        process_name="Example",
                        config_dir=str(root),
                        install_dir=str(root),
                        release_version_enabled=True,
                        release_version="latest",
                    )

                    def change(*args, **kwargs):
                        self.probe(*args, **kwargs)
                        config[field] = value

                    with (
                        patch(
                            "utils.prebuilt_runtime.runtime_install_state",
                            return_value=self.state,
                        ),
                        patch(
                            "utils.prebuilt_runtime.InstallCache",
                            return_value=self.cache,
                        ),
                        patch(
                            "utils.prebuilt_runtime.install_cache_root",
                            return_value=self.cache.root,
                        ),
                        patch.object(
                            standalone_runtime,
                            "probe_native_version",
                            side_effect=change,
                        ),
                        patch.object(setup, "additional_setup") as after,
                    ):
                        success, error = setup.setup_release_version(
                            Mock(),
                            config,
                            "Example",
                            service,
                            resolved_release=self.version,
                        )
                    self.assertFalse(success, error)
                    self.assertIn("changed during preparation", error)
                    self.assertEqual(config[field], value)
                    self.assertFalse((root / service).exists())
                    self.assertIsNone(self.state.read(service, root / service))
                    after.assert_not_called()

    def test_unpin_advisory_uses_actual_provider_instance_and_restores_offline(self):
        config = {"process_name": "Zurg Family"}
        binary, old = self.named("zurg", config=config, selector=self.version)
        self.version = "v2.0.0"
        with patch("utils.dependencies.get_api_state") as api:
            self.named("zurg", config=config)
        name, status = api.return_value.set_update_status.call_args.args
        self.assertEqual("Zurg Family", name)
        self.assertEqual(self.version, status["major_update_version"])
        binary.unlink()
        self.client.get_latest_release.side_effect = lambda *a, **kw: (None, "offline")
        self.client.fetch_with_retries.side_effect = AssertionError("no download")
        _, restored = self.named("zurg", config=config)
        self.assertEqual("restored", restored["runtime_cache_status"])
        self.assertEqual(old["identity"], restored["identity"])
        self.assertEqual(old["selector"], restored["selector"])

    def test_zurg_nightly_and_provider_runtime_identities_stay_separate(self):
        config = {"release_version_enabled": True, "release_version": "nightly"}
        first, receipt = self.named("zurg", "provider-one", config=config)
        self.client.get_latest_release.assert_called_with(
            "debridmediamanager", "zurg-testing", nightly=True
        )
        second, _ = self.named("zurg", "provider-two", config=config)
        first.unlink()
        with patch.object(
            self.client,
            "get_latest_release",
            side_effect=AssertionError("offline nightly must not advance"),
        ):
            _, restored = self.named("zurg", "provider-one", config=config)
        self.assertEqual(receipt["identity"], restored["identity"])
        self.assertTrue(second.is_file())
        self.assertNotEqual(
            self.state.read("zurg", first)["runtime_dir"],
            self.state.read("zurg", second)["runtime_dir"],
        )

    def test_marker_symlink_never_reads_or_overwrites_foreign_data(self):
        protected = self.root / "protected-controller.json"
        protected.write_text("protected-original")
        marker = self.root / "version.txt"
        marker.symlink_to(protected)
        self.assertIsNone(standalone_runtime.read_native_version_marker(marker))
        standalone_runtime.write_native_marker(marker, "v1.2.3")
        self.assertEqual("protected-original", protected.read_text())
        self.assertFalse(marker.is_symlink())
        self.assertEqual("v1.2.3", marker.read_text())

    def test_redirected_release_identity_uses_authoritative_canonical_repository(self):
        release = {
            "html_url": "https://github.com/kipsilabs/altmount/releases/tag/v0.4.0"
        }
        url = "https://github.com/kipsilabs/altmount/releases/download/v0.4.0/altmount-cli_v0.4.0_linux_arm64.tar.gz"
        identity = standalone_runtime._identity(
            "altmount",
            "v0.4.0",
            "linux-arm64",
            url,
            owner="javi11",
            repository="altmount",
            release=release,
        )
        self.assertEqual("kipsilabs", identity["repo_owner"])
        with self.assertRaisesRegex(
            standalone_runtime.StandaloneRuntimeError,
            "authoritative release repository",
        ):
            standalone_runtime._identity(
                "altmount",
                "v0.4.0",
                "linux-arm64",
                url.replace("kipsilabs/altmount", "another/project"),
                owner="javi11",
                repository="altmount",
                release=release,
            )

    def test_help_probe_uses_only_private_home_and_reaps_its_process_group(self):
        candidate = self.root / "private-help"
        candidate.mkdir()
        process = Mock(pid=12345)
        process.wait.return_value = 0
        created = {}

        def launch(command, **kwargs):
            self.assertEqual([str(candidate / "decypharr"), "-h"], command)
            kwargs["stdout"].write(b"Usage of decypharr:\n  -config path\n")
            created.update(kwargs)
            return process

        with (
            patch.object(standalone_runtime.subprocess, "Popen", side_effect=launch),
            patch.object(standalone_runtime.os, "killpg") as kill,
        ):
            self.native_probe(
                candidate,
                {"version": "v2.7.2"},
                filename="decypharr",
                arguments=("-h",),
                required_tokens=("Usage", "-config"),
            )
        self.assertEqual(2, process.wait.call_count)
        kill.assert_called_once_with(12345, standalone_runtime.signal.SIGKILL)
        self.assertTrue(created["start_new_session"])
        self.assertFalse(Path(created["env"]["HOME"]).exists())
        self.assertNotIn("TUNNEL_TOKEN", created["env"])
        self.assertEqual([], list(candidate.iterdir()))

    def test_cloudflared_numeric_pin_uses_real_unprefixed_tag_for_both_spellings(self):
        self.version = "2026.12.0"
        for index, configured in enumerate(("2026.12.0", "v2026.12.0")):
            with self.subTest(configured=configured):
                directory = self.root / f"cloud-pin-{index}"
                directory.mkdir()
                self.configs["cloudflared"].update(
                    config_dir=str(directory), pinned_version=configured
                )
                self.client.fetch_github_release_info.reset_mock()
                self.install("cloudflared")
                self.client.fetch_github_release_info.assert_called_once_with(
                    "cloudflare", "cloudflared", "2026.12.0"
                )
                receipt = self.state.read("cloudflared", self.binary("cloudflared"))
                self.assertEqual("2026.12.0", receipt["identity"]["release_tag"])
                self.assertIn(
                    "/download/2026.12.0/", receipt["identity"]["package_url"]
                )
        self.client.get_latest_release.assert_not_called()
        self.assertEqual("latest", setup._normalize_cloudflared_version("latest"))


if __name__ == "__main__":
    unittest.main()
