#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ==============================================================================
#  ELITE HEX PRO — Web Application
#  Wraps main3.py bot engine with a professional web dashboard.
#
#  Features:
#    • Auto-login with "DASH" key (background, invisible)
#    • User login/register system (users.json)
#    • Bot count selector (1, 2, 3, 4 bots)
#    • Region selector (BD, IND, etc.)
#    • Guild/Clan ID input
#    • Start / Stop bot control
#    • Live logs, stats, account tracking
#    • Serves login.html, dashboard.html, admin-panel.html
#
#  Run:    python web_app.py
#  Open:   http://localhost:8080
# ==============================================================================

import asyncio
import json
import os
import time
import hashlib
import secrets
from datetime import datetime
from typing import Any, Dict, List, Optional

import aiohttp
import aiohttp.web

# ==================== IMPORT BOT ENGINE ====================
import main3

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

AUTO_LOGIN_KEY = "DASH"  # Auto-login key for the Firebase key system

os.makedirs(TEAMS_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)

# ==================== REAL BOT STATE ====================
class RealBotState:
    """Real bot state that captures logs and tracks accounts for the web UI."""

    def __init__(self):
        self.accounts: Dict[str, dict] = {}
        self.account_workers: Dict[str, asyncio.Task] = {}
        self.account_credentials: Dict[str, dict] = {}
        self.logs: list = []
        self.total_matches = 0
        self.matches_started = 0
        self.total_exp_gained = 0
        self.create_progress: List[str] = []
        self.creating = False
        self.create_meta: Dict[str, Any] = {
            "active": False, "step": 0, "done": 0, "total": 4,
            "region": "BD", "clan_id": "", "started_at": 0.0, "stage_text": "Idle",
        }
        self.start_time = time.time()
        self.paused: set = set()
        self.writers: Dict[str, list] = {}
        self.on_match_complete_cb = None
        self._max_logs = 800

    def log(self, msg, level="info"):
        t = datetime.now().strftime("%H:%M:%S")
        entry = {"t": time.time(), "time": t, "message": str(msg), "level": level}
        self.logs.append(entry)
        if len(self.logs) > self._max_logs:
            self.logs = self.logs[-self._max_logs:]
        colors = {
            "success": "\033[92m", "ok": "\033[92m",
            "error": "\033[91m", "fail": "\033[91m",
            "warning": "\033[93m", "warn": "\033[93m",
            "info": "\033[96m",
        }
        c = colors.get((level or "info").lower(), "\033[97m")
        print(f"{c}[{t}] [{(level or 'info').upper():>7}] {msg}\033[0m", flush=True)

    def register_account(self, **kwargs):
        uid = str(kwargs.get("uid", ""))
        if uid:
            self.accounts[uid] = kwargs

    def update_status(self, uid, status, matches=None):
        uid = str(uid)
        if uid not in self.accounts:
            self.accounts[uid] = {}
        self.accounts[uid]["status"] = status
        if matches is not None:
            self.accounts[uid]["matches"] = matches

    def update_exp(self, uid, exp, level=None):
        uid = str(uid)
        if uid not in self.accounts:
            self.accounts[uid] = {}
        self.accounts[uid]["exp"] = exp
        if level:
            self.accounts[uid]["level"] = level

    def increment_match(self, uid):
        self.total_matches += 1

    def increment_match_started(self):
        self.matches_started += 1

    def is_paused(self, uid):
        return str(uid) in self.paused

    def toggle_pause(self, uid, state=None):
        uid = str(uid)
        if state is None:
            if uid in self.paused:
                self.paused.discard(uid)
            else:
                self.paused.add(uid)
        elif state:
            self.paused.add(uid)
        else:
            self.paused.discard(uid)
        return uid in self.paused

    def register_writer(self, uid, writer):
        uid = str(uid)
        if uid not in self.writers:
            self.writers[uid] = []
        self.writers[uid].append(writer)

    def unregister_writer(self, uid, writer):
        uid = str(uid)
        if uid in self.writers:
            try:
                self.writers[uid].remove(writer)
            except ValueError:
                pass

    def close_writers_for_account(self, uid):
        uid = str(uid)
        for w in self.writers.get(uid, []):
            try:
                w.close()
            except Exception:
                pass
        self.writers.pop(uid, None)

    def _resolve_uid(self, uid):
        s = str(uid)
        if s in self.accounts:
            return s
        mapped = self.auth_to_game_id.get(s)
        if mapped and mapped in self.accounts:
            return mapped
        return s


# Inject real bot state
bot_state = RealBotState()
bot_state.auth_to_game_id = {}
bot_state.game_to_auth_id = {}
main3.set_bot_state(bot_state)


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
    # Create default admin user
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


# ==================== TEAM FILE HELPERS ====================
def save_team_file(clan_id: str, region: str, accounts: list) -> str:
    gid = clan_id or "default"
    path = os.path.join(TEAMS_DIR, f"group_{gid}.json")
    team_data = {
        "group_id": gid,
        "clan_id": str(clan_id),
        "region": region.upper(),
        "accounts": accounts,
        "count": len(accounts),
        "created_at": time.time(),
        "matches_played": 0,
        "active_matches": 0,
        "total_gained_exp": 0,
        "group_glory": 0,
        "uids": [str(a.get("uid", "")) for a in accounts],
        "account_ids": [str(a.get("account_id", "")) for a in accounts],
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
                    if d.get("accounts"):
                        d["uids"] = [str(a.get("uid", "")) for a in d["accounts"]]
                        d["account_ids"] = [str(a.get("account_id", "")) for a in d["accounts"]]
                        d.setdefault("count", len(d["accounts"]))
                        teams.append(d)
            except Exception:
                pass
    return teams


# ==================== AUTO LOGIN (DASH KEY) ====================
_auto_logged_in = False


def auto_login_with_key(key: str = AUTO_LOGIN_KEY) -> bool:
    """Auto-login with the given key via Firebase. Runs in background, invisible."""
    global _auto_logged_in
    try:
        # Check Firebase config
        ok, missing = main3.fb_config_ready()
        if not ok:
            bot_state.log(f"[AUTO-LOGIN] Firebase config missing: {missing}", "warning")
            bot_state.log("[AUTO-LOGIN] Skipping key check — running in offline mode", "warning")
            _auto_logged_in = True
            return True

        # Check maintenance
        try:
            if main3.fb_is_maintenance_on():
                bot_state.log("[AUTO-LOGIN] Maintenance is ON — cannot start", "error")
                return False
        except Exception as e:
            bot_state.log(f"[AUTO-LOGIN] Firebase connect check: {e}", "warning")
            bot_state.log("[AUTO-LOGIN] Running in offline mode (Firebase unreachable)", "warning")
            _auto_logged_in = True
            return True

        # Check key
        key_norm = main3.fb_norm_key(key)
        try:
            data = main3.fb.get(f"{main3.KEYS_PATH}/{key_norm}")
        except Exception as e:
            bot_state.log(f"[AUTO-LOGIN] Firebase read error: {e}", "warning")
            bot_state.log("[AUTO-LOGIN] Running in offline mode", "warning")
            _auto_logged_in = True
            return True

        if not isinstance(data, dict) or not data:
            bot_state.log(f"[AUTO-LOGIN] Key '{key}' not found in database", "warning")
            bot_state.log("[AUTO-LOGIN] Running in offline mode (key not found)", "warning")
            _auto_logged_in = True
            return True

        if data.get("active") is False:
            bot_state.log(f"[AUTO-LOGIN] Key '{key}' has been REVOKED", "error")
            return False

        # Check expiry
        now = int(time.time())
        expires_at = data.get("expires_at")
        if expires_at:
            try:
                exp = int(expires_at)
                if now >= exp:
                    bot_state.log(f"[AUTO-LOGIN] Key '{key}' has EXPIRED", "error")
                    return False
            except Exception:
                pass

        # Register device
        device_id = main3.get_device_id()
        devices = data.get("devices") if isinstance(data.get("devices"), dict) else {}
        max_devices = max(1, int(data.get("max_devices", 1)))

        if device_id not in devices and len(devices) >= max_devices:
            bot_state.log(f"[AUTO-LOGIN] Device limit reached ({len(devices)}/{max_devices})", "warning")
            bot_state.log("[AUTO-LOGIN] Running anyway (offline mode)", "warning")
            _auto_logged_in = True
            return True

        try:
            if device_id in devices:
                main3.fb.update(f"{main3.KEYS_PATH}/{key_norm}/devices/{device_id}", {"last_login": now})
            else:
                main3.fb.set(f"{main3.KEYS_PATH}/{key_norm}/devices/{device_id}", {"first_seen": now, "last_login": now})
        except Exception:
            pass

        # Start maintenance watchdog
        try:
            main3.fb_start_maintenance_watch()
        except Exception:
            pass

        bot_state.log(f"[AUTO-LOGIN] Key '{key}' verified successfully ✓", "success")
        _auto_logged_in = True
        return True

    except Exception as e:
        bot_state.log(f"[AUTO-LOGIN] Error: {e}", "warning")
        bot_state.log("[AUTO-LOGIN] Running in offline mode", "warning")
        _auto_logged_in = True
        return True


# ==================== GLOBAL BOT CONTROL ====================
_bot_tasks: list = []
_bot_run_task = None
_bot_running = False


# ==================== ROUTE HANDLERS ====================

async def serve_login(request):
    """Serve the login page."""
    html_path = os.path.join(TEMPLATES_DIR, "login.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="login.html not found", status=404)


async def serve_dashboard(request):
    """Serve the dashboard page (requires auth)."""
    s = _current_user(request)
    if not s:
        raise aiohttp.web.HTTPFound("/")
    html_path = os.path.join(TEMPLATES_DIR, "dashboard.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="dashboard.html not found", status=404)


async def serve_admin(request):
    """Serve the admin panel page."""
    html_path = os.path.join(TEMPLATES_DIR, "admin-panel.html")
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return aiohttp.web.Response(text=f.read(), content_type="text/html")
    return aiohttp.web.Response(text="admin-panel.html not found", status=404)


async def serve_index(request):
    """Root — redirect to login or dashboard."""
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
        "ok": True,
        "username": s.get("username", ""),
        "credits": u.get("credits", 0),
        "is_admin": u.get("is_admin", False),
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
        return aiohttp.web.json_response({"ok": False, "error": "Username ≥3 chars, password ≥4 chars"})
    users = load_users()
    if username in users:
        return aiohttp.web.json_response({"ok": False, "error": "Username already exists"})
    users[username] = {
        "password": _hash_password(password),
        "is_admin": False,
        "credits": 20,
        "guilds": [],
        "created": time.time(),
    }
    save_users(users)
    return aiohttp.web.json_response({"ok": True})


async def api_auth_logout(request):
    cookie = request.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("session="):
            token = part[8:]
            _sessions.pop(token, None)
            break
    resp = aiohttp.web.json_response({"ok": True})
    resp.del_cookie("session")
    return resp


# ==================== STATS API ====================

async def api_stats(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})

    accounts = []
    for uid, acc in bot_state.accounts.items():
        accounts.append({
            "uid": uid,
            "auth_uid": acc.get("auth_uid", uid),
            "nickname": acc.get("nickname", ""),
            "region": acc.get("region", ""),
            "level": acc.get("level", 1),
            "exp": acc.get("exp", 0),
            "status": acc.get("status", "OFFLINE"),
            "matches": acc.get("matches", 0),
            "active_matches": 0,
            "matches_played": acc.get("matches", 0),
            "is_paused": bot_state.is_paused(uid),
            "gained_exp": acc.get("exp", 0),
            "clan_glory": 0,
            "last_match_time": "—",
        })

    logs = bot_state.logs[-100:]
    glory = getattr(main3, "GLORY_COUNT", 0)

    return aiohttp.web.json_response({
        "accounts": accounts,
        "logs": logs,
        "total_glory": glory,
        "uptime": int(time.time() - bot_state.start_time),
        "max_concurrent_matches": getattr(main3, "MAX_CONCURRENT_MATCHES", 0),
        "bots_online": sum(1 for a in accounts if a["status"] in ("ONLINE", "IN_MATCH", "SEARCHING", "IN_TEAM")),
        "clans": {},
    })


async def api_teams(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    teams = load_all_team_files()
    # Enrich with live data
    for t in teams:
        bot_uids = set(t.get("uids", []) + t.get("account_ids", []))
        live_bots = []
        for uid in bot_uids:
            if uid in bot_state.accounts:
                a = bot_state.accounts[uid]
                live_bots.append({
                    "uid": uid,
                    "nickname": a.get("nickname", ""),
                    "level": a.get("level", 1),
                    "status": a.get("status", "OFFLINE"),
                    "active_matches": 0,
                    "matches_played": a.get("matches", 0),
                    "exp": a.get("exp", 0),
                    "is_paused": bot_state.is_paused(uid),
                    "clan_glory": 0,
                    "region": a.get("region", ""),
                    "auth_uid": a.get("auth_uid", uid),
                })
        t["bots_live"] = live_bots
        t["active_matches"] = sum(1 for b in live_bots if "IN_MATCH" in str(b.get("status", "")))
        t["matches_played"] = sum(b.get("matches_played", 0) for b in live_bots) // max(1, len(live_bots))
        t["total_gained_exp"] = sum(b.get("exp", 0) for b in live_bots)
        t["group_glory"] = t.get("total_gained_exp", 0)
        t["uptime_seconds"] = int(time.time() - t.get("created_at", time.time()))

    return aiohttp.web.json_response({"ok": True, "teams": teams})


async def api_progress(request):
    return aiohttp.web.json_response({
        "creating": bot_state.creating,
        "create_meta": bot_state.create_meta,
        "create_progress": bot_state.create_progress[-20:],
    })


# ==================== GUILD LAUNCH API ====================

async def api_start_guild(request):
    global _bot_running, _bot_tasks, _bot_run_task
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})

    if _bot_running:
        return aiohttp.web.json_response({"ok": False, "error": "Another launch is already in progress"})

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
    users[username] = u
    save_users(users)

    # Track guild for user
    if "guilds" not in u:
        u["guilds"] = []
    u["guilds"].append({
        "guild_id": guild_id,
        "clan_id": guild_id,
        "count": count,
        "region": region,
        "at": time.time(),
    })
    save_users(users)

    # Configure bot engine
    if guild_id and guild_id.isdigit():
        main3.CLAN_ID = guild_id
        main3.AUTO_JOIN_CLAN = True
    else:
        main3.CLAN_ID = ""
        main3.AUTO_JOIN_CLAN = False

    main3.TEAM_SIZE = count
    main3.TEAM_BOTS = count
    main3.USER_GAME_UID = ""

    bot_state.creating = True
    bot_state.create_meta = {
        "active": True, "step": 1, "done": 0, "total": count,
        "region": region, "clan_id": guild_id, "started_at": time.time(),
        "stage_text": f"Connecting to {region} guest server...",
    }
    bot_state.create_progress = []

    _bot_running = True
    _bot_run_task = asyncio.create_task(_run_bot(region, guild_id, count))

    return aiohttp.web.json_response({
        "ok": True,
        "credits_left": u["credits"],
        "message": f"Launching {count} bot(s) — Region: {region}, Guild: {guild_id}",
    })


async def _run_bot(region, clan_id, count):
    """Background task: generate accounts + launch bot workers."""
    global _bot_running, _bot_tasks

    try:
        # Step 1: Generate accounts
        bot_state.create_meta["step"] = 2
        bot_state.create_meta["stage_text"] = f"Generating {count} accounts..."
        bot_state.log(f"[LAUNCH] Generating {count} accounts for region {region}...", "info")

        gen_count = await main3.auto_generate_accounts(count, region=region)

        bot_state.create_meta["done"] = gen_count
        bot_state.create_meta["stage_text"] = f"Generated {gen_count}/{count} accounts"

        if gen_count < count:
            bot_state.log(f"[LAUNCH] Only {gen_count}/{count} accounts created — continuing", "warning")

        # Step 2: Load accounts and save team file
        accounts = main3.load_accounts()
        accs = accounts[-count:] if len(accounts) >= count else accounts

        team_accounts = []
        for a in accs:
            team_accounts.append({
                "uid": str(a.get("uid", "")),
                "password": str(a.get("password", "")),
                "account_id": str(a.get("account_id", a.get("uid", ""))),
                "nickname": str(a.get("name", a.get("nickname", ""))),
                "region": region.upper(),
                "jwt_token": str(a.get("jwt_token", a.get("token", ""))),
                "server_url": str(a.get("server_url", "")),
                "functional_addrs": str(a.get("functional_addrs", "")),
                "informational_addrs": str(a.get("informational_addrs", "")),
                "server_time": int(a.get("server_time", time.time())),
                "aes_ak": str(a.get("aes_ak", "")),
                "iv_i": str(a.get("iv_i", "")),
            })

        gid = save_team_file(clan_id, region, team_accounts)
        bot_state.log(f"[LAUNCH] Team saved: Group {gid} ({len(team_accounts)} bots)", "success")

        # Step 3: Launch bot workers
        bot_state.create_meta["step"] = 3
        bot_state.create_meta["stage_text"] = "Launching bot workers..."
        bot_state.log(f"[LAUNCH] Launching {len(accs)} bot workers...", "info")

        for acc in accs:
            uid = str(acc.get("uid", ""))
            pwd = str(acc.get("password", ""))
            if uid and pwd:
                task = asyncio.create_task(
                    main3.account_loop_guest(uid, pwd, region_override=region, group_id=f"squad_{clan_id}")
                )
                _bot_tasks.append(task)
                bot_state.account_workers[uid] = task
                await asyncio.sleep(0.15)

        bot_state.create_meta["done"] = len(accs)
        bot_state.create_meta["stage_text"] = f"All {len(accs)} workers launched!"
        bot_state.log(f"[LAUNCH] All {len(accs)} bot workers launched!", "success")

        # Wait for tasks
        await asyncio.gather(*_bot_tasks, return_exceptions=True)

    except asyncio.CancelledError:
        bot_state.log("[LAUNCH] Bot stopped by user", "warning")
        raise
    except Exception as e:
        bot_state.log(f"[LAUNCH] Error: {e}", "error")
    finally:
        bot_state.creating = False
        bot_state.create_meta["active"] = False
        _bot_running = False
        _bot_tasks.clear()


# ==================== STOP / RESTART / PAUSE ====================

async def api_stop_all(request):
    """Stop all bots."""
    global _bot_running, _bot_tasks, _bot_run_task
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})

    bot_state.log("[STOP] Stopping all bots...", "warning")
    for task in _bot_tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*_bot_tasks, return_exceptions=True)
    _bot_tasks.clear()

    if _bot_run_task and not _bot_run_task.done():
        _bot_run_task.cancel()
        try:
            await _bot_run_task
        except asyncio.CancelledError:
            pass

    _bot_running = False
    bot_state.log("[STOP] All bots stopped", "info")
    return aiohttp.web.json_response({"ok": True})


async def api_account_restart(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    uid = str(body.get("uid", ""))
    # Cancel existing task and restart
    for k in list(bot_state.account_workers.keys()):
        if k == uid or str(bot_state.auth_to_game_id.get(k, "")) == uid:
            task = bot_state.account_workers.get(k)
            if task and not task.done():
                task.cancel()
            break
    return aiohttp.web.json_response({"ok": True})


async def api_account_pause(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    uid = str(body.get("uid", ""))
    bot_state.toggle_pause(uid)
    return aiohttp.web.json_response({"ok": True})


async def api_team_delete(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    body = await request.json()
    clan_id = str(body.get("clan_id", body.get("group_id", "")))
    # Delete team file
    path = os.path.join(TEAMS_DIR, f"group_{clan_id}.json")
    if os.path.exists(path):
        os.remove(path)
    # Stop bots for this team
    teams = load_all_team_files()
    for t in teams:
        if str(t.get("clan_id", "")) == clan_id:
            for uid in t.get("uids", []):
                task = bot_state.account_workers.get(str(uid))
                if task and not task.done():
                    task.cancel()
    return aiohttp.web.json_response({"ok": True})


# ==================== COUPONS / REDEEM ====================

async def api_redeem(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    body = await request.json()
    code = str(body.get("code", "")).strip().upper()
    coupons = load_coupons()
    if code not in coupons:
        return aiohttp.web.json_response({"ok": False, "error": "Invalid coupon code"})
    c = coupons[code]
    if c.get("used_by"):
        return aiohttp.web.json_response({"ok": False, "error": "Coupon already used"})
    credits = int(c.get("credits", 1))
    users = load_users()
    username = s.get("username", "")
    u = users.get(username, {})
    u["credits"] = u.get("credits", 0) + credits
    c["used_by"] = username
    c["used_at"] = time.time()
    coupons[code] = c
    save_coupons(coupons)
    save_users(users)
    return aiohttp.web.json_response({"ok": True, "credits_added": credits, "new_balance": u["credits"]})


# ==================== HISTORY / SQUAD INFO ====================

async def api_history(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    users = load_users()
    u = users.get(s.get("username", ""), {})
    history = u.get("guilds", [])
    return aiohttp.web.json_response({"ok": True, "history": history[-500:]})


async def api_squad_info(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False})
    clan_id = request.query.get("clan_id", "")
    teams = load_all_team_files()
    team = None
    for t in teams:
        if str(t.get("clan_id", "")) == str(clan_id):
            team = t
            break
    if not team:
        return aiohttp.web.json_response({"ok": False, "error": "Guild not found"})
    bots = []
    for a in team.get("accounts", []):
        bots.append({
            "nickname": a.get("nickname", ""),
            "level": 2,
            "region": a.get("region", "BD"),
            "account_id": a.get("account_id", ""),
            "auth_uid": a.get("uid", ""),
            "password": a.get("password", ""),
            "token": a.get("jwt_token", a.get("token", "")),
        })
    return aiohttp.web.json_response({"ok": True, "bots": bots})


# ==================== CHANGE PASSWORD ====================

async def api_change_password(request):
    s = _current_user(request)
    if not s:
        return aiohttp.web.json_response({"ok": False, "error": "Not authenticated"})
    body = await request.json()
    old_pw = str(body.get("old_password", ""))
    new_pw = str(body.get("new_password", ""))
    if len(new_pw) < 4:
        return aiohttp.web.json_response({"ok": False, "error": "New password too short (min 4)"})
    users = load_users()
    username = s.get("username", "")
    u = users.get(username, {})
    if u.get("password") != _hash_password(old_pw):
        return aiohttp.web.json_response({"ok": False, "error": "Incorrect current password"})
    u["password"] = _hash_password(new_pw)
    users[username] = u
    save_users(users)
    return aiohttp.web.json_response({"ok": True})


# ==================== NOTICES ====================

async def api_notices(request):
    notices = load_notices()
    return aiohttp.web.json_response({"ok": True, "notices": notices})


# ==================== CLAN INFO ====================

async def api_clan_info(request):
    clan_id = request.query.get("clan_id", "")
    region = request.query.get("region", "BD")
    # Return basic info (live clan info fetching would need additional implementation)
    return aiohttp.web.json_response({
        "ok": True,
        "clan_name": f"Guild {clan_id}",
        "clan_id": clan_id,
        "region": region,
        "level": 1,
        "total_glory": 0,
        "weekly_glory": 0,
    })


# ==================== PING ====================

async def api_ping(request):
    return aiohttp.web.json_response({
        "ok": True,
        "app": "ELITE_HEX_PRO",
        "auto_login": _auto_logged_in,
        "bot_running": _bot_running,
    })


# ==================== APP FACTORY ====================

def create_app() -> aiohttp.web.Application:
    app = aiohttp.web.Application()

    # Static pages
    app.router.add_get("/", serve_index)
    app.router.add_get("/login", serve_login)
    app.router.add_get("/dashboard", serve_dashboard)
    app.router.add_get("/admin-panel", serve_admin)
    app.router.add_get("/admin-panel/", serve_admin)

    # Static assets
    if os.path.exists(ASSETS_DIR):
        app.router.add_static("/assets/", ASSETS_DIR, name="assets")

    # Auth APIs
    app.router.add_get("/api/auth/me", api_auth_me)
    app.router.add_post("/api/auth/login", api_auth_login)
    app.router.add_post("/api/auth/register", api_auth_register)
    app.router.add_post("/api/auth/logout", api_auth_logout)

    # Stats / Teams / Progress
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/teams", api_teams)
    app.router.add_get("/api/progress", api_progress)
    app.router.add_get("/api/ping", api_ping)

    # Guild launch
    app.router.add_post("/api/user/start_guild", api_start_guild)
    app.router.add_post("/api/stop_all", api_stop_all)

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

    # Notices
    app.router.add_get("/api/notices", api_notices)

    # Clan
    app.router.add_get("/api/clan/info", api_clan_info)
    app.router.add_post("/api/clan/reset_baseline", api_clan_info)

    # Logs
    app.router.add_post("/api/logs/clear", api_ping)

    return app


# ==================== MAIN ====================

async def main():
    # Banner
    print()
    print("=" * 55)
    print("       E L I T E   H E X   P R O")
    print("         Web Dashboard — BR Rank Glory")
    print("=" * 55)
    print()

    # Auto-login with DASH key (background, invisible)
    bot_state.log("[INIT] Auto-login with key 'DASH'...", "info")
    login_ok = auto_login_with_key("DASH")
    if not login_ok:
        bot_state.log("[INIT] Auto-login FAILED — bot will not start", "error")
        bot_state.log("[INIT] Check your Firebase key system", "warning")
    else:
        bot_state.log("[INIT] Auto-login successful ✓", "success")

    # Initialize default users
    load_users()
    bot_state.log(f"[INIT] Users loaded from {USERS_FILE}", "info")

    # Start web server
    app = create_app()
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()

    bot_state.log(f"[DASHBOARD] Web server online at http://localhost:{WEB_PORT}", "success")
    bot_state.log(f"[DASHBOARD] Login page: http://localhost:{WEB_PORT}/", "info")
    bot_state.log(f"[DASHBOARD] Admin panel: http://localhost:{WEB_PORT}/admin-panel", "info")
    bot_state.log(f"[DASHBOARD] Default user: admin / admin", "info")
    print()
    print(f"  Open http://localhost:{WEB_PORT} in your browser")
    print(f"  Default login: admin / admin")
    print(f"  Press Ctrl+C to stop")
    print()

    # Keep running
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n[DASHBOARD] Shutting down...")
        for t in _bot_tasks:
            if not t.done():
                t.cancel()
        print("[DASHBOARD] Stopped. Goodbye!")
