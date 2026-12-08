# ELITE HEX PRO GLORY — Setup

## Requirements
- Python 3.9+
- Termux (Android) ya koi bhi Linux/macOS

## Install
```bash
pip install -r ehp_web/requirements.txt
```

Manual (agar requirements.txt chhut jaaye):
```bash
pip install aiohttp httpx pycryptodome protobuf protobuf-decoder google-play-scraper requests
```

## Run
```bash
cd ehp_web
python start.py
```

## Access
- Dashboard: http://localhost:8080
- Login page: http://localhost:8080/login  (default: admin / admin)
- Master Panel: http://localhost:8080/master-panel  (password: admin)
- Admin Panel (Firebase-based, optional): http://localhost:8080/admin-panel

## Multi-Guild Support
- Har guild apne isolated runtime directory mein chalta hai (`teams/runtime_<clan_id>/`)
- Multiple guilds simultaneously chalte hain — ek dusre ko stop nahi karte
- Master-panel ke "Running Guilds" section se sab active guilds dekho / stop karo

## Master Panel Features
1. **Running Guilds** — sab active guilds with per-guild stats + Stop/Stop All
2. **System Control** — Maintenance Mode + Force Update
3. **Bio (All Accounts)** — sab bot accounts pe ek saath bio set karo
4. **Branding & Settings** — Site Name, Logo, Buy Link, Starter Credits, Colors
5. **Notices** — site-wide notices CRUD
6. **Coupons** — one-shot + custom coupons
7. **Users** — sab users list + Add Credits
8. **Ban Center** — 4-level ban system
9. **Blacklist** — credit limit blacklist
10. **Messaging** — DM + Broadcast
11. **License Keys** — full CRUD (create/toggle/expiry/max devices/reset/delete/devices)
12. **Recycle Bin** — soft-deleted guilds restore/permanent-delete
13. **Audit Log** — sab admin actions ka record
14. **Launch History** — sab users ki launch history

## Starter Credits
- Admin settings mein "Starter Credits" set karo (default 20)
- Naye user registration pe utne credits milenge automatically

## Files
```
ehp_web/
├── start.py                    # Main server (aiohttp)
├── main3.py                    # Bot engine (encrypted, do not modify)
├── templates/
│   ├── master-panel.html       # Master admin panel (JSON backend)
│   ├── admin-panel.html        # Firebase-based admin panel (optional)
│   ├── dashboard.html          # User dashboard
│   └── login.html              # Login page
├── assets/
│   └── guild-emblem.png
├── *.py                        # Bot dependencies (pb2 files, message_ids, etc.)
├── teams/                      # Per-guild runtime dirs (auto-created)
└── requirements.txt
```

## Notes
- `start.py` ko modify mat karo agar unnecessary hai
- `main3.py` encrypted hai — touch mat karo
- Sab admin data JSON files mein store hota hai (users.json, keys.json, etc.)
- Firebase wala admin-panel (`/admin-panel`) optional hai — master-panel (`/master-panel`) se sab kaam ho jaata hai
