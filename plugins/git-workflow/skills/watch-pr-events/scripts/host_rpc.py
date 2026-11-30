"""Local-only App Server JSON-RPC over its documented Unix WebSocket transport."""

import base64
import hashlib
import json
import os
import socket
import struct
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

RPC_TIMEOUT_SECONDS = 30
MAX_MESSAGE_BYTES = 16 * 1024 * 1024


class RPCError(RuntimeError):
    def __init__(self, error):
        self.code = error.get("code")
        self.message = error.get("message", "")
        super().__init__(f"App Server request rejected ({self.code})")


class RPCConnectionError(ConnectionError):
    """The App Server socket can no longer carry complete messages."""


class RPCUnsentConnectionError(RPCConnectionError):
    """The socket failed before any bytes for the current message could be sent."""


@dataclass
class RPCRequest:
    """Track the response to one request on the connection that sent it."""

    connection: object = None
    id: int | None = None
    response: dict | None = None


class RPC:
    def __init__(self, path, *, deadline: datetime | None = None):
        path = Path(path)
        if path.stat().st_uid != os.getuid():
            raise RuntimeError("Socket is not owned by this user")
        self.path = path
        self.set_deadline(deadline)
        self.buf = bytearray()
        self.fragments = bytearray()
        self.seq = 0
        self.pending = []
        self.s = socket.socket(socket.AF_UNIX)
        try:
            self._initialize(path, monotonic() + RPC_TIMEOUT_SECONDS)
        except BaseException:
            self.s.close()
            raise

    def set_deadline(self, deadline: datetime | None) -> None:
        """Set the absolute, timezone-aware deadline for subsequent operations."""
        self.deadline = deadline

    def reconnect(self, *, deadline: datetime):
        return RPC(self.path, deadline=deadline)

    def _remaining_time(self, operation_deadline):
        remaining = operation_deadline - monotonic()
        if self.deadline is not None:
            remaining = min(
                remaining, (self.deadline - datetime.now(timezone.utc)).total_seconds()
            )
        if remaining <= 0:
            raise TimeoutError("Local App Server RPC deadline reached")
        return remaining

    def _read_bytes(self, operation_deadline):
        self.s.settimeout(self._remaining_time(operation_deadline))
        return self.s.recv(65536)

    def _write_bytes(self, data, operation_deadline):
        timeout = self._remaining_time(operation_deadline)
        try:
            self.s.settimeout(timeout)
        except OSError as error:
            raise RPCUnsentConnectionError("App Server socket unavailable") from error
        try:
            self.s.sendall(data)
        except (OSError, KeyboardInterrupt, SystemExit) as error:
            # sendall can fail after sending only part of a frame.
            self.buf.clear()
            self.fragments.clear()
            with suppress(OSError):
                self.close()
            if isinstance(error, OSError):
                raise RPCConnectionError("App Server socket write failed") from error
            raise

    def _initialize(self, path, operation_deadline):
        self.s.settimeout(self._remaining_time(operation_deadline))
        self.s.connect(str(path))
        key = base64.b64encode(os.urandom(16)).decode()
        self._write_bytes(
            (
                f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode(),
            operation_deadline,
        )
        while b"\r\n\r\n" not in self.buf:
            data = self._read_bytes(operation_deadline)
            if not data:
                raise EOFError("Daemon closed during WebSocket handshake")
            self.buf += data
            if len(self.buf) > 65536:
                raise RuntimeError("Oversized WebSocket handshake")
        header, self.buf = self.buf.split(b"\r\n\r\n", 1)
        accept = base64.b64encode(
            hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()
            ).digest()
        )
        if not header.startswith(b"HTTP/1.1 101") or accept not in header:
            raise RuntimeError("Invalid local WebSocket handshake")
        self._call(
            "initialize",
            {
                "clientInfo": {"name": "watch_pr_events", "version": "2.0"},
                "capabilities": {"experimentalApi": True},
            },
            operation_deadline,
        )
        self._send({"method": "initialized"}, operation_deadline)

    def _fill_buffer(self, n, operation_deadline):
        while len(self.buf) < n:
            data = self._read_bytes(operation_deadline)
            if not data:
                raise EOFError("Daemon connection closed")
            self.buf.extend(data)

    def _read_frame(self, operation_deadline):
        # Leave the frame header buffered if any socket read times out.
        self._fill_buffer(2, operation_deadline)
        a, b = self.buf[:2]
        n = b & 127
        header_end = 2
        if n == 126:
            header_end = 4
            self._fill_buffer(header_end, operation_deadline)
            n = struct.unpack_from("!H", self.buf, 2)[0]
        elif n == 127:
            header_end = 10
            self._fill_buffer(header_end, operation_deadline)
            n = struct.unpack_from("!Q", self.buf, 2)[0]
        # Include buffered fragments before reading the payload of a data frame.
        message_size = n + len(self.fragments) if (a & 15) in (0, 1) else n
        if message_size > MAX_MESSAGE_BYTES:
            raise RuntimeError("Oversized local message")
        payload_start = header_end + (4 if b & 128 else 0)
        frame_end = payload_start + n
        self._fill_buffer(frame_end, operation_deadline)
        mask = self.buf[header_end:payload_start]
        data = self.buf[payload_start:frame_end]
        del self.buf[:frame_end]
        if mask:
            data = bytes(x ^ mask[i % 4] for i, x in enumerate(data))
        return a, data

    def _write_frame(self, payload, opcode, operation_deadline):
        n = len(payload)
        head = bytes([128 | opcode])
        head += (
            bytes([128 | n])
            if n < 126
            else (
                bytes([128 | 126]) + struct.pack("!H", n)
                if n < 65536
                else bytes([128 | 127]) + struct.pack("!Q", n)
            )
        )
        mask = os.urandom(4)
        self._write_bytes(
            head + mask + bytes(x ^ mask[i % 4] for i, x in enumerate(payload)),
            operation_deadline,
        )

    def _send(self, value, operation_deadline):
        self._write_frame(json.dumps(value).encode(), 1, operation_deadline)

    def _recv(self, operation_deadline):
        while True:
            self._remaining_time(operation_deadline)
            a, data = self._read_frame(operation_deadline)
            opcode = a & 15
            if opcode == 8:
                raise EOFError("Daemon WebSocket closed")
            if opcode == 9:
                self._write_frame(data, 10, operation_deadline)
                continue
            if opcode == 10:
                continue
            if opcode not in [0, 1]:
                raise RuntimeError("Unsupported WebSocket message")
            self.fragments.extend(data)
            if a & 128:
                fragments, self.fragments = self.fragments, bytearray()
                return json.loads(fragments)

    def call(self, method, params, *, request=None):
        return self._call(
            method, params, monotonic() + RPC_TIMEOUT_SECONDS, request=request
        )

    def _call(self, method, params, operation_deadline, *, request=None):
        self.seq += 1
        i = self.seq
        if request is not None:
            request.connection = self
            request.id = i
            request.response = None
        self._send({"id": i, "method": method, "params": params}, operation_deadline)
        response = self._read_response(i, operation_deadline)
        if request is not None:
            request.response = response
        if "error" in response:
            raise RPCError(response["error"])
        return response["result"]

    def _read_response(self, request_id, operation_deadline, *, defer_interactive=False):
        while True:
            try:
                r = self._recv(operation_deadline)
            except (ConnectionError, EOFError) as error:
                with suppress(OSError):
                    self.close()
                if isinstance(error, RPCUnsentConnectionError):
                    # A failed control-frame write leaves the request in flight.
                    raise RPCConnectionError(
                        "App Server connection lost during reply"
                    ) from error
                raise
            if self._matches_response(r, request_id):
                return r
            if not defer_interactive and "id" in r and "method" in r:
                raise RuntimeError("Daemon requires interactive input")
            self.pending.append(r)

    @staticmethod
    def _matches_response(message, request_id):
        response_id = message.get("id")
        return (
            type(response_id) is int
            and response_id == request_id
            and "method" not in message
        )

    def take_response(self, request):
        """Recover a late response buffered by a subsequent call on this socket."""
        if request.connection is not self:
            return None
        if request.response is not None:
            return request.response
        for index, message in enumerate(self.pending):
            if self._matches_response(message, request.id):
                request.response = self.pending.pop(index)
                return request.response
        return None

    def wait_response(self, request):
        """Read the original reply while buffering unrelated messages unanswered."""
        if request.connection is not self or request.id is None:
            return None
        if self.take_response(request) is None:
            request.response = self._read_response(
                request.id, monotonic() + RPC_TIMEOUT_SECONDS, defer_interactive=True
            )
        return request.response

    def recv(self):
        operation_deadline = monotonic() + RPC_TIMEOUT_SECONDS
        if self.pending:
            self._remaining_time(operation_deadline)
            return self.pop_pending()
        return self._recv(operation_deadline)

    def pop_pending(self) -> dict | None:
        """Return the oldest queued message without accessing the socket or clock."""
        return self.pending.pop(0) if self.pending else None

    def close(self):
        self.s.close()
