# Local broker connector

This repository includes the dashboard, broker runner, credential management, snapshot database and portfolio calculations. The Trading 212 connector is supplied separately by the owner. Check the applicable terms and obtain any required permission before implementing or using a connector. See [Trading 212 API documentation](https://docs.trading212.com/api) and [API Terms](https://www.trading212.com/legal-documentation/API-Terms_EN.pdf).

## Version 1 interface

Put your connector in `investing_os/local_broker_connector.py`. Git ignores this path. Keep the module private. The broker runner imports it to check its interface. Importing it must have no side effects, including network calls, file writes and credential access. Run `python -m investing_os.broker_cli connector-status` or restart the dashboard to check whether the module loads. A compatible interface does not verify keys or connectivity. The first owner-authorised refresh does that.

Export `CONNECTOR_API_VERSION = 1` and a callable with this signature:

```python
def create_reader(*, api_key, api_secret, expected_account_id, verify_account_id, check_binding):
    ...
```

The broker process supplies the two credentials from its owner-only, out-of-checkout store. The factory returns a reader with a synchronous `read_snapshot(*, checkpoints)` method. Keep the factory free of network calls. At the start of each snapshot, read the account summary and pass its actual numeric account ID to `verify_account_id` before fetching positions or history. Use the returned digest as `broker_account_identity`. Call `check_binding()` immediately before each outbound request so a concurrent disconnect or revoked run stops further reads. Never substitute the expected ID for the observed ID.

Return an `investing_os.trading212.Trading212Snapshot` containing the validated summary, positions, fills, dividends and cash transactions. Reuse the pure `summary`, `position`, `fill`, `dividend`, and `transaction` validators in that module. Use `Decimal` for fractional numbers. Omit unfilled orders from fills and reject conflicting duplicate observations. `checkpoints` contains saved watermarks by stream or `None` for full history. Include `history_start` for any known start boundary by stream. Leave unknown coverage unset. The existing pipeline validates reconciliation, updates snapshots and event revisions, and calculates portfolio metrics. For categorical errors use `Trading212ReadError` and the safe codes in `live_sync.py`. Keep credentials and broker payloads out of errors and logs.

Use only documented read-only GET operations against the official broker HTTPS origin. Validate and bound pagination, reject redirects, and bound timeouts, retries, and rate-limit waits. Preserve the identity and credential isolation in the runner. Verify with synthetic inputs and mock transport. Only the owner should enter their keys on the loopback Account settings page after the applicable permission is in place.