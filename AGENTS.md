# Set up Investing OS Demo

When asked to install or open the demo, use the user's local machine and follow the README.

1. Clone or download the repository into a new folder. Reuse an existing checkout when the user already has one.
2. Check Python 3.12 or later. Use `py -3` or `python` on Windows and `python3` on macOS or Linux. If Python is missing, use the user's normal installation and approval flow.
3. Run `python start.py` with that interpreter. Start it in a session that stays running after you reply. The launcher installs pinned direct dependencies into `.venv`, loads the sample data and opens the browser when the local server is ready.
4. Verify the homepage at `http://127.0.0.1:8765` and give the user the URL and where to stop the process. If the port already belongs to another app, use `--port 8766`. Keep the listener on loopback.
5. Use `--no-browser` for automated checks, and open the verified URL separately when appropriate.

The demo uses fictional data. No login, broker credentials, or API key are required. Never request a user's brokerage credentials or read their private portfolio files.