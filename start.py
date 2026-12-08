#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
#  ELITE HEX PRO — Start Script
#  Runs main3.py (encrypted) as subprocess with AUTO-LOGIN (DASH key)
#  + Web dashboard on http://localhost:8080
#
#  This script does NOT modify main3.py. It wraps it:
#    1. Auto-sends "1" (User Login) + "DASH" (key) to main3.py's stdin
#    2. Auto-sends region + clan_id from the web dashboard
#    3. Captures stdout for live logs
#    4. Serves login.html, dashboard.html, admin-panel.html
#
#  Run:    python start.py
#  Open:   http://localhost:8080
# ==============================================================================

import asyncio
import json
import os
import sys
import time
import hashlib
import secrets
import subprocess
import threading
import re
import socket
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiohttp
import aiohttp.web
import hashlib
import hmac
import base64
import struct
import ssl
import httpx
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
import infoClan_pb2
from protobuf_decoder.protobuf_decoder import Parser

# ==================== CONFIG ====================
WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.environ.get("PORT", 8080))
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATES_DIR = os.path.join(CURRENT_DIR, "templates")
ASSETS_DIR = os.path.join(CURRENT_DIR, "assets")
TEAMS_DIR = os.path.join(CURRENT_DIR, "teams")
USERS_FILE = os.path.join(CURRENT_DIR, "users.json")
COUPONS_FILE = os.path.join(CURRENT_DIR, "coupons.json")
NOTICES_FILE = os.path.join(CURRENT_DIR, "notices.json")
CLAN_HISTORY_FILE = os.path.join(CURRENT_DIR, "clan_history.json")
BANS_FILE = os.path.join(CURRENT_DIR, "bans.json")
KEYS_FILE = os.path.join(CURRENT_DIR, "keys.json")
ADMIN_SESSIONS = {}  # master-panel session tokens -> username
MAIN3_PY = os.path.join(CURRENT_DIR, "main3.py")

AUTO_LOGIN_KEY = "DASH"

# ==================== FIREBASE REALTIME DB ====================
# Correct DB URL (project: elite-hex-pro-glory, region: asia-southeast1)
# Bot reads from `config` path; admin-panel reads from `settings` path.
# We sync to BOTH so everything stays in sync.
FIREBASE_DB = "https://glory-admin-abc59-default-rtdb.firebaseio.com"
FIREBASE_API_KEY = "AIzaSyBbO4pJXinPvATIGdCV4SE3I3GiOD_K0H4"  # may need updating for this project

# Suppress SSL warnings (Termux/Android often has cert verification issues)
import warnings as _warnings
try:
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass
_warnings.filterwarnings("ignore", message="Unverified HTTPS request")


def _fb_get(path: str, default=None):
    """GET from Firebase Realtime DB. SSL verification disabled for Termux compatibility."""
    try:
        r = httpx.get(f"{FIREBASE_DB}/{path}.json", timeout=10, verify=False)
        if r.status_code == 200:
            data = r.json()
            return data if data is not None else default
    except Exception as e:
        _log(f"[FB] GET {path} failed: {e}", "warning")
    return default


def _fb_put(path: str, value) -> bool:
    """PUT (overwrite) to Firebase. SSL verification disabled for Termux compatibility."""
    try:
        r = httpx.put(f"{FIREBASE_DB}/{path}.json", json=value, timeout=10, verify=False)
        if r.status_code == 200:
            return True
        _log(f"[FB] PUT {path} -> HTTP {r.status_code}: {r.text[:100]}", "warning")
    except Exception as e:
        _log(f"[FB] PUT {path} failed: {e}", "warning")
    return False


def _fb_patch(path: str, obj: dict) -> bool:
    """PATCH (merge) to Firebase. SSL verification disabled for Termux compatibility."""
    try:
        r = httpx.request("PATCH", f"{FIREBASE_DB}/{path}.json", json=obj, timeout=10, verify=False)
        if r.status_code == 200:
            return True
        _log(f"[FB] PATCH {path} -> HTTP {r.status_code}: {r.text[:100]}", "warning")
    except Exception as e:
        _log(f"[FB] PATCH {path} failed: {e}", "warning")
    return False


def _fb_delete(path: str) -> bool:
    """DELETE from Firebase. SSL verification disabled for Termux compatibility."""
    try:
        r = httpx.delete(f"{FIREBASE_DB}/{path}.json", timeout=10, verify=False)
        if r.status_code == 200:
            return True
        _log(f"[FB] DELETE {path} -> HTTP {r.status_code}", "warning")
    except Exception as e:
        _log(f"[FB] DELETE {path} failed: {e}", "warning")
    return False

os.makedirs(TEAMS_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)

# ==================== AES KEYS (for clan info API) ====================
AES_KEY = bytes([89, 103, 38, 116, 99, 37, 68, 69, 117, 104, 54, 37, 90, 99, 94, 56])
AES_IV = bytes([54, 111, 121, 90, 68, 114, 50, 50, 69, 51, 121, 99, 104, 106, 77, 37])

REGION_CLIENT_URLS = {
    "IND": "https://clientbp.freefireind.in",
    "BR": "https://client.us.freefiremobile.com",
    "US": "https://client.us.freefiremobile.com",
    "NA": "https://client.us.freefiremobile.com",
    "SAC": "https://client.us.freefiremobile.com",
}

def _default_client_url(region: str = "BD") -> str:
    return REGION_CLIENT_URLS.get(str(region or "BD").upper(), "https://clientbp.ppmainecoonghj.com")

def _normalize_server_url(url, region: str = "BD") -> str:
    reg = str(region or "BD").upper()
    u = str(url or "").strip().rstrip("/")
    if reg == "IND":
        if not u or "client.ind.freefiremobile.com" in u or "ppmainecoonghj.com" in u:
            return "https://clientbp.freefireind.in"
    return u or _default_client_url(reg)

# ==================== LOG CAPTURE ====================
_bot_logs: List[dict] = []
_bot_logs_lock = threading.Lock()
_bot_process: Optional[subprocess.Popen] = None
_bot_processes: List[subprocess.Popen] = []  # Multiple simultaneous processes (legacy)
_bot_process_lock = threading.Lock()
_bot_running = False
_bot_launching = False  # True during launch phase, False after bots are started
_bot_region = "BD"
_bot_clan_id = ""
_bot_count = 4
_bot_start_time = 0.0

# Per-guild tracker — replaces the single-guild globals above for multi-guild support.
# Each entry: { "proc": Popen, "region": str, "count": int, "started_at": float,
#               "pid": int, "runtime_dir": str,
#               "matches_started": int, "matches_completed": int, "glory": int,
#               "online_bots": int, "accounts": List[dict], "logs": List[dict] }
_active_guilds: Dict[str, dict] = {}
_active_guilds_lock = threading.Lock()

# Files main3.py reads/writes in its CWD — these MUST be isolated per guild.
_MAIN3_DEPS = [
    "main3.py", "message_ids.py", "thunderFF_pb2.py", "JXETeam_pb2.py",
    "JXEFF_pb2.py", "reqClan_pb2.py", "infoClan_pb2.py", "StartMatch_pb2.py",
    "requirements.txt",
]

# Parsed stats from stdout (aggregate across all guilds)
_matches_started = 0
_matches_completed = 0
_glory_count = 0
_online_bots = 0
_bot_accounts: List[dict] = []  # Parsed account info

# ANSI color regex for stripping
_ANSI_RE = re.compile(r'\033\[[0-9;]*m')


def _log(msg, level="info"):
    """Log to both console and web dashboard."""
    t = datetime.now().strftime("%H:%M:%S")
    entry = {"t": time.time(), "time": t, "message": _ANSI_RE.sub("", str(msg)), "level": level}
    with _bot_logs_lock:
        _bot_logs.append(entry)
        if len(_bot_logs) > 800:
            del _bot_logs[:len(_bot_logs) - 800]
    colors = {
        "success": "\033[92m", "ok": "\033[92m",
        "error": "\033[91m", "fail": "\033[91m",
        "warning": "\033[93m", "warn": "\033[93m",
        "info": "\033[96m",
    }
    c = colors.get((level or "info").lower(), "\033[97m")
    print(f"{c}[{t}] [{(level or 'info').upper():>7}] {msg}\033[0m", flush=True)


# ==================== PROXY / IP ROTATION ====================
_proxy_cache: List[str] = []
_proxy_cache_time: float = 0.0
_proxy_cache_ttl = 300.0  # 5 min cache
_tried_proxies: set = set()
_proxy_index = 0  # Round-robin index for admin-configured proxies


def _get_admin_proxies() -> List[str]:
    """Load admin-configured proxy list from settings (one per line: host:port or user:pass@host:port)."""
    try:
        raw = load_settings().get("proxy_list", "")
        if not raw:
            return []
        return [p.strip() for p in str(raw).split("\n") if p.strip()]
    except Exception:
        return []


def _fetch_free_proxies() -> List[str]:
    """Fetch free proxy IPs from multiple sources (HTTP + SOCKS)."""
    import requests as _req
    proxies = []

    sources = [
        ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt", "text"),
        ("https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt", "text"),
        ("https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt", "text"),
        ("https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=5000&country=all&ssl=all&anonymity=all", "text"),
        ("https://api.proxyscrape.com/v2/?request=getproxies&protocol=socks5&timeout=5000&country=all", "text"),
    ]

    for url, _ in sources:
        try:
            r = _req.get(url, timeout=8, verify=False)
            if r.status_code == 200:
                for line in r.text.strip().split("\n"):
                    line = line.strip()
                    if ":" in line and line.count(":") == 1:
                        host, port = line.split(":", 1)
                        if port.isdigit() and host:
                            proxies.append(f"{host}:{port}")
        except Exception:
            pass

    return proxies


def _test_proxy(proxy: str, timeout: int = 5) -> bool:
    """Quick test if proxy works by making a simple request to Garena."""
    import requests as _req
    try:
        r = _req.get(
            "https://100067.connect.garena.com",
            proxies={"http": f"http://{proxy}", "https": f"http://{proxy}"},
            timeout=timeout,
            verify=False,
        )
        return r.status_code in (200, 403, 404, 405)
    except Exception:
        return False


def _get_fresh_proxy() -> Optional[str]:
    """Get a working proxy. Admin-configured proxies first (round-robin), then free proxies."""
    global _proxy_cache, _proxy_cache_time, _proxy_index

    # 1. Try admin-configured proxies first (round-robin, no testing — admin provided them)
    admin_proxies = _get_admin_proxies()
    if admin_proxies:
        proxy = admin_proxies[_proxy_index % len(admin_proxies)]
        _proxy_index += 1
        _log(f"[PROXY] Using admin proxy #{_proxy_index}: {proxy}", "info")
        return proxy

    # 2. Fall back to free proxies
    now = time.time()
    if not _proxy_cache or (now - _proxy_cache_time) > _proxy_cache_ttl:
        _log("[PROXY] Fetching fresh free proxy list...", "info")
        _proxy_cache = _fetch_free_proxies()
        _proxy_cache_time = now
        _log(f"[PROXY] Got {len(_proxy_cache)} free proxies", "info")

    for proxy in _proxy_cache:
        if proxy in _tried_proxies:
            continue
        _tried_proxies.add(proxy)
        if _test_proxy(proxy, timeout=4):
            _log(f"[PROXY] Working free proxy found: {proxy}", "success")
            return proxy

    _log("[PROXY] All free proxies exhausted. Add proxies in master-panel → System Control.", "warning")
    _tried_proxies.clear()
    _proxy_cache = []
    _proxy_cache_time = 0.0
    return None


# ==================== BOT SUBPROCESS CONTROL ====================

def _ensure_guild_runtime(clan_id: str) -> str:
    """Create an isolated working directory for one guild and symlink main3.py + deps into it.

    Each guild gets its own runtime dir so main3.py's shared files (token_cache.json,
    devices.json, glory.json, clan_state.json, accounts.json, teams/) don't collide
    when multiple guilds run simultaneously.
    """
    safe = "".join(c if c.isalnum() else "_" for c in str(clan_id)) or "default"
    runtime_dir = os.path.join(TEAMS_DIR, f"runtime_{safe}")
    os.makedirs(runtime_dir, exist_ok=True)
    for dep in _MAIN3_DEPS:
        src = os.path.join(CURRENT_DIR, dep)
        dst = os.path.join(runtime_dir, dep)
        if os.path.exists(src) and not os.path.exists(dst):
            try:
                os.symlink(src, dst)
            except Exception:
                pass  # symlink failed (e.g. on some Android); fall back to copy
                try:
                    import shutil
                    shutil.copy2(src, dst)
                except Exception:
                    pass
    return runtime_dir


def start_bot_subprocess(region: str, clan_id: str, count: int = 4):
    """Start main3.py as an isolated subprocess for ONE guild.

    Multiple guilds run simultaneously — each in its own runtime directory so
    shared state files don't collide. Does NOT stop previously started guilds.
    """
    global _bot_running, _bot_region, _bot_clan_id, _bot_count, _bot_start_time, _bot_launching

    if not os.path.exists(MAIN3_PY):
        _log(f"main3.py not found at {MAIN3_PY}", "error")
        return False

    clan_id = str(clan_id).strip()
    region = region.upper()

    # If this exact guild is already running, refuse (don't double-start)
    with _active_guilds_lock:
        existing = _active_guilds.get(clan_id)
        if existing and existing.get("proc") and existing["proc"].poll() is None:
            _log(f"[BOT:{clan_id}] Already running (pid {existing['proc'].pid}) — skip", "info")
            return True

    # Create isolated runtime directory for this guild
    runtime_dir = _ensure_guild_runtime(clan_id)

    # Keep legacy globals in sync (last-started guild wins for backward compat with stats endpoints)
    _bot_region = region
    _bot_clan_id = clan_id
    _bot_count = count
    _bot_start_time = time.time()

    region_choice = "2" if region == "IND" else "1"
    inputs = ["1", AUTO_LOGIN_KEY, region_choice, clan_id]

    _log(f"[BOT:{clan_id}] Starting main3.py in {runtime_dir} — Region: {region}, Bots: {count}", "info")

    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", "main3.py"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            cwd=runtime_dir,
            env={**os.environ, "PYTHONUNBUFFERED": "1", "GLORY_CLAN_ID": clan_id, "GLORY_REGION": region},
        )

        # Track this guild in the per-guild registry
        with _active_guilds_lock:
            _active_guilds[clan_id] = {
                "proc": proc,
                "region": region,
                "count": count,
                "started_at": time.time(),
                "pid": proc.pid,
                "runtime_dir": runtime_dir,
                "matches_started": 0,
                "matches_completed": 0,
                "glory": 0,
                "online_bots": 0,
                "accounts": [],
                "logs": [],
            }

        # Also track in legacy list (for stop_bot_subprocess)
        with _bot_process_lock:
            if proc not in _bot_processes:
                _bot_processes.append(proc)
            _bot_running = True

        _bot_launching = True

        # Send auto-login inputs
        def _send_inputs():
            for i, inp in enumerate(inputs):
                time.sleep(0.5)
                try:
                    proc.stdin.write(inp + "\n")
                    proc.stdin.flush()
                    _log(f"[BOT:{clan_id}] Sent input #{i+1}: {inp[:20]}", "info")
                except Exception as e:
                    _log(f"[BOT:{clan_id}] Failed to send input #{i+1}: {e}", "warning")
                    break
            time.sleep(3.0)
            global _bot_launching
            _bot_launching = False
            _log(f"[BOT:{clan_id}] Launch phase complete — bot is now running", "success")

        threading.Thread(target=_send_inputs, daemon=True).start()

        # Per-guild stdout capture
        threading.Thread(target=_capture_stdout_for_proc, args=(proc, clan_id), daemon=True).start()

        _log(f"[BOT:{clan_id}] Subprocess started (pid {proc.pid}) — auto-login sent", "success")
        return True

    except Exception as e:
        _log(f"[BOT:{clan_id}] Failed to start subprocess: {e}", "error")
        return False


def stop_guild_subprocess(clan_id: str) -> bool:
    """Stop ONE guild's subprocess (leave others running)."""
    clan_id = str(clan_id).strip()
    with _active_guilds_lock:
        g = _active_guilds.get(clan_id)
        if not g or not g.get("proc"):
            return False
        proc = g["proc"]
    _log(f"[BOT:{clan_id}] Stopping guild subprocess (pid {proc.pid})", "warning")
    try:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    except Exception as e:
        _log(f"[BOT:{clan_id}] Stop error: {e}", "warning")
    with _active_guilds_lock:
        _active_guilds.pop(clan_id, None)
        if not _active_guilds:
            global _bot_running
            _bot_running = False
    with _bot_process_lock:
        if proc in _bot_processes:
            _bot_processes.remove(proc)
    return True


def list_active_guilds() -> List[dict]:
    """Return a snapshot of all currently running guilds for the dashboard."""
    out = []
    with _active_guilds_lock:
        for clan_id, g in _active_guilds.items():
            proc = g.get("proc")
            alive = bool(proc and proc.poll() is None)
            out.append({
                "clan_id": clan_id,
                "region": g.get("region", "BD"),
                "count": g.get("count", 0),
                "started_at": g.get("started_at", 0),
                "pid": g.get("pid", 0),
                "alive": alive,
                "uptime": int(time.time() - g.get("started_at", time.time())) if alive else 0,
                "matches_started": g.get("matches_started", 0),
                "matches_completed": g.get("matches_completed", 0),
                "glory": g.get("glory", 0),
                "online_bots": g.get("online_bots", 0),
                "accounts": g.get("accounts", []),
            })
    out.sort(key=lambda x: x.get("started_at", 0), reverse=True)
    return out


def _capture_stdout_for_proc(proc, clan_id=""):
    """Capture stdout for a specific subprocess instance. Auto-retry on rate limit."""
    global _bot_running, _matches_started, _matches_completed, _glory_count, _online_bots, _bot_accounts

    if not proc:
        return

    _log(f"[CAPTURE:{clan_id}] Starting stdout capture...", "info")

    # Track rate limit errors for auto-retry
    _rate_limit_count = 0
    _last_rate_limit_time = 0.0
    _rate_limit_max_retries = 3

    def _bump(key, delta):
        """Increment a per-guild stat in _active_guilds (threadsafe-ish under lock)."""
        with _active_guilds_lock:
            g = _active_guilds.get(clan_id)
            if g is not None:
                g[key] = int(g.get(key, 0)) + delta

    try:
        for line in proc.stdout:
            line = line.rstrip('\n\r')
            if not line:
                continue

            clean = _ANSI_RE.sub('', line)
            lower = clean.lower()

            # === RATE LIMIT DETECTION — PROACTIVE: kill process + restart with new IP ===
            if 'too_many_requests' in lower or 'rate_limit' in lower or ('1006' in clean and 'error' in lower):
                _rate_limit_count += 1
                _last_rate_limit_time = time.time()
                _log(f"[RATE-LIMIT:{clan_id}] Garena rate limit detected! (count: {_rate_limit_count}/{_rate_limit_max_retries})", "warning")
                if _rate_limit_count <= _rate_limit_max_retries:
                    # PROACTIVE: immediately kill the subprocess so the finally block
                    # runs and restarts with a fresh proxy IP.
                    _log(f"[RATE-LIMIT:{clan_id}] Killing subprocess for IP rotation + restart...", "warning")
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break  # exit the for loop → finally block handles restart with new IP

            # Parse JWT tokens
            jwt_m = re.search(r'(eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+)', clean)
            if jwt_m:
                _add_bot_token(jwt_m.group(1))
            # Match found
            if '[match found]' in lower or ('match #' in lower and 'found' in lower):
                _matches_started += 1
                _bump("matches_started", 1)
            # Match complete
            if ('complete' in lower and ('match' in lower or '#' in lower)) or 'finished naturally' in lower:
                _matches_completed += 1
                _bump("matches_completed", 1)
            # Glory gained
            glory_m = re.search(r'glory\s*\+(\d+)', lower)
            if glory_m:
                _glory_count += int(glory_m.group(1))
                _bump("glory", int(glory_m.group(1)))
            elif 'glory +' in lower:
                parts = lower.split('glory +')
                if len(parts) > 1:
                    try:
                        g_add = int(re.search(r'\d+', parts[1]).group())
                        _glory_count += g_add
                        _bump("glory", g_add)
                    except Exception:
                        pass
            # Bot online — trigger bio auto-set when enough accounts are online
            if '[online]' in lower or ('connected' in lower and 'lv.' in lower):
                _online_bots += 1
                _bump("online_bots", 1)
                uid_m = re.search(r'(\d{10,15})', clean)
                if uid_m:
                    uid = uid_m.group(1)
                    existing = [a for a in _bot_accounts if a.get("uid") == uid]
                    if not existing:
                        nick_m = re.search(r'GLORY_\w+', clean)
                        # Use this guild's region for the account record
                        with _active_guilds_lock:
                            g_region = _active_guilds.get(clan_id, {}).get("region", _bot_region)
                        acct = {
                            "uid": uid,
                            "nickname": nick_m.group(0) if nick_m else f"Bot_{uid[-4:]}",
                            "status": "ONLINE",
                            "matches": 0,
                            "level": 2,
                            "region": g_region,
                            "clan_id": clan_id,
                        }
                        _bot_accounts.append(acct)
                        with _active_guilds_lock:
                            g = _active_guilds.get(clan_id)
                            if g is not None:
                                g.setdefault("accounts", []).append(acct)
                    else:
                        existing[0]["status"] = "ONLINE"
            # Searching
            if '[search]' in lower and 'searching' in lower:
                for a in _bot_accounts:
                    if a.get("status") == "ONLINE":
                        a["status"] = "SEARCHING"
            # In match
            if '[match found]' in lower or 'in match' in lower:
                for a in _bot_accounts:
                    if a.get("status") in ("ONLINE", "SEARCHING"):
                        a["status"] = "IN_MATCH"
                        break
            # Squad forming
            if 'forming team' in lower or 'sent invites' in lower:
                for a in _bot_accounts:
                    if a.get("status") == "ONLINE":
                        a["status"] = "IN_TEAM"

            # Determine log level
            level = "info"
            if any(w in lower for w in ['error', 'fail', 'err', '✘', '❌']):
                level = "error"
            elif any(w in lower for w in ['success', 'ok', '✓', '✅', 'complete', 'match found']):
                level = "success"
            elif any(w in lower for w in ['warn', 'warning', '⚠', 'rate', 'too_many']):
                level = "warning"

            # Add to logs (global + per-guild)
            t = datetime.now().strftime("%H:%M:%S")
            entry = {"t": time.time(), "time": t, "message": clean, "level": level, "clan_id": clan_id}
            with _bot_logs_lock:
                _bot_logs.append(entry)
                if len(_bot_logs) > 800:
                    del _bot_logs[:len(_bot_logs) - 800]
            with _active_guilds_lock:
                g = _active_guilds.get(clan_id)
                if g is not None:
                    g_logs = g.setdefault("logs", [])
                    g_logs.append(entry)
                    if len(g_logs) > 200:
                        del g_logs[:len(g_logs) - 200]

            # Also print to our console
            print(clean, flush=True)

    except Exception as e:
        _log(f"[CAPTURE:{clan_id}] Error: {e}", "error")
    finally:
        _log(f"[CAPTURE:{clan_id}] main3.py process ended", "warning")

        # === AUTO-RETRY ON RATE LIMIT WITH IP CHANGE ===
        if _rate_limit_count > 0 and _rate_limit_count <= _rate_limit_max_retries:
            _log(f"[AUTO-RETRY:{clan_id}] Rate limit detected. Getting fresh IP...", "warning")

            # Get a fresh proxy IP from free proxy sources
            proxy = _get_fresh_proxy()
            if proxy:
                _log(f"[AUTO-RETRY:{clan_id}] Got fresh IP: {proxy}", "success")
                # Short wait (just 5s for IP switch, not 60s)
                time.sleep(5)
            else:
                _log(f"[AUTO-RETRY:{clan_id}] No proxy available, waiting 15s...", "warning")
                time.sleep(15)

            # Restart the subprocess with proxy env vars — use THIS guild's runtime dir + region
            _log(f"[AUTO-RETRY:{clan_id}] Restarting bot with fresh IP...", "info")
            with _active_guilds_lock:
                g_snap = _active_guilds.get(clan_id, {})
                retry_region = g_snap.get("region", _bot_region)
                retry_count = g_snap.get("count", _bot_count)
                retry_runtime = g_snap.get("runtime_dir", CURRENT_DIR)
            region_choice = "2" if retry_region == "IND" else "1"
            inputs = ["1", AUTO_LOGIN_KEY, region_choice, clan_id]

            try:
                # Set proxy environment variables so main3.py uses the new IP
                retry_env = {**os.environ, "PYTHONUNBUFFERED": "1", "GLORY_CLAN_ID": clan_id, "GLORY_REGION": retry_region}
                if proxy:
                    retry_env["HTTP_PROXY"] = f"http://{proxy}"
                    retry_env["HTTPS_PROXY"] = f"http://{proxy}"
                    retry_env["http_proxy"] = f"http://{proxy}"
                    retry_env["https_proxy"] = f"http://{proxy}"

                new_proc = subprocess.Popen(
                    [sys.executable, "-u", "main3.py"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    cwd=retry_runtime,
                    env=retry_env,
                )

                # Replace the old proc in the registry with the new one
                with _active_guilds_lock:
                    if clan_id in _active_guilds:
                        _active_guilds[clan_id]["proc"] = new_proc
                        _active_guilds[clan_id]["pid"] = new_proc.pid
                        _active_guilds[clan_id]["started_at"] = time.time()
                with _bot_process_lock:
                    if proc in _bot_processes:
                        _bot_processes.remove(proc)
                    _bot_processes.append(new_proc)

                # Send inputs
                def _send_retry_inputs():
                    for i, inp in enumerate(inputs):
                        time.sleep(0.5)
                        try:
                            new_proc.stdin.write(inp + "\n")
                            new_proc.stdin.flush()
                        except Exception:
                            break
                    time.sleep(3.0)
                    global _bot_launching
                    _bot_launching = False

                threading.Thread(target=_send_retry_inputs, daemon=True).start()

                # Start capture for new process
                threading.Thread(target=_capture_stdout_for_proc, args=(new_proc, clan_id), daemon=True).start()

                _log(f"[AUTO-RETRY:{clan_id}] Bot restarted successfully!", "success")
                return  # Don't remove from list — new process is running

            except Exception as e:
                _log(f"[AUTO-RETRY:{clan_id}] Failed to restart: {e}", "error")

        # Remove this process from the list (and from the per-guild registry)
        with _bot_process_lock:
            if proc in _bot_processes:
                _bot_processes.remove(proc)
            _bot_running = len(_bot_processes) > 0
        with _active_guilds_lock:
            g = _active_guilds.get(clan_id)
            if g and g.get("proc") is proc:
                _active_guilds.pop(clan_id, None)


def _capture_stdout():
    """Legacy capture — redirects to per-process capture."""
    pass


def stop_bot_subprocess():
    """Stop ALL bot subprocesses (every guild)."""
    global _bot_running, _matches_started, _matches_completed, _glory_count, _online_bots, _bot_accounts, _bot_launching

    with _bot_process_lock:
        if not _bot_processes and not _active_guilds:
            _bot_running = False
            _bot_launching = False
            return True

        _log("[BOT] Stopping all bot subprocesses...", "warning")
        for proc in _bot_processes:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
            except Exception:
                pass
        _bot_processes.clear()
        _bot_running = False
        _bot_launching = False
        _matches_started = 0
        _matches_completed = 0
        _glory_count = 0
        _online_bots = 0
        _bot_accounts = []
        with _active_guilds_lock:
            _active_guilds.clear()
        _log("[BOT] All subprocesses stopped", "info")
        return True


# ==================== SESSIONS ====================
_sessions: Dict[str, dict] = {}


def _make_session_token() -> str:
    return secrets.token_hex(24)


def _current_user(request) -> Optional[dict]:
    token = None
    cookie = request.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("session="):
            token = part[8:]
            break
    if not token:
        token = request.query.get("session")
    if token and token in _sessions:
        s = _sessions[token]
        if time.time() - s.get("created", 0) < 86400:
            return s
    return None


def _is_admin(request) -> bool:
    """Return True if the caller is an admin.

    Accepts either:
    - a regular session cookie (set by /api/auth/login) with is_admin=True, OR
    - a master_session cookie (set by /api/admin/login via the master-panel).
    """
    s = _current_user(request)
    if s and s.get("is_admin"):
        return True
    cookie = request.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("master_session=") and part[15:] in ADMIN_SESSIONS:
            return True
    return False


# ==================== USER SYSTEM ====================
def _hash_password(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


def load_users() -> dict:
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    default = {
        "admin": {
            "password": _hash_password("admin"),
            "is_admin": True,
            "credits": 999,
            "guilds": [],
            "created": time.time(),
        }
    }
    save_users(default)
    return default


def save_users(users: dict):
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f, indent=2)
    except Exception:
        pass


def load_coupons() -> dict:
    if os.path.exists(COUPONS_FILE):
        try:
            with open(COUPONS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_coupons(coupons: dict):
    try:
        with open(COUPONS_FILE, "w", encoding="utf-8") as f:
            json.dump(coupons, f, indent=2)
    except Exception:
        pass


def load_notices() -> list:
    if os.path.exists(NOTICES_FILE):
        try:
            with open(NOTICES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []


def save_notices(notices: list):
    try:
        with open(NOTICES_FILE, "w", encoding="utf-8") as f:
            json.dump(notices, f, indent=2)
    except Exception:
        pass


def load_bans() -> dict:
    """Load bans from Firebase `banned_devices` first, fall back to local JSON."""
    data = _fb_get("banned_devices")
    if data is not None and isinstance(data, dict):
        try:
            with open(BANS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass
        return data
    if os.path.exists(BANS_FILE):
        try:
            with open(BANS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_bans(bans: dict):
    """Save bans to BOTH Firebase `banned_devices` and local JSON."""
    _fb_put("banned_devices", bans)
    try:
        with open(BANS_FILE, "w", encoding="utf-8") as f:
            json.dump(bans, f, indent=2)
    except Exception:
        pass


# ==================== LICENSE KEYS ====================
# Data model (matches the Firebase panel schema so data is interchangeable):
#   { "DASH": { duration_days:0, max_devices:999999, created_at, expires_at:null,
#               active:true, note:"...", devices:{ device_id: {...} } } }
# Status: active===false -> REVOKED; expires_at!=null && now>=expires_at -> EXPIRED; else ACTIVE.
# expires_at==null -> LIFETIME (independent of status).

KEY_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def load_keys() -> dict:
    """Load keys from Firebase `keys` first, fall back to local JSON."""
    data = _fb_get("keys")
    if data is not None and isinstance(data, dict):
        try:
            with open(KEYS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass
        return data
    if os.path.exists(KEYS_FILE):
        try:
            with open(KEYS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_keys(keys: dict):
    """Save keys to BOTH Firebase `keys` and local JSON."""
    _fb_put("keys", keys)
    try:
        with open(KEYS_FILE, "w", encoding="utf-8") as f:
            json.dump(keys, f, indent=2)
    except Exception:
        pass


def _norm_key(raw: str) -> str:
    return str(raw or "").strip().upper().replace(" ", "")[:48]


def _gen_key() -> str:
    import random
    parts = []
    for _ in range(3):
        parts.append("".join(random.choice(KEY_CHARS) for _ in range(4)))
    return "-".join(parts)


def _key_status(k: dict) -> str:
    """ACTIVE / EXPIRED / REVOKED."""
    if k.get("active") is False:
        return "REVOKED"
    exp = k.get("expires_at")
    if exp and int(time.time()) >= int(exp):
        return "EXPIRED"
    return "ACTIVE"


def _device_count(k: dict) -> int:
    dev = k.get("devices") or {}
    return len(dev) if isinstance(dev, dict) else 0


def _key_public(k: dict, name: str) -> dict:
    """Render a key for the admin UI."""
    return {
        "key": name,
        "duration_days": k.get("duration_days", 0),
        "max_devices": k.get("max_devices", 1),
        "created_at": k.get("created_at", 0),
        "expires_at": k.get("expires_at"),  # None = LIFETIME
        "active": k.get("active", True),
        "note": k.get("note", ""),
        "devices_used": _device_count(k),
        "status": _key_status(k),
    }


# ==================== TEAM FILES ====================
def save_team_file(clan_id: str, region: str, count: int) -> str:
    gid = clan_id or "default"
    path = os.path.join(TEAMS_DIR, f"group_{gid}.json")
    team_data = {
        "group_id": gid, "clan_id": str(clan_id), "region": region.upper(),
        "accounts": [], "count": count, "created_at": time.time(),
        "matches_played": 0, "active_matches": 0, "total_gained_exp": 0,
        "group_glory": 0, "uids": [], "account_ids": [],
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(team_data, f, indent=2)
    except Exception:
        pass
    return gid


def load_all_team_files() -> list:
    teams = []
    if not os.path.exists(TEAMS_DIR):
        return teams
    for fname in os.listdir(TEAMS_DIR):
        if fname.startswith("group_") and fname.endswith(".json"):
            try:
                with open(os.path.join(TEAMS_DIR, fname), "r", encoding="utf-8") as f:
                    d = json.load(f)
                    d.setdefault("count", 0)
                    d.setdefault("uids", [])
                    d.setdefault("account_ids", [])
                    d["bots_live"] = []
                    d["active_matches"] = 0
                    d["matches_played"] = 0
                    d["total_gained_exp"] = 0
                    d["group_glory"] = 0
                    d["uptime_seconds"] = int(time.time() - d.get("created_at", time.time()))
                    teams.append(d)
            except Exception:
                pass
    return teams


# ==================== ROUTE HANDLERS ====================

async def serve_login(request):
    html_path = os.path.join(TEMPLATES_DIR, "login.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="login.html not found", status=404)


async def serve_dashboard(request):
    s = _current_user(request)
    if not s:
        raise aiohttp.web.HTTPFound("/")
    html_path = os.path.join(TEMPLATES_DIR, "dashboard.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="dashboard.html not found", status=404)


async def serve_admin(request):
    html_path = os.path.join(TEMPLATES_DIR, "admin-panel.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="admin-panel.html not found", status=404)


async def serve_master_panel(request):
    """Serve the master-panel (admin.html) page."""
    html_path = os.path.join(TEMPLATES_DIR, "master-panel.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="master-panel.html not found", status=404)


async def serve_index(request):
    s = _current_user(request)
    if s:
        raise aiohttp.web.HTTPFound("/dashboard")
    return await serve_login(request)


# ==================== AUTH API ====================

async def api_auth_me(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    users = load_users()
    u = users.get(s.get("username", ""))
    if not u:
        return aiohttp.web.json_response({"ok": False})
    return aiohttp.web.json_response({
        "ok": True, "username": s.get("username", ""),
        "credits": u.get("credits", 0), "is_admin": u.get("is_admin", False),
        "guilds": u.get("guilds", []),
    })


async def api_auth_login(request):
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    password = str(body.get("password", ""))
    users = load_users()
    u = users.get(username)
    if not u or u.get("password") != _hash_password(password):
        return aiohttp.web.json_response({"ok": False, "error": "Invalid credentials"})
    token = _make_session_token()
    _sessions[token] = {"username": username, "is_admin": u.get("is_admin", False), "created": time.time()}
    resp = aiohttp.web.json_response({"ok": True})
    resp.set_cookie("session", token, max_age=86400, httponly=True, samesite="Lax")
    return resp


async def api_auth_register(request):
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    password = str(body.get("password", ""))
    if len(username) < 3 or len(password) < 4:
        return aiohttp.web.json_response({"ok": False, "error": "Username ≥3, password ≥4"})
    users = load_users()
    if username in users:
        return aiohttp.web.json_response({"ok": False, "error": "Username already exists"})
    # Use the admin-configured starter credit (login_credits setting); default 20
    starter = int(load_settings().get("login_credits", 20))
    users[username] = {"password": _hash_password(password), "is_admin": False, "credits": starter, "guilds": [], "created": time.time()}
    save_users(users)
    return aiohttp.web.json_response({"ok": True, "starter_credits": starter})


async def api_auth_logout(request):
    cookie = request.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("session="):
            _sessions.pop(part[8:], None)
            break
    resp = aiohttp.web.json_response({"ok": True})
    resp.del_cookie("session")
    return resp


# ==================== BOT CONTROL API ====================

async def api_start_guild(request):
    """Start the bot via subprocess with auto-login."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})

    body = await request.json()
    guild_id = str(body.get("guild_id", body.get("clan_id", ""))).strip()
    count = int(body.get("count", 4))
    region = str(body.get("region", "BD")).upper().strip()

    if not guild_id:
        return aiohttp.web.json_response({"ok": False, "error": "Guild ID is required"})
    if count < 1 or count > 4:
        count = 4
    if region not in ("BD", "IND", "ID", "ME", "PK", "VN", "TH", "BR", "NA", "SG", "US", "EU", "CIS", "TW", "RU", "SAC", "LK"):
        region = "BD"

    users = load_users()
    username = s.get("username", "")
    u = users.get(username, {})
    credits = u.get("credits", 0)

    if credits < count:
        return aiohttp.web.json_response({"ok": False, "error": f"Insufficient credits (need {count}, have {credits})"})

    # Deduct credits
    u["credits"] = credits - count
    if "guilds" not in u:
        u["guilds"] = []
    u["guilds"].append({"guild_id": guild_id, "clan_id": guild_id, "count": count, "region": region, "at": time.time()})
    save_users(users)

    # Save team file
    save_team_file(guild_id, region, count)

    # Start bot subprocess
    ok = start_bot_subprocess(region, guild_id, count)
    if not ok:
        return aiohttp.web.json_response({"ok": False, "error": "Failed to start bot subprocess"})

    _log(f"[LAUNCH] Bot started — Region: {region}, Guild: {guild_id}, Bots: {count}", "success")

    return aiohttp.web.json_response({
        "ok": True, "credits_left": u["credits"],
        "message": f"Bot starting — Region: {region}, Guild: {guild_id}",
    })


async def api_stop_all(request):
    """Stop ALL bot subprocesses (every guild)."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    n = len(list_active_guilds())
    stop_bot_subprocess()
    return aiohttp.web.json_response({"ok": True, "message": f"Stopped {n} guild(s)"})


async def api_stop_guild(request):
    """Stop ONE guild's subprocess (leave others running).
    Body: {clan_id: "..."}
    """
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    body = await request.json()
    clan_id = str(body.get("clan_id", "")).strip()
    if not clan_id:
        return aiohttp.web.json_response({"ok": False, "error": "clan_id required"})
    ok = stop_guild_subprocess(clan_id)
    return aiohttp.web.json_response({"ok": ok, "message": f"Guild {clan_id} stopped" if ok else "Guild not running"})


async def api_guilds(request):
    """List all currently running guilds with per-guild stats."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    return aiohttp.web.json_response({"ok": True, "guilds": list_active_guilds()})


async def api_restart_bot(request):
    """Restart the bot subprocess with same settings."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    # Save current settings
    region = _bot_region
    clan_id = _bot_clan_id
    count = _bot_count
    # Stop current
    stop_bot_subprocess()
    await asyncio.sleep(1.0)
    # Start again
    ok = start_bot_subprocess(region, clan_id, count)
    return aiohttp.web.json_response({"ok": ok, "message": "Bot restarting" if ok else "Failed to restart"})


async def api_restart_guild(request):
    """Restart ONE guild with a fresh proxy IP (manual IP rotation).
    Body: {clan_id: "..."}
    """
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    body = await request.json()
    clan_id = str(body.get("clan_id", "")).strip()
    if not clan_id:
        return aiohttp.web.json_response({"ok": False, "error": "clan_id required"})
    # Get current guild info
    with _active_guilds_lock:
        g = _active_guilds.get(clan_id)
    if not g:
        return aiohttp.web.json_response({"ok": False, "error": "Guild not running"})
    region = g.get("region", "BD")
    count = g.get("count", 4)
    _log(f"[RESTART:{clan_id}] Manual restart with IP rotation requested", "info")
    # Stop this guild
    stop_guild_subprocess(clan_id)
    await asyncio.sleep(1.0)
    # Get a fresh proxy
    proxy = _get_fresh_proxy()
    if proxy:
        _log(f"[RESTART:{clan_id}] Got fresh proxy: {proxy}", "success")
    else:
        _log(f"[RESTART:{clan_id}] No proxy available — restarting without proxy", "warning")
    # Start again (start_bot_subprocess handles the new process)
    ok = start_bot_subprocess(region, clan_id, count)
    return aiohttp.web.json_response({
        "ok": ok,
        "proxy": proxy,
        "message": f"Guild {clan_id} restarted{' with proxy ' + proxy if proxy else ' (no proxy)'}",
    })


# ==================== CLAN INFO (LIVE FETCH) ====================

async def fetch_clan_info_live(clan_id: str, region: str = "BD", force: bool = False) -> dict:
    """Fetch live clan info. Returns a minimal dict on failure so callers degrade gracefully.

    This is a thin wrapper that tries the existing HTTP-based clan-info path.
    All call sites already wrap this in try/except, so any failure simply
    falls back to a generic 'Guild {id}' label.
    """
    cid = str(clan_id or "").strip()
    if not cid or not cid.isdigit():
        return {"ok": False, "clan_id": cid, "clan_name": f"Guild {cid}"}
    reg = str(region or "BD").upper()
    # Try the configured bot client URL for the region (best-effort).
    try:
        url = _default_client_url(reg)
        headers = {"User-Agent": "EliteHexPro/1.0", "Content-Type": "application/octet-stream"}
        payload = _create_clan_payload(cid)
        if payload is None:
            raise ValueError("payload build failed")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        conn = aiohttp.TCPConnector(family=socket.AF_INET, ssl=ctx)
        async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=10)) as sess:
            async with sess.post(url, headers=headers, data=payload) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                raw = await resp.read()
                parsed = Parser(raw).parse() if raw else {}
                clan_name = "Unknown"
                weekly_glory = 0
                try:
                    clan_name = parsed.get("2", {}).get("value", f"Guild {cid}")
                except Exception:
                    pass
                try:
                    weekly_glory = int(parsed.get("5", {}).get("value", 0) or 0)
                except Exception:
                    pass
                return {
                    "ok": True, "clan_id": cid, "clan_name": clan_name,
                    "weekly_glory": weekly_glory, "total_glory": weekly_glory,
                    "region": reg, "raw": parsed,
                }
    except Exception as e:
        return {
            "ok": False, "clan_id": cid, "clan_name": f"Guild {cid}",
            "weekly_glory": 0, "total_glory": 0, "region": reg, "error": str(e),
        }


# ==================== STATS / LOGS API ====================

async def api_stats(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})

    with _bot_logs_lock:
        logs = list(_bot_logs[-100:])

    # Return parsed accounts and stats
    accounts = list(_bot_accounts)
    for a in accounts:
        a["matches_played"] = _matches_completed
        a["active_matches"] = 1 if any("IN_MATCH" in a.get("status", "") for a in accounts) else 0
        a["gained_exp"] = _glory_count
        a["clan_glory"] = _glory_count

    live_matches = sum(1 for a in accounts if "IN_MATCH" in a.get("status", ""))

    # Fetch clan info for display
    clan_summaries = {}
    if _bot_clan_id and _bot_clan_id.isdigit():
        try:
            cinfo = await fetch_clan_info_live(_bot_clan_id, region=_bot_region, force=False)
            clan_summaries[_bot_clan_id] = cinfo
        except Exception:
            clan_summaries[_bot_clan_id] = {"clan_name": f"Guild {_bot_clan_id}", "total_glory": _glory_count}

    return aiohttp.web.json_response({
        "accounts": accounts,
        "logs": logs,
        "total_glory": _glory_count,
        "uptime": int(time.time() - _bot_start_time) if _bot_running else 0,
        "max_concurrent_matches": 0,
        "bots_online": len(accounts),
        "matches_started": _matches_started,
        "matches_completed": _matches_completed,
        "live_matches": live_matches,
        "clans": clan_summaries,
        "active_guilds": list_active_guilds(),
        "guild_count": len(list_active_guilds()),
    })


async def api_teams(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    teams = load_all_team_files()
    hist = _load_clan_history()
    # Add current running status, parsed data, and clan info
    for t in teams:
        cid = str(t.get("clan_id", ""))
        reg = str(t.get("region", "BD")).upper()
        if _bot_running and cid == str(_bot_clan_id):
            t["active_matches"] = sum(1 for a in _bot_accounts if "IN_MATCH" in a.get("status", ""))
            t["matches_played"] = _matches_completed
            t["total_gained_exp"] = _glory_count
            t["group_glory"] = _glory_count
            t["bots_live"] = list(_bot_accounts)
            t["alive_bots"] = sum(1 for a in _bot_accounts if a.get("status") not in ("OFFLINE",))
            t["uptime_seconds"] = int(time.time() - _bot_start_time)
        else:
            t["active_matches"] = 0
            t["matches_played"] = 0
            t["total_gained_exp"] = 0
            t["group_glory"] = 0
            t["bots_live"] = []
            t["alive_bots"] = 0
            t["uptime_seconds"] = 0
        # Fetch clan info for this team's clan
        if cid and cid.isdigit():
            try:
                cinfo = await fetch_clan_info_live(cid, region=reg, force=False)
                t["clan_name"] = cinfo.get("clan_name", f"Guild {cid}")
                t["clan_info"] = cinfo
                ch = hist.get(cid, {})
                t["group_glory"] = t.get("group_glory", 0) + int(cinfo.get("weekly_glory", 0) or 0)
            except Exception:
                t["clan_name"] = f"Guild {cid}"
                t["clan_info"] = {"clan_name": f"Guild {cid}", "clan_id": cid}
        else:
            t["clan_name"] = f"Guild {cid}"
            t["clan_info"] = {}
    return aiohttp.web.json_response({"ok": True, "teams": teams, "max_concurrent_matches": 0})


async def api_progress(request):
    with _bot_logs_lock:
        recent = _bot_logs[-20:]
    # _bot_launching is True during launch phase, False after bots are started
    # The dashboard checks 'creating' to know when to close the launch modal
    return aiohttp.web.json_response({
        "creating": _bot_launching,
        "create_meta": {
            "active": _bot_launching,
            "step": 3 if _bot_running else (_bot_launching and 2 or 0),
            "done": len(_bot_accounts) if _bot_accounts else (4 if _bot_running else 0),
            "total": _bot_count,
            "region": _bot_region,
            "clan_id": _bot_clan_id,
            "started_at": _bot_start_time,
            "stage_text": "Bot running" if _bot_running and not _bot_launching else ("Launching..." if _bot_launching else "Idle"),
        },
        "create_progress": [l["message"] for l in recent],
    })


async def api_ping(request):
    return aiohttp.web.json_response({
        "ok": True, "app": "ELITE_HEX_PRO",
        "bot_running": _bot_running,
        "auto_login_key": AUTO_LOGIN_KEY,
    })


# ==================== OTHER API ENDPOINTS (stubs that return OK) ====================

async def api_account_restart(request):
    """Restart the bot subprocess."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    # Stop and restart with same settings
    region = _bot_region
    clan_id = _bot_clan_id
    count = _bot_count
    stop_bot_subprocess()
    await asyncio.sleep(1.0)
    ok = start_bot_subprocess(region, clan_id, count)
    return aiohttp.web.json_response({"ok": ok, "message": "Bot restarting" if ok else "Failed"})

async def api_account_pause(request):
    """Stop the bot subprocess (acts as pause/stop)."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    stop_bot_subprocess()
    return aiohttp.web.json_response({"ok": True, "message": "Bot stopped"})

async def api_team_delete(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    clan_id = str(body.get("clan_id", body.get("group_id", "")))
    path = os.path.join(TEAMS_DIR, f"group_{clan_id}.json")
    if os.path.exists(path):
        os.remove(path)
    if str(_bot_clan_id) == str(clan_id):
        stop_bot_subprocess()
    return aiohttp.web.json_response({"ok": True})

async def api_redeem(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    code = str(body.get("code", "")).strip().upper()
    coupons = load_coupons()
    if code not in coupons:
        return aiohttp.web.json_response({"ok": False, "error": "Invalid coupon"})
    c = coupons[code]
    if c.get("used_by"):
        return aiohttp.web.json_response({"ok": False, "error": "Already used"})
    credits = int(c.get("credits", 1))
    users = load_users()
    u = users.get(s.get("username", ""), {})
    u["credits"] = u.get("credits", 0) + credits
    c["used_by"] = s.get("username", "")
    c["used_at"] = time.time()
    coupons[code] = c
    save_coupons(coupons)
    save_users(users)
    return aiohttp.web.json_response({"ok": True, "credits_added": credits, "new_balance": u["credits"]})

async def api_history(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    users = load_users()
    u = users.get(s.get("username", ""), {})
    return aiohttp.web.json_response({"ok": True, "history": u.get("guilds", [])[-500:]})

async def api_squad_info(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    clan_id = request.query.get("clan_id", "")
    teams = load_all_team_files()
    for t in teams:
        if str(t.get("clan_id", "")) == str(clan_id):
            return aiohttp.web.json_response({"ok": True, "bots": []})
    return aiohttp.web.json_response({"ok": False, "error": "Guild not found"})

async def api_change_password(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    new_pw = str(body.get("new_password", ""))
    if len(new_pw) < 4:
        return aiohttp.web.json_response({"ok": False, "error": "Password too short"})
    users = load_users()
    u = users.get(s.get("username", ""), {})
    if u.get("password") != _hash_password(body.get("old_password", "")):
        return aiohttp.web.json_response({"ok": False, "error": "Wrong current password"})
    u["password"] = _hash_password(new_pw)
    users[s.get("username", "")] = u
    save_users(users)
    return aiohttp.web.json_response({"ok": True})

async def api_notices(request):
    return aiohttp.web.json_response({"ok": True, "notices": load_notices()})

async def api_clan_info(request):
    """Fetch live clan info (name, bio, members, glory) from FF API."""
    clan_id = str(request.query.get("clan_id", "")).strip()
    region = str(request.query.get("region", "BD")).strip() or "BD"
    force = request.query.get("refresh") in ("1", "true", "yes")
    if not clan_id or not clan_id.isdigit():
        return aiohttp.web.json_response({"ok": False, "clan_id": clan_id, "clan_name": f"Guild {clan_id}"})
    try:
        data = await fetch_clan_info_live(clan_id, region=region, force=force)
        return aiohttp.web.json_response(data)
    except Exception as e:
        return aiohttp.web.json_response({"ok": False, "error": str(e), "clan_id": clan_id, "clan_name": f"Guild {clan_id}"})

async def api_logs_clear(request):
    with _bot_logs_lock:
        _bot_logs.clear()
    return aiohttp.web.json_response({"ok": True})



# ==================== GUILD INFO STATE ====================
_bot_tokens: List[str] = []  # JWT tokens parsed from main3.py stdout
_clan_info_cache: Dict[str, dict] = {}
_CLAN_CACHE_TTL = 8.0
_clan_history_memo: Optional[dict] = None
_clan_history_memo_time: float = 0.0
_CLAN_HISTORY_MEMO_TTL = 5.0

def _add_bot_token(token: str):
    """Track JWT tokens parsed from main3.py stdout for clan info API calls."""
    if token and len(token) > 50 and token not in _bot_tokens:
        _bot_tokens.append(token)
        if len(_bot_tokens) > 10:
            _bot_tokens.pop(0)

def _pick_clan_auth_candidates(region: str = "BD") -> List[tuple[str, str, int]]:
    """Pick JWT tokens for clan info API calls."""
    reg = str(region or "BD").upper()
    default_url = _default_client_url(reg)
    cands = []
    for tok in _bot_tokens:
        try:
            parts = str(tok).split(".")
            if len(parts) < 2:
                continue
            p = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p))
            jreg = str(claims.get("lock_region") or claims.get("noti_region") or "").upper()
            eff_reg = jreg or reg
            eff_url = _normalize_server_url(default_url, eff_reg)
            cands.append((tok, eff_url, 0))
        except Exception:
            cands.append((tok, default_url, 0))
    return cands

REGION_CLIENT_URLS = {
    "IND": "https://clientbp.freefireind.in",
    "BR": "https://client.us.freefiremobile.com",
    "US": "https://client.us.freefiremobile.com",
    "NA": "https://client.us.freefiremobile.com",
    "SAC": "https://client.us.freefiremobile.com",
}


def _default_client_url(region: str = "BD") -> str:
    return REGION_CLIENT_URLS.get(str(region or "BD").upper(), "https://clientbp.ppmainecoonghj.com")


def _normalize_server_url(url: Optional[str], region: str = "BD") -> str:
    reg = str(region or "BD").upper()
    u = str(url or "").strip().rstrip("/")
    if reg == "IND":
        if not u or "client.ind.freefiremobile.com" in u or "ppmainecoonghj.com" in u:
            return "https://clientbp.freefireind.in"
    return u or _default_client_url(reg)


def _raw_fields_multi(buf: bytes) -> dict:
    out: Dict[int, list] = {}
    pos = 0
    n = len(buf)
    while pos < n:
        tag = 0
        shift = 0
        while pos < n:
            b = buf[pos]
            pos += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return out
        fn = tag >> 3
        wt = tag & 7
        if fn <= 0:
            return out
        if wt == 0:
            val = 0
            shift = 0
            while pos < n:
                b = buf[pos]
                pos += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            out.setdefault(fn, []).append(("varint", val))
        elif wt == 1:
            if pos + 8 > n:
                return out
            pos += 8
        elif wt == 2:
            ln = 0
            shift = 0
            while pos < n:
                b = buf[pos]
                pos += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if ln < 0 or pos + ln > n:
                return out
            out.setdefault(fn, []).append(("bytes", buf[pos:pos + ln]))
            pos += ln
        elif wt == 5:
            if pos + 4 > n:
                return out
            pos += 4
        else:
            return out
    return out




def _extract_member_glory(raw_bytes: bytes) -> Dict[str, int]:
    res: Dict[str, int] = {}
    if not raw_bytes or len(raw_bytes) < 6:
        return res
    for off in (0, 64, 48, 32, 16):
        if len(raw_bytes) <= off + 4:
            continue
        chunk = raw_bytes[off:]
        try:
            pb = infoClan_pb2.GuildInfoResponse()
            pb.ParseFromString(chunk)
            if pb.members:
                for m in pb.members:
                    muid = str(getattr(m.basicInfo, "uid", 0) or 0)
                    if muid and muid != "0":
                        res[muid] = int(getattr(m, "weeklyActivity", 0) or getattr(m, "contribution", 0) or getattr(m, "totalActivity", 0) or 0)
                if res:
                    return res
        except Exception:
            pass
        try:
            top = _raw_fields_multi(chunk)
            for fn in (1, 2):
                for wt, val in top.get(fn, []):
                    if wt != "bytes":
                        continue
                    mf = _raw_fields_multi(val)
                    bi_list = [v for t, v in mf.get(1, []) if t == "bytes"]
                    if not bi_list:
                        continue
                    bi = _raw_fields_multi(bi_list[0])
                    uid_vals = [v for t, v in bi.get(1, []) if t == "varint"]
                    if not uid_vals:
                        continue
                    muid = str(uid_vals[0])
                    if not muid or muid == "0":
                        continue
                    wk = 0
                    for gfn in (10, 13, 11):
                        gvals = [v for t, v in mf.get(gfn, []) if t == "varint"]
                        if gvals and int(gvals[0]) > 0:
                            wk = int(gvals[0])
                            break
                    res[muid] = wk
            if res:
                return res
        except Exception:
            pass
    return res




def encode_varint(value: int) -> bytes:
    """Encode an integer as a protobuf varint."""
    if value < 0:
        raise ValueError("varint cannot encode negative values")
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value & 0x7F)
    return bytes(out)


def _create_clan_payload(clan_id: str) -> Optional[bytes]:
    try:
        raw = encode_varint(0x08) + encode_varint(int(clan_id))
        return AES.new(AES_KEY, AES.MODE_CBC, AES_IV).encrypt(pad(raw, AES.block_size))
    except Exception:
        return None




def _resolve_weekly_baseline(ch: dict, cur_t: int, cur_w: int) -> int:
    """Resolve the initial weekly glory baseline for Started Glory / Was display."""
    if ch.get("weekly_baseline_locked"):
        init_w = int(ch.get("initial_weekly_glory") or 0)
        if init_w > 0:
            return init_w

    init_w = ch.get("initial_weekly_glory")
    if init_w is not None and int(init_w or 0) > 0:
        return int(init_w)

    init_t = int(ch.get("initial_total_glory") or 0)
    if cur_w <= 0:
        return 0

    if cur_t > 0 and cur_t == cur_w and 0 < init_t <= cur_w:
        return init_t

    if init_t > 0 and cur_t >= init_t:
        derived = cur_w - (cur_t - init_t)
        if derived > 0:
            return derived

    nz = [int(p.get("weekly_glory") or 0) for p in (ch.get("history") or []) if int(p.get("weekly_glory") or 0) > 0]
    if nz and nz[0] < cur_w:
        return nz[0]

    return 0




def _load_clan_history() -> dict:
    global _clan_history_memo, _clan_history_memo_time
    now = time.time()
    if _clan_history_memo is not None and (now - _clan_history_memo_time) < _CLAN_HISTORY_MEMO_TTL:
        return _clan_history_memo
    if os.path.exists(CLAN_HISTORY_FILE):
        try:
            with open(CLAN_HISTORY_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                if isinstance(d, dict):
                    _clan_history_memo = d
                    _clan_history_memo_time = now
                    return d
        except Exception:
            pass
    return {}


def _save_clan_history(data: dict) -> None:
    global _clan_history_memo, _clan_history_memo_time
    _clan_history_memo = data
    _clan_history_memo_time = time.time()
    try:
        tmp = CLAN_HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, separators=(",", ":"))
        os.replace(tmp, CLAN_HISTORY_FILE)
    except Exception:
        pass


def _jwt_is_fresh(tok: str, server_time: Any = None, cached_at: Any = None) -> tuple[bool, str]:
    try:
        parts = str(tok).split(".")
        if len(parts) < 2:
            return False, ""
        p = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(p))
        exp = float(claims.get("exp") or 0)
        jreg = str(claims.get("lock_region") or claims.get("noti_region") or "").upper()
        # Note: Windows host clock may differ from Garena server clock by days/weeks.
        # Compute elapsed time relative to server_time/cached_at when available rather than comparing raw exp against local time.time().
        try:
            st = float(server_time or 0)
            ca = float(cached_at or 0)
            if exp and st > 0 and ca > 0:
                est_server_now = st + max(0.0, time.time() - ca)
                if exp < est_server_now + 15:
                    return False, jreg
        except Exception:
            pass
        return True, jreg
    except Exception:
        return True, ""


# ==================== BIO SYSTEM (auto-set on all accounts, master-panel only) ====================
DEFAULT_BIO = "[b][c][ff00ae] Admin @ELITE_HEX_PRO_OWNER"

def _encode_varint(n: int) -> bytes:
    if n < 0:
        return b""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)

def _create_proto(fields: dict) -> bytes:
    buf = bytearray()
    for fn, val in fields.items():
        fn = int(fn)
        if isinstance(val, int):
            buf.extend(_encode_varint((fn << 3) | 0))
            buf.extend(_encode_varint(val))
        elif isinstance(val, str):
            enc = val.encode("utf-8")
            buf.extend(_encode_varint((fn << 3) | 2))
            buf.extend(_encode_varint(len(enc)))
            buf.extend(enc)
        elif isinstance(val, (bytes, bytearray)):
            buf.extend(_encode_varint((fn << 3) | 2))
            buf.extend(_encode_varint(len(val)))
            buf.extend(val)
        elif isinstance(val, dict):
            sub = _create_proto(val)
            buf.extend(_encode_varint((fn << 3) | 2))
            buf.extend(_encode_varint(len(sub)))
            buf.extend(sub)
    return bytes(buf)

def _encrypt_aes(hex_data: str) -> str:
    cipher = AES.new(AES_KEY, AES.MODE_CBC, AES_IV)
    return cipher.encrypt(pad(bytes.fromhex(hex_data), AES.block_size)).hex()

def _bio_headers(jwt: str, surl: str, rel_ver: str = "OB55") -> dict:
    host = str(surl).replace("https://", "").replace("http://", "").split("/")[0]
    return {
        "authorization": f"Bearer {jwt}",
        "x-ga": "v1 1",
        "content-type": "application/x-www-form-urlencoded",
        "accept-encoding": "deflate, gzip",
        "releaseversion": str(rel_ver),
        "user-agent": "UnityPlayer/2018.4.12f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
        "accept": "*/*",
        "x-unity-version": "2018.4.12f1",
        "x-ga-sv": str(int(time.time())),
        "host": host,
    }

async def _set_bio_on_account(jwt: str, server_url: str, region: str, bio_text: str) -> bool:
    """Set bio on a single FF account via /UpdateSocialBasicInfo."""
    bio_text = (bio_text or DEFAULT_BIO).strip()
    if not bio_text or not jwt:
        return False
    surl = _normalize_server_url(server_url, region)
    if not surl.startswith(("http://", "https://")):
        surl = "https://" + surl
    surl = surl.rstrip("/")
    url = f"{surl}/UpdateSocialBasicInfo"
    hdrs = _bio_headers(jwt, surl)
    payload = bytes.fromhex(_encrypt_aes(_create_proto({2: 17, 8: bio_text, 9: 1}).hex()))
    try:
        import ssl as _ssl
        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        conn = aiohttp.TCPConnector(family=socket.AF_INET, ssl=ctx)
        async with aiohttp.ClientSession(connector=conn, timeout=aiohttp.ClientTimeout(total=15)) as sess:
            async with sess.post(url, headers=hdrs, data=payload) as resp:
                return resp.status == 200
    except Exception:
        return False

async def _auto_set_bio_all_accounts(bio_text: str = None):
    """Auto-set bio on ALL accounts that have JWT tokens. Called after account generation."""
    bio_text = bio_text or DEFAULT_BIO
    if not _bot_tokens:
        _log("[BIO] No JWT tokens available yet — skipping bio set", "warning")
        return

    _log(f"[BIO] Setting bio on {len(_bot_tokens)} accounts: {bio_text[:40]}...", "info")
    success = 0
    failed = 0

    for i, jwt in enumerate(_bot_tokens):
        try:
            # Determine region from JWT
            region = "BD"
            try:
                parts = jwt.split(".")
                if len(parts) >= 2:
                    p = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(p))
                    region = str(claims.get("lock_region") or claims.get("noti_region") or "BD").upper()
            except Exception:
                pass

            surl = _normalize_server_url(_default_client_url(region), region)
            ok = await _set_bio_on_account(jwt, surl, region, bio_text)
            if ok:
                success += 1
                _log(f"[BIO] Account {i+1}/{len(_bot_tokens)} bio set ✓", "success")
            else:
                failed += 1
                _log(f"[BIO] Account {i+1}/{len(_bot_tokens)} bio failed ✘", "warning")
        except Exception as e:
            failed += 1
            _log(f"[BIO] Account {i+1} error: {e}", "error")

    _log(f"[BIO] Done: {success} success, {failed} failed", "info")

# ==================== APP SETTINGS (Branding, Buy Link, Login Credits, Maintenance) ====================
APP_SETTINGS_FILE = os.path.join(CURRENT_DIR, "app_settings.json")

_DEFAULT_SETTINGS = {
    "site_name": "ELITE HEX PRO GLORY",
    "logo_url": "/assets/guild-emblem.png",
    "primary_color": "#d8cfbc",
    "secondary_color": "#a0a58a",
    "accent_color": "#54dda0",
    "buy_credit_link": "https://t.me/Itz_Jahid_X",
    "login_credits": 20,
    "maintenance_mode": False,
    "maintenance_message": "System under maintenance. Please check back later.",
    "maintenance_start": None,
    "maintenance_end": None,
    "force_update": {"url": "", "required": False},
    "proxy_list": "",  # Admin-configured proxies, one per line (host:port or user:pass@host:port)
}

_settings_cache: Optional[dict] = None
_settings_cache_time = 0.0
_SETTINGS_CACHE_TTL = 15.0  # refresh from Firebase every 15s


def load_settings() -> dict:
    """Load settings — merge from Firebase `config` (bot reads this) + `settings` (admin-panel reads this),
    then local JSON fallback, with in-memory cache (15s TTL)."""
    global _settings_cache, _settings_cache_time
    now = time.time()
    if _settings_cache is not None and (now - _settings_cache_time) < _SETTINGS_CACHE_TTL:
        return _settings_cache

    merged = dict(_DEFAULT_SETTINGS)

    # 1. Read `config` path (what the bot reads) — primary source
    config = _fb_get("config")
    if config and isinstance(config, dict):
        if "maintenance" in config:
            merged["maintenance_mode"] = bool(config["maintenance"])
        if "free_run_limit" in config:
            try:
                merged["login_credits"] = int(config["free_run_limit"])
            except Exception:
                pass
        # Force update fields from config
        zip_url = str(config.get("zip_url", "") or "")
        updating = bool(config.get("updating", False))
        update_msg = str(config.get("update_message", "") or "")
        if zip_url or updating:
            merged["force_update"] = {"url": zip_url, "required": updating}
        if update_msg and not merged.get("maintenance_message"):
            merged["maintenance_message"] = update_msg

    # 2. Read `settings` path (what admin-panel writes) — overrides config
    settings = _fb_get("settings")
    if settings and isinstance(settings, dict):
        merged.update(settings)
        # Map admin-panel field names -> internal
        if "maintenance" in settings:
            merged["maintenance_mode"] = bool(settings["maintenance"])
        if "update" in settings:
            upd = settings["update"]
            if upd and isinstance(upd, dict):
                merged["force_update"] = {
                    "url": str(upd.get("url", "") or ""),
                    "required": bool(upd.get("required", False)),
                }
            else:
                merged["force_update"] = {"url": "", "required": False}

    # 3. Local JSON fallback (if Firebase returned nothing)
    if not config and not settings and os.path.exists(APP_SETTINGS_FILE):
        try:
            with open(APP_SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                merged.update(data)
        except Exception:
            pass

    _settings_cache = merged
    _settings_cache_time = now
    # Cache locally
    try:
        with open(APP_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(merged, f, indent=2)
    except Exception:
        pass
    return merged

def save_settings(settings: dict):
    """Save settings to in-memory cache + Firebase `config` (bot) + `settings` (admin-panel) + local JSON.

    Field mapping:
      maintenance_mode  → config.maintenance  +  settings.maintenance
      force_update.url  → config.zip_url      +  settings.update.url
      force_update.required → config.updating +  settings.update.required
      login_credits     → config.free_run_limit
    """
    global _settings_cache, _settings_cache_time
    _settings_cache = settings
    _settings_cache_time = time.time()

    maint = bool(settings.get("maintenance_mode", False))
    fu = settings.get("force_update") or {"url": "", "required": False}
    url = str(fu.get("url", "") or "")
    required = bool(fu.get("required", False))
    login_credits = int(settings.get("login_credits", 20))

    # 1. PATCH to `config` (what the bot reads) — merge, don't overwrite bot's other fields
    _fb_patch("config", {
        "maintenance": maint,
        "zip_url": url,
        "updating": required,
        "update_message": str(settings.get("maintenance_message", "") or "App is updating. Please wait..."),
        "free_run_limit": login_credits,
    })

    # 2. PUT to `settings` (what admin-panel reads) — full object
    fb_settings = dict(settings)
    fb_settings["maintenance"] = maint
    fb_settings["update"] = {
        "url": url,
        "required": required,
        "updated_at": int(time.time()),
    }
    _fb_put("settings", fb_settings)

    # 3. Local JSON backup
    try:
        with open(APP_SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception:
        pass


# ==================== CUSTOM COUPON SYSTEM ====================

def create_custom_coupon(code: str, credits: int, max_devices: int, created_by: str = "admin") -> dict:
    """Create a coupon with custom name, device limit, and credit amount."""
    coupons = load_coupons()
    code = code.strip().upper()
    if code in coupons:
        return {"ok": False, "error": "Coupon code already exists"}
    coupons[code] = {
        "credits": max(1, credits),
        "max_devices": max(1, max_devices),
        "created": time.time(),
        "created_by": created_by,
        "used_by": None,
        "devices": {},
        "active": True,
    }
    save_coupons(coupons)
    return {"ok": True, "code": code}

def redeem_coupon(code: str, username: str, device_id: str) -> dict:
    """Redeem a coupon with device limit tracking."""
    coupons = load_coupons()
    code = code.strip().upper()
    if code not in coupons:
        return {"ok": False, "error": "Invalid coupon code"}
    c = coupons[code]
    if not c.get("active", True):
        return {"ok": False, "error": "Coupon is deactivated"}
    devices = c.get("devices", {})
    if username in devices:
        return {"ok": False, "error": "You already redeemed this coupon"}
    max_dev = c.get("max_devices", 1)
    if len(devices) >= max_dev:
        return {"ok": False, "error": "Coupon device limit reached"}
    credits = c.get("credits", 0)
    devices[username] = {"device_id": device_id, "redeemed_at": time.time()}
    c["devices"] = devices
    if len(devices) >= max_dev:
        c["active"] = False
    coupons[code] = c
    save_coupons(coupons)
    return {"ok": True, "credits_added": credits}


# ==================== BLACKLIST (BL) SYSTEM ====================
BL_FILE = os.path.join(CURRENT_DIR, "blacklist.json")

def load_bl() -> dict:
    if os.path.exists(BL_FILE):
        try:
            with open(BL_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_bl(bl: dict):
    try:
        with open(BL_FILE, "w", encoding="utf-8") as f:
            json.dump(bl, f, indent=2)
    except Exception:
        pass

def add_to_bl(username: str, credit_limit: int, reason: str = "", added_by: str = "admin") -> dict:
    bl = load_bl()
    username = username.strip().lower()
    bl[username] = {
        "credit_limit": max(0, credit_limit),
        "credits_used": 0,
        "reason": reason,
        "added_by": added_by,
        "added_at": time.time(),
        "active": True,
    }
    save_bl(bl)
    return {"ok": True}

def check_bl(username: str) -> dict:
    """Check if user is blacklisted. Returns BL info or None."""
    bl = load_bl()
    username = username.strip().lower()
    if username in bl and bl[username].get("active", True):
        entry = bl[username]
        remaining = entry["credit_limit"] - entry["credits_used"]
        return {
            "blacklisted": True,
            "remaining": remaining,
            "limit": entry["credit_limit"],
            "used": entry["credits_used"],
        }
    return {"blacklisted": False}

def update_bl_usage(username: str, credits_spent: int):
    """Update BL credits used when user spends credits."""
    bl = load_bl()
    username = username.strip().lower()
    if username in bl and bl[username].get("active", True):
        bl[username]["credits_used"] += credits_spent
        save_bl(bl)


# ==================== USER MESSAGING SYSTEM ====================
MESSAGES_FILE = os.path.join(CURRENT_DIR, "messages.json")

def load_messages() -> list:
    if os.path.exists(MESSAGES_FILE):
        try:
            with open(MESSAGES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_messages(messages: list):
    try:
        with open(MESSAGES_FILE, "w", encoding="utf-8") as f:
            json.dump(messages, f, indent=2)
    except Exception:
        pass

def send_message(to_user: str, message: str, from_admin: str = "admin") -> dict:
    messages = load_messages()
    msg = {
        "id": secrets.token_hex(6),
        "to": to_user,
        "from": from_admin,
        "message": message,
        "sent_at": time.time(),
        "read": False,
    }
    messages.append(msg)
    save_messages(messages)
    return {"ok": True}

def broadcast_message(message: str, from_admin: str = "admin") -> dict:
    users = load_users()
    messages = load_messages()
    count = 0
    for username in users:
        messages.append({
            "id": secrets.token_hex(6),
            "to": username,
            "from": from_admin,
            "message": message,
            "sent_at": time.time(),
            "read": False,
        })
        count += 1
    save_messages(messages)
    return {"ok": True, "sent": count}


# ==================== GUILD DELETE AUDIT LOG ====================
AUDIT_LOG_FILE = os.path.join(CURRENT_DIR, "audit_log.json")

def load_audit_log() -> list:
    if os.path.exists(AUDIT_LOG_FILE):
        try:
            with open(AUDIT_LOG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_audit_log(log: list):
    try:
        with open(AUDIT_LOG_FILE, "w", encoding="utf-8") as f:
            json.dump(log, f, indent=2)
    except Exception:
        pass

def add_audit_entry(action: str, target: str, performed_by: str, details: str = ""):
    log = load_audit_log()
    log.append({
        "id": secrets.token_hex(6),
        "action": action,
        "target": target,
        "performed_by": performed_by,
        "details": details,
        "timestamp": time.time(),
    })
    save_audit_log(log)


# ==================== RECYCLE BIN (soft-deleted guilds) ====================
RECYCLE_BIN_FILE = os.path.join(CURRENT_DIR, "recycle_bin.json")

def load_recycle_bin() -> list:
    if os.path.exists(RECYCLE_BIN_FILE):
        try:
            with open(RECYCLE_BIN_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

def save_recycle_bin(bin_data: list):
    try:
        with open(RECYCLE_BIN_FILE, "w", encoding="utf-8") as f:
            json.dump(bin_data, f, indent=2)
    except Exception:
        pass

def soft_delete_guild(clan_id: str, deleted_by: str) -> dict:
    """Soft delete: move guild to recycle bin."""
    teams = load_all_team_files()
    for t in teams:
        if str(t.get("clan_id", "")) == str(clan_id):
            # Backup guild data
            bin_data = load_recycle_bin()
            t["deleted_by"] = deleted_by
            t["deleted_at"] = time.time()
            bin_data.append(t)
            save_recycle_bin(bin_data)
            # Delete the team file
            path = os.path.join(TEAMS_DIR, f"group_{t.get('group_id', clan_id)}.json")
            if os.path.exists(path):
                os.remove(path)
            # Audit log
            add_audit_entry("soft_delete", clan_id, deleted_by, f"Guild {clan_id} moved to recycle bin")
            return {"ok": True}
    return {"ok": False, "error": "Guild not found"}

def restore_guild(clan_id: str, restored_by: str) -> dict:
    """Restore guild from recycle bin."""
    bin_data = load_recycle_bin()
    for i, item in enumerate(bin_data):
        if str(item.get("clan_id", "")) == str(clan_id):
            # Restore the team file
            gid = item.get("group_id", clan_id)
            path = os.path.join(TEAMS_DIR, f"group_{gid}.json")
            # Remove deleted metadata
            item.pop("deleted_by", None)
            item.pop("deleted_at", None)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(item, f, indent=2)
            # Remove from recycle bin
            bin_data.pop(i)
            save_recycle_bin(bin_data)
            add_audit_entry("restore", clan_id, restored_by, f"Guild {clan_id} restored from recycle bin")
            return {"ok": True}
    return {"ok": False, "error": "Guild not found in recycle bin"}

def hard_delete_guild(clan_id: str, deleted_by: str) -> dict:
    """Permanent delete: remove from recycle bin."""
    bin_data = load_recycle_bin()
    original_len = len(bin_data)
    bin_data = [item for item in bin_data if str(item.get("clan_id", "")) != str(clan_id)]
    if len(bin_data) < original_len:
        save_recycle_bin(bin_data)
        add_audit_entry("hard_delete", clan_id, deleted_by, f"Guild {clan_id} permanently deleted")
        return {"ok": True}
    return {"ok": False, "error": "Guild not found in recycle bin"}


# ==================== NEW FEATURE API ENDPOINTS ====================

async def api_app_settings(request):
    """Get/set app settings (branding, buy link, login credits, maintenance)."""
    s = _current_user(request)
    if not s or not s.get("is_admin"):
        if not _is_admin(request):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    if request.method == "POST":
        body = await request.json()
        settings = load_settings()
        for key in ("site_name", "logo_url", "primary_color", "secondary_color", "accent_color",
                     "buy_credit_link", "login_credits", "maintenance_mode", "maintenance_message",
                     "maintenance_start", "maintenance_end"):
            if key in body:
                settings[key] = body[key]
        save_settings(settings)
        _log(f"[SETTINGS] Updated by admin", "info")
        return aiohttp.web.json_response({"ok": True, "settings": settings})
    return aiohttp.web.json_response({"ok": True, "settings": load_settings()})


async def api_custom_coupon_create(request):
    """Create custom coupon with name, device limit, credits."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    code = str(body.get("code", "")).strip().upper()
    credits = int(body.get("credits", 1))
    max_devices = int(body.get("max_devices", 1))
    if not code:
        return aiohttp.web.json_response({"ok": False, "error": "Coupon code required"})
    result = create_custom_coupon(code, credits, max_devices, "admin")
    return aiohttp.web.json_response(result)


async def api_coupon_history(request):
    """View coupon redemption history."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    coupons = load_coupons()
    out = []
    for code, c in coupons.items():
        devices = c.get("devices", {})
        for user, dev_info in devices.items():
            out.append({
                "code": code, "username": user,
                "device_id": dev_info.get("device_id", ""),
                "redeemed_at": dev_info.get("redeemed_at", 0),
                "credits": c.get("credits", 0),
                "status": "active" if c.get("active", True) else "used-up",
            })
    out.sort(key=lambda x: x.get("redeemed_at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "history": out})


async def api_bl_add(request):
    """Add user to blacklist with credit limit."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    credit_limit = int(body.get("credit_limit", 0))
    reason = str(body.get("reason", ""))
    if not username:
        return aiohttp.web.json_response({"ok": False, "error": "Username required"})
    add_to_bl(username, credit_limit, reason, "admin")
    _log(f"[BL] {username} blacklisted (limit: {credit_limit})", "warning")
    return aiohttp.web.json_response({"ok": True})


async def api_bl_list(request):
    """List all blacklisted users."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    bl = load_bl()
    users = load_users()
    out = []
    for username, entry in bl.items():
        if not entry.get("active", True):
            continue
        u = users.get(username, {})
        out.append({
            "username": username,
            "credit_balance": u.get("credits", 0),
            "bl_limit": entry.get("credit_limit", 0),
            "credits_used": entry.get("credits_used", 0),
            "remaining": entry.get("credit_limit", 0) - entry.get("credits_used", 0),
            "reason": entry.get("reason", ""),
            "added_by": entry.get("added_by", ""),
            "added_at": entry.get("added_at", 0),
        })
    out.sort(key=lambda x: x.get("added_at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "blacklist": out})


async def api_bl_remove(request):
    """Remove user from blacklist."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    bl = load_bl()
    if username in bl:
        bl[username]["active"] = False
        save_bl(bl)
        _log(f"[BL] {username} removed from blacklist", "info")
        return aiohttp.web.json_response({"ok": True})
    return aiohttp.web.json_response({"ok": False, "error": "User not in blacklist"})


async def api_bl_edit(request):
    """Edit BL credit limit."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    new_limit = int(body.get("credit_limit", 0))
    bl = load_bl()
    if username in bl:
        bl[username]["credit_limit"] = new_limit
        save_bl(bl)
        return aiohttp.web.json_response({"ok": True})
    return aiohttp.web.json_response({"ok": False, "error": "User not in blacklist"})


async def api_message_send(request):
    """Send direct message to user."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    to_user = str(body.get("username", "")).strip().lower()
    message = str(body.get("message", ""))
    if not to_user or not message:
        return aiohttp.web.json_response({"ok": False, "error": "Username and message required"})
    send_message(to_user, message, "admin")
    return aiohttp.web.json_response({"ok": True})


async def api_message_broadcast(request):
    """Broadcast to all users."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    message = str(body.get("message", ""))
    if not message:
        return aiohttp.web.json_response({"ok": False, "error": "Message required"})
    result = broadcast_message(message, "admin")
    return aiohttp.web.json_response(result)


async def api_messages_get(request):
    """Get messages for current user."""
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    messages = load_messages()
    user_msgs = [m for m in messages if m.get("to") == s.get("username", "")]
    return aiohttp.web.json_response({"ok": True, "messages": user_msgs})


async def api_guild_soft_delete(request):
    """Soft delete guild (admin only)."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    clan_id = str(body.get("clan_id", ""))
    result = soft_delete_guild(clan_id, "admin")
    return aiohttp.web.json_response(result)


async def api_guild_hard_delete(request):
    """Hard delete guild (master only)."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    clan_id = str(body.get("clan_id", ""))
    result = hard_delete_guild(clan_id, "admin")
    return aiohttp.web.json_response(result)


async def api_recycle_bin(request):
    """List/restore/permanent-delete from recycle bin."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    if request.method == "POST":
        body = await request.json()
        action = str(body.get("action", ""))
        clan_id = str(body.get("clan_id", ""))
        if action == "restore":
            return aiohttp.web.json_response(restore_guild(clan_id, "admin"))
        elif action == "permanent_delete":
            return aiohttp.web.json_response(hard_delete_guild(clan_id, "admin"))
    return aiohttp.web.json_response({"ok": True, "recycle_bin": load_recycle_bin()})


async def api_audit_log(request):
    """View audit log."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    return aiohttp.web.json_response({"ok": True, "audit_log": load_audit_log()[-200:]})


# ==================== MASTER-PANEL ADMIN API ====================
# These back the master-panel.html UI (password unlock + stats/notices/coupons/users/history/bans).

def _admin_session_token() -> str:
    return secrets.token_hex(24)


def _check_master_auth(request) -> bool:
    """True if the caller is an admin (via regular session cookie OR master-panel session)."""
    if _is_admin(request):
        return True
    cookie = request.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("master_session=") and part[15:] in ADMIN_SESSIONS:
            return True
    return False


async def api_admin_login(request):
    """Master-panel password unlock.

    Accepts {password: <pw>} and validates against the admin user's password in users.json.
    On success sets a `master_session` cookie so subsequent /api/admin/* calls authenticate.
    """
    body = await request.json()
    pw = str(body.get("password", ""))
    users = load_users()
    for uname, u in users.items():
        if u.get("is_admin") and u.get("password") == _hash_password(pw):
            token = _admin_session_token()
            ADMIN_SESSIONS[token] = {"username": uname, "created": time.time()}
            resp = aiohttp.web.json_response({"ok": True, "username": uname})
            resp.set_cookie("master_session", token, max_age=86400, httponly=True, samesite="Lax")
            add_audit_entry("admin_login", uname, uname, "Master-panel login")
            return resp
    return aiohttp.web.json_response({"ok": False, "error": "Wrong password"})


async def api_admin_stats(request):
    """Aggregate stats for master-panel dashboard."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    users = load_users()
    coupons = load_coupons()
    total_credits = 0
    total_spent = 0
    for u in users.values():
        total_credits += int(u.get("credits", 0) or 0)
        for g in u.get("guilds", []) or []:
            total_spent += int(g.get("count", 0) or 0)
    return aiohttp.web.json_response({
        "ok": True,
        "total_users": len(users),
        "total_credits": total_credits,
        "total_spent": total_spent,
        "total_coupons": len(coupons),
    })


async def api_admin_notice_create(request):
    """Create a notice {title, message}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    title = str(body.get("title", "")).strip()
    message = str(body.get("message", "")).strip()
    if not title or not message:
        return aiohttp.web.json_response({"ok": False, "error": "Title and message required"})
    notices = load_notices()
    notices.append({
        "id": secrets.token_hex(8),
        "title": title, "message": message,
        "created_at": time.time(), "created_by": "admin",
    })
    save_notices(notices)
    add_audit_entry("notice_create", title, "admin", "Notice created")
    return aiohttp.web.json_response({"ok": True})


async def api_admin_notices(request):
    """List all notices (newest first)."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    notices = load_notices()
    notices = sorted(notices, key=lambda n: n.get("created_at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "notices": notices})


async def api_admin_notice_dismiss(request):
    """Delete a notice by id."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    nid = str(body.get("id", ""))
    notices = load_notices()
    new_list = [n for n in notices if str(n.get("id", "")) != nid]
    save_notices(new_list)
    add_audit_entry("notice_dismiss", nid, "admin", "Notice deleted")
    return aiohttp.web.json_response({"ok": True})


async def api_admin_coupon_create(request):
    """Create a one-shot coupon {credits}. Returns {ok, code, credits}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    credits = int(body.get("credits", 0))
    if credits < 1:
        return aiohttp.web.json_response({"ok": False, "error": "Credits must be >= 1"})
    code = secrets.token_hex(4).upper()
    coupons = load_coupons()
    coupons[code] = {
        "credits": credits, "max_devices": 1, "devices": {},
        "active": True, "created_at": time.time(), "created_by": "admin",
    }
    save_coupons(coupons)
    add_audit_entry("coupon_create", code, "admin", f"{credits} credits")
    return aiohttp.web.json_response({"ok": True, "code": code, "credits": credits})


async def api_admin_coupons(request):
    """List all coupons with their redemption state."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    coupons = load_coupons()
    out = []
    for code, c in coupons.items():
        devices = c.get("devices", {}) or {}
        used_by = next(iter(devices.keys()), "") if devices else ""
        out.append({
            "code": code, "credits": c.get("credits", 0),
            "used_by": used_by, "active": c.get("active", True),
            "created_at": c.get("created_at", 0),
        })
    out.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "coupons": out})


async def api_admin_credits_add(request):
    """Add credits to a user {username, amount}. Returns {ok, new_balance}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    amount = int(body.get("amount", 0))
    if not username or amount == 0:
        return aiohttp.web.json_response({"ok": False, "error": "username and amount required"})
    users = load_users()
    u = users.get(username)
    if not u:
        return aiohttp.web.json_response({"ok": False, "error": "User not found"})
    u["credits"] = int(u.get("credits", 0)) + amount
    save_users(users)
    add_audit_entry("credits_add", username, "admin", f"+{amount} -> {u['credits']}")
    return aiohttp.web.json_response({"ok": True, "new_balance": u["credits"]})


async def api_admin_users(request):
    """List all users with their credit balance and guild count."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    users = load_users()
    out = []
    for username, u in users.items():
        out.append({
            "username": username,
            "credits": u.get("credits", 0),
            "guilds": u.get("guilds", []) or [],
            "is_admin": u.get("is_admin", False),
            "created": u.get("created", 0),
        })
    out.sort(key=lambda x: x.get("created", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "users": out})


async def api_admin_history(request):
    """Aggregate launch history across all users."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    users = load_users()
    out = []
    for username, u in users.items():
        for g in u.get("guilds", []) or []:
            out.append({
                "username": username,
                "guild_id": g.get("guild_id", g.get("clan_id", "")),
                "guild_name": g.get("guild_id", g.get("clan_id", "")),
                "region": g.get("region", "BD"),
                "count": g.get("count", 0),
                "at": g.get("at", 0),
            })
    out.sort(key=lambda x: x.get("at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "history": out[:200]})


async def api_admin_ban(request):
    """Ban a user {username, mode, reason}. mode in {account,browser,ip,device}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    mode = str(body.get("mode", "account")).lower()
    reason = str(body.get("reason", ""))
    if not username:
        return aiohttp.web.json_response({"ok": False, "error": "Username required"})
    if mode not in ("account", "browser", "ip", "device"):
        mode = "account"
    bans = load_bans()
    bans[username] = {
        "mode": mode, "reason": reason, "active": True,
        "banned_at": time.time(), "banned_by": "admin",
    }
    save_bans(bans)
    # Also flip the user's is_admin/admin flag off if they were admin? No - just record the ban.
    add_audit_entry("ban", username, "admin", f"mode={mode} reason={reason}")
    _log(f"[BAN] {username} banned ({mode})", "warning")
    return aiohttp.web.json_response({"ok": True})


async def api_admin_unban(request):
    """Unban a user {username}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    username = str(body.get("username", "")).strip().lower()
    bans = load_bans()
    if username in bans:
        bans[username]["active"] = False
        save_bans(bans)
        add_audit_entry("unban", username, "admin", "User unbanned")
        _log(f"[UNBAN] {username} unbanned", "info")
        return aiohttp.web.json_response({"ok": True})
    return aiohttp.web.json_response({"ok": False, "error": "User not banned"})


async def api_admin_bans(request):
    """List all active bans."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    bans = load_bans()
    out = []
    for username, b in bans.items():
        if not b.get("active", True):
            continue
        out.append({
            "username": username,
            "mode": b.get("mode", "account"),
            "reason": b.get("reason", ""),
            "banned_at": b.get("banned_at", 0),
            "banned_by": b.get("banned_by", "admin"),
        })
    out.sort(key=lambda x: x.get("banned_at", 0), reverse=True)
    return aiohttp.web.json_response({"ok": True, "bans": out})


# ==================== LICENSE KEYS API ====================

async def api_keys_list(request):
    """GET /api/admin/keys -> {ok, keys:[...], stats:{total,active,expired,revoked,devices}}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    keys = load_keys()
    now = int(time.time())
    out, act, exp, rev, devs = [], 0, 0, 0, 0
    for name, k in keys.items():
        if not isinstance(k, dict):
            continue
        pub = _key_public(k, name)
        out.append(pub)
        st = pub["status"]
        if st == "ACTIVE":
            act += 1
        elif st == "EXPIRED":
            exp += 1
        else:
            rev += 1
        devs += pub["devices_used"]
    out.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return aiohttp.web.json_response({
        "ok": True, "keys": out,
        "stats": {"total": len(out), "active": act, "expired": exp, "revoked": rev, "devices": devs},
    })


async def api_keys_create(request):
    """POST /api/admin/keys/create {key?, duration_days, max_devices, note}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    custom = _norm_key(body.get("key", ""))
    name = custom or _gen_key()
    dur = int(body.get("duration_days", 0))
    maxd = int(body.get("max_devices", 1))
    note = str(body.get("note", "")).strip()
    if dur < 0:
        return aiohttp.web.json_response({"ok": False, "error": "duration_days must be >= 0"})
    if maxd < 1:
        return aiohttp.web.json_response({"ok": False, "error": "max_devices must be >= 1"})
    keys = load_keys()
    if name in keys:
        return aiohttp.web.json_response({"ok": False, "error": f"Key '{name}' already exists"})
    now = int(time.time())
    keys[name] = {
        "duration_days": dur, "max_devices": maxd, "created_at": now,
        "expires_at": (now + dur * 86400) if dur > 0 else None,
        "active": True, "note": note, "devices": {},
    }
    save_keys(keys)
    add_audit_entry("key_create", name, "admin", f"dur={dur}d max={maxd} note={note}")
    _log(f"[KEY] Created {name} ({dur}d / {maxd} dev)", "success")
    return aiohttp.web.json_response({"ok": True, "key": name, "expires_at": keys[name]["expires_at"]})


async def api_keys_toggle(request):
    """POST /api/admin/keys/toggle {key} -> flip active/revoked."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    name = _norm_key(body.get("key", ""))
    keys = load_keys()
    k = keys.get(name)
    if not k:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    k["active"] = not k.get("active", True)
    save_keys(keys)
    add_audit_entry("key_toggle", name, "admin", f"active={k['active']}")
    return aiohttp.web.json_response({"ok": True, "active": k["active"], "status": _key_status(k)})


async def api_keys_expiry(request):
    """POST /api/admin/keys/expiry {key, mode: days|date|lifetime, days?, date?}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    name = _norm_key(body.get("key", ""))
    mode = str(body.get("mode", "days")).lower()
    keys = load_keys()
    k = keys.get(name)
    if not k:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    now = int(time.time())
    if mode == "lifetime":
        k["expires_at"] = None
        k["duration_days"] = 0
    elif mode == "date":
        ymd = str(body.get("date", "")).strip()
        try:
            y, m, d = map(int, ymd.split("-"))
            k["expires_at"] = int(time.mktime(time.struct_time((y, m, d, 23, 59, 59, 0, 0, 0))))
        except Exception:
            return aiohttp.web.json_response({"ok": False, "error": "Invalid date (use YYYY-MM-DD)"})
    else:  # days
        days = int(body.get("days", 0))
        if days < 1:
            return aiohttp.web.json_response({"ok": False, "error": "days must be >= 1"})
        base = max(int(k.get("expires_at") or 0), now)
        k["expires_at"] = base + days * 86400
        k["duration_days"] = days
    save_keys(keys)
    add_audit_entry("key_expiry", name, "admin", f"mode={mode} expires_at={k['expires_at']}")
    return aiohttp.web.json_response({"ok": True, "expires_at": k["expires_at"], "status": _key_status(k)})


async def api_keys_max_devices(request):
    """POST /api/admin/keys/max_devices {key, max_devices}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    name = _norm_key(body.get("key", ""))
    maxd = int(body.get("max_devices", 1))
    if maxd < 1:
        return aiohttp.web.json_response({"ok": False, "error": "max_devices must be >= 1"})
    keys = load_keys()
    k = keys.get(name)
    if not k:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    k["max_devices"] = maxd
    save_keys(keys)
    add_audit_entry("key_max", name, "admin", f"max_devices={maxd}")
    return aiohttp.web.json_response({"ok": True, "max_devices": maxd})


async def api_keys_reset_devices(request):
    """POST /api/admin/keys/reset_devices {key} -> clear device slots."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    name = _norm_key(body.get("key", ""))
    keys = load_keys()
    k = keys.get(name)
    if not k:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    cleared = _device_count(k)
    k["devices"] = {}
    save_keys(keys)
    add_audit_entry("key_reset_devices", name, "admin", f"cleared {cleared} devices")
    _log(f"[KEY] Reset {name} devices ({cleared} cleared)", "warning")
    return aiohttp.web.json_response({"ok": True, "cleared": cleared})


async def api_keys_delete(request):
    """POST /api/admin/keys/delete {key} -> permanent delete."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    name = _norm_key(body.get("key", ""))
    keys = load_keys()
    if name not in keys:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    keys.pop(name, None)
    save_keys(keys)
    add_audit_entry("key_delete", name, "admin", "Key permanently deleted")
    _log(f"[KEY] Deleted {name}", "warning")
    return aiohttp.web.json_response({"ok": True})


async def api_keys_devices(request):
    """GET /api/admin/keys/devices?key=NAME -> {ok, devices:[...]}."""
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    name = _norm_key(request.query.get("key", ""))
    keys = load_keys()
    k = keys.get(name)
    if not k:
        return aiohttp.web.json_response({"ok": False, "error": "Key not found"})
    dev = k.get("devices") or {}
    out = []
    for dev_id, info in dev.items():
        out.append({
            "device_id": dev_id,
            "username": (info or {}).get("username", ""),
            "first_seen": (info or {}).get("first_seen", 0),
            "last_seen": (info or {}).get("last_seen", 0),
        })
    return aiohttp.web.json_response({"ok": True, "devices": out, "count": len(out)})


# ==================== FORCE UPDATE API ====================

async def api_force_update(request):
    """GET/POST /api/admin/force_update.
    GET  -> {ok, url, required}
    POST {url, required} -> save. POST {action:'remove'} -> clear.
    """
    if not _check_master_auth(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    settings = load_settings()
    fu = settings.get("force_update") or {"url": "", "required": False}
    if request.method == "POST":
        body = await request.json()
        if str(body.get("action", "")).lower() == "remove":
            settings["force_update"] = {"url": "", "required": False}
            save_settings(settings)
            add_audit_entry("force_update", "remove", "admin", "Force update cleared")
            _log("[FORCE UPDATE] Removed", "info")
            return aiohttp.web.json_response({"ok": True, "url": "", "required": False})
        url = str(body.get("url", "")).strip()
        required = bool(body.get("required", False))
        settings["force_update"] = {"url": url, "required": required}
        save_settings(settings)
        add_audit_entry("force_update", "set", "admin", f"url={url} required={required}")
        _log(f"[FORCE UPDATE] url={url} required={required}", "warning")
        fu = settings["force_update"]
    return aiohttp.web.json_response({"ok": True, "url": fu.get("url", ""), "required": fu.get("required", False)})


async def api_maintenance(request):
    """Toggle maintenance mode."""
    if not _is_admin(request):
        s = _current_user(request)
        if not s or not s.get("is_admin"):
            return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    if request.method == "POST":
        body = await request.json()
        settings = load_settings()
        if "mode" in body:
            settings["maintenance_mode"] = bool(body["mode"])
        if "message" in body:
            settings["maintenance_message"] = str(body["message"])
        save_settings(settings)
        _log(f"[MAINTENANCE] Mode: {settings['maintenance_mode']}", "warning")
    settings = load_settings()
    return aiohttp.web.json_response({"ok": True, "maintenance": settings["maintenance_mode"], "message": settings["maintenance_message"]})


# ==================== BIO API (MASTER-PANEL ONLY) ====================

async def api_master_get_bio(request):
    """Get current bio text. Master-panel only."""
    if not _is_admin(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    settings = load_settings()
    bio = settings.get("bio_text", DEFAULT_BIO)
    return aiohttp.web.json_response({"ok": True, "bio": bio, "default": DEFAULT_BIO})

async def api_master_set_bio(request):
    """Set bio text and apply to ALL accounts. Master-panel only."""
    if not _is_admin(request):
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"})
    body = await request.json()
    bio_text = str(body.get("bio_text", "")).strip() or DEFAULT_BIO
    # Save bio text in settings
    settings = load_settings()
    settings["bio_text"] = bio_text
    save_settings(settings)
    # Apply to all accounts immediately
    success = 0
    failed = 0
    for jwt in _bot_tokens:
        try:
            region = "BD"
            try:
                parts = jwt.split(".")
                if len(parts) >= 2:
                    p = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(p))
                    region = str(claims.get("lock_region") or claims.get("noti_region") or "BD").upper()
            except Exception:
                pass
            surl = _normalize_server_url(_default_client_url(region), region)
            ok = await _set_bio_on_account(jwt, surl, region, bio_text)
            if ok:
                success += 1
            else:
                failed += 1
        except Exception:
            failed += 1
    _log(f"[BIO] Master set bio: {success} ok, {failed} failed — text: {bio_text[:40]}", "info")
    return aiohttp.web.json_response({
        "ok": True,
        "bio": bio_text,
        "success": success,
        "failed": failed,
        "total": len(_bot_tokens),
    })


# ==================== APP FACTORY ====================

def create_app() -> aiohttp.web.Application:
    app = aiohttp.web.Application()

    # Pages
    app.router.add_get("/", serve_index)
    app.router.add_get("/login", serve_login)
    app.router.add_get("/dashboard", serve_dashboard)
    app.router.add_get("/admin-panel", serve_admin)
    app.router.add_get("/admin-panel/", serve_admin)
    app.router.add_get("/master-panel", serve_master_panel)
    app.router.add_get("/master-panel/", serve_master_panel)

    # Assets
    if os.path.exists(ASSETS_DIR):
        app.router.add_static("/assets/", ASSETS_DIR, name="assets")

    # Auth
    app.router.add_get("/api/auth/me", api_auth_me)
    app.router.add_post("/api/auth/login", api_auth_login)
    app.router.add_post("/api/auth/register", api_auth_register)
    app.router.add_post("/api/auth/logout", api_auth_logout)

    # Bot control
    app.router.add_post("/api/user/start_guild", api_start_guild)
    app.router.add_post("/api/stop_all", api_stop_all)
    app.router.add_post("/api/stop_guild", api_stop_guild)
    app.router.add_post("/api/restart_guild", api_restart_guild)
    app.router.add_get("/api/guilds", api_guilds)
    app.router.add_post("/api/restart_bot", api_restart_bot)

    # Stats
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/teams", api_teams)
    app.router.add_get("/api/progress", api_progress)
    app.router.add_get("/api/ping", api_ping)

    # Account control
    app.router.add_post("/api/account/restart", api_account_restart)
    app.router.add_post("/api/account/pause", api_account_pause)
    app.router.add_post("/api/account/refresh", api_account_restart)
    app.router.add_post("/api/account/pause_all", api_account_pause)

    # Team
    app.router.add_post("/api/team/delete", api_team_delete)
    app.router.add_post("/api/team/action", api_account_restart)

    # User
    app.router.add_post("/api/user/redeem", api_redeem)
    app.router.add_get("/api/user/history", api_history)
    app.router.add_get("/api/user/squad_info", api_squad_info)
    app.router.add_post("/api/user/change_password", api_change_password)
    app.router.add_get("/api/user/messages", api_messages_get)

    # Other
    app.router.add_get("/api/notices", api_notices)
    app.router.add_get("/api/clan/info", api_clan_info)
    app.router.add_post("/api/clan/reset_baseline", api_clan_info)
    app.router.add_post("/api/logs/clear", api_logs_clear)

    # Admin API (for master-panel)
    app.router.add_post("/api/admin/login", api_admin_login)
    app.router.add_get("/api/admin/stats", api_admin_stats)
    app.router.add_post("/api/admin/notice/create", api_admin_notice_create)
    app.router.add_get("/api/admin/notices", api_admin_notices)
    app.router.add_post("/api/admin/notice/dismiss", api_admin_notice_dismiss)
    app.router.add_post("/api/admin/coupon/create", api_admin_coupon_create)
    app.router.add_post("/api/admin/credits/add", api_admin_credits_add)
    app.router.add_get("/api/admin/coupons", api_admin_coupons)
    app.router.add_get("/api/admin/users", api_admin_users)
    app.router.add_get("/api/admin/history", api_admin_history)
    # Ban system
    app.router.add_post("/api/admin/ban", api_admin_ban)
    app.router.add_post("/api/admin/unban", api_admin_unban)
    app.router.add_get("/api/admin/bans", api_admin_bans)

    # License keys (master-panel)
    app.router.add_get("/api/admin/keys", api_keys_list)
    app.router.add_post("/api/admin/keys/create", api_keys_create)
    app.router.add_post("/api/admin/keys/toggle", api_keys_toggle)
    app.router.add_post("/api/admin/keys/expiry", api_keys_expiry)
    app.router.add_post("/api/admin/keys/max_devices", api_keys_max_devices)
    app.router.add_post("/api/admin/keys/reset_devices", api_keys_reset_devices)
    app.router.add_post("/api/admin/keys/delete", api_keys_delete)
    app.router.add_get("/api/admin/keys/devices", api_keys_devices)

    # Force update (master-panel)
    app.router.add_get("/api/admin/force_update", api_force_update)
    app.router.add_post("/api/admin/force_update", api_force_update)

    # NEW FEATURE ENDPOINTS
    # Settings (branding, buy link, login credits, maintenance)
    app.router.add_get("/api/admin/settings", api_app_settings)
    app.router.add_post("/api/admin/settings", api_app_settings)
    app.router.add_get("/api/settings", api_app_settings)  # public read for frontend
    app.router.add_post("/api/admin/maintenance", api_maintenance)
    app.router.add_get("/api/admin/maintenance", api_maintenance)
    # Custom coupons
    app.router.add_post("/api/admin/coupon/custom", api_custom_coupon_create)
    app.router.add_get("/api/admin/coupon/history", api_coupon_history)
    # Blacklist
    app.router.add_post("/api/admin/bl/add", api_bl_add)
    app.router.add_get("/api/admin/bl/list", api_bl_list)
    app.router.add_post("/api/admin/bl/remove", api_bl_remove)
    app.router.add_post("/api/admin/bl/edit", api_bl_edit)
    # Messaging
    app.router.add_post("/api/admin/message/send", api_message_send)
    app.router.add_post("/api/admin/message/broadcast", api_message_broadcast)
    # Guild delete controls
    app.router.add_post("/api/admin/guild/soft_delete", api_guild_soft_delete)
    app.router.add_post("/api/admin/guild/hard_delete", api_guild_hard_delete)
    app.router.add_get("/api/admin/recycle_bin", api_recycle_bin)
    app.router.add_post("/api/admin/recycle_bin", api_recycle_bin)
    # Audit log
    app.router.add_get("/api/admin/audit_log", api_audit_log)
    # Bio (master-panel only)
    app.router.add_get("/api/master/bio", api_master_get_bio)
    app.router.add_post("/api/master/bio", api_master_set_bio)

    return app


# ==================== MAIN ====================

async def main():
    print()
    print("=" * 55)
    print("       E L I T E   H E X   P R O   G L O R Y")
    print("         Web Dashboard + Auto-Login + All Features")
    print("=" * 55)
    print()

    # Firebase auto-login (function not defined in this build — skipped)
    # _fb_auto_login()

    # Load users
    load_users()
    settings = load_settings()
    _log(f"[INIT] Site name: {settings.get('site_name', 'ELITE HEX PRO GLORY')}", "info")
    _log(f"[INIT] Default user: admin / admin", "info")
    _log(f"[INIT] Login credits: {settings.get('login_credits', 20)}", "info")
    _log(f"[INIT] Buy link: {settings.get('buy_credit_link', 'N/A')}", "info")
    _log(f"[INIT] Maintenance: {'ON' if settings.get('maintenance_mode') else 'OFF'}", "info")

    app = create_app()
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()

    _log(f"[DASHBOARD] Online at http://localhost:{WEB_PORT}", "success")
    print()
    print(f"  Dashboard    : http://localhost:{WEB_PORT}")
    print(f"  Login        : admin / admin")
    print(f"  Master Panel : http://localhost:{WEB_PORT}/master-panel")
    print(f"  Admin Panel  : http://localhost:{WEB_PORT}/admin-panel")
    print()
    print("  Press Ctrl+C to stop")
    print()

    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n[STOP] Shutting down...")
        stop_bot_subprocess()
        print("[STOP] Stopped. Goodbye!")
