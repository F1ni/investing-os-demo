"""Configure broker credentials and guide the owner through terminal account management."""

from functools import partial
from getpass import GetPassWarning, getpass
import re
import sys
import warnings

from .broker_config import checked_credential, credential_pair, credential_path, update_credentials
from .live_store import AccountStoreError, checked_name
from .trading212 import Trading212ReadError, positive_id


OWNER_ERRORS = {
    "account_changed": "The portfolio changed during confirmation. Reopen the command to select it again.",
    "account_not_found": "The portfolio is no longer available. Reopen the command to select another.",
    "broker_account_already_configured": "This Trading 212 account is already linked to a different portfolio.",
    "broker_identity_changed": "Enter the original account number for this portfolio or choose a new portfolio.",
    "broker_identity_invalid": "This portfolio has no saved account number. Run setup to bind it first.",
    "credential_config_unavailable": "Check the selected external .env path, owner permissions and key format.",
    "invalid_display_name": "Enter a portfolio name of 1 to 80 printable characters.",
    "live_not_authorized": "Activate the portfolio with setup or reconnect before testing it.",
    "portfolio_already_active": "This portfolio is already active. Use the rotation command to replace its credentials.",
    "refresh_in_progress": "This portfolio is being refreshed. Try again when the refresh finishes.",
}


class OwnerInputError(ValueError):
    """A safe message about interactive input."""


def choose_account(accounts, *, allow_new=False):
    if not accounts and not allow_new:
        raise OwnerInputError("No portfolios are eligible for this command.")
    if allow_new:
        print("0. Add a new portfolio")
    for index, account in enumerate(accounts, 1):
        print(f"{index}. {account['display_name']}")
    choice = input("Choose a portfolio number: ").strip()
    if allow_new and choice == "0":
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,8}", choice) or int(choice) > len(accounts):
        raise OwnerInputError("Choose a portfolio number from the list.")
    return accounts[int(choice) - 1]


def private_input(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        return getpass(prompt)


def enter_broker_number():
    return checked_broker_number(private_input("Trading 212 account number (hidden): "))


def checked_broker_number(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,19}", value.strip()):
        raise OwnerInputError("Enter the numeric Trading 212 account number.")
    try:
        return positive_id(int(value))
    except ValueError:
        raise OwnerInputError("Enter the numeric Trading 212 account number.") from None


def enter_credentials():
    print("Enter an API key pair with only account, portfolio and history read permissions.")
    try:
        key = checked_credential(private_input("Read-only API key (hidden): "))
        secret = checked_credential(private_input("Read-only API secret (hidden): "))
    except ValueError:
        raise OwnerInputError("Use the exact API key and secret from Trading 212 without spaces or quotes.") from None
    return key, secret


def confirmed(word, explanation):
    print(explanation)
    return input(f"Type {word} to confirm: ") == word


def setup_portfolio(store, path, account):
    name = checked_name(input("New portfolio name: ")) if account is None else None
    number = enter_broker_number()
    pair = enter_credentials()
    if not confirmed("ACTIVATE", "Confirm applicable broker permission and owner consent for startup and manual "
                     "refresh, and that the credentials have exclusively read-only scopes."):
        return None
    return configure_portfolio(store, path, number, pair, name=name, account_id=account["id"] if account else None)


def configure_portfolio(store, path, number, pair, *, name=None, account_id=None, initial_setup=False):
    if account_id is None:
        account = store.add_account(name, broker_account_id=number,
                                    configure_credentials=lambda local_id: update_credentials(path, local_id, pair))
        return account["id"]
    with store.account_lock(account_id) as locked:
        if not locked:
            raise AccountStoreError("refresh_in_progress")
        store.activate_account(account_id, number, reconnect=True,
                               initial_setup=initial_setup,
                               configure_credentials=partial(update_credentials, path, account_id, pair))
    return account_id


def reconnect_portfolio(store, path, account_id):
    rotate = input("Keep saved credentials [Y/n]? ").strip().lower()
    if rotate not in {"", "y", "n"}:
        raise OwnerInputError("Choose Y to keep the saved pair or N to enter a new one.")
    if rotate == "n":
        configure = partial(update_credentials, path, account_id, enter_credentials())
    else:
        configure = partial(credential_pair, path, account_id)
    if not confirmed("RECONNECT", "Confirm applicable broker permission and owner consent for startup and manual "
                     "refresh with exclusively read-only credentials."):
        return False
    with store.account_lock(account_id) as locked:
        if not locked:
            raise AccountStoreError("refresh_in_progress")
        store.activate_account(account_id, None, reconnect=True, configure_credentials=configure)
    return True


def perform(command, store, path, refresh):
    accounts = store.list_accounts()
    if command == "setup":
        selected = choose_account([row for row in accounts if not row["live_enabled"]], allow_new=True)
        account_id = setup_portfolio(store, path, selected)
        if account_id is None:
            return {"status": "cancelled", "operation": command}
    else:
        if command in {"test", "rotate"}:
            accounts = [row for row in accounts if row["live_enabled"]]
        elif command == "reconnect":
            accounts = [row for row in accounts if not row["live_enabled"]]
        selected = choose_account(accounts)
        account_id = selected["id"]

    if command == "delete":
        expected_name = selected["display_name"]
        print(f"This permanently deletes {expected_name!r}, its saved values, transaction history and sync records,")
        print(f"plus its key pair in {str(path)!r}. Existing backups and credentials at Trading 212 are preserved.")
        print("If you previously used a different .env file, cancel and rerun with that file via --credentials.")
        if not confirmed(f"DELETE {expected_name}", "Verify the selected portfolio and credential store."):
            return {"status": "cancelled", "operation": command}
        store.delete_account(account_id, expected_name=expected_name,
                             remove_credentials=partial(update_credentials, path, account_id))
        return {"status": "ready", "operation": command, "network_used": False}

    if command == "rotate":
        pair = enter_credentials()
        if not confirmed("ROTATE", "Confirm replacing this portfolio's key pair with exclusively read-only credentials."):
            return {"status": "cancelled", "operation": command}
        with store.account_lock(account_id) as locked:
            if not locked:
                raise AccountStoreError("refresh_in_progress")
            store.live_broker_account(account_id)
            update_credentials(path, account_id, pair)
    if command == "reconnect" and not reconnect_portfolio(store, path, account_id):
        return {"status": "cancelled", "operation": command}

    result = refresh(path, account_id)
    if not result["counts"].get("updated"):
        detail = ("A refresh is already running. Check Account settings for its result."
                  if result["counts"].get("busy") else "The refresh did not publish a new snapshot. Check Account settings.")
        return {**result, "status": "error", "operation": command, "message": detail}
    return {**result, "operation": command}


def run_owner_command(command, store, path, refresh):
    if not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty()):
        return {"status": "error", "operation": command, "message": "Open an interactive local owner terminal."}
    try:
        path = credential_path(path)
    except (OSError, TypeError, RuntimeError, ValueError):
        return {"status": "error", "operation": command, "message": OWNER_ERRORS["credential_config_unavailable"]}
    try:
        return perform(command, store, path, refresh)
    except (EOFError, KeyboardInterrupt):
        return {"status": "cancelled", "operation": command}
    except GetPassWarning:
        message = "This terminal cannot hide credential entry. Use an interactive local terminal with echo control."
    except (AccountStoreError, Trading212ReadError) as error:
        message = OWNER_ERRORS.get(str(error), "The local portfolio operation could not be completed.")
    except OwnerInputError as error:
        message = str(error)
    return {"status": "error", "operation": command, "message": message}
