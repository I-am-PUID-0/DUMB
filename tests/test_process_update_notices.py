import asyncio
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


def _install_process_router_stubs():
    fastapi = types.ModuleType("fastapi")

    class HTTPException(Exception):
        def __init__(self, status_code=500, detail=None):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class APIRouter:
        def get(self, *args, **kwargs):
            return lambda func: func

        def post(self, *args, **kwargs):
            return lambda func: func

        def delete(self, *args, **kwargs):
            return lambda func: func

    fastapi.APIRouter = APIRouter
    fastapi.HTTPException = HTTPException
    fastapi.Depends = lambda *args, **kwargs: None
    fastapi.Query = lambda default=None, *args, **kwargs: default
    fastapi.WebSocket = type("WebSocket", (), {})
    fastapi.Request = type("Request", (), {})
    fastapi.Response = type("Response", (), {})
    sys.modules["fastapi"] = fastapi

    fastapi_concurrency = types.ModuleType("fastapi.concurrency")

    async def run_in_threadpool(func, *args, **kwargs):
        return func(*args, **kwargs)

    fastapi_concurrency.run_in_threadpool = run_in_threadpool
    sys.modules["fastapi.concurrency"] = fastapi_concurrency

    pydantic = types.ModuleType("pydantic")

    class BaseModel:
        def __init_subclass__(cls, **kwargs):
            return super().__init_subclass__()

    pydantic.BaseModel = BaseModel
    pydantic.ConfigDict = lambda **kwargs: dict(kwargs)
    pydantic.Field = lambda default=None, **kwargs: default
    sys.modules["pydantic"] = pydantic

    dependencies = types.ModuleType("utils.dependencies")
    for name in (
        "get_process_handler",
        "get_logger",
        "get_api_state",
        "get_updater",
        "get_optional_current_user",
        "get_media_protection_manager",
    ):
        setattr(dependencies, name, lambda *args, **kwargs: None)
    sys.modules["utils.dependencies"] = dependencies

    config_loader = types.ModuleType("utils.config_loader")
    config_loader.CONFIG_MANAGER = types.SimpleNamespace(get=lambda *args, **kwargs: {})
    config_loader.find_service_config = lambda *args, **kwargs: (None, None)
    sys.modules["utils.config_loader"] = config_loader

    setup = types.ModuleType("utils.setup")
    setup.COMMIT_PIN_SERVICE_KEYS = set()
    setup.ensure_managed_postgres_database = lambda *args, **kwargs: None
    setup.read_nzbdav_install_info = lambda *args, **kwargs: {}
    setup.setup_project = lambda *args, **kwargs: None
    setup._prepare_whisparr_profile_config = lambda *args, **kwargs: None
    sys.modules["utils.setup"] = setup

    core_services = types.ModuleType("utils.core_services")
    core_services.get_core_services = lambda *args, **kwargs: []
    core_services.has_core_service = lambda *args, **kwargs: False
    sys.modules["utils.core_services"] = core_services

    dependency_map = types.ModuleType("utils.dependency_map")
    dependency_map.build_conditional_dependency_map = lambda *args, **kwargs: {}
    dependency_map.filter_conditional_deps_for_instance = lambda *args, **kwargs: {}
    sys.modules["utils.dependency_map"] = dependency_map

    versions = types.ModuleType("utils.versions")
    versions.Versions = lambda *args, **kwargs: types.SimpleNamespace(
        display_version=lambda _key, version: version,
    )
    sys.modules["utils.versions"] = versions

    psutil = types.ModuleType("psutil")
    psutil.pid_exists = lambda pid: False
    sys.modules.setdefault("psutil", psutil)


_install_process_router_stubs()
sys.modules.pop("api.routers.process", None)

from api.routers import process as process_router


class FakeAPIState:
    def __init__(self):
        self.statuses = []
        self.notices = {"applied": [], "info": []}

    def get_update_statuses(self):
        return self.statuses

    def get_update_notices(self):
        return self.notices

    def get_update_status(self, process_name):
        return next(
            (
                status
                for status in self.statuses
                if status.get("process_name") == process_name
            ),
            None,
        )


class FakeUpdater:
    def supports_manual_update(self, config_key, config):
        return config_key == "radarr" and bool(config.get("repo_name"))


class ProcessUpdateNoticeHelperTests(unittest.TestCase):
    def test_preferences_use_stable_keys_without_changing_public_notice_ids(self):
        status = {
            "process_name": "DUMB API",
            "status": "update_available",
            "available_version": "2.27.0",
            "checked_at": 10,
        }
        first = process_router._build_update_notice_entry(status)
        later = process_router._build_update_notice_entry({**status, "checked_at": 20})
        self.assertEqual(first["id"], "DUMB API:update_available:2.27.0")
        self.assertEqual(first["id"], later["id"])
        self.assertRegex(first["preference_key"], r"^update:v1:[a-f0-9]{64}$")
        self.assertEqual(first["preference_key"], later["preference_key"])
        unknown = process_router._build_update_notice_entry(
            {"process_name": "DUMB API", "status": "update_available", "checked_at": 10}
        )
        self.assertNotIn("preference_key", unknown)

    def test_service_catalog_endpoints_dispatch_template_reads(self):
        template_path = str(
            Path(__file__).resolve().parents[1] / "utils" / "dumb_config.json"
        )
        manager = types.SimpleNamespace(default_config_path=template_path, config={})
        manager.get = lambda key, default=None: manager.config.get(key, default)
        logger = Mock()
        dispatched = []

        async def record_threadpool_dispatch(func, *args, **kwargs):
            dispatched.append((func, args, kwargs))
            return func(*args, **kwargs)

        with (
            patch.object(process_router, "CONFIG_MANAGER", manager),
            patch.object(
                process_router, "run_in_threadpool", record_threadpool_dispatch
            ),
        ):
            core_services = asyncio.run(process_router.get_core_services(logger=logger))
            optional_services = asyncio.run(
                process_router.get_optional_services(
                    logger=logger, core_service=None, optional_services=[]
                )
            )

        self.assertTrue(core_services["core_services"])
        self.assertTrue(optional_services["optional_services"])
        template_reads = [
            call
            for call in dispatched
            if call[0] is process_router._load_template_config
        ]
        secret_reads = [
            call
            for call in dispatched
            if call[0] is process_router._resolve_cloudflared_tunnel_token
        ]
        self.assertEqual(len(template_reads), 2)
        self.assertEqual(len(secret_reads), 1)
        self.assertTrue(
            all(call[1] == (template_path, logger) for call in template_reads)
        )

    def test_slow_template_read_does_not_block_event_loop(self):
        template_path = str(
            Path(__file__).resolve().parents[1] / "utils" / "dumb_config.json"
        )
        manager = types.SimpleNamespace(default_config_path=template_path, config={})
        manager.get = lambda key, default=None: manager.config.get(key, default)
        logger = Mock()
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        read_template = process_router._load_template_config

        def slow_read(path, read_logger):
            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("test did not release the slow template read")
            result = read_template(path, read_logger)
            finished.set()
            return result

        async def threadpool(func, *args, **kwargs):
            return await asyncio.to_thread(func, *args, **kwargs)

        async def check_event_loop_progress():
            request = asyncio.create_task(
                process_router.get_core_services(logger=logger)
            )
            await asyncio.to_thread(started.wait, 1)
            progressed_while_reading = not finished.is_set()
            release.set()
            await request
            return progressed_while_reading

        with (
            patch.object(process_router, "CONFIG_MANAGER", manager),
            patch.object(process_router, "_load_template_config", slow_read),
            patch.object(process_router, "run_in_threadpool", threadpool),
        ):
            progressed_while_reading = asyncio.run(check_event_loop_progress())

        self.assertTrue(progressed_while_reading)

    def test_notice_preserves_explicit_source_target_evidence(self):
        for installed in (True, False):
            with self.subTest(installed=installed):
                notice = process_router._build_update_notice_entry(
                    {
                        "process_name": "DUMB Frontend",
                        "status": "blocked",
                        "current_version": "v1.92.0",
                        "available_version": "v1.91.0",
                        "configured_target_kind": "release",
                        "configured_target_installed": installed,
                    }
                )
                self.assertEqual("release", notice["configured_target_kind"])
                self.assertIs(installed, notice["configured_target_installed"])

    def test_process_list_includes_dashboard_update_metadata(self):
        api_state = FakeAPIState()
        api_state.statuses = [
            {
                "process_name": "Radarr",
                "status": "update_available",
                "available_version": "1.1.0",
            }
        ]
        process_entries = [
            {
                "process_name": "Radarr",
                "config_key": "radarr",
                "config": {"enabled": True, "repo_name": "Radarr"},
            },
            {
                "process_name": "PostgreSQL",
                "config_key": "postgres",
                "config": {"enabled": True},
            },
        ]

        with patch.object(
            process_router, "_collect_process_entries", return_value=process_entries
        ):
            result = process_router.fetch_processes(
                logger=None,
                api_state=api_state,
                updater=FakeUpdater(),
                current_user=None,
            )

        radarr, postgres = result["processes"]
        self.assertTrue(radarr["supports_manual_update"])
        self.assertEqual("update_available", radarr["update_status"]["status"])
        self.assertFalse(postgres["supports_manual_update"])
        self.assertIsNone(postgres["update_status"])

    def test_update_notes_target_prefers_compare_for_branch_markers(self):
        url, label = process_router._update_notes_target(
            "https://github.com/example/service", "beta-abc1234", "beta-def5678"
        )

        self.assertEqual(
            url, "https://github.com/example/service/compare/abc1234...def5678"
        )
        self.assertEqual(label, "Compare commits")

    def test_update_notes_target_links_dumb_dev_build_release(self):
        url, label = process_router._update_notes_target(
            "https://github.com/I-am-PUID-0/DUMB", None, "2.5.0-dev.1"
        )

        self.assertEqual(
            url, "https://github.com/I-am-PUID-0/DUMB/releases/tag/dev-build"
        )
        self.assertEqual(label, "View dev build")

    def test_update_notes_target_links_release_tag(self):
        url, label = process_router._update_notes_target(
            "https://github.com/example/service", "1.0.0", "1.1.0"
        )

        self.assertEqual(url, "https://github.com/example/service/releases/tag/1.1.0")
        self.assertEqual(label, "Release notes")

    def test_build_update_notice_entry_preserves_explicit_release_url(self):
        entry = process_router._build_update_notice_entry(
            {
                "process_name": "Radarr",
                "status": "update_available",
                "current_version": "1.0.0",
                "available_version": "1.1.0",
                "release_url": "https://example.test/custom",
                "notes_label": "Custom notes",
            },
            {
                "process_name": "Radarr",
                "name": "Radarr Main",
                "repo_url": "https://github.com/example/radarr",
            },
        )

        self.assertEqual(entry["type"], "available")
        self.assertEqual(entry["display_name"], "Radarr Main")
        self.assertEqual(entry["release_url"], "https://example.test/custom")
        self.assertEqual(entry["notes_label"], "Custom notes")

    def test_build_update_notice_entry_includes_release_distance(self):
        entry = process_router._build_update_notice_entry(
            {
                "process_name": "DUMB API",
                "status": "update_available",
                "current_version": "2.1.0",
                "available_version": "2.4.0",
                "releases_behind": 3,
            },
            {
                "process_name": "DUMB API",
                "repo_url": "https://github.com/I-am-PUID-0/DUMB",
            },
        )

        self.assertEqual(3, entry["releases_behind"])

    def test_update_notices_filters_project_scope_to_dumb_processes(self):
        api_state = FakeAPIState()
        api_state.statuses = [
            {
                "process_name": "DUMB API",
                "status": "update_available",
                "available_version": "2.6.0",
            },
            {
                "process_name": "Radarr",
                "status": "update_available",
                "available_version": "1.1.0",
            },
        ]
        process_entries = [
            {
                "process_name": "DUMB API",
                "name": "DUMB API",
                "repo_url": "https://github.com/I-am-PUID-0/DUMB",
            },
            {
                "process_name": "Radarr",
                "name": "Radarr",
                "repo_url": "https://github.com/example/radarr",
            },
        ]

        with patch.object(
            process_router, "_collect_process_entries", return_value=process_entries
        ):
            result = process_router.update_notices(scope="project", api_state=api_state)

        self.assertEqual(result["scope"], "project")
        self.assertEqual(
            [item["process_name"] for item in result["available"]], ["DUMB API"]
        )

    def test_update_notices_all_scope_includes_non_dumb_processes(self):
        api_state = FakeAPIState()
        api_state.statuses = [
            {
                "process_name": "Radarr",
                "status": "update_available",
                "available_version": "1.1.0",
            },
        ]

        with patch.object(process_router, "_collect_process_entries", return_value=[]):
            result = process_router.update_notices(scope="all", api_state=api_state)

        self.assertEqual(
            [item["process_name"] for item in result["available"]], ["Radarr"]
        )


if __name__ == "__main__":
    unittest.main()
