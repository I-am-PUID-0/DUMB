"""Real ConfigManager semantics and exact migration-delta preservation."""

import ast
import copy
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import test_cleanuparr_transition_creation as creation_fixture
from utils.core_services import get_core_services
from utils import cleanuparr_postgres
from utils import cleanuparr_transition as transition
from utils import cleanuparr_transition_target as targets
from utils import cleanuparr_settings as settings
from utils import cleanuparr_transition_persistence as persistence


def load_real_config_manager():
    # Other discovery fixtures deliberately replace utils.config_loader. Execute
    # the fixed repository implementation privately, without creating its global
    # singleton or changing the process-wide module registry.
    source = Path(__file__).resolve().parents[1] / "utils/config_loader.py"
    tree = ast.parse(source.read_text())
    module = ast.Module(
        body=[
            node
            for node in tree.body
            if not (
                isinstance(node, ast.Assign)
                and any(
                    isinstance(target, ast.Name) and target.id == "CONFIG_MANAGER"
                    for target in node.targets
                )
            )
        ],
        type_ignores=[],
    )
    namespace = {
        "__name__": "_cleanuparr_transition_config_class",
        "__file__": str(source),
    }
    exec(  # noqa: S102 - fixed checked-in module AST, with its singleton excluded
        compile(module, str(source), "exec"), namespace
    )
    return namespace["ConfigManager"]


ConfigManager = load_real_config_manager()


class RealConfigurationTests(unittest.TestCase):
    def setUp(self):
        fixture = creation_fixture.TargetCreationTests(
            "test_preview_proposes_missing_same_named_target_without_writes"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.root, self.path = fixture.root, fixture.disk
        manager = object.__new__(ConfigManager)
        manager.file_path = str(self.path)
        manager.default_config_path = str(fixture.defaults_path)
        manager.schema = json.loads(
            (fixture.defaults_path.parent / "dumb_config_schema.json").read_text()
        )
        manager._legacy_infinidysk_identity = False
        defaults = json.loads(fixture.defaults_path.read_text())
        configuration = copy.deepcopy(defaults)
        for family, block in fixture.config.items():
            if "instances" in block:
                template = next(iter(defaults[family]["instances"].values()))
                configuration[family]["instances"] = {
                    name: {**copy.deepcopy(template), **copy.deepcopy(entry)}
                    for name, entry in block["instances"].items()
                }
            else:
                configuration[family].update(copy.deepcopy(block))
        manager.config = configuration
        self.overlays = {}
        manager._get_env_var = lambda keys: self.overlays.get(tuple(keys))
        self.path.chmod(0o600)
        manager._atomic_write(configuration)
        manager.save_config = Mock(
            side_effect=AssertionError("Whole live configuration must never be saved")
        )
        fixture.config, fixture.manager = configuration, manager
        self.manager = manager
        self.source_path = ("neutarr", "instances", fixture.source_name)
        self.enabled = (*self.source_path, "enabled")

    def disk(self):
        return json.loads(self.path.read_text())

    def seed(self):
        self.manager._atomic_write(self.manager.config)

    def guards(self):
        return persistence.capture_configuration(self.manager, [self.enabled])

    def apply_real_startup_waits(self):
        config = self.manager.config
        config["prowlarr"]["instances"]["Default"]["enabled"] = True
        template = copy.deepcopy(config["seerr"]["instances"]["Default"])
        config["seerr"]["instances"] = {
            name: {
                **copy.deepcopy(template),
                "enabled": True,
                "core_service": "plex",
                "process_name": "Seerr " + name,
            }
            for name in ("One", "Two")
        }
        config["tautulli"]["enabled"] = True
        self.seed()
        before = self.disk()
        tree = ast.parse(
            (self.fixture.defaults_path.parents[1] / "main.py").read_text()
        )
        names = {
            "_service_has_enabled_instance",
            "_set_wait_for_urls",
            "_apply_prowlarr_waits",
            "_apply_waits_to_service",
        }
        module = ast.Module(
            body=[
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in names
            ],
            type_ignores=[],
        )
        namespace = {"logger": Mock(), "get_core_services": get_core_services}
        exec(  # noqa: S102 - Only the named checked-in startup helper AST is executed.
            compile(module, "<real read-only startup wait helpers>", "exec"), namespace
        )
        namespace["_apply_prowlarr_waits"](
            self.manager, [{"url": "http://127.0.0.1:8989/fixture/ping"}]
        )
        entries = [
            {"url": "http://127.0.0.1:32400/fixture/identity", "core_service": "plex"}
        ]
        namespace["_apply_waits_to_service"](self.manager, "seerr", entries)
        namespace["_apply_waits_to_service"](self.manager, "tautulli", entries)
        changed = [
            config["prowlarr"]["instances"]["Default"]["wait_for_url"]
            != before["prowlarr"]["instances"]["Default"].get("wait_for_url"),
            config["tautulli"]["wait_for_url"]
            != before["tautulli"].get("wait_for_url"),
        ]
        changed += [
            config["seerr"]["instances"][name]["wait_for_url"]
            != before["seerr"]["instances"][name].get("wait_for_url")
            for name in ("One", "Two")
        ]
        self.assertEqual(changed, [True] * 4)
        return before

    def test_actual_four_startup_waits_and_unrelated_env_session_edits_survive_full_flow(
        self,
    ):
        before = self.apply_real_startup_waits()
        self.overlays[("plex", "port")] = "33555"
        self.manager._merge_with_env(self.manager.config)
        self.manager.config["plex"]["auto_update"] = True
        held_root, held_plex = self.manager.config, self.manager.config["plex"]
        waits = {
            key: copy.deepcopy(self.manager.config[key])
            for key in ("prowlarr", "seerr", "tautulli")
        }
        prepared = self.fixture.prepare()
        self.assertTrue(self.fixture.handler.running)
        transition.cutover_transition(
            self.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        for key in waits:
            self.assertEqual(self.disk()[key], before[key])
            self.assertEqual(self.manager.config[key], waits[key])
        self.assertEqual(self.disk()["plex"], before["plex"])
        self.assertEqual(held_plex["port"], 33555)
        self.assertTrue(held_plex["auto_update"])
        self.assertIs(self.manager.config, held_root)
        self.assertIs(self.manager.config["plex"], held_plex)
        transition.rollback_transition(
            self.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        self.assertTrue(self.fixture.handler.running)
        self.assertEqual(self.disk()["plex"], before["plex"])
        self.manager.save_config.assert_not_called()

    def test_involved_unsaved_source_and_arr_identity_changes_are_rejected(self):
        before = self.disk()
        self.manager.config["sonarr"]["instances"]["Library"]["port"] = 9991
        plan = self.fixture.preview()
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "involved.*unsaved"):
            self.fixture.prepare(plan)
        self.assertFalse(self.fixture.starts)
        self.assertEqual(self.disk(), before)

    def test_selected_sonarr_radarr_generated_install_cache_survives_complete_flow(
        self,
    ):
        radarr = copy.deepcopy(self.manager.config["radarr"]["instances"]["Default"])
        xml = self.root / "radarr.xml"
        xml.write_text(
            "<Config><ApiKey>fixture-radarr-key</ApiKey><UrlBase>/radarr</UrlBase></Config>"
        )
        radarr.update(enabled=True, config_file=str(xml), use_neutarr=True)
        self.manager.config["radarr"]["instances"] = {"Library": radarr}
        native = self.fixture.native_file.parent / "radarr.json"
        native.write_text(
            json.dumps(
                {
                    "instances": [
                        {
                            "name": "Fixture Radarr",
                            "api_url": "http://127.0.0.1:7878/radarr",
                            "api_key": "fixture-radarr-key",
                            "enabled": True,
                        }
                    ],
                    "hunt_missing_items": 1,
                }
            )
        )
        self.seed()
        saved = self.disk()
        nodes = {
            family: self.manager.config[family]["instances"]["Library"]
            for family in ("sonarr", "radarr")
        }
        for family, node in nodes.items():
            self.assertNotIn("install_dir", saved[family]["instances"]["Library"])
            node["install_dir"] = "/opt/" + family
        self.manager.config["plex"]["auto_update"] = True
        plan = self.fixture.preview()
        self.assertEqual(self.disk(), saved)
        prepared = self.fixture.prepare(plan)
        record = transition.read_ownership(
            transition._path(prepared["prepared_id"], directory=self.fixture.directory)
        )
        self.assertEqual(
            set(record["source_attachments"]), {"sonarr.Library", "radarr.Library"}
        )
        transition.cutover_transition(
            self.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        transition.rollback_transition(
            self.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        for family, node in nodes.items():
            self.assertIs(self.manager.config[family]["instances"]["Library"], node)
            self.assertEqual(node["install_dir"], "/opt/" + family)
            self.assertEqual(
                self.disk()[family]["instances"]["Library"],
                saved[family]["instances"]["Library"],
            )
        self.assertTrue(self.manager.config["plex"]["auto_update"])
        self.assertEqual(self.disk()["plex"], saved["plex"])
        self.assertTrue(self.fixture.handler.running)
        self.manager.save_config.assert_not_called()

    def test_generated_install_cache_never_hides_real_arr_identity_edits(self):
        node = self.manager.config["sonarr"]["instances"]["Library"]
        node["install_dir"] = "/opt/sonarr"
        for field, value in {
            "config_dir": "/fixture/changed-state",
            "config_file": "/fixture/changed.xml",
            "command": ["/fixture/changed-binary"],
            "pinned_version": "changed-pin",
            "env": {"EXAMPLE_SELECTION": "changed"},
            "port": 19999,
            "unowned_metadata": True,
        }.items():
            with self.subTest(field=field):
                before = copy.deepcopy(node)
                node[field] = value
                with self.assertRaisesRegex(
                    settings.CleanuparrSetupError, "involved.*unsaved"
                ):
                    persistence.capture_configuration(
                        self.manager,
                        [("sonarr", "instances", "Library", "use_neutarr")],
                    )
                node.clear()
                node.update(before)

    def test_declared_install_directory_is_not_runtime_cache(self):
        defaults = json.loads(self.fixture.defaults_path.read_text())
        defaults["sonarr"]["instances"]["Default"]["install_dir"] = ""
        path = self.root / "declared-defaults.json"
        path.write_text(json.dumps(defaults))
        self.manager.default_config_path = str(path)
        self.manager.config["sonarr"]["instances"]["Library"][
            "install_dir"
        ] = "/opt/sonarr"
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "involved.*unsaved"):
            persistence.capture_configuration(
                self.manager, [("sonarr", "instances", "Library", "use_neutarr")]
            )
        self.manager.config["whisparr"]["instances"]["Default"][
            "install_dir"
        ] = "/opt/whisparr/changed"
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "involved.*unsaved"):
            persistence.capture_configuration(
                self.manager, [("whisparr", "instances", "Default", "use_neutarr")]
            )

    def test_generated_install_cache_remains_in_full_ram_drift_preimage(self):
        node = self.manager.config["sonarr"]["instances"]["Library"]
        node["install_dir"] = "/opt/sonarr"
        guard = persistence.capture_configuration(
            self.manager, [("sonarr", "instances", "Library", "use_neutarr")]
        )
        persistence.validate_configuration(self.manager, guard)
        node["install_dir"] = "/opt/sonarr/changed"
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "runtime configuration changed"
        ):
            persistence.validate_configuration(self.manager, guard)

    def test_external_owned_flag_change_is_not_overwritten(self):
        guard = self.guards()
        changed = self.disk()
        changed["neutarr"]["instances"][self.fixture.source_name]["enabled"] = False
        self.manager._atomic_write(changed)
        self.manager.config["neutarr"]["instances"][self.fixture.source_name][
            "enabled"
        ] = False
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "saved configuration changed"
        ):
            persistence.persist_configuration(self.manager, guard)
        self.assertEqual(self.disk(), changed)

    def test_unrelated_disk_changes_during_merge_are_kept(self):
        guard = self.guards()
        self.manager.config["neutarr"]["instances"][self.fixture.source_name][
            "enabled"
        ] = False
        original = persistence._candidate
        changed_once = False

        def candidate(*args):
            nonlocal changed_once
            result = original(*args)
            if not changed_once:
                changed_once = True
                fresh = self.disk()
                fresh["plex"]["auto_update"] = True
                self.manager._atomic_write(fresh)
            return result

        with patch.object(persistence, "_candidate", side_effect=candidate):
            persistence.persist_configuration(self.manager, guard)
        self.assertTrue(self.disk()["plex"]["auto_update"])
        self.assertFalse(
            self.disk()["neutarr"]["instances"][self.fixture.source_name]["enabled"]
        )

    def test_owned_env_flag_conflict_is_rejected_before_source_stop(self):
        self.overlays[self.enabled] = "true"
        prepared = self.fixture.prepare()
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "environment variable or Docker secret"
        ):
            transition.cutover_transition(
                self.manager,
                self.fixture.handler,
                prepared["prepared_id"],
                prepared["source_fingerprint"],
                True,
                directory=self.fixture.directory,
                client_factory=self.fixture.api.factory,
            )
        self.assertTrue(self.fixture.handler.running)
        self.assertNotIn(("stop", "NeutArr Fixture"), self.fixture.handler.calls)

    def test_empty_docker_secret_is_authoritative_for_owned_flag(self):
        original_open = open
        selected = ("cleanuparr", "instances", self.fixture.source_name, "enabled")
        secret = "/run/secrets/" + "_".join(part.upper() for part in selected)

        def open_secret(path, *args, **kwargs):
            return (
                io.StringIO("")
                if os.fspath(path) == secret
                else original_open(path, *args, **kwargs)
            )

        actual_get = ConfigManager._get_env_var.__get__(self.manager, ConfigManager)
        self.manager._get_env_var = lambda keys: (
            actual_get(keys) if tuple(keys) == selected else None
        )
        with patch("builtins.open", side_effect=open_secret):
            with self.assertRaisesRegex(
                settings.CleanuparrSetupError, "environment variable or Docker secret"
            ):
                self.fixture.prepare()
        self.assertFalse(self.fixture.starts)
        self.assertNotIn(
            self.fixture.source_name, self.disk()["cleanuparr"]["instances"]
        )

    def test_pre_and_post_replace_failures_keep_exact_recovery_proof(self):
        for after in (False, True):
            with self.subTest(after_replace=after):
                self.manager.config["neutarr"]["instances"][self.fixture.source_name][
                    "enabled"
                ] = True
                self.seed()
                guard = self.guards()
                self.manager.config["neutarr"]["instances"][self.fixture.source_name][
                    "enabled"
                ] = False
                atomic = self.manager._atomic_write

                def fail(data):
                    if after:
                        atomic(data)
                    raise OSError("fixture uncertain write")

                snapshots = []
                with patch.object(self.manager, "_atomic_write", side_effect=fail):
                    with self.assertRaisesRegex(
                        settings.CleanuparrSetupError, "could not be confirmed"
                    ):
                        persistence.persist_configuration(
                            self.manager,
                            guard,
                            journal=lambda state: snapshots.append(
                                copy.deepcopy(state)
                            ),
                        )
                self.assertIn("pending", snapshots[-1])
                self.assertEqual(
                    self.disk()["neutarr"]["instances"][self.fixture.source_name][
                        "enabled"
                    ],
                    not after,
                )
                persistence.validate_configuration(
                    self.manager, guard, owned_ram_changes=True
                )

    def test_known_receipt_allows_distinct_saved_and_ram_native_launch_baselines(self):
        node = self.manager.config["cleanuparr"]["instances"]["Default"]
        saved = copy.deepcopy(node)
        node["env"]["CLEANUPARR_CONFIG_PATH"] = "/cleanuparr/default"
        path = ("cleanuparr", "instances", "Default")
        guard = persistence.capture_configuration(
            self.manager,
            [path],
            known_identities={
                path: {targets.fingerprint(saved), targets.fingerprint(node)}
            },
        )
        persistence.validate_configuration(self.manager, guard)

    def test_same_name_target_added_during_baseline_capture_is_not_replaced(self):
        plan = self.fixture.preview()
        original = targets.assert_saved_configuration
        retained = {
            **copy.deepcopy(self.manager.config["cleanuparr"]["instances"]["Default"]),
            "process_name": "Retained Cleanuparr",
            "auto_update": True,
        }

        def insert(*args, **kwargs):
            self.manager.config["cleanuparr"]["instances"][
                self.fixture.source_name
            ] = retained
            self.seed()
            return original(*args, **kwargs)

        with patch.object(targets, "assert_saved_configuration", side_effect=insert):
            with self.assertRaisesRegex(
                settings.CleanuparrSetupError, "already uses this name|changed while"
            ):
                self.fixture.prepare(plan)
        self.assertIs(
            self.manager.config["cleanuparr"]["instances"][self.fixture.source_name],
            retained,
        )
        self.assertEqual(
            self.disk()["cleanuparr"]["instances"][self.fixture.source_name], retained
        )
        self.assertFalse(self.fixture.starts)
        self.assertTrue(self.fixture.handler.running)

    def test_saved_only_target_or_path_collision_is_not_hidden_by_session_edits(self):
        plan = self.fixture.preview()
        raw = self.disk()
        raw["cleanuparr"]["instances"][self.fixture.source_name] = copy.deepcopy(
            raw["cleanuparr"]["instances"]["Default"]
        )
        self.manager._atomic_write(raw)
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "saved configuration"
        ):
            self.fixture.prepare(plan)
        self.assertEqual(self.disk(), raw)
        raw["cleanuparr"]["instances"].pop(self.fixture.source_name)
        raw["cleanuparr"]["instances"]["Retained"] = {
            **copy.deepcopy(raw["cleanuparr"]["instances"]["Default"]),
            "process_name": "Retained",
            "enabled": False,
            "log_file": plan["target_creation"]["runtime_dir"] + "/retained.log",
        }
        self.manager._atomic_write(raw)
        with self.assertRaisesRegex(settings.CleanuparrSetupError, "paths overlap"):
            self.fixture.preview()
        self.assertEqual(self.disk(), raw)

    def test_saved_only_disabled_port_reservation_is_considered(self):
        first = self.fixture.preview()["target_creation"]["port"]
        raw = self.disk()
        raw["dumb"]["frontend"]["frontend_port"] = first
        self.manager._atomic_write(raw)
        self.assertEqual(self.fixture.preview()["target_creation"]["port"], first + 1)
        self.assertEqual(self.disk(), raw)

    def test_retained_v1_failed_job_without_guard_can_retry_without_onboarding(self):
        from utils import cleanuparr_transition_jobs as jobs

        plan = self.fixture.preview()
        identifier = "1" * 32
        record = {
            **plan,
            "prepared_id": identifier,
            "status": "prepare_failed",
            "background_job": True,
        }
        transition.write_ownership(
            transition._path(identifier, directory=self.fixture.directory, create=True),
            record,
        )
        status = transition.transition_status(
            identifier,
            directory=self.fixture.directory,
            configuration=self.manager.config,
            manager=self.manager,
        )
        self.assertTrue(status["can_retry"])
        self.assertNotIn(
            self.fixture.source_name, self.disk()["cleanuparr"]["instances"]
        )
        queued = jobs.begin_preparation(
            self.manager,
            self.fixture.handler,
            self.fixture.updater,
            **status["retry_payload"],
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        with jobs._LOCK:
            worker = jobs._WORKERS.get(queued["prepared_id"])
        if worker is not None:
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        final = transition.transition_status(
            queued["prepared_id"], directory=self.fixture.directory
        )
        self.assertEqual(final["status"], "prepared")
        self.assertEqual(final["retry_of"], identifier)
        self.assertTrue(self.fixture.handler.running)

    def test_retained_v1_prepared_and_cutover_records_without_guard_remain_reversible(
        self,
    ):
        prepared = self.fixture.prepare()
        path = transition._path(
            prepared["prepared_id"], directory=self.fixture.directory
        )
        for action in ("cutover", "rollback"):
            record = transition.read_ownership(path)
            record.pop("configuration_guard")
            transition.write_ownership(path, record)
            if action == "cutover":
                transition.cutover_transition(
                    self.manager,
                    self.fixture.handler,
                    prepared["prepared_id"],
                    prepared["source_fingerprint"],
                    True,
                    directory=self.fixture.directory,
                    client_factory=self.fixture.api.factory,
                )
            else:
                transition.rollback_transition(
                    self.manager,
                    self.fixture.handler,
                    prepared["prepared_id"],
                    directory=self.fixture.directory,
                    client_factory=self.fixture.api.factory,
                )
        self.assertTrue(self.fixture.handler.running)

    def test_explicit_unowned_existing_target_does_not_persist_auto_setup_env_overlay(
        self,
    ):
        plan = self.fixture.preview()
        _name, target, _manifest, _receipt = targets.target_proposal(
            self.manager.config,
            self.fixture.source_name,
            self.fixture.source_name,
            self.fixture.directory,
            manager=self.manager,
            target_mode="create",
        )
        self.manager.config["cleanuparr"]["instances"][
            self.fixture.source_name
        ] = target
        self.seed()
        field = ("cleanuparr", "instances", self.fixture.source_name, "auto_setup")
        self.overlays[field] = "true"
        self.manager._merge_with_env(self.manager.config)
        plan = self.fixture.preview(mode="existing")
        prepared = transition.prepare_transition(
            self.manager,
            self.fixture.handler,
            self.fixture.source_name,
            self.fixture.source_name,
            plan["source_fingerprint"],
            target_mode="existing",
            target_fingerprint=plan["target_fingerprint"],
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        transition.cutover_transition(
            self.manager,
            self.fixture.handler,
            prepared["prepared_id"],
            prepared["source_fingerprint"],
            True,
            directory=self.fixture.directory,
            client_factory=self.fixture.api.factory,
        )
        self.assertTrue(target["auto_setup"])
        self.assertFalse(
            self.disk()["cleanuparr"]["instances"][self.fixture.source_name][
                "auto_setup"
            ]
        )

    def configure_managed_postgres(self):
        target = self.manager.config["cleanuparr"]["instances"]["Default"]
        target.update(
            enabled=True,
            postgres_enabled=True,
            postgres_database="cleanuparr_fixture",
            config_dir=str(self.root / "pg-state"),
        )
        self.manager.config["postgres"].update(
            enabled=False,
            host="127.0.0.1",
            port=5432,
            user="example",
            password="test-only",
        )
        self.seed()
        return target

    def test_targeted_postgres_preflight_and_confirmed_prewrite_failure_preserve_ram(
        self,
    ):
        target = self.configure_managed_postgres()
        held_env = target["env"]
        original_ram, original_disk = copy.deepcopy(self.manager.config), self.disk()
        self.overlays[("postgres", "enabled")] = "false"
        with self.assertRaisesRegex(
            cleanuparr_postgres.CleanuparrPostgresError, "environment variable"
        ):
            cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                self.manager, target_instance_name="Default"
            )
        self.assertIs(target["env"], held_env)
        self.assertEqual(self.manager.config, original_ram)
        self.assertEqual(self.disk(), original_disk)
        self.overlays.clear()
        with patch.object(
            persistence,
            "persist_configuration",
            side_effect=settings.CleanuparrSetupError("fixture prewrite refusal"),
        ):
            with self.assertRaises(cleanuparr_postgres.CleanuparrPostgresError):
                cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                    self.manager, target_instance_name="Default"
                )
        self.assertEqual(self.manager.config, original_ram)
        self.assertEqual(self.disk(), original_disk)

    def test_targeted_postgres_uncertain_write_retains_proof_and_recovers_explicitly(
        self,
    ):
        self.configure_managed_postgres()
        atomic = self.manager._atomic_write

        def uncertain(data):
            atomic(data)
            raise OSError("fixture post-replace failure")

        with patch.object(self.manager, "_atomic_write", side_effect=uncertain):
            with self.assertRaisesRegex(
                cleanuparr_postgres.CleanuparrPostgresError, "could not be confirmed"
            ):
                cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                    self.manager, target_instance_name="Default"
                )
        guard = self.manager._cleanuparr_postgres_persistence["Default"]
        self.assertTrue(guard["write_attempted"])
        self.assertIn("pending", guard)
        self.assertTrue(
            cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                self.manager, target_instance_name="Default"
            )
        )
        self.assertFalse(self.manager._cleanuparr_postgres_persistence)

    def test_targeted_postgres_storage_refusal_after_preflight_restores_owned_ram(self):
        self.configure_managed_postgres()
        original_ram, original_disk = copy.deepcopy(self.manager.config), self.disk()
        read = persistence._read
        for error in (
            OSError("fixture unavailable"),
            json.JSONDecodeError("fixture", "", 0),
        ):
            with self.subTest(error=type(error).__name__):
                count = 0

                def fail_after_preflight(manager):
                    nonlocal count
                    count += 1
                    # capture + validate_changes read before RAM mutation.
                    if count == 3:
                        raise error
                    return read(manager)

                with patch.object(
                    persistence, "_read", side_effect=fail_after_preflight
                ):
                    with self.assertRaisesRegex(
                        cleanuparr_postgres.CleanuparrPostgresError,
                        "could not be read safely",
                    ):
                        cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                            self.manager, target_instance_name="Default"
                        )
                self.assertEqual(self.manager.config, original_ram)
                self.assertEqual(self.disk(), original_disk)
                self.assertFalse(self.manager._cleanuparr_postgres_persistence)

    def test_actual_launch_process_scoped_save_preserves_unrelated_runtime_waits(self):
        before = self.apply_real_startup_waits()
        self.manager.config["plex"]["auto_update"] = True
        self.fixture.prepare()
        target = self.manager.config["cleanuparr"]["instances"][
            self.fixture.source_name
        ]
        target["env"]["CLEANUPARR_CONFIG_PATH"] = target["config_dir"]
        ConfigManager.save_config(self.manager, target["process_name"])
        for key in ("plex", "prowlarr", "seerr", "tautulli"):
            self.assertEqual(self.disk()[key], before[key])
        self.assertTrue(self.manager.config["plex"]["auto_update"])

    def recover_uncertain_target_creation(self, *, after_replace):
        plan = self.fixture.preview()
        atomic = self.manager._atomic_write

        def fail(candidate):
            if after_replace:
                atomic(candidate)
            raise OSError("fixture uncertain target publication")

        with patch.object(self.manager, "_atomic_write", side_effect=fail):
            with self.assertRaisesRegex(
                settings.CleanuparrSetupError, "could not be confirmed"
            ):
                self.fixture.prepare(plan)
        self.assertTrue(self.fixture.handler.running)
        receipt = targets.read_ownership(
            targets._receipt_path(self.fixture.source_name, self.fixture.directory)
        )
        self.assertIn("pending", receipt["configuration_guard"])
        identifier = "2" * 32
        transition.write_ownership(
            transition._path(identifier, directory=self.fixture.directory, create=True),
            {
                **plan,
                "prepared_id": identifier,
                "status": "prepare_failed",
                "background_job": True,
            },
        )
        status = transition.transition_status(
            identifier,
            directory=self.fixture.directory,
            configuration=self.manager.config,
            manager=self.manager,
        )
        self.assertTrue(status["can_retry"])
        prepared = self.fixture.prepare(plan)
        self.assertEqual(prepared["status"], "prepared")
        self.assertTrue(self.fixture.handler.running)

    def test_initial_target_pre_replace_uncertainty_remains_explicitly_retryable(self):
        self.recover_uncertain_target_creation(after_replace=False)

    def test_initial_target_post_replace_uncertainty_remains_explicitly_retryable(self):
        self.recover_uncertain_target_creation(after_replace=True)

    def refuse_legacy_ram_edit_after_uncertain_creation(self, *, after_replace):
        plan = self.fixture.preview(mode=None)
        atomic = self.manager._atomic_write

        def prepare():
            return transition.prepare_transition(
                self.manager,
                self.fixture.handler,
                self.fixture.source_name,
                self.fixture.source_name,
                plan["source_fingerprint"],
                target_mode=None,
                target_fingerprint=plan["target_fingerprint"],
                directory=self.fixture.directory,
                client_factory=self.fixture.api.factory,
                updater=self.fixture.updater,
            )

        def fail(candidate):
            if after_replace:
                atomic(candidate)
            raise OSError("fixture uncertain legacy publication")

        with patch.object(self.manager, "_atomic_write", side_effect=fail):
            with self.assertRaisesRegex(
                settings.CleanuparrSetupError, "could not be confirmed"
            ):
                prepare()
        receipt_path = targets._receipt_path(
            self.fixture.source_name, self.fixture.directory
        )
        receipt = targets.read_ownership(receipt_path)
        changed = copy.deepcopy(receipt["proposal"])
        changed["auto_update"] = not changed.get("auto_update")
        self.manager.config["cleanuparr"]["instances"][
            self.fixture.source_name
        ] = changed
        disk_before, receipt_before = self.path.read_bytes(), receipt_path.read_bytes()
        with self.assertRaisesRegex(
            settings.CleanuparrSetupError, "unsaved configuration changes"
        ):
            prepare()
        self.assertIs(
            self.manager.config["cleanuparr"]["instances"][self.fixture.source_name],
            changed,
        )
        self.assertEqual(self.path.read_bytes(), disk_before)
        self.assertEqual(receipt_path.read_bytes(), receipt_before)
        self.assertFalse(self.fixture.starts)
        self.assertTrue(self.fixture.handler.running)

    def test_legacy_pre_replace_retry_preserves_and_refuses_ram_only_target_edit(self):
        self.refuse_legacy_ram_edit_after_uncertain_creation(after_replace=False)

    def test_legacy_post_replace_retry_preserves_and_refuses_ram_only_target_edit(self):
        self.refuse_legacy_ram_edit_after_uncertain_creation(after_replace=True)

    def test_target_specific_postgres_setup_never_saves_unrelated_ram(self):
        target = self.manager.config["cleanuparr"]["instances"]["Default"]
        target.update(
            enabled=True,
            postgres_enabled=True,
            postgres_database="cleanuparr_fixture",
            config_dir=str(self.root / "pg-state"),
        )
        self.manager.config["postgres"].update(
            enabled=True,
            host="127.0.0.1",
            port=5432,
            user="example",
            password="test-only",
        )
        self.seed()
        self.manager.config["plex"]["auto_update"] = True
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(
                cleanuparr_postgres.configure_cleanuparr_postgres_runtime(
                    self.manager, target_instance_name="Default"
                )
            )
        self.assertFalse(self.disk()["plex"]["auto_update"])
        self.assertTrue(self.manager.config["plex"]["auto_update"])
        self.manager.save_config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
