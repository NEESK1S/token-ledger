# Token Ledger

Token Ledger is a portable Windows app for tracking the usage recorded by Codex and Claude Code. It shows token counts and estimated API costs by date range, session, model, and computer.

## Run on Windows

1. Download `TokenLedger-Windows-x64.zip` from the [latest release](https://github.com/NEESK1S/token-ledger/releases/latest).
2. Right-click the ZIP and choose **Extract All**. Move the extracted **TokenLedger** folder where you want to keep it.
3. Open `TokenLedger.exe`. Keep the `_internal` folder next to it. The app creates a `data` folder for its ledger and settings.

The portable build is unsigned and includes its runtime. First launch imports usage from available local logs. **Settings** lets you change the source folders and enable startup at Windows sign-in. Closing the window hides it in the tray when available. **Ctrl+Q** quits the app.

## View and export usage

- Choose a date range, a session, or **All time**.
- Use **History & details** to see model, reasoning effort, speed, and estimated USD. **Export CSV** follows the current filters. **Back up** saves the full SQLite ledger.
- Use **Computer** to choose **Combined**, this computer, or another computer that has synced. Combined counts each stable record ID once.

The USD figures estimate API value using the bundled, dated rate card. They exclude subscription charges and show missing rates as `?`. Tracking covers compatible logs the app can read. ChatGPT and Claude activity that exists only on the web or in the cloud is outside that coverage.

## Sync between computers

Sync is optional and starts disabled. Configure [rclone for Google Drive](https://rclone.org/drive/) on each Windows computer. In **Token Ledger → Sync**, enable automatic sync, give each computer a distinct name, and enter its rclone path and destination. For example, `drive:TokenLedgerSync/v1` uses the rclone remote named `drive`. Each computer needs access to the same Drive folder and keeps its own local ledger.

Sync runs about every five minutes while the app is running. It transfers usage counts and metadata, including timestamps, model, effort, speed, and session identifiers. Prompts, source paths, and credentials stay off Drive. Keep your rclone configuration and the app's `data` folder private.

## Build and test

Use Python 3.11 with Tk on Windows. Run these commands from the source directory containing `TokenLedger.spec`.

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt pyinstaller==6.22.3 psutil==7.2.2
.venv\Scripts\python.exe -m unittest discover -s tests -v
.venv\Scripts\python.exe -m PyInstaller TokenLedger.spec
```

The build is written to `dist\TokenLedger`. See [third-party notices](THIRD_PARTY.md) for component licenses and instructions for replacing the bundled pystray library.
