"""Family Wish List — Flask + SQLite.

Identity comes from Cloudflare Access (verified JWT). Requests that come
straight from the LAN (no Cloudflare headers) get LAN_ROLE, and may say which
tab is theirs (the wl_lan_tab cookie) so its gift state stays hidden from them.

Environment:
  DATA_DIR        where wishlist.db lives (default ./data)
  ADMIN_EMAILS    comma list; always editors
  CF_TEAM_DOMAIN  e.g. myteam.cloudflareaccess.com
  CF_AUD          Application Audience (AUD) tag of the Access app
  LAN_ROLE        editor | shopper | none   (default none: no LAN access)
  LAN_NAME        display name for LAN users (default "Home")
  ALLOWED_HOSTS   comma list of hostnames LAN requests may use; IP literals and
                  localhost always work, any other Host gets 403 (DNS rebinding)
  FEED_TOKEN      bearer token for the companion feed (/api/feed); unset = no feed
  FEED_PEOPLE     comma list of tab names the feed exposes; empty = none

Photos are stored re-encoded as JPEG under DATA_DIR/photos (needs Pillow).
"""
import base64
import csv
import hmac
import html
import http.client
import io
import ipaddress
import json
import math
import os
import socket
import ssl
import warnings
import re
import sqlite3
import time
from collections import Counter
from functools import wraps
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlparse

from flask import Flask, abort, g, jsonify, request, send_from_directory
from werkzeug.exceptions import NotFound

try:
    import jwt
    from jwt import PyJWKClient
except ImportError:  # verification simply unavailable
    jwt = None
    PyJWKClient = None

try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 40_000_000  # refuse absurd dimensions (decompression bombs)
    warnings.simplefilter("error", Image.DecompressionBombWarning)
except ImportError:  # photos simply unavailable
    Image = ImageOps = None

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE, "data"))
DB_PATH = os.path.join(DATA_DIR, "wishlist.db")
PHOTO_DIR = os.path.join(DATA_DIR, "photos")
PHOTO_MAX = 1600   # longest side of the stored photo, px
PHOTO_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")  # decoders an upload may reach (browsers send JPEG)
THUMB_MAX = 400    # longest side of the list thumbnail, px
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
CF_TEAM_DOMAIN = os.environ.get("CF_TEAM_DOMAIN", "").strip().rstrip("/").removeprefix("https://")
CF_AUD = os.environ.get("CF_AUD", "").strip()
LAN_ROLE = os.environ.get("LAN_ROLE", "none").strip().lower()
LAN_NAME = os.environ.get("LAN_NAME", "Home").strip() or "Home"
# Names a LAN browser may use to reach us (case-insensitive, port ignored); see lan_host_ok().
ALLOWED_HOSTS = {h.strip().lower().partition(":")[0].rstrip(".")
                 for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
FEED_TOKEN = os.environ.get("FEED_TOKEN", "").strip()
FEED_PEOPLE = {n.strip().lower() for n in os.environ.get("FEED_PEOPLE", "").split(",") if n.strip()}
LAN_TAB_COOKIE = "wl_lan_tab"         # which tab a LAN visitor said is theirs; see lan_tab_choice()
LAN_TAB_MAX_AGE = 400 * 24 * 3600     # the longest browsers keep a cookie

CF_HEADERS = ("Cf-Ray", "Cf-Connecting-Ip", "Cf-Access-Jwt-Assertion",
              "Cf-Access-Authenticated-User-Email")

app = Flask(__name__, static_folder=None)
app.json.sort_keys = False  # Flask 3: keep the order the handlers build (the old config key is ignored)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # largest upload accepted

_jwk_client = None


def jwk_client():
    global _jwk_client
    if _jwk_client is None and PyJWKClient and CF_TEAM_DOMAIN:
        _jwk_client = PyJWKClient(f"https://{CF_TEAM_DOMAIN}/cdn-cgi/access/certs",
                                  cache_keys=True, lifespan=3600)
    return _jwk_client


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  owner_email TEXT,
  position INTEGER NOT NULL DEFAULT 0,
  color TEXT,
  about TEXT
);
CREATE TABLE IF NOT EXISTS members (
  email TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'shopper'
);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY,
  person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('online','store')),
  url TEXT,
  store TEXT,
  price REAL,
  quantity INTEGER,
  priority INTEGER NOT NULL DEFAULT 2,
  notes TEXT,
  position INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  created_by TEXT,
  purchased INTEGER NOT NULL DEFAULT 0,
  purchased_by TEXT,
  purchased_by_email TEXT,
  purchased_at INTEGER,
  removed_by_owner INTEGER NOT NULL DEFAULT 0,
  photo_ver INTEGER,
  secret INTEGER NOT NULL DEFAULT 0,
  created_by_email TEXT,
  reserved_by TEXT,
  reserved_by_email TEXT,
  reserved_at INTEGER,
  occasion TEXT,
  archived_at INTEGER
);
CREATE INDEX IF NOT EXISTS items_person ON items(person_id);
CREATE TABLE IF NOT EXISTS item_claims (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('purchase','reserve')),
  units INTEGER NOT NULL CHECK (units > 0),
  by_name TEXT NOT NULL,
  by_email TEXT,
  at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS item_claims_item ON item_claims(item_id);
"""


def db():
    if "db" not in g:
        os.makedirs(DATA_DIR, exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    # SEED_PEOPLE is for a brand-new database only: an existing one with every tab deleted stays empty.
    brand_new = not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'people'").fetchone()
    # Upgrade databases created by earlier releases.
    for table, col, decl in (("people", "color", "TEXT"),
                             ("people", "about", "TEXT"),
                             ("items", "photo_ver", "INTEGER"),
                             ("items", "quantity", "INTEGER"),
                             ("items", "secret", "INTEGER NOT NULL DEFAULT 0"),
                             ("items", "created_by_email", "TEXT"), ("items", "reserved_by", "TEXT"),
                             ("items", "reserved_by_email", "TEXT"), ("items", "reserved_at", "INTEGER"),
                             ("items", "occasion", "TEXT"), ("items", "archived_at", "INTEGER")):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if cols and col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode = WAL")
    seed = os.environ.get("SEED_PEOPLE", "")
    if seed and brand_new:
        for i, name in enumerate(n.strip() for n in seed.split(",") if n.strip()):
            conn.execute("INSERT INTO people (name, position) VALUES (?, ?)", (name, i))
    # Default tab colors by name, e.g. "Alex=#1f4d3a,Sam|Sammy=#c62f3c".
    # Only fills tabs that have no color yet, so choices made in Settings win.
    for entry in os.environ.get("PERSON_COLORS", "").split(","):
        names, _, color = entry.partition("=")
        color = color.strip().lower()
        if not re.fullmatch(r"#[0-9a-f]{6}", color):
            continue
        for n in (x.strip().lower() for x in names.split("|") if x.strip()):
            conn.execute("UPDATE people SET color = ? WHERE color IS NULL AND lower(name) = ?", (color, n))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- identity
def _is_private(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _bare_host(host):
    """The host name from a Host header, lowercased, without port, brackets or trailing dot."""
    host = (host or "").strip().lower()
    if host.startswith("["):  # [IPv6]:port
        name, sep, rest = host[1:].partition("]")
        return name if sep and (not rest or rest.startswith(":")) else ""
    if host.count(":") == 1:
        host = host.partition(":")[0]
    return host.rstrip(".")


def lan_host_ok():
    """Whether a LAN request's Host is one we answer to: an IP literal, localhost, or a name in
    ALLOWED_HOSTS. A DNS-rebinding page reaches us under its own name, so it fails this check."""
    name = _bare_host(request.headers.get("Host"))
    if not name:
        return False
    if name == "localhost" or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return False
    return True


def _verify_cf_token(token):
    client = jwk_client()
    if not (client and CF_AUD and jwt):
        return None
    try:
        key = client.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=CF_AUD,
                            issuer=f"https://{CF_TEAM_DOMAIN}")
    except Exception as exc:  # noqa: BLE001 — any failure means "not authenticated"
        app.logger.warning("Access JWT rejected: %s", exc)
        return None
    email = (claims.get("email") or "").strip().lower()
    return email or None


def resolve_user():
    """Return dict(email, name, role, source) or abort."""
    via_cloudflare = any(h in request.headers for h in CF_HEADERS)
    token = request.headers.get("Cf-Access-Jwt-Assertion") or request.cookies.get("CF_Authorization")

    if via_cloudflare or token:
        if not (CF_TEAM_DOMAIN and CF_AUD):
            abort(403, "Cloudflare Access is not configured on the server (CF_TEAM_DOMAIN / CF_AUD).")
        email = _verify_cf_token(token) if token else None
        if not email:
            abort(403, "Cloudflare Access sign-in required.")
        row = db().execute("SELECT display_name, role FROM members WHERE email = ?", (email,)).fetchone()
        role = "editor" if email in ADMIN_EMAILS else (row["role"] if row else "shopper")
        name = row["display_name"] if row else email.split("@")[0].replace(".", " ").title()
        return {"email": email, "name": name, "role": role, "source": "cloudflare"}

    if _is_private(request.remote_addr or "") and LAN_ROLE in ("editor", "shopper"):
        if not lan_host_ok():
            abort(403, "Unknown host.")
        return {"email": None, "name": LAN_NAME, "role": LAN_ROLE, "source": "lan", **lan_tab_choice()}

    abort(403, "Access denied.")


def lan_tab_choice():
    """The tab a LAN visitor picked as their own, from the wl_lan_tab cookie: a tab id, or "none" for
    "just looking". Anything else, including a tab that has since been deleted, is no choice at all.
    Not authentication (anyone can pick any tab): it only spares an honest visitor their own
    surprises, so is_owner() treats the picked tab as theirs. Cloudflare requests never get here."""
    value = request.cookies.get(LAN_TAB_COOKIE, "")
    if value == "none":
        return {"lan_tab": None, "lan_tab_chosen": True}
    if re.fullmatch(r"[1-9][0-9]{0,17}", value) and \
            db().execute("SELECT 1 FROM people WHERE id = ?", (int(value),)).fetchone():
        return {"lan_tab": int(value), "lan_tab_chosen": True}
    return {"lan_tab": None, "lan_tab_chosen": False}


def feed_caller():
    """Whether this request is the companion service: a feed route, FEED_TOKEN set and matching,
    straight from the LAN with no trace of Cloudflare. Anything else is not the feed at all."""
    if not FEED_TOKEN or request.endpoint not in FEED_ENDPOINTS:
        return False
    if any(h in request.headers for h in CF_HEADERS) or "CF_Authorization" in request.cookies:
        return False
    if not _is_private(request.remote_addr or ""):
        return False
    scheme, _, given = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(given.strip().encode(), FEED_TOKEN.encode())


@app.before_request
def load_user():
    if request.endpoint in ("healthz",):
        return
    g.feed = feed_caller()
    if g.feed:
        # A server, not a browser: no identity, no role, no X-Wishlist/Origin. Writes still need JSON.
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not request.is_json:
            abort(400, "Bad request.")
        return
    # Everyone else goes through the normal checks, so a refused feed request answers exactly
    # like a route that doesn't exist (see feed_required).
    g.user = resolve_user()
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        # CSRF: require our custom header (cross-site pages can't send it without a CORS
        # preflight we never allow) and a JSON body, or multipart for photo uploads.
        multipart = request.mimetype == "multipart/form-data" and request.endpoint == "upload_photo"
        if request.headers.get("X-Wishlist") != "1" or not (request.is_json or multipart):
            abort(400, "Bad request.")
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403, "Cross-origin request blocked.")


def feed_required(fn):
    """Feed routes exist only for the feed caller; for anyone else they are an unknown route."""
    @wraps(fn)
    def wrapper(*a, **kw):
        if not g.get("feed"):
            abort(404)  # Flask's own "Not Found", the same body an unknown route gets
        return fn(*a, **kw)
    return wrapper


def is_admin():
    """Only a signed-in email in ADMIN_EMAILS. LAN users have no email, so they are never admins."""
    return g.user["email"] in ADMIN_EMAILS


def require_admin_for_owner(new, stored=None):
    """Whose tab is whose decides who is shielded from spoilers, so only admins may change it.
    Sending the stored value again is not a change."""
    if new != (stored or None) and not is_admin():
        abort(403, "Only an admin can change whose list this is.")


def editor_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if g.user["role"] != "editor":
            abort(403, "Only editors can do that.")
        return fn(*a, **kw)
    return wrapper


@app.post("/api/lan-tab")
def set_lan_tab():
    """A LAN visitor says which tab is theirs ({"person_id": id}) or that they're just looking
    ({"person_id": null}). Either answer can be changed at any time."""
    if g.user["source"] != "lan":
        abort(403, "Only visitors on the home network pick a tab.")
    pid = json_body().get("person_id")
    if pid is None:
        value = "none"
    else:
        if type(pid) is not int or not 0 < pid <= SQLITE_MAX_INT:
            abort(400, "person_id must be a list id or null.")
        value = str(get_person(pid)["id"])
    g.user.update(lan_tab=None if pid is None else pid, lan_tab_chosen=True)
    resp = jsonify(g.user)
    resp.set_cookie(LAN_TAB_COOKIE, value, max_age=LAN_TAB_MAX_AGE, path="/", httponly=True,
                    samesite="Strict", secure=request.is_secure)
    return resp


@app.after_request
def security_headers(resp):
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(413)
@app.errorhandler(503)
def err(e):
    if e.code == 413:
        e.description = "That photo is too large (20 MB max)."
    if request.path.startswith("/api/"):
        return jsonify(error=e.description), e.code
    return (f"<!doctype html><meta name=viewport content='width=device-width'>"
            f"<p style='font-family:sans-serif;padding:2rem'>{html.escape(str(e.description))}</p>"), e.code


@app.errorhandler(405)
def wrong_method(e):
    # A feed route called with the wrong verb must not reveal that it exists.
    if not g.get("feed") and (request.path == "/api/feed" or request.path.startswith("/api/feed/")):
        return err(NotFound())
    return e


# ---------------------------------------------------------------- helpers
def is_owner(person_row):
    """Whether this tab is the user's own: its owner email is theirs, or, for a LAN visitor (who has no
    email), it is the tab they picked. Everything that hides gift state from an owner keys off this."""
    if g.user["source"] == "lan":
        return g.user["lan_tab"] is not None and person_row["id"] == g.user["lan_tab"]
    em = g.user["email"]
    return bool(em and person_row["owner_email"] and person_row["owner_email"].lower() == em)


def get_person(pid):
    row = db().execute("SELECT * FROM people WHERE id = ?", (pid,)).fetchone()
    if not row:
        abort(404, "No such list.")
    return row


def write_lock():
    """Take the database's write lock until the next commit, so what a route checks can't change
    before it writes (another request committing in between). Ends with the request at the latest."""
    conn = db()
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    return conn


# Quantities. An item that wants one (quantity NULL or 1) keeps its purchase and reservation in its own
# columns, exactly as before quantities existed, and is the only kind the companion feed sees. An item
# that wants several keeps them in item_claims instead: one row per buyer and kind, each for some units,
# and its own columns stay clear. It stays "counted" while any claim is left, even if its quantity is
# lowered back to one, so nothing anyone recorded is lost or depends on who edits the item.
QUANTITY_MAX = 99


def wanted(item):
    """How many the owner asked for (NULL means one)."""
    return item["quantity"] or 1


def claims_of(iid):
    return db().execute("SELECT * FROM item_claims WHERE item_id = ? ORDER BY at, id", (iid,)).fetchall()


def counted(item):
    """Whether this item's gift state lives in item_claims (see above) rather than its own columns."""
    return wanted(item) > 1 or db().execute("SELECT 1 FROM item_claims WHERE item_id = ? LIMIT 1",
                                            (item["id"],)).fetchone() is not None


def tally(item):
    """(units bought, units reserved, claims) for any item; an item that wants one has no claims rows."""
    if counted(item):
        claims = claims_of(item["id"])
        return (sum(c["units"] for c in claims if c["kind"] == "purchase"),
                sum(c["units"] for c in claims if c["kind"] == "reserve"), claims)
    return int(bool(item["purchased"])), int(item["reserved_by"] is not None), []


def counts_units(iid):
    """counted() from a fresh read, for a route that has taken write_lock() since it read the item."""
    row = db().execute("SELECT id, quantity FROM items WHERE id = ?", (iid,)).fetchone()
    return bool(row) and counted(row)


def fully_bought(item):
    return tally(item)[0] >= wanted(item)


def claimed(item):
    """Whether anyone has bought or reserved any of it."""
    bought, reserved, _claims = tally(item)
    return bool(bought or reserved)


def orphaned(item):
    """The owner removed it and nobody is getting it any more. The shopper routes delete such an item
    at once; the companion feed leaves it in place (its re-label is an undo then a new claim, and its
    rollback re-applies a claim), so it is hidden everywhere until the feed claims it again."""
    return bool(item["removed_by_owner"]) and not claimed(item)


def can_see(item, owner):
    """Whether the user may know this item exists; `owner` says whether its tab is theirs.

    Every route reaches items through this, so a hidden item answers exactly like a missing one.
    """
    if item["removed_by_owner"] and (owner or orphaned(item)):
        return False
    if item["secret"]:
        # Secret ideas need an identity (LAN users could be the owner) and stay hidden from
        # the owner until the gift has been given and archived.
        return bool(g.user["email"]) and not (owner and not item["archived_at"])
    return True


def get_item(iid):
    row = db().execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
    if not row or not can_see(row, is_owner(get_person(row["person_id"]))):
        abort(404, "No such item.")
    return row


def tab_items(person, archived=False):
    """The items on a tab this user can see: the list itself, or its archived gifts."""
    q = "SELECT * FROM items WHERE person_id = ? AND archived_at IS " + ("NOT NULL" if archived else "NULL")
    owner = is_owner(person)
    return [r for r in db().execute(q + " ORDER BY position, id", (person["id"],)) if can_see(r, owner)]


def require_edit(item):
    """Editors can change any item; whoever added a secret idea can change that idea."""
    em = g.user["email"]
    if g.user["role"] != "editor" and not (em and item["secret"] and item["created_by_email"] == em):
        abort(403, "Only editors can do that.")


def claim_json(c):
    em = g.user["email"]
    return {"id": c["id"], "kind": c["kind"], "by": c["by_name"], "count": c["units"], "at": c["at"],
            "mine": bool(em and c["by_email"] == em)}


def item_json(row, owner_view):
    em = g.user["email"]
    d = {k: row[k] for k in ("id", "person_id", "name", "kind", "url", "store", "price", "priority",
                             "notes", "occasion", "position", "created_at", "created_by", "archived_at")}
    d["quantity"] = wanted(row)  # what the owner asked for: theirs to see, unlike any progress toward it
    if owner_view and not row["archived_at"]:  # keep the surprise until the gift is archived
        d.update(purchased=False, purchased_by=None, purchased_at=None, mine=False,
                 removed_by_owner=False, secret=False, my_idea=False,
                 reserved_by=None, reserved_at=None, reserved_mine=False,
                 bought_count=0, reserved_count=0, claims=[])
    elif counted(row):
        bought, reserved, claims = tally(row)
        buys = [c for c in claims if c["kind"] == "purchase"]
        holds = [c for c in claims if c["kind"] == "reserve"]
        d.update(purchased=bought >= wanted(row), purchased_by=", ".join(c["by_name"] for c in buys) or None,
                 purchased_at=max((c["at"] for c in buys), default=None),
                 removed_by_owner=bool(row["removed_by_owner"]),
                 mine=any(em and c["by_email"] == em for c in buys),
                 secret=bool(row["secret"]), my_idea=bool(em and row["secret"] and row["created_by_email"] == em),
                 reserved_by=", ".join(c["by_name"] for c in holds) or None,
                 reserved_at=max((c["at"] for c in holds), default=None),
                 reserved_mine=any(em and c["by_email"] == em for c in holds),
                 bought_count=bought, reserved_count=reserved, claims=[claim_json(c) for c in claims])
    else:
        d.update(purchased=bool(row["purchased"]), purchased_by=row["purchased_by"],
                 purchased_at=row["purchased_at"], removed_by_owner=bool(row["removed_by_owner"]),
                 mine=bool(em and row["purchased_by_email"] == em),
                 secret=bool(row["secret"]), my_idea=bool(em and row["secret"] and row["created_by_email"] == em),
                 reserved_by=row["reserved_by"], reserved_at=row["reserved_at"],
                 reserved_mine=bool(em and row["reserved_by_email"] == em),
                 bought_count=int(bool(row["purchased"])), reserved_count=int(row["reserved_by"] is not None),
                 claims=[])
    ver = row["photo_ver"]
    d["photo_url"] = f"/photos/{row['id']}/full?v={ver}" if ver else None
    d["thumb_url"] = f"/photos/{row['id']}/thumb?v={ver}" if ver else None
    return d


def photo_paths(iid):
    return (os.path.join(PHOTO_DIR, f"{iid}.jpg"), os.path.join(PHOTO_DIR, f"{iid}_t.jpg"))


def remove_photo_files(*item_ids):
    for iid in item_ids:
        for path in photo_paths(iid):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def json_body():
    data = request.get_json()
    if data is None:
        return {}
    if not isinstance(data, dict):
        abort(400, "Expected a JSON object.")
    return data


def text(data, key):
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        abort(400, f"{key} must be text.")
    return value.strip()


ABOUT_MAX = 1000


def clean_about(data):
    """The sizes and preferences note: text, cut to ABOUT_MAX characters, empty clears it."""
    return text(data, "about")[:ABOUT_MAX] or None


def clean_color(data):
    value = text(data, "color")
    if not value:
        return None
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        abort(400, "Color must look like #1f4d3a.")
    return value.lower()


def clean_item_payload(data, partial=False):
    out = {}
    if "name" in data or not partial:
        name = text(data, "name")
        if not name:
            abort(400, "Item name is required.")
        out["name"] = name[:200]
    if "kind" in data or not partial:
        kind = data.get("kind")
        if kind not in ("online", "store"):
            abort(400, "Kind must be 'online' or 'store'.")
        out["kind"] = kind
    if "url" in data:
        url = text(data, "url")
        scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(?!\d)", url)
        if scheme and scheme.group(1).lower() not in ("http", "https"):
            abort(400, "Link must be an http(s) URL.")
        if url and not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        if url and urlparse(url).scheme not in ("http", "https"):
            abort(400, "Link must be an http(s) URL.")
        out["url"] = url[:2000] or None
    if "store" in data:
        out["store"] = text(data, "store")[:120] or None
    if "price" in data:
        p = data.get("price")
        if p in (None, ""):
            out["price"] = None
        else:
            try:
                out["price"] = round(float(str(p).replace("$", "").replace(",", "").strip()), 2)
            except (ValueError, OverflowError):
                abort(400, "Price must be a number.")
            if not math.isfinite(out["price"]):  # inf/nan aren't valid JSON and would break every client
                abort(400, "Price must be a number.")
            if out["price"] < 0:
                abort(400, "Price can't be negative.")
    if "quantity" in data:
        q = data.get("quantity")
        if type(q) is not int or not 1 <= q <= QUANTITY_MAX:
            abort(400, f"Quantity must be a whole number from 1 to {QUANTITY_MAX}.")
        out["quantity"] = q if q > 1 else None  # NULL is one, as on every item from before quantities
    if "priority" in data:
        try:
            pr = int(data.get("priority"))
        except (TypeError, ValueError, OverflowError):
            abort(400, "Priority must be 1, 2 or 3.")
        out["priority"] = min(3, max(1, pr))
    if "notes" in data:
        out["notes"] = text(data, "notes")[:1000] or None
    if "occasion" in data:
        out["occasion"] = text(data, "occasion")[:60] or None
    return out


# ---------------------------------------------------------------- routes
@app.get("/healthz")
def healthz():
    # No login (load_user skips it). ha-deploy compares "commit" with what it deployed.
    return jsonify(status="ok", commit=deployed_commit())


def deployed_commit():
    """The commit this code was deployed from: the first line of COMMIT beside app.py, which the
    installer and ha-deploy write. Read on every request, so it is never stale; None when the
    file is missing or its first line is not a full 40 character SHA."""
    try:
        with open(os.path.join(BASE, "COMMIT"), encoding="ascii", errors="replace") as f:
            line = f.readline(128).strip()
    except OSError:
        return None
    return line if re.fullmatch(r"[0-9a-f]{40}", line) else None


@app.get("/")
def index():
    return send_from_directory(os.path.join(BASE, "static"), "index.html")


@app.get("/static/<path:fn>")
def static_files(fn):
    return send_from_directory(os.path.join(BASE, "static"), fn)


@app.get("/api/me")
def me():
    return jsonify(dict(g.user, admin=is_admin()))


@app.get("/api/people")
def list_people():
    rows = db().execute("SELECT * FROM people ORDER BY position, id").fetchall()
    out = []
    for r in rows:
        owner = is_owner(r)
        # Counts leave out what the owner removed, for everyone: it's no longer on their list.
        listed = [i for i in tab_items(r) if not i["removed_by_owner"]]
        archived = [i for i in tab_items(r, archived=True) if not i["removed_by_owner"]]
        d = {"id": r["id"], "name": r["name"], "color": r["color"], "is_me": owner,
             "about": r["about"] or "", "count": len(listed), "archived": len(archived)}
        if not owner:
            # An item counts as bought once all it wants are; what's left to spend is the units still to buy.
            open_ = [(i, *tally(i)[:2]) for i in listed]
            open_ = [(i, bought, held) for i, bought, held in open_ if bought < wanted(i)]
            d.update(bought=len(listed) - len(open_),
                     reserved=sum(1 for _i, _bought, held in open_ if held),
                     remaining=round(sum((i["price"] or 0) * (wanted(i) - bought) for i, bought, _held in open_), 2))
        if g.user["role"] == "editor":
            d["owner_email"] = r["owner_email"]
        out.append(d)
    return jsonify(out)


@app.get("/api/people/<int:pid>/items")
def list_items(pid):
    person = get_person(pid)
    owner = is_owner(person)
    return jsonify({"person": {"id": person["id"], "name": person["name"], "is_me": owner},
                    "items": [item_json(r, owner) for r in tab_items(person)]})


@app.get("/api/people/<int:pid>/history")
def list_history(pid):
    """Archived gifts, newest first. Archiving ends the surprise, so the owner sees the givers."""
    person = get_person(pid)
    owner = is_owner(person)
    rows = sorted(tab_items(person, archived=True), key=lambda r: (-r["archived_at"], r["id"]))
    return jsonify({"person": {"id": person["id"], "name": person["name"], "is_me": owner},
                    "items": [item_json(r, owner) for r in rows]})


@app.get("/api/occasions")
def list_occasions():
    """Occasion tags on items this user can see, most used first: suggestions for the item form."""
    owners = {p["id"]: is_owner(p) for p in db().execute("SELECT * FROM people")}
    rows = db().execute("SELECT * FROM items WHERE occasion IS NOT NULL")
    used = Counter(r["occasion"] for r in rows if can_see(r, owners[r["person_id"]]))
    return jsonify(sorted(used, key=lambda o: (-used[o], o.lower())))


def insert_item(pid, data, secret=False):
    data.setdefault("priority", 2)
    pos = db().execute("SELECT COALESCE(MAX(position), -1) + 1 FROM items WHERE person_id = ?",
                       (pid,)).fetchone()[0]
    cur = db().execute(
        "INSERT INTO items (person_id, name, kind, url, store, price, priority, notes, occasion, position, "
        "created_at, created_by, created_by_email, secret, quantity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, data["name"], data["kind"], data.get("url"), data.get("store"), data.get("price"),
         data["priority"], data.get("notes"), data.get("occasion"), pos, int(time.time()),
         g.user["name"], g.user["email"], int(secret), data.get("quantity")))
    db().commit()
    return jsonify(item_json(get_item(cur.lastrowid), is_owner(get_person(pid)))), 201


@app.post("/api/people/<int:pid>/items")
@editor_required
def add_item(pid):
    get_person(pid)
    return insert_item(pid, clean_item_payload(json_body()))


@app.post("/api/people/<int:pid>/ideas")
def add_idea(pid):
    """A secret gift idea: anyone signed in can add one to someone else's tab."""
    person = get_person(pid)
    if not g.user["email"]:
        abort(403, "Sign in to add secret ideas.")
    if is_owner(person):
        abort(403, "Secret ideas are for other people's lists.")
    return insert_item(pid, clean_item_payload(json_body()), secret=True)


@app.patch("/api/items/<int:iid>")
def edit_item(iid):
    write_lock()  # a purchase landing between the check below and the update must not slip past it
    item = get_item(iid)
    require_edit(item)
    data = clean_item_payload(json_body(), partial=True)
    if data.get("quantity") and not counted(item):
        start_counting(item)
    if data:
        sets = ", ".join(f"{k} = ?" for k in data)
        db().execute(f"UPDATE items SET {sets} WHERE id = ?", (*data.values(), iid))
        db().commit()
    return jsonify(item_json(get_item(iid), is_owner(get_person(item["person_id"]))))


def start_counting(item):
    """An item that wanted one now wants several: its purchase or reservation, if any, becomes a claim
    of one unit, and its own columns are cleared. Lowering the quantity again never undoes this."""
    for kind, by, email, at in (("purchase", "purchased_by", "purchased_by_email", "purchased_at"),
                                ("reserve", "reserved_by", "reserved_by_email", "reserved_at")):
        if (item["purchased"] if kind == "purchase" else item[by] is not None):
            db().execute("INSERT INTO item_claims (item_id, kind, units, by_name, by_email, at) VALUES (?,?,?,?,?,?)",
                         (item["id"], kind, 1, item[by] or "", item[email], item[at] or int(time.time())))
    db().execute("UPDATE items SET purchased = 0, purchased_by = NULL, purchased_by_email = NULL, purchased_at = NULL, "
                 "reserved_by = NULL, reserved_by_email = NULL, reserved_at = NULL WHERE id = ?", (item["id"],))


@app.delete("/api/items/<int:iid>")
def delete_item(iid):
    write_lock()
    item = get_item(iid)
    require_edit(item)
    if is_owner(get_person(item["person_id"])) and claimed(item):
        # Already bought or reserved for them: hide from the owner instead of erasing the record.
        db().execute("UPDATE items SET removed_by_owner = 1 WHERE id = ?", (iid,))
    else:
        db().execute("DELETE FROM items WHERE id = ?", (iid,))
        remove_photo_files(iid)
    db().commit()
    return jsonify(ok=True)


@app.post("/api/items/<int:iid>/move")
@editor_required
def move_item(iid):
    item = get_item(iid)
    if item["archived_at"]:
        abort(400, "Archived items aren't on the list. Restore it first.")
    direction = json_body().get("dir")
    if direction not in ("up", "down"):
        abort(400, 'dir must be "up" or "down".')
    rows = db().execute("SELECT * FROM items WHERE person_id = ? AND archived_at IS NULL ORDER BY position, id",
                        (item["person_id"],)).fetchall()
    ids = [r["id"] for r in rows]
    # Swap with the neighbor the user can see: the owner's view leaves out removed items and secret ideas.
    owner = is_owner(get_person(item["person_id"]))
    seen = [n for n, r in enumerate(rows) if can_see(r, owner)]
    k = seen.index(ids.index(iid))
    k2 = k - 1 if direction == "up" else k + 1
    if 0 <= k2 < len(seen):
        i, j = seen[k], seen[k2]
        ids[i], ids[j] = ids[j], ids[i]
        for pos, x in enumerate(ids):
            db().execute("UPDATE items SET position = ? WHERE id = ?", (pos, x))
        db().commit()
    return jsonify(ok=True)


@app.put("/api/people/<int:pid>/order")
@editor_required
def reorder_items(pid):
    """Set the whole order of a tab at once (drag and drop). `ids` must be exactly the tab's
    non-archived items this user can see. Anything else, including an id hidden from them, gets
    the same 400 as an id that doesn't exist, so the answer reveals nothing. Hidden items keep
    their slots; the visible ones fill the rest in the order given."""
    person = get_person(pid)
    ids = json_body().get("ids")
    conn = db()
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")  # nothing may change between the check and the write
    rows = conn.execute("SELECT * FROM items WHERE person_id = ? AND archived_at IS NULL ORDER BY position, id",
                        (pid,)).fetchall()
    owner = is_owner(person)
    slots = [n for n, r in enumerate(rows) if can_see(r, owner)]
    visible = {rows[n]["id"] for n in slots}
    if (not isinstance(ids, list) or not all(type(x) is int for x in ids)
            or len(ids) != len(slots) or set(ids) != visible):
        abort(400, "The list changed. Refresh and try again.")
    order = [r["id"] for r in rows]
    for n, iid in zip(slots, ids):
        order[n] = iid
    for pos, iid in enumerate(order):
        conn.execute("UPDATE items SET position = ? WHERE id = ?", (pos, iid))
    conn.commit()
    return jsonify(ok=True)


def shopper_item(iid):
    """An item someone may buy or reserve: not on their own tab, and not archived."""
    item = get_item(iid)
    if is_owner(get_person(item["person_id"])):
        abort(403, "That's your own list — no peeking!")
    if item["archived_at"]:
        abort(400, "That gift has been archived. Restore it to the list first.")
    return item


def claim_count(data, default):
    """How many units a purchase or reservation is for: `count`, a whole number from 1 to QUANTITY_MAX."""
    n = data.get("count")
    if n is None:
        return default
    if type(n) is not int or not 1 <= n <= QUANTITY_MAX:
        abort(400, f"count must be a whole number from 1 to {QUANTITY_MAX}.")
    return n


def claim_units(item, data, kind):
    """Buy or reserve some units of an item that wants several (see counted()); the caller holds
    write_lock(). Purchases and reservations together never exceed the quantity, a signed-in shopper's
    claims of a kind add up in one row, and buying uses up their own reservation first."""
    em = g.user["email"]
    iid, want = item["id"], wanted(item)
    bought, reserved, claims = tally(item)
    mine = {c["kind"]: c for c in claims if em and c["by_email"] == em}
    held = mine["reserve"]["units"] if kind == "purchase" and "reserve" in mine else 0
    n = claim_count(data, held or 1)
    # What nobody has claimed (none once the owner removed it, or lowered the quantity under the claims),
    # plus your own reservation, which is always yours to buy.
    free = (0 if item["removed_by_owner"] else max(0, want - bought - reserved)) + held
    if n > free:
        if item["removed_by_owner"]:
            abort(400, "It was taken off the list, so no more can be claimed.")
        abort(400, f"All {want} are already bought or reserved." if free <= 0 else f"Only {free} left to get.")
    who = text(data, "by")[:80] or g.user["name"]
    now = int(time.time())
    if held:
        used = min(n, held)
        if used == held:
            db().execute("DELETE FROM item_claims WHERE id = ?", (mine["reserve"]["id"],))
        else:
            db().execute("UPDATE item_claims SET units = units - ? WHERE id = ?", (used, mine["reserve"]["id"]))
    if kind in mine:
        db().execute("UPDATE item_claims SET units = units + ?, by_name = ?, at = ? WHERE id = ?",
                     (n, who, now, mine[kind]["id"]))
    else:
        db().execute("INSERT INTO item_claims (item_id, kind, units, by_name, by_email, at) VALUES (?,?,?,?,?,?)",
                     (iid, kind, n, who, em, now))
    db().commit()
    return jsonify(item_json(get_item(iid), False))


def drop_claim(item, data, kind):
    """Undo a purchase or release a reservation of an item that wants several: the caller's own, or with
    `claim_id` a given one (an editor may pick anyone's). The caller holds write_lock()."""
    em = g.user["email"]
    claims = [c for c in claims_of(item["id"]) if c["kind"] == kind]
    cid = data.get("claim_id")
    denied = ("Only the person who marked it (or an editor) can undo that." if kind == "purchase"
              else "Only the person who reserved it (or an editor) can release it.")
    if cid is None:
        target = next((c for c in claims if em and c["by_email"] == em), None)
        if target is None:
            if g.user["role"] != "editor":
                abort(403, denied)
            if claims:
                abort(400, "Say whose to undo (claim_id).")
            return jsonify(item_json(item, False))  # nothing to undo is harmless, as for an item that wants one
    else:
        if type(cid) is not int:
            abort(400, "claim_id must be a number.")
        target = next((c for c in claims if c["id"] == cid), None)
        if target is None:
            abort(400, "That has already been undone.")
        if not (em and target["by_email"] == em) and g.user["role"] != "editor":
            abort(403, denied)
    db().execute("DELETE FROM item_claims WHERE id = ?", (target["id"],))
    if item["removed_by_owner"] and not claimed(item):
        # Owner already removed it; once nobody is getting any of it there's nothing to keep.
        db().execute("DELETE FROM items WHERE id = ?", (item["id"],))
        db().commit()
        remove_photo_files(item["id"])
        return jsonify(deleted=True)
    db().commit()
    return jsonify(item_json(get_item(item["id"]), False))


@app.post("/api/items/<int:iid>/purchase")
def purchase(iid):
    item = shopper_item(iid)
    data = json_body()
    em = g.user["email"]
    write_lock()  # from here on nobody can switch it between wanting one and wanting several
    if counts_units(iid):
        item = shopper_item(iid)  # read again under the lock
        wants = data.get("purchased", True)
        return claim_units(item, data, "purchase") if wants else drop_claim(item, data, "purchase")
    if data.get("purchased", True):
        who = text(data, "by")[:80] or g.user["name"]
        # Claim it in one statement so two shoppers tapping at once can't both succeed. Someone
        # else's reservation blocks it; buying ends the reservation.
        cur = db().execute("UPDATE items SET purchased = 1, purchased_by = ?, purchased_by_email = ?, "
                           "purchased_at = ?, reserved_by = NULL, reserved_by_email = NULL, reserved_at = NULL "
                           "WHERE id = ? AND purchased = 0 AND (reserved_by IS NULL OR reserved_by_email = ?)",
                           (who, em, int(time.time()), iid, em))
        if cur.rowcount == 0:
            now = get_item(iid)
            if now["purchased"]:
                abort(400, f"Already marked as purchased by {now['purchased_by']}.")
            abort(400, f"{now['reserved_by']} has reserved this. Only they can mark it purchased.")
    else:
        mine = em and item["purchased_by_email"] == em
        if not (mine or g.user["role"] == "editor"):
            abort(403, "Only the person who marked it (or an editor) can undo that.")
        if item["removed_by_owner"]:
            # Owner already removed it; once it's no longer bought there's nothing to keep.
            db().execute("DELETE FROM items WHERE id = ?", (iid,))
            db().commit()
            remove_photo_files(iid)
            return jsonify(deleted=True)
        db().execute("UPDATE items SET purchased = 0, purchased_by = NULL, purchased_by_email = NULL, "
                     "purchased_at = NULL WHERE id = ?", (iid,))
    db().commit()
    return jsonify(item_json(get_item(iid), False))


@app.post("/api/items/<int:iid>/reserve")
def reserve(iid):
    item = shopper_item(iid)
    data = json_body()
    em = g.user["email"]
    write_lock()
    if counts_units(iid):
        item = shopper_item(iid)
        wants = data.get("reserved", True)
        return claim_units(item, data, "reserve") if wants else drop_claim(item, data, "reserve")
    if data.get("reserved", True):
        who = text(data, "by")[:80] or g.user["name"]
        cur = db().execute("UPDATE items SET reserved_by = ?, reserved_by_email = ?, reserved_at = ? "
                           "WHERE id = ? AND purchased = 0 AND reserved_by IS NULL",
                           (who, em, int(time.time()), iid))
        if cur.rowcount == 0:
            now = get_item(iid)
            if now["purchased"]:
                abort(400, f"Already marked as purchased by {now['purchased_by']}.")
            abort(400, f"Already reserved by {now['reserved_by']}.")
    else:
        mine = em and item["reserved_by_email"] == em
        if not (mine or g.user["role"] == "editor"):
            abort(403, "Only the person who reserved it (or an editor) can release it.")
        if item["removed_by_owner"] and not item["purchased"]:
            # Owner already removed it; once nobody is getting it there's nothing to keep.
            db().execute("DELETE FROM items WHERE id = ?", (iid,))
            db().commit()
            remove_photo_files(iid)
            return jsonify(deleted=True)
        db().execute("UPDATE items SET reserved_by = NULL, reserved_by_email = NULL, reserved_at = NULL "
                     "WHERE id = ?", (iid,))
    db().commit()
    return jsonify(item_json(get_item(iid), False))


OWN_ARCHIVE = "Someone else has to archive the gifts on your own list."


@app.post("/api/items/<int:iid>/archive")
@editor_required
def archive_item(iid):
    write_lock()
    item = get_item(iid)
    if is_owner(get_person(item["person_id"])):
        abort(403, OWN_ARCHIVE)
    if json_body().get("archived", True):
        if not fully_bought(item):
            abort(400, f"Only items bought in full ({wanted(item)}) can be archived." if counted(item)
                  else "Only purchased items can be archived.")
        db().execute("UPDATE items SET archived_at = ? WHERE id = ? AND archived_at IS NULL",
                     (int(time.time()), iid))
    else:
        db().execute("UPDATE items SET archived_at = NULL WHERE id = ?", (iid,))
    db().commit()
    return jsonify(item_json(get_item(iid), False))


@app.post("/api/people/<int:pid>/archive")
@editor_required
def archive_purchased(pid):
    """Archive everything purchased on a tab, e.g. once the presents have been opened."""
    if is_owner(get_person(pid)):
        abort(403, OWN_ARCHIVE)
    write_lock()
    # Whole items only: one that wants several goes once all of them are bought.
    done = [r["id"] for r in db().execute("SELECT * FROM items WHERE person_id = ? AND archived_at IS NULL",
                                          (pid,)).fetchall() if fully_bought(r)]
    now = int(time.time())
    for iid in done:
        db().execute("UPDATE items SET archived_at = ? WHERE id = ?", (now, iid))
    db().commit()
    return jsonify(archived=len(done))


OWN_TRANSFER = "Someone else has to move items off your own list."


@app.post("/api/items/<int:iid>/transfer")
@editor_required
def transfer_item(iid):
    """Move an item filed on the wrong tab to another one. It keeps its purchase, reservation, secret,
    occasion and photo (photos are keyed by item id), and goes to the end of the new tab's order."""
    item = get_item(iid)
    if is_owner(get_person(item["person_id"])):
        # One answer for every item on their own tab: anything else would tell bought from open, and
        # moving a bought item to another tab would let them read its state there.
        abort(403, OWN_TRANSFER)
    pid = json_body().get("person_id")
    if isinstance(pid, bool) or not isinstance(pid, int):
        abort(400, "person_id must be a list id.")
    if not 0 < pid <= SQLITE_MAX_INT:
        abort(404, "No such list.")
    get_person(pid)
    if pid == item["person_id"]:
        abort(400, "It's already on that list.")
    if item["archived_at"]:
        abort(400, "Archived items aren't on the list. Restore it first.")
    if item["removed_by_owner"]:
        abort(400, "Removed items can't be moved.")
    # Guarded, so an archive or owner removal landing in between leaves the item where it was.
    cur = db().execute("UPDATE items SET person_id = ?, position = (SELECT COALESCE(MAX(position), -1) + 1 "
                       "FROM items WHERE person_id = ?) WHERE id = ? AND person_id = ? AND archived_at IS NULL "
                       "AND removed_by_owner = 0", (pid, pid, iid, item["person_id"]))
    db().commit()
    if cur.rowcount == 0:
        abort(400, "That item just changed. Refresh and try again.")
    # Never the item: on its new tab it may be hidden from the person who moved it.
    return jsonify(ok=True)


# ---------------------------------------------------------------- companion feed
# One trusted service on the LAN (FEED_TOKEN) reads the tabs in FEED_PEOPLE with their full gift
# state and reserves or buys on someone's behalf. Its reservations and purchases carry no email,
# which is how it tells its own from a signed-in shopper's: it may only change the former. (A LAN
# visitor's carry no email either, so the feed may change those too.) The contract it is held to is
# SDNick484/gift-tracker docs/wishlist-feed.md. That contract has no quantities, so an item that counts
# units (see counted()) is left out of the feed and answers like an unknown id.
FEED_ENDPOINTS = ("feed", "feed_reserve", "feed_purchase")
FEED_FIELDS = ("id", "name", "url", "store", "price", "occasion", "secret", "reserved_by",
               "reserved_by_email", "purchased", "purchased_by", "purchased_by_email", "archived_at")


def feed_item_json(row):
    d = {k: row[k] for k in FEED_FIELDS}
    d["secret"], d["purchased"] = bool(row["secret"]), bool(row["purchased"])
    return d


SQLITE_MAX_INT = 2 ** 63 - 1


def feed_item(iid):
    """An unarchived item on a tab the feed exposes; anything else (an archived gift, another tab, an item
    that wants several, an id SQLite can't hold) answers exactly like a missing id, which the tracker reads
    as "gone, refetch"."""
    if iid > SQLITE_MAX_INT:
        abort(404, "No such item.")
    row = db().execute("SELECT items.*, people.name AS tab_name FROM items JOIN people ON people.id = person_id "
                       "WHERE items.id = ? AND items.archived_at IS NULL", (iid,)).fetchone()
    if not row or row["tab_name"].strip().lower() not in FEED_PEOPLE or counted(row):
        abort(404, "No such item.")
    return row


def feed_lock(iid):
    """Take write_lock() and make sure the item still wants just one: from here to the write it can't
    start counting units (the claim below would land in columns such an item no longer reads)."""
    write_lock()
    if counts_units(iid):
        abort(404, "No such item.")


def feed_conflict(msg):
    return jsonify(error=msg), 409


def feed_label(data):
    who = text(data, "by")[:80]
    if not who:
        abort(400, "by must name who it is for.")
    return who


@app.get("/api/feed", provide_automatic_options=False)
@feed_required
def feed():
    archived = request.args.get("archived") == "1"
    people = [p for p in db().execute("SELECT id, name FROM people ORDER BY position, id")
              if p["name"].strip().lower() in FEED_PEOPLE]
    q = "SELECT * FROM items WHERE person_id = ?" + ("" if archived else " AND archived_at IS NULL")
    return jsonify(people=[{"id": p["id"], "name": p["name"],
                            "items": [feed_item_json(r) for r in db().execute(q + " ORDER BY position, id",
                                                                              (p["id"],))
                                      if not orphaned(r) and not counted(r)]}
                           for p in people])


@app.post("/api/feed/items/<int:iid>/reserve", provide_automatic_options=False)
@feed_required
def feed_reserve(iid):
    feed_item(iid)
    feed_lock(iid)
    data = json_body()
    if "by" not in data:
        abort(400, "by is required: a name to reserve, or null to release.")
    if data["by"] is not None:
        who = feed_label(data)
        # One statement, like reserve(): a shopper's reservation or a purchase landing at the same
        # moment makes it match nothing. A feed reservation (no email) may be re-labelled.
        # Re-labelling to the same name keeps when it was first reserved.
        cur = db().execute("UPDATE items SET reserved_at = CASE WHEN reserved_by IS ? THEN reserved_at ELSE ? END, "
                           "reserved_by = ?, reserved_by_email = NULL "
                           "WHERE id = ? AND purchased = 0 AND archived_at IS NULL "
                           "AND (reserved_by IS NULL OR reserved_by_email IS NULL)", (who, int(time.time()), who, iid))
    else:
        cur = db().execute("UPDATE items SET reserved_by = NULL, reserved_by_email = NULL, reserved_at = NULL "
                           "WHERE id = ? AND archived_at IS NULL AND (reserved_by IS NULL OR reserved_by_email IS NULL)",
                           (iid,))
    db().commit()
    now = feed_item(iid)
    if cur.rowcount == 0:
        if now["purchased"]:
            return feed_conflict(f"Already purchased by {now['purchased_by']}.")
        return feed_conflict(f"Reserved by {now['reserved_by']}.")
    return jsonify(feed_item_json(now))


@app.post("/api/feed/items/<int:iid>/purchase", provide_automatic_options=False)
@feed_required
def feed_purchase(iid):
    feed_item(iid)
    feed_lock(iid)
    data = json_body()
    purchased = data.get("purchased", True)
    if not isinstance(purchased, bool):
        abort(400, "purchased must be true or false.")
    if purchased:
        who = feed_label(data)
        # Same claim as purchase(): buying ends a feed reservation; a shopper's reservation blocks it.
        cur = db().execute("UPDATE items SET purchased = 1, purchased_by = ?, purchased_by_email = NULL, "
                           "purchased_at = ?, reserved_by = NULL, reserved_by_email = NULL, reserved_at = NULL "
                           "WHERE id = ? AND purchased = 0 AND archived_at IS NULL "
                           "AND (reserved_by IS NULL OR reserved_by_email IS NULL)", (who, int(time.time()), iid))
    else:
        # Undo only the feed's own purchase; undoing something not purchased is harmless.
        cur = db().execute("UPDATE items SET purchased = 0, purchased_by = NULL, purchased_by_email = NULL, "
                           "purchased_at = NULL WHERE id = ? AND archived_at IS NULL "
                           "AND (purchased = 0 OR purchased_by_email IS NULL)", (iid,))
    db().commit()
    now = feed_item(iid)
    if cur.rowcount == 0:
        if now["purchased"]:
            return feed_conflict(f"{'Already purchased' if purchased else 'Purchased'} by {now['purchased_by']}.")
        return feed_conflict(f"Reserved by {now['reserved_by']}.")
    return jsonify(feed_item_json(now))


# ---------------------------------------------------------------- photos
def _flatten(img):
    """Apply camera rotation, drop metadata, and composite transparency onto white."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return img.convert("RGB")


def _write_jpeg(img, fp, max_side):
    out = img.copy()
    out.thumbnail((max_side, max_side), Image.LANCZOS)
    out.save(fp, "JPEG", quality=84, optimize=True, progressive=True)


def _save_jpeg(img, path, max_side):
    tmp = path + ".tmp"
    _write_jpeg(img, tmp, max_side)
    os.replace(tmp, path)


@app.post("/api/items/<int:iid>/photo")
def upload_photo(iid):
    item = get_item(iid)
    require_edit(item)
    if Image is None:
        abort(503, "Photo support isn't installed on the server (py3-pillow).")
    f = request.files.get("photo")
    if not f:
        abort(400, "No photo received.")
    try:
        img = Image.open(f.stream, formats=PHOTO_FORMATS)
        img.load()
        img = _flatten(img)
    except Exception:  # noqa: BLE001 — anything Pillow can't decode is "not an image"
        abort(400, "That file isn't a photo I can read. Try a JPEG or PNG.")
    os.makedirs(PHOTO_DIR, exist_ok=True)
    full, thumb = photo_paths(iid)
    _save_jpeg(img, full, PHOTO_MAX)
    _save_jpeg(img, thumb, THUMB_MAX)
    ver = (item["photo_ver"] or 0) + 1
    db().execute("UPDATE items SET photo_ver = ? WHERE id = ?", (ver, iid))
    db().commit()
    return jsonify(item_json(get_item(iid), is_owner(get_person(item["person_id"]))))


@app.delete("/api/items/<int:iid>/photo")
def delete_photo(iid):
    item = get_item(iid)
    require_edit(item)
    db().execute("UPDATE items SET photo_ver = NULL WHERE id = ?", (iid,))
    db().commit()
    remove_photo_files(iid)
    return jsonify(item_json(get_item(iid), is_owner(get_person(item["person_id"]))))


@app.get("/photos/<int:iid>/<size>")
def get_photo(iid, size):
    if size not in ("full", "thumb"):
        abort(404, "Not found.")
    item = get_item(iid)
    if not item["photo_ver"]:
        abort(404, "No photo.")
    full, thumb = photo_paths(iid)
    resp = send_from_directory(PHOTO_DIR, os.path.basename(full if size == "full" else thumb),
                               mimetype="image/jpeg")
    # URL carries ?v=<version>, so a changed photo gets a new URL; cache privately.
    resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    return resp


# ---------------------------------------------------------------- link preview
# The server fetches links an editor pastes, so each hop is checked to stay off the home network:
# http(s) only, every resolved address public, and the connection goes to the address checked.
PREVIEW_TIMEOUT = 5                    # seconds per fetch, redirects included
PREVIEW_PAGE_MAX = 1024 * 1024         # bytes of a page read; the tags we want are near the top
PREVIEW_IMAGE_MAX = 20 * 1024 * 1024
PREVIEW_REDIRECTS = 3
PREVIEW_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
PREVIEW_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; FamilyWishList/1.0; +link preview)",
                   "Accept-Encoding": "identity", "Connection": "close"}


class PreviewError(Exception):
    """The link couldn't be read. The reason is logged, never shown: failing is normal."""


def _public_ip(addr):
    """Whether the server may connect to `addr`: a global unicast address, nothing at home."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.sixtofour or ip.teredo:  # tunnels that wrap an IPv4 address nobody checked
            return False
        ip = ip.ipv4_mapped or ip
    return ip.is_global and not ip.is_multicast and not _is_private(str(ip))


def _resolve(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise PreviewError(f"can't resolve {host}: {exc}") from exc
    return [info[4][0] for info in infos]


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to an address checked in advance, so a second DNS answer can't point it home."""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self.ip = ip

    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout):
        self.tls = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self.tls)
        self.ip = ip

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self.tls.wrap_socket(sock, server_hostname=self.host)  # certificate checked for the name


def _open(url, ip, timeout):
    """GET `url` from the address `ip`. The one place that touches the network (tests stub it)."""
    u = urlparse(url)
    cls = _PinnedHTTPS if u.scheme == "https" else _PinnedHTTP
    conn = cls(u.hostname, u.port, ip, timeout)
    path = quote(u.path or "/", safe="!$%&'()*+,/:;=@~") + (f"?{quote(u.query, safe='!$%&()*+,/:;=?@~')}"
                                                            if u.query else "")
    conn.request("GET", path, headers=PREVIEW_HEADERS)
    return conn.getresponse()


def _read(resp, limit, deadline):
    """Up to limit + 1 bytes of the body, so the caller can tell whether there was more."""
    body = bytearray()
    while len(body) <= limit:
        if time.monotonic() > deadline:
            raise PreviewError("timed out")
        chunk = resp.read1(min(64 * 1024, limit + 1 - len(body)))
        if not chunk:
            break
        body += chunk
    return bytes(body)


def _fetch(url, accept, limit, truncate=False):
    """Fetch an http(s) URL whose Content-Type starts with `accept`: (final URL, Content-Type, body).

    Follows up to PREVIEW_REDIRECTS redirects, checking every hop. A body over `limit` bytes is
    refused, or cut at `limit` when `truncate` is set.
    """
    deadline = time.monotonic() + PREVIEW_TIMEOUT
    for _hop in range(PREVIEW_REDIRECTS + 1):
        u = urlparse(url)
        try:
            host = u.hostname.encode("idna").decode("ascii") if u.hostname else ""
            port = u.port or (443 if u.scheme == "https" else 80)
        except (UnicodeError, ValueError) as exc:
            raise PreviewError(f"bad link {url!r}") from exc
        if u.scheme not in ("http", "https") or not host:
            raise PreviewError(f"not an http(s) link: {url!r}")
        addrs = _resolve(host, port)
        if not addrs or not all(_public_ip(a) for a in addrs):
            raise PreviewError(f"{host} resolves to a private address")
        left = deadline - time.monotonic()
        if left <= 0:
            raise PreviewError("timed out")
        try:
            resp = _open(u._replace(netloc=f"[{host}]:{port}" if ":" in host else f"{host}:{port}").geturl(),
                         addrs[0], left)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise PreviewError(f"fetching {host} failed: {exc}") from exc
        try:
            if resp.status in (301, 302, 303, 307, 308):
                location = (resp.getheader("Location") or "").strip()
                if not location:
                    raise PreviewError("redirect without a Location")
                url = urljoin(url, location)
                continue
            if resp.status != 200:
                raise PreviewError(f"{host} answered {resp.status}")
            ctype = resp.getheader("Content-Type") or ""
            if not ctype.split(";")[0].strip().lower().startswith(accept):
                raise PreviewError(f"{host} sent {ctype or 'no Content-Type'}, not {accept}")
            if (resp.getheader("Content-Encoding") or "identity").strip().lower() != "identity":
                raise PreviewError(f"{host} sent an encoded body")
            length = resp.getheader("Content-Length") or ""
            if not truncate and length.isdigit() and int(length) > limit:
                raise PreviewError(f"{host} sent {length} bytes")
            try:
                body = _read(resp, limit, deadline)
            except (OSError, http.client.HTTPException) as exc:
                raise PreviewError(f"reading {host} failed: {exc}") from exc
            if len(body) > limit:
                if not truncate:
                    raise PreviewError(f"{host} sent more than {limit} bytes")
                body = body[:limit]
            return url, ctype, body
        finally:
            resp.close()
    raise PreviewError("too many redirects")


class _PageMeta(HTMLParser):
    """Collects <meta> values, the <title> and JSON-LD blocks from a page."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta, self.title, self.ld = {}, "", []
        self._in, self._buf = None, []

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): v or "" for k, v in attrs}
        key = (a.get("property") or a.get("name") or a.get("itemprop") or "").strip().lower()
        if key and "content" in a:
            self.meta.setdefault(key, a["content"].strip())
        if tag == "title" and not self.title:
            self._in, self._buf = "title", []
        elif tag == "script" and a.get("type", "").split(";")[0].strip().lower() == "application/ld+json":
            self._in, self._buf = "ld", []

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if self._in == "title" and tag == "title":
            self.title = "".join(self._buf)
        elif self._in == "ld" and tag == "script":
            self.ld.append("".join(self._buf))
        else:
            return
        self._in = None


def _price(value):
    """A price from a page: 19.99, "1,299.00", "$19.99" or "19,99". None unless it's a sane amount."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        p = float(value)
    elif isinstance(value, str):
        s = re.sub(r"[^\d.,]", "", value)
        s = s.replace(",", ".") if re.fullmatch(r"\d+,\d{1,2}", s) else s.replace(",", "")
        try:
            p = float(s)
        except ValueError:
            return None
    else:
        return None
    return round(p, 2) if math.isfinite(p) and 0 < p < 1e9 else None


def _ld_price(node, in_offer=False, depth=0):
    """The first price inside an `offers` object anywhere in a JSON-LD tree."""
    if depth > 40:
        return None
    if isinstance(node, dict):
        if in_offer:
            for key in ("price", "lowPrice"):
                p = _price(node.get(key))
                if p is not None:
                    return p
        children = [(v, in_offer or k in ("offers", "priceSpecification")) for k, v in node.items()]
    elif isinstance(node, list):
        children = [(v, in_offer) for v in node]
    else:
        return None
    for child, offer in children:
        p = _ld_price(child, offer, depth + 1)
        if p is not None:
            return p
    return None


def parse_preview(html, base_url):
    """{title, price, image_url} from a page's Open Graph tags, JSON-LD and <title>."""
    page = _PageMeta()
    try:
        page.feed(html)
        page.close()
    except Exception:  # noqa: BLE001 — keep whatever was collected before the parser gave up
        pass
    m = page.meta
    title = " ".join((m.get("og:title") or m.get("twitter:title") or page.title).split())[:200] or None
    price = None
    for key in ("product:price:amount", "og:price:amount", "price"):
        price = price or _price(m.get(key))
    for block in page.ld:
        if price is None:
            try:
                price = _ld_price(json.loads(block))
            except (ValueError, RecursionError):
                pass
    image = None
    for key in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"):
        if m.get(key):
            candidate = urljoin(base_url, m[key])
            if urlparse(candidate).scheme in ("http", "https"):
                image = candidate
                break
    return {"title": title, "price": price, "image_url": image}


def preview_image(url):
    """Download a page's image and re-encode it like an upload, as a data: URL (the CSP allows
    no other origins). None when that fails."""
    if Image is None:
        return None
    try:
        _url, _ctype, data = _fetch(url, "image/", PREVIEW_IMAGE_MAX)
        img = Image.open(io.BytesIO(data), formats=PREVIEW_FORMATS)
        img.load()
        img = _flatten(img)
    except PreviewError as exc:
        app.logger.info("Link preview image skipped: %s", exc)
        return None
    except Exception:  # noqa: BLE001 — anything Pillow can't decode is "no image"
        return None
    buf = io.BytesIO()
    _write_jpeg(img, buf, PHOTO_MAX)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


@app.post("/api/preview")
@editor_required
def preview_link():
    """Name, price and photo for a pasted link: {title, price, image}, null where unknown."""
    url = clean_item_payload({"url": text(json_body(), "url")}, partial=True)["url"]
    if not url:
        abort(400, "Paste a link first.")
    try:
        final, ctype, body = _fetch(url, "text/html", PREVIEW_PAGE_MAX, truncate=True)
    except PreviewError as exc:
        app.logger.info("Link preview failed: %s", exc)
        return jsonify(error="Couldn't read that page."), 502
    charset = re.search(r"charset=[\"']?([\w.:-]+)", ctype, re.I)
    try:
        html = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    found = parse_preview(html, final)
    return jsonify(title=found["title"], price=found["price"],
                   image=preview_image(found["image_url"]) if found["image_url"] else None)


# ---------------------------------------------------------------- export (editors)
EXPORT_COLUMNS = ("list", "name", "kind", "url", "store", "price", "priority", "occasion", "notes",
                  "added_by", "added_on", "status", "reserved_by", "purchased_by", "purchased_on",
                  "secret_idea")


def csv_cell(value):
    """One CSV cell. Text a spreadsheet would run as a formula gets a leading apostrophe."""
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.2f}"
    value = str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def iso_date(epoch):
    """Epoch seconds as an ISO date in UTC, or blank."""
    return time.strftime("%Y-%m-%d", time.gmtime(epoch)) if epoch else ""


@app.get("/api/export.csv")
@editor_required
def export_csv():
    """Every list as one CSV file. Rows come from tab_items and item_json, so hidden items are absent
    and the requester's own tab carries no purchase or reservation state, as on screen."""
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(EXPORT_COLUMNS)
    for person in db().execute("SELECT * FROM people ORDER BY position, id").fetchall():
        owner = is_owner(person)
        for archived in (False, True):
            for row in tab_items(person, archived=archived):
                d = item_json(row, owner)
                if archived:
                    status = "given"
                elif d["purchased"]:
                    status = "purchased"
                elif d["bought_count"]:
                    status = f"{d['bought_count']} of {d['quantity']} purchased"
                elif d["reserved_by"] is not None:
                    status = "reserved"
                else:
                    status = "wanted"
                reserved_by, purchased_by = d["reserved_by"], d["purchased_by"]
                if d["claims"]:  # an item that wants several: who has how many, e.g. "Sam (2), Jordan (1)"
                    reserved_by, purchased_by = (", ".join(f"{c['by']} ({c['count']})" for c in d["claims"]
                                                           if c["kind"] == k) or None
                                                 for k in ("reserve", "purchase"))
                w.writerow([csv_cell(v) for v in (
                    person["name"], d["name"], d["kind"], d["url"], d["store"], d["price"], d["priority"],
                    d["occasion"], d["notes"], d["created_by"], iso_date(d["created_at"]), status,
                    reserved_by, purchased_by, iso_date(d["purchased_at"]),
                    "yes" if d["secret"] else "")])
    resp = app.response_class(out.getvalue(), mimetype="text/csv")
    resp.headers["Content-Type"] = "text/csv; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="wishlists-{iso_date(time.time())}.csv"'
    return resp


# ---------------------------------------------------------------- settings (editors)
@app.post("/api/people")
@editor_required
def add_person():
    data = json_body()
    name = text(data, "name")[:60]
    if not name:
        abort(400, "Name is required.")
    owner = text(data, "owner_email").lower() or None
    require_admin_for_owner(owner)
    color = clean_color(data)
    about = clean_about(data)
    pos = db().execute("SELECT COALESCE(MAX(position), -1) + 1 FROM people").fetchone()[0]
    cur = db().execute("INSERT INTO people (name, owner_email, position, color, about) VALUES (?,?,?,?,?)",
                       (name, owner, pos, color, about))
    db().commit()
    return jsonify(id=cur.lastrowid), 201


@app.patch("/api/people/<int:pid>")
@editor_required
def edit_person(pid):
    person = get_person(pid)
    data = json_body()
    if "owner_email" in data:
        owner = text(data, "owner_email").lower() or None
        require_admin_for_owner(owner, person["owner_email"])
    if "name" in data:
        name = text(data, "name")[:60]
        if not name:
            abort(400, "Name is required.")
        db().execute("UPDATE people SET name = ? WHERE id = ?", (name, pid))
    if "color" in data:
        db().execute("UPDATE people SET color = ? WHERE id = ?", (clean_color(data), pid))
    if "about" in data:
        db().execute("UPDATE people SET about = ? WHERE id = ?", (clean_about(data), pid))
    if "owner_email" in data:
        db().execute("UPDATE people SET owner_email = ? WHERE id = ?", (owner, pid))
    if data.get("move") in ("up", "down"):
        ids = [r["id"] for r in db().execute("SELECT id FROM people ORDER BY position, id")]
        i = ids.index(pid)
        j = i - 1 if data["move"] == "up" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            for pos, x in enumerate(ids):
                db().execute("UPDATE people SET position = ? WHERE id = ?", (pos, x))
    db().commit()
    return jsonify(ok=True)


@app.delete("/api/people/<int:pid>")
@editor_required
def delete_person(pid):
    get_person(pid)
    ids = [r["id"] for r in db().execute("SELECT id FROM items WHERE person_id = ?", (pid,))]
    db().execute("DELETE FROM people WHERE id = ?", (pid,))  # items cascade
    db().commit()
    remove_photo_files(*ids)
    return jsonify(ok=True)


@app.get("/api/members")
@editor_required
def list_members():
    rows = db().execute("SELECT * FROM members ORDER BY display_name").fetchall()
    return jsonify(members=[dict(r) for r in rows], admins=sorted(ADMIN_EMAILS))


@app.put("/api/members")
@editor_required
def upsert_member():
    data = json_body()
    email = text(data, "email").lower()
    name = text(data, "display_name")[:60]
    role = data.get("role", "shopper")
    if "@" not in email or not name or role not in ("editor", "shopper"):
        abort(400, "Need an email, a display name and a role (editor or shopper).")
    db().execute("INSERT INTO members (email, display_name, role) VALUES (?,?,?) "
                 "ON CONFLICT(email) DO UPDATE SET display_name = excluded.display_name, "
                 "role = excluded.role", (email, name, role))
    db().commit()
    return jsonify(ok=True)


@app.delete("/api/members/<path:email>")
@editor_required
def delete_member(email):
    db().execute("DELETE FROM members WHERE email = ?", (email.lower(),))
    db().commit()
    return jsonify(ok=True)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8766)), debug=False)
