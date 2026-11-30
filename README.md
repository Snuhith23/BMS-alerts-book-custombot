# BookMyShow Show Watcher & Auto Seat-Booking Bot

Automated BookMyShow watcher + smart seat-selector built with Python & Playwright.
It monitors multiple theatres and dates concurrently, sends instant priority-ranked **Discord** and **ntfy** alerts when new shows (or released seats) appear, and automatically holds your preferred seats in isolated Chrome checkout windows — stopping right at `order-summary` so **you** complete payment yourself.

> **No auto-payment:** The bot never handles or submits payment credentials.

---

## Features

- **Universal 2-File Config:**
  - `preferences.json` — your personal knowledge base (contact details, Discord/ntfy alerts, show timing priority, and exact seat/row/range preferences per screen).
  - `requirements.json` — per-movie settings (movie name, ticket count `1–6`, target dates, theatres, screen priorities, and auto-booking rules).
- **2 Easy Ways to Set Up:**
  - **Terminal Setup Wizard:** `python setup.py`
  - **Local Web UI Configurator:** `python setup.py --web` (opens `http://127.0.0.1:8765` with a **Send Test Alert** button)
- **Smart Seat Selection Ladder:**
  1. `main_center` — exact center row & center seat numbers
  2. `preferred_rows_in_range` — preferred rows within your seat number range
  3. `alternative_range` — wider fallback rows/numbers closest to center
  4. `notify_only` — if full, leaves the seat-layout Chrome window open and alerts you with the available alternative seats
- **Physical Aisle Detection:** Detects aisle gaps on BookMyShow's `<canvas>` seat map so 4–6 seat blocks never split across an aisle.
- **Concurrent Multi-Show Holds:** Holds up to `maxAutoBookings` (default `5`) matching shows across your preferred screens/timings simultaneously in isolated Chrome profiles (`booking`, `booking-1`..`booking-4`).
- **Every-3rd-Poll Seat Monitor:** Silently re-checks already-available `P1–P3` shows every 3rd poll for cancelled/released blocked seats (and upgrades to `main_center` if they open).
- **Resilient & Lightweight:** Blocks ads/images/CSS during polling, auto-recovers on browser/socket errors, alerts after 3 consecutive failed polls, adapts polling speed by day/night, and keeps Windows awake while running.

---

## Quick Start (5 Minutes)

### 1. Install Python Dependencies & Playwright
```bash
git clone https://github.com/Snuhith23/BMS-alerts-book-custombot.git
cd BMS-alerts-book-custombot
pip install -r requirements.txt
playwright install chromium
```
*(Requires Google Chrome installed for the `booking` checkout windows, or it falls back to Playwright Chromium.)*

### 2. Run the Mobile PWA Dashboard (iOS & Android) or Setup Wizard

**Option A — Mobile-First PWA Dashboard (Recommended for iOS, Android & Desktop):**
```bash
python dashboard.py
# Or on Windows PowerShell:
.\start-bms-watcher.ps1 -Dashboard
```
- Open the printed URL on your phone (on same Wi-Fi, over **Tailscale**, or via `cloudflared tunnel --url http://127.0.0.1:8765`).
- Set a PIN on first open, then tap **Share → Add to Home Screen** (iOS Safari) or **Install App** (Android Chrome).
- Manage **Status / Start & Stop / Dry Poll / Reset Holds / Movies / Visual Seat Ranges / Logs** right from your phone.

**Option B — Local Setup Web UI or Terminal Wizard:**
```bash
python setup.py --web   # Simple one-page setup configurator
python setup.py         # Interactive terminal wizard
```

**Option C — Manual Copy:**
```bash
cp preferences.example.json preferences.json
cp requirements.example.json requirements.json
```

---

## Setting Up Notifications

### ntfy (Free Mobile Push Alerts for iOS / Android)
1. Install the **ntfy** app on iOS or Android.
2. Subscribe to your unique topic name (e.g. `bms-alerts-4821` generated during `setup.py`).
3. Keep your topic name private so others don't receive your alerts.

### Discord Webhook
1. Open your Discord server → **Channel Settings → Integrations → Webhooks → New Webhook → Copy Webhook URL**.
2. Paste that URL into `setup.py` (or `preferences.json` under `notifications.discord.webhookUrl`) and set `enabled: true`.

---

## Running the Watcher

### Windows PowerShell Launcher
```powershell
.\start-bms-watcher.ps1 -DryRun        # Test one poll (no alerts, no booking)
.\start-bms-watcher.ps1                # Start watcher + auto-booker in background
.\start-bms-watcher.ps1 -NoBook        # Alert-only mode (no auto-booking)
.\start-bms-watcher.ps1 -Status        # Check status and recent logs
.\start-bms-watcher.ps1 -Stop          # Stop watcher and its browser
.\start-bms-watcher.ps1 -ResetBookings # Clear past hold history on startup
```

### Cross-Platform (macOS / Linux / Windows Python)
```bash
python watch-bms.py --dry-run
python watch-bms.py
```

---

## Privacy & Security

- Your personal `preferences.json`, `requirements.json`, `.state/` (Chrome cookies/sessions), and `logs/` are listed in `.gitignore` and **never committed**.
- Never paste your Discord Webhook URL, email, phone number, or `.state/` folder into public commits or issues.

## Disclaimer

This project is for personal educational & convenience use. BookMyShow ties active seat holds to the browser session that created them — always review the held seats and complete payment directly in the open Chrome window.
