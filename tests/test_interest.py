"""Contributor interest (app/interest.py + routes in app/pilot_http.py) tests. Run: python -m pytest -q tests/test_interest.py

Throwaway SQLite per test, synthetic addresses, a per-test PII key. SMTP and Telegram are always stubbed:
an autouse fixture makes any un-stubbed send blow up, so nothing real can ever leave the machine.
"""
import base64
import json
import logging
import os
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="isitfast-interest-"))
os.environ.setdefault("IP_SALT", "test-salt-0123456789")
os.environ["WEB_DIR"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")

from fastapi.testclient import TestClient  # noqa: E402

from app import contributor, interest, pilot_http, survey  # noqa: E402

URL = "/api/contributor/interest"
EMAIL = "walker@example.com"
ENV = ("IFC_ASIS_NOTIFY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "SMTP_FROM", "SMTP_TLS")


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("CONTRIBUTOR_PII_KEY", base64.b64encode(os.urandom(32)).decode())
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    apk = tmp_path / "contributor.apk"
    apk.write_bytes(bytes(range(256)) * 1024)
    monkeypatch.setattr(pilot_http, "APK", apk)

    def blocked(*a, **kw):
        raise AssertionError("un-stubbed network send")
    monkeypatch.setattr(smtplib, "SMTP", blocked)
    monkeypatch.setattr(smtplib, "SMTP_SSL", blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    pool = ThreadPoolExecutor(2)
    monkeypatch.setattr(interest, "_pool", pool, raising=False)
    yield
    pool.shutdown(wait=True)  # before monkeypatch undoes the stubs and the DB path


@pytest.fixture
def client():
    return TestClient(pilot_http.app, raise_server_exceptions=False)


def body(**over):
    return {"email": EMAIL, "city": "mumbai", "carrier": "Jio", **over}


def post(client, ip="203.0.113.1", **over):
    return client.post(URL, json=body(**over), headers={"cf-connecting-ip": ip})


def leads():
    if not os.path.exists(survey.db_path()):
        return []
    c = sqlite3.connect(survey.db_path())
    c.row_factory = sqlite3.Row
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE name='contributor_leads'").fetchone():
            return []
        return [dict(r) for r in c.execute("SELECT * FROM contributor_leads ORDER BY created_at")]
    finally:
        c.close()


# ---------------------------------------------------------------- durable, encrypted, fail closed
def test_lead_is_stored_encrypted_before_success(client, tmp_path):
    r = post(client)
    assert r.status_code == 200
    (lead,) = leads()
    assert lead["city"] == "mumbai"
    assert contributor.decrypt(lead["email_enc"], "interest_email", lead["id"]) == EMAIL
    assert contributor.decrypt(lead["carrier_enc"], "interest_carrier", lead["id"]) == "Jio"
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("app.db*"))
    assert EMAIL.encode() not in raw


def test_response_is_only_ok_and_relative_apk_url(client):
    assert post(client).json() == {"ok": True, "apk_url": "/contributor.apk"}


def test_apk_url_is_null_without_an_apk(client, monkeypatch, tmp_path):
    monkeypatch.setattr(pilot_http, "APK", tmp_path / "missing.apk")
    assert post(client).json() == {"ok": True, "apk_url": None}


@pytest.mark.parametrize("key", ["", "not-base64!", base64.b64encode(b"short").decode()])
def test_bad_pii_key_is_503_and_stores_nothing(client, monkeypatch, key):
    monkeypatch.setenv("CONTRIBUTOR_PII_KEY", key)
    assert post(client).status_code == 503
    assert leads() == []


def test_unwritable_storage_is_503(client, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("x")
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "file" / "app.db"))  # parent is a file: OSError
    assert post(client).status_code == 503


def test_corrupt_database_is_503(client, monkeypatch, tmp_path):
    (tmp_path / "bad.db").write_bytes(b"definitely not sqlite" * 500)
    monkeypatch.setattr(survey, "DB_PATH", str(tmp_path / "bad.db"))  # sqlite3.DatabaseError, not OperationalError
    assert post(client).status_code == 503


# ---------------------------------------------------------------- input bounds and honeypots
@pytest.mark.parametrize("email", [
    "", "nope", "a@b", "a@b.com,c@d.com", "a@b.com;c@d.com", "a@b.com c@d.com", "A <a@b.com>", "a@b@c.com",
    "a@b.com\nBcc: c@d.com", "a@b.com\r\n", "a..b@c.com", ".a@c.com", "a.@c.com", "a@-b.com", "a@b..com",
    "x" * 65 + "@example.com", "a@" + "b" * 64 + ".com", "a@" + "b." * 130 + "com", "a%b@relay.com", ["a@b.com"], None, 5],
                         ids=lambda v: repr(v)[:24])
def test_bad_email_is_rejected(client, email):
    assert post(client, email=email).status_code == 422
    assert leads() == []


@pytest.mark.parametrize("over", [
    {"city": "pune"}, {"city": ""}, {"city": "mumbai,delhi"}, {"city": ["mumbai"]}, {"city": "m" * 10_000},
    {"carrier": "x" * 41}, {"carrier": "Jio\nCity: fake"}, {"carrier": "Jio\x00"}, {"carrier": "Jio\u202e"},
    {"carrier": ["Jio"]}])
def test_bad_city_or_carrier_is_rejected(client, over):
    assert post(client, **over).status_code == 422
    assert leads() == []


def test_a_typo_gets_a_readable_message(client):
    assert isinstance(post(client, email="nope").json()["detail"], str)  # the page shows `detail` as is


@pytest.mark.parametrize("email", ["First.Last+maps@mail.example.co.in", "o'neil@example.com", " walker@example.com "])
def test_ordinary_addresses_are_accepted_and_normalised(client, email):
    assert post(client, email=email).status_code == 200
    (lead,) = leads()
    assert contributor.decrypt(lead["email_enc"], "interest_email", lead["id"]) == email.strip().lower()


def test_carrier_is_optional(client):
    r = client.post(URL, json={"email": EMAIL, "city": "Delhi"})
    assert r.status_code == 200
    assert leads()[0]["carrier_enc"] is None and leads()[0]["city"] == "delhi"


@pytest.mark.parametrize("field", ["contact_extra", "website"])
def test_honeypot_looks_like_success_but_stores_nothing(client, field):
    human = post(client, email="human@example.com").json()
    assert post(client, **{field: "http://spam.example"}).json() == human
    assert len(leads()) == 1


# ---------------------------------------------------------------- limits
@pytest.fixture
def clock(monkeypatch):
    t = {"ms": survey.now_ms()}
    monkeypatch.setattr(survey, "now_ms", lambda: t["ms"])
    return t


def test_one_connection_is_limited_then_recovers(client, clock):
    codes = [post(client, email=f"u{i}@example.com").status_code for i in range(interest.IP_BURST + 1)]
    assert codes == [200] * interest.IP_BURST + [429]
    assert len(leads()) == interest.IP_BURST
    assert post(client, ip="203.0.113.2", email="other@example.com").status_code == 200
    clock["ms"] += interest.IP_GAP_MS
    assert post(client, email="later@example.com").status_code == 200


@pytest.mark.parametrize("again", [EMAIL, EMAIL.upper(), "walker+1@example.com"])
def test_same_recipient_is_not_stored_twice_within_the_cooldown(client, clock, again):
    first = post(client)
    second = post(client, ip="203.0.113.2", email=again)
    assert second.status_code == 200 and second.json() == first.json()  # doesn't reveal the address is known
    assert len(leads()) == 1
    clock["ms"] += interest.RECIPIENT_COOLDOWN_MS
    assert post(client, ip="203.0.113.3", email=again).status_code == 200
    assert len(leads()) == 2


def test_gmail_dots_are_the_same_recipient(client):
    post(client, email="some.one@gmail.com")
    post(client, ip="203.0.113.2", email="someone@googlemail.com")
    assert len(leads()) == 1


def test_global_cap(client, clock, monkeypatch):
    monkeypatch.setattr(interest, "GLOBAL_CAP", 3)
    codes = [post(client, ip=f"203.0.113.{i}", email=f"u{i}@example.com").status_code for i in range(4)]
    assert codes == [200, 200, 200, 429]
    clock["ms"] += interest.GLOBAL_WINDOW_MS
    assert post(client, email="tomorrow@example.com").status_code == 200


def parallel(n, fn):
    gate = threading.Barrier(n)

    def run(i):
        gate.wait()
        return fn(i)
    with ThreadPoolExecutor(n) as ex:
        return list(ex.map(run, range(n)))


def save(ip, email):
    try:
        return interest.save(ip, email, "mumbai", "") is not None
    except HTTPException as e:
        return e.status_code


def test_global_cap_holds_under_concurrency(monkeypatch):
    monkeypatch.setattr(interest, "GLOBAL_CAP", 4)
    got = parallel(12, lambda i: save(f"ip{i}", f"u{i}@example.com"))
    assert sorted(got) == [True] * 4 + [429] * 8
    assert len(leads()) == 4


def test_recipient_cooldown_holds_under_concurrency():
    got = parallel(12, lambda i: save(f"ip{i}", EMAIL))
    assert sorted(got) == [False] * 11 + [True]
    assert len(leads()) == 1


def test_ip_limit_holds_under_concurrency():
    got = parallel(12, lambda i: save("same", f"u{i}@example.com"))
    assert sorted(got) == [True] * interest.IP_BURST + [429] * (12 - interest.IP_BURST)


# ---------------------------------------------------------------- background delivery (stubbed SMTP + Telegram)
TOKEN = "123456:SECRET-bot-token"
SMTP_SECRET = "SECRET-smtp-pass"


def settled(n=1):
    """The leads, once every background send has recorded its outcome."""
    end = time.time() + 5
    while time.time() < end:
        rows = leads()
        if len(rows) == n and all("pending" not in (r["telegram_status"], r["email_status"]) for r in rows):
            return rows
        time.sleep(0.01)
    raise AssertionError(f"not settled: {rows}")


class Mail:
    """Records what a real smtplib session would have been asked to do."""

    def __init__(self):
        self.calls, self.messages, self.fail, self.hold = [], [], {}, None

    def install(self, monkeypatch):
        mail = self

        class Fake:
            def __init__(self, host, port, timeout=None, context=None):
                assert timeout
                self.kind = type(self).__name__
                self.step("connect", self.kind, host, port, context)

            def step(self, name, *args):
                mail.calls.append((name, *args))
                if name in mail.fail:
                    raise mail.fail[name]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.step("quit")

            def starttls(self, context=None):
                self.step("starttls", context)

            def login(self, user, password):
                self.step("login", user, password)

            def send_message(self, msg):
                if mail.hold:
                    assert mail.hold.wait(5)
                self.step("send")
                mail.messages.append(msg)

        monkeypatch.setattr(smtplib, "SMTP", type("SMTP", (Fake,), {}))
        monkeypatch.setattr(smtplib, "SMTP_SSL", type("SMTP_SSL", (Fake,), {}))
        return self

    def names(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def mail(monkeypatch):
    for k, v in {"SMTP_HOST": "smtp.example.com", "SMTP_USER": "me@example.com", "SMTP_PASS": SMTP_SECRET}.items():
        monkeypatch.setenv(k, v)
    return Mail().install(monkeypatch)


@pytest.fixture
def telegram(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    state = {"requests": [], "reply": lambda: httpx.Response(200, json={"ok": True})}

    def handle(self, request):
        state["requests"].append((str(request.url), json.loads(request.read())))
        return state["reply"]()
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return state


def verified(ctx):
    return isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_email_links_the_apk_over_verified_starttls_by_default(client, mail):
    post(client)
    (lead,) = settled()
    assert (lead["email_status"], lead["email_error"]) == ("sent", None)
    assert mail.names() == ["connect", "starttls", "login", "send", "quit"]
    assert mail.calls[0][1:4] == ("SMTP", "smtp.example.com", 587)
    assert verified(mail.calls[1][1])
    (msg,) = mail.messages
    assert msg["To"] == EMAIL and msg["From"] == "me@example.com"
    assert "https://isitfast.space/contributor.apk" in msg.get_content()
    assert not msg.is_multipart()  # no attachment: mail providers block APKs


def test_ssl_mode_uses_verified_implicit_tls(client, mail, monkeypatch):
    monkeypatch.setenv("SMTP_TLS", "ssl")
    post(client)
    assert settled()[0]["email_status"] == "sent"
    assert mail.names() == ["connect", "login", "send", "quit"]
    assert mail.calls[0][1:4] == ("SMTP_SSL", "smtp.example.com", 465)
    assert verified(mail.calls[0][4])


@pytest.mark.parametrize("env", [{"SMTP_TLS": "none"}, {"SMTP_TLS": "tls1"}, {"SMTP_PORT": "abc"}, {"SMTP_PASS": ""}])
def test_unsafe_or_broken_smtp_settings_never_connect(client, mail, monkeypatch, env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert post(client).status_code == 200  # the lead itself is safe
    (lead,) = settled()
    assert (lead["email_status"], lead["email_error"]) == ("failed", "config")
    assert mail.calls == []


def test_no_credentials_or_mail_without_starttls(client, mail):
    mail.fail["starttls"] = smtplib.SMTPNotSupportedError("no STARTTLS")
    post(client)
    assert settled()[0]["email_status"] == "failed"
    assert "login" not in mail.names() and "send" not in mail.names()


def test_n8n_delivery_and_erasure(client, telegram, monkeypatch, capsys):
    url = 'http://n8n:5678/webhook/00000000-0000-0000-0000-000000000000'
    monkeypatch.setenv('IFC_ASIS_NOTIFY', url)
    telegram['reply'] = lambda: httpx.Response(200, json={'message': 'Workflow was started'})
    assert post(client).status_code == 200
    lead, = settled()
    assert lead['telegram_status'] == 'queued'
    ((target, payload),) = telegram['requests']
    assert target == url and EMAIL in payload['message'] and 'mumbai' in payload['message']
    interest.main(['erase', lead['id']])
    assert not leads() and EMAIL not in capsys.readouterr().out


def test_owner_gets_a_telegram_message(client, telegram):
    post(client)
    assert settled()[0]["telegram_status"] == "sent"
    ((url, sent),) = telegram["requests"]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert sent["chat_id"] == "42" and all(x in sent["text"] for x in (EMAIL, "mumbai", "Jio"))


def test_unconfigured_channels_are_recorded_as_skipped(client):
    post(client)
    (lead,) = settled()
    assert (lead["telegram_status"], lead["email_status"]) == ("skipped", "skipped")


def test_half_configured_telegram_is_a_failure(client, telegram, monkeypatch):
    monkeypatch.delenv("TELEGRAM_CHAT_ID")
    post(client)
    assert (settled()[0]["telegram_status"], settled()[0]["telegram_error"]) == ("failed", "config")


def test_no_email_with_a_dead_link(client, mail, monkeypatch, tmp_path):
    monkeypatch.setattr(pilot_http, "APK", tmp_path / "missing.apk")
    post(client)
    assert (settled()[0]["email_status"], settled()[0]["email_error"]) == ("failed", "apk_missing")
    assert mail.calls == []


def raise_connect():
    raise httpx.ConnectError(f"cannot reach https://api.telegram.org/bot{TOKEN}/sendMessage")


@pytest.mark.parametrize("reply,code", [
    (lambda: httpx.Response(403, json={"ok": False, "description": f"bad {TOKEN}"}), "http_403"),
    (lambda: httpx.Response(200, json={"ok": False}), "rejected"),
    (lambda: httpx.Response(200, text="<html>"), "rejected"),
    (raise_connect, "ConnectError")])
def test_failures_are_visible_without_leaking(client, telegram, mail, caplog, monkeypatch, reply, code):
    caplog.set_level(logging.DEBUG)
    telegram["reply"] = reply
    mail.fail["login"] = smtplib.SMTPAuthenticationError(535, f"{SMTP_SECRET} rejected for {EMAIL}".encode())
    counts = []
    monkeypatch.setattr(pilot_http, "metric", lambda *labels: counts.append(labels))
    r = post(client)
    assert r.json() == {"ok": True, "apk_url": "/contributor.apk"}
    (lead,) = settled()
    assert (lead["telegram_status"], lead["telegram_error"]) == ("failed", code)
    assert (lead["email_status"], lead["email_error"]) == ("failed", "SMTPAuthenticationError_535")
    interest._pool.shutdown(wait=True)
    assert lead["id"] in caplog.text and code in caplog.text and "535" in caplog.text
    for secret in (TOKEN, SMTP_SECRET, EMAIL):
        assert secret not in caplog.text
    for name in ("interest_telegram", "interest_email"):
        assert counts.count((name, "failed")) == 1


def test_a_telegram_failure_does_not_stop_the_email(client, telegram, mail):
    telegram["reply"] = raise_connect
    post(client)
    assert settled()[0]["email_status"] == "sent"


def test_error_on_quit_after_acceptance_still_counts_as_sent(client, mail):
    mail.fail["quit"] = smtplib.SMTPResponseException(421, b"bye")
    post(client)
    assert settled()[0]["email_status"] == "sent"


def test_visitor_does_not_wait_for_slow_mail(client, mail):
    mail.hold = threading.Event()
    r = client.post(URL, json=body(), headers={"accept-encoding": "gzip"})
    assert r.status_code == 200
    assert leads()[0]["email_status"] == "pending" and mail.messages == []
    mail.hold.set()
    assert settled()[0]["email_status"] == "sent"


def test_lead_survives_when_the_background_worker_is_gone(client, mail, caplog):
    interest._pool.shutdown(wait=True)
    assert post(client).status_code == 200
    assert leads()[0]["email_status"] == "pending"
    assert "not queued" in caplog.text


def test_nothing_is_sent_for_bots_duplicates_or_unstored_leads(client, mail, telegram, monkeypatch):
    post(client)
    settled()
    post(client, website="x", email="bot@example.com")
    post(client)
    monkeypatch.setenv("CONTRIBUTOR_PII_KEY", "")
    post(client, email="third@example.com")
    interest._pool.shutdown(wait=True)
    assert len(mail.messages) == 1 and len(telegram["requests"]) == 1


def test_owner_can_list_leads_from_the_command_line(client, capsys):
    post(client)
    settled()
    interest.main(["list"])
    out = capsys.readouterr().out
    assert all(x in out for x in (EMAIL, "mumbai", "Jio", "email=skipped", "telegram=skipped"))


# ---------------------------------------------------------------- page aliases and the APK download
APK_TYPE = "application/vnd.android.package-archive"


@pytest.mark.parametrize("path", ["/contributor", "/get"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_page_aliases_are_revalidated_every_time(client, path, method):
    r = client.request(method, path)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert "no-cache" in r.headers["cache-control"]
    assert (b"<form" in r.content) == (method == "GET")


def apk_bytes():
    return pilot_http.APK.read_bytes()


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_apk_is_sent_whole_and_uncompressed(client, method):
    data = apk_bytes()
    r = client.request(method, "/contributor.apk", headers={"accept-encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers["content-type"] == APK_TYPE
    assert "no-cache" in r.headers["cache-control"]
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-length"] == str(len(data))
    assert "content-encoding" not in r.headers
    assert r.content == (data if method == "GET" else b"")


@pytest.mark.parametrize("rng,lo,hi", [("bytes=0-99", 0, 100), ("bytes=70000-", 70000, None), ("bytes=-500", -500, None),
                                       ("bytes=5-99999999", 5, None)])
def test_apk_download_can_resume(client, rng, lo, hi):
    data = apk_bytes()
    want = data[lo:hi]
    r = client.get("/contributor.apk", headers={"accept-encoding": "gzip", "range": rng})
    start = lo if lo >= 0 else len(data) + lo
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes {start}-{start + len(want) - 1}/{len(data)}"
    assert r.headers["content-length"] == str(len(want))
    assert "content-encoding" not in r.headers
    assert r.content == want


@pytest.mark.parametrize("rng", ["bytes=0-1,5-9", "bytes=" + ",".join(f"{i}-{i}" for i in range(3000)), "bytes=9-5",
                                 "bytes=-99999999", "bytes=" + "9" * 5000, "items=0-5", "bytes=abc"],
                         ids=["two", "3000", "backwards", "suffix-too-long", "5000-digits", "unit", "junk"])
def test_odd_or_abusive_ranges_get_the_whole_file(client, rng):
    r = client.get("/contributor.apk", headers={"range": rng})
    assert r.status_code == 200 and r.content == apk_bytes()


def test_range_past_the_end_is_416(client):
    assert client.get("/contributor.apk", headers={"range": "bytes=99999999-"}).status_code == 416


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_missing_apk_404_is_not_cached(client, monkeypatch, tmp_path, method):
    monkeypatch.setattr(pilot_http, "APK", tmp_path / "missing.apk")
    r = client.request(method, "/contributor.apk")
    assert r.status_code == 404 and r.headers["cache-control"] == "no-store"


def test_origin_lock(client, monkeypatch):
    monkeypatch.setattr(pilot_http, "ORIGIN_SECRET", "s" * 32)
    for headers in ({}, {"x-origin-auth": "wrong"}, {"cf-connecting-ip": "203.0.113.9"}):
        assert client.get("/contributor", headers=headers).status_code == 403
        assert client.get("/api/contributor/config", headers=headers).status_code == 403
    assert client.get("/contributor", headers={"x-origin-auth": "s" * 32}).status_code == 200


@pytest.mark.parametrize("launch", [["app.pilot_http"], ["uvicorn", "app.pilot_http:app", "--port", "0"]],
                         ids=["module", "uvicorn"])
def test_service_refuses_to_start_without_an_origin_lock(launch):
    env = {k: v for k, v in os.environ.items() if k not in ("ORIGIN_SECRET", "ALLOW_NO_ORIGIN_LOCK")}
    r = subprocess.run([sys.executable, "-m", *launch], env=env, capture_output=True, text=True, timeout=60,
                       cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    assert r.returncode != 0 and "ORIGIN_SECRET must be set" in r.stderr
