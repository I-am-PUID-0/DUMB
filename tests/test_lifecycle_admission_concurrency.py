"""Bounded HTTP/admission proofs without production, services or test dependencies."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

_ASGI_PROOF = r"""
import asyncio
import threading
import anyio
from unittest.mock import Mock, patch
from api.api_service import create_app
from utils import infinidysk_migration_admission as admission
from tests.test_infinidysk_v2_admission import NativeMigrationAdmissionTests
fixture = NativeMigrationAdmissionTests()
fixture.setUp()
with patch('api.api_service.get_logger', return_value=Mock()):
    app = create_app()
@app.get('/reserved-read')
async def read(): return {'ready': True}
@app.post('/reserved-write')
async def write(): return {'done': True}
async def request(method, path):
    complete = asyncio.Event()
    delivered = False
    messages = []
    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {'type':'http.request','body':b'','more_body':False}
        await complete.wait()
        return {'type':'http.disconnect'}
    async def send(message):
        messages.append(message)
        if message['type'] == 'http.response.body' and not message.get('more_body'):
            complete.set()
    scope = {'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},
        'http_version':'1.1','method':method,'scheme':'http','path':path,
        'raw_path':path.encode(),'query_string':b'','root_path':'',
        'server':('reserved.example',8000),'client':('127.0.0.1',1),'headers':[]}
    await app(scope, receive, send)
    return next(m['status'] for m in messages if m['type'] == 'http.response.start')
"""


class LifecycleAdmissionConcurrencyTests(unittest.TestCase):
    def run_proof(self, script, *, asgi=False):
        with tempfile.TemporaryDirectory(prefix="dumb-lifecycle-auth-") as config_root:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    (_ASGI_PROOF if asgi else "") + textwrap.dedent(script),
                ],
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "DUMB_AUTH_CONFIG_PATH": str(Path(config_root) / "users.json"),
                },
                timeout=40,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr[-6000:])

    def test_http_admission_contention_keeps_reads_and_cleans_both_cancellation_modes(
        self,
    ):
        self.run_proof(
            r"""
            async def prove(mode):
                held, release, entered, cleaned = (threading.Event() for _ in range(4))
                def hold():
                    with admission.INFINIDYSK_MIGRATION_ADMISSION_LOCK:
                        held.set()
                        assert release.wait(3), 'fixture lock holder timed out'
                holder = threading.Thread(target=hold)
                holder.start()
                assert await asyncio.to_thread(held.wait, 1)
                reserve, free = admission.reserve_infinidysk_external_mutation, admission.release_infinidysk_external_mutation
                def observe(label):
                    entered.set()
                    return reserve(label)
                def cleanup(token):
                    free(token)
                    cleaned.set()
                scopes, responses = [], []
                async def mutation():
                    with anyio.CancelScope() as scope:
                        scopes.append(scope)
                        responses.append(await request('POST', '/reserved-write'))
                task = None
                try:
                    with patch.object(admission, 'reserve_infinidysk_external_mutation', side_effect=observe), patch.object(admission, 'release_infinidysk_external_mutation', side_effect=cleanup), patch('utils.installation_backup.installation_backup_blocker', return_value=None):
                        task = asyncio.create_task(mutation())
                        assert await asyncio.to_thread(entered.wait, 1)
                        assert await asyncio.wait_for(request('GET', '/reserved-read'), timeout=.5) == 200
                        if mode == 'scope':
                            scopes[0].cancel()
                        elif mode == 'task':
                            task.cancel()
                        await anyio.sleep(.01)
                        release.set()
                        try:
                            await task
                        except asyncio.CancelledError:
                            assert mode == 'task'
                        assert await asyncio.to_thread(cleaned.wait, 1), 'late token was not released'
                        assert not admission._EXTERNAL_MUTATIONS
                        if mode == 'normal':
                            assert responses == [200]
                finally:
                    release.set()
                    await asyncio.to_thread(holder.join, 2)
                    assert not holder.is_alive()
                    if task is not None and not task.done():
                        await task
            try:
                for mode in ('normal', 'scope', 'task'):
                    anyio.run(prove, mode)
            finally:
                fixture.doCleanups()
            """,
            asgi=True,
        )

    def test_raw_task_cancellation_during_release_still_cleans_token(self):
        self.run_proof(
            r"""
            entered, release, cleaned = (threading.Event() for _ in range(3))
            free = admission.release_infinidysk_external_mutation
            def cleanup(token):
                entered.set()
                assert release.wait(3), 'fixture release worker timed out'
                free(token)
                cleaned.set()
            async def prove():
                task = asyncio.create_task(request('POST', '/reserved-write'))
                try:
                    assert await asyncio.to_thread(entered.wait, 1)
                    assert admission._EXTERNAL_MUTATIONS
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    assert await asyncio.wait_for(request('GET', '/reserved-read'), timeout=.5) == 200
                    release.set()
                    assert await asyncio.to_thread(cleaned.wait, 1)
                    assert not admission._EXTERNAL_MUTATIONS
                finally:
                    release.set()
                    if not task.done():
                        await task
            try:
                with patch.object(admission, 'release_infinidysk_external_mutation', side_effect=cleanup), patch('utils.installation_backup.installation_backup_blocker', return_value=None):
                    anyio.run(prove)
            finally:
                fixture.doCleanups()
            """,
            asgi=True,
        )

    def test_raw_cancellation_before_release_worker_starts_retains_cleanup(self):
        self.run_proof(
            r"""
            entered, release, cleaned = (threading.Event() for _ in range(3))
            capacity_workers = []
            def occupy():
                entered.set()
                assert release.wait(3), 'fixture capacity worker timed out'
            @app.post('/reserved-capacity')
            async def capacity():
                capacity_workers.append(asyncio.create_task(anyio.to_thread.run_sync(occupy)))
                assert await asyncio.to_thread(entered.wait, 1)
                return {'done':True}
            free = admission.release_infinidysk_external_mutation
            def cleanup(token):
                free(token)
                cleaned.set()
            async def prove():
                limiter = anyio.to_thread.current_default_thread_limiter()
                previous = limiter.total_tokens
                limiter.total_tokens = 1
                task = asyncio.create_task(request('POST', '/reserved-capacity'))
                try:
                    assert await asyncio.to_thread(entered.wait, 1)
                    await asyncio.sleep(.05)
                    assert admission._EXTERNAL_MUTATIONS and not cleaned.is_set()
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    assert not cleaned.is_set(), 'release unexpectedly bypassed saturated worker pool'
                    release.set()
                    await asyncio.gather(*capacity_workers)
                    assert await asyncio.to_thread(cleaned.wait, 1), 'queued cleanup was abandoned'
                    assert not admission._EXTERNAL_MUTATIONS
                finally:
                    release.set()
                    await asyncio.gather(*capacity_workers)
                    if not task.done():
                        await task
                    limiter.total_tokens = previous
            try:
                with patch.object(admission, 'release_infinidysk_external_mutation', side_effect=cleanup), patch('utils.installation_backup.installation_backup_blocker', return_value=None):
                    anyio.run(prove)
            finally:
                fixture.doCleanups()
            """,
            asgi=True,
        )

    def test_backup_blocker_io_keeps_event_loop_available(self):
        self.run_proof(
            r"""
            entered, release = threading.Event(), threading.Event()
            def blocker():
                entered.set()
                assert release.wait(2), 'fixture blocker timed out'
                return None
            async def prove():
                task = asyncio.create_task(request('GET', '/openapi.json'))
                try:
                    assert await asyncio.to_thread(entered.wait, 1)
                    await asyncio.sleep(.01)
                    assert not task.done()
                    release.set()
                    assert (await task) == 200
                finally:
                    release.set()
                    await task
            try:
                with patch('utils.installation_backup.installation_backup_blocker', side_effect=blocker):
                    anyio.run(prove)
            finally:
                fixture.doCleanups()
            """,
            asgi=True,
        )

    def test_handler_error_and_admission_refusal_release_only_owned_token(self):
        self.run_proof(
            r"""
            @app.post('/reserved-error')
            async def fail(): raise RuntimeError('bounded handler error')
            async def prove():
                with patch('utils.installation_backup.installation_backup_blocker', return_value=None):
                    with fixture.assertRaisesRegex(RuntimeError, 'bounded handler error'):
                        await request('POST', '/reserved-error')
                    assert not admission._EXTERNAL_MUTATIONS
                    with patch.object(admission, 'infinidysk_namespace_migration_active', return_value=True):
                        assert await request('POST', '/reserved-write') == 409
                    assert not admission._EXTERNAL_MUTATIONS
            try:
                anyio.run(prove)
            finally:
                fixture.doCleanups()
            """,
            asgi=True,
        )

    def test_same_target_conflicts_immediately_and_releases_after_completion(self):
        self.run_proof(r"""
            import threading
            from unittest.mock import Mock, patch
            from api.routers import process as routes
            from tests.test_infinidysk_v2_admission import NativeMigrationAdmissionTests
            fixture = NativeMigrationAdmissionTests()
            fixture.setUp()
            first, second, release = (threading.Event() for _ in range(3))
            errors = []
            def callback():
                first.set()
                assert release.wait(2), 'fixture lifecycle timed out'
            def run(callback):
                try:
                    routes._run_migration_lifecycle_admitted('Native', 'restart', callback)
                except Exception as error:
                    errors.append(error)
            threads = []
            try:
                with patch.object(routes.CONFIG_MANAGER, 'find_key_for_process', return_value=('infinidysk', None)):
                    threads.append(threading.Thread(target=run, args=(callback,)))
                    threads[0].start()
                    assert first.wait(1)
                    threads.append(threading.Thread(target=run, args=(second.set,)))
                    threads[1].start()
                    threads[1].join(timeout=1)
                    assert not threads[1].is_alive(), 'duplicate queued behind the first action'
                    assert not second.is_set(), 'same-target lifecycle overlapped'
                    assert len(errors) == 1 and isinstance(errors[0], routes.HTTPException), errors
                    assert errors[0].status_code == 409
                    release.set()
                    for thread in threads:
                        thread.join(timeout=2)
                        assert not thread.is_alive()
                    routes._run_migration_lifecycle_admitted('Native', 'restart', second.set)
                    assert second.is_set() and len(errors) == 1, errors
                    failure = Mock(side_effect=RuntimeError('bounded lifecycle error'))
                    with fixture.assertRaisesRegex(RuntimeError, 'bounded lifecycle error'):
                        routes._run_migration_lifecycle_admitted('Native', 'restart', failure)
                    assert routes._run_migration_lifecycle_admitted('Native', 'restart', lambda: 'after failure') == 'after failure'
            finally:
                release.set()
                for thread in threads:
                    thread.join(timeout=2)
                    assert not thread.is_alive()
                fixture.doCleanups()
            """)
