"""Local WebSocket receive tests with scripted socket reads."""

import json
import os
import socket
import unittest
from collections import deque
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from host_rpc import RPC, RPCRequest


class ScriptedSocket:
    def __init__(self, reads):
        self.reads = deque(reads)
        self.sent = []
        self.timeout = None
        self.closed = False

    def settimeout(self, timeout):
        if self.closed:
            raise OSError("Socket is closed")
        self.timeout = timeout

    def recv(self, size):
        if not self.reads:
            return b""
        result = self.reads.popleft()
        if isinstance(result, Exception):
            raise result
        if len(result) > size:
            self.reads.appendleft(result[size:])
        return result[:size]

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


class HostRPCTest(unittest.TestCase):
    def connect(self, *reads):
        rpc = RPC.__new__(RPC)
        rpc.s = ScriptedSocket(reads)
        rpc.buf = bytearray()
        rpc.fragments = bytearray()
        rpc.deadline = None
        rpc.seq = 0
        rpc.pending = []
        return rpc

    def test_resumes_frame_after_partial_read_times_out(self):
        expected = {"result": "x" * 200}
        payload = json.dumps(expected).encode()
        mask = b"abcd"
        masked_payload = bytes(value ^ mask[i % 4] for i, value in enumerate(payload))
        frame = b"\x81\xfe" + len(payload).to_bytes(2, "big") + mask + masked_payload

        for field, offset in (
            ("header", 1),
            ("extended length", 3),
            ("mask", 6),
            ("payload", 9),
        ):
            with self.subTest(field=field):
                rpc = self.connect(frame[:offset], socket.timeout(), frame[offset:])
                with self.assertRaises(socket.timeout):
                    rpc.recv()
                self.assertEqual(rpc.recv(), expected)

    def test_resumes_fragmented_message_after_timeout_with_intervening_ping(self):
        rpc = self.connect(
            b'\x01\x05{"res' + b"\x89\x01p",
            socket.timeout(),
            b'\x80\x08ult":1}\n' + b"\x81\x02{}",
        )
        with self.assertRaises(socket.timeout):
            rpc.recv()

        (pong,) = rpc.s.sent
        self.assertEqual(pong[:2], b"\x8a\x81")
        self.assertEqual(pong[6] ^ pong[2], ord("p"))
        self.assertEqual(rpc.recv(), {"result": 1})
        self.assertEqual(rpc.recv(), {})

    def test_idle_timeout_allows_next_read(self):
        rpc = self.connect(socket.timeout(), b"\x81\x02{}")
        with self.assertRaises(socket.timeout):
            rpc.recv()

        self.assertEqual(rpc.recv(), {})

    def test_partial_pong_write_timeout_closes_connection(self):
        rpc = self.connect(b"\x89\x01p\x81\x02{}")

        def send_partial_pong(data):
            rpc.s.sent.append(data[:3])
            raise socket.timeout()

        with patch.object(rpc.s, "sendall", side_effect=send_partial_pong):
            with self.assertRaises(ConnectionError) as failure:
                rpc.recv()

        self.assertIsInstance(failure.exception.__cause__, TimeoutError)
        self.assertTrue(rpc.s.closed)
        with self.assertRaises(OSError):
            rpc.recv()
        with self.assertRaises(ConnectionError):
            rpc.call("turn/interrupt", {})
        (partial_pong,) = rpc.s.sent
        self.assertEqual(partial_pong[:2], b"\x8a\x81")

    def test_request_write_error_closes_connection(self):
        rpc = self.connect()
        failure = BrokenPipeError()
        with patch.object(rpc.s, "sendall", side_effect=failure):
            with self.assertRaises(ConnectionError) as raised:
                rpc.call("request", {})

        self.assertIs(raised.exception.__cause__, failure)
        self.assertTrue(rpc.s.closed)

    def test_cancellation_during_socket_write_closes_the_partial_stream(self):
        rpc = self.connect()

        def write_partial(data):
            rpc.s.sent.append(data[:3])
            raise KeyboardInterrupt()

        with (
            patch.object(rpc.s, "sendall", side_effect=write_partial),
            self.assertRaises(KeyboardInterrupt),
        ):
            rpc.call("thread/queue/start", {}, request=RPCRequest())

        self.assertTrue(rpc.s.closed)
        self.assertEqual(len(rpc.s.sent), 1)

    def test_late_response_can_only_be_recovered_for_the_original_request(self):
        def frame(value):
            payload = json.dumps(value).encode()
            return bytes((0x81, len(payload))) + payload

        reply = {"id": 1, "result": {"turn": {"id": "owned"}}}
        other_reply = {"id": 99, "result": {"turn": {"id": "other"}}}
        probe_reply = {"id": 2, "result": {"thread": {"id": "chat"}}}
        rpc = self.connect(
            socket.timeout(), frame(other_reply), frame(reply), frame(probe_reply)
        )
        request = RPCRequest()
        with self.assertRaises(socket.timeout):
            rpc.call("thread/queue/start", {}, request=request)

        fresh = self.connect(frame(reply))
        self.assertEqual(fresh.call("unrelated", {}), reply["result"])
        self.assertIsNone(fresh.take_response(request))
        self.assertEqual(rpc.call("thread/read", {}), probe_reply["result"])
        self.assertEqual(rpc.take_response(request), reply)
        self.assertEqual(rpc.pop_pending(), other_reply)

    def test_wait_response_reads_the_original_socket_without_sending_another_request(self):
        def frame(value):
            payload = json.dumps(value).encode()
            return bytes((0x81, len(payload))) + payload

        interactive = {"id": 8, "method": "item/tool/requestUserInput"}
        unrelated = {"id": 9, "result": {}}
        reply = {"id": 1, "result": {"turn": {"id": "owned"}}}
        rpc = self.connect(
            socket.timeout(), frame(interactive), frame(unrelated), frame(reply)
        )
        request = RPCRequest()
        with self.assertRaises(socket.timeout):
            rpc.call("thread/queue/start", {}, request=request)

        fresh = self.connect(frame(reply))
        self.assertIsNone(fresh.wait_response(request))
        self.assertEqual(rpc.wait_response(request), reply)
        self.assertEqual(rpc.pop_pending(), interactive)
        self.assertEqual(rpc.pop_pending(), unrelated)
        self.assertEqual(len(rpc.s.sent), 1)
        self.assertEqual(len(fresh.s.reads), 1)

    def test_pops_queued_notifications_in_order_after_deadline(self):
        rpc = self.connect(
            b'\x81\x0e{"method":"a"}',
            b'\x81\x0e{"method":"b"}',
            b'\x81\x13{"id":1,"result":1}',
            b'\x81\x0e{"method":"c"}',
        )
        self.assertEqual(rpc.call("request", {}), 1)
        rpc.set_deadline(datetime(2000, 1, 1, tzinfo=timezone.utc))

        self.assertEqual(rpc.pop_pending(), {"method": "a"})
        self.assertEqual(rpc.pop_pending(), {"method": "b"})
        self.assertIsNone(rpc.pop_pending())
        self.assertEqual(tuple(rpc.s.reads), (b'\x81\x0e{"method":"c"}',))

    def test_silent_socket_wait_is_limited_to_watch_deadline(self):
        now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        for method, args in (("recv", ()), ("call", ("request", {}))):
            rpc = self.connect(socket.timeout())
            with self.subTest(method=method), patch("host_rpc.datetime") as clock:
                clock.now.return_value = now
                rpc.set_deadline(now + timedelta(seconds=1))
                with self.assertRaises(socket.timeout):
                    getattr(rpc, method)(*args)
                self.assertEqual(rpc.s.timeout, 1)

    def test_watch_deadline_bounds_connect_and_partial_handshake_reads(self):
        now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        deadline = now + timedelta(seconds=1)

        def read_partial_header(size):
            nonlocal now
            now += timedelta(milliseconds=500)
            return b"x"

        with (
            patch("host_rpc.Path") as path,
            patch("host_rpc.socket.socket") as new_socket,
            patch("host_rpc.datetime") as clock,
        ):
            path.return_value.stat.return_value.st_uid = os.getuid()
            daemon = new_socket.return_value
            daemon.recv.side_effect = read_partial_header
            clock.now.side_effect = lambda tz: now
            with self.assertRaises(socket.timeout):
                RPC("daemon.sock", deadline=deadline)

        self.assertEqual(daemon.settimeout.call_args_list[0].args, (1,))
        self.assertEqual(daemon.settimeout.call_args_list[-1].args, (0.5,))
        daemon.connect.assert_called_once()
        self.assertEqual(daemon.recv.call_count, 2)
        daemon.close.assert_called_once_with()

    def test_call_limits_total_wait_during_continuous_notifications(self):
        notification = b'\x81\x0e{"method":"m"}'
        response = b'\x81\x13{"id":1,"result":1}'
        rpc = self.connect(notification, notification, notification, response)
        elapsed = 0
        recv = rpc.s.recv

        def advance_on_recv(size):
            nonlocal elapsed
            elapsed += 10
            return recv(size)

        with (
            patch("host_rpc.monotonic", side_effect=lambda: elapsed),
            patch.object(rpc.s, "recv", side_effect=advance_on_recv),
            self.assertRaises(socket.timeout),
        ):
            rpc.call("request", {})
        self.assertEqual(len(rpc.s.reads), 1)

    def test_rejects_oversized_frame_from_header(self):
        rpc = self.connect(b"\x81\x7f" + (16 * 1024 * 1024 + 1).to_bytes(8, "big"))
        with self.assertRaisesRegex(RuntimeError, "Oversized local message"):
            rpc.recv()

    def test_rejects_oversized_continuation_before_reading_its_payload(self):
        rpc = self.connect(
            b"\x01\x01{", b"\x80\x7f" + (16 * 1024 * 1024).to_bytes(8, "big")
        )
        with self.assertRaisesRegex(RuntimeError, "Oversized local message"):
            rpc.recv()

    def test_accepts_fragmented_message_at_limit_with_intervening_ping(self):
        rpc = self.connect(b"\x01\x01{\x89\x02hi\x80\x01}")
        with patch("host_rpc.MAX_MESSAGE_BYTES", 2):
            self.assertEqual(rpc.recv(), {})
        self.assertEqual(len(rpc.s.sent), 1)


if __name__ == "__main__":
    unittest.main()
