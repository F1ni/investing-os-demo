"""Pure observation validation with invented Trading 212 records."""

from decimal import Decimal
from unittest import TestCase

from investing_os.trading212 import (
    Trading212ReadError, broker_identity_digest, fill, position, project, summary, transaction,
)


class ObservationContractTests(TestCase):
    def test_summary_projects_reconciled_fields_and_discards_broker_id(self):
        record = {
            "id": 123, "currency": "GBP", "totalValue": Decimal("20.10"),
            "cash": {"availableToTrade": Decimal("20.10"), "inPies": 0, "reservedForOrders": 0},
            "investments": {"currentValue": 0},
        }
        clean = project(summary, record)
        self.assertNotIn("id", clean)
        self.assertEqual(clean["totalValue"], Decimal("20.10"))
        self.assertIsNone(clean["investments"]["totalCost"])
        del record["cash"]
        with self.assertRaisesRegex(Trading212ReadError, "invalid_schema"):
            project(summary, record)

    def test_position_preserves_fractional_quantity_and_optional_quote_fields(self):
        record = {
            "instrument": {"ticker": "FIXTURE_UK_EQ", "isin": "FIXTURE", "currency": "GBp"},
            "quantity": Decimal("0.0235"), "walletImpact": {"currency": "GBP", "currentValue": 1},
        }
        clean = project(position, record)
        self.assertEqual(clean["quantity"], Decimal("0.0235"))
        self.assertEqual(clean["instrument"]["currency"], "GBp")
        self.assertIsNone(clean["currentPrice"])
        with self.assertRaisesRegex(Trading212ReadError, "invalid_schema"):
            project(position, {**record, "quantity": Decimal("NaN")})

    def test_unfilled_order_and_cash_activity_validation(self):
        order = {"id": 3, "side": "BUY", "instrument": {"ticker": "FIXTURE", "isin": "FIXTURE", "currency": "GBP"}}
        self.assertIsNone(project(fill, {"order": {**order, "status": "PENDING"}}))
        with self.assertRaisesRegex(Trading212ReadError, "invalid_schema"):
            project(fill, {"order": {**order, "status": "FILLED"}})
        row = {"type": "DEPOSIT", "reference": "fixture", "amount": 25, "currency": "GBP",
               "dateTime": "2025-01-01T00:00:00Z"}
        self.assertEqual(project(transaction, row)["amount"], Decimal(25))
        with self.assertRaisesRegex(Trading212ReadError, "invalid_schema"):
            project(transaction, {**row, "type": "unknown"})

    def test_broker_identity_requires_an_actual_positive_integer(self):
        self.assertEqual(len(broker_identity_digest(123)), 64)
        self.assertNotEqual(broker_identity_digest(123), broker_identity_digest(124))
        for account_id in ("123", True, 0):
            with self.assertRaises(ValueError):
                broker_identity_digest(account_id)