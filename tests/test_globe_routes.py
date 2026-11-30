"""Globe routing, data isolation and public-navigation contracts (no poller/network)."""
import re
from pathlib import Path

import pytest
from flask import Flask

from modules.public import PUBLIC_MAP_HTML, public_bp

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client(tmp_path, monkeypatch):
    data = tmp_path / "events.json"
    data.write_text('{"events": [], "history": [], "count": 0, "updated": "2026-11-30"}')
    (tmp_path / "disasters.db").write_bytes(b"private database")
    (tmp_path / "poller.py").write_text("private poller")
    monkeypatch.setenv("GLOBE_EVENTS_PATH", str(data))
    app = Flask(__name__, template_folder=str(ROOT / "templates"))
    app.register_blueprint(public_bp)
    app.testing = True
    return app.test_client()


def test_globe_navigation_and_script_policy(client):
    response = client.get("/globe/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    public_nav = re.search(r'<nav class="nav">(.*?)</nav>', PUBLIC_MAP_HTML, re.S)[1]
    globe_nav = re.search(r'<nav class="nav".*?>(.*?)</nav>', html, re.S)[1]
    assert re.findall(r'href="([^"]+)"', globe_nav) == re.findall(r'href="([^"]+)"', public_nav)
    assert 'href="/globe/" class="active" aria-current="page"' in globe_nav
    assert '<script>' not in html
    assert not re.search(r'\son\w+\s*=', html)
    assert "'unsafe-inline'" not in response.headers["Content-Security-Policy"].split("script-src")[1].split(";")[0]
    assert client.get("/globe").status_code == 308


@pytest.mark.parametrize("path", [
    "globe.js", "vendor/globe.gl.min.js", "vendor/earth-night.jpg",
    "vendor/earth-topology.png", "vendor/night-sky.png",
])
def test_globe_assets(client, path):
    response = client.get("/globe/" + path)
    assert response.status_code == 200
    assert len(response.data) > 100


def test_pollers_json_is_fresh_and_separate(client, tmp_path):
    response = client.get("/globe/events.json")
    assert response.status_code == 200
    assert response.json["count"] == 0
    assert response.headers["Cache-Control"] == "no-store"
    (tmp_path / "events.json").write_text('{"events": [], "count": 1}')
    assert client.get("/globe/events.json").json["count"] == 1
    (tmp_path / "events.json").unlink()
    assert client.get("/globe/events.json").status_code == 503


@pytest.mark.parametrize("path", [
    "disasters.db", "poller.py", "poller.log", "index.html", "unknown.json",
    "vendor/disasters.db", "vendor/poller.py", "vendor/poller.log", "vendor/../events.json",
    "vendor/%2e%2e/poller.py", "vendor/earth-night.jpg/../../poller.py",
])
def test_globe_does_not_expose_poller_directory(client, path):
    assert client.get("/globe/" + path).status_code == 404
