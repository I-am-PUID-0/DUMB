"""Exercise the real router, auth dependency and admission middleware together."""

from pathlib import Path
import subprocess
import sys
import textwrap
import unittest


class NativeMigrationAPITests(unittest.TestCase):
    def test_version_authentication_and_bidirectional_mutation_admission(self):
        # Existing router tests intentionally install module doubles. A fresh
        # interpreter exercises actual FastAPI dependencies regardless of order.
        code = textwrap.dedent("""
            from pathlib import Path
            from types import SimpleNamespace
            from unittest.mock import Mock, patch
            import asyncio
            import json
            import tomllib
            from api.api_service import create_app
            from api.routers import infinidysk_v2 as router
            from utils import infinidysk_migration_admission as admission
            from utils.infinidysk_v2_migration import InfiniDyskV2MigrationError
            from utils.dependencies import get_process_handler, get_updater

            with patch('api.api_service.get_logger', return_value=Mock()):
                app = create_app()
            app.dependency_overrides[get_process_handler] = lambda: None
            app.dependency_overrides[get_updater] = lambda: None
            class Client:
                # Use ASGI directly so this gate needs only locked runtime
                # dependencies, including on the supported Python CI matrix.
                def __init__(self):
                    self.headers = {}
                def request(self, method, path, payload=None):
                    async def invoke():
                        messages = []
                        complete = asyncio.Event()
                        body = json.dumps(payload).encode() if payload is not None else b''
                        delivered = False
                        async def receive():
                            nonlocal delivered
                            if not delivered:
                                delivered = True
                                return {'type': 'http.request', 'body': body, 'more_body': False}
                            await complete.wait()
                            return {'type': 'http.disconnect'}
                        async def send(message):
                            messages.append(message)
                            if message['type'] == 'http.response.body' and not message.get('more_body'):
                                complete.set()
                        headers = {**self.headers, 'Content-Type': 'application/json'}
                        scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1', 'method': method, 'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'query_string': b'', 'root_path': '', 'server': ('localhost', 8000), 'client': ('127.0.0.1', 1), 'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()]}
                        await app(scope, receive, send)
                        start = next(message for message in messages if message['type'] == 'http.response.start')
                        raw = b''.join(message.get('body', b'') for message in messages if message['type'] == 'http.response.body')
                        return SimpleNamespace(status_code=start['status'], text=raw.decode(), headers={key.decode(): value.decode() for key, value in start['headers']}, json=lambda: json.loads(raw))
                    return asyncio.run(invoke())
                def get(self, path):
                    return self.request('GET', path)
                def post(self, path, json):
                    return self.request('POST', path, json)
                def patch(self, path, json):
                    return self.request('PATCH', path, json)
            manager = Mock()
            manager.status.return_value = {'protocol': 1, 'job': None}
            manager.get_report.return_value = 'Native fixture report\\n'
            capacity = {
                'status': 'insufficient', 'complete': True, 'estimated': True,
                'reserved': False, 'observed_at': 1,
                'source': {'entries': 10, 'logical_bytes': 1024, 'root_count': 1},
                'filesystems': [{'id': 'filesystem_1', 'roles': ['retained_backup', 'candidate'],
                    'base_required_bytes': 100, 'safety_margin_bytes': 64,
                    'required_bytes': 164, 'free_bytes': 100,
                    'shortfall_bytes': 64, 'sufficient': False}],
            }
            manager.preview.return_value = {'protocol': 1, 'ready': False, 'capacity': capacity}
            preview_task = {'protocol': 1, 'task': {'task_id': 'a' * 32, 'status': 'running', 'preview': None}}
            manager.preview_start.return_value = preview_task
            manager.preview_task.return_value = preview_task
            manager.preview_cancel.return_value = preview_task
            manager.start.return_value = {'job': {'job_id': 'a' * 32}}
            manager.prepare.return_value = {'job': {'job_id': 'b' * 32, 'mode': 'prepare'}}
            managed_target = {'target': {'use_managed_postgres': True, 'database': 'example_database'}}
            prepared_target = {'protocol': 1, 'ready': True, 'created': True,
                'target': {'host': '127.0.0.1', 'port': 5432, 'database': 'example_database'},
                'target_identity': {'system_identifier': 'fixture-cluster', 'database_oid': 1234, 'schema': 'public'}}
            manager.prepare_target.return_value = prepared_target
            manager.activate.return_value = {'job': {'job_id': 'b' * 32, 'stage': 'activating'}}
            manager.cleanup_preview.return_value = {'protocol': 1, 'ready': False, 'blockers': ['Source ownership review is required.']}
            manager.cleanup.return_value = {'job': {'status': 'completed', 'cleanup': {'state': 'queued'}}}
            manager.rollback.return_value = {'job': {'status': 'rolled_back'}}
            manager.retry_consumers.return_value = {'job': {'status': 'running', 'activation_exposed': True}}
            manager.finish_consumer_recovery.return_value = {'job': {'status': 'completed', 'activation_exposed': True}}
            manager.cancel.return_value = {'job': {'status': 'running', 'cancel_requested': True}}
            manager.retry_stage.return_value = {'job': {'status': 'running', 'stage_retry': {'state': 'retrying', 'attempt': 1}}}
            with patch.object(router, '_manager', return_value=manager), \
                 patch('utils.auth_config.AuthConfigManager.is_auth_enabled', return_value=True), \
                 patch.object(admission, 'infinidysk_namespace_migration_active', return_value=False), \
                 patch.object(admission, 'infinidysk_postgres_migration_active', return_value=False), \
                 patch.object(router.INFINIDYSK_V2_MIGRATION_MANAGER, 'has_blocking_job', return_value=False), \
                 patch.object(router.INFINIDYSK_V2_POSTGRES_MANAGER, 'has_blocking_job', return_value=False):
                client = Client()
                assert client.get('/process/infinidysk-v2/status').status_code == 401
                checks_path = '/process/infinidysk-v2/setup-checks'
                refresh_path = '/process/infinidysk-v2/rclone-refresh'
                opt_in = {'enable': True, 'review': 'c' * 64}
                assert client.get(checks_path).status_code == 401
                assert client.post(refresh_path, json=opt_in).status_code == 401
                assert client.get('/process/infinidysk-v2/postgres/status').status_code == 401
                assert client.post('/process/infinidysk-v2/preview/start', json={}).status_code == 401
                assert client.get('/process/infinidysk-v2/preview/task').status_code == 401
                assert client.get('/process/infinidysk-v2/preview/task/' + 'a' * 32).status_code == 401
                assert client.post('/process/infinidysk-v2/preview/task/' + 'a' * 32 + '/cancel', json={}).status_code == 401
                manager.preview_start.assert_not_called()
                manager.preview_task.assert_not_called()
                manager.preview_cancel.assert_not_called()
                assert client.get('/process/infinidysk-v2/jobs/' + 'a' * 32 + '/report').status_code == 401
                manager.get_report.assert_not_called()
                assert client.post('/process/infinidysk-v2/start', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/prepare', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target).status_code == 401
                manager.prepare_target.assert_not_called()
                assert client.post('/process/infinidysk-v2/activate', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/cancel', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/retry-consumers', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/retry-stage', json={}).status_code == 401
                manager.retry_stage.assert_not_called()
                assert client.post('/process/infinidysk-v2/finish-consumer-recovery', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/cleanup/preview', json={}).status_code == 401
                assert client.post('/process/infinidysk-v2/cleanup', json={}).status_code == 401
                with patch('utils.auth.decode_token', return_value=SimpleNamespace(type='access', sub='example')), patch('utils.auth_config.AuthConfigManager.validate_token_principal', return_value=True):
                    client.headers['Authorization'] = 'Bearer fixture'
                    status = client.get('/process/infinidysk-v2/status')
                    assert status.json()['protocol'] == 1
                    with patch('utils.infinidysk_v2_setup_checks.setup_checks', return_value={'protocol': 1}) as checks:
                        for payload in ({}, dict(opt_in, enable=1), dict(opt_in, review=None), dict(opt_in, url='invalid')):
                            assert client.post(refresh_path, json=payload).status_code == 422
                        checks.assert_not_called()
                        assert client.get(checks_path).headers['cache-control'] == 'no-store, private'
                        checks.assert_called_once_with(None, router.CONFIG_MANAGER, review=None)
                        assert client.post(refresh_path, json=opt_in).status_code == 200
                        checks.assert_called_with(None, router.CONFIG_MANAGER, review='c' * 64)
                    task_responses = [
                        status,
                        client.get('/process/infinidysk-v2/postgres/status'),
                        client.post('/process/infinidysk-v2/preview/start', json={'mode': 'migrate'}),
                        client.get('/process/infinidysk-v2/preview/task'),
                        client.get('/process/infinidysk-v2/preview/task/' + 'a' * 32),
                        client.post('/process/infinidysk-v2/preview/task/' + 'a' * 32 + '/cancel', json={}),
                    ]
                    for response in task_responses:
                        assert response.status_code == 200, response.text
                        assert response.headers['cache-control'] == 'no-store, private'
                        assert response.headers['pragma'] == 'no-cache'
                    report = client.get('/process/infinidysk-v2/jobs/' + 'a' * 32 + '/report')
                    assert report.status_code == 200, report.text
                    assert report.text == 'Native fixture report\\n'
                    assert report.headers['cache-control'] == 'no-store'
                    assert report.headers['x-content-type-options'] == 'nosniff'
                    assert report.headers['content-type'].startswith('text/plain')
                    manager.get_report.assert_called_once_with('a' * 32)
                    capabilities = client.get('/process/capabilities').json()
                    assert capabilities['api_version'] == app.version
                    assert capabilities['infinidysk_v2'] is True
                    assert capabilities['infinidysk_v2_prepared_activation'] is True
                    assert capabilities['infinidysk_v2_stage_retry'] is True
                    assert capabilities['infinidysk_v2_stage_retry_protocol'] == 1
                    assert capabilities['infinidysk_v2_migration_protocol'] == 1
                    assert capabilities['infinidysk_v2_cleanup'] is True
                    assert capabilities['infinidysk_v2_cleanup_protocol'] == 1
                    assert capabilities['infinidysk_v2_consumer_recovery'] is True
                    assert capabilities['infinidysk_v2_consumer_recovery_protocol'] == 1
                    assert capabilities['infinidysk_v2_postgres_prepare_target'] is True
                    assert capabilities['infinidysk_v2_postgres_prepare_target_protocol'] == 1
                    with patch.object(router, 'get_project_version', return_value='2.23.9'):
                        assert client.post(refresh_path, json=opt_in).status_code == 426
                        assert client.post('/process/infinidysk-v2/preview', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/prepare', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/activate', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/postgres/preview', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target).status_code == 426
                        manager.prepare_target.assert_not_called()
                        assert client.post('/process/infinidysk-v2/cleanup', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/cancel', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/retry-consumers', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/retry-stage', json={}).status_code == 426
                        assert client.post('/process/infinidysk-v2/finish-consumer-recovery', json={}).status_code == 426
                        assert client.get('/process/infinidysk-v2/status').status_code == 200
                        manager.preview.assert_not_called()
                    with patch.object(router, 'get_project_version', return_value='2.24.0'):
                        prepared = client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target)
                        assert prepared.status_code == 200, prepared.text
                        assert prepared.json() == prepared_target
                        assert prepared.headers['cache-control'] == 'no-store, private'
                        assert prepared.headers['pragma'] == 'no-cache'
                        manager.prepare_target.assert_called_once_with(managed_target)
                        manager.preview.assert_not_called()
                        manager.start.assert_not_called()
                        preview = client.post('/process/infinidysk-v2/preview', json={})
                        assert preview.status_code == 200, preview.text
                        assert preview.json()['capacity'] == capacity
                        assert preview.json()['ready'] is False
                        assert client.post('/process/infinidysk-v2/start', json={}).status_code == 200
                        with patch.object(router.INFINIDYSK_V2_MIGRATION_MANAGER, 'has_blocking_job', return_value=True):
                            assert client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target).status_code == 409
                            assert manager.prepare_target.call_count == 1
                            assert client.post('/process/infinidysk-v2/prepare', json={}).status_code == 409
                            assert client.post('/process/infinidysk-v2/activate', json={}).json()['job']['stage'] == 'activating'
                            assert client.post('/process/infinidysk-v2/cancel', json={}).json()['job']['cancel_requested'] is True
                            retry = client.post('/process/infinidysk-v2/retry-stage', json={'job_id': 'a' * 32, 'confirmation': 'current phrase'})
                            assert retry.status_code == 200, retry.text
                            assert retry.headers['cache-control'] == 'no-store, private'
                            assert retry.headers['pragma'] == 'no-cache'
                            assert retry.json()['job']['stage_retry']['state'] == 'retrying'
                            manager.retry_stage.assert_called_once_with({'job_id': 'a' * 32, 'confirmation': 'current phrase'})
                            assert client.post('/process/infinidysk-v2/retry-consumers', json={}).json()['job']['activation_exposed'] is True
                            assert client.post('/process/infinidysk-v2/finish-consumer-recovery', json={}).json()['job']['status'] == 'completed'
                        cleanup_preview = client.post('/process/infinidysk-v2/cleanup/preview', json={'job_id': 'a' * 32})
                        assert cleanup_preview.json()['ready'] is False
                        assert client.post('/process/infinidysk-v2/cleanup', json={}).json()['job']['cleanup']['state'] == 'queued'
                        with patch.object(router.INFINIDYSK_V2_POSTGRES_MANAGER, 'has_blocking_job', return_value=True):
                            assert client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target).status_code == 409
                            assert manager.prepare_target.call_count == 1
                            assert client.post('/process/infinidysk-v2/start', json={}).status_code == 409
                            assert client.patch('/config/', json={}).status_code == 409
                        token = admission.reserve_infinidysk_external_mutation('API fixture')
                        try:
                            denied = client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target)
                            assert denied.status_code == 409
                            assert denied.headers['x-dumb-admission-reason'] == 'dashboard_request'
                            assert 'dashboard request' in denied.json()['detail']
                            assert 'fixture' not in denied.text
                            assert manager.prepare_target.call_count == 1
                            assert client.post('/process/infinidysk-v2/start', json={}).status_code == 409
                        finally:
                            admission.release_infinidysk_external_mutation(token)
                        token = admission.reserve_infinidysk_external_mutation('service startup/update: private-service-name')
                        try:
                            denied = client.post('/process/infinidysk-v2/postgres/prepare-target', json=managed_target)
                            assert denied.status_code == 409
                            assert denied.headers['x-dumb-admission-reason'] == 'service_lifecycle'
                            assert 'starting or updating a service' in denied.json()['detail']
                            assert 'private-service-name' not in denied.text
                            assert manager.prepare_target.call_count == 1
                        finally:
                            admission.release_infinidysk_external_mutation(token)
                        manager.get_job.side_effect = InfiniDyskV2MigrationError('Invalid retained job identifier.')
                        response = client.get('/process/infinidysk-v2/jobs/invalid')
                        assert response.status_code == 409, response.text
                        assert response.json()['detail'] == 'Invalid retained job identifier.'
                        manager.get_report.side_effect = InfiniDyskV2MigrationError('The native report is unavailable for this job.')
                        report_missing = client.get('/process/infinidysk-v2/jobs/' + 'b' * 32 + '/report')
                        assert report_missing.status_code == 409, report_missing.text
                        assert report_missing.json()['detail'] == 'The native report is unavailable for this job.'
                    paths = app.openapi()['paths']
                    for path in ('/status', '/preview', '/rehearse', '/prepare', '/activate', '/start', '/jobs/{job_id}', '/jobs/{job_id}/report', '/rollback', '/cancel', '/retry-consumers', '/finish-consumer-recovery', '/cleanup/preview', '/cleanup', '/postgres/status', '/postgres/prepare-target', '/postgres/preview', '/postgres/start', '/postgres/cutover', '/postgres/cancel', '/postgres/rollback'):
                        assert '/process/infinidysk-v2' + path in paths, path
                    with Path('pyproject.toml').open('rb') as metadata:
                        source_version = tomllib.load(metadata)['project']['version']
                    assert app.version == source_version
            """)
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
