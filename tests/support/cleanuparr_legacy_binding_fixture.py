"""Frozen pre-bind-address fixture contract from f1ea5d15477bbe0742505095862e9ae0e6a81790.

The template and loopback launch rendering are frozen data/behavior, not a Git
history lookup. The legacy producer was qualified locally against that immutable
source; shallow CI needs neither an old checkout nor network access. All native
operations in its caller are synthetic and all written files are temporary.
"""

from __future__ import annotations

import ast
from copy import deepcopy
import os
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

LEGACY_TEMPLATE = {
    "enabled": False,
    "core_service": "",
    "process_name": "Cleanuparr",
    "repo_owner": "Cleanuparr",
    "repo_name": "Cleanuparr",
    "release_version_enabled": False,
    "release_version": "latest",
    "commit_sha": "",
    "branch_enabled": False,
    "branch": "main",
    "suppress_logging": False,
    "log_level": "INFO",
    "port": 11011,
    "auto_update": False,
    "auto_update_mode": "install",
    "auto_update_interval": 24,
    "auto_update_start_time": "04:00",
    "runtime_dir": "/opt/cleanuparr/default",
    "config_dir": "/cleanuparr/default",
    "config_file": "/cleanuparr/default/cleanuparr.json",
    "log_file": "/log/cleanuparr-default.log",
    "command": ["/opt/cleanuparr/default/Cleanuparr"],
    "env": {},
    "postgres_enabled": False,
    "postgres_database": "",
    "api_key": "",
    "auto_setup": True,
    "setup_safe_mode": True,
    "arr_instance_name": "",
    "arr_instances": None,
    "downloader_instances": None,
    "url_base": "/cleanuparr",
}


def legacy_launch_config(config):
    """The f1 native launch contract: no declared bind field, fixed loopback."""
    runtime = config["runtime_dir"]
    configured_state = config["config_dir"]
    state = os.path.realpath(configured_state)
    env = deepcopy(config.get("env") or {})
    env.update(
        {
            "DOTNET_RUNNING_IN_CONTAINER": "false",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_USE_POLLING_FILE_WATCHER": "true",
            "ASPNETCORE_ENVIRONMENT": "Production",
            "DOTNET_ENVIRONMENT": "Production",
            "HOME": state,
            "TMPDIR": state + "/tmp",
            "DOTNET_BUNDLE_EXTRACT_BASE_DIR": state + "/.net",
            "CLEANUPARR_CONFIG_PATH": state,
            "CLEANUPARR_LOGS_PATH": state + "/logs",
            "PORT": str(config["port"]),
            "BIND_ADDRESS": "127.0.0.1",
            "BASE_PATH": "/cleanuparr",
        }
    )
    return {
        "runtime_dir": runtime,
        "config_dir": configured_state,
        "config_file": configured_state + "/cleanuparr.json",
        "command": [runtime + "/Cleanuparr"],
        "env": env,
    }


def isolated_controller_class(project, defaults):
    """Load real ConfigManager methods without constructing its live singleton.

    This runs only in a disposable test subprocess. Removing the singleton
    assignment, not replacing merge/prune methods, keeps normalization genuine
    while avoiding reads/writes to the controller's persistent configuration.
    """
    path = project / "utils/config_loader.py"
    tree = ast.parse(path.read_text())
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "CONFIG_MANAGER"
                for target in node.targets
            )
        )
    ]
    module = ModuleType("utils.config_loader")
    module.__file__ = str(path)
    # Trusted checked-in source only, in a disposable process; no supplied code.
    exec(compile(tree, str(path), "exec"), module.__dict__)  # noqa: S102
    module.CONFIG_MANAGER = SimpleNamespace(
        config=deepcopy(defaults),
        get=lambda key, *args, **_kwargs: defaults.get(key, args[0] if args else None),
    )
    sys.modules[module.__name__] = module
    logger = ModuleType("utils.global_logger")
    logger.logger = Mock()
    logger.initialize_logger = lambda: None
    logger.websocket_manager = None
    sys.modules[logger.__name__] = logger
    return module.ConfigManager
