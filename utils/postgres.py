from utils.global_logger import logger
from utils.config_loader import CONFIG_MANAGER
from utils.pgadmin_launch import (
    PGADMIN_VENV,
    pgadmin_command_template,
    pgadmin_launch_command,
)
import psycopg2, time, os, subprocess, json, glob, shlex, signal
from psycopg2 import sql
from time import sleep
import shutil, tempfile

config = CONFIG_MANAGER
user_id = config.get("puid")
group_id = config.get("pgid")


def initialize_postgres_databases(
    postgres_host, postgres_port, postgres_user, postgres_password, postgres_databases
):
    try:
        retries = 5
        while retries > 0:
            try:
                conn = psycopg2.connect(
                    dbname="postgres",
                    user=postgres_user,
                    password=postgres_password,
                    host=postgres_host,
                    port=postgres_port,
                )
                break
            except psycopg2.OperationalError as e:
                if "is not yet accepting connections" in str(e).lower():
                    logger.info(
                        "Database system is still recovering. Retrying initialization..."
                    )
                    time.sleep(5)
                    retries -= 1
                else:
                    raise e
        else:
            return False, "Database system did not recover within the retry period."

        conn.autocommit = True
        cur = conn.cursor()

        for db_config in postgres_databases:
            db_name = db_config["name"]

            if not db_config.get("enabled", True):
                logger.info(f"Skipping initialization for database '{db_name}'.")
                continue

            logger.info(f"Checking if database '{db_name}' exists...")
            cur.execute(
                sql.SQL("SELECT 1 FROM pg_database WHERE datname = %s"), [db_name]
            )
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} OWNER {}").format(
                        sql.Identifier(db_name), sql.Identifier(postgres_user)
                    )
                )
                logger.info(
                    f"Database '{db_name}' created successfully with owner '{postgres_user}'."
                )
            else:
                logger.info(f"Database '{db_name}' already exists.")

            logger.info(f"Enabling system_stats extension on '{db_name}' database...")
            cur.execute(
                sql.SQL("SELECT 1 FROM pg_extension WHERE extname = 'system_stats';")
            )
            if cur.fetchone() is None:
                cur.execute(sql.SQL("CREATE EXTENSION system_stats;"))
                logger.info("system_stats extension enabled successfully.")
            else:
                logger.info("system_stats extension is already enabled.")

            logger.info(
                f"Checking if pgAgent extension is enabled on '{db_name}' database..."
            )
            cur.execute(
                sql.SQL("SELECT 1 FROM pg_extension WHERE extname = 'pgagent';")
            )
            if cur.fetchone() is None:
                cur.execute(sql.SQL("CREATE EXTENSION pgagent;"))
                logger.info("pgAgent extension enabled successfully.")
            else:
                logger.info("pgAgent extension is already enabled.")

        cur.close()
        conn.close()
        return True, None
    except Exception as e:
        return False, f"Error initializing PostgreSQL databases: {e}"


def create_default_postgresql_conf(postgres_config_dir, postgres_config_file):
    try:
        with open(postgres_config_file, "w") as config_file:
            config_file.write("# PostgreSQL configuration file\n")
            config_file.write("listen_addresses = '*'\n")
            config_file.write("port = 5432\n")
            config_file.write("max_connections = 100\n")
            config_file.write("shared_buffers = 128MB\n")
        logger.info(
            f"Created default PostgreSQL configuration file at {postgres_config_file}."
        )
        return True, None
    except OSError as e:
        return False, f"Error creating PostgreSQL configuration file: {e}"


def ensure_run_directory():
    try:
        run_dir = "/run/postgresql"
        if not os.path.exists(run_dir):
            os.makedirs(run_dir)
            logger.debug(f"Created directory {run_dir}.")
        subprocess.run(["chown", "-R", f"{user_id}:{group_id}", run_dir], check=True)
        subprocess.run(["chmod", "775", run_dir], check=True)
        logger.debug(f"Set ownership and permissions for {run_dir}.")
        return True, None
    except Exception as e:
        return False, f"Error setting up /run/postgresql directory: {e}"


def remove_postgres_lock_files(postgres_host, postgres_port, postgres_user):
    try:
        result = subprocess.run(
            [
                "pg_isready",
                "-U",
                postgres_user,
                "-h",
                postgres_host,
                "-p",
                str(postgres_port),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            logger.info(
                "PostgreSQL is already accepting connections. Skipping lock cleanup."
            )
            return True, None
    except Exception as e:
        logger.debug(f"pg_isready check failed during lock cleanup: {e}")

    lock_filename = f".s.PGSQL.{postgres_port}.lock"
    socket_filename = f".s.PGSQL.{postgres_port}"
    paths_to_remove = {
        os.path.join("/run/postgresql", lock_filename),
        os.path.join("/var/run/postgresql", lock_filename),
        os.path.join("/run/postgresql", socket_filename),
        os.path.join("/var/run/postgresql", socket_filename),
    }
    for path in paths_to_remove:
        if not os.path.exists(path):
            logger.debug(f"No PostgreSQL socket/lock file at {path}.")
            continue
        try:
            os.remove(path)
            logger.warning(f"Removed stale PostgreSQL socket/lock file at {path}.")
        except OSError as e:
            logger.warning(f"Failed to remove PostgreSQL socket/lock file {path}: {e}")
    return True, None


def stop_existing_postgres_for_data_directory(postgres_config_dir, postgres_user):
    """Stop only a live PostgreSQL postmaster that owns this exact data directory."""
    pid_path = os.path.join(postgres_config_dir, "postmaster.pid")
    if not os.path.exists(pid_path):
        matches = []
        expected_dir = os.path.realpath(postgres_config_dir)
        for cmdline_path in glob.glob("/proc/[0-9]*/cmdline"):
            try:
                with open(cmdline_path, "rb") as handle:
                    arguments = [
                        value.decode("utf-8", errors="replace")
                        for value in handle.read().split(b"\0")
                        if value
                    ]
                if not arguments or "postgres" not in os.path.basename(arguments[0]):
                    continue
                data_directory = None
                for index, argument in enumerate(arguments):
                    if argument == "-D" and index + 1 < len(arguments):
                        data_directory = arguments[index + 1]
                        break
                    if argument.startswith("--pgdata="):
                        data_directory = argument.split("=", 1)[1]
                        break
                if not data_directory:
                    continue
                if os.path.realpath(data_directory) == expected_dir:
                    matches.append(int(cmdline_path.split("/")[2]))
            except (OSError, ValueError):
                continue

        if not matches:
            return True, None
        if len(matches) > 1:
            return (
                False,
                "Refusing orphan PostgreSQL cleanup: multiple parent processes "
                f"claim data directory {postgres_config_dir}: {matches}.",
            )

        orphan_pid = matches[0]
        logger.warning(
            "Found PostgreSQL PID %s using %s without postmaster.pid; requesting "
            "a fast shutdown before DUMB startup.",
            orphan_pid,
            postgres_config_dir,
        )
        try:
            os.kill(orphan_pid, signal.SIGINT)
        except ProcessLookupError:
            return True, None
        except PermissionError as exc:
            return False, f"Unable to stop orphan PostgreSQL PID {orphan_pid}: {exc}"

        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                os.kill(orphan_pid, 0)
            except ProcessLookupError:
                logger.info("Orphan PostgreSQL server stopped cleanly.")
                return True, None
            except PermissionError:
                pass
            time.sleep(0.25)
        return (
            False,
            f"Orphan PostgreSQL PID {orphan_pid} did not stop within 30 seconds.",
        )

    try:
        with open(pid_path, encoding="utf-8") as handle:
            lines = [line.strip() for line in handle.readlines()]
        postmaster_pid = int(lines[0])
        recorded_dir = lines[1] if len(lines) > 1 else ""
    except (OSError, ValueError, IndexError) as exc:
        return False, f"Unable to validate PostgreSQL postmaster.pid: {exc}"

    try:
        os.kill(postmaster_pid, 0)
        process_alive = True
    except ProcessLookupError:
        process_alive = False
    except PermissionError:
        process_alive = True

    expected_dir = os.path.realpath(postgres_config_dir)
    recorded_dir = os.path.realpath(recorded_dir) if recorded_dir else ""
    if not process_alive:
        logger.warning(
            "Removing stale PostgreSQL postmaster.pid for %s; PID %s is not running.",
            postgres_config_dir,
            postmaster_pid,
        )
        os.remove(pid_path)
        return True, None

    try:
        with open(f"/proc/{postmaster_pid}/comm", encoding="utf-8") as handle:
            process_name = handle.read().strip().lower()
    except OSError:
        process_name = ""

    if recorded_dir != expected_dir or "postgres" not in process_name:
        return (
            False,
            "Refusing to stop PID "
            f"{postmaster_pid}: postmaster.pid does not identify a PostgreSQL "
            f"server for {postgres_config_dir}.",
        )

    logger.warning(
        "Found an existing PostgreSQL server for %s (PID %s); stopping it "
        "cleanly before DUMB startup.",
        postgres_config_dir,
        postmaster_pid,
    )
    stop_command = (
        f"pg_ctl -D {shlex.quote(postgres_config_dir)} " "stop -m fast -w -t 30"
    )
    result = subprocess.run(
        ["su", "-", postgres_user, "-s", "/bin/bash", "-c", stop_command],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "pg_ctl stop failed").strip()
        return False, f"Failed to stop existing PostgreSQL server: {detail}"

    logger.info("Existing PostgreSQL server stopped cleanly.")
    return True, None


def initialize_postgres_config_dir_directory(
    process_handler,
    postgres_config_dir,
    postgres_user,
    postgres_password,
    initdb_args="",
):
    try:
        postmaster_opts = os.path.join(postgres_config_dir, "postmaster.opts")
        if os.path.exists(postmaster_opts):
            logger.debug(
                f"PostgreSQL data directory {postgres_config_dir} already exists and is not empty. Skipping initialization."
            )
            return True, None
        else:
            logger.info(
                f"Initializing PostgreSQL data directory at {postgres_config_dir}..."
            )
            try:
                configured_initdb_args = shlex.split(initdb_args or "")
            except (TypeError, ValueError) as e:
                return False, f"Invalid PostgreSQL initdb_args: {e}"

            initdb_command_parts = [
                "initdb",
                *configured_initdb_args,
                "-D",
                postgres_config_dir,
                "-U",
                postgres_user,
                "--encoding=UTF8",
                "--locale=C.UTF-8",
            ]
            initialize_command = (
                f"{shlex.join(initdb_command_parts)} "
                f"--pwfile=<(printf '%s\\n' {shlex.quote(postgres_password)})"
            )
            success, error = process_handler.start_process(
                "PostgreSQL_init",
                postgres_config_dir,
                ["su", "-", postgres_user, "-s", "/bin/bash", "-c", initialize_command],
            )
            if not success:
                return False, error or "PostgreSQL initdb failed to start."

            process_handler.wait("PostgreSQL_init")
            if process_handler.returncode != 0:
                detail = (
                    process_handler.stderr
                    or process_handler.stdout
                    or "initdb exited with a non-zero status"
                )
                return False, f"PostgreSQL initdb failed: {detail}"

            logger.info(
                "Initialized PostgreSQL data directory at %s with UTF-8 encoding.",
                postgres_config_dir,
            )
            return True, None
    except subprocess.CalledProcessError as e:
        return False, f"Error initializing PostgreSQL data directory: {e}"


def check_postgresql_started(
    postgres_host, postgres_port, postgres_user, postgres_databases, timeout=60
):
    enabled_databases = [
        db["name"] for db in postgres_databases if db.get("enabled", True)
    ]

    if not enabled_databases:
        logger.info("No databases are enabled for readiness checks.")
        return True, None

    logger.info("Checking if PostgreSQL server has started...")
    logger.debug(f"Postgres Port: {postgres_port}")
    start_time = time.time()

    while time.time() - start_time < timeout:
        all_ready = True
        for db in enabled_databases:
            result = subprocess.run(
                [
                    "pg_isready",
                    "-U",
                    postgres_user,
                    "-d",
                    db,
                    "-h",
                    postgres_host,
                    "-p",
                    str(postgres_port),
                ],
                capture_output=True,
                text=True,
            )
            if "recovery" in result.stderr.lower():
                logger.info(f"Database '{db}' is still in recovery mode. Retrying...")
                all_ready = False
            elif result.returncode != 0:
                logger.debug(
                    f"PostgreSQL database '{db}' not ready: {result.stdout.strip()} {result.stderr.strip()}"
                )
                all_ready = False
            else:
                logger.info(f"PostgreSQL database '{db}' is ready.")

        if all_ready:
            logger.info("All enabled PostgreSQL databases are ready.")
            return True, None

        time.sleep(2)

    return False, "PostgreSQL server failed to start within the timeout period."


def check_postgresql_ready(
    postgres_host,
    postgres_port,
    postgres_user,
    postgres_password,
    postgres_databases,
    timeout=60,
):
    enabled_databases = [
        db["name"] for db in postgres_databases if db.get("enabled", True)
    ]

    if not enabled_databases:
        logger.info("No databases are enabled for health checks.")
        return True, None

    logger.info("Checking if PostgreSQL databases are healthy and accessible...")
    start_time = time.time()

    while time.time() - start_time < timeout:
        all_healthy = True
        for db in enabled_databases:
            try:
                conn = psycopg2.connect(
                    dbname=db,
                    user=postgres_user,
                    password=postgres_password,
                    host=postgres_host,
                    port=postgres_port,
                )
                cur = conn.cursor()
                cur.execute("SELECT pg_is_in_recovery();")
                in_recovery = cur.fetchone()[0]
                if in_recovery:
                    logger.debug(
                        f"PostgreSQL database '{db}' is still in recovery mode. Waiting..."
                    )
                    all_healthy = False
                else:
                    logger.info(f"PostgreSQL database '{db}' is healthy and ready.")
                cur.close()
                conn.close()
            except psycopg2.OperationalError as e:
                logger.debug(f"Database '{db}' not ready yet: {e}")
                all_healthy = False
            except Exception as e:
                logger.error(f"Unexpected error while checking database '{db}': {e}")
                all_healthy = False

        if all_healthy:
            logger.info("All enabled PostgreSQL databases are healthy and ready.")
            return True, None

        time.sleep(2)

    return (
        False,
        "PostgreSQL databases did not become healthy within the timeout period.",
    )


def initialize_pgadmin_config_directory(pgadmin_config_dir):
    try:
        if not os.path.exists(pgadmin_config_dir):
            os.makedirs(pgadmin_config_dir, exist_ok=True)
            logger.info(f"Created pgAdmin data directory at {pgadmin_config_dir}.")
        else:
            logger.info(f"pgAdmin data directory exists at {pgadmin_config_dir}.")
        subprocess.run(
            ["chown", "-R", f"{user_id}:{group_id}", pgadmin_config_dir], check=True
        )
        subprocess.run(["chmod", "-R", "700", pgadmin_config_dir], check=True)
        logger.info(f"Changed ownership and set permissions of {pgadmin_config_dir}.")
        return True, None
    except OSError as e:
        return False, f"Error creating pgAdmin data directory: {e}"


def create_pgadmin_config(
    pgadmin_config_dir,
    pgadmin_db_uri,
    pgadmin_config_file,
    pgadmin_default_server,
    pgadmin_port,
):
    from utils.private_files import atomic_write_private_text

    pgadmin_install_dirs = glob.glob(
        "/pgadmin/venv/lib/python*/site-packages/pgadmin4/"
    )
    if len(pgadmin_install_dirs) != 1:
        return False, "A single pgAdmin installation directory was not found."
    symlink_path = os.path.join(pgadmin_install_dirs[0], "config_local.py")
    settings = {
        "SERVER_MODE": True,
        "DATA_DIR": str(pgadmin_config_dir),
        "DEFAULT_SERVER": str(pgadmin_default_server),
        "DEFAULT_SERVER_PORT": int(pgadmin_port),
        "LOG_FILE": os.path.join(pgadmin_config_dir, "pgadmin4.log"),
        "CONFIG_DATABASE_URI": str(pgadmin_db_uri),
        "SESSION_DB_PATH": os.path.join(pgadmin_config_dir, "sessions"),
        "STORAGE_DIR": os.path.join(pgadmin_config_dir, "storage"),
        "DEFAULT_BINARY_PATHS": {
            key: "/usr/bin"
            for key in ["pg", "ppas"]
            + [
                f"{family}-{version}"
                for family in ("pg", "ppas")
                for version in range(12, 18)
            ]
        },
    }
    rendered = "".join(f"{key} = {value!r}\n" for key, value in settings.items())
    try:
        # The URI contains a database password. Create the replacement inode
        # privately with the service owner before writing any credential bytes.
        atomic_write_private_text(
            pgadmin_config_file,
            rendered,
            owner=(int(user_id), int(group_id)),
        )
        if os.path.islink(symlink_path):
            if os.readlink(symlink_path) == pgadmin_config_file:
                return pgadmin_config_file
            os.unlink(symlink_path)
        elif os.path.exists(symlink_path):
            os.remove(symlink_path)
        os.symlink(pgadmin_config_file, symlink_path)
        logger.info("Prepared private pgAdmin runtime configuration.")
    except OSError:
        return (
            False,
            "The private pgAdmin configuration or runtime link could not be prepared.",
        )
    return pgadmin_config_file


def start_pgadmin(
    process_handler,
    pgadmin_config_dir,
    pgadmin_config_file,
    pgadmin_db_uri,
    pgadmin_email,
    pgadmin_password,
    pgadmin_process_name,
    pgadmin_port,
    pgadmin_default_server,
):
    logger.info("Starting pgAdmin process with PostgreSQL database...")
    pgadmin_venv = PGADMIN_VENV

    try:
        config_file = create_pgadmin_config(
            pgadmin_config_dir,
            pgadmin_db_uri,
            pgadmin_config_file,
            pgadmin_default_server,
            pgadmin_port,
        )
        if isinstance(config_file, tuple):
            return (
                False,
                config_file[1] or "pgAdmin configuration could not be prepared.",
            )
        if not config_file:
            return False, "pgAdmin configuration could not be prepared."
        os.environ["PGADMIN_SETUP_EMAIL"] = pgadmin_email
        os.environ["PGADMIN_SETUP_PASSWORD"] = pgadmin_password
        env = os.environ.copy()
        env["PATH"] = f"{pgadmin_venv}/bin:" + env["PATH"]
        env["VIRTUAL_ENV"] = pgadmin_venv

        # Keep the portable managed template in configuration. Resolve its
        # one installed web entrypoint into a separate argv copy for every
        # launch, including this initial setup, without requiring a shell.
        pgadmin_template = pgadmin_command_template(pgadmin_venv)
        pgadmin_command = pgadmin_launch_command(pgadmin_template, pgadmin_venv)
        config.set("pgadmin", "command", shlex.join(pgadmin_template))

        success, error = process_handler.start_process(
            pgadmin_process_name,
            pgadmin_config_dir,
            pgadmin_command,
            env=env,
        )
        if not success:
            return False, error or "pgAdmin exited during startup."

        logger.info("pgAdmin process started successfully using PostgreSQL database.")
        return True, None
    except Exception as e:
        return False, f"Error starting pgAdmin: {e}"


def postgres_role_exists(
    postgres_user, postgres_password, postgres_databases, postgres_host, postgres_port
):
    logger.info(f"Checking if role '{postgres_user}' exists...")
    try:
        conn = psycopg2.connect(
            dbname=postgres_databases,
            user=postgres_user,
            password=postgres_password,
            host=postgres_host,
            port=postgres_port,
        )
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s;", (postgres_user,))
        role_exists = cur.fetchone() is not None
        cur.close()
        conn.close()
        return role_exists, None
    except Exception as e:
        return False, f"Error checking if role '{postgres_user}' exists: {e}"


def list_database_sizes(postgres_host, postgres_port, postgres_user, postgres_password):
    logger.info("Listing PostgreSQL database sizes...")
    try:
        conn = psycopg2.connect(
            dbname="postgres",
            user=postgres_user,
            password=postgres_password,
            host=postgres_host,
            port=postgres_port,
        )
        cur = conn.cursor()
        cur.execute(
            "SELECT pg_database.datname, pg_size_pretty(pg_database_size(pg_database.datname)) AS size FROM pg_database;"
        )
        rows = cur.fetchall()
        for row in rows:
            logger.info(f"Database: {row[0]}, Size: {row[1]}")
        cur.close()
        conn.close()
        return True, None
    except Exception as e:
        return False, f"Error listing database sizes: {e}"


def start_pgagent(process_handler, postgres_user, postgres_host, postgres_port):
    try:
        pgagent_command = f'pgagent -f "host={postgres_host} port={postgres_port} dbname=postgres user={postgres_user}"'
        success, error = process_handler.start_process(
            "pgAgent",
            "/usr/bin/",
            ["/bin/bash", "-c", pgagent_command],
        )
        if not success:
            return False, error
        return True, None
    except Exception as e:
        return False, f"Error starting pgAgent daemon: {e}"


def add_pgadmin_server_to_db(pgadmin_db_uri, server_details, timeout=60, interval=5):
    """Compatibility wrapper for the supported pgAdmin server import CLI.

    The historical URI parameter is retained for callers. The installed
    pgAdmin runtime reads its own config_local.py; no internal tables or
    hard-coded user/group IDs are accessed.
    """
    del pgadmin_db_uri
    from utils.arrangement_pgadmin import ensure_server, PgAdminSetupError

    cfg = {
        **(config.get("pgadmin") or {}),
        "puid": config.get("puid"),
        "pgid": config.get("pgid"),
    }
    deadline = time.monotonic() + max(0, min(float(timeout), 60))
    delay = max(0.1, min(float(interval), 5))
    while True:
        try:
            ensure_server(cfg, server_details, apply=True)
            logger.info(
                "Registered the PostgreSQL connection through pgAdmin's supported import command."
            )
            return True, None
        except (PgAdminSetupError, OSError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                return False, (
                    "pgAdmin server import is not ready. Verify its installed runtime, "
                    "administrator account and configuration database, then retry. "
                    "Existing server definitions were preserved."
                )
            time.sleep(min(delay, max(0, deadline - time.monotonic())))


def update_postgresql_conf(config_file, postgres_config):
    try:
        with open(config_file, "r") as f:
            lines = f.readlines()

        updated_lines = []

        for line in lines:
            stripped_line = line.strip()
            updated = False

            for config_key, config_value in postgres_config.items():
                if stripped_line.startswith(
                    f"{config_key} "
                ) or stripped_line.startswith(f"#{config_key} "):
                    if config_value:
                        updated_lines.append(f"{config_key} = {config_value}\n")
                    else:
                        updated_lines.append(f"#{config_key} = \n")
                    updated = True
                    break

            if not updated:
                updated_lines.append(line)

        with open(config_file, "w") as f:
            f.writelines(updated_lines)

        logger.info(f"Updated PostgreSQL configuration file at {config_file}.")
        return True, None

    except Exception as e:
        return False, f"Error updating PostgreSQL configuration file: {e}"


def pgadmin_setup(process_handler):
    pgadmin_config = config.get("pgadmin")
    postgres_config = config.get("postgres")
    postgres_process_name = postgres_config.get("process_name")
    postgres_host = postgres_config.get("host")
    postgres_user = postgres_config.get("user")
    postgres_password = postgres_config.get("password")
    postgres_port = postgres_config.get("port")
    pgadmin_config_dir = pgadmin_config.get("config_dir")
    pgadmin_config_file = pgadmin_config.get("config_file")
    pgadmin_process_name = pgadmin_config.get("process_name")
    pgadmin_email = pgadmin_config.get("setup_email")
    pgadmin_password = pgadmin_config.get("setup_password")
    pgadmin_port = pgadmin_config.get("port")
    pgadmin_default_server = pgadmin_config.get("default_server")
    pgadmin_email = pgadmin_config.get("setup_email")
    pgadmin_password = pgadmin_config.get("setup_password")
    try:
        setup_email = pgadmin_config.get("setup_email", "").strip()
        setup_password = pgadmin_config.get("setup_password", "").strip()

        if not setup_email or not setup_password:
            logger.warning(
                "PGADMIN_SETUP_EMAIL or PGADMIN_SETUP_PASSWORD not set. Skipping pgAdmin setup."
            )
            return True, None

        if postgres_process_name not in process_handler.process_names:
            return (
                False,
                f"PostgreSQL process '{postgres_process_name}' is not running. Cannot proceed with pgAdmin setup.",
            )

        success, error = initialize_pgadmin_config_directory(pgadmin_config_dir)
        if not success:
            return False, error

        pgadmin_db_uri = f"postgresql://{postgres_user}:{postgres_password}@{postgres_host}:{postgres_port}/pgadmin"

        with process_handler.setup_tracker_lock:
            process_handler.setup_tracker.add(pgadmin_process_name)
        success, error = start_pgadmin(
            process_handler,
            pgadmin_config_dir,
            pgadmin_config_file,
            pgadmin_db_uri,
            pgadmin_email,
            pgadmin_password,
            pgadmin_process_name,
            pgadmin_port,
            pgadmin_default_server,
        )
        if not success:
            with process_handler.setup_tracker_lock:
                process_handler.setup_tracker.remove(pgadmin_process_name)
            return False, error

        server_details = {
            "name": postgres_user,
            "host": postgres_host,
            "port": postgres_port,
            "maintenance_db": "postgres",
            "username": postgres_user,
            "connection_parameters": {"connect_timeout": 10},
        }

        try:
            registered, _registration_error = add_pgadmin_server_to_db(
                pgadmin_db_uri, server_details
            )
        except Exception:
            # Optional import tooling must not turn a live web process into a
            # failed setup or expose its credential-bearing diagnostics.
            registered = False
        if not registered:
            # Registration is optional provisioning of the already-running web
            # service. An existing account can differ from setup_email; retain
            # its definitions and prepared runtime instead of reinstalling it
            # or blocking the remaining services during backup resume.
            logger.warning(
                "pgAdmin is running, but automatic PostgreSQL server registration "
                "is incomplete. Review the configured administrator account and "
                "existing server definitions; no account or definition was replaced."
            )

        success, error = start_pgagent(
            process_handler, postgres_user, postgres_host, postgres_port
        )
        if not success:
            return False, error

        logger.info("pgAdmin setup completed successfully.")
        with process_handler.setup_tracker_lock:
            process_handler.setup_tracker.add(pgadmin_process_name)
        return True, None

    except Exception as e:
        with process_handler.setup_tracker_lock:
            process_handler.setup_tracker.remove(pgadmin_process_name)
        return False, f"Unhandled exception during pgAdmin setup: {e}"


def migrate_legacy_role_dmb_to_dumb(
    postgres_host: str,
    postgres_port: int,
    postgres_password: str,
    process_handler,
    postgres_process_name: str,
    postgres_config_dir: str,
    postgres_command: str,
    initdb_args: str = "",
):
    try:
        role_exists, error = postgres_role_exists(
            "DUMB", postgres_password, "postgres", postgres_host, postgres_port
        )
        if role_exists:
            logger.info("Role 'DUMB' already exists. No migration required.")
            return True, None
        elif error:
            logger.info("Ignore the CRITICAL message; proceeding with migration.")

        try:
            conn = psycopg2.connect(
                dbname="postgres",
                user="DMB",
                password=postgres_password,
                host=postgres_host,
                port=postgres_port,
            )
            conn.close()
        except psycopg2.OperationalError:
            logger.info(
                "Role 'DMB' does not exist or cannot connect. No migration needed."
            )
            return True, None

        logger.info(
            "Connected as legacy role 'DMB'. Starting pg_dumpall migration to 'DUMB'..."
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            roles_path = os.path.join(tmpdir, "roles.sql")
            dbnames = []
            with psycopg2.connect(
                dbname="postgres",
                user="DMB",
                password=postgres_password,
                host=postgres_host,
                port=postgres_port,
            ) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT datname FROM pg_database WHERE datdba = (SELECT oid FROM pg_roles WHERE rolname = 'DMB') AND datistemplate = false;"
                    )
                    dbnames = [row[0] for row in cur.fetchall()]
                    dbnames = [db for db in dbnames if db != "postgres"]

            logger.info(f"Found {len(dbnames)} databases owned by 'DMB': {dbnames}")
            logger.info(
                "Checking database sizes before migration. This may take a moment..."
            )

            success, error = list_database_sizes(
                postgres_host, postgres_port, "DMB", postgres_password
            )
            if not success:
                logger.warning(error)

            db_paths = {}
            logger.info("Dumping roles using pg_dumpall...")
            dump_roles_cmd = [
                "pg_dumpall",
                f"-h{postgres_host}",
                f"-p{postgres_port}",
                "-U",
                "DMB",
                "--roles-only",
                "-f",
                roles_path,
            ]
            env = os.environ.copy()
            env["PGPASSWORD"] = postgres_password

            result = subprocess.run(
                dump_roles_cmd, env=env, capture_output=True, text=True
            )
            if result.returncode != 0:
                logger.error(f"pg_dumpall (roles-only) failed: {result.stderr}")
                return False, result.stderr

            for dbname in dbnames:
                db_path = os.path.join(tmpdir, f"{dbname}.sql")
                db_paths[dbname] = db_path
                logger.info(f"Dumping database '{dbname}'...")
                dump_db_cmd = [
                    "pg_dump",
                    "-C",
                    f"-h{postgres_host}",
                    f"-p{postgres_port}",
                    "-U",
                    "DMB",
                    "-d",
                    dbname,
                    "-f",
                    db_path,
                ]
                result = subprocess.run(
                    dump_db_cmd, env=env, capture_output=True, text=True
                )
                if result.returncode != 0:
                    logger.error(f"pg_dump for '{dbname}' failed: {result.stderr}")
                    return False, result.stderr

            logger.info(
                "PostgreSQL dump complete. Proceeding with cluster reinitialization..."
            )

            stop_result = process_handler.stop_process(postgres_process_name)
            if stop_result is False or (
                isinstance(stop_result, tuple)
                and bool(stop_result)
                and stop_result[0] is False
            ):
                detail = (
                    stop_result[1]
                    if isinstance(stop_result, tuple) and len(stop_result) > 1
                    else None
                )
                return (
                    False,
                    "PostgreSQL could not be stopped safely; cluster files were left untouched."
                    + (f" {detail}" if detail else ""),
                )
            process_handler.wait(postgres_process_name)

            backup_dir = f"{postgres_config_dir}_backup"
            os.makedirs(backup_dir, exist_ok=True)
            for item in os.listdir(postgres_config_dir):
                shutil.move(
                    os.path.join(postgres_config_dir, item),
                    os.path.join(backup_dir, item),
                )

            success, error = initialize_postgres_config_dir_directory(
                process_handler=process_handler,
                postgres_config_dir=postgres_config_dir,
                postgres_user="DUMB",
                postgres_password=postgres_password,
                initdb_args=initdb_args,
            )
            if not success:
                return (
                    False,
                    f"Failed to initialize new PostgreSQL config directory: {error}",
                )

            logger.info("New PostgreSQL config directory initialized.")

            process = process_handler.start_process(
                postgres_process_name, postgres_config_dir, postgres_command
            )
            if not process:
                return (
                    False,
                    "Failed to restart PostgreSQL process with new configuration.",
                )

            logger.info("Waiting for PostgreSQL to become ready...")
            success, error = check_postgresql_started(
                postgres_host,
                postgres_port,
                postgres_user="postgres",
                postgres_databases=[{"name": "postgres", "enabled": True}],
            )
            if not success:
                return False, f"PostgreSQL did not become ready: {error}"

            sleep(5)

            logger.info("Restoring roles using psql as 'DUMB'...")
            roles_restore_cmd = [
                "psql",
                f"-h{postgres_host}",
                f"-p{postgres_port}",
                "-U",
                "DUMB",
                "-d",
                "postgres",
                "-f",
                roles_path,
            ]
            result = subprocess.run(
                roles_restore_cmd, env=env, capture_output=True, text=True
            )
            if result.returncode != 0:
                logger.error(f"Roles restore failed: {result.stderr}")
                return False, result.stderr

            for dbname, path in db_paths.items():
                logger.info(f"Restoring database '{dbname}' using psql as 'DUMB'...")
                db_restore_cmd = [
                    "psql",
                    f"-h{postgres_host}",
                    f"-p{postgres_port}",
                    "-U",
                    "DUMB",
                    "-d",
                    "postgres",
                    "-f",
                    path,
                ]
                result = subprocess.run(
                    db_restore_cmd, env=env, capture_output=True, text=True
                )
                if result.returncode != 0:
                    logger.error(f"Restore of {dbname} failed: {result.stderr}")
                    return False, result.stderr

            for dbname in db_paths.keys():
                logger.info(
                    f"Reassigning objects in '{dbname}' from 'DMB' to 'DUMB'..."
                )
                conn = psycopg2.connect(
                    dbname=dbname,
                    user="DUMB",
                    password=postgres_password,
                    host=postgres_host,
                    port=postgres_port,
                )
                conn.autocommit = True
                cur = conn.cursor()
                cur.execute('REASSIGN OWNED BY "DMB" TO "DUMB";')
                cur.execute('DROP OWNED BY "DMB";')
                cur.close()
                conn.close()

            conn = psycopg2.connect(
                dbname="postgres",
                user="DUMB",
                password=postgres_password,
                host=postgres_host,
                port=postgres_port,
            )
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute('DROP ROLE IF EXISTS "DMB";')
            cur.close()
            conn.close()
            logger.info("Successfully dropped role 'DMB'.")

        for dbname in db_paths.keys():
            logger.info(f"Ensuring useful extensions exist in database '{dbname}'...")
            try:
                conn = psycopg2.connect(
                    dbname=dbname,
                    user="DUMB",
                    password=postgres_password,
                    host=postgres_host,
                    port=postgres_port,
                )
                conn.autocommit = True
                cur = conn.cursor()

                extensions = ["pgagent", "system_stats"]
                for ext in extensions:
                    cur.execute(f"CREATE EXTENSION IF NOT EXISTS {ext};")
                    logger.info(f"Extension '{ext}' ensured in '{dbname}'.")

                cur.close()
                conn.close()
            except Exception as e:
                logger.warning(f"Failed to create extensions in '{dbname}': {e}")

        logger.info("Migration from DMB to DUMB complete.")
        return True, None

    except Exception as e:
        logger.warning(f"Migration logic failed: {e}")
        return False, str(e)


def postgres_setup(process_handler=None):
    postgres_config = config.get("postgres")
    postgres_config_dir = postgres_config.get("config_dir")
    postgres_config_file = postgres_config.get("config_file")
    postgres_process_name = postgres_config.get("process_name")
    postgres_host = postgres_config.get("host")
    postgres_user = postgres_config.get("user")
    postgres_password = postgres_config.get("password")
    postgres_port = postgres_config.get("port")
    postgres_databases = postgres_config.get("databases")
    postgres_initdb_args = postgres_config.get("initdb_args", "")
    try:
        if postgres_config_dir:
            if not os.path.exists(postgres_config_dir):
                try:
                    os.makedirs(postgres_config_dir, exist_ok=True)
                    logger.info(
                        f"Created PostgreSQL data directory at {postgres_config_dir}."
                    )
                except OSError as e:
                    return False, f"Error creating PostgreSQL data directory: {e}"
            else:
                logger.info(
                    f"PostgreSQL data directory exists at {postgres_config_dir}."
                )

        try:
            subprocess.run(
                ["chown", "-R", f"{user_id}:{group_id}", postgres_config_dir],
                check=True,
            )
            subprocess.run(["chmod", "-R", "700", postgres_config_dir], check=True)
            logger.info(
                f"Changed ownership and set permissions of {postgres_config_dir}."
            )
        except subprocess.CalledProcessError as e:
            return False, f"Error setting permissions for {postgres_config_dir}: {e}"

        success, error = stop_existing_postgres_for_data_directory(
            postgres_config_dir, postgres_user
        )
        if not success:
            return False, error

        success, error = initialize_postgres_config_dir_directory(
            process_handler,
            postgres_config_dir,
            postgres_user,
            postgres_password,
            postgres_initdb_args,
        )
        if not success:
            return False, error

        success, error = ensure_run_directory()
        if not success:
            return False, error
        success, error = remove_postgres_lock_files(
            postgres_host, postgres_port, postgres_user
        )
        if not success:
            return False, error

        if not os.path.exists(postgres_config_file):
            logger.warning(
                "PostgreSQL configuration file not found. Creating default configuration."
            )
            success, error = create_default_postgresql_conf(
                postgres_config_dir, postgres_config_file
            )
            if not success:
                return False, error
        else:
            success, error = update_postgresql_conf(
                postgres_config_file, postgres_config
            )
            if not success:
                return False, error

        postgres_command_template = postgres_config.get("command")
        if isinstance(postgres_command_template, list):
            postgres_command_template = " ".join(postgres_command_template)

        postgres_command = postgres_command_template.format(
            postgres_config_dir=postgres_config_dir,
            postgres_config_file=postgres_config_file,
        )
        with process_handler.setup_tracker_lock:
            process_handler.setup_tracker.add(postgres_process_name)
        process = process_handler.start_process(
            postgres_process_name, postgres_config_dir, postgres_command
        )
        if not process:
            return False, "Failed to start PostgreSQL process."

        success, error = check_postgresql_started(
            postgres_host,
            postgres_port,
            postgres_user,
            postgres_databases=[{"name": "postgres", "enabled": True}],
        )
        if not success:
            return False, error

        sleep(10)

        success, error = migrate_legacy_role_dmb_to_dumb(
            postgres_host=postgres_host,
            postgres_port=postgres_port,
            postgres_password=postgres_password,
            process_handler=process_handler,
            postgres_process_name=postgres_process_name,
            postgres_config_dir=postgres_config_dir,
            postgres_command=postgres_command,
            initdb_args=postgres_initdb_args,
        )
        if not success:
            logger.warning(error)
            if str(error or "").startswith("PostgreSQL could not be stopped safely;"):
                return False, error

        success, error = initialize_postgres_databases(
            postgres_host,
            postgres_port,
            postgres_user,
            postgres_password,
            postgres_databases,
        )
        if not success:
            return False, error

        success, error = check_postgresql_ready(
            postgres_host,
            postgres_port,
            postgres_user,
            postgres_password,
            postgres_databases,
        )
        if not success:
            return False, error

        success, error = list_database_sizes(
            postgres_host, postgres_port, postgres_user, postgres_password
        )
        if not success:
            logger.warning(error)

        logger.info("PostgreSQL setup completed successfully.")
        return True, None

    except Exception as e:
        return False, f"Unhandled exception during PostgreSQL setup: {e}"
