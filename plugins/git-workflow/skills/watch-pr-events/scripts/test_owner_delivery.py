import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
import owner_delivery as o
from daemon_delivery import receipt
from host_rpc import RPC, RPCConnectionError, RPCRequest, RPCUnsentConnectionError
from test_host_rpc import ScriptedSocket


def rows(marker, done=True, completed_at="1970-01-01T00:16:39Z"):
    items = [
        {
            "type": "event_msg",
            "timestamp": "start",
            "payload": {"type": "task_started", "turn_id": "owned"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": marker}],
            },
        },
        {
            "type": "event_msg",
            "timestamp": "unrelated",
            "payload": {"type": "task_complete", "turn_id": "different"},
        },
    ]
    if done:
        items.append(
            {
                "type": "event_msg",
                "timestamp": completed_at,
                "payload": {
                    "type": "task_complete",
                    "turn_id": "owned",
                    "last_agent_message": "HOST_CONTINUATION_OK",
                },
            }
        )
    return "\n".join(map(json.dumps, items)) + "\n"


def scripted_rpc(*reads):
    rpc = RPC.__new__(RPC)
    rpc.s = ScriptedSocket(reads)
    rpc.buf = bytearray()
    rpc.fragments = bytearray()
    rpc.deadline = None
    rpc.seq = 0
    rpc.pending = []
    return rpc


class Tests(unittest.TestCase):
    def test_completion_requires_matching_message_and_turn(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / "rollout"
            p.write_text(rows("unique", False))
            self.assertNotIn("completed_at", o.observe(p, "unique"))
            self.assertIsNone(o.observe(p, "other"))
            p.write_text(rows("unique"))
            self.assertEqual(o.observe(p, "unique")["turn_id"], "owned")
            self.assertEqual(
                o.observe(p, "unique")["completed_at"], "1970-01-01T00:16:39Z"
            )

    def test_owner_queue_canary_requires_actual_completed_turn(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root)
            rpc = Mock()
            record = {}
            state = {"thread": "abc", "deadline": time.time() + 10, "canary": True}

            def call(method, args, **_kwargs):
                if method == "thread/queue/add":
                    (p / "rollout").write_text(rows(args["input"][0]["text"]))
                    return {"queuedSubmission": {"id": "queued"}}
                if method == "thread/read":
                    return {"thread": {"id": "abc", "path": str(p / "rollout")}}
                self.fail("Unexpected request: " + method)

            rpc.call.side_effect = call
            result = o.deliver(rpc, state, "test", record, p / "receipt.json", receipt)
            self.assertIn("owned", result)
            saved = json.loads((p / "receipt.json").read_text())
            self.assertEqual(saved["status"], "completed")
            self.assertTrue(saved["canary_verified"])
            self.assertEqual(
                [c.args[0] for c in rpc.call.call_args_list].count("thread/queue/add"),
                1,
            )
            self.assertNotIn(
                "thread/resume", [c.args[0] for c in rpc.call.call_args_list]
            )

    def test_expiry_deletes_only_the_saved_owner_submission(self):
        for delete_reply, expected_error in (
            ({"deleted": True}, "removed the pending owner queue submission"),
            ({"deleted": False}, "owner queue submission was already absent"),
            ({}, "could not confirm owner queue submission deletion"),
        ):
            with self.subTest(delete_reply=delete_reply):
                self.check_expired_queue_cleanup(delete_reply, expected_error)

    def check_expired_queue_cleanup(self, delete_reply, expected_error):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / "receipt.json"
            record = {}
            rpc = Mock()
            now = 999

            def call(method, args, **_kwargs):
                nonlocal now
                if method == "thread/queue/add":
                    now = 1000
                    return {"queuedSubmission": {"id": "this-submission"}}
                self.assertEqual(method, "thread/queue/delete")
                self.assertEqual(
                    args, {"threadId": "abc", "queuedSubmissionId": "this-submission"}
                )
                saved = json.loads(p.read_text())
                self.assertEqual(saved["queued_submission_id"], "this-submission")
                return delete_reply

            rpc.call.side_effect = call
            with patch.object(o.time, "time", side_effect=lambda: now):
                with self.assertRaisesRegex(RuntimeError, expected_error):
                    o.deliver(
                        rpc,
                        {"thread": "abc", "deadline": 1000},
                        "test",
                        record,
                        p,
                        receipt,
                    )
            saved = json.loads(p.read_text())
            if "deleted" in delete_reply:
                self.assertIs(
                    saved["queued_submission_deleted"], delete_reply["deleted"]
                )
            else:
                self.assertNotIn("queued_submission_deleted", saved)
            self.assertNotIn("completed_at", record)

    def test_observation_timeout_removes_only_the_acknowledged_owner_submission(self):
        for reply in ({"deleted": True}, {"deleted": False}, OSError("cleanup failed")):
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "receipt.json"
                rpc = Mock()
                observation_error = TimeoutError("owner read timed out")
                now = 999

                def call(method, args, **_kwargs):
                    nonlocal now
                    if method == "thread/queue/add":
                        return {"queuedSubmission": {"id": "saved-owner-submission"}}
                    if method == "thread/read":
                        now = 1000
                        raise observation_error
                    self.assertEqual(method, "thread/queue/delete")
                    self.assertEqual(
                        args,
                        {
                            "threadId": "abc",
                            "queuedSubmissionId": "saved-owner-submission",
                        },
                    )
                    self.assertEqual(
                        json.loads(path.read_text())["queued_submission_id"],
                        "saved-owner-submission",
                    )
                    self.assertGreater(
                        rpc.set_deadline.call_args.args[0],
                        datetime.fromtimestamp(now, timezone.utc),
                    )
                    self.assertLessEqual(
                        rpc.set_deadline.call_args.args[0],
                        datetime.fromtimestamp(now + 10, timezone.utc),
                    )
                    if isinstance(reply, Exception):
                        raise reply
                    return reply

                rpc.call.side_effect = call
                with patch.object(o.time, "time", side_effect=lambda: now):
                    with self.assertRaises(TimeoutError) as raised:
                        o.deliver(
                            rpc,
                            {"thread": "abc", "deadline": 1000},
                            "test",
                            {},
                            path,
                            receipt,
                        )
                self.assertIs(raised.exception, observation_error)
                saved = json.loads(path.read_text())
                if isinstance(reply, Exception):
                    self.assertEqual(saved["queue_cleanup_error_type"], "OSError")
                else:
                    self.assertIs(saved["queued_submission_deleted"], reply["deleted"])
                self.assertEqual(
                    [c.args[0] for c in rpc.call.call_args_list],
                    [
                        "thread/queue/add",
                        "thread/read",
                        "thread/queue/delete",
                    ],
                )

    def test_broken_stream_reconnects_only_to_delete_the_acknowledged_submission(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "receipt.json"
            rpc = Mock()
            broken = RPCConnectionError("Connection closed")

            def call(method, args, **_kwargs):
                if method == "thread/queue/add":
                    return {"queuedSubmission": {"id": "saved-owner-submission"}}
                if method == "thread/read":
                    raise broken
                if method == "thread/queue/delete":
                    raise RPCUnsentConnectionError("Socket already closed")
                self.fail(method)

            rpc.call.side_effect = call
            fresh = rpc.reconnect.return_value
            fresh.call.return_value = {"deleted": True}
            with (
                patch.object(o.time, "time", return_value=999),
                self.assertRaises(RPCConnectionError) as raised,
            ):
                o.deliver(
                    rpc, {"thread": "abc", "deadline": 1000}, "test", {}, path, receipt
                )
            self.assertIs(raised.exception, broken)
            rpc.reconnect.assert_called_once_with(
                deadline=datetime.fromtimestamp(1004, timezone.utc)
            )
            fresh.call.assert_called_once_with(
                "thread/queue/delete",
                {"threadId": "abc", "queuedSubmissionId": "saved-owner-submission"},
            )
            fresh.close.assert_called_once_with()
            self.assertTrue(json.loads(path.read_text())["queued_submission_deleted"])

    def test_late_observation_uses_matching_owner_turn_completion_timestamp(self):
        for completed_at, expected_success in (
            ("1970-01-01T00:16:39.999Z", True),
            ("1970-01-01T00:16:40.001Z", False),
        ):
            with (
                self.subTest(completed_at=completed_at),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "receipt.json"
                rollout = path.with_name("rollout.jsonl")
                rpc = Mock()
                now = 999

                def call(method, args, **_kwargs):
                    nonlocal now
                    if method == "thread/queue/add":
                        rollout.write_text(
                            rows(args["input"][0]["text"], completed_at=completed_at)
                        )
                        return {"queuedSubmission": {"id": "queued"}}
                    if method == "thread/read":
                        now = 1001
                        return {"thread": {"id": "abc", "path": str(rollout)}}
                    self.fail("Unexpected request: " + method)

                rpc.call.side_effect = call
                record = {}
                with patch.object(o.time, "time", side_effect=lambda: now):
                    if expected_success:
                        self.assertIn(
                            "owned",
                            o.deliver(
                                rpc,
                                {"thread": "abc", "deadline": 1000},
                                "test",
                                record,
                                path,
                                receipt,
                            ),
                        )
                        self.assertEqual(
                            json.loads(path.read_text())["completed_at"], completed_at
                        )
                    else:
                        with self.assertRaisesRegex(
                            RuntimeError, "completed after the original deadline"
                        ):
                            o.deliver(
                                rpc,
                                {"thread": "abc", "deadline": 1000},
                                "test",
                                record,
                                path,
                                receipt,
                            )
                        self.assertNotIn("completed_at", json.loads(path.read_text()))

    def test_final_owner_observation_uses_last_verified_rollout_without_rpc(self):
        for timestamp, expected_success in (
            ("1970-01-01T00:16:39.999Z", True),
            ("1970-01-01T00:16:40Z", False),
        ):
            with (
                self.subTest(timestamp=timestamp),
                tempfile.TemporaryDirectory() as root,
            ):
                path = Path(root) / "receipt.json"
                rollout = path.with_name("rollout.jsonl")
                rpc = Mock()
                now = 999
                marker = ""

                def call(method, args, **_kwargs):
                    nonlocal marker
                    if method == "thread/queue/add":
                        marker = args["input"][0]["text"]
                        rollout.write_text(rows(marker, done=False))
                        return {"queuedSubmission": {"id": "queued"}}
                    if method == "thread/read" and now < 1000:
                        return {"thread": {"id": "abc", "path": str(rollout)}}
                    self.fail(f"Unexpected request: {method}")

                def sleep(_delay):
                    nonlocal now
                    rollout.write_text(rows(marker, completed_at=timestamp))
                    now = 1000

                rpc.call.side_effect = call
                state = {"thread": "abc", "deadline": 1000}
                with (
                    patch.object(o.time, "time", side_effect=lambda: now),
                    patch.object(o.time, "sleep", side_effect=sleep),
                ):
                    if expected_success:
                        self.assertIn(
                            "owned", o.deliver(rpc, state, "test", {}, path, receipt)
                        )
                        self.assertEqual(
                            json.loads(path.read_text())["completed_at"], timestamp
                        )
                    else:
                        with self.assertRaisesRegex(
                            RuntimeError, "completed after the original deadline"
                        ):
                            o.deliver(rpc, state, "test", {}, path, receipt)
                        self.assertNotIn("completed_at", json.loads(path.read_text()))

    def test_expired_delivery_never_adds_an_owner_queue_message(self):
        with tempfile.TemporaryDirectory() as root:
            rpc = Mock()
            with self.assertRaisesRegex(
                RuntimeError, "deadline expired before owner queueing"
            ):
                o.deliver(
                    rpc,
                    {"thread": "abc", "deadline": 0},
                    "test",
                    {},
                    Path(root) / "receipt.json",
                    receipt,
                )
            rpc.call.assert_not_called()

    def test_owner_queue_intent_receipt_cannot_outlast_deadline_and_dispatch(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / "receipt.json"
            rpc = Mock()
            rpc.call.side_effect = lambda method, _args: self.fail(method)
            now = 999

            def write_receipt(path, record):
                nonlocal now
                receipt(path, record)
                now = 1000

            with patch.object(o.time, "time", side_effect=lambda: now):
                with self.assertRaisesRegex(
                    RuntimeError, "deadline expired before owner queueing"
                ):
                    o.deliver(
                        rpc,
                        {"thread": "abc", "deadline": 1000},
                        "test",
                        {},
                        p,
                        write_receipt,
                    )
            rpc.call.assert_not_called()

    def test_queue_add_cancellation_never_replays_or_deletes_an_unknown_submission(
        self,
    ):
        for acknowledged in (False, True):
            with (
                self.subTest(acknowledged=acknowledged),
                tempfile.TemporaryDirectory() as root,
            ):
                rollout = Path(root) / "rollout.jsonl"
                rollout.touch()
                path = Path(root) / "receipt.json"
                rpc = Mock()
                rpc.take_response.side_effect = lambda request: request.response
                now = 999
                add_request = None
                events = []

                def call(method, args, *, request=None):
                    nonlocal add_request
                    if method == "thread/queue/add":
                        add_request = request
                        if not acknowledged:
                            events.extend(
                                [
                                    {
                                        "type": "task_started",
                                        "turn_id": "owner-turn",
                                        "turn_attribution": {"turn_trigger": "queue"},
                                    },
                                    {
                                        "type": "user_message",
                                        "client_id": args["clientUserMessageId"],
                                        "message": args["input"][0]["text"],
                                    },
                                ]
                            )
                        raise KeyboardInterrupt()
                    if method == "thread/read":
                        if acknowledged:
                            add_request.response = {
                                "id": 1,
                                "result": {"queuedSubmission": {"id": "saved-id"}},
                            }
                        return {"thread": {"id": "abc", "path": str(rollout)}}
                    if method == "thread/queue/delete":
                        self.assertEqual(
                            args,
                            {"threadId": "abc", "queuedSubmissionId": "saved-id"},
                        )
                        return {"deleted": True}
                    self.fail(method)

                def sleep(seconds):
                    nonlocal now
                    now += seconds
                    if now > 1000 and events:
                        rollout.write_text(
                            "".join(
                                json.dumps({"type": "event_msg", "payload": event})
                                + "\n"
                                for event in events
                            )
                        )
                        events.clear()

                rpc.call.side_effect = call
                with (
                    patch.object(o.time, "time", side_effect=lambda: now),
                    patch.object(o.time, "sleep", side_effect=sleep),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    o.deliver(
                        rpc,
                        {"thread": "abc", "deadline": 1010},
                        "test",
                        {},
                        path,
                        receipt,
                        rollout=rollout,
                    )

                saved = json.loads(path.read_text())
                methods = [entry.args[0] for entry in rpc.call.call_args_list]
                self.assertEqual(methods.count("thread/queue/add"), 1)
                self.assertEqual(
                    methods.count("thread/queue/delete"), int(acknowledged)
                )
                self.assertNotIn("thread/queue/start", methods)
                self.assertNotIn("turn/interrupt", methods)
                if acknowledged:
                    self.assertIs(saved["queued_submission_deleted"], True)
                    self.assertEqual(saved["queued_submission_id"], "saved-id")
                else:
                    self.assertEqual(saved["observed_turn_id"], "owner-turn")
                    self.assertEqual(saved["queue_add_recovery"], "submission_observed")
                    self.assertNotIn("queued_submission_deleted", saved)

    def test_cancel_after_queue_add_reply_before_saving_the_id(self):
        with tempfile.TemporaryDirectory() as root:
            rollout = Path(root) / "rollout"
            rollout.touch()
            path = Path(root) / "receipt.json"
            rpc = Mock()
            rpc.take_response.side_effect = lambda request: request.response
            now = 999

            class InterruptedAcknowledgement(dict):
                def __getitem__(self, key):
                    raise KeyboardInterrupt

            def call(method, params, *, request=None):
                if method == "thread/queue/add":
                    request.response = {
                        "id": 1,
                        "result": {"queuedSubmission": {"id": "mine"}},
                    }
                    return InterruptedAcknowledgement(request.response["result"])
                if method == "thread/queue/delete":
                    self.assertEqual(
                        params, {"threadId": "abc", "queuedSubmissionId": "mine"}
                    )
                    return {"deleted": True}
                self.assertEqual(method, "thread/read")
                return {"thread": {"id": "abc", "path": str(rollout)}}

            def sleep(seconds):
                nonlocal now
                now += seconds

            rpc.call.side_effect = call
            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
                self.assertRaises(KeyboardInterrupt),
            ):
                o.enqueue(
                    rpc,
                    {"thread": "abc", "deadline": 1010},
                    "test",
                    {},
                    path,
                    receipt,
                    route="owner_queue",
                    rollout=rollout,
                )
            saved = json.loads(path.read_text())
            self.assertEqual(saved["queued_submission_id"], "mine")
            self.assertIs(saved["queued_submission_deleted"], True)
            self.assertEqual(
                [c.args[0] for c in rpc.call.call_args_list].count("thread/queue/add"),
                1,
            )

    def test_queue_disconnect_is_not_retried(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / "receipt.json"
            rpc = Mock()
            lost = EOFError("closed")
            rpc.call.side_effect = lost
            rpc.take_response.return_value = None
            fresh = rpc.reconnect.return_value
            fresh.call.return_value = {"thread": {"id": "abc", "path": str(p)}}
            now = 999

            def sleep(seconds):
                nonlocal now
                now += seconds

            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
                self.assertRaises(EOFError) as raised,
            ):
                o.deliver(
                    rpc,
                    {"thread": "abc", "deadline": 1010},
                    "test",
                    {},
                    p,
                    receipt,
                )
            self.assertIs(raised.exception, lost)
            methods = [entry.args[0] for entry in rpc.call.call_args_list]
            self.assertEqual(methods.count("thread/queue/add"), 1)
            self.assertNotIn("thread/queue/delete", methods)
            self.assertEqual(
                {entry.args[0] for entry in fresh.call.call_args_list}, {"thread/read"}
            )
            saved = json.loads(p.read_text())
            self.assertEqual(saved["status"], "delivery_uncertain")
            self.assertEqual(saved["queue_add_recovery"], "turn_unconfirmed")
            self.assertEqual(now, 1004)

    def test_late_add_reply_deletes_only_the_correlated_submission(self):
        self.check_late_add_reply(server_request=False)

    def test_server_request_during_add_reply_does_not_skip_reconciliation(self):
        self.check_late_add_reply(server_request=True)

    def check_late_add_reply(self, *, server_request):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "receipt.json"
            rollout = Path(root) / ("rollout-" + "x" * 80)
            rollout.touch()
            original_error = TimeoutError("add reply timed out")
            now = 999

            def frame(value):
                payload = json.dumps(value).encode()
                size = len(payload)
                if size <= 125:
                    return bytes((0x81, size)) + payload
                return b"\x81\x7e" + size.to_bytes(2, "big") + payload

            def sleep(seconds):
                nonlocal now
                now += seconds

            incoming = (
                frame({"id": 98, "method": "item/requestUserInput", "params": {}})
                if server_request
                else original_error
            )
            rpc = scripted_rpc(
                incoming,
                frame({"id": 99, "result": {"queuedSubmission": {"id": "other"}}}),
                frame({"id": 1, "result": {"queuedSubmission": {"id": "mine"}}}),
                frame(
                    {"id": 2, "result": {"thread": {"id": "abc", "path": str(rollout)}}}
                ),
                frame({"id": 3, "result": {"deleted": True}}),
                *(TimeoutError() for _ in range(25)),
            )
            requests = []
            send = rpc._send

            def send_request(value, deadline):
                requests.append(value)
                send(value, deadline)

            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
                patch("host_rpc.datetime") as clock,
                patch.object(rpc, "_send", side_effect=send_request),
                self.assertRaises(
                    RuntimeError if server_request else TimeoutError
                ) as raised,
            ):
                clock.now.side_effect = lambda tz: datetime.fromtimestamp(now, tz)
                o.enqueue(
                    rpc,
                    {"thread": "abc", "deadline": 1010},
                    "test",
                    {},
                    path,
                    receipt,
                    route="owner_queue",
                    rollout=rollout,
                )
            if server_request:
                self.assertEqual(
                    str(raised.exception), "Daemon requires interactive input"
                )
            else:
                self.assertIs(raised.exception, original_error)
            self.assertEqual(
                [req["method"] for req in requests if req["method"] != "thread/read"],
                ["thread/queue/add", "thread/queue/delete"],
            )
            saved = json.loads(path.read_text())
            self.assertEqual(saved["queued_submission_id"], "mine")
            self.assertIs(saved["queued_submission_deleted"], True)
            self.assertEqual(
                requests[2]["params"], {"threadId": "abc", "queuedSubmissionId": "mine"}
            )

    def test_failed_replacement_handshake_leaves_exact_delete_retryable(self):
        for turn in (None, "owner-turn"):
            with self.subTest(correlated_start=turn is not None):
                self.check_delete_recovery_after_handshake_timeout(turn)

    def check_delete_recovery_after_handshake_timeout(self, turn):
        with tempfile.TemporaryDirectory() as root:
            rollout = Path(root) / "rollout"
            rollout.touch()
            rpc = scripted_rpc()
            rpc.close()
            fresh = Mock()
            attempts = []
            now = 999
            record = {
                "marker": "delivery-token",
                "client_user_message_id": "original-client",
                "queued_submission_id": "mine",
            }

            def reconnect(*, deadline):
                nonlocal now
                attempts.append(deadline.timestamp())
                if len(attempts) == 1:
                    now = deadline.timestamp()
                    raise TimeoutError("initialization timed out")
                now += 1.5
                self.assertLess(now, deadline.timestamp())
                return fresh

            def cleanup(method, params):
                if method == "thread/read":
                    return {"thread": {"id": "abc", "path": str(rollout)}}
                if turn and method == "turn/interrupt":
                    self.assertEqual(params, {"threadId": "abc", "turnId": turn})
                    return {}
                self.assertEqual(method, "thread/queue/delete")
                self.assertEqual(
                    params, {"threadId": "abc", "queuedSubmissionId": "mine"}
                )
                return {"deleted": True}

            def sleep(seconds):
                nonlocal now
                now += seconds

            fresh.call.side_effect = cleanup
            request = RPCRequest(connection=rpc, id=1)
            if turn:
                request.response = {"id": 1, "result": {"turn": {"id": turn}}}
            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
                patch("host_rpc.datetime") as clock,
                patch.object(rpc, "reconnect", side_effect=reconnect),
            ):
                clock.now.side_effect = lambda tz: datetime.fromtimestamp(now, tz)
                o.recover_queue_request(
                    rpc,
                    {"thread": "abc"},
                    record,
                    "test",
                    rollout,
                    request,
                    o.cleanup_deadline(),
                    starting=True,
                )

            self.assertEqual(len(attempts), 2)
            self.assertEqual(attempts[0], 1000)
            self.assertLessEqual(attempts[1], 1004)
            self.assertIs(record["queued_submission_deleted"], True)
            self.assertNotIn("queue_cleanup_error_type", record)
            if turn:
                self.assertEqual(
                    record["queue_start_recovery"], "interrupt_acknowledged"
                )
            else:
                self.assertEqual(now, 1003)
                self.assertEqual(record["queue_start_recovery_error_type"], "OSError")
            self.assertEqual(rpc.s.sent, [])
            self.assertEqual(
                [entry.args[0] for entry in fresh.call.call_args_list].count(
                    "thread/queue/delete"
                ),
                1,
            )
            fresh.close.assert_called_once_with()

    def test_exact_delete_reconnects_after_replacement_read_disconnects(self):
        with tempfile.TemporaryDirectory() as root:
            rollout = Path(root) / "rollout"
            rollout.touch()
            rpc, disconnected, fresh = Mock(), Mock(), Mock()
            rpc.call.side_effect = EOFError
            rpc.reconnect.side_effect = [disconnected, fresh]
            request = RPCRequest(connection=rpc, id=1)
            rpc.take_response.side_effect = lambda request: request.response
            record = {
                "marker": "delivery-token",
                "client_user_message_id": "original-client",
            }
            now = 999

            def drop(method, params):
                if method == "thread/read":
                    request.response = {
                        "id": 1,
                        "result": {"queuedSubmission": {"id": "mine"}},
                    }
                    raise EOFError("replacement dropped during the read")
                raise RPCUnsentConnectionError("socket is closed before the delete")

            def cleanup(method, params):
                if method == "thread/read":
                    return {"thread": {"id": "abc", "path": str(rollout)}}
                self.assertEqual(method, "thread/queue/delete")
                self.assertEqual(
                    params, {"threadId": "abc", "queuedSubmissionId": "mine"}
                )
                return {"deleted": True}

            def sleep(seconds):
                nonlocal now
                now += seconds

            disconnected.call.side_effect, fresh.call.side_effect = drop, cleanup
            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
            ):
                o.recover_queue_request(
                    rpc,
                    {"thread": "abc"},
                    record,
                    "test",
                    rollout,
                    request,
                    o.cleanup_deadline(),
                    starting=False,
                )
            self.assertIs(record["queued_submission_deleted"], True)
            self.assertEqual(rpc.reconnect.call_count, 2)

    def test_known_turn_interrupt_precedes_a_delete_that_could_exhaust_the_deadline(
        self,
    ):
        rpc, fresh = Mock(), Mock()
        now = 999
        interrupted = False

        def call(method, params):
            nonlocal interrupted
            if method == "turn/interrupt":
                self.assertEqual(params, {"threadId": "abc", "turnId": "owned"})
                interrupted = True
                return {}
            self.assertEqual(method, "thread/queue/delete")
            raise RPCUnsentConnectionError("delete could not be sent")

        def reconnect(*, deadline):
            nonlocal now
            if not interrupted:
                if rpc.reconnect.call_count > 1:
                    now = deadline.timestamp()
                raise TimeoutError("replacement did not initialize")
            return fresh

        rpc.call.side_effect = call
        rpc.reconnect.side_effect = reconnect
        fresh.call.return_value = {"deleted": True}
        rpc.take_response.return_value = {"id": 1, "result": {"turn": {"id": "owned"}}}
        record = {
            "marker": "delivery-token",
            "client_user_message_id": "client",
            "queued_submission_id": "mine",
        }
        with patch.object(o.time, "time", side_effect=lambda: now):
            o.recover_queue_request(
                rpc,
                {"thread": "abc"},
                record,
                "test",
                None,
                RPCRequest(),
                o.cleanup_deadline(),
                starting=True,
            )
        self.assertTrue(interrupted)
        self.assertEqual(record["queue_start_recovery"], "interrupt_acknowledged")
        self.assertIs(record["queued_submission_deleted"], True)

    def test_late_correlated_start_keeps_time_for_the_interrupt(self):
        rpc = Mock()
        now = 1002.9
        end = datetime.fromtimestamp(1004, timezone.utc)
        request = RPCRequest(connection=rpc, id=1)
        rpc.take_response.side_effect = lambda request: request.response
        record = {
            "marker": "delivery-token",
            "client_user_message_id": "client",
            "queued_submission_id": "mine",
        }
        interrupt_times = []

        def call(method, params):
            nonlocal now
            if method == "thread/queue/delete":
                self.assertEqual(
                    params, {"threadId": "abc", "queuedSubmissionId": "mine"}
                )
                self.assertEqual(rpc.set_deadline.call_args.args[0].timestamp(), 1003)
                request.response = {"id": 1, "result": {"turn": {"id": "owned"}}}
                now = rpc.set_deadline.call_args.args[0].timestamp()
                raise TimeoutError(
                    "The delete timed out after buffering the correlated start reply"
                )
            self.assertEqual(method, "turn/interrupt")
            self.assertEqual(params, {"threadId": "abc", "turnId": "owned"})
            interrupt_times.append(now)
            if end.timestamp() - now < 1:
                raise TimeoutError("Reaching App Server takes the remaining budget")
            return {}

        rpc.call.side_effect = call
        with patch.object(o.time, "time", side_effect=lambda: now):
            o.recover_queue_request(
                rpc,
                {"thread": "abc"},
                record,
                "test",
                None,
                request,
                end,
                starting=True,
            )
        self.assertEqual(record["queue_start_recovery"], "interrupt_acknowledged")
        self.assertEqual(interrupt_times, [1003])

    def test_start_recovery_receives_the_reply_during_the_interrupt_reserve(self):
        for rollout in (None, "rollout"):
            with self.subTest(rollout=rollout):
                rpc = Mock()
                now = 1002.9
                deadline = datetime.fromtimestamp(1004, timezone.utc)
                request = RPCRequest(connection=rpc, id=1)
                rpc.take_response.return_value = None
                record = {"marker": "delivery-token", "client_user_message_id": "client"}
                interrupt_times = []

                def call(method, params):
                    if method == "thread/read":
                        return {"thread": {"id": "abc", "path": rollout}}
                    self.assertEqual(method, "turn/interrupt")
                    self.assertEqual(params, {"threadId": "abc", "turnId": "owned"})
                    self.assertEqual(rpc.set_deadline.call_args.args[0], deadline)
                    interrupt_times.append(now)
                    return {}

                def scan(path, thread_id, client_id, text, scan_end):
                    self.assertEqual(scan_end, 1003)
                    return None

                def receive(pending_request):
                    nonlocal now
                    self.assertIs(pending_request, request)
                    self.assertGreaterEqual(now, 1003)
                    self.assertEqual(rpc.set_deadline.call_args.args[0], deadline)
                    now = 1003.2
                    return {"id": 1, "result": {"turn": {"id": "owned"}}}

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                rpc.call.side_effect = call
                rpc.wait_response.side_effect = receive
                with (
                    patch.object(o, "observe_queued_submission", side_effect=scan),
                    patch.object(o.time, "time", side_effect=lambda: now),
                    patch.object(o.time, "sleep", side_effect=sleep),
                ):
                    o.recover_queue_request(
                        rpc,
                        {"thread": "abc"},
                        record,
                        "test",
                        rollout,
                        request,
                        deadline,
                        starting=True,
                    )
                self.assertEqual(interrupt_times, [1003.2])
                self.assertEqual(record["queue_start_recovery"], "interrupt_acknowledged")

    def test_keeps_interrupt_pending_after_an_unsent_handshake_failure(self):
        with tempfile.TemporaryDirectory() as root:
            rollout = Path(root) / "rollout"
            rollout.touch()
            rpc, fresh = Mock(), Mock()
            rpc.reconnect.side_effect = [
                TimeoutError("initialization timed out"),
                fresh,
            ]
            request = RPCRequest(
                connection=rpc,
                id=1,
                response={"id": 1, "result": {"turn": {"id": "mine"}}},
            )
            rpc.take_response.side_effect = lambda request: request.response
            record = {
                "marker": "delivery-token",
                "client_user_message_id": "original-client",
            }
            now = 999

            def call(method, params):
                if method == "thread/read":
                    return {"thread": {"id": "abc", "path": str(rollout)}}
                self.assertEqual(method, "turn/interrupt")
                raise RPCUnsentConnectionError("socket closed before interrupt")

            def interrupt(method, params):
                self.assertEqual(method, "turn/interrupt")
                self.assertEqual(params, {"threadId": "abc", "turnId": "mine"})
                return {}

            def sleep(seconds):
                nonlocal now
                now += seconds

            rpc.call.side_effect, fresh.call.side_effect = call, interrupt
            with (
                patch.object(o.time, "time", side_effect=lambda: now),
                patch.object(o.time, "sleep", side_effect=sleep),
            ):
                o.recover_queue_request(
                    rpc,
                    {"thread": "abc"},
                    record,
                    "test",
                    rollout,
                    request,
                    o.cleanup_deadline(),
                    starting=True,
                )
            self.assertEqual(record["queue_start_recovery"], "interrupt_acknowledged")
            self.assertEqual(rpc.reconnect.call_count, 2)

    def test_delete_that_may_have_reached_original_socket_is_never_replayed(self):
        for original_closed in (False, True):
            with self.subTest(original_closed=original_closed):
                rpc = scripted_rpc()
                fresh = scripted_rpc()
                if original_closed:
                    rpc.close()
                record = {"queued_submission_id": "mine"}
                # The usable socket transmits the delete, then receives EOF.
                with (
                    patch.object(rpc, "reconnect", return_value=fresh) as reconnect,
                    self.assertRaises(EOFError),
                ):
                    o.remove_queued_submission(rpc, "abc", record)

                self.assertNotIn("queued_submission_deleted", record)
                self.assertEqual(len(rpc.s.sent) + len(fresh.s.sent), 1)
                self.assertEqual(reconnect.call_count, int(original_closed))


if __name__ == "__main__":
    unittest.main()
