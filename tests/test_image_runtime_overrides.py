"""A fresh image wins by default; explicit accepted source pins remain exact."""

from contextlib import nullcontext
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

from utils import download
from utils import image_runtime_overrides as overrides
from utils import runtime_origins as origins
from utils.install_cache import InstallCache
from utils.major_updates import MajorUpdateRequired, major_update_scope
from utils.runtime_install_state import RuntimeInstallState, RuntimeInstallStateError


class ImageRuntimeOverrideTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.paths = {
            service: str(self.root / service) for service in overrides.SERVICES
        }
        self.enterContext(patch.object(origins, "RUNTIME_PATHS", self.paths))
        self.enterContext(patch.object(origins, "TRUSTED_UID", os.geteuid()))
        self.cache = InstallCache(root=self.root / "cache")
        self.state = RuntimeInstallState(
            self.root / "controller.json", persistence_work=lambda: nullcontext()
        )
        self.enterContext(
            patch(
                "utils.transactional_install.install_cache_root",
                return_value=self.cache.root,
            )
        )
        self.enterContext(
            patch.object(overrides, "install_cache_enabled", return_value=True)
        )
        self.enterContext(patch.object(download, "INSTALL_CACHE", self.cache))
        self.client = download.Downloader()
        self.client.get_latest_release = Mock(return_value=("v1.2.3", None))
        self.client.get_ref_commit_sha = Mock(return_value=("a" * 40, None))
        self.client.fetch_with_retries = Mock(side_effect=self.response)
        self.built, self.executed = [], []
        self.origins = {}
        self.configs = {}
        for service in overrides.SERVICES:
            runtime = Path(self.paths[service])
            self.baked(service, "A")
            owner, repository = {
                "dumb_frontend": ("I-am-PUID-0", "dmbdb"),
                "cli_debrid": ("godver3", "clyde"),
                "zilean": ("iPromKnight", "zilean"),
            }[service]
            self.configs[service] = {
                "config_dir": str(runtime),
                "repo_owner": owner,
                "repo_name": repository,
            }
            self.origins[service] = self.origin(service, "A")

    def baked(self, service, stamp):
        root = Path(self.paths[service])
        root.mkdir(parents=True, exist_ok=True)
        if service == "dumb_frontend":
            files = {
                "package.json": '{"name":"fixture","version":"1.0.0"}',
                ".output/server/index.mjs": "// baked " + stamp,
            }
        elif service == "cli_debrid":
            files = {
                "main.py": "# baked " + stamp,
                "utilities/__init__.py": "",
                "utilities/settings.py": "def fixture_api(): return 'baked-"
                + stamp
                + "'\n",
                "utilities/paths.py": "# public path helpers\n",
                "utilities/builtin_engine.py": "# public engine helpers\n",
                "venv/pyvenv.cfg": "image Python " + stamp,
                "venv/bin/python": "protected image Python " + stamp,
            }
        else:
            files = {
                "app/zilean-api.runtimeconfig.json": '{"runtimeOptions":{"tfm":"net10.0"}}',
                "app/scraper.runtimeconfig.json": '{"runtimeOptions":{"tfm":"net10.0"}}',
                "app/zilean-api.dll": "baked " + stamp,
                "venv/pyvenv.cfg": "image Python " + stamp,
                "venv/bin/python": "protected image Python " + stamp,
            }
        for name, value in files.items():
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(value)
            file.chmod(0o755 if name.endswith("/python") else 0o644)

    def origin(
        self, service, stamp, *, source_kind="release", ref="v1.0.0", commit="b" * 40
    ):
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        identity = {
            "service_key": service,
            "build_id_sha256": digest("build" + stamp),
            "controller_sha256": digest("controller" + stamp),
            "recipe_sha256": digest("recipe"),
            "abi_sha256": digest("abi" + stamp),
            "repository": {
                "dumb_frontend": "I-am-PUID-0/dmbdb",
                "cli_debrid": "godver3/clyde",
                "zilean": "iPromKnight/zilean",
            }[service],
            "source_kind": source_kind,
            "requested_ref": ref,
            "source_commit": commit,
            "package_version": "1.0.0",
        }
        record = {
            "runtime_dir": self.paths[service],
            "baked_manifest_sha256": origins.program_manifest_sha256(
                service, self.paths[service]
            ),
            "identity": identity,
        }
        record["origin_sha256"] = hashlib.sha256(
            json.dumps(
                record, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode()
        ).hexdigest()
        return record

    def response(self, url, *_args, **_kwargs):
        source = io.BytesIO()
        repository = url.split("/")[-3]
        commit = url.split("/")[-1].removesuffix(".zip")
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(
                zipfile.ZipInfo(
                    repository + "-" + commit + "/source-proof.txt",
                    date_time=(1980, 1, 1, 0, 0, 0),
                ),
                commit,
            )
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"Content-Type": "application/zip"},
            content=source.getvalue(),
        )

    def build(self, service, source, runtime, identity, _cache):
        self.assertEqual(
            identity["commit_sha"], (source / "source-proof.txt").read_text()
        )
        self.built.append((service, identity["commit_sha"]))
        if service == "dumb_frontend":
            files = {
                "package.json": '{"name":"fixture","version":"1.2.3"}',
                ".output/server/index.mjs": "// qualified override "
                + identity["commit_sha"],
            }
        elif service == "cli_debrid":
            files = {
                "main.py": "# qualified override " + identity["commit_sha"],
                "utilities/__init__.py": "",
                "utilities/settings.py": "def fixture_api(): return 'accepted-"
                + identity["commit_sha"]
                + "'\n",
                "utilities/paths.py": "# accepted public path helpers\n",
                "utilities/builtin_engine.py": "# accepted public engine helpers\n",
                "venv/pyvenv.cfg": "fixed runtime " + str(runtime),
                "venv/bin/python": "qualified interpreter",
            }
        else:
            files = {
                "app/zilean-api.runtimeconfig.json": '{"runtimeOptions":{"tfm":"net10.0"}}',
                "app/scraper.runtimeconfig.json": '{"runtimeOptions":{"tfm":"net10.0"}}',
                "app/zilean-api.dll": "qualified override " + identity["commit_sha"],
                "app/wwwroot/index.html": "qualified Zilean public assets",
                "venv/pyvenv.cfg": "fixed runtime " + str(runtime),
                "venv/bin/python": "qualified interpreter",
            }
        for name, text in files.items():
            file = source / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            file.chmod(0o755 if name.endswith("/python") else 0o644)

    def probe(self, service, root, identity, _cache):
        self.assertEqual([], overrides._opaque(service, root))
        self.assertEqual(
            identity["commit_sha"], (root / "source-proof.txt").read_text()
        )
        self.executed.append((service, identity["commit_sha"]))
        if service == "cli_debrid":
            command = (
                "import sys;sys.path.insert(0,"
                + repr(str(root))
                + ");from utilities.settings import fixture_api;assert fixture_api()=="
                + repr("accepted-" + identity["commit_sha"])
            )
            subprocess.run(
                [sys.executable, "-I", "-B", "-c", command], check=True, timeout=15
            )

    def install(self, service, **options):
        return overrides.ensure_image_runtime_override(
            service,
            self.configs[service],
            origin=options.pop("origin", self.origins[service]),
            install_state=self.state,
            cache=self.cache,
            downloader=self.client,
            compatibility={
                "system": "Linux",
                "machine": "fixture",
                "builder": "image-runtime-override-v1",
            },
            builder=options.pop("builder", self.build),
            probe=options.pop("probe", self.probe),
            **options,
        )

    def recreate(self, service, stamp):
        # Replace only synthetic program bytes, retaining private/state leaves.
        transaction = overrides._ProgramTransaction(service, Path(self.paths[service]))
        transaction._clear(transaction.target)
        self.baked(service, stamp)

    def private(self, service):
        root = Path(self.paths[service])
        env = root / ".env"
        env.write_text("OPERATOR_SECRET=synthetic-private-value")
        if service == "cli_debrid":
            data = self.root / "persistent-cli-data"
            data.mkdir(exist_ok=True)
            (data / "library.db").write_text("preserved")
            (root / "data").symlink_to(data, target_is_directory=True)
        elif service == "zilean":
            data = root / "app/data"
            data.mkdir(parents=True, exist_ok=True)
            (data / "settings.json").write_text("private settings")
        return env, env.stat().st_ino

    def _configure_zilean_public_layout(self):
        """Run the real configure-phase producer without unrelated services."""
        from utils import setup

        tree = ast.parse(Path(setup.__file__).read_text())
        function = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_setup_project_inner"
        )
        blocks = [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.If)
            and ast.unparse(node.test) == "configure_phase and key == 'zilean'"
        ]
        self.assertEqual(len(blocks), 1)
        wrapper = ast.FunctionDef(
            name="configure_fixture",
            args=ast.arguments(
                posonlyargs=[],
                args=[],
                vararg=None,
                kwonlyargs=[],
                kw_defaults=[],
                kwarg=None,
                defaults=[],
            ),
            body=[*blocks[0].body, ast.Return(value=ast.Constant(value=None))],
            decorator_list=[],
        )
        module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
        namespace = dict(vars(setup))
        namespace.update(
            config=self.configs["zilean"],
            CONFIG_MANAGER=SimpleNamespace(get=lambda *_args, **_kwargs: {}),
            logger=Mock(),
        )
        with patch.object(setup, "chown_recursive", return_value=(True, None)):
            # Execute only this repository's AST-selected configure branch.
            exec(compile(module, setup.__file__, "exec"), namespace)  # noqa: S102
            self.assertIsNone(namespace["configure_fixture"]())

    def _legacy_zilean_with_configured_alias(self, *, cached=False):
        """Construct the protected pre-fix receipt, then its late public alias."""
        service = "zilean"
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        self.install(service)
        runtime = Path(self.paths[service])
        alias = runtime / "wwwroot"
        if alias.is_symlink():
            alias.unlink()
        self.assertFalse(alias.exists())
        accepted = self.state.read(service, runtime)
        legacy_digest = origins.program_manifest_sha256(service, runtime)
        cache_key = None
        if cached:
            candidate = self.root / "legacy-zilean-cache-candidate"
            overrides._project(service, runtime, candidate)
            overrides.normalize_candidate(candidate, service_key=service)
            self.assertEqual(
                legacy_digest, origins.program_manifest_sha256(service, candidate)
            )
            cache_key, stored = overrides._store(
                service,
                self.cache,
                candidate,
                accepted["selector"],
                accepted["identity"],
                accepted["compatibility"],
            )
            self.assertIsNotNone(cache_key)
            self.assertEqual(legacy_digest, stored)
        legacy = self.state.write(
            service,
            runtime,
            selector=accepted["selector"],
            identity=accepted["identity"],
            compatibility=accepted["compatibility"],
            cache_key=cache_key,
            artifact_manifest_sha256=legacy_digest,
            package_sha256=accepted["package_sha256"],
        )
        alias.symlink_to(runtime / "app/wwwroot", target_is_directory=True)
        return legacy, secret, inode

    def _build_tools(self):
        # The runtime imports setup lazily. Supply only its external tool seams
        # without importing the controller or depending on test discovery order.
        setup = SimpleNamespace(
            _validate_cli_debrid_source=Mock(return_value=(True, None)),
            setup_python_environment=Mock(return_value=(True, None)),
            setup_dotnet_environment=Mock(return_value=(True, None)),
            setup_pnpm_environment=Mock(side_effect=AssertionError("unexpected pnpm")),
        )
        self.enterContext(patch.dict(sys.modules, {"utils.setup": setup}))
        return setup

    def test_cli_debrid_build_and_probe_leave_node_cache_absent(self):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        build = self._build_tools().setup_python_environment
        with (
            patch.object(overrides, "prepare_python_payload"),
            patch.object(overrides, "_run") as run,
        ):
            overrides._build(service, runtime, runtime, {}, self.cache)
            overrides._probe(service, runtime, {}, self.cache)

        self.assertFalse((self.cache.root / "dependencies/node-program").exists())
        self.assertNotIn("npm_config_cache", build.call_args.args[0].base_env)
        self.assertTrue(run.called)
        for call in run.call_args_list:
            self.assertNotIn("npm_config_cache", call.args[2])

    def _assert_zilean_ignores_node_cache(self, leaf):
        # Exercise the real build and probe; stub only the toolchain and its output.
        service = "zilean"
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        before = leaf.lstat()

        def payload(source, runtime, *, venv_name):
            self.build(service, source, runtime, {"commit_sha": "a" * 40}, self.cache)

        setup = self._build_tools()
        with (
            patch(
                "utils.chaptarr_installer._prepare_dotnet_sdk",
                return_value=("/fixture/dotnet", "10.0.100"),
            ) as sdk,
            patch(
                "utils.chaptarr_installer._prepare_build_tools",
                side_effect=AssertionError("Zilean must not provision Node or Yarn"),
            ),
            patch.object(overrides, "prepare_python_payload", side_effect=payload),
            patch.object(
                overrides, "_run", return_value="Microsoft.AspNetCore.App 10.0.1"
            ) as run,
        ):
            built = self.install(service, builder=None, probe=None)
            self.assertEqual("built", built["runtime_cache_status"])
            self.recreate(service, "A")
            with patch.object(
                self.client,
                "download_and_extract",
                side_effect=AssertionError("offline"),
            ):
                restored = self.install(service, builder=None, probe=None)

        self.assertEqual("restored", restored["runtime_cache_status"])
        self.assertEqual(built["identity"], restored["identity"])
        sdk.assert_called_once()
        self.assertNotIn("npm_config_cache", sdk.call_args.args[1])
        self.assertEqual(
            2,
            sum(
                call.args[0] == ["dotnet", "--list-runtimes"]
                for call in run.call_args_list
            ),
        )
        self.assertTrue(os.path.samestat(before, leaf.lstat()))
        self.assertEqual(before.st_mode, leaf.lstat().st_mode)

        # The exact same leaf must still fail closed before a real Node build.
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "dependency-cache"
        ):
            self.install("dumb_frontend", force=True, builder=None)
        setup.setup_pnpm_environment.assert_not_called()

    def test_zilean_rejects_redirected_dotnet_cache_before_sdk_setup(self):
        tools = self.cache.root / "dependencies/image-runtime-dotnet"
        tools.parent.mkdir(parents=True, exist_ok=True)
        target = self.root / "unrelated"
        target.mkdir()
        tools.symlink_to(target, target_is_directory=True)
        runtime = Path(self.paths["zilean"])
        self._build_tools()
        with (
            patch("utils.chaptarr_installer._prepare_dotnet_sdk") as prepare,
            self.assertRaisesRegex(overrides.ImageRuntimeOverrideError, "private .NET"),
        ):
            overrides._build("zilean", runtime, runtime, {}, self.cache)
        prepare.assert_not_called()
        self.assertEqual([], list(target.iterdir()))

    def test_zilean_ignores_writable_node_cache(self):
        leaf = self.cache.root / "dependencies/node-program"
        leaf.mkdir(parents=True)
        leaf.chmod(0o777)
        self._assert_zilean_ignores_node_cache(leaf)

    def test_zilean_ignores_foreign_node_cache(self):
        leaf = self.cache.root / "dependencies/node-program"
        leaf.mkdir(mode=0o700, parents=True)
        lstat = Path.lstat

        def foreign_owner(path):
            info = lstat(path)
            if path != leaf:
                return info
            fields = list(info)
            fields[stat.ST_UID] += 1
            return os.stat_result(fields)

        with patch.object(Path, "lstat", foreign_owner):
            self._assert_zilean_ignores_node_cache(leaf)

    def test_zilean_ignores_redirected_node_cache(self):
        leaf = self.cache.root / "dependencies/node-program"
        leaf.parent.mkdir(parents=True)
        target = self.root / "other"
        target.mkdir()
        leaf.symlink_to(target, target_is_directory=True)
        self._assert_zilean_ignores_node_cache(leaf)
        self.assertEqual([], list(target.iterdir()))

    def test_zilean_fork_configuration_and_warm_restart_keep_the_accepted_manifest(
        self,
    ):
        service = "zilean"
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        settings = Path(self.paths[service]) / "app/data/settings.json"
        settings_inode = settings.stat().st_ino
        self.assertEqual("built", self.install(service)["runtime_cache_status"])
        accepted = self.state.read(service, self.paths[service])
        self._configure_zilean_public_layout()
        with (
            patch.object(
                self.client, "fetch_with_retries", side_effect=AssertionError("offline")
            ),
            patch.object(
                self.client,
                "get_ref_commit_sha",
                side_effect=AssertionError("no source resolution"),
            ),
        ):
            result = self.install(
                service, builder=Mock(side_effect=AssertionError("no rebuild"))
            )
        self.assertEqual("reused", result["runtime_cache_status"])
        alias = Path(self.paths[service]) / "wwwroot"
        self.assertTrue(alias.is_symlink())
        self.assertEqual("app/wwwroot", os.readlink(alias))
        self.assertEqual(accepted, self.state.read(service, self.paths[service]))
        self.assertEqual(
            accepted["artifact_manifest_sha256"],
            origins.program_manifest_sha256(service, self.paths[service]),
        )
        self.assertEqual(inode, secret.stat().st_ino)
        self.assertEqual(settings_inode, settings.stat().st_ino)

    def test_zilean_without_public_assets_never_gains_a_dangling_configure_alias(self):
        service = "zilean"
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)

        def build_without_assets(*arguments):
            self.build(*arguments)
            shutil.rmtree(arguments[1] / "app/wwwroot")

        self.install(service, builder=build_without_assets)
        accepted = self.state.read(service, self.paths[service])
        self._configure_zilean_public_layout()
        self.assertFalse(os.path.lexists(Path(self.paths[service]) / "wwwroot"))
        self.assertEqual("reused", self.install(service)["runtime_cache_status"])
        self.assertEqual(accepted, self.state.read(service, self.paths[service]))

    def test_retained_old_cache_ancestors_are_qualified_without_copying_cache(self):
        service = "zilean"
        runtime = Path(self.paths[service])
        old = runtime / "venv/lib/python3.11/site-packages/oldpkg"
        old.mkdir(parents=True)
        (old / "old.py").write_text("old program bytes\n")
        cached = old / "__pycache__"
        cached.mkdir()
        bytecode = cached / "old.cpython-311.pyc"
        bytecode.write_bytes(b"retained private cache bytes")
        self.origins[service] = self.origin(service, "A")
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        data = runtime / "app/data"
        data.chmod(0o777)
        metadata = {
            path: (
                path.stat().st_dev,
                path.stat().st_ino,
                path.stat().st_uid,
                path.stat().st_gid,
                stat.S_IMODE(path.stat().st_mode),
            )
            for path in (runtime, runtime / "app", data, old, cached, bytecode)
        }
        result = self.install(service)
        self.assertEqual(result["runtime_cache_status"], "built")
        for path, expected in metadata.items():
            info = path.stat()
            self.assertEqual(
                (
                    info.st_dev,
                    info.st_ino,
                    info.st_uid,
                    info.st_gid,
                    stat.S_IMODE(info.st_mode),
                ),
                expected,
            )
        self.assertFalse((old / "old.py").exists())
        self.assertEqual(bytecode.read_bytes(), b"retained private cache bytes")
        self.assertEqual(secret.stat().st_ino, inode)
        self.assertEqual(
            result["artifact_manifest_sha256"],
            origins.program_manifest_sha256(service, runtime),
        )
        artifact = self.cache.artifacts / service / result["cache_key"] / "files"
        self.assertTrue(
            (artifact / "venv/lib/python3.11/site-packages/oldpkg").is_dir()
        )
        self.assertFalse(
            (artifact / "venv/lib/python3.11/site-packages/oldpkg/__pycache__").exists()
        )

    def test_existing_runtime_root_access_mode_is_never_widened(self):
        service = "zilean"
        runtime = Path(self.paths[service])
        runtime.chmod(0o700)
        self.origins[service] = self.origin(service, "A")
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        before = runtime.stat()
        self.install(service)
        after = runtime.stat()
        self.assertEqual(
            (
                after.st_dev,
                after.st_ino,
                after.st_uid,
                after.st_gid,
                stat.S_IMODE(after.st_mode),
            ),
            (before.st_dev, before.st_ino, before.st_uid, before.st_gid, 0o700),
        )
        self.assertEqual(secret.stat().st_ino, inode)

    def test_verified_retained_parent_modes_apply_only_to_new_candidate(self):
        service = "zilean"
        runtime = Path(self.paths[service])
        app = runtime / "app"
        app.chmod(0o750)
        self.origins[service] = self.origin(service, "A")
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        before = app.stat()
        probe = self.probe

        def inspect_candidate(*arguments):
            self.assertEqual(stat.S_IMODE((arguments[1] / "app").stat().st_mode), 0o750)
            self.assertEqual(
                (app.stat().st_ino, stat.S_IMODE(app.stat().st_mode)),
                (before.st_ino, 0o750),
            )
            return probe(*arguments)

        self.install(service, probe=inspect_candidate)
        self.assertEqual(
            (
                app.stat().st_dev,
                app.stat().st_ino,
                app.stat().st_uid,
                app.stat().st_gid,
                stat.S_IMODE(app.stat().st_mode),
            ),
            (before.st_dev, before.st_ino, before.st_uid, before.st_gid, 0o750),
        )
        self.assertEqual(secret.stat().st_ino, inode)

    def _retained_cache_fixture(self):
        service = "zilean"
        runtime = Path(self.paths[service])
        parent = runtime / "venv/old-package"
        parent.mkdir()
        private = parent / "__pycache__"
        private.mkdir()
        cached = private / "old.cpython-311.pyc"
        cached.write_bytes(b"private retained bytecode")
        self.origins[service] = self.origin(service, "A")
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        return runtime, parent, private, cached, secret, inode

    def test_retained_parent_collision_refuses_without_adopting_code_or_private_data(
        self,
    ):
        runtime, parent, _private, cached, secret, inode = (
            self._retained_cache_fixture()
        )
        before = origins.program_manifest_sha256("zilean", runtime)
        builder = self.build
        probe = Mock(side_effect=AssertionError("must reject before probe"))

        def conflicting(*arguments):
            builder(*arguments)
            (arguments[1] / "venv/old-package").write_text("new conflicting file")

        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "real immutable"
        ):
            self.install("zilean", builder=conflicting, probe=probe)
        probe.assert_not_called()
        self.assertEqual(before, origins.program_manifest_sha256("zilean", runtime))
        self.assertTrue(parent.is_dir())
        self.assertEqual(cached.read_bytes(), b"private retained bytecode")
        self.assertEqual(secret.stat().st_ino, inode)
        self.assertIsNone(self.state.read("zilean", runtime))

    def test_runtime_root_mode_race_stays_untouched_without_receipt_acceptance(self):
        service = "zilean"
        runtime = Path(self.paths[service])
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        before = origins.program_manifest_sha256(service, runtime)
        probe = self.probe

        def changed(*args):
            probe(*args)
            runtime.chmod(0o700)

        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "ancestry changed"
        ):
            self.install(service, probe=changed)
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        self.assertEqual(before, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(secret.stat().st_ino, inode)
        self.assertIsNone(self.state.read(service, runtime))

    def test_same_hash_retained_parent_inode_replacement_is_refused(self):
        runtime, parent, private, cached, _secret, _inode = (
            self._retained_cache_fixture()
        )
        before = origins.program_manifest_sha256("zilean", runtime)
        original_inode = parent.stat().st_ino
        cached_inode = cached.stat().st_ino
        probe = self.probe

        def replaced(*args):
            probe(*args)
            saved = self.root / "old-parent"
            parent.rename(saved)
            parent.mkdir(mode=0o755)
            (saved / "__pycache__").rename(private)
            self.assertEqual(before, origins.program_manifest_sha256("zilean", runtime))

        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "ancestry changed"
        ):
            self.install("zilean", probe=replaced)
        self.assertNotEqual(parent.stat().st_ino, original_inode)
        self.assertEqual(cached.stat().st_ino, cached_inode)
        self.assertIsNone(self.state.read("zilean", runtime))

    def test_mounted_retained_program_parent_is_refused_before_build(self):
        runtime, parent, _private, cached, _secret, _inode = (
            self._retained_cache_fixture()
        )
        builder = Mock(side_effect=AssertionError("mounted parent must not build"))
        mounts = overrides._program_mounts()
        with (
            patch.object(overrides, "_program_mounts", return_value=[*mounts, parent]),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "mounted program"
            ),
        ):
            self.install("zilean", builder=builder)
        builder.assert_not_called()
        self.assertTrue(cached.exists())

    def test_private_cache_and_data_leaves_are_never_traversed(self):
        runtime, _parent, private, cached, secret, inode = (
            self._retained_cache_fixture()
        )
        forbidden = {private.resolve(), (runtime / "app/data").resolve()}
        scandir = os.scandir

        def blocked(path):
            actual = (
                Path(os.readlink(f"/proc/self/fd/{path}"))
                if isinstance(path, int)
                else Path(path).resolve()
            )
            if any(actual == leaf or leaf in actual.parents for leaf in forbidden):
                raise AssertionError("retained private contents must remain opaque")
            return scandir(path)

        with patch.object(os, "scandir", side_effect=blocked):
            result = self.install("zilean")
        self.assertEqual(result["runtime_cache_status"], "built")
        self.assertEqual(secret.stat().st_ino, inode)
        self.assertEqual(cached.read_bytes(), b"private retained bytecode")

    def test_authenticated_cache_copy_requalification_and_receipt_failure_preserve_authority(
        self,
    ):
        service = "zilean"
        accepted, secret, inode = self._legacy_zilean_with_configured_alias(cached=True)
        runtime = Path(self.paths[service])
        bytecode = runtime / "venv/bin/__pycache__/held.cpython-311.pyc"
        bytecode.parent.mkdir()
        bytecode.write_bytes(b"retained")
        cached_inode = bytecode.stat().st_ino
        runtime.chmod(0o700)
        before = origins.program_manifest_sha256(service, runtime)
        artifact = self.cache.artifacts / service / accepted["cache_key"]
        old_manifest = (artifact / "manifest.json").read_bytes()
        old_digest = origins.program_manifest_sha256(service, artifact / "files")
        restore = self.cache.restore_artifact
        qualify = overrides._ProgramTransaction.qualify_retained_directories
        events = []

        def authenticate(*args, **kwargs):
            result = restore(*args, **kwargs)
            self.assertTrue(result[0])
            self.assertEqual(
                origins.program_manifest_sha256(service, args[2]),
                accepted["artifact_manifest_sha256"],
            )
            events.append("old cache copied")
            return result

        def requalify(transaction):
            self.assertEqual(events, ["old cache copied"])
            qualify(transaction)
            events.append("new candidate qualified")

        with (
            patch.object(self.cache, "restore_artifact", side_effect=authenticate),
            patch.object(
                overrides._ProgramTransaction, "qualify_retained_directories", requalify
            ),
            patch.object(
                self.state,
                "write",
                side_effect=RuntimeInstallStateError("receipt denied"),
            ),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "receipt denied"
            ),
        ):
            self.install(
                service,
                builder=Mock(side_effect=AssertionError("offline cache must restore")),
            )
        self.assertEqual(events, ["old cache copied", "new candidate qualified"])
        self.assertEqual(before, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        self.assertEqual(self.state.read(service, runtime), accepted)
        self.assertEqual((artifact / "manifest.json").read_bytes(), old_manifest)
        self.assertEqual(
            origins.program_manifest_sha256(service, artifact / "files"), old_digest
        )
        self.assertEqual(secret.stat().st_ino, inode)
        self.assertEqual(bytecode.stat().st_ino, cached_inode)
        self.assertEqual(len([p for p in artifact.parent.iterdir() if p.is_dir()]), 2)

    def test_created_runtime_root_replacement_holds_rollback(self):
        target = self.root / "new-zilean"
        transaction = overrides._ProgramTransaction("zilean", target)
        candidate = Path(transaction.prepare())
        overrides._project("zilean", self.paths["zilean"], candidate)
        overrides.normalize_candidate(candidate, service_key="zilean")
        transaction.qualify_retained_directories()
        transaction.activate()
        self.assertIn(Path(), transaction.created_directories)
        self.assertIn(Path("app"), transaction.created_directories)
        saved = self.root / "displaced-new-runtime"
        target.rename(saved)
        shutil.copytree(saved, target, symlinks=True)
        private = target / "app/data"
        private.mkdir()
        (private / "operator.txt").write_text("preserve")
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "ancestry changed"
        ):
            transaction.verify_retained_directories()
        self.assertFalse(transaction.rollback())
        self.assertEqual((private / "operator.txt").read_text(), "preserve")
        self.assertEqual(
            json.loads(transaction.journal.read_text())["state"],
            "image_program_rollback_hold",
        )

    def test_created_root_replaced_before_first_open_is_not_adopted_or_chmodded(self):
        target = self.root / "new-zilean"
        transaction = overrides._ProgramTransaction("zilean", target)
        candidate = Path(transaction.prepare())
        overrides._project("zilean", self.paths["zilean"], candidate)
        overrides.normalize_candidate(candidate, service_key="zilean")
        transaction.qualify_retained_directories()
        open_directory = overrides._program_directory
        swapped = False

        def replace(root, *args, **kwargs):
            nonlocal swapped
            if root == target and not swapped:
                swapped = True
                target.rename(self.root / "displaced-first-root")
                target.mkdir(mode=0o700)
                (target / "operator.txt").write_text("preserve")
            return open_directory(root, *args, **kwargs)

        with (
            patch.object(overrides, "_program_directory", side_effect=replace),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "ancestry changed"
            ),
        ):
            transaction.activate()
        self.assertTrue(swapped)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual((target / "operator.txt").read_text(), "preserve")
        self.assertFalse(transaction.rollback())
        self.assertEqual((target / "operator.txt").read_text(), "preserve")

    def test_created_root_replaced_before_clear_preserves_operator_entries(self):
        target = self.root / "new-zilean"
        transaction = overrides._ProgramTransaction("zilean", target)
        candidate = Path(transaction.prepare())
        overrides._project("zilean", self.paths["zilean"], candidate)
        overrides.normalize_candidate(candidate, service_key="zilean")
        transaction.qualify_retained_directories()
        clear = transaction._clear
        swapped = False

        def replace(directory, relative=Path()):
            nonlocal swapped
            if not swapped:
                swapped = True
                target.rename(self.root / "displaced-before-clear")
                target.mkdir(mode=0o700)
                (target / "operator.txt").write_text("preserve")
            return clear(directory, relative)

        with (
            patch.object(transaction, "_clear", side_effect=replace),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "ancestry changed"
            ),
        ):
            transaction.activate()
        self.assertTrue(swapped)
        self.assertEqual((target / "operator.txt").read_text(), "preserve")
        self.assertFalse(transaction.rollback())
        self.assertEqual((target / "operator.txt").read_text(), "preserve")

    def test_created_missing_ancestor_replacement_holds_rollback(self):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        self.private(service)
        build = self.build
        install = overrides._ProgramTransaction._install

        def source(*args):
            build(*args)
            logo = args[1] / "static/img/logo.txt"
            logo.parent.mkdir(parents=True)
            logo.write_text("new")

        def replace(transaction, source, target, relative=Path()):
            install(transaction, source, target, relative)
            if relative == Path("static/img"):
                target.rename(self.root / "displaced-new-img")
                target.mkdir(mode=0o755)
                (target / "operator.txt").write_text("preserve")

        with (
            patch.object(overrides._ProgramTransaction, "_install", replace),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "rollback is incomplete"
            ),
        ):
            self.install(service, builder=source)
        self.assertEqual((runtime / "static/img/operator.txt").read_text(), "preserve")
        self.assertIsNone(self.state.read(service, runtime))

    def test_created_ancestor_replaced_before_first_open_is_not_adopted(self):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        self.private(service)
        build = self.build
        open_directory = overrides._ProgramTransaction._open_directory
        swapped = False

        def source(*args):
            build(*args)
            logo = args[1] / "static/img/logo.txt"
            logo.parent.mkdir(parents=True)
            logo.write_text("new")

        def replace(transaction, root, relative, **kwargs):
            nonlocal swapped
            if (
                root == runtime
                and relative == Path("static/img")
                and (runtime / relative).exists()
                and not swapped
            ):
                swapped = True
                (runtime / relative).rename(self.root / "displaced-first-ancestor")
                (runtime / relative).mkdir(mode=0o700)
                (runtime / relative / "operator.txt").write_text("preserve")
            return open_directory(transaction, root, relative, **kwargs)

        with (
            patch.object(overrides._ProgramTransaction, "_open_directory", replace),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "rollback is incomplete"
            ),
        ):
            self.install(service, builder=source)
        self.assertTrue(swapped)
        self.assertEqual(stat.S_IMODE((runtime / "static/img").stat().st_mode), 0o700)
        self.assertEqual((runtime / "static/img/operator.txt").read_text(), "preserve")
        self.assertIsNone(self.state.read(service, runtime))

    def test_created_ancestor_replaced_before_recursive_install_is_not_overwritten(
        self,
    ):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        self.private(service)
        build = self.build
        install = overrides._ProgramTransaction._install
        swapped = False

        def source(*args):
            build(*args)
            logo = args[1] / "static/img/logo.txt"
            logo.parent.mkdir(parents=True)
            logo.write_text("new")

        def replace(transaction, source, target, relative=Path()):
            nonlocal swapped
            if relative == Path("static/img") and not swapped:
                swapped = True
                target.rename(self.root / "displaced-before-install")
                target.mkdir(mode=0o700)
                (target / "logo.txt").write_text("operator")
            return install(transaction, source, target, relative)

        with (
            patch.object(overrides._ProgramTransaction, "_install", replace),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "rollback is incomplete"
            ),
        ):
            self.install(service, builder=source)
        self.assertTrue(swapped)
        self.assertEqual((runtime / "static/img/logo.txt").read_text(), "operator")
        self.assertIsNone(self.state.read(service, runtime))

    def test_failed_receipt_removes_only_owned_empty_new_ancestors_on_rollback(self):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        before = origins.program_manifest_sha256(service, runtime)
        build = self.build

        def source(*args):
            build(*args)
            logo = args[1] / "static/img/logo.txt"
            logo.parent.mkdir(parents=True)
            logo.write_text("new")

        with (
            patch.object(
                self.state,
                "write",
                side_effect=RuntimeInstallStateError("receipt denied"),
            ),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "receipt denied"
            ),
        ):
            self.install(service, builder=source)
        self.assertEqual(origins.program_manifest_sha256(service, runtime), before)
        self.assertFalse((runtime / "static").exists())
        self.assertEqual(secret.stat().st_ino, inode)

    @unittest.skipIf(os.geteuid() == 0, "requires an unprivileged controller")
    def test_readonly_retained_parent_refuses_before_build_without_permission_repair(
        self,
    ):
        service = "zilean"
        runtime = Path(self.paths[service])
        secret, inode = self.private(service)
        app = runtime / "app"
        app.chmod(0o555)
        self.addCleanup(app.chmod, 0o755)
        self.origins[service] = self.origin(service, "A")
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        before = origins.program_manifest_sha256(service, runtime)
        builder = Mock(
            side_effect=AssertionError("readonly parent must refuse before build")
        )
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "readonly parent"
        ):
            self.install(service, builder=builder)
        builder.assert_not_called()
        self.assertEqual(stat.S_IMODE(app.stat().st_mode), 0o555)
        self.assertEqual(before, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(secret.stat().st_ino, inode)

    @unittest.skipIf(os.geteuid() == 0, "requires an unprivileged controller")
    def test_readonly_copied_new_parent_refuses_before_live_mutation(self):
        service = "cli_debrid"
        runtime = Path(self.paths[service])
        secret, inode = self.private(service)
        before = origins.program_manifest_sha256(service, runtime)
        transaction = overrides._ProgramTransaction(service, runtime)
        candidate = Path(transaction.prepare())
        overrides._project(service, runtime, candidate)
        copied = candidate / "static/img"
        copied.mkdir(parents=True)
        (copied / "new.txt").write_text("copied")
        overrides.normalize_candidate(candidate, service_key=service)
        copied.chmod(0o555)
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "copied program layout is readonly"
        ):
            transaction.qualify_retained_directories()
        self.assertFalse(transaction.activated)
        self.assertEqual(before, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(secret.stat().st_ino, inode)
        transaction.abandon()

    def test_known_legacy_zilean_alias_restores_only_verified_cached_bytes_offline(
        self,
    ):
        service = "zilean"
        accepted, secret, inode = self._legacy_zilean_with_configured_alias(cached=True)
        runtime = Path(self.paths[service])
        old_artifact = self.cache.artifacts / service / accepted["cache_key"]
        old_manifest = (old_artifact / "manifest.json").read_bytes()
        self.assertFalse(os.path.lexists(old_artifact / "files/wwwroot"))
        builder = Mock(side_effect=AssertionError("do not rebuild offline"))
        with (
            patch.object(
                self.client,
                "fetch_with_retries",
                side_effect=AssertionError("no source download"),
            ),
            patch.object(
                self.client,
                "get_ref_commit_sha",
                side_effect=AssertionError("do not move accepted source"),
            ),
        ):
            repaired = self.install(service, builder=builder)
        builder.assert_not_called()
        self.assertEqual("restored", repaired["runtime_cache_status"])
        self.assertEqual(accepted["identity"], repaired["identity"])
        self.assertEqual("app/wwwroot", os.readlink(runtime / "wwwroot"))
        self.assertEqual(
            repaired["artifact_manifest_sha256"],
            origins.program_manifest_sha256(service, runtime),
        )
        self.assertNotEqual(accepted["cache_key"], repaired["cache_key"])
        self.assertEqual(old_manifest, (old_artifact / "manifest.json").read_bytes())
        self.assertFalse(os.path.lexists(old_artifact / "files/wwwroot"))
        self.assertEqual(inode, secret.stat().st_ino)
        current = self.state.read(service, runtime)
        self.assertEqual("reused", self.install(service)["runtime_cache_status"])
        self.assertEqual(current, self.state.read(service, runtime))

    def test_known_legacy_zilean_alias_rebuilds_only_the_accepted_identity(self):
        service = "zilean"
        accepted, secret, inode = self._legacy_zilean_with_configured_alias()
        runtime = Path(self.paths[service])
        settings = runtime / "app/data/settings.json"
        settings.write_text("private settings changed after the original acceptance")
        settings_inode = settings.stat().st_ino
        before_builds = len(self.built)
        with (
            patch.object(
                self.client,
                "get_latest_release",
                side_effect=AssertionError("do not move the accepted target"),
            ),
            patch.object(
                self.client,
                "get_ref_commit_sha",
                side_effect=AssertionError("do not resolve a new target"),
            ),
        ):
            repaired = self.install(service)
        self.assertEqual("built", repaired["runtime_cache_status"])
        self.assertEqual(before_builds + 1, len(self.built))
        self.assertEqual(accepted["identity"], repaired["identity"])
        self.assertEqual("a" * 40, self.built[-1][1])
        self.assertEqual("app/wwwroot", os.readlink(runtime / "wwwroot"))
        self.assertNotEqual(
            accepted["artifact_manifest_sha256"], repaired["artifact_manifest_sha256"]
        )
        self.assertEqual(
            repaired["artifact_manifest_sha256"],
            origins.program_manifest_sha256(service, runtime),
        )
        self.assertEqual(inode, secret.stat().st_ino)
        self.assertEqual(settings_inode, settings.stat().st_ino)
        self.assertEqual(
            "private settings changed after the original acceptance",
            settings.read_text(),
        )
        self.assertEqual("reused", self.install(service)["runtime_cache_status"])

    def _assert_legacy_zilean_program_change_stays_blocked(self, change):
        service = "zilean"
        accepted, secret, inode = self._legacy_zilean_with_configured_alias()
        runtime = Path(self.paths[service])
        change(runtime)
        changed = origins.program_manifest_sha256(service, runtime)
        builder = Mock(side_effect=AssertionError("do not rebuild changed bytes"))
        with self.assertRaisesRegex(overrides.ImageRuntimeOverrideError, "differs"):
            self.install(service, builder=builder)
        builder.assert_not_called()
        self.assertEqual(changed, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(accepted, self.state.read(service, runtime))
        self.assertEqual(inode, secret.stat().st_ino)

    def test_legacy_alias_does_not_authorize_a_changed_zilean_assembly(self):
        self._assert_legacy_zilean_program_change_stays_blocked(
            lambda root: (root / "app/zilean-api.dll").write_text("unaccepted assembly")
        )

    def test_legacy_alias_does_not_authorize_changed_public_assets(self):
        self._assert_legacy_zilean_program_change_stays_blocked(
            lambda root: (root / "app/wwwroot/index.html").write_text(
                "unaccepted assets"
            )
        )

    def test_legacy_alias_does_not_authorize_read_permission_drift(self):
        self._assert_legacy_zilean_program_change_stays_blocked(
            lambda root: (root / "app/wwwroot/index.html").chmod(0o600)
        )

    def _assert_legacy_zilean_alias_is_not_adopted(self, replacement):
        service = "zilean"
        accepted, secret, inode = self._legacy_zilean_with_configured_alias()
        runtime = Path(self.paths[service])
        alias = runtime / "wwwroot"
        alias.unlink()
        replacement(alias, runtime)
        alias_inode = alias.lstat().st_ino
        builder = Mock(side_effect=AssertionError("do not adopt another root entry"))
        with self.assertRaises(overrides.ImageRuntimeOverrideError):
            self.install(service, builder=builder)
        builder.assert_not_called()
        self.assertEqual(alias_inode, alias.lstat().st_ino)
        self.assertEqual(accepted, self.state.read(service, runtime))
        self.assertEqual(inode, secret.stat().st_ino)

    def test_legacy_external_webroot_alias_is_not_adopted(self):
        external = self.root / "unrelated-public-tree"
        external.mkdir()
        sentinel = external / "keep.txt"
        sentinel.write_text("unrelated bytes")
        self._assert_legacy_zilean_alias_is_not_adopted(
            lambda alias, _runtime: alias.symlink_to(external, target_is_directory=True)
        )
        self.assertEqual("unrelated bytes", sentinel.read_text())

    def test_legacy_private_webroot_alias_is_not_adopted(self):
        self._assert_legacy_zilean_alias_is_not_adopted(
            lambda alias, runtime: alias.symlink_to(
                runtime / "app/data", target_is_directory=True
            )
        )

    def test_legacy_real_webroot_directory_is_not_adopted(self):
        def replacement(alias, _runtime):
            alias.mkdir()
            (alias / "keep.txt").write_text("unrelated public directory")

        self._assert_legacy_zilean_alias_is_not_adopted(replacement)
        self.assertEqual(
            "unrelated public directory",
            (Path(self.paths["zilean"]) / "wwwroot/keep.txt").read_text(),
        )

    def test_legacy_regular_webroot_file_is_not_adopted(self):
        self._assert_legacy_zilean_alias_is_not_adopted(
            lambda alias, _runtime: alias.write_text("unrelated file")
        )
        self.assertEqual(
            "unrelated file", (Path(self.paths["zilean"]) / "wwwroot").read_text()
        )

    def test_installed_zilean_manifest_must_match_before_receipt_is_saved(self):
        service = "zilean"
        self.configs[service].update(repo_owner="example-fork", commit_sha="a" * 40)
        secret, inode = self.private(service)
        self.install(service)
        runtime = Path(self.paths[service])
        accepted = self.state.read(service, runtime)
        before = origins.program_manifest_sha256(service, runtime)
        self.configs[service]["commit_sha"] = "c" * 40
        install_program = overrides._ProgramTransaction._install

        def change_during_activation(transaction, source, target, relative=Path()):
            install_program(transaction, source, target, relative)
            if relative == Path():
                (target / "app/zilean-api.dll").write_text("unexpected activated bytes")

        with (
            patch.object(
                overrides._ProgramTransaction,
                "_install",
                new=change_during_activation,
            ),
            patch.object(self.state, "write", wraps=self.state.write) as save_receipt,
            self.assertRaises(overrides.ImageRuntimeOverrideError),
        ):
            self.install(service)
        save_receipt.assert_not_called()
        self.assertEqual(accepted, self.state.read(service, runtime))
        self.assertEqual(before, origins.program_manifest_sha256(service, runtime))
        self.assertEqual(inode, secret.stat().st_ino)

    def test_default_image_without_override_never_creates_authority_or_downloads(self):
        for service in overrides.SERVICES:
            with self.subTest(service=service):
                self.assertEqual("baked", self.install(service)["runtime_cache_status"])
                self.assertIsNone(self.state.read(service, self.paths[service]))
        self.client.get_ref_commit_sha.assert_not_called()
        self.assertEqual([], self.built)

    def test_moving_major_keeps_verified_baked_program_until_exact_review(self):
        service = "dumb_frontend"
        self.configs[service].update(
            process_name="Frontend",
            release_version_enabled=True,
            release_version="latest",
        )
        self.client.get_latest_release.return_value = ("v2.0.0", None)
        before = Mock()
        with patch("utils.dependencies.get_api_state") as api:
            result = self.install(service, before_activate=before)
        self.assertEqual("baked", result["runtime_cache_status"])
        status = api.return_value.set_update_status.call_args.args
        self.assertEqual("Frontend", status[0])
        self.assertEqual("v2.0.0", status[1]["major_update_version"])
        self.assertIsNone(self.state.read(service, self.paths[service]))
        self.assertEqual([], self.built)
        with major_update_scope(), self.assertRaises(MajorUpdateRequired):
            self.install(service, force=True, before_activate=before)
        before.assert_not_called()
        with major_update_scope("v2.0.0", process_name="Frontend"):
            self.assertEqual(
                "built", self.install(service, force=True)["runtime_cache_status"]
            )
        self.recreate(service, "A")
        with major_update_scope():
            self.assertEqual("restored", self.install(service)["runtime_cache_status"])

    def test_unpinning_image_override_retains_exact_qualified_program(self):
        service = "dumb_frontend"
        self.configs[service].update(
            release_version_enabled=True, release_version="v1.2.3"
        )
        self.install(service)
        accepted = self.state.read(service, self.paths[service])
        self.configs[service]["release_version"] = "latest"
        self.client.get_latest_release.return_value = ("v2.0.0", None)
        self.client.get_ref_commit_sha.return_value = ("c" * 40, None)
        with patch("utils.dependencies.get_api_state"):
            self.assertEqual("reused", self.install(service)["runtime_cache_status"])
            (Path(self.paths[service]) / "source-proof.txt").write_text("changed")
            with self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "accepted bytes"
            ):
                self.install(service)
            self.recreate(service, "A")
            self.assertEqual("restored", self.install(service)["runtime_cache_status"])
        self.assertEqual(
            accepted["identity"],
            self.state.read(service, self.paths[service])["identity"],
        )
        self.assertEqual("latest", self.configs[service]["release_version"])
        self.assertEqual([(service, "a" * 40)], self.built)

    def test_offline_unpin_reuses_and_restores_only_verified_image_bytes(self):
        service = "dumb_frontend"
        config = self.configs[service]
        config.update(release_version_enabled=True, release_version="v1.2.3")
        self.install(service)
        accepted = self.state.read(service, self.paths[service])
        config["release_version"] = "latest"
        self.client.get_latest_release.return_value = (None, "offline")
        self.assertEqual("reused", self.install(service)["runtime_cache_status"])
        with self.assertRaisesRegex(overrides.ImageRuntimeOverrideError, "offline"):
            self.install(service, force=True)
        (Path(self.paths[service]) / "source-proof.txt").write_text("changed")
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "accepted bytes"
        ):
            self.install(service)
        self.recreate(service, "A")
        self.client.get_latest_release.return_value = ("v2.0.0", None)
        self.client.get_ref_commit_sha.return_value = (None, "offline")
        self.assertEqual("restored", self.install(service)["runtime_cache_status"])
        receipt = self.state.read(service, self.paths[service])
        self.assertEqual(accepted["identity"], receipt["identity"])
        self.assertEqual(accepted["selector"], receipt["selector"])
        self.assertEqual("latest", config["release_version"])
        self.assertEqual([(service, "a" * 40)], self.built)

    def test_offline_image_discovery_preserves_baked_origin_but_not_changed_sources(
        self,
    ):
        service = "dumb_frontend"
        config = self.configs[service]
        config.update(release_version_enabled=True, release_version="latest")
        self.client.get_latest_release.return_value = (None, "offline")
        self.assertEqual("baked", self.install(service)["runtime_cache_status"])
        self.assertIsNone(self.state.read(service, self.paths[service]))
        config["repo_owner"] = "different"
        with self.assertRaisesRegex(overrides.ImageRuntimeOverrideError, "repository"):
            self.install(service)
        config["repo_owner"] = "I-am-PUID-0"

        def changed(*args, **kwargs):
            config["release_version"] = "v1.0.1"
            return None, "offline"

        self.client.get_latest_release.side_effect = changed
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "changed during"
        ):
            self.install(service)
        self.assertEqual([], self.built)

    def _assert_cross_source_hold_refused(self, service, origin):
        path = self.paths[service]
        before = origins.program_manifest_sha256(service, path)
        saved = self.state.read(service, path)
        for discovery in (("v2.0.0", None), (None, "offline")):
            with (
                self.subTest(discovery=discovery),
                patch("utils.dependencies.get_api_state") as api,
            ):
                self.client.get_latest_release.return_value = discovery
                with self.assertRaisesRegex(
                    overrides.ImageRuntimeOverrideError, "repository or source kind"
                ):
                    self.install(service, origin=origin)
                api.return_value.set_update_status.assert_not_called()
                self.assertEqual(saved, self.state.read(service, path))
                self.assertEqual(before, origins.program_manifest_sha256(service, path))

    def test_major_hold_cannot_retain_an_unrelated_baked_source(self):
        service = "dumb_frontend"
        config = self.configs[service]
        config.update(release_version_enabled=True, release_version="latest")
        for kind, ref in (("branch", "main"), ("commit", "b" * 40)):
            with self.subTest(source_kind=kind):
                self._assert_cross_source_hold_refused(
                    service, self.origin(service, "A", source_kind=kind, ref=ref)
                )
        config["repo_owner"] = "different"
        self._assert_cross_source_hold_refused(service, self.origins[service])
        self.assertEqual([], self.built)

    def test_major_hold_cannot_retain_an_unrelated_accepted_override(self):
        service = "dumb_frontend"
        config = self.configs[service]
        config.update(release_version_enabled=True, release_version="v1.2.3")
        self.install(service)
        config.update(release_version="latest", repo_name="other")
        self._assert_cross_source_hold_refused(service, self.origins[service])
        self.assertEqual([(service, "a" * 40)], self.built)

    def test_transferred_release_remains_eligible_for_an_image_major_hold(self):
        service = "dumb_frontend"
        config = self.configs[service]
        config.update(
            repo_owner="nicocapalbo",
            release_version_enabled=True,
            release_version="v1.2.3",
        )
        with patch.object(
            overrides, "canonical_frontend_repository", side_effect=lambda slug: slug
        ):
            self.install(service)
        previous = self.state.read(service, self.paths[service])
        config.update(repo_owner="I-am-PUID-0", release_version="latest")
        self.client.get_latest_release.return_value = ("v2.0.0", None)
        with patch("utils.dependencies.get_api_state") as api:
            self.assertEqual("reused", self.install(service)["runtime_cache_status"])
            api.return_value.set_update_status.assert_called_once()
            self.recreate(service, "A")
            self.client.get_latest_release.return_value = (None, "offline")
            self.assertEqual("restored", self.install(service)["runtime_cache_status"])
        self.assertEqual(
            previous["identity"],
            self.state.read(service, self.paths[service])["identity"],
        )

    def test_all_three_restore_exact_override_on_same_origin_fresh_baked_image_offline(
        self,
    ):
        for service in overrides.SERVICES:
            with self.subTest(service=service):
                secret, inode = self.private(service)
                self.assertEqual(
                    "built", self.install(service, force=True)["runtime_cache_status"]
                )
                old = self.state.read(service, self.paths[service])
                self.recreate(service, "A")
                with (
                    patch.object(
                        self.client,
                        "get_latest_release",
                        side_effect=AssertionError("no latest"),
                    ),
                    patch.object(
                        self.client,
                        "get_ref_commit_sha",
                        side_effect=AssertionError("no source resolution"),
                    ),
                    patch.object(
                        self.client,
                        "fetch_with_retries",
                        side_effect=AssertionError("networkNONE"),
                    ),
                ):
                    self.assertEqual(
                        "restored",
                        self.install(
                            service,
                            builder=Mock(side_effect=AssertionError("no build")),
                        )["runtime_cache_status"],
                    )
                current = self.state.read(service, self.paths[service])
                self.assertEqual(old["identity"], current["identity"])
                self.assertEqual(
                    old["artifact_manifest_sha256"], current["artifact_manifest_sha256"]
                )
                self.assertEqual(inode, secret.stat().st_ino)
                payload = (
                    self.cache.artifacts / service / current["cache_key"] / "files"
                )
                self.assertFalse((payload / ".env").exists())
                if service == "cli_debrid":
                    self.assertFalse((payload / "data").exists())
                    self.assertEqual(
                        "preserved",
                        (Path(self.paths[service]) / "data/library.db").read_text(),
                    )

    def test_new_image_default_wins_over_same_selector_old_override_without_network(
        self,
    ):
        for service in overrides.SERVICES:
            with self.subTest(service=service):
                self.install(service, force=True)
                self.recreate(service, "B")
                newer = self.origin(service, "B", commit="c" * 40)
                with patch.object(
                    self.client,
                    "get_latest_release",
                    side_effect=AssertionError("no latest"),
                ):
                    self.assertEqual(
                        "baked_new_image",
                        self.install(service, origin=newer)["runtime_cache_status"],
                    )
                self.assertTrue(
                    origins.baked_payload_matches(service, self.paths[service], newer)
                )

    def test_transferred_branch_retains_accepted_commit_and_digest(self):
        service = "dumb_frontend"
        self.configs[service].update(
            repo_owner="nicocapalbo", branch_enabled=True, branch="feature/custom"
        )
        with patch.object(
            overrides, "canonical_frontend_repository", side_effect=lambda slug: slug
        ):
            self.install(service)
        old = self.state.read(service, self.paths[service])
        self.assertIn("nicocapalbo", old["selector"])
        self.configs[service]["repo_owner"] = "I-am-PUID-0"
        self.recreate(service, "B")
        newer = self.origin(
            service, "B", source_kind="branch", ref="main", commit="c" * 40
        )
        with (
            patch.object(
                self.client,
                "get_ref_commit_sha",
                side_effect=AssertionError("do not move branch"),
            ),
            patch.object(
                self.client,
                "download_and_extract",
                wraps=self.client.download_and_extract,
            ) as download,
        ):
            result = self.install(service, origin=newer)
        self.assertEqual(
            old["identity"]["commit_sha"], result["identity"]["commit_sha"]
        )
        self.assertIn("/I-am-PUID-0/dmbdb/", download.call_args.args[0])
        self.assertEqual(
            old["package_sha256"], download.call_args.kwargs["expected_sha256"]
        )

    def test_explicit_custom_branch_rebuilds_retained_exact_commit_on_new_image(self):
        service = "dumb_frontend"
        self.configs[service].update(branch_enabled=True, branch="feature/custom")
        self.install(service)
        old = self.state.read(service, self.paths[service])
        self.recreate(service, "B")
        newer = self.origin(
            service, "B", source_kind="branch", ref="main", commit="c" * 40
        )
        with patch.object(
            self.client,
            "get_ref_commit_sha",
            side_effect=AssertionError("must retain accepted commit"),
        ):
            result = self.install(service, origin=newer)
        self.assertEqual("built", result["runtime_cache_status"])
        self.assertEqual(old["identity"], result["identity"])
        self.assertEqual("a" * 40, self.built[-1][1])
        self.assertEqual(
            newer["origin_sha256"], result["compatibility"]["image_origin_sha256"]
        )
        self.assertNotEqual(old["cache_key"], result["cache_key"])

    def test_explicit_matching_commit_uses_new_baked_image_without_rebuilding(self):
        service = "dumb_frontend"
        self.configs[service]["commit_sha"] = "a" * 40
        self.install(service)
        self.recreate(service, "B")
        newer = self.origin(
            service, "B", source_kind="commit", ref="a" * 40, commit="a" * 40
        )
        with patch.object(
            self.client,
            "get_ref_commit_sha",
            side_effect=AssertionError("no resolution"),
        ):
            self.assertEqual(
                "baked_new_image",
                self.install(service, origin=newer)["runtime_cache_status"],
            )

    def test_mutable_branch_and_release_selectors_do_not_match_baked_shortcut(self):
        service = "dumb_frontend"
        for selection in (
            {"branch_enabled": True, "branch": "main"},
            {"release_version_enabled": True, "release_version": "latest"},
            {"release_version_enabled": True, "release_version": "v1.2.3"},
        ):
            with self.subTest(selection=selection):
                config = {**self.configs[service], **selection, "commit_sha": ""}
                selector = overrides._selector(service, config)
                self.assertFalse(
                    overrides._baked_satisfies(
                        selector,
                        self.origins[service],
                    )
                )

    def test_receiptless_matching_commit_reuses_verified_baked_program(self):
        service = "dumb_frontend"
        commit = "a" * 40
        self.configs[service]["commit_sha"] = commit
        origin = self.origin(
            service, "A", source_kind="commit", ref=commit, commit=commit
        )

        result = self.install(service, origin=origin)

        self.assertEqual("baked", result["runtime_cache_status"])
        self.assertEqual([], self.built)
        self.assertIsNone(self.state.read(service, self.paths[service]))

    def test_poisoned_self_consistent_cache_cannot_run_before_root_payload_verification(
        self,
    ):
        service = "cli_debrid"
        self.install(service, force=True)
        record = self.state.read(service, self.paths[service])
        artifact = self.cache.artifacts / service / record["cache_key"]
        (artifact / "files/venv/bin/python").write_text("poisoned cached interpreter")
        manifest = json.loads((artifact / "manifest.json").read_text())
        manifest["entries"] = self.cache._manifest_for_tree(artifact / "files")
        (artifact / "manifest.json").write_text(json.dumps(manifest))
        self.recreate(service, "A")
        self.executed.clear()
        self.client.fetch_with_retries.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(overrides.ImageRuntimeOverrideError, "offline"):
            self.install(service)
        self.assertEqual([], self.executed)
        self.assertTrue(
            origins.baked_payload_matches(
                service, self.paths[service], self.origins[service]
            )
        )

    def test_receipt_failure_restores_program_without_touching_private_or_persistent_data(
        self,
    ):
        service = "zilean"
        secret, inode = self.private(service)
        before = origins.program_manifest_sha256(service, self.paths[service])
        with (
            patch.object(
                self.state,
                "write",
                side_effect=RuntimeInstallStateError("receipt denied"),
            ),
            self.assertRaisesRegex(
                overrides.ImageRuntimeOverrideError, "receipt denied"
            ),
        ):
            self.install(service, force=True)
        self.assertEqual(
            before, origins.program_manifest_sha256(service, self.paths[service])
        )
        self.assertEqual(inode, secret.stat().st_ino)
        self.assertEqual(
            "private settings",
            (Path(self.paths[service]) / "app/data/settings.json").read_text(),
        )

    def test_unknown_legacy_program_is_not_executed_or_adopted(self):
        service = "dumb_frontend"
        (Path(self.paths[service]) / "package.json").write_text(
            '{"version":"operator-custom"}'
        )
        self.assertEqual(
            "reused_uncached", self.install(service)["runtime_cache_status"]
        )
        self.assertEqual([], self.executed)
        self.assertIsNone(self.state.read(service, self.paths[service]))

    def test_explicit_private_file_outside_registered_state_boundary_is_preserved(self):
        service = "dumb_frontend"
        private = Path(self.paths[service]) / "custom.env"
        private.write_text("operator-private-value")
        before = private.stat().st_ino
        self.configs[service]["config_file"] = str(private)
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "private input"
        ):
            self.install(service, force=True)
        self.assertEqual("operator-private-value", private.read_text())
        self.assertEqual(before, private.stat().st_ino)
        self.assertEqual([], self.built)
        self.assertIsNone(self.state.read(service, self.paths[service]))

    def test_changed_repository_without_flags_is_not_treated_as_default_baked_source(
        self,
    ):
        service = "dumb_frontend"
        self.configs[service]["repo_owner"] = "another-example"
        self.assertEqual("built", self.install(service)["runtime_cache_status"])
        self.assertEqual(
            "another-example",
            self.state.read(service, self.paths[service])["identity"]["repo_owner"],
        )

    def test_unsupported_custom_layout_falls_back_before_network_or_lifecycle(self):
        from utils.auto_update import Update

        service = "dumb_frontend"
        configured = {
            **self.configs[service],
            "config_dir": str(self.root / "custom-frontend"),
        }
        updater = object.__new__(Update)
        updater.stop_process, updater.start_process = Mock(), Mock()
        with (
            patch.object(
                overrides, "read_runtime_origin", return_value=self.origins[service]
            ),
            patch.object(
                overrides,
                "_resolve",
                side_effect=AssertionError("unsupported layout cannot resolve"),
            ),
        ):
            self.assertIsNone(
                overrides.image_runtime_override_target_status(service, configured)
            )
            self.assertIsNone(
                updater._update_image_runtime_override(
                    "Frontend", configured, service, None
                )
            )
        updater.stop_process.assert_not_called()
        updater.start_process.assert_not_called()

    def test_auto_update_cold_restore_precedes_head_lookup_and_reuses_qualified_closure(
        self,
    ):
        from utils.auto_update import Update

        service = "dumb_frontend"
        self.install(service, force=True)
        self.recreate(service, "A")
        updater = object.__new__(Update)
        updater.process_handler = Mock(
            process_names={}, setup_tracker=set(), setup_tracker_lock=threading.Lock()
        )
        updater.stop_process = Mock()
        updater.start_process = Mock(return_value=(Mock(), None))
        actual_prepare = overrides.ensure_image_runtime_override

        def prepare(_service, config, **options):
            return actual_prepare(
                _service,
                config,
                origin=self.origins[_service],
                install_state=self.state,
                cache=self.cache,
                downloader=self.client,
                compatibility={
                    "system": "Linux",
                    "machine": "fixture",
                    "builder": "image-runtime-override-v1",
                },
                builder=Mock(side_effect=AssertionError("no build")),
                probe=self.probe,
                **options,
            )

        with (
            patch.object(
                overrides, "read_runtime_origin", return_value=self.origins[service]
            ),
            patch.object(overrides, "runtime_install_state", return_value=self.state),
            patch.object(overrides, "install_cache_root", return_value=self.cache.root),
            patch.object(
                overrides, "ensure_image_runtime_override", side_effect=prepare
            ),
            patch.object(overrides, "_probe", side_effect=self.probe),
            patch.object(
                overrides,
                "image_runtime_override_target_status",
                side_effect=AssertionError("no HEAD"),
            ),
            patch("utils.auto_update.configure_project", return_value=(True, None)),
            patch.object(
                self.client,
                "fetch_with_retries",
                side_effect=AssertionError("networkNONE"),
            ),
        ):
            result, error = updater._update_image_runtime_override(
                "Frontend", self.configs[service], service, None
            )
        self.assertTrue(result, error)
        updater.start_process.assert_called_once()
        self.assertEqual(
            self.state.read(service, self.paths[service])["identity"]["commit_sha"],
            "a" * 40,
        )

    def test_external_private_alias_into_unregistered_program_path_is_preserved(self):
        service = "cli_debrid"
        private = Path(self.paths[service]) / "custom-config"
        private.mkdir()
        secret = private / "config.json"
        secret.write_text("private alias state")
        inode = secret.stat().st_ino
        alias = self.root / "outside-config"
        alias.symlink_to(private, target_is_directory=True)
        self.configs[service]["env"] = {"USER_CONFIG": str(alias)}
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "private input"
        ):
            self.install(service, force=True)
        self.assertEqual("private alias state", secret.read_text())
        self.assertEqual(inode, secret.stat().st_ino)
        self.assertEqual([], self.built)

    def test_private_alias_redirect_during_probe_refuses_before_activation(self):
        service = "cli_debrid"
        external = self.root / "external-state"
        external.mkdir()
        alias = self.root / "outside-config"
        alias.symlink_to(external, target_is_directory=True)
        self.configs[service]["env"] = {"USER_CONFIG": str(alias)}
        callback = Mock()

        def redirect(*arguments):
            self.probe(*arguments)
            private = Path(self.paths[service]) / "custom-config"
            private.mkdir()
            (private / "config.json").write_text("new private alias state")
            alias.unlink()
            alias.symlink_to(private, target_is_directory=True)

        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "private input"
        ):
            self.install(service, force=True, probe=redirect, before_activate=callback)
        callback.assert_not_called()
        self.assertEqual("new private alias state", (alias / "config.json").read_text())
        self.assertIsNone(self.state.read(service, self.paths[service]))

    def test_new_image_custom_source_retains_relative_private_configuration(self):
        service = "cli_debrid"
        self.configs[service].update(branch_enabled=True, branch="feature/custom")
        self.install(service)
        old = self.state.read(service, self.paths[service])
        self.recreate(service, "B")
        newer = self.origin(service, "B", commit="c" * 40)
        private = Path(self.paths[service]) / "custom-config"
        private.mkdir()
        secret = private / "config.json"
        secret.write_text("retained relative private configuration")
        inode = secret.stat().st_ino
        self.configs[service]["env"] = {"USER_CONFIG": "custom-config"}
        before_builds = len(self.built)
        with self.assertRaisesRegex(
            overrides.ImageRuntimeOverrideError, "private input"
        ):
            self.install(service, origin=newer)
        self.assertEqual("retained relative private configuration", secret.read_text())
        self.assertEqual(inode, secret.stat().st_ino)
        self.assertEqual(before_builds, len(self.built))
        self.assertEqual(old, self.state.read(service, self.paths[service]))

    def test_cold_frontend_cache_preparation_precedes_first_server_start(self):
        from utils.startup import (
            start_control_plane_before_preinstall,
            frontend_start_readiness,
        )

        service = "dumb_frontend"
        config = self.configs[service]
        config.update(enabled=True, command=["node", ".output/server/index.mjs"])
        self.install(service, force=True)
        self.recreate(service, "A")
        events = []

        def start():
            body = (Path(self.paths[service]) / ".output/server/index.mjs").read_text()
            self.assertIn("qualified override", body)
            events.append("start-accepted")
            return True

        def prepare():
            events.append(self.install(service)["runtime_cache_status"])

        with (
            patch.object(
                overrides, "read_runtime_origin", return_value=self.origins[service]
            ),
            patch.object(overrides, "runtime_install_state", return_value=self.state),
            patch.object(
                overrides,
                "_resolve",
                side_effect=AssertionError("readiness must not resolve"),
            ),
        ):
            start_control_plane_before_preinstall(
                api_enabled=False,
                start_api=Mock(),
                frontend_config=config,
                start_frontend=start,
                preinstall_services=prepare,
            )
        self.assertEqual(["restored", "start-accepted"], events)

        self.recreate(service, "B")
        newer = self.origin(service, "B", commit="c" * 40)
        with (
            patch.object(overrides, "read_runtime_origin", return_value=newer),
            patch.object(overrides, "runtime_install_state", return_value=self.state),
            patch.object(
                overrides,
                "_resolve",
                side_effect=AssertionError("readiness must not resolve"),
            ),
        ):
            self.assertTrue(frontend_start_readiness(config)[0])


if __name__ == "__main__":
    unittest.main()
