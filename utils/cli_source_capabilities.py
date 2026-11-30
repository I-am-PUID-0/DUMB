"""Audited CLI/Clyde contracts and expected current official source topology.

Audited 2026-10-14: main.py starts cli_battery only on Windows in v0.6.07
bf227aae3fa3774ac7dfbc95d0e137bb0577c5d6 and main snapshot db84f5e99181f5dc46cc0e3b170a6dd238f1f14d.
Dev snapshot c971c60336e3f85aad8f0624591885c7c1da83ce uses in-process metadata
and has no cli_battery/main.py. Current official main/dev and release channels
also expect that package; installed files remain the runtime authority.
"""

AUDITED_COMMITS = {
    "bf227aae3fa3774ac7dfbc95d0e137bb0577c5d6": "standalone",
    "db84f5e99181f5dc46cc0e3b170a6dd238f1f14d": "standalone",
    "c971c60336e3f85aad8f0624591885c7c1da83ce": "embedded",
}
AUDITED_RELEASES = {
    "v0.6.07": "standalone",
    "v0.7.28": "standalone",
    "v0.7.29": "embedded",
    "v0.7.87": "embedded",
    "v0.8.8": "embedded",
    "v0.9.0": "embedded",
    "v0.9.3": "embedded",
    "v0.9.6": "embedded",
}
AUDITED_COMMITS.update(
    {
        "25047b7aa297daa4f635879165c7b60b05fa4251": "standalone",
        "86e9792763dcd035ca5a6030c20d4893c126ceec": "embedded",
        "00654776342f2c283b044caf761995d2eaab08c2": "embedded",
        "3ae1daa4810b37ed32bbddd61ae93f888bd43c5f": "embedded",
        "4d39957a748a801134e598d9a47b46e217b7c91c": "embedded",
        "1df9fbee45c3fec30f7c56ef9de08a62613b9587": "embedded",
        "67f0603d9202d82ee47cb7a8841adfde0b7bee12": "embedded",
        "4bc4a2cab23133c29a426d6f04cd0082a0883054": "embedded",
    }
)
_BUILTIN_RELEASES = {"v0.8.8", "v0.9.0", "v0.9.3", "v0.9.6"}
_BUILTIN_COMMITS = {
    "3ae1daa4810b37ed32bbddd61ae93f888bd43c5f",
    "4d39957a748a801134e598d9a47b46e217b7c91c",
    "1df9fbee45c3fec30f7c56ef9de08a62613b9587",
    "67f0603d9202d82ee47cb7a8841adfde0b7bee12",
    "4bc4a2cab23133c29a426d6f04cd0082a0883054",
}


def is_official_cli_source(config):
    """The renamed repository and its historical redirect are one upstream."""
    return str(config.get("repo_owner") or "godver3").lower() == "godver3" and str(
        config.get("repo_name") or "cli_debrid"
    ).lower() in {"cli_debrid", "clyde"}


def _moving_official_target(config):
    if not is_official_cli_source(config) or config.get("commit_sha"):
        return False
    if config.get("branch_enabled"):
        return str(config.get("branch") or "").lower() in {"main", "dev"}
    return not config.get("release_version_enabled") or str(
        config.get("release_version") or ""
    ).lower() in {"latest", "prerelease"}


def cli_source_supports_builtin(config, *, installed=False):
    """Expected current upstream support; actual files also gate native launch.

    A moving selector describes the expected package, never proof that an old
    installed source tree already contains the engine or its controller.
    """
    if not is_official_cli_source(config):
        return False
    expected = (
        str(config.get("commit_sha") or "").lower() in _BUILTIN_COMMITS
        or (
            not config.get("commit_sha")
            and not config.get("branch_enabled")
            and str(config.get("release_version") or "") in _BUILTIN_RELEASES
        )
        or _moving_official_target(config)
    )
    if not installed:
        return expected
    import ast
    from pathlib import Path

    root = Path(config.get("config_dir") or "/cli_debrid")
    if not all(
        (root / relative).is_file() and not (root / relative).is_symlink()
        for relative in (
            "main.py",
            "utilities/builtin_engine.py",
            "engine/go.mod",
            "engine/cmd/clid-engine/main.go",
        )
    ):
        return False
    from utils.cli_debrid_runtime import cli_battery_topology

    if cli_battery_topology(config) != "embedded":
        return False
    try:
        path = root / "utilities/builtin_engine.py"
        if path.stat().st_size > 2 * 1024 * 1024:
            return False
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError):
        return False
    functions = {
        node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
    }
    for name, supplied in {
        "startup": 0,
        "control": 1,
        "state": 0,
        "config_path": 0,
        "cache_dir": 1,
        "mount_path": 1,
    }.items():
        function = functions.get(name)
        if function is None:
            return False
        if any(default is None for default in function.args.kw_defaults):
            return False
        count = len(function.args.posonlyargs) + len(function.args.args)
        if not count - len(function.args.defaults) <= supplied <= count:
            return False
    return True


def cli_source_capability(config):
    if not is_official_cli_source(config):
        return {
            "battery_mode": None,
            "evidence": "the selected custom source has no audited Battery contract",
            "phalanx_required": False,
            "builtin_mount": False,
        }
    sha = str(config.get("commit_sha") or "").strip().lower()
    if sha:
        mode = AUDITED_COMMITS.get(sha)
        evidence = (
            f"audited commit {sha}"
            if mode
            else "the selected commit has no audited Battery contract"
        )
    elif _moving_official_target(config):
        mode, evidence = (
            "embedded",
            "current official Clyde targets expect in-process Battery; installed source is verified before launch",
        )
    elif config.get("branch_enabled"):
        mode, evidence = None, "the selected branch has no audited Battery contract"
    elif config.get("release_version_enabled"):
        tag = str(config.get("release_version") or "")
        mode = AUDITED_RELEASES.get(tag)
        evidence = (
            f"audited release {tag}"
            if mode
            else "the selected release has no audited Battery contract"
        )
    else:
        mode, evidence = (
            None,
            "the moving default target has no immutable Battery contract",
        )
    return {
        "battery_mode": mode,
        "evidence": evidence,
        "phalanx_required": False,
        "builtin_mount": cli_source_supports_builtin(config),
    }


def effective_battery_mode(config, *, installed=True):
    # An obsolete explicit standalone choice must not resurrect a removed
    # companion after a verified installed source upgrade. Keep the saved value
    # so a deliberate return to its legacy source retains its original intent.
    if installed:
        from utils.cli_debrid_runtime import (
            cli_battery_topology,
            cli_default_launch_is_managed,
        )

        topology = cli_battery_topology(config)
        if cli_default_launch_is_managed(config) and topology != "unknown":
            return topology
    selected = cli_source_capability(config)["battery_mode"]
    if not installed and selected is not None:
        return selected
    explicit = config.get("battery_mode", "auto")
    return selected if explicit == "auto" else explicit


def cli_mount_backend(config):
    """Compatibility entry point for planning and installed-runtime consumers."""
    from utils.cli_debrid_runtime import cli_mount_backend as installed_mount_backend

    return installed_mount_backend(config)
