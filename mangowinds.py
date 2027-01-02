from flask import Flask, render_template, make_response, jsonify, request, redirect
import time
import threading
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
import math
import re
import io
import os
import sys
from datetime import datetime, timezone, timedelta

# Under gunicorn stdout isn't a terminal, so Python block-buffers print(): Render got log lines in clumps,
# often only when the worker exited (the 10-min memory reports never showed while it ran). Flush every line.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

app = Flask(__name__)
# Render terminates HTTPS at its proxy: trust X-Forwarded-Proto/Host so request.is_secure and host_url are right
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# =====================================================
# 🗄️ CACHE
# =====================================================
_forecast_cache = {}
_model_locks = {}
CACHE_TTL = timedelta(minutes=120)  # 2 hour cache to reduce API calls
# Expired forecasts are kept this long (memory + disk, so they survive restarts) as the fallback when
# Open-Meteo rate-limits or fails: an old forecast beats "Could not fetch forecast".
STALE_KEEP = timedelta(hours=24)
CACHE_FILE  = os.environ.get("CACHE_FILE", os.path.join(os.path.dirname(__file__), "winds_cache.json"))
USER_DZ_FILE    = os.environ.get("USER_DZ_FILE",    os.path.join(os.path.dirname(CACHE_FILE), "user_dropzones.txt"))
PENDING_DZ_FILE = os.environ.get("PENDING_DZ_FILE", os.path.join(os.path.dirname(CACHE_FILE), "pending_dropzones.txt"))
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
ADMIN_TOKEN     = os.environ.get("ADMIN_TOKEN", "")
# Admin access: a signed-in account whose email is listed here (comma-separated, Render env), or a
# token only if it was set in the environment (the old built-in defaults were public in the page/repo)
ADMIN_EMAILS    = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
_ENV_TOKENS     = {t for t in (os.environ.get("CACHE_TOKEN", ""), ADMIN_TOKEN) if t and t not in ("mango", "mango-admin-2024")}


# Admin pages open inside the main app (🛠️ header button, admins only); no separate installable app.
ADMIN_HEAD = """<meta name="viewport" content="width=device-width,initial-scale=1">
    <meta name="theme-color" content="#070b10">"""
ADMIN_NAV = """<div style="display:flex;gap:14px;flex-wrap:wrap;margin:0 0 12px;font-family:sans-serif;font-size:0.9rem">
    <a style="color:#00d4ff" href="/admin">Dashboard</a><a style="color:#00d4ff" href="/admin/dropzones">Dropzones</a>
    <a style="color:#00d4ff" href="/stats">Public stats</a><a style="color:#00d4ff" href="/">Open app</a>
    <a style="color:#5a7a96" href="javascript:location.reload()">&#x21BB; Refresh</a></div>"""


def admin_denied():
    return (f"""<!DOCTYPE html><html><head><title>MWH Admin</title>{ADMIN_HEAD}</head>
    <body style="font-family:sans-serif;background:#070b10;color:#c8daea;padding:24px;max-width:520px;margin:0 auto">
    <h2 style="color:#ff4f4f">Admin only</h2>
    <p>Sign in to Mango Wind Hub with an admin account (&#x1F464; in the app), then come back here in the same browser.</p>
    <p><a style="color:#00d4ff" href="/">Open Mango Wind Hub</a> &middot; <a style="color:#00d4ff" href="/admin">Try again</a></p>
    </body></html>""", 403)


def is_admin(token=None):
    """True for a signed-in admin account (ADMIN_EMAILS), or a token set in the environment."""
    if token and token in _ENV_TOKENS:
        return True
    try:
        user = current_user()
    except Exception:
        return False
    return bool(user and user["email"].lower() in ADMIN_EMAILS)
GITHUB_TOKEN    = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO     = os.environ.get("GITHUB_REPO", "cmangan2/mango-winds")
GH_DZ_FILE      = "Dropzone list.txt"   # path inside the repo
VISITS_FILE   = os.environ.get("VISITS_FILE",   os.path.join(os.path.dirname(__file__), "visits.json"))
VISITS_SEEN_FILE = os.environ.get("VISITS_SEEN_FILE", os.path.join(os.path.dirname(VISITS_FILE), "visits_seen.json"))
TAILS_FILE    = os.environ.get("TAILS_FILE",    os.path.join(os.path.dirname(__file__), "tails.json"))
LASTLOAD_FILE    = os.environ.get("LASTLOAD_FILE",    os.path.join(os.path.dirname(__file__), "lastload.json"))
ADSB_TRAILS_FILE = os.environ.get("ADSB_TRAILS_FILE", os.path.join(os.path.dirname(__file__), "adsb_trails.json"))
RECORDED_TRACKS_FILE = os.environ.get("RECORDED_TRACKS_FILE", os.path.join(os.path.dirname(ADSB_TRAILS_FILE), "recorded_tracks.json"))

# Last load storage: {dz_name: {trail, jumprun_start, jumprun_end, tail, timestamp}}
_lastload_log = {}

def load_lastload():
    global _lastload_log
    try:
        if os.path.exists(LASTLOAD_FILE):
            with open(LASTLOAD_FILE) as f:
                _lastload_log = json.load(f)
    except Exception as e:
        print(f"Lastload load error: {e}")

def save_lastload(dz_name):
    if DB_OK:
        return _store_put("lastload", dz_name, _lastload_log.get(dz_name))
    try:
        with open(LASTLOAD_FILE, "w") as f:
            json.dump(_lastload_log, f)
    except Exception as e:
        print(f"Lastload save error: {e}")

load_lastload()

# ADS-B trail storage: {tail: {dz, points: [[lat,lon,alt,ts], ...], fetched_at}}
_adsb_trails = {}

def load_adsb_trails():
    global _adsb_trails
    try:
        if os.path.exists(ADSB_TRAILS_FILE):
            with open(ADSB_TRAILS_FILE) as f:
                _adsb_trails = json.load(f)
    except Exception as e:
        print(f"ADS-B trails load error: {e}")

def save_adsb_trails():
    try:
        with open(ADSB_TRAILS_FILE, "w") as f:
            json.dump(_adsb_trails, f)
    except Exception as e:
        print(f"ADS-B trails save error: {e}")

load_adsb_trails()

# Tail number storage: {dz_name: ["N123AB", "N456CD", ...]}
_tails_log = {}

def load_tails():
    global _tails_log
    try:
        if os.path.exists(TAILS_FILE):
            with open(TAILS_FILE) as f:
                _tails_log = json.load(f)
    except Exception as e:
        print(f"Tails load error: {e}")

def save_tails(dz_name):
    if DB_OK:
        return _store_put("dz_tails", dz_name, _tails_log.get(dz_name) or None)
    try:
        with open(TAILS_FILE, "w") as f:
            json.dump(_tails_log, f)
    except Exception as e:
        print(f"Tails save error: {e}")

load_tails()

# Visit tracking: {dz_name: {date: count}}
_visit_log = {}

# API call tracking: {date: {hour: count}}
_api_log = {}
API_LOG_FILE = os.environ.get("API_LOG_FILE", os.path.join(os.path.dirname(__file__), "api_log.json"))

def load_api_log():
    global _api_log
    try:
        if os.path.exists(API_LOG_FILE):
            with open(API_LOG_FILE) as f:
                _api_log = json.load(f)
    except Exception as e:
        print(f"API log load error: {e}")

def save_api_log():
    try:
        with open(API_LOG_FILE, "w") as f:
            json.dump(_api_log, f)
    except Exception as e:
        print(f"API log save error: {e}")

_api_log_lock = threading.Lock()

def record_api_call(n=1):
    import pytz as _pytz_log
    now_est = datetime.now(timezone.utc).astimezone(_pytz_log.timezone("America/New_York"))
    date = now_est.strftime("%Y-%m-%d")
    hour = str(now_est.hour)
    with _api_log_lock:  # called from parallel fetch threads
        if date not in _api_log:
            _api_log[date] = {}
        _api_log[date][hour] = _api_log[date].get(hour, 0) + n
        save_api_log()

load_api_log()

# METAR cache — short TTL since surface winds change frequently
_metar_cache = {}
METAR_TTL = timedelta(minutes=5)

# Old DZ names -> current name: removed duplicates (no city/state) and renames. Visits are merged in
# load_visits(); plane lists, last loads, alert follows and saved DZs move in _migrate_dz_aliases();
# the page maps a saved old name too (index() passes this table).
DZ_ALIASES = {
    "Atlantic School of Skydiving": "Atlantic School of Skydiving (Debert, NS)",
    "Skydive Spaceland Houston": "Skydive Spaceland Houston (Houston, TX)",
    "Boston Skydive Center (Smithfield, RI USA)": "Boston Skydive Center (Smithfield, RI)",
    "Skydive South Boston (Hanson, MA USA)": "Skydive South Boston (Hanson, MA)",
}

def load_visits():
    global _visit_log
    try:
        if os.path.exists(VISITS_FILE):
            with open(VISITS_FILE) as f:
                _visit_log = json.load(f)
    except Exception as e:
        print(f"Visit load error: {e}")
    merged = False
    for old, new in DZ_ALIASES.items():
        days = _visit_log.pop(old, None)
        if days:
            tgt = _visit_log.setdefault(new, {})
            for d, n in days.items():
                tgt[d] = tgt.get(d, 0) + n
            merged = True
    if merged:
        save_visits()
        print("Merged visits of duplicate DZ names into their full entries")

def save_visits():
    try:
        with open(VISITS_FILE, "w") as f:
            json.dump(_visit_log, f)
    except Exception as e:
        print(f"Visit save error: {e}")

_recent_visits = {}   # dz -> {device hash: epoch s of its latest load} for the last hour (in memory only)

def dz_tz(dz_name):
    """The DZ's local time zone (pytz), looked up from its coordinates; Eastern if unknown."""
    import pytz
    vals = DROPZONES.get(dz_name) if "DROPZONES" in globals() else None
    name = None
    if vals:
        try:
            from tzfpy import get_tz
            name = get_tz(vals[1], vals[0])   # (lon, lat)
        except Exception as e:
            print(f"Timezone lookup error for {dz_name}: {e}")
    try:
        return pytz.timezone(name or "America/New_York")
    except Exception:
        return pytz.timezone("America/New_York")

# Unique visits: one per device per DZ per local day. Devices are told apart by an anonymous
# random cookie (VISITOR_COOKIE, set on "/"); only a short hash of it is stored, and only for
# the last two days. Devices with NOCOUNT_COOKIE (set from /admin) are never counted.
VISITOR_COOKIE = "mwh_vid"
NOCOUNT_COOKIE = "mwh_nocount"
_visit_seen = {}      # dz -> {local date: [device hashes counted that day]}
_visit_lock = threading.Lock()

try:
    if os.path.exists(VISITS_SEEN_FILE):
        with open(VISITS_SEEN_FILE) as f:
            _visit_seen = json.load(f)
except Exception as e:
    print(f"Visit-seen load error: {e}")


def _save_visit_seen():
    try:
        tmp = VISITS_SEEN_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_visit_seen, f)
        os.replace(tmp, VISITS_SEEN_FILE)
    except Exception as e:
        print(f"Visit-seen save error: {e}")


def record_visit(dz_name, visitor):
    """Count one visit per device (visitor id) per DZ per DZ-local day.
    Counts before v4.6.7 are raw data loads and stay as they were."""
    import hashlib as _h, time as _t
    tz = dz_tz(dz_name)
    today = datetime.now(tz).strftime("%Y-%m-%d")
    yesterday = (datetime.now(tz) - timedelta(days=1)).strftime("%Y-%m-%d")
    vh = _h.sha256(visitor.encode()).hexdigest()[:16]
    now = _t.time()
    with _visit_lock:
        # active-now: unique devices with a load in the last hour
        recent = {v: t for v, t in _recent_visits.get(dz_name, {}).items() if now - t < 3600}
        recent[vh] = now
        _recent_visits[dz_name] = recent
        days = _visit_seen.setdefault(dz_name, {})
        for d in list(days):
            if d not in (today, yesterday):
                del days[d]
        seen = days.setdefault(today, [])
        if vh in seen:
            return False
        seen.append(vh)
        _save_visit_seen()
        _visit_log.setdefault(dz_name, {})
        _visit_log[dz_name][today] = _visit_log[dz_name].get(today, 0) + 1
        save_visits()
        return True

load_visits()


def load_cache_from_disk():
    """Load persisted cache from disk on startup."""
    try:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "r") as f:
                raw = json.load(f)
            now = datetime.now(timezone.utc)
            loaded = 0
            skipped = 0
            for k, v in raw.items():
                try:
                    expires = datetime.fromisoformat(v["expires"])
                    if expires <= now - STALE_KEEP:
                        continue        # too old even as a fallback (expired ones within STALE_KEEP load as stale)
                    parts = k.split(",")
                    if len(parts) == 3 and parts[0] == "cloud":
                        key = ("cloud", float(parts[1]), float(parts[2]))
                    elif len(parts) == 4 and parts[0] == "model":
                        key = (float(parts[1]), float(parts[2]), "model", parts[3])
                    else:
                        skipped += 1   # includes the old "lat,lon" format, which lost the model name
                        continue
                    _forecast_cache[key] = {"data": v["data"], "expires": expires}
                    loaded += 1
                except Exception:
                    skipped += 1
                    continue
            print(f"Loaded {loaded} cache entries from disk ({skipped} skipped)")
    except Exception as e:
        print(f"Cache load error: {e}")


_cache_save_lock = threading.Lock()

def save_cache_to_disk():
    """Persist the raw per-model and cloud responses. The per-hour ensemble entries are just
    those models bundled together, so they rebuild from the model entries without API calls."""
    with _cache_save_lock:
        try:
            now = datetime.now(timezone.utc)
            serializable = {}
            for k, v in list(_forecast_cache.items()):
                if v["expires"] <= now - STALE_KEEP or not isinstance(k, tuple):
                    continue
                if len(k) == 3 and k[0] == "cloud":
                    str_key = f"cloud,{k[1]},{k[2]}"
                elif len(k) == 4 and k[2] == "model":
                    str_key = f"model,{k[0]},{k[1]},{k[3]}"
                else:
                    continue
                serializable[str_key] = {
                    "data": v["data"],
                    "expires": v["expires"].isoformat()
                }
            tmp = CACHE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(serializable, f)
            os.replace(tmp, CACHE_FILE)  # never leave a half-written cache file
        except Exception as e:
            print(f"Cache save error: {e}")


load_cache_from_disk()

# =====================================================
# 🪂 DROPZONES
# =====================================================

from dzinfo import parse_dz_line   # shared with tools/dz_enrich.py

def haversine_miles(lat1, lon1, lat2, lon2):
    """Distance in miles between two lat/lon points."""
    import math
    R = 3958.8  # Earth radius in miles
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    return R * 2 * math.asin(math.sqrt(a))

def load_dropzones(path="Dropzone list.txt"):
    dz = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                parsed = parse_dz_line(line)
                if parsed and parsed[0] not in DZ_ALIASES:   # never bring back a removed duplicate name
                    name, lat, lon, icao = parsed
                    dz[name] = (lat, lon, icao)
    except Exception:
        dz = {"default DZ": (43.3712, -70.9259, "KLEB")}
    # Merge user-submitted DZs
    try:
        if os.path.exists(USER_DZ_FILE):
            # Build set of base names (before " (City, ST)") already in the main list
            # so user entries superseded by a properly-formatted main-list entry are skipped
            existing_bases = {n.split(" (")[0].strip().lower() for n in dz}
            with open(USER_DZ_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    parsed = parse_dz_line(line)
                    if parsed:
                        name, lat, lon, icao = parsed
                        base = name.split(" (")[0].strip().lower()
                        if name not in dz and base not in existing_bases:
                            dz[name] = (lat, lon, icao)
    except Exception:
        pass
    return dz


DROPZONES = load_dropzones()


# ── Burble manifest boards + DZ websites ── (matching lives in dzinfo.py, shared with tools/dz_enrich.py)
from dzinfo import BURBLE_URL, load_burble, burble_match_in, load_dz_websites

_BURBLE, _BURBLE_OVERRIDES = load_burble()


def burble_match(dz_name):
    """Burble dz_id for one of our DZ names ('Skydive City (Zephyrhills, FL)'), or None."""
    return burble_match_in(dz_name, _BURBLE, _BURBLE_OVERRIDES)


DZ_WEBSITES = load_dz_websites()


def dz_website_links():
    """{our DZ name: home page} for the DZs in the current list."""
    return {name: DZ_WEBSITES[name] for name in DROPZONES if name in DZ_WEBSITES}


def burble_links():
    """{our DZ name: Burble manifest URL} for every DZ with a match."""
    out = {}
    for name in DROPZONES:
        i = burble_match(name)
        if i:
            out[name] = BURBLE_URL.format(i)
    return out


# ── Burble manifest, reformatted for phones ──
# Burble's public board squeezes 4 load columns onto a phone with scrolling turned off, so plane names, slot
# counts and jumper names get cut off. /burble_loads fetches the same public data (the board's own JSON call)
# and the page shows it as scrollable cards. Only for DZs we map to a board (not an open proxy); one shared
# fetch per board every BURBLE_CACHE_S. The feed needs Burble's session cookie, which its ?dz_id= page sets.
BURBLE_CACHE_S = 20
BURBLE_BASE = "https://dzm.burblesoft.com/"
_burble_cache = {}            # dz_id -> (fetched_ts, cleaned dict)
_burble_sessions = {}         # dz_id -> requests.Session holding that board's cookie
_burble_lock = threading.Lock()


def _burble_session(dz_id, fresh=False):
    s = None if fresh else _burble_sessions.get(dz_id)
    if s is None:
        old = _burble_sessions.pop(dz_id, None)
        if old is not None:
            old.close()
        s = requests.Session()
        s.headers["User-Agent"] = "MangoWindHub/1.0 (manifest viewer)"
        s.get(BURBLE_URL.format(dz_id), timeout=10).close()      # 307 + Set-Cookie, then the board page
        _burble_sessions[dz_id] = s
    return s


def _burble_fetch_raw(dz_id):
    body = {"aircraft": "0", "columns": "7", "display_tandem": "1", "display_student": "1", "display_sport": "1",
            "display_menu": "1", "font_size": "0", "action": "getLoads", "dz_id": str(dz_id),
            "date_format": "m/d/Y", "acl_application": "Burble DZM"}
    for attempt in (0, 1):
        s = _burble_session(dz_id, fresh=attempt == 1)
        r = s.post(BURBLE_BASE + "ajax_dzm2_frontend_jumpermanifestpublic", data=body, timeout=10,
                   headers={"X-Requested-With": "XMLHttpRequest"})
        r.raise_for_status()
        j = r.json()
        if j.get("success"):
            return j
        # "No dropzone information!" = the cookie expired or belongs to no board: new session once
    raise RuntimeError(f"Burble: {str(j.get('msg') or 'no data')[:80]}")


def _int(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def burble_height(jump):
    """Jump height from Burble's jump name: '13.5K Jump - Casa' -> '13.5K', 'Hop & Pop' -> 'H&P'."""
    t = str(jump or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*K\b", t, re.I)
    if m:
        return m.group(1) + "K"
    if re.search(r"hop|h\s*[&/+]\s*p|\bhnp\b", t, re.I):
        return "H&P"
    m = re.search(r"\b(\d{1,2}),?(\d{3})\b", t)              # '5,000 ft'
    if m:
        return f"{int(m.group(1) + m.group(2)) / 1000:g}K"
    if re.search(r"organi[sz]er", t, re.I):
        return "LO"
    return t[:10]


def burble_discipline(j):
    """FS / Wingsuit / Angle …; tandems and students show as that instead (they have no discipline)."""
    typ = str(j.get("type") or "")
    if typ and typ != "Sport Jumper":
        return typ[:14]
    return str(j.get("formation_type_name") or "")[:14]


def clean_burble_loads(raw, now=None):
    """Only what the page shows, same rules as Burble's own board (Load.js): load name = plane + number (last
    word), slots left = max - booked public slots - reserved, time = 'N Mins' / 'Departed' / 'Closed'."""
    now = now or time.time()
    loads = []
    for L in (raw.get("loads") or [])[:20]:
        if not isinstance(L, dict):
            continue                  # Burble pads the board with empty [] columns
        parts = str(L.get("name") or "").split()
        number = parts[-1] if len(parts) > 1 else ""
        plane = " ".join(parts[:-1]) if len(parts) > 1 else " ".join(parts)
        slots = L.get("slots") if isinstance(L.get("slots"), dict) else {}
        left = _int(L.get("max_slots")) - _int(slots.get("public_slots")) - _int(L.get("reserve_slots"))
        status = str(L.get("status") or "")[:30]
        eto = _int(L.get("expected_take_off"))
        if not eto or (status == "Building"):
            mins = None
        elif status in ("Departed", "Back at Gate"):
            mins = -1
        else:
            mins = _int(L.get("time_left"), None)
        people = []
        for g in (L.get("groups") or [])[:80]:
            for j in (g if isinstance(g, list) else [])[:40]:
                if isinstance(j, dict) and j.get("name"):
                    people.append({"name": str(j["name"])[:40], "height": burble_height(j.get("jump")),
                                   "disc": burble_discipline(j), "group": str(j.get("group_number") or "")[:20]})
        loads.append({"plane": plane[:40], "number": number[:6], "status": status, "minutes": mins,
                      "slots_left": left, "max_slots": _int(L.get("max_slots")),
                      "turning": str(L.get("is_turning")) == "1", "fueling": str(L.get("is_fueling")) == "1",
                      "people": people[:60]})
    return {"loads": loads, "fetched": int(now)}


@app.route("/burble_loads")
def burble_loads():
    dz_name = request.args.get("dz", "")
    dz_id = burble_match(dz_name) if dz_name in DROPZONES else None
    if not dz_id:
        return jsonify({"error": "no Burble board for this dropzone"}), 404
    now = time.time()
    hit = _burble_cache.get(dz_id)
    if hit and now - hit[0] < BURBLE_CACHE_S:
        return jsonify(hit[1])
    with _burble_lock:
        hit = _burble_cache.get(dz_id)
        if hit and time.time() - hit[0] < BURBLE_CACHE_S:
            return jsonify(hit[1])
        err = None
        try:
            data = clean_burble_loads(_burble_fetch_raw(dz_id))
            data["board"] = BURBLE_URL.format(dz_id)
            _burble_cache[dz_id] = (time.time(), data)
            return jsonify(data)
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:120]}"
            e = None                       # don't keep the traceback alive (see the memory notes)
    print(f"Burble loads failed for {dz_name}: {err}")
    if hit:                                # last good board, marked stale
        return jsonify(dict(hit[1], stale=True))
    return jsonify({"error": "Burble didn't answer", "board": BURBLE_URL.format(dz_id)}), 502


# =====================================================
# 🌐 FORECAST — Mark Schulze winds_openmeteo.php proxy
# Falls back to Open-Meteo if unavailable
# =====================================================

def fetch_schulze(lat, lon, hour_offset=0):
    """Fetch winds from Schulze's parsed Open-Meteo endpoint."""
    try:
        url = "https://www.markschulze.net/winds/winds_openmeteo.php"
        params = {
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "hourOffset": hour_offset,
            "referrer": "MangoWindHub"
        }
        headers = {"User-Agent": "MangoWindHub/1.0 skydiving-wind-tool"}
        r = requests.get(url, timeout=15, params=params, headers=headers)
        r.raise_for_status()
        data = r.json()
        if "direction" in data and "speed" in data:
            print(f"Schulze fetch OK: validtime={data.get('validtime')}")
            return {"source": "schulze", "data": data}
        print(f"Schulze response missing fields: {list(data.keys())[:5]}")
        return None
    except Exception as e:
        print(f"Schulze fetch error: {e}")
        return None


def _metar_gust(obs):
    """The METAR's gust in kt, or None (no gust reported, or unreadable: that never costs the observation)."""
    try:
        g = obs.get("wgst")
        return float(g) if g not in (None, "") else None
    except (ValueError, TypeError):
        return None


def fetch_metar(icao):
    """Fetch current surface wind from aviationweather.gov METAR API."""
    if not icao:
        return None
    now = datetime.now(timezone.utc)
    cached = _metar_cache.get(icao)
    if cached and cached["expires"] > now:
        print(f"METAR cache HIT for {icao}")
        return cached["data"]
    try:
        url = "https://aviationweather.gov/api/data/metar"
        params = {"ids": icao, "format": "json"}
        headers = {"User-Agent": "MangoWindHub/1.0 skydiving-wind-tool"}
        r = requests.get(url, timeout=10, params=params, headers=headers)
        r.raise_for_status()
        data = r.json()
        print(f"METAR raw {icao}: {data[0] if data else 'empty'}")
        if data and len(data) > 0:
            obs = data[0]
            wdir = obs.get("wdir")
            wspd = obs.get("wspd")
            temp = obs.get("temp")
            # Handle variable winds (VRB) — use 0° direction, still show speed
            vrb = str(wdir).upper() == "VRB"
            if vrb:
                wdir = 0
            if wdir is not None and wspd is not None:
                try:
                    wdir_f = float(wdir)
                    wspd_f = float(wspd)
                    print(f"METAR {icao}: {wspd_f}kt @ {wdir_f}°")
                    result = {
                        "wdir": wdir_f,
                        "wspd": wspd_f,
                        "vrb": vrb,
                        "gust": _metar_gust(obs),
                        "temp": float(temp) if temp is not None else None,
                        "obs": obs,
                    }
                    _metar_cache[icao] = {"data": result, "expires": now + METAR_TTL}
                    return result
                except (ValueError, TypeError) as e:
                    print(f"METAR {icao} parse error: {e} wdir={wdir} wspd={wspd}")
            else:
                print(f"METAR {icao}: missing wdir or wspd — obs={obs}")
    except Exception as e:
        print(f"METAR fetch error for {icao}: {e}")
    return None


_COVER_WORD = {"FEW": "Few", "SCT": "Scattered", "BKN": "Broken", "OVC": "Overcast", "VV": "Vertical vis"}

def build_metar_info(icao, metar):
    """Skydiver/pilot-friendly summary of a METAR observation (None if unavailable)."""
    try:
        obs = (metar or {}).get("obs")
        if not obs:
            return None
        layers = []
        for c in obs.get("clouds") or []:
            cov = str(c.get("cover") or "").upper()
            base = c.get("base")
            if cov in ("CLR", "SKC", "NSC", "CAVOK") or not cov:
                continue
            layers.append({"cover": cov, "word": _COVER_WORD.get(cov, cov),
                           "base_ft": int(base) if base is not None else None})
        ceiling = None
        for l in layers:
            if l["cover"] in ("BKN", "OVC", "VV") and l["base_ft"] is not None:
                ceiling = l["base_ft"] if ceiling is None else min(ceiling, l["base_ft"])
        visib = obs.get("visib")
        vis_txt = str(visib) if visib is not None else None
        try:
            vis_mi = float(str(visib).replace("+", "")) if visib is not None else None
        except ValueError:
            vis_mi = None
        temp, dewp = obs.get("temp"), obs.get("dewp")
        altim = obs.get("altim")
        obs_t = obs.get("obsTime")
        age = None
        if obs_t:
            age = max(0, int((datetime.now(timezone.utc).timestamp() - float(obs_t)) / 60))
        gust = obs.get("wgst")
        return {
            "icao": icao,
            "name": obs.get("name"),
            "raw": obs.get("rawOb"),
            "flt_cat": obs.get("fltCat"),
            "age_min": age,
            "layers": layers,
            "ceiling_ft": ceiling,
            "vis_mi": vis_mi,
            "vis_txt": vis_txt,
            "temp_f": round(temp * 9/5 + 32) if temp is not None else None,
            "dew_f": round(dewp * 9/5 + 32) if dewp is not None else None,
            "spread_c": round(temp - dewp, 1) if temp is not None and dewp is not None else None,
            "altim_inhg": round(altim * 0.02953, 2) if altim is not None else None,
            "wspd": metar.get("wspd"),
            "wdir": None if metar.get("vrb") else metar.get("wdir"),
            "vrb": bool(metar.get("vrb")),
            "gust": float(gust) if gust is not None else None,
            "wx": obs.get("wxString"),
        }
    except Exception as e:
        print(f"METAR info error: {e}")
        return None


# Open-Meteo pacing: at most OM_MAX_CONCURRENT requests in flight app-wide, and after a 429 (that the paid
# key didn't rescue) no new requests for OM_BACKOFF_S: stale cache is served instead, so retries from users
# or the daily check don't keep the rate limit tripped.
OM_MAX_CONCURRENT = 6
OM_BACKOFF_S = 60
OM_STALE_EXTEND = timedelta(minutes=15)   # after a 429, keep using the old forecast this long before retrying
OM_STALE_RESULT_TTL = timedelta(minutes=2)  # an ensemble built partly from stale data is only reused this long
_om_sem = threading.BoundedSemaphore(OM_MAX_CONCURRENT)
_om_backoff_until = [0.0]
# Temperatures and geopotential heights are only read from one model (the first in the ensemble), so only
# it fetches them: 16 calls per short-range refresh instead of 24 (long range 10 instead of 14).
OM_BASE_MODEL = "gfs_seamless"
# Open-Meteo counts the free allowance per IP address, and Render apps share outbound IPs: on Dec 17 the
# very first fetch of the UTC day was already "Daily API request limit exceeded" (7 fetches of ours all
# day). Once that's seen, go straight to the paid key (OPENMETEO_API_KEY) for the rest of the UTC day.
_om_free_exhausted_day = [None]
# Without a working paid key, don't keep re-asking the free API after a "daily limit" reply: skip it for
# OM_FREE_RETRY_S (the allowance is per IP and Render can send from another one, so try again now and then).
# Meanwhile /data answers with a client_fetch plan and the user's phone fetches Open-Meteo itself.
OM_FREE_RETRY_S = 1800
_om_free_exhausted_ts = [0.0]
# A paid key Open-Meteo calls invalid (400 "The supplied API key is invalid", Dec 17) is ignored this long
# instead of costing a wasted request on every fetch.
OM_BAD_KEY_PAUSE_S = 3600
_om_paid_bad_until = [0.0]


# A model that answers 400 "No data is available for this location" (HRDPS is Canada-only: Zephyrhills, Dec 18)
# isn't asked again for that location for OM_NO_DATA_S: it cost 3 wasted calls on every refresh.
OM_NO_DATA_S = 86400
_om_no_data = {}   # (lat3, lon3, model) -> time.time() until which it's skipped


def _om_api_key():
    """OPENMETEO_API_KEY, unless Open-Meteo rejected it within the last OM_BAD_KEY_PAUSE_S."""
    import time as _t
    k = os.environ.get("OPENMETEO_API_KEY")
    return k if (k and _t.time() >= _om_paid_bad_until[0]) else None


def _om_note_paid_failure(r):
    """A paid reply rejecting the key itself: stop using the key for a while (logged once)."""
    import time as _t
    try:
        if r is not None and r.status_code in (400, 401, 403) and "key" in (r.text or "").lower():
            if _t.time() >= _om_paid_bad_until[0]:
                print(f"Paid Open-Meteo key rejected ({r.status_code}): not using it for {OM_BAD_KEY_PAUSE_S // 60} min")
            _om_paid_bad_until[0] = _t.time() + OM_BAD_KEY_PAUSE_S
    except Exception:
        pass


def _om_note_daily_limit(r):
    if r is not None and "Daily API request limit" in (r.text or ""):
        import time as _t
        _om_free_exhausted_day[0] = datetime.now(timezone.utc).date()
        _om_free_exhausted_ts[0] = _t.time()


def _om_free_out():
    """True while the free API shouldn't be called: 429 backoff, or a daily-limit reply in the last 30 min."""
    import time as _t
    now = _t.time()
    return now < _om_backoff_until[0] or now - _om_free_exhausted_ts[0] < OM_FREE_RETRY_S


# ── What the forecast is built from: shared by the server fetch and the phone fallback (client_fetch plan) ──
OM_FREE_BASE = "https://api.open-meteo.com/v1/forecast"
# Wind fields — split into requests of ≤10 vars = 1.0 API call each
OM_WIND_FIELDS = [
    "windspeed_10m","winddirection_10m","windspeed_80m","winddirection_80m",
    "windspeed_1000hPa","winddirection_1000hPa",
    "windspeed_975hPa","winddirection_975hPa",
    "windspeed_950hPa","winddirection_950hPa",
]
OM_WIND_FIELDS2 = [
    "windspeed_925hPa","winddirection_925hPa",
    "windspeed_850hPa","winddirection_850hPa",
    "windspeed_700hPa","winddirection_700hPa",
    "windspeed_600hPa","winddirection_600hPa",
    "windspeed_500hPa","winddirection_500hPa",
]
OM_TEMP_FIELDS = [
    "temperature_2m",
    "temperature_1000hPa","temperature_975hPa",
    "temperature_950hPa","temperature_925hPa",
    "temperature_850hPa","temperature_700hPa",
    "temperature_600hPa","temperature_500hPa",
    "wind_gusts_10m",   # surface gust forecast: rides along in the base model's temperature call (10 vars = still 1 call)
]
OM_HEIGHT_FIELDS = [
    "geopotential_height_1000hPa","geopotential_height_975hPa",
    "geopotential_height_950hPa","geopotential_height_925hPa",
    "geopotential_height_850hPa","geopotential_height_700hPa",
    "geopotential_height_600hPa","geopotential_height_500hPa",
]
# Extra levels that fill the 850→700 hPa (5k→10k ft) and 700→600 hPa (10k→14.5k ft) gaps, where a
# straight-line blend hid real wind layers. Only levels each model actually has (checked against
# Open-Meteo); wind + height only (temps interpolate fine) so it's ≤9 vars = 1 extra call per model.
OM_EXTRA_LEVELS = {"gfs_seamless": [800, 750, 650], "hrrr_conus": [800, 750, 650], "hrdps": [800, 750, 650],
                   "icon_seamless": [800]}
OM_CLOUD_FIELDS = "cloudcover_low,cloudcover_mid,cloudcover_high,cloudcover,precipitation_probability,visibility,dewpoint_2m,temperature_2m"
# HRRR and NAM require the /v1/gfs endpoint. Without an explicit model it returns the GFS blend for all
# three, which made HRRR/NAM duplicates of GFS: ask for each model by its own API name.
OM_GFS_ENDPOINT_MODELS = {"hrrr_conus", "nam_conus", "gfs_seamless"}
OM_API_MODEL_NAME = {"gfs_seamless": "gfs_global", "hrrr_conus": "gfs_hrrr", "nam_conus": "ncep_nam_conus", "hrdps": "gem_hrdps_continental"}


def om_ensemble_models(hour_offset):
    # Short range (0-18h) adds HRRR + HRDPS for current conditions; they don't reach further out
    if hour_offset <= 18:
        return ["gfs_seamless", "icon_seamless", "hrrr_conus", "hrdps", "ecmwf_ifs025"]
    return ["gfs_seamless", "icon_seamless", "ecmwf_ifs025"]


def om_model_endpoint(m, base_url=OM_FREE_BASE):
    if m in OM_GFS_ENDPOINT_MODELS:
        return base_url.replace("/v1/forecast", "/v1/gfs")
    if m == "hrdps":   # Environment Canada HRDPS 2.5 km lives on the GEM endpoint
        return base_url.replace("/v1/forecast", "/v1/gem")
    return base_url


def om_forecast_days(m):
    # Days are counted from 00Z today, and the slider reaches now + 71 h, so long-range models need
    # 4 days (3 ran out at 00Z the day after tomorrow, which is 8 PM EDT: hours past that failed).
    # HRRR serves offsets ≤ 18 h, which can cross midnight UTC, so it needs 2.
    return 2 if m in ("hrrr_conus", "nam_conus", "hrdps") else 4


def om_field_groups(m):
    # Winds from every model; temps + heights only from the base model (format_winds reads them from one
    # model): base 5 calls, others 2-3.
    base = m == OM_BASE_MODEL
    groups = [OM_WIND_FIELDS, OM_WIND_FIELDS2] + ([OM_TEMP_FIELDS, OM_HEIGHT_FIELDS] if base else [])
    extra = OM_EXTRA_LEVELS.get(m, [])
    if extra:
        kinds = ("windspeed", "winddirection", "geopotential_height") if base else ("windspeed", "winddirection")
        groups.append([f"{k}_{l}hPa" for l in extra for k in kinds] + ([] if base else ["wind_gusts_10m"]))
    elif not base:
        groups.append(["wind_gusts_10m"])   # ECMWF: its two groups are full, so gusts cost it one more call
    return groups


def om_has_fields(mdata, model):
    """True if a cached response holds every field this model is fetched with now. One cached before a field
    was added (e.g. the gusts) counts as expired, so it's refetched, but it can still serve as the fallback."""
    h = (mdata or {}).get("hourly") or {}
    return all(f in h for fg in om_field_groups(model) for f in fg)


def om_cloud_url(lat, lon):
    return (f"https://api.open-meteo.com/v1/gfs?latitude={lat}&longitude={lon}&hourly={OM_CLOUD_FIELDS}"
            f"&forecast_days=5&timezone=GMT&models=gfs_seamless")


def om_client_plan(lat, lon, hour_offset):
    """The free-API requests for this forecast, for the page to make itself (phone fallback): the
    user's own IP has its own free allowance, unlike Render's shared outbound IPs."""
    models = {}
    for m in om_ensemble_models(hour_offset):
        q = (f"?latitude={lat}&longitude={lon}&forecast_days={om_forecast_days(m)}&timezone=GMT"
             f"&wind_speed_unit=kn&models={OM_API_MODEL_NAME.get(m, m)}")
        models[m] = [f"{om_model_endpoint(m)}{q}&hourly={','.join(fg)}" for fg in om_field_groups(m)]
    return {"models": models, "cloud": om_cloud_url(lat, lon)}


_OM_CLIENT_FIELDS = set(OM_WIND_FIELDS + OM_WIND_FIELDS2 + OM_TEMP_FIELDS + OM_HEIGHT_FIELDS
                        + [f"{k}_{l}hPa" for l in (800, 750, 650) for k in ("windspeed", "winddirection", "geopotential_height")]
                        + ["wind_gusts_10m"] + OM_CLOUD_FIELDS.split(","))


def _om_field_range(f):
    if f.startswith("windspeed") or f.startswith("wind_gusts"): return (0, 400)
    if f.startswith("winddirection"): return (0, 360)
    if f.startswith("geopotential_height"): return (-1000, 30000)
    if f.startswith("temperature") or f.startswith("dewpoint"): return (-100, 70)
    if f == "visibility": return (0, 1e6)
    return (0, 100)   # cloud cover %, precipitation probability %


def clean_client_om(resp, lat, lon, now=None):
    """One Open-Meteo JSON response posted by the page -> a clean copy (only fields we use, checked types and
    ranges, lined up with 00Z today), or raises ValueError. Used only for that request, never cached."""
    if not isinstance(resp, dict):
        raise ValueError("response is not an object")
    out = {}
    for k in ("latitude", "longitude", "elevation"):
        v = resp.get(k)
        if v is not None:
            if not isinstance(v, (int, float)) or isinstance(v, bool) or v != v:
                raise ValueError(f"bad {k}")
            out[k] = float(v)
    if abs(out.get("latitude", lat) - lat) > 1 or abs(out.get("longitude", lon) - lon) > 1:
        raise ValueError("forecast is for another location")
    if "elevation" in out and not -500 <= out["elevation"] <= 9000:
        raise ValueError("bad elevation")
    h = resp.get("hourly")
    if not isinstance(h, dict) or not isinstance(h.get("time"), list):
        raise ValueError("no hourly data")
    times = h["time"]
    if not 1 <= len(times) <= 24 * 6 or not all(isinstance(t, str) and len(t) == 16 for t in times):
        raise ValueError("bad time axis")
    now = now or datetime.now(timezone.utc)
    t0 = datetime.strptime(times[0], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    if t0.hour != 0 or not timedelta(days=-1) <= t0 - now.replace(hour=0, minute=0, second=0, microsecond=0) <= timedelta(0):
        raise ValueError("forecast doesn't start at 00Z today")
    hourly = {"time": list(times)}
    for f, arr in h.items():
        if f == "time":
            continue
        if f not in _OM_CLIENT_FIELDS:
            continue   # ignore anything we don't use
        if not isinstance(arr, list) or len(arr) != len(times):
            raise ValueError(f"bad {f}")
        lo, hi = _om_field_range(f)
        for v in arr:
            if v is None:
                continue
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi:
                raise ValueError(f"bad value in {f}")
        hourly[f] = list(arr)
    out["hourly"] = hourly
    return align_to_today(out, now)


def _aligned_cache_entry(key, now):
    """The cache entry for key with its data lined up with today (align_to_today), written back into the cache
    so it's done once and every later request shares the same object. (Aligning a fresh copy per request kept
    ~3x the forecast memory alive after 8 PM EDT and pushed the dev instance over its memory limit.)"""
    entry = _forecast_cache.get(key)
    if entry:
        aligned = align_to_today(entry["data"], now)
        if aligned is not entry["data"]:
            entry["data"] = aligned
    return entry


def align_to_today(mdata, now=None):
    """/data reads hourly arrays at index now.hour + offset, so arrays must start at 00Z today. A response
    fetched before midnight UTC (8 PM EDT) starts at 00Z yesterday: drop the leading hours so it lines up
    with today instead of throwing it away (it still holds tonight's hours). Returns a shallow copy."""
    now = now or datetime.now(timezone.utc)
    h = (mdata or {}).get("hourly") or {}
    times = h.get("time") or []
    start = now.strftime("%Y-%m-%dT00:00")
    if not times or times[0] == start or start not in times:
        return mdata
    i = times.index(start)
    return {**mdata, "hourly": {k: (v[i:] if isinstance(v, list) else v) for k, v in h.items()}}


CACHE_PURGE_AFTER = STALE_KEEP   # expired this long ago: too old even as a rate-limit fallback
_last_purge = [0.0]


def _purge_old_cache(now):
    """Drop forecast/cloud cache entries expired more than CACHE_PURGE_AFTER ago (every 10 min at most).
    Without this every location ever requested stayed in memory for the life of the process."""
    import time as _t
    if _t.time() - _last_purge[0] < 600:
        return
    _last_purge[0] = _t.time()
    old = [k for k, v in list(_forecast_cache.items()) if v["expires"] < now - CACHE_PURGE_AFTER]
    for k in old:
        _forecast_cache.pop(k, None)
        _model_locks.pop(k, None)
    if old:
        print(f"Cache purge: dropped {len(old)} entries expired over {CACHE_PURGE_AFTER} ago")


def fetch_forecast(lat, lon, hour_offset=0):
    # All hours use Open-Meteo, keyed by (lat, lon, hour)
    dz_key = (round(lat, 3), round(lon, 3), hour_offset)
    now = datetime.now(timezone.utc)
    _purge_old_cache(now)

    cached = _forecast_cache.get(dz_key)
    if cached and cached["expires"] > now:
        # same check as covers() below: the bundled model arrays must reach this hour, on today's UTC calendar
        idx = now.hour + hour_offset
        want = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=hour_offset)).strftime("%Y-%m-%dT%H:%M")
        mods = cached["data"].get("models") or {}
        ok = all(idx < len(t) and t[idx] == want for t in
                 [((md or {}).get("hourly") or {}).get("time") or [] for md in mods.values()]) \
             and all(om_has_fields(md, m) for m, md in mods.items() if md)
        if ok:
            print(f"Cache HIT for {dz_key}")
            return cached["data"]

    print(f"Fetching Open-Meteo ensemble for hour={hour_offset}")
    try:
        api_key = _om_api_key()   # None if unset or recently rejected as invalid
        base_url = OM_FREE_BASE  # always try free first
        ensemble_models = om_ensemble_models(hour_offset)
        API_MODEL_NAME = OM_API_MODEL_NAME
        model_endpoint = om_model_endpoint

        # /data reads hourly[now.hour + hour_offset], i.e. arrays must start at 00Z today. A cached response
        # only counts if it has that slot and the slot is the right UTC hour (a response cached before
        # midnight UTC starts on the previous day; an old 3-day response stops short of the slider's end).
        need_idx = now.hour + hour_offset
        need_time = (now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=hour_offset)).strftime("%Y-%m-%dT%H:%M")
        def covers(mdata):
            times = ((mdata or {}).get("hourly") or {}).get("time") or []
            return need_idx < len(times) and times[need_idx] == need_time

        def fetch_one_model(model):
            # Hour-independent key: each response already holds the whole multi-day hourly array, so
            # scrolling the forecast slider reuses it instead of re-hitting Open-Meteo for every hour.
            model_key = (round(lat, 3), round(lon, 3), "model", model)
            cached_model = _aligned_cache_entry(model_key, now)   # fetched before midnight UTC: lined up with today, not discarded
            if cached_model and cached_model["expires"] > now and covers(cached_model["data"]) and om_has_fields(cached_model["data"], model):
                print(f"Cache HIT {model}")
                return model, cached_model["data"]
            import time as _t
            if _om_no_data.get((round(lat, 3), round(lon, 3), model), 0) > _t.time():
                return model, None   # this model has no data here (e.g. HRDPS outside Canada/northern US)
            if _om_free_out() and not api_key:
                # rate-limited a moment ago, or the shared free allowance is used up (with a paid key the requests
                # go to the paid API instead): don't call; use the last good data for this model if it fits
                if cached_model and covers(cached_model["data"]):
                    print(f"Open-Meteo backoff: serving stale {model}")
                    served_stale.append(model)
                    return model, cached_model["data"]
                print(f"Open-Meteo backoff: skipping {model}")
                return model, None
            fetched_any.append(model)
            with _model_locks.setdefault(model_key, threading.Lock()):
                cached_model = _aligned_cache_entry(model_key, now)
                if cached_model and cached_model["expires"] > datetime.now(timezone.utc) and covers(cached_model["data"]) and om_has_fields(cached_model["data"], model):
                    return model, cached_model["data"]
                model, mdata = _fetch_one_model_locked(model, model_key, cached_model)
                if mdata is None and cached_model and covers(cached_model["data"]):
                    # fetch failed (timeout, 5xx, ...): the last good forecast beats none
                    print(f"Open-Meteo {model} failed: serving stale data")
                    served_stale.append(model)
                    return model, cached_model["data"]
                return model, mdata

        def _fetch_one_model_locked(model, model_key, cached_model):
            endpoint = model_endpoint(model)
            # Days are counted from 00Z today, and the slider reaches now + 71 h, so long-range models need
            # 4 days (3 ran out at 00Z the day after tomorrow, which is 8 PM EDT: hours past that failed).
            # HRRR serves offsets ≤ 18 h, which can cross midnight UTC, so it needs 2.
            fcast_days = om_forecast_days(model)
            model_param = f"&models={API_MODEL_NAME.get(model, model)}"
            # No API key in base_params — free API by default
            base_params = (f"?latitude={lat}&longitude={lon}"
                          f"&forecast_days={fcast_days}&timezone=GMT"
                          f"&wind_speed_unit=kn{model_param}")

            def fetch_url(fields_str, use_paid=False):
                if not use_paid and api_key and _om_free_exhausted_day[0] == datetime.now(timezone.utc).date():
                    use_paid = True   # free daily allowance already gone today: don't waste a round trip
                if use_paid and api_key:
                    paid_url = "https://customer-api.open-meteo.com/v1/forecast"
                    paid_params = base_params.replace(base_url, paid_url) if base_url in base_params else base_params
                    # Rebuild with paid URL and key
                    mp = f"&models={API_MODEL_NAME.get(model, model)}"
                    kp = f"&apikey={api_key}"
                    pp = (f"?latitude={lat}&longitude={lon}"
                          f"&forecast_days={fcast_days}&timezone=GMT"
                          f"&wind_speed_unit=kn{mp}{kp}")
                    url = f"https://customer-api.open-meteo.com/v1/forecast{pp}&hourly={fields_str}"
                else:
                    url = f"{endpoint}{base_params}&hourly={fields_str}"
                with _om_sem:   # app-wide cap on simultaneous Open-Meteo requests
                    import time as _t
                    if not use_paid and _t.time() < _om_backoff_until[0]:
                        # a request that waited in line while another one hit a 429: don't send it
                        class _Skipped:
                            status_code, ok, text = 429, False, "skipped: rate-limit backoff"
                        return _Skipped()
                    record_api_call(1)  # count every attempt sent, including failures
                    r = requests.get(url, timeout=15,
                                     headers={"User-Agent": "MangoWindHub/1.0 skydiving-wind-tool"})
                return r

            def handle_429(r, fg):
                if r.status_code == 429:
                    _om_note_daily_limit(r)
                    if api_key:
                        print(f"Free API rate limited for {model} — retrying with paid key")
                        try:
                            r2 = fetch_url(",".join(fg), use_paid=True)
                        except Exception as e:
                            print(f"Paid Open-Meteo {model} error: {type(e).__name__}: {str(e)[:150]}")
                            return None
                        if not r2.ok:
                            print(f"Paid Open-Meteo {model} {r2.status_code}: {r2.text[:200]}")
                            _om_note_paid_failure(r2)
                        return r2
                    elif cached_model:
                        extended = now + OM_STALE_EXTEND
                        _forecast_cache[model_key] = {"data": cached_model["data"], "expires": extended}
                        print(f"Rate limited — extending cache for {model} by 15 min")
                    return None
                return None

            def fetch_group(fg):
                """One field group -> parsed JSON, "429" if rate limited with no paid fallback, None on error."""
                try:
                    r = fetch_url(",".join(fg))
                    if r.status_code == 429 and "concurrent" in (r.text or "").lower():
                        # Open-Meteo's momentary per-IP concurrency limit (Render's IPs are shared), not the
                        # allowance: wait a moment and try once more before treating it as a rate limit.
                        # (Dec 18: GFS lost this way, so Zephyrhills had no temperatures for hours.)
                        import random, time as _t
                        print(f"Open-Meteo {model}: too many concurrent requests, retrying once")
                        _t.sleep(1.0 + random.random())
                        r = fetch_url(",".join(fg))
                except Exception as e:
                    print(f"Open-Meteo {model} request error: {type(e).__name__}: {str(e)[:150]}")
                    return None
                if r.status_code == 400 and "No data is available" in (r.text or ""):
                    import time as _t
                    if _om_no_data.get((round(lat, 3), round(lon, 3), model), 0) <= _t.time():
                        print(f"Open-Meteo {model}: no data for this location, skipping it here for {OM_NO_DATA_S // 3600} h")
                    _om_no_data[(round(lat, 3), round(lon, 3), model)] = _t.time() + OM_NO_DATA_S
                    return None
                if not r.ok:
                    paid_tag = " (paid)" if "customer-api" in (getattr(r, "url", "") or "") else ""
                    print(f"Open-Meteo {model}{paid_tag} {r.status_code}: {r.text[:200]}")
                    if paid_tag:
                        _om_note_paid_failure(r)
                    if r.status_code == 429:
                        r2 = handle_429(r, fg)
                        if r2 and r2.ok:
                            return r2.json()
                        import time as _t
                        _om_backoff_until[0] = _t.time() + OM_BACKOFF_S
                        print(f"Open-Meteo rate limited: pausing new requests for {OM_BACKOFF_S} s")
                        return "429"
                    return None
                return r.json()

            try:
                # Each request ≤10 vars = 1.0 API call. Winds from every model; temps + heights only from the
                # base model (format_winds reads them from one model): base 5 calls, others 2-3.
                field_groups = om_field_groups(model)
                with ThreadPoolExecutor(max_workers=len(field_groups)) as gex:
                    responses = list(gex.map(fetch_group, field_groups))
                if "429" in responses:
                    if cached_model:
                        served_stale.append(model)
                        extended = now + OM_STALE_EXTEND
                        _forecast_cache[model_key] = {"data": cached_model["data"], "expires": extended}
                        return model, cached_model["data"]
                    return model, None
                # ECMWF's gust-only request is optional: if it alone fails, keep the winds with no gusts
                # (filled with None, so the cache entry still counts as complete and isn't refetched every time)
                gust_only = [i for i, fg in enumerate(field_groups) if fg == ["wind_gusts_10m"] and responses[i] is None]
                if any(r is None for i, r in enumerate(responses) if i not in gust_only):
                    return model, None
                responses = [r for i, r in enumerate(responses) if i not in gust_only]
                if gust_only:
                    print(f"Open-Meteo {model}: gust request failed, winds kept without gusts")
                    n = len(((responses[0] or {}).get("hourly") or {}).get("time") or [])
                    responses.append({"hourly": {"wind_gusts_10m": [None] * n}})
                # Merge all responses
                mdata = responses[0]
                for resp in responses[1:]:
                    if "hourly" in resp:
                        mdata.setdefault("hourly", {}).update(resp["hourly"])
                _forecast_cache[model_key] = {"data": mdata, "expires": now + CACHE_TTL}
                print(f"Open-Meteo {model} OK ({len(field_groups)} calls)")
                return model, mdata
            except Exception as me:
                print(f"Open-Meteo {model} error: {me}")
                return model, None

        # Fetch all models in parallel
        fetched_any = []
        served_stale = []
        model_data = {}
        with ThreadPoolExecutor(max_workers=len(ensemble_models)) as executor:
            futures = {executor.submit(fetch_one_model, m): m for m in ensemble_models}
            for future in as_completed(futures):
                model, mdata = future.result()
                if mdata is not None:
                    model_data[model] = mdata
        # fixed order (base model first): format_winds reads temps/heights from the first model
        model_data = {m: model_data[m] for m in ensemble_models if m in model_data}

        if not model_data:
            print("All ensemble models failed")
            if cached:
                return cached["data"]
            return None

        print(f"Ensemble: {len(model_data)}/{len(ensemble_models)} models loaded: {list(model_data.keys())}")
        # Record is now done per-fetch inside fetch_url
        result = {"source": "openmeteo_ensemble", "models": model_data}
        # partly stale (rate limit): reuse only briefly so the next requests after the pause refetch
        # Without the base model there are no temperatures and only standard-atmosphere heights (it's the only
        # model that fetches them): reuse briefly, so the next load retries it (the others come from their cache)
        short = served_stale or OM_BASE_MODEL not in model_data
        _forecast_cache[dz_key] = {"data": result, "expires": now + (OM_STALE_RESULT_TTL if short else CACHE_TTL)}
        if fetched_any:
            save_cache_to_disk()
        return result
    except Exception as e:
        print(f"Open-Meteo ensemble error: {e}")
        if cached:
            return cached["data"]
        return None


# =====================================================
# 📊 WIND MODEL
# =====================================================

def wind_arrow(d):
    return ["↑","↗","→","↘","↓","↙","←","↖","↑"][int((d % 360) / 45)]


def color(s):
    if s < 10: return "green"
    if s < 25: return "orange"
    return "red"


def interpolate(base, alt):
    base = [(a, s, d) for a, s, d in base if s is not None and d is not None]
    if not base:
        return 0, 0
    if alt <= base[0][0]:
        return base[0][1], base[0][2]
    if alt >= base[-1][0]:
        return base[-1][1], base[-1][2]
    for i in range(len(base) - 1):
        a0, s0, d0 = base[i]
        a1, s1, d1 = base[i + 1]
        if a0 <= alt <= a1:
            t = (alt - a0) / (a1 - a0)
            speed = s0 + (s1 - s0) * t
            r0 = math.radians(d0)
            r1 = math.radians(d1)
            sin_avg = math.sin(r0) + (math.sin(r1) - math.sin(r0)) * t
            cos_avg = math.cos(r0) + (math.cos(r1) - math.cos(r0)) * t
            direction = math.degrees(math.atan2(sin_avg, cos_avg)) % 360
            return speed, direction
    return base[-1][1], base[-1][2]


def format_winds(data, hour, lat=0, lon=0):
    if not data:
        print("format_winds: data is None")
        return {}
    try:
        source = data.get("source", "openmeteo")

        if source == "schulze":
            d = data["data"]
            directions = d.get("direction", {})
            speeds     = d.get("speed", {})
            temps      = d.get("temp", {})  # °C at every 1000ft
            result = {}
            for alt in [0] + list(range(1000, 15000, 1000)):
                key = str(alt)
                spd  = float(speeds.get(key, 0))
                dirn = float(directions.get(key, 0))
                tc   = temps.get(key)
                tf   = round(tc * 9/5 + 32) if tc is not None else None
                result[alt] = {
                    "speed":     round(spd, 1),
                    "direction": round(dirn % 360, 0),
                    "arrow":     wind_arrow(dirn),
                    "color":     color(spd),
                    "temp_f":    tf,
                }
            # Override SFC with Schulze's ground observation
            gspd = float(d.get("groundSpd", speeds.get("0", 0)))
            gdir = float(d.get("groundDir", directions.get("0", 0)))
            gt   = d.get("groundTemp")
            gtf  = round(gt * 9/5 + 32) if gt is not None else None
            result[0] = {
                "speed":     round(gspd, 1),
                "direction": round(gdir % 360, 0),
                "arrow":     wind_arrow(gdir),
                "color":     color(gspd),
                "temp_f":    gtf,
            }
            print(f"format_winds (schulze): {len(result)} levels")
            return result, 100, 100  # Schulze = single source, no ensemble confidence

        # Open-Meteo ensemble — weighted average across models
        # Get hourly data from each available model
        models_h = {}
        if source == "openmeteo_ensemble":
            for mname, mdata in data["models"].items():
                models_h[mname] = mdata.get("hourly", {})
        else:
            # Single model fallback
            models_h["gfs_seamless"] = data["data"]["hourly"]
        # geopotential/temp come from the model that has them (only the base model fetches them now)
        h = next((mh for mh in models_h.values() if mh.get("geopotential_height_1000hPa")), list(models_h.values())[0])

        # Standard atmosphere fallback heights (ft MSL) for models that don't support geopotential
        STD_HEIGHTS = {
            1000: 364, 975: 820, 950: 1555, 925: 2500,
            850: 4780, 700: 9843, 600: 14108, 500: 18289
        }
        # Site elevation (ft MSL) from the models' own top-level "elevation" field.
        # All heights below are converted to feet AGL (above ground), which is what jumpers use.
        _elevs = []
        if source == "openmeteo_ensemble":
            for _md in data["models"].values():
                try:
                    if _md and _md.get("elevation") is not None: _elevs.append(float(_md["elevation"]))
                except Exception:
                    pass
        elev_ft = (sum(_elevs) / len(_elevs)) * 3.28084 if _elevs else 0.0

        def gh(lvl):
            val = h.get(f"geopotential_height_{lvl}hPa", [None]*200)[hour]
            if val is None:
                return float(STD_HEIGHTS.get(lvl, 0))
            return val * 3.28084

        def tc_to_f(tc):
            return round(tc * 9/5 + 32) if tc is not None else None

        all_levels = [
            (gh(1000) - elev_ft, h["windspeed_1000hPa"][hour], h["winddirection_1000hPa"][hour], h.get("temperature_1000hPa", [None]*200)[hour]),
            (gh(975) - elev_ft,  h["windspeed_975hPa"][hour],  h["winddirection_975hPa"][hour],  h.get("temperature_975hPa",  [None]*200)[hour]),
            (gh(950) - elev_ft,  h["windspeed_950hPa"][hour],  h["winddirection_950hPa"][hour],  h.get("temperature_950hPa",  [None]*200)[hour]),
            (gh(925) - elev_ft,  h["windspeed_925hPa"][hour],  h["winddirection_925hPa"][hour],  h.get("temperature_925hPa",  [None]*200)[hour]),
            (gh(850) - elev_ft,  h["windspeed_850hPa"][hour],  h["winddirection_850hPa"][hour],  h.get("temperature_850hPa",  [None]*200)[hour]),
            (gh(700) - elev_ft,  h["windspeed_700hPa"][hour],  h["winddirection_700hPa"][hour],  h.get("temperature_700hPa",  [None]*200)[hour]),
            (gh(600) - elev_ft,  h["windspeed_600hPa"][hour],  h["winddirection_600hPa"][hour],  h.get("temperature_600hPa",  [None]*200)[hour]),
            (gh(500) - elev_ft,  h["windspeed_500hPa"][hour],  h["winddirection_500hPa"][hour],  h.get("temperature_500hPa",  [None]*200)[hour]),
        ]
        # Only keep pressure levels at least 300 ft above ground (altitudes are AGL now)
        min_alt_ft = 300
        pressure_levels = [(a, s, d, t) for a, s, d, t in all_levels
                           if a > min_alt_ft and s is not None and d is not None]
        # Safety: if filter removed everything, fall back to all valid levels
        if not pressure_levels:
            pressure_levels = [(a, s, d, t) for a, s, d, t in all_levels
                               if s is not None and d is not None and a > 0]

        # ── ENSEMBLE WEIGHTED AVERAGE ──
        # For each pressure level, get speed+direction from each model
        # Weight each model by how much it agrees with the other two
        # 800/750/650 only come from the models in EXTRA_LEVELS; a model without a level is skipped for it
        LEVELS = [1000, 975, 950, 925, 850, 800, 750, 700, 650, 600, 500]
        STD_H = {1000:364,975:820,950:1555,925:2500,850:4780,800:6394,750:8091,700:9843,650:11785,600:14108,500:18289}

        def angle_diff(a, b):
            """Shortest angular difference between two directions."""
            d = abs(a - b) % 360
            return d if d <= 180 else 360 - d

        def weighted_avg_wind(model_speeds, model_dirs):
            """Compute weighted average wind across models.
            Weight each model by inverse of its mean angular distance to others."""
            n = len(model_speeds)
            if n == 0: return 0, 0
            if n == 1: return model_speeds[0], model_dirs[0]
            # Compute disagreement of each model vs others
            disagreements = []
            for i in range(n):
                total_diff = sum(angle_diff(model_dirs[i], model_dirs[j])
                                 for j in range(n) if j != i)
                disagreements.append(total_diff + 0.1)  # avoid div/0
            # Weight = inverse of disagreement
            inv = [1.0/d for d in disagreements]
            total_inv = sum(inv)
            weights = [w/total_inv for w in inv]
            # Weighted speed
            avg_spd = sum(weights[i]*model_speeds[i] for i in range(n))
            # Weighted direction (circular)
            sin_sum = sum(weights[i]*math.sin(math.radians(model_dirs[i])) for i in range(n))
            cos_sum = sum(weights[i]*math.cos(math.radians(model_dirs[i])) for i in range(n))
            avg_dir = math.degrees(math.atan2(sin_sum, cos_sum)) % 360
            return avg_spd, avg_dir

        # Build ensemble pressure level base
        ensemble_base = []
        max_spd_pts = []  # (alt_ft, max_model_speed) at each pressure level
        ensemble_spreads = {}  # alt -> direction spread across models
        for lvl in LEVELS:
            m_spds, m_dirs = [], []
            alt_ft = None
            for mh in models_h.values():
                spd_arr = mh.get(f"windspeed_{lvl}hPa", [])
                dir_arr = mh.get(f"winddirection_{lvl}hPa", [])
                if hour >= len(spd_arr) or hour >= len(dir_arr):
                    continue  # this model doesn't have data for this hour
                spd = spd_arr[hour]
                dirn = dir_arr[hour]
                if spd is None or dirn is None: continue
                m_spds.append(spd); m_dirs.append(dirn)
            # level height: the first model that has it (only the base model fetches heights), else standard atmosphere
            for mh in models_h.values():
                v = (mh.get(f"geopotential_height_{lvl}hPa") or [None]*200)
                v = v[hour] if hour < len(v) else None
                if v is not None:
                    alt_ft = v*3.28084 - elev_ft
                    break
            else:
                alt_ft = float(STD_H.get(lvl, 0)) - elev_ft if m_spds else None
            if not m_spds or alt_ft is None: continue
            avg_spd, avg_dir = weighted_avg_wind(m_spds, m_dirs)
            ensemble_base.append((alt_ft, avg_spd, avg_dir))
            # Track max model speed at this pressure level altitude
            max_spd_pts.append((alt_ft, max(m_spds)))
            # Spread = max pairwise angular difference
            if len(m_dirs) > 1:
                spread = max(angle_diff(m_dirs[i], m_dirs[j])
                             for i in range(len(m_dirs))
                             for j in range(i+1, len(m_dirs)))
            else:
                spread = 0
            ensemble_spreads[int(alt_ft)] = spread

        # Filter below-ground
        ensemble_base = [(a,s,d) for a,s,d in ensemble_base if a > min_alt_ft]
        if not ensemble_base:
            ensemble_base = [(a,s,d) for a,s,d in ensemble_base if a > 0]

        # SFC: ensemble average of 10m+80m across models
        sfc_spds, sfc_dirs = [], []
        s10_l, d10_l, s80_l, d80_l = [], [], [], []
        for mh in models_h.values():
            s10_arr = mh.get("windspeed_10m",[])
            d10_arr = mh.get("winddirection_10m",[])
            if hour >= len(s10_arr) or hour >= len(d10_arr):
                continue
            s10 = s10_arr[hour]
            d10 = d10_arr[hour]
            s80 = (mh.get("windspeed_80m",[]) + [s10]*200)[hour] or s10
            d80 = (mh.get("winddirection_80m",[]) + [d10]*200)[hour] or d10
            if s10 is None or d10 is None: continue
            avg_spd_sfc = (s10 + s80) / 2
            r10 = math.radians(d10); r80 = math.radians(d80 or d10)
            sin_s = (math.sin(r10)*s10 + math.sin(r80)*s80)/(s10+s80+0.001)
            cos_s = (math.cos(r10)*s10 + math.cos(r80)*s80)/(s10+s80+0.001)
            s10_l.append(s10); d10_l.append(d10); s80_l.append(s80); d80_l.append(d80 or d10)
            sfc_spds.append(avg_spd_sfc)
            sfc_dirs.append(math.degrees(math.atan2(sin_s, cos_s)) % 360)
        surf_spd, surf_dir = weighted_avg_wind(sfc_spds, sfc_dirs)

        # Blend up from the surface: add the models' own 10 m (33 ft) and 80 m (262 ft) AGL winds
        # as profile points, so low altitudes interpolate from real near-ground data instead of
        # copying the lowest pressure level.
        if s10_l and s80_l:
            w10 = weighted_avg_wind(s10_l, d10_l)
            w80 = weighted_avg_wind(s80_l, d80_l)
            ensemble_base = sorted(
                [(33.0, w10[0], w10[1]), (262.0, w80[0], w80[1])] +
                [pt for pt in ensemble_base if pt[0] > 350],
                key=lambda x: x[0])

        result = {}
        # Use 2m temperature for surface display — much more accurate than pressure level temp
        temp2m = None
        for mh in models_h.values():
            t_arr = mh.get("temperature_2m", [])
            t = t_arr[hour] if hour < len(t_arr) else None
            if t is not None:
                temp2m = t
                break
        result[0] = {
            "speed":     round(surf_spd, 1),
            "direction": round(surf_dir % 360, 0),
            "arrow":     wind_arrow(surf_dir),
            "color":     color(surf_spd),
            "temp_f":    tc_to_f(temp2m) if temp2m is not None else (tc_to_f(pressure_levels[0][3]) if pressure_levels else None),
        }
        # Surface gusts (10 m) from the models that fetch them (the base model, GFS): the forecast fallback when
        # there's no METAR (no station, or a forecast hour). /data replaces it with the METAR's gust when it uses one.
        # GFS fetches it with its temperatures; HRRR, HRDPS and ICON in their extra-levels call (room left there,
        # so no extra API call); ECMWF in a gust-only call of its own. Shown = the models' average (GFS alone tends to run high).
        gusts = {}
        for mname, mh in models_h.items():
            g_arr = mh.get("wind_gusts_10m") or []
            if hour < len(g_arr) and g_arr[hour] is not None:
                gusts[mname] = float(g_arr[hour])
        if gusts:
            result[0]["gust"] = round(sum(gusts.values()) / len(gusts), 1)
            result[0]["gust_max"] = round(max(gusts.values()), 1)
            result[0]["gust_models"] = {k: round(v, 1) for k, v in gusts.items()}
            result[0]["gust_source"] = "models"

        # Compute confidence scores for canopy (0-3k) and freefall (4k-14k) layers
        def layer_confidence(low_ft, high_ft):
            """Return average spread in degrees across altitude layer.
            Frontend converts: 0-20° = High, 21-45° = Medium, 46°+ = Low"""
            spreads = []
            for alt_key, spread in ensemble_spreads.items():
                if low_ft <= alt_key <= high_ft:
                    spreads.append(spread)
            if not spreads: return 0
            return round(sum(spreads) / len(spreads), 1)

        n_models = len(models_h)
        canopy_spread   = layer_confidence(0,    3000)
        freefall_spread = layer_confidence(4000, 14000)
        # If fewer than 2 models, mark as N/A (spread=None)
        canopy_confidence   = canopy_spread   if n_models >= 2 else None
        freefall_confidence = freefall_spread if n_models >= 2 else None
        print(f"Ensemble spread: canopy={canopy_confidence}° ff={freefall_confidence}° ({n_models} models)")

        for alt in range(1000, 15000, 1000):
            speed, direction = interpolate(ensemble_base, alt)
            # Temperature from first available model
            temp_c = None
            for mh in models_h.values():
                for i in range(len(pressure_levels) - 1):
                    a0, _, _, t0 = pressure_levels[i]
                    a1, _, _, t1 = pressure_levels[i + 1]
                    if a0 <= alt <= a1 and t0 is not None and t1 is not None:
                        temp_c = t0 + (t1 - t0) * (alt - a0) / (a1 - a0)
                        break
                if temp_c is not None: break
            if temp_c is None and pressure_levels:
                temp_c = pressure_levels[0][3] if alt < pressure_levels[0][0] else pressure_levels[-1][3]
            result[alt] = {
                "speed":     round(speed, 1),
                "direction": round(direction % 360, 0),
                "arrow":     wind_arrow(direction),
                "color":     color(speed),
                "temp_f":    tc_to_f(temp_c),
            }

        # Add max_speed per altitude by interpolating max_spd_pts (same pressure levels as ensemble)
        max_spd_pts_sorted = sorted(max_spd_pts, key=lambda x: x[0])
        for alt in range(0, 15000, 1000):
            if alt not in result:
                continue
            if not max_spd_pts_sorted:
                result[alt]["max_speed"] = result[alt]["speed"]
                continue
            if alt <= max_spd_pts_sorted[0][0]:
                ms = max_spd_pts_sorted[0][1]
            elif alt >= max_spd_pts_sorted[-1][0]:
                ms = max_spd_pts_sorted[-1][1]
            else:
                ms = result[alt]["speed"]  # fallback
                for i in range(len(max_spd_pts_sorted)-1):
                    a0, s0 = max_spd_pts_sorted[i]
                    a1, s1 = max_spd_pts_sorted[i+1]
                    if a0 <= alt <= a1:
                        t = (alt - a0) / (a1 - a0)
                        ms = s0 + (s1 - s0) * t
                        break
            result[alt]["max_speed"] = round(max(ms, result[alt]["speed"]), 1)
        # SFC max_speed: highest of the models' own surface values (the same 10 m / 80 m mix
        # that makes up the SFC average), never lower than the average itself.
        if 0 in result:
            result[0]["max_speed"] = round(max(max(sfc_spds), result[0]["speed"]), 1) if sfc_spds else result[0]["speed"]
        # Build per-altitude spread map keyed by display altitude (1000ft increments)
        per_alt_spread = {}
        for alt in range(0, 15000, 1000):
            matching = [(k, v) for k, v in ensemble_spreads.items() if abs(k - alt) < 1500]
            if matching:
                closest = min(matching, key=lambda x: abs(x[0] - alt))
                per_alt_spread[alt] = round(closest[1], 1)
        return result, canopy_confidence, freefall_confidence, per_alt_spread


    except Exception as e:
        import traceback
        print(f"format_winds ERROR: {e}")
        traceback.print_exc()
        return {}


# =====================================================
# 🧠 VECTOR-AVERAGED LAYER WIND
# =====================================================

def avg_wind_display(winds, low, high):
    """Simple arithmetic average of speed and direction for displayed altitudes."""
    speeds = []
    sin_sum = 0.0
    cos_sum = 0.0
    for alt in sorted(winds.keys()):
        if low <= alt < high:
            w = winds[alt]
            spd = w["speed"]
            speeds.append(spd)
            r = math.radians(w["direction"])
            sin_sum += math.sin(r)
            cos_sum += math.cos(r)
    if not speeds:
        return 0, 0
    avg_speed = sum(speeds) / len(speeds)
    avg_dir = math.degrees(math.atan2(sin_sum, cos_sum)) % 360
    return avg_speed, avg_dir


def avg_wind_vector(winds, low, high):
    """True vector average of the wind at the displayed altitudes (every 1,000 ft), as (speed, FROM direction).
    Each layer counts as an arrow, so a strong layer pulls the direction more than a light one, and layers
    pointing different ways partly cancel. That's what a jumper actually drifts through in free fall."""
    n, x, y = 0, 0.0, 0.0
    for alt in sorted(winds.keys()):
        if low <= alt < high:
            w = winds[alt]
            r = math.radians(w["direction"])
            x += w["speed"] * math.sin(r)
            y += w["speed"] * math.cos(r)
            n += 1
    if not n:
        return 0, 0
    return math.hypot(x, y) / n, math.degrees(math.atan2(x, y)) % 360


# =====================================================
# 🚀 PHYSICS
# =====================================================

def canopy_data(wind_speed_kts, wind_dir):
    descent_time = 158  # Sabre3 150 @ 1.5WL: open 3000ft, land 500ft = 2500ft @ 950ft/min
    canopy_kts = 27  # Sabre3 150 @ 1.5WL trim airspeed
    canopy_ms = canopy_kts * 0.514444
    glide_radius = canopy_ms * descent_time
    wind_ms = wind_speed_kts * 0.514444
    wind_drift = wind_ms * descent_time
    return glide_radius, wind_drift, wind_dir


# =====================================================
# 🧭 MAGNETIC DECLINATION — World Magnetic Model 2025 (pygeomag, offline)
# Everything internal (forecast winds, METAR, ADS-B track, map bearings) is TRUE. The frontend shows and
# accepts magnetic numbers using this: magnetic = true − declination (east positive, west negative).
# =====================================================
_decl_cache = {}
_geomag = None


def magnetic_declination(lat, lon):
    """Degrees, east positive (New England ≈ −14). Rounded to 0.1°; cached per ~1 km."""
    global _geomag
    if lat is None or lon is None:
        return 0.0
    key = (round(lat, 2), round(lon, 2))
    if key not in _decl_cache:
        try:
            if _geomag is None:
                from pygeomag import GeoMag
                _geomag = GeoMag(coefficients_file="wmm/WMM_2025.COF")
            now = datetime.now(timezone.utc)
            year = now.year + (now.timetuple().tm_yday - 1) / 365.25
            _decl_cache[key] = round(_geomag.calculate(glat=lat, glon=lon, alt=0, time=year).d, 1)
        except Exception as e:
            print(f"Declination error: {e}")
            return 0.0
    return _decl_cache[key]


def freefall_distance(wind_speed_kts, wind_dir):
    seconds = 60
    wind_ms = wind_speed_kts * 0.514444
    return wind_ms * seconds


# =====================================================
# API
# =====================================================

@app.route("/debug")
def debug():
    lat = request.args.get("lat", 43.371169, type=float)
    lon = request.args.get("lon", -70.925974, type=float)

    # ── Pressure level fields ──
    pressure_fields = [
        "windspeed_10m","winddirection_10m",
        "windspeed_1000hPa","winddirection_1000hPa",
        "windspeed_975hPa","winddirection_975hPa",
        "windspeed_950hPa","winddirection_950hPa",
        "windspeed_925hPa","winddirection_925hPa",
        "windspeed_850hPa","winddirection_850hPa",
        "windspeed_700hPa","winddirection_700hPa",
        "windspeed_600hPa","winddirection_600hPa",
        "windspeed_500hPa","winddirection_500hPa",
        "geopotential_height_1000hPa","geopotential_height_975hPa",
        "geopotential_height_950hPa","geopotential_height_925hPa",
        "geopotential_height_850hPa","geopotential_height_700hPa",
        "geopotential_height_600hPa","geopotential_height_500hPa",
    ]
    # ── Altitude-based fields (metres AGL) ──
    # Open-Meteo altitude levels: 10,80,120,180m and then pressure-derived heights
    # The "wind_speed_Xm" variables are at fixed heights above ground
    alt_fields = [
        "windspeed_10m","winddirection_10m",
        "windspeed_80m","winddirection_80m",
        "windspeed_120m","winddirection_120m",
        "windspeed_180m","winddirection_180m",
    ]

    base_url = "https://api.open-meteo.com/v1/forecast"
    STD = {1000:364,975:820,950:1555,925:2500,850:4780,700:9843,600:14108,500:18289}

    def fetch_pressure(model):
        fields = ",".join(pressure_fields)
        url = (f"{base_url}?latitude={lat}&longitude={lon}"
               f"&hourly={fields}"
               f"&forecast_days=1&timezone=auto&wind_speed_unit=kn"
               + (f"&models={model}" if model else ""))
        try:
            r = requests.get(url, timeout=15, headers={"User-Agent": "MangoWindHub/1.0"})
            r.raise_for_status()
            h = r.json()["hourly"]
            def gh(lvl):
                v = h.get(f"geopotential_height_{lvl}hPa",[None]*5)[0]
                return v*3.28084 if v is not None else float(STD.get(lvl,0))
            return [
                ("10m",     33,       h["windspeed_10m"][0],     h["winddirection_10m"][0]),
                ("1000hPa", gh(1000), h["windspeed_1000hPa"][0], h["winddirection_1000hPa"][0]),
                ("975hPa",  gh(975),  h["windspeed_975hPa"][0],  h["winddirection_975hPa"][0]),
                ("950hPa",  gh(950),  h["windspeed_950hPa"][0],  h["winddirection_950hPa"][0]),
                ("925hPa",  gh(925),  h["windspeed_925hPa"][0],  h["winddirection_925hPa"][0]),
                ("850hPa",  gh(850),  h["windspeed_850hPa"][0],  h["winddirection_850hPa"][0]),
                ("700hPa",  gh(700),  h["windspeed_700hPa"][0],  h["winddirection_700hPa"][0]),
                ("600hPa",  gh(600),  h["windspeed_600hPa"][0],  h["winddirection_600hPa"][0]),
                ("500hPa",  gh(500),  h["windspeed_500hPa"][0],  h["winddirection_500hPa"][0]),
            ]
        except Exception as e:
            return [("Error", 0, None, str(e))]

    def fetch_altitude():
        # Altitude-based: 10m, 80m, 120m, 180m above ground
        # Also fetch pressure levels for comparison — these give heights in metres AGL
        fields = ",".join(alt_fields)
        url = (f"{base_url}?latitude={lat}&longitude={lon}"
               f"&hourly={fields}"
               f"&forecast_days=1&timezone=auto&wind_speed_unit=kn")
        try:
            r = requests.get(url, timeout=15, headers={"User-Agent": "MangoWindHub/1.0"})
            r.raise_for_status()
            h = r.json()["hourly"]
            return [
                ("10m AGL",   33,   h["windspeed_10m"][0],  h["winddirection_10m"][0]),
                ("80m AGL",   262,  h["windspeed_80m"][0],  h["winddirection_80m"][0]),
                ("120m AGL",  394,  h["windspeed_120m"][0], h["winddirection_120m"][0]),
                ("180m AGL",  591,  h["windspeed_180m"][0], h["winddirection_180m"][0]),
            ]
        except Exception as e:
            return [("Error", 0, None, str(e))]

    pressure_models = [("GFS", "gfs_seamless"), ("GFS+HRRR", "hrrr_conus"), ("RAP/GFS013", "ncep_gfs013"), ("ECMWF", "ecmwf_ifs025"), ("ICON", "icon_seamless")]
    pressure_results = {name: fetch_pressure(m) for name, m in pressure_models}
    alt_results = fetch_altitude()

    def make_rows(data):
        out = ""
        for name, alt_ft, spd, dirn in data:
            grey = "color:#555" if isinstance(alt_ft, (int,float)) and alt_ft > 14500 else ""
            spd_str = f"{spd:.1f} kt" if isinstance(spd, float) else (f"{spd} kt" if spd is not None else "None")
            dir_str = f"{dirn:.0f}°"  if isinstance(dirn, float) else (f"{dirn}°" if dirn is not None else "None")
            out += f'<tr style="{grey}"><td>{name}</td><td>{alt_ft:,.0f} ft</td><td>{spd_str}</td><td>{dir_str}</td></tr>'
        return out

    cols = ""
    for name, _ in pressure_models:
        cols += f'''<td style="vertical-align:top;padding-right:28px">
            <h3>{name}</h3>
            <table>
                <tr><th>Level</th><th>Alt MSL</th><th>Speed</th><th>Dir</th></tr>
                {make_rows(pressure_results[name])}
            </table></td>'''

    alt_col = f'''<td style="vertical-align:top;padding-right:28px">
        <h3 style="color:#ffaa00">ALT-BASED</h3>
        <table>
            <tr><th>Level</th><th>Alt AGL</th><th>Speed</th><th>Dir</th></tr>
            {make_rows(alt_results)}
        </table></td>'''

    return f"""<!DOCTYPE html><html><head><title>Model Comparison</title>
    <style>
        body{{font-family:monospace;background:#0d1520;color:#c8daea;padding:20px}}
        h2{{color:#00d4ff}} h3{{color:#39ff89;margin-bottom:6px}}
        table{{border-collapse:collapse}}
        th{{color:#00d4ff;text-align:left;padding:5px 10px;border-bottom:1px solid #1e3045}}
        td{{padding:5px 10px;border-bottom:1px solid #1e3045;white-space:nowrap}}
        .note{{color:#5a7a96;font-size:0.85rem;margin-top:8px}}
    </style></head><body>
    <h2>Wind Model Comparison — Hour 0</h2>
    <p class="note">lat={lat}, lon={lon} | SNE elev ≈ 315ft | grey = above 14,500ft MSL</p>
    <table><tr>{cols}{alt_col}</tr></table>
    </body></html>"""


# ── Online now: the open app checks in once a minute while it's on screen ──
ONLINE_WINDOW_S = 150
_online = {}          # device hash -> {"ts": epoch s, "dz": dz name or None, "name": email before @ or None}
_ping_names = {}      # session token hash -> (name or None, cache-until epoch s)


def _ping_name(now):
    """Signed-in user's name (part of the email before @) for the admin "who's online" list.
    Cached 10 min per session so a check-in every minute doesn't hit the database every time."""
    tok = request.cookies.get(SESSION_COOKIE)
    if not tok:
        return None
    key = _sha(tok)
    hit = _ping_names.get(key)
    if hit and hit[1] > now:
        return hit[0]
    try:
        user = current_user()
    except Exception as e:
        print(f"Ping user lookup error: {e}")
        user = None
    name = user["email"].split("@")[0] if user else None
    _ping_names[key] = (name, now + 600)
    return name


@app.route("/ping", methods=["POST"])
def ping():
    import hashlib as _h, time as _t
    visitor = request.cookies.get(VISITOR_COOKIE)
    if visitor and request.cookies.get(NOCOUNT_COOKIE) != "1":
        dz = (request.args.get("dz") or "").strip()
        now = _t.time()
        name = _ping_name(now)
        with _visit_lock:
            _online[_h.sha256(visitor.encode()).hexdigest()[:16]] = {"ts": now, "dz": dz if dz in DROPZONES else None,
                                                                     "name": name}
            for k in [k for k, v in _online.items() if now - v["ts"] > ONLINE_WINDOW_S]:
                del _online[k]
    return ("", 204)


def online_admin_html():
    """Admin-only list of who has the app open: signed-in users by the part of their email before @,
    everyone else as Guest. Never shown on the public /stats page."""
    import time as _t
    from html import escape
    now = _t.time()
    with _visit_lock:
        live = sorted((v for v in _online.values() if now - v["ts"] <= ONLINE_WINDOW_S), key=lambda v: -v["ts"])
    if not live:
        rows = "<tr><td colspan='3' style='padding:6px 8px;color:#5a7a96'>Nobody has the app open right now.</td></tr>"
    else:
        rows = "".join(
            f"<tr><td style='padding:4px 8px;color:{'#39ff89' if v.get('name') else '#c8daea'}'>"
            f"{escape(v['name']) if v.get('name') else 'Guest'}</td>"
            f"<td style='padding:4px 8px'>{escape(v['dz']) if v.get('dz') else '&mdash;'}</td>"
            f"<td style='padding:4px 8px;color:#5a7a96;white-space:nowrap'>{int(now - v['ts'])} s ago</td></tr>"
            for v in live)
    return (f"<h3 style='color:#39ff89'>&#x1F7E2; Who&rsquo;s online ({len(live)})</h3>"
            f"<table><tr><th>User</th><th>DZ</th><th>Seen</th></tr>{rows}</table>"
            "<p style='color:#5a7a96;font-size:0.8rem'>Apps open on screen in the last 2&frac12; min. Signed-in users by the "
            "part of their email before @; browsers marked not counted don&rsquo;t appear.</p>")


def online_now(now=None):
    """-> (total devices online, {dz: devices online there}); excluded (not-counted) browsers never appear."""
    import time as _t
    now = now or _t.time()
    with _visit_lock:
        live = [v for v in _online.values() if now - v["ts"] <= ONLINE_WINDOW_S]
    per_dz = {}
    for v in live:
        if v["dz"]:
            per_dz[v["dz"]] = per_dz.get(v["dz"], 0) + 1
    return len(live), per_dz


@app.route("/stats")
def stats():
    try:
        return stats_page()
    except Exception as e:
        import traceback
        return f"<pre style='color:red'>Stats error: {e}\n{traceback.format_exc()}</pre>", 500

def _local_when(ts, tz):
    """'Today 2:14 pm EDT' / 'Yesterday 5:02 pm EDT' / 'Sat Oct 17 4:10 pm EDT' in the DZ's time zone."""
    dt = datetime.fromtimestamp(ts, tz)
    today = datetime.now(tz).date()
    if dt.date() == today:
        day = "Today"
    elif (today - dt.date()).days == 1:
        day = "Yesterday"
    else:
        day = f"{dt.strftime('%a %b')} {dt.day}"
    return f"{day} {dt.strftime('%I:%M %p').lstrip('0').lower()} {dt.strftime('%Z')}"


def _nearest_dz(candidates, lat, lon):
    """Of the DZs a plane is saved at, the one closest to (lat, lon)."""
    known = [d for d in candidates if d in DROPZONES]
    if not known or lat is None or lon is None:
        return candidates[0] if candidates else None
    return min(known, key=lambda d: haversine_miles(lat, lon, DROPZONES[d][0], DROPZONES[d][1]))


def dz_flight_status(now=None):
    """Per DZ, from the track recorder and fetched trails:
    {dz: {"flying": [(tail, since_ts)], "last_end": ts or None, "last_tail": tail}}"""
    import time as _t
    now = now or _t.time()
    out = {}
    tail_dzs = {}
    for dz, lst in _tails_log.items():
        for t in lst:
            if t:
                tail_dzs.setdefault(t.upper(), []).append(dz)
    with _rec_lock:
        current = {t: list(p) for t, p in _rec_current.items()}
        last = dict(_rec_last)
    for tail, dzs in tail_dzs.items():
        cur = current.get(tail)
        if cur and now - cur[-1]["ts"] < REC_END_GAP_S:
            dz = _nearest_dz(dzs, cur[-1]["lat"], cur[-1]["lon"])
            out.setdefault(dz, {"flying": [], "last_end": None, "last_tail": None})["flying"].append((tail, cur[0]["ts"]))
        # latest finished flight: recorder or fetched trail, whichever ended later
        best = None
        for f in (last.get(tail), _adsb_trails.get(tail)):
            if f and f.get("flight_end") and f.get("points"):
                if not best or f["flight_end"] > best["flight_end"]:
                    best = f
        if best:
            p = best["points"][-1]
            dz = _nearest_dz(dzs, p.get("lat"), p.get("lon"))
            st = out.setdefault(dz, {"flying": [], "last_end": None, "last_tail": None})
            if not st["last_end"] or best["flight_end"] > st["last_end"]:
                st["last_end"], st["last_tail"] = best["flight_end"], tail
    return out


def stats_page():
    import time as _t
    from html import escape
    from datetime import timedelta as td
    now = _t.time()

    # Each DZ's "this week" is its own local Sunday..today
    dz_totals, dz_weekly = {}, {}
    for dz, days in _visit_log.items():
        today_local = datetime.now(dz_tz(dz)).date()
        days_since_sunday = (today_local.weekday() + 1) % 7
        week_start = today_local - td(days=days_since_sunday)
        this_week = [(week_start + td(days=i)).strftime("%Y-%m-%d") for i in range(days_since_sunday + 1)]
        dz_totals[dz] = sum(days.values())
        dz_weekly[dz] = sum(days.get(d, 0) for d in this_week)
    total_week = sum(dz_weekly.values())
    total_all = sum(dz_totals.values())

    flights = dz_flight_status(now)
    with _visit_lock:
        loads_1h = {dz: len([t for t in v.values() if now - t < 3600]) for dz, v in _recent_visits.items()}
    online_total, online_dz = online_now(now)

    # ── Active now: plane in the air, landed within the hour, or app loads in the last hour ──
    active = []
    for dz in set(flights) | {d for d, n in loads_1h.items() if n} | set(online_dz):
        f = flights.get(dz, {})
        flying = f.get("flying") or []
        landed_ago = (now - f["last_end"]) if f.get("last_end") else None
        recent_landing = landed_ago is not None and landed_ago < 3600
        n = loads_1h.get(dz, 0)
        on = online_dz.get(dz, 0)
        if not (flying or recent_landing or n or on):
            continue
        tz = dz_tz(dz)
        bits = []
        if flying:
            bits.append("<span style='color:#39ff89'>&#x2708;&#xFE0F; In the air: " + ", ".join(
                f"{escape(t)} (up {int((now - since) // 60)} min)" for t, since in flying) + "</span>")
        elif recent_landing:
            bits.append(f"<span style='color:#00d4ff'>&#x1F6EC; {escape(f['last_tail'])} landed {int(landed_ago // 60)} min ago</span>")
        if on:
            bits.append(f"<span style='color:#39ff89'>&#x1F7E2; {on} online now</span>")
        if n:
            bits.append(f"<span style='color:#ffaa00'>&#x1F440; {n} {'person' if n == 1 else 'people'} in the last hour</span>")
        rank = 0 if flying else 1 if recent_landing else 2 if on else 3
        local_now = datetime.now(tz)
        clock = f"{local_now.strftime('%I:%M %p').lstrip('0').lower()} {local_now.strftime('%Z')}"
        active.append((rank, -on, -n, dz, f"""<div class="act">
            <div style="display:flex;justify-content:space-between;gap:8px"><b>{escape(dz)}</b><span style="color:#5a7a96;white-space:nowrap">{clock}</span></div>
            <div style="margin-top:3px">{' &middot; '.join(bits)}</div></div>"""))
    active.sort()
    active_html = "".join(a[-1] for a in active) or "<p>No DZ is active right now: no saved plane in the air or landed in the last hour, and nobody using the app for a DZ in the last hour.</p>"

    dz_rows = ""
    max_week = max(dz_weekly.values(), default=0) or 1
    for dz in sorted(dz_totals, key=lambda x: dz_totals[x], reverse=True):
        week = dz_weekly.get(dz, 0)
        bar_w = int(week / max_week * 120)
        f = flights.get(dz, {})
        last = (f"<div class='lf'>Last flight: {_local_when(f['last_end'], dz_tz(dz))}</div>"
                if f.get("last_end") else "")
        dz_rows += f"""<tr>
            <td style='padding:6px 12px'>{escape(dz)}{last}</td>
            <td class='bar' style='padding:6px 12px'>
                <div style='background:#00d4ff;height:10px;width:{bar_w}px;border-radius:2px;display:inline-block'></div>
            </td>
            <td style='padding:6px 12px;color:#ffaa00;text-align:center'>{week}</td>
            <td style='padding:6px 12px;color:#00d4ff;text-align:center'>{dz_totals.get(dz, 0)}</td>
        </tr>"""

    return f"""<!DOCTYPE html><html><head><title>Mango Wind Hub — Stats</title>
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <meta http-equiv="refresh" content="60">
    <style>
        body{{font-family:'Barlow Condensed',sans-serif;background:#070b10;color:#c8daea;padding:16px;max-width:680px;margin:0 auto}}
        h2{{color:#00d4ff;font-size:1.6rem;letter-spacing:0.08em;text-transform:uppercase}}
        h3{{color:#ffaa00;font-size:1rem;letter-spacing:0.1em;text-transform:uppercase;margin:20px 0 8px}}
        table{{border-collapse:collapse;width:100%}}
        .lf{{color:#5a7a96;font-size:0.8rem;margin-top:2px}}
        @media (max-width:520px){{ .bar{{display:none}} th,td{{padding-left:6px!important;padding-right:6px!important}} }}
        th{{color:#5a7a96;text-align:left;padding:5px 12px;border-bottom:1px solid #1e3045;font-size:0.75rem;letter-spacing:0.1em;text-transform:uppercase;white-space:nowrap}}
        td{{border-bottom:1px solid #0d1520;font-size:0.9rem}}
        .stat{{display:inline-block;background:#0d1520;border:1px solid #1e3045;border-radius:8px;padding:12px 20px;margin:6px 6px 6px 0}}
        .stat .n{{font-size:2rem;color:#00d4ff;font-weight:bold;line-height:1}}
        .stat .l{{font-size:0.7rem;color:#5a7a96;text-transform:uppercase;letter-spacing:0.1em;margin-top:2px}}
        .act{{background:#0d1520;border:1px solid #1e3045;border-radius:8px;padding:10px 12px;margin:6px 0;font-size:0.95rem}}
        p{{color:#5a7a96;font-size:0.8rem;margin-top:4px}}
    </style>
    <link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@400;700&display=swap" rel="stylesheet">
    </head><body>
    <h2>Mango Wind Hub</h2>
    <p>Community usage stats &mdash; refreshes every minute. Times are each DZ&rsquo;s local time.</p>

    <div style="margin:16px 0">
        <div class="stat"><div class="n" style="color:#39ff89">{online_total}</div><div class="l">Online Now</div></div>
        <div class="stat"><div class="n">{len(active)}</div><div class="l">Active DZs</div></div>
        <div class="stat"><div class="n">{total_week}</div><div class="l">Visits This Week</div></div>
        <div class="stat"><div class="n">{total_all}</div><div class="l">All Time</div></div>
        <div class="stat"><div class="n">{len(dz_totals)}</div><div class="l">DZs Using It</div></div>
    </div>

    <h3>Active Now</h3>
    {active_html}

    <h3>Visits by Dropzone</h3>
    <table>
        <tr><th>Dropzone</th><th class="bar"></th><th style="text-align:center">This Week</th><th style="text-align:center">All Time</th></tr>
        {dz_rows}
    </table>
    <p style="margin-top:16px">A visit = one device opening a DZ on a given day (local time); reloading or coming back the same day doesn&rsquo;t add more. Counts before Oct 19, 2026 were every data load. Online Now = devices with the app open on screen in the last 2&frac12; minutes (excluding browsers marked not counted). &ldquo;This Week&rdquo; runs Sunday to today in each DZ&rsquo;s local time. Last Flight = when one of the DZ&rsquo;s saved planes last landed.</p>
    </body></html>"""


@app.route("/admin")
def admin():
    token = request.args.get("token", "")
    if not is_admin(token):
        return admin_denied()
    # ?count_me=0 stops counting this browser's visits on /stats (testing), ?count_me=1 undoes it
    count_me = request.args.get("count_me")
    resp = make_response(admin_page(token, count_me))
    if count_me == "0":
        resp.set_cookie(NOCOUNT_COOKIE, "1", max_age=5 * 365 * 86400, httponly=True, samesite="Lax",
                        secure=request.is_secure)
    elif count_me == "1":
        resp.delete_cookie(NOCOUNT_COOKIE)
    return resp


def memory_admin_html():
    r = memory_report(track=False)
    pct = round(100 * (r["rss_mb"] or 0) / 512)
    col = "#39ff89" if pct < 60 else "#ffaa00" if pct < 80 else "#ff4f4f"
    return (f"<h3>Server memory</h3><p style='color:#c8daea;font-size:0.85rem'><b style='color:{col}'>{r['rss_mb']} MB</b> of 512 MB "
            f"({pct}%) &middot; restarts itself above {MEM_RESTART_MB} MB &middot; cache {r['cache_entries']} entries &middot; "
            f"threads {r['threads']}</p>")


def admin_page(token, count_me=None):
    from html import escape as _html_escape
    from urllib.parse import quote
    excluded = (count_me == "0") or (count_me != "1" and request.cookies.get(NOCOUNT_COOKIE) == "1")
    tq = quote(token) if token else ""
    count_me_html = (
        f"<div style='background:#0d1520;border:1px solid #1e3045;border-radius:8px;padding:10px 12px;margin:10px 0'>"
        + (f"<b style='color:#39ff89'>This browser is not counted</b> in visit stats. "
           f"<a style='color:#00d4ff' href='/admin?{'token=' + tq + '&' if tq else ''}count_me=1'>Count it again</a>"
           if excluded else
           f"<b style='color:#ffaa00'>This browser is counted</b> in visit stats. "
           f"<a style='color:#00d4ff' href='/admin?{'token=' + tq + '&' if tq else ''}count_me=0'>Stop counting me</a> (for testing; do it once in each browser / phone you use)")
        + "</div>")

    from datetime import date, timedelta as td
    today = date.today()
    # Build last 7 days and last 30 days
    import pytz
    est = pytz.timezone("America/New_York")
    today_est = datetime.now(est).date()
    today = today_est
    days_since_sunday = (today_est.weekday() + 1) % 7
    week_start = today_est - td(days=days_since_sunday)
    this_week = [(week_start + td(days=i)).strftime("%Y-%m-%d") for i in range(days_since_sunday + 1)]
    last30 = [(today - td(days=i)).strftime("%Y-%m-%d") for i in range(29, -1, -1)]

    # Totals per DZ
    dz_totals = {}
    dz_weekly  = {}
    for dz, days in _visit_log.items():
        dz_totals[dz] = sum(days.values())
        dz_weekly[dz]  = sum(days.get(d, 0) for d in this_week)

    # Daily totals across all DZs (last 30 days)
    daily_totals = {d: sum(dzd.get(d, 0) for dzd in _visit_log.values()) for d in last30}

    # API usage for admin
    today_str_admin = today_est.strftime("%Y-%m-%d")
    today_api = _api_log.get(today_str_admin, {})
    total_api_today = sum(today_api.values())
    api_limit = 10000
    api_pct = round(total_api_today / api_limit * 100, 1)
    api_bar_w = min(int(total_api_today / api_limit * 300), 300)
    api_color = "#39ff89" if api_pct < 40 else "#ffaa00" if api_pct < 70 else "#ff4f4f"
    import pytz as _pytz2
    from datetime import datetime as _dt2
    api_hourly_rows = ""
    for h in range(24):
        cnt = today_api.get(str(h), 0)
        if cnt == 0: continue
        bar = int(cnt / max(today_api.values(), default=1) * 150)
        # Hours already stored in EST
        ampm = "am" if h < 12 else "pm"
        h12 = h % 12 or 12
        est_lbl = f"{h12}{ampm}"
        api_hourly_rows += f"<tr><td style='padding:2px 8px;color:#5a7a96'>{est_lbl}</td><td><div style='background:#00d4ff;height:10px;width:{bar}px;border-radius:2px;display:inline-block'></div></td><td style='padding:2px 8px;color:#c8daea'>{cnt}</td></tr>"

    # Build DZ rows
    dz_rows = ""
    for dz in sorted(dz_totals, key=lambda x: dz_totals[x], reverse=True):
        week_counts = "".join(
            f"<td style='text-align:center;padding:4px 8px'>{_visit_log.get(dz,{}).get(d,0) or ''}</td>"
            for d in this_week
        )
        dz_rows += f"""<tr>
            <td style='padding:4px 12px;white-space:nowrap'>{_html_escape(dz)}</td>
            {week_counts}
            <td style='text-align:center;padding:4px 8px;color:#ffaa00'>{dz_weekly.get(dz,0)}</td>
            <td style='text-align:center;padding:4px 8px;color:#00d4ff'>{dz_totals.get(dz,0)}</td>
        </tr>"""

    day_headers = "".join(f"<th style='padding:4px 8px'>{d[5:]}</th>" for d in this_week)

    # Daily chart (last 30 days sparkline as text bar)
    max_day = max(daily_totals.values()) or 1
    chart_rows = ""
    for d in last30:
        cnt = daily_totals[d]
        bar_w = int((cnt / max_day) * 200)
        chart_rows += f"""<tr>
            <td style='padding:2px 8px;color:#5a7a96;font-size:0.8rem'>{d[5:]}</td>
            <td><div style='background:#00d4ff;height:12px;width:{bar_w}px;border-radius:2px'></div></td>
            <td style='padding:2px 8px;color:#c8daea;font-size:0.8rem'>{cnt}</td>
        </tr>"""

    total_all = sum(dz_totals.values())
    total_week = sum(dz_weekly.values())

    return f"""<!DOCTYPE html><html><head><title>MWH Admin</title>
    {ADMIN_HEAD}
    <style>
        body{{font-family:monospace;background:#070b10;color:#c8daea;padding:16px;max-width:900px;margin:0 auto}}
        .tw{{overflow-x:auto;-webkit-overflow-scrolling:touch}}
        h2{{color:#00d4ff;margin-bottom:4px}} h3{{color:#ffaa00;margin:20px 0 8px}}
        table{{border-collapse:collapse}} th{{color:#00d4ff;text-align:left;padding:4px 8px;border-bottom:1px solid #1e3045}}
        td{{border-bottom:1px solid #0d1520}} .stat{{display:inline-block;background:#0d1520;border:1px solid #1e3045;border-radius:8px;padding:12px 20px;margin:6px}}
        .stat .n{{font-size:2rem;color:#00d4ff;font-weight:bold}} .stat .l{{font-size:0.75rem;color:#5a7a96;text-transform:uppercase}}
    </style></head><body>
    <h2>Mango Wind Hub — Admin</h2>
    {ADMIN_NAV}
    {count_me_html}
    {online_admin_html()}
    {memory_admin_html()}
    <p style="color:#5a7a96;font-size:0.8rem">Visit = one device opening a DZ per local day (from Oct 19, 2026; earlier = every data load at hour 0)</p>

    <div style="margin:16px 0">
        <div class="stat"><div class="n">{total_week}</div><div class="l">This Week</div></div>
        <div class="stat"><div class="n">{total_all}</div><div class="l">All Time</div></div>
        <div class="stat"><div class="n">{len(dz_totals)}</div><div class="l">Active DZs</div></div>
    </div>

    <h3>Open-Meteo API Usage Today</h3>
    <p style="color:#5a7a96;font-size:0.8rem">Limit: {api_limit} calls/day &nbsp;|&nbsp; Used: {total_api_today} ({api_pct}%)</p>
    <div style="background:#1e3045;border-radius:4px;height:16px;width:300px;max-width:100%;margin:8px 0">
        <div style="background:{api_color};height:16px;width:{api_bar_w}px;border-radius:4px;transition:width 0.3s"></div>
    </div>
    <table style="margin-top:8px">{api_hourly_rows}</table>

    <h3>Visits by Dropzone (last 7 days)</h3>
    <div class="tw"><table>
        <tr><th>Dropzone</th>{day_headers}<th style='color:#ffaa00'>7-Day</th><th style='color:#00d4ff'>All Time</th></tr>
        {dz_rows}
    </table></div>

    <h3>Daily Visits (last 30 days)</h3>
    <div class="tw"><table>{chart_rows}</table></div>

    </body></html>"""


@app.route("/plane")
def plane():
    tail = request.args.get("tail", "").upper().strip()
    if not tail:
        return jsonify({"error": "tail number required"}), 400
    try:
        url = f"https://adsb-proxy.vercel.app/api/plane?tail={tail}"
        r = requests.get(url, timeout=8,
                        headers={"User-Agent": "MangoWindHub/1.0 skydiving-plane-tracker"})
        if not r.ok:
            return jsonify({"error": f"ADS-B error {r.status_code}"}), 502
        # Vercel proxy returns normalized format — pass through directly
        return jsonify(r.json())
    except Exception as e:
        print(f"Plane tracker error: {e}")
        return jsonify({"error": str(e)}), 500



# ── PENDING DROPZONE HELPERS ──

def load_pending_dzs():
    pending = []
    try:
        if not os.path.exists(PENDING_DZ_FILE):
            return pending
        with open(PENDING_DZ_FILE, "r", encoding="utf-8") as f:
            import json as _json
            for line in f:
                line = line.strip()
                if line:
                    try: pending.append(_json.loads(line))
                    except: pass
    except: pass
    return pending

def save_pending_dzs(pending):
    import json as _json
    try:
        _pd = os.path.dirname(PENDING_DZ_FILE)
        if _pd: os.makedirs(_pd, exist_ok=True)
        with open(PENDING_DZ_FILE, "w", encoding="utf-8") as f:
            for entry in pending:
                f.write(_json.dumps(entry) + "\n")
    except Exception as e:
        print(f"save_pending_dzs error: {e}")

def _prune_alias_submissions():
    """Drop review-list entries for the removed duplicate DZ names (DZ_ALIASES), so 'Save Edits' on one
    can't add the duplicate back to the DZ list."""
    pending = load_pending_dzs()
    keep = [p for p in pending if p.get("name") not in DZ_ALIASES]
    if len(keep) != len(pending):
        save_pending_dzs(keep)
        print(f"Removed {len(pending) - len(keep)} duplicate-name dropzone submission(s) from the admin review list")

_prune_alias_submissions()


def load_user_dz_lines():
    """Return raw lines from user_dropzones.txt."""
    try:
        if not os.path.exists(USER_DZ_FILE):
            return []
        with open(USER_DZ_FILE, "r", encoding="utf-8") as f:
            return f.readlines()
    except Exception:
        return []

def notify_discord(name, lat, lon, icao, submission_id):
    if not DISCORD_WEBHOOK:
        return
    try:
        admin_url = "https://mango-winds.onrender.com/admin/dropzones" + (f"?token={ADMIN_TOKEN}" if ADMIN_TOKEN else "")
        msg = {"embeds": [{"title": "✈️ New Dropzone Added (Live)", "color": 0x00d4ff,
            "fields": [
                {"name": "Name", "value": name, "inline": False},
                {"name": "Latitude", "value": str(lat), "inline": True},
                {"name": "Longitude", "value": str(lon), "inline": True},
                {"name": "METAR", "value": icao or "Not provided", "inline": True},
                {"name": "ID", "value": submission_id, "inline": True},
            ],
            "description": f"This DZ is already live. [👉 Edit or Remove]({admin_url})",
            "footer": {"text": "Mango Wind Hub"}}]}
        requests.post(DISCORD_WEBHOOK, json=msg, timeout=5)
    except Exception as e:
        print(f"Discord notify error: {e}")

def github_get_dz_file():
    """Fetch current Dropzone list.txt from GitHub. Returns (content_str, sha) or raises."""
    import base64
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GH_DZ_FILE}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json"}
    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()
    data = r.json()
    content = base64.b64decode(data["content"]).decode("utf-8")
    return content, data["sha"]


def github_commit_dz_file(new_content, sha, commit_message):
    """Push updated Dropzone list.txt back to GitHub. Returns True on success."""
    import base64
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GH_DZ_FILE}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github+json",
               "Content-Type": "application/json"}
    payload = {
        "message": commit_message,
        "content": base64.b64encode(new_content.encode("utf-8")).decode("ascii"),
        "sha": sha,
        "branch": "main"
    }
    r = requests.put(url, headers=headers, json=payload, timeout=15)
    r.raise_for_status()
    return True


@app.route("/add_dropzone", methods=["POST"])
def add_dropzone():
    import uuid
    data = request.get_json(force=True) or {}
    name = str(data.get("name", "")).strip()
    city = str(data.get("city", "")).strip()
    try:
        lat = float(data.get("lat"))
        lon = float(data.get("lon"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid latitude or longitude."}), 400
    icao = str(data.get("icao", "")).strip().upper() or None

    if not name:
        return jsonify({"error": "Dropzone name is required."}), 400
    if not city:
        return jsonify({"error": "City, State/Country is required."}), 400
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return jsonify({"error": "Coordinates out of range."}), 400

    # Build the full display name with city, e.g. "Skydive Awesome (Pepperell, MA)"
    full_name = f"{name} ({city})"

    for existing_name, vals in DROPZONES.items():
        dist = haversine_miles(lat, lon, vals[0], vals[1])
        if dist <= 10:
            return jsonify({"error": f"Too close to an existing dropzone: {existing_name} ({dist:.1f} mi away). It may already be listed!"}), 409

    submission_id = str(uuid.uuid4())[:8]

    # Persist to GitHub (survives redeploys) and update runtime dict
    if GITHUB_TOKEN:
        try:
            content, sha = github_get_dz_file()
            new_line = f"{full_name}: {lat},{lon},{icao or ''}\n"
            new_content = content.rstrip("\n") + "\n" + new_line
            github_commit_dz_file(
                new_content, sha,
                f"Add dropzone: {full_name} (submitted via web form, id={submission_id})"
            )
        except Exception as e:
            return jsonify({"error": f"Could not save dropzone to GitHub: {e}"}), 500
    else:
        # Fallback: write to local file (ephemeral on Render free tier)
        try:
            _ud = os.path.dirname(USER_DZ_FILE)
            if _ud: os.makedirs(_ud, exist_ok=True)
            with open(USER_DZ_FILE, "a", encoding="utf-8") as f:
                f.write(f"{full_name}: {lat},{lon},{icao or ''}\n")
        except Exception as e:
            return jsonify({"error": f"Could not save dropzone: {e}"}), 500

    DROPZONES[full_name] = (lat, lon, icao)

    # Also track in the review list so admin can edit/remove
    entry = {"id": submission_id, "name": full_name, "lat": lat, "lon": lon, "icao": icao or ""}
    pending = load_pending_dzs()
    pending.append(entry)
    save_pending_dzs(pending)

    # Notify Discord
    notify_discord(full_name, lat, lon, icao, submission_id)

    return jsonify({"ok": True, "name": full_name, "lat": lat, "lon": lon, "icao": icao,
                    "message": f"{full_name} has been added! It's now available for everyone."})


@app.route("/admin/dropzones")
def admin_dropzones():
    token = request.args.get("token", "")
    if not is_admin(token):
        return admin_denied()
    from html import escape as _e
    pending = load_pending_dzs()
    rows = ""
    for p in pending:
        rows += f"""<tr>
            <form method="POST" action="/admin/dropzones/action?token={ADMIN_TOKEN}">
                <input type="hidden" name="id" value="{_e(str(p['id']), quote=True)}">
                <td><input name="name" value="{_e(str(p['name']), quote=True)}" style="width:220px;background:#1a2535;color:#c8daea;border:1px solid #2a3f55;border-radius:4px;padding:4px 8px;font-family:monospace"></td>
                <td><input name="lat" value="{_e(str(p['lat']), quote=True)}" style="width:90px;background:#1a2535;color:#c8daea;border:1px solid #2a3f55;border-radius:4px;padding:4px 8px;font-family:monospace"></td>
                <td><input name="lon" value="{_e(str(p['lon']), quote=True)}" style="width:100px;background:#1a2535;color:#c8daea;border:1px solid #2a3f55;border-radius:4px;padding:4px 8px;font-family:monospace"></td>
                <td><input name="icao" value="{_e(str(p.get('icao') or ''), quote=True)}" style="width:70px;background:#1a2535;color:#c8daea;border:1px solid #2a3f55;border-radius:4px;padding:4px 8px;font-family:monospace;text-transform:uppercase"></td>
                <td>
                    <button name="action" value="approve" style="background:#39ff89;color:#070b10;border:none;border-radius:4px;padding:6px 14px;cursor:pointer;font-weight:700;margin-right:6px">✓ Save Edits</button>
                    <button name="action" value="reject" style="background:#ff4f4f;color:#fff;border:none;border-radius:4px;padding:6px 14px;cursor:pointer;font-weight:700">✕ Remove</button>
                </td>
            </form>
        </tr>"""
    if not pending:
        rows = '<tr><td colspan="5" style="text-align:center;padding:24px;color:#5a7a96">No user submissions yet</td></tr>'
    from html import escape as _esc
    html = f"""<!DOCTYPE html><html><head><title>MWH Admin — Dropzones</title>
{ADMIN_HEAD}
<style>body{{background:#070b10;color:#c8daea;font-family:monospace,sans-serif;padding:16px;max-width:1000px;margin:0 auto}}
.tw{{overflow-x:auto;-webkit-overflow-scrolling:touch}}
h1{{color:#00d4ff;letter-spacing:.1em;font-size:1.4rem;margin-bottom:24px}}
table{{border-collapse:collapse;width:100%}}th{{color:#5a7a96;font-size:.72rem;letter-spacing:.14em;text-transform:uppercase;padding:8px 12px;text-align:left;border-bottom:1px solid #1a2535}}
td{{padding:10px 12px;border-bottom:1px solid #1a2535;vertical-align:middle}}
.msg{{background:#1a2535;border-left:3px solid #39ff89;padding:12px 16px;border-radius:4px;margin-bottom:16px;color:#39ff89}}
.err{{background:#1a2535;border-left:3px solid #ff4f4f;padding:12px 16px;border-radius:4px;margin-bottom:16px;color:#ff4f4f}}</style></head>
<body>{ADMIN_NAV}<h1>🛫 Mango Wind Hub — Dropzone Review</h1><p style="color:#5a7a96;font-size:.85rem;margin-top:-16px;margin-bottom:20px">All submissions are live. Edit fields and save, or remove entirely.</p>
{"".join(f'<div class="msg">{_esc(m)}</div>' for m in request.args.getlist("msg"))}
{"".join(f'<div class="err">{_esc(e)}</div>' for e in request.args.getlist("err"))}
<div class="tw"><table><thead><tr><th>Name</th><th>Lat</th><th>Lon</th><th>METAR</th><th>Action</th></tr></thead>
<tbody>{rows}</tbody></table></div></body></html>"""
    return html


@app.route("/admin/dropzones/action", methods=["POST"])
def admin_dropzone_action():
    from urllib.parse import quote
    token = request.args.get("token", "")
    if not is_admin(token):
        return "Unauthorized", 403
    sub_id = request.form.get("id", "").strip()
    action = request.form.get("action", "")
    name   = request.form.get("name", "").strip()
    icao   = request.form.get("icao", "").strip().upper() or None
    try:
        lat = float(request.form.get("lat"))
        lon = float(request.form.get("lon"))
    except (TypeError, ValueError):
        return redirect(f"/admin/dropzones?token={ADMIN_TOKEN}&err=Invalid+coordinates")

    pending = load_pending_dzs()
    new_pending = [p for p in pending if p["id"] != sub_id]

    original = next((p for p in pending if p["id"] == sub_id), None)
    original_name = original["name"] if original else name

    if action == "approve":
        # Save edits — update GitHub Dropzone list.txt replacing the original entry
        try:
            if GITHUB_TOKEN:
                content, sha = github_get_dz_file()
                lines = content.splitlines(keepends=True)
                new_lines = []
                replaced = False
                for line in lines:
                    parsed = parse_dz_line(line)
                    if parsed and parsed[0] == original_name:
                        new_lines.append(f"{name}: {lat},{lon},{icao or ''}\n")
                        replaced = True
                    else:
                        new_lines.append(line)
                if not replaced:
                    new_lines.append(f"{name}: {lat},{lon},{icao or ''}\n")
                github_commit_dz_file(
                    "".join(new_lines), sha,
                    f"Admin edit dropzone: {original_name} → {name} (id={sub_id})"
                )
            else:
                # Fallback: local file
                existing = load_user_dz_lines()
                new_lines = []
                replaced = False
                for line in existing:
                    parsed = parse_dz_line(line)
                    if parsed and parsed[0] == original_name:
                        new_lines.append(f"{name}: {lat},{lon},{icao or ''}\n")
                        replaced = True
                    else:
                        new_lines.append(line)
                if not replaced:
                    new_lines.append(f"{name}: {lat},{lon},{icao or ''}\n")
                _ud2 = os.path.dirname(USER_DZ_FILE)
                if _ud2: os.makedirs(_ud2, exist_ok=True)
                with open(USER_DZ_FILE, "w", encoding="utf-8") as f:
                    f.writelines(new_lines)
            if original_name in DROPZONES and original_name != name:
                del DROPZONES[original_name]
            DROPZONES[name] = (lat, lon, icao)
        except Exception as e:
            return redirect(f"/admin/dropzones?token={ADMIN_TOKEN}&err={quote(str(e))}")
        # Update pending record with new values
        for p in new_pending:
            if p["id"] == sub_id:
                p.update({"name": name, "lat": lat, "lon": lon, "icao": icao or ""})
        new_pending_with_updated = new_pending + ([{"id": sub_id, "name": name, "lat": lat, "lon": lon, "icao": icao or ""}] if sub_id not in [p["id"] for p in new_pending] else [])
        save_pending_dzs(new_pending_with_updated)
        return redirect(f"/admin/dropzones?token={ADMIN_TOKEN}&msg={quote(name + ' updated!')}")
    else:
        # Remove — delete from GitHub Dropzone list.txt and runtime
        try:
            if GITHUB_TOKEN:
                content, sha = github_get_dz_file()
                lines = content.splitlines(keepends=True)
                new_lines = [l for l in lines if not (parse_dz_line(l) and parse_dz_line(l)[0] == original_name)]
                github_commit_dz_file(
                    "".join(new_lines), sha,
                    f"Admin remove dropzone: {original_name} (id={sub_id})"
                )
            else:
                existing = load_user_dz_lines()
                new_lines = [l for l in existing if not (parse_dz_line(l) and parse_dz_line(l)[0] == original_name)]
                with open(USER_DZ_FILE, "w", encoding="utf-8") as f:
                    f.writelines(new_lines)
            if original_name in DROPZONES:
                del DROPZONES[original_name]
        except Exception as e:
            return redirect(f"/admin/dropzones?token={ADMIN_TOKEN}&err={quote(str(e))}")
        save_pending_dzs(new_pending)
        return redirect(f"/admin/dropzones?token={ADMIN_TOKEN}&msg={quote(original_name + ' removed.')}") 


@app.route("/plane/trace")
def plane_trace():
    """Fetch recent flight trace history for an aircraft by ICAO hex."""
    icao = request.args.get("icao", "").lower().strip()
    if not icao:
        return jsonify({"error": "icao required"}), 400
    try:
        # ADS-B Exchange trace API returns recent track history
        url = f"https://adsb-proxy.vercel.app/api/plane?icao={icao}&trace=1"
        r = requests.get(url, timeout=12,
                        headers={"User-Agent": "MangoWindHub/1.0 skydiving-plane-tracker"})
        if not r.ok:
            return jsonify({"error": f"Trace error {r.status_code}"}), 502
        # Vercel proxy returns normalized format — pass through directly
        return jsonify(r.json())
    except Exception as e:
        print(f"Plane trace error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/tails", methods=["GET", "POST", "DELETE"])
def tails():
    if request.method == "DELETE":
        # Remove a plane from a DZ's saved list (and its cached ADS-B trail if no other DZ uses it)
        data = request.get_json(silent=True) or {}
        dz_name = (data.get("dz") or request.args.get("dz", "")).strip()
        tail = (data.get("tail") or request.args.get("tail", "")).strip().upper()
        if not dz_name or not tail:
            return jsonify({"error": "dz and tail required"}), 400
        _tails_log[dz_name] = [t for t in _tails_log.get(dz_name, []) if t.upper() != tail]
        save_tails(dz_name)
        still_used = any(tail in [x.upper() for x in lst] for lst in _tails_log.values())
        entry = _adsb_trails.get(tail)
        if entry and not still_used and entry.get("dz") in (dz_name, None):
            _adsb_trails.pop(tail, None)
            save_adsb_trails()
        return jsonify({"status": "removed", "tails": _tails_log[dz_name]})

    if request.method == "GET":
        dz_name = request.args.get("dz", "")
        return jsonify(_tails_log.get(dz_name, []))

    # POST — record a tail number for a DZ
    data = request.json
    dz_name = data.get("dz", "").strip()
    tail = re.sub(r"\s+", "", data.get("tail", "")).upper()
    if re.fullmatch(r"[0-9][0-9A-Z]{0,4}", tail):
        tail = "N" + tail          # US tail typed without the N (same rule as the page's normTail)
    if not dz_name or not tail:
        return jsonify({"error": "dz and tail required"}), 400
    if not re.fullmatch(r"[A-Z0-9-]{2,10}", tail):
        return jsonify({"error": "not a tail number"}), 400

    tails = _tails_log.get(dz_name, [])
    # Move to front if already exists, otherwise prepend
    if tail in tails:
        tails.remove(tail)
    tails.insert(0, tail)
    # Keep max 10 per DZ
    _tails_log[dz_name] = tails[:10]
    save_tails(dz_name)
    return jsonify({"status": "saved", "tails": _tails_log[dz_name]})


@app.route("/lastload", methods=["GET", "POST"])
def lastload():
    if request.method == "GET":
        dz_name = request.args.get("dz", "")
        if dz_name and dz_name in _lastload_log:
            return jsonify(_lastload_log[dz_name])
        return jsonify({})

    # POST — save a last load trail
    data = request.json
    dz_name = data.get("dz", "").strip()
    if not dz_name:
        return jsonify({"error": "dz required"}), 400
    trail = data.get("trail", [])
    if len(trail) < 2:
        return jsonify({"error": "trail too short"}), 400
    # Downsample trail to max 200 points to keep payload small
    step = max(1, len(trail) // 200)
    trail_sampled = trail[::step]
    _lastload_log[dz_name] = {
        "trail":          trail_sampled,
        "jumprun_start":  data.get("jumprun_start"),
        "jumprun_end":    data.get("jumprun_end"),
        "jumprun_coords": data.get("jumprun_coords"),
        "tail":           data.get("tail", ""),
        "timestamp":      datetime.now(timezone.utc).isoformat(),
    }
    save_lastload(dz_name)
    return jsonify({"status": "saved"})


@app.route("/models")
def models_debug():
    """Hidden read-only view: each model's own surface/low-level winds (not the blended values).
    /models?lat=..&lon=..&hour=0 — admin only (signed-in admin account, or ?token= set in the env)"""
    token = request.args.get("token", "")
    if not is_admin(token):
        return jsonify({"error": "unauthorized"}), 403
    lat = request.args.get("lat", 43.371169, type=float)
    lon = request.args.get("lon", -70.925974, type=float)
    hour_offset = request.args.get("hour", 0, type=int)
    now_utc = datetime.now(timezone.utc)
    app_hour = now_utc.hour + hour_offset           # what /data uses as the array index
    hour = app_hour
    raw = fetch_forecast(lat, lon, hour_offset)
    if not raw or "models" not in raw:
        return jsonify({"error": "no forecast data"}), 503
    # Diagnostics: are the hourly arrays UTC-indexed (as /data assumes) or local-time-indexed?
    diag = {}
    true_idx = None
    for mname, md in raw["models"].items():
        times = ((md or {}).get("hourly") or {}).get("time", [])
        off = (md or {}).get("utc_offset_seconds")
        tidx = None
        if times and off is not None:
            target = now_utc.replace(minute=0, second=0, microsecond=0) + timedelta(hours=hour_offset)
            for i, t in enumerate(times):
                try:
                    tu = datetime.strptime(t, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc) - timedelta(seconds=off)
                except Exception:
                    continue
                if tu == target:
                    tidx = i; break
        diag[mname] = {"timezone": (md or {}).get("timezone"), "utc_offset_seconds": off,
                       "time_first": times[0] if times else None,
                       "time_at_app_index": times[app_hour] if app_hour < len(times) else None,
                       "true_index_for_now": tidx,
                       "time_at_true_index": times[tidx] if tidx is not None else None}
        if true_idx is None: true_idx = tidx
    if request.args.get("idx", "app") == "true" and true_idx is not None:
        hour = true_idx
    STD_H = {1000: 364, 975: 820, 950: 1555, 925: 2500, 850: 4780, 800: 6394, 750: 8091, 700: 9843, 650: 11785, 600: 14108}
    out = {}
    valid = None
    for mname, md in raw["models"].items():
        h = (md or {}).get("hourly", {})
        times = h.get("time", [])
        if valid is None and hour < len(times):
            valid = times[hour]
        def val(key):
            arr = h.get(key, [])
            return arr[hour] if hour < len(arr) else None
        row = {"10m": {"speed": val("windspeed_10m"), "dir": val("winddirection_10m")},
               "80m": {"speed": val("windspeed_80m"), "dir": val("winddirection_80m")}}
        for lvl in (1000, 975, 950, 925, 850, 800, 750, 700, 650, 600):
            if val(f"windspeed_{lvl}hPa") is None:
                continue   # level not provided by this model
            g = val(f"geopotential_height_{lvl}hPa")
            row[f"{lvl}hPa"] = {
                "alt_ft_msl": round(g * 3.28084) if g is not None else STD_H[lvl],
                "speed": val(f"windspeed_{lvl}hPa"), "dir": val(f"winddirection_{lvl}hPa")}
        out[mname] = row
    return jsonify({"lat": lat, "lon": lon, "valid_time_label": valid, "hour_index_used": hour, "app_hour_index": app_hour,
                    "now_utc": now_utc.strftime("%Y-%m-%dT%H:%M"), "diagnostics": diag, "hour_offset": hour_offset,
                    "units": "speed in knots, direction in degrees (wind from)",
                    "models": out})


_last_clear = [0.0]


@app.route("/clearcache")
def clearcache():
    """The app's ↺ button: open to everyone (its old token was in the page source anyway), but at most
    once a minute so it can't be used to burn the Open-Meteo quota."""
    import time as _t
    if _t.time() - _last_clear[0] < 60:
        return jsonify({"status": "recently cleared"})
    _last_clear[0] = _t.time()
    # Expire instead of delete: the next load refetches, but the old forecast stays as the fallback if
    # Open-Meteo rate-limits (deleting it turned a refresh at a bad moment into "Could not fetch forecast").
    # Anything fetched in the last 10 min is left alone: models update hourly at most, so refetching it
    # only spends ~17 calls.
    now = datetime.now(timezone.utc)
    n = 0
    for v in list(_forecast_cache.values()):
        fetched = v["expires"] - CACHE_TTL
        if fetched < now - timedelta(minutes=10) and v["expires"] > now:
            v["expires"] = now - timedelta(seconds=1)
            n += 1
    return jsonify({"status": "cache cleared", "expired": n})


def fetch_cloud_data(lat, lon):
    """Fetch cloud/precip data from GFS only — separate cached call, 1.0 API cost."""
    cloud_key = ("cloud", round(lat,3), round(lon,3))
    now = datetime.now(timezone.utc)
    cached = _aligned_cache_entry(cloud_key, now)   # read at index now.hour + offset: lined up with today
    if cached and cached["expires"] > now:
        return cached["data"]
    try:
        api_key = _om_api_key()
        fields = OM_CLOUD_FIELDS
        url = om_cloud_url(lat, lon)   # free first
        paid_url = (f"https://customer-api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&hourly={fields}"
                    f"&forecast_days=5&timezone=GMT&models=gfs_seamless&apikey={api_key}") if api_key else None
        free_out = _om_free_out() or (paid_url and _om_free_exhausted_day[0] == datetime.now(timezone.utc).date())
        if free_out and not paid_url:
            return cached["data"] if cached else None   # rate-limited / allowance gone: stale or nothing, no call
        with _om_sem:
            r = requests.get(paid_url if free_out else url, timeout=10, headers={"User-Agent": "MangoWindHub/1.0 skydiving-wind-tool"})
        if r.status_code == 429 and not free_out:
            _om_note_daily_limit(r)
            if paid_url:
                with _om_sem:
                    r = requests.get(paid_url, timeout=10, headers={"User-Agent": "MangoWindHub/1.0 skydiving-wind-tool"})
            else:
                import time as _t
                _om_backoff_until[0] = _t.time() + OM_BACKOFF_S
        if not r.ok and "customer-api" in (getattr(r, "url", "") or ""):
            _om_note_paid_failure(r)
        if not r.ok:
            print(f"Cloud fetch {r.status_code}{' (paid)' if (free_out or paid_url) else ''}: {r.text[:150]}")
        if r.ok:
            data = r.json()
            _forecast_cache[cloud_key] = {"data": data, "expires": now + CACHE_TTL}
            record_api_call(1)
            save_cache_to_disk()
            return data
    except Exception as e:
        print(f"Cloud fetch error: {e}")
    return None


def build_cloud_forecast(raw, current_hour):
    """Extract cloud cover, precip, visibility for now plus the next 4 hours, hourly."""
    try:
        if not raw or raw.get("source") != "openmeteo_ensemble":
            return None
        # Use GFS for cloud data — best calibrated for US locations
        models = raw.get("models", {})
        if not models:
            return None
        # Prefer GFS, fall back to first available
        gfs_data = models.get("gfs_seamless") or models.get("gfs")
        model_data = gfs_data or list(models.values())[0]
        mh = model_data.get("hourly", {})
        # Cloud fields may have been fetched separately — check if present
        if not mh.get("cloudcover"):
            return None

        def safe_get(field, idx, default=None):
            arr = mh.get(field, [])
            return arr[idx] if idx < len(arr) else default

        blocks = []
        for offset in range(0, 5):  # now and each of the next 4 hours
            h = current_hour + offset
            if h >= len(mh.get("cloudcover", [])):
                break  # past the end of the forecast: don't invent 'Clear' blocks
            cl  = safe_get("cloudcover_low",  h, 0)
            cm  = safe_get("cloudcover_mid",  h, 0)
            ch  = safe_get("cloudcover_high", h, 0)
            cc  = safe_get("cloudcover",      h, 0)
            pp  = safe_get("precipitation_probability", h, 0)
            vis = safe_get("visibility",      h)
            temp= safe_get("temperature_2m",  h)
            dew = safe_get("dewpoint_2m",     h)

            # Estimate cloud base from surface temp/dewpoint spread
            # LCL approximation: base (ft) ≈ (T - Td) * 400
            cloud_base_ft = None
            if temp is not None and dew is not None and cc and cc > 20:
                spread = temp - dew
                cloud_base_ft = max(0, round(spread * 400 / 100) * 100)

            # Sky condition label
            if cc is None: cc = 0
            if cc < 13:   sky = "Clear"
            elif cc < 38: sky = "Few"
            elif cc < 63: sky = "Partly Cloudy"
            elif cc < 88: sky = "Mostly Cloudy"
            else:          sky = "Cloudy"

            blocks.append({
                "offset_h":  offset,
                "sky":       sky,
                "cover":     round(cc) if cc else 0,
                "low":       round(cl) if cl else 0,
                "mid":       round(cm) if cm else 0,
                "high":      round(ch) if ch else 0,
                "precip":    round(pp) if pp else 0,
                "vis_mi":    round(vis / 1609.34, 1) if vis else None,
                "base_ft":   cloud_base_ft,
            })
        return blocks
    except Exception as e:
        print(f"Cloud forecast error: {e}")
        return None


@app.route("/data")
def data():
    lat = request.args.get("lat", type=float)
    lon = request.args.get("lon", type=float)
    hour_offset = request.args.get("hour", 0, type=int)

    if lat is None or lon is None:
        return jsonify({"error": "lat and lon are required"}), 400

    # Find the current UTC hour index — Open-Meteo arrays start at midnight UTC
    # hour=0 from frontend means "current time", not array index 0
    now_utc = datetime.now(timezone.utc)
    current_hour_index = now_utc.hour
    hour = current_hour_index + hour_offset

    # Get ICAO for this DZ if available — frontend can override with ?icao= for custom DZs
    icao = request.args.get("icao", "").strip() or None
    if not icao:
        for dz_vals in DROPZONES.values():
            if len(dz_vals) > 2 and abs(dz_vals[0]-lat) < 0.01 and abs(dz_vals[1]-lon) < 0.01:
                icao = dz_vals[2]
                break

    # Record visit — find DZ name from coords
    dz_name = "Unknown"
    for name, coords in DROPZONES.items():
        if abs(coords[0]-lat) < 0.01 and abs(coords[1]-lon) < 0.01:
            dz_name = name
            break
    if hour_offset == 0:  # only count current-hour loads, not forecast scrolling
        visitor = request.cookies.get(VISITOR_COOKIE)
        # no cookie = not a browser that loaded the page (curl, bots, the prewarm) -> not counted
        if visitor and request.cookies.get(NOCOUNT_COOKIE) != "1":
            record_visit(dz_name, visitor)

    # Forecast, METAR and cloud data come from three different services — fetch them at the same time
    with ThreadPoolExecutor(max_workers=3) as dex:
        f_raw = dex.submit(fetch_forecast, lat, lon, hour_offset)
        f_metar = dex.submit(fetch_metar, icao) if (icao and hour_offset == 0) else None
        f_cloud = dex.submit(fetch_cloud_data, lat, lon)
        raw = f_raw.result()
        metar = f_metar.result() if f_metar else None
        cloud_raw = f_cloud.result()
    return _data_response(raw, metar, cloud_raw, lat, lon, hour, hour_offset, icao, client_plan=True)


# Phone fallback: when the server couldn't get the forecast (Render's shared IPs used up Open-Meteo's free
# allowance), /data's 503 carries a client_fetch plan; the page fetches those free-API URLs itself and posts
# the raw responses here. They're cleaned (clean_client_om) and used ONLY for this request: never cached or
# served to anyone else, so nobody can feed made-up winds to other jumpers.
CLIENT_OM_MAX_BYTES = 3 * 1024 * 1024


@app.route("/data/client", methods=["POST"])
def data_client():
    if (request.content_length or 0) > CLIENT_OM_MAX_BYTES:
        return jsonify({"error": "forecast data too large"}), 413
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "bad request"}), 400
    try:
        lat, lon = float(body.get("lat")), float(body.get("lon"))
        hour_offset = int(body.get("hour", 0))
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 <= hour_offset <= 96):
            raise ValueError("bad location or hour")
        now = datetime.now(timezone.utc)
        wanted = om_ensemble_models(hour_offset)
        posted = body.get("models")
        if not isinstance(posted, dict):
            raise ValueError("no models")
        models = {}
        for m in wanted:   # fixed order, base model first: format_winds reads temps/heights from it
            parts = posted.get(m)
            if not isinstance(parts, list) or not parts or len(parts) > 6:
                continue
            merged = None
            for part in parts:
                c = clean_client_om(part, lat, lon, now)
                if merged is None:
                    merged = c
                else:
                    if c["hourly"]["time"] != merged["hourly"]["time"]:
                        raise ValueError(f"{m}: time axes differ")
                    merged["hourly"].update(c["hourly"])
            models[m] = merged
        if not models:
            raise ValueError("no usable models")
        cloud_raw = clean_client_om(body["cloud"], lat, lon, now) if isinstance(body.get("cloud"), dict) else None
    except (ValueError, TypeError, KeyError) as e:
        print(f"/data/client rejected: {e}")
        return jsonify({"error": f"Phone forecast data rejected: {e}"}), 400
    icao = (str(body.get("icao") or "").strip()[:8]) or None
    if not icao:
        for dz_vals in DROPZONES.values():
            if len(dz_vals) > 2 and abs(dz_vals[0]-lat) < 0.01 and abs(dz_vals[1]-lon) < 0.01:
                icao = dz_vals[2]
                break
    metar = fetch_metar(icao) if (icao and hour_offset == 0) else None
    print(f"/data/client: forecast fetched by the page, {len(models)} models {list(models)}")
    raw = {"source": "openmeteo_ensemble", "models": models}
    return _data_response(raw, metar, cloud_raw, lat, lon, now.hour + hour_offset, hour_offset, icao, client_plan=False)


def _data_response(raw, metar, cloud_raw, lat, lon, hour, hour_offset, icao, client_plan):
    fw_result = format_winds(raw, hour, lat, lon)
    if isinstance(fw_result, tuple) and len(fw_result) == 4:
        winds, canopy_confidence, freefall_confidence, winds_spread_out = fw_result
    elif isinstance(fw_result, tuple):
        winds, canopy_confidence, freefall_confidence = fw_result
        winds_spread_out = {}
    else:
        winds = fw_result
        canopy_confidence = freefall_confidence = None
        winds_spread_out = {}

    # Override SFC with live METAR for current conditions
    # If METAR returns calm (0kt) fall back to Open-Meteo lowest level
    if hour_offset == 0 and icao and winds:
        if metar:
            metar_spd = round(metar["wspd"], 1)
            # max_speed = highest of METAR and any model surface speed
            model_sfc_max = winds[0].get("max_speed", metar_spd)
            sfc_max = round(max(metar_spd, model_sfc_max), 1)
            # Calm or variable observation: no usable METAR direction, so keep the models'
            # weighted-average surface direction (same blend as every other altitude)
            calm = bool(metar.get("vrb")) or metar_spd < 1
            sfc_dir = winds[0].get("direction", 0) if calm else metar["wdir"]
            winds[0] = {
                "speed":     metar_spd,
                "max_speed": sfc_max,
                "direction": round(sfc_dir % 360, 0),
                "arrow":     wind_arrow(sfc_dir),
                "color":     color(metar_spd),
                "temp_f":    round(metar["temp"] * 9/5 + 32) if metar["temp"] is not None else winds[0].get("temp_f"),
                "calm":      calm,
                "dir_source": "models" if calm else "metar",
                # the station's gust (None = no gusts reported); the models' forecast gust kept for reference
                "gust":      metar.get("gust"),
                "gust_source": "metar",
                "model_gust": winds[0].get("gust"),
                "gust_models": winds[0].get("gust_models"),
            }
            print(f"SFC: using METAR {icao} {metar['wspd']}kt/{metar['wdir']}°{' G' + str(metar.get('gust')) if metar.get('gust') else ''} temp={metar.get('temp')}°C")
        else:
            print(f"SFC: METAR unavailable, using Open-Meteo surface")

    if not winds:
        print(f"ERROR: winds empty for lat={lat} lon={lon} hour={hour}")
        # Check if rate limited
        error_msg = "Could not fetch forecast. Try again in 60 seconds."
        # Check Render logs for 429 hint — if api_log today is near limit show specific message
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        today_calls = sum(_api_log.get(today_str, {}).values())
        if today_calls >= 9000:
            error_msg = "Daily weather data limit reached. Service will resume at midnight UTC. Sorry for the inconvenience!"
        body = {"error": error_msg}
        if client_plan:
            # the page can fetch the forecast itself (its own IP has its own free allowance): see /data/client
            body["client_fetch"] = om_client_plan(lat, lon, hour_offset)
        resp = jsonify(body)
        resp.headers["Cache-Control"] = "no-store"
        return resp, 503

    canopy_speed, canopy_dir = avg_wind_display(winds, 0, 3001)
    free_speed, free_dir = avg_wind_vector(winds, 4000, 14001)   # 4k-14k average wind vector: free-fall drift
    # Jump run heading: into the 0-6k average wind vector, the wind that shapes where canopies can fly
    # (covers high openings); drift still comes from the free-fall winds above
    jr_speed, jr_dir = avg_wind_vector(winds, 0, 6001)

    time_label = ""
    try:
        source = raw.get("source", "openmeteo") if raw else "openmeteo"
        if source == "schulze":
            vt = raw["data"].get("validtime", "")
            if vt:
                time_label = f"Valid at {vt}:00Z (local)"
        elif source in ("openmeteo", "openmeteo_ensemble"):
            # Get times from first available model
            h_data = raw.get("data") or (list(raw.get("models",{}).values())[0] if raw.get("models") else None)
            if h_data:
                times = h_data.get("hourly", {}).get("time", [])
                if hour < len(times):
                    # Convert UTC time to Eastern time for display
                    import pytz
                    est = pytz.timezone("America/New_York")
                    utc_time = datetime.strptime(times[hour], "%Y-%m-%dT%H:%M")
                    utc_time = utc_time.replace(tzinfo=timezone.utc)
                    est_time = utc_time.astimezone(est)
                    tz_abbr = est_time.strftime("%Z")  # EST or EDT
                    time_label = est_time.strftime(f"%Y-%m-%d %H:%M ({tz_abbr})")
    except Exception:
        pass

    # Build model status for frontend display
    all_possible_models = ["gfs_seamless", "icon_seamless", "hrrr_conus", "hrdps", "ecmwf_ifs025"]
    models_loaded = {}
    if raw and raw.get("source") == "openmeteo_ensemble":
        loaded = set(raw.get("models", {}).keys())
        for m in all_possible_models:
            models_loaded[m] = m in loaded
    elif raw:
        for m in all_possible_models:
            models_loaded[m] = (m == "gfs_seamless")

    response = jsonify({
        "declination": magnetic_declination(lat, lon),
        "winds": winds,
        "canopy_confidence":   canopy_confidence,
        "freefall_confidence": freefall_confidence,
        "models_loaded": models_loaded,
        "canopy": {
            "speed": canopy_speed,
            "direction": canopy_dir,
            "glide_radius": canopy_data(canopy_speed, canopy_dir)[0],
            "wind_drift": canopy_data(canopy_speed, canopy_dir)[1],
            "wind_dir": canopy_dir,
        },
        "freefall": {
            "speed": free_speed,
            "direction": (free_dir + 180) % 360,
            "distance": freefall_distance(free_speed, free_dir),
        },
        "jumprun_wind": {"speed": round(jr_speed, 1), "direction": round(jr_dir, 1)},   # FROM; 0-6k vector average
        "wind_14k": {
            "speed": winds.get(14000, {}).get("speed", 0),
            "direction": winds.get(14000, {}).get("direction", 0),
        },
        "time_label": time_label,
        "metar": build_metar_info(icao, metar) if (icao and hour_offset == 0) else None,
        "winds_spread": winds_spread_out,
        "clouds": build_cloud_forecast(
            {"source":"openmeteo_ensemble","models":{"gfs_seamless": cloud_raw or {}}},
            hour  # now + slider offset, so the cloud forecast follows the time slider
        ),
    })
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# =====================================================
# ✈️ ADS-B TRAIL FETCHER
# =====================================================

import threading as _threading
_adsb_fetch_lock = _threading.Lock()   # one ADS-B fetch at a time (hourly poller or manual)


def fetch_adsb_trails_now(dz_filter=None, blocking=True, tails_filter=None):
    """Run one ADS-B fetch. Returns the summary dict, or None if another fetch is
    already running and blocking=False."""
    if not _adsb_fetch_lock.acquire(blocking=blocking):
        return None
    try:
        return _fetch_adsb_trails_impl(dz_filter, tails_filter)
    finally:
        _adsb_fetch_lock.release()


def _fetch_adsb_trails_impl(dz_filter=None, tails_filter=None):
    """Fetch the most recent flight's trail for every tail number registered across all DZs
    (or just one DZ with dz_filter, or just some planes with tails_filter).
    Hits the adsb-proxy Vercel endpoint (?tail=N12345&trail=1).
    Results are stored in _adsb_trails keyed by tail.
    Always the latest *finished* flight: if a plane is flying now, the load before this one.
    Returns {"saved": {tail: point_count}, "empty": [tails with no data], "errors": [tails that failed],
             "flying": [tails in the air right now]}."""
    summary = {"saved": {}, "empty": [], "errors": [], "flying": []}
    # Build a flat list of (tail, dz_name) pairs across all DZs
    wanted = {t.upper() for t in tails_filter} if tails_filter else None
    pairs = []
    for dz_name, tails_list in _tails_log.items():
        if dz_filter and dz_name != dz_filter:
            continue
        for tail in tails_list:
            if tail and (wanted is None or tail.upper() in wanted):
                pairs.append((tail.upper(), dz_name))

    if not pairs:
        print("ADS-B poller: no tail numbers registered")
        return summary

    print(f"ADS-B poller: fetching {len(pairs)} tail(s): {[p[0] for p in pairs]}")
    fetched_at = datetime.now(timezone.utc).isoformat()
    new_trails = {}

    for tail, dz_name in pairs:
        if tail in new_trails:
            continue  # already fetched (same tail on multiple DZs)
        try:
            data, failed = {}, False
            try:
                url = f"https://adsb-proxy.vercel.app/api/plane?tail={tail}&trail=1&completed=1"
                r = requests.get(url, timeout=15,
                                 headers={"User-Agent": "MangoWindHub/1.0 adsb-trail-poller"})
                if r.ok:
                    data = r.json()
                else:
                    print(f"ADS-B poller: {tail} → HTTP {r.status_code}")
                    failed = True
            except Exception as e:
                print(f"ADS-B poller: {tail} proxy error: {e}")
                failed = True
            if data.get("trail_errors"):
                print(f"ADS-B poller: {tail} trail sources failed: {data['trail_errors']}")
            # Proxy returns: {tail, icao24, found, trail: [{lat,lon,alt,ts}, ...] (latest flight),
            #                 last_seen, flight_start, flight_end, max_alt, flights_total, ...}
            trail_pts = data.get("trail", [])
            with _rec_lock:
                rec_flying = tail in _rec_current
            flying = bool(data.get("flying_now")) or rec_flying
            if flying:
                summary["flying"].append(tail)
            # Fallback: our own recording from live positions — used when the proxy has no trail,
            # or when the recorded flight is a newer load than the proxy's (its data can lag)
            rec = recorded_flight(tail)
            if rec and (len(trail_pts) <= 1 or rec["flight_start"] > (data.get("flight_end") or 0)):
                print(f"ADS-B poller: {tail} → using recorded track ({len(rec['points'])} points)")
                data = {**data, **{k: rec[k] for k in ("flight_start", "flight_end", "max_alt", "last_seen")},
                        "trail": rec["points"], "flights_total": None, "trail_source": "recorded"}
                trail_pts = rec["points"]
            if not trail_pts and data.get("lat") is not None and not flying:
                # No trail but live position — wrap it, unless it's FR24's search hit (rounded to
                # ~0.1°, alt 0: not a real fix) or it would replace a real stored trail
                prev = _adsb_trails.get(tail) or {}
                if data.get("source") != "fr24-search" and len(prev.get("points") or []) <= 1:
                    trail_pts = [{"lat": data.get("lat"), "lon": data.get("lon"),
                                   "alt": data.get("alt"), "ts": data.get("timestamp")}]
            if trail_pts:
                new_trails[tail] = {
                    "dz": dz_name,
                    "icao24": data.get("icao24", ""),
                    "points": trail_pts,   # [{lat, lon, alt, ts}, ...] latest flight only
                    "fetched_at": fetched_at,
                    # when the plane was actually last seen (epoch s) — fetched_at is only when WE asked
                    "last_seen": data.get("last_seen") or trail_pts[-1].get("ts"),
                    "flight_start": data.get("flight_start"),
                    "flight_end": data.get("flight_end"),
                    "max_alt": data.get("max_alt"),
                    "flights_total": data.get("flights_total"),
                    "source": data.get("trail_source") or data.get("source"),
                }
                print(f"ADS-B poller: {tail} → {len(trail_pts)} points")
                summary["saved"][tail] = len(trail_pts)
            elif failed:
                summary["errors"].append(tail)
            else:
                print(f"ADS-B poller: {tail} → no position data")
                summary["empty"].append(tail)
        except Exception as e:
            print(f"ADS-B poller: {tail} error: {e}")
            summary["errors"].append(tail)

    if new_trails:
        _adsb_trails.update(new_trails)
        save_adsb_trails()
        print(f"ADS-B poller: saved {len(new_trails)} trail(s)")
    return summary


def _adsb_poll_loop():
    """Background thread: poll ADS-B data every 60 minutes."""
    import time
    # Initial fetch after a short delay so app is fully up
    time.sleep(30)
    while True:
        try:
            fetch_adsb_trails_now()
        except Exception as e:
            print(f"ADS-B poll loop error: {e}")
        time.sleep(3600)  # 1 hour


# Start background ADS-B poller (only in gunicorn/production, not pytest)
import threading as _threading
_adsb_thread = _threading.Thread(target=_adsb_poll_loop, daemon=True, name="adsb-poller")
_adsb_thread.start()
print("ADS-B background poller started")


# =====================================================
# 🛰️ TRACK RECORDER — fallback trails built from live positions
# Polls adsb.lol's live API (adsb.fi if it errors) for every saved plane: every 15 s while
# airborne, every 60 s otherwise. Takeoff → touchdown becomes a flight; each plane's latest
# flight is kept (recorded_tracks.json) and used when the proxy can't supply a trail.
# =====================================================
REC_AIR_S, REC_IDLE_S = 15, 60
REC_END_GAP_S = 600          # no airborne fix for this long ends a flight (landed out of coverage)
REC_FAST_KT = 40             # jump planes never fly slower than this; slower = on the ground
REC_FIX_MAX_AGE_S = 60       # a position older than this (feeds keep a plane's last fix for a while) isn't "now"
_rec_lock = _threading.Lock()
_rec_current = {}            # tail -> [points] of the flight in progress
_rec_next = {}               # tail -> epoch s of the next check
_rec_last = {}               # tail -> {"points", "flight_start", "flight_end", "max_alt", "last_seen"}

try:
    if os.path.exists(RECORDED_TRACKS_FILE):
        with open(RECORDED_TRACKS_FILE) as f:
            _rec_last = json.load(f)
except Exception as e:
    print(f"Recorded tracks load error: {e}")


def _save_recorded(tail):
    if DB_OK:
        return _store_put("recorded_tracks", tail, _rec_last.get(tail))
    try:
        tmp = RECORDED_TRACKS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_rec_last, f)
        os.replace(tmp, RECORDED_TRACKS_FILE)
    except Exception as e:
        print(f"Recorded tracks save error: {e}")


def _flight_summary(pts):
    alts = [p["alt"] for p in pts]
    return {"points": pts, "flight_start": pts[0]["ts"], "flight_end": pts[-1]["ts"],
            "max_alt": max(alts), "last_seen": pts[-1]["ts"]}


def _rec_finalize(tail):
    """Close the flight in progress; keep it only if it looks like a real flight."""
    pts = _rec_current.pop(tail, None)
    if not pts:
        return
    alts = [p["alt"] for p in pts]
    if len(pts) >= 8 and pts[-1]["ts"] - pts[0]["ts"] >= 120 and max(alts) - min(alts) >= 400:
        _rec_last[tail] = _flight_summary(pts)
        _save_recorded(tail)
        print(f"Recorder: {tail} flight saved ({len(pts)} points, max {int(max(alts))} ft)")


def recorded_flight(tail):
    """Latest finished recorded flight for a tail (a flight in progress is never returned)."""
    with _rec_lock:
        return _rec_last.get(tail)


def _live_fix(tail):
    """-> aircraft dict with a position, None if not seen, or "error" if no source answered."""
    for url in (f"https://api.adsb.lol/v2/registration/{tail}",
                f"https://opendata.adsb.fi/api/v2/registration/{tail}"):
        try:
            r = requests.get(url, timeout=8, headers={"User-Agent": "MangoWindHub/1.0 track-recorder"})
            if not r.ok:
                continue
            d = r.json()
            return next((a for a in (d.get("ac") or d.get("aircraft") or []) if a.get("lat") is not None), None)
        except Exception:
            continue
    return "error"


def _rec_tick(now):
    tails = sorted({t.upper() for lst in _tails_log.values() for t in lst if t})
    for tail in tails:
        if now < _rec_next.get(tail, 0):
            continue
        seen_before = tail in _rec_next     # first check after a restart: a plane already flying isn't a takeoff
        ac = _live_fix(tail)
        with _rec_lock:
            cur = _rec_current.get(tail)
            if isinstance(ac, dict) and (ac.get("seen_pos") or ac.get("seen") or 0) > REC_FIX_MAX_AGE_S:
                ac = None           # stale fix: the feed still lists the plane but hasn't heard it for a while
            last_done = (_rec_last.get(tail) or {}).get("flight_end") or 0
            if isinstance(ac, dict):
                alt_baro = ac.get("alt_baro")
                gs = ac.get("gs") or 0
                airborne = alt_baro != "ground" and gs >= REC_FAST_KT
                ts = now - (ac.get("seen_pos") or ac.get("seen") or 0)
                pt = {"lat": ac["lat"], "lon": ac["lon"], "ts": round(ts, 1),
                      "alt": 0 if alt_baro == "ground" else (alt_baro or ac.get("alt_geom") or 0)}
                if airborne:
                    if cur and ts - cur[-1]["ts"] > REC_END_GAP_S:
                        _rec_finalize(tail)
                        cur = None
                    if not cur and ts <= last_done:
                        pass        # a fix from the flight we already closed (e.g. the backup feed's old copy)
                    elif not cur:
                        cur = _rec_current[tail] = []
                        if seen_before:
                            notify_airborne(tail, pt["alt"], ts)
                    if cur is not None and (not cur or ts > cur[-1]["ts"]):
                        cur.append(pt)
                elif cur:
                    if ts > cur[-1]["ts"]:
                        cur.append(pt)       # touchdown
                    _rec_finalize(tail)
            elif cur and now - cur[-1]["ts"] > REC_END_GAP_S:
                _rec_finalize(tail)
            _rec_next[tail] = now + (REC_AIR_S if tail in _rec_current else REC_IDLE_S)


def _rec_loop():
    import time
    time.sleep(10)
    while True:
        try:
            _rec_tick(time.time())
        except Exception as e:
            print(f"Recorder error: {e}")
        time.sleep(5)


# =====================================================
# 🧠 MEMORY WATCH — prod climbed in steps to Render's 512 MB limit during the day (Oct 27) and was
# force-restarted; nothing reproduced it offline. Every MEM_CHECK_S: hand freed memory back to the OS
# (malloc_trim undoes glibc fragmentation from the many short-lived fetch threads), log one line with
# memory, cache sizes and the object types that grew most, and if memory is still over MEM_RESTART_MB,
# restart the worker cleanly (gunicorn starts a new one in seconds) before Render kills it at 512 MB.
# =====================================================
MEM_CHECK_S = int(os.environ.get("MEM_CHECK_S", "120"))     # memory/restart check (Nov 11: +300 MB within an hour)
MEM_REPORT_EVERY = 5                                          # full object census + leak report every 5th check (10 min)
MEM_RESTART_MB = int(os.environ.get("MEM_RESTART_MB", "430"))
_mem_last_types = {}


def _rss_mb():
    try:
        with open("/proc/self/status") as f:
            return int(f.read().split("VmRSS:")[1].split()[0]) // 1024
    except Exception:
        return None


def _malloc_trim():
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
        return True
    except Exception:
        return False


def memory_report(top=8, track=True):
    """One-line summary for the logs and /admin: memory, caches, threads, fastest-growing object types
    (growth since the previous tracked report; the /admin view doesn't move that baseline)."""
    import gc, collections
    global _mem_last_types
    counts = collections.Counter(type(o).__name__ for o in gc.get_objects())
    grew = sorted(((n, c - _mem_last_types.get(n, 0)) for n, c in counts.items()), key=lambda x: -x[1])[:top]
    if track:
        _mem_last_types = dict(counts)
    with _rec_lock:
        rec_pts = sum(len(v) for v in _rec_current.values())
    return {"rss_mb": _rss_mb(), "cache_entries": len(_forecast_cache), "model_locks": len(_model_locks),
            "metar_cache": len(_metar_cache), "adsb_trails": len(_adsb_trails), "rec_points": rec_pts,
            "online": len(_online), "threads": _threading.active_count(), "gc_objects": sum(counts.values()),
            "grew": [f"{n} +{d}" for n, d in grew if d > 0]}


def leaked_traceback_report(top=6):
    """Prod logs showed tracebacks/frames (+ urllib3 pool parts: OrderedDict, deque, RLock) growing ~400 per
    10 min: exceptions kept alive somewhere. Name where they come from (innermost frame in our code, and where
    raised) and what holds the exception objects, so the next log says what to fix."""
    import gc, collections, types
    gc.collect()
    tbs = [o for o in gc.get_objects() if isinstance(o, types.TracebackType)]
    origin, holders = collections.Counter(), collections.Counter()
    for tb in tbs[:2000]:
        ours, last = None, None
        t = tb
        while t is not None:
            co = t.tb_frame.f_code
            last = f"{os.path.basename(co.co_filename)}:{t.tb_lineno} {co.co_name}"
            if co.co_filename.endswith("mangowinds.py"):
                ours = f"{co.co_name}:{t.tb_lineno}"
            t = t.tb_next
        origin[f"{ours or '?'} <- {last}"] += 1
    for tb in tbs[:20]:
        for ref in gc.get_referrers(tb):
            if isinstance(ref, BaseException):
                for h in gc.get_referrers(ref):
                    if h is not tbs:
                        holders[type(h).__name__ + (f" {getattr(h, 'f_code', None).co_name}" if hasattr(h, "f_code") else "")] += 1
    del tbs
    return (f"{sum(origin.values())} tracebacks alive | from: "
            + "; ".join(f"{k} x{n}" for k, n in origin.most_common(top))
            + " | held by: " + (", ".join(f"{k} x{n}" for k, n in holders.most_common(top)) or "-"))


def _mem_loop():
    import time, signal
    n = 0
    while True:
        time.sleep(MEM_CHECK_S)
        n += 1
        try:
            before = _rss_mb()
            _malloc_trim()
            if n % MEM_REPORT_EVERY == 0:
                r = memory_report()
                print(f"Memory: {before} MB -> {r['rss_mb']} MB after trim | cache {r['cache_entries']} | locks {r['model_locks']} "
                      f"| trails {r['adsb_trails']} | rec pts {r['rec_points']} | threads {r['threads']} | objects {r['gc_objects']} "
                      f"| grew: {', '.join(r['grew']) or '-'}")
                print("Memory leak check: " + leaked_traceback_report())
            else:
                r = {"rss_mb": _rss_mb()}
            if r["rss_mb"] and r["rss_mb"] > MEM_RESTART_MB and "gunicorn" in sys.modules:
                print(f"Memory: {r['rss_mb']} MB is over {MEM_RESTART_MB} MB — restarting this worker cleanly before Render's 512 MB kill")
                try:
                    print("Memory leak check (before restart): " + leaked_traceback_report())
                except Exception as e:
                    print(f"Memory leak check error: {e}")
                os.kill(os.getpid(), signal.SIGTERM)   # gunicorn: graceful worker exit, the master starts a fresh one
                return
        except Exception as e:
            print(f"Memory check error: {e}")


if MEM_CHECK_S > 0:
    _threading.Thread(target=_mem_loop, daemon=True, name="memory-watch").start()


if os.environ.get("TRACK_RECORDER", "1") != "0":
    _threading.Thread(target=_rec_loop, daemon=True, name="track-recorder").start()
    print("Track recorder started")


@app.route("/adsb_trails")
def adsb_trails_endpoint():
    """Return cached ADS-B trail data for all registered planes.
    Optional ?dz=<name> to filter by dropzone, ?tail=<tail> to filter by tail."""
    dz_filter   = request.args.get("dz", "").strip()
    tail_filter = request.args.get("tail", "").strip().upper()
    summary_only = request.args.get("summary", "") in ("1", "true")   # no points: for list / status checks

    result = {}
    for tail, entry in _adsb_trails.items():
        if tail_filter and tail != tail_filter:
            continue
        if dz_filter and entry.get("dz") != dz_filter:
            continue
        if summary_only:
            entry = {k: v for k, v in entry.items() if k != "points"}
            entry["point_count"] = len(_adsb_trails[tail].get("points", []))
        result[tail] = entry

    return jsonify(result)


# ── Manual "fetch now" (used by the in-app button) ──
# Runs in a background thread because the app runs a single gunicorn worker and a
# fetch can take ~10s per tail; the button polls /adsb_trails/fetch_status.
_adsb_job = {"running": False, "dz": None, "started": 0.0, "finished": 0.0, "summary": None}
_ADSB_FETCH_COOLDOWN = 20   # seconds between manual fetches for the same DZ


def _adsb_manual_job(dz, tails=None):
    try:
        summary = fetch_adsb_trails_now(dz_filter=dz, blocking=True, tails_filter=tails)
    except Exception as e:
        print(f"ADS-B manual fetch error: {e}")
        summary = {"saved": {}, "empty": [], "errors": ["internal"]}
    import time as _time
    _adsb_job.update({"running": False, "finished": _time.time(), "summary": summary})


@app.route("/adsb_trails/fetch_now", methods=["POST"])
def adsb_trails_fetch_now():
    """Start a background ADS-B fetch for tails saved at one DZ.
    Body: {"dz": "<name>", "tails": ["N895SF", ...]}  — tails is optional (default: all saved at the DZ)."""
    import time as _time
    body = request.get_json(silent=True) or {}
    dz = (body.get("dz") or request.args.get("dz", "")).strip()
    if not dz:
        return jsonify({"ok": False, "error": "dz required"}), 400
    saved = [t.upper() for t in _tails_log.get(dz, []) if t]
    if not saved:
        return jsonify({"ok": False, "error": "no_tails",
                        "message": "No tail numbers saved for this DZ yet"}), 404
    requested = body.get("tails")
    if requested is None:
        tails = saved
    else:
        # only planes actually saved at this DZ may be fetched
        tails = [t for t in dict.fromkeys(str(x).upper().strip() for x in requested) if t in saved]
        if not tails:
            return jsonify({"ok": False, "error": "no_tails_selected",
                            "message": "Pick at least one plane"}), 400
    now = _time.time()
    if _adsb_job["running"] or _adsb_fetch_lock.locked():
        return jsonify({"ok": True, "started": False, "running": True}), 202
    if _adsb_job["dz"] == dz and now - _adsb_job["finished"] < _ADSB_FETCH_COOLDOWN:
        wait = int(_ADSB_FETCH_COOLDOWN - (now - _adsb_job["finished"])) + 1
        return jsonify({"ok": False, "error": "cooldown", "retry_after": wait}), 429
    _adsb_job.update({"running": True, "dz": dz, "started": now, "summary": None})
    _threading.Thread(target=_adsb_manual_job, args=(dz, tails), daemon=True,
                      name="adsb-manual-fetch").start()
    return jsonify({"ok": True, "started": True, "running": True}), 202


@app.route("/adsb_trails/fetch_status")
def adsb_trails_fetch_status():
    """Progress of the manual fetch started by /adsb_trails/fetch_now."""
    return jsonify({"running": _adsb_job["running"] or _adsb_fetch_lock.locked(),
                    "dz": _adsb_job["dz"], "summary": _adsb_job["summary"]})


@app.route("/adsb_trails/refresh")
def adsb_trails_refresh():
    """Admin endpoint to manually trigger an ADS-B poll immediately."""
    token = request.args.get("token", "")
    if not is_admin(token):
        return jsonify({"error": "unauthorized"}), 403
    try:
        fetch_adsb_trails_now()
        return jsonify({"ok": True, "trails": len(_adsb_trails), "tails": list(_adsb_trails.keys())})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# =====================================================
# 🗃️ DATABASE — accounts, synced settings, push subscriptions
# DATABASE_URL (Supabase Postgres) in production; a local SQLite file when it's unset (dev/tests).
# SQL is written to run on both: "?" placeholders, ON CONFLICT upserts, TEXT/BIGINT columns.
# =====================================================
import sqlite3
import hashlib
import secrets
import smtplib
import time as _time
from email.message import EmailMessage

DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_FILE = os.environ.get("DB_FILE", os.path.join(os.path.dirname(__file__), "mwh.db"))
_db_tls = threading.local()   # one connection per thread (gunicorn threads + the recorder thread)

_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, created_at BIGINT NOT NULL, settings TEXT)",
    "CREATE TABLE IF NOT EXISTS login_codes (email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, link_hash TEXT NOT NULL,"
    " expires_at BIGINT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, sent_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS push_subs (endpoint TEXT PRIMARY KEY, sub TEXT NOT NULL, user_id TEXT, created_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS push_dz (endpoint TEXT NOT NULL, dz TEXT NOT NULL, PRIMARY KEY (endpoint, dz))",
    # Runtime data that used to live only in JSON files (Render wipes its disk on deploy): k = DZ name or tail, v = JSON
    "CREATE TABLE IF NOT EXISTS dz_tails (k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS recorded_tracks (k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at BIGINT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS lastload (k TEXT PRIMARY KEY, v TEXT NOT NULL, updated_at BIGINT NOT NULL)",
]


def _db_conn():
    c = getattr(_db_tls, "conn", None)
    if c is None:
        if DATABASE_URL:
            import psycopg
            # prepare_threshold=None: Supabase's transaction pooler (port 6543) can't use prepared statements
            c = psycopg.connect(DATABASE_URL, autocommit=True, prepare_threshold=None, connect_timeout=10)
        else:
            c = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None, timeout=10)
        _db_tls.conn = c
    return c


def db(sql, args=(), fetch=None):
    """Run one statement. fetch=None -> rowcount, "one" -> row or None, "all" -> list of rows.
    A dropped Postgres connection is reopened and the statement retried once."""
    if DATABASE_URL:
        sql = sql.replace("?", "%s")
    for attempt in (0, 1):
        try:
            cur = _db_conn().execute(sql, args)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            return cur.rowcount
        except Exception as e:
            if attempt or not DATABASE_URL or type(e).__name__ not in ("OperationalError", "InterfaceError"):
                raise
            try:
                _db_tls.conn.close()
            except Exception:
                pass
            _db_tls.conn = None


def _db_init():
    if not DATABASE_URL and os.environ.get("RENDER"):
        print("Accounts/alerts off: DATABASE_URL not set (Render's disk is wiped on deploy, so no SQLite fallback there)")
        return False
    try:
        for s in _SCHEMA:
            db(s)
        print(f"Database ready ({'Postgres' if DATABASE_URL else 'SQLite ' + DB_FILE})")
        return True
    except Exception as e:
        print(f"Database init error: {e}")
        return False


DB_OK = _db_init()


def _store_put(table, k, v):
    """Write one entry of a runtime-data table through to the DB (v=None deletes it)."""
    try:
        if v is None:
            db(f"DELETE FROM {table} WHERE k = ?", (k,))
        else:
            db(f"INSERT INTO {table} (k, v, updated_at) VALUES (?, ?, ?) "
               "ON CONFLICT (k) DO UPDATE SET v = excluded.v, updated_at = excluded.updated_at",
               (k, json.dumps(v), int(_time.time())))
    except Exception as e:
        print(f"{table} save error: {e}")


def _store_load(table, d):
    """Make the DB the source for an in-memory dict. d already holds the JSON file's contents (loaded at
    startup); if the table is empty that is imported once so nothing is lost, otherwise the DB wins."""
    try:
        rows = db(f"SELECT k, v FROM {table}", fetch="all")
        if rows:
            d.clear()
            d.update({k: json.loads(v) for k, v in rows})
            print(f"{table}: {len(rows)} loaded from the database")
        elif d:
            for k, v in list(d.items()):
                _store_put(table, k, v)
            print(f"{table}: {len(d)} imported from the JSON file")
    except Exception as e:
        print(f"{table} load error: {e}")


if DB_OK:
    _store_load("dz_tails", _tails_log)
    _store_load("lastload", _lastload_log)
    with _rec_lock:
        _store_load("recorded_tracks", _rec_last)


def _migrate_dz_aliases():
    """Move everything keyed by an old DZ name (DZ_ALIASES) to its new name: plane lists, last loads, fetched
    trails, takeoff-alert follows and signed-in users' saved DZ. Visits are merged in load_visits().
    Idempotent: once nothing is stored under an old name it does nothing."""
    for old, new in DZ_ALIASES.items():
        moved = []
        if old in _tails_log:
            merged = list(dict.fromkeys((_tails_log.get(new) or []) + (_tails_log.pop(old) or [])))[:10]
            _tails_log[new] = merged
            save_tails(new); save_tails(old)   # old -> deleted (it's no longer in the dict)
            moved.append("planes")
        if old in _lastload_log:
            o = _lastload_log.pop(old)
            if new not in _lastload_log or str(o.get("timestamp") or "") > str(_lastload_log[new].get("timestamp") or ""):
                _lastload_log[new] = o
            save_lastload(new); save_lastload(old)
            moved.append("last load")
        hits = [t for t, e in _adsb_trails.items() if isinstance(e, dict) and e.get("dz") == old]
        for t in hits:
            _adsb_trails[t]["dz"] = new
        if hits:
            save_adsb_trails(); moved.append("trails")
        if DB_OK:
            try:
                db("INSERT INTO push_dz (endpoint, dz) SELECT endpoint, ? FROM push_dz WHERE dz = ? "
                   "ON CONFLICT (endpoint, dz) DO NOTHING", (new, old))
                if db("DELETE FROM push_dz WHERE dz = ?", (old,)):
                    moved.append("alert follows")
                for uid, raw in db("SELECT id, settings FROM users WHERE settings LIKE ?", (f'%{old}%',), "all"):
                    s = json.loads(raw or "{}")
                    if s.get("dz") == old:
                        s["dz"] = new
                        db("UPDATE users SET settings = ? WHERE id = ?", (json.dumps(s), uid))
                        moved.append("user DZ")
            except Exception as e:
                print(f"DZ rename DB migration error ({old}): {e}")
        if moved:
            print(f"DZ renamed '{old}' -> '{new}': moved {', '.join(moved)}")


_migrate_dz_aliases()


def _sha(s):
    return hashlib.sha256(s.encode()).hexdigest()


# =====================================================
# 👤 ACCOUNTS — optional, email sign-in with a 6-digit code (or the link in the same email)
# The code exists because an iPhone Home Screen app has its own cookies: tapping the link opens
# Safari and signs Safari in, not the app. Typing the code signs in wherever you typed it.
# =====================================================
SESSION_COOKIE = "mwh_session"
SESSION_DAYS = 180
CODE_TTL_S = 15 * 60
CODE_MAX_ATTEMPTS = 5
CODE_RESEND_S = 45
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASS = os.environ.get("SMTP_PASS", "")
MAIL_FROM = os.environ.get("MAIL_FROM", SMTP_USER)
SETTINGS_KEYS = ("canopy", "dz", "pattern", "favorites")       # what a signed-in user's settings may hold
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_login_ip_log = {}                     # ip -> [epoch s of recent code requests]


def send_login_email(to, code, link):
    """-> True if sent. Without SMTP settings the code is printed instead (local dev only)."""
    if not SMTP_HOST:
        if DATABASE_URL:
            print("Login email not sent: SMTP_HOST is not set")
            return False
        print(f"[dev] sign-in code for {to}: {code}  {link}")
        return True
    msg = EmailMessage()
    msg["Subject"] = f"Your Mango Wind Hub sign-in code: {code}"
    msg["From"] = f"Mango Wind Hub <{MAIL_FROM}>"
    msg["To"] = to
    msg.set_content(f"Your sign-in code is {code}\n\nType it into Mango Wind Hub, or open this link to sign in "
                    f"in this browser:\n{link}\n\nThe code expires in 15 minutes. If you didn't ask for it, ignore this email.")
    msg.add_alternative(f"""<div style="font-family:sans-serif;max-width:420px">
<p>Your Mango Wind Hub sign-in code is</p>
<p style="font-size:32px;font-weight:bold;letter-spacing:6px;margin:8px 0">{code}</p>
<p>Type it into the app. Or <a href="{link}">tap here to sign in in this browser</a>.</p>
<p style="color:#888;font-size:13px">The code expires in 15 minutes. If you didn't ask for it, ignore this email.</p></div>""",
                        subtype="html")
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as s:
            s.starttls()
            if SMTP_USER:
                s.login(SMTP_USER, SMTP_PASS)
            s.send_message(msg)
        return True
    except Exception as e:
        print(f"Login email error: {e}")
        return False


def current_user():
    tok = request.cookies.get(SESSION_COOKIE)
    if not tok or not DB_OK:
        return None
    row = db("SELECT u.id, u.email, u.settings FROM sessions s JOIN users u ON u.id = s.user_id "
             "WHERE s.token_hash = ? AND s.expires_at > ?", (_sha(tok), int(_time.time())), "one")
    if not row:
        return None
    return {"id": row[0], "email": row[1], "settings": json.loads(row[2]) if row[2] else {}}


def _me_json(user):
    return {"enabled": DB_OK, "user": {"email": user["email"], "settings": user["settings"],
                                       "admin": user["email"].lower() in ADMIN_EMAILS} if user else None}


def _start_session(email, resp):
    """Find or create the user for this email, open a session and set its cookie on resp."""
    now = int(_time.time())
    row = db("SELECT id FROM users WHERE email = ?", (email,), "one")
    if row:
        uid = row[0]
    else:
        uid = secrets.token_hex(16)
        db("INSERT INTO users (id, email, created_at, settings) VALUES (?, ?, ?, ?)", (uid, email, now, "{}"))
    db("DELETE FROM login_codes WHERE email = ?", (email,))
    db("DELETE FROM sessions WHERE expires_at < ?", (now,))
    tok = secrets.token_urlsafe(32)
    db("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)", (_sha(tok), uid, now + SESSION_DAYS * 86400))
    resp.set_cookie(SESSION_COOKIE, tok, max_age=SESSION_DAYS * 86400, httponly=True, samesite="Lax", secure=request.is_secure)
    return uid


@app.route("/auth/me")
def auth_me():
    return jsonify(_me_json(current_user()))


@app.route("/auth/request", methods=["POST"])
def auth_request():
    if not DB_OK:
        return jsonify({"error": "Accounts aren't available right now."}), 503
    email = ((request.get_json(silent=True) or {}).get("email") or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 200:
        return jsonify({"error": "That doesn't look like an email address."}), 400
    now = int(_time.time())
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    recent = [t for t in _login_ip_log.get(ip, []) if now - t < 3600]
    if len(recent) >= 10:
        return jsonify({"error": "Too many sign-in emails from here. Try again in an hour."}), 429
    row = db("SELECT sent_at FROM login_codes WHERE email = ?", (email,), "one")
    if row and now - row[0] < CODE_RESEND_S:
        return jsonify({"error": "We just sent you a code. Check your email (and spam), or wait a minute to resend."}), 429
    code = f"{secrets.randbelow(10 ** 6):06d}"
    link_tok = secrets.token_urlsafe(32)
    db("INSERT INTO login_codes (email, code_hash, link_hash, expires_at, attempts, sent_at) VALUES (?, ?, ?, ?, 0, ?) "
       "ON CONFLICT (email) DO UPDATE SET code_hash = excluded.code_hash, link_hash = excluded.link_hash, "
       "expires_at = excluded.expires_at, attempts = 0, sent_at = excluded.sent_at",
       (email, _sha(email + ":" + code), _sha(link_tok), now + CODE_TTL_S, now))
    if not send_login_email(email, code, f"{request.host_url}auth/verify?t={link_tok}"):
        return jsonify({"error": "Couldn't send the email. Try again in a moment."}), 502
    _login_ip_log[ip] = recent + [now]
    return jsonify({"ok": True})


@app.route("/auth/verify", methods=["GET", "POST"])
def auth_verify():
    if not DB_OK:
        return jsonify({"error": "Accounts aren't available right now."}), 503
    now = int(_time.time())
    if request.method == "GET":   # the link in the email
        row = db("SELECT email FROM login_codes WHERE link_hash = ? AND expires_at > ?", (_sha(request.args.get("t", "")), now), "one")
        resp = redirect("/?signedin=1" if row else "/?signin=expired")
        if row:
            _start_session(row[0], resp)
        return resp
    body = request.get_json(silent=True) or {}
    email = (body.get("email") or "").strip().lower()
    code = re.sub(r"\D", "", str(body.get("code") or ""))
    row = db("SELECT code_hash, expires_at, attempts FROM login_codes WHERE email = ?", (email,), "one")
    if not row or row[1] <= now or row[2] >= CODE_MAX_ATTEMPTS:
        return jsonify({"error": "That code has expired. Send a new one."}), 400
    if not secrets.compare_digest(row[0], _sha(email + ":" + code)):
        db("UPDATE login_codes SET attempts = attempts + 1 WHERE email = ?", (email,))
        left = CODE_MAX_ATTEMPTS - row[2] - 1
        return jsonify({"error": f"Wrong code. {left} tr{'y' if left == 1 else 'ies'} left." if left else "Wrong code. Send a new one."}), 400
    resp = make_response()
    uid = _start_session(email, resp)
    settings = db("SELECT settings FROM users WHERE id = ?", (uid,), "one")[0]
    resp.set_data(json.dumps(_me_json({"email": email, "settings": json.loads(settings) if settings else {}})))
    resp.mimetype = "application/json"
    return resp


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    tok = request.cookies.get(SESSION_COOKIE)
    if tok and DB_OK:
        db("DELETE FROM sessions WHERE token_hash = ?", (_sha(tok),))
    resp = jsonify({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.route("/auth/settings", methods=["PUT"])
def auth_settings():
    user = current_user()
    if not user:
        return jsonify({"error": "Not signed in."}), 401
    incoming = (request.get_json(silent=True) or {}).get("settings") or {}
    merged = dict(user["settings"])
    for k in SETTINGS_KEYS:
        if k in incoming:
            if incoming[k] is None:
                merged.pop(k, None)
            else:
                merged[k] = incoming[k]
    raw = json.dumps(merged)
    if len(raw) > 20000:
        return jsonify({"error": "Settings too large."}), 413
    db("UPDATE users SET settings = ? WHERE id = ?", (raw, user["id"]))
    return jsonify({"ok": True, "settings": merged})


@app.route("/auth/account", methods=["DELETE"])
def auth_delete_account():
    user = current_user()
    if not user:
        return jsonify({"error": "Not signed in."}), 401
    db("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
    db("UPDATE push_subs SET user_id = NULL WHERE user_id = ?", (user["id"],))
    db("DELETE FROM login_codes WHERE email = ?", (user["email"],))
    db("DELETE FROM users WHERE id = ?", (user["id"],))
    resp = jsonify({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# =====================================================
# 🔔 WEB PUSH — "plane airborne" alerts, one switch per DZ (any of the DZ's saved planes)
# Keys: VAPID_PUBLIC_KEY / VAPID_PRIVATE_KEY (raw, base64url). The track recorder calls
# notify_airborne() when a saved plane starts a new flight.
# =====================================================
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", f"mailto:{MAIL_FROM}" if MAIL_FROM else "https://mango-winds.onrender.com")
PUSH_REALERT_S = 20 * 60               # one airborne alert per plane per 20 min
_push_last_alert = {}                  # tail -> epoch s


def push_enabled():
    return DB_OK and bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY)


def push_send(rows, payload):
    """rows: [(endpoint, sub_json)]. Subscriptions the push service says are gone are deleted."""
    from pywebpush import webpush, WebPushException
    sent = 0
    for endpoint, sub in rows:
        try:
            webpush(json.loads(sub), json.dumps(payload), vapid_private_key=VAPID_PRIVATE_KEY,
                    vapid_claims={"sub": VAPID_SUBJECT}, ttl=900, timeout=10)
            sent += 1
        except WebPushException as e:
            code = e.response.status_code if e.response is not None else None
            if code in (404, 410):
                db("DELETE FROM push_dz WHERE endpoint = ?", (endpoint,))
                db("DELETE FROM push_subs WHERE endpoint = ?", (endpoint,))
            else:
                print(f"Push error ({code}): {e}")
        except Exception as e:
            print(f"Push error: {e}")
    return sent


PUSH_MAX_FIX_AGE_S = 120      # never alert about a takeoff seen longer ago than this


def notify_airborne(tail, alt_ft, fix_ts=None):
    """Alert everyone following a DZ whose plane list has this tail. Runs on its own thread.
    fix_ts = when the plane was actually seen airborne (epoch s); the alert says that time."""
    if not push_enabled():
        return
    now = _time.time()
    fix_ts = fix_ts or now
    if now - fix_ts > PUSH_MAX_FIX_AGE_S:
        print(f"Push: {tail} airborne fix is {int(now - fix_ts)} s old, no alert")
        return
    if now - _push_last_alert.get(tail, 0) < PUSH_REALERT_S:
        return
    _push_last_alert[tail] = now
    dzs = [d for d, lst in _tails_log.items() if tail in {t.upper() for t in lst if t}]
    if not dzs:
        return

    def run():
        try:
            rows = db(f"SELECT s.endpoint, s.sub, d.dz FROM push_subs s JOIN push_dz d ON d.endpoint = s.endpoint "
                      f"WHERE d.dz IN ({','.join('?' * len(dzs))})", tuple(dzs), "all")
            by_dz, seen = {}, set()
            for endpoint, sub, d in rows:
                if endpoint not in seen:           # following two DZs that share the plane -> one alert
                    seen.add(endpoint)
                    by_dz.setdefault(d, []).append((endpoint, sub))
            for d, subs in by_dz.items():
                alt = f" · {int(alt_ft):,} ft" if alt_ft and alt_ft > 0 else ""
                t_local = datetime.fromtimestamp(fix_ts, dz_tz(d))
                when = f" · took off {t_local.strftime('%I:%M %p').lstrip('0').lower()}"
                n = push_send(subs, {"title": f"✈️ {tail} is airborne", "body": f"{d}{alt}{when}",
                                     "tag": f"airborne-{tail}", "url": "/"})
                print(f"Push: {tail} airborne -> {n}/{len(subs)} devices following {d}")
        except Exception as e:
            print(f"Airborne push error: {e}")
    _threading.Thread(target=run, daemon=True, name="push-airborne").start()


@app.route("/push/key")
def push_key():
    return jsonify({"key": VAPID_PUBLIC_KEY if push_enabled() else None})


@app.route("/push/subscribe", methods=["POST"])
def push_subscribe():
    """{subscription, dz, on}: turn this device's alerts for one DZ on or off."""
    if not push_enabled():
        return jsonify({"error": "Alerts aren't available right now."}), 503
    body = request.get_json(silent=True) or {}
    sub, dz_name, on = body.get("subscription") or {}, (body.get("dz") or "").strip(), bool(body.get("on"))
    endpoint = sub.get("endpoint") or ""
    if not endpoint.startswith("https://") or not (sub.get("keys") or {}).get("p256dh") or not dz_name:
        return jsonify({"error": "Bad subscription."}), 400
    user = current_user()
    db("INSERT INTO push_subs (endpoint, sub, user_id, created_at) VALUES (?, ?, ?, ?) "
       "ON CONFLICT (endpoint) DO UPDATE SET sub = excluded.sub, user_id = COALESCE(excluded.user_id, push_subs.user_id)",
       (endpoint, json.dumps(sub), user["id"] if user else None, int(_time.time())))
    if on:
        db("INSERT INTO push_dz (endpoint, dz) VALUES (?, ?) ON CONFLICT (endpoint, dz) DO NOTHING", (endpoint, dz_name))
    else:
        db("DELETE FROM push_dz WHERE endpoint = ? AND dz = ?", (endpoint, dz_name))
    return push_status_for(endpoint)


def push_status_for(endpoint):
    rows = db("SELECT dz FROM push_dz WHERE endpoint = ?", (endpoint,), "all") if endpoint else []
    return jsonify({"dzs": [r[0] for r in rows]})


@app.route("/push/status", methods=["POST"])
def push_status():
    if not push_enabled():
        return jsonify({"dzs": []})
    return push_status_for((request.get_json(silent=True) or {}).get("endpoint") or "")


@app.route("/push/test", methods=["POST"])
def push_test():
    if not push_enabled():
        return jsonify({"error": "Alerts aren't available right now."}), 503
    endpoint = (request.get_json(silent=True) or {}).get("endpoint") or ""
    row = db("SELECT endpoint, sub FROM push_subs WHERE endpoint = ?", (endpoint,), "one")
    if not row:
        return jsonify({"error": "This device isn't subscribed."}), 404
    n = push_send([row], {"title": "🔔 Test alert", "body": "Takeoff alerts are working on this device.", "tag": "test", "url": "/"})
    return jsonify({"ok": n == 1})


# =====================================================
# FRONTEND
# =====================================================



@app.route("/qr.svg")
def share_qr():
    """QR code of this site's home page (whichever host served it: prod or dev), for the 🔗 Share popup.
    Built from the request's own root URL (ProxyFix makes it https on Render), so it can't be pointed elsewhere."""
    import segno
    buf = io.BytesIO()
    segno.make(request.url_root, error="m").save(buf, kind="svg", scale=10, border=2, dark="#000", light="#fff", xmldecl=False)
    resp = app.response_class(buf.getvalue(), mimetype="image/svg+xml")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/sw.js")
def service_worker():
    """The service worker must be served from the site root so its scope covers the whole app (registered from
    /static/sw.js it only covered /static/, never controlled the page, and push setup hung). The file still
    lives in static/ (CACHE_NAME there carries the version)."""
    resp = app.send_static_file("sw.js")
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Cache-Control"] = "no-cache"          # browsers re-check for a new worker on every visit
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.route("/")
def index():
    # Pass only lat/lon to frontend (strip ICAO)
    dz_frontend = {k: (v[0], v[1]) for k, v in DROPZONES.items()}
    is_dev = os.environ.get("ENV", "production") == "dev"
    resp = make_response(render_template("index.html", dz=dz_frontend, dz_aliases=DZ_ALIASES, is_dev=is_dev, burble=burble_links(), websites=dz_website_links()))
    if not request.cookies.get(VISITOR_COOKIE):
        # anonymous random id, only used to count each device once per DZ per day on /stats
        resp.set_cookie(VISITOR_COOKIE, secrets.token_urlsafe(12), max_age=2 * 365 * 86400,
                        httponly=True, samesite="Lax", secure=request.is_secure)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


# =====================================================
# 🔥 WARM-UP — fetch the most-used dropzones after a restart so the first visitor doesn't wait
# =====================================================

def _prewarm_targets(limit=3):
    names = [k for k in DROPZONES if "skydive new england" in k.lower()][:1]  # the page's default DZ
    cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    recent = {n: sum(c for d, c in days.items() if d >= cutoff) for n, days in _visit_log.items()
              if n in DROPZONES and isinstance(days, dict)}
    for n in sorted(recent, key=recent.get, reverse=True):
        if len(names) >= limit:
            break
        if recent[n] > 0 and n not in names:
            names.append(n)
    return names


def _prewarm():
    import time
    time.sleep(3)  # let the server start answering first
    for name in _prewarm_targets():
        try:
            vals = DROPZONES[name]
            lat, lon = vals[0], vals[1]
            fetch_forecast(lat, lon, 0)  # model cache is per location, so this covers every hour <= 18
            fetch_cloud_data(lat, lon)
            if len(vals) > 2 and vals[2]:
                fetch_metar(vals[2])
            print(f"Prewarm: {name} ready")
        except Exception as e:
            print(f"Prewarm error for {name}: {e}")


if os.environ.get("PREWARM", "1") != "0":
    _threading.Thread(target=_prewarm, daemon=True, name="prewarm").start()


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
