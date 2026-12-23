"""Drive/walk survey API for the autonomous-speedtest phones (contract v1).

Self-contained on purpose: it does not import app.main (main imports this module, and importing main builds
the whole site). The DB helper and the receipt verifier mirror main.py's db() and check_receipts().

  GET  /api/survey/targets    res-11 H3 cells near a point and the carriers still missing in each
  POST /api/survey/results    one finished test (idempotent by test_uuid)
  POST /api/survey/heartbeat  device state
  POST /api/survey/logs       device log lines

Every request carries `Authorization: Bearer <device key>`; only the key's SHA-256 is stored.
CLI: python -m app.survey create-device <name> | list-devices | disable-device <name> | seed
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from typing import Any

import h3
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from .geo import haversine_m

RES = 11                      # H3 resolution of the coverage grid (neighbour centres are ~50 m apart)
MAX_RADIUS_M = 100
CARRIERS = ("airtel", "jio", "vi")
# ASN -> carrier slug (contract v1). Fixed-line-only ASNs are deliberately absent except Airtel's 24560,
# which the contract lists.
ASN_CARRIER = {
    45609: "airtel", 9498: "airtel", 24560: "airtel",
    55836: "jio",
    38266: "vi", 55410: "vi", 45271: "vi", 55644: "vi",
}
# carrier label in the venue `tests` table (main.ASN_NAMES) -> slug
COMMUNITY_CARRIER = {"Airtel": "airtel", "Jio": "jio", "Vi": "vi"}
COMMUNITY_NETWORK = "cellular"  # tests.network value for mobile data

RESULTS_PER_HOUR = 600        # per device; far above what one phone can produce
TARGETS_PER_MIN = 120         # per device, with a burst of the same size
LOGS_PER_MIN = 60
HEARTBEATS_PER_MIN = 60
MAX_LOG_LINES = 500
MAX_LOG_LINE_CHARS = 4000
MAX_SAMPLES = 600
LOG_KEEP_S = 30 * 86400

RECEIPT_SLACK = 2.0           # same bound as main.check_receipts
RECEIPT_CLOCK_SLACK_MS = 5 * 60_000  # phone clock vs Worker clock, around [started_at, ended_at]
MAX_TEST_MS = 10 * 60_000

DB_PATH: str | None = None    # tests point this at a temp file; default is $DATA_DIR/app.db like main.py

SCHEMA = """
CREATE TABLE IF NOT EXISTS survey_devices (
  device_id TEXT PRIMARY KEY, name TEXT, key_sha256 TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER, last_seen INTEGER, last_state_json TEXT);
CREATE TABLE IF NOT EXISTS survey_results (
  test_uuid TEXT PRIMARY KEY, device_id TEXT NOT NULL, carrier TEXT NOT NULL, carrier_claimed TEXT,
  carrier_source TEXT, carrier_mismatch INTEGER NOT NULL DEFAULT 0, h3 TEXT NOT NULL, lat REAL, lon REAL,
  acc_m REAL, speed_mps REAL, mode TEXT, profile TEXT, started_at INTEGER, ended_at INTEGER,
  down_mbps REAL, up_mbps REAL, ping_ms REAL, jitter_ms REAL, verified INTEGER NOT NULL DEFAULT 0,
  signal_json TEXT, switch_ms INTEGER, samples_json TEXT, created_at INTEGER, sid TEXT, asn INTEGER);
CREATE INDEX IF NOT EXISTS survey_results_device ON survey_results(device_id, created_at);
CREATE INDEX IF NOT EXISTS survey_results_cell ON survey_results(h3, carrier);
CREATE INDEX IF NOT EXISTS survey_results_sid ON survey_results(sid);
CREATE TABLE IF NOT EXISTS coverage_cells (
  h3 TEXT NOT NULL, carrier TEXT NOT NULL, status TEXT NOT NULL, best_down REAL, best_up REAL, ping_ms REAL,
  n INTEGER NOT NULL DEFAULT 0, first_ts INTEGER, last_ts INTEGER, source TEXT, PRIMARY KEY (h3, carrier));
CREATE TABLE IF NOT EXISTS survey_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL, ts INTEGER NOT NULL, line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS survey_logs_device ON survey_logs(device_id, ts);
CREATE TABLE IF NOT EXISTS rate (k TEXT PRIMARY KEY, at INTEGER NOT NULL);
"""


# ---------------------------------------------------------------- DB
def db_path() -> str:
    return DB_PATH or os.path.join(os.environ.get("DATA_DIR", "/data"), "app.db")


_ready: set[str] = set()


def _connect(autocommit: bool) -> sqlite3.Connection:
    c = sqlite3.connect(db_path(), timeout=10, isolation_level=None if autocommit else "DEFERRED")
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=10000")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def init_db() -> None:
    """Create the survey tables (idempotent). Runs once per process and DB file; safe to call anywhere."""
    path = db_path()
    if path in _ready:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    c = _connect(False)
    try:
        c.executescript(SCHEMA)
        c.commit()
    finally:
        c.close()
    _ready.add(path)


@contextmanager
def db(immediate: bool = False):
    """A connection to app.db, closed on exit. Default: commit on success. immediate=True wraps the block in
    BEGIN IMMEDIATE ... COMMIT (rate checks + insert as one atomic step), rolling back on any error."""
    init_db()
    c = _connect(immediate)
    try:
        if immediate:
            c.execute("BEGIN IMMEDIATE")
        yield c
        c.commit()
    except BaseException:
        if c.in_transaction:
            c.rollback()
        raise
    finally:
        c.close()


def now_ms() -> int:
    return int(time.time() * 1000)


# ---------------------------------------------------------------- devices
DEVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_device(name: str) -> tuple[str, str]:
    """Register a phone. Returns (device_id, key); the key is shown once and only its SHA-256 is stored.
    device_id is the name itself (lowercase slug, e.g. 'razr-a')."""
    device_id = name.strip().lower()
    if not DEVICE_ID_RE.match(device_id):
        raise ValueError("device name must be a lowercase slug: a-z, 0-9, '-' or '_' (max 32 chars)")
    key = secrets.token_urlsafe(32)
    with db() as c:
        try:
            c.execute("INSERT INTO survey_devices (device_id, name, key_sha256, enabled, created_at) VALUES (?,?,?,1,?)",
                      (device_id, name.strip(), key_hash(key), now_ms()))
        except sqlite3.IntegrityError:
            raise ValueError(f"device {device_id!r} already exists") from None
    return device_id, key


def set_device_enabled(device_id: str, enabled: bool) -> bool:
    with db() as c:
        return c.execute("UPDATE survey_devices SET enabled=? WHERE device_id=?", (int(enabled), device_id)).rowcount == 1


def require_device(authorization: str | None = Header(default=None)) -> dict:
    """Bearer key -> enabled device row, else 401."""
    scheme, _, key = (authorization or "").partition(" ")
    key = key.strip()
    row = None
    if scheme.lower() == "bearer" and 16 <= len(key) <= 200:
        with db() as c:
            row = c.execute("SELECT device_id, name FROM survey_devices WHERE key_sha256=? AND enabled=1",
                            (key_hash(key),)).fetchone()
    if not row:
        raise HTTPException(401, "invalid or missing device key", headers={"WWW-Authenticate": "Bearer"})
    return dict(row)


def same_device(dev: dict, device_id: str) -> None:
    if device_id != dev["device_id"]:
        raise HTTPException(403, "device_id does not match this device key")


def rate_limit(c: sqlite3.Connection, key: str, per_min: int, burst: int) -> None:
    """main.ip_limit()'s pattern (a "next slot" per key in the shared `rate` table), keyed by device.
    `c` must be inside BEGIN IMMEDIATE."""
    gap = 60_000 // per_min
    now = now_ms()
    r = c.execute("SELECT at FROM rate WHERE k=?", (key,)).fetchone()
    slot = max(now, r["at"] if r else 0) + gap
    if slot - now > gap * burst:
        raise HTTPException(429, "Too many requests - try again in a minute.")
    c.execute("INSERT OR REPLACE INTO rate VALUES (?, ?)", (key, slot))


# ---------------------------------------------------------------- receipts (mirror of main.check_receipts)
RECEIPT_RE = re.compile(r"^([0-9a-f]{16})\|([du])\|(\d{1,10})\|(\d{13})\|(\d{13})(?:\|([0-9a-f]{8}))?\|([0-9a-f]{32})$")


def receipt_key() -> str:
    return os.environ.get("RECEIPT_KEY", "")


def check_receipts(receipts: list[str], sid: str, lo_ms: int, hi_ms: int, down: float, up: float | None) -> bool:
    """Bound a claimed result by what the speed Worker served/received. Same rules as the venue tests
    (main.check_receipts): 403 for forged/tampered/foreign receipts or a claim above RECEIPT_SLACK x the
    proven rate (+2 Mbps); False (unverified, still accepted) when a direction has no receipts; True when
    both directions are proven. The only difference is the clock window: a queued result is uploaded long
    after the test, so receipts must fall inside [lo_ms, hi_ms] (the test's own start/end plus slack)
    instead of "since the token was issued"."""
    key = receipt_key().encode()
    downs: dict[str, int] = {}
    starts: list[int] = []
    ends: list[int] = []
    ups: list[tuple[int, int, int]] = []

    def reject() -> HTTPException:
        return HTTPException(403, "Couldn't verify this test's receipts.")

    for r in dict.fromkeys(x.strip() for x in receipts):  # a receipt counts once, however often it is sent
        m = RECEIPT_RE.match(r)
        if not m:
            raise reject()
        rsid, d, b, t0, t1, rid, sig = m.groups()
        msg = f"{rsid}|{d}|{b}|{t0}|{t1}" + (f"|{rid}" if rid else "")
        good = hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, good) or rsid != sid:
            raise reject()
        if not (lo_ms <= int(t0) <= int(t1) <= hi_ms):
            raise reject()
        if d == "d":
            k = rid or t0  # cumulative receipts of one response share its id: keep the largest
            downs[k] = max(downs.get(k, 0), int(b))
            starts.append(int(t0))
            ends.append(int(t1))
        else:
            ups.append((int(b), int(t0), int(t1)))
    if not downs or not ups:
        return False
    down_win = max(max(ends) - min(starts), 300)
    up_win = max(max(u[2] for u in ups) - min(u[1] for u in ups), 200)
    down_bound = sum(downs.values()) * 8 / down_win / 1000  # Mbps
    up_bound = sum(u[0] for u in ups) * 8 / up_win / 1000
    if down > down_bound * RECEIPT_SLACK + 2 or (up or 0) > up_bound * RECEIPT_SLACK + 2:
        raise HTTPException(403, "This result doesn't match the data transferred.")
    return True


# ---------------------------------------------------------------- coverage
def cell_of(lat: float, lon: float) -> str:
    return h3.latlng_to_cell(lat, lon, RES)


def _community_rows(c: sqlite3.Connection, where: str = "", args: tuple = ()) -> list:
    """Community mobile tests per (place, carrier). Empty when the venue tables don't exist (bare survey DB)."""
    names = ",".join(f"'{n}'" for n in COMMUNITY_CARRIER)
    try:
        return c.execute(
            "SELECT p.lat AS lat, p.lon AS lon, t.carrier AS carrier, MAX(t.down_mbps) AS down, MAX(t.up_mbps) AS up, "
            "MIN(t.ping_ms) AS ping, COUNT(*) AS n, MIN(t.created_at) AS first, MAX(t.created_at) AS last "
            "FROM tests t JOIN places p ON p.id = t.place_id "
            f"WHERE t.network = '{COMMUNITY_NETWORK}' AND t.carrier IN ({names}) AND p.lat IS NOT NULL {where} "
            "GROUP BY p.id, t.carrier", args).fetchall()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return []
        raise


def community_tested(c: sqlite3.Connection, lat: float, lon: float, r: float) -> set[tuple[str, str]]:
    """(cell, carrier) pairs covered by community mobile tests at places near the point. This is the lazy
    check: it sees tests saved after the last seed_community_coverage() run."""
    reach = r + 80  # a place can sit up to one cell radius (~33 m) from its cell's centre
    dlat = reach / 111_320
    dlon = reach / (111_320 * max(math.cos(math.radians(lat)), 0.01))
    rows = _community_rows(c, "AND p.lat BETWEEN ? AND ? AND p.lon BETWEEN ? AND ?",
                           (lat - dlat, lat + dlat, lon - dlon, lon + dlon))
    return {(cell_of(x["lat"], x["lon"]), COMMUNITY_CARRIER[x["carrier"]]) for x in rows}


def _best(pick, a, b):
    """max/min of two values where either may be None."""
    return b if a is None else a if b is None else pick(a, b)


def seed_community_coverage() -> int:
    """Map every existing community mobile test (venue `tests`, network = mobile, carrier = Airtel/Jio/Vi) into
    coverage_cells with source='community'. Idempotent; rows that already hold survey results are left
    alone (status is permanent either way). Returns the number of (cell, carrier) pairs written."""
    agg: dict[tuple[str, str], list] = {}
    with db() as c:
        for x in _community_rows(c):
            k = (cell_of(x["lat"], x["lon"]), COMMUNITY_CARRIER[x["carrier"]])
            a = agg.setdefault(k, [None, None, None, 0, None, None])
            a[0], a[1], a[2] = _best(max, a[0], x["down"]), _best(max, a[1], x["up"]), _best(min, a[2], x["ping"])
            a[3] += x["n"]
            first, last = (x["first"] or 0) * 1000, (x["last"] or 0) * 1000  # tests.created_at is in seconds
            a[4] = first if a[4] is None else min(a[4], first)
            a[5] = last if a[5] is None else max(a[5], last)
        c.executemany(
            "INSERT INTO coverage_cells (h3, carrier, status, best_down, best_up, ping_ms, n, first_ts, last_ts, source) "
            "VALUES (?,?,'tested',?,?,?,?,?,?,'community') "
            "ON CONFLICT(h3, carrier) DO UPDATE SET best_down=excluded.best_down, best_up=excluded.best_up, "
            "ping_ms=excluded.ping_ms, n=excluded.n, first_ts=excluded.first_ts, last_ts=excluded.last_ts "
            "WHERE coverage_cells.source = 'community'",
            [(k[0], k[1], *a) for k, a in agg.items()])
    return len(agg)


# ---------------------------------------------------------------- models
class SampleIn(BaseModel):
    t: int = Field(ge=0, lt=10**13)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    dir: str = Field(pattern="^[du]$")
    mbps: float = Field(ge=0, lt=20000)


class ResultIn(BaseModel):
    test_uuid: str = Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
    device_id: str = Field(min_length=1, max_length=32)
    carrier_claimed: str = Field(pattern="^(airtel|jio|vi)$")
    sub_id: int | None = Field(default=None, ge=-1, lt=2**31)
    h3: str = Field(pattern="^[0-9a-f]{15}$")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    acc_m: float | None = Field(default=None, ge=0, le=1e6)
    speed_mps: float | None = Field(default=None, ge=0, le=150)
    mode: str | None = Field(default=None, pattern="^[a-z_]{1,16}$")
    profile: str | None = Field(default=None, pattern="^[a-z0-9_]{1,16}$")
    started_at: int = Field(ge=1_500_000_000_000, lt=10**13)
    ended_at: int = Field(ge=1_500_000_000_000, lt=10**13)
    down_mbps: float = Field(gt=0, lt=20000)
    up_mbps: float | None = Field(default=None, ge=0, lt=20000)
    ping_ms: float | None = Field(default=None, ge=0, lt=5000)
    jitter_ms: float | None = Field(default=None, ge=0, lt=5000)
    receipts: list[str] | None = Field(default=None, max_length=400)
    sid: str | None = Field(default=None, pattern="^[0-9a-f]{16}$")
    asn_seen_by_client: int | None = Field(default=None, ge=1, lt=5_000_000)
    signal: dict[str, Any] | None = None
    switch_ms: int | None = Field(default=None, ge=0, le=600_000)
    samples: list[SampleIn] | None = Field(default=None, max_length=MAX_SAMPLES)

    @field_validator("receipts")
    @classmethod
    def _receipt_sizes(cls, v):
        if v and any(len(x) > 200 for x in v):
            raise ValueError("receipt too long")
        return v

    @field_validator("signal")
    @classmethod
    def _signal_size(cls, v):
        if v is not None and len(json.dumps(v, allow_nan=False)) > 2000:  # allow_nan=False: ValueError on NaN/inf
            raise ValueError("signal too large")
        return v

    @model_validator(mode="after")
    def _times(self):
        if not (0 <= self.ended_at - self.started_at <= MAX_TEST_MS):
            raise ValueError("ended_at must be within 10 minutes after started_at")
        return self


class HeartbeatIn(BaseModel):
    device_id: str = Field(min_length=1, max_length=32)
    state: str = Field(min_length=1, max_length=32)
    carrier: str | None = Field(default=None, max_length=16)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    battery: float | None = Field(default=None, ge=0, le=100)
    temp_c: float | None = Field(default=None, ge=-50, le=150)
    queue: int | None = Field(default=None, ge=0, le=10**7)
    app_version: str | None = Field(default=None, max_length=32)


class LogsIn(BaseModel):
    device_id: str = Field(min_length=1, max_length=32)
    lines: list[str] = Field(max_length=MAX_LOG_LINES)

    @field_validator("lines")
    @classmethod
    def _line_sizes(cls, v):
        if any(len(x) > MAX_LOG_LINE_CHARS for x in v):
            raise ValueError(f"log line longer than {MAX_LOG_LINE_CHARS} characters")
        return v


# ---------------------------------------------------------------- routes
router = APIRouter(prefix="/api/survey", tags=["survey"])


def parse_carriers(s: str | None) -> list[str]:
    if not s:
        return list(CARRIERS)
    out = list(dict.fromkeys(x.strip().lower() for x in s.split(",") if x.strip()))
    if not out or any(x not in CARRIERS for x in out):
        raise HTTPException(422, f"carriers must be a comma-separated list of: {', '.join(CARRIERS)}")
    return out


@router.get("/targets")
def targets(lat: float = Query(ge=-90, le=90), lon: float = Query(ge=-180, le=180),
            r: float = Query(default=50, gt=0, le=MAX_RADIUS_M),
            carriers: str | None = Query(default=None, max_length=64), dev: dict = Depends(require_device)):
    want = parse_carriers(carriers)
    # Ring k of a hex grid starts 1.5 x edge x k from the centre at the very least, so this disk holds every
    # cell whose centre can be within r of the point.
    k = math.ceil(r / (1.5 * h3.average_hexagon_edge_length(RES, "m"))) + 1
    near = []
    for cell in h3.grid_disk(cell_of(lat, lon), k):
        clat, clon = h3.cell_to_latlng(cell)
        d = haversine_m(lat, lon, clat, clon)
        if d <= r:
            near.append((d, cell, clat, clon))
    near.sort()
    with db(immediate=True) as c:
        rate_limit(c, f"survey_targets:{dev['device_id']}", TARGETS_PER_MIN, TARGETS_PER_MIN)
        done: set[tuple[str, str]] = set()
        if near:
            marks = ",".join("?" * len(near))
            done = {(x["h3"], x["carrier"]) for x in c.execute(
                f"SELECT h3, carrier FROM coverage_cells WHERE status='tested' AND h3 IN ({marks})", [n[1] for n in near])}
            done |= community_tested(c, lat, lon, r)
    return {
        "cells": [{"h3": cell, "lat": round(clat, 7), "lon": round(clon, 7), "dist_m": round(d, 1),
                   "missing": [x for x in want if (cell, x) not in done]} for d, cell, clat, clon in near],
        "generated_at": now_ms(),
    }


@router.post("/results")
def results(t: ResultIn, dev: dict = Depends(require_device)):
    return store_result(t, dev)


def store_result(t: ResultIn, dev: dict, guard=None) -> dict:
    """Verify and store one result. guard(c), if given, runs first inside the write transaction and may raise."""
    same_device(dev, t.device_id)
    with db() as c:  # a retry of an already-stored result must succeed whatever else has changed since
        dup = c.execute("SELECT carrier, h3, verified FROM survey_results WHERE test_uuid=?", (t.test_uuid.lower(),)).fetchone()
    if dup:
        return {"ok": True, "verified": bool(dup["verified"]), "carrier": dup["carrier"], "h3": dup["h3"], "duplicate": True}

    # Carrier (contract v1): the ASN the phone saw on the test's network just before the test. Never the claim.
    carrier = ASN_CARRIER.get(t.asn_seen_by_client or 0)
    if not carrier:
        raise HTTPException(422, "asn_seen_by_client is missing or not a known carrier ASN")
    mismatch = int(carrier != t.carrier_claimed)

    # Cell: the phone's own H3 if it is a res-11 cell at (or right next to) the reported position.
    if not h3.is_valid_cell(t.h3) or h3.get_resolution(t.h3) != RES:
        raise HTTPException(422, f"h3 must be a resolution-{RES} cell")
    clat, clon = h3.cell_to_latlng(t.h3)
    if haversine_m(t.lat, t.lon, clat, clon) > MAX_RADIUS_M + min(t.acc_m or 0, 150):
        raise HTTPException(422, "h3 cell is not at the reported lat/lon")
    if t.ended_at > now_ms() + RECEIPT_CLOCK_SLACK_MS:
        raise HTTPException(422, "ended_at is in the future")

    verified = 0
    if t.receipts and t.sid and receipt_key():
        verified = int(check_receipts(t.receipts, t.sid, t.started_at - RECEIPT_CLOCK_SLACK_MS,
                                      t.ended_at + RECEIPT_CLOCK_SLACK_MS, t.down_mbps, t.up_mbps))
    uuid, now = t.test_uuid.lower(), now_ms()
    with db(immediate=True) as c:
        if guard:
            guard(c)
        dup = c.execute("SELECT carrier, h3, verified FROM survey_results WHERE test_uuid=?", (uuid,)).fetchone()
        if dup:  # the same upload raced us
            return {"ok": True, "verified": bool(dup["verified"]), "carrier": dup["carrier"], "h3": dup["h3"], "duplicate": True}
        if verified and c.execute("SELECT 1 FROM survey_results WHERE sid=? AND verified=1", (t.sid,)).fetchone():
            raise HTTPException(403, "These receipts were already used for another result.")
        n = c.execute("SELECT COUNT(*) FROM survey_results WHERE device_id=? AND created_at > ?",
                      (dev["device_id"], now - 3_600_000)).fetchone()[0]
        if n >= RESULTS_PER_HOUR:
            raise HTTPException(429, "Too many results from this device this hour.")
        c.execute(
            "INSERT INTO survey_results (test_uuid, device_id, carrier, carrier_claimed, carrier_source, carrier_mismatch, "
            "h3, lat, lon, acc_m, speed_mps, mode, profile, started_at, ended_at, down_mbps, up_mbps, ping_ms, jitter_ms, "
            "verified, signal_json, switch_ms, samples_json, created_at, sid, asn) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid, dev["device_id"], carrier, t.carrier_claimed, "client_asn", mismatch, t.h3, t.lat, t.lon, t.acc_m,
             t.speed_mps, t.mode, t.profile, t.started_at, t.ended_at, round(t.down_mbps, 2),
             None if t.up_mbps is None else round(t.up_mbps, 2), t.ping_ms, t.jitter_ms, verified,
             json.dumps(t.signal, separators=(",", ":")) if t.signal is not None else None, t.switch_ms,
             json.dumps([s.model_dump(exclude_none=True) for s in t.samples], separators=(",", ":")) if t.samples else None,
             now, t.sid, t.asn_seen_by_client))
        # Tested forever. Best speeds only ever go up, best ping only down; a community row becomes a survey row.
        c.execute(
            "INSERT INTO coverage_cells (h3, carrier, status, best_down, best_up, ping_ms, n, first_ts, last_ts, source) "
            "VALUES (?,?,'tested',?,?,?,1,?,?,'survey') "
            "ON CONFLICT(h3, carrier) DO UPDATE SET status='tested', "
            "best_down=MAX(COALESCE(best_down, excluded.best_down), COALESCE(excluded.best_down, best_down)), "
            "best_up=MAX(COALESCE(best_up, excluded.best_up), COALESCE(excluded.best_up, best_up)), "
            "ping_ms=MIN(COALESCE(ping_ms, excluded.ping_ms), COALESCE(excluded.ping_ms, ping_ms)), "
            "n=n+1, first_ts=MIN(COALESCE(first_ts, excluded.first_ts), excluded.first_ts), "
            "last_ts=MAX(COALESCE(last_ts, excluded.last_ts), excluded.last_ts), source='survey'",
            (t.h3, carrier, round(t.down_mbps, 2), None if t.up_mbps is None else round(t.up_mbps, 2), t.ping_ms,
             t.ended_at, t.ended_at))
    return {"ok": True, "verified": bool(verified), "carrier": carrier, "h3": t.h3, "duplicate": False}


@router.post("/heartbeat")
def heartbeat(hb: HeartbeatIn, dev: dict = Depends(require_device)):
    same_device(dev, hb.device_id)
    with db(immediate=True) as c:
        rate_limit(c, f"survey_hb:{dev['device_id']}", HEARTBEATS_PER_MIN, HEARTBEATS_PER_MIN)
        c.execute("UPDATE survey_devices SET last_seen=?, last_state_json=? WHERE device_id=?",
                  (now_ms(), json.dumps(hb.model_dump(exclude_none=True), separators=(",", ":")), dev["device_id"]))
    return {"ok": True}


@router.post("/logs")
def logs(body: LogsIn, dev: dict = Depends(require_device)):
    same_device(dev, body.device_id)
    now = now_ms()
    with db(immediate=True) as c:
        rate_limit(c, f"survey_logs:{dev['device_id']}", LOGS_PER_MIN, LOGS_PER_MIN)
        c.executemany("INSERT INTO survey_logs (device_id, ts, line) VALUES (?,?,?)",
                      [(dev["device_id"], now, line) for line in body.lines])
        if secrets.randbelow(50) == 0:
            c.execute("DELETE FROM survey_logs WHERE ts < ?", (now - LOG_KEEP_S * 1000,))
    return {"ok": True, "stored": len(body.lines)}


# ---------------------------------------------------------------- CLI
def _cli(argv: list[str]) -> int:
    cmd, args = (argv[0] if argv else ""), argv[1:]
    if cmd == "create-device" and len(args) == 1:
        try:
            device_id, key = create_device(args[0])
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"device_id: {device_id}\nkey: {key}\n(shown once - only its SHA-256 is stored)")
        return 0
    if cmd == "list-devices" and not args:
        with db() as c:
            for r in c.execute("SELECT device_id, enabled, created_at, last_seen FROM survey_devices ORDER BY device_id"):
                print(f"{r['device_id']}\tenabled={r['enabled']}\tcreated={r['created_at']}\tlast_seen={r['last_seen']}")
        return 0
    if cmd in ("disable-device", "enable-device") and len(args) == 1:
        ok = set_device_enabled(args[0], cmd == "enable-device")
        print("ok" if ok else "no such device")
        return 0 if ok else 1
    if cmd == "seed" and not args:
        print(f"{seed_community_coverage()} (cell, carrier) pairs from community mobile tests")
        return 0
    print("usage: python -m app.survey create-device <name> | list-devices | disable-device <name> | "
          "enable-device <name> | seed", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
