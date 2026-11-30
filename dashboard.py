#!/usr/bin/env python3
"""
dashboard.py — Mobile-First PWA Backend & PIN-Protected REST API
for BookMyShow Watcher & Auto-Booker.

Usage:
  python dashboard.py                  # Starts server on http://0.0.0.0:8765
  python dashboard.py --port 9000      # Custom port
  python dashboard.py --set-pin 1234   # Set/reset dashboard PIN non-interactively
"""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bms_core import load_universal_config, send_discord_embeds, send_ntfy

ROOT_DIR = Path(__file__).resolve().parent
WEB_DIR = ROOT_DIR / "web"
PREF_FILE = ROOT_DIR / "preferences.json"
REQ_FILE = ROOT_DIR / "requirements.json"
PREF_EXAMPLE = ROOT_DIR / "preferences.example.json"
REQ_EXAMPLE = ROOT_DIR / "requirements.example.json"
AUTH_FILE = ROOT_DIR / ".state" / "dashboard-auth.json"
PID_FILE = ROOT_DIR / ".state" / "watcher.pid"

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

SESSIONS: dict[str, float] = {}
SESSION_TTL_SEC = 7 * 24 * 3600  # 7 days


# ── Auth helpers ───────────────────────────────────────────────────────────────
def _load_auth() -> dict:
    if AUTH_FILE.exists():
        try:
            return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_auth(pin: str) -> dict:
    AUTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    salt = secrets.token_hex(16)
    pin_hash = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()
    data = {
        "salt": salt,
        "pin_hash": pin_hash,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    AUTH_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def verify_pin(pin: str) -> bool:
    auth = _load_auth()
    if not auth.get("salt") or not auth.get("pin_hash"):
        return False
    check = hashlib.pbkdf2_hmac(
        "sha256", pin.encode("utf-8"), auth["salt"].encode("utf-8"), 100_000
    ).hex()
    return hmac.compare_digest(check, auth["pin_hash"])


def has_pin_configured() -> bool:
    auth = _load_auth()
    return bool(auth.get("salt") and auth.get("pin_hash"))


def _get_cookie(headers, name: str) -> str:
    raw = headers.get("Cookie", "")
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k == name:
                return v.strip()
    return ""


def is_authenticated(headers) -> bool:
    if not has_pin_configured():
        return False
    tok = _get_cookie(headers, "bms_dash_session")
    exp = SESSIONS.get(tok)
    if not exp:
        return False
    if time.time() > exp:
        SESSIONS.pop(tok, None)
        return False
    return True


# ── Config / State / Process helpers ───────────────────────────────────────────
def read_configs() -> tuple[dict, dict]:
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


def write_configs(prefs: dict, reqs: dict):
    PREF_FILE.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
    REQ_FILE.write_text(json.dumps(reqs, indent=2) + "\n", encoding="utf-8")


def parse_bms_url(url: str) -> dict:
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


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                text=True,
                stderr=subprocess.DEVNULL,
            )
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_watcher_status() -> dict:
    _, reqs = read_configs()
    watcher_sec = reqs.get("watcher") or {}
    state_rel = watcher_sec.get("stateFile", "./.state/bms-state.json")
    log_rel = watcher_sec.get("logFile", "./logs/bms.log")
    state_path = (ROOT_DIR / state_rel).resolve() if not Path(state_rel).is_absolute() else Path(state_rel)
    log_path = (ROOT_DIR / log_rel).resolve() if not Path(log_rel).is_absolute() else Path(log_rel)

    pid = None
    running = False
    if PID_FILE.exists():
        raw_pid = PID_FILE.read_text(encoding="utf-8").strip()
        if raw_pid.isdigit():
            pid = int(raw_pid)
            running = _pid_is_alive(pid)

    last_log_time = None
    if log_path.exists():
        try:
            mtime = log_path.stat().st_mtime
            last_log_time = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
            # Fallback heartbeat detection if watcher was started outside PID file
            if not running and (time.time() - mtime) < 360:
                # Verify recent poll line
                tail = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-15:]
                if any("Sleeping " in ln or "-- Poll #" in ln for ln in tail):
                    running = True
        except Exception:
            pass

    state_data = {"seenShows": {}, "bookedSessions": {}}
    if state_path.exists():
        try:
            state_data = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    return {
        "running": running,
        "pid": pid,
        "lastLogTime": last_log_time,
        "seenShows": state_data.get("seenShows") or {},
        "bookedSessions": state_data.get("bookedSessions") or {},
        "configsExist": PREF_FILE.exists() and REQ_FILE.exists(),
    }


def start_watcher(no_book: bool = False, reset_bookings: bool = False) -> dict:
    st = get_watcher_status()
    if st["running"]:
        return {"ok": False, "message": f"Watcher is already running (PID {st['pid'] or 'active'})."}

    if not PREF_FILE.exists() or not REQ_FILE.exists():
        return {"ok": False, "message": "Save preferences.json & requirements.json first."}

    cmd = [sys.executable, str(ROOT_DIR / "watch-bms.py"), "--requirements", "requirements.json", "--preferences", "preferences.json"]
    if no_book:
        cmd.append("--no-book")
    if reset_bookings:
        cmd.append("--reset-bookings")

    kwargs = {"cwd": str(ROOT_DIR)}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return {"ok": True, "pid": proc.pid, "message": f"Watcher started (PID {proc.pid})."}


def stop_watcher() -> dict:
    if not PID_FILE.exists():
        return {"ok": False, "message": "No PID file found — watcher may not be running."}
    raw = PID_FILE.read_text(encoding="utf-8").strip()
    if not raw.isdigit():
        PID_FILE.unlink(missing_ok=True)
        return {"ok": False, "message": "Cleaned invalid PID file."}
    pid = int(raw)
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    PID_FILE.unlink(missing_ok=True)
    return {"ok": True, "message": f"Stopped watcher (PID {pid})."}


def reset_bookings_state() -> dict:
    _, reqs = read_configs()
    state_rel = (reqs.get("watcher") or {}).get("stateFile", "./.state/bms-state.json")
    state_path = (ROOT_DIR / state_rel).resolve() if not Path(state_rel).is_absolute() else Path(state_rel)
    if not state_path.exists():
        return {"ok": True, "message": "No state file yet (nothing to reset)."}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data["bookedSessions"] = {}
    state_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return {"ok": True, "message": "Cleared bookedSessions hold history."}


def run_dry_poll() -> dict:
    if not PREF_FILE.exists() or not REQ_FILE.exists():
        return {"ok": False, "message": "Configs missing."}
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT_DIR / "watch-bms.py"), "--dry-run"],
            cwd=str(ROOT_DIR),
            capture_output=True,
            text=True,
            timeout=90,
        )
        lines = (proc.stdout or proc.stderr or "").splitlines()[-25:]
        return {"ok": proc.returncode == 0, "output": "\n".join(lines)}
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


def send_test_notifications() -> dict:
    try:
        cfg, _, _ = load_universal_config(REQ_FILE, PREF_FILE)
    except FileNotFoundError:
        prefs, _ = read_configs()
        notif = prefs.get("notifications") or {}
        cfg = {"discord": notif.get("discord") or {}, "ntfy": notif.get("ntfy") or {}}

    d_ok = False
    n_ok = False
    if (cfg.get("discord") or {}).get("enabled") and (cfg.get("discord") or {}).get("webhookUrl"):
        d_ok = send_discord_embeds(
            cfg,
            "**Mobile PWA Test Alert!** Your Discord notifications are working.",
            [{"title": "BMS Mobile Dashboard Test", "description": "Connected and ready!", "color": 5763719}],
            allow_everyone=False,
        )
    if (cfg.get("ntfy") or {}).get("enabled") and (cfg.get("ntfy") or {}).get("topic"):
        n_ok = send_ntfy(
            cfg,
            "BMS Mobile Dashboard Test",
            "Test push alert from your BMS Mobile Dashboard!",
            priority="high",
        )
    return {"ok": d_ok or n_ok, "discord": d_ok, "ntfy": n_ok}


def read_logs(limit: int = 120) -> list[str]:
    _, reqs = read_configs()
    log_rel = (reqs.get("watcher") or {}).get("logFile", "./logs/bms.log")
    log_path = (ROOT_DIR / log_rel).resolve() if not Path(log_rel).is_absolute() else Path(log_rel)
    if not log_path.exists():
        return []
    lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    return lines[-limit:]


# ── HTTP Request Handler ───────────────────────────────────────────────────────
class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj: dict, code: int = 200, extra_headers: dict | None = None):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

    def _serve_static(self, rel_path: str):
        if rel_path in ("", "/"):
            rel_path = "index.html"
        else:
            rel_path = rel_path.lstrip("/")
        target = (WEB_DIR / rel_path).resolve()
        if not str(target).startswith(str(WEB_DIR.resolve())) or not target.is_file():
            self.send_error(404)
            return
        mime = MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
        raw = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/auth":
            self._send_json({
                "pinConfigured": has_pin_configured(),
                "authenticated": is_authenticated(self.headers),
            })
            return

        if not is_authenticated(self.headers):
            self._send_json({"ok": False, "error": "Unauthorized"}, code=401)
            return

        if path == "/api/status":
            self._send_json(get_watcher_status())
        elif path == "/api/config":
            prefs, reqs = read_configs()
            self._send_json({"preferences": prefs, "requirements": reqs})
        elif path == "/api/logs":
            qs = parse_qs(parsed.query)
            limit = int((qs.get("limit") or ["120"])[0])
            self._send_json({"lines": read_logs(max(10, min(500, limit)))})
        elif path == "/api/parse-url":
            qs = parse_qs(parsed.query)
            url = (qs.get("url") or [""])[0]
            self._send_json({"parsed": parse_bms_url(url)})
        else:
            self._send_json({"ok": False, "error": "Not found"}, code=404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()

        if path == "/api/setup-pin":
            if has_pin_configured():
                self._send_json({"ok": False, "error": "PIN already configured."}, code=400)
                return
            pin = str(body.get("pin", "")).strip()
            if len(pin) < 4:
                self._send_json({"ok": False, "error": "PIN must be at least 4 characters."}, code=400)
                return
            _save_auth(pin)
            tok = secrets.token_urlsafe(32)
            SESSIONS[tok] = time.time() + SESSION_TTL_SEC
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": f"bms_dash_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SEC}"},
            )
            return

        if path == "/api/login":
            pin = str(body.get("pin", "")).strip()
            if not verify_pin(pin):
                self._send_json({"ok": False, "error": "Incorrect PIN."}, code=401)
                return
            tok = secrets.token_urlsafe(32)
            SESSIONS[tok] = time.time() + SESSION_TTL_SEC
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": f"bms_dash_session={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL_SEC}"},
            )
            return

        if path == "/api/logout":
            tok = _get_cookie(self.headers, "bms_dash_session")
            SESSIONS.pop(tok, None)
            self._send_json(
                {"ok": True},
                extra_headers={"Set-Cookie": "bms_dash_session=; Path=/; HttpOnly; Max-Age=0"},
            )
            return

        if not is_authenticated(self.headers):
            self._send_json({"ok": False, "error": "Unauthorized"}, code=401)
            return

        if path == "/api/config":
            prefs = body.get("preferences")
            reqs = body.get("requirements")
            if not isinstance(prefs, dict) or not isinstance(reqs, dict):
                self._send_json({"ok": False, "error": "Invalid config payload."}, code=400)
                return
            write_configs(prefs, reqs)
            self._send_json({"ok": True, "message": "Saved preferences.json & requirements.json."})
        elif path == "/api/watcher/start":
            self._send_json(start_watcher(bool(body.get("noBook")), bool(body.get("resetBookings"))))
        elif path == "/api/watcher/stop":
            self._send_json(stop_watcher())
        elif path == "/api/watcher/reset-bookings":
            self._send_json(reset_bookings_state())
        elif path == "/api/watcher/dry-run":
            self._send_json(run_dry_poll())
        elif path == "/api/notify/test":
            self._send_json(send_test_notifications())
        else:
            self._send_json({"ok": False, "error": "Not found"}, code=404)


def _get_lan_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    parser = argparse.ArgumentParser(description="BMS Mobile PWA Dashboard Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8765, help="Port (default: 8765)")
    parser.add_argument("--set-pin", help="Set/reset the dashboard PIN and exit")
    args = parser.parse_args()

    if args.set_pin:
        if len(args.set_pin.strip()) < 4:
            sys.exit("PIN must be at least 4 characters.")
        _save_auth(args.set_pin.strip())
        print(f"Dashboard PIN saved to {AUTH_FILE}")
        return

    lan_ip = _get_lan_ip()
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print("\n" + "=" * 62)
    print("  BMS Mobile PWA Dashboard Running")
    print("=" * 62)
    print(f"  Local URL   : http://127.0.0.1:{args.port}")
    print(f"  Phone (WiFi): http://{lan_ip}:{args.port}")
    print("  Remote      : Use Tailscale IP or `cloudflared tunnel --url http://127.0.0.1:" + str(args.port) + "`")
    if not has_pin_configured():
        print("  PIN Status  : Not set yet — open the URL to create your PIN.")
    else:
        print("  PIN Status  : Protected by your PIN (change with --set-pin)")
    print("  Press Ctrl+C to stop.\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
        server.server_close()


if __name__ == "__main__":
    main()
