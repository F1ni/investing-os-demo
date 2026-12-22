"""A synthetic version 1 connector with no network transport."""

from investing_os.trading212 import Trading212ReadError, Trading212Snapshot

CONNECTOR_API_VERSION = 1


class Reader:
    def __init__(self, verify_account_id, check_binding, observed_account_id):
        self.verify_account_id = verify_account_id
        self.check_binding = check_binding
        self.observed_account_id = observed_account_id

    def read_snapshot(self, *, checkpoints):
        self.check_binding()
        identity = self.verify_account_id(self.observed_account_id)
        self.check_binding()
        return Trading212Snapshot(
            {"currency": "GBP", "totalValue": 25,
             "cash": {"availableToTrade": 25, "inPies": 0, "reservedForOrders": 0},
             "investments": {"currentValue": 0}}, (), (), (),
            ({"reference": "fixture-deposit", "type": "DEPOSIT", "dateTime": "2025-01-04T00:00:00Z",
              "currency": "GBP", "amount": 25},),
            broker_account_identity=identity,
        )


def create_reader(*, api_key, api_secret, expected_account_id, verify_account_id, check_binding):
    if api_key != "fixture+key" or api_secret not in {"fixture/secret=", "corrected-fixture-secret"}:
        raise Trading212ReadError("authorization_failed")
    return Reader(verify_account_id, check_binding, 123456789)