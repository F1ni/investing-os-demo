# Investing OS

Track multiple portfolios from a dashboard on your computer. View balances, holdings, transactions, dividends, performance, risk and allocation. The app keeps local snapshots, supports saved research and offers optional public market data.

## Set up with a coding agent

Give your local coding agent this GitHub link and ask it to set up Investing OS. For example:

> Clone https://github.com/F1ni/investing-os-demo and follow the README to set up and launch Investing OS on my computer.

The agent clones the repository, runs the launcher, and opens Account settings. Once the dashboard is running, it asks whether you want to add Trading 212 integration. If you opt in and confirm that your intended use is permitted and any required consent is in place, the agent builds a private, read-only connector locally, tests it with synthetic data, then restarts the dashboard and confirms that the connection form is available. Enter your Account ID and read-only credentials yourself in Account settings.

## Start the dashboard manually

1. Install [Python 3.12 or later](https://www.python.org/downloads/).
2. On GitHub, select **Code → Download ZIP** and extract the folder, or clone the repository.
3. On **Windows**, double-click **Start Tracker.cmd**. On **macOS or Linux**, run `python3 start.py` in the extracted folder.

The launcher installs packages into a virtual environment and opens [Account settings](http://127.0.0.1:8765/settings). Keep the launcher open while you use the app. If port 8765 is in use, add `--port 8766` to the launcher command.

## Try the sample portfolio

Double-click **Start Demo.cmd** on Windows or run `python3 start.py --demo` on macOS or Linux. Demo data is fictional, uses a separate data store and requires no brokerage credentials.

## Connect your own account

This repository ships without an operational Trading 212 connector. The dashboard can manage portfolio names and display compatible saved snapshots. Live setup and broker refresh become available after a compatible connector is installed.

If you started the dashboard manually, you can open **Account settings → Broker integration** and copy the implementation prompt into your local coding agent. See the [connector interface](docs/LOCAL_CONNECTOR.md) and the [Trading 212 API terms](https://www.trading212.com/legal-documentation/API-Terms_EN.pdf). Confirm which terms and permissions apply to your own use before developing or connecting.

Restart the dashboard, then enter the Account ID and your own read-only key and secret in **Account settings**. Credentials and snapshots remain in local storage outside the checkout. There is no hosted backend or telemetry. The optional market-data settings explain when public-symbol queries may be sent to your chosen provider.

See [LICENSE](LICENSE) and the [chart library notices](investing_os/static/vendor/README.md).