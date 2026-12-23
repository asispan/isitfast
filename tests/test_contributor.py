"""Contributor API (app/contributor.py) tests. Run: python -m pytest -q tests/test_contributor.py

A minimal FastAPI app with the contributor and survey routers on a throwaway SQLite file per test. No network,
no real people: every phone/UPI/address below is synthetic, and the PII key is generated per test run.
"""
import base64
import hashlib
import hmac
import io
import os
import sqlite3
import sys
import tempfile
import time
import uuid

import h3
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("IP_SALT", "test-salt-0123456789")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="isitfast-contrib-"))

from app import contributor, survey  # noqa: E402

KEY = "k" * 64
VI = 38266
AIRTEL = 45609
JIO = 55836
ACT = 24309  # a home-broadband ASN (Wi-Fi tests)
MUMBAI = (19.0760, 72.8777)
PARENT = h3.latlng_to_cell(*MUMBAI, 9)
CHILDREN = sorted(h3.cell_to_children(PARENT, 11))
PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("RECEIPT_KEY", KEY)
    monkeypatch.setenv("CONTRIBUTOR_PII_KEY", base64.b64encode(os.urandom(32)).decode())
    monkeypatch.delenv("CONTRIBUTOR_IDENTITY_REQUIRED", raising=False)
    monkeypatch.delenv("DEV_ASN", raising=False)
    from app import main as main_mod
    monkeypatch.setattr(main_mod, "ip_asn", fake_ip_asn)  # no network lookups: the test IP encodes the ASN
    import httpx

    def offline(url, **kw):  # tests never reach the public site; individual tests stub httpx.get
        raise httpx.ConnectError("offline in tests")
    monkeypatch.setattr(httpx, "get", offline)
    contributor._site_cache.clear()
    # scrypt at production cost makes the suite slow; the format/verification path is the same
    monkeypatch.setattr(contributor, "SCRYPT_N", 2**10)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(contributor.router)
    app.include_router(survey.router)
    with TestClient(app) as c:
        yield c


def jpeg(w=640, h=480, exif=True) -> bytes:
    im = Image.new("RGB", (w, h), (120, 40, 200))
    buf = io.BytesIO()
    kw = {}
    if exif:
        ex = Image.Exif()
        ex[0x010F] = "SyntheticCam"      # Make
        ex[0x0131] = "secret-software"   # Software
        kw["exif"] = ex.tobytes()
    im.save(buf, "JPEG", quality=80, comment=b"gps-comment", **kw)
    return buf.getvalue()


_phones = iter(range(9000000000, 9999999999))


def signup_body(**over):
    body = {"phone": str(next(_phones)), "name": "Test Person", "password": PASSWORD, "city": "mumbai",
            "upi_id": "test.person@okbank", "address": "Flat 1, Synthetic Lane, Test Nagar, Mumbai 400001",
            "consent": True}
    body.update(over)
    return body


def test_owner_approval_required(client):
    body = signup_body()
    r = client.post('/api/contributor/signup', json=dict(body, status='active', approved=True))
    assert r.status_code == 202 and r.json()['status'] == 'pending'
    assert 'token' not in r.json() and not sql('SELECT * FROM contributor_sessions')
    device = r.json()['device_id']
    credentials = {k: body[k] for k in ('phone', 'password')}
    assert client.post('/api/contributor/login', json=credentials).status_code == 403
    assert client.post('/api/contributor/approve', json={'device_id': device}).status_code == 404
    assert not contributor.restore(device)
    assert contributor._cli(['approve', device]) == 0
    assert not contributor.approve(device)
    assert client.post('/api/contributor/login', json=credentials).status_code == 200
    assert contributor.revoke(device) and not contributor.approve(device)
    assert client.post('/api/contributor/login', json=credentials).status_code == 403


def signup(client, **over):
    body = signup_body(**over)
    r = client.post("/api/contributor/signup", json=body)
    assert r.status_code == 202, r.text
    assert contributor.approve(r.json()['device_id'])
    r = client.post('/api/contributor/login', json={k: body[k] for k in ('phone', 'password')})
    assert r.status_code == 200, r.text
    j = r.json()
    return {"phone": body["phone"], "device_id": j["device_id"], "token": j["token"],
            "h": {"Authorization": f"Bearer {j['token']}"}}


def sql(q, args=()):
    with contributor.db() as c:
        return [dict(r) for r in c.execute(q, args)]


def rc(d, b, t0, t1, rid, sid, key=KEY):
    msg = f"{sid}|{d}|{b}|{t0}|{t1}|{rid}"
    return f"{msg}|{hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]}"


def receipts(t0, sid, down_mbps=80.0, up_mbps=12.0, secs=4, key=KEY):
    per = int(down_mbps * 1e6 / 8 * secs / 4)
    rs = [rc("d", per, t0 + k, t0 + secs * 1000 - k, f"{k:08x}", sid, key) for k in range(4)]
    tu = t0 + secs * 1000 + 200
    return rs + [rc("u", int(up_mbps * 1e6 / 8 * secs / 3), tu + k, tu + secs * 1000, f"{16 + k:08x}", sid, key)
                 for k in range(3)]


def reserve(client, user, cell=None, carrier="vi", acc=8.0, lat=None, lon=None, network=None):
    cell = cell or CHILDREN[0]
    clat, clon = h3.cell_to_latlng(cell)
    network = network or ("wifi" if carrier == "wifi" else "5g")
    return client.post("/api/contributor/reserve", headers=user["h"],
                       json={"lat": clat if lat is None else lat, "lon": clon if lon is None else lon,
                             "acc_m": acc, "carrier": carrier, "network": network})


def result_body(user, res, asn=VI, t0=None, **over):
    clat, clon = h3.cell_to_latlng(res["h3"])
    t0 = t0 or int(time.time() * 1000) + 500
    body = {
        "test_uuid": str(uuid.uuid4()), "device_id": user["device_id"], "carrier_claimed": "vi", "sub_id": 1,
        "h3": res["h3"], "lat": clat, "lon": clon, "acc_m": 6.0, "speed_mps": 0.5, "mode": "walk", "profile": "full",
        "started_at": t0, "ended_at": t0 + 9000, "down_mbps": 70.0, "up_mbps": 10.0, "ping_ms": 30.0,
        "jitter_ms": 3.0, "receipts": receipts(t0 + 300, res["sid"]), "sid": res["sid"], "asn_seen_by_client": asn,
        "reservation_id": res["reservation_id"], "signal": {"rat": "NR", "rsrp": -95, "band": "n78"},
    }
    body.update(over)
    return body


def fake_ip_asn(ip):
    """Test stand-in for main.ip_asn: 198.18.<hi>.<lo> is a client on ASN hi*256+lo; anything else is unknown."""
    p = ip.split(".")
    return int(p[2]) * 256 + int(p[3]) if len(p) == 4 and p[:2] == ["198", "18"] else None


def seen(user, body):
    """Headers for a result upload: Cloudflare's client IP, from which the server looks up the network."""
    asn = body.get("asn_seen_by_client")
    return {**user["h"], **({"cf-connecting-ip": f"198.18.{asn // 256}.{asn % 256}"} if asn else {})}


def post_body(client, user, body):
    return client.post("/api/contributor/results", headers=seen(user, body), json=body)


def post_result(client, user, res, **over):
    return post_body(client, user, result_body(user, res, **over))


def wifi_over(**over):
    return {"asn": ACT, "carrier_claimed": "wifi", "signal": {"rat": "WIFI", "rssi": -55, "freq_mhz": 5180}, **over}


def earn(client, user, cell, carrier="vi", asn=VI):
    r = reserve(client, user, cell, carrier)
    assert r.status_code == 200 and r.json()["eligible"], r.text
    extra = wifi_over() if carrier == "wifi" else {"asn": asn, "carrier_claimed": carrier}
    p = post_result(client, user, r.json(), **extra)
    assert p.status_code == 200, p.text
    return p.json()


# ---------------------------------------------------------------- config / signup / login
def test_config_identity_flag_defaults_off(client, monkeypatch):
    assert client.get("/api/contributor/config").json() == {"identity_required": False}
    monkeypatch.setenv("CONTRIBUTOR_IDENTITY_REQUIRED", "1")
    assert client.get("/api/contributor/config").json() == {"identity_required": True}


def test_rates_and_no_default_programme_cap():
    assert contributor.RATE_5G_PAISE == 200       # Rs 2 per verified 5G (cell, carrier)
    assert contributor.RATE_WIFI_PAISE == 500     # Rs 5 per verified Wi-Fi cell
    assert contributor.programme_cap() is None    # no programme-wide or per-person earnings cap by default
    assert type(contributor.CEILING_PAISE) is int  # consoles built before the cap was removed compare against it
    assert contributor.MAX_CHILDREN_PER_PARENT == 4


def test_signup_stores_only_encrypted_pii_and_hashed_secrets(client):
    u = signup(client)
    assert u["token"].startswith("ifc1_") and u["device_id"].startswith("c-")
    raw = open(survey.db_path(), "rb").read()
    for needle in (u["phone"], "Test Person", "test.person@okbank", "Synthetic Lane", PASSWORD, u["token"]):
        assert needle.encode() not in raw, needle
    row = sql("SELECT * FROM contributors")[0]
    assert row["address_enc"] and row["aadhaar_enc"] is None and row["consent_at"]
    assert row["pw_hash"].startswith("scrypt$")
    # decryptable with the key, bound to this contributor
    assert contributor.decrypt(row["address_enc"], "address", u["device_id"]).startswith("Flat 1")
    with pytest.raises(Exception):
        contributor.decrypt(row["address_enc"], "address", "c-0000000000000000")


@pytest.mark.parametrize("over", [
    {"phone": "12345"}, {"phone": "98765432101"}, {"phone": "1234567890"}, {"password": "short-pass"},
    {"city": "pune"}, {"city": "Mumbai"}, {"upi_id": "not-a-upi"}, {"consent": False}, {"consent": None},
    {"name": ""}, {"address": None}, {"address": "x"},
])
def test_signup_validation(client, over):
    body = signup_body(**over)
    if over.get("consent") is None and "consent" in over:
        body.pop("consent")
    if "address" in over and over["address"] is None:
        body.pop("address")
    assert client.post("/api/contributor/signup", json=body).status_code == 422


def test_address_always_required_photo_refused_when_flag_off(client):
    assert client.post("/api/contributor/signup",
                       json=signup_body(aadhaar_photo=base64.b64encode(jpeg()).decode())).status_code == 422
    body = signup_body()
    body.pop("address")
    assert client.post("/api/contributor/signup", json=body).status_code == 422


def test_duplicate_phone_is_refused(client):
    u = signup(client)
    assert client.post("/api/contributor/signup", json=signup_body(phone=u["phone"])).status_code == 409


def test_signup_needs_the_pii_key(client, monkeypatch):
    monkeypatch.delenv("CONTRIBUTOR_PII_KEY")
    assert client.post("/api/contributor/signup", json=signup_body()).status_code == 503


def test_identity_photo_required_validated_and_metadata_stripped(client, monkeypatch):
    monkeypatch.setenv("CONTRIBUTOR_IDENTITY_REQUIRED", "1")
    assert client.post("/api/contributor/signup", json=signup_body()).status_code == 422  # photo missing
    for bad in (b"not a jpeg at all", b"\xff\xd8\xff" + b"\0" * 100):
        r = client.post("/api/contributor/signup", json=signup_body(aadhaar_photo=base64.b64encode(bad).decode()))
        assert r.status_code == 422, r.text
    png = io.BytesIO()
    Image.new("RGB", (400, 300)).save(png, "PNG")
    assert client.post("/api/contributor/signup",
                       json=signup_body(aadhaar_photo=base64.b64encode(png.getvalue()).decode())).status_code == 422
    assert client.post("/api/contributor/signup", json=signup_body(aadhaar_photo="@@@notbase64")).status_code == 422
    big = os.urandom(contributor.MAX_PHOTO_BYTES + 1)
    assert client.post("/api/contributor/signup",
                       json=signup_body(aadhaar_photo=base64.b64encode(big).decode())).status_code in (413, 422)
    assert client.post("/api/contributor/signup",
                       json=signup_body(aadhaar_photo=base64.b64encode(jpeg(50, 50)).decode())).status_code == 422

    src = jpeg()
    assert b"SyntheticCam" in src and b"gps-comment" in src
    u = signup(client, aadhaar_photo=base64.b64encode(src).decode())
    row = sql("SELECT aadhaar_enc FROM contributors WHERE device_id=?", (u["device_id"],))[0]
    stored = contributor.decrypt_bytes(row["aadhaar_enc"], "aadhaar_photo", u["device_id"])
    assert stored[:2] == b"\xff\xd8"
    assert b"SyntheticCam" not in stored and b"gps-comment" not in stored and b"Exif" not in stored
    im = Image.open(io.BytesIO(stored))
    assert im.format == "JPEG" and im.size == (640, 480) and not im.getexif()
    raw = open(survey.db_path(), "rb").read()
    assert stored not in raw


def test_login_and_me(client):
    u = signup(client)
    r = client.post("/api/contributor/login", json={"phone": u["phone"], "password": PASSWORD})
    assert r.status_code == 200 and r.json()["device_id"] == u["device_id"]
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    me = client.get("/api/contributor/me", headers=h).json()
    assert me == {"earned_paise": 0, "accepted": 0, "device_id": u["device_id"], "city": "mumbai", "reviewer": False, "name": "Test Person",
                  "phone_masked": "\u2022" * 6 + u["phone"][-4:], "upi_masked": "te***@okbank"}
    assert client.post("/api/contributor/login", json={"phone": u["phone"], "password": "wrong password!!"}).status_code == 401
    assert client.post("/api/contributor/login", json={"phone": "9999999999", "password": PASSWORD}).status_code == 401


def test_login_is_rate_limited_per_phone(client, monkeypatch):
    u = signup(client)
    codes = [client.post("/api/contributor/login", json={"phone": u["phone"], "password": "wrong password!!"}).status_code
             for _ in range(contributor.LOGIN_BURST + 2)]
    assert codes[-1] == 429


@pytest.mark.parametrize("method,path,body", [
    ("get", "/api/contributor/me", None),
    ("post", "/api/contributor/feedback", {"kind": "bug", "message": "x"}),
    ("post", "/api/contributor/reserve", {"lat": MUMBAI[0], "lon": MUMBAI[1], "acc_m": 5, "carrier": "vi", "network": "5g"}),
    ("post", "/api/contributor/results", {}),
])
def test_routes_need_a_contributor_token(client, method, path, body):
    call = lambda h: client.request(method, path, json=body, headers=h)  # noqa: E731
    assert call({}).status_code == 401
    assert call({"Authorization": "Bearer ifc1_" + "x" * 43}).status_code == 401
    _, key = survey.create_device("razr-a")
    assert call({"Authorization": f"Bearer {key}"}).status_code == 401  # a survey robot key is not a contributor


def test_contributor_tokens_do_not_work_on_survey_routes(client):
    u = signup(client)
    assert client.get(f"/api/survey/targets?lat={MUMBAI[0]}&lon={MUMBAI[1]}", headers=u["h"]).status_code == 401
    assert client.post("/api/survey/heartbeat", json={"device_id": u["device_id"], "state": "IDLE"},
                       headers=u["h"]).status_code == 401
    assert client.post("/api/survey/results", json={}, headers=u["h"]).status_code == 401


def test_feedback_is_stored_encrypted(client):
    u = signup(client)
    assert client.post("/api/contributor/feedback", headers=u["h"],
                       json={"kind": "bug", "message": "crash on reserve screen"}).json() == {"ok": True}
    assert client.post("/api/contributor/feedback", headers=u["h"], json={"kind": "spam", "message": "x"}).status_code == 422
    assert client.post("/api/contributor/feedback", headers=u["h"], json={"kind": "bug", "message": ""}).status_code == 422
    assert b"crash on reserve screen" not in open(survey.db_path(), "rb").read()
    assert contributor.list_feedback()[0]["message"] == "crash on reserve screen"


# ---------------------------------------------------------------- reserve
def test_reserve_returns_a_hold_with_server_sid(client):
    u = signup(client)
    r = reserve(client, u).json()
    assert r["eligible"] is True and r["h3"] == CHILDREN[0]
    assert len(r["sid"]) == 16 and int(r["sid"], 16) >= 0 and r["reservation_id"]
    again = reserve(client, u).json()  # a retry returns the same hold
    assert again["reservation_id"] == r["reservation_id"] and again["sid"] == r["sid"]


@pytest.mark.parametrize("lat,lon", [(26.9124, 75.7873), (0.0, 0.0)])
def test_reserve_outside_the_programme_is_not_eligible(client, lat, lon):
    u = signup(client)
    r = reserve(client, u, lat=lat, lon=lon)
    assert r.status_code == 200 and r.json()["eligible"] is False


@pytest.mark.parametrize("city,lat,lon", [
    ("mumbai", *MUMBAI), ("delhi", 28.6139, 77.2090), ("hyderabad", 17.3850, 78.4867),
    ("kolkata", 22.5726, 88.3639), ("chennai", 13.0827, 80.2707), ("bengaluru", 12.9716, 77.5946),
])
def test_selected_city_must_match_fix(client, city, lat, lon):
    assert contributor.city_at(lat, lon) == city
    user = signup(client, city=city)
    assert reserve(client, user, lat=lat, lon=lon).json()["eligible"] is True
    wrong = signup(client)  # mumbai
    if city != "mumbai":
        assert reserve(client, wrong, lat=lat, lon=lon).json() == {"eligible": False, "reason": "wrong_city"}


def test_result_cannot_jump_to_another_city_and_relocation_does_not_help(client):
    # Reserve within Mumbai then claim a Bengaluru location in results.
    user = signup(client)
    res = reserve(client, user).json()
    assert res["eligible"]
    p = post_result(client, user, res, lat=12.9716, lon=77.5946)
    assert p.status_code == 422
    # A Mumbai account can never reserve Bengaluru cells, even if GPS is real.
    wrong = signup(client)
    r = reserve(client, wrong, lat=12.9716, lon=77.5946)
    assert r.json() == {"eligible": False, "reason": "wrong_city"}


def test_reserve_rejects_bad_input_and_poor_fixes(client):
    u = signup(client)
    assert reserve(client, u, carrier="bsnl").status_code == 422
    assert reserve(client, u, carrier="wifi", network="5g").status_code == 422
    assert reserve(client, u, carrier="airtel", network="wifi").status_code == 422
    assert reserve(client, u, network="4g").status_code == 422
    assert reserve(client, u, acc=500).json()["eligible"] is False


def test_one_hold_per_child_and_carrier(client):
    a, b = signup(client), signup(client)
    assert reserve(client, a).json()["eligible"]
    assert reserve(client, b).json()["eligible"] is False                  # held by a
    assert reserve(client, b, carrier="jio").json()["eligible"] is True     # other carrier is free


def test_four_distinct_children_per_parent_across_carriers(client):
    users = [signup(client) for _ in range(6)]
    for i in range(4):
        assert reserve(client, users[i], CHILDREN[i], carrier=["vi", "jio", "airtel", "vi"][i]).json()["eligible"]
    assert reserve(client, users[4], CHILDREN[4], carrier="airtel").json()["eligible"] is False  # 5th child
    assert reserve(client, users[5], CHILDREN[0], carrier="airtel").json()["eligible"] is True   # same child, new carrier


def test_expired_holds_free_the_slot(client, monkeypatch):
    a, b = signup(client), signup(client)
    assert reserve(client, a).json()["eligible"]
    real = survey.now_ms
    monkeypatch.setattr(survey, "now_ms", lambda: real() + contributor.HOLD_MS + 1000)
    assert reserve(client, b).json()["eligible"]


def test_global_ceiling_counts_credits_and_holds(client, monkeypatch):
    monkeypatch.setattr(contributor, "CEILING_PAISE", 400)  # room for two 5G credits
    users = [signup(client) for _ in range(3)]
    assert reserve(client, users[0], CHILDREN[0]).json()["eligible"]
    assert reserve(client, users[1], CHILDREN[1]).json()["eligible"]
    assert reserve(client, users[2], CHILDREN[2]).json()["eligible"] is False


def seed_earnings(u, paise):
    """Book a large past credit directly, instead of running thousands of tests."""
    cid = sql("SELECT id FROM contributors WHERE device_id=?", (u["device_id"],))[0]["id"]
    sql("INSERT INTO contributor_credits (h3, carrier, parent, contributor_id, reservation_id, test_uuid, paise, created_at) "
        "VALUES (?, 'jio', 'seed', ?, ?, ?, ?, 1)", (f"seed-{cid}", cid, f"seed-r-{cid}", f"seed-t-{cid}", paise))
    sql("UPDATE contributors SET earned_paise = earned_paise + ? WHERE id=?", (paise, cid))


@pytest.mark.parametrize("already", [200_000, 500_000, 10_000_000])  # Rs 2,000, Rs 5,000, Rs 1,00,000
def test_earning_continues_past_the_old_limits(client, already):
    u = signup(client)
    seed_earnings(u, already)
    r = client.get("/api/contributor/spots", headers=u["h"],
                   params={"lat": MUMBAI[0], "lon": MUMBAI[1], "carrier": "vi"}).json()
    assert any(c["state"] == "open" for c in r["cells"])
    res = reserve(client, u, CHILDREN[0]).json()
    assert res["eligible"], res
    out = post_result(client, u, res).json()
    assert (out["credited_paise"], out["earned_paise"]) == (200, already + 200)
    problems, totals = contributor.reconcile()
    assert not any("ceiling" in p for p in problems)
    assert totals["credited_paise"] == already + 200
    assert totals["ceiling_paise"] is None and totals["remaining_paise"] is None


def test_reconcile_reports_an_explicit_cap(client, monkeypatch):
    seed_earnings(signup(client), 500)
    monkeypatch.setattr(contributor, "CEILING_PAISE", 400)
    problems, totals = contributor.reconcile()
    assert "total credited 500 > ceiling 400" in problems
    assert (totals["ceiling_paise"], totals["remaining_paise"]) == (400, -100)


@pytest.mark.parametrize("paise", [True, 1.0, "100", 0, -1, 2**53])
def test_record_payout_takes_only_safe_positive_integers(client, paise):
    u = signup(client)
    seed_earnings(u, 600_000)
    with pytest.raises(ValueError, match="whole number"):
        contributor.record_payout(u["device_id"], paise, "UTR-SAFE-0001")
    assert not sql("SELECT 1 FROM contributor_payouts")


def test_record_payout_above_the_old_limit_but_never_above_the_balance(client):
    u = signup(client)
    seed_earnings(u, 600_000)
    with pytest.raises(ValueError, match="only 600000 paise"):
        contributor.record_payout(u["device_id"], 600_001, "UTR-LARGE-0001")
    contributor.record_payout(u["device_id"], 600_000, "UTR-LARGE-0001")
    assert contributor.payouts_due() == []


def test_concurrent_reservations_never_exceed_the_ceiling(client, monkeypatch):
    import concurrent.futures as cf
    monkeypatch.setattr(contributor, "CEILING_PAISE", 600)  # three 5G credits
    # Each test user now signs up and signs in through the same test IP.
    monkeypatch.setattr(contributor, 'IP_BURST', 24)
    users = [signup(client) for _ in range(12)]
    parents = [h3.latlng_to_cell(MUMBAI[0] + 0.01 * i, MUMBAI[1], 9) for i in range(12)]
    cells = [sorted(h3.cell_to_children(p, 11))[0] for p in parents]
    with cf.ThreadPoolExecutor(12) as ex:
        out = list(ex.map(lambda i: reserve(client, users[i], cells[i]).json()["eligible"], range(12)))
    assert sum(out) == 3


# ---------------------------------------------------------------- results / credits
def test_verified_5g_result_credits_200_paise_once(client):
    u = signup(client)
    res = reserve(client, u).json()
    body = result_body(u, res)
    r = post_body(client, u, body)
    assert r.status_code == 200, r.text
    assert r.json() == {"credited_paise": 200, "earned_paise": 200, "duplicate": False}
    again = post_body(client, u, body)
    assert again.json() == {"credited_paise": 200, "earned_paise": 200, "duplicate": True}
    me = client.get("/api/contributor/me", headers=u["h"]).json()
    assert me["earned_paise"] == 200 and me["accepted"] == 1
    row = sql("SELECT * FROM survey_results")[0]
    assert row["device_id"] == u["device_id"] and row["verified"] == 1 and row["sid"] == res["sid"]
    assert sql("SELECT status FROM coverage_cells WHERE h3=? AND carrier='vi'", (res["h3"],))[0]["status"] == "tested"
    # the cell/carrier is now done for everyone
    assert reserve(client, signup(client)).json()["eligible"] is False


def test_results_need_verified_receipts_for_the_reservation_sid(client):
    u = signup(client)
    res = reserve(client, u).json()
    assert post_result(client, u, res, receipts=None).status_code == 422
    other_sid = "fedcba9876543210"
    t0 = int(time.time() * 1000) + 800
    assert post_result(client, u, res, sid=other_sid, receipts=receipts(t0, other_sid)).status_code == 403
    assert post_result(client, u, res, receipts=receipts(t0, res["sid"], key="z" * 64)).status_code == 403
    assert post_result(client, u, res, down_mbps=900.0).status_code == 403  # inflated claim
    assert sql("SELECT COUNT(*) AS n FROM contributor_credits")[0]["n"] == 0


def test_results_need_the_reserved_cell_carrier_and_own_reservation(client):
    a, b = signup(client), signup(client)
    res = reserve(client, a).json()
    assert post_result(client, b, res).status_code in (403, 404)                       # someone else's hold
    assert post_result(client, a, res, h3=CHILDREN[1]).status_code == 422             # other cell
    r = post_result(client, a, res, asn=JIO, carrier_claimed="jio")                    # network was Jio, hold was Vi
    assert r.status_code == 422
    assert post_result(client, a, res, device_id="c-0000000000000000").status_code == 403
    assert post_result(client, a, res, reservation_id="r" * 32).status_code == 404


def test_receipts_cannot_be_replayed_across_reservations(client):
    u = signup(client)
    res = reserve(client, u).json()
    body = result_body(u, res)
    assert post_body(client, u, body).json()["credited_paise"] == 200
    res2 = reserve(client, u, CHILDREN[1]).json()
    lat2, lon2 = h3.cell_to_latlng(res2["h3"])
    replay = dict(body, test_uuid=str(uuid.uuid4()), reservation_id=res2["reservation_id"], h3=res2["h3"], lat=lat2, lon=lon2)
    assert post_body(client, u, replay).status_code == 403
    second = dict(body, test_uuid=str(uuid.uuid4()))  # a second test on a used reservation
    assert post_body(client, u, second).status_code in (403, 409)
    assert client.get("/api/contributor/me", headers=u["h"]).json()["earned_paise"] == 200


def test_test_must_start_inside_the_hold(client):
    u = signup(client)
    res = reserve(client, u).json()
    t0 = int(time.time() * 1000) - 3_600_000
    assert post_result(client, u, res, started_at=t0, ended_at=t0 + 9000,
                       receipts=receipts(t0 + 300, res["sid"])).status_code == 422


def test_late_upload_after_hold_expiry_still_credits_if_free(client, monkeypatch):
    u = signup(client)
    res = reserve(client, u).json()
    body = result_body(u, res)
    real = survey.now_ms
    monkeypatch.setattr(survey, "now_ms", lambda: real() + contributor.HOLD_MS + 60_000)
    r = post_body(client, u, body)
    assert r.status_code == 200 and r.json()["credited_paise"] == 200


def test_late_upload_loses_to_someone_who_took_the_slot(client, monkeypatch):
    a, b = signup(client), signup(client)
    res_a = reserve(client, a).json()
    body = result_body(a, res_a)
    real = survey.now_ms
    monkeypatch.setattr(survey, "now_ms", lambda: real() + contributor.HOLD_MS + 60_000)
    res_b = reserve(client, b).json()
    assert res_b["eligible"]
    late = real() + contributor.HOLD_MS + 61_000
    rb = post_body(client, b, result_body(b, res_b, t0=late))
    assert rb.status_code == 200 and rb.json()["credited_paise"] == 200, rb.text
    r = post_body(client, a, body)
    assert r.status_code == 200 and r.json()["credited_paise"] == 0  # stored, not paid
    total = sql("SELECT COUNT(*) AS n FROM contributor_credits WHERE h3=? AND carrier='vi'", (res_a["h3"],))[0]["n"]
    assert total <= 1


def test_ceiling_is_hard_at_credit_time(client, monkeypatch):
    u = signup(client)
    res1 = reserve(client, u, CHILDREN[0]).json()
    res2 = reserve(client, signup(client), CHILDREN[1]).json()
    assert res1["eligible"] and res2["eligible"]
    monkeypatch.setattr(contributor, "CEILING_PAISE", 0)  # budget cut after the hold
    r = post_result(client, u, res1)
    assert r.status_code == 200 and r.json()["credited_paise"] == 0


# ---------------------------------------------------------------- CLI: revoke / erase / payouts
def test_revoke_invalidates_sessions_and_blocks_login(client):
    u = signup(client)
    assert contributor._cli(["revoke", u["device_id"]]) == 0
    assert client.get("/api/contributor/me", headers=u["h"]).status_code == 401
    assert client.post("/api/contributor/login", json={"phone": u["phone"], "password": PASSWORD}).status_code == 403


def test_erase_removes_identity_and_contributions_but_keeps_earnings(client, capsys):
    u = signup(client)
    earn(client, u, CHILDREN[0])
    earn(client, u, CHILDREN[0], carrier="wifi")
    client.post("/api/contributor/feedback", headers=u["h"], json={"kind": "feedback", "message": "nice app"})
    assert contributor._cli(["erase", u["device_id"]]) != 0  # needs --yes
    assert contributor._cli(["erase", u["device_id"], "--yes"]) == 0
    row = sql("SELECT * FROM contributors WHERE device_id=?", (u["device_id"],))[0]
    for col in ("phone_idx", "name_enc", "phone_enc", "upi_enc", "address_enc", "aadhaar_enc", "pw_hash"):
        assert row[col] is None, col
    assert row["status"] == "erased" and row["earned_paise"] == 700
    assert sql("SELECT COUNT(*) AS n FROM contributor_sessions")[0]["n"] == 0
    assert sql("SELECT COUNT(*) AS n FROM survey_results WHERE device_id=?", (u["device_id"],))[0]["n"] == 0
    assert sql("SELECT COUNT(*) AS n FROM contributor_feedback")[0]["n"] == 0
    assert sql("SELECT lat FROM contributor_reservations")[0]["lat"] is None
    assert sql("SELECT COUNT(*) AS n FROM contributor_wifi_results")[0]["n"] == 0
    assert sql("SELECT SUM(paise) AS s FROM contributor_credits")[0]["s"] == 700  # the cells stay paid for
    assert client.get("/api/contributor/me", headers=u["h"]).status_code == 401
    assert client.post("/api/contributor/login", json={"phone": u["phone"], "password": PASSWORD}).status_code == 401
    # the phone can sign up again as a new contributor
    reapplied = client.post("/api/contributor/signup", json=signup_body(phone=u["phone"]))
    assert reapplied.status_code == 202 and reapplied.json()['status'] == 'pending'
    assert contributor._cli(["reconcile"]) == 0


def test_payout_cli_records_and_reconciles(client, capsys):
    u = signup(client)
    earn(client, u, CHILDREN[0])                     # 5G Vi: 200
    earn(client, u, CHILDREN[0], carrier="wifi")     # Wi-Fi: 500
    capsys.readouterr()
    assert contributor._cli(["payouts-due"]) == 0
    out = capsys.readouterr().out
    assert u["device_id"] in out and "700" in out and "test.person@okbank" not in out  # UPI masked by default
    assert contributor._cli(["payouts-due", "--reveal"]) == 0
    assert "test.person@okbank" in capsys.readouterr().out
    assert contributor._cli(["record-payout", u["device_id"], "1500", "UTR-TEST-0001"]) != 0   # more than due
    assert contributor._cli(["record-payout", u["device_id"], "300", "UTR-TEST-0001"]) == 0
    assert contributor._cli(["record-payout", u["device_id"], "400", "UTR-TEST-0001"]) != 0    # reference reused
    assert contributor._cli(["record-payout", u["device_id"], "400", "UTR-TEST-0002"]) == 0
    assert contributor._cli(["record-payout", u["device_id"], "1", "UTR-TEST-0003"]) != 0      # nothing due
    assert contributor._cli(["reconcile"]) == 0
    with survey.db() as c:  # tamper: an earned total that no credit backs
        c.execute("UPDATE contributors SET earned_paise = earned_paise + 200")
    assert contributor._cli(["reconcile"]) == 1


def test_credits_table_enforces_one_credit_per_child_carrier():
    with contributor.db() as c:
        c.execute("SELECT 1 FROM contributor_credits")
        c.execute("INSERT INTO contributor_credits (h3, carrier, parent, contributor_id, reservation_id, test_uuid, paise, "
                  "created_at) VALUES ('a','vi','p',1,'r1','t1',500,0)")
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO contributor_credits (h3, carrier, parent, contributor_id, reservation_id, test_uuid, "
                      "paise, created_at) VALUES ('a','vi','p',2,'r2','t2',500,0)")


# ---------------------------------------------------------------- 5G only / Wi-Fi
def test_mobile_results_must_be_5g(client):
    u = signup(client)
    res = reserve(client, u).json()
    assert post_result(client, u, res, signal={"rat": "LTE"}).status_code == 422
    assert post_result(client, u, res, signal=None).status_code == 422
    assert post_result(client, u, res, carrier_claimed="wifi").status_code == 422
    assert post_result(client, u, res).json()["credited_paise"] == 200


def test_wifi_result_credits_500_and_stays_off_the_cellular_map(client):
    u = signup(client)
    res = reserve(client, u, carrier="wifi").json()
    assert res["eligible"]
    sig = {"rat": "WIFI", "rssi": -50, "ssid": "CafeNet", "BSSID": "aa:bb:cc:dd:ee:ff", "password": "hunter2hunter2",
           "wifi": {"SSID": "CafeNet", "psk": "x", "freq_mhz": 2412}}
    r = post_result(client, u, res, **wifi_over(signal=sig))
    assert r.status_code == 200, r.text
    assert r.json() == {"credited_paise": 500, "earned_paise": 500, "duplicate": False}
    assert sql("SELECT COUNT(*) AS n FROM survey_results")[0]["n"] == 0
    assert sql("SELECT COUNT(*) AS n FROM coverage_cells")[0]["n"] == 0
    row = sql("SELECT * FROM contributor_wifi_results")[0]
    assert row["verified"] == 1 and row["h3"] == res["h3"] and row["sid"] == res["sid"]
    assert "rssi" in row["signal_json"] and "freq_mhz" in row["signal_json"]
    raw = open(survey.db_path(), "rb").read()
    for secret in (b"CafeNet", b"aa:bb:cc", b"hunter2", b"ssid", b"SSID", b"psk"):
        assert secret not in raw, secret
    assert client.get("/api/contributor/me", headers=u["h"]).json()["accepted"] == 1
    # one Wi-Fi credit per cell; 5G for the same cell is a separate key
    assert reserve(client, signup(client), carrier="wifi").json()["eligible"] is False
    assert reserve(client, signup(client), carrier="jio").json()["eligible"] is True


def test_wifi_results_need_wifi_evidence(client):
    u = signup(client)
    res = reserve(client, u, carrier="wifi").json()
    assert post_result(client, u, res, **wifi_over(signal={"rat": "NR"})).status_code == 422
    assert post_result(client, u, res, **wifi_over(carrier_claimed="vi")).status_code == 422
    assert post_result(client, u, res, **wifi_over(asn=VI)).status_code == 422       # a mobile-only network
    assert post_result(client, u, res, **wifi_over(asn=None)).status_code == 503       # network unknown: retry later
    assert post_result(client, u, res, **wifi_over(receipts=None)).status_code == 422
    assert post_result(client, u, res, **wifi_over(down_mbps=900.0)).status_code == 403
    assert post_result(client, u, res, **wifi_over()).json()["credited_paise"] == 500


def test_wifi_and_5g_share_the_ceiling(client, monkeypatch):
    monkeypatch.setattr(contributor, "CEILING_PAISE", 700)
    a, b, c = signup(client), signup(client), signup(client)
    assert reserve(client, a, CHILDREN[0], carrier="wifi").json()["eligible"]   # 500 held
    assert reserve(client, b, CHILDREN[1]).json()["eligible"]                   # +200 = 700
    assert reserve(client, c, CHILDREN[2]).json()["eligible"] is False
    assert reserve(client, c, CHILDREN[2], carrier="wifi").json()["eligible"] is False


def test_wifi_counts_toward_the_four_children_per_parent(client):
    users = [signup(client) for _ in range(5)]
    for i in range(4):
        assert reserve(client, users[i], CHILDREN[i], carrier="wifi" if i % 2 else "vi").json()["eligible"]
    assert reserve(client, users[4], CHILDREN[4], carrier="wifi").json()["eligible"] is False


def test_wifi_is_eligible_where_the_cellular_map_is_already_tested(client):
    with contributor.db() as c:
        c.execute("INSERT INTO coverage_cells (h3, carrier, status, n) VALUES (?, 'vi', 'tested', 1)", (CHILDREN[0],))
    u = signup(client)
    assert reserve(client, u).json()["eligible"] is False
    assert reserve(client, u, carrier="wifi").json()["eligible"] is True


def test_result_carrier_comes_from_the_server_not_the_phone(client, monkeypatch):
    """The Razr bug: the app can't know its ASN and sends null. The server looks the network up itself."""
    from app import main as main_mod
    u = signup(client)
    res = reserve(client, u).json()
    seen_ips = []
    monkeypatch.setattr(main_mod, "ip_asn", lambda ip: seen_ips.append(ip) or VI)
    r = client.post("/api/contributor/results", headers=u["h"], json=result_body(u, res, asn=None))
    assert r.status_code == 200, r.text
    assert r.json()["credited_paise"] == 200 and seen_ips


def test_client_claimed_asn_is_ignored(client, monkeypatch):
    from app import main as main_mod
    u = signup(client)
    res = reserve(client, u).json()
    monkeypatch.setattr(main_mod, "ip_asn", lambda ip: 45609)  # really on Airtel, claims Vi (body and header)
    r = client.post("/api/contributor/results", headers={**u["h"], "x-visitor-asn": str(VI)},
                    json=result_body(u, res, asn=VI))
    assert r.status_code == 422 and "reserved carrier" in r.text


def test_result_without_a_known_network_is_retryable(client):
    u = signup(client)
    res = reserve(client, u).json()
    r = client.post("/api/contributor/results", headers=u["h"], json=result_body(u, res, asn=None))
    assert r.status_code == 503


# ---------------------------------------------------------------- profile, map spots, Wi-Fi venues
def test_me_shows_only_masked_phone_and_upi(client):
    u = signup(client)
    me = client.get("/api/contributor/me", headers=u["h"]).json()
    assert u["phone"] not in str(me) and "test.person@okbank" not in str(me)
    assert me["phone_masked"].endswith(u["phone"][-4:]) and me["upi_masked"] == "te***@okbank"


def spots(client, user, lat=None, lon=None, carrier="vi"):
    lat = MUMBAI[0] if lat is None else lat
    lon = MUMBAI[1] if lon is None else lon
    return client.get(f"/api/contributor/spots?lat={lat}&lon={lon}&carrier={carrier}", headers=user["h"])


def states(client, user, carrier="vi"):
    r = spots(client, user, carrier=carrier)
    assert r.status_code == 200, r.text
    return {c["h3"]: c["state"] for c in r.json()["cells"]}


def test_spots_need_a_token_and_a_known_carrier(client):
    assert client.get(f"/api/contributor/spots?lat={MUMBAI[0]}&lon={MUMBAI[1]}&carrier=vi").status_code == 401
    u = signup(client)
    assert spots(client, u, carrier="wifi").status_code == 422
    assert spots(client, u, lat=91).status_code == 422


def test_spots_list_nearby_cells_with_geometry(client):
    u = signup(client)
    cells = spots(client, u).json()["cells"]
    assert 60 <= len(cells) <= contributor.SPOTS_MAX
    first = cells[0]
    assert first["h3"] == h3.latlng_to_cell(*MUMBAI, 11) and first["state"] == "open"
    assert len(first["boundary"]) == 6 and all(len(p) == 2 for p in first["boundary"])
    for c in cells:
        assert h3.get_resolution(c["h3"]) == 11
        assert contributor.haversine_m(MUMBAI[0], MUMBAI[1], c["lat"], c["lon"]) <= contributor.SPOTS_RADIUS_M
        assert set(c) == {"h3", "lat", "lon", "boundary", "state"}


@pytest.mark.parametrize("lat,lon", [(12.9716, 77.5946), (26.9, 75.8), (0, 0)])
def test_spots_are_empty_outside_the_account_city(client, lat, lon):
    u = signup(client)  # mumbai account
    assert spots(client, u, lat=lat, lon=lon).json() == {"cells": []}


def test_spot_states_follow_credits_holds_and_carrier(client):
    a, b = signup(client), signup(client)
    here = h3.latlng_to_cell(*MUMBAI, 11)
    earn(client, a, here)                                   # credited for vi
    assert states(client, b)[here] == "done"
    assert states(client, b, carrier="jio")[here] == "open"  # another carrier can still earn there
    other = h3.grid_ring(here, 1)[0]
    assert reserve(client, a, other).json()["eligible"]     # a's live hold
    assert states(client, a)[other] == "now"
    assert states(client, b)[other] == "done"
    with contributor.db() as c:
        c.execute("INSERT INTO coverage_cells (h3, carrier, status, n) VALUES (?, 'jio', 'tested', 1)", (here,))
    assert states(client, b, carrier="jio")[here] == "done"  # already on the coverage map


def test_full_area_reads_done_and_never_names_the_limit(client):
    users = [signup(client) for _ in range(5)]
    for i in range(contributor.MAX_CHILDREN_PER_PARENT):
        earn(client, users[i], CHILDREN[i])
    r = spots(client, users[4])
    st = {c["h3"]: c["state"] for c in r.json()["cells"]}
    in_parent = [c for c in st if h3.cell_to_parent(c, 9) == PARENT]
    assert in_parent and all(st[c] == "done" for c in in_parent)
    assert reserve(client, users[4], CHILDREN[4]).json()["eligible"] is False  # matches /reserve
    body = r.text.lower()
    for word in ("cap", "full", "limit", "parent", "area", "reason", "remaining"):
        assert word not in body, word
    # cells of a parent that still has room stay open
    outside = [c for c in st if h3.cell_to_parent(c, 9) != PARENT]
    assert outside and any(st[c] == "open" for c in outside)


def test_spots_are_all_done_when_the_budget_is_used_up(client, monkeypatch):
    u = signup(client)
    monkeypatch.setattr(contributor, "CEILING_PAISE", 100)
    assert set(states(client, u).values()) == {"done"}


def test_spots_are_rate_limited(client, monkeypatch):
    monkeypatch.setattr(contributor, "SPOTS_BURST", 2)
    u = signup(client)
    codes = [spots(client, u).status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes


def add_places(*rows):
    with contributor.db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS places (id TEXT PRIMARY KEY, name TEXT, kind TEXT, lat REAL, lon REAL, "
                  "qk TEXT, tags TEXT, cell TEXT, updated_at INTEGER, gone_at INTEGER)")
        for r in rows:
            c.execute("INSERT INTO places (id, name, kind, lat, lon, gone_at) VALUES (?,?,?,?,?,?)", r)


def offset(lat, lon, north_m=0.0, east_m=0.0):
    import math
    return lat + north_m / 111_320, lon + east_m / (111_320 * math.cos(math.radians(lat)))


def venue_setup():
    lat, lon = h3.cell_to_latlng(CHILDREN[0])
    add_places(("n1", "Blue Tokai", "cafe", *offset(lat, lon, 40), None),
               ("w2", "Third Wave", "cafe", *offset(lat, lon, 0, 20), None),
               ("n3", "Far Cafe", "cafe", *offset(lat, lon, 400), None),
               ("n4", "Gone Cafe", "cafe", *offset(lat, lon, 10), 123),
               ("w5", "Sea View Apartments", "apartments", *offset(lat, lon, 5), None),
               ("g6", None, "cafe", *offset(lat, lon, 8), None))
    return lat, lon


def test_venues_lists_named_public_places_nearby(client):
    u = signup(client)
    lat, lon = venue_setup()
    r = client.get(f"/api/contributor/venues?lat={lat}&lon={lon}", headers=u["h"])
    assert r.status_code == 200, r.text
    v = r.json()["venues"]
    assert [x["id"] for x in v] == ["w2", "n1"]           # nearest first; far, gone, homes and unnamed are left out
    assert v[0] == {"id": "w2", "name": "Third Wave", "kind": "cafe", "distance_m": 20}
    assert client.get(f"/api/contributor/venues?lat={lat}&lon={lon}").status_code == 401
    assert client.get(f"/api/contributor/venues?lat=0&lon=0", headers=u["h"]).json() == {"venues": []}


class _SiteReply:
    def __init__(self, features): self.features = features
    def raise_for_status(self): pass
    def json(self): return {"features": self.features}


def test_venues_without_the_places_table_ask_the_public_site(client, monkeypatch):
    """Production: the pilot DB has no places table, so venues come from the site's /api/places (cached)."""
    import httpx
    u = signup(client)
    lat, lon = MUMBAI
    calls = []
    contributor._site_cache.clear()
    feats = [{"geometry": {"coordinates": [lon + 0.0003, lat]}, "properties": {"id": "gCafe1", "name": "Third Wave", "kind": "cafe"}},
             {"geometry": {"coordinates": [lon, lat]}, "properties": {"id": "gNoName", "name": None, "kind": "place"}},
             {"geometry": {"coordinates": [lon + 0.0002, lat]}, "properties": {"id": "gHome", "name": "Flat 4", "kind": "apartments"}},
             {"geometry": {"coordinates": [lon + 0.05, lat]}, "properties": {"id": "gFar", "name": "Far", "kind": "cafe"}}]
    monkeypatch.setattr(httpx, "get", lambda url, **kw: calls.append(kw["params"]["bbox"]) or _SiteReply(feats))
    get = lambda: client.get(f"/api/contributor/venues?lat={lat}&lon={lon}", headers=u["h"])
    assert [v["id"] for v in get().json()["venues"]] == ["gCafe1"]
    assert [v["id"] for v in get().json()["venues"]] == ["gCafe1"] and len(calls) == 1  # second call is cached


def test_venues_are_empty_when_the_public_site_is_down(client, monkeypatch):
    import httpx
    u = signup(client)
    contributor._site_cache.clear()

    def down(url, **kw):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "get", down)
    assert client.get(f"/api/contributor/venues?lat={MUMBAI[0]}&lon={MUMBAI[1]}", headers=u["h"]).json() == {"venues": []}


def reserve_wifi(client, user, **venue):
    lat, lon = h3.cell_to_latlng(CHILDREN[0])
    return client.post("/api/contributor/reserve", headers=user["h"],
                       json={"lat": lat, "lon": lon, "acc_m": 8.0, "carrier": "wifi", "network": "wifi", **venue})


def test_wifi_venue_is_validated_and_stored_with_the_result(client):
    venue_setup()
    u = signup(client)
    assert reserve_wifi(client, u, place_id="n3").status_code == 422            # 400 m away
    assert reserve_wifi(client, u, place_id="n4").status_code == 422            # gone from OSM
    assert reserve_wifi(client, u, place_id="w5").status_code == 422            # a home
    assert reserve_wifi(client, u, place_id="nope").status_code == 422
    assert reserve_wifi(client, u, place_id="bad id!").status_code == 422
    assert reserve_wifi(client, u, place_id="n1", venue_name="X").status_code == 422
    res = reserve_wifi(client, u, place_id="n1")
    assert res.status_code == 200 and res.json()["eligible"], res.text
    assert sql("SELECT place_id FROM contributor_reservations")[0]["place_id"] == "n1"
    assert post_result(client, u, res.json(), **wifi_over(place_id="w2")).status_code == 422   # not the reserved venue
    r = post_result(client, u, res.json(), **wifi_over(place_id="n1"))
    assert r.status_code == 200 and r.json()["credited_paise"] == 500, r.text
    row = sql("SELECT place_id, venue_name FROM contributor_wifi_results")[0]
    assert row == {"place_id": "n1", "venue_name": None}


def test_unlisted_venue_name_is_short_plain_text(client):
    u = signup(client)
    assert reserve_wifi(client, u, venue_name="x" * 81).status_code == 422
    assert reserve_wifi(client, u, venue_name="   ").status_code == 422
    assert reserve_wifi(client, u, venue_name="Cafe\x00").status_code == 422
    res = reserve_wifi(client, u, venue_name="  Corner   Tea  Stall ")
    assert res.status_code == 200 and res.json()["eligible"]
    assert post_result(client, u, res.json(), **wifi_over()).status_code == 200
    assert sql("SELECT venue_name FROM contributor_wifi_results")[0]["venue_name"] == "Corner Tea Stall"


def test_venue_only_goes_with_wifi_and_is_optional(client):
    venue_setup()
    u = signup(client)
    assert reserve(client, u).status_code == 200
    lat, lon = h3.cell_to_latlng(CHILDREN[1])
    r = client.post("/api/contributor/reserve", headers=u["h"],
                    json={"lat": lat, "lon": lon, "acc_m": 8.0, "carrier": "vi", "network": "5g", "place_id": "n1"})
    assert r.status_code == 422
    # an older app sends no venue at reserve time but names it with the result: still validated
    res = reserve(client, signup(client), carrier="wifi").json()
    assert res["eligible"]


def test_result_may_name_the_venue_when_the_reservation_did_not(client):
    venue_setup()
    u = signup(client)
    res = reserve(client, u, carrier="wifi").json()
    assert post_result(client, u, res, **wifi_over(place_id="n3")).status_code == 422   # too far from the result
    r = post_result(client, u, res, **wifi_over(place_id="w2"))
    assert r.status_code == 200, r.text
    assert sql("SELECT place_id FROM contributor_wifi_results")[0]["place_id"] == "w2"


def test_venue_columns_are_added_to_an_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "old.db"))
    with survey.db() as c:
        c.executescript(contributor.SCHEMA)  # tables as first deployed, without the venue columns
        assert "place_id" not in {r["name"] for r in c.execute("PRAGMA table_info(contributor_wifi_results)")}
    with contributor.db() as c:
        for t in ("contributor_wifi_results", "contributor_reservations"):
            assert {"place_id", "venue_name"} <= {r["name"] for r in c.execute(f"PRAGMA table_info({t})")}
        contributor._migrate(c)  # idempotent


def test_erase_clears_the_venue_from_reservations(client):
    venue_setup()
    u = signup(client)
    assert reserve_wifi(client, u, place_id="n1").json()["eligible"]
    contributor.erase(u["device_id"])
    assert sql("SELECT place_id, venue_name, lat FROM contributor_reservations")[0] == {"place_id": None, "venue_name": None, "lat": None}


# ---------------------------------------------------------------- app-store reviewer account
LONDON = (51.5074, -0.1278)
REVIEW_TABLE = "contributor_review_tests"


def reviewer(client, **over):
    u = signup(client, **over)
    assert contributor._cli(["reviewer", u["device_id"], "on"]) == 0
    return u


def review_reserve(client, u, lat=LONDON[0], lon=LONDON[1], carrier="other", network="auto", acc=8.0, **venue):
    return client.post("/api/contributor/reserve", headers=u["h"],
                       json={"lat": lat, "lon": lon, "acc_m": acc, "carrier": carrier, "network": network, **venue})


def programme_rows():
    """Everything that pays, blocks a spot or reaches the maps."""
    return {t: sql(f"SELECT * FROM {t}") for t in ("contributor_credits", "contributor_reservations", "contributor_payouts",
                                                   "coverage_cells", "survey_results", "contributor_wifi_results")}


def test_reviewer_runs_every_test_abroad_without_leaving_programme_data(client):
    other = signup(client)
    earn(client, other, CHILDREN[0])
    before, people = programme_rows(), sql("SELECT device_id, earned_paise, paid_paise FROM contributors")
    u = reviewer(client)
    me = client.get("/api/contributor/me", headers=u["h"]).json()
    assert me["reviewer"] is True and me["accepted"] == 0

    # automatic test: any network, no Indian carrier (here a network the server cannot even look up)
    res = review_reserve(client, u, acc=400.0).json()  # an indoor fix is fine: nothing is mapped
    assert res["eligible"] and res["h3"] == survey.cell_of(*LONDON)
    assert review_reserve(client, u).json() == res  # a retry gets the same hold
    assert {c["state"] for c in spots(client, u, *LONDON, carrier="other").json()["cells"]} == {"now", "open"}
    body = result_body(u, res, asn=None, carrier_claimed="other", signal={"rat": "LTE"}, lat=LONDON[0], lon=LONDON[1])
    p = post_body(client, u, body)
    assert p.status_code == 200 and p.json() == {"credited_paise": 0, "earned_paise": 0, "duplicate": False}, p.text
    assert post_body(client, u, body).json() == {"credited_paise": 0, "earned_paise": 0, "duplicate": True}
    cells = {c["h3"]: c["state"] for c in spots(client, u, *LONDON, carrier="other").json()["cells"]}
    assert cells[res["h3"]] == "done" and set(cells.values()) == {"done", "open"}

    # venue Wi-Fi: the sample venue, and a typed one
    v = client.get("/api/contributor/venues", headers=u["h"], params={"lat": LONDON[0], "lon": LONDON[1]}).json()["venues"]
    assert len(v) == 1 and "review" in v[0]["name"].lower()
    for venue in ({"place_id": v[0]["id"]}, {"venue_name": "Corner Tea House"}):
        w = review_reserve(client, u, carrier="wifi", network="wifi", **venue).json()
        assert w["eligible"]
        p = post_body(client, u, result_body(u, w, **wifi_over(asn=None, lat=LONDON[0], lon=LONDON[1])))
        assert p.status_code == 200 and p.json()["credited_paise"] == 0, p.text

    assert client.get("/api/contributor/me", headers=u["h"]).json()["accepted"] == 3
    assert programme_rows() == before
    assert [r for r in sql("SELECT device_id, earned_paise, paid_paise FROM contributors")
            if r["device_id"] != u["device_id"]] == people
    assert u["device_id"] not in {d["device_id"] for d in contributor.payouts_due()}
    assert contributor.reconcile()[0] == []


def test_reviewer_never_takes_or_marks_a_spot_inside_a_city(client):
    u, other = reviewer(client), signup(client)
    at = h3.cell_to_latlng(CHILDREN[0])
    for carrier, network in (("other", "auto"), ("vi", "5g"), ("wifi", "wifi")):
        res = review_reserve(client, u, *at, carrier, network).json()
        assert res["eligible"]
        if carrier != "other":
            assert reserve(client, other, CHILDREN[0], carrier).json()["eligible"]
        p = post_body(client, u, result_body(u, res, carrier_claimed=carrier))
        assert p.status_code == 200 and p.json()["credited_paise"] == 0, p.text
    assert earn(client, other, CHILDREN[0])["credited_paise"] == 200
    # a cell that is already paid for stays testable for the reviewer
    assert review_reserve(client, u, *at, "vi", "5g").json()["eligible"]


def test_reviewer_results_still_need_genuine_receipts_and_their_own_hold(client):
    u, other = reviewer(client), signup(client)
    res = review_reserve(client, u).json()
    good = dict(asn=None, carrier_claimed="other", lat=LONDON[0], lon=LONDON[1])
    t0 = int(time.time() * 1000)
    for bad, code in ((dict(receipts=None), 422), (dict(receipts=receipts(t0 + 300, res["sid"], key="x" * 64)), 403),
                      (dict(sid="0" * 16), 403), (dict(down_mbps=5000.0), 403), (dict(h3=CHILDREN[0]), 422),
                      (dict(lat=0.0, lon=0.0), 422), (dict(device_id=other["device_id"]), 403),
                      (dict(carrier_claimed="wifi"), 422), (dict(t0=t0 - 3_600_000), 422)):
        assert post_result(client, u, res, **{**good, **bad}).status_code == code, bad
    assert post_result(client, other, res, carrier_claimed="vi", asn=VI).status_code == 404
    assert post_result(client, u, res, **good).status_code == 200
    assert post_result(client, u, res, **good).status_code == 409  # a hold is good for one test
    normal = reserve(client, other).json()
    assert post_result(client, u, normal).status_code == 404


def test_reviewer_is_still_rate_limited(client, monkeypatch):
    monkeypatch.setattr(contributor, "RESERVE_PER_MIN", 3)
    u = reviewer(client)
    assert [review_reserve(client, u).status_code for _ in range(4)] == [200, 200, 200, 429]


def test_normal_accounts_keep_every_restriction(client):
    u = signup(client)
    assert client.get("/api/contributor/me", headers=u["h"]).json()["reviewer"] is False
    assert review_reserve(client, u, carrier="vi", network="5g").json() == {"eligible": False, "reason": "outside_area"}
    assert review_reserve(client, u, carrier="wifi", network="wifi").json()["eligible"] is False
    assert review_reserve(client, u, *MUMBAI).status_code == 422  # 'other'/'auto' is for the reviewer only
    assert spots(client, u, *MUMBAI, carrier="other").status_code == 422
    assert spots(client, u, *LONDON).json() == {"cells": []}
    at = {"lat": LONDON[0], "lon": LONDON[1]}
    assert client.get("/api/contributor/venues", headers=u["h"], params=at).json() == {"venues": []}
    assert review_reserve(client, u, *MUMBAI, "wifi", "wifi", place_id=contributor.REVIEW_VENUE["id"]).status_code == 422
    res = reserve(client, u).json()
    assert post_result(client, u, res, carrier_claimed="other").status_code == 422
    assert post_result(client, u, res, lat=LONDON[0], lon=LONDON[1]).status_code == 422
    assert not sql(f"SELECT * FROM {REVIEW_TABLE}")


def test_reviewer_flag_cannot_be_set_by_a_client(client):
    u = signup(client, reviewer=True)
    assert client.post("/api/contributor/login",
                       json={"phone": u["phone"], "password": PASSWORD, "reviewer": 1}).status_code == 200
    for path in ("me", "reviewer", "config"):
        for method in ("post", "put", "patch"):
            r = getattr(client, method)(f"/api/contributor/{path}", headers=u["h"], json={"reviewer": True})
            assert r.status_code in (404, 405)
    client.post("/api/contributor/feedback", headers=u["h"], json={"kind": "bug", "message": "x", "reviewer": True})
    r = client.post("/api/contributor/reserve", headers={**u["h"], "X-Reviewer": "1"}, params={"reviewer": 1},
                    json={"lat": LONDON[0], "lon": LONDON[1], "acc_m": 5, "carrier": "vi", "network": "5g", "reviewer": True})
    assert r.json() == {"eligible": False, "reason": "outside_area"}
    assert client.get("/api/contributor/me", headers=u["h"], params={"reviewer": 1}).json()["reviewer"] is False
    assert sql("SELECT reviewer FROM contributors") == [{"reviewer": 0}]


def test_reviewer_cli(client, capsys):
    u, paid = signup(client), signup(client)
    earn(client, paid, CHILDREN[0])
    assert contributor._cli(["reviewer", paid["device_id"], "on"]) == 1  # a real contributor's account
    assert contributor._cli(["reviewer", "c-nobody", "on"]) == 1
    assert contributor._cli(["reviewer", u["device_id"]]) == 2
    assert contributor._cli(["reviewer", u["device_id"], "yes"]) == 2
    held = reserve(client, u, CHILDREN[1]).json()
    assert contributor._cli(["reviewer", u["device_id"], "on"]) == 0
    assert sql("SELECT status FROM contributor_reservations WHERE id=?", (held["reservation_id"],))[0]["status"] == "cancelled"
    capsys.readouterr()
    contributor._cli(["list"])
    flagged = [line for line in capsys.readouterr().out.splitlines() if line.endswith("\treviewer")]
    assert [line.split("\t")[0] for line in flagged] == [u["device_id"]]
    assert contributor._cli(["reviewer", u["device_id"], "off"]) == 0
    assert review_reserve(client, u).status_code == 422 and spots(client, u, *LONDON).json() == {"cells": []}


def test_erase_removes_review_tests(client):
    u = reviewer(client)
    assert review_reserve(client, u).json()["eligible"] and sql(f"SELECT * FROM {REVIEW_TABLE}")
    contributor.erase(u["device_id"])
    assert not sql(f"SELECT * FROM {REVIEW_TABLE}")


def test_reviewer_column_is_added_to_an_existing_database(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "old.db"))
    with survey.db() as c:  # contributors as first deployed, with a real person in it
        c.executescript(contributor.SCHEMA)
        assert "reviewer" not in {r["name"] for r in c.execute("PRAGMA table_info(contributors)")}
        c.execute(f"DROP TABLE {REVIEW_TABLE}")
        c.execute("INSERT INTO contributors (device_id, city, status, earned_paise) VALUES ('c-old', 'delhi', 'active', 1200)")
    assert sql("SELECT device_id, earned_paise, reviewer FROM contributors") == \
        [{"device_id": "c-old", "earned_paise": 1200, "reviewer": 0}]
    assert sql(f"SELECT * FROM {REVIEW_TABLE}") == []
    with contributor.db() as c:
        contributor._migrate(c)  # idempotent


# ---------------------------------------------------------------- review fixes: erasure races, locks, retries, edge trust
def erase_after_auth(client, u):
    """The account is erased after sign-in was checked but before the handler writes."""
    client.app.dependency_overrides[contributor.require_contributor] = lambda: row
    with contributor.db() as c:
        row = dict(c.execute("SELECT id, device_id, city, status, earned_paise, reviewer FROM contributors "
                             "WHERE device_id=?", (u["device_id"],)).fetchone())
    assert contributor.erase(u["device_id"]) is not None


def test_nothing_personal_is_stored_after_erasure(client):
    u = signup(client)
    erase_after_auth(client, u)
    assert client.post("/api/contributor/feedback", headers=u["h"], json={"kind": "bug", "message": "x"}).status_code == 403
    assert reserve(client, u).status_code == 403
    assert not sql("SELECT 1 FROM contributor_feedback") and not sql("SELECT 1 FROM contributor_reservations")


@pytest.mark.parametrize("carrier,over,table", [("vi", {}, "survey_results"),
                                                ("wifi", {"wifi": True}, "contributor_wifi_results")])
def test_result_racing_an_erasure_is_not_stored(client, monkeypatch, carrier, over, table):
    u = signup(client)
    res = reserve(client, u, carrier=carrier).json()
    real = survey.check_receipts

    def erase_midway(*a, **kw):  # runs after every early check and before the write
        ok = real(*a, **kw)
        contributor.erase(u["device_id"])
        return ok
    monkeypatch.setattr(survey, "check_receipts", erase_midway)
    r = post_result(client, u, res, **(wifi_over() if over else {}))
    assert r.status_code == 403
    assert not sql(f"SELECT 1 FROM {table}") and not sql("SELECT 1 FROM coverage_cells")


def test_airtel_broadband_counts_as_wifi(client):
    u = signup(client)
    res = reserve(client, u, carrier="wifi").json()
    assert post_result(client, u, res, **wifi_over(asn=AIRTEL)).json()["credited_paise"] == 500


def test_venue_lookup_does_not_hold_the_write_lock(client, monkeypatch):
    u = signup(client)
    seen = []

    def lookup(c, place_id, lat, lon):
        with contributor.db(immediate=True) as other:  # blocks, then fails, if reserve() still holds the lock
            other.execute("SELECT 1")
        seen.append(place_id)
    monkeypatch.setattr(contributor, "_check_venue", lookup)
    r = client.post("/api/contributor/reserve", headers=u["h"], json={
        "lat": MUMBAI[0], "lon": MUMBAI[1], "acc_m": 5, "carrier": "wifi", "network": "wifi", "place_id": "n1"})
    assert r.status_code == 200 and r.json()["eligible"] and seen == ["n1"]


def test_overlapping_wifi_retry_is_a_duplicate_not_an_error(client, monkeypatch):
    u = signup(client)
    res = reserve(client, u, carrier="wifi").json()
    body = wifi_over(test_uuid="0b9c5a52-6f0e-4aee-b962-0242ac120002")
    real, calls = contributor._store_wifi, []

    def twice(*a, **kw):  # a parallel upload of the same test commits first
        calls.append(real(*a, **kw))
        calls.append(real(*a, **kw))
        return calls[-1]
    monkeypatch.setattr(contributor, "_store_wifi", twice)
    r = post_result(client, u, res, **body)
    assert r.status_code == 200, r.text
    assert calls == [False, True] and r.json() == {"credited_paise": 500, "earned_paise": 500, "duplicate": True}


def test_login_limit_ignores_a_forged_forwarded_for(client, monkeypatch):
    monkeypatch.setattr(contributor, "IP_BURST", 3)
    codes = [client.post("/api/contributor/login", json={"phone": str(9100000000 + i), "password": PASSWORD},
                         headers={"x-forwarded-for": f"203.0.113.{i}, 198.51.100.7"}).status_code for i in range(5)]
    assert codes == [401] * 3 + [429] * 2  # only the hop our own proxy appended counts
