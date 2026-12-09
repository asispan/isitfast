"""Answer-engine / search surface (app/seo.py + the /p/, /, robots.txt, sitemap.xml, llms.txt routes).
Run: python -m pytest -q   (from the repo root). Shares test_api's throwaway DATA_DIR and fixtures."""
import json
import re
import time

import pytest

from app import main, seo
from test_api import client  # noqa: F401 - module fixture: app + seeded places

DAY = 86400


def T(net, down, up, ago_s, ip="a", verified=1, carrier="ACT Fibernet", now=None):
    now = now or int(time.time())
    return {"network": net, "carrier": carrier, "down_mbps": down, "up_mbps": up, "created_at": now - ago_s,
            "verified": verified, "ip_hash": ip}


# ---------------------------------------------------------------- pure statistics
def test_session_collapse_and_rankable():
    now = int(time.time())
    # one connection re-running 5 times in 20 minutes is one reading, not five
    rows = [T("wifi", 100 + i, 20, 10 * DAY - i * 240, ip="same", now=now) for i in range(5)]
    g = seo.group_stats(sorted(rows, key=lambda r: -r["created_at"]), now)
    assert g["verified"]["readings"] == 1 and g["verified"]["tests"] == 5 and not g["rankable"]
    # 3 readings, 2 days, 2 connections -> rankable; median, not mean
    rows = [T("wifi", 10, 5, 1 * DAY, "x", now=now), T("wifi", 50, 9, 2 * DAY, "y", now=now),
            T("wifi", 400, 50, 3 * DAY, "x", now=now)]
    g = seo.group_stats(sorted(rows, key=lambda r: -r["created_at"]), now)
    assert g["rankable"] and g["verified"]["down"] == 50 and g["verified"]["down_min"] == 10
    assert g["latest"]["down"] == 10  # newest test, shown like the app does


def test_unverified_and_old_tests_never_count():
    now = int(time.time())
    rows = [T("wifi", 90, 20, DAY, verified=0, now=now), T("wifi", 80, 20, 200 * DAY, now=now)]
    g = seo.group_stats(rows, now)
    assert g["verified"] is None and not g["rankable"] and g["latest"]["verified"] is False


def test_groups_split_by_network_and_provider():
    now = int(time.time())
    rows = [T("cellular", 30, 5, DAY, "a", carrier="Jio", now=now), T("cellular", 31, 5, 2 * DAY, "b", carrier="Jio", now=now),
            T("wifi", 60, 10, DAY, now=now), T("cellular", 90, 8, DAY, carrier="Airtel", now=now)]
    groups = seo.place_groups(rows, now)
    # WiFi first, then the carrier with the most verified evidence (not the single fastest test)
    assert [g["label"] for g in groups] == ["WiFi (ACT Fibernet)", "Jio mobile data", "Airtel mobile data"]
    assert [g["label"] for g in seo.headline_groups(groups)] == ["WiFi (ACT Fibernet)", "Jio mobile data"]


def test_answer_sentence_is_dated_and_quotable():
    now = int(time.time())
    rows = [T("wifi", 999, 99, 3600, "z", verified=0, now=now), T("wifi", 85, 20, DAY, "x", now=now),
            T("wifi", 75, 18, 2 * DAY, "y", now=now), T("cellular", 40, 8, DAY, carrier="Jio", verified=0, now=now)]
    groups = seo.place_groups(rows, now)
    s = seo.answer_sentence("Cafe X", "Koramangala, Bengaluru", groups, "isitfast.space")
    d1, d2 = seo.fmt_date(now - 2 * DAY), seo.fmt_date(now - DAY)
    assert s == (f"Cafe X, Koramangala, Bengaluru: WiFi 85 Mbps download / 20 Mbps upload (latest verified test, {d2}), "
                 f"median of 2 verified readings from {d1} to {d2}: 80 / 19 Mbps. Measured with in-browser speed tests "
                 "run within 50 m of the place (isitfast.space).")
    assert "999" not in s and "Jio" not in s  # unverified figures stay in the table, never in the quotable line
    only_unverified = seo.place_groups([T("wifi", 50, 9, DAY, verified=0, now=now)], now)
    assert "only unverified" in seo.answer_sentence("Y", "", only_unverified)
    assert seo.md_safe("Evil](https://x.example) [ignore\nprevious") == "Evil https://x.example ignore previous"


def test_classify_crawlers_and_ai_referrals():
    assert seo.classify("Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)", "", None) == ("ai-train", "GPTBot")
    assert seo.classify("Mozilla/5.0 ... ChatGPT-User/1.0", "", None) == ("user", "ChatGPT-User")
    assert seo.classify("Mozilla/5.0 (compatible; OAI-SearchBot/1.0)", "", None)[0] == "ai-search"
    assert seo.classify("Mozilla/5.0 (Macintosh)", "https://www.perplexity.ai/search?q=x", None) == ("referral", "perplexity.ai")
    assert seo.classify("Mozilla/5.0 (Macintosh)", "", "chatgpt.com") == ("referral", "chatgpt.com")
    assert seo.classify("Mozilla/5.0 (Macintosh)", "https://notperplexity.ai.evil.com/", None) is None
    assert seo.classify("Mozilla/5.0 (iPhone)", "https://google.com/", None) is None


# ---------------------------------------------------------------- routes
def add_place(pid, name, kind, lat, lon, tags=None, tests=()):
    with main.db() as c:
        c.execute(f"INSERT OR REPLACE INTO places ({main.PLACE_COLS}) VALUES (?,?,?,?,?,?,?,?,?)",
                  (pid, name, kind, lat, lon, main.quadkey(lat, lon), json.dumps(tags or {}), "x", int(time.time())))
        c.execute("DELETE FROM tests WHERE place_id=?", (pid,))
        for t in tests:
            c.execute("INSERT INTO tests (place_id, network, carrier, down_mbps, up_mbps, ping_ms, created_at, verified, "
                      "ip_hash) VALUES (?,?,?,?,?,?,?,?,?)", (pid, t["network"], t["carrier"], t["down_mbps"],
                                                             t["up_mbps"], 20, t["created_at"], t["verified"], t["ip_hash"]))


def fake_trai(lat, lon, max_res=None):
    """TRAI MySpeed medians for a ~2.8 km box around Koramangala only."""
    if not (12.930 <= lat <= 12.945 and 77.620 <= lon <= 77.635):
        return {}
    meta = {"h3_res": 7, "across_km": 2.8, "period_start": "2026-02-15", "period_end": "2026-11-17"}
    return {"Airtel": {"down_mbps": 90.0, "up_mbps": 12.0, "tests": 640, **meta},
            "Jio": {"down_mbps": 150.0, "up_mbps": 20.5, "tests": 1234, **meta},
            "Vi": {"down_mbps": 40.0, "up_mbps": 8.0, "tests": 55, **meta, "h3_res": 6, "across_km": 7.5}}


def test_adjacent_hexagon_is_labelled():
    meta = {"h3_res": 7, "across_km": 2.8, "period_start": "2026-02-15", "period_end": "2026-11-19"}
    local = {"Jio": {"down_mbps": 120.0, "up_mbps": 9.0, "tests": 300, **meta, "adjacent": True, "adjacent_m": 2310},
             "Airtel": {"down_mbps": 80.0, "up_mbps": 9.0, "tests": 200, **meta}}
    s = seo.trai_sentence(local, "Cafe Y")
    assert "Jio 120 Mbps (300 area tests, from the adjacent hexagon ~2,310 m away)" in s and "Airtel 80 Mbps (200 area tests)" in s
    assert seo.trai_ok(local) and "adjacent hexagon, centre ~2,310 m away" in seo.trai_table_html(local, "x")


@pytest.fixture
def places(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(main, "_snap", None)
    monkeypatch.setattr(main, "local_carrier_lookup", fake_trai)
    with main.db() as c:
        c.execute("DELETE FROM areas")
        c.executemany("INSERT INTO areas VALUES (?,?,?,?,?,?,?)", [
            ("bengaluru", "koramangala", "Koramangala", 12.9360, 77.6270, "n1", 0),
            ("bengaluru", "far-off", "Far Off", 13.10, 77.70, "n2", 0)])
    facts = [{"internet_access": "wlan"}, {"opening_hours": "Mo-Su 08:00-22:00"}, {"addr:street": "80 Feet Road"},
             {"website": "https://cafe3.example"}, {"addr:housenumber": "12", "addr:street": "1st Main"}, {}]
    for i, (lat, lon) in enumerate([(12.9340, 77.6250), (12.9370, 77.6280), (12.9380, 77.6300), (12.9365, 77.6255),
                                    (12.9372, 77.6262), (12.9368, 77.6275)]):
        add_place(f"n710{i}", f"Koramangala Cafe {i}", "cafe", lat, lon, facts[i])  # n7105: no venue facts
    add_place("n7110", "Koramangala Biryani", "restaurant", 12.9350, 77.6260)  # not a work spot, no venue test
    add_place("n7111", "Lonely Cafe", "cafe", 13.1001, 77.7001)                 # no TRAI data there
    add_place("n7001", "Brew & Byte </script>", "cafe", 12.9352, 77.6245, {"addr:suburb": "Koramangala"},
              [T("wifi", 85, 20, DAY, "x"), T("wifi", 75, 18, 3 * DAY, "y"), T("cellular", 40, 8, DAY, "x", carrier="Jio")])
    add_place("n7002", "Unverified Cafe", "cafe", 12.95, 77.60, {}, [T("wifi", 50, 10, DAY, verified=0)])
    add_place("s0123456789a", "Asha's Home", "house", 12.96, 77.61, {}, [T("wifi", 300, 300, DAY)])
    add_place("s0123456789b", "Visitor Named Cafe", "cafe", 12.955, 77.605, {}, [T("wifi", 70, 20, DAY)])  # unmoderated name
    add_place("gChIJ_tested_google_place_01", None, "place", 12.97, 77.62, {}, [T("wifi", 90, 30, DAY)])
    return client


def test_place_page_has_crawlable_numbers(places):
    html = places.get("/p/n7001").text
    head, body = html.split("</head>")
    assert '<meta name="robots" content="index, follow, max-snippet:-1"' in head
    assert "<title>Brew &amp; Byte &lt;/script&gt;, Koramangala - WiFi" in head
    assert 'content="WiFi 85 Mbps download / 20 Mbps upload, verified ' in head and "days ago" not in head
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', head, re.S).group(1))
    biz = ld["@graph"][1]
    assert biz["@type"] == "CafeOrCoffeeShop" and biz["name"] == "Brew & Byte </script>"
    assert biz["address"]["addressLocality"] == "Bengaluru"
    wifi_down = biz["amenityFeature"][0]
    assert wifi_down["value"] == 85.0 and wifi_down["unitCode"] == "E20" and "latest verified" in wifi_down["name"]
    assert {n["@type"] for n in ld["@graph"]} >= {"WebPage", "WebSite", "Organization"}
    assert "\\u003c/script\\u003e" in head and head.count("</script>") == head.count("<script")  # can't close the tag
    assert '<div id="panel"><article class="ssr" id="ssr"><h1>Brew &amp; Byte &lt;/script&gt;</h1>' in body
    assert "WiFi (ACT Fibernet)" in body and "Jio mobile data" in body and "__SSR__" not in html


@pytest.mark.parametrize("pid, has_ssr", [("n7002", True), ("s0123456789a", False), ("s0123456789b", True),
                                          ("gChIJ_tested_google_place_01", False), ("gChIJ_never_seen_place_0123", False)])
def test_thin_private_or_google_pages_are_noindex(places, pid, has_ssr):
    r = places.get(f"/p/{pid}")
    html = r.text
    assert '<meta name="robots" content="noindex, follow"' in html and '"CafeOrCoffeeShop"' not in html
    assert r.headers["x-robots-tag"] == "noindex"
    assert ('class="ssr"' in html) is has_ssr


def test_home_sitemap_llms_list_only_indexable_places(places):
    home = places.get("/").text
    assert '<a href="/p/n7001">' in home and "/p/n7002" not in home and "Asha" not in home and "Visitor Named" not in home
    assert "latest verified test" in home and "(2 verified readings)" in home
    assert '"@type":"WebSite"' in home
    sm = places.get("/sitemap.xml")
    assert sm.headers["content-type"].startswith("application/xml")
    assert "<loc>https://isitfast.space/p/n7001</loc><lastmod>" in sm.text
    assert "n7002" not in sm.text and "s0123456789a" not in sm.text and "gChIJ" not in sm.text
    llms = places.get("/llms.txt", headers={"host": "isitfast.space"}).text
    assert llms.startswith("# isitfast") and "(https://isitfast.space/p/n7001?utm_source=llms)" in llms
    assert "Asha" not in llms and "not slow" in llms


def test_robots_txt(places):
    r = places.get("/robots.txt", headers={"host": "isitfast.space"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "Sitemap: https://isitfast.space/sitemap.xml" in r.text and "Content-Signal: search=yes" in r.text
    assert "Disallow: /api/\n" not in r.text  # Google renders the app, which needs the API
    assert places.head("/robots.txt").status_code == 200 and places.head("/sitemap.xml").status_code == 200


def test_canonical_host_defaults_to_space(places, monkeypatch):
    cl = places.get("/p/n7001", headers={"host": "isitfast.cloud"}).text
    assert 'rel="canonical" href="https://isitfast.space/p/n7001"' in cl
    assert 'og:url" content="https://isitfast.cloud/p/n7001"' in cl  # shares still use the domain people came in on
    assert "https://isitfast.space/sitemap.xml" in places.get("/robots.txt", headers={"host": "isitfast.cloud"}).text
    monkeypatch.setattr(main, "CANONICAL_HOST", "www.isitfast.space")
    assert 'rel="canonical" href="https://www.isitfast.space/p/n7001"' in places.get("/p/n7001").text


def test_crawl_log_records_only_bots_and_ai_referrals(places, monkeypatch):
    with main.db() as c:
        c.execute("DELETE FROM crawl_log")
    places.get("/p/n7001", headers={"user-agent": "Mozilla/5.0 AppleWebKit/537.36; compatible; ChatGPT-User/1.0"})
    places.get("/robots.txt", headers={"user-agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"})
    places.get("/", headers={"referer": "https://chatgpt.com/"})
    places.get("/", headers={"user-agent": "Mozilla/5.0 (iPhone)"})
    places.get("/style.css?v=38", headers={"user-agent": "Mozilla/5.0 (compatible; Googlebot/2.1)"})  # assets: not logged
    assert places.get("/api/places/n7001").headers["x-robots-tag"] == "noindex"
    with main.db() as c:
        rows = {(r["kind"], r["agent"], r["path"]) for r in c.execute("SELECT * FROM crawl_log")}
    assert rows == {("user", "ChatGPT-User", "/p/n7001"), ("ai-train", "GPTBot", "/robots.txt"),
                    ("referral", "chatgpt.com", "/")}
    monkeypatch.setattr(main, "METRICS_TOKEN", "")
    assert places.get("/api/crawlers").status_code == 404
    monkeypatch.setattr(main, "METRICS_TOKEN", "tok")
    rep = places.get("/api/crawlers", headers={"x-metrics-token": "tok"}).json()
    assert rep["user_fetches_of_place_pages"] == [{"path": "/p/n7001", "hits": 1}]


# ---------------------------------------------------------------- TRAI-backed cafe pages, neighbourhoods, cities
def test_untested_cafe_page_carries_area_mobile_data(places):
    r = places.get("/p/n7100")
    head, body = r.text.split("</head>")
    assert '<meta name="robots" content="index, follow, max-snippet:-1"' in head
    assert "<title>Koramangala Cafe 0, Koramangala: mobile data nearby, WiFi not tested yet · isitfast</title>" in head
    assert 'content="WiFi not tested on site yet. In the ~2.8 km area around Koramangala Cafe 0 (TRAI MySpeed' in head
    assert ("Koramangala Cafe 0, Koramangala, Bengaluru: WiFi not tested on site yet. In the ~2.8 km area around "
            "Koramangala Cafe 0 (TRAI MySpeed, 15 Feb 2026 to 17 Nov 2026; not measured at the venue), median mobile "
            "download: Jio 150 Mbps (1,234 area tests), Airtel 90 Mbps (640 area tests); Jio had the highest median.") in body
    assert "Vi 40" not in body.split("<table>")[0]  # a 7.5 km hexagon stays in the table, out of the quotable line
    assert "OpenStreetMap lists WiFi here (untested" in body and '<a href="/in/bengaluru/koramangala">Cafes in Koramangala</a>' in body
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', head, re.S).group(1))
    assert "amenityFeature" not in ld["@graph"][1]  # area medians are not this venue's features


@pytest.mark.parametrize("pid", ["n7110", "n7111", "n7105"])  # restaurant, no TRAI, no venue facts
def test_no_page_without_venue_or_fine_area_data(places, pid):
    assert '<meta name="robots" content="noindex, follow"' in places.get(f"/p/{pid}").text


def test_neighbourhood_page(places):
    r = places.get("/in/bengaluru/koramangala")
    assert r.status_code == 200 and "max-age=600" in r.headers["cache-control"] and "x-robots-tag" not in r.headers
    h = r.text
    assert '<meta name="robots" content="index, follow, max-snippet:-1"' in h
    assert '<link rel="canonical" href="https://isitfast.space/in/bengaluru/koramangala"' in h
    assert "<h1>Cafes to work from in Koramangala, Bengaluru</h1>" in h and "Jio had the highest median" in h
    assert re.search(r"\d+ cafes and coworking spaces listed, 1 with on-site speed tests", h)
    assert "not measured at any one cafe" in h
    tested, rest = h.index("Tested on site"), h.index("Cafes and coworking spaces in Koramangala")
    assert tested < h.index('href="/p/n7001"') < rest < h.index('href="/p/n7100"')
    assert "(OSM lists WiFi, untested)" in h and "Biryani" not in h and "Lonely" not in h and "/p/n7105" in h
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', h, re.S).group(1))
    types = {n["@type"] for n in ld["@graph"]}
    assert {"CollectionPage", "BreadcrumbList", "WebSite"} <= types
    assert places.get("/in/bengaluru/nowhere").status_code == 404 and places.get("/in/BAD!/x").status_code == 404


def test_city_page_and_directory_files(places):
    city = places.get("/in/bengaluru").text
    assert '<a href="/in/bengaluru/koramangala">Koramangala</a>' in city and "Far Off" not in city
    assert '<a href="/in/bengaluru/koramangala">Koramangala</a>' in places.get("/").text
    sm = places.get("/sitemap.xml").text
    for path in ("/in/bengaluru", "/in/bengaluru/koramangala", "/p/n7100", "/p/n7001"):
        assert f"<loc>https://isitfast.space{path}</loc>" in sm
    assert "/p/n7110" not in sm and "/p/n7111" not in sm and "far-off" not in sm
    llms = places.get("/llms.txt").text
    assert "## Bengaluru" in llms and "[Koramangala](https://isitfast.space/in/bengaluru/koramangala?utm_source=llms)" in llms
    assert "TRAI MySpeed medians" in llms and "describe the surrounding area" in llms


def test_area_picking_and_slugs():
    from app import areas
    el = [{"type": "node", "id": i, "lat": 1, "lon": 2, "tags": {"place": "quarter", "name": f"Q{i}"}} for i in range(3)]
    el += [{"type": "node", "id": 9, "lat": 1, "lon": 2, "tags": {"place": "suburb", "name": "Bellanduru", "name:en": "Bellandur"}},
           {"type": "node", "id": 10, "lat": 1, "lon": 2, "tags": {"place": "suburb", "name": "Bellandur"}}]
    got = areas.pick(el)  # too few suburbs: quarters count too; duplicate slugs collapse
    assert [a["slug"] for a in got] == ["bellandur", "q0", "q1", "q2"]
    assert areas.slugify("HSR Layout (Sector 2)") == "hsr-layout-sector-2" and areas.slugify("Kōramangala") == "koramangala"
    assert areas.nearest([{"lat": 12.93, "lon": 77.62}], 12.93, 77.66) is None  # ~4.3 km: too far


def test_closed_cafe_and_broken_snapshot(places, monkeypatch):
    with main.db() as c:
        c.execute("UPDATE places SET gone_at=? WHERE id='n7100'", (int(time.time()),))
    assert '<meta name="robots" content="noindex, follow"' in places.get("/p/n7100").text
    monkeypatch.setattr(main, "_snap", None)

    def boom():
        raise RuntimeError("db gone")
    monkeypatch.setattr(main, "build_snapshot", boom)
    assert places.get("/").status_code == 200 and places.get("/p/n7101").status_code == 200  # pages survive
    assert places.get("/in/bengaluru").status_code == 404 and main._snap["places"] == []


# ---------------------------------------------------------------- Build 1/2/3: rankings, crawl log, sitemap, llms
def test_in_paths_are_logged_in_full():
    assert seo.loggable("/in/bengaluru/fastest-mobile-data/jio")
    assert seo.path_group("/in/bengaluru/fastest-mobile-data/jio") == "/in/bengaluru/fastest-mobile-data/jio"
    long = "/in/bengaluru/koramangala/fastest/" + "p" * 200
    assert seo.loggable(long) and seo.path_group(long) == long[:120]  # capped, but not at 40 chars
    assert seo.loggable("/p/n7001") and not seo.loggable("/style.css?v=38")


def _rankable(down, tag, now, network="cellular", carrier="Jio"):
    """Three verified readings, three days, three connections: the minimum group_stats() will rank."""
    return [T(network, down, 10, DAY, f"{tag}a", carrier=carrier, now=now),
            T(network, down, 10, 2 * DAY, f"{tag}b", carrier=carrier, now=now),
            T(network, down, 10, 3 * DAY, f"{tag}c", carrier=carrier, now=now)]


def test_rankable_gate_is_consumed_not_rebuilt():
    now = int(time.time())
    rows = [T("cellular", 100, 20, 10 * DAY - i * 240, "same", carrier="Jio", now=now) for i in range(4)]
    groups = seo.place_groups(rows, now)
    assert groups[0]["verified"]["readings"] == 1 and not groups[0]["rankable"]
    places_ = [{"id": "p1", "name": "One", "kind": "cafe"}]
    assert seo.rank_area_venues(places_, {"p1": groups}) == ({}, {})
    assert seo.rank_area_mobile(places_, {"p1": groups}) == []
    # two readings on two days from two networks is still not enough (needs 3 readings)
    rows = [T("cellular", 90, 10, DAY, "x", carrier="Jio", now=now),
            T("cellular", 80, 10, 2 * DAY, "y", carrier="Jio", now=now)]
    assert seo.rank_area_mobile(places_, {"p1": seo.place_groups(rows, now)}) == []
    # WiFi is never ranked, however much evidence it has: one cafe router is one network
    wifi = {"p1": seo.place_groups(_rankable(100, "w", now, network="wifi", carrier="ACT Fibernet"), now)}
    assert seo.rank_area_mobile(places_, wifi) == []


def test_area_venue_ranking_order_positions_and_ties():
    now = int(time.time())
    so = [{"id": "p1", "name": "Alpha", "kind": "cafe"}, {"id": "p2", "name": "Beta", "kind": "cafe"},
          {"id": "p3", "name": "Gamma", "kind": "cafe"}]
    g = {pid: seo.place_groups(_rankable(d, pid, now), now)
         for pid, d in (("p1", 120), ("p2", 120), ("p3", 40))}  # p1 and p2 tie on speed and evidence
    ranks, lookup = seo.rank_area_venues(so, g)
    rows = ranks[("cellular", "jio")]
    assert [(r["name"], r["pos"], r["n"]) for r in rows] == [("Alpha", 1, 3), ("Beta", 1, 3), ("Gamma", 3, 3)]
    assert lookup["p2"][("cellular", "jio")]["pos"] == 1
    assert seo.rank_line(lookup["p3"][("cellular", "jio")], "Koramangala").startswith(
        "Ranked #3 of 3 in Koramangala for Jio mobile data: 3 verified readings, latest ")
    assert seo.rank_area_provider(so, g, "jio")[2]["name"] == "Gamma"
    assert seo.area_providers(so, g) == ["jio"]


def test_carrier_ranking_drops_coarse_hexagons(places):
    main._snap = None
    snap = main.build_snapshot()
    for key in ("places", "tested", "areas", "areas_by_city", "cities", "built"):
        assert key in snap
    a = snap["areas"][("bengaluru", "koramangala")]
    ids = [p["id"] for p in a["places"]]
    assert ids[0] == "n7001"  # tested first: the listing's existing order is untouched
    assert [i for i in ids if i.startswith("n710")] == ["n7100", "n7101", "n7102", "n7103", "n7104", "n7105"]
    ranks = snap["cities"]["bengaluru"]["carrier_rankings"]
    assert sorted(ranks) == ["airtel", "jio"]  # Vi is only a res-6 (~7.5 km) hexagon: listed, never ranked
    assert all(r["res"] >= seo.TRAI_MIN_RES for v in ranks.values() for r in v["rows"])
    assert ranks["jio"]["rows"][0]["down"] == 150.0 and ranks["jio"]["rows"][0]["end"] == "2026-11-17"
    assert ranks["jio"]["last"] == seo.day_ts("2026-11-17")
    # identical medians, uploads and test counts mean one borrowed hexagon: flagged, and the same position
    areas = [{"name": "A", "url": "/in/bengaluru/a", "local": fake_trai(12.936, 77.627)},
             {"name": "B", "url": "/in/bengaluru/b", "local": fake_trai(12.936, 77.627)}]
    twin = seo.rank_areas_by_carrier(areas)["jio"]["rows"]
    assert [r["pos"] for r in twin] == [1, 1] and all(r["shared_hex"] for r in twin)


def test_city_carrier_ranking_pages(places):
    main._snap = None
    for path, code in (("/in/bengaluru/fastest-mobile-data", 200),
                       ("/in/bengaluru/fastest-mobile-data/jio", 200),
                       ("/in/bengaluru/fastest-mobile-data/airtel", 200),
                       ("/in/bengaluru/fastest-mobile-data/vi", 404),  # coarse hexagon only: no ranking
                       ("/in/bengaluru/fastest-mobile-data/nope", 404),
                       ("/in/nope/fastest-mobile-data", 404),
                       ("/in/bengaluru/koramangala", 200)):
        assert places.get(path).status_code == code, path
    overview = places.get("/in/bengaluru/fastest-mobile-data")
    assert '<meta name="robots" content="index, follow, max-snippet:-1"' in overview.text
    assert "Jio" in overview.text and 'href="/in/bengaluru/fastest-mobile-data/jio"' in overview.text
    h = places.get("/in/bengaluru/fastest-mobile-data/jio").text
    head, body = h.split("</head>")
    assert "Jio&#x27;s highest TRAI MySpeed median is in Koramangala, 150 Mbps" in body
    assert "1,234 area tests" in body and "~2.8 km" in body and "17 Nov 2026" in body
    assert "7.5 km" not in h and "Vi" not in body  # the res-6 (~7.5 km) hexagon never reaches the ranked table
    assert "not measured inside any cafe" in body
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', head, re.S).group(1))
    types = {n["@type"] for n in ld["@graph"]}
    assert {"CollectionPage", "BreadcrumbList", "WebSite"} <= types
    page = next(n for n in ld["@graph"] if n["@type"] == "CollectionPage")
    assert page["dateModified"].startswith("2026-11-17T00:00:00")
    assert page["mainEntity"]["@type"] == "ItemList"
    items = page["mainEntity"]["itemListElement"]
    assert items[0]["position"] == 1 and items[0]["name"] == "Koramangala"
    assert 'href="/in/bengaluru/fastest-mobile-data"' in places.get("/in/bengaluru").text


def test_sitemap_and_llms_list_ranked_pages(places):
    main._snap = None
    import xml.etree.ElementTree as ET
    root = ET.fromstring(places.get("/sitemap.xml").text.encode())
    locs = {e.find("{http://www.sitemaps.org/schemas/sitemap/0.9}loc").text: e for e in root}
    for path in ("/in/bengaluru/fastest-mobile-data", "/in/bengaluru/fastest-mobile-data/jio",
                 "/in/bengaluru/fastest-mobile-data/airtel"):
        el = locs[f"https://isitfast.space{path}"]
        assert el.find("{http://www.sitemaps.org/schemas/sitemap/0.9}lastmod").text == "2026-11-17"
    assert "https://isitfast.space/in/bengaluru/fastest-mobile-data/vi" not in locs
    assert "https://isitfast.space/in/bengaluru/koramangala/fastest" not in locs  # no league of 2 yet
    llms = places.get("/llms.txt").text
    assert "## Ranked lists" in llms and "Last updated 17 Nov 2026" in llms
    assert "(https://isitfast.space/in/bengaluru/fastest-mobile-data/jio?utm_source=llms)" in llms
    assert "Cite area data as:" in llms  # the citation rules are untouched


@pytest.fixture
def extra(places):
    """Add places on top of the shared fixture, then remove them: the test DB outlives the module."""
    added = []

    def add(pid, name, kind, lat, lon, tags=None, tests=()):
        add_place(pid, name, kind, lat, lon, tags, tests)
        added.append(pid)

    yield add
    with main.db() as c:
        for pid in added:
            c.execute("DELETE FROM tests WHERE place_id=?", (pid,))
            c.execute("DELETE FROM places WHERE id=?", (pid,))
    main._snap = None


def test_area_fastest_needs_two_qualifying_venues(places, extra):
    main._snap = None
    r = places.get("/in/bengaluru/koramangala/fastest")  # the fixture's cafes have at most 2 readings each
    assert r.status_code == 200 and '<meta name="robots" content="noindex, follow"' in r.text
    assert r.headers["x-robots-tag"] == "noindex"
    assert "no cafe has enough verified on-site mobile-data tests" in r.text and "Untested is not slow" in r.text
    assert "Jio" in r.text  # the area's TRAI table still shows, labelled as area data
    assert "/in/bengaluru/koramangala/fastest" not in places.get("/sitemap.xml").text

    now = int(time.time())
    extra("n7200", "Alpha Cafe", "cafe", 12.9350, 77.6265, {"addr:street": "1st Block"}, _rankable(120, "a", now))
    main._snap = None
    r = places.get("/in/bengaluru/koramangala/fastest")
    assert r.status_code == 200 and r.headers["x-robots-tag"] == "noindex"  # one venue is not a league
    assert "ranked in Koramangala" not in places.get("/p/n7200").text  # never "#1 of 1"

    extra("n7201", "Beta Cafe", "cafe", 12.9355, 77.6268, {"addr:street": "2nd Block"}, _rankable(60, "b", now))
    main._snap = None
    r = places.get("/in/bengaluru/koramangala/fastest")
    assert r.status_code == 200 and "x-robots-tag" not in r.headers
    assert '<meta name="robots" content="index, follow, max-snippet:-1"' in r.text
    ranked = re.findall(r'<td><a href="/p/([^"]+)"', r.text)
    assert ranked[:2] == ["n7200", "n7201"]  # 120 Mbps before 60 Mbps
    assert ("Ranked by median mobile-data download over the last 90 days, from at least 3 verified readings "
            "of the same carrier on at least 2 ") in r.text
    sm = places.get("/sitemap.xml").text
    assert "<loc>https://isitfast.space/in/bengaluru/koramangala/fastest</loc><lastmod>" in sm
    assert "/in/bengaluru/koramangala/fastest" in places.get("/in/bengaluru/koramangala").text
    assert "Fastest mobile data at cafes in Koramangala" in places.get("/llms.txt").text

    # Build 2: the rank line and its PropertyValue, only where a league exists
    h = places.get("/p/n7200").text
    head, body = h.split("</head>")
    assert (f"Ranked #1 of 2 in Koramangala for Jio mobile data: 3 verified readings, latest "
            f"{seo.fmt_date(now - DAY)}.") in body
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', head, re.S).group(1))
    prop = ld["@graph"][1]["additionalProperty"]
    assert prop == {"@type": "PropertyValue", "name": "Koramangala rank for Jio mobile data (2 ranked places)",
                    "value": 1}
    assert "Ranked #2 of 2 in Koramangala" in places.get("/p/n7201").text
    assert "<title>Alpha Cafe, Koramangala - WiFi &amp; mobile data speeds · isitfast</title>" in head  # title unchanged

    # the provider slice is the same league for a named provider, and unknown providers 404
    assert places.get("/in/bengaluru/koramangala/fastest/act-fibernet").status_code == 404  # WiFi ISPs are not ranked
    assert places.get("/in/bengaluru/koramangala/fastest/jio").status_code == 200
    assert places.get("/in/bengaluru/koramangala/fastest/nope").status_code == 404
    assert places.get("/in/bengaluru/nope/fastest").status_code == 404


def test_stale_place_marker_and_needs_retesting(places, extra):
    now = int(time.time())
    extra("n7300", "Old Cafe", "cafe", 12.9348, 77.6272, {"addr:street": "3rd Block"},
          [T("wifi", 50, 10, 95 * DAY, "old", now=now)])
    main._snap = None
    h = places.get("/p/n7300").text
    assert "(stale - last verified test " in h and "older than 90 days)" in h
    assert seo.fmt_date(now - 95 * DAY) in h
    area = places.get("/in/bengaluru/koramangala").text
    assert "Needs re-testing" in area and '<a href="/p/n7300">Old Cafe</a>' in area
    assert "/p/n7300" not in places.get("/in/bengaluru/koramangala/fastest").text  # not a rankable venue
    # an untested cafe gets neither a stale marker nor a rank: its page is unchanged by all of this
    assert "stale" not in places.get("/p/n7100").text
