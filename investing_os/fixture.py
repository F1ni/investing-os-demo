"""Validate the versioned synthetic input before touching the database."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from hashlib import sha256
from importlib.resources import files
import json
import re

AMOUNT = re.compile(r"-?(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
CURRENCY = re.compile(r"[A-Z]{3}")
BASE_EVENT_FIELDS = {"id", "account", "date", "kind", "currency", "cash"}
POSITIVE_CASH = {"deposit", "sell", "dividend"}
NEGATIVE_CASH = {"withdrawal", "buy", "fee"}
EXTRA_EVENT_FIELDS = {
    "buy": {"instrument", "quantity"},
    "sell": {"instrument", "quantity"},
    "dividend": {"instrument"},
    "transfer": {"transfer"},
}
POSITION_EVENTS = {"buy", "sell", "split"}


def object_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field.")
    return result


def fixture_digest(fixture):
    events = sorted(fixture["events"], key=lambda event: (event["account"], event["id"]))
    serialised = json.dumps({**fixture, "events": events}, sort_keys=True, separators=(",", ":"))
    return sha256(serialised.encode("utf-8")).hexdigest()


def object_fields(value, expected, name):
    if not isinstance(value, dict) or value.keys() != expected:
        raise ValueError(f"Invalid {name} fields.")


def names(value, name, *, nonempty=False):
    if not isinstance(value, dict) or (nonempty and not value):
        raise ValueError(f"Invalid {name} list.")
    for key in value:
        validate_match(key, IDENTIFIER, name)


def validate_match(value, pattern, name):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"Invalid {name}.")


def label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        raise ValueError("Invalid name or label.")


def iso_date(value):
    try:
        valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Dates must use YYYY-MM-DD.")
    return value


def amount(value):
    validate_match(value, AMOUNT, "decimal amount")
    return Decimal(value)


def validate_event(event, accounts, instruments, as_of, version):
    if not isinstance(event, dict) or not isinstance(event.get("kind"), str):
        raise ValueError("Invalid event.")
    kind = event["kind"]
    supported = POSITIVE_CASH | NEGATIVE_CASH | {"transfer"}
    if version == 2:
        supported.add("split")
    if kind not in supported:
        raise ValueError("Unknown event kind.")
    fields = BASE_EVENT_FIELDS | EXTRA_EVENT_FIELDS.get(kind, set())
    if kind == "split":
        fields |= {"instrument", "quantity"}
    if version == 2 and kind in POSITION_EVENTS and "sequence" in event:
        fields.add("sequence")
        if type(event["sequence"]) is not int or not 1 <= event["sequence"] <= 2_147_483_647:
            raise ValueError("Invalid event sequence.")
    if version == 2 and kind == "fee" and "related_trade_id" in event:
        fields.add("related_trade_id")
        validate_match(event["related_trade_id"], IDENTIFIER, "related trade identifier")
    object_fields(event, fields, "event")
    for key in ("id", "account"):
        validate_match(event[key], IDENTIFIER, "event or account identifier")
    if event["account"] not in accounts or iso_date(event["date"]) > as_of:
        raise ValueError("Event has an unknown account or is dated after the snapshot.")
    validate_match(event["currency"], CURRENCY, "event currency")
    if version == 2 and event["currency"] == "GBX":
        raise ValueError("Use GBP for cash amounts. GBX is a price unit.")
    cash = amount(event["cash"])
    if kind == "split":
        if cash or amount(event["quantity"]) <= 0 or amount(event["quantity"]) == 1:
            raise ValueError("A split needs a positive non-unit multiplier and zero cash.")
    elif not cash or (kind in POSITIVE_CASH and cash < 0) or (kind in NEGATIVE_CASH and cash > 0):
        raise ValueError("Invalid cash direction for event kind.")
    if "instrument" in event:
        validate_match(event["instrument"], IDENTIFIER, "instrument identifier")
        if event["instrument"] not in instruments:
            raise ValueError("Event references an unknown instrument.")
    if kind in {"buy", "sell"}:
        quantity = amount(event["quantity"])
        if not quantity or (quantity > 0) != (kind == "buy"):
            raise ValueError("Invalid quantity direction for a trade.")
    if kind == "transfer":
        validate_match(event["transfer"], IDENTIFIER, "transfer identifier")


def validate_events(events, accounts, instruments, as_of, version):
    if not isinstance(events, list) or len(events) > 10_000:
        raise ValueError("Expected at most 10,000 synthetic events.")
    indexed = {}
    transfers = defaultdict(list)
    sequences = defaultdict(list)
    for event in events:
        validate_event(event, accounts, instruments, as_of, version)
        key = (event["account"], event["id"])
        if key in indexed:
            raise ValueError("Duplicate event identity within an account.")
        indexed[key] = event
        if event["kind"] == "transfer":
            transfers[event["transfer"]].append(event)
        if version == 2 and event["kind"] in POSITION_EVENTS:
            group = (event["account"], event["instrument"], event["date"])
            sequences[group].append(event.get("sequence"))
    for sequence in sequences.values():
        if len(sequence) > 1 and (None in sequence or len(set(sequence)) != len(sequence)):
            raise ValueError("Same-day position events require distinct sequence numbers.")
    for event in events:
        if "related_trade_id" in event:
            trade = indexed.get((event["account"], event["related_trade_id"]))
            if (trade is None or trade["kind"] not in {"buy", "sell"}
                    or trade["date"] != event["date"] or trade["currency"] != event["currency"]):
                raise ValueError("Fee must reference a trade in the same account, date and currency.")
    for pair in transfers.values():
        if len(pair) != 2:
            raise ValueError("Each transfer needs two legs.")
        first, second = pair
        if (
            first["account"] == second["account"]
            or first["currency"] != second["currency"]
            or first["date"] != second["date"]
            or amount(first["cash"]) != -amount(second["cash"])
        ):
            raise ValueError("Transfer legs must match across accounts, currency, date and amount.")


def validate_observations(observations, accounts, instruments, version):
    object_fields(observations, accounts.keys(), "account observations")
    for observation in observations.values():
        object_fields(observation, {"cash", "positions"}, "observation")
        cash = observation["cash"]
        if not isinstance(cash, dict):
            raise ValueError("Invalid cash observations.")
        for currency, balance in cash.items():
            validate_match(currency, CURRENCY, "observed currency")
            if version == 2 and currency == "GBX":
                raise ValueError("Use GBP for cash amounts. GBX is a price unit.")
            amount(balance)
        positions = observation["positions"]
        names(positions, "observed instrument")
        if any(key not in instruments or amount(quantity) < 0 for key, quantity in positions.items()):
            raise ValueError("Invalid observed position.")


def validate_fixture(content):
    fixture = json.loads(content, object_pairs_hook=object_keys)
    version = fixture.get("schema_version") if isinstance(fixture, dict) else None
    if type(version) is not int or version not in {1, 2}:
        raise ValueError("Unsupported synthetic fixture schema.")
    fields = {"schema_version", "revision", "as_of", "accounts", "instruments", "events",
              "observations", "prices", "gbp_per_currency"}
    if version == 2 and "dated_fx" in fixture:
        fields.add("dated_fx")
    object_fields(fixture, fields, "fixture")
    revision = fixture["revision"]
    if type(revision) is not int or not 1 <= revision <= 2_147_483_647:
        raise ValueError("Invalid fixture revision.")
    as_of = iso_date(fixture["as_of"])
    accounts = fixture["accounts"]
    instruments = fixture["instruments"]
    names(accounts, "account", nonempty=True)
    names(instruments, "instrument", nonempty=True)
    for account_label in accounts.values():
        label(account_label)
    for instrument in instruments.values():
        object_fields(instrument, {"name", "currency"}, "instrument")
        label(instrument["name"])
        if version == 1 or instrument["currency"] != "GBp":
            validate_match(instrument["currency"], CURRENCY, "quote currency")

    validate_events(fixture["events"], accounts, instruments, as_of, version)
    validate_observations(fixture["observations"], accounts, instruments, version)
    prices = fixture["prices"]
    if (not isinstance(prices, dict) or not prices.keys() <= instruments.keys()
            or version == 1 and prices.keys() != instruments.keys()):
        raise ValueError("Invalid price observations.")
    if any(amount(price) <= 0 for price in prices.values()):
        raise ValueError("Quotes must be positive.")
    currencies = {"GBP"} | {instrument["currency"] for instrument in instruments.values()}
    currencies.update(event["currency"] for event in fixture["events"])
    for observation in fixture["observations"].values():
        currencies.update(observation["cash"])
    if version == 2:
        currencies = {"GBP" if currency in {"GBp", "GBX"} else currency for currency in currencies}
    fx = fixture["gbp_per_currency"]
    if (not isinstance(fx, dict) or not {"GBP"} <= fx.keys() <= currencies
            or version == 1 and fx.keys() != currencies):
        raise ValueError("Invalid FX observations.")
    if any(amount(rate) <= 0 for rate in fx.values()) or amount(fx["GBP"]) != 1:
        raise ValueError("FX quotes must be positive and GBP per GBP must be one.")
    dated_fx = fixture.get("dated_fx", {})
    if not isinstance(dated_fx, dict):
        raise ValueError("Invalid dated FX observations.")
    for day, rates in dated_fx.items():
        if (iso_date(day) > as_of or not isinstance(rates, dict)
                or not rates.keys() <= currencies - {"GBP"}
                or any(amount(rate) <= 0 for rate in rates.values())):
            raise ValueError("Invalid dated FX observations.")
    return fixture


def bundled_fixture():
    return validate_fixture(files(__package__).joinpath("demo.json").read_text(encoding="utf-8"))


def bundled_history():
    baseline = bundled_fixture()
    series = [baseline]
    events = baseline["events"]
    additions = json.loads(files(__package__).joinpath("demo-history.json").read_text(encoding="utf-8"))
    for revision, observation in enumerate(additions, start=2):
        events = [*events, *observation["events"]]
        candidate = {**baseline, **observation, "revision": revision, "schema_version": 2, "events": events}
        # Carry only independently seeded transaction-date observations forward.
        prior_fx = series[-1].get("dated_fx", {})
        exact_fx = dict(prior_fx)
        exact_fx[observation["as_of"]] = {
            currency: rate for currency, rate in observation["gbp_per_currency"].items() if currency != "GBP"
        }
        exact_fx.update(observation.get("dated_fx", {}))
        candidate["dated_fx"] = exact_fx
        series.append(validate_fixture(json.dumps(candidate)))
    return series


def bundled_benchmark():
    return json.loads(files(__package__).joinpath("demo-benchmark.json").read_text(encoding="utf-8"))
