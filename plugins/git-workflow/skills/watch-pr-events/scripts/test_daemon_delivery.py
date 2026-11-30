"""Host delivery contracts with controlled daemon responses; no model or GitHub calls."""

import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import daemon_delivery as d
import watch as w
from host_rpc import RPCUnsentConnectionError

CONTEXT = {
    "cwd": "/workspace",
    "model": "gpt-6.1-sol",
    "effort": "high",
    "approval_policy": "on-request",
    "approvals_reviewer": "auto_review",
    "permission_profile": {
        "type": "managed",
        "network": "restricted",
        "file_system": {
            "type": "restricted",
            "entries": [
                {
                    "path": {"type": "special", "value": {"kind": "root"}},
                    "access": "read",
                },
                {"path": {"type": "path", "path": "/workspace"}, "access": "write"},
                {"path": {"type": "path", "path": "/workspace/.git"}, "access": "read"},
            ],
        },
    },
}


class DaemonTest(unittest.TestCase):
    def test_saved_policy_keeps_protected_paths_and_sol_high(self):
        p = d.resume_params("abc", CONTEXT)
        self.assertEqual(p["model"], "gpt-6.1-sol")
        self.assertEqual(p["config"]["model_reasoning_effort"], "high")
        profile = p["config"]["permissions"]["watch_abc"]
        self.assertFalse(profile["network"]["enabled"])
        self.assertEqual(
            profile["filesystem"],
            {":root": "read", "/workspace": "write", "/workspace/.git": "read"},
        )
        self.assertEqual(p["approvalPolicy"], "on-request")
        self.assertEqual(p["approvalsReviewer"], "auto_review")

    def test_unknown_or_unrestricted_policy_is_not_silently_relaxed(self):
        for change in [{"type": "legacy"}, {"network": "enabled"}]:
            c = copy.deepcopy(CONTEXT)
            c["permission_profile"].update(change)
            with self.assertRaises(RuntimeError):
                d.resume_params("abc", c)

    def test_project_root_rules_keep_each_saved_scope(self):
        c = copy.deepcopy(CONTEXT)
        c["permission_profile"]["file_system"]["entries"].extend(
            {
                "path": {
                    "type": "special",
                    "value": {"kind": "project_roots", "subpath": subpath},
                },
                "access": access,
            }
            for subpath, access in (
                (None, "read"),
                ("src", "write"),
                ("src/private", "deny"),
            )
        )
        p = d.resume_params("abc", c)["config"]["permissions"]["watch_abc"]
        self.assertEqual(
            p["filesystem"],
            {
                ":root": "read",
                "/workspace": "write",
                "/workspace/.git": "read",
                ":workspace_roots": {
                    ".": "read",
                    "src": "write",
                    "src/private": "deny",
                },
            },
        )

    def test_unrepresentable_saved_special_scope_is_rejected(self):
        for subpath in (
            "",
            "../elsewhere",
            "/elsewhere",
            "./src",
            "~/elsewhere",
            "src/*",
        ):
            with self.subTest(subpath=subpath):
                c = copy.deepcopy(CONTEXT)
                c["permission_profile"]["file_system"]["entries"].append(
                    {
                        "path": {
                            "type": "special",
                            "value": {"kind": "project_roots", "subpath": subpath},
                        },
                        "access": "write",
                    }
                )
                with self.assertRaisesRegex(RuntimeError, "saved filesystem scope"):
                    d.resume_params("abc", c)

    def test_conflicting_saved_project_scopes_are_rejected(self):
        c = copy.deepcopy(CONTEXT)
        c["permission_profile"]["file_system"]["entries"].extend(
            {
                "path": {
                    "type": "special",
                    "value": {"kind": "project_roots", "subpath": "private"},
                },
                "access": access,
            }
            for access in ("deny", "write")
        )
        with self.assertRaisesRegex(RuntimeError, "saved filesystem scope"):
            d.resume_params("abc", c)

    def test_conflicting_saved_path_and_special_rules_are_rejected(self):
        for index in range(3):
            with self.subTest(index=index):
                context = copy.deepcopy(CONTEXT)
                entries = context["permission_profile"]["file_system"]["entries"]
                duplicate = copy.deepcopy(entries[index])
                entries.append(duplicate)
                d.resume_params("abc", context)
                duplicate["access"] = "deny"
                with self.assertRaisesRegex(
                    RuntimeError, "Conflicting saved filesystem"
                ):
                    d.resume_params("abc", context)

    def test_history_waits_for_task_completion(self):
        with tempfile.TemporaryDirectory() as root:
            p = Path(root) / "rollout.jsonl"
            lines = [
                {"type": "turn_context", "payload": CONTEXT},
                {
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "one"},
                },
            ]
            p.write_text("\n".join(map(json.dumps, lines)) + "\n")
            self.assertEqual(d.history(p)[1], "one")
            lines.append(
                {
                    "type": "event_msg",
                    "payload": {"type": "task_complete", "turn_id": "one"},
                }
            )
            p.write_text("\n".join(map(json.dumps, lines)) + "\n")
            self.assertIsNone(d.history(p)[1])

    def delivery(self, kind, *, run_worker=False):
        with tempfile.TemporaryDirectory() as root:
            state = {
                "thread": "abc",
                "state_path": str(Path(root) / "state.json"),
                "daemon_socket": "local",
                "deadline": 99999999999,
            }
            rollout = Path(root) / "rollout"
            rollout.write_text(
                json.dumps({"type": "turn_context", "payload": CONTEXT}) + "\n"
            )
            thread = {
                "id": "abc",
                "path": str(rollout),
                "status": {"type": "notLoaded"},
            }
            resumed = {
                "thread": thread,
                "model": CONTEXT["model"],
                "reasoningEffort": "high",
                "cwd": "/workspace",
                "approvalPolicy": "on-request",
                "approvalsReviewer": "auto_review",
                "activePermissionProfile": {"id": "watch_abc"},
            }
            if kind == "policy_changed":
                resumed["model"] = "wrong"
            now = 999
            late_cases = {
                "late": (1001, d.NeedsInput),
                "late_unknown_time": (None, d.NeedsInput),
                "late_observation": (998, None),
            }
            buffered_cases = {
                "buffered_in_time": (998, None),
                "buffered_expired": (1000, d.NeedsInput),
                "buffered_unknown_time": (None, d.NeedsInput),
            }
            if (
                kind in late_cases
                or kind in buffered_cases
                or kind
                in (
                    "deadline_after_add",
                    "read_timeout_at_deadline",
                )
            ):
                state["deadline"] = 1000
            events = [
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "abc",
                        "turn": {"id": "other", "status": "completed"},
                    },
                },
                {
                    "method": "turn/started",
                    "params": {"threadId": "abc", "turn": {"id": "owned"}},
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "abc",
                        "turn": {"id": "owned", "status": "completed"},
                    },
                },
            ]
            if kind in buffered_cases:
                events[-1]["params"]["turn"]["completedAt"] = buffered_cases[kind][0]
            if kind == "input":
                events[-1] = {"id": 99, "method": "item/tool/requestUserInput"}
            if kind == "disconnect":
                events = [EOFError("Disconnected")]
            if kind == "missing_start":
                events.pop(1)
            if kind == "other_thread_start":
                events[1]["params"]["threadId"] = "different-chat"
            if kind in ("canary", "other_turn_canary"):
                state["canary"] = True
                events.insert(
                    -1,
                    {
                        "method": "item/completed",
                        "params": {
                            "threadId": "abc",
                            "turnId": "owned" if kind == "canary" else "other",
                            "completedAtMs": 1000,
                            "item": {
                                "type": "agentMessage",
                                "text": "HOST_CONTINUATION_OK",
                            },
                        },
                    },
                )

            def write_queue_completion(message):
                rows = [
                    {
                        "type": "event_msg",
                        "timestamp": "1970-01-01T00:16:35Z",
                        "payload": {"type": "task_started", "turn_id": "owned"},
                    },
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": message}],
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": "1970-01-01T00:16:38Z",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "owned",
                            "last_agent_message": "HOST_CONTINUATION_OK",
                        },
                    },
                ]
                with rollout.open("a") as file:
                    file.write("\n".join(map(json.dumps, rows)) + "\n")

            automatic = ("queue_busy", "queue_taken")
            if kind in automatic:
                state["canary"] = True
            busy = d.RPCError(
                {
                    "code": -32600,
                    "message": "thread already has an active or pending turn",
                }
            )
            start_errors = {
                "queue_busy": busy,
                "cancel_during_busy_wait": busy,
                "queue_taken": d.RPCError(
                    {
                        "code": -32600,
                        "message": "queued submission not found: watch-submission",
                    }
                ),
                "start_unknown_method": d.RPCError(
                    {
                        "code": -32601,
                        "message": "Method not found",
                    }
                ),
                "start_timeout": TimeoutError("Missing queue start reply"),
                "start_cancelled": SystemExit(0),
            }
            reads = 0
            starts = 0

            def call(method, params, **_kwargs):
                nonlocal now, reads, starts
                if method == "thread/read":
                    reads += 1
                    if kind == "read_timeout_at_deadline":
                        now = 1000
                        raise TimeoutError("Original deadline reached during read")
                    if kind == "read_connection_error":
                        raise d.RPCConnectionError("The read request was disconnected")
                    if (kind, reads) in (
                        ("first_read_timeout", 1),
                        ("handoff_read_timeout", 2),
                    ):
                        raise TimeoutError("Missing read reply")
                    if kind == "queue_busy_then_interrupted" and starts:
                        if reads > 4:
                            self.fail("The exact queued submission was never restarted")
                        status = "idle" if now >= 1001 else "active"
                        return {"thread": dict(thread, status={"type": status})}
                    if (
                        kind == "race_before_dispatch"
                        and receipt_path.exists()
                        and json.loads(receipt_path.read_text())["status"]
                        == "start_pending"
                    ):
                        return {"thread": dict(thread, status={"type": "active"})}
                    return {"thread": thread}
                if method == "thread/resume":
                    return resumed
                if method == "thread/queue/add":
                    if kind in automatic:
                        write_queue_completion(params["input"][0]["text"])
                    if kind == "add_timeout":
                        raise TimeoutError("Missing queue add reply")
                    if kind == "add_unsent":
                        raise RPCUnsentConnectionError("Socket cannot send this add")
                    if kind == "add_rejected":
                        raise d.RPCError(
                            {"code": -32601, "message": "Method not found"}
                        )
                    if kind == "deadline_after_add":
                        now = 1000
                    return {"queuedSubmission": {"id": "watch-submission"}}
                if method == "thread/queue/start":
                    starts += 1
                    self.assertEqual(
                        params,
                        {"threadId": "abc", "queuedSubmissionId": "watch-submission"},
                    )
                    saved = json.loads(receipt_path.read_text())
                    self.assertEqual(saved["queued_submission_id"], "watch-submission")
                    if kind == "queue_busy_then_interrupted" and now < 1001:
                        raise busy
                    if error := start_errors.get(kind):
                        raise error
                    return {"turn": {"id": "owned"}}
                if method == "thread/queue/delete":
                    self.assertEqual(
                        params,
                        {"threadId": "abc", "queuedSubmissionId": "watch-submission"},
                    )
                    return {"deleted": kind != "start_timeout"}
                if method in ("turn/interrupt", "thread/unsubscribe"):
                    return {}
                self.fail("Unexpected request: " + method)

            cancelled = False

            def sleep(delay):
                nonlocal now, cancelled
                if kind == "cancel_during_busy_wait" and not cancelled:
                    cancelled = True
                    raise SystemExit(0)
                now += 1 if kind == "queue_busy_then_interrupted" else delay

            def write_receipt(path, record):
                nonlocal now
                d_receipt(path, record)
                if kind in buffered_cases and record["status"] == "accepted":
                    now = 1001

            def receive():
                nonlocal now
                if kind in buffered_cases:
                    self.fail(
                        "An expired watch should only inspect buffered notifications"
                    )
                event = events.pop(0)
                if isinstance(event, Exception):
                    raise event
                if (
                    kind in late_cases
                    and event.get("params", {}).get("turn", {}).get("id") == "owned"
                    and event["method"] == "turn/completed"
                ):
                    now = 1001
                    event["params"]["turn"]["completedAt"] = late_cases[kind][0]
                return event

            receipt_path = Path(state["state_path"]).with_suffix(".delivery.json")
            expected_errors = {
                "policy_changed": RuntimeError,
                "disconnect": EOFError,
                "input": d.NeedsInput,
                "missing_start": d.NeedsInput,
                "other_thread_start": d.NeedsInput,
                "other_turn_canary": d.NeedsInput,
                "start_unknown_method": d.RPCError,
                "start_timeout": TimeoutError,
                "start_cancelled": SystemExit,
                "cancel_during_busy_wait": SystemExit,
                "deadline_after_add": d.NeedsInput,
                "race_before_dispatch": d.UnsentDelivery,
                "first_read_timeout": d.UnsentDelivery,
                "handoff_read_timeout": d.UnsentDelivery,
                "read_timeout_at_deadline": d.UnsentDelivery,
                "read_connection_error": d.UnsentDelivery,
                "add_timeout": TimeoutError,
                "add_unsent": d.UnsentDelivery,
                "add_rejected": d.RejectedDelivery,
                **{key: error for key, (_, error) in late_cases.items()},
                **{key: error for key, (_, error) in buffered_cases.items()},
            }
            d_receipt = d.receipt
            with (
                patch.object(d, "RPC") as rpc,
                patch.object(d.time, "time", side_effect=lambda: now),
                patch.object(d.time, "sleep", side_effect=sleep),
                patch.object(d, "receipt", side_effect=write_receipt),
            ):
                rpc.return_value.call.side_effect = call
                rpc.return_value.recv.side_effect = receive
                rpc.return_value.pop_pending.side_effect = lambda: (
                    events.pop(0) if kind in buffered_cases and events else None
                )
                if run_worker:
                    state_path = Path(state["state_path"])
                    state.update(
                        canary=True,
                        delivery="daemon",
                        interval=5,
                        snapshot={"open": True, "head": "a", "runs": {}},
                    )
                    w.atomic(state_path, state)
                    with (
                        patch.object(w.signal, "signal"),
                        patch.object(
                            w,
                            "notify",
                            side_effect=lambda saved, event: d.deliver(
                                saved, "fixed metadata"
                            ),
                        ),
                    ):
                        w.run(state_path)
                    saved_watch = json.loads(state_path.read_text())
                    self.assertEqual(saved_watch["status"], "failed_before_start")
                    self.assertTrue(w.watch_is_terminal(saved_watch))
                    self.assertEqual(saved_watch["snapshot"], state["snapshot"])
                    self.assertEqual(saved_watch["deadline"], state["deadline"])
                elif error := expected_errors.get(kind):
                    with self.assertRaises(error):
                        d.deliver(state, "fixed metadata")
                else:
                    self.assertIn("owned", d.deliver(state, "fixed metadata"))
                rpc.assert_called_once_with(
                    "local",
                    deadline=datetime.fromtimestamp(state["deadline"], timezone.utc),
                )
                saved = json.loads(receipt_path.read_text())
                methods = [c.args[0] for c in rpc.return_value.call.call_args_list]
                self.assertNotIn("turn/start", methods)
                if kind in (
                    "complete",
                    "canary",
                    "late_observation",
                    "buffered_in_time",
                    "queue_busy_then_interrupted",
                    *automatic,
                ):
                    self.assertEqual(saved["status"], "completed")
                    self.assertIn("started_at", saved)
                    self.assertIn("completed_at", saved)
                    if kind == "canary" or kind in automatic:
                        self.assertTrue(saved["canary_verified"])
                    if kind in automatic:
                        self.assertEqual(methods.count("thread/queue/add"), 1)
                        self.assertNotIn("turn/interrupt", methods)
                        self.assertNotIn("thread/queue/delete", methods)
                    if kind == "queue_busy_then_interrupted":
                        self.assertEqual(methods.count("thread/queue/add"), 1)
                        self.assertEqual(methods.count("thread/queue/start"), 2)
                        self.assertNotIn("turn/interrupt", methods)
                        self.assertNotIn("thread/queue/delete", methods)
                elif kind in (
                    "policy_changed",
                    "race_before_dispatch",
                    "first_read_timeout",
                    "handoff_read_timeout",
                    "read_timeout_at_deadline",
                    "read_connection_error",
                ):
                    self.assertEqual(saved["status"], "failed_before_start")
                    self.assertNotIn("thread/queue/add", methods)
                    self.assertNotIn("thread/queue/start", methods)
                elif kind == "disconnect":
                    self.assertEqual(saved["status"], "delivery_uncertain")
                    self.assertEqual(rpc.return_value.recv.call_count, 1)
                    self.assertEqual(methods.count("thread/queue/start"), 1)
                elif kind == "add_timeout":
                    self.assertEqual(saved["status"], "delivery_uncertain")
                    self.assertEqual(saved["queue_add_recovery"], "turn_unconfirmed")
                    self.assertEqual(methods.count("thread/queue/add"), 1)
                    self.assertNotIn("thread/queue/start", methods)
                    self.assertNotIn("thread/queue/delete", methods)
                elif kind in ("add_rejected", "add_unsent"):
                    self.assertEqual(saved["status"], "failed_before_start")
                    self.assertNotIn("queue_add_recovery", saved)
                    self.assertEqual(methods.count("thread/queue/add"), 1)
                    self.assertNotIn("thread/queue/start", methods)
                    self.assertNotIn("thread/queue/delete", methods)
                elif kind == "cancel_during_busy_wait":
                    self.assertEqual(saved["status"], "delivery_uncertain")
                    self.assertTrue(saved["queue_start_was_busy"])
                    self.assertIs(saved["queued_submission_deleted"], True)
                    self.assertNotIn("queue_start_recovery", saved)
                    self.assertEqual(methods.count("thread/queue/start"), 1)
                    self.assertEqual(methods.count("thread/queue/delete"), 1)
                    self.assertNotIn("turn/interrupt", methods)
                elif kind in (
                    "start_unknown_method",
                    "start_timeout",
                    "start_cancelled",
                    "deadline_after_add",
                ):
                    self.assertEqual(
                        saved["status"],
                        (
                            "needs_input"
                            if kind == "deadline_after_add"
                            else "delivery_uncertain"
                        ),
                    )
                    self.assertEqual(methods.count("thread/queue/add"), 1)
                    self.assertEqual(methods.count("thread/queue/delete"), 1)
                    self.assertIs(
                        saved["queued_submission_deleted"], kind != "start_timeout"
                    )
                    self.assertNotIn("turn_id", saved)
                    self.assertNotIn("turn/interrupt", methods)
                    self.assertEqual(
                        methods.count("thread/queue/start"),
                        int(kind != "deadline_after_add"),
                    )
                else:
                    self.assertEqual(saved["status"], "needs_input")
                    self.assertNotIn("completed_at", saved)
                    if kind == "input":
                        self.assertIn("turn/interrupt", methods)
                    else:
                        self.assertNotIn("turn/interrupt", methods)

    def test_writer_lock_hands_off_once_without_starting_a_second_writer(self):
        with tempfile.TemporaryDirectory() as root:
            state = {
                "thread": "abc",
                "state_path": str(Path(root) / "state.json"),
                "daemon_socket": "local",
                "deadline": 99999999999,
            }
            thread = {"id": "abc", "path": "rollout", "status": {"type": "notLoaded"}}
            with (
                patch.object(d, "RPC") as rpc,
                patch.object(d, "history", return_value=(CONTEXT, None)),
                patch(
                    "owner_delivery.deliver", return_value="owner completed"
                ) as owner,
            ):
                rpc.return_value.call.side_effect = [
                    {"thread": thread},
                    d.RPCError(
                        {
                            "code": -32600,
                            "message": "thread already has an active writer",
                        }
                    ),
                    {},
                ]
                self.assertEqual(d.deliver(state, "fixed metadata"), "owner completed")
                owner.assert_called_once()
                methods = [c.args[0] for c in rpc.return_value.call.call_args_list]
                self.assertEqual(methods.count("thread/resume"), 1)
                self.assertNotIn("turn/start", methods)

    def test_active_turn_is_queued_for_owner_without_interrupting_it(self):
        with tempfile.TemporaryDirectory() as root:
            state = {
                "thread": "abc",
                "state_path": str(Path(root) / "state.json"),
                "daemon_socket": "local",
                "deadline": 99999999999,
            }
            thread = {"id": "abc", "path": "rollout", "status": {"type": "notLoaded"}}
            with (
                patch.object(d, "RPC") as rpc,
                patch.object(
                    d, "history", return_value=(CONTEXT, "existing-user-turn")
                ),
                patch(
                    "owner_delivery.deliver", return_value="owner completed"
                ) as owner,
            ):
                rpc.return_value.call.side_effect = [{"thread": thread}, {}]
                self.assertEqual(d.deliver(state, "fixed metadata"), "owner completed")
                owner.assert_called_once()
                methods = [c.args[0] for c in rpc.return_value.call.call_args_list]
                self.assertNotIn("turn/interrupt", methods)
                self.assertNotIn("thread/resume", methods)
                self.assertNotIn("turn/start", methods)

    def test_cancellation_removes_the_exact_owner_row_without_confirming_no_start(self):
        scenarios = [
            ({"deleted": True}, "delivery_uncertain"),
            ({"deleted": False}, "delivery_uncertain"),
            (OSError("disconnected"), "delivery_uncertain"),
        ]
        for cleanup, expected_status in scenarios:
            with self.subTest(cleanup=cleanup), tempfile.TemporaryDirectory() as root:
                path = Path(root) / "state.json"
                state = {
                    "thread": "abc",
                    "state_path": str(path),
                    "daemon_socket": "local",
                    "deadline": 99999999999,
                }
                thread = {"id": "abc", "path": "rollout", "status": {"type": "active"}}
                with (
                    patch.object(d, "RPC") as rpc,
                    patch.object(d, "history", return_value=(CONTEXT, "owner-turn")),
                    self.assertRaises(SystemExit),
                ):
                    rpc.return_value.call.side_effect = [
                        {"thread": thread},
                        {"queuedSubmission": {"id": "watch-submission"}},
                        SystemExit(0),
                        cleanup,
                        {},
                    ]
                    d.deliver(state, "fixed metadata")
                calls = [
                    (call.args[0], call.args[1])
                    for call in rpc.return_value.call.call_args_list
                ]
                self.assertEqual(
                    [method for method, _ in calls],
                    [
                        "thread/read",
                        "thread/queue/add",
                        "thread/read",
                        "thread/queue/delete",
                        "thread/unsubscribe",
                    ],
                )
                self.assertEqual(
                    calls[3][1],
                    {"threadId": "abc", "queuedSubmissionId": "watch-submission"},
                )
                saved = json.loads(path.with_suffix(".delivery.json").read_text())
                self.assertEqual(saved["status"], expected_status)
                if isinstance(cleanup, dict):
                    self.assertIs(
                        saved["queued_submission_deleted"], cleanup["deleted"]
                    )
                else:
                    self.assertNotIn("queued_submission_deleted", saved)

    def test_actual_matching_turn_completion_is_required(self):
        self.delivery("complete")

    def test_completion_without_start_stops_for_inspection(self):
        self.delivery("missing_start")

    def test_start_from_different_chat_cannot_confirm_delivery(self):
        self.delivery("other_thread_start")

    def test_canary_requires_marker_from_the_matching_turn(self):
        self.delivery("canary")
        self.delivery("other_turn_canary")

    def test_policy_mismatch_refuses_turn_start(self):
        self.delivery("policy_changed")

    def test_disconnect_after_start_is_uncertain_without_retry(self):
        self.delivery("disconnect")

    def test_interactive_request_stops_owned_turn(self):
        self.delivery("input")

    def test_owner_activity_after_intent_receipt_prevents_direct_dispatch(self):
        self.delivery("race_before_dispatch")

    def test_atomic_start_race_observes_exact_submission_without_interrupt(self):
        self.delivery("queue_busy")
        self.delivery("queue_taken")

    def test_busy_then_interrupted_competitor_retries_only_the_exact_queued_start(self):
        self.delivery("queue_busy_then_interrupted")

    def test_pre_dispatch_read_timeouts_remain_eligible_for_retry(self):
        self.delivery("first_read_timeout")
        self.delivery("handoff_read_timeout")
        self.delivery("read_timeout_at_deadline")
        self.delivery("read_connection_error")

    def test_cancel_during_busy_wait_keeps_automatic_admission_uncertain(self):
        self.delivery("cancel_during_busy_wait")

    def test_queue_add_distinguishes_no_reply_from_explicit_rejection(self):
        self.delivery("add_timeout")
        self.delivery("add_rejected", run_worker=True)

    def test_provably_unsent_queue_add_can_retry_without_reconciliation(self):
        self.delivery("add_unsent")

    def test_pre_dispatch_eof_remains_eligible_for_retry(self):
        for during_handshake in (True, False):
            with self.subTest(during_handshake=during_handshake):
                with tempfile.TemporaryDirectory() as root:
                    path = Path(root) / "state.json"
                    state = {
                        "thread": "abc",
                        "state_path": str(path),
                        "daemon_socket": "local",
                        "deadline": 1000,
                    }
                    with (
                        patch.object(d, "RPC") as factory,
                        patch.object(d.time, "time", return_value=999),
                    ):
                        if during_handshake:
                            factory.side_effect = EOFError("Handshake closed")
                        else:
                            factory.return_value.call.side_effect = EOFError(
                                "Read closed"
                            )
                        with self.assertRaises(d.UnsentDelivery):
                            d.deliver(state, "fixed metadata")
                    saved = json.loads(path.with_suffix(".delivery.json").read_text())
                    self.assertEqual(saved["status"], "failed_before_start")
                    self.assertEqual(saved["error_type"], "EOFError")

    def test_ambiguous_start_keeps_observation_separate_from_permission_to_interrupt(
        self,
    ):
        for trigger, paginated, broken, delay, deleted, cancelled, correlated in (
            ("queue", False, False, 0, False, False, False),
            ("queue", True, True, 2, True, False, False),
            ("queue", True, False, 2, OSError("delete failed"), False, False),
            ("queue", False, False, 0, False, True, False),
            ("queue", False, False, 0, True, True, False),
            ("queue", True, False, 6, True, True, False),
            ("queue", False, False, 0, False, True, True),
            ("composer", True, False, 0, False, False, False),
        ):
            with (
                self.subTest(
                    trigger=trigger,
                    cancelled=cancelled,
                    correlated=correlated,
                    deleted=deleted,
                    paginated=paginated,
                    broken=broken,
                ),
                tempfile.TemporaryDirectory() as root,
                patch.object(d, "RPC") as factory,
            ):
                rollout = Path(root) / "rollout.jsonl"
                rollout.write_text(
                    json.dumps({"type": "turn_context", "payload": CONTEXT}) + "\n"
                )
                state = {
                    "thread": "abc",
                    "state_path": str(Path(root) / "state.json"),
                    "daemon_socket": "local",
                    "deadline": 1000,
                }
                thread = {"id": "abc", "path": str(rollout), "status": {"type": "idle"}}
                rpc = factory.return_value
                fresh = rpc.reconnect.return_value
                now = 999
                queue_input = {}
                pending_rows = []
                start_request = None
                error = (
                    SystemExit if cancelled else EOFError if broken else TimeoutError
                )

                def publish_rollout():
                    with rollout.open("a") as file:
                        for row in pending_rows:
                            file.write(
                                json.dumps({"type": "event_msg", "payload": row}) + "\n"
                            )
                    pending_rows.clear()

                def call(method, params, *, request=None):
                    nonlocal now, queue_input, start_request
                    if method == "thread/read":
                        if correlated and start_request is not None:
                            start_request.response = {
                                "id": 7,
                                "result": {"turn": {"id": "recovered-turn"}},
                            }
                        return {"thread": thread}
                    if method == "thread/resume":
                        return {
                            "thread": thread,
                            "model": CONTEXT["model"],
                            "reasoningEffort": CONTEXT["effort"],
                            "cwd": CONTEXT["cwd"],
                            "approvalPolicy": CONTEXT["approval_policy"],
                            "approvalsReviewer": CONTEXT["approvals_reviewer"],
                            "activePermissionProfile": {"id": "watch_abc"},
                        }
                    if method == "thread/queue/add":
                        queue_input = params
                        return {"queuedSubmission": {"id": "saved-id"}}
                    if method == "thread/queue/start":
                        now = 1000
                        start_request = request
                        request.connection = rpc
                        request.id = 7
                        thread["status"] = {"type": "active"}
                        user_input = queue_input["input"][0]["text"]
                        client_id = queue_input["clientUserMessageId"]
                        user_event = (
                            {
                                "type": "item_completed",
                                "thread_id": "abc",
                                "turn_id": "recovered-turn",
                                "item": {
                                    "type": "UserMessage",
                                    "id": "user-item",
                                    "client_id": client_id,
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": user_input,
                                            "text_elements": [],
                                        }
                                    ],
                                },
                            }
                            if paginated
                            else {
                                "type": "user_message",
                                "client_id": client_id,
                                "message": user_input,
                            }
                        )
                        rows = [
                            {
                                "type": "task_started",
                                "turn_id": "recovered-turn",
                                "turn_attribution": {"turn_trigger": trigger},
                            },
                            user_event,
                        ]
                        pending_rows.extend(rows)
                        if not delay:
                            publish_rollout()
                        raise error("Missing queue start reply")
                    if method == "thread/queue/delete":
                        self.assertEqual(
                            params,
                            {"threadId": "abc", "queuedSubmissionId": "saved-id"},
                        )
                        if isinstance(deleted, Exception):
                            raise deleted
                        return {"deleted": deleted}
                    if method in ("turn/interrupt", "thread/unsubscribe"):
                        return {}
                    self.fail(method)

                def call_original(method, params, **kwargs):
                    if broken and now >= 1000 and method != "thread/queue/start":
                        raise RPCUnsentConnectionError("Old connection closed")
                    return call(method, params, **kwargs)

                def sleep(seconds):
                    nonlocal now
                    now += seconds
                    if now >= 1000 + delay:
                        publish_rollout()

                def wait_response(request):
                    self.assertIs(request, start_request)
                    self.assertEqual(
                        rpc.set_deadline.call_args.args[0].timestamp(), 1005
                    )
                    if broken:
                        raise OSError("Original connection is closed")
                    sleep(1005 - now)
                    raise TimeoutError("No response to the original start")

                rpc.call.side_effect = call_original
                rpc.take_response.side_effect = lambda request: request.response
                rpc.wait_response.side_effect = wait_response
                fresh.call.side_effect = call
                with (
                    patch.object(d.time, "time", side_effect=lambda: now),
                    patch.object(d.time, "sleep", side_effect=sleep),
                    self.assertRaises(error),
                ):
                    d.deliver(state, "fixed metadata")
                saved = json.loads(
                    Path(state["state_path"]).with_suffix(".delivery.json").read_text()
                )
                methods = [c.args[0] for c in rpc.call.call_args_list]
                self.assertEqual(methods.count("thread/queue/start"), 1)
                self.assertEqual(methods.count("thread/queue/add"), 1)
                cleanup = fresh if broken else rpc
                cleanup_methods = [c.args[0] for c in cleanup.call.call_args_list]
                self.assertEqual(cleanup_methods.count("thread/queue/delete"), 1)
                if broken:
                    rpc.reconnect.assert_called_once_with(
                        deadline=datetime.fromtimestamp(1001, timezone.utc)
                    )
                    fresh.close.assert_called_once_with()
                    self.assertNotIn("thread/queue/start", cleanup_methods)
                    self.assertNotIn("thread/queue/add", cleanup_methods)
                self.assertEqual(saved["status"], "delivery_uncertain")
                if isinstance(deleted, Exception):
                    self.assertEqual(saved["queue_cleanup_error_type"], "OSError")
                else:
                    self.assertIs(saved["queued_submission_deleted"], deleted)
                if correlated:
                    self.assertEqual(saved["turn_id"], "recovered-turn")
                    self.assertEqual(
                        saved["queue_start_recovery"], "interrupt_acknowledged"
                    )
                    cleanup.call.assert_any_call(
                        "turn/interrupt",
                        {"threadId": "abc", "turnId": "recovered-turn"},
                    )
                    self.assertEqual(cleanup_methods.count("turn/interrupt"), 1)
                else:
                    self.assertNotIn("turn/interrupt", cleanup_methods)
                    self.assertNotIn("turn_id", saved)
                    if trigger == "queue" and delay < 5:
                        self.assertEqual(saved["observed_turn_id"], "recovered-turn")
                        self.assertEqual(
                            saved["queue_start_recovery"], "submission_observed"
                        )
                    else:
                        self.assertEqual(
                            saved["queue_start_recovery"], "turn_unconfirmed"
                        )
                        self.assertNotIn("observed_turn_id", saved)
                        self.assertEqual(now, 1005)
                        if pending_rows:
                            now = 1000 + delay
                            publish_rollout()
                            self.assertEqual(
                                json.loads(
                                    Path(state["state_path"])
                                    .with_suffix(".delivery.json")
                                    .read_text()
                                )["status"],
                                "delivery_uncertain",
                            )

    def test_buffered_daemon_completion_is_evaluated_after_expiry(self):
        self.delivery("buffered_in_time")
        self.delivery("buffered_expired")
        self.delivery("buffered_unknown_time")

    def test_unacknowledged_queue_start_only_attempts_exact_cleanup(self):
        self.delivery("start_unknown_method")
        self.delivery("start_timeout")
        self.delivery("start_cancelled")

    def test_deadline_after_queue_add_removes_exact_submission(self):
        self.delivery("deadline_after_add")

    def test_late_daemon_completion_does_not_succeed_or_interrupt(self):
        self.delivery("late")
        self.delivery("late_unknown_time")

    def test_daemon_completion_can_be_observed_late_when_timestamp_proves_it(self):
        self.delivery("late_observation")

    def test_transient_connect_failure_preserves_unsent_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = {
                "thread": "abc",
                "state_path": str(path),
                "daemon_socket": str(Path(root) / "missing.sock"),
                "deadline": 1000,
            }
            with patch.object(d.time, "time", return_value=999):
                with self.assertRaisesRegex(
                    RuntimeError, "App Server connection failed before delivery"
                ) as raised:
                    d.deliver(state, "fixed metadata")
            self.assertEqual(type(raised.exception).__name__, "UnsentDelivery")
            saved = json.loads(path.with_suffix(".delivery.json").read_text())
            self.assertEqual(saved["status"], "failed_before_start")
            self.assertEqual(saved["error_type"], "FileNotFoundError")

    def check_deadline_during_handoff(self, elapsed_during, expected_status):
        with tempfile.TemporaryDirectory() as root:
            state = {
                "thread": "abc",
                "state_path": str(Path(root) / "state.json"),
                "daemon_socket": "local",
                "deadline": 1000,
            }
            thread = {"id": "abc", "path": "rollout", "status": {"type": "notLoaded"}}
            resumed = {
                "thread": thread,
                "model": CONTEXT["model"],
                "reasoningEffort": "high",
                "cwd": "/workspace",
                "approvalPolicy": "on-request",
                "approvalsReviewer": "auto_review",
                "activePermissionProfile": {"id": "watch_abc"},
            }
            now = 999

            def call(method, _params):
                nonlocal now
                if method == "thread/read":
                    return {"thread": thread}
                if method == "thread/resume":
                    if elapsed_during == "load":
                        now = 1000
                    return resumed
                if method == "thread/unsubscribe":
                    return {}
                raise AssertionError(method)

            original_receipt = d.receipt

            def write_receipt(path, record):
                nonlocal now
                original_receipt(path, record)
                if elapsed_during == "receipt" and record["status"] == "start_pending":
                    now = 1000

            with (
                patch.object(d, "RPC") as rpc,
                patch.object(d, "history", return_value=(CONTEXT, None)),
                patch.object(d.time, "time", side_effect=lambda: now),
                patch.object(d, "receipt", side_effect=write_receipt),
            ):
                rpc.return_value.call.side_effect = call
                with self.assertRaisesRegex(
                    RuntimeError, "deadline expired before turn start"
                ):
                    d.deliver(state, "fixed metadata")
            receipt = json.loads(
                Path(state["state_path"]).with_suffix(".delivery.json").read_text()
            )
            self.assertEqual(receipt["status"], expected_status)

    def test_daemon_does_not_start_turn_when_loading_crosses_the_deadline(self):
        self.check_deadline_during_handoff("load", "failed_before_start")

    def test_daemon_does_not_start_turn_when_intent_receipt_crosses_the_deadline(self):
        self.check_deadline_during_handoff("receipt", "needs_input")


if __name__ == "__main__":
    unittest.main()
