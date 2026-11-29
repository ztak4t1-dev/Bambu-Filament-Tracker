# Filament Tracker

A local-network web dashboard for tracking filament spool usage on Bambu Lab printers. Connects to Bambu Cloud MQTT to monitor your AMS in real time, persists spool history in SQLite, and serves a clean web UI accessible from any device on your network.

This fork of [EBTEAM3's Filament Tracker](https://github.com/EBTEAM3/Bambu-Filament-Tracker) adds the X1 Carbon external spool to the inventory and estimates usage for AMS spools without RFID tags. The dashboard shows the selected feed, printer-reported material and color, filament presets, and manufacturer logos.

## Upstream screenshots

<img width="2550" height="1287" alt="Screenshot 2026-03-09 175327" src="https://github.com/user-attachments/assets/a8969108-d55a-4532-aa89-4680089dd420" />
<img width="1739" height="386" alt="Screenshot 2026-03-08 140504" src="https://github.com/user-attachments/assets/9807ddfd-bed7-4a01-a604-701730d979ab" />
<img width="658" height="1105" alt="Screenshot 2026-03-09 175349" src="https://github.com/user-attachments/assets/253a99f6-eb8f-4463-975c-00ec768a2d82" />

## How It Works

```
Bambu Printer ──MQTT──> Filament Tracker (Python) ──> Web UI (http://your-server:5000)
                              │
                              └── SQLite database (spool history, weights, alerts)
```

1. **Filament Tracker** connects to Bambu Cloud MQTT and monitors AMS data
2. The tracker records each loaded spool with the material, color, weight and RFID details the printer reports
3. Remaining filament is tracked over time as prints consume material
4. A **web dashboard** shows current AMS status, full spool inventory, usage charts, and low-stock alerts

## Features

- **Real-time AMS view** — see which slot is feeding the printer and its remaining weight when known. First-generation AMS units show humidity on Bambu Studio's A–E scale.
- **Spool inventory** — every spool ever loaded is tracked, sortable by weight, material, or last seen
- **Usage history charts** — per-spool usage graphed over time
- **Low filament alerts** — configurable threshold with web UI and optional FCM push notifications
- **Weight offset** — apply a +/- gram correction per spool if the printer's reported weight doesn't match reality
- **Non-RFID AMS spools** — enter the net filament weight in **Weighed remaining filament (g)**. After a completed print, the tracker matches Bambu Cloud's usage estimates to the physical slots observed during the job. Each eligible spool counts down separately in whole grams. An unknown starting weight still allows the tracker to record usage history.
- **External spool** — use **Change external spool** when replacing the roll on the holder. Set the full weight and current percentage to track estimated grams remaining across completed prints.
- **Custom names & notes** — label your spools and add notes via the web UI
- **Test mode** — preview the full UI with mock data, no printer or MQTT needed
- **Docker support** — build the included Dockerfile and keep the spool database in a persistent volume
- **Standalone or integrated** — runs on its own, or alongside [Bambu Progress Notification](https://github.com/EBTEAM3/Bambu-Progress-Notification) sharing a single MQTT connection

## Requirements

- **Printer**: Any Bambu Lab printer with AMS connected to Bambu Cloud
- **Server**: Any always-on machine — Raspberry Pi, home server, WSL, VPS, etc.
- **Python**: 3.9+
- **Network**: Server and browser device on the same local network

## Quick Start

### Option A: Docker (Recommended)

Docker Compose builds this fork locally and stores the inventory in the `filament-tracker-db` volume.

```bash
git clone https://github.com/ztak4t1-dev/Bambu-Filament-Tracker.git
cd Bambu-Filament-Tracker
docker compose build

# Create the config on first setup and enter your Bambu credentials
mkdir -p config
test -f config/config.py || cp config.example.py config/config.py
nano config/config.py  # fill in your Bambu credentials

docker compose up -d
```

Open `http://localhost:5000` on the Docker host or use its LAN address from another device. To change the host port, set `FILAMENT_TRACKER_HOST_PORT` in a `.env` file beside `compose.yaml`. After updating the source, run `docker compose up -d --build`.

### Option B: Manual Python Setup

```bash
git clone https://github.com/ztak4t1-dev/Bambu-Filament-Tracker.git
cd Bambu-Filament-Tracker

# Install dependencies
pip3 install -r requirements.txt

# Create your config
mkdir -p config
cp config.example.py config/config.py
nano config/config.py  # fill in your Bambu credentials
```

### Finding Your Bambu Credentials

You need your **User ID**, **Access Token**, and **Printer Serial Number**.

**Using Docker** (no Python install needed):
```bash
docker run --rm -it filament-tracker:local python3 get_credentials.py
```

**Without Docker**:
```bash
pip3 install requests
python3 get_credentials.py
```

This will prompt for your Bambu Lab email and password, handle 2FA, and output your credentials ready to paste into `config.py`.

Alternatively, find them manually in Bambu Studio's config files — see the [Bambu Progress Notification README](https://github.com/EBTEAM3/Bambu-Progress-Notification#part-1-finding-your-bambu-credentials) for details.

### Configure

Edit `config.py` with your values:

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

The AMS reports spool weight based on the RFID chip data and rotation tracking. This can sometimes be inaccurate. The weight offset feature lets you apply a permanent +/- gram correction to any spool.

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
| PATCH | `/api/spools/<id>` | Update spool metadata and weight settings. Use `remaining_grams` for a weighed non-RFID AMS spool. |
| DELETE | `/api/spools/<id>` | Delete a spool and its history |
| GET | `/api/status` | Printer connection status |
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
│   └── style.css             # Dark theme stylesheet
├── filament_tracker.db       # SQLite database (created at runtime, NOT in repo)
└── README.md
```

## Troubleshooting

| Problem | Solution |
|---------|----------|
| "config.py not found!" | Copy `config.example.py` to `config/config.py` and fill in your values (Docker: mount a directory to `/app/config/`) |
| "No module named 'flask'" | Run `pip3 install -r requirements.txt` |
| Port 5000 blocked | Change `FILAMENT_TRACKER_PORT` in config.py (try 5001) |
| MQTT connection failed | Check your Bambu credentials. Ensure port 8883 is not blocked |
| No spools appearing | Load filament into the AMS — spools appear when the printer reports AMS data |
| A non-RFID AMS spool shows an unknown weight | Open the spool, enter the weight of the filament alone in **Weighed remaining filament (g)**, and select **Save Changes**. Full spool capacity is optional. |

## Security Notes

- `config.py` / `config/config.py` and `filament_tracker.db` are `.gitignore`'d and never committed
- Never share your Bambu access token — it grants full access to your printer
- The web UI has no authentication — it's designed for trusted local networks only

## License

The upstream project specifies the MIT License for its software. See the [upstream license declaration](https://github.com/EBTEAM3/Bambu-Filament-Tracker#license) and the [MIT license text](LICENSE).

The [equipment artwork credits](static/feed-icons/NOTICE.md) identify the Bambu Studio illustrations, their AGPLv3 license and the changes made in this fork. The [manufacturer artwork credits](static/brands/NOTICE.md) list the sources of the brand logos and their individual notices where available. The manufacturers retain their respective trademarks.

