"""Select an out-of-checkout data location on Windows and Linux."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

CHECKOUT = Path(__file__).resolve().parent.parent
CREDENTIAL_PREFERENCE = ".env.path"
MAX_CREDENTIAL_PATH_BYTES = 128 * 1024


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


def credential_path(path):
    path = Path(path).expanduser()
    if not path.is_absolute() or path.name != ".env" or path.drive.startswith("\\\\"):
        raise ValueError
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise ValueError
    return external_path(path)


def selected_credential_path(database, override=None):
    """Choose the explicit path, saved owner preference or runtime default."""
    if override is not None:
        return override
    preference = database.with_name(CREDENTIAL_PREFERENCE)
    try:
        if not preference.is_symlink() and preference.is_file():
            with preference.open("rb") as stream:
                payload = stream.read(MAX_CREDENTIAL_PATH_BYTES + 1)
            if len(payload) <= MAX_CREDENTIAL_PATH_BYTES:
                return credential_path(payload.decode("utf-8"))
    except (OSError, ValueError, RuntimeError):
        pass
    return database.with_name(".env")


def remember_credential_path(database, selected):
    """Persist only the path of an existing external credential file."""
    selected = credential_path(selected)
    if not selected.is_file():
        raise ValueError("Choose an existing external .env file.")
    payload = str(selected).encode("utf-8")
    if len(payload) > MAX_CREDENTIAL_PATH_BYTES:
        raise ValueError("The external .env path is too long.")
    preference = database.with_name(CREDENTIAL_PREFERENCE)
    preference.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staged = None
    try:
        with NamedTemporaryFile(dir=preference.parent, prefix=".env.path-", delete=False) as output:
            staged = Path(output.name)
            output.write(payload)
        os.replace(staged, preference)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def database_path(data_dir=None):
    root = data_dir if data_dir is not None else default_data_home() / "investing-os-demo"
    return external_path(root / "portfolio.sqlite3")


def private_database_path(data_dir=None):
    root = data_dir if data_dir is not None else default_data_home() / "investing-os-tracker" / "private"
    path = root.expanduser().absolute() / "accounts.sqlite3"
    external_path(path)
    return path
