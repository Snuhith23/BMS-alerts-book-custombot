#!/usr/bin/env python3
"""
setup.py — Interactive CLI Setup Wizard & Local Web UI Configurator
for BookMyShow Show Watcher & Auto Seat-Booking Bot.

Usage:
  python setup.py          # Interactive terminal setup wizard
  python setup.py --web    # Launch local Web UI configurator at http://127.0.0.1:8765
"""

import argparse
import json
import random
import re
import sys
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from bms_core import send_discord_embeds, send_ntfy

PREF_FILE = Path("preferences.json")
REQ_FILE = Path("requirements.json")
PREF_EXAMPLE = Path("preferences.example.json")
REQ_EXAMPLE = Path("requirements.example.json")


def parse_bms_theatre_url(url: str) -> dict:
    """Extract city, slug, code, and display name from a BMS theatre URL."""
    m = re.search(
        r"/cinemas/([^/]+)/([^/]+)/buytickets/([^/]+)(?:/(\d{8}))?",
        url.strip(),
        re.IGNORECASE,
    )
    if not m:
        return {}
    city, slug, code, date = m.group(1).upper(), m.group(2), m.group(3).upper(), m.group(4)
    return {
        "city": city,
        "slug": slug,
        "code": code,
        "name": slug.replace("-", " ").title(),
        "date": date or "",
    }


def expand_dates_input(raw: str) -> list[str]:
    """
    Parse comma-separated YYYYMMDD dates or YYYYMMDD-YYYYMMDD ranges.
    Example: '20261217-20261220, 20261223' -> ['20261217','20261218','20261219','20261220','20261223']
    """
    dates: list[str] = []
    for part in re.split(r"[\s,]+", raw.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{8})-(\d{8})", part)
        if m:
            try:
                cur = datetime.strptime(m.group(1), "%Y%m%d")
                end = datetime.strptime(m.group(2), "%Y%m%d")
                while cur <= end and len(dates) < 10:
                    ds = cur.strftime("%Y%m%d")
                    if ds not in dates:
                        dates.append(ds)
                    cur += timedelta(days=1)
            except ValueError:
                pass
        elif re.fullmatch(r"\d{8}", part) and part not in dates:
            dates.append(part)
    return dates[:10]


def load_defaults() -> tuple[dict, dict]:
    if PREF_FILE.exists():
        prefs = json.loads(PREF_FILE.read_text(encoding="utf-8"))
    elif PREF_EXAMPLE.exists():
        prefs = json.loads(PREF_EXAMPLE.read_text(encoding="utf-8"))
    else:
        prefs = {}

    if REQ_FILE.exists():
        reqs = json.loads(REQ_FILE.read_text(encoding="utf-8"))
    elif REQ_EXAMPLE.exists():
        reqs = json.loads(REQ_EXAMPLE.read_text(encoding="utf-8"))
    else:
        reqs = {}
    return prefs, reqs


def save_configs(prefs: dict, reqs: dict):
    PREF_FILE.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    REQ_FILE.write_text(json.dumps(reqs, indent=2) + "\n", encoding="utf-8")


def send_test_alert(prefs: dict) -> dict:
    notif = prefs.get("notifications") or {}
    cfg_shim = {
        "discord": notif.get("discord") or {},
        "ntfy": notif.get("ntfy") or {},
    }
    res = {"discord": False, "ntfy": False}
    if cfg_shim["discord"].get("enabled") and cfg_shim["discord"].get("webhookUrl"):
        res["discord"] = send_discord_embeds(
            cfg_shim,
            "**Test Alert from BMS Watcher Setup!** Your Discord webhook is connected.",
            [{"title": "BMS Bot Connected", "description": "Notifications are working!", "color": 5763719}],
            allow_everyone=False,
        )
    if cfg_shim["ntfy"].get("enabled") and cfg_shim["ntfy"].get("topic"):
        res["ntfy"] = send_ntfy(
            cfg_shim,
            "BMS Bot Connected",
            "Test alert from BMS Watcher Setup! Your ntfy push alerts are working.",
            priority="high",
        )
    return res


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val if val else default


def _prompt_yes_no(label: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    val = input(f"{label} ({hint}): ").strip().lower()
    if not val:
        return default
    return val in ("y", "yes", "1", "true")


def run_cli_wizard():
    print("\n" + "=" * 62)
    print("  BookMyShow Watcher & Auto-Booker — Interactive Setup")
    print("=" * 62)
    print("This wizard creates your private preferences.json & requirements.json.\n")

    prefs, reqs = load_defaults()
    contact = prefs.setdefault("contact", {})
    notif = prefs.setdefault("notifications", {})
    ntfy = notif.setdefault("ntfy", {"enabled": True, "server": "https://ntfy.sh", "topic": "", "token": ""})
    discord = notif.setdefault("discord", {"enabled": False, "webhookUrl": "", "mentionEveryone": True, "mentionOnTiers": [1, 2]})

    # 1. Contact Details
    print("--- 1. Contact Details (used on BMS checkout) ---")
    def_email = "" if "example.com" in contact.get("email", "") else contact.get("email", "")
    def_phone = "" if contact.get("phone") == "9999999999" else contact.get("phone", "")
    contact["email"] = _prompt("Your email", def_email)
    contact["phone"] = _prompt("Your 10-digit mobile number", def_phone)

    # 2. Notifications
    print("\n--- 2. Notifications (Discord & ntfy) ---")
    use_discord = _prompt_yes_no("Enable Discord webhook alerts?", bool(discord.get("webhookUrl")))
    discord["enabled"] = use_discord
    if use_discord:
        print("  Tip: In Discord -> Server Settings/Channel -> Integrations -> Webhooks -> Copy URL")
        discord["webhookUrl"] = _prompt("Discord Webhook URL", discord.get("webhookUrl", ""))

    use_ntfy = _prompt_yes_no("Enable ntfy mobile push alerts (ntfy.sh app on iOS/Android)?", True)
    ntfy["enabled"] = use_ntfy
    if use_ntfy:
        cur_topic = ntfy.get("topic", "")
        if not cur_topic or "change-me" in cur_topic:
            cur_topic = f"bms-alerts-{random.randint(1000, 9999)}"
        ntfy["server"] = _prompt("ntfy server", ntfy.get("server", "https://ntfy.sh"))
        ntfy["topic"] = _prompt("ntfy topic (subscribe to this exact name in the ntfy app)", cur_topic)

    if _prompt_yes_no("Send a test notification right now to verify?", True):
        res = send_test_alert(prefs)
        print(f"  Result -> Discord: {res['discord']} | ntfy: {res['ntfy']}")

    # 3. Movie & Booking Settings
    print("\n--- 3. Movie & Booking Settings ---")
    movie_sec = reqs.setdefault("movie", {})
    cur_movie = "" if movie_sec.get("name") == "Movie Name" else movie_sec.get("name", "")
    movie_name = _prompt("Movie full name (e.g. Avengers: Doomsday)", cur_movie or "Avengers: Doomsday")
    movie_sec["name"] = movie_name
    movie_sec["namePattern"] = _prompt("Short search keyword in BMS title", movie_name.split(":")[0].strip())

    booking_sec = reqs.setdefault("booking", {})
    booking_sec["seatCount"] = int(_prompt("Number of seats to book (1-6)", str(booking_sec.get("seatCount", 4))))
    booking_sec["autoBookOnMatch"] = _prompt_yes_no("Auto-book matching shows immediately when found?", True)
    booking_sec["maxAutoBookings"] = int(_prompt("Max simultaneous Chrome checkout holds (1-5)", str(booking_sec.get("maxAutoBookings", 5))))

    # 4. Dates
    print("\n--- 4. Target Dates ---")
    print("  Enter YYYYMMDD comma-separated or a range, e.g. 20261217-20261223")
    raw_dates = _prompt("Dates", "20261217-20261220")
    dates = expand_dates_input(raw_dates)
    if not dates:
        dates = [datetime.now().strftime("%Y%m%d")]
    primary_date = _prompt("Primary top-priority date (P1)", dates[0])
    reqs["datePriority"] = {d: (1 if d == primary_date else 2) for d in dates}

    # 5. Theatres & Seat Profiles
    print("\n--- 5. Theatres & Seat Preferences ---")
    watches = []
    screen_profiles = {}
    idx = 1
    while True:
        print(f"\n  [Theatre #{idx}] Paste any BookMyShow theatre URL for your city/theatre:")
        print("  Example: https://in.bookmyshow.com/cinemas/HYD/prasads-multiplex-hyderabad/buytickets/PRHN/20261217")
        t_url = _prompt("  Theatre URL (leave blank if done)" if idx > 1 else "  Theatre URL")
        if not t_url:
            if watches:
                break
            continue
        parsed = parse_bms_theatre_url(t_url)
        if not parsed:
            print("  Could not parse that URL. Make sure it contains /cinemas/<CITY>/<slug>/buytickets/<CODE>")
            continue
        t_name = _prompt("  Theatre display name", parsed["name"])
        screen_label = _prompt("  Preferred screen label (e.g. PCX Screen 6 or Dolby Screen 1)", "Screen 1")
        screen_pat = _prompt("  Screen/format regex filter (blank = match all screens)", r"\bSCREEN\s*1\b")
        rank = int(_prompt("  Screen priority rank (1=highest, 2=second, 3=third)", str(min(idx, 3))))

        zone = _prompt("  Preferred seat zone (e.g. GOLD, PLATINUM)", "GOLD").upper()
        rows_raw = _prompt("  Preferred rows in order from best to fallback (comma-separated)", "I,H,J,G,K")
        rows_list = [r.strip().upper() for r in rows_raw.split(",") if r.strip()]
        s_min = int(_prompt("  Preferred seat number MIN", "15"))
        s_max = int(_prompt("  Preferred seat number MAX", "25"))
        c_row = _prompt("  Main/Center row letter", rows_list[0] if rows_list else "I").upper()
        c_seats_raw = _prompt("  Main/Center seat numbers (comma-separated)", "19,20")
        c_seats = [int(x.strip()) for x in c_seats_raw.split(",") if x.strip().isdigit()]

        prof_id = f"{parsed['code'].lower()}-screen-{idx}"
        screen_profiles[prof_id] = {
            "label": f"{t_name} - {screen_label}",
            "theatreCode": parsed["code"],
            "screenPattern": screen_pat or ".*",
            "zone": zone,
            "rows": rows_list,
            "seatRange": {"min": s_min, "max": s_max},
            "mainCenter": {"row": c_row, "seats": c_seats},
            "alternativeRange": {
                "rows": rows_list,
                "seatRange": {"min": max(1, s_min - 5), "max": s_max + 5},
            },
        }
        watch_entry = {
            "id": f"{parsed['code'].lower()}-{idx}",
            "enabled": True,
            "label": f"{movie_name} @ {t_name}",
            "theatreUrl": t_url,
            "theatre": {
                "code": parsed["code"],
                "slug": parsed["slug"],
                "name": t_name,
                "city": parsed["city"],
            },
            "dates": dates,
            "screenPriorities": [
                {
                    "rank": rank,
                    "tag": f"{t_name} {screen_label}",
                    "profile": prof_id,
                    "screenPattern": screen_pat or ".*",
                    "formatPattern": screen_pat or ".*",
                    "filterMode": "any",
                },
                {"rank": 4, "tag": f"{t_name} Other Screen"},
            ],
            "onlyAvailable": False,
            "alertOn": {"newDate": True, "newShowtime": True},
        }
        watches.append(watch_entry)
        idx += 1
        if not _prompt_yes_no("Add another theatre?", False):
            break

    if screen_profiles:
        prefs["screenProfiles"] = screen_profiles
    if watches:
        reqs["watches"] = watches

    save_configs(prefs, reqs)
    print("\n" + "=" * 62)
    print("  Saved preferences.json and requirements.json!")
    print("  Next steps:")
    print("    1. Test dry-run: python watch-bms.py --dry-run")
    print("    2. Start watcher: .\\start-bms-watcher.ps1   (or: python watch-bms.py)")
    print("=" * 62 + "\n")


WEB_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>BMS Watcher & Auto-Booker Setup</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }
  .wrap { max-width:900px; margin:0 auto; }
  h1 { margin:0 0 6px; color:#38bdf8; }
  p.sub { color:#94a3b8; margin:0 0 24px; }
  .card { background:#1e293b; border:1px solid #334155; border-radius:12px; padding:20px; margin-bottom:18px; }
  .card h2 { margin:0 0 14px; font-size:1.1rem; color:#f8fafc; border-bottom:1px solid #334155; padding-bottom:8px; }
  .grid { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  label { display:block; font-size:.82rem; color:#94a3b8; margin-bottom:4px; }
  input, select { width:100%; box-sizing:border-box; padding:8px 10px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:.92rem; }
  .row-actions { display:flex; gap:10px; margin-top:14px; flex-wrap:wrap; }
  button { cursor:pointer; border:none; border-radius:8px; padding:10px 16px; font-weight:600; font-size:.9rem; }
  .btn-primary { background:#38bdf8; color:#0f172a; }
  .btn-secondary { background:#334155; color:#f8fafc; }
  .btn-danger { background:#ef4444; color:#fff; padding:6px 10px; font-size:.8rem; }
  .theatre-box { background:#0f172a; border:1px solid #334155; border-radius:10px; padding:14px; margin-bottom:12px; }
  .status { margin-top:12px; padding:10px 14px; border-radius:8px; display:none; }
  .status.ok { display:block; background:#064e3b; color:#6ee7b7; }
  .status.err { display:block; background:#7f1d1d; color:#fca5a5; }
</style>
</head>
<body>
<div class="wrap">
  <h1>BookMyShow Watcher &amp; Auto-Booker Setup</h1>
  <p class="sub">Configure your private <code>preferences.json</code> &amp; <code>requirements.json</code> locally.</p>

  <div class="card">
    <h2>1. Contact Details (for BMS Checkout)</h2>
    <div class="grid">
      <div><label>Email</label><input id="email" type="email" placeholder="you@example.com"></div>
      <div><label>Mobile Number (10 digits)</label><input id="phone" type="text" placeholder="9876543210"></div>
    </div>
  </div>

  <div class="card">
    <h2>2. Notifications (Discord &amp; ntfy)</h2>
    <div class="grid">
      <div><label>Discord Webhook URL (optional)</label><input id="discordUrl" type="text" placeholder="https://discord.com/api/webhooks/..."></div>
      <div><label>ntfy Topic (subscribe in ntfy mobile app)</label><input id="ntfyTopic" type="text" placeholder="bms-alerts-1234"></div>
    </div>
    <div class="row-actions">
      <button class="btn-secondary" onclick="sendTest()">Send Test Alert</button>
    </div>
  </div>

  <div class="card">
    <h2>3. Movie, Dates &amp; Booking Rules</h2>
    <div class="grid">
      <div><label>Movie Name</label><input id="movieName" type="text" placeholder="Avengers: Doomsday"></div>
      <div><label>Search Keyword</label><input id="moviePattern" type="text" placeholder="Doomsday"></div>
      <div><label>Dates (YYYYMMDD comma or range)</label><input id="dates" type="text" placeholder="20261217-20261223"></div>
      <div><label>Primary Date (P1)</label><input id="primaryDate" type="text" placeholder="20261217"></div>
      <div><label>Seats to Book (1-6)</label><input id="seatCount" type="number" min="1" max="6" value="4"></div>
      <div><label>Max Simultaneous Chrome Holds (1-5)</label><input id="maxAuto" type="number" min="1" max="5" value="5"></div>
    </div>
  </div>

  <div class="card">
    <h2>4. Theatres &amp; Seat Preferences</h2>
    <div id="theatres"></div>
    <div class="row-actions">
      <button class="btn-secondary" onclick="addTheatre()">+ Add Theatre / Screen</button>
    </div>
  </div>

  <div class="row-actions">
    <button class="btn-primary" onclick="saveAll()">Save Configs</button>
  </div>
  <div id="status" class="status"></div>
</div>

<script>
let state = null;

function theatreHtml(i, w, p) {
  return `<div class="theatre-box" data-idx="${i}">
    <div class="grid">
      <div><label>BMS Theatre URL</label><input class="t-url" value="${w.theatreUrl || ''}" placeholder="https://in.bookmyshow.com/cinemas/HYD/.../buytickets/CODE/20261217"></div>
      <div><label>Theatre Name</label><input class="t-name" value="${(w.theatre && w.theatre.name) || ''}"></div>
      <div><label>Priority Rank (1=Top)</label><input class="t-rank" type="number" min="1" max="4" value="${(w.screenPriorities && w.screenPriorities[0] && w.screenPriorities[0].rank) || 1}"></div>
      <div><label>Screen / Format Regex</label><input class="t-pat" value="${(w.screenPriorities && w.screenPriorities[0] && w.screenPriorities[0].screenPattern) || '\\\\bSCREEN\\\\s*1\\\\b'}"></div>
      <div><label>Preferred Rows (best first)</label><input class="t-rows" value="${(p && p.rows ? p.rows.join(',') : 'I,H,J,G,K')}"></div>
      <div><label>Zone</label><input class="t-zone" value="${(p && p.zone) || 'GOLD'}"></div>
      <div><label>Seat Range Min</label><input class="t-min" type="number" value="${(p && p.seatRange && p.seatRange.min) || 15}"></div>
      <div><label>Seat Range Max</label><input class="t-max" type="number" value="${(p && p.seatRange && p.seatRange.max) || 25}"></div>
      <div><label>Main/Center Row</label><input class="t-crow" value="${(p && p.mainCenter && p.mainCenter.row) || 'I'}"></div>
      <div><label>Main/Center Seats</label><input class="t-cseats" value="${(p && p.mainCenter && p.mainCenter.seats ? p.mainCenter.seats.join(',') : '19,20')}"></div>
    </div>
    <div class="row-actions"><button class="btn-danger" onclick="this.closest('.theatre-box').remove()">Remove</button></div>
  </div>`;
}

function addTheatre(w = {}, p = {}) {
  const container = document.getElementById('theatres');
  const idx = container.children.length + 1;
  container.insertAdjacentHTML('beforeend', theatreHtml(idx, w, p));
}

async function init() {
  const r = await fetch('/api/config');
  state = await r.json();
  const { prefs, reqs } = state;
  document.getElementById('email').value = (prefs.contact && prefs.contact.email) || '';
  document.getElementById('phone').value = (prefs.contact && prefs.contact.phone) || '';
  const disc = (prefs.notifications && prefs.notifications.discord) || {};
  const ntfy = (prefs.notifications && prefs.notifications.ntfy) || {};
  document.getElementById('discordUrl').value = disc.webhookUrl || '';
  document.getElementById('ntfyTopic').value = ntfy.topic || '';
  document.getElementById('movieName').value = (reqs.movie && reqs.movie.name) || '';
  document.getElementById('moviePattern').value = (reqs.movie && reqs.movie.namePattern) || '';
  const allDates = (reqs.watches && reqs.watches[0] && reqs.watches[0].dates) || ['20261217'];
  document.getElementById('dates').value = allDates.join(',');
  document.getElementById('primaryDate').value = allDates[0] || '';
  document.getElementById('seatCount').value = (reqs.booking && reqs.booking.seatCount) || 4;
  document.getElementById('maxAuto').value = (reqs.booking && reqs.booking.maxAutoBookings) || 5;

  const profiles = prefs.screenProfiles || {};
  const watches = reqs.watches || [];
  if (watches.length) {
    watches.forEach(w => {
      const pid = w.screenPriorities && w.screenPriorities[0] && w.screenPriorities[0].profile;
      addTheatre(w, profiles[pid] || {});
    });
  } else {
    addTheatre();
  }
}

function buildPayload() {
  const boxes = Array.from(document.querySelectorAll('.theatre-box')).map(el => ({
    url: el.querySelector('.t-url').value.trim(),
    name: el.querySelector('.t-name').value.trim(),
    rank: parseInt(el.querySelector('.t-rank').value || '1', 10),
    pattern: el.querySelector('.t-pat').value.trim(),
    rows: el.querySelector('.t-rows').value.split(',').map(s => s.trim().toUpperCase()).filter(Boolean),
    zone: el.querySelector('.t-zone').value.trim().toUpperCase() || 'GOLD',
    min: parseInt(el.querySelector('.t-min').value || '15', 10),
    max: parseInt(el.querySelector('.t-max').value || '25', 10),
    crow: el.querySelector('.t-crow').value.trim().toUpperCase() || 'I',
    cseats: el.querySelector('.t-cseats').value.split(',').map(s => parseInt(s.trim(), 10)).filter(n => !isNaN(n)),
  }));
  return {
    email: document.getElementById('email').value.trim(),
    phone: document.getElementById('phone').value.trim(),
    discordUrl: document.getElementById('discordUrl').value.trim(),
    ntfyTopic: document.getElementById('ntfyTopic').value.trim(),
    movieName: document.getElementById('movieName').value.trim(),
    moviePattern: document.getElementById('moviePattern').value.trim(),
    dates: document.getElementById('dates').value.trim(),
    primaryDate: document.getElementById('primaryDate').value.trim(),
    seatCount: parseInt(document.getElementById('seatCount').value || '4', 10),
    maxAuto: parseInt(document.getElementById('maxAuto').value || '5', 10),
    theatres: boxes,
  };
}

function showStatus(msg, ok) {
  const s = document.getElementById('status');
  s.textContent = msg;
  s.className = 'status ' + (ok ? 'ok' : 'err');
}

async function saveAll() {
  const r = await fetch('/api/save', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(buildPayload()) });
  const data = await r.json();
  showStatus(data.message, data.ok);
}

async function sendTest() {
  const r = await fetch('/api/test', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(buildPayload()) });
  const data = await r.json();
  showStatus('Test Alert -> Discord: ' + data.discord + ' | ntfy: ' + data.ntfy, data.discord || data.ntfy);
}

init();
</script>
</body>
</html>
"""


def apply_web_payload(payload: dict) -> tuple[dict, dict]:
    prefs, reqs = load_defaults()
    prefs["contact"] = {"email": payload.get("email", ""), "phone": payload.get("phone", "")}
    notif = prefs.setdefault("notifications", {})
    d_url = payload.get("discordUrl", "").strip()
    n_topic = payload.get("ntfyTopic", "").strip()
    notif["discord"] = {
        "enabled": bool(d_url),
        "webhookUrl": d_url,
        "mentionEveryone": True,
        "mentionOnTiers": [1, 2],
    }
    notif["ntfy"] = {
        "enabled": bool(n_topic),
        "server": "https://ntfy.sh",
        "topic": n_topic,
        "token": "",
    }

    movie_name = payload.get("movieName") or "Movie Name"
    movie_pat = payload.get("moviePattern") or movie_name.split(":")[0].strip()
    reqs["movie"] = {"name": movie_name, "namePattern": movie_pat}
    booking = reqs.setdefault("booking", {})
    booking["seatCount"] = max(1, min(6, int(payload.get("seatCount", 4))))
    booking["maxAutoBookings"] = max(1, min(5, int(payload.get("maxAuto", 5))))

    dates = expand_dates_input(payload.get("dates", "")) or [datetime.now().strftime("%Y%m%d")]
    primary = payload.get("primaryDate", "").strip() or dates[0]
    reqs["datePriority"] = {d: (1 if d == primary else 2) for d in dates}

    profiles = {}
    watches = []
    for idx, t in enumerate(payload.get("theatres") or [], start=1):
        parsed = parse_bms_theatre_url(t.get("url", ""))
        if not parsed:
            continue
        t_name = t.get("name") or parsed["name"]
        pid = f"{parsed['code'].lower()}-screen-{idx}"
        rows = t.get("rows") or ["I", "H", "J", "G", "K"]
        smin, smax = int(t.get("min", 15)), int(t.get("max", 25))
        profiles[pid] = {
            "label": f"{t_name} Screen {idx}",
            "theatreCode": parsed["code"],
            "screenPattern": t.get("pattern") or ".*",
            "zone": t.get("zone") or "GOLD",
            "rows": rows,
            "seatRange": {"min": smin, "max": smax},
            "mainCenter": {"row": t.get("crow") or rows[0], "seats": t.get("cseats") or [19, 20]},
            "alternativeRange": {"rows": rows, "seatRange": {"min": max(1, smin - 5), "max": smax + 5}},
        }
        watches.append({
            "id": f"{parsed['code'].lower()}-{idx}",
            "enabled": True,
            "label": f"{movie_name} @ {t_name}",
            "theatreUrl": t.get("url"),
            "theatre": {
                "code": parsed["code"],
                "slug": parsed["slug"],
                "name": t_name,
                "city": parsed["city"],
            },
            "dates": dates,
            "screenPriorities": [
                {
                    "rank": int(t.get("rank", idx)),
                    "tag": f"{t_name} Screen {idx}",
                    "profile": pid,
                    "screenPattern": t.get("pattern") or ".*",
                    "formatPattern": t.get("pattern") or ".*",
                    "filterMode": "any",
                },
                {"rank": 4, "tag": f"{t_name} Other Screen"},
            ],
            "onlyAvailable": False,
            "alertOn": {"newDate": True, "newShowtime": True},
        })

    if profiles:
        prefs["screenProfiles"] = profiles
    if watches:
        reqs["watches"] = watches
    return prefs, reqs


class SetupHandler(BaseHTTPRequestHandler):
    def _send_json(self, obj: dict, code: int = 200):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/":
            raw = WEB_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif self.path == "/api/config":
            prefs, reqs = load_defaults()
            self._send_json({"prefs": prefs, "reqs": reqs})
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if self.path == "/api/save":
            prefs, reqs = apply_web_payload(body)
            save_configs(prefs, reqs)
            self._send_json({"ok": True, "message": "Saved preferences.json & requirements.json! You can close this tab and run the watcher."})
        elif self.path == "/api/test":
            prefs, _ = apply_web_payload(body)
            res = send_test_alert(prefs)
            self._send_json(res)
        else:
            self.send_error(404)


def run_web_ui(port: int = 8765):
    server = HTTPServer(("127.0.0.1", port), SetupHandler)
    url = f"http://127.0.0.1:{port}"
    print(f"Setup Web UI running at {url} (Press Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nSetup Web UI stopped.")
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BMS Watcher & Auto-Booker Setup")
    parser.add_argument("--web", action="store_true", help="Launch local Web UI configurator")
    parser.add_argument("--port", type=int, default=8765, help="Port for Web UI (default: 8765)")
    args = parser.parse_args()
    if args.web:
        run_web_ui(args.port)
    else:
        run_cli_wizard()
