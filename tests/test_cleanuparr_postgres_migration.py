"""Guard regressions and explicitly opted-in native three-store qualification."""

import copy
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import requests

from utils import cleanuparr_postgres_migration as migration
from utils.cleanuparr_postgres import SQLITE_FILES


class CleanuparrMigrationGuards(unittest.TestCase):
    def test_real_version_compares_binary32_without_tolerance(self):
        core = migration._core()

        def digest(value, source=False, kind="real"):
            return core._digest_rows([(value,)], [kind], source_values=source)

        stored = 0.8999999761581421
        self.assertEqual(digest(stored, True), digest(0.9))
        self.assertNotEqual(digest(stored, True), digest(0.9000000357627869))
        self.assertNotEqual(
            digest(stored, True, "double precision"),
            digest(0.9, False, "double precision"),
        )
        for invalid in (float("nan"), float("inf"), 1e60, 16777217):
            with self.assertRaises(core.ArrPostgresMigrationError):
                digest(invalid, True)

    def test_text_arrays_compare_by_ordered_contents_only(self):
        def digest(value, source):
            if source:
                value = migration._native_source_value(value, "ARRAY")
            return migration._core()._digest_rows(
                [(value,)], ["ARRAY"], source_values=source
            )

        values = ["one", "two", "one", " a,b ", "β", 'a"b', ""]
        expected = digest(json.dumps(values), True)
        self.assertEqual(expected, digest(values, False))
        for other in (values[::-1], values[1:], values + ["extra"], [], None):
            self.assertNotEqual(expected, digest(other, False))
        self.assertEqual(digest("[]", True), digest([], False))
        self.assertEqual(digest(None, True), digest(None, False))
        self.assertNotEqual(digest(None, True), digest([], False))
        self.assertEqual(migration._native_source_value("[]", "text"), "[]")
        for invalid in ("null", "{}", "[1]", "[null]", "[[]]", "not JSON", 1):
            with self.assertRaises(migration._core().PostgresMigrationError):
                digest(invalid, True)

    def test_only_safe_validation_failure_reaches_dashboard(self):
        message = "Cleanuparr full table-content validation failed for data.queue_cleaner_configs; source snapshots remain unchanged."
        error = migration._core().PostgresMigrationError
        self.assertEqual(migration._public_failure(error(message)), message)
        for unsafe in (
            RuntimeError(message),
            error(message + " secret"),
            error(message.replace("queue_cleaner_configs", "secret/path")),
        ):
            self.assertNotIn("data.", migration._public_failure(unsafe))
            self.assertNotIn("secret", migration._public_failure(unsafe))

    def test_missing_or_late_native_cli_dispatch_is_refused_before_execution(self):
        source = self.root / "source/code/backend/Cleanuparr.Api"
        (source / "Commands").mkdir(parents=True)
        (source / "Commands/MigrateToPostgresCommand.cs").write_text(
            'public const string Name = "migrate-to-postgres";'
        )
        for program in (
            "var builder = WebApplication.CreateBuilder(args);",
            "var builder = WebApplication.CreateBuilder(args); if (MigrateToPostgresCommand.Matches(args)) MigrateToPostgresCommand.RunAsync(args);",
        ):
            (source / "Program.cs").write_text(program)
            with self.assertRaisesRegex(RuntimeError, "CLI contract"):
                migration._native_migration_contract(self.root)

    def test_native_dotnet_timestamp_precision_matches_npgsql_not_sql_cast_rounding(
        self,
    ):
        value = migration._native_source_value(
            "2026-01-01 12:00:00.1234567+00:00", "timestamp with time zone"
        )
        self.assertEqual(value.microsecond, 123456)
        self.assertEqual(value.isoformat(), "2026-01-01T12:00:00.123456+00:00")

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.instance = {"config_dir": str(self.root)}
        (self.root / "cleanuparr.json").write_text("{}")
        for name in SQLITE_FILES.values():
            connection = sqlite3.connect(self.root / name)
            connection.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, value TEXT)")
            connection.execute("INSERT INTO items VALUES (1, 'retained')")
            connection.commit()
            connection.close()

    def test_all_three_stores_are_in_the_source_binding(self):
        with patch.object(migration, "_core") as core:
            core.return_value._direct_file_identity.side_effect = lambda path: (
                path.stat().st_dev,
                path.stat().st_ino,
            )
            bound = migration._source_binding(self.instance)
        self.assertEqual(set(bound), {"main", "events", "users"})
        self.assertTrue(all(row["schema"] and row["ledger"] for row in bound.values()))

    def test_retained_row_or_sidecar_changes_refuse_rollback(self):
        proof = {"retained_sources": migration._snapshot_sources(self.instance)}
        (self.root / "events.db-wal").write_bytes(b"new writer")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            migration._verify_retained(proof, self.instance)

    def test_key_files_are_preserved_and_symbolic_links_refused(self):
        (self.root / "jwt-key.bin").write_bytes(b"synthetic-key")
        keys = self.root / "DataProtection-Keys"
        keys.mkdir()
        (keys / "key.xml").write_text("<key />")
        self.assertEqual(len(migration._native_files(self.instance)), 3)
        (keys / "linked.xml").symlink_to(keys / "key.xml")
        with self.assertRaisesRegex(RuntimeError, "bounded direct"):
            migration._native_files(self.instance)

    def test_native_provider_config_change_is_the_only_rollback_exception(self):
        proof = {"retained_sources": migration._snapshot_sources(self.instance)}
        (self.root / "cleanuparr.json").write_text('{"DATABASE_PROVIDER":"postgres"}')
        migration._verify_retained(proof, self.instance, native_config_changed=True)
        (self.root / "users.db").write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "changed"):
            migration._verify_retained(proof, self.instance, native_config_changed=True)


def _free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@unittest.skipUnless(
    os.environ.get("DUMB_TEST_CLEANUPARR_RUNTIME"),
    "Native Cleanuparr runtime explicitly required",
)
class CleanuparrNativePostgresQualification(unittest.TestCase):
    """Runs only with a selected immutable native runtime and private PG cluster."""

    def test_rehearsal_cutover_content_and_guarded_rollback(self):
        core = migration._core()
        runtime = Path(os.environ["DUMB_TEST_CLEANUPARR_RUNTIME"])
        with tempfile.TemporaryDirectory(
            prefix="dumb-cleanuparr-pg-test-"
        ) as temporary:
            root = Path(temporary)
            root.chmod(0o711)
            uid, gid = (
                (1000, 1000) if os.geteuid() == 0 else (os.geteuid(), os.getegid())
            )
            identity = (
                {"user": uid, "group": gid, "extra_groups": []}
                if os.geteuid() == 0
                else {}
            )
            pg = root / "pg"
            state = root / "state"
            socket_dir = root / "socket"
            for path in (pg, state, socket_dir):
                path.mkdir(mode=0o700)
                if os.geteuid() == 0:
                    os.chown(path, uid, gid)
            pg_bin = Path("/usr/lib/postgresql/16/bin")
            subprocess.run(
                [
                    str(pg_bin / "initdb"),
                    "-D",
                    str(pg),
                    "--no-locale",
                    "--encoding=UTF8",
                    "--auth=trust",
                    "--username=qualification",
                ],
                check=True,
                capture_output=True,
                **identity,
            )
            pg_port, app_port = _free_port(), _free_port()
            pg_process = subprocess.Popen(
                [
                    str(pg_bin / "postgres"),
                    "-D",
                    str(pg),
                    "-h",
                    "127.0.0.1",
                    "-p",
                    str(pg_port),
                    "-k",
                    str(socket_dir),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                **identity,
            )
            children = [pg_process]
            try:
                postgres = {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": pg_port,
                    "user": "qualification",
                    "password": "qualification",
                    "config_dir": str(pg),
                    "databases": [],
                }
                for _ in range(100):
                    try:
                        core._pg_connect(postgres, "postgres").close()
                        break
                    except Exception:
                        time.sleep(0.1)
                else:
                    self.fail("Private PostgreSQL did not become ready")
                instance = {
                    "enabled": True,
                    "process_name": "Cleanuparr Test",
                    "config_dir": str(state),
                    "runtime_dir": str(runtime),
                    "release_version_enabled": True,
                    "release_version": "v2.11.3",
                    "port": app_port,
                    "url_base": "/cleanuparr",
                    "postgres_enabled": False,
                    "postgres_database": "cleanuparr_test",
                    "env": {
                        "DOTNET_RUNNING_IN_CONTAINER": "false",
                        "CLEANUPARR_CONFIG_PATH": str(state),
                        "CLEANUPARR_LOGS_PATH": str(state / "logs"),
                        "BIND_ADDRESS": "127.0.0.1",
                        "PORT": str(app_port),
                        "BASE_PATH": "/cleanuparr",
                    },
                }
                configuration = {
                    "puid": uid,
                    "pgid": gid,
                    "postgres": postgres,
                    "cleanuparr": {"instances": {"Test": instance}},
                }

                class Configuration:
                    config = configuration
                    file_path = str(root / "dumb_config.json")

                    def get(self, key, default=None):
                        return self.config.get(key, default)

                    def get_instance(self, name, key):
                        return self.config[key]["instances"][name]

                    def find_key_for_process(self, name):
                        return "cleanuparr", "Test"

                    def save_config(self, *args):
                        Path(self.file_path).write_text(json.dumps(self.config))

                settings = Configuration()
                settings.save_config()
                # Carry forward the actual installer-produced accepted receipt;
                # never authorize a runtime merely from a service-writable marker.
                receipts = runtime.parent / "config" / "runtime-installations"
                shutil.copytree(receipts, root / "runtime-installations")

                class Processes:
                    process_names = {}

                    @staticmethod
                    def _prefixed_name(name):
                        return name

                    def start_process(self, name, env=None):
                        selected_env = {
                            "PATH": "/usr/bin:/bin",
                            "HOME": str(state),
                            "ASPNETCORE_ENVIRONMENT": "Production",
                            **instance["env"],
                            **(env or {}),
                        }
                        process = subprocess.Popen(
                            [str(runtime / "Cleanuparr")],
                            cwd=runtime,
                            env=selected_env,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                            **identity,
                        )
                        children.append(process)
                        self.process_names[name] = process
                        return True, None

                    def stop_process(self, name):
                        process = self.process_names.get(name)
                        if process and process.poll() is None:
                            os.killpg(process.pid, signal.SIGTERM)
                            process.wait(timeout=20)

                    @staticmethod
                    def _process_group_alive(group):
                        try:
                            os.killpg(group, 0)
                            return True
                        except ProcessLookupError:
                            return False

                processes = Processes()
                name = instance["process_name"]

                class Status:
                    def get_status(self, process_name):
                        process = processes.process_names.get(process_name)
                        return (
                            "running"
                            if process and process.poll() is None
                            else "stopped"
                        )

                status = Status()
                processes.start_process(name)
                url = f"http://127.0.0.1:{app_port}/cleanuparr"
                client = requests.Session()
                client.trust_env = False
                for _ in range(300):
                    try:
                        if (
                            client.get(url + "/health/ready", timeout=1).status_code
                            == 200
                        ):
                            break
                    except requests.RequestException:
                        pass
                    time.sleep(0.1)
                else:
                    self.fail("Native Cleanuparr did not become ready")
                from utils.cleanuparr_settings import authenticated_client

                authenticated_client(
                    "Test", instance, bootstrap=True, directory=root / "ownership"
                )
                # A real native account makes user/UUID/password preservation nonempty.
                self.assertTrue((state / "users.db").is_file())
                # Empty collections happen to have identical JSON and Python
                # representations. Exercise a populated native PostgreSQL text[].
                with sqlite3.connect(state / "cleanuparr.db") as db:
                    changed = db.execute(
                        "UPDATE queue_cleaner_configs SET failed_import_patterns = ?",
                        (json.dumps(["fixture one", "fixture two"]),),
                    )
                    self.assertEqual(changed.rowcount, 1)
                manager = core.ArrPostgresMigrationManager(root / "migration")
                import logging

                logger = logging.getLogger("cleanuparr-native-qualification")
                preflight = migration.build_cleanuparr_preflight(
                    settings, name, status, manager.root
                )
                self.assertTrue(preflight["ready"], preflight["checks"])

                def run(mode):
                    response = manager.create_job(
                        settings,
                        processes,
                        status,
                        logger,
                        name,
                        mode,
                        True,
                        "MIGRATE " + name,
                        True,
                        True,
                        True,
                    )
                    deadline = time.monotonic() + 180
                    while time.monotonic() < deadline:
                        job = manager.get_job(response["job_id"])
                        if job["status"] not in core.ACTIVE_JOB_STATUSES:
                            return job
                        time.sleep(0.1)
                    self.fail("Native migration job timed out")

                rehearsal = run("rehearsal")
                if rehearsal["status"] != "completed":
                    diagnostics = Path(rehearsal["backup_dir"])
                    detail = []
                    for filename in ("failure-location.json", "native-import.log"):
                        path = diagnostics / filename
                        if path.is_file():
                            detail.append(filename + ": " + path.read_text()[-5000:])
                    self.fail("Native rehearsal failed: " + "\n".join(detail))
                self.assertFalse(instance["postgres_enabled"])
                cutover = run("cutover")
                self.assertEqual(cutover["status"], "completed", cutover)
                self.assertTrue(instance["postgres_enabled"])
                authenticated_client("Test", instance, directory=root / "ownership")
                original = copy.deepcopy(cutover["binding"])
                self.assertTrue(cutover["result"]["validated"])
                with patch.object(
                    migration,
                    "_catalog",
                    return_value={"cluster": "changed", "databases": {}},
                ):
                    with self.assertRaisesRegex(
                        core.PostgresMigrationError, "target identity changed"
                    ):
                        manager.rollback_job(
                            cutover["job_id"],
                            "ROLLBACK " + name,
                            settings,
                            processes,
                            status,
                        )
                self.assertTrue(instance["postgres_enabled"])
                rollback = manager.rollback_job(
                    cutover["job_id"], "ROLLBACK " + name, settings, processes, status
                )
                self.assertEqual(rollback["status"], "rolled_back")
                self.assertFalse(instance["postgres_enabled"])
                authenticated_client("Test", instance, directory=root / "ownership")
                self.assertTrue(core._database_exists(postgres, "cleanuparr_test"))
                self.assertEqual(original, cutover["binding"])
                client.close()
            finally:
                for child in reversed(children):
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGTERM)
                        try:
                            child.wait(timeout=20)
                        except subprocess.TimeoutExpired:
                            os.killpg(child.pid, signal.SIGKILL)
                            child.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
