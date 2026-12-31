"""SABnzbd exact-target runtime reuse, with an image/path-bound Python closure."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile

from utils.major_updates import accepted_release_for_startup, check_major_update
from utils.install_cache import InstallCache, install_cache_enabled, install_cache_root
from utils.python_runtime_cache import python_compatibility, prepare_python_payload
from utils.runtime_artifacts import (
    artifact_key,
    canonical_digest,
    normalize_candidate,
    payload_digest,
    qualified_artifact_key,
    runtime_install_state,
    validate_program_boundary,
)
from utils.runtime_install_state import RuntimeInstallState
from utils.transactional_install import DirectoryReleaseTransaction


def _identity(metadata):
    return {
        key: metadata.get(key, "")
        for key in ("source_kind", "version", "commit_sha", "branch", "release_tag")
    }


def _observation(root):
    if not root.exists():
        return None
    root = validate_program_boundary(root, service_key="sabnzbd")
    rows = []
    for directory, directories, files in os.walk(root, followlinks=False):
        for name in [*directories, *files]:
            path = Path(directory, name)
            info = path.lstat()
            if len(rows) >= 250000 or path.is_mount():
                raise ValueError("SABnzbd program boundary is unavailable.")
            rows.append(
                (
                    str(path.relative_to(root)),
                    info.st_mode,
                    info.st_uid,
                    info.st_gid,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                    os.readlink(path) if path.is_symlink() else "",
                )
            )
    info = root.stat()
    return (info.st_dev, info.st_ino, canonical_digest(rows))


def _probe(api, root):
    with tempfile.TemporaryDirectory(prefix="dumb-sab-probe-") as scratch:
        env = dict(os.environ, PYTHONPYCACHEPREFIX=str(Path(scratch) / "pycache"))
        python = str(root / ".venv/bin/python")
        api._run([python, "-OO", "SABnzbd.py", "--version"], root, env, timeout=60)
        api._run(
            [
                python,
                "-c",
                "import importlib.metadata;import sabnzbd.constants as c;assert importlib.metadata.version('sabctools')==c.SABCTOOLS_VERSION_REQUIRED",
            ],
            root,
            env,
            timeout=60,
        )


def install_cached_sabnzbd(
    config,
    *,
    before_activate=None,
    force=False,
    downloader=None,
    install_state=None,
    cache=None,
    compatibility=None,
):
    from utils import sabnzbd_installer as api

    selector = api.sabnzbd_install_selector(config)
    runtime = api._safe_runtime(config)
    api.validate_sabnzbd_dependencies()
    state = install_state or runtime_install_state()
    cache = cache or InstallCache(root=install_cache_root())
    compatibility = compatibility or python_compatibility(
        api.sys.executable, runtime, builder="sabnzbd-python-artifact-v1"
    )
    receipt = state.read("sabnzbd", runtime)
    if receipt and not api._valid_metadata(
        {
            **receipt["identity"],
            "install_selector": receipt["selector"],
            "python_version": f"{api.sys.version_info.major}.{api.sys.version_info.minor}",
        }
    ):
        raise api.SABnzbdInstallError(
            "Accepted SABnzbd source contradicts its selector."
        )
    observed = _observation(runtime)
    data = os.path.realpath(config.get("config_dir") or "/sabnzbd")

    def unchanged():
        if (
            api.sabnzbd_install_selector(config) != selector
            or api._safe_runtime(config) != runtime
            or os.path.realpath(config.get("config_dir") or "/sabnzbd") != data
            or _observation(runtime) != observed
        ):
            raise api.SABnzbdInstallError(
                "SABnzbd source, paths or program changed during preparation; existing changes were preserved."
            )

    if not force and api.sabnzbd_runtime_matches_selection(runtime, selector):
        metadata = api._metadata(runtime)
        identity = _identity(metadata)
        if (
            receipt
            and receipt["selector"] == selector
            and receipt["identity"] != identity
        ):
            raise api.SABnzbdInstallError(
                "Installed SABnzbd differs from its accepted source."
            )
        if not receipt or receipt["compatibility"] == compatibility:
            if receipt and receipt.get("artifact_manifest_sha256"):
                if (
                    payload_digest(cache, runtime, service_key="sabnzbd")
                    != receipt["artifact_manifest_sha256"]
                ):
                    raise api.SABnzbdInstallError("Accepted SABnzbd payload changed.")
                if receipt["selector"] != selector:
                    unchanged()
                    state.write(
                        "sabnzbd",
                        runtime,
                        selector=selector,
                        identity=identity,
                        compatibility=compatibility,
                        cache_key=receipt["cache_key"],
                        artifact_manifest_sha256=receipt["artifact_manifest_sha256"],
                        package_sha256=(
                            receipt.get("package_sha256")
                            if receipt["identity"] == identity
                            else None
                        ),
                    )
            else:
                # Historical venv links cannot grant cache execution authority.
                unchanged()
                state.write(
                    "sabnzbd",
                    runtime,
                    selector=selector,
                    identity=identity,
                    compatibility=compatibility,
                    package_sha256=(
                        receipt.get("package_sha256")
                        if receipt and receipt["identity"] == identity
                        else None
                    ),
                )
            unchanged()
            return {
                **metadata,
                "display_version": api._display_version(metadata),
                "runtime_dir": str(runtime),
                "runtime_cache_status": (
                    "reused"
                    if receipt and receipt.get("artifact_manifest_sha256")
                    else "reused_uncached"
                ),
            }
    client = downloader or api.Downloader()
    if accepted_release_for_startup(receipt, selector, force):
        target = dict(receipt["identity"])
    elif (
        not force
        and api.sabnzbd_runtime_owned(runtime)
        and api._metadata(runtime).get("install_selector") == selector
    ):
        target = _identity(api._metadata(runtime))
    else:
        target = api._resolve_target(client, selector)
        if target["source_kind"] == "release":
            check_major_update(
                (receipt or {}).get("identity", {}).get("version"), target["version"]
            )
    identity = _identity(target)
    RuntimeInstallState.validate_target("sabnzbd", selector, identity, compatibility)
    source_sha = (
        receipt.get("package_sha256")
        if receipt and receipt["identity"].get("commit_sha") == target["commit_sha"]
        else None
    )

    def seal(candidate):
        digest = payload_digest(cache, candidate, service_key="sabnzbd")
        key = None
        if install_cache_enabled():
            proposed = qualified_artifact_key(
                artifact_key("sabnzbd", selector, identity, compatibility), digest
            )
            try:
                cache.store_artifact("sabnzbd", proposed, candidate)
                if (
                    payload_digest(
                        cache,
                        cache.artifacts / "sabnzbd" / proposed / "files",
                        service_key="sabnzbd",
                    )
                    != digest
                ):
                    raise ValueError(
                        "Copied SABnzbd artifact differs from its candidate."
                    )
                key = proposed
            except (OSError, ValueError):
                key = None
        return key, digest

    if (
        not force
        and install_cache_enabled()
        and receipt
        and receipt["selector"] == selector
        and receipt["compatibility"] == compatibility
        and receipt.get("cache_key")
        and receipt.get("artifact_manifest_sha256")
    ):
        transaction = DirectoryReleaseTransaction(
            str(runtime), config.get("process_name") or "SABnzbd"
        )
        candidate = Path(transaction.prepare())
        try:
            candidate.chmod(0o700)
            transaction.mark_building()
            cache.ensure()
            copied, _reason = cache.restore_artifact(
                "sabnzbd", receipt["cache_key"], candidate
            )
            if copied:
                if (
                    payload_digest(cache, candidate, service_key="sabnzbd")
                    != receipt["artifact_manifest_sha256"]
                    or _identity(api._metadata(candidate)) != identity
                    or not api.sabnzbd_runtime_ready(candidate)
                ):
                    cache.quarantine_path(
                        cache.artifacts / "sabnzbd" / receipt["cache_key"],
                        "sabnzbd-receipt-mismatch",
                    )
                    raise api.SABnzbdInstallError(
                        "Cached SABnzbd differs from its accepted receipt."
                    )
                _probe(api, candidate)
                unchanged()
                if before_activate is not None:
                    before_activate()
                unchanged()
                candidate.chmod(0o755)
                transaction.activate()
                state.write(
                    "sabnzbd",
                    runtime,
                    selector=selector,
                    identity=identity,
                    compatibility=compatibility,
                    cache_key=receipt["cache_key"],
                    artifact_manifest_sha256=receipt["artifact_manifest_sha256"],
                    package_sha256=source_sha,
                )
                metadata = api._metadata(runtime)
                restored_result = {
                    **metadata,
                    "display_version": api._display_version(metadata),
                    "runtime_dir": str(runtime),
                    "runtime_cache_status": "restored",
                }
        except Exception:
            if transaction.activated:
                transaction.rollback()
            raise
        finally:
            if not transaction.activated:
                transaction.abandon()
        if transaction.activated:
            try:
                transaction.commit()
            except OSError as error:
                raise api.SABnzbdInstallError(
                    "SABnzbd restored runtime is active, but previous-runtime cleanup failed; preserve recovery files."
                ) from error
            return restored_result

    source = {}
    prepared = {}

    def qualify(candidate, _metadata):
        if not isinstance(source.get("sha256"), str) or len(source["sha256"]) != 64:
            raise api.SABnzbdInstallError(
                "SABnzbd source did not provide verified byte identity."
            )
        prepare_python_payload(candidate, runtime, venv_name=".venv")
        normalize_candidate(candidate, service_key="sabnzbd")
        _probe(api, candidate)
        prepared["key"], prepared["digest"] = seal(candidate)

    def activation():
        unchanged()
        if before_activate is not None:
            before_activate()
        unchanged()

    def accept(_metadata):
        state.write(
            "sabnzbd",
            runtime,
            selector=selector,
            identity=identity,
            compatibility=compatibility,
            cache_key=prepared["key"],
            artifact_manifest_sha256=prepared["digest"],
            package_sha256=source["sha256"],
        )

    result = api._install(
        config,
        activation,
        True,
        client,
        target_override=target,
        download_options={
            "expected_sha256": source_sha,
            "cache_read": bool(source_sha),
            "verified_content_sha256": lambda digest: source.update(sha256=digest),
        },
        qualify_candidate=qualify,
        after_activate=accept,
    )
    return {
        **result,
        "display_version": api._display_version(result),
        "runtime_cache_status": "built",
    }
