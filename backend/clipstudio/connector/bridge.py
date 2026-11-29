"""The connector's HTTP side, with no MCP dependency (so it can be tested on its own)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import httpx

NOT_RUNNING = "ClipStudio isn't running. Open ClipStudio, then try again."
PROTOCOL = 1
TIMEOUT = 15.0  # every app call is designed to return within 10 s


class ProtocolMismatch(RuntimeError):
    pass


class Bridge:
    def __init__(self, base_url: str | None = None, home: str | Path | None = None, session: str | None = None, client: httpx.Client | None = None):
        port = os.environ.get("CLIPSTUDIO_PORT", "8765")
        self.base = (base_url or os.environ.get("CLIPSTUDIO_URL") or f"http://127.0.0.1:{port}").rstrip("/")
        self.home = Path(home or os.environ.get("CLIPSTUDIO_HOME") or Path(__file__).resolve().parents[3] / "data")
        self.session = session or uuid.uuid4().hex[:16]
        self.client = client or httpx.Client(timeout=TIMEOUT)

    def _headers(self) -> dict:
        try:
            tok = (self.home / "connector.token").read_text().strip()
        except OSError:
            tok = ""
        return {"X-ClipStudio-Token": tok, "X-Session": self.session}

    def tools(self) -> dict | None:
        """The app's tool registry, or None when the app isn't running. Raises on a protocol mismatch."""
        try:
            r = self.client.get(f"{self.base}/api/director/tools", headers=self._headers())
        except httpx.HTTPError:
            return None
        if r.status_code != 200:
            return None
        reg = r.json()
        if reg.get("protocol") != PROTOCOL:
            raise ProtocolMismatch(f"ClipStudio speaks protocol {reg.get('protocol')}, this connector speaks {PROTOCOL}. Update ClipStudio and the connector together.")
        return reg

    def call(self, name: str, args: dict) -> dict:
        """{"text": str, "images": [{"data", "mime", "w", "h"}]} for one tool call. Never raises."""
        try:
            r = self.client.post(f"{self.base}/api/director/{name}", json=args or {}, headers=self._headers())
        except httpx.HTTPError:
            return {"text": NOT_RUNNING, "images": [], "error": "not running"}
        if r.status_code == 401:
            return {"text": "ClipStudio refused the connector's token. Re-install the connector from ClipStudio → Settings, then restart Claude Desktop.", "images": [], "error": "token"}
        if r.status_code != 200:
            try:
                detail = r.json().get("detail") or r.json().get("error")
            except Exception:
                detail = r.text[:200]
            return {"text": f"ClipStudio error ({r.status_code}): {detail}", "images": [], "error": str(r.status_code)}
        d = r.json()
        return {"text": d.get("text", ""), "images": d.get("images", []), **({"error": d["error"]} if d.get("error") else {})}


def offline_registry() -> dict:
    """The bundled registry, so Claude Desktop still lists the tools while the app is closed."""
    from ..picking.tools import registry

    return registry()
