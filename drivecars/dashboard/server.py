"""The dashboard's web server: stdlib only, on 127.0.0.1, read-only.

The snapshot holds deal data, so the server is strict about who may ask and what:

* it listens on 127.0.0.1 only, and answers a request only when its Host header is ``127.0.0.1:<port>`` or
  ``localhost:<port>`` (anything else is a 403, so a page on another site that points a DNS name at this computer
  reads nothing);
* GET only (every other method is a 405), on five fixed routes: ``/``, ``/app.js``, ``/app.css``, ``/api/snapshot``
  and ``/api/activity``. The files are read once, when the server starts, and held in memory: no request path is ever
  mapped onto the file system, and every other path is a 404;
* every response, errors included, carries the content security policy (no inline script or style, nothing loaded from
  anywhere else), ``X-Content-Type-Options: nosniff`` and ``Referrer-Policy: no-referrer``, and none carries a CORS
  header. The API is ``Cache-Control: no-store``, and its JSON is plain ASCII with ``<``, ``>`` and ``&`` escaped, so
  text from a file can never read as markup, whatever a client does with the body;
* it makes no model call and no outside request, and it writes nothing: the data comes from ``snapshot``.

A port that is already in use is reported with a Next line and exit 1; Ctrl+C stops the server and exits 0.
"""

from __future__ import annotations

import errno
import json
import os
import re
import socket
import socketserver
import sys
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from drivecars.config import Loaded, load_config
from drivecars.dashboard.snapshot import Snapshotter
from drivecars.exitcodes import EXIT_CRASH, EXIT_OK

HOST = "127.0.0.1"  # the only address the server binds, whatever dashboard.host says in the config
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'"
)
LOCAL_NAMES = ("127.0.0.1", "localhost")
STATIC: dict[str, tuple[str, str]] = {  # route -> (file in this package, content type)
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
API_ROUTES = ("/api/snapshot", "/api/activity")
_AFTER = re.compile(r"[0-9]{1,15}", re.ASCII)
_STREAM = re.compile(r"[0-9a-f]{1,32}", re.ASCII)  # a name the snapshot module gave (16 hex characters), nothing else
_FREE_PORT_TRIES = 20
_WINDOWS_IN_USE = (10048, 10013)  # WSAEADDRINUSE, and WSAEACCES (what an exclusive bind gets for a port that is taken)


def json_bytes(data: Any) -> bytes:
    """JSON as ASCII, with the three characters markup needs escaped (valid JSON: they only occur inside strings)."""
    text = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").encode("ascii")


class DashboardServer(ThreadingHTTPServer):
    """A threading HTTP server on 127.0.0.1 with the snapshot builder and the static files attached."""

    daemon_threads = True  # a slow client never keeps Ctrl+C from stopping the server
    # On Windows SO_REUSEADDR would let a second server bind a port that is already listening; there the exclusive
    # option below does the refusing. Elsewhere it only allows a restart while the old port lingers.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address: tuple[str, int], snapshotter: Snapshotter, static: dict[str, bytes]) -> None:
        self.snapshotter = snapshotter
        self.static = static
        super().__init__(address, _Handler)

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        socketserver.TCPServer.server_bind(self)  # not HTTPServer's: its getfqdn() lookup can stall on some networks
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)


class _Handler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "drivecars-dashboard"
    sys_version = ""
    protocol_version = "HTTP/1.0"  # one request per connection: nothing to keep alive, nothing left unread
    timeout = 10  # a client that stalls mid-request is dropped

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class's name
        """No access log: the console is for the person running the dashboard."""

    # -- answering ----------------------------------------------------------------------------------------

    def _reply(self, status: int, body: bytes, content_type: str, *, api: bool = False, allow: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store" if api else "no-cache")
        if allow is not None:
            self.send_header("Allow", allow)
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        if self.command != "HEAD":
            self.wfile.write(body)

    def _text(self, status: int, text: str, *, api: bool = False, allow: str | None = None) -> None:
        self._reply(status, f"{text}\n".encode("ascii"), "text/plain; charset=utf-8", api=api, allow=allow)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """The base class calls this for a request line or header block it cannot read; it gets the same headers."""
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "error"
        self._text(code, f"{code} {phrase}")

    # -- the request ---------------------------------------------------------------------------------------

    def _host_ok(self) -> bool:
        """Host must be exactly one header, naming this server: 127.0.0.1 or localhost, with this server's port."""
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            return False
        host = values[0].strip().lower()
        name, colon, port = host.rpartition(":")
        if not colon:
            name, port = host, "80"  # no port written: HTTP's default
        return name in LOCAL_NAMES and port.isascii() and port.isdigit() and int(port) == self.server.server_port

    def do_GET(self) -> None:
        if not self._host_ok():
            self._text(403, "403 Forbidden: this page answers only to 127.0.0.1 and localhost")
            return
        path, _, query = self.path.partition("?")
        static = STATIC.get(path)
        if static is not None:
            self._reply(200, self.server.static[path], static[1])
        elif path == "/api/snapshot":
            self._api(lambda: self.server.snapshotter.snapshot())
        elif path == "/api/activity":
            wanted = self._activity_query(query)
            if wanted is None:
                self._text(400, "400 Bad Request: after must be a whole number, 0 or more; stream, when given, a name this page was sent", api=True)
            else:
                self._api(lambda: self.server.snapshotter.activity(*wanted))
        else:
            self._text(404, "404 Not Found")

    def _api(self, build: Callable[[], Any]) -> None:
        try:
            body = json_bytes(build())
        except Exception:  # noqa: BLE001 - a bug in the dashboard is a 500 with no detail, never a traceback to a client
            self._text(500, "500 Internal Server Error", api=True)
            return
        self._reply(200, body, "application/json; charset=utf-8", api=True)

    @staticmethod
    def _activity_query(query: str) -> tuple[int, str | None] | None:
        """(``after``, ``stream``) from the query. ``after`` is one whole number (ASCII digits only; 0 when it is not
        given). ``stream`` is the name of the log the client has been reading (lowercase hex), or None when it has none
        yet. Anything else, a parameter given twice or an unknown one included, is None."""
        try:
            pairs = parse_qsl(query, keep_blank_values=True, max_num_fields=8)
        except ValueError:
            return None
        names = [name for name, _value in pairs]
        if len(set(names)) != len(names) or not set(names) <= {"after", "stream"}:
            return None
        given = dict(pairs)
        after, stream = given.get("after", "0"), given.get("stream")
        if not _AFTER.fullmatch(after) or (stream is not None and not _STREAM.fullmatch(stream)):
            return None
        return int(after), stream

    def _not_get(self) -> None:
        if not self._host_ok():
            self._text(403, "403 Forbidden: this page answers only to 127.0.0.1 and localhost")
        else:
            self._text(405, "405 Method Not Allowed: the dashboard is read-only", allow="GET")

    def __getattr__(self, name: str) -> Any:
        """Every other method (POST, PUT, ... and made-up ones) is a 405, not the base class's 501."""
        if name.startswith("do_"):
            return self._not_get
        raise AttributeError(name)


# ---------------------------------------------------------------------------------------------------------
# Starting and stopping
# ---------------------------------------------------------------------------------------------------------


def _load_static() -> dict[str, bytes]:
    """The page, its script and its stylesheet, read once from this package (never from a request path)."""
    package = resources.files("drivecars.dashboard")
    return {route: package.joinpath(name).read_bytes() for route, (name, _kind) in STATIC.items()}


def make_server(root: Path, *, port: int = 8787, loaded: Loaded | None = None) -> DashboardServer:
    """A server for the workspace at ``root``, bound to 127.0.0.1:``port`` (0 picks a free port). Raises ConfigError
    for a workspace that does not load, and OSError when the port cannot be taken. Creates nothing on disk."""
    loaded = loaded if loaded is not None else load_config(Path(root))
    return DashboardServer((HOST, port), Snapshotter(Path(root), loaded), _load_static())


def _in_use(exc: OSError) -> bool:
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) in _WINDOWS_IN_USE


def _free_port_after(port: int) -> int:
    """The next port that can be taken, for the Next line (a throwaway bind; the first one tried when none is free)."""
    for other in range(port + 1, min(port + 1 + _FREE_PORT_TRIES, 65536)):
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
            if exclusive is not None:
                probe.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            probe.bind((HOST, other))
            return other
        except OSError:
            continue
        finally:
            probe.close()
    return port + 1 if port < 65535 else port - 1


def serve(
    root: Path,
    loaded: Loaded,
    *,
    port: int,
    say: Callable[[str], None],
    warn: Callable[[str], None],
    again: Callable[..., str],
) -> int:
    """Run the dashboard until Ctrl+C. Returns the exit code: 0 after a stop, 1 when the port cannot be taken.
    ``again`` builds a drivecars command line as typed (``--root`` only when one was given)."""
    try:
        server = make_server(root, port=port, loaded=loaded)
    except OSError as exc:
        if _in_use(exc):
            warn(f"drivecars dashboard: port {port} is already in use on {HOST}")
            warn(f"Next: {again('dashboard', '--port', str(_free_port_after(port)))} (or stop what is using port {port})")
        else:
            reason = (exc.strerror or type(exc).__name__)[:80]
            warn(f"drivecars dashboard: cannot listen on {HOST}:{port} ({reason}); try another port: "
                 f"{again('dashboard', '--port', str(_free_port_after(port)))}")  # fmt: skip
        return EXIT_CRASH
    with server:
        say(f"dashboard: http://{HOST}:{server.server_port}/ (read-only, this computer only; Ctrl+C stops it)")
        sys.stdout.flush()
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
    say("dashboard stopped")
    return EXIT_OK
