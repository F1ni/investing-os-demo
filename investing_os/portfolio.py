"""Read and value one committed synthetic portfolio snapshot."""

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from itertools import groupby

from .fixture import iso_date
from .store import latest_snapshot, read_database, reconcile

METHOD_VERSION = 1
ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
POSITION_EVENTS = {"buy", "sell", "split"}
PENCE_UNITS = {"GBp", "GBX"}


class InvalidPortfolioScope(ValueError):
    """The requested account or date cannot identify a portfolio view."""


@dataclass(frozen=True)
class Amount:
    value: Decimal | None
    reason: str | None = None

    def scaled(self, factor):
        if self.value is None:
            return self
        return Amount(self.value * factor)

    def divided(self, divisor):
        if self.value is None:
            return self
        return Amount(self.value / divisor)


def amount_sum(amounts):
    total = ZERO
    for amount in amounts:
        if amount.value is None:
            return amount
        total += amount.value
    return Amount(total)


def difference(left, right):
    return amount_sum((left, right.scaled(-ONE)))


def percentage(numerator, denominator):
    if numerator.value is None:
        return numerator
    if denominator.value is None:
        return denominator
    if denominator.value <= 0:
        return Amount(None, "nonpositive_denominator")
    return Amount(numerator.value / denominator.value * HUNDRED)


def decimal_text(value):
    if value is None:
        return None
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def metrics(**amounts):
    return {
        **{name: decimal_text(amount.value) for name, amount in amounts.items()},
        "unavailable": {name: amount.reason for name, amount in amounts.items() if amount.reason},
    }


def native_currency(quote_unit):
    return "GBP" if quote_unit in PENCE_UNITS else quote_unit


@dataclass
class FxInputs:
    as_of: str
    closing: dict
    dated: dict

    def event_rate(self, currency, date):
        if currency == "GBP":
            return ONE, "identity"
        rate = self.dated.get((date, currency))
        if rate is not None:
            return rate, "dated_fx_rate"
        if date == self.as_of and currency in self.closing:
            return self.closing[currency], "snapshot_fx_rate"
        return None, None

    def event_value(self, cash, cash_currency, target_currency, date):
        if cash_currency == target_currency or not cash:
            return Amount(cash)
        source, _ = self.event_rate(cash_currency, date)
        target, _ = self.event_rate(target_currency, date)
        if source is None or target is None:
            return Amount(None, "missing_transaction_date_fx")
        return Amount(cash * source / target)

    def mark_rate(self, currency):
        return ONE if currency == "GBP" else self.closing.get(currency)

    def mark_value(self, native, currency):
        if native.value is None or not native.value:
            return native
        rate = self.mark_rate(currency)
        if rate is None:
            return Amount(None, "missing_snapshot_fx")
        return native.scaled(rate)


@dataclass
class Position:
    quantity: Decimal = ZERO
    basis: Amount = Amount(ZERO)
    disposed: Amount = Amount(ZERO)
    proceeds: Amount = Amount(ZERO)

    def apply(self, kind, quantity, cash):
        if kind == "split":
            self.quantity *= quantity
            return
        ending = self.quantity + quantity
        if kind == "buy":
            if self.quantity < 0:
                self.basis = Amount(None, "unsupported_short_or_opening_position")
            else:
                self.basis = difference(self.basis, cash)
        else:
            if ending < 0:
                removed = Amount(None, "unsupported_short_or_opening_position")
            elif ending == 0:
                removed = self.basis
            else:
                removed = self.basis.scaled(-quantity).divided(self.quantity)
            self.basis = difference(self.basis, removed)
            self.record_sale(removed, cash)
        self.quantity = ending
        if ending == 0:
            self.basis = Amount(ZERO)

    def record_sale(self, basis, cash):
        self.disposed = amount_sum((self.disposed, basis))
        self.proceeds = amount_sum((self.proceeds, cash))

    def apply_ambiguous_day(self, events, cash_by_event):
        unknown = Amount(None, "ambiguous_same_day_event_order")
        # Version 1 only supports additive quantities and cannot contain a split.
        self.quantity += sum((Decimal(event["quantity"]) for event in events), ZERO)
        self.basis = unknown if self.quantity else Amount(ZERO)
        for event, cash in zip(events, cash_by_event):
            if event["kind"] == "sell":
                self.record_sale(unknown, cash)


@dataclass
class Accounting:
    positions: dict = field(default_factory=lambda: defaultdict(Position))
    sold: set = field(default_factory=set)

    def replay(self, events, instruments, fx):
        fees = defaultdict(Decimal)
        changes = defaultdict(list)
        for event in events:
            account = event["account_id"]
            linked_trade = event.get("related_trade_id")
            if event["kind"] == "fee" and linked_trade is not None:
                fees[account, linked_trade] += Decimal(event["cash"])
            if event["kind"] in POSITION_EVENTS:
                changes[account, event["instrument_id"]].append(event)
                if event["kind"] == "sell":
                    self.sold.add((account, event["instrument_id"]))

        for (account, instrument), ledger in changes.items():
            native = native_currency(instruments[instrument]["quote_currency"])
            for currency in ("native", "gbp"):
                target = native if currency == "native" else "GBP"
                position = self.positions[account, instrument, currency]
                for _, entries in groupby(ledger, key=lambda event: event["date"]):
                    daily = list(entries)
                    cash = [fx.event_value(
                        Decimal(event["cash"]) + fees[account, event["id"]],
                        event["cash_currency"], target, event["date"],
                    ) for event in daily]
                    kinds = {event["kind"] for event in daily}
                    sequences = {event.get("sequence") for event in daily}
                    if len(kinds) > 1 and (None in sequences or len(sequences) < len(daily)):
                        position.apply_ambiguous_day(daily, cash)
                        continue
                    for event, amount in zip(daily, cash):
                        position.apply(event["kind"], Decimal(event["quantity"]), amount)


def summarise_transactions(events, instruments, fx, *, combined):
    buckets = {key: [] for key in (
        "deposits", "withdrawals", "net_external", "transfers_in", "transfers_out",
        "net_transfers", "dividends", "standalone_fees", "trade_fees",
    )}
    transactions = []
    for event in events:
        kind = event["kind"]
        cash = Decimal(event["cash"])
        currency = event["cash_currency"]
        rate, source = fx.event_rate(currency, event["date"])
        gbp = fx.event_value(cash, currency, "GBP", event["date"])
        leg = currency, cash, gbp
        if kind in {"deposit", "withdrawal"}:
            buckets["deposits" if kind == "deposit" else "withdrawals"].append(leg)
            buckets["net_external"].append(leg)
        elif kind == "transfer":
            buckets["transfers_in" if cash > 0 else "transfers_out"].append(leg)
            buckets["net_transfers"].append(leg)
        elif kind == "dividend":
            buckets["dividends"].append(leg)
        elif kind == "fee":
            buckets["trade_fees" if event.get("related_trade_id") else "standalone_fees"].append(leg)
        quantity = decimal_text(Decimal(event["quantity"])) if event["quantity"] is not None else None
        instrument = instruments.get(event["instrument_id"])
        transactions.append({
            "id": event["id"], "account_id": event["account_id"], "date": event["date"],
            "sequence": event.get("sequence"), "kind": kind, "cash_currency": currency,
            "cash": decimal_text(cash), "gbp_per_unit": decimal_text(rate), "fx_source": source,
            "instrument_id": event["instrument_id"],
            "instrument_name": instrument["name"] if instrument is not None else None,
            "quantity": quantity if kind != "split" else None,
            "split_multiplier": quantity if kind == "split" else None,
            "transfer_id": event["transfer_id"], "related_trade_id": event.get("related_trade_id"),
            **metrics(cash_gbp=gbp),
        })
    flows = {}
    for key, legs in buckets.items():
        native = defaultdict(Decimal)
        for currency, cash, _ in legs:
            native[currency] += cash
        # Committed transfer pairs match currency, date and amount across their accounts.
        gbp = Amount(ZERO) if combined and key == "net_transfers" else amount_sum(leg[2] for leg in legs)
        flows[key] = {
            "native": {currency: decimal_text(cash) for currency, cash in sorted(native.items())},
            **metrics(gbp=gbp),
        }
    return transactions, flows


def cash_values(rows, fx):
    by_currency = defaultdict(Decimal)
    for row in rows:
        by_currency[row["currency"]] += Decimal(row["amount"])
    cash = []
    values = []
    for currency, balance in sorted(by_currency.items()):
        value = fx.mark_value(Amount(balance), currency)
        values.append(value)
        cash.append({
            "currency": currency, "amount": decimal_text(balance),
            "gbp_per_unit": decimal_text(fx.mark_rate(currency)), **metrics(value_gbp=value),
        })
    return cash, values


def open_positions(rows, instruments, prices, fx, accounting, cash_gbp):
    grouped = defaultdict(list)
    for row in rows:
        if Decimal(row["quantity"]):
            grouped[row["instrument_id"]].append(row)

    valuations = []
    for instrument, positions in sorted(grouped.items()):
        quote_unit = instruments[instrument]["quote_currency"]
        currency = native_currency(quote_unit)
        quantity = sum((Decimal(row["quantity"]) for row in positions), ZERO)
        quote = prices.get(instrument)
        if quote is None:
            native = Amount(None, "missing_snapshot_price")
        else:
            price_unit = HUNDRED if quote_unit in PENCE_UNITS else ONE
            native = Amount(quantity * quote / price_unit)
        value = fx.mark_value(native, currency)
        valuations.append((instrument, positions, currency, quantity, quote, native, value))
    holding_values = [entry[-1] for entry in valuations]
    total = amount_sum([cash_gbp, *holding_values])

    holdings = []
    unrealised = []
    for instrument, positions, currency, quantity, quote, native, value in valuations:
        quote_unit = instruments[instrument]["quote_currency"]
        row = {
            "instrument_id": instrument, "name": instruments[instrument]["name"],
            "quantity": decimal_text(quantity), "quote_currency": currency, "quote_unit": quote_unit,
            "quote": decimal_text(quote), "gbp_per_unit": decimal_text(fx.mark_rate(currency)),
        }
        amounts = {"value_native": native, "value_gbp": value, "weight_pct": percentage(value, total)}
        for unit, mark in (("native", native), ("gbp", value)):
            basis = amount_sum(
                accounting.positions[position["account_id"], instrument, unit].basis for position in positions
            )
            gain = difference(mark, basis)
            amounts.update({
                f"remaining_basis_{unit}": basis, f"average_cost_{unit}": basis.divided(quantity),
                f"unrealised_gain_{unit}": gain, f"unrealised_gain_pct_{unit}": percentage(gain, basis),
            })
            if unit == "gbp":
                unrealised.append(gain)
        holdings.append({**row, **metrics(**amounts)})
    return holdings, holding_values, unrealised


def realised_gains(instruments, accounting):
    accounts_by_instrument = defaultdict(list)
    for account, instrument in sorted(accounting.sold):
        accounts_by_instrument[instrument].append(account)
    realised = []
    gains = []
    for instrument, accounts in sorted(accounts_by_instrument.items()):
        details = instruments[instrument]
        amounts = {}
        for unit in ("native", "gbp"):
            positions = [accounting.positions[account, instrument, unit] for account in accounts]
            disposed = amount_sum(position.disposed for position in positions)
            proceeds = amount_sum(position.proceeds for position in positions)
            gain = difference(proceeds, disposed)
            amounts.update({
                f"disposed_basis_{unit}": disposed, f"net_proceeds_{unit}": proceeds,
                f"gain_{unit}": gain, f"gain_pct_{unit}": percentage(gain, disposed),
            })
            if unit == "gbp":
                gains.append(gain)
        realised.append({
            "instrument_id": instrument, "name": details["name"],
            "currency": native_currency(details["quote_currency"]), **metrics(**amounts),
        })
    return realised, gains


def snapshot_data(database, revision, account_id, as_of):
    scope = "revision = ?"
    parameters = (revision,)
    if account_id is not None:
        scope += " AND account_id = ?"
        parameters += (account_id,)
    events = [dict(row) for row in database.execute(f"SELECT * FROM event WHERE {scope}", parameters)]
    events.sort(key=lambda event: (event["date"], event["account_id"], event.get("sequence") or 0, event["id"]))
    cash = list(database.execute(f"SELECT * FROM cash_observation WHERE {scope}", parameters))
    positions = list(database.execute(f"SELECT * FROM position_observation WHERE {scope}", parameters))
    instruments = {row["id"]: row for row in database.execute(
        "SELECT * FROM instrument WHERE revision = ?", (revision,)
    )}
    prices = {instrument: Decimal(quote) for instrument, quote in database.execute(
        "SELECT instrument_id, quote FROM price WHERE revision = ?", (revision,)
    )}
    closing_fx = {currency: Decimal(rate) for currency, rate in database.execute(
        "SELECT currency, gbp_per_unit FROM fx_rate WHERE revision = ?", (revision,)
    )}
    dated_fx = {}
    if database.execute("SELECT 1 FROM sqlite_schema WHERE name = 'dated_fx_rate' AND type = 'table'").fetchone():
        dated_fx = {(date, currency): Decimal(rate) for date, currency, rate in database.execute(
            "SELECT date, currency, gbp_per_unit FROM dated_fx_rate WHERE revision = ?", (revision,)
        )}
    return events, cash, positions, instruments, prices, FxInputs(as_of, closing_fx, dated_fx)


def build_view(database, revision, account_id, as_of):
    events, cash_rows, positions, instruments, prices, fx = snapshot_data(database, revision, account_id, as_of)
    with localcontext(Context(prec=50, rounding=ROUND_HALF_EVEN)):
        accounting = Accounting()
        accounting.replay(events, instruments, fx)
        transactions, flows = summarise_transactions(events, instruments, fx, combined=account_id is None)
        cash, cash_values_gbp = cash_values(cash_rows, fx)
        cash_gbp = amount_sum(cash_values_gbp)
        holdings, holding_values_gbp, unrealised = open_positions(positions, instruments, prices, fx, accounting, cash_gbp)
        realised, realised_values = realised_gains(instruments, accounting)
        holdings_gbp = amount_sum(holding_values_gbp)
        valuation_values = cash_values_gbp + holding_values_gbp
        supported_values = [amount for amount in valuation_values if amount.value is not None]
        subtotal = amount_sum(supported_values)
        if valuation_values and not supported_values:
            subtotal = Amount(None, "no_valuation_inputs")
        total = amount_sum((cash_gbp, holdings_gbp))
        totals = metrics(
            cash_gbp=cash_gbp, holdings_gbp=holdings_gbp,
            total_value_gbp=total, cash_weight_pct=percentage(cash_gbp, total),
            valued_subtotal_gbp=subtotal,
            realised_gain_gbp=amount_sum(realised_values), unrealised_gain_gbp=amount_sum(unrealised),
        )
        return {
            "cash": cash, "holdings": holdings, "realised": realised, "transactions": transactions,
            "flows": flows, "totals": totals,
        }


def portfolio_summary(path, account_id=None, *, as_of=None):
    """Return the latest revision or the latest revision on an exact committed date."""
    if as_of is not None:
        try:
            iso_date(as_of)
        except ValueError as error:
            raise InvalidPortfolioScope(str(error)) from None
    metadata = {
        "status": "empty", "data_class": "synthetic", "schema_version": None,
        "method_version": METHOD_VERSION,
        "scope": {"type": "combined" if account_id is None else "account", "account_id": account_id, "accounts": []},
        "revision": None, "as_of": None, "requested_as_of": as_of, "available_as_of_dates": [],
        "available_accounts": [],
        "imported_at": None, "reconciled": None, "freshness": None,
        "unavailable": {"snapshot": "no_committed_snapshot"},
    }
    path = path.resolve()
    if not path.is_file() or not path.stat().st_size:
        return metadata
    with closing(read_database(path)) as database:
        database.execute("BEGIN")
        metadata["schema_version"] = database.execute("PRAGMA user_version").fetchone()[0]
        snapshot = latest_snapshot(database)
        if snapshot is None:
            return metadata
        latest = snapshot["as_of"]
        latest_revision = snapshot["revision"]
        metadata["available_as_of_dates"] = [
            row["as_of"] for row in database.execute("SELECT DISTINCT as_of FROM snapshot ORDER BY as_of")
        ]
        if as_of is not None and as_of != latest:
            snapshot = database.execute(
                "SELECT * FROM snapshot WHERE as_of = ? ORDER BY revision DESC LIMIT 1", (as_of,)
            ).fetchone()
        picker_revision = snapshot["revision"] if snapshot is not None else latest_revision
        metadata["available_accounts"] = [
            dict(row) for row in database.execute(
                "SELECT id, label FROM account WHERE revision = ? ORDER BY id", (picker_revision,)
            )
        ]
        if snapshot is None:
            return {**metadata, "status": "unavailable", "unavailable": {"snapshot": "no_committed_snapshot_for_date"}}
        reconciled = reconcile(database, snapshot)
        scoped = [row for row in reconciled["accounts"] if account_id is None or row["account"] == account_id]
        if account_id is not None and not scoped:
            raise InvalidPortfolioScope("Unknown synthetic account for the committed snapshot.")
        data_date = snapshot["as_of"]
        metadata.update({
            "revision": snapshot["revision"], "as_of": data_date, "imported_at": snapshot["imported_at"],
            "reconciled": bool(scoped) and all(row["reconciled"] for row in scoped),
            "freshness": {
                "source": "synthetic_snapshot", "cash_as_of": data_date, "positions_as_of": data_date,
                "price_as_of": data_date, "valuation_fx_as_of": data_date, "latest_committed_as_of": latest,
                "historical": data_date != latest,
            },
        })
        metadata["scope"]["accounts"] = [{"id": row["account"], "label": row["label"]} for row in scoped]
        if not metadata["reconciled"]:
            return {**metadata, "status": "unavailable", "unavailable": {"snapshot": "unreconciled_snapshot"}}
        return {
            **metadata, "status": "ready", "unavailable": {},
            **build_view(database, snapshot["revision"], account_id, data_date),
        }
