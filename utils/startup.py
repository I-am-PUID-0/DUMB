import copy
import json
import os
import re
import shlex
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from utils.frontend_source import canonical_frontend_repository
from utils.resource_limits import preinstall_worker_count


def sync_frontend_source_from_image(config_manager, *, logger, enabled=None) -> bool:
    """Align the saved frontend selector with this image's validated source.

    This is deliberately opt-in: deployments that set
    DUMB_FRONTEND_SYNC_SOURCE=1 declare the built image's frontend commit to
    be authoritative. Only source selectors are changed; credentials, ports,
    runtime commands, and other user settings remain intact.
    """
    if enabled is None:
        enabled = os.environ.get("DUMB_FRONTEND_SYNC_SOURCE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if not enabled:
        return False

    dumb_config = config_manager.get("dumb", {}) or {}
    frontend = dumb_config.get("frontend", {}) if isinstance(dumb_config, dict) else {}
    if not isinstance(frontend, dict) or not frontend.get("enabled"):
        return False

    from utils.runtime_origins import RuntimeOriginError, read_runtime_origin

    try:
        origin = read_runtime_origin("dumb_frontend")
        identity = origin.get("identity") if isinstance(origin, dict) else None
        repository = identity.get("repository") if isinstance(identity, dict) else None
        source_kind = (
            identity.get("source_kind") if isinstance(identity, dict) else None
        )
        requested_ref = (
            identity.get("requested_ref") if isinstance(identity, dict) else None
        )
        commit_sha = (
            identity.get("source_commit") if isinstance(identity, dict) else None
        )
        if (
            not isinstance(repository, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
            or any(part in {".", ".."} for part in repository.split("/"))
            or source_kind not in {"release", "branch", "commit"}
            or not isinstance(requested_ref, str)
            or not requested_ref
            or len(requested_ref) > 256
            or any(not char.isprintable() or char.isspace() for char in requested_ref)
            or not isinstance(commit_sha, str)
            or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
        ):
            raise ValueError("Invalid image frontend identity")
    except (OSError, ValueError, TypeError, KeyError, RuntimeOriginError):
        logger.error(
            "DUMB Frontend source sync skipped because validated image source metadata is unavailable."
        )
        return False

    configured_dir = frontend.get("config_dir")
    runtime_dir = origin.get("runtime_dir") if isinstance(origin, dict) else None
    configured_runtime_matches = False
    if (
        isinstance(configured_dir, str)
        and configured_dir.strip()
        and isinstance(runtime_dir, str)
    ):
        try:
            configured_path = Path(configured_dir)
            configured_runtime_matches = (
                not configured_path.is_symlink()
                and str(configured_path.resolve()) == runtime_dir
            )
        except (OSError, RuntimeError, ValueError):
            configured_runtime_matches = False
    if not configured_runtime_matches:
        logger.info(
            "DUMB Frontend source sync skipped because the configured runtime is not the image-managed frontend directory."
        )
        return False

    owner, repo_name = canonical_frontend_repository(repository).split("/", 1)
    updated = copy.deepcopy(frontend)
    selectors = {
        "repo_owner": owner,
        "repo_name": repo_name,
        "commit_sha": commit_sha,
        "branch_enabled": False,
        "release_version_enabled": False,
    }
    if source_kind == "branch":
        selectors["branch"] = requested_ref
    if all(updated.get(key) == value for key, value in selectors.items()):
        return False

    updated.update(selectors)
    config_manager.set("dumb", "frontend", updated)
    config_manager.save_config()
    logger.info(
        "Synchronized DUMB Frontend source to %s@%s (commit %s).",
        repository,
        requested_ref,
        commit_sha[:12],
    )
    return True


def frontend_entrypoint_exists(frontend_config: dict) -> bool:
    config_dir = frontend_config.get("config_dir")
    if not isinstance(config_dir, str) or not config_dir.strip():
        return False

    command = frontend_config.get("command") or []
    if isinstance(command, str):
        try:
            command = shlex.split(command)
        except ValueError:
            return False
    if not isinstance(command, (list, tuple)) or not command:
        return False

    script_extensions = {".cjs", ".js", ".mjs"}
    for argument in command[1:]:
        if not isinstance(argument, str) or argument.startswith("-"):
            continue
        if os.path.splitext(argument)[1].lower() not in script_extensions:
            continue
        entrypoint = (
            argument if os.path.isabs(argument) else os.path.join(config_dir, argument)
        )
        return os.path.isfile(entrypoint)

    return os.path.isfile(os.path.join(config_dir, ".output/server/index.mjs"))


def frontend_start_readiness(frontend_config: dict) -> tuple[bool, str | None]:
    if not isinstance(frontend_config, dict) or not frontend_config.get("enabled"):
        return False, None
    if not frontend_entrypoint_exists(frontend_config):
        return False, "DUMB Frontend runtime artifacts are missing."

    from utils.image_runtime_overrides import (
        image_runtime_override_preinstall_required,
    )

    if image_runtime_override_preinstall_required("dumb_frontend", frontend_config):
        return False, "DUMB Frontend accepted runtime preparation is required."

    if str(frontend_config.get("commit_sha") or "").strip():
        if _verified_baked_frontend_commit_matches(frontend_config):
            return True, None
        return False, "DUMB Frontend commit installation is enabled."
    if frontend_config.get("branch_enabled"):
        return False, "DUMB Frontend branch installation is enabled."
    if not frontend_config.get("release_version_enabled"):
        return True, None

    requested_version = str(frontend_config.get("release_version") or "").strip()
    if not requested_version or requested_version.lower() in {
        "latest",
        "nightly",
        "prerelease",
    }:
        return False, "DUMB Frontend release resolution is required."

    package_path = os.path.join(frontend_config["config_dir"], "package.json")
    try:
        with open(package_path, encoding="utf-8") as package_file:
            installed_version = str(json.load(package_file).get("version") or "")
    except (OSError, json.JSONDecodeError, AttributeError):
        return False, "DUMB Frontend installed version could not be verified."

    if installed_version.lstrip("v") != requested_version.lstrip("v"):
        return (
            False,
            f"DUMB Frontend {requested_version} is requested but "
            f"{installed_version or 'an unknown version'} is installed.",
        )
    return True, None


def _verified_baked_frontend_commit_matches(frontend_config: dict) -> bool:
    """Allow early startup for the exact, hash-verified frontend baked in this image."""
    from utils.image_runtime_overrides import (
        baked_payload_matches,
        read_runtime_origin,
    )

    try:
        origin = read_runtime_origin("dumb_frontend")
        if not isinstance(origin, dict):
            return False
        identity = origin.get("identity")
        if not isinstance(identity, dict):
            return False

        configured_dir = frontend_config.get("config_dir")
        runtime_dir = origin.get("runtime_dir")
        if not isinstance(configured_dir, str) or not isinstance(runtime_dir, str):
            return False
        configured_path = Path(configured_dir)
        if (
            configured_path.is_symlink()
            or str(configured_path.resolve()) != runtime_dir
        ):
            return False

        owner = str(frontend_config.get("repo_owner") or "I-am-PUID-0")
        repository = str(frontend_config.get("repo_name") or "dmbdb")
        expected_repository = f"{owner}/{repository}"
        selected_commit = str(frontend_config.get("commit_sha") or "").strip().lower()
        if (
            not selected_commit
            or canonical_frontend_repository(identity.get("repository", "")).casefold()
            != canonical_frontend_repository(expected_repository).casefold()
            or identity.get("source_commit", "").lower() != selected_commit
        ):
            return False
        return baked_payload_matches("dumb_frontend", configured_path, origin)
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def start_control_plane_before_preinstall(
    *,
    api_enabled: bool,
    start_api: Callable[[], None],
    frontend_config: dict,
    start_frontend: Callable[[], bool],
    preinstall_services: Callable[[], None],
    frontend_deferred: Callable[[str], None] | None = None,
    frontend_starting_early: Callable[[], None] | None = None,
) -> None:
    if api_enabled:
        start_api()

    frontend_ready, reason = frontend_start_readiness(frontend_config)
    frontend_started_early = False
    if frontend_ready:
        if frontend_starting_early:
            frontend_starting_early()
        frontend_started_early = bool(start_frontend())
    elif reason and frontend_deferred:
        frontend_deferred(reason)

    preinstall_services()

    if not frontend_started_early:
        start_frontend()


def run_parallel_preinstall(
    targets: list[tuple[str, str]],
    install_target: Callable[[str, str], None],
    max_workers: int | None = None,
) -> dict[str, str]:
    if not targets:
        return {}

    failures = {}
    worker_count = (
        preinstall_worker_count(len(targets))
        if max_workers is None
        else min(max(1, int(max_workers)), len(targets))
    )
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(install_target, key, name): name for key, name in targets
        }
        for future in as_completed(futures):
            name = futures[future]
            try:
                future.result()
            except Exception as error:
                failures[name] = str(error)
    return failures


def run_grouped_preinstall(
    targets: list[tuple[str, str]],
    install_target: Callable[[str, str], None],
    max_workers: int | None = None,
) -> dict[str, str]:
    """Install instances of one service sequentially while parallelizing services."""
    if not targets:
        return {}

    grouped: dict[str, list[str]] = {}
    for key, name in targets:
        grouped.setdefault(key, []).append(name)

    failures: dict[str, str] = {}

    def install_group(key: str, names: list[str]) -> dict[str, str]:
        group_failures = {}
        for name in names:
            try:
                install_target(key, name)
            except Exception as error:
                group_failures[name] = str(error)
        return group_failures

    worker_count = (
        preinstall_worker_count(len(grouped))
        if max_workers is None
        else min(max(1, int(max_workers)), len(grouped))
    )
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(install_group, key, names): key
            for key, names in grouped.items()
        }
        for future in as_completed(futures):
            failures.update(future.result())
    return failures


def run_migration_aware_preinstall(
    targets: list[tuple[str, str]],
    install_target: Callable[[str, str], None],
    max_workers: int | None = None,
) -> tuple[dict[str, str], str | None]:
    """Skip runtime-changing preinstall during a safe legacy-topology recovery boot."""

    try:
        from utils.infinidysk_migration_admission import (
            infinidysk_major_recovery_pending,
            infinidysk_namespace_pre_mutation_interrupted,
        )

        if infinidysk_major_recovery_pending():
            return (
                {},
                "An interrupted InfiniDysk major migration needs recovery; "
                "service preinstall was skipped.",
            )
        recovery_boot = infinidysk_namespace_pre_mutation_interrupted()
    except Exception:
        return (
            {},
            "InfiniDysk namespace recovery state could not be inspected; "
            "service preinstall was skipped.",
        )
    if recovery_boot:
        return (
            {},
            "An interrupted pre-mutation InfiniDysk namespace job is restoring "
            "the already-installed legacy topology; service preinstall was skipped.",
        )
    return run_grouped_preinstall(targets, install_target, max_workers), None
