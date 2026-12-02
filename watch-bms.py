#!/usr/bin/env python3
"""
watch-bms.py — Universal BookMyShow show watcher using Playwright + stealth.
Monitors one or more theatres (each with multiple dates checked concurrently)
for new shows of any target movie, ranks matches by configured screen & date
priority, and sends instant notifications via Discord and/or ntfy.

Usage:
  python watch-bms.py                           # uses bms.config.json
  python watch-bms.py --config my.config.json   # custom config
  python watch-bms.py --dry-run                 # one poll, no notifications, no state save
  python watch-bms.py --test-discord            # send a test Discord alert and exit
  python watch-bms.py --test-ntfy               # send a test ntfy alert and exit
  python watch-bms.py --test-notify             # test all enabled channels and exit
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import re
import signal
import sys
import webbrowser
from datetime import datetime
from pathlib import Path

import requests
from playwright.async_api import async_playwright, TimeoutError as PWTimeout
from playwright_stealth import Stealth

from bms_core import (
    BMS_BASE,
    HARD_MAX_DATES,
    TIER_COLORS,
    TIER_LABELS,
    get_adaptive_poll_interval,
    get_timing_rank,
    install_asset_blocker,
    load_universal_config,
    prevent_windows_sleep,
    setup_rotating_logger,
)

MAX_CONCURRENT_TABS = 5

# ── CLI args ───────────────────────────────────────────────────────────────────
parser = argparse.ArgumentParser(description="Universal BookMyShow show watcher & auto-booker")
parser.add_argument("--requirements", default="requirements.json", help="Path to movie requirements JSON")
parser.add_argument("--preferences", default="preferences.json", help="Path to personal preferences JSON")
parser.add_argument("--config", help="Optional legacy single-file config JSON (e.g. bms.config.json)")
parser.add_argument("--dates", nargs="+", help="Optional override list of YYYYMMDD dates for all watches")
parser.add_argument("--dry-run", action="store_true", help="One poll only — no notifications / no state save / no booking")
parser.add_argument("--no-book", action="store_true", help="Disable auto-booking even if enabled in requirements.json")
parser.add_argument("--reset-bookings", action="store_true", help="Clear saved bookedSessions hold history on startup")
parser.add_argument("--test-ntfy", action="store_true", help="Send a test ntfy notification and exit")
parser.add_argument("--test-discord", action="store_true", help="Send a test Discord notification and exit")
parser.add_argument("--test-notify", action="store_true", help="Send a test notification to all enabled channels and exit")
args = parser.parse_args()

# ── Load universal config ──────────────────────────────────────────────────────

try:
    cfg, _, _ = load_universal_config(args.requirements, args.preferences, args.config)
except FileNotFoundError as exc:
    sys.exit(str(exc))
config_path = Path(args.config or args.requirements)

# ── Logging ────────────────────────────────────────────────────────────────────
log = setup_rotating_logger("bms-watcher", cfg.get("logFile", "./logs/bms.log"))

DATE_PRIORITY_MAP: dict[str, int] = {
    str(k): int(v) for k, v in (cfg.get("datePriority") or {}).items()
}


def compile_priority_rules(raw_rules: list[dict] | None) -> list[dict]:
    compiled = []
    for idx, r in enumerate(raw_rules or []):
        sp = (r.get("screenPattern") or "").strip()
        fp = (r.get("formatPattern") or "").strip()
        compiled.append({
            "rank": int(r.get("rank", idx + 1)),
            "tag": r.get("tag") or f"Priority {idx + 1}",
            "profile": r.get("profile"),
            "screen_re": re.compile(sp, re.IGNORECASE) if sp else None,
            "format_re": re.compile(fp, re.IGNORECASE) if fp else None,
            "filterMode": (r.get("filterMode") or "all").lower(),
        })
    compiled.sort(key=lambda x: x["rank"])
    return compiled


def resolve_single_watch(raw: dict, global_cfg: dict, cli_dates: list[str] | None, index: int) -> dict:
    """Resolve theatre details, validated dates (up to maxDates), and optional screen/format filters."""
    theatre = dict(raw.get("theatre", {}))
    raw_dates = list(cli_dates) if cli_dates else list(raw.get("dates") or global_cfg.get("dates") or [])
    theatre_url = (raw.get("theatreUrl") or "").strip()

    if theatre_url:
        m = re.search(
            r"/cinemas/([^/]+)/([^/]+)/buytickets/([^/]+)(?:/(\d{8}))?",
            theatre_url,
            re.IGNORECASE,
        )
        if m:
            theatre.setdefault("city", m.group(1))
            theatre.setdefault("slug", m.group(2))
            theatre.setdefault("code", m.group(3))
            if not raw_dates and m.group(4):
                raw_dates = [m.group(4)]

    if not theatre.get("slug") and theatre.get("name"):
        theatre["slug"] = re.sub(r"[^a-z0-9]+", "-", theatre["name"].lower()).strip("-")

    missing = [k for k in ("city", "slug", "code") if not theatre.get(k)]
    if missing:
        sys.exit(f"Watch #{index + 1}: missing theatre fields {missing} in {config_path}")

    theatre.setdefault("name", theatre["slug"].replace("-", " ").title())
    watch_id = str(raw.get("id") or f"{theatre['code']}-{index + 1}")

    dates: list[str] = []
    for d in raw_dates:
        d_str = str(d).strip()
        if not re.fullmatch(r"\d{8}", d_str):
            sys.exit(f"Watch '{watch_id}': invalid date '{d_str}' in {config_path}; expected YYYYMMDD")
        if d_str not in dates:
            dates.append(d_str)

    if not dates:
        sys.exit(f"Watch '{watch_id}': no dates specified in {config_path}")

    cfg_max = int(raw.get("maxDates", global_cfg.get("maxDates", HARD_MAX_DATES)))
    max_dates = max(1, min(cfg_max, HARD_MAX_DATES))
    if len(dates) > max_dates:
        log.warning(
            f"Watch '{watch_id}': {len(dates)} dates exceeds maxDates={max_dates}; "
            f"checking first {max_dates}: {', '.join(dates[:max_dates])}"
        )
        dates = dates[:max_dates]

    movie_pattern = (raw.get("movieNamePattern") or global_cfg.get("movieNamePattern") or "").strip()
    if not movie_pattern:
        sys.exit(f"Watch '{watch_id}': missing movieNamePattern in {config_path}")

    priority_rules = compile_priority_rules(raw.get("screenPriorities"))
    top_screen_rank = priority_rules[0]["rank"] if priority_rules else 99

    return {
        "id": watch_id,
        "enabled": bool(raw.get("enabled", True)),
        "label": raw.get("label") or f"{movie_pattern} @ {theatre['name']}",
        "movieNamePattern": movie_pattern,
        "theatre": theatre,
        "dates": dates,
        "screenPattern": (raw.get("screenPattern") or "").strip(),
        "formatPattern": (raw.get("formatPattern") or "").strip(),
        "filterMode": (raw.get("filterMode") or "all").lower(),
        "priorityRules": priority_rules,
        "topScreenRank": top_screen_rank,
        "onlyAvailable": bool(raw.get("onlyAvailable", global_cfg.get("onlyAvailable", False))),
        "alertOn": raw.get("alertOn") or global_cfg.get("alertOn") or {"newDate": True, "newShowtime": True},
    }


def resolve_watches(config: dict, cli_dates: list[str] | None) -> list[dict]:
    """Support either `watches: [...]` or legacy single-target top-level config."""
    raw_list = config.get("watches")
    if isinstance(raw_list, list) and len(raw_list) > 0:
        resolved = [resolve_single_watch(item, config, cli_dates, idx) for idx, item in enumerate(raw_list)]
    else:
        resolved = [resolve_single_watch(config, config, cli_dates, 0)]

    active = [w for w in resolved if w["enabled"]]
    if not active:
        sys.exit(f"No enabled watches found in {config_path}")
    return active


WATCHES = resolve_watches(cfg, args.dates)

# ── State ──────────────────────────────────────────────────────────────────────
state_path = Path(cfg.get("stateFile", "./.state/bms-state.json"))


def load_state() -> dict:
    """
    State shape:
      { "seenShows": { "<watch_id>": { "YYYYMMDD": { "<session_key>": { ... } } } } }
    Automatically migrates legacy top-level YYYYMMDD date keys into WATCHES[0]["id"].
    """
    if state_path.exists():
        with state_path.open(encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("seenShows"), dict):
                seen = data["seenShows"]
                legacy_dates = [k for k in list(seen.keys()) if re.fullmatch(r"\d{8}", str(k))]
                if legacy_dates:
                    first_id = WATCHES[0]["id"]
                    seen.setdefault(first_id, {})
                    for dk in legacy_dates:
                        seen[first_id].setdefault(dk, seen.pop(dk))
                return data
    return {"seenShows": {}}


def save_state(state: dict):
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with state_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# ── Priority classification ────────────────────────────────────────────────────
def classify_show(watch: dict, date: str, show: dict) -> tuple[int, int, int, str, str | None]:
    """
    Compute (tier, date_rank, screen_rank, screen_tag, profile_id) for a show:
      - tier 1: Primary date (date_rank == 1) + top screen (screen_rank in 1..2)
      - tier 2: Weekend/secondary date (date_rank >= 2) + top screen (screen_rank in 1..2)
      - tier 3: Secondary screen (screen_rank == 3)
      - tier 4: Remaining screens (screen_rank >= 4)
    """
    date_rank = DATE_PRIORITY_MAP.get(date, 3)

    screen_rank = 4
    screen_tag = watch["label"]
    profile_id = None
    for rule in watch["priorityRules"]:
        if matches_show_filters(
            show["movie"],
            show["dimension"],
            show["screen"],
            show["attr"],
            rule["screen_re"],
            rule["format_re"],
            rule["filterMode"],
        ):
            screen_rank = rule["rank"]
            screen_tag = rule["tag"]
            profile_id = rule.get("profile")
            break

    if screen_rank <= 2:
        tier = 1 if date_rank == 1 else 2
    elif screen_rank == 3:
        tier = 3
    else:
        tier = 4

    return tier, date_rank, screen_rank, screen_tag, profile_id


# ── URL builder ────────────────────────────────────────────────────────────────
def build_url(theatre: dict, date: str) -> str:
    return (
        f"{BMS_BASE}/cinemas/{theatre['city']}/{theatre['slug']}"
        f"/buytickets/{theatre['code']}/{date}"
    )


# ── Notifications (Discord + ntfy) ─────────────────────────────────────────────
def send_ntfy(title: str, body: str, url: str = "", priority: str = "urgent") -> bool:
    ntfy = cfg.get("ntfy", {})
    if not ntfy.get("enabled"):
        return False

    server = ntfy["server"].rstrip("/")
    endpoint = f"{server}/{ntfy['topic']}"
    safe_title = title.encode("latin-1", errors="ignore").decode("latin-1").strip()
    headers = {
        "Title": safe_title or "BMS Show Alert",
        "Priority": priority,
        "Tags": "movie_camera,ticket",
    }
    if ntfy.get("token"):
        headers["Authorization"] = f"Bearer {ntfy['token']}"
    if url:
        headers["Click"] = url

    try:
        resp = requests.post(endpoint, data=body.encode("utf-8"), headers=headers, timeout=15)
        resp.raise_for_status()
        log.info(f"ntfy sent -> {endpoint} | {safe_title}")
        return True
    except Exception as e:
        log.warning(f"ntfy FAILED: {e}")
        return False


def send_discord_embeds(content: str, embeds: list[dict], allow_everyone: bool = True) -> bool:
    discord = cfg.get("discord", {})
    if not discord.get("enabled"):
        return False

    webhook_url = (discord.get("webhookUrl") or "").strip()
    if not webhook_url:
        log.warning("Discord enabled but webhookUrl is empty — paste your webhook URL in bms.config.json")
        return False

    mention = "@everyone " if (allow_everyone and discord.get("mentionEveryone", True)) else ""
    payload = {
        "username": "BMS Show Watcher",
        "content": f"{mention}{content}"[:2000],
        "allowed_mentions": {"parse": ["everyone"]} if mention else {"parse": []},
        "embeds": embeds[:10],
    }

    try:
        resp = requests.post(webhook_url, json=payload, timeout=15)
        resp.raise_for_status()
        log.info(f"Discord sent | {len(embeds)} embed(s)")
        return True
    except Exception as e:
        log.warning(f"Discord FAILED: {e}")
        return False


def send_discord(title: str, body: str, url: str = "", footer: str = "", color: int = 15158332) -> bool:
    content = f"**{title}**" + (f"\n{url}" if url else "")
    embed = {
        "title": title[:256],
        "description": body[:4096],
        "url": url or None,
        "color": color,
        "footer": {"text": footer or WATCHES[0]["theatre"]["name"]},
    }
    return send_discord_embeds(content, [embed])


def notify_all(title: str, body: str, url: str = "", footer: str = "") -> bool:
    results = []
    if cfg.get("discord", {}).get("enabled"):
        results.append(send_discord(title, body, url, footer=footer))
    if cfg.get("ntfy", {}).get("enabled"):
        results.append(send_ntfy(title, body, url))
    return any(results)


def notify_updates(updates: list[dict]) -> bool:
    """
    Send priority-ordered alerts across all watches/dates that gained new shows.
    Each update item: { watch, date, fmt_date, verb, alert_shows, bms_url, best_tier, best_date_rank, best_screen_rank }.
    """
    if not updates:
        return False

    # Sort updates strictly by (best_tier, best_date_rank, best_screen_rank)
    sorted_updates = sorted(
        updates,
        key=lambda u: (u["best_tier"], u["best_date_rank"], u["best_screen_rank"]),
    )

    best_tier = sorted_updates[0]["best_tier"]
    mention_tiers = set(cfg.get("discord", {}).get("mentionOnTiers") or [1, 2])
    allow_everyone = best_tier in mention_tiers
    ntfy_priority = "urgent" if best_tier <= 2 else "high"

    total_new = sum(len(u["alert_shows"]) for u in sorted_updates)
    primary_url = sorted_updates[0]["bms_url"]
    tier_badge = TIER_LABELS.get(best_tier, f"P{best_tier}")

    if len(sorted_updates) == 1:
        u = sorted_updates[0]
        w = u["watch"]
        title = f"[{tier_badge}] {u['verb']}: {w['theatre']['name']} ({u['fmt_date']})"
        lines = "\n".join(f"+ [P{s['tier']}] {format_show_line(s)}" for s in u["alert_shows"])
        body = f"{u['fmt_date']} ({len(u['alert_shows'])} new)\n{lines}"
        results = []
        if cfg.get("discord", {}).get("enabled"):
            embed = {
                "title": title[:256],
                "description": body[:4096],
                "url": u["bms_url"],
                "color": TIER_COLORS.get(best_tier, 15158332),
                "footer": {"text": f"{w['theatre']['name']} ({w['theatre']['code']})"},
            }
            results.append(
                send_discord_embeds(f"**{title}**\n{u['bms_url']}", [embed], allow_everyone=allow_everyone)
            )
        if cfg.get("ntfy", {}).get("enabled"):
            results.append(send_ntfy(title, body, u["bms_url"], priority=ntfy_priority))
        return any(results)

    title = f"[{tier_badge}] {total_new} NEW SHOW(S) across {len(sorted_updates)} slot(s)"
    discord_embeds = []
    ntfy_sections = []
    for u in sorted_updates:
        w = u["watch"]
        u_badge = TIER_LABELS.get(u["best_tier"], f"P{u['best_tier']}")
        lines = "\n".join(f"+ [P{s['tier']}] {format_show_line(s)}" for s in u["alert_shows"])
        discord_embeds.append({
            "title": f"[{u_badge}] {w['theatre']['name']} — {u['fmt_date']} ({len(u['alert_shows'])} new)"[:256],
            "description": lines[:4096],
            "url": u["bms_url"],
            "color": TIER_COLORS.get(u["best_tier"], 15158332),
            "footer": {"text": f"{w['theatre']['name']} ({w['theatre']['code']})"},
        })
        ntfy_sections.append(f"[{u_badge} | {w['theatre']['name']} | {u['fmt_date']}]\n{lines}")

    results = []
    if cfg.get("discord", {}).get("enabled"):
        for idx in range(0, len(discord_embeds), 10):
            batch = discord_embeds[idx : idx + 10]
            content = f"**{title}**\n{primary_url}" if idx == 0 else f"**{title} (cont.)**"
            results.append(send_discord_embeds(content, batch, allow_everyone=(idx == 0 and allow_everyone)))
    if cfg.get("ntfy", {}).get("enabled"):
        results.append(send_ntfy(title, "\n\n".join(ntfy_sections), primary_url, priority=ntfy_priority))
    return any(results)


# ── BMS HTML parser ────────────────────────────────────────────────────────────
def extract_json_array_after(text: str, start_idx: int) -> str | None:
    """Extract a balanced [...] JSON array starting at or after start_idx."""
    arr_start = text.find("[", start_idx)
    if arr_start == -1:
        return None
    depth = 0
    in_str = False
    escape = False
    for pos in range(arr_start, len(text)):
        ch = text[pos]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return text[arr_start : pos + 1]
    return None


def matches_show_filters(
    ce_name: str,
    dimension: str,
    screen: str,
    attr: str,
    screen_re: re.Pattern | None,
    format_re: re.Pattern | None,
    filter_mode: str,
) -> bool:
    """Check optional screenPattern / formatPattern filters."""
    if not screen_re and not format_re:
        return True

    format_haystack = f"{ce_name} | {dimension} | {attr}"
    checks = []
    if screen_re:
        checks.append(bool(screen_re.search(screen)))
    if format_re:
        checks.append(bool(format_re.search(format_haystack)))

    if filter_mode == "any":
        return any(checks)
    return all(checks)


def parse_shows(html: str, watch: dict, target_date: str) -> list[dict]:
    """
    Parse showtimes from BMS HTML for `watch` on `target_date`, applying
    `movieNamePattern`, optional `screenPattern` / `formatPattern`, and
    attaching priority classification metadata.
    """
    movie_pattern = watch["movieNamePattern"]
    if movie_pattern.lower() not in html.lower():
        return []

    shows: list[dict] = []
    seen_keys: set[str] = set()
    pattern_re = re.compile(movie_pattern, re.IGNORECASE)
    screen_re = re.compile(watch["screenPattern"], re.IGNORECASE) if watch["screenPattern"] else None
    format_re = re.compile(watch["formatPattern"], re.IGNORECASE) if watch["formatPattern"] else None
    filter_mode = watch["filterMode"]
    only_available = watch["onlyAvailable"]

    # Strategy 1: parse the embedded `"Event":[...]` JSON array
    for m in re.finditer(r'"Event"\s*:\s*\[\s*\{', html):
        raw_array = extract_json_array_after(html, m.start())
        if not raw_array:
            continue
        try:
            events = json.loads(raw_array)
        except json.JSONDecodeError:
            continue

        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_title = ev.get("EventTitle") or ""
            for ce in ev.get("ChildEvents") or []:
                ce_name = ce.get("EventName") or ev_title
                if not (pattern_re.search(ev_title) or pattern_re.search(ce_name)):
                    continue

                dimension = ce.get("EventDimension") or "2D"
                for st in ce.get("ShowTimes") or []:
                    show_date = str(st.get("ShowDateCode") or "")
                    if show_date and show_date != target_date:
                        continue

                    avail = str(st.get("AvailStatus") or "")
                    if only_available and avail == "0":
                        continue

                    show_time = (st.get("ShowTime") or "").strip()
                    if not show_time:
                        continue

                    screen = (st.get("ScreenName") or "").strip()
                    attr = (st.get("Attributes") or "").strip()
                    if not matches_show_filters(ce_name, dimension, screen, attr, screen_re, format_re, filter_mode):
                        continue

                    session_id = str(st.get("SessionId") or "").strip()
                    key = f"session:{session_id}" if session_id else f"{ce_name}|{dimension}|{screen}|{show_time}"
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)

                    show_obj = {
                        "key": key,
                        "sessionId": session_id,
                        "movie": ce_name,
                        "dimension": dimension,
                        "time": show_time,
                        "screen": screen,
                        "attr": attr,
                        "avail": avail,
                    }
                    tier, date_rank, screen_rank, screen_tag, profile_id = classify_show(watch, target_date, show_obj)
                    timing_rank, timing_label = get_timing_rank(show_time, cfg.get("showTimingPriority") or [])
                    show_obj["tier"] = tier
                    show_obj["dateRank"] = date_rank
                    show_obj["screenRank"] = screen_rank
                    show_obj["priorityTag"] = screen_tag
                    show_obj["profileId"] = profile_id
                    show_obj["timingRank"] = timing_rank
                    show_obj["timingLabel"] = timing_label
                    shows.append(show_obj)

    if shows or screen_re or format_re:
        shows.sort(key=lambda s: (s["tier"], s["dateRank"], s["screenRank"], s.get("timingRank", 99), s["time"]))
        return shows

    # Strategy 2: regex fallback if BMS changes the outer `"Event"` wrapper key (only when no screen/attr filter)
    for m_et in re.finditer(r'"EventTitle"\s*:\s*"([^"]+)"', html):
        event_title = m_et.group(1)
        if not pattern_re.search(event_title):
            continue

        chunk_start = m_et.start()
        next_et = re.search(r'"EventTitle"\s*:', html[chunk_start + len(m_et.group()) :])
        chunk_end = chunk_start + len(m_et.group()) + (next_et.start() if next_et else 60_000)
        chunk = html[chunk_start:chunk_end]

        for m_ce in re.finditer(
            r'"EventName"\s*:\s*"([^"]+)".*?"EventDimension"\s*:\s*"([^"]*)".*?"ShowTimes"\s*:\s*\[',
            chunk,
            re.S,
        ):
            st_array = extract_json_array_after(chunk, m_ce.end() - 1)
            if not st_array:
                continue
            for show_time in re.findall(r'"ShowTime"\s*:\s*"([^"]+)"', st_array):
                ce_name = m_ce.group(1)
                dimension = m_ce.group(2) or "2D"
                key = f"{ce_name}|{dimension}|{show_time}"
                if key not in seen_keys:
                    seen_keys.add(key)
                    show_obj = {
                        "key": key,
                        "sessionId": "",
                        "movie": ce_name,
                        "dimension": dimension,
                        "time": show_time,
                        "screen": "",
                        "attr": "",
                        "avail": "",
                    }
                    tier, date_rank, screen_rank, screen_tag, profile_id = classify_show(watch, target_date, show_obj)
                    timing_rank, timing_label = get_timing_rank(show_time, cfg.get("showTimingPriority") or [])
                    show_obj["tier"] = tier
                    show_obj["dateRank"] = date_rank
                    show_obj["screenRank"] = screen_rank
                    show_obj["priorityTag"] = screen_tag
                    show_obj["profileId"] = profile_id
                    show_obj["timingRank"] = timing_rank
                    show_obj["timingLabel"] = timing_label
                    shows.append(show_obj)

    shows.sort(key=lambda s: (s["tier"], s["dateRank"], s["screenRank"], s.get("timingRank", 99), s["time"]))
    return shows


def format_show_line(s: dict) -> str:
    extras = [x for x in (s.get("attr"), s.get("screen")) if x]
    extra_str = f" ({', '.join(extras)})" if extras else ""
    status = ""
    if s.get("avail") == "0":
        status = " [Sold Out]"
    elif s.get("avail"):
        status = " [Available]"
    return f"{s['movie']} [{s['dimension']}]{extra_str} @ {s['time']}{status}"


# ── Async browser session helpers ──────────────────────────────────────────────
async def create_browser_context(pw):
    # NOTE: headless=False is required because Cloudflare blocks headless mode.
    # Window is positioned off-screen so it stays out of the way.
    browser = await pw.chromium.launch(
        headless=False,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--window-position=-32000,-32000",
            "--window-size=1366,768",
        ],
    )
    ctx = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1366, "height": 768},
        locale="en-IN",
        timezone_id="Asia/Kolkata",
    )
    await Stealth().apply_stealth_async(ctx)
    await install_asset_blocker(ctx, block_styles_and_images=True)
    book_mod = _load_book_module()
    if book_mod and hasattr(book_mod, "CANVAS_HOOK_JS"):
        await ctx.add_init_script(book_mod.CANVAS_HOOK_JS)

    warmup_page = await ctx.new_page()
    log.info("Warming up BMS session...")
    try:
        await warmup_page.goto(BMS_BASE, timeout=20_000, wait_until="domcontentloaded")
        await warmup_page.wait_for_timeout(2_500)
        log.info("  Session ready.")
    except Exception as e:
        log.warning(f"  Warm-up warning: {e}")
    finally:
        await warmup_page.close()

    return browser, ctx


async def scrape_target(
    ctx, sem: asyncio.Semaphore, watch: dict, date: str, stagger_sec: float = 0.0
) -> tuple[dict, str, list[dict], bool, bool]:
    """Returns (watch, date, shows, blocked_by_cloudflare, errored)."""
    if stagger_sec > 0:
        await asyncio.sleep(stagger_sec)

    url = build_url(watch["theatre"], date)
    tag = f"{watch['theatre']['code']}/{date}"
    async with sem:
        page = await ctx.new_page()
        try:
            log.info(f"  [{tag}] -> {url}")
            try:
                await page.goto(url, timeout=30_000, wait_until="domcontentloaded")
                try:
                    await page.wait_for_function(
                        "() => document.documentElement.innerHTML.includes('\"Event\"')",
                        timeout=2_500,
                    )
                except PWTimeout:
                    await page.wait_for_timeout(500)
            except PWTimeout:
                log.warning(f"  [{tag}] Page load timeout")
                return watch, date, [], False, True

            html = await page.content()
            title = await page.title()
            log.info(f"  [{tag}] Title: {title!r} | HTML: {len(html):,} bytes")

            if "Attention Required" in title or ("Cloudflare" in title and len(html) < 20_000):
                log.warning(f"  [{tag}] Cloudflare block detected!")
                return watch, date, [], True, True

            shows = parse_shows(html, watch, date)
            return watch, date, shows, False, False
        except Exception as e:
            log.warning(f"  [{tag}] Scrape error: {e}")
            return watch, date, [], False, True
        finally:
            try:
                await page.close()
            except Exception:
                pass


async def scrape_targets_concurrently(ctx, targets: list[tuple[dict, str]]):
    sem = asyncio.Semaphore(MAX_CONCURRENT_TABS)
    tasks = [
        scrape_target(ctx, sem, watch, date, stagger_sec=(idx % MAX_CONCURRENT_TABS) * 0.25)
        for idx, (watch, date) in enumerate(targets)
    ]
    return await asyncio.gather(*tasks)


def _load_book_module():
    book_path = Path(__file__).with_name("book-seats.py")
    if not book_path.exists():
        return None
    spec = importlib.util.spec_from_file_location("book_seats_mod", book_path)
    if not spec or not spec.loader:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_book_show_fn():
    mod = _load_book_module()
    return getattr(mod, "book_show", None) if mod else None


def _must_buy_target_open_dates(
    mb_cfg: dict,
    pending_updates: list[dict] | None = None,
    all_results: list | None = None,
) -> set[str]:
    """Return set of target must-buy dates where PCX 6 / Allu 1 currently has an open show."""
    if not mb_cfg or not mb_cfg.get("enabled", False):
        return set()
    target_dates = {str(d).strip() for d in (mb_cfg.get("dates") or []) if str(d).strip()}
    target_profiles = set(mb_cfg.get("enabledForProfiles") or [])
    open_dates: set[str] = set()

    for u in (pending_updates or []):
        d = str(u.get("date") or "").strip()
        if target_dates and d not in target_dates:
            continue
        for s in (u.get("alert_shows") or []):
            if s.get("avail") in ("1", "2") and (not target_profiles or s.get("profileId") in target_profiles):
                open_dates.add(d)

    for _, d_raw, shows, blocked, errored in (all_results or []):
        if blocked or errored or not shows:
            continue
        d = str(d_raw).strip()
        if target_dates and d not in target_dates:
            continue
        for s in shows:
            if s.get("avail") in ("1", "2") and (not target_profiles or s.get("profileId") in target_profiles):
                open_dates.add(d)

    return open_dates


async def auto_book_updates(
    ctx,
    pending_updates: list[dict],
    state: dict,
    all_results: list | None = None,
):
    booking_cfg = cfg.get("booking") or {}
    if not booking_cfg.get("autoBookOnMatch", False) or args.no_book:
        return

    book_show_fn = _load_book_show_fn()
    if not book_show_fn:
        log.warning("Auto-book enabled, but book-seats.py could not be loaded.")
        return

    allowed_tiers = set(booking_cfg.get("autoBookTiers") or [1, 2, 3, 4])
    only_avail = bool(booking_cfg.get("onlyAvailableForAutoBook", True))
    booked_map = state.setdefault("bookedSessions", {})
    strategy = cfg.get("seatSelectionStrategy") or {}
    reopened_rules = strategy.get("reopenedRules") or {}
    reopened_profiles = set(reopened_rules.get("enabledForProfiles") or [])
    send_qr_reopened = bool(reopened_rules.get("sendQrOnDiscordAndNtfy", True))

    mb_rules = strategy.get("mustBuyDateRules") or {}
    mb_enabled = bool(mb_rules.get("enabled", False))
    mb_dates = {str(d).strip() for d in (mb_rules.get("dates") or []) if str(d).strip()}
    mb_profiles = set(mb_rules.get("enabledForProfiles") or [])
    mb_blocked_profiles = set(mb_rules.get("blockOtherProfilesOnTargetDates") or [])
    mb_send_qr = bool(mb_rules.get("sendQrOnDiscordAndNtfy", True))
    mb_open_dates = _must_buy_target_open_dates(mb_rules, pending_updates=pending_updates, all_results=all_results)

    # Collect every matching show across updates, sorted strictly by must-buy date + priority + timing
    candidates: list[tuple[dict, dict]] = []
    for u in pending_updates:
        u_date = str(u.get("date") or "").strip()
        verb_upper = str(u.get("verb") or "").upper()
        is_topup_or_upgrade_u = ("TOP-UP" in verb_upper) or ("UPGRADE" in verb_upper)
        for s in u["alert_shows"]:
            if s["tier"] not in allowed_tiers:
                continue
            if only_avail and s.get("avail") == "0":
                continue
            if mb_enabled and u_date in mb_open_dates and s.get("profileId") in mb_blocked_profiles:
                log.info(
                    f"[MUST-BUY] Skipping {s.get('profileId')} on {u_date} ({s['time']}) "
                    f"because PCX 6 / Allu 1 is open on {u_date}."
                )
                continue
            is_topup_or_upgrade = is_topup_or_upgrade_u or bool(s.get("isTopup")) or bool(s.get("isUpgrade"))
            if s["key"] in booked_map and not is_topup_or_upgrade:
                continue
            candidates.append((u, s))

    candidates.sort(
        key=lambda item: (
            0 if (
                mb_enabled
                and (not mb_dates or str(item[0].get("date") or "").strip() in mb_dates)
                and (not mb_profiles or item[1].get("profileId") in mb_profiles)
            ) else 1,
            item[1]["tier"],
            item[1]["dateRank"],
            item[1]["screenRank"],
            item[1].get("timingRank", 99),
            item[1]["time"],
        )
    )

    if not candidates:
        return

    max_auto = max(1, int(booking_cfg.get("maxAutoBookings", 5)))
    hold_minutes = max(1, int(booking_cfg.get("holdWindowMinutes", 10)))
    now_dt = datetime.now()
    already_succeeded = 0
    for k, v in list(booked_map.items()):
        if not isinstance(v, dict) or not v.get("ok") or v.get("expired"):
            continue
        ts_str = v.get("timestamp") or ""
        try:
            age_sec = (now_dt - datetime.fromisoformat(ts_str)).total_seconds()
            if age_sec > hold_minutes * 60:
                v["expired"] = True
                continue
        except Exception:
            pass
        already_succeeded += max(1, int(v.get("activeHoldsCount", 1)))

    slots_left = max_auto - already_succeeded
    if slots_left <= 0:
        log.info(
            f"Auto-booking limit reached ({already_succeeded}/{max_auto} maxAutoBookings); "
            f"skipping {len(candidates)} new candidate(s) so active holds are not overwritten."
        )
        return

    batch = candidates[:slots_left]
    log.info(
        f"Auto-booking triggered concurrently for {len(batch)}/{len(candidates)} "
        f"matching show(s) across preferred screens/timings (max {max_auto})..."
    )
    use_chrome_profile = bool((cfg.get("browser") or {}).get("useChromeProfile", False))

    async def _book_one(slot_idx: int, u: dict, s: dict):
        w = u["watch"]
        verb_upper = str(u.get("verb") or "").upper()
        is_reopened_alert = (
            bool(s.get("isReopened"))
            or ("REOPENED" in verb_upper)
            or ("RELEASED" in verb_upper)
            or ("TOP-UP" in verb_upper)
        )
        is_reopened_profile = (not reopened_profiles) or (s.get("profileId") in reopened_profiles)
        use_reopened = bool(is_reopened_alert and is_reopened_profile)
        is_must_buy = bool(
            mb_enabled
            and (not mb_dates or str(u.get("date") or "").strip() in mb_dates)
            and (not mb_profiles or s.get("profileId") in mb_profiles)
        )
        is_topup_alert = bool(s.get("isTopup")) or ("TOP-UP" in verb_upper)
        force_qr = True if ((is_must_buy and mb_send_qr) or (use_reopened and send_qr_reopened)) else None
        prev_book = s.get("_prevBook") or booked_map.get(s["key"])
        prev_ok = isinstance(prev_book, dict) and prev_book.get("ok") and not prev_book.get("expired")

        try:
            res = await book_show_fn(
                cfg=cfg,
                theatre=w["theatre"],
                date=u["date"],
                session_id=s.get("sessionId") or None,
                show_time=s["time"],
                movie_name=s.get("movie", ""),
                screen=s.get("screen", ""),
                dimension=s.get("dimension", ""),
                attr=s.get("attr", ""),
                profile_id=s.get("profileId"),
                reopened_mode=use_reopened,
                is_topup=is_topup_alert,
                capture_qr=force_qr,
                visible=use_chrome_profile,
                slot_index=slot_idx,
                ctx=None if use_chrome_profile else ctx,
                log=log,
            )
            new_seats = list(res.get("seats") or [])
            if res.get("ok"):
                prev_seats = list(prev_book.get("seats") or []) if prev_ok else []
                prev_holds = int(prev_book.get("activeHoldsCount", 1)) if prev_ok else 0
                combined_seats = prev_seats + [x for x in new_seats if x not in prev_seats]
                booked_map[s["key"]] = {
                    "date": u["date"],
                    "theatre": w["theatre"]["code"],
                    "time": s["time"],
                    "ok": True,
                    "stage": res.get("stage"),
                    "reason": res.get("reason") or res.get("stage"),
                    "orderUrl": res.get("orderUrl"),
                    "seats": combined_seats,
                    "seatsBookedCount": len(combined_seats),
                    "activeHoldsCount": prev_holds + 1,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            elif not prev_ok:
                booked_map[s["key"]] = {
                    "date": u["date"],
                    "theatre": w["theatre"]["code"],
                    "time": s["time"],
                    "ok": False,
                    "stage": res.get("stage"),
                    "orderUrl": res.get("orderUrl"),
                    "seats": new_seats,
                    "seatsBookedCount": 0,
                    "activeHoldsCount": 0,
                    "timestamp": datetime.now().isoformat(timespec="seconds"),
                }
            save_state(state)
        except Exception as exc:
            log.exception(f"Auto-book error for {w['theatre']['code']} {u['date']} {s['time']}: {exc}")

    await asyncio.gather(*[
        _book_one(already_succeeded + idx + 1, u, s) for idx, (u, s) in enumerate(batch)
    ])


async def monitor_available_show_seats(
    ctx, results: list, pending_updates: list[dict], state: dict, iteration: int
):
    """
    Every Nth poll (default 3), silently inspect seat maps of already-available
    P1/P2/P3 shows to catch newly released blocked/cancelled seats in preferred
    or alternative ranges (including upgrades to main_center).
    """
    sm_cfg = cfg.get("seatMonitor") or {}
    if not sm_cfg.get("enabled", True) or args.dry_run:
        return

    every_n = max(1, int(sm_cfg.get("everyNPolls", 3)))
    if iteration % every_n != 0:
        return

    book_mod = _load_book_module()
    inspect_fn = getattr(book_mod, "inspect_show_seats", None) if book_mod else None
    if not inspect_fn:
        return

    monitor_tiers = set(sm_cfg.get("tiers") or [1, 2, 3])
    upgrade_center = bool(sm_cfg.get("upgradeToMainCenter", True))
    booking_cfg = cfg.get("booking") or {}
    target_seat_count = int(booking_cfg.get("seatCount", 6))
    strategy = cfg.get("seatSelectionStrategy") or {}
    reopened_rules = strategy.get("reopenedRules") or {}
    reopened_profiles = set(reopened_rules.get("enabledForProfiles") or [])
    mb_rules = strategy.get("mustBuyDateRules") or {}
    mb_enabled = bool(mb_rules.get("enabled", False))
    mb_dates = {str(d).strip() for d in (mb_rules.get("dates") or []) if str(d).strip()}
    mb_profiles = set(mb_rules.get("enabledForProfiles") or [])
    mb_blocked_profiles = set(mb_rules.get("blockOtherProfilesOnTargetDates") or [])
    mb_open_dates = _must_buy_target_open_dates(mb_rules, pending_updates=pending_updates, all_results=results)
    booked_map = state.setdefault("bookedSessions", {})
    already_alerted_keys = {s["key"] for u in pending_updates for s in u["alert_shows"]}

    # (watch, date, show, is_upgrade, is_topup, is_reopened_profile, prev_book)
    targets_to_check: list[tuple[dict, str, dict, bool, bool, bool, dict | None]] = []
    for watch, date, shows, blocked, errored in results:
        if blocked or errored or not shows:
            continue
        d_str = str(date).strip()
        for s in shows:
            if s["tier"] not in monitor_tiers:
                continue
            if s.get("avail") not in ("1", "2"):
                continue
            if s["key"] in already_alerted_keys:
                continue
            if mb_enabled and d_str in mb_open_dates and s.get("profileId") in mb_blocked_profiles:
                continue

            is_must_buy = bool(
                mb_enabled
                and (not mb_dates or d_str in mb_dates)
                and (not mb_profiles or s.get("profileId") in mb_profiles)
            )
            is_reopened_profile = bool(reopened_profiles and (s.get("profileId") in reopened_profiles)) or is_must_buy
            prev_book = booked_map.get(s["key"])
            is_active_hold = (
                isinstance(prev_book, dict)
                and prev_book.get("ok")
                and not prev_book.get("expired")
            )
            prev_stage = str((prev_book or {}).get("reason") or (prev_book or {}).get("stage") or "")
            if is_active_hold:
                seats_booked = int(prev_book.get("seatsBookedCount") or len(prev_book.get("seats") or []))
                needs_topup = (is_reopened_profile or is_must_buy) and 0 < seats_booked < target_seat_count
                needs_upgrade = upgrade_center and not prev_stage.startswith(
                    ("main_center", "reopened_main_center", "topup_main_center", "dec17_main_center")
                )
                if not needs_topup and not needs_upgrade:
                    continue
                targets_to_check.append((watch, date, s, needs_upgrade, needs_topup, is_reopened_profile, prev_book))
            else:
                targets_to_check.append((watch, date, s, False, False, is_reopened_profile, prev_book))

    if not targets_to_check:
        return

    log.info(f"[SEAT-MON] Poll #{iteration}: checking seat maps for {len(targets_to_check)} available P1-P3 show(s)...")
    sem = asyncio.Semaphore(2)

    async def _check_one(
        watch: dict,
        date: str,
        s: dict,
        is_upgrade: bool,
        is_topup: bool,
        is_reopened_profile: bool,
        prev_book: dict | None,
    ):
        async with sem:
            res = await inspect_fn(
                cfg=cfg,
                ctx=ctx,
                theatre=watch["theatre"],
                date=date,
                session_id=s.get("sessionId") or None,
                show_time=s["time"],
                movie_name=s.get("movie", ""),
                screen=s.get("screen", ""),
                dimension=s.get("dimension", ""),
                attr=s.get("attr", ""),
                profile_id=s.get("profileId"),
                reopened_mode=is_reopened_profile,
                is_topup=is_topup,
                log=log,
            )
            return watch, date, s, is_upgrade, is_topup, is_reopened_profile, prev_book, res

    checked = await asyncio.gather(*[_check_one(*t) for t in targets_to_check])
    released_updates: list[dict] = []

    for watch, date, s, is_upgrade, is_topup, is_reopened_profile, prev_book, res in checked:
        picked = res.get("picked") or []
        reason = str(res.get("reason") or "")
        if not picked:
            continue
        if is_upgrade and not is_topup and not reason.startswith(
            ("main_center", "reopened_main_center", "topup_main_center", "dec17_main_center")
        ):
            continue

        try:
            fmt_date = datetime.strptime(date, "%Y%m%d").strftime("%a, %d %b %Y")
        except ValueError:
            fmt_date = date

        s_tagged = dict(s)
        s_tagged["isReopened"] = is_reopened_profile
        s_tagged["_prevBook"] = prev_book
        if is_topup:
            verb = "TOP-UP SEATS AVAILABLE"
            s_tagged["isTopup"] = True
        elif is_upgrade:
            verb = "UPGRADE TO MAIN CENTER"
            s_tagged["isUpgrade"] = True
        else:
            verb = "RELEASED SEATS AVAILABLE"
        log.info(f"  [SEAT-MON] {watch['theatre']['code']}/{date} {s['time']} -> {verb}: {picked} ({reason})")
        released_updates.append({
            "watch": watch,
            "date": date,
            "fmt_date": fmt_date,
            "verb": verb,
            "alert_shows": [s_tagged],
            "bms_url": build_url(watch["theatre"], date),
            "best_tier": s["tier"],
            "best_date_rank": s["dateRank"],
            "best_screen_rank": s["screenRank"],
        })

    if released_updates:
        notify_updates(released_updates)
        save_state(state)
        await auto_book_updates(ctx, released_updates, state, all_results=results)


# ── Main ───────────────────────────────────────────────────────────────────────
async def async_main():
    open_page_on_match = bool(cfg.get("openPageOnMatch", False))
    stop_after_first = bool(cfg.get("stopAfterFirstAlert", False))
    poll_interval = int(cfg.get("pollIntervalSeconds", 60))

    discord_cfg = cfg.get("discord", {})
    discord_status = (
        "enabled"
        if (discord_cfg.get("enabled") and (discord_cfg.get("webhookUrl") or "").strip())
        else ("enabled (webhookUrl missing)" if discord_cfg.get("enabled") else "disabled")
    )
    ntfy_cfg = cfg.get("ntfy", {})
    ntfy_status = ntfy_cfg.get("topic") if ntfy_cfg.get("enabled") else "disabled"

    # Poll highest-priority dates and top screens first
    all_targets = sorted(
        [(w, d) for w in WATCHES for d in w["dates"]],
        key=lambda item: (DATE_PRIORITY_MAP.get(item[1], 3), item[0]["topScreenRank"]),
    )

    log.info("=" * 60)
    log.info(f"BMS Show Watcher ({len(WATCHES)} theatre(s), {len(all_targets)} theatre-date target(s))")
    for w in WATCHES:
        filter_info = ""
        if w["screenPattern"] or w["formatPattern"]:
            filter_info = f" | filter({w['filterMode']}): screen={w['screenPattern']!r}, format={w['formatPattern']!r}"
        log.info(
            f"  * [{w['id']}] {w['label']} | Dates: {', '.join(w['dates'])} ({len(w['dates'])}/{HARD_MAX_DATES} max){filter_info}"
        )
    log.info(f"Interval: {poll_interval}s | discord: {discord_status} | ntfy: {ntfy_status}")
    if args.dry_run:
        log.info("[DRY RUN] One poll only — no notifications / no state save")
    log.info("=" * 60)

    state = load_state()
    if args.reset_bookings:
        state["bookedSessions"] = {}
        save_state(state)
        log.info("Cleared bookedSessions hold history (--reset-bookings).")
    running = True
    consecutive_failed_polls = 0
    failure_alert_sent = False

    def handle_stop(signum, frame):
        nonlocal running
        log.info(f"Received signal {signum}, shutting down...")
        running = False

    signal.signal(signal.SIGINT, handle_stop)
    signal.signal(signal.SIGTERM, handle_stop)

    if not args.dry_run:
        prevent_windows_sleep(True)
    async with async_playwright() as pw:
        browser, ctx = await create_browser_context(pw)
        try:
            iteration = 0
            while running:
                iteration += 1
                log.info(f"-- Poll #{iteration} (checking {len(all_targets)} target(s)) {'-' * 20}")

                poll_exc_msg = ""
                try:
                    results = await scrape_targets_concurrently(ctx, all_targets)
                except Exception as exc:
                    poll_exc_msg = str(exc)
                    log.warning(f"Browser/socket error during poll #{iteration}: {exc}")
                    results = [(w, d, [], False, True) for w, d in all_targets]

                blocked_targets = [(w, d) for w, d, _, blocked, _ in results if blocked]
                all_errored = bool(results) and all(errored for _, _, _, _, errored in results)

                if (blocked_targets or all_errored) and running:
                    reason_lbl = f"Cloudflare block on {len(blocked_targets)} target(s)" if blocked_targets else "all targets errored / browser socket failure"
                    log.info(f"Auto-recovering browser session ({reason_lbl})...")
                    try:
                        await browser.close()
                    except Exception:
                        pass
                    await asyncio.sleep(10 if blocked_targets else 5)
                    browser, ctx = await create_browser_context(pw)
                    retry_targets = blocked_targets if blocked_targets else all_targets
                    try:
                        retry_results = await scrape_targets_concurrently(ctx, retry_targets)
                        retry_map = {(w["id"], d): item for w, d, *item in retry_results}
                        results = [
                            (w, d, *retry_map[(w["id"], d)]) if (w["id"], d) in retry_map else (w, d, s, b, e)
                            for w, d, s, b, e in results
                        ]
                    except Exception as exc:
                        poll_exc_msg = str(exc)
                        log.warning(f"Retry after browser recovery failed: {exc}")

                if results and all(errored for _, _, _, _, errored in results):
                    consecutive_failed_polls += 1
                    log.warning(f"Poll #{iteration} failed completely ({consecutive_failed_polls} consecutive failure(s)).")
                    if consecutive_failed_polls >= 3 and not failure_alert_sent and not args.dry_run:
                        failure_alert_sent = True
                        notify_all(
                            "FAILURE WATCHER: 3 consecutive polls failed",
                            f"BMS watcher failed {consecutive_failed_polls} times in a row.\n"
                            f"Last error: {poll_exc_msg or 'All targets errored / Cloudflare block'}\n"
                            f"Auto-recovery will keep retrying every {poll_interval}s.",
                            footer="BMS Watcher Health",
                        )
                else:
                    if failure_alert_sent and not args.dry_run:
                        notify_all(
                            "WATCHER RECOVERED",
                            f"BMS watcher recovered on poll #{iteration} after {consecutive_failed_polls} failed poll(s).",
                            footer="BMS Watcher Health",
                        )
                    consecutive_failed_polls = 0
                    failure_alert_sent = False

                pending_updates: list[dict] = []

                for watch, date, shows, blocked, errored in results:
                    if blocked or errored:
                        continue

                    tag = f"{watch['theatre']['code']}/{date}"
                    if not shows:
                        log.info(f"  [{tag}] No matching '{watch['movieNamePattern']}' shows found")
                        continue

                    grouped: dict[str, list[str]] = {}
                    for s in shows:
                        gkey = f"[P{s['tier']}] {s['movie']} [{s['dimension']}]"
                        extras = [x for x in (s.get("attr"), s.get("screen")) if x]
                        label = s["time"] + (f" ({', '.join(extras)})" if extras else "")
                        grouped.setdefault(gkey, []).append(label)
                    for gkey, labels in grouped.items():
                        log.info(f"  [{tag}] Found: {gkey} -> {', '.join(labels)}")

                    watch_state = state["seenShows"].setdefault(watch["id"], {})
                    prev_raw = watch_state.get(date, {})
                    if isinstance(prev_raw, list):
                        prev_keys = set(prev_raw)
                        prev_map = {k: {"time": k} for k in prev_raw}
                    else:
                        prev_map = prev_raw
                        prev_keys = set(prev_map.keys())

                    new_shows = [s for s in shows if s["key"] not in prev_keys]
                    reopened_shows = [
                        s for s in shows
                        if s["key"] in prev_keys
                        and str((prev_map.get(s["key"]) or {}).get("avail", "")) == "0"
                        and s.get("avail") in ("1", "2")
                    ]
                    if reopened_shows:
                        for rs in reopened_shows:
                            rs["isReopened"] = True
                        if not args.dry_run:
                            booked_map = state.setdefault("bookedSessions", {})
                            for rs in reopened_shows:
                                booked_map.pop(rs["key"], None)

                    is_new_date = watch["alertOn"].get("newDate", True) and len(prev_keys) == 0 and len(shows) > 0
                    has_new_slots = watch["alertOn"].get("newShowtime", True) and len(new_shows) > 0 and not is_new_date
                    has_reopened = len(reopened_shows) > 0

                    if is_new_date or has_new_slots or has_reopened:
                        try:
                            fmt_date = datetime.strptime(date, "%Y%m%d").strftime("%a, %d %b %Y")
                        except ValueError:
                            fmt_date = date

                        if is_new_date:
                            verb = "NEW DATE"
                            combined_alert = shows
                        elif has_reopened and not has_new_slots:
                            verb = "REOPENED (SOLD OUT -> AVAILABLE)"
                            combined_alert = reopened_shows
                        elif has_reopened and has_new_slots:
                            verb = "NEW & REOPENED SHOW"
                            seen_a = {s["key"] for s in new_shows}
                            combined_alert = new_shows + [s for s in reopened_shows if s["key"] not in seen_a]
                        else:
                            verb = "NEW SHOW"
                            combined_alert = new_shows

                        alert_shows = sorted(
                            combined_alert,
                            key=lambda s: (s["tier"], s["dateRank"], s["screenRank"], s.get("timingRank", 99), s["time"]),
                        )
                        bms_url = build_url(watch["theatre"], date)

                        best_tier = min(s["tier"] for s in alert_shows)
                        best_date_rank = min(s["dateRank"] for s in alert_shows)
                        best_screen_rank = min(s["screenRank"] for s in alert_shows)

                        log.info(f"  [{tag}] *** ALERT [P{best_tier}]: {verb} ({len(alert_shows)} new)")
                        for s in alert_shows:
                            log.info(f"      + [P{s['tier']}] {format_show_line(s)}")

                        pending_updates.append({
                            "watch": watch,
                            "date": date,
                            "fmt_date": fmt_date,
                            "verb": verb,
                            "alert_shows": alert_shows,
                            "bms_url": bms_url,
                            "best_tier": best_tier,
                            "best_date_rank": best_date_rank,
                            "best_screen_rank": best_screen_rank,
                        })
                    else:
                        log.info(f"  [{tag}] No new shows vs last poll ({len(prev_keys)} known)")

                    if not args.dry_run:
                        merged = dict(prev_map)
                        for s in shows:
                            merged[s["key"]] = s
                        watch_state[date] = merged

                if pending_updates and not args.dry_run:
                    notify_updates(pending_updates)
                    save_state(state)
                    await auto_book_updates(ctx, pending_updates, state, all_results=results)
                    if open_page_on_match:
                        for u in sorted(pending_updates, key=lambda x: (x["best_tier"], x["best_date_rank"], x["best_screen_rank"])):
                            webbrowser.open(u["bms_url"])
                    if stop_after_first:
                        log.info("stopAfterFirstAlert is true — exiting.")
                        return
                elif not args.dry_run:
                    save_state(state)

                await monitor_available_show_seats(ctx, results, pending_updates, state, iteration)

                if args.dry_run:
                    log.info("DryRun complete — exiting.")
                    return

                next_sleep = get_adaptive_poll_interval(cfg)
                log.info(f"Sleeping {next_sleep}s...")
                for _ in range(next_sleep):
                    if not running:
                        break
                    await asyncio.sleep(1)
        finally:
            if not args.dry_run:
                prevent_windows_sleep(False)
            try:
                await browser.close()
            except Exception:
                pass


def main():
    if args.test_notify:
        w = WATCHES[0]
        ok = notify_all(
            f"TEST: {w['label']}",
            f"Test alert from BMS watcher ({len(WATCHES)} theatre(s) configured).",
            build_url(w["theatre"], w["dates"][0]),
            footer=f"{w['theatre']['name']} ({w['theatre']['code']})",
        )
        sys.exit(0 if ok else 1)

    if args.test_discord:
        w = WATCHES[0]
        ok = send_discord(
            f"TEST: {w['label']}",
            f"Test Discord alert from BMS watcher ({len(WATCHES)} theatre(s) configured).",
            build_url(w["theatre"], w["dates"][0]),
            footer=f"{w['theatre']['name']} ({w['theatre']['code']})",
        )
        sys.exit(0 if ok else 1)

    if args.test_ntfy:
        w = WATCHES[0]
        ok = send_ntfy(
            f"TEST: {w['label']}",
            f"Test notification from BMS watcher.\nTopic: {cfg['ntfy']['topic']}",
            build_url(w["theatre"], w["dates"][0]),
        )
        sys.exit(0 if ok else 1)

    asyncio.run(async_main())


if __name__ == "__main__":
    main()
