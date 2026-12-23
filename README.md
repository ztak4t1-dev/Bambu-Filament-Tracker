# Filament Tracker

Track the filament in your Bambu Lab AMS and on the X1 Carbon's external holder from a local web dashboard. The tracker reads the selected feed over Bambu Cloud MQTT, matches completed and interrupted prints against Bambu Cloud's usage estimates, and keeps each roll's history in SQLite. This project is a fork of [EBTEAM3's Filament Tracker](https://github.com/EBTEAM3/Bambu-Filament-Tracker).

## Screenshots

![Dashboard showing AMS slots, the external spool and the filament inventory](docs/screenshots/dashboard.png)

**Dashboard.** In this sample inventory, the external PETG-CF roll is marked **In Use** and AMS 1-2 is empty. **All Spools** also includes stored rolls, with their last known location and the time they were last seen.

| Spool detail | Usage history |
| --- | --- |
| [![Spool settings for an AMS roll without RFID](docs/screenshots/spool-detail.png)](docs/screenshots/spool-detail.png) | [![Remaining-filament chart and print estimates for one spool](docs/screenshots/usage-history.png)](docs/screenshots/usage-history.png) |
| The PolyTerra PLA in AMS 1-1 was weighed at 785 g. After 135 g of estimated use, it has 650 g remaining. | The latest job used an estimated 24 g of this spool, taking its remaining weight from 674 g to 650 g. |

## What's new in this fork

- **Printer sync.** The header shows the printer connection status. Select **Resync** to request a new report. Tracker also checks for stalled updates in the background, even when the dashboard is closed.
- **Roll changes.** After a reported removal, the next roll in an AMS slot or on the external holder gets a new inventory record. **Change roll** lets you choose a previously stored roll and keep its remaining weight, settings and history.
- **Spool colors and brands.** Open an AMS or external roll, pick a color or enter a hex code such as `#FF8800`, then select **Save Changes**. The override stays with that roll in Tracker. **Use printer color** restores automatic updates. Under **Spool brand**, filter the manufacturer list or select **Other** and optionally enter a name. A preview shows the web logo in the original brand colors where available, with the brand name as a fallback. **Automatic** follows the printer preset.
- **Filament type.** Filter materials and select an optional variant, such as PLA with Silk or PETG with GF. Choose **Other** to enter a custom type. The display name stays on that spool without changing the printer preset or roll matching. To follow the printer again, select **Automatic**, leave **Variant** blank and save. The [material and variant names](https://3dfilamentprofiles.com/materials) are independent suggestions. The list includes common preset shortcuts.
- **Printer presets.** Both feeds show the material, filament preset and nozzle temperature limits. Spool details show the color reported by the printer and the selected flow dynamics calibration profile when available.
- **AMS humidity.** The header shows the printer’s relative humidity percentage for every AMS model. Temperature remains hidden for the original AMS. When only a humidity level arrives, ≈ marks an estimate from the same unit’s last reading at that level within 1 °C and 30 minutes. Without a matching reading, the display shows a dash. Reconnecting clears these samples.
- **Compact layout.** Spool rings show the remaining percentage or a question mark when it is unknown. Transparent Bambu Studio equipment icons distinguish the feeds. The inventory adapts to narrow screens, and long print names leave room for print progress. The browser tab uses the same spool-ring icon as the header.

### Refreshing printer and AMS data

Use **Resync** when the slots or the **In Use** badge disagree with the printer. Tracker asks the printer for a full status report over the existing connection. This leaves the print running and does not load or unload filament. If the connection is down, the button requests an earlier connection attempt. Wait for **New AMS report received** and check the slots. The button has a 10-second cooldown, and the dashboard waits up to 30 seconds for an AMS inventory report.

**In Use** follows the feed reported by the printer, including while idle. Loading a roll into an AMS slot does not necessarily select it for printing. If you deleted a roll, a new report with its RFID or material can recreate the inventory entry. Deleted history and manual settings do not return.

After three minutes without printer data, Tracker shows **Stale**, keeps the last reported inventory visible and hides **In Use**. It requests a full report automatically. If the printer stays silent for another 30 seconds, Tracker reconnects to Bambu Cloud and requests the state again. During a prolonged outage, it spaces out reconnect attempts to avoid repeatedly signing in while the printer is off. The **Connected** indicator requires printer data from the current connection.

An interrupted connection can leave gaps in print tracking. If the printer is still printing from the same untagged AMS roll after a reconnect, open the roll's **Usage History** and select **Confirm same roll** when available. Only confirm if the roll stayed in that slot throughout the gap. A new gap requires another confirmation.

### Loading a new or stored roll

When the printer reports an empty slot or holder, Tracker stores the previous roll. The next insertion gets a fresh record even when the color, material or RFID tag matches. Switching the selected feed, resyncing and reconnecting alone leave the current roll in place.

- **New roll.** If the dashboard already shows a new record, no action is required. If the printer missed the removal, open the current card and choose **Change roll** → **New roll** → **Register new roll**. This can happen when changing between identical rolls, particularly on an external holder that keeps reporting its configured preset.
- **Stored roll.** Before printing, open the loaded card, select **Change roll**, pick an entry under **Previously tracked rolls** and select **Use selected roll**. Check its weight, previous location and last seen time. You can move stored rolls between AMS slots and the external holder. **Change external spool** also opens this chooser.

Selecting a stored roll corrects an untouched automatic registration without leaving a duplicate in the list. A roll with manual edits, multiple level readings or a print history stays in the inventory. Existing prints remain on their original records. These actions only change Tracker's inventory and never move filament in the printer.

### How remaining weight is tracked

| Feed | How to set the starting weight | What happens after a print |
| --- | --- | --- |
| AMS with RFID | The tracker reads the printer's reported remaining percentage and capacity. | The dashboard follows the printer's readings. |
| AMS without RFID | A newly registered roll starts full at **1,000 g**. Set **Full filament weight (g)** for a smaller roll, or **Weighed remaining filament (g)** for a partly used one. | Each observed slot receives its own estimated usage. A multicolor job can reduce two rolls by different amounts. |
| External holder | A new untagged roll also starts at **1,000 g (100%)**. Set a weighed remaining amount or adjust the capacity and percentage. | An external-only print reduces the remaining weight when the same roll was mounted throughout the job. |

The 1,000 g starting value is an estimate of the filament alone. Stored rolls retain their saved levels, including unknown values. Select a stored roll explicitly to continue tracking its balance.

Remaining weight is displayed to the nearest gram. For example, starting at 100 g and using an estimated 0.98 g leaves **99 g** on screen. The tracker checks the cloud record against the feeds it observed and counts each matched estimate once. Reweighing a roll sets a new starting point for subsequent prints.

Each roll also supports a custom name, notes, a usage chart and low-stock alerts. The dashboard can run in test mode with sample data or share an MQTT connection with [Bambu Progress Notification](https://github.com/EBTEAM3/Bambu-Progress-Notification).

### Interrupted prints

When a print fails or is canceled, Tracker saves the last usable progress reading. For a single verified feed, it multiplies the planned grams from Bambu Cloud by that percentage and records a **Partial estimate** once the cloud history arrives. For example, 25% of a 120 g plan gives 30 g. Progress can differ from actual extrusion. A pause leaves the job open.

If the printer omits the print name or task ID at startup, Tracker requests a fresh status report. After a stop it checks cloud history promptly and retries while the cloud catches up. Even when both identifiers are missing, Tracker can match a single feed by the observed start and stop times if only one cloud plan fits and no other local attempt could claim that plan. Each attempt uses its own planned weight. A conflicting task ID or two plausible matches leaves the job pending.

Some reprints started on the printer have no separate cloud entry. Tracker waits at least two minutes after a cancellation for the current plan. If no new task ID appears, it can use the preceding completed or canceled plate's planned weight for a single untagged AMS roll. The reprint must start in the same slot at least 30 seconds after that plate ended. There is no upper time limit while the same roll stays in place. A different print name or model filename, a roll change, a different intervening print, skipped objects or multiple feeds block reuse.

If the printer omits the name and the filename is generic or missing, Tracker checks that the same roll was recorded in that slot during the previous plate. **Estimated from previous print** in **Usage History** shows the plan and the amount calculated from the last reported progress. Consecutive retries each count once. A different unnamed model on the same roll can look like a retry. Use **Edit usage** to correct the grams. If the earlier roll is unknown, **Use previous plan** still requires confirmation.

If the connection dropped during a print, **Usage History** can offer **Confirm same roll** while paused or after the stop as well. Confirm only when the same physical roll stayed in the slot. A manual correction always takes priority over a later cloud estimate.

Open the roll's **Usage History** to check the result. For an eligible untagged roll, choose **Edit usage** to correct the estimate or **Set usage** to record a missing amount. Enter the total grams used by that print on that roll. Tracker applies only the difference and preserves later prints. A new weighing supersedes older usage. Tracker skips automatic partial deductions for ambiguous or multi-roll jobs, missing plans, unconfirmed gaps and missing progress. Older records without progress can be corrected manually.

## Requirements

- **Printer**: Any Bambu Lab printer with AMS connected to Bambu Cloud
- **Server**: Any always-on machine — Raspberry Pi, home server, WSL, VPS, etc.
- **Runtime**: Docker with Compose, or Python 3.9+ for a manual installation
- **Network**: Server and browser device on the same local network

## Quick Start

### Docker Compose

Compose pulls `ghcr.io/ztak4t1-dev/bambu-filament-tracker:latest`. The public image supports `linux/amd64` and `linux/arm64` and can be pulled without signing in. [GitHub Container Registry package](https://github.com/ztak4t1-dev/Bambu-Filament-Tracker/pkgs/container/bambu-filament-tracker)

```bash
git clone https://github.com/ztak4t1-dev/Bambu-Filament-Tracker.git
cd Bambu-Filament-Tracker

# Create the config on first setup and enter your Bambu credentials
mkdir -p config
test -f config/config.py || cp config.example.py config/config.py
nano config/config.py  # fill in your Bambu credentials

docker compose pull
docker compose up -d
```

Open `http://localhost:5000` on the Docker host or use its LAN address from another device. To change the host port, set `FILAMENT_TRACKER_HOST_PORT` in a `.env` file beside `compose.yaml`. To update, run `docker compose pull` followed by `docker compose up -d`. The `filament-tracker-db` volume keeps the inventory across updates.

### Portainer stack

For a fresh installation, create `/opt/filament-tracker/config` on the Docker host. Copy [config.example.py](config.example.py) into that directory as `config.py` and fill in your Bambu credentials. In Portainer, open **Stacks → Add stack → Web editor** and deploy the following Compose file. Adjust the host path and port for your installation.

```yaml
services:
  filament-tracker:
    image: ghcr.io/ztak4t1-dev/bambu-filament-tracker:latest
    restart: unless-stopped
    ports:
      - "5000:5000"
    volumes:
      - /opt/filament-tracker/config:/app/config:ro
      - filament-tracker-db:/app/data

volumes:
  filament-tracker-db:
```

For an existing stack, keep its current config mount, database volume and host port when switching the service image to this fork. To upgrade the `latest` tag, update the stack with **Re-pull image and redeploy** enabled.

### Build the image locally

From the clone, run `docker build -t filament-tracker:local .` and set `FILAMENT_TRACKER_IMAGE=filament-tracker:local` in `.env`. With your config in place, start it with `docker compose up -d --pull never`.

### Manual Python setup

```bash
git clone https://github.com/ztak4t1-dev/Bambu-Filament-Tracker.git
cd Bambu-Filament-Tracker

# Install dependencies
pip3 install -r requirements.txt

# Install the additional brand artwork locally (already included in the Docker image)
python3 tools/install_brand_logos.py

# Create your config
mkdir -p config
cp config.example.py config/config.py
nano config/config.py  # fill in your Bambu credentials
```

### Finding Your Bambu Credentials

You need your **User ID**, **Access Token**, and **Printer Serial Number**.

**Using Docker** (no Python install needed):
```bash
docker run --rm -it ghcr.io/ztak4t1-dev/bambu-filament-tracker:latest python3 get_credentials.py
```

**Without Docker**:
```bash
pip3 install requests
python3 get_credentials.py
```

This will prompt for your Bambu Lab email and password, handle 2FA, and output your credentials ready to paste into `config.py`.

Alternatively, find them manually in Bambu Studio's config files — see the [Bambu Progress Notification README](https://github.com/EBTEAM3/Bambu-Progress-Notification#part-1-finding-your-bambu-credentials) for details.

### Configure

Edit `config/config.py` with your values:

```python
BAMBU_USER_ID = "YOUR_NUMERIC_USER_ID"
BAMBU_ACCESS_TOKEN = "YOUR_AAD_TOKEN_HERE"
BAMBU_PRINTER_SERIAL = "YOUR_PRINTER_SERIAL"
```

Optional settings:

```python
FILAMENT_TRACKER_PORT = 5000         # Web UI port
FILAMENT_LOW_ALERT_GRAMS = 150      # Low stock threshold (0 to disable)
```

### Run

```bash
python3 filament_tracker.py
```

Open `http://your-server-ip:5000` in any browser on your network.

### Test Mode (No Printer Needed)

```bash
python3 filament_tracker.py --test
```

Starts the web UI with mock spool data so you can preview the dashboard without an MQTT connection.

## Weight Offset

When an AMS spool's reported percentage consistently gives the wrong weight, a per-spool offset can correct the estimate.

1. Click a spool in the web UI to open its detail view
2. Set the **Weight Offset** field (e.g., `-50` if the printer over-reports by 50g, or `+30` if it under-reports)
3. Click **Save Changes**

The offset adjusts weight calculated from a percentage, including the weight used for low-stock alerts. A weighed gram entry already represents the net filament remaining.

## Bambu Progress Notification Integration (Optional)

If you also use [Bambu Progress Notification](https://github.com/EBTEAM3/Bambu-Progress-Notification) for push notifications, you can run both services on a single MQTT connection.

Clone both repos as sibling folders:

```
YourFolder/
  Bambu-Progress-Notification/
  FilamentTracker/
```

**Option A** — Run from Bambu Progress Notification (recommended if you already have it set up):

Set `ENABLE_FILAMENT_TRACKER = True` in Bambu Progress Notification's `config.py` and run `bambu_fcm_bridge.py`.

**Option B** — Run from FilamentTracker:

Set `ENABLE_NOTIFICATIONS = True` in FilamentTracker's `config.py`, fill in the Firebase/FCM settings, copy `firebase-service-account.json` into this folder, and run `filament_tracker.py`.

The config file format is the same in both projects, so you can copy `config.py` directly between them.

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/spools` | All tracked spools |
| GET | `/api/spools/active` | Spools currently in the AMS or on the external holder |
| GET | `/api/spools/<id>` | Spool detail with usage history |
| GET | `/api/spools/<id>/history` | Usage history for a spool |
| POST | `/api/spools/<id>/print-usage/<job_id>` | Replace this print's usage with `grams`. Include the row's `timestamp` and current `estimated_grams` as `expected_grams` (null if unset). |
| POST | `/api/spools/<id>/print-usage/<job_id>/confirm-roll` | Confirm an untagged AMS roll across a connection gap during a running, paused or interrupted print. Include the row's `timestamp`. |
| POST | `/api/spools/<id>/print-usage/<job_id>/confirm-plan` | Confirm a suggested reprint using the row's `timestamp` and the suggestion's `plan_started_at` and `plan_grams`. |
| PATCH | `/api/spools/<id>` | Update spool metadata and weight settings. Use `remaining_grams` for a weighed non-RFID AMS spool. |
| DELETE | `/api/spools/<id>` | Delete a spool and its history |
| GET | `/api/status` | Broker connection and printer state. See `sync.state`, `sync.last_report_at` and `sync.last_ams_at` for freshness. |
| POST | `/api/resync` | Send `{}` as JSON. Returns 202 when queued, 429 during cooldown or 503 in test mode or with an unsupported bridge. Supply `X-API-Key` if configured. |
| GET | `/api/alerts` | Active low-stock alerts |
| DELETE | `/api/alerts/<id>` | Dismiss an alert |
| GET | `/api/settings/alert_threshold` | Current alert threshold |
| POST | `/api/settings/alert_threshold` | Update alert threshold |

## Running as a System Service

For 24/7 operation, create a systemd service:

```ini
# /etc/systemd/system/filament-tracker.service
[Unit]
Description=Filament Tracker
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=YOUR_USERNAME
WorkingDirectory=/home/EBTEAM3/Bambu-Filament-Tracker
ExecStart=/usr/bin/python3 filament_tracker.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```bash
sudo cp filament-tracker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable filament-tracker
sudo systemctl start filament-tracker
```

## Project Structure

```
FilamentTracker/
├── filament_tracker.py       # Main application (Flask + SQLite + AMS processing)
├── filament_brands.py        # Manufacturer catalog used to populate SQLite
├── bambu_mqtt.py             # Shared MQTT module (printer state + callbacks)
├── get_credentials.py        # Bambu credential helper
├── config.example.py         # Configuration template
├── config/
│   └── config.py             # Your config (NOT in repo, Docker: /app/config/)
├── requirements.txt          # Python dependencies
├── Dockerfile                # Docker container build
├── .dockerignore             # Files excluded from Docker image
├── templates/
│   └── index.html            # Web UI template
├── static/
│   ├── app.js                # Frontend JavaScript
│   ├── brand-catalog.js      # Logo selection and alternative brand spellings
│   ├── material-catalog.js   # Materials, variants and preset shortcuts
│   └── style.css             # Dark theme stylesheet
├── filament_tracker.db       # SQLite database (created at runtime, NOT in repo)
└── README.md
```

## Troubleshooting

| Problem | Solution |
|---------|----------|
| "config.py not found!" | Copy `config.example.py` to `config/config.py` and fill in your values (Docker: mount a directory to `/app/config/`) |
| "No module named 'flask'" | Run `pip3 install -r requirements.txt` |
| Port 5000 already in use | For Docker Compose, set `FILAMENT_TRACKER_HOST_PORT=5001` in `.env` and rerun `docker compose up -d`. For manual setup, change `FILAMENT_TRACKER_PORT` in `config/config.py`. |
| MQTT connection failed | Check your Bambu credentials. Ensure port 8883 is not blocked |
| No spools appearing | Load filament into the AMS — spools appear when the printer reports AMS data |
| A non-RFID AMS spool shows an unknown weight | Open the spool, enter the weight of the filament alone in **Weighed remaining filament (g)**, and select **Save Changes**. Full spool capacity is optional. |

## Security Notes

- `config.py` / `config/config.py` and `filament_tracker.db` are `.gitignore`'d and never committed
- Never share your Bambu access token — it grants full access to your printer
- The web UI has no authentication — it's designed for trusted local networks only

## License

The upstream project specifies the MIT License for its software. See the [upstream license declaration](https://github.com/EBTEAM3/Bambu-Filament-Tracker#license) and the [MIT license text](LICENSE).

The current logo catalog includes 344 unmodified web PNGs from [3D Filament Profiles](https://github.com/MarksMakerSpace/filament-profiles/tree/999409cc6bb29c0957500ac6e11e245072cbbe90/logos/web) and three separately sourced logos for FusRock, iProspect and LDO. Tracker adjusts logo size and contrast in the browser. The [manufacturer artwork credits](static/brands/NOTICE.md) distinguish the current files from older artwork included for compatibility. The manufacturers retain their respective trademarks.

The [equipment artwork credits](static/feed-icons/NOTICE.md) identify the Bambu Studio illustrations, their AGPLv3 license and the changes made in this fork.

