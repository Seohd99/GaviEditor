"""Per-user locations for settings and runtime state."""

import os
from pathlib import Path

CONFIG_DIR_ENV = "GAVI_EDITOR_CONFIG_DIR"
APP_DIR_NAME = "GaviEditor"


def runtime_dir():
    """Return the directory for per-user runtime state such as the instance lock.

    Tests, benchmarks and smoke tests set ``GAVI_EDITOR_CONFIG_DIR``, which
    also isolates this state from the user's running editor.
    """
    override = os.environ.get(CONFIG_DIR_ENV)
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / APP_DIR_NAME
    return Path.home() / ".local" / "state" / APP_DIR_NAME
