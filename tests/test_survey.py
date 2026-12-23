"""Survey API (app/survey.py) tests. Run: python -m pytest -q tests/test_survey.py

A minimal FastAPI app with only the survey router, on a throwaway SQLite file per test. No network.
"""
import hashlib
import hmac
import os
import sqlite3
import sys
import tempfile
import time
import uuid

import h3
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("IP_SALT", "test-salt-0123456789")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="isitfast-survey-"))

from app import survey  # noqa: E402
from app.geo import haversine_m  # noqa: E402

KEY = "k" * 64
SID = "0123456789abcdef"
LAT, LON = 12.92621, 77.62548
CELL = h3.latlng_to_cell(LAT, LON, 11)
CLAT, CLON = h3.cell_to_latlng(CELL)  # tests stand on the cell centre, so CELL is always the nearest
VI, AIRTEL, JIO = 38266, 45609, 55836

# The venue tables the survey reads (same columns as app.main.init_db).
VENUE_SCHEMA = """
CREATE TABLE places (id TEXT PRIMARY KEY, name TEXT, kind TEXT, lat REAL, lon REAL, qk TEXT, tags TEXT, cell TEXT,
  updated_at INTEGER, gone_at INTEGER);
CREATE TABLE tests (id INTEGER PRIMARY KEY AUTOINCREMENT, place_id TEXT NOT NULL, network TEXT NOT NULL, asn INTEGER,
  carrier TEXT, colo TEXT, down_mbps REAL, up_mbps REAL, ping_ms REAL, jitter_ms REAL, dist_m REAL, ip_hash TEXT,
  created_at INTEGER, verified INTEGER NOT NULL DEFAULT 0, acc_m INTEGER);
"""


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("RECEIPT_KEY", KEY)
    c = sqlite3.connect(str(tmp_path / "app.db"))
    c.executescript(VENUE_SCHEMA)
    c.close()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(survey.router)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def dev():
    device_id, key = survey.create_device("razr-a")
    return {"id": device_id, "h": {"Authorization": f"Bearer {key}"}}


def sql(q, args=()):
    with survey.db() as c:
        return [dict(r) for r in c.execute(q, args)]


def place_test(pid, lat, lon, carrier, network="cellular", down=40.0):
    with survey.db() as c:
        c.execute("INSERT OR IGNORE INTO places (id, name, kind, lat, lon) VALUES (?,?,?,?,?)", (pid, pid, "cafe", lat, lon))
        c.execute("INSERT INTO tests (place_id, network, carrier, down_mbps, up_mbps, ping_ms, created_at) VALUES (?,?,?,?,?,?,?)",
                  (pid, network, carrier, down, 8.0, 30.0, int(time.time()) - 86400))


def rc(d, b, t0, t1, rid, sid=SID, key=KEY):
    msg = f"{sid}|{d}|{b}|{t0}|{t1}|{rid}"
    return f"{msg}|{hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()[:32]}"


def receipts(t0, down_mbps=80.0, up_mbps=12.0, secs=4, sid=SID, key=KEY):
    """What the Worker signs for `secs` of download on 4 streams, then `secs` of upload on 3."""
    per = int(down_mbps * 1e6 / 8 * secs / 4)
    rs = [rc("d", per, t0 + k, t0 + secs * 1000 - k, f"{k:08x}", sid, key) for k in range(4)]
    tu = t0 + secs * 1000 + 200
    return rs + [rc("u", int(up_mbps * 1e6 / 8 * secs / 3), tu + k, tu + secs * 1000, f"{16 + k:08x}", sid, key) for k in range(3)]


def result(dev, **over):
    t0 = int(time.time() * 1000) - 60_000
    body = {
        "test_uuid": str(uuid.uuid4()), "device_id": dev["id"], "carrier_claimed": "vi", "sub_id": 2,
        "h3": CELL, "lat": CLAT, "lon": CLON, "acc_m": 6.0, "speed_mps": 1.2, "mode": "walk", "profile": "full",
        "started_at": t0, "ended_at": t0 + 9000, "down_mbps": 84.2, "up_mbps": 12.1, "ping_ms": 31.0, "jitter_ms": 4.2,
        "receipts": receipts(t0 + 300), "sid": SID, "asn_seen_by_client": VI,
        "signal": {"rat": "NR", "rsrp": -95, "rsrq": -11, "sinr": 12, "band": "n78", "pci": 123, "cell_id": "abc"},
        "switch_ms": 1400, "samples": [{"t": t0 + 1000, "lat": CLAT, "lon": CLON, "dir": "d", "mbps": 80.1}],
    }
    body.update(over)
    return body


def missing(client, dev, carriers="vi,airtel", r=50, lat=CLAT, lon=CLON):
    res = client.get("/api/survey/targets", params={"lat": lat, "lon": lon, "r": r, "carriers": carriers}, headers=dev["h"])
    assert res.status_code == 200, res.text
    return {c["h3"]: c["missing"] for c in res.json()["cells"]}


# ---------------------------------------------------------------- auth
@pytest.mark.parametrize("method,path,body", [
    ("get", f"/api/survey/targets?lat={LAT}&lon={LON}", None),
    ("post", "/api/survey/results", {}),
    ("post", "/api/survey/heartbeat", {"device_id": "razr-a", "state": "IDLE"}),
    ("post", "/api/survey/logs", {"device_id": "razr-a", "lines": []}),
])
def test_every_route_needs_a_device_key(client, dev, method, path, body):
    call = lambda h: client.request(method, path, json=body, headers=h)  # noqa: E731
    assert call({}).status_code == 401
    assert call({"Authorization": "Bearer " + "x" * 43}).status_code == 401
    assert call({"Authorization": dev["h"]["Authorization"].replace("Bearer", "Basic")}).status_code == 401
    assert call(dev["h"]).status_code != 401


def test_only_the_key_hash_is_stored_and_disabled_devices_are_refused(client, dev):
    key = dev["h"]["Authorization"].split()[1]
    row = sql("SELECT * FROM survey_devices")[0]
    assert row["key_sha256"] == hashlib.sha256(key.encode()).hexdigest() and key not in str(row)
    assert client.post("/api/survey/heartbeat", json={"device_id": "razr-a", "state": "IDLE"}, headers=dev["h"]).status_code == 200
    assert survey.set_device_enabled("razr-a", False)
    assert client.post("/api/survey/heartbeat", json={"device_id": "razr-a", "state": "IDLE"}, headers=dev["h"]).status_code == 401


def test_create_device_rejects_duplicates_and_bad_names(dev):
    with pytest.raises(ValueError):
        survey.create_device("razr-a")
    with pytest.raises(ValueError):
        survey.create_device("Bad Name!")


def test_a_key_cannot_post_as_another_device(client, dev):
    survey.create_device("oneplus-b")
    assert client.post("/api/survey/results", json=result(dev, device_id="oneplus-b"), headers=dev["h"]).status_code == 403
    assert client.post("/api/survey/heartbeat", json={"device_id": "oneplus-b", "state": "IDLE"}, headers=dev["h"]).status_code == 403
    assert client.post("/api/survey/logs", json={"device_id": "oneplus-b", "lines": ["x"]}, headers=dev["h"]).status_code == 403


def test_cli_create_device_prints_a_working_key(client, capsys):
    assert survey._cli(["create-device", "razr-b"]) == 0
    key = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("key: ")][0][5:]
    res = client.get(f"/api/survey/targets?lat={LAT}&lon={LON}", headers={"Authorization": f"Bearer {key}"})
    assert res.status_code == 200
    assert survey._cli(["create-device", "razr-b"]) == 1 and survey._cli(["nope"]) == 2


# ---------------------------------------------------------------- targets
def test_targets_are_the_cells_within_r_sorted_by_distance(client, dev):
    res = client.get("/api/survey/targets", params={"lat": LAT, "lon": LON, "r": 50, "carriers": "vi,airtel"}, headers=dev["h"])
    body = res.json()
    cells = body["cells"]
    assert abs(body["generated_at"] - time.time() * 1000) < 5000
    assert cells and cells[0]["h3"] == CELL
    assert [c["dist_m"] for c in cells] == sorted(c["dist_m"] for c in cells)
    for c in cells:
        assert h3.get_resolution(c["h3"]) == 11 and c["missing"] == ["vi", "airtel"]
        assert c["dist_m"] <= 50 and abs(haversine_m(LAT, LON, c["lat"], c["lon"]) - c["dist_m"]) < 0.2
    # exactly the res-11 cells whose centre is within 50 m: none missed, none extra
    want = {x for x in h3.grid_disk(CELL, 5) if haversine_m(LAT, LON, *h3.cell_to_latlng(x)) <= 50}
    assert {c["h3"] for c in cells} == want


def test_targets_radius_and_carrier_params(client, dev):
    assert len(missing(client, dev, r=100)) > len(missing(client, dev, r=50)) >= 1
    assert missing(client, dev, r=5, carriers="jio") == {CELL: ["jio"]}
    res = client.get(f"/api/survey/targets?lat={CLAT}&lon={CLON}", headers=dev["h"])  # defaults: r=50, every carrier
    assert res.json()["cells"][0]["missing"] == ["airtel", "jio", "vi"]
    for bad in ("r=101", "r=0", "carriers=bsnl", "lat=91"):
        q = f"lat={CLAT}&lon={CLON}&{bad}" if not bad.startswith("lat") else f"{bad}&lon={CLON}"
        assert client.get(f"/api/survey/targets?{q}", headers=dev["h"]).status_code == 422, bad


def test_community_mobile_test_marks_its_cell_for_that_carrier_only(client, dev):
    other = next(x for x in h3.grid_ring(CELL, 1))
    olat, olon = h3.cell_to_latlng(other)
    place_test("n1", CLAT + 0.00003, CLON, "Vi")                     # mobile Vi test at a place inside CELL
    place_test("n2", olat, olon, "Airtel", network="wifi")           # WiFi test: not mobile coverage
    place_test("n3", olat, olon, "BSNL")                             # not a surveyed carrier
    got = missing(client, dev, carriers="vi,airtel,jio", r=100)
    assert got[CELL] == ["airtel", "jio"]
    assert got[other] == ["vi", "airtel", "jio"]
    assert all(m == ["vi", "airtel", "jio"] for cell, m in got.items() if cell != CELL)
    assert sql("SELECT COUNT(*) n FROM coverage_cells")[0]["n"] == 0  # the lazy check reads, it doesn't write


def test_seed_maps_community_tests_into_coverage_cells(client, dev):
    place_test("n1", CLAT + 0.00003, CLON, "Vi", down=40)
    place_test("n1", CLAT + 0.00003, CLON, "Vi", down=95)
    place_test("n4", CLAT - 0.00003, CLON, "Vi", down=60)            # a second place in the same cell
    place_test("n1", CLAT + 0.00003, CLON, "Jio", down=20)
    place_test("n2", CLAT, CLON, "Airtel", network="wifi")
    assert survey.seed_community_coverage() == 2
    assert survey.seed_community_coverage() == 2                     # idempotent
    rows = {r["carrier"]: r for r in sql("SELECT * FROM coverage_cells")}
    assert set(rows) == {"vi", "jio"}
    vi = rows["vi"]
    assert (vi["h3"], vi["status"], vi["source"], vi["best_down"], vi["n"]) == (CELL, "tested", "community", 95, 3)
    assert vi["first_ts"] > 1_500_000_000_000                        # milliseconds
    with survey.db() as c:                                           # coverage_cells alone is enough for /targets
        c.execute("DELETE FROM tests")
    assert missing(client, dev, carriers="vi,airtel,jio")[CELL] == ["airtel"]


def test_seed_and_targets_work_without_the_venue_tables(client, dev):
    with survey.db() as c:
        c.executescript("DROP TABLE tests; DROP TABLE places;")
    assert survey.seed_community_coverage() == 0
    assert missing(client, dev)[CELL] == ["vi", "airtel"]


# ---------------------------------------------------------------- results
def test_result_is_stored_verified_and_marks_the_cell(client, dev):
    body = result(dev)
    res = client.post("/api/survey/results", json=body, headers=dev["h"])
    assert res.status_code == 200, res.text
    assert res.json() == {"ok": True, "verified": True, "carrier": "vi", "h3": CELL, "duplicate": False}
    row = sql("SELECT * FROM survey_results")[0]
    assert (row["carrier"], row["carrier_claimed"], row["carrier_source"], row["carrier_mismatch"]) == ("vi", "vi", "client_asn", 0)
    assert (row["device_id"], row["verified"], row["down_mbps"], row["switch_ms"]) == ("razr-a", 1, 84.2, 1400)
    assert '"band":"n78"' in row["signal_json"] and '"mbps":80.1' in row["samples_json"]
    cov = sql("SELECT * FROM coverage_cells")
    assert len(cov) == 1 and (cov[0]["h3"], cov[0]["carrier"], cov[0]["status"], cov[0]["source"], cov[0]["n"]) == (CELL, "vi", "tested", "survey", 1)
    assert missing(client, dev)[CELL] == ["airtel"]


def test_results_are_idempotent_by_test_uuid(client, dev):
    body = result(dev)
    assert client.post("/api/survey/results", json=body, headers=dev["h"]).json()["duplicate"] is False
    again = client.post("/api/survey/results", json={**body, "down_mbps": 1.0}, headers=dev["h"])
    assert again.status_code == 200
    assert again.json() == {"ok": True, "verified": True, "carrier": "vi", "h3": CELL, "duplicate": True}
    assert sql("SELECT COUNT(*) n, MAX(down_mbps) d FROM survey_results")[0] == {"n": 1, "d": 84.2}
    assert sql("SELECT n FROM coverage_cells")[0]["n"] == 1


def test_coverage_keeps_the_best_speeds(client, dev):
    for i, (down, up, ping) in enumerate([(50, 9, 40), (90, 5, 25), (20, 12, 60)]):
        sid = f"{i:016x}"
        t0 = int(time.time() * 1000) - 60_000
        body = result(dev, down_mbps=down, up_mbps=up, ping_ms=ping, sid=sid, started_at=t0, ended_at=t0 + 9000,
                      receipts=receipts(t0 + 300, down, up, sid=sid))
        assert client.post("/api/survey/results", json=body, headers=dev["h"]).status_code == 200
    cov = sql("SELECT best_down, best_up, ping_ms, n FROM coverage_cells")
    assert cov == [{"best_down": 90, "best_up": 12, "ping_ms": 25, "n": 3}]


def test_survey_result_upgrades_a_community_cell(client, dev):
    place_test("n1", CLAT, CLON, "Vi", down=300)
    survey.seed_community_coverage()
    assert client.post("/api/survey/results", json=result(dev), headers=dev["h"]).status_code == 200
    survey.seed_community_coverage()  # a later seed leaves survey rows alone
    assert sql("SELECT source, best_down, n FROM coverage_cells") == [{"source": "survey", "best_down": 300, "n": 2}]


def test_carrier_mismatch_is_stored_under_the_asn_carrier(client, dev):
    res = client.post("/api/survey/results", json=result(dev, carrier_claimed="vi", asn_seen_by_client=AIRTEL), headers=dev["h"])
    assert res.status_code == 200 and res.json()["carrier"] == "airtel"
    row = sql("SELECT carrier, carrier_claimed, carrier_mismatch, carrier_source FROM survey_results")[0]
    assert row == {"carrier": "airtel", "carrier_claimed": "vi", "carrier_mismatch": 1, "carrier_source": "client_asn"}
    assert sql("SELECT carrier FROM coverage_cells") == [{"carrier": "airtel"}]
    assert missing(client, dev)[CELL] == ["vi"]  # the claimed carrier is still untested here


@pytest.mark.parametrize("asn", [None, 9829, 13335])
def test_unknown_or_missing_asn_is_refused(client, dev, asn):
    res = client.post("/api/survey/results", json=result(dev, asn_seen_by_client=asn), headers=dev["h"])
    assert res.status_code == 422
    assert sql("SELECT COUNT(*) n FROM survey_results")[0]["n"] == 0 and sql("SELECT COUNT(*) n FROM coverage_cells")[0]["n"] == 0


def test_every_contract_asn_maps_to_its_carrier():
    want = {"airtel": {45609, 9498, 24560}, "jio": {55836}, "vi": {38266, 55410, 45271, 55644}}
    assert {c: {a for a, x in survey.ASN_CARRIER.items() if x == c} for c in want} == want


def test_forged_inflated_or_foreign_receipts_are_rejected(client, dev):
    t0 = int(time.time() * 1000) - 60_000
    good = receipts(t0 + 300)
    cases = {
        "forged signature": dict(receipts=[good[0][:-4] + "0000"] + good[1:]),
        "wrong key": dict(receipts=receipts(t0 + 300, key="z" * 64)),
        "another session's receipts": dict(receipts=receipts(t0 + 300, sid="f" * 16)),
        "claim far above the proven rate": dict(down_mbps=900.0),
        "upload claim far above the proven rate": dict(up_mbps=400.0),
        "receipts from another time": dict(receipts=receipts(t0 - 3_600_000)),
        "garbage": dict(receipts=good + ["garbage"]),
    }
    for why, over in cases.items():
        res = client.post("/api/survey/results", json=result(dev, started_at=t0, ended_at=t0 + 9000, **{"receipts": good, **over}), headers=dev["h"])
        assert res.status_code == 403, why
    assert sql("SELECT COUNT(*) n FROM survey_results")[0]["n"] == 0


def test_receipts_cannot_be_reused_for_a_second_result(client, dev):
    body = result(dev)
    assert client.post("/api/survey/results", json=body, headers=dev["h"]).status_code == 200
    assert client.post("/api/survey/results", json={**body, "test_uuid": str(uuid.uuid4())}, headers=dev["h"]).status_code == 403


def test_missing_receipts_are_accepted_unverified(client, dev, monkeypatch):
    body = result(dev)
    no_up = client.post("/api/survey/results", json={**body, "receipts": [r for r in body["receipts"] if "|u|" not in r]}, headers=dev["h"])
    assert no_up.status_code == 200 and no_up.json()["verified"] is False
    none = client.post("/api/survey/results", json=result(dev, receipts=None, sid=None, up_mbps=None, ping_ms=None), headers=dev["h"])
    assert none.status_code == 200 and none.json()["verified"] is False
    monkeypatch.setenv("RECEIPT_KEY", "")  # no key configured: nothing can be checked
    nokey = client.post("/api/survey/results", json=result(dev), headers=dev["h"])
    assert nokey.status_code == 200 and nokey.json()["verified"] is False
    assert [r["verified"] for r in sql("SELECT verified FROM survey_results")] == [0, 0, 0]


def test_receipt_rules_match_the_venue_verifier():
    """survey.check_receipts mirrors main.check_receipts: the same receipts get the same verdict."""
    from app import main
    old, main.RECEIPT_KEY = main.RECEIPT_KEY, KEY
    try:
        t0 = int(time.time() * 1000) - 20_000
        good = receipts(t0)
        cases = [(good, 84.0, 12.0), (good, 165.0, 25.0), (good, 400.0, 12.0), (good, 84.0, 90.0),
                 ([good[0][:-1] + ("0" if good[0][-1] != "0" else "1")] + good[1:], 84.0, 12.0),
                 ([r for r in good if "|u|" not in r], 84.0, 3.0), (good * 5, 300.0, 12.0)]
        for rs, down, up in cases:
            def verdict(fn):
                try:
                    return bool(fn())
                except HTTPException as e:
                    return e.status_code
            ours = verdict(lambda: survey.check_receipts(rs, SID, t0 - 60_000, t0 + 60_000, down, up))
            theirs = verdict(lambda: main.check_receipts(rs, SID, t0 // 1000 - 1, down, up))
            assert ours == theirs, (down, up, ours, theirs)
    finally:
        main.RECEIPT_KEY = old


@pytest.mark.parametrize("over", [
    {"lat": 91}, {"lon": -181}, {"down_mbps": 0}, {"down_mbps": 20000}, {"up_mbps": -1}, {"ping_ms": 5000},
    {"test_uuid": "not-a-uuid"}, {"carrier_claimed": "bsnl"}, {"h3": "zz"}, {"h3": h3.latlng_to_cell(LAT, LON, 10)},
    {"h3": h3.latlng_to_cell(LAT + 0.01, LON, 11)},                       # a cell ~1 km from the reported position
    {"samples": [{"t": 1, "dir": "d", "mbps": 1.0}] * 601}, {"samples": [{"t": 1, "dir": "x", "mbps": 1.0}]},
    {"receipts": ["x"] * 401}, {"receipts": ["x" * 201]}, {"signal": {"blob": "x" * 3000}}, {"sid": "nothex"},
    {"started_at": 1}, {"ended_at": 1_600_000_000_000}, {"mode": "WALK!"}, {"switch_ms": -1},
    {"ended_at": int(time.time() * 1000) + 3_600_000, "started_at": int(time.time() * 1000) + 3_595_000},
])
def test_result_validation(client, dev, over):
    res = client.post("/api/survey/results", json=result(dev, **over), headers=dev["h"])
    assert res.status_code == 422, res.text
    assert sql("SELECT COUNT(*) n FROM survey_results")[0]["n"] == 0


def test_results_rate_limit_is_per_device(client, dev, monkeypatch):
    monkeypatch.setattr(survey, "RESULTS_PER_HOUR", 3)
    _, key2 = survey.create_device("oneplus-b")
    dev2 = {"id": "oneplus-b", "h": {"Authorization": f"Bearer {key2}"}}

    def post(d, **over):
        return client.post("/api/survey/results", json=result(d, receipts=None, sid=None, **over), headers=d["h"])
    first = result(dev, receipts=None, sid=None)
    assert client.post("/api/survey/results", json=first, headers=dev["h"]).status_code == 200
    assert [post(dev).status_code for _ in range(3)] == [200, 200, 429]
    assert client.post("/api/survey/results", json=first, headers=dev["h"]).json()["duplicate"] is True  # retries still succeed
    assert post(dev2).status_code == 200
    assert survey.RESULTS_PER_HOUR == 3 and sql("SELECT COUNT(*) n FROM survey_results WHERE device_id='razr-a'")[0]["n"] == 3


def test_default_limits_are_generous():
    assert survey.RESULTS_PER_HOUR >= 600 and survey.TARGETS_PER_MIN >= 120


def test_targets_rate_limit_is_per_device(client, dev, monkeypatch):
    monkeypatch.setattr(survey, "TARGETS_PER_MIN", 4)
    _, key2 = survey.create_device("oneplus-b")
    url = f"/api/survey/targets?lat={LAT}&lon={LON}"
    assert [client.get(url, headers=dev["h"]).status_code for _ in range(6)] == [200] * 4 + [429] * 2
    assert client.get(url, headers={"Authorization": f"Bearer {key2}"}).status_code == 200


# ---------------------------------------------------------------- heartbeat + logs
def test_heartbeat_updates_last_seen_and_state(client, dev):
    assert sql("SELECT last_seen FROM survey_devices")[0]["last_seen"] is None
    hb = {"device_id": "razr-a", "state": "TESTING", "carrier": "vi", "lat": LAT, "lon": LON, "battery": 80, "temp_c": 31.0,
          "queue": 3, "app_version": "0.1.0"}
    before = int(time.time() * 1000)
    res = client.post("/api/survey/heartbeat", json=hb, headers=dev["h"])
    assert res.status_code == 200 and res.json() == {"ok": True}
    row = sql("SELECT last_seen, last_state_json FROM survey_devices")[0]
    assert before <= row["last_seen"] <= int(time.time() * 1000)
    assert '"state":"TESTING"' in row["last_state_json"] and '"queue":3' in row["last_state_json"]
    assert client.post("/api/survey/heartbeat", json={**hb, "battery": 101}, headers=dev["h"]).status_code == 422
    assert client.post("/api/survey/heartbeat", json={"device_id": "razr-a"}, headers=dev["h"]).status_code == 422


def test_logs_are_stored_and_capped_at_500_lines(client, dev):
    res = client.post("/api/survey/logs", json={"device_id": "razr-a", "lines": [f'{{"e":{i}}}' for i in range(500)]}, headers=dev["h"])
    assert res.status_code == 200 and res.json() == {"ok": True, "stored": 500}
    assert sql("SELECT COUNT(*) n, MIN(line) a FROM survey_logs WHERE device_id='razr-a'")[0] == {"n": 500, "a": '{"e":0}'}
    assert client.post("/api/survey/logs", json={"device_id": "razr-a", "lines": ["x"] * 501}, headers=dev["h"]).status_code == 422
    assert client.post("/api/survey/logs", json={"device_id": "razr-a", "lines": ["x" * 4001]}, headers=dev["h"]).status_code == 422
    assert client.post("/api/survey/logs", json={"device_id": "razr-a", "lines": []}, headers=dev["h"]).json() == {"ok": True, "stored": 0}
    assert sql("SELECT COUNT(*) n FROM survey_logs")[0]["n"] == 500
