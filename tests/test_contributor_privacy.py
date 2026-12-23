"""The contributor app's privacy and deletion page, checked against what the server really stores and erases."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "web/contributor-privacy.html").read_text(encoding="utf-8")


class Doc(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.links, self.sections, self._skip, self._at = [], [], {}, False, ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self._skip = tag in ("style", "script")
        if "id" in a:
            self.ids.append(a["id"])
            self._at = a["id"]
        if tag == "a":
            self.links.append(a["href"])

    def handle_endtag(self, tag):
        self._skip = False

    def handle_data(self, data):
        if not self._skip:
            self.sections[self._at] = self.sections.get(self._at, "") + " " + data


@pytest.fixture(scope="module")
def doc():
    d = Doc()
    d.feed(PAGE)
    d.sections = {k: re.sub(r"\s+", " ", v) for k, v in d.sections.items()}
    return d


def test_page_is_served_at_the_url_the_app_opens():
    from fastapi import FastAPI
    from fastapi.staticfiles import StaticFiles
    from fastapi.testclient import TestClient
    site = FastAPI()
    site.mount("/", StaticFiles(directory=ROOT / "web"))  # how main.py serves web/
    r = TestClient(site).get("/contributor-privacy.html")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert 'app.mount("/", StaticFiles(directory=WEB_DIR)' in (ROOT / "app/main.py").read_text()


def test_anchors_and_links(doc):
    assert len(doc.ids) == len(set(doc.ids))
    assert "delete" in doc.ids  # the app links to #delete
    for link in doc.links:
        assert link == "/" or link.startswith("https://") or link[1:] in doc.ids, link
    assert "https://asispanda.com/contact" in doc.links
    assert "noindex" not in PAGE and "<script" not in PAGE


def test_every_collected_signup_field_is_disclosed(doc):
    from app import contributor
    said = {"phone": "mobile number", "name": "name", "password": "password", "city": "city", "upi_id": "upi id",
            "address": "home address", "aadhaar_photo": "aadhaar", "consent": "consent"}
    assert set(contributor.SignupIn.model_fields) == set(said)  # a new field needs a line in the policy
    text = doc.sections["collect"].lower()
    for field, words in said.items():
        assert words in text, field


def test_location_background_and_third_parties_are_disclosed(doc):
    collect, share = doc.sections["collect"], doc.sections["share"]
    for words in ("Precise location", "screen is off", "signal strength", "movement speed", "venue", "IP address", "coordinates"):
        assert words in collect, words
    for who in ("Google", "Cloudflare", "Team Cymru", "UPI", "Telegram", "email provider"):
        assert who in share, who


def test_google_maps_sdk_collection_is_disclosed(doc):
    # https://developers.google.com/maps/documentation/android-sdk/play-data-disclosure
    share = doc.sections["share"]
    for words in ("crash data", "device details", "IP address", "an identifier it creates", "map interactions", "improve its own services"):
        assert words in share, words
    assert "no ads or analytics trackers" not in share  # the Maps software does report usage to Google
    assert "trackers of our own" in share


def test_sim_subscription_id_is_disclosed_and_never_stored(doc):
    import inspect
    from app import contributor, survey
    collect = doc.sections["collect"]
    assert "SIM subscription ID" in collect and "receives it with the result but doesn't store it" in collect
    assert "sub_id" in survey.ResultIn.model_fields  # accepted from the app...
    assert inspect.getsource(survey).count("sub_id") == 1  # ...but nothing else reads or saves it
    assert "sub_id" not in inspect.getsource(contributor)


def test_wifi_movement_data_is_disclosed_as_received_but_not_stored(doc):
    import inspect
    from app import contributor, survey
    collect = doc.sections["collect"]
    assert "network type, your movement speed and location points recorded during the test" in collect  # every test sends them
    assert "For Wi-Fi tests, our server receives the movement speed and location points but doesn't store them" in collect
    assert "Mobile tests also include signal strength. " in collect
    assert {"speed_mps", "samples"} <= set(contributor.ContributorResultIn.model_fields)
    wifi, mobile = inspect.getsource(contributor._store_wifi), inspect.getsource(survey)
    for field in ("speed_mps", "samples"):
        assert field not in wifi and f"t.{field}" in mobile, field


def test_aadhaar_is_not_requested(doc):
    assert "does not ask for Aadhaar" in doc.sections["collect"]


def test_retention_claims_match_the_code(doc):
    from app import contributor
    assert contributor.SESSION_TTL_MS == 90 * 86400_000
    assert re.findall(r"\d+ (?:day|month|year)s?", PAGE) == ["90 days"]  # the only period the code enforces
    assert "no automatic deletion date" in doc.sections["keep"]


def test_deletion_section_matches_what_erasure_clears(doc):
    import inspect
    from app import contributor
    deleted, kept = doc.sections["delete"].split("What is kept")
    for words in ("name, mobile number, address, UPI ID and password hash", "feedback and sign-in sessions", "raw test results"):
        assert words in deleted
    for words in ("payment references", "map area", "Coverage totals", "Backups"):
        assert words in kept
    assert "unpaid balance is settled before deletion" in deleted
    src = inspect.getsource(contributor.erase)
    for col in ("phone_idx", "phone_enc", "name_enc", "upi_enc", "address_enc", "aadhaar_enc", "pw_hash"):
        assert f"{col}=NULL" in src, col
    for table in ("contributor_sessions", "contributor_feedback", "survey_results", "contributor_wifi_results"):
        assert f"DELETE FROM {table}" in src, table
