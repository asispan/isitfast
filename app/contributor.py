"""Paid contributor API for the Android app: people run verified mobile speed tests in cells we still need.

  GET  /api/contributor/config    {identity_required}
  POST /api/contributor/signup    -> 202 {status: pending, device_id, detail}; no session until owner approval
  POST /api/contributor/login     -> {token, device_id}
  GET  /api/contributor/me        {earned_paise, accepted, device_id, city, reviewer, name, phone_masked, upi_masked}
  GET  /api/contributor/spots     ?lat&lon&carrier -> {cells: [{h3, lat, lon, boundary, state: open|done|now}]}
  GET  /api/contributor/venues    ?lat&lon -> {venues: [{id, name, kind, distance_m}]} (named places within 150 m)
  POST /api/contributor/feedback  {kind: bug|feedback, message}
  POST /api/contributor/reserve   {lat, lon, acc_m, carrier: airtel|jio|vi|wifi, network: 5g|wifi,
                                   place_id?|venue_name? (Wi-Fi only: the venue being tested)}
                                  -> {eligible, reservation_id, h3, sid}
  POST /api/contributor/results   survey.ResultIn (carrier_claimed may be 'wifi') + reservation_id
                                  -> {credited_paise, earned_paise, duplicate}

Money rules (integer paise only):
  * RATE_5G_PAISE (200 = Rs 2) per verified autonomous 5G test (signal.rat 'NR') of a (res-11 cell, carrier);
    RATE_WIFI_PAISE (500 = Rs 5) per verified Wi-Fi test (signal.rat 'WIFI') the person ran after connecting by
    hand at a cafe/venue, keyed (res-11 cell, 'wifi'). Each key is credited once ever, across all contributors.
  * At most MAX_CHILDREN_PER_PARENT distinct res-11 cells are paid inside one res-9 parent, across carriers.
  * Earnings have no cap, per person or programme-wide: every eligible verified test pays. The owner can still set
    CEILING_PAISE to a lower number as an explicit budget stop; credits + live holds then never exceed it.
  * A credit needs a live reservation (atomic hold, server-issued sid) and receipts the speed Worker signed for
    that sid, verified by survey.check_receipts; a sid pays once (survey refuses reused receipts).

5G results land in survey_results / coverage_cells via survey.store_result(), so the cellular coverage map sees them.
Wi-Fi results go to contributor_wifi_results only: they never touch the cellular map. No SSID, BSSID, MAC or
password is collected; such keys are stripped from `signal` before anything is stored.
Contributor tokens live in their own table (only SHA-256 stored) and never authenticate a survey robot route,
and survey robot keys never authenticate here.

PII (phone, name, UPI id, home address, optional Aadhaar photo, feedback text) is AES-256-GCM encrypted with a key
derived from CONTRIBUTOR_PII_KEY and bound to the contributor's device_id; the phone is found by an HMAC index.
Address is always collected. The Aadhaar photo is only accepted when CONTRIBUTOR_IDENTITY_REQUIRED=1, which stays
OFF for public use (UIDAI restrictions on collecting/storing Aadhaar; pending legal review).

App-store reviewer account: contributors.reviewer (0 by default, set only with the `reviewer` CLI command) lets one
account run every test from any place and on any network (carrier 'other', network 'auto'). Receipts, sign-in and rate
limits still apply. Its tests live in contributor_review_tests only, so they can't earn, hold a spot or reach a map.

CLI (python -m app.contributor ...): list | approve <device_id> | revoke <device_id> | restore <device_id> | erase <device_id> --yes |
  reviewer <device_id> on|off |
  feedback | payouts-due [--reveal] | record-payout <device_id> <paise> <reference> | payouts [device_id] | reconcile
"""
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import sys
from contextlib import contextmanager
from typing import Literal

import h3
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from . import survey
from .geo import haversine_m

# ---------------------------------------------------------------- rules
RATE_5G_PAISE = 200              # Rs 2 per verified 5G (cell, carrier)
RATE_WIFI_PAISE = 500            # Rs 5 per verified Wi-Fi cell (manually connected at a cafe/venue)
RATES = {"5g": RATE_5G_PAISE, "wifi": RATE_WIFI_PAISE}
MAX_SAFE_PAISE = 2**53 - 1       # largest whole number the console's JavaScript holds exactly
# No earnings cap. Set a lower number only as an explicit budget stop (5G + Wi-Fi, credits + live holds). It stays an
# int because consoles built before the cap was removed check payout amounts against it. Read it via programme_cap().
CEILING_PAISE = MAX_SAFE_PAISE
MAX_CHILDREN_PER_PARENT = 4      # distinct paid res-11 cells per res-9 parent, across carriers
PARENT_RES = 9
CHILD_RES = survey.RES           # 11
HOLD_MS = 15 * 60_000            # a reservation holds its cell/carrier and budget this long
HOLD_START_SLACK_MS = 60_000     # phone clock vs ours when checking the test started inside the hold
MAX_ACC_M = 30                   # a res-11 cell is ~25 m across; a vaguer fix can't name it
SESSION_TTL_MS = 90 * 86400_000
CONSENT_VERSION = "2026-12-v1"

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
LOGIN_PER_MIN, LOGIN_BURST = 5, 5           # per phone
IP_PER_MIN, IP_BURST = 20, 20               # login + signup per connection
SIGNUPS_PER_MIN, SIGNUP_BURST = 10, 20      # per connection
RESERVE_PER_MIN = 30
SPOTS_PER_MIN, SPOTS_BURST = 20, 20         # map refreshes while walking
VENUES_PER_MIN, VENUES_BURST = 20, 20
SPOTS_RADIUS_M = 250             # cells shown around the contributor on the map
SPOTS_MAX = 160                  # response cap (a 250 m disk holds ~110 res-11 cells)
VENUE_RADIUS_M = 150             # a Wi-Fi venue must be this close to the fix
VENUES_MAX = 40
# Homes are private (main.RESIDENTIAL_KINDS): never offered as a Wi-Fi venue.
VENUE_EXCLUDED_KINDS = {"apartments", "apartment", "residential", "house", "detached", "semidetached_house", "terrace",
                        "bungalow", "dormitory", "home", "villa"}
FEEDBACK_PER_MIN, FEEDBACK_BURST = 1, 10

MAX_PHOTO_BYTES = 1024 * 1024
MIN_PHOTO_SIDE, MAX_PHOTO_SIDE, MAX_PHOTO_PIXELS = 200, 6000, 16_000_000

# Launch cities: the municipal areas plus their immediate suburbs. Bounds match app/seed.py.
CITIES = {
    "mumbai": (18.87, 72.77, 19.33, 73.10),
    "delhi": (28.40, 76.83, 28.89, 77.35),
    "hyderabad": (17.20, 78.20, 17.62, 78.72),
    "kolkata": (22.40, 88.20, 22.75, 88.50),
    "chennai": (12.85, 80.10, 13.25, 80.33),
    "bengaluru": (12.80, 77.45, 13.15, 77.80),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS contributors (
  id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL UNIQUE, phone_idx TEXT UNIQUE,
  phone_enc BLOB, name_enc BLOB, upi_enc BLOB, address_enc BLOB, aadhaar_enc BLOB, pw_hash TEXT,
  city TEXT NOT NULL, consent_at INTEGER, consent_version TEXT, status TEXT NOT NULL DEFAULT 'pending',
  earned_paise INTEGER NOT NULL DEFAULT 0, paid_paise INTEGER NOT NULL DEFAULT 0, created_at INTEGER, status_at INTEGER);
CREATE TABLE IF NOT EXISTS contributor_sessions (
  token_sha256 TEXT PRIMARY KEY, contributor_id INTEGER NOT NULL, created_at INTEGER, expires_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS contributor_sessions_c ON contributor_sessions(contributor_id);
CREATE TABLE IF NOT EXISTS contributor_feedback (
  id INTEGER PRIMARY KEY AUTOINCREMENT, contributor_id INTEGER NOT NULL, kind TEXT NOT NULL,
  message_enc BLOB NOT NULL, created_at INTEGER);
CREATE TABLE IF NOT EXISTS contributor_reservations (
  id TEXT PRIMARY KEY, contributor_id INTEGER NOT NULL, h3 TEXT NOT NULL, parent TEXT NOT NULL, carrier TEXT NOT NULL,
  network TEXT NOT NULL, paise INTEGER NOT NULL, sid TEXT NOT NULL UNIQUE, lat REAL, lon REAL, acc_m REAL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', test_uuid TEXT);
CREATE INDEX IF NOT EXISTS contributor_res_cell ON contributor_reservations(h3, carrier, status);
CREATE INDEX IF NOT EXISTS contributor_res_parent ON contributor_reservations(parent, status);
CREATE INDEX IF NOT EXISTS contributor_res_owner ON contributor_reservations(contributor_id, status);
CREATE TABLE IF NOT EXISTS contributor_credits (
  h3 TEXT NOT NULL, carrier TEXT NOT NULL, parent TEXT NOT NULL, contributor_id INTEGER NOT NULL,
  reservation_id TEXT NOT NULL UNIQUE, test_uuid TEXT NOT NULL UNIQUE, paise INTEGER NOT NULL CHECK (paise > 0),
  created_at INTEGER NOT NULL, PRIMARY KEY (h3, carrier));
CREATE INDEX IF NOT EXISTS contributor_credits_parent ON contributor_credits(parent);
CREATE INDEX IF NOT EXISTS contributor_credits_owner ON contributor_credits(contributor_id);
CREATE TABLE IF NOT EXISTS contributor_wifi_results (
  test_uuid TEXT PRIMARY KEY, device_id TEXT NOT NULL, h3 TEXT NOT NULL, lat REAL, lon REAL, acc_m REAL,
  started_at INTEGER, ended_at INTEGER, down_mbps REAL, up_mbps REAL, ping_ms REAL, jitter_ms REAL,
  verified INTEGER NOT NULL DEFAULT 0, sid TEXT NOT NULL UNIQUE, asn INTEGER, signal_json TEXT, created_at INTEGER);
CREATE INDEX IF NOT EXISTS contributor_wifi_device ON contributor_wifi_results(device_id, created_at);
CREATE TABLE IF NOT EXISTS contributor_payouts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, contributor_id INTEGER NOT NULL, paise INTEGER NOT NULL CHECK (paise > 0),
  reference TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS contributor_review_tests (
  id TEXT PRIMARY KEY, contributor_id INTEGER NOT NULL, h3 TEXT NOT NULL, network TEXT NOT NULL,
  sid TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'open', test_uuid TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS contributor_review_tests_c ON contributor_review_tests(contributor_id, status);
CREATE TRIGGER IF NOT EXISTS contributor_review_tests_erase AFTER UPDATE OF status ON contributors
  WHEN NEW.status = 'erased' BEGIN DELETE FROM contributor_review_tests WHERE contributor_id = NEW.id; END;
"""

_ready: set[str] = set()

# Columns added after the first deploy: (table, column, type). Added in place, never dropped.
MIGRATIONS = [
    ("contributor_reservations", "place_id", "TEXT"),       # Wi-Fi venue: a listed place (places.id) ...
    ("contributor_reservations", "venue_name", "TEXT"),     # ... or a short name typed by the contributor
    ("contributor_wifi_results", "place_id", "TEXT"),
    ("contributor_wifi_results", "venue_name", "TEXT"),
    ("contributors", "reviewer", "INTEGER NOT NULL DEFAULT 0"),  # app-store reviewer: set by the owner CLI only
]


def _migrate(c: sqlite3.Connection) -> None:
    for table, col, typ in MIGRATIONS:
        if col not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
            try:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
            except sqlite3.OperationalError:  # another worker added it first
                pass


@contextmanager
def db(immediate: bool = False):
    """survey.db() (same app.db) with the contributor tables created."""
    path = survey.db_path()
    if path not in _ready:
        with survey.db() as c:
            c.executescript(SCHEMA)
            _migrate(c)
        _ready.add(path)
    with survey.db(immediate=immediate) as c:
        yield c


def now_ms() -> int:
    return survey.now_ms()


def programme_cap() -> int | None:
    """The explicit programme-wide budget stop in paise, or None (the default) when earnings are uncapped."""
    return CEILING_PAISE if CEILING_PAISE < MAX_SAFE_PAISE else None


def identity_required() -> bool:
    """Aadhaar photo collection. OFF by default and for public use (UIDAI restrictions, pending legal review)."""
    return os.environ.get("CONTRIBUTOR_IDENTITY_REQUIRED", "") == "1"


def city_at(lat: float, lon: float) -> str | None:
    for name, (s, w, n, e) in CITIES.items():
        if s <= lat <= n and w <= lon <= e:
            return name
    return None


# ---------------------------------------------------------------- crypto
def _master() -> bytes:
    raw = os.environ.get("CONTRIBUTOR_PII_KEY", "").strip()
    try:
        key = base64.b64decode(raw, validate=True) if raw else b""
    except ValueError:
        key = b""
    if len(key) != 32:
        raise HTTPException(503, "Contributor sign-up is not available right now.")
    return key


def _subkey(purpose: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None,
                info=f"isitfast-contributor/{purpose}".encode()).derive(_master())


def encrypt_bytes(data: bytes, field: str, device_id: str) -> bytes:
    """AES-256-GCM; the AAD binds the ciphertext to its field and owner, so rows can't be swapped."""
    nonce = os.urandom(12)
    return b"\x01" + nonce + AESGCM(_subkey("pii-v1")).encrypt(nonce, data, f"{field}|{device_id}".encode())


def decrypt_bytes(blob: bytes, field: str, device_id: str) -> bytes:
    if not blob or blob[:1] != b"\x01":
        raise ValueError("unknown ciphertext version")
    return AESGCM(_subkey("pii-v1")).decrypt(blob[1:13], blob[13:], f"{field}|{device_id}".encode())


def encrypt(text: str, field: str, device_id: str) -> bytes:
    return encrypt_bytes(text.encode(), field, device_id)


def decrypt(blob: bytes, field: str, device_id: str) -> str:
    return decrypt_bytes(blob, field, device_id).decode()


def phone_index(phone: str) -> str:
    return hmac.new(_subkey("phone-index-v1"), phone.encode(), hashlib.sha256).hexdigest()


def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=128 * 1024 * 1024, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64(salt)}${b64(dk)}"


def check_password(pw: str, stored: str | None) -> bool:
    try:
        algo, n, r, p, salt, dk = (stored or "").split("$")
        if algo != "scrypt":
            return False
        got = hashlib.scrypt(pw.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             maxmem=128 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(got, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


_dummy_hash: str | None = None


def _burn_password_time(pw: str) -> None:
    """Unknown phone: spend the same scrypt time, so response time doesn't reveal who is registered."""
    global _dummy_hash
    _dummy_hash = _dummy_hash or hash_password(secrets.token_urlsafe(16))
    check_password(pw, _dummy_hash)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- photo
def clean_photo(data: bytes) -> bytes:
    """A real JPEG of sane size, decoded fully and re-encoded from pixels only: EXIF (GPS, device), XMP, ICC,
    comments and any trailing bytes are dropped. Orientation is applied to the pixels first."""
    from PIL import Image, ImageOps  # only needed when identity collection is switched on

    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "Photo must be at most 1 MB.")
    if not data.startswith(b"\xff\xd8\xff"):
        raise HTTPException(422, "Photo must be a JPEG.")
    bad = HTTPException(422, "Couldn't read this photo - please take it again.")
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG"]) as im:
            w, h = im.size
            if min(w, h) < MIN_PHOTO_SIDE or max(w, h) > MAX_PHOTO_SIDE or w * h > MAX_PHOTO_PIXELS:
                raise HTTPException(422, "Photo dimensions are out of range.")
            im.load()
            im = ImageOps.exif_transpose(im).convert("RGB")
            pixels = Image.frombytes("RGB", im.size, im.tobytes())  # fresh image: no info/exif/icc/comment carried
    except HTTPException:
        raise
    except Exception:  # PIL raises many types for corrupt/truncated/bomb input
        raise bad from None
    out = io.BytesIO()
    pixels.save(out, "JPEG", quality=90)
    return out.getvalue()


# ---------------------------------------------------------------- models
PHOTO_B64_MAX = 4 * ((MAX_PHOTO_BYTES + 2) // 3)
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _clean_text(v: str) -> str:
    v = v.strip()
    if CTRL_RE.search(v):
        raise ValueError("control characters are not allowed")
    return v


class SignupIn(BaseModel):
    phone: str = Field(pattern=r"^[6-9][0-9]{9}$")
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=12, max_length=128)
    city: Literal["mumbai", "delhi", "hyderabad", "kolkata", "chennai", "bengaluru"]
    upi_id: str = Field(max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{1,99}@[A-Za-z][A-Za-z0-9]{1,49}$")
    address: str = Field(min_length=10, max_length=1000)   # always required; stored encrypted
    aadhaar_photo: str | None = Field(default=None, max_length=PHOTO_B64_MAX)
    consent: Literal[True]

    _texts = field_validator("name", "address")(_clean_text)

    @field_validator("name", "address")
    @classmethod
    def _not_blank(cls, v):
        if not v:
            raise ValueError("required")
        return v


class LoginIn(BaseModel):
    phone: str = Field(pattern=r"^[0-9]{10}$")
    password: str = Field(min_length=1, max_length=128)


class FeedbackIn(BaseModel):
    kind: Literal["bug", "feedback"]
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def _msg(cls, v):
        v = v.strip()
        if not v:
            raise ValueError("required")
        return v


PLACE_ID_RE = r"^[A-Za-z0-9_:.-]{1,80}$"


class VenueFields(BaseModel):
    """Which venue a Wi-Fi test is for: a listed place, or a short name when it isn't listed. Both optional."""
    place_id: str | None = Field(default=None, pattern=PLACE_ID_RE)
    venue_name: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("venue_name")
    @classmethod
    def _venue(cls, v):
        if v is None:
            return v
        v = " ".join(_clean_text(v).split())
        if not v:
            raise ValueError("required")
        return v

    @model_validator(mode="after")
    def _one_venue(self):
        if self.place_id is not None and self.venue_name is not None:
            raise ValueError("give place_id or venue_name, not both")
        return self


class ReserveIn(VenueFields):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    acc_m: float = Field(ge=0, le=1e6)
    carrier: Literal["airtel", "jio", "vi", "wifi", "other"]  # 'other' with 'auto': reviewer account only
    network: Literal["5g", "wifi", "auto"]

    @model_validator(mode="after")
    def _pair(self):
        if (self.network == "wifi") != (self.carrier == "wifi"):
            raise ValueError("carrier 'wifi' goes with network 'wifi'; airtel/jio/vi with network '5g'")
        if (self.network == "auto") != (self.carrier == "other"):
            raise ValueError("carrier 'other' goes with network 'auto'")
        if self.network != "wifi" and (self.place_id is not None or self.venue_name is not None):
            raise ValueError("a venue only goes with a Wi-Fi test")
        return self


class ContributorResultIn(survey.ResultIn, VenueFields):
    carrier_claimed: str = Field(pattern="^(airtel|jio|vi|wifi|other)$")
    reservation_id: str = Field(pattern=r"^[0-9A-Za-z]{8,64}$")


# Network names, hardware addresses and credentials are never collected, wherever a client puts them.
SECRET_KEY_RE = re.compile(r"ssid|password|passwd|passphrase|psk|^pwd$|^pass$|^mac$|mac_?addr|wifi_?key", re.I)


def strip_secrets(v):
    if isinstance(v, dict):
        return {k: strip_secrets(x) for k, x in v.items() if not SECRET_KEY_RE.search(str(k))}
    if isinstance(v, list):
        return [strip_secrets(x) for x in v]
    return v


def signal_rat(sig: dict | None) -> str:
    rat = (sig or {}).get("rat")
    return rat.strip().upper() if isinstance(rat, str) else ""


# A Wi-Fi test can't be on a phone-only network. Jio (55836) and Airtel (45609, 24560, 9498) also serve home
# broadband, so they prove nothing either way (see main.MOBILE_ASNS).
MOBILE_ONLY_ASNS = {38266, 55410, 45271, 55644}


# ---------------------------------------------------------------- auth
router = APIRouter(prefix="/api/contributor", tags=["contributor"])
TOKEN_PREFIX = "ifc1_"


def _unauth() -> HTTPException:
    return HTTPException(401, "Please sign in again.", headers={"WWW-Authenticate": "Bearer"})


def require_contributor(authorization: str | None = Header(default=None)) -> dict:
    scheme, _, tok = (authorization or "").partition(" ")
    tok = tok.strip()
    if scheme.lower() != "bearer" or not tok.startswith(TOKEN_PREFIX) or not 20 <= len(tok) <= 200:
        raise _unauth()
    with db() as c:
        row = c.execute(
            "SELECT k.id, k.device_id, k.city, k.status, k.earned_paise, k.reviewer FROM contributor_sessions s "
            "JOIN contributors k ON k.id = s.contributor_id WHERE s.token_sha256=? AND s.expires_at > ?",
            (token_hash(tok), now_ms())).fetchone()
    if not row:
        raise _unauth()
    if row["status"] != "active":
        raise HTTPException(403, "This account is disabled.")
    return dict(row)


def _new_session(c: sqlite3.Connection, contributor_id: int) -> str:
    tok = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = now_ms()
    c.execute("INSERT INTO contributor_sessions VALUES (?,?,?,?)", (token_hash(tok), contributor_id, now, now + SESSION_TTL_MS))
    if secrets.randbelow(50) == 0:
        c.execute("DELETE FROM contributor_sessions WHERE expires_at < ?", (now,))
    return tok


def _conn_key(req: Request) -> str:
    """Per-connection rate-limit key: the site's own visitor-IP rule (an IPv6 /64 is one connection). The headers it
    reads are only trustworthy behind the origin lock, which both main.py and pilot_http.py enforce."""
    from . import main  # late import: building the site isn't needed until a request arrives
    return main.ip_key(req)


def _still_active(c: sqlite3.Connection, u: dict) -> None:
    """Re-check the account inside the write transaction: it may have been erased or disabled since sign-in was
    checked, and nothing personal may be stored after an erasure."""
    row = c.execute("SELECT status FROM contributors WHERE id=?", (u["id"],)).fetchone()
    if not row or row["status"] != "active":
        raise HTTPException(403, "This account is disabled.")


# ---------------------------------------------------------------- account routes
@router.get("/config")
def config():
    return {"identity_required": identity_required()}


@router.post("/signup", status_code=202)
def signup(s: SignupIn, req: Request):
    _master()  # 503 before doing any work when the PII key isn't configured
    need_id = identity_required()
    if need_id and not s.aadhaar_photo:
        raise HTTPException(422, "An Aadhaar photo is required.")
    if not need_id and s.aadhaar_photo is not None:
        raise HTTPException(422, "Identity photos are not accepted.")
    photo = None
    if need_id:
        try:
            raw = base64.b64decode(s.aadhaar_photo or "", validate=True)
        except ValueError:
            raise HTTPException(422, "Photo must be base64-encoded JPEG.") from None
        photo = clean_photo(raw)
    with db(immediate=True) as c:
        conn = _conn_key(req)
        survey.rate_limit(c, f"contrib_ip:{conn}", IP_PER_MIN, IP_BURST)
        survey.rate_limit(c, f"contrib_signup:{conn}", SIGNUPS_PER_MIN, SIGNUP_BURST)
    pw = hash_password(s.password)  # slow: outside the write lock
    idx = phone_index(s.phone)
    with db(immediate=True) as c:
        if c.execute("SELECT 1 FROM contributors WHERE phone_idx=?", (idx,)).fetchone():
            raise HTTPException(409, "This phone number is already registered - please sign in.")
        while True:
            device_id = "c-" + secrets.token_hex(8)
            if not (c.execute("SELECT 1 FROM contributors WHERE device_id=?", (device_id,)).fetchone()
                    or c.execute("SELECT 1 FROM survey_devices WHERE device_id=?", (device_id,)).fetchone()):
                break
        now = now_ms()
        c.execute(
            "INSERT INTO contributors (device_id, phone_idx, phone_enc, name_enc, upi_enc, address_enc, aadhaar_enc, "
            "pw_hash, city, consent_at, consent_version, status, created_at, status_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)",
            (device_id, idx, encrypt(s.phone, "phone", device_id), encrypt(s.name, "name", device_id),
             encrypt(s.upi_id, "upi", device_id), encrypt(s.address, "address", device_id),
             encrypt_bytes(photo, "aadhaar_photo", device_id) if photo else None,
             pw, s.city, now, CONSENT_VERSION, now, now))
    return {"status": "pending", "device_id": device_id,
            "detail": "Application received. Sign in after the owner approves your profile."}


@router.post("/login")
def login(body: LoginIn, req: Request):
    idx = phone_index(body.phone)
    with db(immediate=True) as c:
        survey.rate_limit(c, f"contrib_ip:{_conn_key(req)}", IP_PER_MIN, IP_BURST)
        survey.rate_limit(c, f"contrib_login:{idx}", LOGIN_PER_MIN, LOGIN_BURST)
    with db() as c:
        row = c.execute("SELECT id, device_id, pw_hash, status FROM contributors WHERE phone_idx=?", (idx,)).fetchone()
    if not row:
        _burn_password_time(body.password)
        raise HTTPException(401, "Wrong phone number or password.")
    if not check_password(body.password, row["pw_hash"]):
        raise HTTPException(401, "Wrong phone number or password.")
    with db(immediate=True) as c:
        current = _by_device(c, row["device_id"])
        if current and current["status"] == "pending":
            raise HTTPException(403, f"Waiting for owner approval. Application ID: {row['device_id']}")
        if not current or current["status"] != "active":
            raise HTTPException(403, "This account is disabled.")
        token = _new_session(c, row["id"])
    return {"token": token, "device_id": row["device_id"]}


def _mask_phone(phone: str) -> str:
    return "•" * max(0, len(phone) - 4) + phone[-4:]


def _profile(c: sqlite3.Connection, cid: int, device_id: str) -> dict:
    """The contributor's own details for the app's profile page: name, and phone/UPI masked. Never full values."""
    row = c.execute("SELECT phone_enc, name_enc, upi_enc FROM contributors WHERE id=?", (cid,)).fetchone()
    out = {"name": None, "phone_masked": None, "upi_masked": None}
    for key, col, field, fmt in (("name", "name_enc", "name", str), ("phone_masked", "phone_enc", "phone", _mask_phone),
                                 ("upi_masked", "upi_enc", "upi", _mask_upi)):
        try:
            if row and row[col]:
                out[key] = fmt(decrypt(row[col], field, device_id))
        except Exception:  # key not configured or row unreadable: the page shows a dash
            out[key] = None
    return out


@router.get("/me")
def me(u: dict = Depends(require_contributor)):
    with db() as c:
        n = c.execute("SELECT (SELECT COUNT(*) FROM survey_results WHERE device_id=? AND verified=1) + "
                      "(SELECT COUNT(*) FROM contributor_wifi_results WHERE device_id=? AND verified=1) + "
                      "(SELECT COUNT(*) FROM contributor_review_tests WHERE contributor_id=? AND status='used')",
                      (u["device_id"], u["device_id"], u["id"])).fetchone()[0]
        prof = _profile(c, u["id"], u["device_id"])
    return {"earned_paise": u["earned_paise"], "accepted": n, "device_id": u["device_id"], "city": u["city"],
            "reviewer": bool(u["reviewer"]), **prof}


@router.post("/feedback")
def feedback(f: FeedbackIn, u: dict = Depends(require_contributor)):
    blob = encrypt(f.message, "feedback", u["device_id"])
    with db(immediate=True) as c:
        _still_active(c, u)
        survey.rate_limit(c, f"contrib_fb:{u['id']}", FEEDBACK_PER_MIN, FEEDBACK_BURST)
        c.execute("INSERT INTO contributor_feedback (contributor_id, kind, message_enc, created_at) VALUES (?,?,?,?)",
                  (u["id"], f.kind, blob, now_ms()))
    return {"ok": True}


# ---------------------------------------------------------------- reservations
def _budget_used(c: sqlite3.Connection, now: int, exclude_owner: int | None = None, exclude_res: str | None = None) -> int:
    credited = c.execute("SELECT COALESCE(SUM(paise), 0) FROM contributor_credits").fetchone()[0]
    holds = c.execute("SELECT COALESCE(SUM(paise), 0) FROM contributor_reservations WHERE status='open' AND expires_at > ? "
                      "AND contributor_id IS NOT ? AND id IS NOT ?", (now, exclude_owner, exclude_res)).fetchone()[0]
    return credited + holds


def _over_budget(used: int, paise: int) -> bool:
    cap = programme_cap()
    return cap is not None and used + paise > cap


def _parent_children(c: sqlite3.Connection, parent: str, now: int, exclude_owner: int | None = None,
                     exclude_res: str | None = None, with_holds: bool = True) -> set[str]:
    kids = {r[0] for r in c.execute("SELECT h3 FROM contributor_credits WHERE parent=?", (parent,))}
    if with_holds:
        kids |= {r[0] for r in c.execute(
            "SELECT h3 FROM contributor_reservations WHERE parent=? AND status='open' AND expires_at > ? "
            "AND contributor_id IS NOT ? AND id IS NOT ?", (parent, now, exclude_owner, exclude_res))}
    return kids


def _no(reason: str) -> dict:
    return {"eligible": False, "reason": reason}


# ---------------------------------------------------------------- app-store reviewer account
REVIEW_ONLY = "This network isn't supported. Airtel, Jio or Vi only."
# Listed for the reviewer where there are no venues of ours nearby, so picking a listed venue works anywhere.
REVIEW_VENUE = {"id": "review-sample", "name": "Sample venue (app review)", "kind": "cafe", "distance_m": 0}


def _review_reserve(r: ReserveIn, u: dict) -> dict:
    """A hold for the reviewer's own test. It is not a contributor_reservations row, so no spot or budget is taken."""
    cell = survey.cell_of(r.lat, r.lon)
    with db(immediate=True) as c:
        survey.rate_limit(c, f"contrib_reserve:{u['id']}", RESERVE_PER_MIN, RESERVE_PER_MIN)
    if r.place_id is not None and r.place_id != REVIEW_VENUE["id"]:
        with db() as c:  # outside the write lock: this may call the public site
            _check_venue(c, r.place_id, r.lat, r.lon)
    with db(immediate=True) as c:
        _still_active(c, u)
        now = now_ms()
        mine = c.execute("SELECT id, sid FROM contributor_review_tests WHERE contributor_id=? AND h3=? AND network=? "
                         "AND status='open' AND expires_at > ?", (u["id"], cell, r.network, now)).fetchone()
        if mine:
            return {"eligible": True, "reservation_id": mine["id"], "h3": cell, "sid": mine["sid"]}
        c.execute("UPDATE contributor_review_tests SET status='replaced' WHERE contributor_id=? AND status='open'", (u["id"],))
        rid, sid = secrets.token_hex(16), secrets.token_hex(8)
        c.execute("INSERT INTO contributor_review_tests (id, contributor_id, h3, network, sid, created_at, expires_at) "
                  "VALUES (?,?,?,?,?,?,?)", (rid, u["id"], cell, r.network, sid, now, now + HOLD_MS))
    return {"eligible": True, "reservation_id": rid, "h3": cell, "sid": sid}


def _review_states(c: sqlite3.Connection, cells: list[str], cid: int, now: int) -> dict[str, str]:
    """The reviewer's map shows only their own tests, never the programme's."""
    out = dict.fromkeys(cells, "open")
    for r in c.execute("SELECT h3, status, expires_at FROM contributor_review_tests WHERE contributor_id=? "
                       "AND network != 'wifi' ORDER BY created_at", (cid,)):
        if r["h3"] in out:
            if r["status"] == "used":
                out[r["h3"]] = "done"
            elif r["status"] == "open" and r["expires_at"] > now:
                out[r["h3"]] = "now"
    return out


def _review_result(t: "ContributorResultIn", u: dict) -> dict:
    """Same proof as a paid test (own hold, server sid, signed receipts), then only 'used' is recorded: no speed,
    position, network, credit or coverage."""
    uuid = t.test_uuid.lower()
    reply = {"credited_paise": 0, "earned_paise": u["earned_paise"], "duplicate": False}
    with db() as c:
        res = c.execute("SELECT * FROM contributor_review_tests WHERE id=? AND contributor_id=?",
                        (t.reservation_id, u["id"])).fetchone()
    if not res:
        raise HTTPException(404, "Unknown reservation.")
    if res["test_uuid"] == uuid:
        return {**reply, "duplicate": True}
    used = HTTPException(409, "This reservation was already used.")
    if res["test_uuid"]:
        raise used
    if t.h3 != res["h3"] or \
            haversine_m(t.lat, t.lon, *h3.cell_to_latlng(res["h3"])) > survey.MAX_RADIUS_M + min(t.acc_m or 0, 150):
        raise HTTPException(422, "Result is for a different cell than the reservation.")
    if (t.carrier_claimed == "wifi") != (res["network"] == "wifi"):
        raise HTTPException(422, "The test didn't run on the reserved network.")
    if not (res["created_at"] - HOLD_START_SLACK_MS <= t.started_at <= res["expires_at"]):
        raise HTTPException(422, "The test didn't start during the reservation.")
    if not survey.receipt_key():
        raise HTTPException(503, "Verification is unavailable right now - keep the result and retry later.")
    if t.sid != res["sid"]:
        raise HTTPException(403, "Receipts are not for this reservation.")
    slack = survey.RECEIPT_CLOCK_SLACK_MS
    if not t.receipts or not survey.check_receipts(t.receipts, res["sid"], t.started_at - slack, t.ended_at + slack,
                                                   t.down_mbps, t.up_mbps):
        raise HTTPException(422, "Receipts for both download and upload are required.")
    try:
        with db(immediate=True) as c:
            _still_active(c, u)
            if c.execute("UPDATE contributor_review_tests SET status='used', test_uuid=? WHERE id=? AND test_uuid IS NULL",
                         (uuid, res["id"])).rowcount != 1:
                raise used
    except sqlite3.IntegrityError:  # this test id was already sent for another hold
        raise used from None
    return reply


# ---------------------------------------------------------------- map spots and Wi-Fi venues
def _near_cells(lat: float, lon: float, radius_m: float) -> list[tuple[float, str, float, float]]:
    """(distance, cell, lat, lon) of every res-11 cell whose centre is within radius_m, nearest first."""
    k = math.ceil(radius_m / (1.5 * h3.average_hexagon_edge_length(CHILD_RES, "m"))) + 1
    out = []
    for cell in h3.grid_disk(survey.cell_of(lat, lon), k):
        clat, clon = h3.cell_to_latlng(cell)
        d = haversine_m(lat, lon, clat, clon)
        if d <= radius_m:
            out.append((d, cell, clat, clon))
    out.sort()
    return out


def spot_states(c: sqlite3.Connection, cells: list[str], carrier: str, cid: int, now: int) -> dict[str, str]:
    """Map state of each cell for one carrier, as /reserve would decide it: 'now' = this contributor's live hold,
    'done' = nothing to earn there (credited or already on the coverage map for this carrier, held by someone
    else, its area has no paid slot left, or an explicit programme budget is used up), 'open' = a test there can pay.
    The per-area limit is never named: a full area simply reads 'done', like a tested cell."""
    if not cells:
        return {}
    marks = ",".join("?" * len(cells))
    credited = {r[0] for r in c.execute(f"SELECT h3 FROM contributor_credits WHERE carrier=? AND h3 IN ({marks})",
                                        [carrier, *cells])}
    mapped = {r[0] for r in c.execute(f"SELECT h3 FROM coverage_cells WHERE carrier=? AND status='tested' AND h3 IN ({marks})",
                                      [carrier, *cells])}
    holds = c.execute(f"SELECT h3, contributor_id FROM contributor_reservations WHERE carrier=? AND status='open' "
                      f"AND expires_at > ? AND h3 IN ({marks})", [carrier, now, *cells]).fetchall()
    mine = {r[0] for r in holds if r[1] == cid}
    theirs = {r[0] for r in holds if r[1] != cid}
    no_budget = _over_budget(_budget_used(c, now, exclude_owner=cid), RATE_5G_PAISE)
    kids_of: dict[str, set[str]] = {}
    out = {}
    for cell in cells:
        if cell in mine:
            out[cell] = "now"
            continue
        parent = h3.cell_to_parent(cell, PARENT_RES)
        if parent not in kids_of:
            kids_of[parent] = _parent_children(c, parent, now, exclude_owner=cid)
        kids = kids_of[parent]
        full = cell not in kids and len(kids) >= MAX_CHILDREN_PER_PARENT
        out[cell] = "done" if (cell in credited or cell in mapped or cell in theirs or full or no_budget) else "open"
    return out


@router.get("/spots")
def spots(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
          carrier: Literal["airtel", "jio", "vi", "other"] = Query(), u: dict = Depends(require_contributor)):
    """Res-11 cells around the contributor for the map, with their state for this carrier (see spot_states)."""
    if not u["reviewer"]:
        if carrier == "other":
            raise HTTPException(422, REVIEW_ONLY)
        located = city_at(lat, lon)
        if not located or located != u["city"]:
            return {"cells": []}
    near = _near_cells(lat, lon, SPOTS_RADIUS_M)[:SPOTS_MAX]
    with db(immediate=True) as c:
        survey.rate_limit(c, f"contrib_spots:{u['id']}", SPOTS_PER_MIN, SPOTS_BURST)
        ids, now = [n[1] for n in near], now_ms()
        states = _review_states(c, ids, u["id"], now) if u["reviewer"] else spot_states(c, ids, carrier, u["id"], now)
    return {"cells": [{"h3": cell, "lat": round(clat, 6), "lon": round(clon, 6),
                       "boundary": [[round(a, 6), round(b, 6)] for a, b in h3.cell_to_boundary(cell)],
                       "state": states[cell]} for _, cell, clat, clon in near]}


SITE_URL = os.environ.get("CONTRIBUTOR_SITE_URL", "https://isitfast.space")
_site_cache: dict[tuple, tuple[float, list]] = {}  # rounded bbox -> (fetched_at, rows)


def _site_places(s: float, w: float, n: float, e: float) -> list[dict]:
    """Named places from the public site's /api/places (the pilot container doesn't hold the places table).
    Read-only, tiny bbox, cached 5 minutes; any failure just means an empty list ("Venue not listed" still works)."""
    import time
    import httpx
    key = tuple(round(v, 4) for v in (s, w, n, e))
    hit = _site_cache.get(key)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    try:
        r = httpx.get(f"{SITE_URL}/api/places", params={"bbox": f"{s:.5f},{w:.5f},{n:.5f},{e:.5f}"}, timeout=4)
        r.raise_for_status()
        rows = []
        for f in r.json().get("features", [])[:3000]:
            p = f.get("properties") or {}
            coords = (f.get("geometry") or {}).get("coordinates") or [None, None]
            flon, flat = coords[0], coords[1]
            if isinstance(p.get("id"), str) and isinstance(p.get("name"), str) and p["name"].strip() \
                    and isinstance(flat, (int, float)) and isinstance(flon, (int, float)):
                kind = p.get("kind") if isinstance(p.get("kind"), str) else None
                rows.append({"id": p["id"][:64], "name": p["name"], "kind": kind, "lat": float(flat), "lon": float(flon)})
    except (httpx.HTTPError, ValueError, TypeError, AttributeError, IndexError):
        return []
    if len(_site_cache) > 512:
        _site_cache.clear()
    _site_cache[key] = (time.monotonic(), rows)
    return rows


def _venue_rows(c: sqlite3.Connection, lat: float, lon: float, radius_m: float) -> list[tuple[float, sqlite3.Row | dict]]:
    dlat = radius_m / 111_000
    dlon = radius_m / (111_000 * max(0.2, math.cos(math.radians(lat))))
    try:
        rows = c.execute("SELECT id, name, kind, lat, lon FROM places WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ? "
                         "AND name IS NOT NULL AND gone_at IS NULL",
                         (lat - dlat, lat + dlat, lon - dlon, lon + dlon)).fetchall()
    except sqlite3.OperationalError:  # the pilot's own database has no places: ask the public site
        rows = _site_places(lat - dlat, lon - dlon, lat + dlat, lon + dlon)
    out = []
    for r in rows:
        if (r["kind"] or "") in VENUE_EXCLUDED_KINDS or not (r["name"] or "").strip():
            continue
        d = haversine_m(lat, lon, r["lat"], r["lon"])
        if d <= radius_m:
            out.append((d, r))
    out.sort(key=lambda x: (x[0], x[1]["name"]))
    return out


def _check_venue(c: sqlite3.Connection, place_id: str, lat: float, lon: float) -> None:
    """A listed venue must exist (not a home) and be within VENUE_RADIUS_M of the test's fix."""
    if not any(r["id"] == place_id for _, r in _venue_rows(c, lat, lon, VENUE_RADIUS_M)):
        raise HTTPException(422, "That venue isn't within 150 m of you. Pick it again from the list.")


@router.get("/venues")
def venues(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180), u: dict = Depends(require_contributor)):
    """Named public places (cafes, coworking, restaurants, offices) within VENUE_RADIUS_M, nearest first."""
    if not u["reviewer"] and not city_at(lat, lon):
        return {"venues": []}
    with db(immediate=True) as c:
        survey.rate_limit(c, f"contrib_venues:{u['id']}", VENUES_PER_MIN, VENUES_BURST)
    with db() as c:  # outside the write lock: this may call the public site
        rows = _venue_rows(c, lat, lon, VENUE_RADIUS_M)[:VENUES_MAX]
    if u["reviewer"] and not rows:
        return {"venues": [REVIEW_VENUE]}
    return {"venues": [{"id": r["id"], "name": r["name"][:80], "kind": r["kind"] or "place", "distance_m": round(d)}
                       for d, r in rows]}


@router.post("/reserve")
def reserve(r: ReserveIn, u: dict = Depends(require_contributor)):
    if u["reviewer"]:
        return _review_reserve(r, u)
    if r.network == "auto":
        raise HTTPException(422, REVIEW_ONLY)
    located = city_at(r.lat, r.lon)
    if not located:
        return _no("outside_area")
    if located != u["city"]:
        return _no("wrong_city")
    if r.acc_m > MAX_ACC_M:
        return _no("poor_fix")
    child = survey.cell_of(r.lat, r.lon)
    parent = h3.cell_to_parent(child, PARENT_RES)
    with db(immediate=True) as c:
        survey.rate_limit(c, f"contrib_reserve:{u['id']}", RESERVE_PER_MIN, RESERVE_PER_MIN)
    if r.place_id is not None:
        with db() as c:  # outside the write lock: this may call the public site
            _check_venue(c, r.place_id, r.lat, r.lon)
    with db(immediate=True) as c:
        _still_active(c, u)
        now = now_ms()
        mine = c.execute("SELECT id, h3, sid FROM contributor_reservations WHERE contributor_id=? AND h3=? AND carrier=? "
                         "AND status='open' AND expires_at > ?", (u["id"], child, r.carrier, now)).fetchone()
        if mine:  # a retry gets the same hold (and the venue named this time)
            if r.network == "wifi" and (r.place_id or r.venue_name):
                c.execute("UPDATE contributor_reservations SET place_id=?, venue_name=? WHERE id=?",
                          (r.place_id, r.venue_name, mine["id"]))
            return {"eligible": True, "reservation_id": mine["id"], "h3": mine["h3"], "sid": mine["sid"]}
        if c.execute("SELECT 1 FROM contributor_credits WHERE h3=? AND carrier=?", (child, r.carrier)).fetchone() or \
                (r.network == "5g" and c.execute("SELECT 1 FROM coverage_cells WHERE h3=? AND carrier=? AND status='tested'",
                                                 (child, r.carrier)).fetchone()):
            return _no("already_tested")
        if c.execute("SELECT 1 FROM contributor_reservations WHERE h3=? AND carrier=? AND status='open' AND expires_at > ?",
                     (child, r.carrier, now)).fetchone():
            return _no("reserved")
        kids = _parent_children(c, parent, now, exclude_owner=u["id"])
        if child not in kids and len(kids) >= MAX_CHILDREN_PER_PARENT:
            return _no("area_full")
        paise = RATES[r.network]
        if _over_budget(_budget_used(c, now, exclude_owner=u["id"]), paise):
            return _no("budget_exhausted")
        # one live hold per contributor: a new one replaces the old (a late result on it can still be credited)
        c.execute("UPDATE contributor_reservations SET status='replaced' WHERE contributor_id=? AND status='open'", (u["id"],))
        rid, sid = secrets.token_hex(16), secrets.token_hex(8)
        c.execute("INSERT INTO contributor_reservations (id, contributor_id, h3, parent, carrier, network, paise, sid, lat, "
                  "lon, acc_m, created_at, expires_at, status, place_id, venue_name) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,?)",
                  (rid, u["id"], child, parent, r.carrier, r.network, paise, sid, round(r.lat, 6), round(r.lon, 6), r.acc_m,
                   now, now + HOLD_MS, r.place_id, r.venue_name))
    return {"eligible": True, "reservation_id": rid, "h3": child, "sid": sid}


# ---------------------------------------------------------------- results
def _stored(c: sqlite3.Connection, test_uuid: str):
    """The stored row for a test: survey_results (5G) or contributor_wifi_results (Wi-Fi), tagged with its network."""
    r = c.execute("SELECT device_id, h3, carrier, verified, sid FROM survey_results WHERE test_uuid=?", (test_uuid,)).fetchone()
    if r:
        return dict(r, network="5g")
    r = c.execute("SELECT device_id, h3, 'wifi' AS carrier, verified, sid FROM contributor_wifi_results WHERE test_uuid=?",
                  (test_uuid,)).fetchone()
    return dict(r, network="wifi") if r else None


def _credit(test_uuid: str, res_id: str, u: dict) -> int:
    """Credit one stored, verified result for its reservation, at most once. Idempotent; returns the paise
    credited for this test (0 when it isn't payable). Runs in one IMMEDIATE transaction."""
    with db(immediate=True) as c:
        prev = c.execute("SELECT paise FROM contributor_credits WHERE test_uuid=?", (test_uuid,)).fetchone()
        if prev:
            return prev["paise"]
        res = c.execute("SELECT * FROM contributor_reservations WHERE id=?", (res_id,)).fetchone()
        row = _stored(c, test_uuid)
        if not res or not row or res["contributor_id"] != u["id"] or row["device_id"] != u["device_id"] \
                or row["network"] != res["network"] or not row["verified"] or row["sid"] != res["sid"] \
                or row["h3"] != res["h3"] or row["carrier"] != res["carrier"] or res["status"] == "cancelled" \
                or (res["test_uuid"] and res["test_uuid"] != test_uuid):
            return 0
        c.execute("UPDATE contributor_reservations SET status='used', test_uuid=? WHERE id=?", (test_uuid, res_id))
        now, paise = now_ms(), RATES[res["network"]]
        if c.execute("SELECT 1 FROM contributor_credits WHERE h3=? AND carrier=?", (res["h3"], res["carrier"])).fetchone():
            return 0
        live = res["status"] == "open" and res["expires_at"] > now
        if live:  # the hold already counted this cell and this budget
            kids = _parent_children(c, res["parent"], now, with_holds=False)
        else:  # late: only if nobody else holds it and there is still room
            if c.execute("SELECT 1 FROM contributor_reservations WHERE h3=? AND carrier=? AND status='open' "
                         "AND expires_at > ? AND id != ?", (res["h3"], res["carrier"], now, res_id)).fetchone():
                return 0
            kids = _parent_children(c, res["parent"], now, exclude_res=res_id)
        budget = _budget_used(c, now, exclude_res=res_id)
        if (res["h3"] not in kids and len(kids) >= MAX_CHILDREN_PER_PARENT) or _over_budget(budget, paise):
            return 0
        c.execute("INSERT INTO contributor_credits (h3, carrier, parent, contributor_id, reservation_id, test_uuid, paise, "
                  "created_at) VALUES (?,?,?,?,?,?,?,?)",
                  (res["h3"], res["carrier"], res["parent"], u["id"], res_id, test_uuid, paise, now))
        c.execute("UPDATE contributors SET earned_paise = earned_paise + ? WHERE id=?", (paise, u["id"]))
        return paise


def _earned(cid: int) -> int:
    with db() as c:
        return c.execute("SELECT earned_paise FROM contributors WHERE id=?", (cid,)).fetchone()[0]


def _store_wifi(t: ContributorResultIn, u: dict, place_id: str | None = None, venue_name: str | None = None) -> bool:
    """Wi-Fi results live apart from the cellular survey tables (and the cellular coverage map). True if a parallel
    upload of this same test stored it first."""
    if not h3.is_valid_cell(t.h3) or h3.get_resolution(t.h3) != CHILD_RES:
        raise HTTPException(422, f"h3 must be a resolution-{CHILD_RES} cell")
    clat, clon = h3.cell_to_latlng(t.h3)
    if haversine_m(t.lat, t.lon, clat, clon) > survey.MAX_RADIUS_M + min(t.acc_m or 0, 150):
        raise HTTPException(422, "h3 cell is not at the reported lat/lon")
    if t.ended_at > now_ms() + survey.RECEIPT_CLOCK_SLACK_MS:
        raise HTTPException(422, "ended_at is in the future")
    now = now_ms()
    with db(immediate=True) as c:
        _still_active(c, u)
        raced = _stored(c, t.test_uuid.lower())
        if raced:
            if raced["device_id"] != u["device_id"]:
                raise HTTPException(409, "This test id belongs to another device.")
            return True
        if c.execute("SELECT 1 FROM contributor_wifi_results WHERE sid=?", (t.sid,)).fetchone() or \
                c.execute("SELECT 1 FROM survey_results WHERE sid=? AND verified=1", (t.sid,)).fetchone():
            raise HTTPException(403, "These receipts were already used for another result.")
        n = c.execute("SELECT COUNT(*) FROM contributor_wifi_results WHERE device_id=? AND created_at > ?",
                      (u["device_id"], now - 3_600_000)).fetchone()[0]
        if n >= survey.RESULTS_PER_HOUR:
            raise HTTPException(429, "Too many results from this device this hour.")
        c.execute("INSERT INTO contributor_wifi_results (test_uuid, device_id, h3, lat, lon, acc_m, started_at, ended_at, "
                  "down_mbps, up_mbps, ping_ms, jitter_ms, verified, sid, asn, signal_json, created_at, place_id, venue_name) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)",
                  (t.test_uuid.lower(), u["device_id"], t.h3, t.lat, t.lon, t.acc_m, t.started_at, t.ended_at,
                   round(t.down_mbps, 2), None if t.up_mbps is None else round(t.up_mbps, 2), t.ping_ms, t.jitter_ms,
                   t.sid, t.asn_seen_by_client,
                   json.dumps(t.signal, separators=(",", ":")) if t.signal is not None else None, now, place_id, venue_name))
    return False


def _seen_asn(req: Request) -> int | None:
    """The network this upload really came from: our own BGP lookup of the client IP (Cloudflare's
    CF-Connecting-IP, trusted because of the origin lock). The phone's own claim is never used - the app can't
    know its ASN - and neither is an x-visitor-asn header, which the proxy may not strip.

    This is the only evidence of the test's network, so a result must be uploaded over the network it measured. The
    app does that: it sends right after the test, drops the result if the network changed, and keeps no queue."""
    from . import main  # late import: main imports this module
    return main.ip_asn(main.client_ip(req)) or int(os.environ.get("DEV_ASN", "0")) or None


@router.post("/results")
def results(t: ContributorResultIn, req: Request, u: dict = Depends(require_contributor)):
    if t.device_id != u["device_id"]:
        raise HTTPException(403, "device_id does not match this account")
    if u["reviewer"]:
        return _review_result(t, u)
    if t.carrier_claimed == "other":
        raise HTTPException(422, REVIEW_ONLY)
    uuid = t.test_uuid.lower()
    t.signal = strip_secrets(t.signal) if t.signal is not None else None
    with db() as c:
        res = c.execute("SELECT * FROM contributor_reservations WHERE id=?", (t.reservation_id,)).fetchone()
        stored = _stored(c, uuid)
    if not res or res["contributor_id"] != u["id"]:
        raise HTTPException(404, "Unknown reservation.")
    if stored:  # a retry: (re)credit idempotently, never store twice
        if stored["device_id"] != u["device_id"]:
            raise HTTPException(409, "This test id belongs to another device.")
        return {"credited_paise": _credit(uuid, res["id"], u), "earned_paise": _earned(u["id"]), "duplicate": True}
    if res["status"] == "cancelled":
        raise HTTPException(403, "This reservation was cancelled.")
    if res["test_uuid"] and res["test_uuid"] != uuid:
        raise HTTPException(409, "This reservation was already used.")
    if t.h3 != res["h3"]:
        raise HTTPException(422, "Result is for a different cell than the reservation.")
    wifi = res["network"] == "wifi"
    t.asn_seen_by_client = _seen_asn(req)
    if not t.asn_seen_by_client:
        raise HTTPException(503, "Couldn't confirm which network sent this result. Retrying shortly.")
    if wifi:
        if t.carrier_claimed != "wifi" or signal_rat(t.signal) != "WIFI":
            raise HTTPException(422, "A Wi-Fi reservation needs a Wi-Fi test (carrier 'wifi', signal.rat 'WIFI').")
        if not t.asn_seen_by_client or t.asn_seen_by_client in MOBILE_ONLY_ASNS:
            raise HTTPException(422, "This test didn't run on Wi-Fi.")
    else:
        if t.carrier_claimed == "wifi" or signal_rat(t.signal) != "NR":
            raise HTTPException(422, "Only 5G tests (signal.rat 'NR') earn on mobile data.")
        if survey.ASN_CARRIER.get(t.asn_seen_by_client or 0) != res["carrier"]:
            raise HTTPException(422, "The test didn't run on the reserved carrier.")
    located = city_at(t.lat, t.lon)
    if not located:
        raise HTTPException(422, "Result is outside the programme area.")
    if located != u["city"]:
        raise HTTPException(422, "This location is outside your selected city.")
    if not (res["created_at"] - HOLD_START_SLACK_MS <= t.started_at <= res["expires_at"]):
        raise HTTPException(422, "The test didn't start during the reservation.")
    if not survey.receipt_key():
        raise HTTPException(503, "Verification is unavailable right now - keep the result and retry later.")
    if t.sid != res["sid"]:
        raise HTTPException(403, "Receipts are not for this reservation.")
    if not t.receipts:
        raise HTTPException(422, "Signed receipts are required.")
    slack = survey.RECEIPT_CLOCK_SLACK_MS
    if not survey.check_receipts(t.receipts, res["sid"], t.started_at - slack, t.ended_at + slack, t.down_mbps, t.up_mbps):
        raise HTTPException(422, "Receipts for both download and upload are required.")
    if wifi:
        place_id, venue_name = res["place_id"], res["venue_name"]
        if t.place_id is not None or t.venue_name is not None:
            if place_id or venue_name:
                if (t.place_id, t.venue_name) != (place_id, venue_name):
                    raise HTTPException(422, "Venue differs from the reservation.")
            else:
                if t.place_id is not None:
                    with db() as c:
                        _check_venue(c, t.place_id, t.lat, t.lon)
                place_id, venue_name = t.place_id, t.venue_name
        dup = _store_wifi(t, u, place_id, venue_name)
    else:
        out = survey.store_result(t, {"device_id": u["device_id"], "name": u["device_id"]},  # stores + marks coverage
                                  guard=lambda c: _still_active(c, u))
        if not out.get("verified"):
            raise HTTPException(403, "Couldn't verify this test's receipts.")
        dup = bool(out["duplicate"])
    return {"credited_paise": _credit(uuid, res["id"], u), "earned_paise": _earned(u["id"]), "duplicate": dup}


# ---------------------------------------------------------------- admin (CLI)
def _by_device(c: sqlite3.Connection, device_id: str):
    return c.execute("SELECT * FROM contributors WHERE device_id=?", (device_id,)).fetchone()


def approve(device_id: str) -> bool:
    """Owner CLI only. Never issue credentials or reopen revoked accounts here."""
    with db(immediate=True) as c:
        return c.execute("UPDATE contributors SET status='active', status_at=? WHERE device_id=? AND status='pending'",
                         (now_ms(), device_id)).rowcount == 1


def revoke(device_id: str) -> bool:
    with db(immediate=True) as c:
        k = _by_device(c, device_id)
        if not k or k["status"] == "erased":
            return False
        c.execute("UPDATE contributors SET status='revoked', status_at=? WHERE id=?", (now_ms(), k["id"]))
        c.execute("DELETE FROM contributor_sessions WHERE contributor_id=?", (k["id"],))
        c.execute("UPDATE contributor_reservations SET status='cancelled' WHERE contributor_id=? AND status='open'", (k["id"],))
        return True


def restore(device_id: str) -> bool:
    with db(immediate=True) as c:
        return c.execute("UPDATE contributors SET status='active', status_at=? WHERE device_id=? AND status='revoked'",
                         (now_ms(), device_id)).rowcount == 1


def set_reviewer(device_id: str, on: bool) -> bool:
    """Owner CLI only: mark the app-store reviewer's account. Refused for anyone who has ever earned, so a real
    contributor can't lose pay to it. Open spots the account held are released."""
    with db(immediate=True) as c:
        k = _by_device(c, device_id)
        if not k or (on and (k["status"] != "active" or k["earned_paise"])):
            return False
        c.execute("UPDATE contributors SET reviewer=? WHERE id=?", (int(on), k["id"]))
        c.execute("UPDATE contributor_reservations SET status='cancelled' WHERE contributor_id=? AND status='open'", (k["id"],))
        return True


def erase(device_id: str) -> int | None:
    """Right to erasure: identity, credentials, sessions, feedback, raw test rows (locations, signal, samples) and
    reservation fixes are deleted. Earned/paid totals and the per-cell credit rows (cell id, carrier, paise) stay,
    so the books balance and the cell is never paid twice. Returns the unpaid balance, None if unknown."""
    with db(immediate=True) as c:
        k = _by_device(c, device_id)
        if not k:
            return None
        cid = k["id"]
        c.execute("UPDATE contributors SET phone_idx=NULL, phone_enc=NULL, name_enc=NULL, upi_enc=NULL, address_enc=NULL, "
                  "aadhaar_enc=NULL, pw_hash=NULL, status='erased', status_at=? WHERE id=?", (now_ms(), cid))
        c.execute("DELETE FROM contributor_sessions WHERE contributor_id=?", (cid,))
        c.execute("DELETE FROM contributor_feedback WHERE contributor_id=?", (cid,))
        c.execute("UPDATE contributor_reservations SET lat=NULL, lon=NULL, acc_m=NULL, place_id=NULL, venue_name=NULL, "
                  "status=CASE WHEN status='open' THEN 'cancelled' ELSE status END WHERE contributor_id=?", (cid,))
        c.execute("DELETE FROM survey_results WHERE device_id=?", (device_id,))
        c.execute("DELETE FROM contributor_wifi_results WHERE device_id=?", (device_id,))
        c.execute("DELETE FROM survey_logs WHERE device_id=?", (device_id,))
        return k["earned_paise"] - k["paid_paise"]


def list_feedback() -> list[dict]:
    out = []
    with db() as c:
        for r in c.execute("SELECT f.id, f.kind, f.message_enc, f.created_at, k.device_id FROM contributor_feedback f "
                           "JOIN contributors k ON k.id = f.contributor_id ORDER BY f.id"):
            out.append({"id": r["id"], "device_id": r["device_id"], "kind": r["kind"], "created_at": r["created_at"],
                        "message": decrypt(r["message_enc"], "feedback", r["device_id"])})
    return out


def _mask_upi(upi: str) -> str:
    user, _, bank = upi.partition("@")
    return f"{user[:2]}***@{bank}"


def payouts_due(reveal: bool = False) -> list[dict]:
    out = []
    with db() as c:
        rows = c.execute("SELECT * FROM contributors WHERE earned_paise > paid_paise ORDER BY id").fetchall()
    for k in rows:
        d = {"device_id": k["device_id"], "city": k["city"], "status": k["status"],
             "due_paise": k["earned_paise"] - k["paid_paise"], "upi": None, "name": None}
        if k["upi_enc"]:
            upi = decrypt(k["upi_enc"], "upi", k["device_id"])
            d["upi"] = upi if reveal else _mask_upi(upi)
            if reveal:
                d["name"] = decrypt(k["name_enc"], "name", k["device_id"])
        out.append(d)
    return out


REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{5,63}$")


def record_payout(device_id: str, paise: int, reference: str) -> None:
    """Record money actually sent (UPI UTR / bank reference). Never more than is due; a reference is used once."""
    if not REF_RE.match(reference):
        raise ValueError("reference must be 6-64 chars: letters, digits, '-' or '_'")
    if type(paise) is not int or not 0 < paise <= MAX_SAFE_PAISE:
        raise ValueError("amount must be a positive whole number of paise")
    with db(immediate=True) as c:
        k = _by_device(c, device_id)
        if not k:
            raise ValueError("no such contributor")
        due = k["earned_paise"] - k["paid_paise"]
        if paise > due:
            raise ValueError(f"only {due} paise is due")
        if c.execute("SELECT 1 FROM contributor_payouts WHERE reference=?", (reference,)).fetchone():
            raise ValueError("this reference was already recorded")
        c.execute("INSERT INTO contributor_payouts (contributor_id, paise, reference, created_at) VALUES (?,?,?,?)",
                  (k["id"], paise, reference, now_ms()))
        c.execute("UPDATE contributors SET paid_paise = paid_paise + ? WHERE id=?", (paise, k["id"]))


def reconcile() -> tuple[list[str], dict]:
    """Cross-check the books. Returns (problems, totals); no problems means everything balances."""
    bad: list[str] = []
    with db() as c:
        for k in c.execute(
                "SELECT k.device_id, k.status, k.earned_paise, k.paid_paise, "
                "(SELECT COALESCE(SUM(paise),0) FROM contributor_credits WHERE contributor_id=k.id) AS credited, "
                "(SELECT COALESCE(SUM(paise),0) FROM contributor_payouts WHERE contributor_id=k.id) AS payouts "
                "FROM contributors k"):
            if k["earned_paise"] != k["credited"]:
                bad.append(f"{k['device_id']}: earned {k['earned_paise']} != credits {k['credited']}")
            if k["paid_paise"] != k["payouts"]:
                bad.append(f"{k['device_id']}: paid {k['paid_paise']} != payouts {k['payouts']}")
            if k["paid_paise"] > k["earned_paise"]:
                bad.append(f"{k['device_id']}: paid {k['paid_paise']} > earned {k['earned_paise']}")
        for r in c.execute("SELECT * FROM contributor_credits WHERE paise != CASE WHEN carrier='wifi' THEN ? ELSE ? END",
                           (RATE_WIFI_PAISE, RATE_5G_PAISE)):
            bad.append(f"credit {r['h3']}/{r['carrier']}: {r['paise']} paise is not the {r['carrier']} rate")
        for r in c.execute("SELECT parent, COUNT(DISTINCT h3) AS n FROM contributor_credits GROUP BY parent HAVING n > ?",
                           (MAX_CHILDREN_PER_PARENT,)):
            bad.append(f"parent {r['parent']}: {r['n']} paid cells > {MAX_CHILDREN_PER_PARENT}")
        for r in c.execute(
                "SELECT x.h3, x.carrier FROM contributor_credits x LEFT JOIN contributor_reservations r ON r.id = x.reservation_id "
                "WHERE r.id IS NULL OR r.contributor_id != x.contributor_id OR r.h3 != x.h3 OR r.carrier != x.carrier "
                "OR r.test_uuid IS NOT x.test_uuid"):
            bad.append(f"credit {r['h3']}/{r['carrier']}: does not match its reservation")
        for r in c.execute(
                "SELECT x.h3, x.carrier FROM contributor_credits x JOIN contributors k ON k.id = x.contributor_id "
                "LEFT JOIN (SELECT test_uuid, verified, device_id FROM survey_results UNION ALL "
                "SELECT test_uuid, verified, device_id FROM contributor_wifi_results) s ON s.test_uuid = x.test_uuid "
                "WHERE k.status != 'erased' AND (s.test_uuid IS NULL OR s.verified != 1 OR s.device_id != k.device_id)"):
            bad.append(f"credit {r['h3']}/{r['carrier']}: no verified result behind it")
        credited = c.execute("SELECT COALESCE(SUM(paise),0) FROM contributor_credits").fetchone()[0]
        paid = c.execute("SELECT COALESCE(SUM(paise),0) FROM contributor_payouts").fetchone()[0]
    cap = programme_cap()
    if cap is not None and credited > cap:
        bad.append(f"total credited {credited} > ceiling {cap}")
    return bad, {"credited_paise": credited, "paid_paise": paid, "outstanding_paise": credited - paid,
                 "ceiling_paise": cap, "remaining_paise": None if cap is None else cap - credited}


def _rs(paise: int) -> str:
    return f"Rs {paise // 100}.{paise % 100:02d}"


USAGE = ("usage: python -m app.contributor list | approve <device_id> | revoke <device_id> | restore <device_id> | erase <device_id> --yes | "
         "reviewer <device_id> on|off | feedback | payouts-due [--reveal] | record-payout <device_id> <paise> <reference> | payouts [device_id] | reconcile")


def _cli(argv: list[str]) -> int:
    cmd, args = (argv[0] if argv else ""), argv[1:]
    if cmd == "list" and not args:
        with db() as c:
            for r in c.execute("SELECT device_id, city, status, earned_paise, paid_paise, reviewer FROM contributors ORDER BY id"):
                print(f"{r['device_id']}\t{r['city']}\t{r['status']}\tearned={r['earned_paise']}\tpaid={r['paid_paise']}"
                      + ("\treviewer" if r["reviewer"] else ""))
        return 0
    if cmd in ("approve", "revoke", "restore") and len(args) == 1:
        ok = {"approve": approve, "revoke": revoke, "restore": restore}[cmd](args[0])
        print("ok" if ok else "no such (eligible) contributor")
        return 0 if ok else 1
    if cmd == "reviewer" and len(args) == 2 and args[1] in ("on", "off"):
        ok = set_reviewer(args[0], args[1] == "on")
        print("ok" if ok else "no such active contributor without earnings")
        return 0 if ok else 1
    if cmd == "erase" and len(args) in (1, 2):
        if args[1:] != ["--yes"]:
            print("erase deletes identity, sessions, feedback and raw test rows for good; re-run with --yes", file=sys.stderr)
            return 2
        unpaid = erase(args[0])
        if unpaid is None:
            print("no such contributor", file=sys.stderr)
            return 1
        print("erased" + (f" - WARNING: {unpaid} paise ({_rs(unpaid)}) was unpaid and the UPI id is gone" if unpaid else ""))
        return 0
    if cmd == "feedback" and not args:
        for f in list_feedback():
            print(f"#{f['id']}\t{f['device_id']}\t{f['kind']}\t{f['message']}")
        return 0
    if cmd == "payouts-due" and args in ([], ["--reveal"]):
        for d in payouts_due(reveal=bool(args)):
            who = d["upi"] or "UPI erased - cannot pay"
            print(f"{d['device_id']}\t{d['city']}\t{d['status']}\t{d['due_paise']}\t{_rs(d['due_paise'])}\t{who}"
                  + (f"\t{d['name']}" if d["name"] else ""))
        return 0
    if cmd == "record-payout" and len(args) == 3:
        try:
            record_payout(args[0], int(args[1]), args[2])
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print("recorded")
        return 0
    if cmd == "payouts" and len(args) <= 1:
        with db() as c:
            q = ("SELECT p.id, k.device_id, p.paise, p.reference, p.created_at FROM contributor_payouts p "
                 "JOIN contributors k ON k.id = p.contributor_id" + (" WHERE k.device_id=?" if args else "") + " ORDER BY p.id")
            for r in c.execute(q, tuple(args)):
                print(f"#{r['id']}\t{r['device_id']}\t{r['paise']}\t{r['reference']}\t{r['created_at']}")
        return 0
    if cmd == "reconcile" and not args:
        bad, tot = reconcile()
        for b in bad:
            print(f"MISMATCH {b}")
        print("  ".join(f"{k}={v}" for k, v in tot.items()))
        print("OK" if not bad else f"{len(bad)} problem(s)")
        return 0 if not bad else 1
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
