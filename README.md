# Investing OS Demo

Explore a sample portfolio in your browser. See holdings, transactions, dividends, performance and risk with built-in fictional data. The app runs on your computer and uses no brokerage credentials.

## Set it up with an AI coding agent

Open Codex or Claude Code **on your computer** and paste the prompt below with the GitHub link.

> Set up this repo on my computer and open the demo in my browser. Follow its README. https://github.com/F1ni/investing-os-demo

The agent needs permission to run local commands and install the app's packages. If it runs in a cloud workspace, use a local session so it can start the app on your computer.

## Start it yourself

1. Install [Python 3.12 or later](https://www.python.org/downloads/).
2. On GitHub, choose **Code → Download ZIP** and extract the folder.
3. **Windows** — double-click **Start Demo.cmd**. **macOS or Linux** — open a terminal in the extracted folder and run `python3 start.py`.

The first launch downloads the app's packages into a virtual environment. The dashboard opens at [http://127.0.0.1:8765](http://127.0.0.1:8765). Keep the launcher window open while using the demo. Close it or press Ctrl+C to stop.

If port 8765 is in use, try `python start.py --port 8766` on Windows or `python3 start.py --port 8766` on macOS or Linux.

## About the demo

This release uses synthetic data. It has no live broker connection. It is an independent educational project and is not affiliated with a broker. See [LICENSE](LICENSE) for reuse terms and [the vendored chart library notices](investing_os/static/vendor/README.md) for third-party attribution.