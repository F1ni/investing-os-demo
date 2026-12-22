# Investing OS

Track multiple portfolios from a dashboard on your computer. View balances, holdings, transactions, dividends, performance, risk and allocation. The app keeps local snapshots, supports saved research and offers optional public market data.

## Start the dashboard

1. Install [Python 3.12 or later](https://www.python.org/downloads/).
2. On GitHub, select **Code → Download ZIP** and extract the folder, or clone the repository.
3. On **Windows**, double-click **Start Tracker.cmd**. On **macOS or Linux**, run `python3 start.py` in the extracted folder.

The launcher installs packages into a virtual environment and opens [Account settings](http://127.0.0.1:8765/settings). Keep the launcher open while you use the app. If port 8765 is in use, add `--port 8766` to the launcher command. To have your local coding agent do the setup, give it the repository link and ask it to follow this README and open Account settings.

## Try the sample portfolio

Double-click **Start Demo.cmd** on Windows or run `python3 start.py --demo` on macOS or Linux. Demo data is fictional, uses a separate data store and requires no brokerage credentials.

## Connect your own account

This repository ships without an operational Trading 212 connector. The dashboard can manage portfolio names and display compatible saved snapshots. Live setup and broker refresh become available after a compatible connector is installed.

Open **Account settings → Broker integration** to copy the prompt for a coding agent running on your computer. The agent can independently implement a private, read-only connector where your intended use is permitted. See the [connector interface](docs/LOCAL_CONNECTOR.md) and the [Trading 212 API terms](https://www.trading212.com/legal-documentation/API-Terms_EN.pdf). Confirm which terms and permissions apply to your own use before developing or connecting.

Restart the dashboard, then enter the Account ID and your own read-only key and secret in **Account settings**. Credentials and snapshots remain in local storage outside the checkout. There is no hosted backend or telemetry. The optional market-data settings explain when public-symbol queries may be sent to your chosen provider.

See [LICENSE](LICENSE) and the [chart library notices](investing_os/static/vendor/README.md).