#!/usr/bin/env python3
"""
book-seats.py — BookMyShow Knowledge-Based Auto Seat Selector (NO auto-payment)
================================================================================
Uses your personal seat & timing knowledge base (`preferences.json`) and movie
requirements (`requirements.json`) to:
  1. Navigate BMS to a matching show
  2. Scan available seats on the seat layout
  3. Apply your exact preference ladder:
       (a) Main / Centre seats first (e.g. M-19,18 / I-23,24,25 / H-13,14)
       (b) Expand outward within preferred Row & Number range
       (c) Expand to adjacent rows in the same zone
       (d) If still unavailable -> notify-only (no bad seats booked)
  4. Fill your contact details automatically
  5. Reach the Order Summary / Payment URL and send it to Discord + ntfy

The bot NEVER enters payment details. You pay yourself within the ~10 min hold.
"""

import argparse
import asyncio
import json
import logging
import re
import sys
from pathlib import Path

from playwright.async_api import async_playwright, TimeoutError as PWTimeout
from playwright_stealth import Stealth

from bms_core import (
    BMS_BASE,
    build_theatre_url,
    get_timing_rank,
    install_asset_blocker,
    load_universal_config,
    match_screen_profile,
    send_discord_embeds,
    send_ntfy,
    setup_rotating_logger,
)

VERSION = "2.1.0"

CANVAS_HOOK_JS = """
(() => {
    window.__bmsCanvasMap = new WeakMap();
    window.__bmsDraws = [];
    window.__bmsRowDraws = [];
    const origFillText = CanvasRenderingContext2D.prototype.fillText;
    const origDrawImage = CanvasRenderingContext2D.prototype.drawImage;
    const origClear = CanvasRenderingContext2D.prototype.clearRect;

    CanvasRenderingContext2D.prototype.clearRect = function(x, y, w, h) {
        if (this.canvas && w >= 500) {
            window.__bmsCanvasMap.set(this.canvas, []);
        }
        if (this.canvas && this.canvas.getBoundingClientRect().width > 0 && this.canvas.getBoundingClientRect().left < 170) {
            window.__bmsRowDraws = [];
        }
        return origClear.apply(this, arguments);
    };

    CanvasRenderingContext2D.prototype.fillText = function(text, x, y) {
        try {
            const t = String(text).trim();
            if (t && t.length <= 4 && this.canvas) {
                const m = this.getTransform();
                const sx = m.a * x + m.c * y + m.e;
                const sy = m.b * x + m.d * y + m.f;
                let arr = window.__bmsCanvasMap.get(this.canvas);
                if (!arr) { arr = []; window.__bmsCanvasMap.set(this.canvas, arr); }
                arr.push({ t, x: sx, y: sy, fill: String(this.fillStyle || '') });

                // Also record row letters drawn directly on a visible narrow/left canvas
                const r = this.canvas.getBoundingClientRect();
                if (/^[A-Z]{1,2}$/.test(t) && r.width > 0 && r.left < 170) {
                    const px = r.left + sx * (r.width / this.canvas.width);
                    const py = r.top + sy * (r.height / this.canvas.height);
                    if (px < 170 && py >= r.top && py <= r.bottom) {
                        window.__bmsRowDraws.push({ t, px, py });
                    }
                }
            }
        } catch (e) {}
        return origFillText.apply(this, arguments);
    };

    CanvasRenderingContext2D.prototype.drawImage = function(img, ...args) {
        try {
            if (img && img.tagName === 'CANVAS' && this.canvas) {
                const r = this.canvas.getBoundingClientRect();
                const srcArr = window.__bmsCanvasMap.get(img);
                if (srcArr && srcArr.length > 0 && r.width > 0) {
                    let sx = 0, sy = 0, sw = img.width, sh = img.height, dx = 0, dy = 0, dw = this.canvas.width, dh = this.canvas.height;
                    if (args.length === 2) { dx = args[0]; dy = args[1]; dw = img.width; dh = img.height; }
                    else if (args.length === 4) { dx = args[0]; dy = args[1]; dw = args[2]; dh = args[3]; }
                    else if (args.length === 8) { [sx, sy, sw, sh, dx, dy, dw, dh] = args; }
                    const m = this.getTransform();
                    const scaleCssX = r.width / this.canvas.width;
                    const scaleCssY = r.height / this.canvas.height;
                    const out = [];
                    const rowOut = [];
                    for (const it of srcArr) {
                        const cx = dx + ((it.x - sx) / sw) * dw;
                        const cy = dy + ((it.y - sy) / sh) * dh;
                        const tx = m.a * cx + m.c * cy + m.e;
                        const ty = m.b * cx + m.d * cy + m.f;
                        const px = r.left + tx * scaleCssX;
                        const py = r.top + ty * scaleCssY;
                        if (py >= r.top && py <= r.bottom) {
                            if (r.width > 500 && srcArr.length > 50 && px >= r.left && px <= r.right) {
                                out.push({ t: it.t, px, py, fill: it.fill });
                            }
                            if (/^[A-Z]{1,2}$/.test(it.t) && px < 170) {
                                rowOut.push({ t: it.t, px, py });
                            }
                        }
                    }
                    if (out.length) window.__bmsDraws = out;
                    if (rowOut.length) window.__bmsRowDraws = rowOut;
                }
            }
        } catch (e) {}
        return origDrawImage.apply(this, [img, ...args]);
    };
})();
"""


# ── Seat Parsing & Smart Selection Engine ──────────────────────────────────────
def parse_seat_label(label: str) -> tuple[str, int] | None:
    """
    Parse seat labels like 'M19', 'M-19', 'GOLD-M19', 'M 19' -> ('M', 19).
    Returns None if not a valid row+number seat label.
    """
    if not label:
        return None
    s = label.strip().upper()
    m = re.search(r"\b([A-Z]{1,2})[\s\-_]*(\d{1,3})\b", s)
    if not m:
        return None
    return m.group(1), int(m.group(2))


def _row_distance(row_a: str, row_b: str) -> int:
    """Alphabetical row distance (works for single-letter rows A..Z)."""
    if len(row_a) == 1 and len(row_b) == 1:
        return abs(ord(row_a) - ord(row_b))
    return 99


def _find_consecutive_blocks(
    row_nums: list[int],
    count: int,
    target_center: float,
    min_num: int | None = None,
    max_num: int | None = None,
    aisle_breaks: set[tuple[int, int]] | None = None,
) -> list[tuple[float, list[int]]]:
    """
    Find all consecutive blocks of length `count` in `row_nums`, optionally
    bounded by [min_num, max_num] and respecting physical `aisle_breaks`.
    Returns list sorted by closeness to `target_center`.
    """
    filtered = sorted({
        n for n in row_nums
        if (min_num is None or n >= min_num) and (max_num is None or n <= max_num)
    })
    if len(filtered) < count:
        return []

    breaks = aisle_breaks or set()
    blocks: list[tuple[float, list[int]]] = []
    for i in range(len(filtered) - count + 1):
        window = filtered[i : i + count]
        if window[-1] - window[0] == count - 1:
            if any((window[j], window[j + 1]) in breaks for j in range(len(window) - 1)):
                continue
            block_center = (window[0] + window[-1]) / 2.0
            dist = abs(block_center - target_center)
            blocks.append((dist, window))

    blocks.sort(key=lambda x: x[0])
    return blocks


def pick_best_seats(
    available_labels: list[str],
    profile: dict | None,
    count: int,
    strategy: dict | None = None,
    aisle_breaks: dict[str, set[tuple[int, int]]] | None = None,
) -> tuple[list[str], str]:
    """
    Pure knowledge-base seat picker.
    Returns (selected_seat_labels, reason_stage).

    Ladder:
      1. main_center: Main/Centre row + exact center seats (expanding outward within seatRange)
      2. preferred_rows_in_range: Other rows in `profile['rows']` within `seatRange`
      3. adjacent_rows_same_zone: Adjacent rows (ordered by distance from center row)
      4. notify_only: Returns ([], 'notify_only') if no consecutive block is found
    """
    strategy = strategy or {}
    require_consecutive = bool(strategy.get("requireConsecutive", True))

    by_row: dict[str, dict[int, str]] = {}
    for raw in available_labels:
        parsed = parse_seat_label(raw)
        if not parsed:
            continue
        row, num = parsed
        by_row.setdefault(row, {})[num] = raw.strip()

    if not by_row:
        return [], "no_available_seats"

    if not profile:
        all_rows = sorted(by_row.keys())
        mid_row = all_rows[len(all_rows) // 2]
        for r in sorted(all_rows, key=lambda x: _row_distance(x, mid_row)):
            nums = sorted(by_row[r].keys())
            mid_num = nums[len(nums) // 2]
            blocks = _find_consecutive_blocks(nums, count, mid_num)
            if blocks:
                chosen = [by_row[r][n] for n in blocks[0][1]]
                return chosen, "default_zone_best"
        return [], "notify_only"

    main_center = profile.get("mainCenter") or {}
    center_row = (main_center.get("row") or "").upper()
    center_seats = [int(x) for x in (main_center.get("seats") or [])]
    seat_range = profile.get("seatRange") or {}
    min_num = seat_range.get("min")
    max_num = seat_range.get("max")
    pref_rows = [str(r).upper() for r in (profile.get("rows") or [])]

    if center_seats:
        target_center = sum(center_seats) / len(center_seats)
    elif min_num is not None and max_num is not None:
        target_center = (min_num + max_num) / 2.0
    else:
        target_center = 15.0

    aisle_map = aisle_breaks or {}
    order = [str(x).lower() for x in (strategy.get("order") or ["main_center", "preferred_rows_in_range", "notify_only"])]

    # Stage 1: Main / Centre row within seatRange, maximizing overlap with center_seats
    if "main_center" in order and center_row and center_row in by_row:
        nums = list(by_row[center_row].keys())
        blocks = _find_consecutive_blocks(nums, count, target_center, min_num, max_num, aisle_map.get(center_row))
        if blocks:
            center_set = set(center_seats)
            blocks.sort(key=lambda b: (-len(center_set.intersection(b[1])), b[0]))
            chosen = [by_row[center_row][n] for n in blocks[0][1]]
            return chosen, f"main_center ({center_row})"

    # Stage 2: Preferred rows in order within seatRange
    if "preferred_rows_in_range" in order:
        for r in pref_rows:
            if r == center_row or r not in by_row:
                continue
            nums = list(by_row[r].keys())
            blocks = _find_consecutive_blocks(nums, count, target_center, min_num, max_num, aisle_map.get(r))
            if blocks:
                chosen = [by_row[r][n] for n in blocks[0][1]]
                return chosen, f"preferred_rows_in_range ({r})"

    # Stage 2b: Alternative range from profile.alternativeRange
    alt_cfg = profile.get("alternativeRange") or {}
    if "alternative_range" in order and alt_cfg:
        alt_rows = [str(r).upper() for r in (alt_cfg.get("rows") or pref_rows)]
        alt_sr = alt_cfg.get("seatRange") or {}
        alt_min = alt_sr.get("min")
        alt_max = alt_sr.get("max")
        for r in alt_rows:
            if r not in by_row:
                continue
            nums = list(by_row[r].keys())
            blocks = _find_consecutive_blocks(nums, count, target_center, alt_min, alt_max, aisle_map.get(r))
            if blocks:
                chosen = [by_row[r][n] for n in blocks[0][1]]
                return chosen, f"alternative_range ({r})"

    # Stage 3: Adjacent rows in the same zone (only if enabled in strategy.order)
    anchor_row = center_row or (pref_rows[0] if pref_rows else sorted(by_row.keys())[0])
    candidate_rows = list(dict.fromkeys(
        ([center_row] if center_row else [])
        + pref_rows
        + sorted(by_row.keys(), key=lambda r: _row_distance(r, anchor_row))
    ))
    if "adjacent_rows_same_zone" in order:
        for r in candidate_rows:
            if r not in by_row:
                continue
            nums = list(by_row[r].keys())
            blocks = _find_consecutive_blocks(nums, count, target_center, None, None, aisle_map.get(r))
            if blocks:
                chosen = [by_row[r][n] for n in blocks[0][1]]
                return chosen, f"adjacent_rows_same_zone ({r})"

    if not require_consecutive and strategy.get("allowSplitIfUnavailable"):
        flat = [
            by_row[r][n]
            for r in candidate_rows if r in by_row
            for n in sorted(by_row[r].keys(), key=lambda x: abs(x - target_center))
        ]
        if len(flat) >= count:
            return flat[:count], "split_fallback"

    return [], "preferred_range_full"


def _parse_seats_by_row(avail_labels: list[str]) -> dict[str, dict[int, str]]:
    """Group seat labels (e.g. 'M18', 'I-23') by uppercase row -> {seat_num: label}."""
    by_row: dict[str, dict[int, str]] = {}
    for label in avail_labels:
        m = re.match(r"^([A-Za-z]+)-?(\d+)$", str(label).strip())
        if not m:
            continue
        row = m.group(1).upper()
        num = int(m.group(2))
        by_row.setdefault(row, {})[num] = label
    return by_row


def _filter_non_corner_nums(
    nums: list[int],
    row_max: int | None = None,
    exclude_corner: int = 4,
) -> list[int]:
    """Exclude extreme left (1..exclude_corner) and extreme right (last exclude_corner) seats."""
    if exclude_corner <= 0:
        return list(nums)
    min_ok = exclude_corner + 1
    max_ok = (row_max - exclude_corner) if (row_max is not None and row_max >= exclude_corner * 2 + 2) else None
    out = []
    for n in nums:
        if n < min_ok:
            continue
        if max_ok is not None and n > max_ok:
            continue
        out.append(n)
    return out


def _contiguous_runs(
    sorted_nums: list[int],
    aisle_set: set[tuple[int, int]] | None = None,
) -> list[list[int]]:
    """Split sorted seat numbers into consecutive runs not crossing physical aisles."""
    if not sorted_nums:
        return []
    aisles = aisle_set or set()
    runs: list[list[int]] = [[sorted_nums[0]]]
    for n in sorted_nums[1:]:
        prev = runs[-1][-1]
        if n == prev + 1 and (prev, n) not in aisles:
            runs[-1].append(n)
        else:
            runs.append([n])
    return runs


def _best_block_in_rows(
    by_row: dict[str, dict[int, str]],
    rows: list[str],
    k: int,
    target_center: float,
    aisle_breaks: dict[str, set[tuple[int, int]]] | None = None,
    row_max_map: dict[str, int] | None = None,
    exclude_corner: int = 4,
    num_min: int | None = None,
    num_max: int | None = None,
    must_overlap: set[int] | None = None,
    min_overlap: int = 0,
    prefer_closer_to_center_across_rows: bool = False,
) -> list[str] | None:
    """Find best consecutive non-corner block of size k across candidate rows."""
    candidates: list[tuple[tuple[float, int, float], list[str]]] = []
    for row_idx, r in enumerate(rows):
        row_map = by_row.get(r)
        if not row_map:
            continue
        r_max = (row_max_map or {}).get(r)
        allowed = _filter_non_corner_nums(sorted(row_map.keys()), r_max, exclude_corner=exclude_corner)
        if num_min is not None:
            allowed = [n for n in allowed if n >= num_min]
        if num_max is not None:
            allowed = [n for n in allowed if n <= num_max]
        if len(allowed) < k:
            continue
        aisles = (aisle_breaks or {}).get(r, set())
        for run in _contiguous_runs(allowed, aisles):
            if len(run) < k:
                continue
            for i in range(len(run) - k + 1):
                blk = run[i : i + k]
                if must_overlap and len(set(blk) & must_overlap) < min_overlap:
                    continue
                avg_dist = abs((sum(blk) / k) - target_center)
                score = (avg_dist, row_idx, abs(blk[0] - target_center)) if prefer_closer_to_center_across_rows else (float(row_idx), 0, avg_dist)
                candidates.append((score, [row_map[n] for n in blk]))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def _rank_non_lower_rows(
    by_row: dict[str, dict[int, str]],
    profile: dict | None,
) -> tuple[list[str], list[str], list[str], list[str], set[str], str]:
    """Return (valid_pref_rows, valid_alt_rows, other_valid_rows, all_valid_rows, lower_rows, center_row).

    Excludes profile-defined `lowerRows` (e.g. A-D for PCX 6, P-Z for Allu 1) from
    alternative/other rows, and orders `other_valid_rows` toward upper rows first.
    """
    profile = profile or {}
    pref_rows = [r.upper() for r in (profile.get("rows") or [])]
    alt_rows = [r.upper() for r in ((profile.get("alternativeRange") or {}).get("rows") or [])]
    lower_rows = {r.upper() for r in (profile.get("lowerRows") or ["A", "B", "C", "D"])}

    mc = profile.get("mainCenter") or {}
    center_row = (mc.get("row") or "").upper()
    anchor_row = center_row or (pref_rows[0] if pref_rows else "I")
    anchor_ord = ord(anchor_row[0]) if anchor_row else ord("I")

    # If lowerRows sit at larger letters than center (Allu P-S > M), upper rows have smaller letters.
    # If lowerRows sit at smaller letters than center (PCX A-D < I), upper rows have larger letters.
    lower_above_anchor = any(ord(lr[0]) > anchor_ord for lr in lower_rows if lr)

    def _dir_penalty(row: str) -> int:
        r_ord = ord(row[0])
        if lower_above_anchor:
            return 0 if r_ord < anchor_ord else 1
        return 0 if r_ord > anchor_ord else 1

    valid_pref = [r for r in pref_rows if r not in lower_rows]
    valid_alt = [r for r in alt_rows if r not in lower_rows]
    seen_rows = set(pref_rows) | set(alt_rows)

    other_rows = sorted(
        [r for r in by_row.keys() if r not in seen_rows and r not in lower_rows],
        key=lambda r: (_dir_penalty(r), abs(ord(r[0]) - anchor_ord), r),
    )
    all_valid_rows = list(dict.fromkeys(valid_pref + valid_alt + other_rows))
    return valid_pref, valid_alt, other_rows, all_valid_rows, lower_rows, center_row


def _best_split_pairs_selection(
    by_row: dict[str, dict[int, str]],
    ranked_rows: list[str],
    count: int,
    target_center: float,
    center_row: str,
    aisle_breaks: dict[str, set[tuple[int, int]]] | None = None,
    row_max_map: dict[str, int] | None = None,
    exclude_corner: int = 8,
    min_pair_size: int = 2,
) -> list[str] | None:
    """Pick exact `count` seats split across consecutive pairs/blocks (e.g. 4+2, 3+3, 2+2+2)
    closest to (center_row, target_center) without picking isolated single seats or corners.
    """
    if count < min_pair_size * 2 or not ranked_rows:
        return None

    anchor_row = center_row or ranked_rows[0]
    anchor_ord = ord(anchor_row[0]) if anchor_row else ord("I")
    max_chunk = count - min_pair_size
    chunks: list[dict] = []
    run_id = 0

    for tier_idx, r in enumerate(ranked_rows):
        row_map = by_row.get(r)
        if not row_map:
            continue
        r_max = (row_max_map or {}).get(r)
        allowed = _filter_non_corner_nums(sorted(row_map.keys()), r_max, exclude_corner=exclude_corner)
        if len(allowed) < min_pair_size:
            continue
        aisles = (aisle_breaks or {}).get(r, set())
        r_ord = ord(r[0])
        for run in _contiguous_runs(allowed, aisles):
            if len(run) < min_pair_size:
                continue
            run_id += 1
            for size in range(min(len(run), max_chunk), min_pair_size - 1, -1):
                best_win = min(
                    (run[i : i + size] for i in range(len(run) - size + 1)),
                    key=lambda blk: (abs((sum(blk) / size) - target_center), abs(blk[0] - target_center)),
                )
                seat_dists = [abs(n - target_center) for n in best_win]
                chunks.append({
                    "run_id": run_id,
                    "row": r,
                    "row_ord": r_ord,
                    "tier_idx": tier_idx,
                    "size": size,
                    "labels": [row_map[n] for n in best_win],
                    "sum_dist": sum(seat_dists),
                    "sum_row_dist": abs(r_ord - anchor_ord) * size,
                    "avg_dist": sum(seat_dists) / size,
                })

    if not chunks:
        return None

    # Prioritize top-ranked chunks near center across all candidate runs
    chunks.sort(key=lambda c: (round(c["avg_dist"], 2), c["tier_idx"], -c["size"], c["row_ord"]))
    pool = chunks[:36]
    max_groups = max(2, count // min_pair_size)

    best_score: tuple | None = None
    best_labels: list[str] | None = None

    def _dfs(start_idx: int, rem: int, chosen: list[dict], used_runs: set[int]):
        nonlocal best_score, best_labels
        if rem == 0:
            row_ords = [c["row_ord"] for c in chosen]
            row_span = max(row_ords) - min(row_ords)
            span_bucket = 0 if row_span <= 1 else row_span
            avg_seat_dist = sum(c["sum_dist"] for c in chosen) / count
            avg_row_dist = sum(c["sum_row_dist"] for c in chosen) / count
            avg_tier = sum(c["tier_idx"] * c["size"] for c in chosen) / count
            score = (
                len(chosen),
                span_bucket,
                round(avg_seat_dist, 2),
                round(avg_row_dist, 2),
                round(avg_tier, 2),
                row_span,
            )
            if best_score is None or score < best_score:
                best_score = score
                ordered = sorted(chosen, key=lambda c: (c["tier_idx"], c["avg_dist"]))
                best_labels = [lbl for grp in ordered for lbl in grp["labels"]]
            return
        if len(chosen) >= max_groups:
            return
        for i in range(start_idx, len(pool)):
            c = pool[i]
            if c["size"] > rem or c["run_id"] in used_runs:
                continue
            used_runs.add(c["run_id"])
            chosen.append(c)
            _dfs(i + 1, rem - c["size"], chosen, used_runs)
            chosen.pop()
            used_runs.remove(c["run_id"])

    _dfs(0, count, [], set())
    return best_labels


def _is_must_buy_show(strategy: dict | None, date: str, profile_id: str | None) -> bool:
    """Return True when `date` & `profile_id` match seatSelectionStrategy.mustBuyDateRules."""
    mb = (strategy or {}).get("mustBuyDateRules") or {}
    if not mb.get("enabled", False):
        return False
    dates = {str(d).strip() for d in (mb.get("dates") or []) if str(d).strip()}
    profiles = set(mb.get("enabledForProfiles") or [])
    date_ok = (not dates) or (str(date).strip() in dates)
    prof_ok = (not profiles) or (profile_id in profiles)
    return date_ok and prof_ok


def pick_must_buy_seats(
    avail_labels: list[str],
    profile: dict | None,
    count: int,
    strategy: dict | None = None,
    aisle_breaks: dict[str, set[tuple[int, int]]] | None = None,
    row_max_map: dict[str, int] | None = None,
    is_topup: bool = False,
) -> tuple[list[str], str]:
    """Select best non-corner, non-lower seats for must-buy target dates (e.g. Dec 17 PCX 6 / Allu 1).

    Order (`is_topup=False`):
      1. Full `count` (6) consecutive seats: mainCenter -> preferred -> alternativeRange -> all non-lower non-corner rows closest to center.
      2. Full `count` (6) split pairs (e.g. 4+2, 3+3, 2+2+2) in valid non-lower non-corner rows closest to center.
      3. Partial fallback: `count-1..minSeatsMandatory` (5..4) in mainCenter/preferred -> 3 consecutive mainCenter seats -> 5..4 in alternativeRange / other non-corner rows -> split pairs for 5..4.

    Follow-up (`is_topup=True`):
      Search consecutive sizes `count..minPairSize` (6 -> 5 -> 4 -> 3 -> 2) across valid non-lower non-corner rows.
    """
    strategy = strategy or {}
    rules = strategy.get("mustBuyDateRules") or {}
    exclude_corner = int(rules.get("excludeCornerCount", 8))
    allow_split_pairs = bool(rules.get("allowSplitPairs", True))
    min_pair_size = int(rules.get("minPairSize", 2))
    min_mandatory = int(rules.get("minSeatsMandatory", 4))
    allow_center_3 = bool(rules.get("allowCenter3Seats", True))
    allow_outside = bool(rules.get("allowOutsideRangeNonCorner", True))

    by_row = _parse_seats_by_row(avail_labels)
    if not by_row:
        return [], "no_available_seats"

    profile = profile or {}
    seat_range = profile.get("seatRange") or {}
    pref_min = seat_range.get("min")
    pref_max = seat_range.get("max")
    alt_range = (profile.get("alternativeRange") or {}).get("seatRange") or {}
    alt_min = alt_range.get("min")
    alt_max = alt_range.get("max")

    mc = profile.get("mainCenter") or {}
    center_seats = [int(x) for x in (mc.get("seats") or [])]
    if center_seats:
        target_center = sum(center_seats) / len(center_seats)
    elif pref_min is not None and pref_max is not None:
        target_center = (pref_min + pref_max) / 2.0
    else:
        target_center = 15.0

    valid_pref, valid_alt, _, all_valid_rows, _, center_row = _rank_non_lower_rows(by_row, profile)
    mc_overlap = set(center_seats) if center_seats else None
    mc_min_ov = min(2, len(center_seats)) if center_seats else 0
    pref_corner_guard = min(4, exclude_corner)

    if is_topup:
        for k in range(count, max(min_pair_size, 2) - 1, -1):
            if center_row:
                blk = _best_block_in_rows(
                    by_row, [center_row], k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
                    must_overlap=mc_overlap, min_overlap=mc_min_ov,
                )
                if blk:
                    return blk, f"topup_main_center_{k}"
            if valid_pref:
                blk = _best_block_in_rows(
                    by_row, valid_pref, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
                )
                if blk:
                    return blk, f"topup_pref_range_{k}"
            if valid_alt:
                blk = _best_block_in_rows(
                    by_row, valid_alt, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner, num_min=alt_min, num_max=alt_max,
                )
                if blk:
                    return blk, f"topup_alt_range_{k}"
            if allow_outside and all_valid_rows:
                blk = _best_block_in_rows(
                    by_row, all_valid_rows, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner,
                    prefer_closer_to_center_across_rows=True,
                )
                if blk:
                    return blk, f"topup_non_corner_{k}"
        return [], "topup_no_non_corner_pair"

    # Phase 1: Full `count` consecutive across tiers (center -> pref -> alt -> valid upper/outer)
    if center_row:
        blk = _best_block_in_rows(
            by_row, [center_row], count, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
            must_overlap=mc_overlap, min_overlap=mc_min_ov,
        )
        if blk:
            return blk, f"dec17_main_center_{count}"
    if valid_pref:
        blk = _best_block_in_rows(
            by_row, valid_pref, count, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
        )
        if blk:
            return blk, f"dec17_pref_range_{count}"
    if valid_alt:
        blk = _best_block_in_rows(
            by_row, valid_alt, count, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=exclude_corner, num_min=alt_min, num_max=alt_max,
        )
        if blk:
            return blk, f"dec17_alt_range_{count}"
    if allow_outside and all_valid_rows:
        blk = _best_block_in_rows(
            by_row, all_valid_rows, count, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=exclude_corner,
            prefer_closer_to_center_across_rows=True,
        )
        if blk:
            return blk, f"dec17_non_corner_{count}"

    # Phase 2: Full `count` split pairs (e.g. 4+2, 3+3, 2+2+2) in valid non-lower non-corner rows
    if allow_split_pairs and count >= min_pair_size * 2:
        pair_rows = all_valid_rows if allow_outside else list(dict.fromkeys(valid_pref + valid_alt))
        split_blk = _best_split_pairs_selection(
            by_row,
            pair_rows,
            count,
            target_center,
            center_row,
            aisle_breaks=aisle_breaks,
            row_max_map=row_max_map,
            exclude_corner=exclude_corner,
            min_pair_size=min_pair_size,
        )
        if split_blk:
            return split_blk, f"dec17_split_pairs_{count}"

    # Phase 3: Partial fallback (5..4 pref/center -> 3 mainCenter -> 5..4 alt/outer -> 5..4 split)
    for k in range(count - 1, max(min_mandatory, 1) - 1, -1):
        if center_row:
            blk = _best_block_in_rows(
                by_row, [center_row], k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
                must_overlap=mc_overlap, min_overlap=mc_min_ov,
            )
            if blk:
                return blk, f"dec17_main_center_{k}"
        if valid_pref:
            blk = _best_block_in_rows(
                by_row, valid_pref, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=pref_corner_guard, num_min=pref_min, num_max=pref_max,
            )
            if blk:
                return blk, f"dec17_pref_range_{k}"

    if allow_center_3 and count >= 3 and center_row and center_seats:
        center3_ov = min(3, len(center_seats))
        blk = _best_block_in_rows(
            by_row, [center_row], 3, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=pref_corner_guard,
            must_overlap=mc_overlap, min_overlap=center3_ov,
        )
        if blk:
            return blk, "dec17_main_center_3"

    for k in range(count - 1, max(min_mandatory, 1) - 1, -1):
        if valid_alt:
            blk = _best_block_in_rows(
                by_row, valid_alt, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner, num_min=alt_min, num_max=alt_max,
            )
            if blk:
                return blk, f"dec17_alt_range_{k}"
        if allow_outside and all_valid_rows:
            blk = _best_block_in_rows(
                by_row, all_valid_rows, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner,
                prefer_closer_to_center_across_rows=True,
            )
            if blk:
                return blk, f"dec17_non_corner_{k}"

    if allow_split_pairs:
        pair_rows = all_valid_rows if allow_outside else list(dict.fromkeys(valid_pref + valid_alt))
        for k in range(count - 1, max(min_mandatory, min_pair_size * 2) - 1, -1):
            split_blk = _best_split_pairs_selection(
                by_row,
                pair_rows,
                k,
                target_center,
                center_row,
                aisle_breaks=aisle_breaks,
                row_max_map=row_max_map,
                exclude_corner=exclude_corner,
                min_pair_size=min_pair_size,
            )
            if split_blk:
                return split_blk, f"dec17_split_pairs_{k}"

    return [], "dec17_min_seats_unavailable"


def pick_reopened_seats(
    avail_labels: list[str],
    profile: dict | None,
    count: int,
    strategy: dict | None = None,
    aisle_breaks: dict[str, set[tuple[int, int]]] | None = None,
    row_max_map: dict[str, int] | None = None,
    is_topup: bool = False,
) -> tuple[list[str], str]:
    """Select best non-corner seats when a sold-out show reopens or releases seats.

    Initial hold (`is_topup=False`):
      1. Try `count` down to `minSeatsMandatory` (default 4) in `mainCenter` / `preferred_rows_in_range`.
      2. If `allowCenter3Seats` is enabled and 3 consecutive `mainCenter` seats are open on
         `mainCenter.row`, pick those 3 BEFORE any 4+ side/alternative seats.
      3. Try `count` down to `minSeatsMandatory` in `alternativeRange`.
      4. If `allowOutsideRangeNonCorner`, try `count` down to `minSeatsMandatory` across all
         non-front non-corner rows closest to `target_center`.

    Follow-up watch (`is_topup=True`):
      Search sizes `count` down to `2` (`6 -> 5 -> 4 -> 3 -> 2`) across tiers, non-corner only.
    """
    strategy = strategy or {}
    rules = strategy.get("reopenedRules") or {}
    min_mandatory = int(rules.get("minSeatsMandatory", 4))
    allow_center_3 = bool(rules.get("allowCenter3Seats", True))
    exclude_corner = int(rules.get("excludeCornerCount", 4))
    allow_outside = bool(rules.get("allowOutsideRangeNonCorner", True))

    by_row = _parse_seats_by_row(avail_labels)
    if not by_row:
        return [], "no_available_seats"

    profile = profile or {}
    pref_rows = [r.upper() for r in (profile.get("rows") or [])]
    seat_range = profile.get("seatRange") or {}
    pref_min = seat_range.get("min")
    pref_max = seat_range.get("max")

    alt_cfg = profile.get("alternativeRange") or {}
    alt_rows = [r.upper() for r in (alt_cfg.get("rows") or [])]
    alt_range = alt_cfg.get("seatRange") or {}
    alt_min = alt_range.get("min")
    alt_max = alt_range.get("max")

    mc = profile.get("mainCenter") or {}
    center_row = (mc.get("row") or "").upper()
    center_seats = [int(x) for x in (mc.get("seats") or [])]
    if center_seats:
        target_center = sum(center_seats) / len(center_seats)
    elif pref_min is not None and pref_max is not None:
        target_center = (pref_min + pref_max) / 2.0
    else:
        target_center = 15.0

    valid_pref, valid_alt, _, all_non_front_rows, _, center_row = _rank_non_lower_rows(by_row, profile)
    pref_rows = valid_pref
    alt_rows = valid_alt

    mc_overlap = set(center_seats) if center_seats else None
    mc_min_ov = min(2, len(center_seats)) if center_seats else 0

    if is_topup:
        for k in range(count, 1, -1):
            if center_row:
                blk = _best_block_in_rows(
                    by_row, [center_row], k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner, num_min=pref_min, num_max=pref_max,
                    must_overlap=mc_overlap, min_overlap=mc_min_ov,
                )
                if blk:
                    return blk, f"topup_main_center_{k}"
            if pref_rows:
                blk = _best_block_in_rows(
                    by_row, pref_rows, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner, num_min=pref_min, num_max=pref_max,
                )
                if blk:
                    return blk, f"topup_pref_range_{k}"
            if alt_rows:
                blk = _best_block_in_rows(
                    by_row, alt_rows, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner, num_min=alt_min, num_max=alt_max,
                )
                if blk:
                    return blk, f"topup_alt_range_{k}"
            if allow_outside and all_non_front_rows:
                blk = _best_block_in_rows(
                    by_row, all_non_front_rows, k, target_center,
                    aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                    exclude_corner=exclude_corner,
                    prefer_closer_to_center_across_rows=True,
                )
                if blk:
                    return blk, f"topup_non_corner_{k}"
        return [], "topup_no_non_corner_pair"

    # Initial reopened hold (`is_topup=False`)
    # 1. Try count down to min_mandatory (6..4) in main_center & preferred_rows_in_range
    for k in range(count, max(min_mandatory, 1) - 1, -1):
        if center_row:
            blk = _best_block_in_rows(
                by_row, [center_row], k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner, num_min=pref_min, num_max=pref_max,
                must_overlap=mc_overlap, min_overlap=mc_min_ov,
            )
            if blk:
                return blk, f"reopened_main_center_{k}"
        if pref_rows:
            blk = _best_block_in_rows(
                by_row, pref_rows, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner, num_min=pref_min, num_max=pref_max,
            )
            if blk:
                return blk, f"reopened_pref_range_{k}"

    # 2. Exception: 3 consecutive seats in mainCenter beat 4+ side/alt seats elsewhere
    if allow_center_3 and count >= 3 and center_row and center_seats:
        center3_ov = min(3, len(center_seats))
        blk = _best_block_in_rows(
            by_row, [center_row], 3, target_center,
            aisle_breaks=aisle_breaks, row_max_map=row_max_map,
            exclude_corner=exclude_corner,
            must_overlap=mc_overlap, min_overlap=center3_ov,
        )
        if blk:
            return blk, "reopened_main_center_3"

    # 3. Try count down to min_mandatory (6..4) in alternativeRange
    for k in range(count, max(min_mandatory, 1) - 1, -1):
        if alt_rows:
            blk = _best_block_in_rows(
                by_row, alt_rows, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner, num_min=alt_min, num_max=alt_max,
            )
            if blk:
                return blk, f"reopened_alt_range_{k}"

    # 4. Try count down to min_mandatory (6..4) anywhere non-corner & non-front, closest to center
    if allow_outside and all_non_front_rows:
        for k in range(count, max(min_mandatory, 1) - 1, -1):
            blk = _best_block_in_rows(
                by_row, all_non_front_rows, k, target_center,
                aisle_breaks=aisle_breaks, row_max_map=row_max_map,
                exclude_corner=exclude_corner,
                prefer_closer_to_center_across_rows=True,
            )
            if blk:
                return blk, f"reopened_non_corner_{k}"

    return [], "reopened_min_seats_unavailable"


def find_alternative_seat_blocks(
    available_labels: list[str],
    profile: dict | None,
    count: int,
    max_blocks: int = 10,
) -> str:
    """
    Build a concise human-readable summary of alternative available seats
    when the user's preferred row/number range is full.
    """
    by_row: dict[str, list[int]] = {}
    for raw in available_labels:
        parsed = parse_seat_label(raw)
        if not parsed:
            continue
        row, num = parsed
        by_row.setdefault(row, []).append(num)

    if not by_row:
        return "No available seats found on layout."

    main_center = (profile or {}).get("mainCenter") or {}
    center_row = (main_center.get("row") or "").upper()
    center_seats = [int(x) for x in (main_center.get("seats") or [])]
    seat_range = (profile or {}).get("seatRange") or {}
    min_num = seat_range.get("min")
    max_num = seat_range.get("max")
    pref_rows = [str(r).upper() for r in ((profile or {}).get("rows") or [])]

    if center_seats:
        target_center = sum(center_seats) / len(center_seats)
    elif min_num is not None and max_num is not None:
        target_center = (min_num + max_num) / 2.0
    else:
        target_center = 15.0

    anchor_row = center_row or (pref_rows[0] if pref_rows else sorted(by_row.keys())[0])
    ordered_rows = sorted(by_row.keys(), key=lambda r: _row_distance(r, anchor_row))

    found_blocks: list[str] = []
    for r in ordered_rows:
        nums = sorted(set(by_row[r]))
        blocks = _find_consecutive_blocks(nums, count, target_center, None, None)
        if blocks:
            best_strs = []
            for _, blk in blocks[:2]:
                best_strs.append(f"{r}{blk[0]}-{r}{blk[-1]}" if count > 1 else f"{r}{blk[0]}")
            found_blocks.append(f"Row {r}: {', '.join(best_strs)}")
        if len(found_blocks) >= max_blocks:
            break

    if found_blocks:
        return " | ".join(found_blocks)

    # Fallback: no consecutive block of `count` exists anywhere — list rows with scattered seats
    scattered = []
    for r in ordered_rows[:6]:
        nums = sorted(set(by_row[r]))
        sample = ", ".join(f"{r}{n}" for n in nums[:6])
        more = f" (+{len(nums) - 6})" if len(nums) > 6 else ""
        scattered.append(f"Row {r}: {sample}{more}")
    return "No consecutive block of " + str(count) + "; scattered seats -> " + " | ".join(scattered)


# ── Notifications ──────────────────────────────────────────────────────────────
def notify_order_ready(
    cfg: dict,
    theatre_label: str,
    date: str,
    show_time: str,
    order_url: str,
    seat_summary: str,
    reason: str,
    no_notify: bool = False,
    log: logging.Logger | None = None,
    qr_image_path: Path | None = None,
):
    if no_notify:
        return
    title = f"SEATS HELD - PAY NOW ({date} @ {show_time})"
    if qr_image_path and qr_image_path.exists():
        body = (
            f"Your seats are held at {theatre_label}!\n"
            f"Showtime: {show_time}\n"
            f"Seats: {seat_summary} [{reason}]\n"
            f"Scan the UPI QR code below from your phone (or pay in the open Chrome window on your laptop):\n{order_url}"
        )
        content_msg = f"**SEATS HELD! Scan UPI QR below (or pay on laptop):**\n{order_url}"
    else:
        body = (
            f"Your seats are held at {theatre_label}!\n"
            f"Showtime: {show_time}\n"
            f"Seats: {seat_summary} [{reason}]\n"
            f"The real Chrome 'booking' window is open & untouched on your laptop — pay directly there (or via Chrome Remote Desktop from your phone):\n{order_url}"
        )
        content_msg = f"**SEATS HELD IN CHROME! Pay on your laptop (or Chrome Remote Desktop):**\n{order_url}"

    embed = {
        "title": title[:256],
        "description": body[:4096],
        "url": order_url,
        "color": 5763719,
        "footer": {"text": f"{theatre_label} | {date} | Auto-Seat Bot"},
        "fields": [
            {"name": "Seats", "value": seat_summary, "inline": True},
            {"name": "Showtime", "value": show_time or "N/A", "inline": True},
            {"name": "Selection", "value": reason, "inline": True},
        ],
    }
    if qr_image_path and qr_image_path.exists():
        embed["image"] = {"url": f"attachment://{qr_image_path.name}"}

    send_discord_embeds(
        cfg,
        content_msg,
        [embed],
        allow_everyone=True,
        username="BMS Seat Bot",
        log=log,
        file_path=qr_image_path,
    )
    send_ntfy(cfg, title, body, url=order_url, priority="urgent", tags="ticket,link", file_path=qr_image_path, log=log)


def notify_qr_expiring_warning(
    cfg: dict,
    theatre_label: str,
    date: str,
    show_time: str,
    seat_summary: str,
    seconds_left: int,
    no_notify: bool = False,
    log: logging.Logger | None = None,
):
    if no_notify:
        return
    title = f"OLD QR EXPIRING IN {seconds_left}s - DO NOT PAY ON OLD QR"
    body = (
        f"Old UPI QR for {theatre_label} ({date} @ {show_time}, Seats: {seat_summary}) "
        f"expires in ~{seconds_left}s.\n"
        f"DO NOT scan/pay the old QR — a fresh QR will be sent in ~20s!"
    )
    embed = {
        "title": title[:256],
        "description": body[:4096],
        "color": 16724787,  # red-orange warning
        "footer": {"text": f"{theatre_label} | {date} | QR Expiry Guard"},
    }
    send_discord_embeds(
        cfg,
        f"**⚠️ {title}**\nWait for the new QR before paying!",
        [embed],
        allow_everyone=True,
        username="BMS Seat Bot",
        log=log,
    )
    send_ntfy(cfg, title, body, priority="urgent", tags="warning,hourglass", log=log)


def notify_qr_regenerated(
    cfg: dict,
    theatre_label: str,
    date: str,
    show_time: str,
    order_url: str,
    seat_summary: str,
    attempt: int,
    qr_image_path: Path | None = None,
    no_notify: bool = False,
    log: logging.Logger | None = None,
):
    if no_notify:
        return
    title = f"NEW UPI QR READY #{attempt} ({date} @ {show_time})"
    body = (
        f"Fresh UPI QR generated for {theatre_label} (Seats: {seat_summary})!\n"
        f"Valid for ~5 minutes — scan this new QR to pay:\n{order_url}"
    )
    embed = {
        "title": title[:256],
        "description": body[:4096],
        "url": order_url,
        "color": 5763719,
        "footer": {"text": f"{theatre_label} | {date} | Refreshed QR #{attempt}"},
    }
    if qr_image_path and qr_image_path.exists():
        embed["image"] = {"url": f"attachment://{qr_image_path.name}"}

    send_discord_embeds(
        cfg,
        f"**🔄 NEW UPI QR #{attempt} READY — Scan this one to pay:**\n{order_url}",
        [embed],
        allow_everyone=True,
        username="BMS Seat Bot",
        log=log,
        file_path=qr_image_path,
    )
    send_ntfy(cfg, title, body, url=order_url, priority="urgent", tags="arrows_counterclockwise,ticket", file_path=qr_image_path, log=log)


def notify_seats_unavailable(
    cfg: dict,
    theatre_label: str,
    date: str,
    show_time: str,
    show_url: str,
    reason: str,
    no_notify: bool = False,
    log: logging.Logger | None = None,
    alternatives: str = "",
):
    if no_notify:
        return
    title = f"Preferred Seats Full ({date} @ {show_time})"
    alt_line = f"\nAlternative seats found:\n{alternatives}" if alternatives else ""
    body = (
        f"Preferred seats/range are full at {theatre_label} ({show_time}) [{reason}]."
        f"{alt_line}\n\nOpen BMS to pick manually:\n{show_url}"
    )
    fields = [{"name": "Showtime", "value": show_time or "N/A", "inline": True}]
    if alternatives:
        fields.append({"name": "Alternative Seats Found", "value": alternatives[:1024], "inline": False})
    embed = {
        "title": title[:256],
        "description": body[:4096],
        "url": show_url,
        "color": 16753920,
        "footer": {"text": f"{theatre_label} | {date} | Auto-Seat Bot"},
        "fields": fields,
    }
    send_discord_embeds(
        cfg,
        f"**{title}**\n{show_url}",
        [embed],
        allow_everyone=True,
        username="BMS Seat Bot",
        log=log,
    )
    send_ntfy(cfg, title, body, url=show_url, priority="high", tags="warning,ticket", log=log)


# ── Browser & BMS DOM interaction ──────────────────────────────────────────────
def _resolve_chrome_profile_for_slot(
    browser_cfg: dict, slot_index: int
) -> tuple[str, str]:
    """
    Resolve (profile_display_name, chrome_profile_directory) for a given slot_index (1-based).
    Supports looking up 'booking', 'booking-1'..'booking-4' in Chrome's Local State.
    """
    names = list(browser_cfg.get("chromeProfileNames") or ["booking", "booking-1", "booking-2", "booking-3", "booking-4"])
    dirs = list(browser_cfg.get("chromeProfileDirectories") or [])
    idx = max(0, slot_index - 1) if slot_index >= 1 else 0
    prof_name = names[idx] if idx < len(names) else f"booking-{idx}"
    prof_dir = dirs[idx] if idx < len(dirs) else browser_cfg.get("chromeProfileDirectory", "booking")

    user_data_dir = browser_cfg.get("chromeUserDataDir", "")
    if user_data_dir:
        local_state = Path(user_data_dir) / "Local State"
        if local_state.exists():
            try:
                info = json.loads(local_state.read_text(encoding="utf-8")).get("profile", {}).get("info_cache", {})
                for d_key, meta in info.items():
                    if str(meta.get("name", "")).strip().lower() == prof_name.lower():
                        prof_dir = d_key
                        break
            except Exception:
                pass
    return prof_name, prof_dir


async def launch_browser(
    pw,
    visible: bool = False,
    browser_cfg: dict | None = None,
    log: logging.Logger | None = None,
    slot_index: int = 0,
):
    browser_cfg = browser_cfg or {}
    log = log or logging.getLogger("book-seats")
    use_chrome = bool(browser_cfg.get("useChromeProfile", False))
    show_window = visible or use_chrome or slot_index >= 1
    offset_x = 80 + max(0, slot_index - 1) * 40
    offset_y = 60 + max(0, slot_index - 1) * 30
    window_pos = f"--window-position={offset_x},{offset_y}" if show_window else "--window-position=-32000,-32000"
    common_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        window_pos,
        "--window-size=1366,768",
    ]

    if use_chrome:
        channel = browser_cfg.get("chromeChannel", "chrome")
        user_data_dir = browser_cfg.get("chromeUserDataDir", "")
        prof_name, prof_dir = _resolve_chrome_profile_for_slot(browser_cfg, slot_index)
        fallback_root = Path(browser_cfg.get("fallbackUserDataDir", "./.state/chrome-profiles"))
        slot_fallback_dir = fallback_root / prof_name

        if slot_index <= 1 and user_data_dir and Path(user_data_dir).exists():
            try:
                log.info(f"Launching Chrome profile '{prof_name}' ({prof_dir}) from {user_data_dir}...")
                ctx = await pw.chromium.launch_persistent_context(
                    user_data_dir=user_data_dir,
                    channel=channel,
                    headless=False,
                    args=common_args + [f"--profile-directory={prof_dir}"],
                    viewport={"width": 1366, "height": 768},
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                )
                await Stealth().apply_stealth_async(ctx)
                await ctx.add_init_script(CANVAS_HOOK_JS)
                await install_asset_blocker(ctx, block_styles_and_images=False)
                return None, ctx
            except Exception as exc:
                log.warning(
                    f"Could not open main Chrome profile '{prof_name}' ({prof_dir}) "
                    f"(Chrome may already be open): {exc}. Using dedicated profile at {slot_fallback_dir}..."
                )

        slot_fallback_dir.mkdir(parents=True, exist_ok=True)
        try:
            log.info(f"Launching dedicated Chrome profile '{prof_name}' at {slot_fallback_dir}...")
            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=str(slot_fallback_dir),
                channel=channel,
                headless=False,
                args=common_args,
                viewport={"width": 1366, "height": 768},
                locale="en-IN",
                timezone_id="Asia/Kolkata",
            )
            await Stealth().apply_stealth_async(ctx)
            await ctx.add_init_script(CANVAS_HOOK_JS)
            return None, ctx
        except Exception as exc:
            log.warning(f"Dedicated Chrome profile '{prof_name}' failed ({exc}); using isolated Chrome window.")

        if slot_index >= 1:
            try:
                browser = await pw.chromium.launch(
                    channel=channel,
                    headless=False,
                    args=common_args,
                )
                ctx = await browser.new_context(
                    viewport={"width": 1366, "height": 768},
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                )
                await Stealth().apply_stealth_async(ctx)
                await ctx.add_init_script(CANVAS_HOOK_JS)
                return browser, ctx
            except Exception as exc:
                log.warning(f"Isolated Chrome launch failed ({exc}); using bundled Chromium.")

    browser = await pw.chromium.launch(headless=False, args=common_args)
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
    await ctx.add_init_script(CANVAS_HOOK_JS)
    return browser, ctx


def is_cloudflare_block(title: str, html_len: int) -> bool:
    return "Attention Required" in title or ("Cloudflare" in title and html_len < 20_000)


async def extract_sessions_from_page(page) -> list[dict]:
    html = await page.content()
    sessions: list[dict] = []
    for m in re.finditer(r'"Event"\s*:\s*\[\s*\{', html):
        arr_start = html.find("[", m.start())
        if arr_start == -1:
            continue
        depth = 0
        in_str = False
        escape = False
        end = arr_start
        for pos in range(arr_start, len(html)):
            ch = html[pos]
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
                        end = pos + 1
                        break
        try:
            events = json.loads(html[arr_start:end])
        except Exception:
            continue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ev_title = ev.get("EventTitle") or ev.get("EventName") or ""
            for ce in (ev.get("ChildEvents") or [ev]):
                if not isinstance(ce, dict):
                    continue
                movie = ce.get("EventName") or ev_title
                ce_dim = ce.get("EventDimension") or ev.get("Dimension") or ""
                # Primary BMS structure: ce["ShowTimes"]
                for sess in (ce.get("ShowTimes") or []):
                    if not isinstance(sess, dict):
                        continue
                    sid = str(sess.get("SessionId") or sess.get("Id") or "")
                    stime = str(sess.get("ShowTime") or sess.get("STime") or "").strip()
                    if not stime:
                        continue
                    avail = str(sess.get("AvailStatus", ""))
                    screen = str(sess.get("ScreenName") or "")
                    dim = str(sess.get("Dimension") or ce_dim or "")
                    attr = str(sess.get("Attributes") or sess.get("SessionAttributes") or "")
                    sessions.append({
                        "sessionId": sid,
                        "time": stime,
                        "avail": avail,
                        "screen": screen,
                        "dimension": dim,
                        "attr": attr,
                        "movie": movie,
                    })
    return sessions


async def click_show_session(
    page,
    session_id: str | None,
    show_time: str | None,
    movie_name: str = "",
    log: logging.Logger | None = None,
    attr: str = "",
    dimension: str = "",
    screen: str = "",
) -> bool:
    log = log or logging.getLogger("book-seats")

    # Strategy 1: BMS React showtime pill: <div role="button" aria-label="Book 08:00 AM">
    if show_time:
        clicked_label = await page.evaluate(
            """({timeStr, movieStr, attrStr, dimStr, screenStr}) => {
                const tUpper = timeStr.trim().toUpperCase();
                const btns = Array.from(document.querySelectorAll('[role="button"][aria-label]'))
                    .filter(b => (b.getAttribute('aria-label') || '').toUpperCase().includes(tUpper));
                if (!btns.length) return null;

                const mNorm = movieStr ? movieStr.split('(')[0].trim().toLowerCase() : '';
                const attrNorm = (attrStr || '').trim().toLowerCase();
                const dimNorm = (dimStr || '').trim().toLowerCase();
                const screenNorm = (screenStr || '').trim().toLowerCase();

                let bestBtn = null;
                let bestScore = -9999;
                let bestInfo = '';

                for (const b of btns) {
                    const btnText = (b.innerText || '').trim().toLowerCase();
                    let rowText = '';
                    let p = b;
                    let foundMovie = !mNorm;
                    for (let i = 0; i < 8 && p; i++) {
                        const txt = (p.innerText || '');
                        if (mNorm && txt.toLowerCase().includes(mNorm)) {
                            rowText = txt.toLowerCase();
                            foundMovie = true;
                            break;
                        }
                        p = p.parentElement;
                    }
                    if (!foundMovie) continue;

                    let score = 10;
                    if (attrNorm) {
                        if (btnText.includes(attrNorm)) {
                            score += 200;
                        } else {
                            // Check distinguishing keyword (e.g. pcx, dolby, barco)
                            const kw = attrNorm.split(/[\\/,]+/).pop().trim();
                            if (kw && btnText.includes(kw)) score += 120;
                            else score -= 200;
                        }
                    } else {
                        // No attribute expected: prefer plain time pill (avoid Screen 1/6 when targeting Screen 5)
                        if (btnText === tUpper.toLowerCase()) score += 50;
                        else score -= 30;
                    }

                    if (dimNorm && rowText.includes(dimNorm)) score += 80;
                    if (screenNorm && (btnText.includes(screenNorm) || rowText.includes(screenNorm))) score += 40;

                    if (score > bestScore) {
                        bestScore = score;
                        bestBtn = b;
                        bestInfo = `${b.getAttribute('aria-label')} [${(b.innerText || '').replace(/\\s+/g, ' ').trim()}] (score=${score})`;
                    }
                }

                if (bestBtn && bestScore > 0) {
                    bestBtn.click();
                    return bestInfo;
                }
                return null;
            }""",
            {
                "timeStr": show_time.strip(),
                "movieStr": movie_name or "",
                "attrStr": attr or "",
                "dimStr": dimension or "",
                "screenStr": screen or "",
            },
        )
        if clicked_label:
            log.info(f"  Clicked showtime pill: {clicked_label}")
            return True
        if attr or dimension:
            log.warning(
                f"  No showtime pill matched exact screen/format "
                f"(time={show_time!r}, attr={attr!r}, dim={dimension!r}). Aborting click to avoid wrong screen."
            )
            return False

    # Strategy 2: Legacy anchor / data-session-id
    if session_id:
        for sel in (
            f"a[href*='{session_id}']",
            f"[data-session-id='{session_id}']",
            f"[data-id='{session_id}']",
        ):
            try:
                loc = page.locator(sel).first
                await loc.wait_for(timeout=3000)
                await loc.click()
                log.info(f"  Clicked session {session_id} via {sel}")
                return True
            except Exception:
                continue

    if show_time:
        try:
            loc = page.locator(f"text={show_time}").first
            await loc.wait_for(timeout=3000)
            await loc.click()
            log.info(f"  Clicked showtime text {show_time}")
            return True
        except Exception:
            pass

    return False


async def handle_seat_count_modal(page, count: int, log: logging.Logger):
    """BMS shows 'How many seats?' modal with an <input type='range'> overlay over li#quantity-N."""
    try:
        await page.wait_for_selector("button:has-text('Select Seats')", timeout=12_000)
        await page.evaluate(
            """(n) => {
                const li = document.getElementById('quantity-' + n);
                if (li) li.click();
            }""",
            count,
        )
        await page.wait_for_timeout(400)
        await page.locator("button:has-text('Select Seats')").first.click()
        log.info(f"  Selected seat count {count} and clicked 'Select Seats'")
        await page.wait_for_timeout(3000)
    except Exception:
        pass


async def extract_canvas_seats(page) -> tuple[dict[str, tuple[float, float]], dict[str, set[tuple[int, int]]]]:
    """
    Parse seat labels + viewport (px, py) coordinates from BMS's hooked canvas draws,
    plus physical aisle breaks per row detected from horizontal pixel gaps.
    Returns ({ 'M19': (px, py), ... }, { 'H': {(14, 15)}, ... }).
    """
    raw_res = await page.evaluate(
        """() => {
            const items = window.__bmsDraws || [];
            const rowLabels = window.__bmsRowDraws || [];
            const rowGroups = [];
            for (const it of items) {
                let g = rowGroups.find(r => Math.abs(r.py - it.py) < 10);
                if (!g) { g = {py: it.py, items: []}; rowGroups.push(g); }
                g.items.push(it);
            }
            const out = {};
            const rowAllSeats = {};
            for (const g of rowGroups) {
                g.items.sort((a, b) => a.px - b.px);
                const digits = g.items.filter(i => /^\\d$/.test(i.t) && (i.fill === '#666666' || i.fill === '#ffffff'));
                if (!digits.length) continue;
                let bestRow = null;
                let bestDist = 15;
                for (const rl of rowLabels) {
                    const dist = Math.abs(rl.py - g.py);
                    if (dist < bestDist) { bestDist = dist; bestRow = rl.t; }
                }
                if (!bestRow) continue;
                let cur = null;
                const seatsInRow = [];
                for (const d of digits) {
                    if (cur && Math.abs(d.px - cur.lastX) < 15 && d.fill === cur.fill) {
                        cur.num += d.t;
                        cur.lastX = d.px;
                        cur.px = (cur.px + d.px) / 2;
                    } else {
                        if (cur) {
                            const n = parseInt(cur.num, 10);
                            seatsInRow.push({n, px: cur.px});
                            if (cur.fill === '#666666') {
                                out[bestRow + String(n)] = [cur.px, g.py];
                            }
                        }
                        cur = {num: d.t, px: d.px, lastX: d.px, fill: d.fill};
                    }
                }
                if (cur) {
                    const n = parseInt(cur.num, 10);
                    seatsInRow.push({n, px: cur.px});
                    if (cur.fill === '#666666') {
                        out[bestRow + String(n)] = [cur.px, g.py];
                    }
                }
                rowAllSeats[bestRow] = seatsInRow;
            }
            const aisles = {};
            for (const [r, arr] of Object.entries(rowAllSeats)) {
                if (arr.length < 3) continue;
                const diffs = [];
                for (let i = 1; i < arr.length; i++) {
                    if (Math.abs(arr[i].n - arr[i-1].n) === 1) {
                        diffs.push(Math.abs(arr[i].px - arr[i-1].px));
                    }
                }
                if (!diffs.length) continue;
                diffs.sort((a, b) => a - b);
                const medianDx = diffs[Math.floor(diffs.length / 2)];
                if (arr.length) {
                    (aisles.__rowMax__ = aisles.__rowMax__ || {})[r] = Math.max(...arr.map(x => x.n));
                }
                for (let i = 1; i < arr.length; i++) {
                    const dx = Math.abs(arr[i].px - arr[i-1].px);
                    if (Math.abs(arr[i].n - arr[i-1].n) === 1 && dx > medianDx * 1.65) {
                        (aisles[r] = aisles[r] || []).push([Math.min(arr[i].n, arr[i-1].n), Math.max(arr[i].n, arr[i-1].n)]);
                    }
                }
            }
            return {out, aisles};
        }"""
    )
    coords = {k: (float(v[0]), float(v[1])) for k, v in (raw_res.get("out") or {}).items()}
    raw_aisles = dict(raw_res.get("aisles") or {})
    raw_row_max = raw_aisles.pop("__rowMax__", {}) or {}
    row_max_map = {str(r).upper(): int(m) for r, m in raw_row_max.items()}
    aisle_breaks = {
        r: {(int(a), int(b)) for a, b in pairs}
        for r, pairs in raw_aisles.items()
    }
    return coords, aisle_breaks, row_max_map


async def extract_available_seat_labels(page, zone: str | None) -> list[str]:
    """Extract all available seat labels from DOM (fallback if canvas hook has no data)."""
    return await page.evaluate(
        """() => {
            const avail = [];
            const seen = new Set();
            const candidates = document.querySelectorAll("[data-seat-id], [class*='seat'], [class*='Seat']");
            for (const el of candidates) {
                const cls = (el.className || '').toString().toLowerCase();
                const status = (el.getAttribute('data-status') || '').toLowerCase();
                if (
                    cls.includes('sold') || cls.includes('booked') ||
                    cls.includes('blocked') || cls.includes('unavail') ||
                    cls.includes('disabled') || status === 'sold' || status === 'booked'
                ) continue;
                const label = (
                    el.getAttribute('data-seat-id') || el.getAttribute('aria-label') ||
                    el.getAttribute('title') || el.innerText || ''
                ).trim();
                if (/^[A-Z]{1,2}[\\s\\-_]*\\d{1,3}$/i.test(label) && !seen.has(label.toUpperCase())) {
                    seen.add(label.toUpperCase());
                    avail.push(label.toUpperCase());
                }
            }
            return avail;
        }"""
    )


async def click_seats_by_labels(page, labels: list[str], log: logging.Logger) -> list[str]:
    clicked: list[str] = []
    for label in labels:
        parsed = parse_seat_label(label)
        compact = f"{parsed[0]}{parsed[1]}" if parsed else label
        for sel in (
            f"[data-seat-id='{label}']",
            f"[data-seat-id='{compact}']",
            f"[aria-label*='{compact}']",
            f"[title*='{compact}']",
            f"a:text-is('{compact}')",
            f"div:text-is('{compact}')",
        ):
            try:
                elem = page.locator(sel).first
                await elem.wait_for(timeout=2000)
                await elem.click()
                clicked.append(compact)
                log.info(f"  Clicked seat {compact}")
                await page.wait_for_timeout(300)
                break
            except Exception:
                continue
    return clicked


async def click_proceed(page, log: logging.Logger) -> bool:
    for sel in (
        "button:has-text('Pay')",
        "button:has-text('Proceed')",
        "a:has-text('Pay')",
        "a:has-text('Proceed')",
        "[class*='proceed']",
        "[class*='Proceed']",
    ):
        try:
            btn = page.locator(sel).first
            await btn.wait_for(timeout=4000)
            await btn.click()
            log.info(f"  Clicked proceed ({sel})")
            await page.wait_for_timeout(2000)
            return True
        except Exception:
            continue
    return False


async def handle_post_pay_modals(page, log: logging.Logger):
    """Click 'Accept' on Terms & Conditions (and 'Skip' on F&B upsell if shown) after clicking Pay."""
    for label, selectors in (
        ("Terms & Conditions Accept", ("button:text-is('Accept')", "[role='button']:text-is('Accept')", "div:text-is('Accept')")),
        ("F&B Skip", ("button:text-is('Skip')", "[role='button']:text-is('Skip')", "div:text-is('Skip')", "span:text-is('Skip')")),
        ("Continue / Proceed", ("button:text-is('Continue')", "button:text-is('Proceed')")),
    ):
        for sel in selectors:
            try:
                btn = page.locator(sel).first
                await btn.wait_for(timeout=3000)
                await btn.click()
                log.info(f"  Clicked {label} ({sel})")
                await page.wait_for_timeout(2000)
                break
            except Exception:
                continue


async def fill_contact_details(page, email: str, phone: str, timeout_ms: int, log: logging.Logger):
    try:
        await page.wait_for_selector(
            "input[type='email'], input[placeholder*='email' i], input[name*='email' i]",
            timeout=min(timeout_ms, 10_000),
        )
    except PWTimeout:
        log.info("  Contact form not shown (skipped or already logged in)")
        return

    for sel in ("input[type='email']", "input[placeholder*='email' i]", "input[name*='email' i]"):
        try:
            f = page.locator(sel).first
            await f.wait_for(timeout=2500)
            await f.fill(email)
            log.info(f"  Filled email: {email}")
            break
        except Exception:
            continue

    for sel in (
        "input[type='tel']",
        "input[placeholder*='mobile' i]",
        "input[placeholder*='phone' i]",
        "input[name*='mobile' i]",
    ):
        try:
            f = page.locator(sel).first
            await f.wait_for(timeout=2500)
            await f.fill(phone)
            log.info(f"  Filled phone: {phone}")
            break
        except Exception:
            continue

    for sel in ("button:has-text('Submit')", "button[type='submit']", "button:has-text('Continue')"):
        try:
            btn = page.locator(sel).first
            await btn.wait_for(timeout=3000)
            await btn.click()
            log.info("  Submitted contact details")
            await page.wait_for_timeout(2500)
            return
        except Exception:
            continue


async def capture_upi_qr_screenshot(page, out_path: Path, log: logging.Logger) -> Path | None:
    """
    On BMS order-summary page, click 'Pay by any UPI App' -> 'Scan QR code',
    wait for the QR to render, and save a screenshot for Discord.
    """
    try:
        await page.wait_for_timeout(1500)
        for sel in (
            "text=Pay by any UPI App",
            "div:has-text('Pay by any UPI App')",
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0:
                    await loc.click()
                    await page.wait_for_timeout(600)
                    break
            except Exception:
                continue

        clicked_qr = False
        for sel in (
            "text=Scan QR code",
            "div:has-text('Scan QR code')",
            "button:has-text('Scan QR code')",
            "text=Generate QR",
        ):
            try:
                loc = page.locator(sel).first
                await loc.wait_for(timeout=4000)
                await loc.click()
                clicked_qr = True
                log.info(f"  Clicked '{sel}' to generate UPI QR")
                break
            except Exception:
                continue

        if clicked_qr:
            await page.wait_for_timeout(3000)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(out_path), full_page=False)
        log.info(f"  Saved payment/QR screenshot -> {out_path}")
        return out_path
    except Exception as exc:
        log.warning(f"  Could not capture UPI QR screenshot: {exc}")
        return None


async def read_page_qr_seconds_left(page) -> int | None:
    """
    Try reading BMS's on-page mm:ss countdown timer (e.g. '04:32') if visible.
    Returns remaining seconds or None if not found.
    """
    try:
        txt = await page.evaluate("() => document.body ? document.body.innerText : ''")
        if not txt:
            return None
        # Look for mm:ss near QR/time/expires/pay hints first, then general 00:00..09:59
        m = re.search(r"(?:time|expir|left|valid|qr|min)[^\n]{0,40}\b(0\d):([0-5]\d)\b", txt, re.IGNORECASE)
        if not m:
            m = re.search(r"\b(0[0-5]):([0-5]\d)\b", txt)
        if m:
            return int(m.group(1)) * 60 + int(m.group(2))
    except Exception:
        pass
    return None


async def regenerate_upi_qr_on_page(
    page, out_path: Path, log: logging.Logger
) -> tuple[Path | None, bool]:
    """
    Attempt to regenerate the UPI QR code on the open order-summary page.
    Returns (qr_path, session_timed_out).
    """
    try:
        txt = await page.evaluate("() => document.body ? document.body.innerText : ''")
        if re.search(r"Session Timed out|Session has expired|Start Again", txt, re.IGNORECASE):
            log.warning("  BMS session timed out on order-summary; full re-book needed.")
            return None, True

        # Try direct Regenerate / Refresh / Scan QR buttons first
        clicked = False
        for sel in (
            "button:has-text('Regenerate')",
            "div:text-is('Regenerate QR')",
            "text=Refresh QR",
            "text=Generate New QR",
            "text=Scan QR code",
            "div:has-text('Scan QR code')",
        ):
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0:
                    await loc.click()
                    clicked = True
                    log.info(f"  Clicked '{sel}' to regenerate QR")
                    break
            except Exception:
                continue

        if not clicked:
            # Toggle payment tab away and back to UPI -> Scan QR code to force a fresh QR
            for tab_sel in ("text=Net Banking", "text=Mobile Wallets"):
                try:
                    tloc = page.locator(tab_sel).first
                    if await tloc.count() > 0:
                        await tloc.click()
                        await page.wait_for_timeout(500)
                        break
                except Exception:
                    continue
            qr_path = await capture_upi_qr_screenshot(page, out_path, log)
            return qr_path, False

        await page.wait_for_timeout(3000)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(out_path), full_page=False)
        log.info(f"  Saved refreshed QR screenshot -> {out_path}")
        return out_path, False
    except Exception as exc:
        log.warning(f"  QR regeneration error: {exc}")
        return None, False


async def wait_for_order_summary(page, timeout_ms: int) -> str | None:
    try:
        await page.wait_for_url("**/order-summary/**", timeout=timeout_ms)
        return page.url
    except PWTimeout:
        if "order-summary" in page.url:
            return page.url
        html = await page.content()
        m = re.search(r"https://in\.bookmyshow\.com/order-summary/[A-Z0-9]+/[A-Z]+", html)
        return m.group(0) if m else None


def _resolve_contact_for_slot(cfg: dict, slot_index: int = 0) -> tuple[str, str]:
    """Pick a contact credential (email, phone) from cfg['contacts'] assigned to this slot.

    Slots 1..N map deterministically to contacts[0..N-1] (wrapping modulo len(contacts)).
    Slot 0 (direct CLI run) uses contacts[0]. Falls back to cfg['contact'].
    """
    raw_list = cfg.get("contacts") or []
    contacts = [
        c for c in raw_list
        if isinstance(c, dict) and ((c.get("email") or "").strip() or (c.get("phone") or "").strip())
    ]
    if contacts:
        idx = ((slot_index - 1) % len(contacts)) if slot_index >= 1 else 0
        chosen = contacts[idx]
        return str(chosen.get("email") or "").strip(), str(chosen.get("phone") or "").strip()
    contact = cfg.get("contact") or {}
    return str(contact.get("email") or "").strip(), str(contact.get("phone") or "").strip()


async def update_seat_count_on_layout(page, new_count: int, log: logging.Logger) -> bool:
    """Change BMS seat quantity on the seat-layout page via the top-bar '<N> Tickets' button."""
    if new_count <= 0:
        return False
    log.info(f"[SEAT] Updating seat quantity on layout from default to {new_count} ticket(s)...")
    try:
        triggers = [
            "button:has-text('Ticket')",
            "[role='button']:has-text('Ticket')",
            "div:text-matches('^\\\\d+\\\\s+Tickets?$', 'i')",
            "span:text-matches('^\\\\d+\\\\s+Tickets?$', 'i')",
        ]
        clicked_trigger = False
        for sel in triggers:
            loc = page.locator(sel).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    await loc.click(timeout=3_000)
                    clicked_trigger = True
                    break
            except Exception:
                continue
        if not clicked_trigger:
            log.warning("[SEAT] Could not locate '<N> Tickets' selector to change seat count.")
            return False
        await page.wait_for_timeout(700)
        ok = await handle_seat_count_modal(page, new_count, log)
        await page.wait_for_timeout(1_000)
        return ok
    except Exception as exc:
        log.warning(f"[SEAT] Failed updating seat count to {new_count}: {exc}")
        return False


async def inspect_show_seats(
    cfg: dict,
    ctx,
    theatre: dict,
    date: str,
    session_id: str | None = None,
    show_time: str = "",
    movie_name: str = "",
    screen: str = "",
    dimension: str = "",
    attr: str = "",
    profile_id: str | None = None,
    seat_count: int | None = None,
    reopened_mode: bool = False,
    is_topup: bool = False,
    timeout_sec: int = 30,
    log: logging.Logger | None = None,
) -> dict:
    """
    Silently inspect an already-available show's seat map using an existing
    Playwright BrowserContext (`ctx`) without launching a visible Chrome window.
    Returns {"ok": bool, "picked": [...], "reason": str, "availCount": int}.
    """
    log = log or logging.getLogger("book-seats")
    booking_cfg = cfg.get("booking") or {}
    count = seat_count or int(booking_cfg.get("seatCount", 6))
    strategy = cfg.get("seatSelectionStrategy") or {}
    timeout_ms = timeout_sec * 1000

    matched_pid, profile = match_screen_profile(
        theatre.get("code", ""),
        screen,
        dimension,
        attr,
        cfg.get("screenProfiles") or {},
        explicit_profile_id=profile_id,
    )
    zone = (profile or {}).get("zone") or strategy.get("preferredZone", "GOLD")
    theatre_url = build_theatre_url(theatre, date)

    page = await ctx.new_page()
    try:
        await page.goto(theatre_url, timeout=timeout_ms, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("[role='button'][aria-label*='Book']", timeout=5_000)
            await page.wait_for_timeout(500)
        except PWTimeout:
            await page.wait_for_timeout(1_500)

        if not await click_show_session(
            page, session_id, show_time, movie_name, log, attr=attr, dimension=dimension, screen=screen
        ):
            return {"ok": False, "picked": [], "reason": "click_session", "availCount": 0}

        await page.wait_for_timeout(3000)
        if session_id and "seat-layout/" in page.url and f"/{session_id}/" not in page.url:
            log.warning(f"[SEAT-MON] Session mismatch on URL {page.url} (expected {session_id}); aborting.")
            return {"ok": False, "picked": [], "reason": "session_mismatch", "availCount": 0}
        await handle_seat_count_modal(page, count, log)

        try:
            await page.wait_for_selector(
                "canvas, [data-seat-id], [class*='seat'], [class*='Seat']",
                state="attached",
                timeout=min(timeout_ms, 20_000),
            )
            try:
                await page.wait_for_function(
                    "() => (window.__bmsDraws && window.__bmsDraws.length > 0) || document.querySelectorAll('[data-seat-id]').length > 0",
                    timeout=3_500,
                )
            except PWTimeout:
                await page.wait_for_timeout(800)
        except PWTimeout:
            return {"ok": False, "picked": [], "reason": "seat_layout_timeout", "availCount": 0}

        canvas_coords, aisle_breaks, row_max_map = await extract_canvas_seats(page)
        avail_labels = list(canvas_coords.keys()) if canvas_coords else await extract_available_seat_labels(page, zone)
        if not avail_labels:
            return {"ok": True, "picked": [], "reason": "no_available_seats", "availCount": 0}

        reopened_profiles = set((strategy.get("reopenedRules") or {}).get("enabledForProfiles") or [])
        use_must_buy = _is_must_buy_show(strategy, date, matched_pid)
        use_reopened = bool(reopened_mode and (not reopened_profiles or (matched_pid in reopened_profiles)))
        if use_must_buy:
            picked, reason = pick_must_buy_seats(
                avail_labels,
                profile,
                count,
                strategy,
                aisle_breaks=aisle_breaks,
                row_max_map=row_max_map,
                is_topup=is_topup,
            )
        elif use_reopened:
            picked, reason = pick_reopened_seats(
                avail_labels,
                profile,
                count,
                strategy,
                aisle_breaks=aisle_breaks,
                row_max_map=row_max_map,
                is_topup=is_topup,
            )
        else:
            picked, reason = pick_best_seats(avail_labels, profile, count, strategy, aisle_breaks=aisle_breaks)
        return {
            "ok": True,
            "picked": picked,
            "reason": reason,
            "availCount": len(avail_labels),
        }
    except Exception as exc:
        log.debug(f"[SEAT-MON] Inspect error for {theatre.get('code')}/{date} {show_time}: {exc}")
        return {"ok": False, "picked": [], "reason": "error", "availCount": 0}
    finally:
        try:
            if not page.is_closed():
                await page.close()
        except Exception:
            pass


# ── Core reusable booking function (called by CLI or watch-bms.py) ─────────────
async def book_show(
    cfg: dict,
    theatre: dict,
    date: str,
    session_id: str | None = None,
    show_time: str = "",
    movie_name: str = "",
    screen: str = "",
    dimension: str = "",
    attr: str = "",
    profile_id: str | None = None,
    seat_count: int | None = None,
    explicit_seat_ids: list[str] | None = None,
    zone_override: str | None = None,
    reopened_mode: bool = False,
    is_topup: bool = False,
    capture_qr: bool | None = None,
    dry_run: bool = False,
    visible: bool = False,
    no_notify: bool = False,
    list_only: bool = False,
    timeout_sec: int = 60,
    slot_index: int = 0,
    ctx=None,
    log: logging.Logger | None = None,
) -> dict:
    """
    Execute the booking flow for one show.
    Can reuse an existing Playwright BrowserContext (`ctx`) from watch-bms.py,
    or launch its own when called standalone.
    """
    log = log or logging.getLogger("book-seats")
    email, phone = _resolve_contact_for_slot(cfg, slot_index)
    log.info(f"[BOOK] Using contact slot #{slot_index or 1}: {email} / {phone}")
    booking_cfg = cfg.get("booking") or {}
    count = seat_count or int(booking_cfg.get("seatCount", 4))
    strategy = cfg.get("seatSelectionStrategy") or {}
    timeout_ms = timeout_sec * 1000

    matched_pid, profile = match_screen_profile(
        theatre.get("code", ""),
        screen,
        dimension,
        attr,
        cfg.get("screenProfiles") or {},
        explicit_profile_id=profile_id,
    )
    zone = zone_override or (profile or {}).get("zone") or strategy.get("preferredZone", "GOLD")
    theatre_url = build_theatre_url(theatre, date)
    theatre_label = theatre.get("name") or theatre.get("code")

    log.info(
        f"[BOOK] {theatre_label} | {date} | time={show_time or 'auto'} | "
        f"session={session_id or 'auto'} | profile={matched_pid or 'default'} | seats={count}"
    )

    own_pw = None
    own_browser = None
    own_ctx = False
    if ctx is None:
        own_pw = await async_playwright().start()
        own_browser, ctx = await launch_browser(
            own_pw, visible=visible, browser_cfg=cfg.get("browser"), log=log, slot_index=slot_index
        )
        own_ctx = True

    page = await ctx.new_page()
    try:
        if own_pw is not None:
            try:
                await page.goto(BMS_BASE, timeout=timeout_ms, wait_until="domcontentloaded")
                await page.wait_for_timeout(1500)
            except Exception:
                pass

        await page.goto(theatre_url, timeout=timeout_ms, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("[role='button'][aria-label*='Book']", timeout=5_000)
            await page.wait_for_timeout(500)
        except PWTimeout:
            await page.wait_for_timeout(1_500)

        title = await page.title()
        html = await page.content()
        if is_cloudflare_block(title, len(html)):
            log.error("[BOOK] Cloudflare block detected!")
            return {"ok": False, "stage": "cloudflare", "orderUrl": None}

        sessions = await extract_sessions_from_page(page)
        if list_only:
            for s in sessions:
                trank, tlabel = get_timing_rank(s["time"], cfg.get("showTimingPriority") or [])
                log.info(
                    f"  [T{trank}:{tlabel}] {s['movie']} | {s['screen']} | "
                    f"{s['time']} | avail={s['avail']} | id={s['sessionId']}"
                )
            return {"ok": True, "stage": "list", "sessions": sessions}

        if not session_id and sessions:
            avail_sessions = [s for s in sessions if s["avail"] in ("1", "2", "")] or sessions
            avail_sessions.sort(
                key=lambda s: get_timing_rank(s["time"], cfg.get("showTimingPriority") or [])[0]
            )
            chosen = avail_sessions[0]
            session_id = chosen["sessionId"]
            show_time = show_time or chosen["time"]
            movie_name = movie_name or chosen.get("movie", "")
            if not profile:
                matched_pid, profile = match_screen_profile(
                    theatre.get("code", ""),
                    chosen["screen"],
                    chosen["dimension"],
                    chosen["attr"],
                    cfg.get("screenProfiles") or {},
                )

        if not await click_show_session(
            page, session_id, show_time, movie_name, log, attr=attr, dimension=dimension, screen=screen
        ):
            log.error("[BOOK] Could not click Book Tickets / session link.")
            return {"ok": False, "stage": "click_session", "orderUrl": None}

        await page.wait_for_timeout(3000)
        if session_id and "seat-layout/" in page.url and f"/{session_id}/" not in page.url:
            log.error(f"[BOOK] Wrong screen/session opened! URL={page.url}, expected session={session_id}. Aborting.")
            return {"ok": False, "stage": "session_mismatch", "orderUrl": None}
        await handle_seat_count_modal(page, count, log)

        try:
            await page.wait_for_selector(
                "canvas, [data-seat-id], [class*='seat'], [class*='Seat']",
                timeout=timeout_ms,
            )
            try:
                await page.wait_for_function(
                    "() => (window.__bmsDraws && window.__bmsDraws.length > 0) || document.querySelectorAll('[data-seat-id]').length > 0",
                    timeout=3_500,
                )
            except PWTimeout:
                await page.wait_for_timeout(1_000)
        except PWTimeout:
            if "order-summary" in page.url:
                url = page.url
                notify_order_ready(
                    cfg, theatre_label, date, show_time, url, "Auto-assigned", "auto", no_notify, log
                )
                return {"ok": True, "stage": "order_summary", "orderUrl": url, "seats": []}
            log.error("[BOOK] Seat layout did not load.")
            return {"ok": False, "stage": "seat_layout", "orderUrl": None}

        canvas_coords, aisle_breaks, row_max_map = await extract_canvas_seats(page)
        avail_labels = list(canvas_coords.keys()) if canvas_coords else await extract_available_seat_labels(page, zone)

        reopened_profiles = set((strategy.get("reopenedRules") or {}).get("enabledForProfiles") or [])
        use_must_buy = _is_must_buy_show(strategy, date, matched_pid)
        use_reopened = bool(reopened_mode and (not reopened_profiles or (matched_pid in reopened_profiles)))

        if explicit_seat_ids:
            picked, reason = explicit_seat_ids, "explicit_cli"
        elif use_must_buy:
            picked, reason = pick_must_buy_seats(
                avail_labels,
                profile,
                count,
                strategy,
                aisle_breaks=aisle_breaks,
                row_max_map=row_max_map,
                is_topup=is_topup,
            )
        elif use_reopened:
            picked, reason = pick_reopened_seats(
                avail_labels,
                profile,
                count,
                strategy,
                aisle_breaks=aisle_breaks,
                row_max_map=row_max_map,
                is_topup=is_topup,
            )
        else:
            picked, reason = pick_best_seats(avail_labels, profile, count, strategy, aisle_breaks=aisle_breaks)

        if dry_run:
            alt_text = "" if picked else find_alternative_seat_blocks(avail_labels, profile, count)
            log.info(f"[DRY-RUN] Found {len(avail_labels)} avail seats; would pick {picked} ({reason})")
            if alt_text:
                log.info(f"[DRY-RUN] Alternative seats found: {alt_text}")
            return {"ok": True, "stage": "dry_run", "picked": picked, "reason": reason, "alternatives": alt_text}

        if not picked:
            alt_text = find_alternative_seat_blocks(avail_labels, profile, count)
            log.warning(f"[BOOK] Preferred & alternative ranges full ({reason}). Remaining: {alt_text}")
            notify_seats_unavailable(
                cfg, theatre_label, date, show_time, theatre_url, reason, no_notify, log, alternatives=alt_text
            )
            if own_ctx and avail_labels:
                try:
                    await page.bring_to_front()
                except Exception:
                    pass
                log.info("[BOOK] Keeping seat-layout Chrome window open until you close it so you can pick manually...")
                while not page.is_closed():
                    await asyncio.sleep(2)
            return {"ok": False, "stage": reason, "orderUrl": None, "alternatives": alt_text}

        if not explicit_seat_ids and len(picked) != count:
            if await update_seat_count_on_layout(page, len(picked), log):
                new_coords, new_aisles, new_row_max = await extract_canvas_seats(page)
                if new_coords:
                    canvas_coords = new_coords
                    aisle_breaks = new_aisles
                    row_max_map = new_row_max

        if canvas_coords:
            # Group picked seats into left-to-right contiguous runs ordered closest to mainCenter.
            # After each click, re-read available canvas seats so any BMS auto-selected run seats
            # are skipped instead of being clicked again (which would toggle them off).
            center_seats_cfg = [int(x) for x in (((profile or {}).get("mainCenter") or {}).get("seats") or [])]
            target_c = (sum(center_seats_cfg) / len(center_seats_cfg)) if center_seats_cfg else 15.0
            parsed_items: list[tuple[str, int, str]] = []
            for lbl in picked:
                parsed = parse_seat_label(lbl)
                if parsed:
                    parsed_items.append((parsed[0].upper(), parsed[1], f"{parsed[0]}{parsed[1]}"))
                else:
                    parsed_items.append(("", 0, lbl))
            parsed_items.sort(key=lambda it: (it[0], it[1]))
            sub_runs: list[list[tuple[str, int, str]]] = []
            for item in parsed_items:
                if sub_runs and sub_runs[-1][-1][0] == item[0] and item[1] == sub_runs[-1][-1][1] + 1:
                    sub_runs[-1].append(item)
                else:
                    sub_runs.append([item])
            sub_runs.sort(key=lambda grp: sum(abs(x[1] - target_c) for x in grp) / len(grp))
            click_order = [item[2] for grp in sub_runs for item in grp]

            live_coords = canvas_coords
            clicked = []
            for compact in click_order:
                if compact not in live_coords:
                    continue
                px, py = live_coords[compact]
                await page.mouse.click(px, py)
                clicked.append(compact)
                log.info(f"  Clicked canvas seat {compact} at ({px:.1f}, {py:.1f})")
                await page.wait_for_timeout(600)
                pay_btn = page.locator("button:has-text('Pay')").first
                if await pay_btn.count() > 0 and await pay_btn.is_visible() and await pay_btn.is_enabled():
                    # All required seats selected; report full picked block cleanly
                    clicked = [
                        f"{parse_seat_label(x)[0]}{parse_seat_label(x)[1]}" if parse_seat_label(x) else x
                        for x in picked
                    ]
                    break
                updated_coords, _, _ = await extract_canvas_seats(page)
                if updated_coords:
                    live_coords = updated_coords
        else:
            clicked = await click_seats_by_labels(page, picked, log)

        if not clicked:
            log.warning(f"[BOOK] Could not click any of {picked}; notifying for manual pick.")
            notify_seats_unavailable(
                cfg, theatre_label, date, show_time, theatre_url, "click_failed", no_notify, log
            )
            return {"ok": False, "stage": "click_failed", "orderUrl": None}

        await click_proceed(page, log)
        await handle_post_pay_modals(page, log)
        await fill_contact_details(page, email, phone, timeout_ms, log)
        order_url = await wait_for_order_summary(page, timeout_ms)

        if order_url:
            seat_summary = ", ".join(clicked)
            log.info(f"[BOOK] SUCCESS! Order Summary URL: {order_url} | Seats: {seat_summary}")
            try:
                await page.bring_to_front()
            except Exception:
                pass

            browser_cfg = cfg.get("browser") or {}
            send_qr_reopened = bool((strategy.get("reopenedRules") or {}).get("sendQrOnDiscordAndNtfy", True))
            send_qr_must_buy = bool((strategy.get("mustBuyDateRules") or {}).get("sendQrOnDiscordAndNtfy", True))
            force_qr = (
                capture_qr
                if capture_qr is not None
                else ((use_must_buy and send_qr_must_buy) or (use_reopened and send_qr_reopened))
            )
            capture_qr_active = bool(browser_cfg.get("captureAndSendQr", False)) or bool(force_qr)
            qr_path = None
            if capture_qr_active:
                qr_slot_tag = f"slot{slot_index or 1}"
                qr_path = await capture_upi_qr_screenshot(
                    page, Path(f"./logs/upi-qr-{qr_slot_tag}.png"), log
                )

            notify_order_ready(
                cfg,
                theatre_label,
                date,
                show_time,
                order_url,
                seat_summary,
                reason,
                no_notify,
                log,
                qr_image_path=qr_path,
            )

            keep_until_closed = bool(browser_cfg.get("keepOrderTabOpenUntilClosed", True))
            keep_sec = int(browser_cfg.get("keepOrderTabOpenSeconds", 600))
            if own_ctx and (keep_until_closed or keep_sec > 0):
                if keep_until_closed and not capture_qr_active:
                    log.info(
                        "[BOOK] Leaving Order Summary Chrome window open and untouched until you close it..."
                    )
                    while not page.is_closed():
                        await asyncio.sleep(2)
                else:
                    qr_validity = int(browser_cfg.get("qrValiditySeconds", 300))
                    warn_at = int(browser_cfg.get("qrExpiryWarningSeconds", 30))
                    regen_at = int(browser_cfg.get("qrRegenerateAtSecondsLeft", 10))
                    regen_only_center = bool(browser_cfg.get("regenerateQrOnlyForMainCenter", True))
                    max_regens = int(browser_cfg.get("maxQrRegenerations", 3))
                    is_main_center = reason.startswith((
                        "main_center",
                        "reopened_main_center",
                        "topup_main_center",
                        "dec17_main_center",
                    ))
                    regen_enabled = capture_qr_active and (is_main_center or not regen_only_center)

                    log.info(
                        f"[BOOK] Keeping Order Summary window open for up to {keep_sec}s "
                        f"(QR regen={'ON' if regen_enabled else 'OFF'})..."
                    )
                    elapsed = 0
                    qr_elapsed = 0
                    warned_30s = False
                    regen_count = 0
                    need_rebook = False

                    while elapsed < keep_sec and not page.is_closed():
                        await asyncio.sleep(2)
                        elapsed += 2
                        qr_elapsed += 2

                        if "order-summary" not in page.url:
                            log.info("[BOOK] Page navigated away from order-summary (payment likely started/completed).")
                            break

                        if regen_enabled and regen_count < max_regens:
                            on_page_left = await read_page_qr_seconds_left(page)
                            timer_left = max(0, qr_validity - qr_elapsed)
                            secs_left = min(on_page_left, timer_left) if on_page_left is not None else timer_left

                            if secs_left <= warn_at and not warned_30s:
                                warned_30s = True
                                log.warning(f"[BOOK] Old QR expiring in ~{secs_left}s — sending warning notification!")
                                notify_qr_expiring_warning(
                                    cfg, theatre_label, date, show_time, seat_summary, secs_left, no_notify, log
                                )

                            if secs_left <= regen_at:
                                regen_count += 1
                                log.info(f"[BOOK] <= {regen_at}s left ({secs_left}s) — regenerating UPI QR (#{regen_count})...")
                                new_qr, timed_out = await regenerate_upi_qr_on_page(
                                    page, Path(f"./logs/upi-qr-regen-{regen_count}.png"), log
                                )
                                if timed_out:
                                    need_rebook = True
                                    break
                                if new_qr:
                                    notify_qr_regenerated(
                                        cfg, theatre_label, date, show_time, order_url,
                                        seat_summary, regen_count, new_qr, no_notify, log
                                    )
                                qr_elapsed = 0
                                warned_30s = False

                    if need_rebook and regen_count <= max_regens:
                        log.info("[BOOK] Session timed out — re-booking main_center seats to generate fresh QR...")
                        try:
                            await page.close()
                        except Exception:
                            pass
                        if own_ctx and own_browser is None:
                            try:
                                await ctx.close()
                            except Exception:
                                pass
                        return await book_show(
                            cfg=cfg,
                            theatre=theatre,
                            date=date,
                            session_id=session_id,
                            show_time=show_time,
                            movie_name=movie_name,
                            screen=screen,
                            dimension=dimension,
                            attr=attr,
                            profile_id=profile_id,
                            seat_count=seat_count,
                            explicit_seat_ids=explicit_seat_ids,
                            zone_override=zone_override,
                            reopened_mode=reopened_mode,
                            is_topup=is_topup,
                            capture_qr=capture_qr,
                            dry_run=dry_run,
                            visible=visible,
                            no_notify=no_notify,
                            timeout_sec=timeout_sec,
                            slot_index=slot_index,
                            ctx=None,
                            log=log,
                        )
                    keep_must_buy_open = bool((strategy.get("mustBuyDateRules") or {}).get("keepOrderWindowOpen", True))
                    if (keep_until_closed or (use_must_buy and keep_must_buy_open)) and not page.is_closed():
                        log.info("[BOOK] Leaving Order Summary Chrome window open until you close it...")
                        while not page.is_closed():
                            await asyncio.sleep(2)
            return {"ok": True, "stage": "order_summary", "reason": reason, "orderUrl": order_url, "seats": clicked}

        log.error(f"[BOOK] Order summary not reached. Current URL: {page.url}")
        return {"ok": False, "stage": "order_summary_timeout", "orderUrl": None}

    finally:
        try:
            if not page.is_closed():
                await page.close()
        except Exception:
            pass
        if own_ctx and own_browser is None:
            try:
                await ctx.close()
            except Exception:
                pass
        if own_browser:
            try:
                await own_browser.close()
            except Exception:
                pass
        if own_pw:
            try:
                await own_pw.stop()
            except Exception:
                pass


# ── Standalone CLI ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="BMS Knowledge-Based Auto Seat Selector (uses preferences.json + requirements.json)"
    )
    parser.add_argument("--requirements", default="requirements.json")
    parser.add_argument("--preferences", default="preferences.json")
    parser.add_argument("--config", help="Optional legacy single-file config (e.g. bms.config.json)")
    parser.add_argument("--watch-id", help="Watch id from requirements.json")
    parser.add_argument("--theatre", help="Theatre code, e.g. ALUC or PRHN")
    parser.add_argument("--date", required=True, help="Date YYYYMMDD")
    parser.add_argument("--session-id", help="BMS session/event code")
    parser.add_argument("--profile", help="Explicit screenProfile key from preferences.json")
    parser.add_argument("--seats", type=int, help="Number of seats override")
    parser.add_argument("--seat-ids", help="Comma-separated exact seat IDs (e.g. M19,M18)")
    parser.add_argument("--zone", help="Zone override (e.g. GOLD)")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--visible", action="store_true")
    parser.add_argument("--list", action="store_true", dest="list_sessions")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args()

    cfg, _, _ = load_universal_config(args.requirements, args.preferences, args.config)

    log = setup_rotating_logger("book-seats", cfg.get("logFile", "./logs/bms.log"))

    theatre: dict | None = None
    for w in cfg.get("watches", []):
        t = w.get("theatre", {})
        if args.watch_id and w.get("id") == args.watch_id:
            theatre = t
            break
        if args.theatre and (t.get("code") or "").upper() == args.theatre.upper():
            theatre = t
            break

    if not theatre:
        if not args.theatre:
            sys.exit("Provide --theatre (ALUC or PRHN) or --watch-id")
        theatre = {"code": args.theatre.upper(), "slug": args.theatre.lower(), "city": "HYD", "name": args.theatre.upper()}

    seat_ids = [s.strip().upper() for s in args.seat_ids.split(",")] if args.seat_ids else None
    result = asyncio.run(
        book_show(
            cfg=cfg,
            theatre=theatre,
            date=args.date,
            session_id=args.session_id,
            profile_id=args.profile,
            seat_count=args.seats,
            explicit_seat_ids=seat_ids,
            zone_override=args.zone,
            dry_run=args.dry_run,
            visible=args.visible,
            no_notify=args.no_notify,
            list_only=args.list_sessions,
            timeout_sec=args.timeout,
            log=log,
        )
    )
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
