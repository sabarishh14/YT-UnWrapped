import re
import os
import json
import time
import calendar
import logging
import requests
import hashlib
import uuid # <--- NEW: For generating secure share links
import secrets
from bisect import bisect_left
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from functools import wraps
from urllib.parse import quote
from flask import Flask, request, jsonify, g
import google.auth.jwt as google_jwt
from flask_cors import CORS
from dotenv import load_dotenv
from ytmusicapi import YTMusic

load_dotenv()

# Optional proxy for YouTube Music, in case it blocks the server's IP. Only
# YouTube Music and YouTube Data API calls use it (never Last.fm/iTunes), and
# YouTube Music lookups fall back to a direct connection if it fails.
PROXY_URL = os.environ.get("PROXY_URL")

app = Flask(__name__)
# Flask's logger only surfaces WARNING+ by default, which was hiding useful
# info-level diagnostics (e.g. the proxy tunnel health check below) in the
# HF Space logs. Bump it so app.logger.info(...) actually shows up.
app.logger.setLevel(logging.INFO)

CORS(app, resources={
    r"/*": {
        "origins": [
            "http://localhost:5173",
            "https://yt-un-wrapped.vercel.app" # Make sure there is NO trailing slash here!
        ],
        "methods": ["GET", "POST", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"]
    }
})

YT_API_KEY     = os.environ.get("YT_API_KEY", "")
LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY", "")

try:
    import psycopg2
    from psycopg2 import pool as pg_pool
    from psycopg2.extras import execute_values
except ImportError:
    psycopg2 = None
    pg_pool = None
    execute_values = None
from contextlib import contextmanager
import threading

# --- POSTGRES (Neon) ---
DATABASE_URL = os.environ.get("DATABASE_URL")

# The DB and this server are in different regions, so every new connection
# costs several cross-region round trips (TCP + TLS + auth) - over a second.
# Reuse connections from a pool instead of opening one per query.
_db_pool = None
_db_pool_lock = threading.Lock()
_conn_last_used = {}
POOL_IDLE_CHECK = 60  # seconds idle before we ping a pooled connection

def _get_db_pool():
    global _db_pool
    if _db_pool is None:
        with _db_pool_lock:
            if _db_pool is None:
                _db_pool = pg_pool.ThreadedConnectionPool(
                    1, 8, DATABASE_URL,
                    keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
    return _db_pool

def _checkout_connection(db_pool):
    """A pooled connection that is still alive. Neon drops idle connections
    (e.g. when its compute suspends), so ping ones that sat unused a while."""
    for _ in range(3):
        conn = db_pool.getconn()
        if not conn.closed and not conn.autocommit:
            # Autocommit: one round trip per query instead of three (psycopg2
            # otherwise sends BEGIN first, and we'd ROLLBACK after). Every
            # write in this app is a single statement, so nothing relies on
            # multi-statement transactions; conn.commit() becomes a no-op.
            conn.autocommit = True
        idle = time.time() - _conn_last_used.get(id(conn), 0)
        if not conn.closed and idle < POOL_IDLE_CHECK:
            return conn
        try:
            if conn.closed:
                raise psycopg2.InterfaceError("connection closed")
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            return conn
        except psycopg2.Error:
            _conn_last_used.pop(id(conn), None)
            db_pool.putconn(conn, close=True)
    return db_pool.getconn()

@contextmanager
def get_db_connection():
    if not psycopg2 or not DATABASE_URL:
        # Return a dummy connection object that accepts cursor().execute()
        class DummyCursor:
            def execute(self, *args, **kwargs): pass
            def fetchall(self): return []
            def fetchone(self): return None
            def __enter__(self): return self
            def __exit__(self, exc_type, exc_val, exc_tb): pass
        class DummyConn:
            def cursor(self): return DummyCursor()
            def commit(self): pass
            def close(self): pass
        yield DummyConn()
        return

    db_pool = _get_db_pool()
    conn = _checkout_connection(db_pool)
    broken = False
    try:
        yield conn
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        raise
    finally:
        discard = broken or bool(conn.closed)
        if discard:
            _conn_last_used.pop(id(conn), None)
        else:
            _conn_last_used[id(conn)] = time.time()
        db_pool.putconn(conn, close=discard)

# Initialize tables
def init_db():
    if not DATABASE_URL: return
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS artist_cache (
                    title TEXT PRIMARY KEY,
                    meta JSONB
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS listens (
                    id SERIAL PRIMARY KEY,
                    username TEXT,
                    video_id TEXT,
                    title TEXT,
                    played_at TIMESTAMP,
                    record_data JSONB,
                    UNIQUE(username, title, played_at)
                );
            """)
            # --- NEW: Table for Hidden Tracks ---
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hidden_tracks (
                    username TEXT,
                    video_id TEXT,
                    PRIMARY KEY (username, video_id)
                );
            """)

            # --- NEW: Cache the final math for instant loading ---
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_cache (
                    username TEXT PRIMARY KEY,
                    dashboard_data JSONB,
                    last_updated TIMESTAMP
                );
            """)
            # --- NEW: Table for Public Shareable Links ---
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shared_links (
                    token TEXT PRIMARY KEY,
                    username TEXT,
                    month_label TEXT,
                    dashboard_data JSONB,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            # Per-account settings. The Last.fm username used to live only in
            # the browser's localStorage, so syncing from a different browser
            # or device silently sent an empty username and never fetched
            # anything new from Last.fm.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS user_settings (
                    username TEXT PRIMARY KEY,
                    lastfm_username TEXT
                );
            """)
            # Last.fm stopped sharing plays without a Pro subscription
            # (Dec 2026), so ListenBrainz is the free way to keep syncing.
            cur.execute("ALTER TABLE user_settings ADD COLUMN IF NOT EXISTS listenbrainz_username TEXT;")
            # Friends: a public profile with a shareable friend code, and a
            # symmetric friendship table (one row per direction).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS profiles (
                    user_id TEXT PRIMARY KEY,
                    display_name TEXT,
                    photo_url TEXT,
                    friend_code TEXT UNIQUE NOT NULL
                );
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS friendships (
                    user_id TEXT,
                    friend_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, friend_id)
                );
            """)
            # Songs a user has corrected by hand. Per user, because artist_cache
            # is shared and one person's fix mustn't change anyone else's stats.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS track_overrides (
                    username TEXT,
                    title TEXT,
                    meta JSONB,
                    PRIMARY KEY (username, title)
                );
            """)
            # Which album a single later came out on (see find_single_album).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS single_albums (
                    title TEXT,
                    single TEXT,
                    album TEXT,
                    image TEXT,
                    checked DOUBLE PRECISION,
                    PRIMARY KEY (title, single)
                );
            """)
        conn.commit()

app.logger.info(f"Proxy configured for YT Music: {bool(PROXY_URL)}")

class TimeoutSession(requests.Session):
    def request(self, *args, **kwargs):
        # 5s was too tight through the proxy from HF's network path - real
        # calls were timing out even though they succeed comfortably (~3s)
        # from other networks. 12s still leaves plenty of headroom under
        # gunicorn's 120s worker timeout.
        kwargs.setdefault('timeout', 12)
        return super(TimeoutSession, self).request(*args, **kwargs)

# This session is scoped to ytmusicapi calls ONLY - it does not affect
# Last.fm/iTunes/YouTube Data API requests elsewhere in this file.
session = TimeoutSession()
_proxy_probe_error = None
if PROXY_URL:
    session.proxies.update({"http": PROXY_URL, "https": PROXY_URL})

    # One-time diagnostic: confirm the CONNECT tunnel to the proxy itself
    # works from wherever this process is running, and log which exit IP
    # we actually get. If this fails/never logs, the proxy tunnel itself is
    # the problem; if it succeeds but YT Music calls still SSL-fail, the
    # issue is specific to the proxy<->youtube leg, not the client<->proxy leg.
    try:
        _probe = session.get("https://ipv4.webshare.io/", timeout=10)
        app.logger.info(f"Proxy tunnel OK - exit IP: {_probe.text.strip()}")
    except Exception as e:
        _proxy_probe_error = e
        app.logger.warning(f"Proxy tunnel check FAILED: {type(e).__name__}: {e}")

    # Second probe: hit music.youtube.com directly (no ytmusicapi involved)
    # to see if the proxy<->youtube leg fails even on a bare GET, isolating
    # this from anything ytmusicapi-specific (headers, POST bodies, etc.)
    # Skipped when the proxy already refused us - it would only fail again.
    if _proxy_probe_error is None:
        try:
            _yt_probe = session.get("https://music.youtube.com/", timeout=10)
            app.logger.info(f"Proxy -> music.youtube.com OK - status {_yt_probe.status_code}")
        except Exception as e:
            app.logger.warning(f"Proxy -> music.youtube.com FAILED: {type(e).__name__}: {e}")

try:
    _direct_probe = requests.get("https://music.youtube.com/", timeout=10)
    app.logger.info(f"Direct -> music.youtube.com - status {_direct_probe.status_code}")
except Exception as e:
    app.logger.warning(f"Direct -> music.youtube.com FAILED: {type(e).__name__}: {e}")

try:
    from ytmusicapi.exceptions import YTMusicServerError
except ImportError:
    YTMusicServerError = ()

YTM_BACKOFF = 300  # seconds to stop using a failed route

def _is_route_failure(e):
    """Is YouTube Music unreachable, rather than just having no answer for
    this one request? ytmusicapi raises YTMusicServerError for both, including
    for a deleted video, which must not pause lookups for every other song."""
    if isinstance(e, requests.exceptions.RequestException):
        return True
    if isinstance(e, YTMusicServerError):
        status = re.search(r"HTTP (\d{3})", str(e))
        return bool(status) and (int(status.group(1)) >= 500 or int(status.group(1)) in (403, 429))
    return False

class YTMusicUnavailable(Exception):
    """Every route to YouTube Music failed - not the same as a song not
    being found, so callers must not treat it as a real lookup attempt."""

_ytm_proxied = YTMusic(requests_session=session) if PROXY_URL else None
_ytm_direct = YTMusic(requests_session=TimeoutSession())
_ytm_state = {"proxy_down_until": 0.0, "down_until": 0.0}

def _proxy_login_rejected(e):
    return isinstance(e, requests.exceptions.ProxyError) and "407" in str(e)

def stop_using_proxy(reason):
    """A proxy that rejects our login won't start accepting it, so skip it
    until the next restart instead of retrying (and logging) every 5 minutes."""
    if _ytm_state["proxy_down_until"] != float("inf"):
        app.logger.warning(f"[YTMusic] proxy {reason} - going direct until restart. "
                           f"Remove PROXY_URL from the server's environment if it's no longer used.")
    _ytm_state["proxy_down_until"] = float("inf")

if PROXY_URL and _proxy_probe_error is not None and _proxy_login_rejected(_proxy_probe_error):
    stop_using_proxy("rejected our login at startup (HTTP 407)")

def yt_call(method, *args, **kwargs):
    """Call a ytmusicapi method via the proxy if one is configured and
    working, else directly. A dead proxy used to fail every lookup silently
    (the Webshare proxy stopped accepting us and albums went missing for
    weeks), so a failed proxy now falls back to a direct connection.
    Returns None when YouTube Music answered but the call itself failed;
    raises YTMusicUnavailable when no route can reach it."""
    now = time.time()
    if now < _ytm_state["down_until"]:
        raise YTMusicUnavailable("YouTube Music unreachable recently - backing off")
    routes = []
    if _ytm_proxied and now >= _ytm_state["proxy_down_until"]:
        routes.append(("proxy", _ytm_proxied))
    routes += [("direct", _ytm_direct), ("direct", _ytm_direct)]  # one retry for blips
    last_err = None
    for i, (label, client) in enumerate(routes):
        try:
            return getattr(client, method)(*args, **kwargs)
        except Exception as e:
            if not _is_route_failure(e):
                app.logger.warning(f"[YTMusic] {method} raised: {type(e).__name__}: {e}")
                return None
            last_err = e
            if label == "proxy" and _proxy_login_rejected(e):
                stop_using_proxy("rejected our login (HTTP 407)")
            elif label == "proxy":
                _ytm_state["proxy_down_until"] = time.time() + YTM_BACKOFF
                app.logger.warning(f"[YTMusic] proxy failed ({type(e).__name__}: {e}) - "
                                   f"going direct for {YTM_BACKOFF}s")
            elif i < len(routes) - 1:
                time.sleep(0.4)
    _ytm_state["down_until"] = time.time() + YTM_BACKOFF
    app.logger.warning(f"[YTMusic] unreachable ({type(last_err).__name__}: {last_err}) - "
                       f"pausing lookups for {YTM_BACKOFF}s")
    raise YTMusicUnavailable(str(last_err))


DEFAULT_TRACK_DURATION = 210  # 3.5 min fallback
MIN_PLAY_SECONDS       = 30   # minimum for a "play"

DURATION_CACHE: dict = {}
ARTIST_CACHE:   dict = {}

JUNK_ARTISTS = {
    "release", "various artists", "various", "t-series", "sony music",
    "universal music", "warner music", "emi", "zee music", "saregama",
    "tips music", "lahari music", "audio jungles", "epidemic sound",
    "no copyright sounds", "ncs", "topic",
}

LASTFM_PRO_REQUIRED = 33  # Last.fm's error code when the key's owner has no Pro
LASTFM_PRO_MESSAGE = "Last.fm now needs a Pro subscription to share your plays. Connect ListenBrainz instead (free)."
# Once Last.fm refuses this server's key for want of Pro, stop asking it for
# a while: every sync and song lookup would only get the same refusal (and a
# log line). Checked again later in case the key's owner subscribes.
LASTFM_RECHECK = 6 * 3600
_lastfm_refused = {"until": 0.0}

def lastfm_refusing():
    return time.time() < _lastfm_refused["until"]

def mark_lastfm_refusing():
    if not lastfm_refusing():
        app.logger.warning(f"Last.fm refused this server's API key (needs Pro); not asking it again for {LASTFM_RECHECK // 3600}h")
    _lastfm_refused["until"] = time.time() + LASTFM_RECHECK
LISTENBRAINZ_API = "https://api.listenbrainz.org/1"
LISTENBRAINZ_PAGE = 1000  # the most ListenBrainz returns per request

def scrobble_record(title, artist, album, ts_unix, played_video_id=None):
    """A play from Last.fm or ListenBrainz, shaped like a Takeout play."""
    ts = datetime.fromtimestamp(ts_unix, tz=timezone.utc)
    return {
        "title": title,
        # Last.fm plays carry no YouTube ID, so they get a stable made-up one.
        # The "lfm_" prefix tells lookups it isn't a real video.
        "video_id": played_video_id or "lfm_" + hashlib.md5(f"{title}{artist}".encode()).hexdigest()[:7],
        # The exact YouTube Music track that was played, when the scrobbler
        # sent its link (Pear Desktop does, to ListenBrainz). Kept apart from
        # video_id, which matching later replaces with the matched song's.
        "played_video_id": played_video_id,
        "artist": artist,
        "artists": [artist],
        # The album this play actually came from. Kept apart from
        # "album" because song details are saved per title, and the
        # same song can be on both a single and a full album.
        "scrobbled_album": album or None,
        "timestamp": ts,
        "year_month": ts.strftime("%Y-%m"),
        "date": ts.strftime("%Y-%m-%d"),
    }

def play_start(listened_at, info):
    """When the song started. Pear Desktop stamps a play when it scrobbles it,
    halfway through the song (4 minutes at most), not when it began like
    Takeout and most scrobblers. Left alone, the same play from Takeout and
    ListenBrainz lands minutes apart and counts twice."""
    try:
        duration = int(info.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration > 0 and str(info.get("submission_client") or "").endswith("Desktop App - Scrobbler Plugin"):
        return int(listened_at) - min(-(-duration // 2), 240)
    return int(listened_at)

def listenbrainz_user_exists(username):
    """True/False, or None if ListenBrainz couldn't be reached to check."""
    try:
        resp = requests.get(f"{LISTENBRAINZ_API}/user/{quote(username, safe='')}/listen-count", timeout=10)
    except requests.RequestException:
        return None
    if resp.status_code == 404:
        return False
    return True if resp.ok else None

def fetch_listenbrainz_listens(username, from_ts=None):
    """Returns (records, error), like fetch_lastfm_scrobbles. Reads forward
    in time from from_ts, oldest first, so a sync that stops early (page cap
    or an error) carries on from the right place next time, leaving no gap."""
    if not username:
        return [], "no ListenBrainz username for this account"

    records, error, seen = [], None, set()
    url = f"{LISTENBRAINZ_API}/user/{quote(username, safe='')}/listens"
    # min_ts is exclusive. Each page starts one second before the last one
    # ended, so plays sharing that second aren't lost; `seen` drops repeats.
    min_ts = max(int(from_ts or 0) - 1, 0)
    page = 0
    while page < 10:  # up to 10,000 plays per sync
        page += 1
        try:
            resp = requests.get(url, params={"min_ts": min_ts, "count": LISTENBRAINZ_PAGE}, timeout=20)
            if resp.status_code == 429 and page < 10:
                time.sleep(min(int(resp.headers.get("X-RateLimit-Reset-In", 5)), 10))
                continue
            if resp.status_code == 404:
                error = f"ListenBrainz has no user called '{username}'"
                break
            if not resp.ok:
                error = f"ListenBrainz HTTP {resp.status_code}: {resp.text[:200]}"
                app.logger.warning(error)
                break
            payload = resp.json().get("payload") or {}
        except Exception as e:
            error = f"ListenBrainz fetch failed: {type(e).__name__}: {e}"
            app.logger.warning(error)
            break

        listens = payload.get("listens") or []
        added = 0
        for listen in listens:
            m = listen.get("track_metadata") or {}
            ts_unix = listen.get("listened_at")
            title = (m.get("track_name") or "").strip()
            if not ts_unix or not title or (ts_unix, title) in seen:
                continue
            seen.add((ts_unix, title))
            added += 1
            info = m.get("additional_info") or {}
            link = YOUTUBE_LINK.search(info.get("origin_url") or "")
            records.append(scrobble_record(
                title, (m.get("artist_name") or "").strip() or "Unknown Artist",
                m.get("release_name"), play_start(ts_unix, info), link.group(1) if link else None))

        if not listens or not added:
            break
        newest = max(listen["listened_at"] for listen in listens)
        if newest >= (payload.get("latest_listen_ts") or 0):
            break
        min_ts = newest - 1

    app.logger.info(f"ListenBrainz fetch for '{username}' from_ts={from_ts}: {len(records)} plays, error={error}")
    return records, error

def fetch_lastfm_scrobbles(username, from_ts=None):
    """Returns (records, error). error is None on success, otherwise a short
    description of why the fetch stopped - previously failures here were
    silent, which made "sync ran but nothing new showed up" undebuggable."""
    if not LASTFM_API_KEY:
        return [], "LASTFM_API_KEY is not set on the server"
    if not username:
        return [], "no Last.fm username for this account"
    if lastfm_refusing():
        return [], LASTFM_PRO_MESSAGE

    new_records = []
    error = None
    page = 1
    total_pages = 1
    
    # We will fetch up to 10 pages (2,000 tracks) per sync to prevent server timeouts
    while page <= total_pages and page <= 10:
        params = {
            "method": "user.getrecenttracks",
            "user": username,
            "api_key": LASTFM_API_KEY,
            "format": "json",
            "limit": 200,
            "page": page,
            "_": int(time.time()) # CACHE BUSTER
        }
        if from_ts:
            params["from"] = int(from_ts)
            
        try:
            resp = requests.get("https://ws.audioscrobbler.com/2.0/", params=params, timeout=10)
            if not resp.ok and resp.status_code != 403:
                error = f"Last.fm HTTP {resp.status_code} on page {page}: {resp.text[:200]}"
                app.logger.warning(error)
                break

            payload = resp.json()
            if payload.get("error") == LASTFM_PRO_REQUIRED:
                error = LASTFM_PRO_MESSAGE
                mark_lastfm_refusing()
                break
            if "error" in payload:
                error = f"Last.fm API error {payload.get('error')} on page {page}: {payload.get('message')}"
                app.logger.warning(error)
                break
            data = payload.get("recenttracks", {})
            
            # Update the total pages on the first request
            if page == 1:
                total_pages = int(data.get("@attr", {}).get("totalPages", 1))
                
            tracks = data.get("track", [])
            if isinstance(tracks, dict):
                tracks = [tracks]
                
            for t in tracks:
                if "@attr" in t and t["@attr"].get("nowplaying"): 
                    continue # Skip currently playing track
                    
                title = t.get("name", "")
                artist = t.get("artist", {}).get("#text", "Unknown Artist")
                
                # Protect against tracks missing timestamps
                uts = t.get("date", {}).get("uts")
                if not uts:
                    continue
                    
                new_records.append(scrobble_record(
                    title, artist, (t.get("album") or {}).get("#text"), int(uts)))
                
            page += 1
            time.sleep(0.1) # Be nice to the Last.fm API
            
        except Exception as e:
            error = f"Last.fm fetch failed on page {page}: {type(e).__name__}: {e}"
            app.logger.warning(error)
            break

    app.logger.info(f"Last.fm fetch for '{username}' from_ts={from_ts}: {len(new_records)} scrobbles, error={error}")
    return new_records, error

def load_cache():
    if not DATABASE_URL: return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT title, meta FROM artist_cache")
                for row in cur.fetchall():
                    # psycopg2 automatically converts JSONB columns to Python dicts!
                    meta = row[1] if isinstance(row[1], dict) else json.loads(row[1])
                    ARTIST_CACHE[row[0]] = meta
        app.logger.info(f"Loaded {len(ARTIST_CACHE)} cached artists from cloud")
    except Exception as e:
        app.logger.warning(f"DB Cache load error: {e}")

def save_cache():
    if not ARTIST_CACHE or not DATABASE_URL: return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                query = """
                    INSERT INTO artist_cache (title, meta)
                    VALUES %s
                    ON CONFLICT (title) DO UPDATE SET meta = EXCLUDED.meta;
                """
                values = [(title, json.dumps(meta)) for title, meta in ARTIST_CACHE.items()]
                execute_values(cur, query, values)
            conn.commit()
    except Exception as e:
        app.logger.error(f"DB Cache save error: {e}")

# --- LAZY INITIALIZATION ---
# This ensures Turso only connects AFTER Gunicorn has fully booted
_app_initialized = False
_init_lock = threading.Lock()

@app.before_request
def initialize_setup():
    """Opening the app sends several requests at once. Only the first sets up;
    the rest wait, or a sync could start on a half-loaded cache."""
    global _app_initialized
    if _app_initialized:
        return
    with _init_lock:
        if not _app_initialized:
            init_db()
            load_cache()
            load_single_albums()
            _app_initialized = True
# ---------------------------

# ── Helpers ──────────────────────────────────────────────

def is_junk(name: str) -> bool:
    return not name or name.strip().lower() in JUNK_ARTISTS

def split_artists(artist: str) -> list:
    """Split 'A & B, C feat. D' into ['A', 'B', 'C', 'D']"""
    parts = re.split(r'\s*(?:ft\.?|feat\.?|&|,|\bx\b)\s*', artist, flags=re.IGNORECASE)
    return [p.strip() for p in parts if p.strip()]

# ── YouTube Duration Fetching ────────────────────────────

def parse_iso8601_duration(s):
    m = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', s)
    if not m:
        return DEFAULT_TRACK_DURATION
    h  = int(m.group(1) or 0)
    mn = int(m.group(2) or 0)
    sc = int(m.group(3) or 0)
    return h * 3600 + mn * 60 + sc

def fetch_durations_batch(video_ids):
    if not YT_API_KEY:
        return {}
    result = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i:i+50]
        try:
            proxies_dict = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
            resp = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"key": YT_API_KEY, "id": ",".join(batch), "part": "contentDetails"},
                proxies=proxies_dict,
                timeout=10,
            )
            if resp.ok:
                for item in resp.json().get("items", []):
                    dur = item["contentDetails"].get("duration", "")
                    result[item["id"]] = parse_iso8601_duration(dur) if dur else DEFAULT_TRACK_DURATION
        except Exception as e:
            app.logger.warning(f"YT API error: {e}")
        time.sleep(0.05)
    return result

def get_durations(video_ids):
    uncached = [v for v in video_ids if v not in DURATION_CACHE]
    if uncached:
        fetched = fetch_durations_batch(uncached)
        DURATION_CACHE.update(fetched)
        for v in uncached:
            if v not in DURATION_CACHE:
                DURATION_CACHE[v] = DEFAULT_TRACK_DURATION
    return {v: DURATION_CACHE.get(v, DEFAULT_TRACK_DURATION) for v in video_ids}

MAX_ENRICH_ATTEMPTS = 3  # stop re-trying a title after this many real lookups

# Bumped when the matching rules change. Cache entries from an older matcher
# get re-checked once against the current rules (see cache_entry_status).
MATCH_VERSION = 2

TITLE_STOPWORDS = {
    "the", "a", "an", "from", "ft", "feat", "featuring", "official", "video",
    "audio", "lyric", "lyrics", "lyrical", "song", "full", "hd", "4k", "music",
}

def _title_words(s: str) -> list:
    s = re.sub(r'\(.*?\)|\[.*?\]', ' ', (s or "").lower())
    s = re.sub(r'[^\w\s]', ' ', s)
    return [w for w in s.split() if w not in TITLE_STOPWORDS]

def titles_match(source_title: str, found_title: str) -> bool:
    """True if the found song title is (mostly) contained in the title we
    started from. Direction matters: Takeout titles are noisy video titles
    ("Kesariya - Brahmastra | Arijit Singh") that still contain the song
    name, while a wrong match ("How Are You" for "Ammadi Aathadi") or a
    different version ("Andangakka - Afropop Remix") brings in words the
    source never had."""
    found = _title_words(found_title)
    if not found:
        return False
    source = set(_title_words(source_title))
    return sum(w in source for w in found) / len(found) >= 0.6

def _album_core(name) -> str:
    """Album name without extras like "(Original Motion Picture Soundtrack)"."""
    core = re.sub(r'\(.*?\)|\[.*?\]', ' ', (name or "").lower())
    return re.sub(r'[^\w]+', ' ', core).strip()

def same_album(a, b) -> bool:
    core = _album_core(a)
    return bool(core) and core == _album_core(b)

def needs_album_recheck(entry, album_hint) -> bool:
    """Last.fm says this play came from a different album than the version we
    matched (usually we matched the single), and we haven't looked for it yet."""
    if not album_hint or not isinstance(entry, dict) or not entry.get("real_video_id"):
        return False
    return not same_album(album_hint, entry.get("album")) and album_hint not in entry.get("album_hints", [])

def needs_id_recheck(entry, played_video_id) -> bool:
    """The play says exactly which track it was, it isn't the one we matched
    for this title, and we haven't looked that track up yet. Remembering the
    checked IDs stops a song played as both video and audio from flip-flopping."""
    if not played_video_id or not isinstance(entry, dict) or not entry.get("real_video_id"):
        return False
    return (entry["real_video_id"] != played_video_id
            and played_video_id not in entry.get("checked_ids", [])
            and (entry.get("id_misses") or {}).get(played_video_id, 0) < MAX_ID_MISSES)

MAX_ID_MISSES = 3  # give up on a played video that never looks up after this

def note_id_lookup(entry, video_id, found):
    """Remember looking up the played video: once it works it's never needed
    again, but a failure (often a passing YouTube hiccup on the server) is
    tried again on later syncs, a few times at most."""
    if found:
        entry["checked_ids"] = list(dict.fromkeys(entry.get("checked_ids", []) + [video_id]))
    else:
        misses = dict(entry.get("id_misses") or {})
        misses[video_id] = misses.get(video_id, 0) + 1
        entry["id_misses"] = misses

def cache_entry_status(title: str, entry) -> str:
    """'ok' - use as-is; 'stale' - matched by an older, looser matcher and
    fails the current title check; 'unmatched' - YouTube Music never matched
    it (so no album/duration), worth another try; 'retry' - no image yet."""
    if not isinstance(entry, dict):
        return "retry"
    if (entry.get("match_v", 0) < MATCH_VERSION and entry.get("saavn_name")
            and not titles_match(title, entry["saavn_name"])):
        return "stale"
    if entry.get("_enrich_attempts", 0) >= MAX_ENRICH_ATTEMPTS:
        return "ok"
    # A cover from the iTunes fallback used to mark a title as done, so songs
    # looked up while YouTube Music was unreachable never got their album.
    if not entry.get("real_video_id"):
        return "unmatched"
    return "ok" if entry.get("image") else "retry"

# Songs from one album share these, so each album is only fetched once.
_albums_by_id = {}
_album_ids_by_name = {}

def get_album_cached(browse_id):
    album = _albums_by_id.get(browse_id)
    if album is None:
        album = yt_call("get_album", browse_id)
        if album is None:
            return {}
        if len(_albums_by_id) >= 200:
            _albums_by_id.clear()
        _albums_by_id[browse_id] = album
    return album

def find_track_on_album(title, album_name):
    """This song as it appears on the named album, ready for build_match_meta,
    or None. Searching albums finds album versions that a song search misses,
    because the single usually ranks above them."""
    key = album_name.lower()
    if key not in _album_ids_by_name:
        results = yt_call("search", album_name, filter="albums", limit=5) or []
        hit = next((a for a in results[:5] if same_album(album_name, a.get("title"))), None)
        _album_ids_by_name[key] = hit["browseId"] if hit else None
    browse_id = _album_ids_by_name[key]
    if not browse_id:
        return None

    album = get_album_cached(browse_id)
    tracks = album.get("tracks") or []
    words = _title_words(title)
    track = (next((t for t in tracks if _title_words(t.get("title")) == words), None)
             or next((t for t in tracks if titles_match(title, t.get("title", ""))), None))
    if not track or not track.get("videoId"):
        return None
    return {**track, "album": {"name": album.get("title"), "id": browse_id}, "thumbnails": album.get("thumbnails")}

def build_match_meta(match: dict, fallback_title: str, channel_artist: str = "") -> dict:
    """The details saved for a title, from a YouTube Music search result,
    watch-playlist track or album track."""
    artists = [a['name'] for a in match.get('artists') or []]

    # --- Extract Music Directors and block junk like "Various Artists" ---
    music_directors = []
    album_info = match.get('album')
    if album_info and album_info.get('id'):
        try:
            full_album = get_album_cached(album_info['id'])
            album_artists = [a['name'] for a in full_album.get('artists') or []]

            existing_lower = [a.lower() for a in artists]
            for aa in album_artists:
                if not is_junk(aa): # Blocks "Various Artists", "Release", etc.
                    music_directors.append(aa)
                    if aa.lower() not in existing_lower:
                        artists.append(aa)
        except Exception as e:
            app.logger.warning(f"Could not fetch album info for '{fallback_title}': {e}")

    # Fallback: if no album info, assume the channel artist is the director (if valid)
    if not music_directors and channel_artist and not is_junk(channel_artist):
        music_directors.append(channel_artist)

    # FIX: Only use Takeout string if YT Music found zero artists
    if not artists and channel_artist and not is_junk(channel_artist):
        artists.append(channel_artist)

    # Search results call this 'thumbnails', watch-playlist tracks 'thumbnail'.
    images = match.get('thumbnails') or match.get('thumbnail') or []
    image_url = images[-1]['url'] if images else None
    if image_url:
        # Upgrade thumbnail resolution from 120x120 to 1080x1080
        image_url = re.sub(r'=w\d+-h\d+.*', '=w1080-h1080', image_url)

    duration = match.get('duration_seconds')
    if duration is None and match.get('length'):
        parts = match['length'].split(':')
        duration = sum(int(x) * 60 ** i for i, x in enumerate(reversed(parts)))

    return {
        "artist": ", ".join(artists) if artists else "Unknown Artist",
        "saavn_name": match.get('title', fallback_title),
        "album": album_info.get('name') if album_info else None,
        "duration": duration,
        "image": image_url,
        "real_video_id": match.get('videoId'),
        "music_directors": music_directors, # <-- Save MDs separately!
    }

# ── Singles that later came out on an album ──────────────
# Film songs usually come out one by one as singles, each its own "album" on
# YouTube Music, before the soundtrack does. Plays of the single belong with
# the soundtrack once it exists, or one album is scattered over a dozen rows.

FROM_FILM = re.compile(r'[(\[]\s*from\s+["“”\'‘’]?(.+?)["“”\'‘’]?\s*[)\]]', re.IGNORECASE)
COMPILATION = re.compile(
    r"\b(best of|the best|hits?|superhits?|greatest|collections?|essentials?|jukebox|top \d+|anthology|anthems?"
    r"|compilation|playlist|mixtape|mashup|love songs|melod(?:y|ies)|evergreen|classics|party|birthday"
    r"|vol(?:ume)?\.? ?\d+|years of|trending|vibes?|chartbusters?|specials?)\b", re.IGNORECASE)
# A single and an album track with different ones of these in brackets aren't
# the same recording ("Vaama Vaama (Airport Version)").
VERSION_WORDS = {"remix", "reprise", "unplugged", "acoustic", "instrumental", "karaoke", "live", "lofi", "lo",
                 "slowed", "reverb", "extended", "version", "sad", "female", "male", "duet", "mix", "theme"}
LANGUAGES = {"tamil", "telugu", "hindi", "malayalam", "kannada", "bengali", "marathi", "punjabi"}
SPECIAL_EDITION = re.compile(r"\b(deluxe|extended|bonus|expanded|special)\b", re.IGNORECASE)

def film_name(title) -> str:
    """"karuppu" for 'Verappa (From "Karuppu")', else ""."""
    m = FROM_FILM.search(title or "")
    return _album_core(m.group(1)) if m else ""

def _same_film(a, b) -> bool:
    return bool(a and b) and (a == b or a.startswith(b + " ") or b.startswith(a + " "))

def _versions(title) -> set:
    inside = " ".join(re.findall(r"[(\[](.*?)[)\]]", FROM_FILM.sub(" ", title or "")))
    return set(re.findall(r"[a-z]+", inside.lower())) & VERSION_WORDS

def _languages(*texts) -> set:
    return set(re.findall(r"[a-z]+", " ".join(t or "" for t in texts).lower())) & LANGUAGES

def _song_words(title) -> list:
    """Title words, without a language ("Hukum - Tamil" is "Hukum" on Jailer)."""
    words = _title_words(title)
    return [w for w in words if w not in LANGUAGES] or words

def _language_rank(single: set, album: set):
    """0 - right language; higher - less sure; None - another language's
    soundtrack. An unmarked soundtrack is taken as fine for "(Tamil)" only:
    for "(Telugu)" it's usually the original the Telugu one was dubbed from."""
    if single:
        return 0 if single & album else 1 if not album and "tamil" in single else None
    return 2 if album else 0

def named_after_song(title, album) -> bool:
    """Is this "album" just the song's own name, as a single's is?"""
    words = _title_words(re.sub(r"\s*-\s*single$", "", album or "", flags=re.IGNORECASE))
    return bool(words) and words == _title_words(title)

def _people(x) -> list:
    return [a["name"] for a in x.get("artists") or [] if a.get("name")]

def _shares_artist(artists, people) -> bool:
    """By whole words, so "Anirudh" is "Anirudh Ravichander" but "Sia" isn't
    "Asia"."""
    def words(names):
        return [set(re.sub(r"[.,]", "", n.lower()).split()) for n in names]
    return any(a and b and (a <= b or b <= a) for a in words(artists) for b in words(people))

class LookupFailed(Exception):
    """YouTube Music couldn't answer this time, which isn't a "no"."""

def search_or_fail(query, **kwargs):
    found = yt_call("search", query, **kwargs)
    if found is None:
        raise LookupFailed(query)
    return found

_film_albums = {}

def albums_of_film(film, artist):
    key = (film, artist)
    if key not in _film_albums:
        for query in (f"{film} {artist}", film):
            ids = [a["browseId"] for a in search_or_fail(query, filter="albums", limit=10)
                   if a.get("browseId") and _same_film(_album_core(a.get("title")), film) and a.get("type") != "Single"]
            if ids:
                break
        if len(_film_albums) >= 500:
            _film_albums.clear()
        _film_albums[key] = ids
    return _film_albums[key]

def find_single_album(title, artists, single, length=None):
    """The album a single later came out on, as {"album", "image"}, or None.
    Raises LookupFailed or YTMusicUnavailable. YouTube Music's song search
    hides the album's copy of a song that's also a single, so the film's
    soundtrack is looked up by name and its track list checked."""
    words = _song_words(title)
    artists = [a for a in artists if a and not is_junk(a)] or [""]
    clean = re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()
    results = [r for r in search_or_fail(f"{clean} {artists[0]}", filter="songs", limit=20)
               if _song_words(r.get("title")) == words and (r.get("album") or {}).get("id")]

    failed = False
    released = next((r for r in results if r["album"]["name"] == single), None)
    if released:
        release = get_album_cached(released["album"]["id"])
        failed = not release
        if release.get("type") not in (None, "Single"):
            return None  # a real album that shares its title track's name
        length = released.get("duration_seconds") or length

    ours = [r for r in results if _shares_artist(artists, _people(r))]
    own_film = film_name(title) or film_name(single)
    listed = [f for f in dict.fromkeys(film_name(r["title"]) for r in ours) if f]
    if own_film:
        # A film can be renamed after its singles come out, and YouTube Music
        # then lists the same song under the new name only.
        films = [own_film] + ([] if any(_same_film(f, own_film) for f in listed) else listed)
    else:
        films = listed
    hits = [r["album"] for r in ours if r["album"]["name"] != single and not COMPILATION.search(r["album"]["name"] or "")]
    # A dubbed soundtrack turned up, so its original is worth a look too.
    originals = [re.sub(r"\s+", " ", re.sub("|".join(LANGUAGES), " ", _album_core(h["name"]))).strip()
                 for h in hits if not films and _languages(h["name"])]
    browse_ids = [b for f in films + originals if f for b in albums_of_film(f, artists[0])]
    browse_ids += [h["id"] for h in hits]

    featured = [f.strip().lower() for f in re.findall(r"[(\[](?:feat|ft)\.?\s+(.+?)[)\]]", title, re.IGNORECASE)]
    single_langs = _languages(title, single)
    found = []
    for browse_id in list(dict.fromkeys(browse_ids))[:8]:
        album = get_album_cached(browse_id)
        failed = failed or not album
        name, core = album.get("title") or "", _album_core(album.get("title"))
        track = next((t for t in album.get("tracks") or [] if _song_words(t.get("title")) == words
                      and _versions(t.get("title")) == _versions(title)), None)
        if not track or name == single or album.get("type") not in ("Album", "EP"):
            continue
        track_film = film_name(track.get("title"))
        if track_film and not _same_film(track_film, core):
            continue  # a compilation of songs from several films
        langs = _languages(name, track.get("title"))
        language = _language_rank(single_langs, langs)
        if language is None:
            continue
        people = _people(track) + _people(album)
        gap = abs(track["duration_seconds"] - length) if length and track.get("duration_seconds") else None
        if _same_film(own_film, core):
            # Same song name, same film: only a score's short cue could differ.
            if (gap or 0) > 40:
                continue
        elif any(_same_film(f, core) for f in films + [track_film]):
            # The film is only a guess, and one singer can have two songs
            # called "Uyire", so it has to be the same recording.
            if not _shares_artist(artists, people) or gap is None or gap > 3:
                continue
        elif (films or album["type"] != "Album" or gap is None or gap > 3 or COMPILATION.search(name)
                or len({f for f in (film_name(t.get("title")) for t in album["tracks"]) if f}) > 1
                or not _shares_artist(artists[:1], _people(album))
                or not all(f in " ".join(people + [track["title"]]).lower() for f in featured)):
            continue  # no film name to go by, so everything else has to fit
        found.append(((language, bool(films) and core not in films, (gap or 0) > 3, bool(SPECIAL_EDITION.search(name)),
                       album["type"] != "Album", int(album.get("year") or 9999)),
                      frozenset(langs), name, album_cover(album)))
    if found:
        best = min(found, key=lambda f: f[0])
        # With only dubbed soundtracks, there's no telling which one it was.
        if best[0][0] < 2 or len({langs for _, langs, _, _ in found}) == 1:
            return {"album": best[2], "image": best[3]}
    elif failed:
        raise LookupFailed(title)
    return None

# (song title, the single's own "album") -> {"album", "image", "checked"};
# "album" is None while the single isn't on one.
SINGLE_ALBUMS = {}
SINGLE_RECHECK_NEW = 3 * 86400   # soundtracks mostly follow their singles within weeks,
SINGLE_RECHECK_OLD = 30 * 86400  # so ones you still play are checked more often
_singles_lock = threading.Lock()

def load_single_albums():
    if not DATABASE_URL: return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT title, single, album, image, checked FROM single_albums")
                for title, single, album, image, checked in cur.fetchall():
                    SINGLE_ALBUMS[(title, single)] = {"album": album, "image": image, "checked": checked}
    except Exception as e:
        app.logger.warning(f"Could not load the singles' albums: {e}")

def save_single_albums(keys):
    if not keys or not DATABASE_URL: return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                execute_values(cur, """
                    INSERT INTO single_albums (title, single, album, image, checked) VALUES %s
                    ON CONFLICT (title, single) DO UPDATE
                    SET album = EXCLUDED.album, image = EXCLUDED.image, checked = EXCLUDED.checked
                """, [(*k, *(SINGLE_ALBUMS[k][f] for f in ("album", "image", "checked"))) for k in keys])
            conn.commit()
    except Exception as e:
        app.logger.error(f"Could not save the singles' albums: {e}")

def single_needs_check(key, last_played) -> bool:
    known = SINGLE_ALBUMS.get(key)
    if not known:
        return True
    still_played = (datetime.now(timezone.utc) - last_played).days < 60
    return not known["album"] and time.time() - known["checked"] > (
        SINGLE_RECHECK_NEW if still_played else SINGLE_RECHECK_OLD)

def check_single(single):
    key, artists, length = single["key"], single["artists"], single["duration"]
    try:
        found = find_single_album(key[0], artists, key[1], length)
    except LookupFailed:
        return None  # not saved, so the next sync tries again
    SINGLE_ALBUMS[key] = {**(found or {"album": None, "image": None}), "checked": time.time()}
    return key

def check_singles_in_background(singles):
    """Look for the albums of singles in plays just synced. The first run has
    hundreds to check, so the sync doesn't wait: the plays move next sync."""
    due = [s for s in singles if single_needs_check(s["key"], s["played"])]
    if not due or not _singles_lock.acquire(blocking=False):
        return None
    due.sort(key=lambda s: s["played"], reverse=True)

    def run():
        done = moved = 0
        try:
            # A soundtrack may be out, or have more songs, since last time.
            _film_albums.clear()
            _albums_by_id.clear()
            with ThreadPoolExecutor(max_workers=2) as executor:
                for i in range(0, len(due), 20):
                    keys = [k for k in executor.map(check_single, due[i:i + 20]) if k]
                    save_single_albums(keys)
                    done += len(keys)
                    moved += sum(1 for k in keys if SINGLE_ALBUMS[k]["album"])
        except YTMusicUnavailable:
            pass  # the rest are still due on the next sync
        except Exception as e:
            app.logger.error(f"Checking singles failed: {e}", exc_info=True)
        finally:
            _singles_lock.release()
            app.logger.info(f"Checked {done} of {len(due)} singles: {moved} are now on an album")

    app.logger.info(f"Checking {len(due)} singles for a later album...")
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread

def album_cover(album):
    images = album.get("thumbnails") or []
    return re.sub(r'=w\d+-h\d+.*', '=w1080-h1080', images[-1]["url"]) if images else None

def lookup_metadata(title: str, channel_artist: str, video_id: str, album_hint: str = None,
                    exact_id: bool = False) -> dict:
    """exact_id: video_id is the track that was actually played (sent by the
    scrobbler), not a guess, so it's looked up directly."""
    prior_attempts = 0
    # A Last.fm play's stored ID came from our own earlier match, not the play.
    trust_video_id = exact_id or not album_hint
    cached = ARTIST_CACHE.get(title) if isinstance(ARTIST_CACHE.get(title), dict) else None
    album_recheck = id_recheck = False
    if cached:
        status = cache_entry_status(title, cached)
        album_recheck = status == "ok" and needs_album_recheck(cached, album_hint)
        id_recheck = status == "ok" and exact_id and needs_id_recheck(cached, video_id)
        if status == "ok" and not album_recheck and not id_recheck:
            return cached
        if status == "stale":
            # The record's stored video_id was taken from this wrong match,
            # so looking it up by ID would just return the wrong song again.
            trust_video_id = exact_id
        elif status != "ok":
            prior_attempts = cached.get("_enrich_attempts", 0)

    clean_title = re.sub(r'(?i)\(.*?lyrical.*?\)|\[.*?official.*?\]|\(.*?audio.*?\]|\(feat\..*?\)', '', title)
    clean_title = re.sub(r'\(.*?\)|\[.*?\]', '', clean_title).strip()

    best_match = None
    meta = None
    ytm_unavailable = False
    exact_found = False

    try:
        # 0. The scrobbler sent the exact track, so there's nothing to guess.
        # resolve_video_track, because the watch playlist alone often fails
        # from the server's IP (it did for the first ListenBrainz plays).
        if exact_id and video_id:
            best_match = resolve_video_track(video_id)
            if best_match and not best_match.get("album") and album_hint:
                # Found the song but not its album: the album it was played
                # from has this exact video, with the album details.
                on_album = find_track_on_album(title, album_hint)
                if on_album and on_album.get("videoId") == video_id:
                    best_match = on_album
            exact_found = bool(best_match)
            if id_recheck and not best_match:
                note_id_lookup(cached, video_id, False)
                return cached

        # 0b. The scrobble says which album this came from, so look for that
        # version. Otherwise the first title match wins, usually the single.
        if album_hint and not best_match:
            best_match = find_track_on_album(title, album_hint)
            if not best_match:
                results = yt_call("search", f"{clean_title} {album_hint}", filter="songs", limit=10) or []
                best_match = next((r for r in results[:10] if titles_match(title, r.get('title', ''))
                                   and same_album(album_hint, (r.get('album') or {}).get('name'))), None)
            if album_recheck and not best_match:
                # YouTube Music doesn't have that version: keep the current
                # match, and don't search for this album again.
                cached["album_hints"] = cached.get("album_hints", []) + [album_hint]
                return cached

        # 1. Try Exact Video ID match first (Only for YouTube Takeout records)
        if not best_match and trust_video_id and not exact_id and video_id and not str(video_id).startswith("lfm_"):
            watch_playlist = yt_call("get_watch_playlist", videoId=video_id)
            tracks = (watch_playlist or {}).get("tracks", [])
            if tracks:
                best_match = tracks[0]

        # 2. If video ID lookup failed or returned nothing, fallback to text Search
        if not best_match:
            # Last.fm credits list everyone ("Yuvan Shankar Raja, Silambarasan
            # TR, T. Rajendar, ..."), which drowns the title in the search.
            # Title + main artist finds the right song far more reliably.
            primary_artist = "" if is_junk(channel_artist) else (split_artists(channel_artist) or [""])[0]
            queries = [(f"{clean_title} {primary_artist}".strip(), "songs"),
                       (f"{clean_title} {primary_artist}".strip(), "videos")]
            if primary_artist:
                queries.append((clean_title, "songs"))

            for query, search_filter in queries:
                results = yt_call("search", query, filter=search_filter, limit=5) or []
                # Take the first result whose TITLE matches. The old check
                # accepted any shared word incl. artist names, so any song by
                # the same composer passed and replaced the real one.
                best_match = next((r for r in results[:5] if titles_match(title, r.get('title', ''))), None)
                if best_match:
                    break
                if results:
                    app.logger.warning(f"Rejected false match: {clean_title} -> {results[0].get('title', '')}")
    except YTMusicUnavailable:
        ytm_unavailable = True
        if cached:
            # Couldn't reach YouTube Music at all - keep what we had and try
            # again on a later sync, rather than overwriting it with fallbacks.
            return cached

    if best_match:
        meta = build_match_meta(best_match, clean_title, channel_artist)

    # If YT Music search found nothing, try Last.fm as metadata source
    if not meta:
        lfm_meta = lookup_metadata_lastfm(clean_title, channel_artist)
        if lfm_meta:
            meta = lfm_meta
        else:
            # Ultimate Fallback
            fallback = channel_artist if not is_junk(channel_artist) else "Unknown Artist"
            meta = {"artist": fallback, "image": None}

    # 🚀 THE MASTER THUMBNAIL INJECTOR 🚀
    # If we STILL don't have an image, force iTunes to find one!
    if not meta.get("image"):
        print(f"\n[IMG] Image missing for '{clean_title}'. Booting up iTunes Injector...")
        itunes_img = fetch_itunes_thumbnail(clean_title, channel_artist)
        if itunes_img:
            print(f"   OK SUCCESS! iTunes found the cover: {itunes_img}")
            meta["image"] = itunes_img
        else:
            print(f"   X FAILED! iTunes couldn't find a cover either.")

    if ytm_unavailable:
        # Brand-new title during an outage: keep the fallback for now, but
        # this wasn't a real attempt - it stays 'unmatched' and is retried.
        if prior_attempts:
            meta["_enrich_attempts"] = prior_attempts
    elif not best_match or not meta.get("image"):
        meta["_enrich_attempts"] = prior_attempts + 1
    if album_hint and not ytm_unavailable:
        meta["album_hints"] = (cached or {}).get("album_hints", []) + [album_hint]
    if exact_id and not ytm_unavailable:
        for key in ("checked_ids", "id_misses"):
            if (cached or {}).get(key):
                meta[key] = cached[key]
        note_id_lookup(meta, video_id, exact_found)
    meta["match_v"] = MATCH_VERSION

    # Save to Database and Return
    ARTIST_CACHE[title] = meta
    return meta

def fetch_itunes_thumbnail(title: str, context: str) -> str:
    """Fetches the 500x500 thumbnail from the official iTunes API."""
    try:
        query = f"{title} {context}".strip() if not is_junk(context) else title
        print(f"   [SEARCH] Searching iTunes API for: {query}") # <--- DEBUG LOG
        
        resp = requests.get(
            "https://itunes.apple.com/search",
            params={"term": query, "entity": "song", "limit": 1},
            timeout=5
        )
        if resp.status_code == 200:
            data = resp.json()
            if data.get("resultCount", 0) > 0:
                img = data["results"][0].get("artworkUrl100")
                if img:
                    return img.replace("100x100bb.jpg", "500x500bb.jpg")
        print("   X iTunes API returned no results.")
    except Exception as e:
        print(f"   ⚠️ iTunes API Exception: {e}")
        
    return None

def lookup_metadata_lastfm(title: str, channel_artist: str) -> dict:
    if not LASTFM_API_KEY or lastfm_refusing():
        return None
    
    queries = (
        [{"track": title, "artist": channel_artist}, {"track": title}]
        if not is_junk(channel_artist)
        else [{"track": title}]
    )

    for params in queries:
        try:
            resp = requests.get(
                "https://ws.audioscrobbler.com/2.0/",
                params={"method": "track.search", "api_key": LASTFM_API_KEY,
                        "format": "json", "limit": 1, **params},
                timeout=5,
            )
            if resp.status_code == 403 and resp.json().get("error") == LASTFM_PRO_REQUIRED:
                mark_lastfm_refusing()
                return None
            if resp.ok:
                tracks = resp.json().get("results", {}).get("trackmatches", {}).get("track", [])
                if tracks:
                    match = tracks[0]
                    artist = match.get("artist", "").strip()
                    
                    if artist and not is_junk(artist):
                        app.logger.info(f"[LastFM] Found fallback for '{title}' → {artist}")
                        return {
                            "artist": artist,
                            "saavn_name": match.get("name"),
                            "album": None, 
                            "duration": None, 
                            "image": None # <--- Let the Master Injector handle this! 
                       }
        except Exception as e:
            app.logger.warning(f"[LastFM] Exception for '{title}': {e}")
            
    return None

def load_track_overrides(user_id):
    """{title: meta} for songs this user has corrected by hand."""
    if not user_id or not DATABASE_URL:
        return {}
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT title, meta FROM track_overrides WHERE username = %s", (user_id,))
                return {t: m if isinstance(m, dict) else json.loads(m) for t, m in cur.fetchall()}
    except Exception as e:
        app.logger.error(f"Could not load song corrections: {e}")
        return {}

def enrich_artists(records: list, user_id: str) -> list:
    """Fill in every play's details. Returns the singles among them, for
    check_singles_in_background."""
    overrides = load_track_overrides(user_id)
    seen, stale = {}, {}
    considered = set(overrides)
    # Newest first, so the plays you actually see at the top get fixed first.
    # Each title is only judged on its newest play: details are saved per
    # title, so if it was played from two albums the latest one sets the cover.
    for r in sorted(records, key=lambda x: x["timestamp"], reverse=True):
        title = r["title"]
        if title in considered:
            continue
        considered.add(title)
        entry = ARTIST_CACHE.get(title)
        album_hint = r.get("scrobbled_album")
        played_id = r.get("played_video_id")
        details = (r["artist"], played_id or r["video_id"], album_hint, bool(played_id))
        status = cache_entry_status(title, entry)
        if status == "retry":
            seen[title] = details
        elif (status in ("stale", "unmatched") or needs_album_recheck(entry, album_hint)
              or needs_id_recheck(entry, played_id)):
            stale[title] = details

    # Wrong matches and titles YouTube Music never matched are re-checked a
    # batch at a time so a single sync can't blow past the request timeout;
    # the rest heal on later syncs. Genuinely new titles are never deferred.
    # Skipped entirely while YouTube Music is known to be unreachable.
    STALE_PER_SYNC = 40
    if time.time() < _ytm_state["down_until"]:
        stale = {}
    if stale:
        app.logger.info(f"Re-checking {min(len(stale), STALE_PER_SYNC)} of {len(stale)} titles missing album details")
    uncached = [(t, *details) for t, details in seen.items()]
    uncached += [(t, *details) for t, details in list(stale.items())[:STALE_PER_SYNC]]
    
    total = len(uncached)
    # Say what's actually happening: a sync with no new songs can still spend
    # time re-checking older ones.
    lookup_label = "Looking up your new songs..." if seen else "Filling in missing song details..."
    if total:
        set_progress(user_id, lookup_label, 0, total)

    app.logger.info(f"Looking up {len(seen)} new and {total - len(seen)} older titles for {user_id}...")

    # SCALED DOWN PARALLEL FETCHING (Optimized for 1GB RAM / proxied requests)
    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(lookup_metadata, *details) for details in uncached]
        for i, future in enumerate(as_completed(futures)):
            set_progress(user_id, lookup_label, i + 1, total)

    if uncached:
        save_cache()

    set_progress(user_id, "Saving your plays...")

    singles, is_single = {}, {}
    for r in records:
        override = overrides.get(r["title"])
        meta = override or ARTIST_CACHE.get(r["title"], {"artist": r["artist"]})
        if isinstance(meta, str):
            meta = {"artist": meta}

        r["artists"]    = split_artists(meta.get("artist", r["artist"]))
        r["artist"]     = r["artists"][0]
        r["saavn_name"] = meta.get("saavn_name")
        r["corrected"]  = bool(override)
        # The user's correction wins, then the album this play really came
        # from, then whichever version of the song we matched for this title.
        # (A picked song can lack an album when YouTube Music only has its
        # song page, so fall back to Last.fm's for that play.)
        if override:
            r["album"] = meta.get("album") or r.get("scrobbled_album")
        else:
            r["album"] = r.get("scrobbled_album") or meta.get("album") or r.get("album")
        
        # --- 2. EVERYTHING ELSE: Trust YouTube Music FIRST for higher quality data ---
        r["music_directors"] = meta.get("music_directors", [])
        
        if meta.get("real_video_id"):
            r["video_id"] = meta["real_video_id"]
        
        raw_dur = meta.get("duration")
        try:
            r["duration"] = int(raw_dur) if raw_dur else None
        except (ValueError, TypeError):
            r["duration"] = None
            
        # Trust YT Music's high-res thumbnails first, fallback to Last.fm if YT fails
        r["image"]      = meta.get("image") or r.get("image")

        # --- 3. A single that's since come out on an album belongs there ---
        if override and override.get("album"):
            continue  # picked by hand
        key = (r["title"], r["album"])
        if key not in is_single:
            is_single[key] = named_after_song(*key)
        if is_single[key] and (key not in singles or r["timestamp"] > singles[key]["played"]):
            singles[key] = {"key": key, "artists": r["artists"], "duration": r["duration"], "played": r["timestamp"]}
        moved = SINGLE_ALBUMS.get(key)
        if moved and moved["album"]:
            r["album"] = moved["album"]
        else:
            # Already on the album, but the cover we have may be the single's.
            moved = SINGLE_ALBUMS.get((r["title"], meta.get("album")))
        if moved and moved["album"] == r["album"] and moved["image"]:
            r["image"] = moved["image"]

    return list(singles.values())

# ── Parsing ──────────────────────────────────────────────

def extract_video_id(url):
    if url and "watch?v=" in url:
        vid = url.split("watch?v=")[-1].split("&")[0]
        return vid if len(vid) == 11 else None
    return None

def parse_entries(raw_entries):
    records = []
    for e in raw_entries:
        if e.get("header") != "YouTube Music":
            continue
        title = e.get("title", "")
        if title.startswith("Watched "):
            title = title[8:]
        url      = e.get("titleUrl", "")
        video_id = extract_video_id(url)
        if not video_id:
            continue
        try:
            ts = datetime.fromisoformat(e["time"].replace("Z", "+00:00"))
        except Exception:
            continue

        raw_artist = ""
        subtitles  = e.get("subtitles", [])
        if subtitles:
            raw_artist = subtitles[0].get("name", "")
            raw_artist = raw_artist.replace(" - Topic", "").strip()

        artist = raw_artist or "Unknown Artist"
        records.append({
            "title":      title,
            "video_id":   video_id,
            "artist":     artist,
            "artists":    [artist],
            "timestamp":  ts,
            "year_month": ts.strftime("%Y-%m"),
            "date":       ts.strftime("%Y-%m-%d"),
        })
    return records

# ── History Persistence & Last.fm ────────────────────────

def load_history(username):
    if not username or not DATABASE_URL: return []
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT record_data FROM listens WHERE username = %s ORDER BY played_at ASC", (username,))
                records = []
                for row in cur.fetchall():
                    rec = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    rec['timestamp'] = datetime.fromisoformat(rec['timestamp'])
                    records.append(rec)
                return records
    except Exception as e:
        app.logger.error(f"DB History load error: {e}")
        return []

def save_history(username, records):
    if not username or not records or not DATABASE_URL: return
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                query = """
                    INSERT INTO listens (username, video_id, title, played_at, record_data)
                    VALUES %s
                    ON CONFLICT (username, title, played_at) DO NOTHING
                """
                values = []
                for r in records:
                    row = r.copy()
                    # Directly update the dictionary so json.dumps doesn't choke
                    if isinstance(row["timestamp"], datetime):
                        row["timestamp"] = row["timestamp"].isoformat()
                    
                    values.append((
                        username, 
                        row.get("video_id"), 
                        row.get("title"), 
                        row["timestamp"], 
                        json.dumps(row)
                    ))
                # EXTREME SPEEDUP: This inserts all records in one network trip
                execute_values(cur, query, values)
            conn.commit()
    except Exception as e:
        app.logger.error(f"DB History save error: {e}")

SAME_PLAY_WINDOW = 180  # seconds

def _real_video_ids(r):
    return {v for v in (r.get("played_video_id"), r.get("video_id")) if v and not str(v).startswith("lfm_")}

def _minute_key(r):
    return f"{r['title']}_{r['timestamp'].strftime('%Y%m%d%H%M')}"

def merge_records(existing, new_records):
    """existing plus the plays in new_records we don't already have."""
    # 1. Same title in the same minute is the same play.
    used = set()  # existing plays that already matched a new one
    slots_by_key = defaultdict(list)
    for i, r in enumerate(existing):
        slots_by_key[_minute_key(r)].append(i)
    candidates = []
    for r in new_records:
        slots = slots_by_key.get(_minute_key(r))
        if slots is None:
            candidates.append(r)
            continue
        free = next((i for i in slots if i not in used), None)
        if free is not None:
            used.add(free)

    # 2. Takeout and a scrobbler can name the same play differently (video
    # title vs. another-language title) and time it a little apart, so the
    # same video within a few minutes is one play too. Closest pairs match
    # first and each existing play matches only once, so a song on repeat
    # still counts every time.
    times_by_id = defaultdict(list)  # video ID -> sorted [(unix time, index)]
    for i, r in enumerate(existing):
        for vid in _real_video_ids(r):
            times_by_id[vid].append((r["timestamp"].timestamp(), i))
    for plays in times_by_id.values():
        plays.sort()
    pairs = []
    for n, r in enumerate(candidates):
        t = r["timestamp"].timestamp()
        for vid in _real_video_ids(r):
            plays = times_by_id.get(vid)
            if not plays:
                continue
            k = bisect_left(plays, (t - SAME_PLAY_WINDOW, -1))
            while k < len(plays) and plays[k][0] <= t + SAME_PLAY_WINDOW:
                pairs.append((abs(plays[k][0] - t), n, plays[k][1]))
                k += 1
    duplicate = set()
    for _, n, i in sorted(pairs):
        if n not in duplicate and i not in used:
            duplicate.add(n)
            used.add(i)

    merged = list(existing)
    seen = set(slots_by_key)
    for n, r in enumerate(candidates):
        key = _minute_key(r)
        if n not in duplicate and key not in seen:
            seen.add(key)
            merged.append(r)
    merged.sort(key=lambda x: x["timestamp"])
    return merged

# ── Analytics ────────────────────────────────────────────

def compute_top_artists_by_minutes(records, durations, limit=10):
    artist_minutes = defaultdict(float)
    for r in records:
        dur = durations.get(r["video_id"], DEFAULT_TRACK_DURATION)
        for artist in r.get("artists", [r["artist"]]):
            artist_minutes[artist] += dur / 60
    sorted_a = sorted(artist_minutes.items(), key=lambda x: x[1], reverse=True)
    return [{"name": a, "minutes": round(m, 1)} for a, m in sorted_a[:limit]]

def compute_top_music_directors(records, durations):
    md_minutes = defaultdict(float)
    for r in records:
        dur = durations.get(r["video_id"], DEFAULT_TRACK_DURATION)
        mds = r.get("music_directors") or [r["artist"]] # Fallback to artist if no MD
        for md in mds:
            md_minutes[md] += dur / 60
    sorted_md = sorted(md_minutes.items(), key=lambda x: x[1], reverse=True)
    return [{"name": a, "minutes": round(m, 1)} for a, m in sorted_md[:10]]

def compute_top_songs_by_plays(records, durations, limit=10):
    # One entry per song, even when some plays came from the single and some
    # from the album. Shown under whichever version was played most.
    song_plays = Counter()
    version_plays = defaultdict(Counter)
    version_meta = {}
    for r in records:
        dur = durations.get(r["video_id"], DEFAULT_TRACK_DURATION)
        if dur >= MIN_PLAY_SECONDS:
            title = r.get("saavn_name") or r["title"]
            key = song_key(r)
            song_plays[key] += 1
            version_plays[key][title] += 1
            if (key, title) not in version_meta:
                # Join all the featured artists back together with a comma!
                full_artist_string = ", ".join(r.get("artists", [r["artist"]]))
                version_meta[(key, title)] = {"name": title, "artist": full_artist_string, "video_id": r["video_id"], "image": r.get("image")}

    return [{**version_meta[(k, version_plays[k].most_common(1)[0][0])], "plays": p}
            for k, p in song_plays.most_common(limit)]

def compute_streak(records):
    if not records:
        return None
    artist_plays = defaultdict(int)
    for r in records:
        artist_plays[r["artist"]] += 1
    top = max(artist_plays, key=lambda a: artist_plays[a])
    dates = sorted(set(
        datetime.strptime(r["date"], "%Y-%m-%d").date()
        for r in records if r["artist"] == top
    ))
    if not dates:
        return None
    best = cur = 1
    best_s = cur_s = dates[0]
    best_e = dates[0]
    for i in range(1, len(dates)):
        if (dates[i] - dates[i-1]).days == 1:
            cur += 1
            if cur > best:
                best, best_s, best_e = cur, cur_s, dates[i]
        else:
            cur, cur_s = 1, dates[i]
    return {"artist": top, "days": best,
            "start": best_s.strftime("%b %d"), "end": best_e.strftime("%b %d")}

def compute_top_albums_by_plays(records, durations):
    # Grouped by album alone: soundtrack songs often lead with different
    # artists, and grouping by artist too split one album across many rows.
    album_plays = Counter()
    album_artists = defaultdict(Counter)
    for r in records:
        dur = durations.get(r["video_id"], DEFAULT_TRACK_DURATION)
        if dur >= MIN_PLAY_SECONDS and r.get("album"):
            album_plays[r["album"]] += 1
            album_artists[r["album"]][r["artist"]] += 1

    return [{"name": album, "artist": album_artists[album].most_common(1)[0][0], "plays": plays}
            for album, plays in album_plays.most_common(10)]

def compute_throwback(all_months, target_month):
    try:
        y, mo = map(int, target_month.split("-"))
        ref_month = (datetime(y, mo, 1) - timedelta(days=85)).strftime("%Y-%m")
    except Exception:
        return None
    if ref_month not in all_months:
        return None
        
    ref_plays, ref_meta, cur_plays = defaultdict(int), {}, defaultdict(int)
    
    for r in all_months[ref_month]:
        key = song_key(r)
        ref_plays[key] += 1
        ref_meta[key] = (r.get('saavn_name') or r['title'], r["artist"], r["video_id"])
        
    for r in all_months[target_month]:
        key = song_key(r)
        cur_plays[key] += 1
        
    top_then = sorted(ref_plays.items(), key=lambda x: x[1], reverse=True)[:5]
    if not top_then:
        return None
        
    best_drop, best = -1, None
    for k, pt_ in top_then:
        pn_ = cur_plays.get(k, 0)
        if pt_ - pn_ > best_drop:
            best_drop, best = pt_ - pn_, (k, pt_, pn_)
            
    if not best:
        return None
        
    k, pt, pn = best
    title, artist, vid = ref_meta[k]
    return {"song": title, "artist": artist, "video_id": vid,
            "plays_then": pt, "plays_now": pn, "ref_month": ref_month}

def compute_weekly_breakdown(records, durations, year, month):
    week_minutes = defaultdict(float)
    for r in records:
        wk = (r["timestamp"].day - 1) // 7 + 1
        week_minutes[wk] += durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60
    last_day = calendar.monthrange(year, month)[1]
    return [{"week": w, "label": f"Week {w}",
             "range": f"{(w-1)*7+1}–{min(w*7, last_day)}",
             "minutes": round(week_minutes[w], 1)}
            for w in sorted(week_minutes)]

def compute_monthly_breakdown(records, durations, year):
    month_minutes = defaultdict(float)
    for r in records:
        mo = r["timestamp"].month
        month_minutes[mo] += durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60
    
    MONTH_NAMES = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']
    return [{"month": m, "label": MONTH_NAMES[m - 1], "range": f"{year}", "minutes": round(month_minutes.get(m, 0), 1)}
            for m in range(1, 13)]

def compute_day_of_week(records, durations):
    DAYS = ["Monday","Tuesday","Wednesday","Thursday","Friday","Saturday","Sunday"]
    day_m = defaultdict(float)
    for r in records:
        day_m[r["timestamp"].weekday()] += durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60
    return [{"day": DAYS[d], "short": DAYS[d][:3], "minutes": round(day_m[d], 1)} for d in range(7)]

def compute_hour_heatmap(records, durations):
    hour_m = defaultdict(float)
    for r in records:
        hour_m[r["timestamp"].hour] += durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60
    return [{"hour": h, "label": f"{h:02d}:00", "minutes": round(hour_m[h], 1)} for h in range(24)]

# ── Highlights (Spotify-Wrapped-style extras) ────────────
# Hour windows match the Time of Day slots in the frontend capsules.
PERSONAS = [
    (range(0, 6),   "Night Owl",         "🦉", "The world sleeps, your playlist doesn't."),
    (range(6, 12),  "Early Bird",        "🌅", "Every day starts with a soundtrack."),
    (range(12, 17), "Daydreamer",        "☀️", "Your music peaks while the sun is up."),
    (range(17, 21), "Sunset Chaser",     "🌆", "Music is how you unwind."),
    (range(21, 24), "Midnight Wanderer", "🌃", "When the day is done, the music starts."),
]
SESSION_GAP = timedelta(minutes=30)  # a longer pause between plays ends a session

def get_user_tz(tz_name):
    try:
        return ZoneInfo(tz_name) if tz_name else timezone.utc
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc

FROM_TAG = re.compile(r'\s*[\(\[]\s*(?:from|feat\.?|ft\.?|featuring)\s+[^\)\]]*[\)\]]', re.IGNORECASE)

def song_base_name(name):
    """'Killin' 'em (From "Scene")' -> "Killin' 'em". The single and the
    album track are the same song, and so is a "(feat. X)" credit. Real
    variants ("Orchestral Version", "Punjabi Version") stay separate."""
    return re.sub(r"\s+", " ", FROM_TAG.sub("", name or "")).strip().lower()

def song_key(r):
    return f"{song_base_name(r.get('saavn_name') or r['title'])}_{r['artist']}"

def _day_label(d):
    return f"{d:%b} {d.day}"

def _time_label(ts):
    return f"{ts.hour % 12 or 12}:{ts.minute:02d} {'AM' if ts.hour < 12 else 'PM'}"

def compute_highlights(records, durations, seen_artists, seen_songs, is_first_period):
    """records: this period's plays; seen_artists / seen_songs: everything
    played before this period (for discoveries)."""
    if not records:
        return None
    dur = lambda r: durations.get(r["video_id"], DEFAULT_TRACK_DURATION)
    recs = sorted(records, key=lambda r: r["timestamp"])
    total_min = sum(dur(r) for r in recs) / 60 or 1

    # Listening personality: which part of the day you listen most in.
    slot_min = [sum(dur(r) for r in recs if r["timestamp"].hour in hours) / 60 for hours, *_ in PERSONAS]
    peak = max(range(len(PERSONAS)), key=lambda i: slot_min[i])
    _, name, emoji, blurb = PERSONAS[peak]
    persona = {"name": name, "emoji": emoji, "blurb": blurb,
               "share": round(slot_min[peak] / total_min * 100)}

    # Discoveries: artists / songs never played before this period.
    new_artist_min = defaultdict(float)
    new_song_plays = defaultdict(int)
    new_song_meta = {}
    for r in recs:
        if r["artist"] not in seen_artists:
            new_artist_min[r["artist"]] += dur(r) / 60
        k = song_key(r)
        if k not in seen_songs:
            new_song_plays[k] += 1
            new_song_meta.setdefault(k, {"name": r.get("saavn_name") or r["title"], "artist": r["artist"], "image": r.get("image")})
    top_new_artist = max(new_artist_min.items(), key=lambda x: x[1], default=None)
    top_new_song = max(new_song_plays.items(), key=lambda x: x[1], default=None)
    discovery = {
        "first_period": is_first_period,
        "new_artists": len(new_artist_min),
        "new_songs": len(new_song_plays),
        "new_song_share": round(sum(new_song_plays.values()) / len(recs) * 100),
        "top_new_artist": {"name": top_new_artist[0], "minutes": round(top_new_artist[1], 1)} if top_new_artist else None,
        "top_new_song": {**new_song_meta[top_new_song[0]], "plays": top_new_song[1]} if top_new_song else None,
    }

    # On repeat: the song you looped the most within a single day.
    per_day_song = defaultdict(int)
    for r in recs:
        per_day_song[(r["date"], song_key(r))] += 1
    (rep_date, rep_key), rep_plays = max(per_day_song.items(), key=lambda x: x[1])
    rep = next(r for r in recs if r["date"] == rep_date and song_key(r) == rep_key)
    on_repeat = {"name": rep.get("saavn_name") or rep["title"], "artist": rep["artist"], "image": rep.get("image"),
                 "plays": rep_plays, "date": _day_label(rep["timestamp"])} if rep_plays >= 3 else None

    # Biggest day.
    day_min, day_plays, day_ts = defaultdict(float), defaultdict(int), {}
    for r in recs:
        day_min[r["date"]] += dur(r) / 60
        day_plays[r["date"]] += 1
        day_ts.setdefault(r["date"], r["timestamp"])
    big = max(day_min, key=day_min.get)
    biggest_day = {"date": _day_label(day_ts[big]), "weekday": f"{day_ts[big]:%A}",
                   "minutes": round(day_min[big], 1), "plays": day_plays[big]}

    # Longest session: plays with no pause longer than SESSION_GAP between them.
    best = cur = None
    for r in recs:
        if cur and r["timestamp"] - cur["last"] <= SESSION_GAP:
            cur["minutes"] += dur(r) / 60
            cur["tracks"] += 1
            cur["last"] = r["timestamp"]
        else:
            cur = {"start": r["timestamp"], "last": r["timestamp"], "minutes": dur(r) / 60, "tracks": 1}
        if not best or cur["minutes"] > best["minutes"]:
            best = dict(cur)
    longest_session = {"minutes": round(best["minutes"], 1), "tracks": best["tracks"],
                       "date": _day_label(best["start"]), "start": _time_label(best["start"])}

    # Listening streak: most consecutive days with at least one play.
    days = sorted({r["timestamp"].date() for r in recs})
    run = best_run = 1
    run_start = best_start = best_end = days[0]
    for prev, d in zip(days, days[1:]):
        if (d - prev).days == 1:
            run += 1
        else:
            run, run_start = 1, d
        if run > best_run:
            best_run, best_start, best_end = run, run_start, d
    listening_streak = {"days": best_run, "start": _day_label(best_start), "end": _day_label(best_end)}

    return {"persona": persona, "discovery": discovery, "on_repeat": on_repeat,
            "biggest_day": biggest_day, "longest_session": longest_session,
            "listening_streak": listening_streak}

def compute_artist_profiles(records, durations, names):
    """All-time deep-dive for the given artists: first listen, totals,
    month-by-month minutes and their most-played songs. Counts every play
    where they're credited or are the music director."""
    profiles = {n: {"minutes": 0.0, "plays": 0, "first": None,
                    "monthly": defaultdict(float), "songs": defaultdict(int)} for n in names}
    for r in sorted(records, key=lambda x: x["timestamp"]):
        mins = durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60
        credited = set(r.get("artists") or [r["artist"]]) | set(r.get("music_directors") or [])
        for name in credited & profiles.keys():
            p = profiles[name]
            p["minutes"] += mins
            p["plays"] += 1
            p["first"] = p["first"] or r
            p["monthly"][r["year_month"]] += mins
            p["songs"][r.get("saavn_name") or r["title"]] += 1
    out = {}
    for name, p in profiles.items():
        if not p["first"]:
            continue
        first = p["first"]
        out[name] = {
            "minutes": round(p["minutes"], 1),
            "plays": p["plays"],
            "first_heard": {"date": f"{_day_label(first['timestamp'])}, {first['timestamp'].year}",
                            "song": first.get("saavn_name") or first["title"]},
            "monthly": [{"month": m, "minutes": round(v, 1)} for m, v in sorted(p["monthly"].items())],
            "top_songs": [{"name": s, "plays": n} for s, n in sorted(p["songs"].items(), key=lambda x: -x[1])[:5]],
        }
    return out

def compute_all_time(records, durations, monthly_stats, yearly_stats):
    if not records:
        return None
    first = min(records, key=lambda r: r["timestamp"])["timestamp"]
    top_artists = compute_top_artists_by_minutes(records, durations, limit=50)

    # "How your taste shifted": each month's #1 artist and song.
    timeline = []
    for mk in sorted(monthly_stats):
        ms = monthly_stats[mk]
        y, mo = map(int, mk.split("-"))
        timeline.append({
            "month": mk,
            "label": f"{calendar.month_abbr[mo]} {y}",
            "minutes": ms["total_minutes"],
            "plays": ms["total_plays"],
            "top_artist": (ms["top_artists"] or [{}])[0].get("name"),
            "top_song": (ms["top_songs"] or [{}])[0].get("name"),
        })

    # Deep-dive profiles for everyone who shows up in any top list, so tapping
    # an artist anywhere in the app has all-time details to show.
    names = {a["name"] for a in top_artists[:100]}
    for stats in list(monthly_stats.values()) + list(yearly_stats.values()):
        names.update(a["name"] for a in stats["top_artists"] + stats["top_music_directors"])

    return {
        "total_plays": len(records),
        "total_minutes": round(sum(durations.get(r["video_id"], DEFAULT_TRACK_DURATION) for r in records) / 60, 1),
        "unique_songs": len({song_key(r) for r in records}),
        "unique_artists": len({r["artist"] for r in records}),
        "days_active": len({r["date"] for r in records}),
        "since": f"{calendar.month_name[first.month]} {first.year}",
        "top_artists": top_artists,
        "top_songs": compute_top_songs_by_plays(records, durations, limit=50),
        "top_albums": compute_top_albums_by_plays(records, durations),
        "top_music_directors": compute_top_music_directors(records, durations),
        "highlights": compute_highlights(records, durations, set(), set(), True),
        "taste_timeline": timeline,
        "artist_profiles": compute_artist_profiles(records, durations, names),
    }

def compute_full_history(records, durations):
    def row(r):
        shown_title = r.get("saavn_name") or r["title"]
        item = {
            "title":            shown_title,
            "artist":           ", ".join(r.get("artists", [r["artist"]])),  # <-- FIX: Send all featured artists!
            "album":            r.get("album"),
            "image":            r.get("image"),
            "video_id":         r["video_id"],
            "played_at":        r["timestamp"].strftime("%Y-%m-%d %H:%M"),
            "duration_seconds": durations.get(r["video_id"], DEFAULT_TRACK_DURATION),
        }
        # The title as actually played, which identifies the song when fixing
        # a wrong match. Only when it differs, since these rows add up.
        if shown_title != r["title"]:
            item["source_title"] = r["title"]
        if r.get("corrected"):
            item["corrected"] = True
        return item

    history = [row(r) for r in records]
    history.sort(key=lambda x: x["played_at"], reverse=True)
    return history

# ── Auth ─────────────────────────────────────────────────
# Every private endpoint used to trust a user_id sent in the request, so
# anyone who learned someone's Firebase UID could read or wipe their data.
# Now the browser sends its Firebase ID token and we derive the user from it.
# Verifying only needs Google's public signing certs - no service account.

FIREBASE_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "yt-u-6c26b")
FIREBASE_CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
_firebase_certs = {"certs": {}, "expires": 0.0}

def _get_firebase_certs(force=False):
    if force or time.time() >= _firebase_certs["expires"]:
        resp = requests.get(FIREBASE_CERTS_URL, timeout=10)
        resp.raise_for_status()
        max_age = re.search(r"max-age=(\d+)", resp.headers.get("Cache-Control", ""))
        _firebase_certs["certs"] = resp.json()
        _firebase_certs["expires"] = time.time() + (int(max_age.group(1)) if max_age else 3600)
    return _firebase_certs["certs"]

def verify_firebase_token(token):
    def decode(certs):
        return google_jwt.decode(token, certs=certs, audience=FIREBASE_PROJECT_ID, clock_skew_in_seconds=60)
    try:
        claims = decode(_get_firebase_certs())
    except ValueError:
        # Google rotates its signing keys; retry once with a fresh set.
        claims = decode(_get_firebase_certs(force=True))
    if claims.get("iss") != f"https://securetoken.google.com/{FIREBASE_PROJECT_ID}" or not claims.get("sub"):
        raise ValueError("token is not for this Firebase project")
    return claims

def require_auth(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return jsonify({"error": "Not signed in"}), 401
        try:
            claims = verify_firebase_token(header[len("Bearer "):])
        except Exception as e:
            app.logger.warning(f"Rejected sign-in token: {type(e).__name__}: {e}")
            return jsonify({"error": "Your sign-in expired - please sign in again"}), 401
        g.user_id = claims["sub"]
        g.claims = claims
        return view(*args, **kwargs)
    return wrapper

# ── Routes ───────────────────────────────────────────────

API_VERSION = "1.5.1 (Singles Join Their Album)"

@app.route("/", methods=["GET"])
def index():
    return jsonify({
        "status": "online", 
        "version": API_VERSION,
        "message": "YT Music Unwrapped API is running smoothly!"
    })

@app.route("/api/clear", methods=["POST"])
@require_auth
def clear_data():
    try:
        user_id = g.user_id
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM listens WHERE username = %s", (user_id,))
                # Without this the cached dashboard kept coming back on the
                # next login even after "Clear Data".
                cur.execute("DELETE FROM user_cache WHERE username = %s", (user_id,))
                cur.execute("DELETE FROM track_overrides WHERE username = %s", (user_id,))
            conn.commit()
            
        return jsonify({"status": "success", "message": "User data cleared."})
        
    except Exception as e:
        app.logger.error(f"Error clearing data: {e}")
        return jsonify({"error": str(e)}), 500
    
# ── Global Progress Tracker ──────────────────────────────

PROGRESS = {}

def set_progress(user_id, message, processed=0, total=0):
    if user_id:
        PROGRESS[user_id] = {"message": message, "processed": processed, "total": total}

# Guards against two /api/analyze calls for the same user running
# concurrently (e.g. the background silent sync and a manual Refresh click
# overlapping while Render's free tier is cold-starting). Without this, both
# requests race on the shared PROGRESS[user_id] dict and whichever finishes
# first pops the entry out from under the other, crashing it with a KeyError.
ACTIVE_SYNCS = {}  # user_id -> time.time() the sync started

# A sync that hangs (e.g. a stuck network call) never reaches its finally
# block, and gthread workers don't kill hung threads - so without an expiry
# the user would stay "locked" and get stale cached data until a restart.
SYNC_LOCK_TTL = 180

def sync_in_progress(user_id):
    started = ACTIVE_SYNCS.get(user_id)
    return started is not None and time.time() - started < SYNC_LOCK_TTL

SYNC_ACCOUNT_FIELDS = ("lastfm_username", "listenbrainz_username")

def get_sync_accounts(user_id):
    """{"lastfm_username": ..., "listenbrainz_username": ...}, "" when unset."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT lastfm_username, listenbrainz_username FROM user_settings WHERE username = %s", (user_id,))
            row = cur.fetchone() or (None, None)
            return {field: value or "" for field, value in zip(SYNC_ACCOUNT_FIELDS, row)}

def save_sync_account(user_id, field, value):
    if field not in SYNC_ACCOUNT_FIELDS:
        raise ValueError(field)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # field is one of the two fixed column names above, never user input
            cur.execute(f"""
                INSERT INTO user_settings (username, {field})
                VALUES (%s, %s)
                ON CONFLICT (username) DO UPDATE SET {field} = EXCLUDED.{field}
            """, (user_id, value))
        conn.commit()

def get_saved_lastfm_username(user_id):
    return get_sync_accounts(user_id)["lastfm_username"]

def save_lastfm_username(user_id, lastfm_username):
    save_sync_account(user_id, "lastfm_username", lastfm_username)

@app.route("/api/settings", methods=["GET", "POST"])
@require_auth
def user_settings():
    if request.method == "GET":
        return jsonify(get_sync_accounts(g.user_id))
    body = request.get_json(force=True)
    if "listenbrainz_username" in body:
        name = (body.get("listenbrainz_username") or "").strip()
        if name and listenbrainz_user_exists(name) is False:
            return jsonify({"error": f"ListenBrainz has no user called '{name}'. Check the spelling on your ListenBrainz profile."}), 404
        save_sync_account(g.user_id, "listenbrainz_username", name)
    if "lastfm_username" in body:
        save_sync_account(g.user_id, "lastfm_username", (body.get("lastfm_username") or "").strip())
    return jsonify({"status": "success", **get_sync_accounts(g.user_id)})

def get_cached_dashboard(user_id):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT dashboard_data FROM user_cache WHERE username = %s", (user_id,))
            row = cur.fetchone()
            if row and row[0]:
                return row[0] if isinstance(row[0], dict) else json.loads(row[0])
    return None

@app.route("/api/progress", methods=["GET"])
@require_auth
def get_progress():
    return jsonify(PROGRESS.get(g.user_id, {"message": "Idle", "processed": 0, "total": 0}))

@app.route("/api/hide_track", methods=["POST"])
@require_auth
def hide_track():
    try:
        body = request.get_json(force=True)
        user_id = g.user_id
        video_id = body.get("video_id")

        if not video_id:
            return jsonify({"error": "Missing video_id"}), 400

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                # Save it to the DB (DO NOTHING if they accidentally click it twice)
                cur.execute("""
                    INSERT INTO hidden_tracks (username, video_id) 
                    VALUES (%s, %s) 
                    ON CONFLICT DO NOTHING
                """, (user_id, video_id))
            conn.commit()
            
        return jsonify({"status": "success", "message": "Track hidden successfully!"})
        
    except Exception as e:
        app.logger.error(f"Error hiding track: {e}")
        return jsonify({"error": str(e)}), 500

@app.route("/api/hidden_tracks", methods=["GET"])
@require_auth
def get_hidden_tracks():
    user_id = g.user_id
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            # Grab the video ID, and a title/artist from this user's own plays of it
            cur.execute("""
                SELECT h.video_id,
                       (SELECT l.title FROM listens l WHERE l.video_id = h.video_id AND l.username = h.username LIMIT 1),
                       (SELECT l.record_data->>'artist' FROM listens l WHERE l.video_id = h.video_id AND l.username = h.username LIMIT 1)
                FROM hidden_tracks h
                WHERE h.username = %s
            """, (user_id,))
            tracks = [{"video_id": row[0], "title": row[1] or "Unknown Track", "artist": row[2] or "Unknown Artist"} for row in cur.fetchall()]
    return jsonify({"hidden_tracks": tracks})

@app.route("/api/unhide_track", methods=["POST"])
@require_auth
def unhide_track():
    try:
        body = request.get_json(force=True)
        user_id = g.user_id
        video_id = body.get("video_id")
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM hidden_tracks WHERE username = %s AND video_id = %s", (user_id, video_id))
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/publish_link", methods=["POST"])
@require_auth
def publish_link():
    try:
        body = request.get_json(force=True)
        user_id = g.user_id
        month_label = body.get("month_label")
        dashboard_data = body.get("dashboard_data") # We will send the specific month's data

        if not dashboard_data:
            return jsonify({"error": "Missing data"}), 400
            
        # Generate a short, unique 8-character token (e.g. "a1b2c3d4")
        token = str(uuid.uuid4()).split('-')[0]
        
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO shared_links (token, username, month_label, dashboard_data)
                    VALUES (%s, %s, %s, %s)
                """, (token, user_id, month_label, json.dumps(dashboard_data)))
            conn.commit()
            
        return jsonify({"status": "success", "token": token})
        
    except Exception as e:
        app.logger.error(f"Error publishing link: {e}")
        return jsonify({"error": str(e)}), 500

# ── Fixing a wrong song ──────────────────────────────────

YTM_UNAVAILABLE_MESSAGE = "YouTube Music can't be reached right now. Try again in a few minutes."

def song_search_result(r):
    # Search results call it 'thumbnails', watch-playlist tracks 'thumbnail'.
    thumbnails = r.get("thumbnails") or r.get("thumbnail") or []
    seconds = r.get("duration_seconds")
    return {
        "video_id": r.get("videoId"),
        "title": r.get("title"),
        "artist": ", ".join(a["name"] for a in r.get("artists") or []),
        "album": (r.get("album") or {}).get("name"),
        "duration": r.get("duration") or r.get("length") or (f"{seconds // 60}:{seconds % 60:02d}" if seconds else None),
        "image": thumbnails[-1]["url"] if thumbnails else None,
    }

def resolve_video_track(video_id):
    """The song behind a video ID, shaped like a search result, or None.
    Raises YTMusicUnavailable. The watch playlist is the usual source, but it
    can come back empty for songs YouTube marks unplayable (region-locked
    releases), especially for a server's IP, while the song page still loads."""
    playlist = yt_call("get_watch_playlist", videoId=video_id) or {}
    track = next(iter(playlist.get("tracks") or []), None)
    if track and track.get("videoId") == video_id:
        return track

    app.logger.warning(f"[YTMusic] watch playlist had no track for {video_id}; trying the song page")
    details = (yt_call("get_song", video_id) or {}).get("videoDetails") or {}
    if details.get("videoId") != video_id or not details.get("title"):
        return None
    author = re.sub(r"\s*-\s*Topic$", "", details.get("author") or "")
    # The song page has no album; a search usually lists the same video with one.
    found = yt_call("search", f"{details['title']} {author}", filter="songs", limit=10) or []
    match = next((r for r in found if r.get("videoId") == video_id), None)
    if match:
        return match
    return {
        "videoId": video_id,
        "title": details["title"],
        "artists": [{"name": a} for a in re.split(r"\s*(?:,|&)\s*", author) if a],
        "thumbnails": (details.get("thumbnail") or {}).get("thumbnails") or [],
        "duration_seconds": int(details["lengthSeconds"]) if str(details.get("lengthSeconds", "")).isdigit() else None,
    }

# music.youtube.com/watch?v=ID, youtube.com/watch?v=ID, youtu.be/ID, /shorts/ID
YOUTUBE_LINK = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/)|youtu\.be/)([\w-]{11})")

@app.route("/api/song_search", methods=["GET"])
@require_auth
def song_search():
    query = (request.args.get("q") or "").strip()[:500]
    if not query:
        return jsonify({"results": []})

    # A pasted link: show exactly that song, for when searching by name keeps
    # turning up covers and remixes.
    link = YOUTUBE_LINK.search(query)
    if link:
        video_id = link.group(1)
        try:
            track = resolve_video_track(video_id)
        except YTMusicUnavailable:
            return jsonify({"error": YTM_UNAVAILABLE_MESSAGE}), 503
        if not track:
            return jsonify({"error": "Couldn't find that link on YouTube Music. Check it's a song or video link."}), 404
        return jsonify({"results": [song_search_result(track)], "from_link": True})

    query = query[:200]
    try:
        # Some tracks only exist on YouTube Music as videos.
        results = yt_call("search", query, filter="songs", limit=10) or yt_call("search", query, filter="videos", limit=10) or []
    except YTMusicUnavailable:
        return jsonify({"error": YTM_UNAVAILABLE_MESSAGE}), 503
    return jsonify({"results": [song_search_result(r) for r in results[:10] if r.get("videoId")]})

def user_has_played(user_id, title):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM listens WHERE username = %s AND title = %s LIMIT 1", (user_id, title))
            return cur.fetchone() is not None

@app.route("/api/song_fix", methods=["POST"])
@require_auth
def song_fix():
    """Point every play of a title at the song the user picked, for this user only."""
    body = request.get_json(force=True) or {}
    title, video_id = body.get("title"), body.get("video_id")
    if not isinstance(title, str) or not title or not isinstance(video_id, str) or not re.fullmatch(r"[\w-]{11}", video_id):
        return jsonify({"error": "That doesn't look like a valid song."}), 400
    if not user_has_played(g.user_id, title):
        return jsonify({"error": "We couldn't find that play. Wait for the sync to finish, then try again."}), 404

    # Details come from YouTube Music rather than the browser, because friends
    # can see what's saved here (artist names, song titles).
    try:
        track = resolve_video_track(video_id)
    except YTMusicUnavailable:
        return jsonify({"error": YTM_UNAVAILABLE_MESSAGE}), 503
    if not track:
        return jsonify({"error": "YouTube Music couldn't load that song. Try another result."}), 404

    meta = build_match_meta(track, title)
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO track_overrides (username, title, meta) VALUES (%s, %s, %s)
                ON CONFLICT (username, title) DO UPDATE SET meta = EXCLUDED.meta
            """, (g.user_id, title, json.dumps(meta)))
        conn.commit()

    return jsonify({"fix": {
        "title": meta["saavn_name"],
        "artist": meta["artist"],
        "album": meta["album"],
        "image": meta["image"],
        "video_id": meta["real_video_id"],
        "corrected": True,
    }})

@app.route("/api/song_fix/reset", methods=["POST"])
@require_auth
def song_fix_reset():
    title = (request.get_json(force=True) or {}).get("title")
    if not isinstance(title, str) or not title:
        return jsonify({"error": "That doesn't look like a valid song."}), 400
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM track_overrides WHERE username = %s AND title = %s", (g.user_id, title))
        conn.commit()
    return jsonify({"status": "success"})

# ── Friends ──────────────────────────────────────────────

FRIEND_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I lookalikes

def ensure_profile(user_id, claims):
    """Create/refresh the caller's public profile; returns their friend code."""
    name = (claims.get("name") or "").strip() or "Music fan"
    photo = claims.get("picture")
    for _ in range(5):
        code = "".join(secrets.choice(FRIEND_CODE_ALPHABET) for _ in range(6))
        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO profiles (user_id, display_name, photo_url, friend_code)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (user_id) DO UPDATE
                        SET display_name = EXCLUDED.display_name, photo_url = EXCLUDED.photo_url
                        RETURNING friend_code
                    """, (user_id, name, photo, code))
                    row = cur.fetchone()
                conn.commit()
            return row[0] if row else None
        except Exception as e:
            if getattr(e, "pgcode", None) == "23505":  # unique_violation
                continue  # friend code collision - try another
            raise
    raise RuntimeError("could not allocate a friend code")

def find_profile_by_code(code):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, display_name, photo_url, friend_code FROM profiles WHERE friend_code = %s",
                        ((code or "").strip().upper(),))
            row = cur.fetchone()
    return {"user_id": row[0], "name": row[1], "photo": row[2], "code": row[3]} if row else None

def taste_match(mine, theirs):
    """Blend-style score from overlapping all-time top artists and songs,
    weighted by how much of each person's listening they make up."""
    if not mine or not theirs:
        return None

    def shares(items, value):
        total = sum(i[value] for i in items) or 1
        return {i["name"].lower(): (i[value] / total, i) for i in items}

    a1, a2 = shares(mine["top_artists"], "minutes"), shares(theirs["top_artists"], "minutes")
    s1, s2 = shares(mine["top_songs"], "plays"), shares(theirs["top_songs"], "plays")
    shared_a = a1.keys() & a2.keys()
    shared_s = s1.keys() & s2.keys()
    raw = (0.65 * sum(min(a1[k][0], a2[k][0]) for k in shared_a)
           + 0.35 * sum(min(s1[k][0], s2[k][0]) for k in shared_s))
    # Overlap of two people's weighted top lists is naturally small, so a
    # square root spreads scores across a readable 0-100 range.
    score = min(100, round(100 * raw ** 0.5))
    label = ("Musical soulmates" if score >= 80 else "Very in sync" if score >= 60 else
             "Plenty in common" if score >= 40 else "Some common ground" if score >= 20 else "Opposites attract")
    by_combined = lambda d1, d2: sorted(d1.keys() & d2.keys(), key=lambda k: -(d1[k][0] + d2[k][0]))
    return {
        "score": score,
        "label": label,
        "shared_artists": [a1[k][1]["name"] for k in by_combined(a1, a2)[:5]],
        "shared_songs": [{"name": s1[k][1]["name"], "artist": s1[k][1]["artist"]} for k in by_combined(s1, s2)[:5]],
    }

@app.route("/api/me", methods=["GET"])
@require_auth
def me():
    code = ensure_profile(g.user_id, g.claims)
    return jsonify({"friend_code": code, "display_name": g.claims.get("name")})

@app.route("/api/friends", methods=["GET", "POST"])
@require_auth
def friends():
    if request.method == "POST":
        ensure_profile(g.user_id, g.claims)
        friend = find_profile_by_code((request.get_json(force=True) or {}).get("code"))
        if not friend:
            return jsonify({"error": "No one has that friend code - double-check it"}), 404
        if friend["user_id"] == g.user_id:
            return jsonify({"error": "That's your own friend code"}), 400
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO friendships (user_id, friend_id) VALUES (%s, %s), (%s, %s)
                    ON CONFLICT DO NOTHING
                """, (g.user_id, friend["user_id"], friend["user_id"], g.user_id))
            conn.commit()
        return jsonify({"friend": {"code": friend["code"], "name": friend["name"], "photo": friend["photo"]}})

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.friend_code, p.display_name, p.photo_url, uc.last_updated
                FROM friendships f
                JOIN profiles p ON p.user_id = f.friend_id
                LEFT JOIN user_cache uc ON uc.username = f.friend_id
                WHERE f.user_id = %s
                ORDER BY p.display_name
            """, (g.user_id,))
            rows = cur.fetchall()
    return jsonify({"friends": [
        {"code": r[0], "name": r[1], "photo": r[2], "last_synced": r[3].isoformat() if r[3] else None}
        for r in rows
    ]})

@app.route("/api/friends/<code>", methods=["DELETE"])
@require_auth
def remove_friend(code):
    friend = find_profile_by_code(code)
    if friend:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM friendships
                    WHERE (user_id = %s AND friend_id = %s) OR (user_id = %s AND friend_id = %s)
                """, (g.user_id, friend["user_id"], friend["user_id"], g.user_id))
            conn.commit()
    return jsonify({"status": "success"})

@app.route("/api/friends/<code>/compare", methods=["GET"])
@require_auth
def compare_with_friend(code):
    period = (request.args.get("period") or "all").strip()
    if period == "all":
        path = ["all_time"]
    else:
        path = ["monthly_stats" if "-" in period else "yearly_stats", period]

    # One round trip that only returns what the battle needs: the friendship
    # check, this one period's stats (private play history and deep-dives
    # stripped in the DB), and both top-50 lists for the taste match. This
    # used to download both users' full multi-MB dashboards per request.
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT p.friend_code, p.display_name, p.photo_url,
                       (fc.dashboard_data #> %(path)s) - 'history' - 'artist_profiles',
                       fc.last_updated,
                       fc.dashboard_data #> '{all_time,top_artists}',
                       fc.dashboard_data #> '{all_time,top_songs}',
                       mc.dashboard_data #> '{all_time,top_artists}',
                       mc.dashboard_data #> '{all_time,top_songs}'
                FROM profiles p
                JOIN friendships f ON f.user_id = %(me)s AND f.friend_id = p.user_id
                LEFT JOIN user_cache fc ON fc.username = p.user_id
                LEFT JOIN user_cache mc ON mc.username = %(me)s
                WHERE p.friend_code = %(code)s
            """, {"path": path, "me": g.user_id, "code": code.strip().upper()})
            row = cur.fetchone()
    if not row:
        return jsonify({"error": "You can only compare with people on your friends list"}), 403

    friend_code, name, photo, data, updated, their_artists, their_songs, my_artists, my_songs = row
    top_lists = lambda artists, songs: {"top_artists": artists, "top_songs": songs} if artists and songs else None
    return jsonify({
        "friend": {"code": friend_code, "name": name, "photo": photo},
        "period": period,
        "data": data,
        "last_synced": updated.isoformat() if updated else None,
        "blend": taste_match(top_lists(my_artists, my_songs), top_lists(their_artists, their_songs)),
    })

@app.route("/api/shared/<token>", methods=["GET"])
def get_shared_link(token):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT month_label, dashboard_data, created_at FROM shared_links WHERE token = %s", (token,))
                row = cur.fetchone()
                
                if row:
                    data = row[1] if isinstance(row[1], dict) else json.loads(row[1])
                    return jsonify({
                        "month_label": row[0],
                        "dashboard_data": data,
                        "created_at": row[2]
                    })
                    
        return jsonify({"error": "Link not found or expired"}), 404
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    
# ─────────────────────────────────────────────────────────
@app.route("/api/analyze", methods=["POST"])
@require_auth
def analyze():
    user_id = g.user_id
    my_sync_start = None
    try:
        body = request.get_json(force=True)
        raw_entries = body.get("entries", [])
        lastfm_username = (body.get("lastfm_username") or "").strip()
        quick_refresh = body.get("quick_refresh", False) # <--- NEW FLAG

        # A sync for this user is already running (e.g. the background
        # silent sync and a manual Refresh overlapped) - don't run the
        # pipeline twice concurrently. Just hand back whatever's cached.
        if user_id and sync_in_progress(user_id):
            cached = get_cached_dashboard(user_id)
            if cached:
                return jsonify({**cached, "sync_info": {"skipped": "another sync for this account is already running"}})
            return jsonify({"error": "A sync is already in progress for this account - try again in a moment."}), 409
        if user_id:
            my_sync_start = time.time()
            ACTIVE_SYNCS[user_id] = my_sync_start

        # Keep the public profile (name/photo friends see) fresh. Never let a
        # profile problem break the sync itself.
        try:
            ensure_profile(user_id, g.claims)
        except Exception as e:
            app.logger.warning(f"Profile refresh failed: {e}")

        # Remember the Last.fm username per account, and fall back to it when
        # the browser doesn't send one (new device, cleared site data, etc).
        # The ListenBrainz username is only ever saved from settings.
        listenbrainz_username = ""
        if user_id:
            if lastfm_username:
                save_lastfm_username(user_id, lastfm_username)
            accounts = get_sync_accounts(user_id)
            lastfm_username = lastfm_username or accounts["lastfm_username"]
            listenbrainz_username = accounts["listenbrainz_username"]

        # Report every stage (not just album-art enrichment, and not only for
        # full syncs) so the app can show live progress for background syncs.
        set_progress(user_id, "Loading your listening history...")

        # 1. Load existing history
        existing_records = load_history(user_id)
        
        # 2. Parse new Takeout uploads (SKIP IF QUICK REFRESH)
        takeout_records = parse_entries(raw_entries) if raw_entries and not quick_refresh else []
        
        # 3. Merge Takeout into existing
        merged_records = merge_records(existing_records, takeout_records)
        
        # 4. Fetch new plays from the scrobbling service: ListenBrainz when
        # connected (free), otherwise Last.fm (needs Pro since Dec 2026).
        # NOTE: this runs even on quick_refresh - quick_refresh only skips
        # re-parsing a Takeout upload. This is the ongoing sync between
        # Takeout uploads, so skipping it stops new plays coming in.
        if listenbrainz_username:
            source, account, fetch = "ListenBrainz", listenbrainz_username, fetch_listenbrainz_listens
        else:
            source, account, fetch = "Last.fm", lastfm_username, fetch_lastfm_scrobbles
        new_plays = []
        last_ts = None
        sync_error = None if account else "no ListenBrainz or Last.fm account connected"
        if account:
            if merged_records:
                now_utc = datetime.now(timezone.utc)
                valid_records = [x for x in merged_records if x["timestamp"] <= now_utc]
                if valid_records:
                    latest_record = max(valid_records, key=lambda x: x["timestamp"])
                    last_ts = int(latest_record["timestamp"].timestamp()) + 1
            set_progress(user_id, f"Checking {source} for new plays...")
            new_plays, sync_error = fetch(account, from_ts=last_ts)
            n = len(new_plays)
            set_progress(user_id, f"Found {n} new play{'' if n == 1 else 's'}" if n else f"No new plays on {source}")
        sync_info = {
            "source": source if account else None,
            "account": account or None,
            "fetched": len(new_plays),
            "error": sync_error,
            # Tells the app to ask this account to switch to ListenBrainz.
            "lastfm_needs_pro": source == "Last.fm" and sync_error == LASTFM_PRO_MESSAGE,
            "fetched_from": datetime.fromtimestamp(last_ts, tz=timezone.utc).isoformat() if last_ts else None,
        }

        # 5. Merge the new plays. Saved plays go first so a play we already
        # have drops the new copy: dropping the saved one would leave both in
        # the database, where they'd show up twice on the next sync.
        records = merge_records(merged_records, new_plays)
        if not records:
            return jsonify({"error": "No valid entries found from Takeout or History."}), 400

        # --- 5.5: THE GHOST TRACK KILLER ---
        hidden_set = set()
        if user_id:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT video_id FROM hidden_tracks WHERE username = %s", (user_id,))
                    hidden_set = {row[0] for row in cur.fetchall()}
            if hidden_set:
                records = [r for r in records if r["video_id"] not in hidden_set]

        # 6 & 7. Enrich and Save
        # enrich_artists() only does real work for titles not already in
        # ARTIST_CACHE, so this stays cheap on a quick_refresh where nothing
        # new came in - but it's what actually persists newly-synced
        # Last.fm plays, so it can't be skipped.
        singles = enrich_artists(records, user_id)
        if user_id:
            save_history(user_id, records)

        # Matching can change a play's video ID (a stored Last.fm ID becomes
        # the real one, or a corrected song's), and hiding uses the ID on show.
        records = [r for r in records if r["video_id"] not in hidden_set]
        if not records:
            return jsonify({"error": "No valid entries found from Takeout or History."}), 400

        set_progress(user_id, "Crunching your stats...")

        # Timestamps are stored in UTC. Bucket months/days/hours in the
        # listener's own timezone (sent by the browser), otherwise e.g. IST
        # morning listening shows up as "Late Night" and plays land on the
        # wrong day. Done after save_history so stored data stays UTC.
        local_tz = get_user_tz(body.get("tz"))
        for r in records:
            r["timestamp"] = r["timestamp"].astimezone(local_tz)
            r["year_month"] = r["timestamp"].strftime("%Y-%m")
            r["date"] = r["timestamp"].strftime("%Y-%m-%d")

        # Build durations map using local cache
        durations = {}

        for r in records:
            vid = r["video_id"]
            if r.get("duration") and r["duration"] > 0:
                durations[vid] = r["duration"]
            elif vid not in durations:
                durations[vid] = DEFAULT_TRACK_DURATION

        months = defaultdict(list)
        years = defaultdict(list)
        for r in records:
            months[r["year_month"]].append(r)
            years[str(r["timestamp"].year)].append(r)

        months_sorted = sorted(months.keys())
        years_sorted = sorted(years.keys())
        monthly_stats = {}
        yearly_stats = {}
        
        # Cumulative trackers
        cumulative_plays = 0
        cumulative_minutes = 0
        cumulative_songs = set()
        cumulative_artists = set()
        # Everything played before the current period, for "Discoveries".
        seen_artists, seen_song_keys = set(), set()

        for mk in months_sorted:
            mrs = months[mk]
            y, mo = map(int, mk.split("-"))
            highlights = compute_highlights(mrs, durations, seen_artists, seen_song_keys, mk == months_sorted[0])
            seen_artists.update(r["artist"] for r in mrs)
            seen_song_keys.update(song_key(r) for r in mrs)

            # Monthly calculations
            monthly_plays = len(mrs)
            monthly_minutes = sum(durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60 for r in mrs)
            monthly_songs = set(r["video_id"] for r in mrs)
            monthly_artists = set(r["artist"] for r in mrs)
            
            # Update cumulative totals
            cumulative_plays += monthly_plays
            cumulative_minutes += monthly_minutes
            cumulative_songs.update(monthly_songs)
            cumulative_artists.update(monthly_artists)
            
            monthly_stats[mk] = {
                "total_plays":      monthly_plays,
                "total_minutes":    round(monthly_minutes, 1),
                "unique_songs":     len(monthly_songs),
                "unique_artists":   len(monthly_artists), # New field
                "days_active":      len(set(r["date"] for r in mrs)),
                # Cumulative "Till this month" stats
                "ytd_plays":        cumulative_plays,
                "ytd_minutes":      round(cumulative_minutes, 1),
                "ytd_songs":        len(cumulative_songs),
                "ytd_artists":      len(cumulative_artists),
                # ... keep other existing fields (top_artists, streak, etc.)
                "top_artists":      compute_top_artists_by_minutes(mrs, durations),
                "top_songs":        compute_top_songs_by_plays(mrs, durations),
                "top_albums":       compute_top_albums_by_plays(mrs, durations),
                "top_music_directors": compute_top_music_directors(mrs, durations),
                "streak":           compute_streak(mrs),
                "throwback":        compute_throwback(months, mk),
                "weekly_breakdown": compute_weekly_breakdown(mrs, durations, y, mo),
                "day_of_week":      compute_day_of_week(mrs, durations),
                "hour_heatmap":     compute_hour_heatmap(mrs, durations),
                "highlights":       highlights,
                "history":          compute_full_history(mrs, durations),
            }

        seen_artists, seen_song_keys = set(), set()
        for yk in years_sorted:
            yrs = years[yk]
            highlights = compute_highlights(yrs, durations, seen_artists, seen_song_keys, yk == years_sorted[0])
            seen_artists.update(r["artist"] for r in yrs)
            seen_song_keys.update(song_key(r) for r in yrs)

            yearly_plays = len(yrs)
            yearly_minutes = sum(durations.get(r["video_id"], DEFAULT_TRACK_DURATION) / 60 for r in yrs)
            yearly_songs = set(r["video_id"] for r in yrs)
            yearly_artists = set(r["artist"] for r in yrs)
            
            yearly_stats[yk] = {
                "total_plays":      yearly_plays,
                "total_minutes":    round(yearly_minutes, 1),
                "unique_songs":     len(yearly_songs),
                "unique_artists":   len(yearly_artists),
                "days_active":      len(set(r["date"] for r in yrs)),
                "top_artists":      compute_top_artists_by_minutes(yrs, durations),
                "top_songs":        compute_top_songs_by_plays(yrs, durations),
                "top_albums":       compute_top_albums_by_plays(yrs, durations),
                "top_music_directors": compute_top_music_directors(yrs, durations),
                "streak":           compute_streak(yrs),
                "throwback":        None,
                "monthly_breakdown": compute_monthly_breakdown(yrs, durations, int(yk)),
                "day_of_week":      compute_day_of_week(yrs, durations),
                "hour_heatmap":     compute_hour_heatmap(yrs, durations),
                "highlights":       highlights,
                "history":          compute_full_history(yrs, durations),
            }

        # --- ADDED THIS TO GET THE LATEST DATE ---
        last_played_date = "Unknown"
        if records:
            latest_rec = max(records, key=lambda x: x["timestamp"])
            last_played_date = latest_rec["timestamp"].strftime("%b %d, %Y")

       # --- NEW: Build the final payload, cache it, and return it ---
        response_payload = {
            "months_available": sorted(months.keys()),
            "years_available":  sorted(years.keys()),
            "monthly_stats":    monthly_stats,
            "yearly_stats":     yearly_stats,
            "all_time":         compute_all_time(records, durations, monthly_stats, yearly_stats),
            "summary": {
                "total_plays":    len(records),
                "unique_artists": len(set(r["artist"] for r in records)),
                "unique_songs":   len(set(r["video_id"] for r in records)),
                "last_played":    last_played_date
            }
        }

        if user_id:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO user_cache (username, dashboard_data, last_updated)
                        VALUES (%s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (username) DO UPDATE SET 
                        dashboard_data = EXCLUDED.dashboard_data,
                        last_updated = CURRENT_TIMESTAMP
                    """, (user_id, json.dumps(response_payload)))
                conn.commit()

        check_singles_in_background(singles)
        return jsonify({**response_payload, "sync_info": sync_info})

    except Exception as e:
        app.logger.error(f"Analysis error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500
    finally:
        # Only release our own lock - if we ran past the TTL, a newer sync
        # may have taken over and we mustn't unlock it out from under it.
        if my_sync_start is not None and ACTIVE_SYNCS.get(user_id) == my_sync_start:
            ACTIVE_SYNCS.pop(user_id, None)
            PROGRESS.pop(user_id, None)

# --- NEW: Ultra-fast route just to grab the cached JSON ---
@app.route("/api/get_cache", methods=["GET"])
@require_auth
def get_cache():
    try:
        cached = get_cached_dashboard(g.user_id)
        if cached:
            return jsonify(cached)
        return jsonify({"error": "No cache found"}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status":           "ok",
        "yt_api":           bool(YT_API_KEY),
        "lastfm_api":       bool(LASTFM_API_KEY),
        "cached_artists":   len(ARTIST_CACHE),
        "cached_durations": len(DURATION_CACHE),
        "cache_file":       "Supabase PostgreSQL",
    })

if __name__ == "__main__":
    app.run(debug=True, port=5000)
