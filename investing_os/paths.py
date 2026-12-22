"""Select an out-of-checkout data location on Windows and Linux."""

import os
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent


def default_data_home():
    if os.name == "nt":
        configured = os.environ.get("LOCALAPPDATA")
        fallback = Path.home() / "AppData" / "Local"
    else:
        configured = os.environ.get("XDG_DATA_HOME")
        fallback = Path.home() / ".local" / "share"
    if configured and Path(configured).is_absolute():
        return Path(configured)
    return fallback


def external_path(path):
    resolved = path.expanduser().resolve()
    if resolved.is_relative_to(CHECKOUT):
        raise ValueError("Choose a location outside the source checkout.")
    return resolved


def database_path(data_dir=None):
    root = data_dir if data_dir is not None else default_data_home() / "investing-os-demo"
    return external_path(root / "portfolio.sqlite3")
