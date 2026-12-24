"""A small API server on loopback, for the tests that need the client's real connections: what it sends once, what it
follows, and what it does with the frames of an exec, attach or port-forward stream.

`answer(request)` returns `(status, headers, body)` for a plain request; `stream(request, stream)` plays the server's end of a
websocket. Every request is kept in `requests`.
"""

import base64
import contextlib
import hashlib
import json
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from kubernetes import client as k8s

from k8s_agent.tools import client

V5 = "v5.channel.k8s.io"
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def success() -> bytes:
    return json.dumps({"metadata": {}, "status": "Success"}).encode()


def exited(code: int) -> bytes:
    return json.dumps({"metadata": {}, "status": "Failure", "reason": "NonZeroExitCode", "message": f"command terminated with non-zero exit code: exit status {code}",
                       "details": {"causes": [{"reason": "ExitCode", "message": str(code)}]}}).encode()


def failed(message: str) -> bytes:
    return json.dumps({"metadata": {}, "status": "Failure", "reason": "InternalError", "message": message, "code": 500}).encode()


class Stream:
    """The server's end of one websocket."""

    def __init__(self, handler):
        self._handler, self.accepted, self.closed = handler, False, False

    def accept(self, protocol: str | None = V5) -> None:
        handler = self._handler
        key = base64.b64encode(hashlib.sha1((handler.headers["Sec-WebSocket-Key"] + _GUID).encode()).digest()).decode()
        handler.send_response(101)
        for name, value in (("Upgrade", "websocket"), ("Connection", "Upgrade"), ("Sec-WebSocket-Accept", key), ("Sec-WebSocket-Protocol", protocol)):
            if value:
                handler.send_header(name, value)
        handler.end_headers()
        self.accepted = True

    def _frame(self, opcode: int, data: bytes) -> bytes:
        size = len(data)
        head = bytes([size]) if size < 126 else (b"\x7e" + struct.pack("!H", size) if size < 65536 else b"\x7f" + struct.pack("!Q", size))
        return bytes([0x80 | opcode]) + head + data

    def send(self, channel: int, data: bytes) -> None:
        self._handler.wfile.write(self._frame(2, bytes([channel]) + data))

    def read(self) -> tuple | None:
        """The client's next frame as `(channel, data)`, None once it closed."""
        with contextlib.suppress(OSError, struct.error, ValueError):  # the connection is gone
            read = self._handler.rfile.read
            first, second = read(2)
            size = second & 0x7F
            if size == 126:
                size = struct.unpack("!H", read(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", read(8))[0]
            mask, data = read(4), read(size)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if first & 0x0F != 8:
                return data[0], data[1:]
        return None

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._handler.wfile.write(self._frame(8, struct.pack("!H", 1000)))


class ApiServer:
    def __init__(self, answer=None, stream=None):
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _serve(self):
                parts = urlsplit(self.path)
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                request = {"method": self.command, "path": parts.path, "query": parse_qsl(parts.query), "headers": dict(self.headers), "body": body}
                outer.requests.append(request)
                with contextlib.suppress(OSError):
                    if self.headers.get("Upgrade") == "websocket" and stream is not None:
                        self.close_connection = True
                        end = Stream(self)
                        stream(request, end)
                        if end.accepted:
                            end.close()
                        return
                    status, headers, body = answer(request)
                    data = body if isinstance(body, bytes) else json.dumps(body).encode()
                    self.send_response(status)
                    for name, value in {"Content-Type": "application/json", "Content-Length": str(len(data)), **headers}.items():
                        self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _serve

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._server.block_on_close = False
        self._server.handle_error = lambda *args: None  # a client that hangs up is part of the tests
        threading.Thread(target=self._server.serve_forever, args=(0.02,), daemon=True).start()
        config = k8s.Configuration(host=f"http://127.0.0.1:{self._server.server_port}")
        config.api_key = {"authorization": "Bearer test-token"}
        self.kube = client.Kube(k8s.ApiClient(config))

    def sent(self) -> list[tuple]:
        return [(r["method"], r["path"]) for r in self.requests]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
