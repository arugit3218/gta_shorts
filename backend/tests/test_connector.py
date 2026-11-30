"""The connector against a fake HTTP server: tools, forwarding, token, protocol check, app down."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from clipstudio.connector.bridge import NOT_RUNNING, Bridge, ProtocolMismatch, offline_registry


class Fake(BaseHTTPRequestHandler):
    protocol_no = 1
    seen: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("X-ClipStudio-Token") != "tok":
            return self._send(401, {"detail": "no"})
        self._send(200, {"protocol": Fake.protocol_no, "instructions": "hi", "tools": [{"name": "list_work", "description": "d", "inputSchema": {"type": "object"}}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        args = json.loads(self.rfile.read(n) or b"{}")
        Fake.seen.append((self.path, args, self.headers.get("X-Session")))
        if self.headers.get("X-ClipStudio-Token") != "tok":
            return self._send(401, {"detail": "no"})
        self._send(200, {"text": f"called {self.path.rsplit('/', 1)[-1]}", "images": [{"data": "aGk=", "mime": "image/jpeg", "w": 2, "h": 2}]})


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


@pytest.fixture
def home(tmp_path):
    (tmp_path / "connector.token").write_text("tok\n")
    return tmp_path


def test_lists_tools_and_forwards_calls(server, home):
    b = Bridge(server, home, session="s1")
    assert b.tools()["tools"][0]["name"] == "list_work"
    out = b.call("open_video", {"video": "p1"})
    assert out["text"] == "called open_video" and out["images"][0]["mime"] == "image/jpeg"
    assert Fake.seen[-1] == ("/api/director/open_video", {"video": "p1"}, "s1")


def test_wrong_token_and_protocol(server, tmp_path):
    (tmp_path / "connector.token").write_text("bad")
    assert "refused the connector's token" in Bridge(server, tmp_path).call("list_work", {})["text"]
    good = tmp_path / "g"
    good.mkdir()
    (good / "connector.token").write_text("tok")
    Fake.protocol_no = 2
    try:
        with pytest.raises(ProtocolMismatch):
            Bridge(server, good).tools()
    finally:
        Fake.protocol_no = 1


def test_app_not_running(home):
    b = Bridge("http://127.0.0.1:9", home)  # nothing listens on port 9
    assert b.tools() is None
    assert b.call("list_work", {})["text"] == NOT_RUNNING == "ClipStudio isn't running. Open ClipStudio, then try again."
    assert len(offline_registry()["tools"]) == 10  # still listable while the app is closed


def test_mcp_server_registers_tools(server, home):
    mcp = pytest.importorskip("mcp")  # noqa: F841  (the SDK isn't installed in every environment)
    import asyncio

    import mcp.types as types

    from clipstudio.connector.server import build_server

    srv = build_server(Bridge(server, home))
    res = asyncio.run(srv.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list")))
    assert [t.name for t in res.root.tools] == ["list_work"]
