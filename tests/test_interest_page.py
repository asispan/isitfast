import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_interest_page_discloses_terms_and_uses_safe_link():
    page = (ROOT / "web/contributor.html").read_text()
    assert "Earn up to" not in page and "no earnings cap" in page
    assert "Telegram" in page and "permission" in page and "contact_extra" in page
    assert "innerHTML" not in page and 'link.href = "/contributor.apk"' in page
    assert "d.ok !== true" in page
    assert 'href="/contributor-privacy.html"' in page


def test_page_tells_earlier_website_installs_to_uninstall_first():
    # Since 0.2.2 the website APK is signed by Google Play; Android refuses it over the older, differently signed one.
    page = (ROOT / "web/contributor.html").read_text()
    how = page.split("<h2>How it works</h2>")[1].split("<h2>")[0]
    assert how.count("If you installed an earlier version from this website, uninstall it first, "
                     "then install this one and sign in again.") == 1


def test_website_apk_is_the_play_signed_release():
    apk = ROOT / "web/contributor.apk"
    if not apk.is_file():
        pytest.skip("the APK is not in the repository")
    # Play-signed universal APK, versionCode 5 (0.2.3). Update this together with the file.
    assert hashlib.sha256(apk.read_bytes()).hexdigest() == \
        "ac9f12fa7d1da8a0b1127db851f6c7201f81864e4eac4226c1ee3f1fb84466ee"
