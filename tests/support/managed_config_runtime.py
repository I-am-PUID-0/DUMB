"""Private runtime for the managed-settings subprocess fixtures only."""

import atexit
import os
from pathlib import Path
import sys
import tempfile
import types

import utils

_ROOT = Path(__file__).resolve().parents[2]
_temporary = tempfile.TemporaryDirectory(prefix="managed-config-tests-")
atexit.register(_temporary.cleanup)
root = Path(_temporary.name)
auth = root / "users.json"
os.environ["DUMB_AUTH_CONFIG_PATH"] = str(auth)
os.environ["DUMB_PROJECT_ROOT"] = str(_ROOT)

# Do not import the normal module singleton: it may migrate the host's
# mounted settings before the test has a chance to override its paths.
source = _ROOT / "utils" / "config_loader.py"
definitions, marker, tail = source.read_text(encoding="utf-8").rpartition(
    "\nCONFIG_MANAGER = ConfigManager()"
)
if not marker or tail.strip():
    raise RuntimeError("Review the configuration singleton before running fixtures.")
config_loader = types.ModuleType("utils.config_loader")
config_loader.__file__ = str(source)
exec(  # noqa: S102 - fixed checked-in definitions
    compile(definitions, str(source), "exec"), config_loader.__dict__
)
config_loader.find_dotenv = lambda *_: ""
config_loader.load_dotenv = lambda *_: False
config_loader.ConfigManager._get_env_var = lambda *_: None
config_loader.CONFIG_MANAGER = config_loader.ConfigManager(
    str(root / "controller.json")
)
config_loader.CONFIG_MANAGER.config["dumb"]["log_dir"] = str(root / "log")
sys.modules["utils.config_loader"] = config_loader
utils.config_loader = config_loader
