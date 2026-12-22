"""Read and update the external, broker-only credential store."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from .live_store import checked_account_id, lock_file
from .paths import credential_path
from .trading212 import Trading212ReadError


MAX_CONFIG_BYTES = 128 * 1024
CREDENTIAL_VALUE = r"[A-Za-z0-9._~+/=-]{1,2048}"
CREDENTIAL_LINE = re.compile(rf"(T212_[A-F0-9]{{32}}_API_(?:KEY|SECRET))=({CREDENTIAL_VALUE})")
READ_FLAGS = getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def read_config(path):
    with os.fdopen(os.open(path, os.O_RDONLY | READ_FLAGS), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise ValueError
        if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ValueError
        payload = stream.read(MAX_CONFIG_BYTES + 1)
    if len(payload) > MAX_CONFIG_BYTES:
        raise ValueError
    return payload.decode("utf-8-sig")


def config_lines(payload):
    """Return each original line and its validated assignment, if any."""
    seen = set()
    for line in payload.splitlines(keepends=True):
        assignment = line.strip()
        if not assignment or assignment.startswith("#"):
            yield line, None, None
            continue
        match = CREDENTIAL_LINE.fullmatch(assignment)
        if match is None:
            raise ValueError
        name, value = match.groups()
        if name in seen:
            raise ValueError
        seen.add(name)
        yield line, name, value


def credential_names(account_id):
    prefix = f"T212_{checked_account_id(account_id).upper()}_API_"
    return f"{prefix}KEY", f"{prefix}SECRET"


def checked_credential(value):
    if not isinstance(value, str) or value.startswith("REPLACE_") or not re.fullmatch(CREDENTIAL_VALUE, value):
        raise ValueError
    return value


def credential_pair(path, account_id):
    try:
        names = credential_names(account_id)
        values = {name: value for _, name, value in config_lines(read_config(credential_path(path))) if name in names}
        return tuple(checked_credential(values[name]) for name in names)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        raise Trading212ReadError("credential_config_unavailable") from None


@contextmanager
def config_lock(path):
    lock = path.with_name(".env.lock")
    if lock.is_symlink() or lock.is_junction():
        raise ValueError
    descriptor = os.open(lock, os.O_RDWR | os.O_CREAT | READ_FLAGS, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and info.st_uid != os.geteuid()):
            raise ValueError
        lock_file(descriptor)
        yield
    finally:
        os.close(descriptor)


def replace_config(path, payload):
    replacement = payload.encode("utf-8")
    if len(replacement) > MAX_CONFIG_BYTES:
        raise ValueError
    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".env-", delete=False) as output:
            staged = Path(output.name)
            output.write(replacement)
            output.flush()
            os.fsync(output.fileno())
        os.replace(staged, path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def update_credentials(path, account_id, pair=None):
    """Replace or remove one pair, preserving every other valid entry and comment."""
    try:
        path = credential_path(path)
        names = credential_names(account_id)
        if pair is not None:
            pair = tuple(checked_credential(value) for value in pair)
            if len(pair) != len(names):
                raise ValueError
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not path.parent.exists():
            return
        if os.name == "posix":
            parent = path.parent.stat()
            if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
                raise ValueError
        with config_lock(path):
            path = credential_path(path)
            try:
                original = read_config(path)
            except FileNotFoundError:
                if pair is None:
                    return
                original = ""
            retained = "".join(line for line, name, _ in config_lines(original) if name not in names)
            if pair is not None:
                newline = "\r\n" if "\r\n" in original else "\n"
                if retained and not retained.endswith(("\n", "\r")):
                    retained += newline
                retained += "".join(f"{name}={value}{newline}" for name, value in zip(names, pair, strict=True))
            if retained != original:
                replace_config(path, retained)
    except (OSError, TypeError, ValueError, RuntimeError):
        raise Trading212ReadError("credential_config_unavailable") from None
