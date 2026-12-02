#!/usr/bin/env python3
"""
bms_core.py — Shared configuration, priority/timing ranking, and notification
helpers for watch-bms.py and book-seats.py.

Supports the universal 2-file architecture:
  - preferences.json : personal seat map, show timing priority, contact, notifications
  - requirements.json: per-movie theatres, dates, screen priorities, ticket count
Also remains backward-compatible with a single legacy bms.config.json.
"""

import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
from datetime import datetime
from pathlib import Path

import requests

BMS_BASE = "https://in.bookmyshow.com"
HARD_MAX_DATES = 10

TIER_LABELS = {
    1: "P1 - TOP TARGET (PRIMARY DATE)",
    2: "P2 - TOP SCREEN",
    3: "P3 - SECONDARY SCREEN",
    4: "P4 - OTHER SCREEN",
}
TIER_COLORS = {
    1: 16724787,  # bright red-orange
    2: 16753920,  # gold/amber
    3: 3447003,   # blue
    4: 9807270,   # muted grey
}


def load_json_file(path: str | Path) -> dict:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {p}")
    with p.open(encoding="utf-8") as f:
        return json.load(f)


def load_universal_config(
    requirements_path: str | Path = "requirements.json",
    preferences_path: str | Path = "preferences.json",
    legacy_config_path: str | Path | None = None,
) -> tuple[dict, dict, dict]:
    """
    Returns (merged_cfg, requirements, preferences).
    If legacy_config_path is provided (or requirements.json doesn't exist),
    falls back cleanly while still loading preferences.json if present.
    """
    prefs: dict = {}
    pref_p = Path(preferences_path)
    if pref_p.exists():
        prefs = load_json_file(pref_p)

    req: dict = {}
    if legacy_config_path and Path(legacy_config_path).exists():
        req = load_json_file(legacy_config_path)
    elif Path(requirements_path).exists():
        req = load_json_file(requirements_path)
    elif Path("bms.config.json").exists():
        req = load_json_file("bms.config.json")
    else:
        raise FileNotFoundError(
            f"Neither {requirements_path} nor bms.config.json was found."
        )

    watcher_sec = req.get("watcher") or {}
    movie_sec = req.get("movie") or {}
    notif_sec = prefs.get("notifications") or {}

    merged = {
        "movieName": movie_sec.get("name") or req.get("movieName") or "",
        "movieNamePattern": (
            movie_sec.get("namePattern")
            or req.get("movieNamePattern")
            or ""
        ),
        "maxDates": watcher_sec.get("maxDates", req.get("maxDates", 7)),
        "pollIntervalSeconds": watcher_sec.get(
            "pollIntervalSeconds", req.get("pollIntervalSeconds", 240)
        ),
        "adaptivePolling": watcher_sec.get("adaptivePolling") or {},
        "seatMonitor": watcher_sec.get("seatMonitor") or req.get("seatMonitor") or {},
        "openPageOnMatch": watcher_sec.get(
            "openPageOnMatch", req.get("openPageOnMatch", False)
        ),
        "stopAfterFirstAlert": watcher_sec.get(
            "stopAfterFirstAlert", req.get("stopAfterFirstAlert", False)
        ),
        "stateFile": watcher_sec.get(
            "stateFile", req.get("stateFile", "./.state/bms-state.json")
        ),
        "logFile": watcher_sec.get(
            "logFile", req.get("logFile", "./logs/bms.log")
        ),
        "datePriority": req.get("datePriority") or {},
        "watches": req.get("watches") or [],
        "booking": req.get("booking") or {},
        "contact": prefs.get("contact") or {
            "email": (req.get("booking") or {}).get("email", ""),
            "phone": (req.get("booking") or {}).get("phone", ""),
        },
        "contacts": prefs.get("contacts") or [],
        "browser": prefs.get("browser") or {},
        "ntfy": notif_sec.get("ntfy") or req.get("ntfy") or {},
        "discord": notif_sec.get("discord") or req.get("discord") or {},
        "showTimingPriority": prefs.get("showTimingPriority") or [],
        "seatSelectionStrategy": prefs.get("seatSelectionStrategy") or {},
        "screenProfiles": prefs.get("screenProfiles") or {},
    }
    return merged, req, prefs


def parse_showtime_minutes(time_str: str) -> int | None:
    """Parse BMS showtime like '07:15 PM', '19:15', '10:30 AM' into minutes since midnight."""
    if not time_str:
        return None
    s = time_str.strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.hour * 60 + dt.minute
        except ValueError:
            continue
    return None


def _hhmm_to_minutes(hhmm: str) -> int:
    parts = hhmm.strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])


def get_timing_rank(time_str: str, timing_rules: list[dict]) -> tuple[int, str]:
    """Return (rank, label) for a showtime based on preferences.showTimingPriority."""
    mins = parse_showtime_minutes(time_str)
    if mins is None or not timing_rules:
        return 99, "Any Time"

    for idx, rule in enumerate(sorted(timing_rules, key=lambda r: int(r.get("rank", 99)))):
        try:
            start_m = _hhmm_to_minutes(rule["start"])
            end_m = _hhmm_to_minutes(rule["end"])
            if start_m <= mins <= end_m:
                return int(rule.get("rank", idx + 1)), rule.get("label", f"Slot {idx + 1}")
        except Exception:
            continue
    return 99, "Other Time"


def match_screen_profile(
    theatre_code: str,
    screen: str,
    dimension: str,
    attr: str,
    screen_profiles: dict,
    explicit_profile_id: str | None = None,
) -> tuple[str | None, dict | None]:
    """Find the matching screen profile in preferences.screenProfiles."""
    if explicit_profile_id and explicit_profile_id in screen_profiles:
        return explicit_profile_id, screen_profiles[explicit_profile_id]

    haystack = f"{screen} | {dimension} | {attr}"
    t_code = (theatre_code or "").upper()
    for pid, prof in screen_profiles.items():
        prof_theatre = (prof.get("theatreCode") or "").upper()
        if prof_theatre and t_code and prof_theatre != t_code:
            continue
        pat = (prof.get("screenPattern") or "").strip()
        if pat and re.search(pat, haystack, re.IGNORECASE):
            return pid, prof
    return None, None


def build_theatre_url(theatre: dict, date: str) -> str:
    return (
        f"{BMS_BASE}/cinemas/{theatre['city']}/{theatre['slug']}"
        f"/buytickets/{theatre['code']}/{date}"
    )


def send_ntfy(
    cfg: dict,
    title: str,
    body: str,
    url: str = "",
    priority: str = "urgent",
    tags: str = "movie_camera,ticket",
    log: logging.Logger | None = None,
    file_path: str | Path | None = None,
) -> bool:
    ntfy = cfg.get("ntfy", {})
    if not ntfy.get("enabled"):
        return False

    server = ntfy["server"].rstrip("/")
    endpoint = f"{server}/{ntfy['topic']}"
    safe_title = title.encode("latin-1", errors="ignore").decode("latin-1").strip()
    headers = {
        "Title": safe_title or "BMS Show Alert",
        "Priority": priority,
        "Tags": tags,
    }
    if ntfy.get("token"):
        headers["Authorization"] = f"Bearer {ntfy['token']}"
    if url:
        headers["Click"] = url

    try:
        fp = Path(file_path) if file_path else None
        if fp and fp.exists():
            # Send image attachment directly so iOS/Android ntfy displays the QR inline
            img_headers = dict(headers)
            img_headers["Filename"] = fp.name
            safe_msg = body.replace("\n", " | ")[:300].encode("latin-1", errors="ignore").decode("latin-1").strip()
            if safe_msg:
                img_headers["Message"] = safe_msg
            resp = requests.put(endpoint, data=fp.read_bytes(), headers=img_headers, timeout=20)
        else:
            resp = requests.post(endpoint, data=body.encode("utf-8"), headers=headers, timeout=15)
        resp.raise_for_status()
        if log:
            log.info(f"ntfy sent -> {endpoint} | {safe_title}" + (f" + {fp.name}" if fp and fp.exists() else ""))
        return True
    except Exception as e:
        if log:
            log.warning(f"ntfy FAILED: {e}")
        return False


def send_discord_embeds(
    cfg: dict,
    content: str,
    embeds: list[dict],
    allow_everyone: bool = True,
    username: str = "BMS Show Watcher",
    log: logging.Logger | None = None,
    file_path: str | Path | None = None,
) -> bool:
    discord = cfg.get("discord", {})
    if not discord.get("enabled"):
        return False

    webhook_url = (discord.get("webhookUrl") or "").strip()
    if not webhook_url:
        if log:
            log.warning("Discord enabled but webhookUrl is empty")
        return False

    mention = "@everyone " if (allow_everyone and discord.get("mentionEveryone", True)) else ""
    payload = {
        "username": username,
        "content": f"{mention}{content}"[:2000],
        "allowed_mentions": {"parse": ["everyone"]} if mention else {"parse": []},
        "embeds": embeds[:10],
    }

    try:
        fp = Path(file_path) if file_path else None
        if fp and fp.exists():
            with fp.open("rb") as f:
                resp = requests.post(
                    webhook_url,
                    data={"payload_json": json.dumps(payload)},
                    files={"file": (fp.name, f, "image/png")},
                    timeout=20,
                )
        else:
            resp = requests.post(webhook_url, json=payload, timeout=15)
        resp.raise_for_status()
        if log:
            log.info(f"Discord sent | {len(embeds)} embed(s)" + (f" + {fp.name}" if fp and fp.exists() else ""))
        return True
    except Exception as e:
        if log:
            log.warning(f"Discord FAILED: {e}")
        return False


# ── Efficiency Helpers (Rotating Logs, Keep-Awake, Asset Blocking, Adaptive Poll) ──
AD_ANALYTICS_DOMAINS = (
    "doubleclick.net",
    "google-analytics.com",
    "googletagmanager.com",
    "adservice.google.",
    "googlesyndication.com",
    "clickstream-in.bookmyshow.com",
    "facebook.net",
    "connect.facebook.net",
)


class SafeRotatingFileHandler(RotatingFileHandler):
    """Windows/OneDrive-safe rotating handler that falls back to copy+truncate on PermissionError."""

    def doRollover(self):
        try:
            super().doRollover()
        except PermissionError:
            if self.stream:
                self.stream.close()
                self.stream = None
            try:
                import shutil
                dfn = self.rotation_filename(f"{self.baseFilename}.1")
                shutil.copyfile(self.baseFilename, dfn)
                with open(self.baseFilename, "w", encoding=self.encoding or "utf-8"):
                    pass
            except Exception:
                pass
            if not self.delay:
                self.stream = self._open()


def setup_rotating_logger(name: str, log_file: str | Path, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 3) -> logging.Logger:
    import sys
    lp = Path(log_file)
    lp.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            SafeRotatingFileHandler(lp, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"),
        ],
    )
    return logging.getLogger(name)


def prevent_windows_sleep(enable: bool) -> None:
    """Keep Windows awake while the watcher is running (ES_CONTINUOUS | ES_SYSTEM_REQUIRED)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


def get_adaptive_poll_interval(cfg: dict, now_hour: int | None = None) -> int:
    """Return peak vs off-peak polling interval when adaptivePolling.enabled is true."""
    base = int(cfg.get("pollIntervalSeconds", 240))
    ap = cfg.get("adaptivePolling") or {}
    if not ap.get("enabled"):
        return base
    hour = datetime.now().hour if now_hour is None else now_hour
    peak_start = int(ap.get("peakStartHour", 7))
    peak_end = int(ap.get("peakEndHour", 23))
    if peak_start <= hour <= peak_end:
        return int(ap.get("peakIntervalSeconds", base))
    return int(ap.get("offPeakIntervalSeconds", max(base, 300)))


async def install_asset_blocker(ctx, block_styles_and_images: bool = True) -> None:
    """Abort heavy/ad requests to speed up page loads and cut RAM/bandwidth."""
    blocked_types = {"media", "font"}
    if block_styles_and_images:
        blocked_types.update({"image", "stylesheet"})

    async def _route_handler(route):
        req = route.request
        url_l = req.url.lower()
        if req.resource_type in blocked_types or any(dom in url_l for dom in AD_ANALYTICS_DOMAINS):
            await route.abort()
        else:
            await route.continue_()

    await ctx.route("**/*", _route_handler)
