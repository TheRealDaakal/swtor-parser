"""
local_only.py

Keeps other websites out of the app's local web server.

Binding to 127.0.0.1 keeps other MACHINES out, but not other web pages: any
site open in a browser on this PC can send requests to 127.0.0.1 too. Without
a check, a page could overwrite the saved Parsely login, start uploads or
trigger an update, and by pointing its own domain name at 127.0.0.1 (DNS
rebinding) it could read the answers as well.

Browsers label every request with where it came from, and a page can't forge
those labels, so a request is served only if:
- Host is this server's own address. A rebound domain shows its own name here.
- Origin, when sent (browsers always send it on a POST), is this server's page.
- Sec-Fetch-Site, when sent, doesn't say another site made the request.
Responses also refuse to be framed, so a site can't overlay the real UI
invisibly and have the user click its buttons.

Programs that aren't browsers send neither Origin nor Sec-Fetch-Site and still
work. That is fine: a program already on this PC can read the files directly.
"""

from http.server import BaseHTTPRequestHandler

_DRAIN_LIMIT = 1 << 20


class LocalOnlyHandler(BaseHTTPRequestHandler):
    """Base handler that refuses a foreign request before any do_* method
    runs, so a new route can't forget the check."""

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self._is_own_request():
            return True
        self._refuse()
        return False

    def end_headers(self):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        super().end_headers()

    def _is_own_request(self) -> bool:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if (self.headers.get("Host") or "").lower() not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() not in {f"http://{h}" for h in hosts}:
            return False
        return self.headers.get("Sec-Fetch-Site", "none").lower() in ("none", "same-origin")

    def _refuse(self) -> None:
        # Read off a normal-sized body first: closing with unread data makes
        # Windows reset the connection before the answer arrives.
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = 0
        if 0 < length <= _DRAIN_LIMIT:
            self.rfile.read(length)
        self.close_connection = True
        body = b"refused: not from this app's own window"
        self.send_response(403)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
