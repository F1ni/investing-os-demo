"""Discover an owner-installed connector and keep credentials in the broker runner."""

from importlib import import_module
from inspect import signature
from pathlib import Path
import sqlite3

from .broker_config import credential_pair
from .trading212 import Trading212ReadError, Trading212Snapshot, broker_identity_digest

CONNECTOR_API_VERSION = 1


def require_connector():
    """Load only the fixed, separately installed local module."""
    path = Path(__file__).with_name("local_broker_connector.py")
    if not path.is_file():
        raise Trading212ReadError("connector_missing")
    try:
        module = import_module(".local_broker_connector", __package__)
        version = module.CONNECTOR_API_VERSION
        factory = module.create_reader
        if type(version) is not int or version != CONNECTOR_API_VERSION:
            raise ValueError
        signature(factory).bind(api_key=None, api_secret=None, expected_account_id=None,
                                verify_account_id=None, check_binding=None)
    except Exception:
        raise Trading212ReadError("connector_incompatible") from None
    return factory


def authorized_reader(factory, account_id, *, credential_path, expected_account_id, verify_identity):
    """Give a local reader credentials only for a currently authorised refresh."""
    identity = broker_identity_digest(expected_account_id)

    def check_binding():
        try:
            verify_identity(account_id, identity)
        except (OSError, ValueError, sqlite3.Error):
            raise Trading212ReadError("broker_binding_rejected") from None

    check_binding()
    api_key, api_secret = credential_pair(credential_path, account_id)
    return _BoundReader(factory, api_key, api_secret, expected_account_id, identity, check_binding)


class _BoundReader:
    def __init__(self, factory, api_key, api_secret, expected_account_id, identity, check_binding):
        self._identity = identity
        self._verified = False
        self._check_binding = check_binding

        def verify_account_id(observed_account_id):
            self._verified = False
            if type(observed_account_id) is not int or observed_account_id != expected_account_id:
                raise Trading212ReadError("broker_account_mismatch")
            check_binding()
            self._verified = True
            return identity

        self._reader = factory(api_key=api_key, api_secret=api_secret, expected_account_id=expected_account_id,
                               verify_account_id=verify_account_id, check_binding=check_binding)
        if not callable(getattr(self._reader, "read_snapshot", None)):
            raise Trading212ReadError("invalid_schema")

    def read_snapshot(self, *, checkpoints):
        self._verified = False
        self._check_binding()
        snapshot = self._reader.read_snapshot(checkpoints=checkpoints)
        if not isinstance(snapshot, Trading212Snapshot):
            raise Trading212ReadError("invalid_schema")
        if not self._verified or snapshot.broker_account_identity != self._identity:
            raise Trading212ReadError("broker_account_mismatch")
        self._check_binding()
        return snapshot