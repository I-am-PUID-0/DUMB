"""Exercise Silo's canonical onboarding path with isolated controller state."""

from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class SiloOnboardingTests(unittest.TestCase):
    def run_isolated(self, body):
        code = textwrap.dedent("""
            import copy
            import json
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import Mock, patch

            from fastapi import HTTPException
            from api.routers import process as router

            defaults_path = Path('utils/dumb_config.json')
            defaults = json.loads(defaults_path.read_text())

            def fixture(options=None):
                config = {key: copy.deepcopy(defaults[key]) for key in ('silo', 'postgres')}
                config['postgres'].update(enabled=False, databases=[])
                manager = SimpleNamespace(
                    config=config,
                    default_config_path=str(defaults_path),
                    get=lambda key, default=None: config.get(key, default),
                    find_key_for_process=lambda name: next(
                        ((key, None) for key, cfg in config.items()
                         if cfg.get('process_name') == name), (None, None)),
                    save_config=Mock(),
                    reload=Mock(),
                )
                request = router.UnifiedStartRequest(
                    core_services=[{'name': 'silo', 'service_options': {'silo': options or {}}}],
                    optional_services=[],
                )
                return config, manager, request
            """) + textwrap.dedent(body)
        result = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=45,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_canonical_start_prepares_managed_database_and_reserves_three_ports(self):
        self.run_isolated("""
            config, manager, request = fixture()
            events, started = [], set()
            updater = Mock()

            def start(name, **kwargs):
                if name == config['silo']['process_name']:
                    assert config['postgres']['enabled'] is True
                    assert {'name': 'silo', 'enabled': True} in config['postgres']['databases']
                    assert 'database-ready' in events, events
                    assert [config['silo'][field] for field in (
                        'port', 'jellyfin_port', 'audiobookshelf_port')
                    ] == [8073, 8074, 8075], config['silo']
                events.append(name)
                started.add(name)
                return object(), None

            def initialize(*args):
                events.append('database-ready')
                return True, None

            updater.auto_update.side_effect = start
            api_state = Mock()
            api_state.get_status.side_effect = lambda name: 'running' if name in started else 'stopped'
            with patch.object(router, 'CONFIG_MANAGER', manager), \
                 patch.object(router, 'initialize_postgres_databases', side_effect=initialize) as database, \
                 patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                 patch.object(router, 'infinidysk_postgres_migration_active', return_value=False), \
                 patch.object(router, 'wait_for_process_running', side_effect=lambda state, name, **kwargs: name in started), \
                 patch.object(router, '_is_port_available', side_effect=lambda port: port not in {8070, 8071, 8072}), \
                 patch('utils.neutarr_settings.any_arr_uses_neutarr', return_value=False), \
                 patch('utils.profilarr_settings.any_arr_uses_profilarr', return_value=False):
                result = router._run_startup_admitted(request, updater, api_state, Mock())
            assert result['errors'] == [], result
            assert events == [config['postgres']['process_name'], 'database-ready', config['silo']['process_name']], events
            database.assert_called_once()
            manager.reload.assert_called_once()
            """)

    def test_canonical_external_database_never_enables_or_initializes_managed_postgres(
        self,
    ):
        self.run_isolated("""
            options = {'env': {'DATABASE_URL_FILE': '/private/external-postgres-url'}}
            config, manager, request = fixture(options)
            before = copy.deepcopy(config['postgres'])
            started = set()
            updater = Mock()
            updater.auto_update.side_effect = lambda name, **kwargs: (started.add(name) or object(), None)
            api_state = Mock()
            api_state.get_status.side_effect = lambda name: 'running' if name in started else 'stopped'
            with patch.object(router, 'CONFIG_MANAGER', manager), \
                 patch.object(router, 'initialize_postgres_databases') as database, \
                 patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                 patch.object(router, 'infinidysk_postgres_migration_active', return_value=False), \
                 patch.object(router, 'wait_for_process_running', side_effect=lambda state, name, **kwargs: name in started), \
                 patch.object(router, '_is_port_available', return_value=True), \
                 patch('utils.neutarr_settings.any_arr_uses_neutarr', return_value=False), \
                 patch('utils.profilarr_settings.any_arr_uses_profilarr', return_value=False):
                result = router._run_startup_admitted(request, updater, api_state, Mock())
            assert result['errors'] == [], result
            assert started == {config['silo']['process_name']}, started
            assert config['postgres'] == before
            database.assert_not_called()
            """)

    def _run_combined_silo_and_pgadmin(self, silo_fails):
        self.run_isolated(f"silo_fails = {silo_fails!r}\n" + textwrap.dedent("""
                config, manager, request = fixture()
                config['pgadmin'] = copy.deepcopy(defaults['pgadmin'])
                request.optional_services = ['pgadmin']
                started, launches, database_ports = set(), [], []
                postgres_name = config['postgres']['process_name']
                silo_name = config['silo']['process_name']
                pgadmin_name = config['pgadmin']['process_name']
                postgres_port = config['postgres']['port']
                original_error = 'Silo fixture source build failed'

                def start(name, **kwargs):
                    launches.append(name)
                    if name == silo_name and silo_fails:
                        return None, original_error
                    started.add(name)
                    return object(), None

                def available(port):
                    return not (port == postgres_port and postgres_name in started)

                def initialize(host, port, *args):
                    database_ports.append(port)
                    if port != postgres_port:
                        return False, 'No PostgreSQL server on reassigned port'
                    return True, None

                updater, api_state = Mock(), Mock()
                updater.auto_update.side_effect = start
                api_state.get_status.side_effect = lambda name: 'running' if name in started else 'stopped'
                with patch.object(router, 'CONFIG_MANAGER', manager), \
                     patch.object(router, 'initialize_postgres_databases', side_effect=initialize), \
                     patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                     patch.object(router, 'infinidysk_postgres_migration_active', return_value=False), \
                     patch.object(router, 'wait_for_process_running', side_effect=lambda state, name, **kwargs: name in started), \
                     patch.object(router, '_is_port_available', side_effect=available), \
                     patch('utils.neutarr_settings.any_arr_uses_neutarr', return_value=False), \
                     patch('utils.profilarr_settings.any_arr_uses_profilarr', return_value=False):
                    if silo_fails:
                        try:
                            router._run_startup_admitted(request, updater, api_state, Mock())
                        except HTTPException as error:
                            assert error.status_code == 500, error
                            assert isinstance(error.detail, dict), error.detail
                            assert len(error.detail['errors']) == 1, error.detail
                            assert error.detail['errors'][0]['service'] == 'silo', error.detail
                            assert original_error in error.detail['errors'][0]['error'], error.detail
                        else:
                            raise AssertionError('Failed Silo startup was reported as successful')
                    else:
                        result = router._run_startup_admitted(request, updater, api_state, Mock())
                        assert result['errors'] == [], result
                        assert result['results'] == [{'service': 'silo', 'status': 'started'}], result

                assert config['postgres']['port'] == postgres_port, config['postgres']['port']
                assert database_ports == [postgres_port, postgres_port], database_ports
                assert launches.count(postgres_name) == 1, launches
                assert launches == [postgres_name, silo_name, pgadmin_name], launches
                assert pgadmin_name in started, started
                """))

    def test_combined_silo_and_pgadmin_keep_started_postgres_port(self):
        self._run_combined_silo_and_pgadmin(silo_fails=False)

    def test_combined_pgadmin_does_not_mask_silo_startup_failure(self):
        self._run_combined_silo_and_pgadmin(silo_fails=True)

    def test_migration_admission_uses_requested_managed_or_external_database(self):
        self.run_isolated("""
            cases = [
                ({}, {}, True),
                ({}, {'env': {'DATABASE_URL': 'postgresql://external@db.example.com/silo'}}, False),
                ({}, {'env': {'DATABASE_URL_FILE': '/private/external-url'}}, False),
                ({'env': {'DATABASE_URL': 'postgresql://external@db.example.com/silo'}}, {'env': {}}, True),
                ({}, {'postgres_enabled': False, 'env': {'DATABASE_URL': 'postgresql://external@db.example.com/silo'}}, False),
            ]
            for persisted, options, expected in cases:
                config, manager, request = fixture(options)
                config['silo'].update(persisted)
                before = copy.deepcopy(config)
                with patch.object(router, 'CONFIG_MANAGER', manager):
                    assert router._startup_requires_migration_admission(request) is expected, (persisted, options)
                    with patch.object(router, 'infinidysk_postgres_migration_active', return_value=True), \
                         patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                         patch.object(router, 'infinidysk_v2_jobs_active', return_value=False), \
                         patch.object(router, '_run_startup_admitted', return_value={'results': [], 'errors': []}) as startup:
                        try:
                            router._run_startup(request, Mock(), Mock(), Mock())
                        except HTTPException as error:
                            assert expected and error.status_code == 409, error
                        else:
                            assert not expected, (persisted, options)
                        assert startup.call_count == (0 if expected else 1)
                assert config == before
                manager.save_config.assert_not_called()
            for options, expected in (
                ({}, True),
                ({'env': {'DATABASE_URL_FILE': '/private/external-url'}}, False),
            ):
                config, manager, _ = fixture()
                request = router.UnifiedStartRequest(
                    core_services=[], optional_services=['silo'],
                    optional_service_options={'silo': options},
                )
                with patch.object(router, 'CONFIG_MANAGER', manager):
                    assert router._startup_requires_migration_admission(request) is expected
                manager.save_config.assert_not_called()
            """)

    def test_database_initialization_failure_does_not_attempt_silo_start(self):
        self.run_isolated("""
            config, manager, request = fixture()
            started = set()
            updater = Mock()
            updater.auto_update.side_effect = lambda name, **kwargs: (started.add(name) or object(), None)
            with patch.object(router, 'CONFIG_MANAGER', manager), \
                 patch.object(router, 'initialize_postgres_databases', return_value=(False, 'database unavailable')), \
                 patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                 patch.object(router, 'infinidysk_postgres_migration_active', return_value=False), \
                 patch.object(router, 'wait_for_process_running', side_effect=lambda state, name, **kwargs: name in started), \
                 patch('utils.neutarr_settings.any_arr_uses_neutarr', return_value=False), \
                 patch('utils.profilarr_settings.any_arr_uses_profilarr', return_value=False):
                try:
                    router._run_startup_admitted(request, updater, Mock(), Mock())
                except HTTPException as error:
                    assert error.status_code == 500, error
                    assert error.detail['errors'][0]['service'] == 'silo', error.detail
                    assert 'database unavailable' in str(error.detail), error.detail
                else:
                    raise AssertionError('Silo startup continued after failed database preparation')
            assert started == {config['postgres']['process_name']}, started
            """)

    def test_running_silo_keeps_all_three_owned_ports(self):
        self.run_isolated("""
            config, manager, request = fixture(
                {'env': {'DATABASE_URL_FILE': '/private/external-postgres-url'}}
            )
            config['silo']['enabled'] = True
            ports = [config['silo'][field] for field in (
                'port', 'jellyfin_port', 'audiobookshelf_port')]
            updater = Mock()
            api_state = Mock()
            api_state.get_status.return_value = 'running'
            with patch.object(router, 'CONFIG_MANAGER', manager), \
                 patch.object(router, 'initialize_postgres_databases') as database, \
                 patch.object(router, 'infinidysk_namespace_migration_active', return_value=False), \
                 patch.object(router, 'infinidysk_postgres_migration_active', return_value=False), \
                 patch.object(router, 'wait_for_process_running', return_value=True), \
                 patch.object(router, '_is_port_available', return_value=False) as available, \
                 patch('utils.neutarr_settings.any_arr_uses_neutarr', return_value=False), \
                 patch('utils.profilarr_settings.any_arr_uses_profilarr', return_value=False):
                result = router._run_startup_admitted(request, updater, api_state, Mock())
            assert result['errors'] == [], result
            assert [config['silo'][field] for field in (
                'port', 'jellyfin_port', 'audiobookshelf_port')] == ports
            database.assert_not_called()
            updater.auto_update.assert_not_called()
            available.assert_not_called()
            """)
