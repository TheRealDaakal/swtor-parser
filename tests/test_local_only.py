"""
Other websites must not be able to use the app's local server.

Any page open in a browser on this PC can send requests to 127.0.0.1. The
server used to serve them all: a cross-site POST replaced the saved Parsely
login. See local_only.py for what each header proves.
"""
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest

import storage
from analysis import webapp
from stats import StatsTracker
from taunt_tracker import TauntTracker
from timers import TimerEngine
from web_server import make_server


def _serve(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture(params=["app", "analytics"])
def port(request, monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    if request.param == "app":
        srv = make_server(StatsTracker(), TimerEngine(), None, TauntTracker(), None, None, port=0)
    else:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Handler)
    _serve(srv)
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def app_port(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    srv = _serve(make_server(StatsTracker(), TimerEngine(), None, TauntTracker(), None, None, port=0))
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _request(port, method="GET", path="/", body=None, **headers):
    headers = {k.replace("_", "-"): v.format(port=port) for k, v in headers.items()}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    resp.read()
    return resp


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example"},
    {"Host": "evil.example:{port}"},                       # DNS rebinding
    {"Host": "127.0.0.1:1"},
    {"Origin": "https://evil.example"},
    {"Origin": "null"},                                    # sandboxed frame, file://
    {"Origin": "http://localhost:3000"},                   # another local page
    {"Origin": "http://127.0.0.1:{port}.evil.example"},
    {"Sec_Fetch_Site": "cross-site"},
    {"Sec_Fetch_Site": "same-site"},
])
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_requests_from_elsewhere_are_refused(port, method, headers):
    assert _request(port, method, body=b"{}" if method == "POST" else None, **headers).status == 403


@pytest.mark.parametrize("headers", [
    {},                                                    # not a browser
    {"Sec_Fetch_Site": "none"},                            # typed address, app start
    {"Sec_Fetch_Site": "same-origin", "Origin": "http://127.0.0.1:{port}"},
    {"Host": "localhost:{port}", "Origin": "http://localhost:{port}"},
])
def test_the_apps_own_requests_are_served(port, headers):
    assert _request(port, **headers).status == 200


def test_the_page_cannot_be_framed(port):
    resp = _request(port)
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert "frame-ancestors 'none'" in resp.getheader("Content-Security-Policy")


def test_a_website_cannot_replace_the_parsely_login(app_port):
    login = json.dumps({"username": "attacker", "password": "x"}).encode()
    # text/plain is what lets a page send this without a CORS preflight
    resp = _request(app_port, "POST", "/api/parsely_settings", login,
                    Origin="https://evil.example", Content_Type="text/plain")
    assert resp.status == 403
    assert storage.load_parsely_settings()["username"] == ""

    resp = _request(app_port, "POST", "/api/parsely_settings", login, Origin="http://127.0.0.1:{port}")
    assert resp.status == 200
    assert storage.load_parsely_settings()["username"] == "attacker"
