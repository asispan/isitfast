"""The page only ever tests against a server in India (web/speedtest.js, pickEndpoint)."""
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_server_choice():
    r = subprocess.run(["node", str(ROOT / "tests/speed_endpoints.cjs"), str(ROOT / "web/speedtest.js")],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("PASS") == 12
